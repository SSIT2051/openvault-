#!/usr/bin/env bash
# Keep the three long-lived pieces alive: control plane, browser console, node.
#
#   deploy/watchdog.sh            one check; start whatever is down
#   deploy/watchdog.sh --loop 120 check every two minutes, forever
#
# It only ever starts things, so running it while everything is healthy costs
# one HTTP probe and one socket connect.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
export OV_HOME="${OV_HOME:-$ROOT/.runtime/ov}"
PORT="${OV_PORT:-12000}"
LOG="$OV_HOME/watchdog.log"

mkdir -p "$OV_HOME"

if [[ "${1:-}" == "--loop" ]]; then
  # No cron daemon on the sandbox image, so the check runs as its own process.
  # It only ever starts things, never stops them.
  interval="${2:-120}"
  while true; do
    "$0" >/dev/null 2>&1 || true
    sleep "$interval"
  done
fi
say() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$LOG"; }

health() {
  curl -fsS -m 8 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1
}

if ! health; then
  say "control plane is down, restarting"
  "$HERE/sandbox.sh" restart >>"$LOG" 2>&1
  # A cold start replays the schema and the pipeline; give it a moment.
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 3
    health && break
  done
  health && say "control plane is back" || say "control plane did not come back"
fi

if ! "$HERE/remote-worker.sh" status >/dev/null 2>&1; then
  say "worker is down, starting it"
  "$HERE/remote-worker.sh" start >>"$LOG" 2>&1
fi

vnc_open() {
  # `ss` is not installed on every image, and the console is the one piece a
  # missing tool would keep "restarting" forever.
  "$ROOT/.venv/bin/python" - <<'EOF' 2>/dev/null
import socket, sys
sock = socket.socket()
sock.settimeout(2)
sys.exit(0 if sock.connect_ex(("127.0.0.1", 5900)) == 0 else 1)
EOF
}

if ! vnc_open; then
  say "console VNC port is closed, starting the console"
  "$HERE/console.sh" start >>"$LOG" 2>&1
fi

# Deeper than "is it up": the database file, the disk, the queue and the nodes.
# It repairs only what is safe to repeat, and writes its own timeline.
"$ROOT/.venv/bin/python" -m onionvault.doctor --quiet >>"$LOG" 2>&1 || \
  say "doctor reported a fault (see $OV_HOME/doctor.log)"

# The log is only interesting when something happened; keep it small.
if [[ -f "$LOG" ]] && [[ $(wc -l <"$LOG") -gt 2000 ]]; then
  tail -500 "$LOG" >"$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi
