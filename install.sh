#!/bin/sh
# Install the plugin into CoolerControl. Run with sudo.
set -eu
SRC="$(dirname "$(readlink -f "$0")")"
DST=/var/lib/coolercontrol/plugins/h100i_led
mkdir -p "$DST"
cp -r "$SRC/plugin.py" "$SRC/run.sh" "$SRC/manifest.toml" "$SRC/gen" "$DST/"
chmod 755 "$DST/run.sh"
[ -d "$DST/venv" ] || python3 -m venv --system-site-packages "$DST/venv"
"$DST/venv/bin/pip" install -q --disable-pip-version-check grpcio protobuf
chown -R root:root "$DST"
systemctl restart coolercontrold
echo "installed to $DST"
