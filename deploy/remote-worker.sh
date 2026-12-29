#!/usr/bin/env bash
# Run the compiled worker as a node of this control plane.
#
#   deploy/remote-worker.sh start     build ./worker (Go) and keep it running
#   deploy/remote-worker.sh stop
#   deploy/remote-worker.sh status    health of the node as the control plane sees it
#
# The same script works on a VPS: copy the repo, set OV_CONTROL to the public
# base URL and OV_WORKER_TOKEN to the box's token, and start it here. The node
# appears in the dashboard's VPS panel by its -node name, so a remote worker that
# stops checking in is visible instead of silently missing.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export OV_HOME="${OV_HOME:-$ROOT/.runtime/ov}"
export OV_CONTROL="${OV_CONTROL:-http://127.0.0.1:12000}"
export OV_NODE="${OV_NODE:-$(hostname -s 2>/dev/null || echo go-worker)}"
export OV_WORKER_DIR="${OV_WORKER_DIR:-/tmp/ov-worker}"
BIN="${OV_WORKER_BIN:-$OV_HOME/bin/ovworker}"
PIDFILE="$OV_HOME/worker.pid"
LOG="$OV_HOME/worker.log"
GO="${GO:-/workspace/.tools/go/bin/go}"

token() {
  if [[ -n "${OV_WORKER_TOKEN:-}" ]]; then
    printf '%s' "$OV_WORKER_TOKEN"
  else
    cat "$OV_HOME/worker_token"
  fi
}

build() {
  mkdir -p "$(dirname "$BIN")"
  ( cd "$ROOT/worker" && GOCACHE="${GOCACHE:-/tmp/gocache}" "$GO" build -o "$BIN" . ) || return 1
  echo "built $BIN"
}

# A killed worker whose parent never waited leaves a zombie: kill -0 still
# succeeds and the node looks healthy while nothing is claiming work.
running() {
  local pid state
  [[ -f "$PIDFILE" ]] || return 1
  pid=$(cat "$PIDFILE" 2>/dev/null) || return 1
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null || return 1
  state=$(awk '{print $3}' "/proc/$pid/stat" 2>/dev/null)
  [[ "$state" != "Z" ]]
}

start() {
  if running; then
    echo "worker already running (pid $(cat "$PIDFILE"))"
    return 0
  fi
  [[ -x "$BIN" ]] || build || return 1
  mkdir -p "$OV_HOME" "$OV_WORKER_DIR"
  # One long-lived process rather than a respawn loop: the worker sleeps when the
  # queue is dry, and a supervisor restarting it in a tight loop would only
  # spam the dashboard with node churn.
  ( setsid bash -c 'echo $$ >"$1"; shift; exec "$@"' _ "$PIDFILE" \
      env OV_CONTROL="$OV_CONTROL" OV_NODE="$OV_NODE" OV_WORKER_DIR="$OV_WORKER_DIR" \
      OV_WORKER_TOKEN="$(token)" "$BIN" -node "$OV_NODE" -dir "$OV_WORKER_DIR" \
      >>"$LOG" 2>&1 & )
  sleep 3
  running || { echo "worker failed to start; tail of $LOG:" >&2; tail -20 "$LOG" >&2; return 1; }
  echo "worker $OV_NODE up (pid $(cat "$PIDFILE")), control $OV_CONTROL"
}

stop() {
  if running; then
    kill "$(cat "$PIDFILE")" 2>/dev/null
    echo "stopped worker $(cat "$PIDFILE")"
  else
    echo "worker not running"
  fi
  rm -f "$PIDFILE"
}

status() {
  local url="$OV_CONTROL/api/worker/nodes" body
  echo "node $OV_NODE -> $OV_CONTROL"
  body=$(curl -s -m 10 -H "x-worker-token: $(token)" "$url")
  echo "$body"
  # Saying "up" whatever came back left the watchdog blind: the node could be
  # gone for hours and every check still looked like a success.
  printf '%s' "$body" | "$ROOT/.venv/bin/python" - "$OV_NODE" <<'EOF'
import json, sys
node = sys.argv[1]
try:
    rows = json.load(sys.stdin).get("nodes", [])
except Exception:
    sys.exit(1)
for row in rows:
    if row.get("name") == node:
        sys.exit(0 if row.get("alive") else 1)
sys.exit(1)
EOF
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  build) build ;;
  *) echo "usage: $0 {start|stop|restart|status|build}" >&2; exit 2 ;;
esac
