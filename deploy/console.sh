#!/usr/bin/env bash
# Bring up a browser console for this machine: Xvfb + x11vnc + noVNC.
#
#   deploy/console.sh start     display :99, VNC on 127.0.0.1:5900
#   deploy/console.sh stop
#   deploy/console.sh status
#
# noVNC itself is served by the control plane at /console (it proxies the
# WebSocket to 5900), so the console lives on the same public origin as the API
# and behind the dashboard login. The VNC server listens on loopback only: the
# proxy is the front door.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export OV_HOME="${OV_HOME:-$ROOT/.runtime/ov}"
CLIENT_DIR="$OV_HOME/novnc"
DISPLAY_NUM="${OV_DISPLAY:-:99}"
VNC_PORT="${OV_VNC_PORT:-5900}"
NOVNC_VERSION="${NOVNC_VERSION:-1.5.0}"
PIDS="$OV_HOME/console.pids"
LOG="$OV_HOME/console.log"

require() {
  command -v "$1" >/dev/null 2>&1 && return 0
  # The image resets /usr on a refresh, so the console has to be able to put its
  # own packages back instead of asking a person to notice.
  local sudo=""
  [[ "$(id -u)" == "0" ]] || sudo="sudo"
  local pkg
  case "$1" in
    Xvfb) pkg=xvfb ;;
    x11vnc) pkg=x11vnc ;;
    *) pkg="$1" ;;
  esac
  echo "installing $pkg for the console"
  { $sudo apt-get update -qq && $sudo apt-get install -y "$pkg"; } >/dev/null 2>&1
  command -v "$1" >/dev/null 2>&1 || { echo "missing $1: apt-get install -y xvfb x11vnc" >&2; return 1; }
}

ensure_client() {
  [[ -f "$CLIENT_DIR/vnc.html" ]] && return 0
  echo "fetching noVNC $NOVNC_VERSION into $CLIENT_DIR"
  local tmp
  tmp="$(mktemp -d)"
  if ! curl -fsSL -o "$tmp/novnc.tgz" \
    "https://github.com/novnc/noVNC/archive/refs/tags/v${NOVNC_VERSION}.tar.gz"; then
    echo "could not download noVNC" >&2
    rm -rf "$tmp"
    return 1
  fi
  tar -C "$tmp" -xzf "$tmp/novnc.tgz"
  mkdir -p "$CLIENT_DIR"
  # Only the client app is needed; docs, tests and the CI config are dropped.
  cp -R "$tmp"/noVNC-*/{vnc.html,vnc_lite.html,app,core,vendor} "$CLIENT_DIR"/
  cp "$tmp"/noVNC-*/package.json "$CLIENT_DIR"/ 2>/dev/null || true
  rm -rf "$tmp"
  [[ -f "$CLIENT_DIR/vnc.html" ]]
}

running() {
  [[ -f "$PIDS" ]] && while read -r pid; do
    [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null && return 0
  done <"$PIDS"
  return 1
}

start() {
  mkdir -p "$OV_HOME"
  if running; then
    echo "console already running ($(tr '\n' ' ' <"$PIDS"))"
    return 0
  fi
  require Xvfb || return 1
  require x11vnc || return 1
  ensure_client || return 1
  : >"$PIDS"
  # A fresh display each time: a stale lock from a killed server blocks Xvfb.
  rm -f "/tmp/.X${DISPLAY_NUM#:}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM#:}" 2>/dev/null
  nohup Xvfb "$DISPLAY_NUM" -screen 0 1280x800x24 -nolisten tcp >>"$LOG" 2>&1 &
  echo $! >>"$PIDS"
  sleep 1
  DISPLAY="$DISPLAY_NUM" nohup x11vnc -display "$DISPLAY_NUM" -rfbport "$VNC_PORT" \
    -localhost -forever -shared -nopw -quiet -noxdamage >>"$LOG" 2>&1 &
  echo $! >>"$PIDS"
  sleep 2
  if ! running; then
    echo "console failed to start; tail of $LOG:" >&2
    tail -20 "$LOG" >&2
    return 1
  fi
  echo "console up on $DISPLAY_NUM, VNC 127.0.0.1:$VNC_PORT, client in $CLIENT_DIR"
}

stop() {
  if [[ -f "$PIDS" ]]; then
    while read -r pid; do
      [[ -n "$pid" ]] && kill "$pid" 2>/dev/null
    done <"$PIDS"
    rm -f "$PIDS"
  fi
  pkill -f "x11vnc -display $DISPLAY_NUM" 2>/dev/null
  pkill -f "Xvfb $DISPLAY_NUM" 2>/dev/null
  echo "console stopped"
}

status() {
  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' -m 8 "http://127.0.0.1:${OV_PORT:-12000}/console/vnc.html" || true)"
  echo "client page /console/vnc.html -> HTTP ${code:-none}"
  if running; then echo "pids $(tr '\n' ' ' <"$PIDS")"; else echo "not running"; fi
  (exec 3<>"/dev/tcp/127.0.0.1/$VNC_PORT") 2>/dev/null && echo "vnc 127.0.0.1:$VNC_PORT open" || echo "vnc 127.0.0.1:$VNC_PORT closed"
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  *) echo "usage: $0 {start|stop|restart|status}" >&2; exit 2 ;;
esac
