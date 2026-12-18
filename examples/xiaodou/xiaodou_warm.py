"""Segmented warm wait helper for Xiaodou (no brittle session-token fencing)."""
import argparse
import json
import contextlib
import os
import time

import xiaodou_queue as q


def seconds(name, default, minimum=1):
    try:
        return max(minimum, int(os.environ.get("ILINK_WARM_" + name, default)))
    except ValueError:
        return default


def poll_seconds():
    try:
        return max(0.2, min(10.0, float(os.environ.get("ILINK_WARM_POLL", "0.5"))))
    except ValueError:
        return 0.5


def read(path):
    try:
        import json
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and all(isinstance(data.get(k), int)
                                         for k in ("since", "activity", "heartbeat", "until")):
            return data
    except (ValueError, OSError):
        pass
    return {}


def renew(state, sender="", relay=False, now=None):
    """Called under queue_lock. Refresh activity/until while preserving `since`."""
    if relay:
        return None
    now = int(time.time()) if now is None else now
    path = os.path.join(state, q.WARM_NAME)
    old = read(path)
    if not q.warm_alive(state, now):
        old = {}
    since = old.get("since", now)
    activity = now
    idle = seconds("IDLE", 3000)
    if os.getenv("ILINK_WARM_ADAPTIVE") == "1" and not old:
        idle = min(idle, seconds("FIRST_IDLE", 900))
    total = seconds("TOTAL", 0, minimum=0)
    until = activity + idle
    if total > 0:
        until = min(since + total, until)
    if until <= now:
        return None
    marker = dict(since=since, activity=activity, until=until, heartbeat=now, idle=idle)
    q._atomic_json_write(path, marker)
    return marker


def wait(state, continuing=False, session=None):
    del session  # accepted for backwards CLI compatibility; intentionally not fenced
    path = os.path.join(state, q.WARM_NAME)
    pending = os.path.join(state, q.PENDING_NAME)
    start = time.monotonic()
    call = min(240, seconds("CALL_CAP", 200))
    poll = poll_seconds()
    with q.queue_lock(state):
        now = int(time.time())
        marker = read(path)
        if not continuing or not marker:
            renew(state, now=now)
            marker = read(path)
        if not marker:
            return "TOTAL_CAP"
        total = seconds("TOTAL", 0, minimum=0)
        end = (marker["since"] + total) if total > 0 else None
        idle = marker["activity"] + marker.get("idle", seconds("IDLE", 3000))
    with q.queue_wakeup(state) as wait_for_queue:
        return _watch(state, path, pending, start, call, poll, end, idle, wait_for_queue)


def _watch(state, path, pending, start, call, poll, end, idle, wait_for_queue):
    while True:
        with q.queue_lock(state):
            current = read(path)
            if not current:
                return "TOTAL_CAP"
            now = int(time.time())
            left = call - (time.monotonic() - start)
            limit = idle if end is None else min(end, idle)
            if now >= limit:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
                return "TOTAL_CAP" if (end is not None and now >= end) else "IDLE_TIMEOUT"
            msgs, _ = q._read_queue_strict(pending, quarantine=False)
            if msgs or left <= 0 or now - current["heartbeat"] >= 10:
                current["heartbeat"] = now
                q._atomic_json_write(path, current)
            if msgs:
                return "NEW_MESSAGES"
            if left <= 0:
                return "CONTINUE_WAIT"
        wait_for_queue(max(0.05, min(poll, left, max(0.05, limit - now))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--continue", dest="continuing", action="store_true")
    parser.add_argument("--session", default=None)
    parser.add_argument("--auto-claim", metavar="CURRENT_SENDER")
    args = parser.parse_args()
    state = q.get_state_dir()
    status = wait(state, args.continuing, args.session)
    if args.auto_claim and status == "NEW_MESSAGES":
        batch = q.claim_pending(state, q.get_data_dir(), expected_sender=args.auto_claim)
        print(json.dumps({"action": "work" if batch["claimed"] else "no_work",
                          "batch": batch}, ensure_ascii=False))
    else:
        print(status)
