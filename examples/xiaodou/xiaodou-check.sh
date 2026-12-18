#!/usr/bin/env bash
# Single entry point for Xiaodou's staggered hourly Cron (and Monitor wake).
#
# What it does in one call:
#   1. Ensures the resident receiver (`daemon.py --queue-only` or `--llm`) is
#      alive (re-spawns via setsid if the VM was recycled or restarted).
#   2. Runs `xiaodou_queue.py check --wait $WAIT_SECS --auto-claim`:
#      - Returns immediately with `{"action":"no_work",...}` if a warm worker or
#        another Cron waiter/processor is already active.
#      - Returns immediately with `{"action":"work","claimed":true,"batch":...,"context":...}`
#        when messages are waiting (atomically claiming them and loading cold-start
#        context in the same round to minimize latency).
#      - When idle, relays in foreground up to ILINK_CRON_WAIT_SECS (default 240s,
#        safely below Xiaodou's 300s Bash timeout) so a message arriving during
#        the window wakes Xiaodou within ~1s.
#
# Optional flags:
#   --no-wait            Override wait time to 0 (instant check)
#   --wait <secs>        Explicitly set single-segment wait seconds (implies --total-secs 0 unless --total-secs is given)
#   --total-secs <secs>  Total baton-relay standby ceiling (defaults to ILINK_CRON_RELAY_TOTAL=1500)
#   --continue           Continue an active baton-relay shift after continue_check
#   --no-auto-claim      Check only without claiming the pending queue
#   --no-ensure          Skip auto-starting the background receiver
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/env.sh"

WAIT_SECS="$ILINK_CRON_WAIT_SECS"
TOTAL_SECS="${ILINK_CRON_RELAY_TOTAL:-1500}"
TOTAL_EXPLICIT=0
CONTINUING=0
AUTO_CLAIM="--auto-claim"
ENSURE_RECEIVER=1

while [ "$#" -gt 0 ]; do
  case "$1" in
    --no-wait)
      WAIT_SECS=0
      TOTAL_SECS=0
      ;;
    --wait)
      if [ "$#" -lt 2 ]; then
        echo "--wait requires a seconds argument" >&2
        exit 2
      fi
      case "$2" in
        ''|*[!0-9]*)
          echo "Invalid --wait value: $2" >&2
          exit 2
          ;;
      esac
      WAIT_SECS="$2"
      if [ "$TOTAL_EXPLICIT" = "0" ]; then
        TOTAL_SECS=0
      fi
      shift
      ;;
    --total-secs)
      if [ "$#" -lt 2 ]; then
        echo "--total-secs requires a seconds argument" >&2
        exit 2
      fi
      case "$2" in
        ''|*[!0-9]*)
          echo "Invalid --total-secs value: $2" >&2
          exit 2
          ;;
      esac
      TOTAL_SECS="$2"
      TOTAL_EXPLICIT=1
      shift
      ;;
    --continue)
      CONTINUING=1
      ;;
    --no-auto-claim)
      AUTO_CLAIM=""
      ;;
    --no-ensure)
      ENSURE_RECEIVER=0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
  shift
done

if [ "$ENSURE_RECEIVER" = "1" ]; then
  "$SCRIPT_DIR/xiaodou-receiver.sh" ensure >&2 || true
fi

CMD=(python3 "$SCRIPT_DIR/xiaodou_queue.py" check --wait "$WAIT_SECS" --total-secs "$TOTAL_SECS")
if [ "$CONTINUING" = "1" ]; then
  CMD+=(--continue)
fi
if [ -n "$AUTO_CLAIM" ]; then
  CMD+=("$AUTO_CLAIM")
fi

exec "${CMD[@]}"
