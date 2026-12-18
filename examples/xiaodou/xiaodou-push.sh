#!/usr/bin/env bash
# One-command proactive WeChat push to the bound Owner (reads stdin or --text).
# Automatically sources env.sh, resolves primary owner from owner.json,
# supports --key idempotency, media (--image/--file/--video), and logs to chatlog.md.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/env.sh"

exec python3 "$SCRIPT_DIR/xiaodou_queue.py" push "$@"
