#!/usr/bin/env bash
# Manage the resident queue-only WeChat iLink receiver (`daemon.py --queue-only`)
# in Xiaodou's cloud-computer environment (no systemd).
#
# Usage:
#   xiaodou-receiver.sh ensure    # idempotent: start if dead/stale, else no-op
#   xiaodou-receiver.sh start     # alias for ensure
#   xiaodou-receiver.sh stop      # stop running receiver cleanly
#   xiaodou-receiver.sh restart   # stop then start
#   xiaodou-receiver.sh status    # print receiver JSON status (exit 0 healthy / 1 not)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/env.sh"

QUEUE_TOOL="$SCRIPT_DIR/xiaodou_queue.py"
PID_FILE="$ILINK_HOOK_STATE_DIR/ilink-receiver.pid"
LOG_FILE="$ILINK_DATA_DIR/receiver.log"

trim_log() {
  [ -f "$LOG_FILE" ] || return 0
  local n
  n=$(wc -l < "$LOG_FILE" 2>/dev/null || echo 0)
  if [ "$n" -gt 1000 ] 2>/dev/null; then
    tail -n 1000 "$LOG_FILE" > "$LOG_FILE.trim.$$" 2>/dev/null && mv "$LOG_FILE.trim.$$" "$LOG_FILE" || true
  fi
}

stop_receiver() {
  local pid=""
  if [ -f "$PID_FILE" ]; then
    pid="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
  fi
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    kill -TERM "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.2
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -KILL "$pid" 2>/dev/null || true
      sleep 0.2
    fi
    rm -f "$PID_FILE"
    echo "RECEIVER_STOPPED:$pid"
  else
    rm -f "$PID_FILE"
    echo "RECEIVER_NOT_RUNNING"
  fi
}

ensure_receiver() {
  local status_json
  if status_json="$(python3 "$QUEUE_TOOL" receiver-status 2>/dev/null)"; then
    echo "RECEIVER_RUNNING"
    return 0
  fi

  # If a stale/frozen process still exists, recycle it before starting fresh.
  local stale
  stale="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print("1" if d.get("stale") else "0")' "${status_json:-{}}" 2>/dev/null || echo 0)"
  if [ "$stale" = "1" ]; then
    stop_receiver >/dev/null || true
  fi

  local mode_flag="--queue-only"
  case "${XIAODOU_RECEIVER_MODE:-queue}" in
    queue)
      mode_flag="--queue-only"
      ;;
    llm)
      if [ -z "${LLM_API_KEY:-}" ]; then
        echo "RECEIVER_START_FAILED: XIAODOU_RECEIVER_MODE=llm requires LLM_API_KEY in .env.xiaodou or env" >&2
        return 1
      fi
      mode_flag="--llm"
      ;;
    *)
      echo "RECEIVER_START_FAILED: unknown XIAODOU_RECEIVER_MODE=${XIAODOU_RECEIVER_MODE}" >&2
      return 1
      ;;
  esac

  trim_log
  if command -v setsid >/dev/null 2>&1; then
    setsid python3 "$ILINK_REPO_DIR/daemon.py" "$mode_flag" >> "$LOG_FILE" 2>&1 < /dev/null &
  else
    nohup python3 "$ILINK_REPO_DIR/daemon.py" "$mode_flag" >> "$LOG_FILE" 2>&1 < /dev/null &
  fi
  local spawned_pid=$!

  # Wait briefly for the daemon to acquire ilink-driver.lock and write heartbeat.
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    if python3 "$QUEUE_TOOL" receiver-status >/dev/null 2>&1; then
      local real_pid="$spawned_pid"
      if [ -f "$PID_FILE" ]; then
        real_pid="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || echo "$spawned_pid")"
      fi
      echo "RECEIVER_STARTED:$real_pid"
      return 0
    fi
    sleep 0.2
  done

  echo "RECEIVER_START_FAILED: see $LOG_FILE" >&2
  return 1
}

case "${1:-ensure}" in
  ensure|start)
    ensure_receiver
    ;;
  stop)
    stop_receiver
    ;;
  restart)
    stop_receiver >/dev/null || true
    ensure_receiver
    ;;
  status)
    python3 "$QUEUE_TOOL" receiver-status
    ;;
  *)
    echo "Usage: $0 {ensure|start|stop|restart|status}" >&2
    exit 2
    ;;
esac
