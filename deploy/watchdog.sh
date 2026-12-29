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
  #
  # One loop only: a restart used to leave the old loop running beside the new
  # one, and every extra loop restarted the server again, so three watchdogs cut
  # each other's downloads short and each restart could start another.
  LOCK="$OV_HOME/watchdog.lock"
  if ! mkdir "$LOCK" 2>/dev/null; then
    holder="$(cat "$LOCK/pid" 2>/dev/null || true)"
    if [[ -n "$holder" ]] && kill -0 "$holder" 2>/dev/null; then
      exit 0
    fi
    rm -rf "$LOCK"
    mkdir "$LOCK" 2>/dev/null || exit 0
  fi
  echo $$ >"$LOCK/pid"
  trap 'rm -rf "$LOCK"' EXIT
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

wait_for_health() {
  # A cold start replays the schema and the pipeline; give it a moment.
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    sleep 3
    health && return 0
  done
  return 1
}

if ! health; then
  # Start, never restart: a restart here killed a server that was only slow to
  # boot, and the next check found it down again, so the box never settled.
  say "control plane is down, starting it"
  "$HERE/sandbox.sh" start >>"$LOG" 2>&1
  if ! wait_for_health; then
    # Alive but not answering is a hang, and only a restart clears one.
    if "$HERE/sandbox.sh" status >/dev/null 2>&1; then
      say "control plane is up but not answering; restarting it"
      "$HERE/sandbox.sh" restart >>"$LOG" 2>&1
      wait_for_health || true
    fi
  fi
  health && say "control plane is back" || say "control plane did not come back"
fi

# The compiled Go worker belongs to a box that does nothing else: it downloads
# into /tmp/ov-worker, which on the sandbox is the same 25 GiB disk the storage
# budget is meant to protect, and the Python pipeline already crawls, downloads
# and uploads here. Restarting it as "sandbox-self" only put a second claimer on
# the queue with no cap of its own, so it stays off unless asked for.
if [[ "${OV_SELF_WORKER:-0}" == "1" ]] && ! "$HERE/remote-worker.sh" status >/dev/null 2>&1; then
  say "self worker is down, starting it"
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
