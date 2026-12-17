#!/usr/bin/env bash
# Xiaodou-tuned warm wait helper: keeps an active Xiaodou turn warm after a
# reply so follow-up WeChat messages get ~5-15s replies without a cold start.
#
# Key differences from examples/muse-hook/ilink-warm-wait.sh:
#   * Hard single-call cap (`ILINK_WARM_CALL_CAP`, default 210s) strictly below
#     Xiaodou's 300s Bash tool call timeout so the tool never gets killed.
#   * Faster queue detection (`ILINK_WARM_POLL`, default 1s vs 5s) for lower
#     follow-up latency while only rewriting the heartbeat file every 10s.
#   * Works even if `jq` is absent (automatically falls back to `python3`).
#   * Loads unified persistent paths from `examples/xiaodou/env.sh`.
#
# Output (exactly one line on stdout):
#   NEW_MESSAGES  new batch landed in ilink-pending.json -> call `claim` directly
#   IDLE_TIMEOUT  quiet window (or call cap) elapsed -> end turn quietly
#   TOTAL_CAP     whole warm session hit ILINK_WARM_TOTAL -> end turn quietly
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/env.sh"

STATE_DIR="$ILINK_HOOK_STATE_DIR"
WARM="$STATE_DIR/ilink-warm.json"
PENDING="$STATE_DIR/ilink-pending.json"
IDLE="${ILINK_WARM_IDLE:-180}"
CALL_CAP="${ILINK_WARM_CALL_CAP:-210}"
TOTAL="${ILINK_WARM_TOTAL:-1500}"
POLL="${ILINK_WARM_POLL:-1}"
HB_INTERVAL=10

# Enforce single-call cap below Xiaodou's 300s Bash tool timeout.
effective_idle="$IDLE"
if [ "$effective_idle" -gt "$CALL_CAP" ] 2>/dev/null; then
  effective_idle="$CALL_CAP"
fi

HAS_JQ=0
if command -v jq >/dev/null 2>&1; then
  HAS_JQ=1
fi

read_warm_since() {
  [ -f "$WARM" ] || return 0
  if [ "$HAS_JQ" = "1" ]; then
    jq -r '.since // empty' "$WARM" 2>/dev/null || true
  else
    python3 -c 'import json,sys
try:
    d=json.load(open(sys.argv[1], encoding="utf-8"))
    v=d.get("since")
    if isinstance(v, int): print(v)
except Exception:
    pass' "$WARM" 2>/dev/null || true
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
prev="$(read_warm_since)"
case "$prev" in
  ''|*[!0-9]*) ;;
  *) since="$prev" ;;
esac

activity="$now_s"
cap=$((since + TOTAL))
deadline=$((activity + effective_idle))
[ "$deadline" -gt "$cap" ] && deadline="$cap"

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
      # Refresh heartbeat once and keep the marker so overlapping Cron runs
      # stay quiet while this warm worker claims and answers the batch.
      write_marker "$n"
      echo "NEW_MESSAGES"
      exit 0
    fi
  fi
  if [ "$n" -ge "$deadline" ]; then
    rm -f "$WARM"
    if [ "$n" -ge "$cap" ]; then
      echo "TOTAL_CAP"
    else
      echo "IDLE_TIMEOUT"
    fi
    exit 0
  fi
  if [ $((n - last_hb)) -ge "$HB_INTERVAL" ]; then
    write_marker "$n"
    last_hb="$n"
  fi
  sleep "$POLL"
done
