#!/usr/bin/env bash
# Start the control plane if it is not already running.
#
# This machine has no init: PID 1 is the agent server, so nothing starts the
# application when a paused sandbox is resumed. Whatever shell comes back first
# calls this, which is why it has to be safe to call often and quiet when the
# application is already up.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export OV_HOME="${OV_HOME:-$ROOT/.runtime/ov}"
PORT="${OV_PORT:-12000}"
LOG="$OV_HOME/autostart.log"

mkdir -p "$OV_HOME"

if curl -s -o /dev/null -m 2 "http://127.0.0.1:$PORT/api/health"; then
  exit 0
fi

echo "$(date -u +%FT%TZ) control plane is down, starting it" >>"$LOG"
cd "$ROOT" || exit 1
setsid env OV_HOME="$OV_HOME" ./deploy/sandbox.sh start >>"$LOG" 2>&1 &
exit 0
