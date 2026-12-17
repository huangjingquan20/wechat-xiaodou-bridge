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

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/env.sh"
exec python3 "$SCRIPT_DIR/xiaodou_warm.py" "$@"
