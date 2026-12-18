#!/usr/bin/env bash
# Run from an existing checkout. Never trigger login or bind.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
git pull --ff-only
bash examples/xiaodou/xiaodou-setup.sh
if [[ "${1:-}" == "--migrate-warm" ]]; then
  python3 - <<'PY'
from pathlib import Path
import os, re, tempfile

path = Path(".env.xiaodou")
if path.is_file() and not path.is_symlink():
    old = path.read_bytes()
    new = old
    for key, legacy, value in [(b"IDLE", b"600", b"3000"), (b"TOTAL", b"1800|3000|6000", b"0")]:
        pattern = rb"(?m)^([ \t]*(?:export[ \t]+)?ILINK_WARM_" + key + rb"=)(?:" + legacy + rb")(?=[ \t]*(?:#.*)?\r?$)"
        new = re.sub(pattern, lambda m: m[1] + value, new)
    if new != old:
        with tempfile.NamedTemporaryFile(dir=".", prefix=".env-migrate-", delete=False) as f:
            f.write(new)
        os.replace(f.name, path)
        print("WARM_DEFAULTS_MIGRATED")
PY
fi
if bash examples/xiaodou/xiaodou-receiver.sh status >/dev/null; then
  bash examples/xiaodou/xiaodou-receiver.sh restart
fi
echo UPGRADE_OK
