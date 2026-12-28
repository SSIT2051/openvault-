#!/usr/bin/env bash
# One compact line about the pipeline, for watching it without reading logs.
#
#   deploy/backend-status.sh          print the line
#   while sleep 300; do deploy/backend-status.sh; done
#
# Everything here is local: the health probe, the database and the pid. The
# keeper's own state lives in Cloudflare and is checked from there, not here.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export OV_HOME="${OV_HOME:-$ROOT/.runtime/ov}"
PORT="${OV_PORT:-12000}"

code="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:$PORT/api/health" || true)"
pid="$(cat "$OV_HOME/server.pid" 2>/dev/null || true)"
uptime_s=""
if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
  uptime_s="$(ps -o etimes= -p "$pid" 2>/dev/null | tr -d ' ')"
fi
restarts="$(grep -c "control plane is down" "$OV_HOME/autostart.log" 2>/dev/null || echo 0)"
disk="$(df -B1 --output=used,size / | tail -1 | awk '{printf "%.1f/%.0fG", $1/1073741824, $2/1073741824}')"

python3 - "$OV_HOME/ov.db" "$code" "${pid:-none}" "${uptime_s:-0}" "$restarts" "$disk" <<'PY'
import sqlite3, sys

db, code, pid, uptime, restarts, disk = sys.argv[1:7]
con = sqlite3.connect(db)
con.row_factory = sqlite3.Row
now = con.execute("select strftime('%Y-%m-%dT%H:%M:%S','now')").fetchone()[0]
recent = "strftime('%Y-%m-%dT%H:%M:%S','now','-10 minutes')"
recent15 = "strftime('%Y-%m-%dT%H:%M:%S','now','-15 minutes')"


def jobs(kind):
    row = con.execute(
        "select sum(status='running') r, sum(status='queued') q from jobs where kind=?", (kind,)
    ).fetchone()
    return f"{row['r'] or 0}r/{row['q'] or 0}q"

def setting(key):
    row = con.execute("select value from settings where key=?", (key,)).fetchone()
    return (row['value'] or "").strip('"') if row else ""

errors = con.execute(
    f"select count(*) from events where level in ('error','failed') and ts >= {recent}"
).fetchone()[0]
stalls = con.execute(
    f"select count(*) from events where message like 'Stalled%' and ts >= {recent15}"
).fetchone()[0]
kept = setting("keepalive_at")[11:19] or "-"
age = con.execute(
    "select cast(strftime('%s','now') - strftime('%s',?) as integer)", (setting("keepalive_at") or "1970-01-01",)
).fetchone()[0]

print(
    f"health={code or '000'} pid={pid} up={int(uptime)//60}m "
    f"dl={jobs('download')} up={jobs('upload')} "
    f"kept={kept}({max(age,0)//60}m) err10m={errors} stalled15m={stalls} "
    f"restarts={restarts} disk={disk} at={now[11:19]}"
)
PY
