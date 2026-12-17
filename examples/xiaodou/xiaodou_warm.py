"""Segmented wait with a fenced handoff between overlapping relay workers."""
import argparse
import json
import os
import secrets
import time

import xiaodou_queue as q


def seconds(name, default):
    try:
        return max(1, int(os.environ.get("ILINK_WARM_" + name, default)))
    except ValueError:
        return default


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and all(isinstance(data.get(k), int)
                                         for k in ("since", "activity", "heartbeat", "until")):
            return data
    except (ValueError, OSError):
        pass
    return {}


def renew(state, sender="", relay=False, now=None):
    """Called under queue_lock. A relay inherits the remaining idle window."""
    now = int(time.time()) if now is None else now
    path = os.path.join(state, q.WARM_NAME)
    old = read(path)
    if relay:
        if (not old or not old.get("managed") or not q.warm_alive(state, now)
                or now - old["since"] < seconds("RELAY_AFTER", 1800)
                or os.path.exists(os.path.join(state, q.PROCESSING_NAME))
                or os.path.exists(os.path.join(state, q.PENDING_NAME))):
            return None
    elif not q.warm_alive(state, now):
        old = {}
    since = now if relay else old.get("since", now)
    activity = old["activity"] if relay else now
    idle = seconds("IDLE", 3000)
    if relay:
        idle = old.get("idle", idle)
    elif os.getenv("ILINK_WARM_ADAPTIVE") == "1" and not old:
        idle = min(idle, seconds("FIRST_IDLE", 900))
    until = min(since + seconds("TOTAL", 6000), activity + idle)
    if until <= now:
        return None
    token = secrets.token_hex(12)
    q._atomic_json_write(path, dict(since=since, activity=activity, until=until,
                                   heartbeat=now, idle=idle, session=token, managed=True,
                                   sender="" if relay else sender))
    return token


def wait(state, continuing=False, session=None):
    path = os.path.join(state, q.WARM_NAME)
    pending = os.path.join(state, q.PENDING_NAME)
    start = time.monotonic()
    call = min(240, seconds("CALL_CAP", 200))
    poll = min(10, seconds("POLL", 1))
    with q.queue_lock(state):
        now = int(time.time())
        marker = read(path)
        if session and marker.get("session") != session:
            return "TOTAL_CAP"
        if not session and not continuing:
            session = renew(state, marker.get("sender", ""), now=now)
            marker = read(path)
            marker["managed"] = False
            q._atomic_json_write(path, marker)
        if not marker:
            return "TOTAL_CAP"
        session = marker.get("session")
        end = marker["since"] + seconds("TOTAL", 6000)
        idle = marker["activity"] + marker.get("idle", seconds("IDLE", 3000))
    while True:
        with q.queue_lock(state):
            current = read(path)
            if not current or current.get("session") != session:
                return "TOTAL_CAP"
            now = int(time.time())
            left = call - (time.monotonic() - start)
            if now >= min(end, idle):
                os.unlink(path)
                return "TOTAL_CAP" if now >= end else "IDLE_TIMEOUT"
            msgs, _ = q._read_queue_strict(pending, quarantine=False)
            if msgs or left <= 0 or now - current["heartbeat"] >= 10:
                current["heartbeat"] = now
                q._atomic_json_write(path, current)
            if msgs:
                if current.get("sender") and msgs[0].get("from_user_id") != current["sender"]:
                    os.unlink(path)
                    return "TOTAL_CAP"
                return "NEW_MESSAGES"
            if left <= 0:
                return "CONTINUE_WAIT"
        time.sleep(min(poll, left, min(end, idle) - now))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--continue", dest="continuing", action="store_true")
    parser.add_argument("--session")
    args = parser.parse_args()
    print(wait(q.get_state_dir(), args.continuing, args.session))
