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

# High-frequency Cron (07:00-01:00 every minute) micro-wait window (seconds).
# Holding for ~45s inside each 1-minute Cron turn lets newly arrived messages
# trigger a reply within ~10-15s without overlapping the next minute's Cron.
# Set to 0 to fall back to instant check-and-exit.
export ILINK_CRON_WAIT_SECS="${ILINK_CRON_WAIT_SECS:-45}"

# Warm-wait tuning for Xiaodou's 300s single Bash tool call timeout.
export ILINK_WARM_IDLE="${ILINK_WARM_IDLE:-180}"
export ILINK_WARM_CALL_CAP="${ILINK_WARM_CALL_CAP:-210}"
export ILINK_WARM_TOTAL="${ILINK_WARM_TOTAL:-1500}"
export ILINK_WARM_POLL="${ILINK_WARM_POLL:-1}"

# Receiver & Monitor thresholds (seconds).
export ILINK_RECEIVER_STALE_SECS="${ILINK_RECEIVER_STALE_SECS:-300}"
export ILINK_MONITOR_PENDING_STALE_SECS="${ILINK_MONITOR_PENDING_STALE_SECS:-900}"

mkdir -p "$ILINK_DATA_DIR" "$ILINK_HOOK_STATE_DIR"
