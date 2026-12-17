#!/usr/bin/env bash
# Shared environment defaults for the Xiaodou cloud-computer WeChat iLink bridge.
# Source this file from Xiaodou scripts (`source .../examples/xiaodou/env.sh`).
#
# Persistence note (Xiaodou cloud VM):
#   `/home/user` is mounted on persistent storage while `/` is an overlay FS.
#   Keep this repository under `/home/user/...` (e.g. `/home/user/wechat-xiaodou-bridge`
#   or `/home/user/Doubao/chats/<chat_id>/wechat-xiaodou-bridge`) so `data/` and
#   `state/` automatically live on persistent storage.
#
# To reuse an existing `data/` directory (e.g. migrating from an earlier setup
# without re-scanning WeChat QR), create `<repo>/.env.xiaodou` with:
#   ILINK_DATA_DIR=/home/user/Doubao/chats/<chat_id>/data
#   ILINK_HOOK_STATE_DIR=/home/user/Doubao/chats/<chat_id>/state

_XIAODOU_ENV_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export ILINK_REPO_DIR="${ILINK_REPO_DIR:-$(cd "$_XIAODOU_ENV_DIR/../.." && pwd)}"

# Optional user overrides file (kept out of git via .gitignore).
if [ -f "$ILINK_REPO_DIR/.env.xiaodou" ]; then
  set -a
  # shellcheck disable=SC1091
  source "$ILINK_REPO_DIR/.env.xiaodou"
  set +a
fi

export ILINK_DATA_DIR="${ILINK_DATA_DIR:-$ILINK_REPO_DIR/data}"
export ILINK_HOOK_STATE_DIR="${ILINK_HOOK_STATE_DIR:-${ILINK_HOOK_STATE:-$ILINK_REPO_DIR/state}}"
export ILINK_CLIENT="${ILINK_CLIENT:-$ILINK_REPO_DIR/ilink.py}"
export ILINK_BRIDGE_NAME="${ILINK_BRIDGE_NAME:-小豆微信桥接}"

# Relay foreground wait window (seconds) for `xiaodou-check.sh` inside staggered
# 1-hour Cron turns (240s safely stays below Xiaodou's 300s Bash tool timeout).
# Pass `--no-wait` (or `--wait 0`) when running an instant check from Monitor.
export ILINK_CRON_WAIT_SECS="${ILINK_CRON_WAIT_SECS:-240}"

# Segmented warm-wait tuning for Xiaodou's 300s single Bash tool call timeout:
#   ILINK_WARM_IDLE=600      -> 10-minute idle follow-up window per reply
#   ILINK_WARM_CALL_CAP=200  -> each Bash call caps at 200s (< 300s) and prints
#                               CONTINUE_WAIT so `--continue` chains smoothly
#   ILINK_WARM_TOTAL=1800    -> 30-minute total continuous warm session cap
export ILINK_WARM_IDLE="${ILINK_WARM_IDLE:-600}"
export ILINK_WARM_CALL_CAP="${ILINK_WARM_CALL_CAP:-200}"
export ILINK_WARM_TOTAL="${ILINK_WARM_TOTAL:-1800}"
export ILINK_WARM_POLL="${ILINK_WARM_POLL:-1}"

# Receiver mode:
#   queue = resident `daemon.py --queue-only` + Xiaodou agent replies on wake
#   llm   = resident `daemon.py --llm` replies immediately in ~3-8s (requires
#           LLM_API_KEY; still syncs chatlog.md and uses 1h Monitor watchdog)
export XIAODOU_RECEIVER_MODE="${XIAODOU_RECEIVER_MODE:-queue}"
export LLM_MERGE_WINDOW="${LLM_MERGE_WINDOW:-3}"

# Receiver & Monitor thresholds (seconds).
# Note: Xiaodou enforces minExecInterval=3600s on both Cron and Monitor, so
# ILINK_MONITOR_PENDING_STALE_SECS defaults to 0 (any unread pending message
# wakes Xiaodou immediately on the next Monitor check when no worker is active).
export ILINK_RECEIVER_STALE_SECS="${ILINK_RECEIVER_STALE_SECS:-300}"
export ILINK_MONITOR_PENDING_STALE_SECS="${ILINK_MONITOR_PENDING_STALE_SECS:-0}"

mkdir -p "$ILINK_DATA_DIR" "$ILINK_HOOK_STATE_DIR"
