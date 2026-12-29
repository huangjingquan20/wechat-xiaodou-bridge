#!/usr/bin/env python3
"""Atomic queue, micro-wait, alert, memory, and monitor CLI for Xiaodou.

Designed specifically for ByteDance Xiaodou's cloud-computer runtime:
  * Standard library only (no jq required, though shell scripts remain compatible).
  * Shares `state/ilink-queue.lock` with `daemon.py --queue-only` so enqueue,
    claim, recheck, and stale-processing recovery are strictly race-free.
  * Supports micro-wait (`check --wait 45 --auto-claim`) inside 1-minute Cron
    turns so cold-start replies land in ~10-15s without Cron overlap.
  * Keeps `chatlog.md` and `shared-context.md` / `memory-events.jsonl` compatible
    with `ilink.py health`, `ilink.py stats`, and `ilink.py rotate-chatlog`.
"""
import argparse
import contextlib
from datetime import datetime, timedelta, timezone
import json
import hashlib
import os
import re
import subprocess
import sys
import time
import uuid

try:
    import fcntl
except ImportError:  # non-Unix fallback for local tests
    fcntl = None

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, "..", ".."))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

try:
    import xiaodou_latency as latency
except ImportError:  # Standalone copies can still claim and send messages.
    latency = None

try:
    import xiaodou_memory as xm
except Exception:  # fallback if standalone copy omits sibling module
    xm = None

DRIVER_LOCK_NAME = "ilink-driver.lock"
QUEUE_LOCK_NAME = "ilink-queue.lock"
CRON_WAIT_LOCK_NAME = "ilink-cron-wait.lock"
CRON_RELAY_NAME = "ilink-cron-relay.json"
PENDING_NAME = "ilink-pending.json"
PROCESSING_NAME = "ilink-processing.json"
WARM_NAME = "ilink-warm.json"
RECEIVER_HB_NAME = "ilink-receiver-heartbeat"
RECEIVER_PID_NAME = "ilink-receiver.pid"
ALERT_STATE_NAME = "alert-state.json"
POLL_LOG_NAME = "poll.log"
SHARED_CONTEXT_NAME = "shared-context.md"
MEMORY_EVENTS_NAME = "memory-events.jsonl"
CHATLOG_NAME = "chatlog.md"
SCHEDULE_NAME = "ilink-scheduled.json"
SCHEDULE_RUN_LOCK_NAME = "ilink-schedule-run.lock"
WINDOW_NUDGE_NAME = "ilink-window-nudge.json"

PROCESSING_STALE_SECS = 600
WARM_HEARTBEAT_FRESH_SECS = 45
POLL_ERROR_ALERT_SECS = 600
ALERT_REPEAT_SECS = 3600
MEMORY_EVENTS_MAX_LINES = 200
SCHEDULE_GRACE_SECS_DEFAULT = 3600
SCHEDULE_MAX_RETRIES = 5

# 23h proactive-message window keepalive (hourly Cron -> `window nudge`).
# After WINDOW_NUDGE_AFTER_SECS of owner silence, send one short reminder
# asking the owner to reply, which re-activates the 24h window. The Cron runs
# hourly at minute WINDOW_CRON_MINUTE; if the next tick would land inside
# WINDOW_NUDGE_MARGIN_SECS of the 23h cutoff, the nudge goes out one tick early.
WINDOW_NUDGE_AFTER_SECS_DEFAULT = 81000  # 22h30
WINDOW_TTL_SECS_DEFAULT = 82800          # 23h
WINDOW_NUDGE_MARGIN_SECS_DEFAULT = 900   # 15 min safety margin before expiry
WINDOW_CRON_MINUTE_DEFAULT = 7           # matches the recommended `7 * * * *` Cron
WINDOW_NUDGE_TEXT_DEFAULT = (
    "在吗～回我一句呗，随便说点什么都行，"
    "不然等一会儿我想主动找你的时候，窗口就过期啦。"
)
WINDOW_NUDGE_MAX_ATTEMPTS = 3  # bounded retries for a failed send per owner message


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


def _atomic_json_write(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


@contextlib.contextmanager
def queue_lock(state_dir):
    os.makedirs(state_dir, exist_ok=True)
    if fcntl is None:
        yield
        return
    lock_path = os.path.join(state_dir, QUEUE_LOCK_NAME)
    with open(lock_path, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _try_acquire_nb_lock(lock_path):
    """Non-blocking exclusive flock. Returns open file handle or None."""
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    if fcntl is None:
        return open(lock_path, "a+", encoding="utf-8")
    f = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


def _is_flock_held_by_other(lock_path):
    """Return True iff another process currently holds an exclusive flock."""
    if fcntl is None or not os.path.exists(lock_path):
        return False
    try:
        f = open(lock_path, "a+", encoding="utf-8")
    except OSError:
        return False
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        f.close()


def _append_poll_log(ddir, line):
    os.makedirs(ddir, exist_ok=True)
    path = os.path.join(ddir, POLL_LOG_NAME)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {line}\n")
    except OSError:
        pass


def _read_queue_strict(path, ddir=None, label="PENDING_CORRUPT", quarantine=True,
                       timing=None):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return [], False
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("msgs"), list):
        if quarantine:
            iso = f"{path}.corrupt-{int(time.time())}-{os.getpid()}"
            try:
                os.replace(path, iso)
                if ddir:
                    _append_poll_log(
                        ddir, f"{label}: {path} unparseable, quarantined as {iso}"
                    )
            except OSError:
                pass
        return [], True
    if timing is not None and isinstance(data.get("timing"), dict):
        timing.update(data["timing"])
    return data["msgs"], False


def _merge_msgs(existing, incoming):
    seen = set()
    out = []
    for m in list(existing) + list(incoming):
        mid = m.get("message_id") if isinstance(m, dict) else None
        if mid is None:
            out.append(m)
            continue
        try:
            mid = (m.get("from_user_id"), mid)
            if mid in seen:
                continue
            seen.add(mid)
        except TypeError:
            pass
        out.append(m)
    return out


def _load_alert_state(ddir):
    path = os.path.join(ddir, ALERT_STATE_NAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_alert_state(ddir, state):
    path = os.path.join(ddir, ALERT_STATE_NAME)
    try:
        _atomic_json_write(path, state)
    except OSError:
        pass


def _touch_file(path):
    """Refresh mtime and (on POSIX) ctime to renew processing lease."""
    os.utime(path, None)


def recover_stale_processing(state_dir, ddir, now=None,
                             stale_secs=PROCESSING_STALE_SECS):
    if now is None:
        now = int(time.time())
    proc_path = os.path.join(state_dir, PROCESSING_NAME)
    pending_path = os.path.join(state_dir, PENDING_NAME)
    recovered = False
    with queue_lock(state_dir):
        if not os.path.exists(proc_path):
            return False
        try:
            ctime = int(os.stat(proc_path).st_ctime)
        except OSError:
            return False
        if (now - ctime) <= stale_secs:
            return False
        proc_msgs, _ = _read_queue_strict(
            proc_path, ddir=ddir, label="PROCESSING_CORRUPT"
        )
        pending_msgs, _ = _read_queue_strict(pending_path, ddir=ddir)
        merged = _merge_msgs(proc_msgs, pending_msgs)
        if merged:
            _atomic_json_write(pending_path, {"msgs": merged})
        try:
            os.remove(proc_path)
        except FileNotFoundError:
            pass
        recovered = bool(proc_msgs)
    if recovered:
        st = _load_alert_state(ddir)
        if not int(st.get("stuck_since") or 0):
            st["stuck_since"] = max(1, int(now) - int(stale_secs))
            _save_alert_state(ddir, st)
        _append_poll_log(
            ddir,
            "STALE_PROCESSING_RECOVERED: recycled stale processing batch to pending",
        )
    return recovered


def warm_alive(state_dir, now=None):
    if now is None:
        now = int(time.time())
    warm_path = os.path.join(state_dir, WARM_NAME)
    if not os.path.exists(warm_path):
        return False
    try:
        with open(warm_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        hb = int(data.get("heartbeat") or 0)
        until_n = int(data.get("until") or 0)
    except Exception:
        return False
    return (now - hb) <= WARM_HEARTBEAT_FRESH_SECS and until_n > now


def _collect_due_alerts(ddir, has_pending, now=None, consume=False):
    """Evaluate closed-loop alerts from alert-state.json.

    When consume=True, updates *_last timestamps and clears pending_recovered
    so the same alert is not emitted twice within its throttle window.
    """
    if now is None:
        now = int(time.time())
    st = _load_alert_state(ddir)
    alerts = []
    changed = False

    exp_since = int(st.get("exp_since") or 0)
    exp_last = int(st.get("exp_last") or 0)
    if exp_since > 0:
        if exp_last == 0:
            alerts.append({"kind": "token_expired", "repeat": False, "hours": 0})
            if consume:
                st["exp_last"] = now
                changed = True
        elif (now - exp_last) >= ALERT_REPEAT_SECS:
            alerts.append({
                "kind": "token_expired",
                "repeat": True,
                "hours": max(1, (now - exp_since) // 3600),
            })
            if consume:
                st["exp_last"] = now
                changed = True

    err_since = int(st.get("err_since") or 0)
    err_last = int(st.get("err_last") or 0)
    if err_since > 0 and (now - err_since) >= POLL_ERROR_ALERT_SECS:
        if err_last == 0 or (now - err_last) >= ALERT_REPEAT_SECS:
            alerts.append({
                "kind": "poll_failing",
                "minutes": max(1, (now - err_since) // 60),
            })
            if consume:
                st["err_last"] = now
                changed = True

    rec = st.get("pending_recovered")
    if isinstance(rec, dict) and rec.get("kind"):
        alerts.append({
            "kind": "recovered",
            "recovered_kind": rec.get("kind"),
            "minutes": int(rec.get("minutes") or 0),
        })
        if consume:
            st.pop("pending_recovered", None)
            changed = True

    stuck_since = int(st.get("stuck_since") or 0)
    stuck_last = int(st.get("stuck_last") or 0)
    if (has_pending and stuck_since > 0
            and (now - stuck_since) >= PROCESSING_STALE_SECS
            and (stuck_last == 0 or (now - stuck_last) >= ALERT_REPEAT_SECS)):
        alerts.append({
            "kind": "stuck_alert",
            "stuck_minutes": max(1, (now - stuck_since) // 60),
        })
        if consume:
            st["stuck_last"] = now
            changed = True

    if consume and changed:
        _save_alert_state(ddir, st)
    return alerts


def _summarize_batch(msgs):
    first_mid = None
    from_uid = ""
    latest_ctx = ""
    for m in msgs:
        if not isinstance(m, dict):
            continue
        if first_mid is None and m.get("message_id") is not None:
            first_mid = str(m["message_id"])
        if not from_uid and m.get("from_user_id"):
            from_uid = str(m["from_user_id"])
        if m.get("context_token"):
            latest_ctx = str(m["context_token"])
    return {
        "count": len(msgs),
        "from_user_id": from_uid,
        "first_message_id": first_mid,
        "latest_context_token": latest_ctx,
        "msgs": [{k: v for k, v in m.items() if k != "_received_ms"}
                 if isinstance(m, dict) else m for m in msgs],
    }


def load_cold_context(state_dir, ddir, chatlog_lines=30,
                      shared_max_age_hours=6, query="", user_id="owner", now=None):
    """Read Mem0-compressed context (or raw tail if memory compression disabled)."""
    if xm is not None and xm.is_memory_enabled():
        return xm.build_compressed_context(
            state_dir, ddir,
            query=query,
            user_id=user_id,
            chatlog_lines=chatlog_lines,
            shared_max_age_hours=shared_max_age_hours,
            now=now,
        )
    if now is None:
        now = int(time.time())
    chatlog_path = os.path.join(ddir, CHATLOG_NAME)
    recent_chatlog = []
    try:
        with open(chatlog_path, "r", encoding="utf-8", errors="replace") as f:
            lines = [ln.rstrip("\r\n") for ln in f if ln.strip()]
        recent_chatlog = lines[-max(1, int(chatlog_lines)):]
    except OSError:
        recent_chatlog = []

    shared_path = os.path.join(state_dir, SHARED_CONTEXT_NAME)
    shared_text = None
    shared_status = "missing"
    if os.path.exists(shared_path):
        try:
            with open(shared_path, "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
            updated_at = None
            for ln in raw.splitlines()[:30]:
                if ln.startswith("updated_at:"):
                    updated_at = ln.split(":", 1)[1].strip()
                    break
            if updated_at:
                ts = datetime.fromisoformat(
                    updated_at.replace("Z", "+00:00")
                ).timestamp()
                age = max(0, now - int(ts))
            else:
                age = max(0, now - int(os.stat(shared_path).st_mtime))
            if age <= int(shared_max_age_hours * 3600):
                shared_text = raw
                shared_status = "fresh"
            else:
                shared_status = "stale"
        except Exception:
            shared_status = "unreadable"

    return {
        "chatlog_path": chatlog_path,
        "recent_chatlog": recent_chatlog,
        "shared_context_path": shared_path,
        "shared_context_status": shared_status,
        "shared_context": shared_text,
        "compression": {"enabled": False},
    }


def get_primary_owner(ddir):
    """Return the primary allowlisted owner_id from data/owner.json, or ''."""
    try:
        with open(os.path.join(ddir, "owner.json"), "r", encoding="utf-8") as f:
            owners = json.load(f)
        if not isinstance(owners, dict):
            return ""
        primary = owners.get("owner_id") or (owners.get("owner_ids") or [""])[0]
        return str(primary or "").strip()
    except Exception:
        return ""


def _append_chatlog_lines(ddir, user_text="", bot_text=""):
    if not user_text and not bot_text:
        return 0
    os.makedirs(ddir, exist_ok=True)
    chatlog_path = os.path.join(ddir, CHATLOG_NAME)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    lines = []
    if user_text:
        clean_u = " ".join(str(user_text).splitlines()).strip()
        if clean_u:
            lines.append(f"[{stamp}] 用户：{clean_u}\n")
    if bot_text:
        clean_b = " ".join(str(bot_text).splitlines()).strip()
        if clean_b:
            lines.append(f"[{stamp}] 我：{clean_b}\n")
    if lines:
        with open(chatlog_path, "a", encoding="utf-8") as f:
            f.writelines(lines)
    return len(lines)


def _sender_dirs(state_dir, ddir, uid):
    """Keep the bound owner's existing files. Isolate additional accounts."""
    try:
        with open(os.path.join(ddir, "owner.json"), encoding="utf-8") as f:
            owners = json.load(f)
        primary = owners.get("owner_id") or (owners.get("owner_ids") or [""])[0]
    except FileNotFoundError:
        return state_dir, ddir  # standalone fixtures without an owner file
    except (OSError, ValueError, AttributeError, TypeError):
        primary = None
    if not uid or uid == primary:
        return state_dir, ddir
    key = hashlib.sha256(uid.encode()).hexdigest()
    return tuple(os.path.join(base, "senders", key) for base in (state_dir, ddir))


def _partition(msgs, uid):
    selected, rest = [], []
    for msg in msgs:
        (selected if msg.get("from_user_id") == uid else rest).append(msg)
    return selected, rest


def _save_remaining(path, rest):
    if rest:
        _atomic_json_write(path, {"msgs": rest})
    else:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)


def claim_pending(state_dir, ddir, now=None, cold=False, session=None, expected_sender=None):
    """Atomically move pending -> processing under queue lock and touch lease."""
    del session  # accepted for CLI compatibility; no brittle session-token fencing
    if now is None:
        now = int(time.time())
    recover_stale_processing(state_dir, ddir, now=now)
    pending_path = os.path.join(state_dir, PENDING_NAME)
    proc_path = os.path.join(state_dir, PROCESSING_NAME)

    with queue_lock(state_dir):
        if os.path.exists(proc_path):
            return {"claimed": False, "reason": "processing_in_flight"}
        msgs, _ = _read_queue_strict(pending_path, ddir=ddir)
        if not msgs:
            return {"claimed": False, "reason": "empty"}
        if expected_sender and msgs[0].get("from_user_id") != expected_sender:
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(state_dir, WARM_NAME))
            return {"claimed": False, "reason": "sender_changed"}
        if cold:
            if warm_alive(state_dir, now):
                return {"claimed": False, "reason": "warm_worker_active"}
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(state_dir, WARM_NAME))
        msgs, rest = _partition(msgs, msgs[0].get("from_user_id"))
        processing = {"msgs": msgs}
        if latency:
            processing["timing"] = {"claimed": latency.now_ms()}
        _atomic_json_write(proc_path, processing)
        _touch_file(proc_path)
        _save_remaining(pending_path, rest)

    batch = _summarize_batch(msgs)
    batch["claimed"] = True
    stuck_alerts = [
        a for a in _collect_due_alerts(ddir, has_pending=True, now=now, consume=True)
        if a.get("kind") == "stuck_alert"
    ]
    if stuck_alerts:
        batch["stuck_alert"] = stuck_alerts[0]
    return batch


def recheck_and_merge(state_dir, ddir):
    """Pre-send recheck: merge any newly arrived pending msgs into processing."""
    pending_path = os.path.join(state_dir, PENDING_NAME)
    proc_path = os.path.join(state_dir, PROCESSING_NAME)
    with queue_lock(state_dir):
        new_msgs, _ = _read_queue_strict(pending_path, ddir=ddir)
        if not new_msgs:
            return {"has_new": False, "new_count": 0}
        timing = {}
        proc_msgs, _ = _read_queue_strict(
            proc_path, ddir=ddir, label="PROCESSING_CORRUPT", timing=timing
        )
        if not proc_msgs:
            return {"has_new": False, "new_count": 0, "reason": "not_claimed"}
        new_msgs, rest = _partition(new_msgs, proc_msgs[0].get("from_user_id"))
        if not new_msgs:
            return {"has_new": False, "new_count": 0, "reason": "other_sender"}
        merged = _merge_msgs(proc_msgs, new_msgs)
        _atomic_json_write(proc_path, {"msgs": merged, "timing": timing})
        _touch_file(proc_path)
        _save_remaining(pending_path, rest)
    summary = _summarize_batch(merged)
    summary["has_new"] = True
    summary["new_count"] = len(new_msgs)
    summary["new_msgs"] = _summarize_batch(new_msgs)["msgs"]
    return summary


def touch_processing(state_dir):
    proc_path = os.path.join(state_dir, PROCESSING_NAME)
    with queue_lock(state_dir):
        if not os.path.exists(proc_path):
            return {"ok": False, "reason": "no_processing_file"}
        _touch_file(proc_path)
        return {"ok": True, "touched": True, "ts": int(time.time())}


def complete_processing(state_dir, ddir, user_text=None, bot_text=None,
                        events=None, write_chatlog=True, user_id="owner", ref=""):
    """Remove ilink-processing.json, append chatlog/events, consolidate & compact Mem0."""
    proc_path = os.path.join(state_dir, PROCESSING_NAME)
    pending_path = os.path.join(state_dir, PENDING_NAME)
    removed = False
    pending_empty = True
    proc_ref = ref
    sender = ""
    queue_dir = state_dir
    with queue_lock(state_dir):
        if os.path.exists(proc_path):
            p_in, _ = _read_queue_strict(proc_path, ddir=ddir, quarantine=False)
            if p_in:
                sender = p_in[0].get("from_user_id") or ""
            if not proc_ref:
                if p_in and isinstance(p_in[0], dict) and p_in[0].get("message_id") is not None:
                    proc_ref = str(p_in[0]["message_id"])
            removed = True
        p_msgs, _ = _read_queue_strict(pending_path, ddir=ddir, quarantine=False)
        pending_empty = len(p_msgs) == 0

    if pending_empty:
        st = _load_alert_state(ddir)
        if int(st.get("stuck_since") or 0) > 0:
            st["stuck_since"] = 0
            st["stuck_last"] = 0
            _save_alert_state(ddir, st)

    state_dir, ddir = _sender_dirs(state_dir, ddir, sender)
    chatlog_written = 0
    if write_chatlog:
        chatlog_written = _append_chatlog_lines(ddir, user_text=user_text, bot_text=bot_text)

    events_written = 0
    if events:
        os.makedirs(state_dir, exist_ok=True)
        ev_path = os.path.join(state_dir, MEMORY_EVENTS_NAME)
        tz8 = timezone(timedelta(hours=8))
        now_iso = datetime.now(tz8).isoformat(timespec="seconds")
        valid_rows = []
        for ev in list(events)[:3]:
            if not isinstance(ev, dict) or not ev.get("content"):
                continue
            row = {
                "ts": ev.get("ts") or now_iso,
                "source": ev.get("source") or "wechat",
                "type": ev.get("type") or "fact",
                "content": str(ev["content"]).strip(),
                "ref": str(ev.get("ref") or ""),
                "status": ev.get("status") or "new",
            }
            valid_rows.append(json.dumps(row, ensure_ascii=False) + "\n")
        if valid_rows:
            existing_lines = []
            try:
                with open(ev_path, "r", encoding="utf-8", errors="replace") as f:
                    existing_lines = f.readlines()
            except OSError:
                existing_lines = []
            combined = (existing_lines + valid_rows)[-MEMORY_EVENTS_MAX_LINES:]
            tmp = f"{ev_path}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(combined)
            os.replace(tmp, ev_path)
            events_written = len(valid_rows)

    mem_out = None
    compacted = False
    warm_handoff = False
    warm_handoff_reason = None
    if xm is not None and xm.is_memory_enabled():
        mem_res = xm.record_turn(
            state_dir, ddir,
            user_text=user_text or "",
            bot_text=bot_text or "",
            events=events,
            user_id=user_id,
            source="wechat",
            ref=proc_ref,
        )
        mem_out = mem_res.get("memory")
        compacted = bool(mem_res.get("compacted"))

        warm_info = xm.record_warm_turn(
            state_dir,
            chars_added=len(str(user_text or "")) + len(str(bot_text or "")),
            pending_remaining=not pending_empty,
        )
        warm_handoff = bool(warm_info.get("warm_handoff"))
        warm_handoff_reason = warm_info.get("warm_handoff_reason")
        if warm_handoff:
            if not compacted:
                comp_res = xm.compact_context(state_dir, ddir, user_id=user_id, force=True)
                compacted = bool(comp_res.get("compacted"))
            xm.reset_warm_session(state_dir)

    with queue_lock(queue_dir):
        if removed:
            with contextlib.suppress(FileNotFoundError):
                os.remove(proc_path)
        pending, _ = _read_queue_strict(pending_path, quarantine=False)
        pending_empty = not pending
        if sender and pending and pending[0].get("from_user_id") not in (None, sender):
            warm_handoff, warm_handoff_reason = True, "sender_changed"
        if warm_handoff:
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(queue_dir, WARM_NAME))

    out = {
        "ok": True,
        "processing_removed": removed,
        "chatlog_lines_written": chatlog_written,
        "events_written": events_written,
        "pending_remaining": not pending_empty,
        "compacted": compacted,
        "warm_handoff": warm_handoff,
    }
    if mem_out is not None:
        out["memory"] = mem_out
    if warm_handoff_reason:
        out["warm_handoff_reason"] = warm_handoff_reason
    return out


def _batch_query(msgs):
    """Prioritize the latest clarification over long quotes and attachments."""
    parts = []
    for key in ("text", "quoted_text", "file_name"):
        for msg in reversed(msgs):
            if isinstance(msg, dict):
                value = str(msg.get(key) or "").strip()
                if value:
                    parts.append(value if len(value) <= 250 else value[:100] + " " + value[-149:])
    return " ".join(parts)[:500]


def _check_once(state_dir, ddir, auto_claim=False, chatlog_lines=30,
                shared_max_age_hours=6, now=None):
    cur_now = int(time.time()) if now is None else int(now)
    recover_stale_processing(state_dir, ddir, now=cur_now)

    pending_path = os.path.join(state_dir, PENDING_NAME)
    proc_path = os.path.join(state_dir, PROCESSING_NAME)

    with queue_lock(state_dir):
        pending_msgs, _ = _read_queue_strict(pending_path, ddir=ddir)
        has_pending = len(pending_msgs) > 0
        has_proc = os.path.exists(proc_path)

    due_alerts = _collect_due_alerts(
        ddir, has_pending=has_pending, now=cur_now, consume=False
    )
    non_stuck_alerts = [a for a in due_alerts if a.get("kind") != "stuck_alert"]

    is_warm = warm_alive(state_dir, now=cur_now)
    if is_warm and not non_stuck_alerts:
        return {"action": "no_work", "reason": "warm_worker_active"}

    if has_proc and not non_stuck_alerts:
        return {"action": "no_work", "reason": "processing_in_flight"}

    if has_pending and not is_warm and not has_proc:
        if auto_claim:
            batch = claim_pending(state_dir, ddir, now=cur_now, cold=True)
            if not batch.get("claimed"):
                if non_stuck_alerts:
                    alerts = _collect_due_alerts(
                        ddir, has_pending=False, now=cur_now, consume=True
                    )
                    return {"action": "alert", "alerts": alerts}
                return {
                    "action": "no_work",
                    "reason": batch.get("reason", "already_claimed"),
                }
            alerts = _collect_due_alerts(
                ddir, has_pending=True, now=cur_now, consume=True
            )
            if batch.get("stuck_alert") and not any(
                a.get("kind") == "stuck_alert" for a in alerts
            ):
                alerts.append(batch["stuck_alert"])
            context_start = time.perf_counter()
            query_text = _batch_query(batch.get("msgs") or [])
            mem_dir, chat_dir = _sender_dirs(state_dir, ddir, batch["from_user_id"])
            if xm is not None and xm.is_memory_enabled():
                xm.reset_warm_session(mem_dir, now=cur_now)
            ctx = load_cold_context(
                mem_dir, chat_dir,
                chatlog_lines=chatlog_lines,
                shared_max_age_hours=shared_max_age_hours,
                query=query_text,
                now=cur_now,
            )
            if latency:
                context_ms = (time.perf_counter() - context_start) * 1000
                with contextlib.suppress(OSError), queue_lock(state_dir):
                    timing = {}
                    msgs, _ = _read_queue_strict(proc_path, quarantine=False, timing=timing)
                    if msgs and _summarize_batch(msgs)["first_message_id"] == batch["first_message_id"]:
                        timing["context"] = round(context_ms, 2)
                        _atomic_json_write(proc_path, {"msgs": msgs, "timing": timing})
            return {
                "action": "work",
                "claimed": True,
                "batch": batch,
                "context": ctx,
                "alerts": alerts,
            }
        alerts = _collect_due_alerts(
            ddir, has_pending=True, now=cur_now, consume=True
        )
        return {
            "action": "work",
            "claimed": False,
            "count": len(pending_msgs),
            "pending_file": pending_path,
            "alerts": alerts,
        }

    if non_stuck_alerts:
        alerts = _collect_due_alerts(
            ddir, has_pending=has_pending, now=cur_now, consume=True
        )
        return {"action": "alert", "alerts": alerts}

    return {"action": "no_work", "reason": "idle"}


def _read_cron_relay(state_dir):
    path = os.path.join(state_dir, CRON_RELAY_NAME)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_cron_relay(state_dir, data):
    _atomic_json_write(os.path.join(state_dir, CRON_RELAY_NAME), data)


def _clear_cron_relay_if_owner(state_dir, owner):
    if not owner:
        return
    path = os.path.join(state_dir, CRON_RELAY_NAME)
    with queue_lock(state_dir):
        cur = _read_cron_relay(state_dir)
        if cur.get("owner") == owner:
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)


def _unlock_and_close(lock_f):
    if lock_f is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(lock_f, fcntl.LOCK_UN)
    except OSError:
        pass
    lock_f.close()


@contextlib.contextmanager
def queue_wakeup(state_dir):
    """Watch the directory before checking the queue, including atomic renames.

    Notifications only shorten the existing bounded sleep. The locked queue
    remains authoritative on every wakeup, including overflow or missed events.
    """
    fd = -1
    try:
        if sys.platform == "linux" and os.getenv("ILINK_QUEUE_NOTIFY", "1") != "0":
            import ctypes
            import select
            import struct
            libc = ctypes.CDLL(None)
            fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            # IN_CLOSE_WRITE | IN_MOVED_TO | IN_DELETE
            if fd >= 0 and libc.inotify_add_watch(fd, os.fsencode(state_dir), 0x288) < 0:
                os.close(fd)
                fd = -1
    except (AttributeError, ImportError, OSError):
        if fd >= 0:
            os.close(fd)
        fd = -1

    def wait(timeout):
        end = time.monotonic() + timeout
        try:
            while timeout > 0:
                if not select.select([fd], [], [], timeout)[0]:
                    return
                block = os.read(fd, 65536)
                if not block:
                    break
                offset = 0
                while offset < len(block):
                    _, mask, _, size = struct.unpack_from("iIII", block, offset)
                    offset += 16
                    name = block[offset:offset + size].rstrip(b"\0")
                    offset += size
                    if (mask & 0x4000 or name == PENDING_NAME.encode()
                            or (mask & 0x200 and name in (WARM_NAME.encode(),
                                                         PROCESSING_NAME.encode()))):
                        return
                timeout = end - time.monotonic()
        except (OSError, ValueError, struct.error):
            pass
        time.sleep(max(0, end - time.monotonic()))

    try:
        yield wait if fd >= 0 else time.sleep
    finally:
        if fd >= 0:
            os.close(fd)


def _cmd_check_single_shot(state_dir, ddir, wait_secs, args):
    wait_lock_path = os.path.join(state_dir, CRON_WAIT_LOCK_NAME)
    lock_f = _try_acquire_nb_lock(wait_lock_path)
    if lock_f is None:
        print(json.dumps(
            {"action": "no_work", "reason": "cron_waiter_active"},
            ensure_ascii=False,
        ))
        return 0

    start = time.monotonic()
    deadline = start + wait_secs
    try:
        with queue_wakeup(state_dir) as wait_for_queue:
            while True:
                res = _check_once(
                    state_dir, ddir,
                    auto_claim=args.auto_claim,
                    chatlog_lines=args.chatlog_lines,
                    shared_max_age_hours=args.shared_max_age_hours,
                )
                if res["action"] != "no_work" or res.get("reason") != "idle":
                    res["waited_secs"] = round(time.monotonic() - start, 2)
                    print(json.dumps(res, ensure_ascii=False))
                    return 0
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    res["waited_secs"] = round(time.monotonic() - start, 2)
                    print(json.dumps(res, ensure_ascii=False))
                    return 0
                wait_for_queue(min(0.5, remaining))
    finally:
        _unlock_and_close(lock_f)


def cmd_check(args):
    state_dir = get_state_dir()
    ddir = get_data_dir()
    wait_secs = max(0, int(args.wait))
    total_secs = max(0, int(getattr(args, "total_secs", 0) or 0))
    continuing = bool(getattr(args, "continuing", False))
    handoff_wait = max(0.5, float(getattr(args, "handoff_wait", 6.0) or 6.0))

    # A standby Cron stays available when a warm worker expires or hands off.
    standby = {"idle"}
    if total_secs > 0 and wait_secs > 0:
        standby.update(("warm_worker_active", "processing_in_flight"))

    res = _check_once(
        state_dir, ddir,
        auto_claim=args.auto_claim,
        chatlog_lines=args.chatlog_lines,
        shared_max_age_hours=args.shared_max_age_hours,
    )
    if res["action"] != "no_work" or res.get("reason") not in standby or wait_secs <= 0:
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if total_secs <= 0 and not continuing:
        return _cmd_check_single_shot(state_dir, ddir, wait_secs, args)

    wait_lock_path = os.path.join(state_dir, CRON_WAIT_LOCK_NAME)
    my_owner = ""
    relay_until = 0
    lock_f = None

    if continuing:
        lock_f = _try_acquire_nb_lock(wait_lock_path)
        if lock_f is None:
            print(json.dumps(
                {"action": "no_work", "reason": "handed_off"},
                ensure_ascii=False,
            ))
            return 0
        try:
            now = int(time.time())
            with queue_lock(state_dir):
                data = _read_cron_relay(state_dir)
                if not data or not data.get("owner") or int(data.get("until") or 0) <= now:
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(os.path.join(state_dir, CRON_RELAY_NAME))
                    print(json.dumps(
                        {"action": "no_work", "reason": "relay_cap"},
                        ensure_ascii=False,
                    ))
                    return 0
                if data.get("handoff_to"):
                    print(json.dumps(
                        {"action": "no_work", "reason": "handed_off"},
                        ensure_ascii=False,
                    ))
                    return 0
                relay_until = int(data["until"])
                data["heartbeat"] = now
                _write_cron_relay(state_dir, data)
                my_owner = str(data["owner"])
        finally:
            if not my_owner:
                _unlock_and_close(lock_f)
    else:
        my_owner = f"relay-{os.getpid()}-{int(time.time() * 1000)}-{os.urandom(3).hex()}"
        lock_f = _try_acquire_nb_lock(wait_lock_path)
        if lock_f is None:
            with queue_lock(state_dir):
                existing = _read_cron_relay(state_dir)
                if existing:
                    existing["handoff_to"] = my_owner
                    _write_cron_relay(state_dir, existing)
            handoff_deadline = time.monotonic() + handoff_wait
            while True:
                res = _check_once(
                    state_dir, ddir,
                    auto_claim=args.auto_claim,
                    chatlog_lines=args.chatlog_lines,
                    shared_max_age_hours=args.shared_max_age_hours,
                )
                if res["action"] != "no_work" or res.get("reason") not in standby:
                    print(json.dumps(res, ensure_ascii=False))
                    return 0
                lock_f = _try_acquire_nb_lock(wait_lock_path)
                if lock_f is not None:
                    break
                if time.monotonic() >= handoff_deadline:
                    print(json.dumps(
                        {"action": "no_work", "reason": "cron_waiter_active"},
                        ensure_ascii=False,
                    ))
                    return 0
                time.sleep(0.15)
        try:
            now = int(time.time())
            relay_until = now + total_secs
            with queue_lock(state_dir):
                _write_cron_relay(state_dir, {
                    "owner": my_owner,
                    "started_at": now,
                    "until": relay_until,
                    "heartbeat": now,
                    "handoff_to": "",
                })
        except Exception:
            _unlock_and_close(lock_f)
            raise

    start = time.monotonic()
    last_hb = int(time.time())
    seg_wait = min(float(wait_secs), max(0.0, float(relay_until - time.time())))
    seg_deadline = start + seg_wait
    try:
        with queue_wakeup(state_dir) as wait_for_queue:
            while True:
                res = _check_once(
                    state_dir, ddir,
                    auto_claim=args.auto_claim,
                    chatlog_lines=args.chatlog_lines,
                    shared_max_age_hours=args.shared_max_age_hours,
                )
                if res["action"] != "no_work" or res.get("reason") not in standby:
                    _clear_cron_relay_if_owner(state_dir, my_owner)
                    res["waited_secs"] = round(time.monotonic() - start, 2)
                    print(json.dumps(res, ensure_ascii=False))
                    return 0

                now = int(time.time())
                with queue_lock(state_dir):
                    cur = _read_cron_relay(state_dir)
                    if not cur or cur.get("owner") != my_owner or cur.get("handoff_to"):
                        print(json.dumps({
                            "action": "no_work",
                            "reason": "handed_off",
                            "waited_secs": round(time.monotonic() - start, 2),
                        }, ensure_ascii=False))
                        return 0
                    if now - last_hb >= 10:
                        cur["heartbeat"] = now
                        _write_cron_relay(state_dir, cur)
                        last_hb = now

                if now >= relay_until:
                    _clear_cron_relay_if_owner(state_dir, my_owner)
                    print(json.dumps({
                        "action": "no_work",
                        "reason": "relay_cap",
                        "waited_secs": round(time.monotonic() - start, 2),
                    }, ensure_ascii=False))
                    return 0

                remaining = seg_deadline - time.monotonic()
                if remaining <= 0:
                    with queue_lock(state_dir):
                        cur = _read_cron_relay(state_dir)
                        if not cur or cur.get("owner") != my_owner or cur.get("handoff_to"):
                            print(json.dumps({
                                "action": "no_work",
                                "reason": "handed_off",
                                "waited_secs": round(time.monotonic() - start, 2),
                            }, ensure_ascii=False))
                            return 0
                        cur["heartbeat"] = now
                        _write_cron_relay(state_dir, cur)
                    print(json.dumps({
                        "action": "continue_check",
                        "remaining_secs": max(1, int(relay_until - now)),
                        "waited_secs": round(time.monotonic() - start, 2),
                    }, ensure_ascii=False))
                    return 0

                wait_for_queue(max(0.05, min(0.5, remaining)))
    finally:
        _unlock_and_close(lock_f)


def get_receiver_status(state_dir, stale_secs=None, now=None):
    if now is None:
        now = int(time.time())
    if stale_secs is None:
        stale_secs = int(os.environ.get("ILINK_RECEIVER_STALE_SECS", "300"))
    lock_path = os.path.join(state_dir, DRIVER_LOCK_NAME)
    pid_path = os.path.join(state_dir, RECEIVER_PID_NAME)
    hb_path = os.path.join(state_dir, RECEIVER_HB_NAME)

    lock_held = _is_flock_held_by_other(lock_path)
    pid = None
    pid_alive = False
    if os.path.exists(pid_path):
        try:
            with open(pid_path, "r", encoding="utf-8") as f:
                pid = int(f.read().strip())
            os.kill(pid, 0)
            pid_alive = True
        except Exception:
            pid_alive = False

    hb_age = None
    if os.path.exists(hb_path):
        try:
            hb_age = max(0, now - int(os.stat(hb_path).st_mtime))
        except OSError:
            hb_age = None

    running = lock_held or (fcntl is None and pid_alive)
    stale = running and hb_age is not None and hb_age > stale_secs
    return {
        "running": running,
        "lock_held": lock_held,
        "pid": pid,
        "pid_alive": pid_alive,
        "heartbeat_age_secs": hb_age,
        "stale": stale,
        "stale_threshold_secs": stale_secs,
    }


def evaluate_monitor_check(state_dir, ddir, offline=False, now=None,
                           health_runner=None):
    """Strictly read-only health check for Xiaodou's 1-hour Monitor.

    Never spawns resident background processes (required by Xiaodou Monitor
    contract). Returns (decision, reasons, details).
    """
    if now is None:
        now = int(time.time())
    reasons = []
    details = {}

    recv = get_receiver_status(state_dir, now=now)
    details["receiver"] = recv
    if not recv["running"]:
        reasons.append("receiver_down")
    elif recv["stale"]:
        reasons.append("receiver_stale")

    # Queue inspection (read-only: quarantine=False)
    pending_path = os.path.join(state_dir, PENDING_NAME)
    proc_path = os.path.join(state_dir, PROCESSING_NAME)
    is_warm = warm_alive(state_dir, now=now)
    details["warm_active"] = is_warm
    cron_relay_active = _is_flock_held_by_other(os.path.join(state_dir, CRON_WAIT_LOCK_NAME))
    details["cron_relay_active"] = cron_relay_active

    proc_active = False
    if os.path.exists(proc_path):
        try:
            proc_age = max(0, now - int(os.stat(proc_path).st_ctime))
        except OSError:
            proc_age = 0
        details["processing_age_secs"] = proc_age
        if proc_age > PROCESSING_STALE_SECS:
            reasons.append("processing_stuck")
        else:
            proc_active = True
    details["processing_active"] = proc_active

    pending_msgs, pending_corrupt = _read_queue_strict(
        pending_path, quarantine=False
    )
    pending_stale_secs = int(
        os.environ.get("ILINK_MONITOR_PENDING_STALE_SECS", "0")
    )
    details["pending_count"] = len(pending_msgs)
    details["pending_corrupt"] = pending_corrupt
    if pending_corrupt:
        reasons.append("pending_corrupt")
    elif pending_msgs:
        try:
            p_age = max(0, now - int(os.stat(pending_path).st_mtime))
        except OSError:
            p_age = 0
        details["pending_age_secs"] = p_age
        if p_age >= 900:
            reasons.append("pending_backlog")
        elif p_age >= pending_stale_secs and not is_warm and not proc_active and not cron_relay_active:
            reasons.append("pending_messages")

    # Alert state inspection
    st = _load_alert_state(ddir)
    exp_since = int(st.get("exp_since") or 0)
    err_since = int(st.get("err_since") or 0)
    if exp_since > 0:
        reasons.append("token_expired")
        details["token_expired_mins"] = max(0, (now - exp_since) // 60)
    if err_since > 0 and (now - err_since) >= POLL_ERROR_ALERT_SECS:
        reasons.append("poll_failing")
        details["poll_failing_mins"] = max(0, (now - err_since) // 60)

    # Run ilink.py health (bounded short timeout, no background children)
    if health_runner is None:
        def health_runner():
            cmd = [sys.executable, get_client_path(), "health"]
            if offline:
                cmd.append("--offline")
            env = dict(os.environ)
            env["ILINK_DATA_DIR"] = ddir
            env["ILINK_HOOK_STATE_DIR"] = state_dir
            r = subprocess.run(
                cmd, capture_output=True, text=True, timeout=20, env=env
            )
            return r.returncode, (r.stdout or "").strip()

    try:
        hcode, hout = health_runner()
        details["health_exit"] = hcode
        if hcode != 2 and "probe: token valid" in hout:
            if "token_expired" in reasons:
                reasons = [r for r in reasons if r != "token_expired"]
            details.pop("token_expired_mins", None)
        if hcode == 2:
            if "token_expired" not in reasons:
                reasons.append("token_expired")
            details["health_summary"] = hout[-300:]
        elif hcode == 1 and "send ledger is corrupt" in hout:
            reasons.append("send_ledger_corrupt")
            details["health_summary"] = hout[-300:]
    except Exception as e:
        reasons.append("health_probe_error")
        details["health_error"] = f"{type(e).__name__}: {e}"

    # Deduplicate reasons while preserving order
    dedup_reasons = list(dict.fromkeys(reasons))
    decision = "wake" if dedup_reasons else "silent"
    return decision, dedup_reasons, details


def _record_send(state_dir, args, start, end, ok):
    timing = {}
    msgs, _ = _read_queue_strict(os.path.join(state_dir, PROCESSING_NAME),
                                 quarantine=False, timing=timing)
    batch = _summarize_batch(msgs)
    mid = batch["first_message_id"]
    if not mid or args.key not in (mid, mid + "-1") or args.to != batch["from_user_id"]:
        return
    claimed = timing.get("claimed")
    if not claimed:
        return
    received = msgs[0].get("_received_ms")
    context = timing.get("context")
    latency.record(state_dir, "cold" if context is not None else "warm", ok,
                   queue=claimed-received if received else None, context=context,
                   processing=max(0, start-claimed-(context or 0)), send=end-start,
                   total=end-received if received else None)


def cmd_send(args):
    text = args.text if args.text is not None else sys.stdin.read()
    stripped = text.strip()
    if not stripped or stripped.startswith("--"):
        print(
            "SEND_REJECTED: empty text or text starts with '--'",
            file=sys.stderr,
        )
        return 2
    env = dict(os.environ)
    env["ILINK_DATA_DIR"] = get_data_dir()
    env["ILINK_HOOK_STATE_DIR"] = get_state_dir()
    scope, _ = _sender_dirs(get_state_dir(), get_data_dir(), args.to)
    key = args.key if scope == get_state_dir() else os.path.basename(scope) + ":" + args.key
    cmd = [
        sys.executable, get_client_path(), "send",
        args.to, args.ctx, "-", "--key", key,
    ]
    start = latency.now_ms() if latency else None
    r = None
    try:
        r = subprocess.run(cmd, input=text, text=True, capture_output=True,
                           timeout=120, env=env)
    finally:
        if latency and (r is None or "SEND_ALREADY_SENT" not in (r.stdout or "")):
            with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
                _record_send(get_state_dir(), args, start, latency.now_ms(),
                             r is not None and r.returncode == 0)
    if r.stdout:
        sys.stdout.write(r.stdout)
    if r.stderr:
        sys.stderr.write(r.stderr)
    if args.stop_typing:
        try:
            subprocess.run(
                [sys.executable, get_client_path(), "typing", args.to, "stop"],
                capture_output=True, timeout=15, env=env,
            )
        except Exception:
            pass
    return r.returncode


def cmd_reply(state, data, payload):
    """One single-bubble reply. Never send a draft for an outdated batch."""
    text = payload.get("text")
    events = payload.get("events", [])
    if (not isinstance(text, str) or not text.strip() or text.strip().startswith("--")
            or not isinstance(events, list) or not all(isinstance(e, dict) for e in events)):
        print(json.dumps({"action": "invalid_reply"}))
        return 2
    lock = _try_acquire_nb_lock(os.path.join(state, "ilink-reply.lock"))
    if lock is None:
        print(json.dumps({"action": "busy"}))
        return 1
    try:
        path = os.path.join(state, PROCESSING_NAME)
        with queue_lock(state):
            msgs, _ = _read_queue_strict(path, quarantine=False)
            batch = _summarize_batch(msgs)
            if (not batch["first_message_id"] or not batch["latest_context_token"]
                    or not batch["from_user_id"] or any(payload.get(k) != batch[k]
                        for k in ("from_user_id", "first_message_id", "count"))):
                print(json.dumps({"action": "stale_batch"}))
                return 1
            _touch_file(path)
        check = recheck_and_merge(state, data)
        if check.get("has_new"):
            check.pop("new_msgs", None)
            print(json.dumps({"action": "revise", "batch": check}, ensure_ascii=False))
            return 0
        if check.get("reason") == "not_claimed":
            return 1
        args = argparse.Namespace(text=text, to=batch["from_user_id"],
                                  ctx=batch["latest_context_token"],
                                  key=batch["first_message_id"], stop_typing=True)
        # Keep stdout a single machine-readable result.
        with contextlib.redirect_stdout(sys.stderr):
            rc = cmd_send(args)
        if rc:
            print(json.dumps({"action": "send_failed"}))
            return rc
        result = complete_processing(state, data, user_text=payload.get("user_text"),
                                     bot_text=payload.get("bot_text") or text, events=events)
        print(json.dumps({"action": "sent", **result}, ensure_ascii=False))
        return 0
    finally:
        _unlock_and_close(lock)


def proactive_push(state_dir, ddir, text=None, to_user_id=None, key=None,
                   image=None, file_path=None, video=None, write_chatlog=True):
    """Push a proactive message or media item directly to an allowlisted owner."""
    target = str(to_user_id or "").strip() or get_primary_owner(ddir)
    if not target:
        return {"ok": False, "code": 1, "error": "NO_OWNER: owner.json missing or empty"}

    media_specs = [(flag, path) for flag, path in (
        ("proactive-image", image),
        ("proactive-file", file_path),
        ("proactive-video", video),
    ) if path]
    if len(media_specs) > 1:
        return {"ok": False, "code": 2, "error": "INVALID_ARGS: specify at most one of image/file/video"}

    scope, sender_ddir = _sender_dirs(state_dir, ddir, target)
    scoped_key = None
    if key:
        scoped_key = key if scope == state_dir else os.path.basename(scope) + ":" + key

    env = dict(os.environ)
    env["ILINK_DATA_DIR"] = ddir
    env["ILINK_HOOK_STATE_DIR"] = state_dir

    if media_specs:
        subcmd, mpath = media_specs[0]
        if not os.path.isfile(mpath):
            return {"ok": False, "code": 1, "error": f"MEDIA_NOT_FOUND: {mpath}"}
        cmd = [sys.executable, get_client_path(), subcmd, target, mpath]
        if scoped_key:
            cmd.extend(["--key", scoped_key])
        stdin_text = None
        summary = f"[{subcmd}: {os.path.basename(mpath)}]"
    else:
        body = "" if text is None else str(text)
        stripped = body.strip()
        if not stripped or stripped.startswith("--"):
            return {
                "ok": False,
                "code": 2,
                "error": "SEND_REJECTED: empty text or text starts with '--'",
            }
        cmd = [sys.executable, get_client_path(), "proactive", target, "-"]
        if scoped_key:
            cmd.extend(["--key", scoped_key])
        stdin_text = body
        summary = body if len(body) <= 300 else body[:297] + "..."

    r = subprocess.run(cmd, input=stdin_text, text=True, capture_output=True,
                       timeout=120, env=env)
    stdout = (r.stdout or "").strip()
    stderr = (r.stderr or "").strip()
    already_sent = "SEND_ALREADY_SENT" in stdout
    chatlog_written = 0
    if r.returncode == 0 and not already_sent and write_chatlog:
        chatlog_written = _append_chatlog_lines(sender_ddir, bot_text=summary)
    return {
        "ok": r.returncode == 0,
        "code": r.returncode,
        "to": target,
        "already_sent": already_sent,
        "chatlog_written": chatlog_written,
        "stdout": stdout,
        "stderr": stderr,
    }


def cmd_push(state_dir, ddir, args):
    has_media = bool(args.image or args.file_path or args.video)
    text = args.text
    if not has_media and text is None:
        text = sys.stdin.read()
    elif text == "-":
        text = sys.stdin.read()
    res = proactive_push(
        state_dir, ddir,
        text=text,
        to_user_id=args.to,
        key=args.key,
        image=args.image,
        file_path=args.file_path,
        video=args.video,
        write_chatlog=not args.no_chatlog,
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else (res.get("code") or 1)


_REL_DURATION_RE = re.compile(r"^\s*(?:(?P<all>\d+)|(?:(?:\d+[dhms]\s*)+))\s*$", re.IGNORECASE)
_REL_TOKEN_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_REL_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _parse_relative_secs(spec):
    raw = str(spec or "").strip()
    if not raw or not _REL_DURATION_RE.match(raw):
        raise ValueError(f"invalid relative delay: {spec!r}")
    if raw.isdigit():
        secs = int(raw)
    else:
        secs = sum(int(num) * _REL_UNITS[unit.lower()]
                   for num, unit in _REL_TOKEN_RE.findall(raw))
    if secs <= 0:
        raise ValueError(f"delay must be > 0: {spec!r}")
    return secs


def _parse_at_timestamp(spec, now=None):
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("empty timestamp")
    norm = raw.replace(" ", "T", 1) if len(raw) >= 16 and raw[10] == " " else raw
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        return int(dt.timestamp())
    return int(dt.timestamp())


def _next_daily_timestamp(hhmm, after_ts):
    raw = str(hhmm or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", raw)
    if not m:
        raise ValueError(f"invalid daily time HH:MM: {hhmm!r}")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"invalid daily time HH:MM: {hhmm!r}")
    base = datetime.fromtimestamp(int(after_ts))
    cand = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if int(cand.timestamp()) <= int(after_ts):
        next_day = base.date() + timedelta(days=1)
        cand = datetime(next_day.year, next_day.month, next_day.day, hh, mm, 0)
    return int(cand.timestamp())


def _format_local_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))


def _read_schedules_unlocked(state_dir):
    path = os.path.join(state_dir, SCHEDULE_NAME)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        jobs = data.get("jobs") if isinstance(data, dict) else []
        return [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else []
    except Exception:
        return []


def _write_schedules_unlocked(state_dir, jobs):
    path = os.path.join(state_dir, SCHEDULE_NAME)
    if jobs:
        _atomic_json_write(path, {"jobs": jobs})
    else:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)


def add_scheduled_message(state_dir, ddir, text, due_at=None, delay_secs=None,
                          daily=None, to_user_id=None, label="", now=None):
    """Queue a one-shot or daily scheduled WeChat proactive push."""
    cur_now = int(time.time()) if now is None else int(now)
    body = "" if text is None else str(text)
    if not body.strip() or body.strip().startswith("--"):
        raise ValueError("empty text or text starts with '--'")

    target = str(to_user_id or "").strip() or get_primary_owner(ddir)
    if not target:
        raise ValueError("NO_OWNER: owner.json missing or empty")

    specs = sum(x is not None and str(x).strip() != "" for x in (due_at, delay_secs, daily))
    if specs != 1:
        raise ValueError("specify exactly one of due_at (--at), delay_secs (--in), or daily (--daily)")

    daily_str = ""
    if daily is not None and str(daily).strip():
        raw_d = str(daily).strip()
        ts = _next_daily_timestamp(raw_d, cur_now)
        dt = datetime.fromtimestamp(ts)
        daily_str = f"{dt.hour:02d}:{dt.minute:02d}"
    elif delay_secs is not None and str(delay_secs).strip() != "":
        secs = int(delay_secs) if isinstance(delay_secs, int) else _parse_relative_secs(delay_secs)
        if secs <= 0:
            raise ValueError("delay must be > 0")
        ts = cur_now + secs
    else:
        ts = _parse_at_timestamp(due_at, now=cur_now)

    job = {
        "id": f"sched-{uuid.uuid4().hex[:8]}",
        "to": target,
        "text": body,
        "due_at": int(ts),
        "daily": daily_str,
        "label": str(label or "").strip(),
        "created_at": cur_now,
        "retries": 0,
        "retry_after": 0,
    }
    with queue_lock(state_dir):
        jobs = _read_schedules_unlocked(state_dir)
        jobs.append(job)
        jobs.sort(key=lambda j: int(j.get("due_at") or 0))
        _write_schedules_unlocked(state_dir, jobs)
    out = dict(job)
    out["due_local"] = _format_local_ts(job["due_at"])
    return out


def list_scheduled_messages(state_dir):
    with queue_lock(state_dir):
        jobs = _read_schedules_unlocked(state_dir)
    jobs.sort(key=lambda j: int(j.get("due_at") or 0))
    out = []
    for j in jobs:
        row = dict(j)
        if row.get("due_at"):
            row["due_local"] = _format_local_ts(row["due_at"])
        out.append(row)
    return out


def cancel_scheduled_message(state_dir, job_id):
    target_id = str(job_id or "").strip()
    if not target_id:
        return {"ok": False, "removed": False, "id": ""}
    with queue_lock(state_dir):
        jobs = _read_schedules_unlocked(state_dir)
        kept = [j for j in jobs if j.get("id") != target_id]
        removed = len(kept) != len(jobs)
        if removed:
            _write_schedules_unlocked(state_dir, kept)
    return {"ok": True, "removed": removed, "id": target_id}


def _advance_or_drop_job(job, cur_now):
    daily = str(job.get("daily") or "").strip()
    if not daily:
        return None
    nxt = dict(job)
    nxt["due_at"] = _next_daily_timestamp(daily, cur_now)
    nxt["retries"] = 0
    nxt["retry_after"] = 0
    return nxt


def run_due_schedules(state_dir, ddir, now=None, grace_secs=None, pusher=None):
    """Fire any due scheduled messages from state/ilink-scheduled.json."""
    sched_path = os.path.join(state_dir, SCHEDULE_NAME)
    if not os.path.exists(sched_path) or os.path.getsize(sched_path) == 0:
        return {"checked": 0, "sent": 0, "expired": 0, "failed": 0}

    lock_f = _try_acquire_nb_lock(os.path.join(state_dir, SCHEDULE_RUN_LOCK_NAME))
    if lock_f is None:
        return {"checked": 0, "sent": 0, "expired": 0, "failed": 0, "busy": True}

    cur_now = int(time.time()) if now is None else int(now)
    if grace_secs is None:
        try:
            grace_secs = max(0, int(os.environ.get(
                "ILINK_SCHEDULE_GRACE_SECS", str(SCHEDULE_GRACE_SECS_DEFAULT)
            )))
        except ValueError:
            grace_secs = SCHEDULE_GRACE_SECS_DEFAULT
    push_fn = pusher or proactive_push

    try:
        with queue_lock(state_dir):
            jobs = _read_schedules_unlocked(state_dir)
        if not jobs:
            return {"checked": 0, "sent": 0, "expired": 0, "failed": 0}

        due_jobs = [
            dict(j) for j in jobs
            if int(j.get("due_at") or 0) <= cur_now
            and int(j.get("retry_after") or 0) <= cur_now
        ]
        if not due_jobs:
            return {"checked": len(jobs), "sent": 0, "expired": 0, "failed": 0}

        sent = 0
        expired = 0
        failed = 0
        outcomes = {}  # id -> None (drop) or updated job dict

        for job in due_jobs:
            jid = str(job.get("id") or "")
            due_at = int(job.get("due_at") or 0)
            daily = str(job.get("daily") or "").strip()

            if grace_secs > 0 and (cur_now - due_at) > grace_secs:
                expired += 1
                _append_poll_log(
                    ddir,
                    f"SCHEDULE_EXPIRED id={jid} due={due_at} now={cur_now} daily={daily or 'no'}",
                )
                outcomes[jid] = _advance_or_drop_job(job, cur_now)
                continue

            res = push_fn(
                state_dir, ddir,
                text=job.get("text", ""),
                to_user_id=job.get("to"),
                key=f"sched-{jid}-{due_at}",
            )
            if res.get("ok"):
                sent += 1
                outcomes[jid] = _advance_or_drop_job(job, cur_now)
            else:
                failed += 1
                retries = int(job.get("retries") or 0) + 1
                if retries >= SCHEDULE_MAX_RETRIES:
                    _append_poll_log(
                        ddir,
                        f"SCHEDULE_FAILED_MAX id={jid} err={res.get('error') or res.get('stderr') or res.get('stdout')}",
                    )
                    outcomes[jid] = _advance_or_drop_job(job, cur_now)
                else:
                    nxt = dict(job)
                    nxt["retries"] = retries
                    nxt["retry_after"] = cur_now + 60
                    outcomes[jid] = nxt

        with queue_lock(state_dir):
            latest = _read_schedules_unlocked(state_dir)
            merged = []
            for j in latest:
                jid = str(j.get("id") or "")
                if jid in outcomes:
                    upd = outcomes[jid]
                    if upd is not None:
                        merged.append(upd)
                else:
                    merged.append(j)
            merged.sort(key=lambda j: int(j.get("due_at") or 0))
            _write_schedules_unlocked(state_dir, merged)

        return {"checked": len(jobs), "sent": sent, "expired": expired, "failed": failed}
    finally:
        _unlock_and_close(lock_f)


def _env_secs(name, default):
    try:
        raw = os.environ.get(name)
        if raw is None or str(raw).strip() == "":
            return int(default)
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return int(default)


def list_owner_ids(ddir):
    """All allowlisted owner ids from data/owner.json, primary first."""
    try:
        with open(os.path.join(ddir, "owner.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    ids = []
    others = data.get("owner_ids")
    for uid in [data.get("owner_id")] + (others if isinstance(others, list) else []):
        if not isinstance(uid, str):
            continue
        uid = uid.strip()
        if uid and uid not in ids:
            ids.append(uid)
    return ids


_CHATLOG_USER_TS_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s*用户："
)


def _chatlog_last_user_at(ddir):
    """Newest "用户：" line timestamp in ddir/chatlog.md, or 0."""
    path = os.path.join(ddir, CHATLOG_NAME)
    last = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = _CHATLOG_USER_TS_RE.match(line)
                if not m:
                    continue
                try:
                    ts = int(time.mktime(time.strptime(
                        m.group(1), "%Y-%m-%d %H:%M:%S")))
                except (OverflowError, ValueError):
                    continue
                if ts > last:
                    last = ts
    except OSError:
        return 0
    return last


def last_owner_message_at(state_dir, ddir, uid):
    """(timestamp, source) of uid's latest inbound WeChat message.

    `contacts.json[uid].updated_at` is refreshed by `ilink.py poll` on every
    inbound allowlisted message, so it tracks the real arrival time. The
    chatlog "用户：" line is written only when the reply completes (it can be
    minutes or hours late), so it is a fallback, never allowed to override
    contacts.
    """
    ts = 0
    source = ""
    try:
        with open(os.path.join(ddir, "contacts.json"), "r", encoding="utf-8") as f:
            contacts = json.load(f)
        entry = contacts.get(uid) if isinstance(contacts, dict) else None
        if isinstance(entry, dict):
            ts = int(entry.get("updated_at") or 0)
            if ts > 0:
                source = "contacts"
    except Exception:
        ts = 0
    if ts <= 0:
        _, sender_ddir = _sender_dirs(state_dir, ddir, uid)
        ts = _chatlog_last_user_at(sender_ddir)
        if ts > 0:
            source = "chatlog"
    return ts, source


def _read_window_state(state_dir):
    path = os.path.join(state_dir, WINDOW_NUDGE_NAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("owners"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "owners": {}}


def _write_window_state(state_dir, data):
    _atomic_json_write(os.path.join(state_dir, WINDOW_NUDGE_NAME), data)


def secs_until_next_tick(now, minute):
    """Seconds from `now` to the next hourly tick at clock-minute `minute`."""
    minute = int(minute) % 60
    dt = datetime.fromtimestamp(int(now)).replace(
        minute=minute, second=0, microsecond=0)
    ts = int(dt.timestamp())
    if ts <= int(now):
        ts = int((dt + timedelta(hours=1)).timestamp())
    return max(0, ts - int(now))


def _window_verdict(uid, last_at, source, prev, cur_now, after_secs, ttl_secs,
                    next_tick_in, margin_secs, max_attempts, force=False):
    """Per-owner decision: skip (with reason) or due (with trigger)."""
    out = {
        "to": uid,
        "last_user_at": int(last_at or 0),
        "source": source,
        "elapsed_secs": None,
        "due": False,
        "trigger": "",
        "action": "skip",
        "reason": "",
    }
    if not last_at:
        out["reason"] = "no_owner_message"
        if not force:
            return out
        out["due"] = True
        out["trigger"] = "force"
        out["action"] = "send"
        out["reason"] = "nudged"
        return out

    elapsed = max(0, int(cur_now) - int(last_at))
    out["elapsed_secs"] = elapsed

    if not force:
        nudged = int(prev.get("nudged_for") or 0) == int(last_at)
        if nudged:
            out["reason"] = "window_expired" if elapsed >= ttl_secs else "already_nudged"
            return out
        fail_count = 0
        if int(prev.get("fail_for") or 0) == int(last_at):
            fail_count = int(prev.get("fail_count") or 0)
        if elapsed >= ttl_secs:
            out["reason"] = "window_expired"
            return out
        if fail_count >= max_attempts:
            out["reason"] = "attempts_exhausted"
            return out
        if fail_count:
            if cur_now - int(prev.get("last_attempt_at") or 0) < 300:
                out["reason"] = "retry_wait"
                return out
            out["trigger"] = "retry"
        elif elapsed >= after_secs:
            out["trigger"] = "threshold"
        elif next_tick_in and elapsed + next_tick_in + margin_secs >= ttl_secs:
            out["trigger"] = "early_guard"
        else:
            out["reason"] = "window_active"
            return out
    else:
        out["trigger"] = "force"

    out["due"] = True
    out["action"] = "send"
    out["reason"] = "nudged"
    return out


def run_window_nudge(state_dir, ddir, now=None, after_secs=None, ttl_secs=None,
                     margin_secs=None, tick_minute=None, text=None,
                     dry_run=False, force=False, pusher=None):
    """Serialize Cron and resident checks without blocking the receive queue."""
    lock = None
    if not dry_run:
        lock = _try_acquire_nb_lock(os.path.join(state_dir, "ilink-window-nudge.lock"))
        if lock is None:
            return {"ok": True, "action": "skip", "reason": "busy", "results": []}
    try:
        return _check_window(state_dir, ddir, now, after_secs, ttl_secs, margin_secs,
                             tick_minute, text, dry_run, force, pusher)
    finally:
        _unlock_and_close(lock)


def _check_window(state_dir, ddir, now, after_secs, ttl_secs, margin_secs,
                  tick_minute, text, dry_run, force, pusher):
    cur_now = int(time.time()) if now is None else int(now)
    if after_secs is None:
        after_secs = _env_secs("ILINK_WINDOW_NUDGE_AFTER_SECS",
                               WINDOW_NUDGE_AFTER_SECS_DEFAULT)
    if ttl_secs is None:
        ttl_secs = _env_secs("ILINK_WINDOW_TTL_SECS", WINDOW_TTL_SECS_DEFAULT)
    if margin_secs is None:
        margin_secs = _env_secs("ILINK_WINDOW_NUDGE_MARGIN_SECS",
                                WINDOW_NUDGE_MARGIN_SECS_DEFAULT)
    if tick_minute is None:
        tick_minute = _env_secs("ILINK_WINDOW_CRON_MINUTE",
                                WINDOW_CRON_MINUTE_DEFAULT)
    tick_minute = int(tick_minute) % 60
    if text is None:
        text = ((os.environ.get("ILINK_WINDOW_NUDGE_TEXT") or "").strip()
                or WINDOW_NUDGE_TEXT_DEFAULT)

    owners = list_owner_ids(ddir)
    result = {
        "ok": True,
        "action": "skip",
        "reason": "no_owner",
        "now": cur_now,
        "after_secs": int(after_secs),
        "ttl_secs": int(ttl_secs),
        "margin_secs": int(margin_secs),
        "tick_minute": tick_minute,
        "dry_run": bool(dry_run),
        "force": bool(force),
        "results": [],
    }
    if not owners:
        return result

    state = _read_window_state(state_dir)
    # A healthy resident worker checks every 30s. Only the hourly fallback
    # needs to anticipate a missed window on its next run.
    heartbeat = os.path.join(state_dir, "ilink-window-worker-heartbeat")
    next_tick_in = secs_until_next_tick(cur_now, tick_minute)
    with contextlib.suppress(OSError):
        if 0 <= cur_now - os.stat(heartbeat).st_mtime < 90:
            next_tick_in = 0
    push_fn = pusher or proactive_push
    updates = {}
    results = []
    sent_any = False
    failed_any = False
    any_due = False

    for uid in owners:
        if now is None:
            cur_now = int(time.time())
        prev = state["owners"].get(uid)
        prev = dict(prev) if isinstance(prev, dict) else {}
        last_at, source = last_owner_message_at(state_dir, ddir, uid)
        rec = _window_verdict(
            uid, last_at, source, prev, cur_now, int(after_secs), int(ttl_secs),
            next_tick_in, int(margin_secs), WINDOW_NUDGE_MAX_ATTEMPTS,
            force=force)
        if not rec["due"]:
            results.append(rec)
            continue

        any_due = True
        if force:
            key = f"window-nudge-force-{cur_now}"
        else:
            # Due without force always has last_at > 0 (see _window_verdict).
            key = f"window-nudge-{int(last_at)}"
        rec["key"] = key

        if dry_run:
            rec["action"] = "would_send"
            results.append(rec)
            continue

        if uid not in list_owner_ids(ddir) or (not force and
                last_owner_message_at(state_dir, ddir, uid)[0] != last_at):
            rec.update(action="skip", reason="owner_changed", due=False)
            results.append(rec)
            continue
        try:
            push = push_fn(state_dir, ddir, text=text, to_user_id=uid, key=key)
        except (OSError, subprocess.SubprocessError) as exc:
            push = {"ok": False, "error": type(exc).__name__}
        if push.get("ok"):
            already = bool(push.get("already_sent"))
            rec["action"] = "sent"
            rec["reason"] = "nudged"
            rec["already_sent"] = already
            sent_any = True
            if last_at and not force:
                upd = dict(prev)
                upd.update({
                    "last_user_at": int(last_at),
                    "nudged_for": int(last_at),
                    "nudged_at": cur_now,
                    "result": "sent",
                    "last_error": "",
                    "fail_for": 0,
                    "fail_count": 0,
                })
                updates[uid] = upd
            _append_poll_log(
                ddir,
                f"WINDOW_NUDGE_SENT to={uid} last_user_at={int(last_at)} "
                f"elapsed={rec['elapsed_secs']} trigger={rec['trigger']} "
                f"already={int(already)}",
            )
        else:
            rec["action"] = "error"
            rec["reason"] = "send_failed"
            err = (push.get("error") or push.get("stderr")
                   or push.get("stdout") or "unknown")
            rec["error"] = str(err)[:300]
            failed_any = True
            if not force:
                attempts = 1
                if int(last_at or 0) and int(prev.get("fail_for") or 0) == int(last_at):
                    attempts = int(prev.get("fail_count") or 0) + 1
                upd = dict(prev)
                upd.update({
                    "last_user_at": int(last_at or 0),
                    "last_attempt_at": cur_now,
                    "result": "failed",
                    "last_error": rec["error"],
                    "fail_for": int(last_at or 0),
                    "fail_count": attempts,
                })
                updates[uid] = upd
            _append_poll_log(
                ddir,
                f"WINDOW_NUDGE_FAILED to={uid} last_user_at={int(last_at or 0)} "
                f"err={rec['error']}",
            )
        results.append(rec)

    if updates and not dry_run:
        with queue_lock(state_dir):
            fresh = _read_window_state(state_dir)
            fresh["version"] = 1
            for uid, upd in updates.items():
                fresh["owners"][uid] = upd
            fresh["updated_at"] = cur_now
            _write_window_state(state_dir, fresh)

    result["results"] = results
    if sent_any and not failed_any:
        result["action"] = "sent"
        result["reason"] = "nudged"
    elif failed_any:
        result["action"] = "error"
        result["reason"] = "send_failed"
        result["ok"] = False
    else:
        reasons = []
        for rec in results:
            if rec["reason"] not in reasons:
                reasons.append(rec["reason"])
        result["reason"] = ",".join(reasons) if reasons else "no_owner"
        if dry_run and any_due:
            result["action"] = "would_send"
            result["reason"] = "would_send"
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="xiaodou_queue.py",
        description="Atomic queue & memory helper for the Xiaodou WeChat bridge.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="Check queue/alerts (with optional micro-wait)")
    p_check.add_argument("--wait", type=int, default=0,
                         help="Micro-wait seconds when idle (0 disables)")
    p_check.add_argument("--total-secs", type=int, default=0,
                         help="Total baton-relay standby window in seconds (0 uses single-shot wait)")
    p_check.add_argument("--continue", dest="continuing", action="store_true",
                         help="Continue an existing baton-relay standby shift")
    p_check.add_argument("--handoff-wait", type=float, default=6.0,
                         help="Seconds to wait for previous relay shift handoff when lock is held")
    p_check.add_argument("--auto-claim", action="store_true",
                         help="Atomically claim pending batch + load cold context")
    p_check.add_argument("--chatlog-lines", type=int, default=30)
    p_check.add_argument("--shared-max-age-hours", type=float, default=6.0)

    claim = sub.add_parser("claim", help="Atomically claim pending -> processing")
    claim.add_argument("--session")
    sub.add_parser("touch", help="Refresh processing lease timestamp")
    sub.add_parser("recheck", help="Merge newly arrived pending msgs into processing")
    sub.add_parser("reply", help="Recheck, send one text and complete from stdin JSON")
    p_latency = sub.add_parser("latency", help="Local first-reply timing percentiles in ms")
    p_latency.add_argument("--limit", type=int, default=100)
    p_latency.add_argument("--mode", choices=("cold", "warm", "llm"))

    p_ctx = sub.add_parser("context", help="Read Mem0-compressed cold-start context")
    p_ctx.add_argument("--chatlog-lines", type=int, default=30)
    p_ctx.add_argument("--shared-max-age-hours", type=float, default=6.0)
    p_ctx.add_argument("--query", default="", help="Optional search query for memory retrieval")

    p_send = sub.add_parser("send", help="Safe keyed send wrapper (body via stdin)")
    p_send.add_argument("--to", required=True)
    p_send.add_argument("--ctx", required=True)
    p_send.add_argument("--key", required=True)
    p_send.add_argument("--text", default=None, help="Optional inline text (default stdin)")
    p_send.add_argument("--stop-typing", action="store_true")

    p_push = sub.add_parser("push", help="Proactive push to owner (resolves owner.json automatically)")
    p_push.add_argument("--to", default=None, help="Target user_id (defaults to primary owner)")
    p_push.add_argument("--text", default=None, help="Text body (default stdin, or pass '-')")
    p_push.add_argument("--key", default=None, help="Optional idempotency key")
    p_push.add_argument("--image", default=None, help="Send an image file instead of text")
    p_push.add_argument("--file", dest="file_path", default=None, help="Send a file attachment instead of text")
    p_push.add_argument("--video", default=None, help="Send a video file instead of text")
    p_push.add_argument("--no-chatlog", action="store_true", help="Do not append push summary to chatlog.md")

    p_sched = sub.add_parser("schedule", help="Manage local scheduled WeChat proactive pushes")
    sched_sub = p_sched.add_subparsers(dest="sched_cmd", required=True)
    p_sa = sched_sub.add_parser("add", help="Schedule a one-shot or daily WeChat push")
    p_sa.add_argument("--in", dest="delay", default=None, help="Relative delay (e.g. 10m, 1h30m, 300)")
    p_sa.add_argument("--at", default=None, help="Local timestamp 'YYYY-MM-DD HH:MM' or ISO8601")
    p_sa.add_argument("--daily", default=None, help="Daily local time 'HH:MM'")
    p_sa.add_argument("--text", default=None, help="Reminder text (default stdin, or pass '-')")
    p_sa.add_argument("--to", default=None, help="Target user_id (defaults to primary owner)")
    p_sa.add_argument("--label", default="", help="Optional human label")
    sched_sub.add_parser("list", help="List pending scheduled WeChat pushes")
    p_sc = sched_sub.add_parser("cancel", help="Cancel a scheduled push by ID")
    p_sc.add_argument("job_id")
    sched_sub.add_parser("run-due", help="Immediately dispatch any due scheduled pushes")

    p_win = sub.add_parser(
        "window", help="23h proactive-message window keepalive (hourly Cron)")
    win_sub = p_win.add_subparsers(dest="win_cmd", required=True)
    p_wn = win_sub.add_parser(
        "nudge", help="Remind the owner to reply after 22h30 of silence")
    p_wn.add_argument("--dry-run", action="store_true",
                      help="Evaluate and print the verdict without sending or saving state")
    p_wn.add_argument("--force", action="store_true",
                      help="Send now regardless of timers (manual test; state is not touched)")
    p_wn.add_argument("--text", default=None,
                      help="Override the reminder text for this run only")
    win_sub.add_parser(
        "status", help="Read-only view: would the hourly Cron nudge right now?")

    p_comp = sub.add_parser("complete", help="Clear processing & append chatlog/events")
    p_comp.add_argument("--user-text", default="")
    p_comp.add_argument("--bot-text", default="")
    p_comp.add_argument("--event-json", action="append", default=[])
    p_comp.add_argument("--stdin-json", action="store_true",
                        help="Read {user_text, bot_text, events} JSON from stdin")
    p_comp.add_argument("--no-chatlog", action="store_true")

    sub.add_parser("receiver-status", help="Inspect daemon.py --queue-only liveness")

    p_mon = sub.add_parser("monitor-check", help="Read-only check for 1h Xiaodou Monitor")
    p_mon.add_argument("--offline", action="store_true")

    p_mem = sub.add_parser("memory", help="Mem0-style compressed long-term memory CLI")
    mem_sub = p_mem.add_subparsers(dest="mem_cmd", required=True)
    p_ms = mem_sub.add_parser("search", help="Hybrid BM25+entity search in long-term memory")
    p_ms.add_argument("query", nargs="?", default="")
    p_ms.add_argument("--top-k", type=int, default=8)
    p_ms.add_argument("--user", default="owner")

    p_ma = mem_sub.add_parser("add", help="Add or consolidate a memory entry")
    p_ma.add_argument("content")
    p_ma.add_argument("--category", default="fact")
    p_ma.add_argument("--op", default="", choices=["", "ADD", "UPDATE", "DELETE"])
    p_ma.add_argument("--target-id", default="")
    p_ma.add_argument("--user", default="owner")

    p_md = mem_sub.add_parser("delete", help="Soft-delete a memory entry by ID")
    p_md.add_argument("mem_id")
    p_md.add_argument("--user", default=None)

    p_ml = mem_sub.add_parser("list", help="List active memories")
    p_ml.add_argument("--limit", type=int, default=20)
    p_ml.add_argument("--user", default="owner")

    p_mc = mem_sub.add_parser("compact", help="Compact chatlog and refresh rolling summary")
    p_mc.add_argument("--force", action="store_true")
    p_mc.add_argument("--summary", default=None, help="Optional curated rolling summary text")
    p_mc.add_argument("--summary-stdin", action="store_true",
                      help="Read curated rolling summary from stdin")
    p_mc.add_argument("--user", default="owner")

    p_mr = mem_sub.add_parser("review-pending",
                              help="Fetch unreviewed chatlog turns for daily 04:00 review")
    p_mr.add_argument("--max-chars", type=int, default=24000)
    p_mr.add_argument("--user", default="owner")

    p_mst = mem_sub.add_parser("stats", help="Show memory & compression statistics")
    p_mst.add_argument("--user", default="owner")

    args = parser.parse_args(argv)
    state_dir = get_state_dir()
    ddir = get_data_dir()

    if args.cmd == "latency":
        if latency is None:
            print(json.dumps({"available": False, "reason": "xiaodou_latency unavailable"}))
            return 1
        print(json.dumps(latency.report(state_dir, args.limit, args.mode)))
        return 0
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd == "claim":
        print(json.dumps(claim_pending(state_dir, ddir, session=args.session), ensure_ascii=False))
        return 0
    if args.cmd == "touch":
        res = touch_processing(state_dir)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.cmd == "recheck":
        print(json.dumps(recheck_and_merge(state_dir, ddir), ensure_ascii=False))
        return 0
    if args.cmd == "context":
        print(json.dumps(
            load_cold_context(
                state_dir, ddir,
                chatlog_lines=args.chatlog_lines,
                shared_max_age_hours=args.shared_max_age_hours,
                query=args.query,
            ),
            ensure_ascii=False,
        ))
        return 0
    if args.cmd == "reply":
        return cmd_reply(state_dir, ddir, json.load(sys.stdin))
    if args.cmd == "send":
        return cmd_send(args)
    if args.cmd == "push":
        return cmd_push(state_dir, ddir, args)
    if args.cmd == "schedule":
        if args.sched_cmd == "add":
            text = args.text
            if text is None or text == "-":
                text = sys.stdin.read()
            try:
                job = add_scheduled_message(
                    state_dir, ddir, text,
                    due_at=args.at, delay_secs=args.delay,
                    daily=args.daily, to_user_id=args.to, label=args.label,
                )
            except ValueError as e:
                print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
                return 2
            print(json.dumps({"ok": True, "job": job}, ensure_ascii=False))
            return 0
        if args.sched_cmd == "list":
            jobs = list_scheduled_messages(state_dir)
            print(json.dumps({"ok": True, "count": len(jobs), "jobs": jobs}, ensure_ascii=False))
            return 0
        if args.sched_cmd == "cancel":
            res = cancel_scheduled_message(state_dir, args.job_id)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get("removed") else 1
        if args.sched_cmd == "run-due":
            res = run_due_schedules(state_dir, ddir)
            print(json.dumps({"ok": True, **res}, ensure_ascii=False))
            return 0
    if args.cmd == "window":
        if args.win_cmd == "status":
            res = run_window_nudge(state_dir, ddir, dry_run=True)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        res = run_window_nudge(
            state_dir, ddir,
            dry_run=bool(args.dry_run),
            force=bool(args.force),
            text=args.text,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.cmd == "complete":
        user_text = args.user_text
        bot_text = args.bot_text
        events = []
        if args.stdin_json:
            payload = json.loads(sys.stdin.read() or "{}")
            user_text = payload.get("user_text", user_text)
            bot_text = payload.get("bot_text", bot_text)
            events.extend(payload.get("events") or [])
        for raw in args.event_json:
            try:
                events.append(json.loads(raw))
            except ValueError:
                pass
        res = complete_processing(
            state_dir, ddir,
            user_text=user_text,
            bot_text=bot_text,
            events=events,
            write_chatlog=not args.no_chatlog,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if args.cmd == "receiver-status":
        res = get_receiver_status(state_dir)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if (res["running"] and not res["stale"]) else 1
    if args.cmd == "monitor-check":
        decision, reasons, details = evaluate_monitor_check(
            state_dir, ddir, offline=args.offline
        )
        reason = ",".join(reasons) if reasons else "ok"
        out = {
            "decision": decision,
            "reason": reason,
            "payload": details,
        }
        encoded = json.dumps(out, ensure_ascii=False)
        if len(encoded.encode("utf-8")) > 15360:
            out["payload"] = {
                "truncated": True,
                "pending_count": details.get("pending_count"),
                "health_exit": details.get("health_exit"),
                "receiver_running": (details.get("receiver") or {}).get("running"),
            }
            encoded = json.dumps(out, ensure_ascii=False)
        print(encoded)
        return 0
    if args.cmd == "memory":
        active, _ = _read_queue_strict(os.path.join(state_dir, PROCESSING_NAME), quarantine=False)
        if active:
            state_dir, ddir = _sender_dirs(state_dir, ddir, active[0].get("from_user_id"))
        if xm is None:
            print(json.dumps({"ok": False, "error": "xiaodou_memory unavailable"}))
            return 1
        if args.mem_cmd == "search":
            hits = xm.search_memories(
                state_dir, args.query, user_id=args.user, top_k=args.top_k
            )
            print(json.dumps({"ok": True, "count": len(hits), "results": hits},
                             ensure_ascii=False))
            return 0
        if args.mem_cmd == "add":
            op = {"content": args.content, "category": args.category}
            if args.op:
                op["op"] = args.op
            if args.target_id:
                op["target_id"] = args.target_id
            res = xm.ingest_memory_ops(state_dir, [op], user_id=args.user, source="cli")
            print(json.dumps({"ok": True, **res}, ensure_ascii=False))
            return 0
        if args.mem_cmd == "delete":
            res = xm.delete_memory(state_dir, args.mem_id, user_id=args.user)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if args.mem_cmd == "list":
            rows = xm.list_memories(state_dir, user_id=args.user, limit=args.limit)
            print(json.dumps({"ok": True, "count": len(rows), "memories": rows},
                             ensure_ascii=False))
            return 0
        if args.mem_cmd == "review-pending":
            res = xm.get_pending_review(
                state_dir, ddir, user_id=args.user, max_chars=args.max_chars
            )
            print(json.dumps({"ok": True, **res}, ensure_ascii=False))
            return 0
        if args.mem_cmd == "compact":
            custom_summary = args.summary
            if args.summary_stdin:
                custom_summary = sys.stdin.read()
            res = xm.compact_context(
                state_dir, ddir, user_id=args.user, force=args.force,
                custom_summary=custom_summary, mark_reviewed=True,
            )
            print(json.dumps({"ok": True, **res}, ensure_ascii=False))
            return 0
        if args.mem_cmd == "stats":
            res = xm.get_memory_stats(state_dir, ddir, user_id=args.user)
            print(json.dumps({"ok": True, **res}, ensure_ascii=False))
            return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
