#!/usr/bin/env bash
# Start, stop, restart or inspect the OnionVault control plane on this box.
#
#   deploy/sandbox.sh start     keep serving on $OV_PORT (default 12000)
#   deploy/sandbox.sh stop      stop the process and its child loops
#   deploy/sandbox.sh restart   stop, then start again (the safe reload)
#   deploy/sandbox.sh status    print the health line and the pid
#
# The process is started detached with its log in $OV_HOME/server.log, so a
# restart keeps the crawl/download/upload loops going with the new code.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export OV_HOME="${OV_HOME:-$ROOT/.runtime/ov}"
export OV_PORT="${OV_PORT:-12000}"
PIDFILE="$OV_HOME/server.pid"
LOG="$OV_HOME/server.log"
VENV="$ROOT/.venv/bin"

running() {
  [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null
}

start() {
  mkdir -p "$OV_HOME"
  if running; then
    echo "already running (pid $(cat "$PIDFILE"))"
    return 0
  fi
  # setsid puts the server in its own session so a tool killing this shell does
  # not take the pipeline down; the inner shell records its pid and execs Python,
  # so the pidfile names the server itself.
  ( cd "$ROOT" && OV_HOME="$OV_HOME" OV_PORT="$OV_PORT" setsid bash -c \
      'echo $$ >"$1"; shift; exec "$@"' _ "$PIDFILE" "$VENV/python" -m onionvault --port "$OV_PORT" \
      >>"$LOG" 2>&1 & )
  sleep 3
  if ! running; then
    echo "failed to start; last lines of $LOG:" >&2
    tail -20 "$LOG" >&2
    return 1
  fi
  echo "started pid $(cat "$PIDFILE") on port $OV_PORT"
}

stop() {
  if ! running; then
    echo "not running"
    rm -f "$PIDFILE"
    return 0
  fi
  local pid
  pid="$(cat "$PIDFILE")"
  kill "$pid" 2>/dev/null
  for _ in $(seq 1 40); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null
  rm -f "$PIDFILE"
  echo "stopped pid $pid"
}

status() {
  local code
  code="$(curl -s -o /tmp/ov-health.$$ -w '%{http_code}' -m 10 "http://127.0.0.1:$OV_PORT/api/health" || true)"
  echo "health $code: $(cat /tmp/ov-health.$$ 2>/dev/null)"
  rm -f /tmp/ov-health.$$
  if running; then echo "pid $(cat "$PIDFILE")"; else echo "process not tracked by $PIDFILE"; fi
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  *) echo "usage: $0 {start|stop|restart|status}" >&2; exit 2 ;;
esac
