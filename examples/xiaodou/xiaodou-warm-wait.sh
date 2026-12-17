#!/usr/bin/env bash
# Xiaodou-tuned segmented warm wait helper: keeps an active Xiaodou turn warm
# for up to ILINK_WARM_IDLE seconds (default 3000s = 50 min) across safe
# ILINK_WARM_CALL_CAP segments (default 200s < Xiaodou's 300s Bash timeout).
#
# Usage:
#   xiaodou-warm-wait.sh              # start or reset idle countdown after a reply
#   xiaodou-warm-wait.sh --continue   # continue existing idle countdown after CONTINUE_WAIT
#
# Output (exactly one line on stdout):
#   NEW_MESSAGES   new batch landed in ilink-pending.json -> call `claim` directly
#   CONTINUE_WAIT  single-call cap (200s) reached before idle timeout -> re-run with `--continue`
#   IDLE_TIMEOUT   quiet window elapsed -> end turn quietly
#   TOTAL_CAP      whole warm session hit ILINK_WARM_TOTAL -> end turn quietly
set -uo pipefail

CONTINUE_MODE=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --continue)
      CONTINUE_MODE=1
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
  shift
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/env.sh"

STATE_DIR="$ILINK_HOOK_STATE_DIR"
WARM="$STATE_DIR/ilink-warm.json"
PENDING="$STATE_DIR/ilink-pending.json"
IDLE="${ILINK_WARM_IDLE:-3000}"
CALL_CAP="${ILINK_WARM_CALL_CAP:-200}"
TOTAL="${ILINK_WARM_TOTAL:-3000}"
POLL="${ILINK_WARM_POLL:-1}"
HB_INTERVAL=10

HAS_JQ=0
if command -v jq >/dev/null 2>&1; then
  HAS_JQ=1
fi

read_warm_field() {
  local field="$1"
  [ -f "$WARM" ] || return 0
  if [ "$HAS_JQ" = "1" ]; then
    jq -r ".$field // empty" "$WARM" 2>/dev/null || true
  else
    python3 -c 'import json,sys
try:
    d=json.load(open(sys.argv[1], encoding="utf-8"))
    v=d.get(sys.argv[2])
    if isinstance(v, int): print(v)
except Exception:
    pass' "$WARM" "$field" 2>/dev/null || true
  fi
}

pending_count() {
  [ -s "$PENDING" ] || { echo 0; return 0; }
  if [ "$HAS_JQ" = "1" ]; then
    jq '[.msgs[]?] | length' "$PENDING" 2>/dev/null || echo 0
  else
    python3 -c 'import json,sys
try:
    d=json.load(open(sys.argv[1], encoding="utf-8"))
    m=d.get("msgs")
    print(len(m) if isinstance(m, list) else 0)
except Exception:
    print(0)' "$PENDING" 2>/dev/null || echo 0
  fi
}

write_marker() {
  local now_ts="$1"
  local tmp="$WARM.tmp.$$"
  if [ "$HAS_JQ" = "1" ]; then
    jq -n --argjson s "$since" --argjson a "$activity" \
          --argjson h "$now_ts" --argjson u "$cap" \
          '{since: $s, activity: $a, heartbeat: $h, until: $u}' \
          > "$tmp" 2>/dev/null && mv "$tmp" "$WARM" 2>/dev/null || true
  else
    python3 -c 'import json,os,sys
s,a,h,u,tmp,dst = int(sys.argv[1]),int(sys.argv[2]),int(sys.argv[3]),int(sys.argv[4]),sys.argv[5],sys.argv[6]
with open(tmp, "w", encoding="utf-8") as f:
    json.dump({"since": s, "activity": a, "heartbeat": h, "until": u}, f)
os.replace(tmp, dst)' "$since" "$activity" "$now_ts" "$cap" "$tmp" "$WARM" 2>/dev/null || true
  fi
}

now_s=$(date +%s)
since="$now_s"
prev_since="$(read_warm_field since)"
case "$prev_since" in
  ''|*[!0-9]*) ;;
  *) since="$prev_since" ;;
esac

activity="$now_s"
if [ "$CONTINUE_MODE" = "1" ]; then
  prev_activity="$(read_warm_field activity)"
  case "$prev_activity" in
    ''|*[!0-9]*) ;;
    *) activity="$prev_activity" ;;
  esac
fi

cap=$((since + TOTAL))
idle_deadline=$((activity + IDLE))
call_deadline=$((now_s + CALL_CAP))

deadline="$idle_deadline"
[ "$deadline" -gt "$cap" ] && deadline="$cap"
[ "$deadline" -gt "$call_deadline" ] && deadline="$call_deadline"

write_marker "$now_s"
last_hb="$now_s"

while :; do
  n=$(date +%s)
  if [ -s "$PENDING" ]; then
    cnt="$(pending_count)"
    case "$cnt" in
      ''|*[!0-9]*) cnt=0 ;;
    esac
    if [ "$cnt" -gt 0 ]; then
      # Refresh heartbeat once and keep the marker so overlapping Cron/Monitor
      # runs stay quiet while this warm worker claims and answers the batch.
      write_marker "$n"
      echo "NEW_MESSAGES"
      exit 0
    fi
  fi
  if [ "$n" -ge "$deadline" ]; then
    if [ "$n" -ge "$cap" ]; then
      rm -f "$WARM"
      echo "TOTAL_CAP"
    elif [ "$n" -ge "$idle_deadline" ]; then
      rm -f "$WARM"
      echo "IDLE_TIMEOUT"
    else
      # Hit single-call cap before idle timeout/total cap: keep marker alive.
      write_marker "$n"
      echo "CONTINUE_WAIT"
    fi
    exit 0
  fi
  if [ $((n - last_hb)) -ge "$HB_INTERVAL" ]; then
    write_marker "$n"
    last_hb="$n"
  fi
  sleep "$POLL"
done
