#!/usr/bin/env bash
# Single entry point for Xiaodou's high-frequency Cron (07:00-01:00 every minute).
#
# What it does in one call:
#   1. Ensures `daemon.py --queue-only` is alive (re-spawns via setsid if the VM
#      was recycled or restarted).
#   2. Runs `xiaodou_queue.py check --wait $ILINK_CRON_WAIT_SECS --auto-claim`:
#      - Returns immediately with `{"action":"no_work",...}` if a warm worker or
#        another Cron waiter/processor is already active.
#      - Returns immediately with `{"action":"work","claimed":true,"batch":...,"context":...}`
#        when messages are waiting (atomically claiming them and loading cold-start
#        context in the same round to minimize latency).
#      - When idle, micro-waits up to ILINK_CRON_WAIT_SECS (default 45s) so a
#        message arriving during the minute wakes Xiaodou within ~1s instead of
#        waiting for the next minute's Cron.
#
# Optional flags:
#   --no-wait        Override ILINK_CRON_WAIT_SECS to 0 (instant check)
#   --no-auto-claim  Check only without claiming the pending queue
#   --no-ensure      Skip auto-starting the background receiver
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/env.sh"

WAIT_SECS="$ILINK_CRON_WAIT_SECS"
AUTO_CLAIM="--auto-claim"
ENSURE_RECEIVER=1

while [ "$#" -gt 0 ]; do
  case "$1" in
    --no-wait)
      WAIT_SECS=0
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

if [ -n "$AUTO_CLAIM" ]; then
  exec python3 "$SCRIPT_DIR/xiaodou_queue.py" check --wait "$WAIT_SECS" --auto-claim
else
  exec python3 "$SCRIPT_DIR/xiaodou_queue.py" check --wait "$WAIT_SECS"
fi
