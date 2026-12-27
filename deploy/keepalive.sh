#!/usr/bin/env bash
# Keep the sandbox awake and serving from a machine that never sleeps.
#
#   deploy/keepalive.sh            one check, fix what is down, log it
#   deploy/keepalive.sh --loop 60  keep doing that, forever
#
# Run this on the VPS, not on the sandbox: a paused sandbox cannot resume
# itself. Each run:
#   1. probes the public health URL (that alone is what keeps the run counted
#      as active),
#   2. asks the cloud API what state the sandbox is in, and resumes it when it
#      has been paused,
#   3. if the sandbox is up but the control plane is not, starts it through the
#      sandbox's own agent server.
#
# Credentials: OPENHANDS_CLOUD_API_KEY (or OV_CLOUD_KEY_FILE) is the only secret
# needed; the per-conversation session key is fetched fresh each run.
set -uo pipefail

CLOUD="${OV_CLOUD:-https://app.all-hands.dev}"
CONVERSATION="${OV_CONVERSATION_ID:-da4feef4b87d4d6b9aa00a02cfd4501f}"
PUBLIC="${OV_PUBLIC_URL:-https://work-1-cxvtuzusossxwctg.prod-runtime.all-hands.dev}"
START_CMD="${OV_START_CMD:-cd /workspace/project && OV_HOME=/workspace/project/.runtime/ov ./deploy/sandbox.sh start}"
LOG="${OV_KEEPALIVE_LOG:-/var/log/ov-keepalive.log}"
TOUCH="${OV_TOUCH:-1}"

if [[ "${1:-}" == "--loop" ]]; then
  interval="${2:-60}"
  while true; do
    "$0" || true
    sleep "$interval"
  done
fi

say() {
  printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$LOG" 2>/dev/null || printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"
  if [[ -f "$LOG" ]] && [[ $(wc -l <"$LOG") -gt 5000 ]]; then
    tail -1000 "$LOG" >"$LOG.tmp" && mv "$LOG.tmp" "$LOG"
  fi
}

key() {
  if [[ -n "${OPENHANDS_CLOUD_API_KEY:-}" ]]; then
    printf '%s' "$OPENHANDS_CLOUD_API_KEY"
  elif [[ -n "${OPENHANDS_API_KEY:-}" ]]; then
    printf '%s' "$OPENHANDS_API_KEY"
  else
    cat "${OV_CLOUD_KEY_FILE:-/etc/ov/cloud.key}" 2>/dev/null
  fi
}

health() {
  local code
  code=$(curl -s -o /dev/null -m 8 -w '%{http_code}' "$PUBLIC/api/health" 2>/dev/null)
  [[ "$code" == "200" ]]
}

record() {
  curl -s -m 20 "$CLOUD/api/v1/app-conversations?ids=$CONVERSATION" \
    -H "Authorization: Bearer $(key)" 2>/dev/null
}

# Pulls one field out of the conversation JSON without needing jq on the box.
field() {
  python3 -c 'import json,sys
try:
    item = json.load(sys.stdin)[0]
except Exception:
    sys.exit(3)
print(item.get(sys.argv[1]) or "")' "$1" 2>/dev/null
}

bounce_app() {
  # The sandbox is running but the control plane inside it is not. The agent
  # server lets this box run one command inside it, which is all a start needs.
  local session agent
  session=$(printf '%s' "$JSON" | field session_api_key)
  agent=$(printf '%s' "$JSON" | field conversation_url)
  agent="${agent%%/api/conversations*}"
  [[ -n "$session" && -n "$agent" ]] || { say "no session key for the sandbox"; return 1; }
  local body
  body=$(printf '{"command":%s,"timeout":180}' "$(python3 -c 'import json,sys;print(json.dumps(sys.argv[1]))' "$START_CMD")")
  local out
  out=$(curl -s -m 200 -X POST "$agent/api/bash/execute_bash_command" \
      -H "X-Session-API-Key: $session" -H 'Content-Type: application/json' -d "$body" 2>/dev/null)
  if printf '%s' "$out" | grep -q '"exit_code": *0'; then
    say "started the control plane inside the sandbox"
    return 0
  fi
  say "could not start the control plane: $(printf '%s' "$out" | head -c 200)"
  return 1
}

touch_sandbox() {
  # A probe with no session behind it may not count as activity; running one
  # trivial command does, and it is what the open chat tab used to do.
  local session agent
  session=$(printf '%s' "$JSON" | field session_api_key)
  agent=$(printf '%s' "$JSON" | field conversation_url)
  agent="${agent%%/api/conversations*}"
  [[ -n "$session" && -n "$agent" ]] || return 0
  curl -s -o /dev/null -m 30 -X POST "$agent/api/bash/execute_bash_command" \
    -H "X-Session-API-Key: $session" -H 'Content-Type: application/json' \
    -d '{"command":"true","timeout":10}' 2>/dev/null
}

JSON="$(record)"
if [[ -z "$JSON" ]]; then
  say "cloud API did not answer; cannot check the sandbox state"
  exit 1
fi

STATE=$(printf '%s' "$JSON" | field sandbox_status)
SANDBOX=$(printf '%s' "$JSON" | field sandbox_id)
EXEC=$(printf '%s' "$JSON" | field execution_status)

if health; then
  say "ok (sandbox $STATE, conversation $EXEC)"
  [[ "$TOUCH" == "1" ]] && touch_sandbox
  exit 0
fi

say "health probe failed (sandbox $STATE, conversation $EXEC)"

if [[ "$STATE" != "RUNNING" ]]; then
  curl -s -o /dev/null -m 60 -X POST "$CLOUD/api/v1/sandboxes/$SANDBOX/resume" \
    -H "Authorization: Bearer $(key)" 2>/dev/null
  say "asked the cloud to resume sandbox $SANDBOX"
  for _ in $(seq 1 30); do
    sleep 5
    if health; then
      say "sandbox resumed and serving"
      exit 0
    fi
  done
  say "sandbox did not come back within 150s"
fi

# Either it never paused or the resume alone was not enough: the app itself is
# down inside a live sandbox.
JSON="$(record)"
bounce_app || exit 1
for _ in $(seq 1 24); do
  sleep 5
  if health; then
    say "control plane answers again"
    exit 0
  fi
done
say "control plane still down after the restart"
exit 1
