#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marcos Endler <marcos@endler.com.br> - https://endler.com.br
"""CoolerControl device service plugin: pump-head LED of a Corsair H100i (CoolIT, 1b1c:0c04).

- Exposes a device "H100i LED" with one lighting channel ("led", static color).
- Follows the active CoolerControl Mode: the LED color/brightness stored in the Mode is applied
  (config.json "mode_colors" is only a fallback for Modes saved without the LED).
- Modes listed in config.json "temp_modes" pick their color from the CPU temperature.
- Brightness is offered in the UI as the lighting "speed" (10%..100%).

Protocol (CoolIT / Corsair Link): one 64-byte report = [len, (seq, opcode, register, data...)...].
LED: LED_SelectCurrent(0x04)=0, LED_Mode(0x06)=0x00 static, LED_CycleColors(0x0B)=0x0C + RGB x4.
"""
import json
import signal
import logging
import os
import sys
import threading
import tomllib
import time
from concurrent import futures

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "gen"))

import grpc  # noqa: E402
from coolercontrol.device_service.v1 import (  # noqa: E402
    device_service_pb2_grpc as svc_grpc,
    enable_manual_fan_control_pb2,
    fixed_duty_pb2,
    health_pb2,
    initialize_device_pb2,
    speed_profile_pb2,
    lighting_pb2,
    list_devices_pb2,
    reset_channel_pb2,
    shutdown_pb2,
    status_pb2,
)
from coolercontrol.models.v1 import (  # noqa: E402
    channel_info_pb2,
    device_info_pb2,
    device_pb2,
    driver_info_pb2,
    channel_extension_name_pb2,
    lighting_modes_pb2,
    speed_options_pb2,
    status_pb2 as mstatus_pb2,
    temp_info_pb2,
)

NAME = "h100i_led"
VERSION = "1.2.0"
DEVICE_ID = "h100i-led"
CHANNEL_ID = "led"
LIGHTING_MODE = "static"
VID, PID = 0x1B1C, 0x0C04
ADDRESS = os.environ.get("CC_PLUGIN_ADDRESS", "/run/coolercontrol-plugin-h100i_led.sock")
CONFIG_PATH = os.environ.get("CC_PLUGIN_CONFIG", os.path.join(HERE, "config.json"))
MODES_PATH = os.environ.get("CC_MODES_PATH", "/etc/coolercontrol/modes.json")
DAEMON_CONFIG_PATH = os.environ.get("CC_DAEMON_CONFIG", "/etc/coolercontrol/config.toml")
DEVICE_NAME = "H100i LED"
MODE_POLL_S = 2.0
VERIFY_EVERY_S = 30.0

# Offered in the UI through the lighting "speed" selector (slow -> fast = dim -> bright).
BRIGHTNESS_STEPS = [10, 25, 50, 75, 100]

REPORT_LEN = 64
OP_WRITE_ONE, OP_READ_THREE, OP_WRITE_THREE = 0x06, 0x0B, 0x0A
REG_LED_SELECT, REG_LED_MODE, REG_LED_CURRENT, REG_LED_CYCLE = 0x04, 0x06, 0x07, 0x0B
OP_READ_ONE, OP_READ_TWO = 0x07, 0x09
REG_FAN_SELECT, REG_FAN_MODE, REG_FAN_PWM, REG_FAN_RPM = 0x10, 0x12, 0x13, 0x16
REG_FAN_MAX_RPM, REG_FAN_RPM_TABLE, REG_FAN_TEMP_TABLE = 0x17, 0x19, 0x1A
HW_PROFILE_POINTS = 5        # the cooler stores exactly 5 (temp, rpm) points
HW_CRITICAL_TEMP = 60        # failsafe point (60 °C, 100%) as in liquidctl
WATCHDOG_S = 10.0            # no word from CoolerControl for this long -> safety curve
FAN_MODE_FIXED_DUTY, FAN_MODE_INTERNAL_CURVE = 0x02, 0x0E
REG_TEMP_READ = 0x0E
# Fan indices of the H100i (device id 0x3C): 0-3 fan headers, 4 the pump.
# (liquidctl treats this cooler as an H110i GT: 2 fans and index 2 as "pump", which is wrong here.)
FAN_CHANNELS = {
    "fan1": (0, "Radiador 1"),
    "fan2": (1, "Radiador 2"),
    "fan3": (2, "Topo 1"),
    "fan4": (3, "Topo 2"),
}
PUMP_CHANNEL, PUMP_INDEX = "pump", 4
LIQUID_TEMP = "liquid"

log = logging.getLogger(NAME)
START = time.monotonic()


def hex_color(rgb):
    return "#%02x%02x%02x" % tuple(rgb)


def parse_color(value):
    if isinstance(value, str):
        v = value.lstrip("#")
        return [int(v[i:i + 2], 16) for i in (0, 2, 4)]
    return [max(0, min(255, int(c))) for c in value][:3]


class Config:
    DEFAULT = {
        "mode_colors": {"Silencioso": "#00ff00", "Full Speed": "#ff0000", "CPU": "#0000ff"},
        "default_color": "#ffffff",
        "brightness": 100,
        # Stored in the cooler for fans on a fixed duty when CoolerControl stops or hangs
        # (liquid temperature, duty %). Fans already on a hardware curve keep their own.
        "fallback_curve": [[25, 30], [30, 40], [35, 60], [40, 85], [45, 100]],
        # Modes whose LED color follows the CPU temperature instead of a fixed color.
        # levels: ascending; a level applies from its "from_c" upward. hysteresis_c avoids flicker.
        "temp_modes": {
            "CPU": {
                "sensor": "cpu",
                "hysteresis_c": 3.0,
                "levels": [
                    {"from_c": 0, "color": "#0000ff"},
                    {"from_c": 55, "color": "#ffff00"},
                    {"from_c": 75, "color": "#ff0000"},
                ],
            }
        },
    }

    def __init__(self, path):
        self.path = path
        self.data = json.loads(json.dumps(self.DEFAULT))
        try:
            with open(path) as f:
                self.data.update(json.load(f))
        except FileNotFoundError:
            self.save()
        except Exception as e:  # keep running with defaults
            log.error("could not read %s: %s", path, e)

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, indent=2)
            f.write("\n")
        os.replace(tmp, self.path)

    def color_for_mode(self, mode_name):
        c = self.data["mode_colors"].get(mode_name) if mode_name else None
        return parse_color(c if c else self.data["default_color"])


def find_cpu_temp_file():
    """Package temperature of the CPU (coretemp temp1, or k10temp Tctl)."""
    base = "/sys/class/hwmon"
    for h in sorted(os.listdir(base)):
        try:
            with open(os.path.join(base, h, "name")) as f:
                name = f.read().strip()
        except OSError:
            continue
        if name in ("coretemp", "k10temp", "zenpower"):
            p = os.path.join(base, h, "temp1_input")
            if os.path.exists(p):
                return p
    return None


def hw_points(points):
    """Fit a (temp, duty) profile into the cooler's 5-point table, with a 60 °C/100% failsafe."""
    from liquidctl.util import normalize_profile

    pts = [(int(round(t)), max(0, min(100, int(round(d))))) for t, d in points]
    pts = [(t, d) for t, d in pts if t <= HW_CRITICAL_TEMP]
    norm = normalize_profile(pts, HW_CRITICAL_TEMP)
    if len(norm) > HW_PROFILE_POINTS:
        # keep the first and last points and evenly spaced ones in between
        step = (len(norm) - 1) / (HW_PROFILE_POINTS - 1)
        norm = [norm[round(i * step)] for i in range(HW_PROFILE_POINTS)]
    while len(norm) < HW_PROFILE_POINTS:
        norm.append((HW_CRITICAL_TEMP, 100))
    return [list(p) for p in norm]


class TempColor:
    def __init__(self):
        self.path = None
        self.level = None  # index of current level

    def read_c(self):
        if self.path is None or not os.path.exists(self.path):
            self.path = find_cpu_temp_file()
            if self.path is None:
                raise RuntimeError("CPU temperature sensor not found")
        with open(self.path) as f:
            return int(f.read().strip()) / 1000.0

    def color(self, spec):
        levels = sorted(spec["levels"], key=lambda l: l["from_c"])
        hyst = float(spec.get("hysteresis_c", 3.0))
        t = self.read_c()
        target = 0
        for i, l in enumerate(levels):
            if t >= l["from_c"]:
                target = i
        cur = self.level
        if cur is not None and cur < len(levels) and target < cur:
            # only step down once clearly below the current level's threshold
            if t > levels[cur]["from_c"] - hyst:
                target = cur
        self.level = target
        return parse_color(levels[target]["color"]), t

    def reset(self):
        self.level = None


class Led:
    """Talks to the cooler through liquidctl's HID handle; tolerates the daemon using it too."""

    def __init__(self):
        self.lock = threading.Lock()
        self.dev = None
        self.seq = 0x40

    def _next_seq(self):
        # 0x40-0x7F: disjoint from liquidctl's 1-31 so stray replies are recognisable.
        self.seq = 0x40 + ((self.seq - 0x40 + 1) % 0x40)
        return self.seq

    def _open(self):
        if self.dev is not None:
            return self.dev
        from liquidctl import find_liquidctl_devices

        for d in find_liquidctl_devices(vendor=VID, product=PID):
            d.connect()
            self.dev = d
            log.info("connected to %s at %s", d.description, d.address)
            return d
        raise RuntimeError("cooler 1b1c:0c04 not found")

    def _close(self):
        try:
            if self.dev is not None:
                self.dev.disconnect()
        except Exception:
            pass
        self.dev = None

    def _transact(self, commands):
        """commands: list of (opcode, register, data bytes). Returns the matching reply."""
        dev = self._open()
        buf = bytearray(REPORT_LEN)
        i = 1
        first_seq = None
        for opcode, reg, data in commands:
            s = self._next_seq()
            first_seq = first_seq if first_seq is not None else s
            pkt = bytes([s, opcode, reg]) + bytes(data)
            buf[i:i + len(pkt)] = pkt
            i += len(pkt)
        buf[0] = i - 1
        hd = dev.device
        hd.clear_enqueued_reports()
        hd.write(buf)
        for _ in range(8):
            r = bytes(hd.read(REPORT_LEN))
            if r and r[0] == first_seq:
                return r
        raise RuntimeError("no matching reply from cooler")

    def _with_retry(self, commands):
        with self.lock:
            last = None
            for attempt in range(3):
                try:
                    return self._transact(commands)
                except Exception as e:
                    last = e
                    log.warning("cooler transaction failed (attempt %d): %s", attempt + 1, e)
                    self._close()
                    time.sleep(0.3)
            raise last

    def set_static(self, rgb):
        r, g, b = rgb
        self._with_retry([
            (OP_WRITE_ONE, REG_LED_SELECT, [0]),
            (OP_WRITE_ONE, REG_LED_MODE, [0x00]),
            (OP_WRITE_THREE, REG_LED_CYCLE, [0x0C] + [r, g, b] * 4),
        ])
        log.info("LED set to %s", hex_color(rgb))

    def set_fan_duty(self, index, pct):
        val = round(max(0, min(100, pct)) * 255 / 100)
        self._with_retry([
            (OP_WRITE_ONE, REG_FAN_SELECT, [index]),
            (OP_WRITE_ONE, REG_FAN_MODE, [FAN_MODE_FIXED_DUTY]),
            (OP_WRITE_ONE, REG_FAN_PWM, [val]),
        ])

    def set_fan_curve(self, index, points):
        """Store a liquid-temperature curve in the cooler: points = 5 x (temp °C, duty %)."""
        r = self._with_retry([(OP_WRITE_ONE, REG_FAN_SELECT, [index]),
                              (OP_READ_TWO, REG_FAN_MAX_RPM, [])])
        max_rpm = r[4] | (r[5] << 8)
        if not max_rpm:
            raise RuntimeError(f"fan index {index} reports max rpm 0")
        temps, rpms = [0x0A], [0x0A]
        for t, d in points:
            temps += [0x00, int(t)]
            rpm = int(round(d * max_rpm / 100))
            rpms += [rpm & 0xFF, rpm >> 8]
        self._with_retry([
            (OP_WRITE_ONE, REG_FAN_SELECT, [index]),
            (OP_WRITE_ONE, REG_FAN_MODE, [FAN_MODE_INTERNAL_CURVE]),
            (OP_WRITE_THREE, REG_FAN_RPM_TABLE, rpms),
        ])
        self._with_retry([
            (OP_WRITE_ONE, REG_FAN_SELECT, [index]),
            (OP_WRITE_THREE, REG_FAN_TEMP_TABLE, temps),
        ])
        return max_rpm

    def set_fan_internal(self, index):
        self._with_retry([
            (OP_WRITE_ONE, REG_FAN_SELECT, [index]),
            (OP_WRITE_ONE, REG_FAN_MODE, [FAN_MODE_INTERNAL_CURVE]),
        ])

    def read_status(self):
        """(liquid °C, {index: rpm}) for all fan indices and the pump, in one report."""
        idx = [i for i, _ in FAN_CHANNELS.values()] + [PUMP_INDEX]
        cmds = [(OP_READ_TWO, REG_TEMP_READ, [])]
        for i in idx:
            cmds += [(OP_WRITE_ONE, REG_FAN_SELECT, [i]), (OP_READ_TWO, REG_FAN_RPM, [])]
        r = self._with_retry(cmds)
        temp = r[3] + r[2] / 255           # reply: [seq, op, lo, hi], then the fan segments
        out, pos = {}, 4
        for i in idx:
            pos += 2
            out[i] = r[pos + 2] | (r[pos + 3] << 8)
            pos += 4
        return temp, out

    def read_fans(self, indices):
        """{index: (mode, rpm)} for the given fan indices, in one report."""
        cmds = []
        for i in indices:
            cmds += [(OP_WRITE_ONE, REG_FAN_SELECT, [i]),
                     (OP_READ_ONE, REG_FAN_MODE, []),
                     (OP_READ_TWO, REG_FAN_RPM, [])]
        r = self._with_retry(cmds)
        out, pos = {}, 0
        for i in indices:
            pos += 2                      # select: [seq, op]
            mode = r[pos + 2]; pos += 3   # read one: [seq, op, value]
            rpm = r[pos + 2] | (r[pos + 3] << 8); pos += 4  # read two: [seq, op, lo, hi]
            out[i] = (mode, rpm)
        return out

    def read_current(self):
        r = self._with_retry([(OP_READ_THREE, REG_LED_CURRENT, [])])
        # reply: [seq, opcode, 0x00, R, G, B, ...]
        return list(r[3:6])


class Controller:
    def __init__(self):
        self.cfg = Config(CONFIG_PATH)
        self.led = Led()
        self.state_lock = threading.Lock()
        self.active_mode = None  # (uid, name)
        self.target = None
        self.temp = TempColor()
        self.duties = {}  # channel -> last duty % requested by CoolerControl
        self.curves = {}  # channel -> 5 (temp, duty) points stored in the cooler
        self.last_contact = time.monotonic()
        self.fallback_active = False
        self.fan_lock = threading.Lock()
        self.last_status = (None, {})

    def set_fan(self, channel, duty):
        idx = FAN_CHANNELS[channel][0]
        duty = max(0, min(100, int(duty)))
        with self.fan_lock:
            if self.duties.get(channel) == duty:
                return
            self.led.set_fan_duty(idx, duty)
            self.duties[channel] = duty
            self.curves.pop(channel, None)
        log.debug("%s -> %d%%", channel, duty)

    def set_fan_curve(self, channel, points):
        pts = hw_points(points)
        with self.fan_lock:
            if self.curves.get(channel) == pts:
                return
            max_rpm = self.led.set_fan_curve(FAN_CHANNELS[channel][0], pts)
            self.curves[channel] = pts
            self.duties.pop(channel, None)
        log.info("%s: curve stored in the cooler %s (max %d rpm)", channel, pts, max_rpm)

    def touch(self):
        """Called on every request from CoolerControl."""
        self.last_contact = time.monotonic()
        if self.fallback_active:
            with self.fan_lock:
                for ch, duty in self.duties.items():
                    self.led.set_fan_duty(FAN_CHANNELS[ch][0], duty)
                self.fallback_active = False
            log.warning("CoolerControl is back; fixed duties restored")

    def enter_fallback(self, why):
        with self.fan_lock:
            if self.fallback_active or not self.duties:
                return
            pts = hw_points(self.cfg.data.get("fallback_curve") or Config.DEFAULT["fallback_curve"])
            for ch in self.duties:
                self.led.set_fan_curve(FAN_CHANNELS[ch][0], pts)
            self.fallback_active = True
        log.warning("%s: safety curve %s stored for %s", why, pts, ", ".join(self.duties))

    def reset_fan(self, channel):
        with self.fan_lock:
            self.led.set_fan_internal(FAN_CHANNELS[channel][0])
            self.duties.pop(channel, None)
            self.curves.pop(channel, None)
        log.info("%s back to the cooler's internal curve", channel)

    def verify_fans(self):
        if self.fallback_active:
            return
        with self.fan_lock:
            managed = list(self.duties) + list(self.curves)
            if not managed:
                return
            idx = {FAN_CHANNELS[c][0]: c for c in managed}
            modes = self.led.read_fans(list(idx))
            for i, (mode, _) in modes.items():
                ch = idx[i]
                if ch in self.duties and mode & 0x0E != FAN_MODE_FIXED_DUTY:
                    log.info("%s left fixed-duty mode (0x%02x); re-applying %d%%", ch, mode, self.duties[ch])
                    self.led.set_fan_duty(i, self.duties[ch])
                elif ch in self.curves and mode & 0x0E != FAN_MODE_INTERNAL_CURVE:
                    log.info("%s left curve mode (0x%02x); re-storing curve", ch, mode)
                    self.led.set_fan_curve(i, self.curves[ch])

    def status(self):
        try:
            self.last_status = self.led.read_status()
        except Exception as e:
            log.warning("status read failed: %s", e)
        return self.last_status

    def temp_spec(self, mode):
        name = mode[1] if mode else None
        return self.cfg.data.get("temp_modes", {}).get(name) if name else None

    def update_temp_color(self, spec, force=False):
        prev = self.temp.level
        rgb, t = self.temp.color(spec)
        if force or self.temp.level != prev:
            self.apply(rgb, "CPU %.0f°C" % t)

    def read_modes(self):
        try:
            with open(MODES_PATH) as f:
                return json.load(f)
        except Exception as e:
            log.debug("modes.json unreadable: %s", e)
            return {}

    def read_active_mode(self):
        m = self.read_modes()
        uid = m.get("current_active_mode")
        if not uid:
            return None
        for mode in m.get("modes", []):
            if mode.get("uid") == uid:
                return (uid, mode.get("name"))
        return (uid, None)

    def led_device_uid(self):
        """CoolerControl's uid for this plugin's device (from the daemon's device name list)."""
        if getattr(self, "_led_uid", None):
            return self._led_uid
        try:
            with open(DAEMON_CONFIG_PATH, "rb") as f:
                devices = tomllib.load(f).get("devices", {})
            for uid, name in devices.items():
                if name == DEVICE_NAME:
                    self._led_uid = uid
                    return uid
        except Exception as e:
            log.debug("daemon config unreadable: %s", e)
        return None

    def mode_led_setting(self, mode_uid):
        """(rgb, brightness or None) stored in a CoolerControl Mode for this LED, or None."""
        led_uid = self.led_device_uid()
        for mode in self.read_modes().get("modes", []):
            if mode.get("uid") != mode_uid:
                continue
            for dev_uid, channels in (mode.get("all_device_settings") or {}).items():
                ch = channels.get(CHANNEL_ID) if isinstance(channels, dict) else None
                light = (ch or {}).get("lighting")
                if not light or light.get("mode") != LIGHTING_MODE or not light.get("colors"):
                    continue
                if led_uid and dev_uid != led_uid:
                    continue
                speed = light.get("speed")
                bright = int(str(speed).rstrip("%")) if speed else None
                return parse_color(light["colors"][0]), bright
        return None

    def brightness(self):
        try:
            return max(0, min(100, int(self.cfg.data.get("brightness", 100))))
        except (TypeError, ValueError):
            return 100

    def effective_mode(self):
        """Active mode; CoolerControl clears it whenever any device setting is changed by hand
        (including this LED), so a cleared mode keeps the last known one."""
        mode = self.read_active_mode()
        if mode is None and self.active_mode is not None:
            return self.active_mode
        if mode is None and self.cfg.data.get("last_mode"):
            return tuple(self.cfg.data["last_mode"])
        return mode

    def apply(self, rgb, why):
        b = self.brightness()
        out = [round(c * b / 100) for c in rgb]
        with self.state_lock:
            self.target = out
            self.base = list(rgb)
        log.info("applying %s at %d%% -> %s (%s)", hex_color(rgb), b, hex_color(out), why)
        self.led.set_static(out)

    def set_brightness(self, pct):
        pct = max(0, min(100, int(pct)))
        if pct != self.brightness():
            self.cfg.data["brightness"] = pct
            self.cfg.save()
            log.info("brightness set to %d%%", pct)
            return True
        return False

    def on_mode_change(self, mode):
        self.active_mode = mode
        name = mode[1] if mode else None
        if mode and list(mode) != self.cfg.data.get("last_mode"):
            self.cfg.data["last_mode"] = list(mode)
            self.cfg.save()
        self.temp.reset()
        stored = self.mode_led_setting(mode[0]) if mode else None
        if stored and stored[1] is not None:
            self.set_brightness(stored[1])
        spec = self.temp_spec(mode)
        if spec:
            log.info("mode '%s' follows CPU temperature", name)
            self.update_temp_color(spec, force=True)
        elif stored:
            self.apply(stored[0], f"color stored in mode '{name}'")
        elif name and name in self.cfg.data["mode_colors"]:
            self.apply(self.cfg.color_for_mode(name), f"fallback color for mode '{name}' (config.json)")
        elif self.target is None:
            self.apply(self.cfg.color_for_mode(None), "default")
        else:
            log.info("mode '%s' has no LED color; keeping current", name)

    def on_ui_color(self, rgb, brightness=None):
        """A Lighting request: the UI, a Mode being activated, or the daemon restoring settings."""
        changed = brightness is not None and self.set_brightness(brightness)
        mode = self.effective_mode()
        spec = self.temp_spec(mode)
        if spec:
            # colors come from the temperature levels; only brightness is taken from the request
            self.temp.reset()
            self.update_temp_color(spec, force=True)
            return
        if changed or list(rgb) != getattr(self, "base", None) or self.target is None:
            self.apply(rgb, "lighting request")

    def watch(self):
        last_verify = time.monotonic()
        while True:
            try:
                mode = self.effective_mode()
                if mode != self.active_mode or self.target is None:
                    self.on_mode_change(mode)
                elif self.temp_spec(mode):
                    self.update_temp_color(self.temp_spec(mode))
                if time.monotonic() - self.last_contact > WATCHDOG_S:
                    self.enter_fallback("no contact from CoolerControl for %ds" % WATCHDOG_S)
                if time.monotonic() - last_verify > VERIFY_EVERY_S:
                    last_verify = time.monotonic()
                    self.verify_fans()
                    if self.target is not None:
                        cur = self.led.read_current()
                        if cur != self.target:
                            log.info("LED is %s, expected %s; re-applying", hex_color(cur), hex_color(self.target))
                            self.led.set_static(self.target)
            except Exception as e:
                log.error("watch loop: %s", e)
            time.sleep(MODE_POLL_S)


class Service(svc_grpc.DeviceServiceServicer):
    def __init__(self, ctl):
        self.ctl = ctl

    def Health(self, request, context):
        self.ctl.touch()
        return health_pb2.HealthResponse(
            name=NAME, version=VERSION, status=health_pb2.HealthResponse.STATUS_OK,
            uptime_seconds=int(time.monotonic() - START),
        )

    def ListDevices(self, request, context):
        self.ctl.touch()
        modes = lighting_modes_pb2.LightingModes(lighting_mode=[
            lighting_modes_pb2.LightingModes.LightingMode(
                name=LIGHTING_MODE, frontend_name="Cor fixa", min_colors=1, max_colors=1,
                speed_enabled=True, backward_enabled=False,
            )
        ])
        channels = {CHANNEL_ID: channel_info_pb2.ChannelInfo(label="LED do bloco", lighting_modes=modes)}
        for ch, (_, label) in FAN_CHANNELS.items():
            channels[ch] = channel_info_pb2.ChannelInfo(
                label=label, speed_options=speed_options_pb2.SpeedOptions(
                    min_duty=0, max_duty=100, fixed_enabled=True,
                    extension=channel_extension_name_pb2.CHANNEL_EXTENSION_NAME_AUTO_HW_CURVE))
        channels[PUMP_CHANNEL] = channel_info_pb2.ChannelInfo(
            label="Bomba", speed_options=speed_options_pb2.SpeedOptions(min_duty=0, max_duty=100, fixed_enabled=False))
        info = device_info_pb2.DeviceInfo(
            channels=channels,
            temps={LIQUID_TEMP: temp_info_pb2.TempInfo(label="Líquido", number=1)},
            temp_min=20.0, temp_max=60.0,
            profile_min_length=2, profile_max_length=HW_PROFILE_POINTS,
            lighting_speeds=[f"{b}%" for b in BRIGHTNESS_STEPS],
            model="Corsair H100i (CoolIT, 4 fans + bomba)",
            driver_info=driver_info_pb2.DriverInfo(name=NAME, version=VERSION, locations=["1b1c:0c04"]),
        )
        dev = device_pb2.Device(id=DEVICE_ID, name=DEVICE_NAME, uid_info="1b1c:0c04-led", info=info)
        return list_devices_pb2.ListDevicesResponse(devices=[dev])

    def InitializeDevice(self, request, context):
        self.ctl.touch()
        return initialize_device_pb2.InitializeDeviceResponse()

    def Shutdown(self, request, context):
        try:
            self.ctl.enter_fallback("CoolerControl shutting down")
        except Exception as e:
            log.error("fallback on shutdown failed: %s", e)
        return shutdown_pb2.ShutdownResponse()

    def Status(self, request, context):
        self.ctl.touch()
        temp, rpms = self.ctl.status()
        out = []
        if temp is not None:
            out.append(mstatus_pb2.Status(id=LIQUID_TEMP, temp=round(temp, 2)))
        for ch, (idx, _) in FAN_CHANNELS.items():
            if idx in rpms:
                sp = mstatus_pb2.Status.FanSpeed(rpm=rpms[idx])
                if ch in self.ctl.duties:
                    sp.duty = float(self.ctl.duties[ch])
                out.append(mstatus_pb2.Status(id=ch, speed=sp))
        if PUMP_INDEX in rpms:
            out.append(mstatus_pb2.Status(id=PUMP_CHANNEL, speed=mstatus_pb2.Status.FanSpeed(rpm=rpms[PUMP_INDEX])))
        return status_pb2.StatusResponse(status=out)

    def EnableManualFanControl(self, request, context):
        return enable_manual_fan_control_pb2.EnableManualFanControlResponse()

    def FixedDuty(self, request, context):
        self.ctl.touch()
        if request.device_id != DEVICE_ID or request.channel_id not in FAN_CHANNELS:
            context.abort(grpc.StatusCode.NOT_FOUND, "unknown device/channel")
        try:
            self.ctl.set_fan(request.channel_id, request.duty)
        except Exception as e:
            context.abort(grpc.StatusCode.UNAVAILABLE, str(e))
        return fixed_duty_pb2.FixedDutyResponse()

    def SpeedProfile(self, request, context):
        self.ctl.touch()
        if request.device_id != DEVICE_ID or request.channel_id not in FAN_CHANNELS:
            context.abort(grpc.StatusCode.NOT_FOUND, "unknown device/channel")
        if request.HasField("temp_source_id") and request.temp_source_id not in ("", LIQUID_TEMP):
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "only the liquid temperature can drive a hardware curve")
        try:
            self.ctl.set_fan_curve(request.channel_id, [(p.temp, p.duty) for p in request.speed_profile])
        except Exception as e:
            context.abort(grpc.StatusCode.UNAVAILABLE, str(e))
        return speed_profile_pb2.SpeedProfileResponse()

    def ResetChannel(self, request, context):
        self.ctl.touch()
        try:
            if request.channel_id in FAN_CHANNELS:
                self.ctl.reset_fan(request.channel_id)
            else:
                # LED: go back to the active mode's color
                self.ctl.on_mode_change(self.ctl.effective_mode())
        except Exception as e:
            context.abort(grpc.StatusCode.UNAVAILABLE, str(e))
        return reset_channel_pb2.ResetChannelResponse()

    def Lighting(self, request, context):
        self.ctl.touch()
        if request.device_id != DEVICE_ID or request.channel_id != CHANNEL_ID:
            context.abort(grpc.StatusCode.NOT_FOUND, "unknown device/channel")
        s = request.setting
        if s.mode != LIGHTING_MODE or len(s.colors) < 1:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "only mode 'static' with 1 color")
        c = s.colors[0]
        try:
            bright = None
            if s.HasField("speed") and s.speed:
                bright = int(s.speed.strip().rstrip("%"))
            self.ctl.on_ui_color(parse_color([c.r, c.g, c.b]), bright)
        except Exception as e:
            context.abort(grpc.StatusCode.UNAVAILABLE, str(e))
        return lighting_pb2.LightingResponse()


def main():
    level = os.environ.get("CC_LOG", "INFO").upper()
    if "--debug" in sys.argv:
        level = "DEBUG"
    logging.basicConfig(level=getattr(logging, level, logging.INFO), format="%(levelname)s %(message)s")
    ctl = Controller()
    threading.Thread(target=ctl.watch, daemon=True, name="watch").start()

    if ADDRESS.startswith("/"):
        try:
            os.unlink(ADDRESS)
        except FileNotFoundError:
            pass
        bind = "unix:" + ADDRESS
    else:
        bind = ADDRESS
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    svc_grpc.add_DeviceServiceServicer_to_server(Service(ctl), server)
    server.add_insecure_port(bind)
    server.start()
    log.info("%s %s listening on %s", NAME, VERSION, bind)

    def on_term(signum, frame):
        try:
            ctl.enter_fallback("plugin stopping")
        except Exception as e:
            log.error("fallback on exit failed: %s", e)
        server.stop(1)
        sys.exit(0)

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    server.wait_for_termination()


if __name__ == "__main__":
    main()
