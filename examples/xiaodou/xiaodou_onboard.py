#!/usr/bin/env python3
"""Non-blocking onboarding state machine for Xiaodou (QR login -> owner bind).

Why this exists:
  In Xiaodou's cloud computer, a single Bash tool call blocks until the command
  exits (and times out at 300s). Running `ilink.py login` (up to 300s) or
  `ilink.py bind` (up to 600s) synchronously prevents Xiaodou from sending the
  QR code image or binding prompt to the user before the command finishes.

  This module splits onboarding cleanly:
    * `xiaodou-onboard.sh start` fetches the QR code (rendering local PNG via
      `xiaodou-qrcode.py`) and spawns `xiaodou_onboard.py run` detached via
      `setsid`, then returns immediately in ~1-2s so Xiaodou can show the QR
      image to the user right away.
    * The detached runner executes `ilink.py login <qrcode>` and, the instant
      `LOGIN_OK` lands, seamlessly starts `ilink.py bind 600` (if `owner.json`
      is not bound yet) so the user can scan + send one WeChat message in a
      single continuous flow.
    * `xiaodou-onboard.sh status` reports structured JSON with the live state:
        WAITING_SCAN | BIND_WAITING | DONE | LOGIN_FAILED | BIND_TIMEOUT |
        BIND_FAILED | IDLE
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, "..", ".."))

ONBOARD_STATUS_NAME = "onboard-status.json"
ONBOARD_PID_NAME = "onboard.pid"


def get_data_dir():
    return os.environ.get("ILINK_DATA_DIR") or os.path.join(REPO_DIR, "data")


def get_state_dir():
    return (
        os.environ.get("ILINK_HOOK_STATE_DIR")
        or os.environ.get("ILINK_HOOK_STATE")
        or os.path.join(REPO_DIR, "state")
    )


def get_client_path():
    return os.environ.get("ILINK_CLIENT") or os.path.join(REPO_DIR, "ilink.py")


def _atomic_write_json(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _has_owner(ddir):
    data = _load_json(os.path.join(ddir, "owner.json"))
    if data.get("owner_id"):
        return str(data["owner_id"])
    for item in data.get("owner_ids") or []:
        if item:
            return str(item)
    return None


def _has_token(ddir):
    data = _load_json(os.path.join(ddir, "session.json"))
    return bool(data.get("bot_token"))


def _pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def _sub_env(state_dir, ddir):
    env = dict(os.environ)
    env["ILINK_DATA_DIR"] = ddir
    env["ILINK_HOOK_STATE_DIR"] = state_dir
    return env


def _write_status(state_dir, payload):
    payload = dict(payload)
    payload["updated_at"] = int(time.time())
    _atomic_write_json(os.path.join(state_dir, ONBOARD_STATUS_NAME), payload)


def _clear_stale_token_alert(ddir):
    """Clear pre-scan token_expired markers after a fresh QR login/bind."""
    try:
        os.remove(os.path.join(ddir, "rescan-needed"))
    except OSError:
        pass
    alert_path = os.path.join(ddir, "alert-state.json")
    data = _load_json(alert_path)
    if data and (int(data.get("exp_since") or 0) > 0 or int(data.get("exp_last") or 0) > 0):
        data["exp_since"] = 0
        data["exp_last"] = 0
        try:
            _atomic_write_json(alert_path, data)
        except OSError:
            pass


def _ensure_receiver_started(state_dir, ddir):
    """Best-effort auto-start of resident receiver right after onboarding completes."""
    if os.environ.get("ILINK_ONBOARD_NO_AUTO_START") == "1":
        return None
    recv_sh = os.path.join(SCRIPT_DIR, "xiaodou-receiver.sh")
    try:
        r = subprocess.run(
            ["bash", recv_sh, "ensure"],
            capture_output=True, text=True, timeout=15,
            env=_sub_env(state_dir, ddir),
        )
        return (r.stdout or "").strip() or (r.stderr or "").strip()
    except Exception as e:
        return f"RECEIVER_AUTO_START_WARN:{type(e).__name__}: {e}"


def run_worker(args):
    state_dir = get_state_dir()
    ddir = get_data_dir()
    os.makedirs(state_dir, exist_ok=True)
    os.makedirs(ddir, exist_ok=True)

    pid_path = os.path.join(state_dir, ONBOARD_PID_NAME)
    with open(pid_path, "w", encoding="utf-8") as f:
        f.write(f"{os.getpid()}\n")

    base = {
        "pid": os.getpid(),
        "qr_code": args.qr_code or "",
        "qr_url": args.qr_url or "",
        "qr_image": args.qr_image or "",
        "owner_id": _has_owner(ddir) or "",
        "detail": "",
    }
    env = _sub_env(state_dir, ddir)

    def _run_bind_step():
        owner = _has_owner(ddir)
        if owner and not os.path.exists(os.path.join(ddir, "bind_state.json")):
            _clear_stale_token_alert(ddir)
            recv_note = _ensure_receiver_started(state_dir, ddir)
            base["state"] = "DONE"
            base["owner_id"] = owner
            base["detail"] = f"ALREADY_BOUND:{owner}"
            if recv_note:
                base["receiver"] = recv_note
            _write_status(state_dir, base)
            return 0

        base["state"] = "BIND_WAITING"
        base["detail"] = f"Waiting up to {args.bind_secs}s for owner's first WeChat message"
        _write_status(state_dir, base)
        try:
            r = subprocess.run(
                [sys.executable, get_client_path(), "bind", str(args.bind_secs)],
                capture_output=True, text=True,
                timeout=max(60, int(args.bind_secs) + 90),
                env=env,
            )
        except Exception as e:
            base["state"] = "BIND_FAILED"
            base["detail"] = f"bind exception: {type(e).__name__}: {e}"
            _write_status(state_dir, base)
            return 1

        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        last = lines[-1] if lines else ""
        if r.returncode == 0:
            owner = _has_owner(ddir) or ""
            if not owner:
                for ln in reversed(lines):
                    if ln.startswith("BIND_OK:"):
                        owner = ln.split(":", 1)[1].strip()
                        break
                    if ln.startswith("ALREADY_BOUND:"):
                        owner = ln.split(":", 1)[1].strip()
                        break
            _clear_stale_token_alert(ddir)
            recv_note = _ensure_receiver_started(state_dir, ddir)
            base["state"] = "DONE"
            base["owner_id"] = owner
            base["detail"] = last or "BIND_OK"
            if recv_note:
                base["receiver"] = recv_note
            _write_status(state_dir, base)
            return 0
        if r.returncode == 3 or "BIND_TIMEOUT" in out:
            base["state"] = "BIND_TIMEOUT"
            base["detail"] = "BIND_TIMEOUT: no WeChat message received within binding window"
            _write_status(state_dir, base)
            return 3
        base["state"] = "BIND_FAILED"
        base["detail"] = last[:300] or f"bind exited {r.returncode}"
        _write_status(state_dir, base)
        return 1

    try:
        if args.mode == "bind-only":
            return _run_bind_step()

        base["state"] = "WAITING_SCAN"
        base["detail"] = f"Waiting up to {args.login_secs}s for WeChat QR confirmation"
        _write_status(state_dir, base)
        try:
            r = subprocess.run(
                [sys.executable, get_client_path(), "login",
                 args.qr_code, str(args.login_secs)],
                capture_output=True, text=True,
                timeout=max(60, int(args.login_secs) + 90),
                env=env,
            )
        except Exception as e:
            base["state"] = "LOGIN_FAILED"
            base["detail"] = f"login exception: {type(e).__name__}: {e}"
            _write_status(state_dir, base)
            return 1

        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        last = lines[-1] if lines else ""
        if r.returncode != 0 or "LOGIN_OK" not in out:
            base["state"] = "LOGIN_FAILED"
            base["detail"] = last[:300] or f"login exited {r.returncode}"
            _write_status(state_dir, base)
            return 1

        # Login succeeded! Clear stale token-expiry markers and continue into owner binding.
        _clear_stale_token_alert(ddir)
        return _run_bind_step()
    finally:
        try:
            if os.path.exists(pid_path):
                with open(pid_path, "r", encoding="utf-8") as f:
                    if f.read().strip() == str(os.getpid()):
                        os.remove(pid_path)
        except OSError:
            pass


def get_status():
    state_dir = get_state_dir()
    ddir = get_data_dir()
    st_path = os.path.join(state_dir, ONBOARD_STATUS_NAME)
    st = _load_json(st_path)
    pid = st.get("pid")
    alive = _pid_alive(pid)
    has_tok = _has_token(ddir)
    owner = _has_owner(ddir)
    bind_pending = os.path.exists(os.path.join(ddir, "bind_state.json"))

    state = st.get("state") or "IDLE"
    # Reconcile state with ground-truth files on disk.
    if state in ("WAITING_SCAN", "BIND_WAITING") and not alive:
        if has_tok and owner and not bind_pending:
            state = "DONE"
        elif has_tok and (not owner or bind_pending):
            state = "BIND_INTERRUPTED"
        else:
            state = "LOGIN_INTERRUPTED"
    elif state == "IDLE" and has_tok and owner and not bind_pending:
        state = "DONE"

    out = {
        "state": state,
        "worker_alive": alive,
        "pid": pid if alive else None,
        "has_session": has_tok,
        "owner_id": owner or st.get("owner_id") or "",
        "qr_image": st.get("qr_image") or "",
        "qr_url": st.get("qr_url") or "",
        "qr_code": st.get("qr_code") or "",
        "detail": st.get("detail") or "",
        "updated_at": st.get("updated_at") or 0,
    }
    return out


def stop_worker():
    state_dir = get_state_dir()
    pid_path = os.path.join(state_dir, ONBOARD_PID_NAME)
    pid = None
    if os.path.exists(pid_path):
        try:
            with open(pid_path, "r", encoding="utf-8") as f:
                pid = int(f.read().strip())
        except Exception:
            pid = None
    if pid and _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(10):
                if not _pid_alive(pid):
                    break
                time.sleep(0.15)
            if _pid_alive(pid):
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        os.remove(pid_path)
    except FileNotFoundError:
        pass
    return {"stopped": True, "pid": pid}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="xiaodou_onboard.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Detached login -> bind runner")
    p_run.add_argument("--mode", choices=("login-and-bind", "bind-only"),
                       default="login-and-bind")
    p_run.add_argument("--qr-code", default="")
    p_run.add_argument("--qr-url", default="")
    p_run.add_argument("--qr-image", default="")
    p_run.add_argument("--login-secs", type=int, default=300)
    p_run.add_argument("--bind-secs", type=int, default=600)

    sub.add_parser("status", help="Inspect onboarding status JSON")
    sub.add_parser("stop", help="Stop any running onboarding worker")

    args = parser.parse_args(argv)
    if args.cmd == "run":
        return run_worker(args)
    if args.cmd == "status":
        print(json.dumps(get_status(), ensure_ascii=False))
        return 0
    if args.cmd == "stop":
        print(json.dumps(stop_worker(), ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
