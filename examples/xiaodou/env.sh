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
export ILINK_BRIDGE_NAME="${ILINK_BRIDGE_NAME:-wechat-xiaodou-bridge}"

# Relay foreground wait window (seconds) for `xiaodou-check.sh` inside staggered
# 1-hour Cron turns (240s safely stays below Xiaodou's 300s Bash tool timeout).
# Pass `--no-wait` (or `--wait 0`) when running an instant check from Monitor.
export ILINK_CRON_WAIT_SECS="${ILINK_CRON_WAIT_SECS:-240}"

# Total standby ceiling (seconds) per Cron shift in baton-relay mode.
# With 4 staggered Crons (every 15 min = 900s), 1500s (25 min) absorbs up to
# ~10 min of platform jitter while handing off immediately (<1s) when the next
# Cron arrives. Set to 0 to fall back to single-shot ILINK_CRON_WAIT_SECS.
export ILINK_CRON_RELAY_TOTAL="${ILINK_CRON_RELAY_TOTAL:-1500}"

# Segmented warm-wait tuning for Xiaodou's 300s single Bash tool call timeout:
#   ILINK_WARM_IDLE=3000     -> 50-minute idle follow-up window per reply
#   ILINK_WARM_CALL_CAP=200  -> each Bash call caps at 200s (< 300s) and prints
#                               CONTINUE_WAIT so `--continue` chains smoothly
#   ILINK_WARM_TOTAL=0       -> 0 disables total-duration cap (only idle timeout
#                               and 30000-char warm_handoff end a warm session)
export ILINK_WARM_IDLE="${ILINK_WARM_IDLE:-3000}"
export ILINK_WARM_CALL_CAP="${ILINK_WARM_CALL_CAP:-200}"
export ILINK_WARM_TOTAL="${ILINK_WARM_TOTAL:-0}"
export ILINK_WARM_RELAY_AFTER="${ILINK_WARM_RELAY_AFTER:-1800}"
export ILINK_WARM_ADAPTIVE="${ILINK_WARM_ADAPTIVE:-0}"
export ILINK_WARM_FIRST_IDLE="${ILINK_WARM_FIRST_IDLE:-900}"
# Wake on Linux queue changes, with bounded polling as a fallback.
export ILINK_QUEUE_NOTIFY="${ILINK_QUEUE_NOTIFY:-1}"
export ILINK_WARM_POLL="${ILINK_WARM_POLL:-0.5}"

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

# Mem0-inspired built-in context compression & long-term memory layer.
# Works out of the box with zero dependencies (`builtin`); optionally set
# XIAODOU_MEMORY_ENGINE=mem0 with MEM0_API_KEY/OPENAI_API_KEY to mirror SDK.
export ILINK_MEMORY_ENABLED="${ILINK_MEMORY_ENABLED:-1}"
export XIAODOU_MEMORY_ENGINE="${XIAODOU_MEMORY_ENGINE:-builtin}"
export ILINK_CTX_CHAR_BUDGET="${ILINK_CTX_CHAR_BUDGET:-3200}"
export ILINK_DYNAMIC_CONTEXT="${ILINK_DYNAMIC_CONTEXT:-1}"
export ILINK_SEMANTIC_SEARCH="${ILINK_SEMANTIC_SEARCH:-1}"
export ILINK_EMBEDDING_MODEL_DIR="${ILINK_EMBEDDING_MODEL_DIR:-}"
export ILINK_LATENCY_ENABLED="${ILINK_LATENCY_ENABLED:-1}"
export ILINK_RECENT_TURNS="${ILINK_RECENT_TURNS:-6}"
export ILINK_CHATLOG_LINE_MAX_CHARS="${ILINK_CHATLOG_LINE_MAX_CHARS:-240}"
export ILINK_MEMORY_TOP_K="${ILINK_MEMORY_TOP_K:-8}"
export ILINK_COMPACT_EVERY_TURNS="${ILINK_COMPACT_EVERY_TURNS:-0}"
export ILINK_COMPACT_CHATLOG_CHARS="${ILINK_COMPACT_CHATLOG_CHARS:-30000}"
export ILINK_MEMORY_MAX_ACTIVE="${ILINK_MEMORY_MAX_ACTIVE:-80}"
export ILINK_WARM_MAX_TURNS="${ILINK_WARM_MAX_TURNS:-0}"
export ILINK_WARM_MAX_CHARS="${ILINK_WARM_MAX_CHARS:-30000}"
export LLM_RECENT_MSGS="${LLM_RECENT_MSGS:-6}"
export LLM_MSG_MAX_CHARS="${LLM_MSG_MAX_CHARS:-600}"

# Local scheduled WeChat push grace window (seconds): missed one-shot reminders
# older than this are dropped instead of firing hours late; daily jobs advance.
export ILINK_SCHEDULE_GRACE_SECS="${ILINK_SCHEDULE_GRACE_SECS:-3600}"

# 23-hour proactive-message window keepalive (hourly `window nudge` Cron at
# minute 7). After ILINK_WINDOW_NUDGE_AFTER_SECS of owner silence, push one
# short reminder asking the owner to reply — a reply re-activates the 23h
# window. ILINK_WINDOW_TTL_SECS is the hard cutoff; when the next hourly tick
# would land within ILINK_WINDOW_NUDGE_MARGIN_SECS of it, the reminder fires
# one tick early. Keep ILINK_WINDOW_CRON_MINUTE equal to the Cron minute.
export ILINK_WINDOW_NUDGE_AFTER_SECS="${ILINK_WINDOW_NUDGE_AFTER_SECS:-81000}"
export ILINK_WINDOW_TTL_SECS="${ILINK_WINDOW_TTL_SECS:-82800}"
export ILINK_WINDOW_NUDGE_MARGIN_SECS="${ILINK_WINDOW_NUDGE_MARGIN_SECS:-900}"
export ILINK_WINDOW_CRON_MINUTE="${ILINK_WINDOW_CRON_MINUTE:-7}"
# Optional custom wording (default is a short natural "reply to me" nudge):
# export ILINK_WINDOW_NUDGE_TEXT="在吗～回我一句呗，不然窗口就要过期啦"

mkdir -p "$ILINK_DATA_DIR" "$ILINK_HOOK_STATE_DIR"
