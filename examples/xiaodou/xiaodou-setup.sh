#!/usr/bin/env bash
# One-shot environment setup & preflight for Xiaodou's cloud computer.
# Safe to run repeatedly (idempotent).
#
# What it checks / installs:
#   1. Warns if the repository is outside /home/user (overlay FS risk).
#   2. Ensures executable bits on examples/xiaodou scripts.
#   3. Installs `cryptography` (required) if missing, and best-effort installs
#      `qrcode[pil]` so login QR codes render to a local PNG image for Xiaodou
#      to display directly in chat.
#   4. Runs `ilink.py preflight` and prints current login/bind readiness.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/env.sh"

# 1. Persistence check on Xiaodou Linux containers (where /home/user is persistent).
if [ -d "/home/user" ]; then
  case "$ILINK_REPO_DIR" in
    /home/user|/home/user/*)
      echo "PERSISTENCE_OK: repo is under /home/user ($ILINK_REPO_DIR)"
      ;;
    *)
      echo "PERSISTENCE_WARN: repo ($ILINK_REPO_DIR) is NOT under /home/user; container rebuilds may wipe it. Move/clone into /home/user/wechat-xiaodou-bridge."
      ;;
  esac
fi

# 2. Ensure executable permissions.
chmod +x "$SCRIPT_DIR"/*.sh "$SCRIPT_DIR"/*.py "$ILINK_REPO_DIR/ilink.py" "$ILINK_REPO_DIR/daemon.py" 2>/dev/null || true

# 3. Check / install Python dependencies.
if ! python3 -c "import cryptography" >/dev/null 2>&1; then
  echo "INSTALLING: cryptography (required for WeChat encrypted media CDN)..."
  python3 -m pip install --quiet -r "$ILINK_REPO_DIR/requirements.txt"
fi

if ! python3 -c "import qrcode, PIL" >/dev/null 2>&1 && ! command -v qrencode >/dev/null 2>&1; then
  echo "INSTALLING: qrcode[pil] (optional, renders local qrcode.png for in-chat display)..."
  python3 -m pip install --quiet "qrcode[pil]" || echo "WARN: optional qrcode[pil] install skipped; QR_URL will still work."
fi

# 4. Initialize / verify built-in Mem0 context compression layer.
python3 "$SCRIPT_DIR/xiaodou_queue.py" memory stats >/dev/null
echo "MEMORY_OK:engine=${XIAODOU_MEMORY_ENGINE:-builtin}"

# 5. Run ilink.py preflight.
python3 "$ILINK_CLIENT" preflight

# 6. Report whether session / owner already exist in ILINK_DATA_DIR.
has_session=0
has_owner=0
[ -s "$ILINK_DATA_DIR/session.json" ] && has_session=1
[ -s "$ILINK_DATA_DIR/owner.json" ] && has_owner=1
echo "DATA_DIR:$ILINK_DATA_DIR"
echo "STATE_DIR:$ILINK_HOOK_STATE_DIR"
echo "EXISTING_AUTH:session=$has_session,owner=$has_owner"
echo "SETUP_OK"
