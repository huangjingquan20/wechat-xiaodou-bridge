#!/usr/bin/env bash
# Non-blocking one-step onboarding wrapper for Xiaodou (QR login -> owner bind).
#
# Usage:
#   xiaodou-onboard.sh start [--force]   # stop conflicting receiver, generate QR PNG,
#                                        # spawn detached login->bind worker, return immediately
#   xiaodou-onboard.sh status            # print onboarding JSON status
#   xiaodou-onboard.sh stop              # stop background onboarding worker
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/env.sh"

ONBOARD_PY="$SCRIPT_DIR/xiaodou_onboard.py"
ONBOARD_LOG="$ILINK_HOOK_STATE_DIR/onboard.log"

spawn_detached() {
  if command -v setsid >/dev/null 2>&1; then
    setsid "$@" >> "$ONBOARD_LOG" 2>&1 < /dev/null &
  else
    nohup "$@" >> "$ONBOARD_LOG" 2>&1 < /dev/null &
  fi
}

cmd_start() {
  local force=0
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --force) force=1 ;;
      *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
  done

  # Stop any prior onboarding worker and stop the resident receiver so it
  # cannot steal the user's first binding message.
  python3 "$ONBOARD_PY" stop >/dev/null 2>&1 || true
  "$SCRIPT_DIR/xiaodou-receiver.sh" stop >/dev/null 2>&1 || true

  local has_session=0 has_owner=0 has_bind_pending=0
  [ -s "$ILINK_DATA_DIR/session.json" ] && has_session=1
  [ -s "$ILINK_DATA_DIR/owner.json" ] && has_owner=1
  [ -s "$ILINK_DATA_DIR/bind_state.json" ] && has_bind_pending=1

  # Check whether existing login is already valid when not forced.
  if [ "$force" = "0" ] && [ "$has_session" = "1" ]; then
    local hcode=0
    python3 "$ILINK_CLIENT" health >/dev/null 2>&1 || hcode=$?
    if [ "$hcode" -ne 2 ]; then
      if [ "$has_owner" = "1" ] && [ "$has_bind_pending" = "0" ]; then
        if [ "${ILINK_ONBOARD_NO_AUTO_START:-0}" != "1" ]; then
          "$SCRIPT_DIR/xiaodou-receiver.sh" ensure >/dev/null 2>&1 || true
        fi
        echo "ONBOARD_STATE=DONE"
        echo "DETAIL=Existing session and owner are already valid; skip QR login and bind."
        python3 "$ONBOARD_PY" status
        return 0
      fi
      # Session valid, only owner binding needed.
      spawn_detached python3 "$ONBOARD_PY" run --mode bind-only
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        local st
        st="$(python3 "$ONBOARD_PY" status 2>/dev/null || true)"
        if printf '%s' "$st" | grep -q '"state": "BIND_WAITING"\|"state": "DONE"'; then
          echo "ONBOARD_STATE=BIND_WAITING"
          printf '%s\n' "$st"
          return 0
        fi
        sleep 0.2
      done
      echo "ONBOARD_STATE=BIND_WAITING"
      python3 "$ONBOARD_PY" status
      return 0
    fi
  fi

  # Fresh QR login (+ automatic owner binding right after confirmation).
  local qr_out qr_code="" qr_url="" qr_image=""
  qr_out="$(python3 "$SCRIPT_DIR/xiaodou-qrcode.py")"
  while IFS= read -r line; do
    case "$line" in
      QR_CODE:*) qr_code="${line#QR_CODE:}" ;;
      QR_URL:*) qr_url="${line#QR_URL:}" ;;
      QR_IMAGE:*) qr_image="${line#QR_IMAGE:}" ;;
    esac
  done <<< "$qr_out"

  if [ -z "$qr_code" ]; then
    echo "ONBOARD_STATE=QR_FAILED" >&2
    printf '%s\n' "$qr_out" >&2
    return 1
  fi

  spawn_detached python3 "$ONBOARD_PY" run \
    --mode login-and-bind \
    --qr-code "$qr_code" \
    --qr-url "$qr_url" \
    --qr-image "$qr_image"

  for _ in 1 2 3 4 5 6 7 8 9 10; do
    local st
    st="$(python3 "$ONBOARD_PY" status 2>/dev/null || true)"
    if printf '%s' "$st" | grep -q '"state": "WAITING_SCAN"\|"state": "BIND_WAITING"\|"state": "DONE"'; then
      break
    fi
    sleep 0.2
  done

  echo "ONBOARD_STATE=WAITING_SCAN"
  [ -n "$qr_image" ] && echo "QR_IMAGE:$qr_image"
  [ -n "$qr_url" ] && echo "QR_URL:$qr_url"
  echo "QR_CODE:$qr_code"
}

case "${1:-start}" in
  start)
    shift || true
    cmd_start "$@"
    ;;
  status)
    python3 "$ONBOARD_PY" status
    ;;
  stop)
    python3 "$ONBOARD_PY" stop
    ;;
  *)
    echo "Usage: $0 {start [--force]|status|stop}" >&2
    exit 2
    ;;
esac
