#!/usr/bin/env bash
# A visible browser on a headless box: Xvfb + x11vnc + noVNC + a kiosk browser.
#
#   deploy/vps-console.sh start [url]   default url is $OV_CONSOLE_URL
#   deploy/vps-console.sh stop
#   deploy/vps-console.sh status
#
# The point is a page that must stay loaded on a machine nobody sits in front of
# (a chat window that keeps a workspace awake, a dashboard, a captcha-gated
# player). The browser profile lives in $OV_HOME/browser-profile so a login
# survives a restart of this script.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export OV_HOME="${OV_HOME:-$ROOT/.runtime/ov}"
DISPLAY_NUM="${OV_DISPLAY:-:99}"
VNC_PORT="${OV_VNC_PORT:-5900}"
WEB_PORT="${OV_CONSOLE_WEB_PORT:-6080}"
PROFILE="$OV_HOME/browser-profile"
LOG="$OV_HOME/console.log"
BROWSER_PID="$OV_HOME/browser.pid"

default_url() {
  printf '%s' "${OV_CONSOLE_URL:-about:blank}"
}

as_root() {
  [[ "$(id -u)" == "0" ]] && "$@" || sudo "$@"
}

install_pkgs() {
  local missing=()
  command -v Xvfb >/dev/null 2>&1 || missing+=(xvfb)
  command -v x11vnc >/dev/null 2>&1 || missing+=(x11vnc)
  command -v websockify >/dev/null 2>&1 || missing+=(websockify)
  if ! command -v chromium >/dev/null 2>&1 \
    && ! command -v chromium-browser >/dev/null 2>&1 \
    && ! command -v google-chrome >/dev/null 2>&1; then
    missing+=(chromium)
  fi
  [[ ${#missing[@]} -eq 0 ]] && return 0
  echo "installing: ${missing[*]}"
  # The Altare image refresh resets /usr, so this has to be able to repair
  # itself rather than wait for a person to notice the desktop is gone.
  as_root apt-get update -qq || return 1
  DEBIAN_FRONTEND=noninteractive as_root apt-get install -y "${missing[@]}" || return 1
}

browser_bin() {
  for name in chromium chromium-browser google-chrome; do
    command -v "$name" >/dev/null 2>&1 && { printf '%s' "$name"; return 0; }
  done
  return 1
}

running_browser() {
  [[ -f "$BROWSER_PID" ]] && kill -0 "$(cat "$BROWSER_PID")" 2>/dev/null
}

start() {
  local url="${1:-$(default_url)}"
  mkdir -p "$OV_HOME" "$PROFILE"
  install_pkgs || { echo "could not install the console packages" >&2; return 1; }
  OV_DISPLAY="$DISPLAY_NUM" OV_VNC_PORT="$VNC_PORT" OV_HOME="$OV_HOME" \
    "$ROOT/deploy/console.sh" start || return 1

  local bin
  bin="$(browser_bin)" || { echo "no chromium on PATH" >&2; return 1; }
  if running_browser; then
    echo "browser already running (pid $(cat "$BROWSER_PID"))"
  else
    # --kiosk keeps the page full screen and stops the "restore pages?" bubble,
    # which otherwise parks a crash dialog over the page after every restart.
    DISPLAY="$DISPLAY_NUM" nohup "$bin" \
      --no-first-run --no-default-browser-check --disable-gpu --disable-dev-shm-usage \
      --kiosk --user-data-dir="$PROFILE" --app="$url" \
      >>"$LOG" 2>&1 &
    echo $! >"$BROWSER_PID"
    sleep 4
    running_browser || { echo "browser exited; tail of $LOG:" >&2; tail -15 "$LOG" >&2; return 1; }
  fi

  # noVNC over the plain web port, so any browser can look at this screen
  # without a VNC client. Bound to all interfaces: this machine is the one that
  # holds the session, and the port is the access control question, not the bind.
  if ! (exec 3<>"/dev/tcp/127.0.0.1/$WEB_PORT") 2>/dev/null; then
    nohup websockify --web "$OV_HOME/novnc" "$WEB_PORT" "127.0.0.1:$VNC_PORT" \
      >>"$LOG" 2>&1 &
    echo $! >>"$OV_HOME/console.pids"
    sleep 2
  fi
  echo "console up: display $DISPLAY_NUM, vnc 127.0.0.1:$VNC_PORT, web :$WEB_PORT (vnc.html), url $url"
}

stop() {
  if running_browser; then
    kill "$(cat "$BROWSER_PID")" 2>/dev/null
    rm -f "$BROWSER_PID"
  fi
  pkill -f "websockify --web $OV_HOME/novnc" 2>/dev/null
  OV_DISPLAY="$DISPLAY_NUM" OV_VNC_PORT="$VNC_PORT" OV_HOME="$OV_HOME" \
    "$ROOT/deploy/console.sh" stop
}

status() {
  OV_DISPLAY="$DISPLAY_NUM" OV_VNC_PORT="$VNC_PORT" OV_HOME="$OV_HOME" \
    "$ROOT/deploy/console.sh" status
  running_browser && echo "browser pid $(cat "$BROWSER_PID")" || echo "browser not running"
  (exec 3<>"/dev/tcp/127.0.0.1/$WEB_PORT") 2>/dev/null \
    && echo "web console :$WEB_PORT open" || echo "web console :$WEB_PORT closed"
}

case "${1:-status}" in
  start) shift || true; start "${1:-}" ;;
  stop) stop ;;
  restart) stop; shift || true; start "${1:-}" ;;
  status) status ;;
  *) echo "usage: $0 {start [url]|stop|restart [url]|status}" >&2; exit 2 ;;
esac
