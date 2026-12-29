#!/usr/bin/env bash
# Hourly fallback for the daemon's 22h30 reminder. The local cutoff is
# 23h after the latest inbound message. Both paths share a lock and send key.
# Recommended Cron: `7 * * * *` (hourly at minute 7; timezone-agnostic).
# If you move the Cron to another minute, set ILINK_WINDOW_CRON_MINUTE to the
# same minute so the script knows when the next tick arrives.
#
# Usage:
#   xiaodou-window-nudge.sh            # check + push if due (Cron entry)
#   xiaodou-window-nudge.sh --dry-run  # evaluate only, never send or save state
#   xiaodou-window-nudge.sh --force    # send now regardless of timers (manual test, state untouched)
#
# Output (one JSON line):
#   action == "sent"  reminder delivered (already_sent=true if the same key won earlier)
#   action == "skip"  nothing to do (window_active / already_nudged / window_expired / no_owner_message)
#   action == "error" push failed; state keeps nudged_for unset so the next tick retries
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/env.sh"

exec python3 "$SCRIPT_DIR/xiaodou_queue.py" window nudge "$@"
