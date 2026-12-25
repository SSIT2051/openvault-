#!/usr/bin/env bash
# Start the control plane. Everything (DB, media, logs, token) lives under OV_HOME.
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
export OV_HOME="${OV_HOME:-$HERE/.runtime/ov}"
export OV_PORT="${OV_PORT:-12000}"
mkdir -p "$OV_HOME/media" "$OV_HOME/logs"

cd "$HERE"
exec "${PYTHON:-$HERE/.venv/bin/python}" -m onionvault --port "$OV_PORT" "$@"
