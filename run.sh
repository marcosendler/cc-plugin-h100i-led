#!/bin/sh
DIR="$(dirname "$(readlink -f "$0")")"
exec "$DIR/venv/bin/python" -I "$DIR/plugin.py" "$@"
