#!/usr/bin/env bash
# Strictly read-only hourly health check for Xiaodou's Monitor
# (`poll_interval_secs=3600`).
#
# Contract compliance:
#   * Finishes in a few seconds and NEVER leaves resident background children.
#   * Prints `decision=silent` when everything is healthy (0 model cost).
#   * Prints `decision=wake` with `reason=...` and `details=...` when the
#     resident receiver died, WeChat token expired, poll has been failing,
#     or the queue is stuck/corrupt.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/env.sh"

exec python3 "$SCRIPT_DIR/xiaodou_queue.py" monitor-check "$@"
