#!/usr/bin/env python3
"""Helper for `ilink.py qrcode` in Xiaodou's cloud computer.

`ilink.py qrcode` prints `QR_IMAGE:<path>` when the server returns a data-URI
image, or `QR_URL:<url>` when the server returns a scan URL. Xiaodou can show
local PNG images directly in chat via its file/image delivery UI, so when only
`QR_URL:` is returned this script tries to persist a local PNG at
`$ILINK_DATA_DIR/qrcode.png` using (in order):
  1. Direct download if the URL responds with `Content-Type: image/*`;
  2. Local `qrencode` CLI if installed;
  3. Python `qrcode` package if installed.

All original lines from `ilink.py qrcode` (`QR_URL:...`, `QR_CODE:...`, etc.)
are preserved on stdout, plus `QR_IMAGE:<path>` when a local PNG is produced.
"""
import os
import shutil
import subprocess
import sys
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, "..", ".."))


def get_data_dir():
    return os.environ.get("ILINK_DATA_DIR") or os.path.join(REPO_DIR, "data")


def get_client_path():
    return os.environ.get("ILINK_CLIENT") or os.path.join(REPO_DIR, "ilink.py")


def _try_save_qr_png(url, out_path):
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    # 1. If the URL itself serves an image, download it directly.
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype.startswith("image/"):
                data = resp.read()
                if data:
                    with open(out_path, "wb") as f:
                        f.write(data)
                    return True
    except Exception:
        pass

    # 2. Try `qrencode` CLI if present.
    if shutil.which("qrencode"):
        try:
            r = subprocess.run(
                ["qrencode", "-o", out_path, "-s", "8", "-m", "2", url],
                capture_output=True, timeout=10,
            )
            if r.returncode == 0 and os.path.exists(out_path):
                return True
        except Exception:
            pass

    # 3. Try Python `qrcode` library if installed.
    try:
        import qrcode  # type: ignore
        img = qrcode.make(url)
        img.save(out_path)
        if os.path.exists(out_path):
            return True
    except Exception:
        pass

    return False


def main():
    env = dict(os.environ)
    ddir = get_data_dir()
    env["ILINK_DATA_DIR"] = ddir
    r = subprocess.run(
        [sys.executable, get_client_path(), "qrcode"],
        capture_output=True, text=True, timeout=30, env=env,
    )
    if r.stderr:
        sys.stderr.write(r.stderr)
    if r.returncode != 0:
        if r.stdout:
            sys.stdout.write(r.stdout)
        return r.returncode

    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    has_image = any(ln.startswith("QR_IMAGE:") for ln in lines)
    qr_url = next((ln[len("QR_URL:"):] for ln in lines if ln.startswith("QR_URL:")), None)

    for ln in lines:
        print(ln)

    if not has_image and qr_url:
        out_path = os.path.join(ddir, "qrcode.png")
        if _try_save_qr_png(qr_url, out_path):
            print(f"QR_IMAGE:{out_path}")
        else:
            print(
                "QR_IMAGE_HINT: install `qrcode[pil]` or `qrencode` to render "
                "a local PNG, or send QR_URL directly to the user.",
                file=sys.stderr,
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
