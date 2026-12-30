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
# ffmpeg and ffprobe live beside the state: the image has none, and a bare PATH
# is what made every download finish as a zero byte file.
OV_BIN="$ROOT/.runtime/bin"
export PATH="$OV_HOME/bin:$OV_BIN:$VENV:$PATH"

running() {
  local pid
  pid="$(server_pid)"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null
}

server_pid() {
  # The pidfile is the fast path, but a copy made by hand, a `kill -9` or a
  # restart from another shell leaves it stale while the server keeps serving.
  # Trusting it alone made `stop` report "not running" with the port busy.
  if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    cat "$PIDFILE"
    return 0
  fi
  pgrep -f "python -m onionvault --port $OV_PORT" 2>/dev/null | head -1
}

start() {
  mkdir -p "$OV_HOME"
  # The cron keeper authenticates with a copy of this box's key. It is written
  # here, from a shell that has it, so a process the keeper starts can re-push a
  # rotated key on its own instead of waiting for someone to notice.
  if [[ -n "${OPENHANDS_API_KEY:-}" ]]; then
    printf '%s' "$OPENHANDS_API_KEY" >"$OV_HOME/openhhands_key"
    chmod 600 "$OV_HOME/openhhands_key" 2>/dev/null || true
  fi
  if ! running && port_open; then
    echo "port $OV_PORT is held by another process; stop it first" >&2
    return 1
  fi
  if running; then
    echo "already running (pid $(server_pid))"
    server_pid >"$PIDFILE"
    start_watchdog
    return 0
  fi
  # setsid puts the server in its own session so a tool killing this shell does
  # not take the pipeline down; the inner shell records its pid and execs Python,
  # so the pidfile names the server itself.
  # Cloudflare only accepts the renderer when it runs on the console display with
  # the saved profile, so the pipeline inherits that DISPLAY when Xvfb is up.
  local display_env=""
  [[ -S /tmp/.X11-unix/X99 ]] && display_env="DISPLAY=:99"
  ( cd "$ROOT" && OV_HOME="$OV_HOME" OV_PORT="$OV_PORT" env $display_env setsid bash -c \
      'echo $$ >"$1"; shift; exec "$@"' _ "$PIDFILE" "$VENV/python" -m onionvault --port "$OV_PORT" \
      </dev/null >>"$LOG" 2>&1 & )
  sleep 3
  if ! running; then
    echo "failed to start; last lines of $LOG:" >&2
    tail -20 "$LOG" >&2
    return 1
  fi
  echo "started pid $(cat "$PIDFILE") on port $OV_PORT"
  start_watchdog
}

WATCHDOG_PID="$OV_HOME/watchdog.pid"

watchdog_running() {
  [[ -f "$WATCHDOG_PID" ]] && kill -0 "$(cat "$WATCHDOG_PID")" 2>/dev/null
}

loop_watchdogs() {
  # Whatever the pidfile says, the truth is in the process table: a loop left by
  # an earlier run kept the pidfile stale and a restart added another one.
  pgrep -f "deploy/watchdog.sh --loop" 2>/dev/null | wc -l
}

start_watchdog() {
  # The image has no cron daemon, so the check runs as its own detached loop and
  # brings back the server, the node and the console after a kill or a reboot.
  watchdog_running && return 0
  [[ "$(loop_watchdogs)" -gt 0 ]] && return 0
  # </dev/null and a closed stdout: the loop outlives this shell, and a child
  # holding the terminal's pipe is what makes a restart look hung.
  ( OV_HOME="$OV_HOME" OV_PORT="$OV_PORT" setsid bash -c \
      'echo $$ >"$1"; shift; exec "$@"' _ "$WATCHDOG_PID" "$ROOT/deploy/watchdog.sh" --loop 120 \
      </dev/null >>"$OV_HOME/watchdog.log" 2>&1 & )
  sleep 1
  watchdog_running && echo "watchdog up (pid $(cat "$WATCHDOG_PID"))"
}

stop_watchdog() {
  # The loop starts whatever is down, so a deliberate stop has to go first or
  # the next check brings the control plane straight back up.
  local pid
  pid="$(_pid_of_file "$WATCHDOG_PID")"
  if [[ -n "$pid" ]]; then
    kill "$pid" 2>/dev/null
    for _ in $(seq 1 10); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.3
    done
    kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null
    echo "watchdog stopped (pid $pid)"
  fi
  rm -f "$WATCHDOG_PID"
}

_pid_of_file() {
  local file="$1" pid
  [[ -f "$file" ]] || return 0
  pid="$(cat "$file" 2>/dev/null || true)"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null && printf '%s' "$pid"
}

port_open() {
  (exec 3<>"/dev/tcp/127.0.0.1/$OV_PORT") 2>/dev/null
}

stop() {
  stop_watchdog
  if ! running; then
    echo "not running"
    rm -f "$PIDFILE"
    return 0
  fi
  local pid
  pid="$(server_pid)"
  [[ -n "$pid" ]] || pid="$(cat "$PIDFILE" 2>/dev/null || echo "")"
  # setsid made the server a process-group leader, so the group kill also takes
  # the ffmpeg and yt-dlp children a hard stop would otherwise leave behind.
  kill -TERM -"$pid" 2>/dev/null || kill "$pid" 2>/dev/null
  for _ in $(seq 1 40); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -KILL -"$pid" 2>/dev/null || kill -9 "$pid" 2>/dev/null
    sleep 1
  fi
  # A restart that starts before the old socket is closed fails with
  # "address already in use" and looks like a code bug.
  for _ in $(seq 1 20); do
    port_open || break
    sleep 0.5
  done
  rm -f "$PIDFILE"
  echo "stopped pid $pid"
}

status() {
  local code
  code="$(curl -s -o /tmp/ov-health.$$ -w '%{http_code}' -m 10 "http://127.0.0.1:$OV_PORT/api/health" || true)"
  echo "health $code: $(cat /tmp/ov-health.$$ 2>/dev/null)"
  rm -f /tmp/ov-health.$$
  local pid
  pid="$(server_pid)"
  if [[ -n "$pid" ]]; then echo "pid $pid"; else echo "process not tracked by $PIDFILE"; fi
  if watchdog_running; then echo "watchdog pid $(cat "$WATCHDOG_PID")"; else echo "watchdog not running"; fi
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  *) echo "usage: $0 {start|stop|restart|status}" >&2; exit 2 ;;
esac
