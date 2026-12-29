#!/usr/bin/env python3
"""Tests for the 23-hour proactive-message window keepalive (`window nudge`)."""
from datetime import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
XIAODOU_DIR = os.path.join(ROOT, "examples", "xiaodou")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if XIAODOU_DIR not in sys.path:
    sys.path.insert(0, XIAODOU_DIR)

import xiaodou_queue as xq  # noqa: E402

HOUR = 3600


class WindowNudgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-window-")
        self.data = os.path.join(self.tmp, "data")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.data)
        os.makedirs(self.state)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._write_json(os.path.join(self.data, "owner.json"),
                         {"owner_id": "owner-1", "owner_ids": ["owner-1"]})
        self.sent = []

    # --- helpers -----------------------------------------------------------
    def _write_json(self, path, obj):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)

    def _set_last_user(self, uid, ts):
        path = os.path.join(self.data, "contacts.json")
        contacts = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                contacts = json.load(f)
        contacts.setdefault(uid, {})["context_token"] = "ctx"
        contacts[uid]["updated_at"] = int(ts)
        self._write_json(path, contacts)

    def _pusher(self, state_dir, ddir, text=None, to_user_id=None, key=None,
                **kwargs):
        self.sent.append({"text": text, "to": to_user_id, "key": key})
        return {"ok": True, "already_sent": False}

    def _run(self, **kwargs):
        kwargs.setdefault("pusher", self._pusher)
        kwargs.setdefault("after_secs", 23 * HOUR)
        kwargs.setdefault("ttl_secs", 24 * HOUR)
        kwargs.setdefault("margin_secs", 900)
        kwargs.setdefault("tick_minute", 7)
        kwargs.setdefault("text", "回我一句呗")
        return xq.run_window_nudge(self.state, self.data, **kwargs)

    def _state(self):
        with open(os.path.join(self.state, xq.WINDOW_NUDGE_NAME),
                  encoding="utf-8") as f:
            return json.load(f)

    # --- decision logic ----------------------------------------------------
    def test_resident_threshold_cutoff_and_overlap(self):
        t0 = int(time.time()) - 81000
        self._set_last_user("owner-1", t0)
        heartbeat = os.path.join(self.state, "ilink-window-worker-heartbeat")
        with open(heartbeat, "w"):
            pass
        os.utime(heartbeat, (t0 + 80990, t0 + 80990))
        def overlapping(*args, **kwargs):
            self.assertEqual(self._run(now=t0 + 81000)["reason"], "busy")
            return self._pusher(*args, **kwargs)
        with patch.dict(os.environ, {}, clear=True):
            def check(age):
                return xq.run_window_nudge(self.state, self.data, now=t0 + age,
                                           pusher=overlapping)
            self.assertEqual(check(80999)["reason"], "window_active")
            self.assertEqual(check(81000)["action"], "sent")
            self.assertEqual(check(81030)["reason"], "already_nudged")
            self.assertEqual(check(82800)["reason"], "window_expired")
            self.assertEqual(len(self.sent), 1)

    def test_new_message_before_send_cancels_draft(self):
        with patch.object(xq, "last_owner_message_at",
                          side_effect=[(100, "contacts"), (83000, "contacts")]):
            self.assertEqual(self._run(now=83000)["action"], "skip")
        self.assertFalse(self.sent)

    def test_timeout_and_partial_failure(self):
        self._write_json(os.path.join(self.data, "owner.json"),
                         {"owner_ids": ["owner-1", "owner-2"]})
        for uid in ("owner-1", "owner-2"):
            self._set_last_user(uid, 100)
        def send(*args, **kwargs):
            if kwargs["to_user_id"] == "owner-1":
                raise subprocess.TimeoutExpired("fake", 120)
            return self._pusher(*args, **kwargs)
        self.assertEqual(self._run(now=83000, pusher=send)["action"], "error")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self._run(now=86500, pusher=send)["reason"], "window_expired")

    def test_skips_until_23h_then_nudges_once(self):
        t0 = 1800000000
        self._set_last_user("owner-1", t0)

        r = self._run(now=t0 + 22 * HOUR)
        self.assertEqual(r["action"], "skip")
        self.assertEqual(r["reason"], "window_active")
        self.assertEqual(self.sent, [])

        r = self._run(now=t0 + 23 * HOUR + 60)
        self.assertEqual(r["action"], "sent")
        self.assertEqual(r["reason"], "nudged")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["to"], "owner-1")
        self.assertEqual(self.sent[0]["key"], f"window-nudge-{t0}")
        self.assertEqual(self.sent[0]["text"], "回我一句呗")
        rec = r["results"][0]
        self.assertEqual(rec["trigger"], "threshold")
        self.assertTrue(rec["already_sent"] is False)

        st = self._state()
        self.assertEqual(st["owners"]["owner-1"]["nudged_for"], t0)
        self.assertEqual(st["owners"]["owner-1"]["result"], "sent")
        with open(os.path.join(self.data, "poll.log"), encoding="utf-8") as f:
            self.assertIn("WINDOW_NUDGE_SENT", f.read())

    def test_one_nudge_per_owner_message_even_when_cron_reruns(self):
        t0 = 1800000000
        self._set_last_user("owner-1", t0)
        self._run(now=t0 + 23 * HOUR + 60)
        self.assertEqual(len(self.sent), 1)

        r = self._run(now=t0 + 23 * HOUR + 1800)
        self.assertEqual(r["action"], "skip")
        self.assertEqual(r["reason"], "already_nudged")
        self.assertEqual(len(self.sent), 1)

        # Past 24h with no reply the window is gone; nothing more to send.
        r = self._run(now=t0 + 25 * HOUR)
        self.assertEqual(r["action"], "skip")
        self.assertEqual(r["reason"], "window_expired")
        self.assertEqual(len(self.sent), 1)

    def test_new_owner_message_rearms_the_window(self):
        t0 = 1800000000
        self._set_last_user("owner-1", t0)
        self._run(now=t0 + 23 * HOUR + 60)
        self.assertEqual(len(self.sent), 1)

        t1 = t0 + 23 * HOUR + 3600
        self._set_last_user("owner-1", t1)

        r = self._run(now=t1 + 22 * HOUR)
        self.assertEqual(r["reason"], "window_active")
        self.assertEqual(len(self.sent), 1)

        r = self._run(now=t1 + 23 * HOUR + 10)
        self.assertEqual(r["action"], "sent")
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1]["key"], f"window-nudge-{t1}")
        self.assertEqual(self._state()["owners"]["owner-1"]["nudged_for"], t1)

    def test_expired_window_without_prior_nudge_is_skipped(self):
        t0 = 1800000000
        self._set_last_user("owner-1", t0)
        r = self._run(now=t0 + 24 * HOUR + 5)
        self.assertEqual(r["action"], "skip")
        self.assertEqual(r["reason"], "window_expired")
        self.assertEqual(self.sent, [])

    def test_early_guard_fires_one_tick_before_23h_near_the_cutoff(self):
        # A tick instant at minute 7; next tick is 3600s away.
        now = int(datetime(2026, 12, 19, 7, 7, 0).timestamp())
        self.assertEqual(xq.secs_until_next_tick(now, 7), 3600)
        self.assertEqual(xq.secs_until_next_tick(now + 1, 7), 3599)
        self.assertEqual(xq.secs_until_next_tick(now - 1, 7), 1)

        # 22h59m elapsed: the next tick would be 23h59m, only 1 min before the
        # 24h cutoff -> with a 15 min margin the nudge goes out now.
        self._set_last_user("owner-1", now - (22 * HOUR + 59 * 60))
        r = self._run(now=now, tick_minute=7, margin_secs=900)
        self.assertEqual(r["action"], "sent")
        self.assertEqual(r["results"][0]["trigger"], "early_guard")

    def test_early_guard_stays_quiet_when_next_tick_has_room(self):
        now = int(datetime(2026, 12, 19, 7, 7, 0).timestamp())
        self._set_last_user("owner-1", now - 22 * HOUR)
        r = self._run(now=now, tick_minute=7, margin_secs=900)
        self.assertEqual(r["action"], "skip")
        self.assertEqual(r["reason"], "window_active")
        self.assertEqual(self.sent, [])

    def test_chatlog_fallback_when_contacts_missing(self):
        t0 = int(datetime(2026, 12, 18, 10, 0, 0).timestamp())
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t0))
        later = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t0 + 600))
        with open(os.path.join(self.data, "chatlog.md"), "w", encoding="utf-8") as f:
            f.write(f"[{stamp}] 用户：在吗\n")
            f.write(f"[{later}] 我：在的\n")
        r = self._run(now=t0 + 23 * HOUR + 120)
        self.assertEqual(r["action"], "sent")
        self.assertEqual(r["results"][0]["source"], "chatlog")
        self.assertEqual(self.sent[0]["key"], f"window-nudge-{t0}")

    def test_no_owner_message_never_nudges(self):
        r = self._run(now=1800000000)
        self.assertEqual(r["action"], "skip")
        self.assertEqual(r["reason"], "no_owner_message")
        self.assertEqual(self.sent, [])

    def test_dry_run_never_sends_or_writes_state(self):
        t0 = 1800000000
        self._set_last_user("owner-1", t0)
        r = self._run(now=t0 + 23 * HOUR + 60, dry_run=True)
        self.assertEqual(r["action"], "would_send")
        self.assertEqual(r["reason"], "would_send")
        self.assertEqual(r["results"][0]["action"], "would_send")
        self.assertEqual(self.sent, [])
        self.assertFalse(os.path.exists(
            os.path.join(self.state, xq.WINDOW_NUDGE_NAME)))

    def test_failed_send_retries_on_later_ticks_then_gives_up(self):
        t0 = 1800000000
        self._set_last_user("owner-1", t0)

        def failing(*args, **kwargs):
            self.sent.append({"failed": True})
            return {"ok": False, "error": "PROACTIVE_FAILED: transient"}

        r = self._run(now=t0 + 23 * HOUR + 60, pusher=failing)
        self.assertEqual(r["action"], "error")
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "send_failed")
        st = self._state()
        self.assertEqual(st["owners"]["owner-1"]["result"], "failed")
        self.assertNotIn("nudged_for", st["owners"]["owner-1"])
        self.assertEqual(st["owners"]["owner-1"]["fail_count"], 1)

        for seconds, expected in [(61, "retry_wait"), (360, "send_failed"),
                                  (660, "send_failed"), (960, "attempts_exhausted"),
                                  (3600, "window_expired")]:
            result = self._run(now=t0 + 23 * HOUR + seconds, pusher=failing)
            self.assertEqual(result["reason"], expected)
        self.assertEqual(len(self.sent), 3)

        # A fresh owner message resets everything and a later window nudges again.
        t1 = t0 + 27 * HOUR
        self._set_last_user("owner-1", t1)
        r5 = self._run(now=t1 + 23 * HOUR + 60)
        self.assertEqual(r5["action"], "sent")
        self.assertEqual(self.sent[-1]["key"], f"window-nudge-{t1}")
        st = self._state()
        self.assertEqual(st["owners"]["owner-1"]["fail_count"], 0)

    def test_force_sends_while_window_is_active_without_touching_state(self):
        t0 = 1800000000
        self._set_last_user("owner-1", t0)
        r = self._run(now=t0 + 3600, force=True)
        self.assertEqual(r["action"], "sent")
        self.assertEqual(r["results"][0]["trigger"], "force")
        self.assertTrue(self.sent[0]["key"].startswith("window-nudge-force-"))
        # A manual test must not consume the real reminder for this message.
        self.assertFalse(os.path.exists(
            os.path.join(self.state, xq.WINDOW_NUDGE_NAME)))
        r2 = self._run(now=t0 + 23 * HOUR + 60)
        self.assertEqual(r2["action"], "sent")
        self.assertEqual(r2["results"][0]["trigger"], "threshold")

    def test_multiple_owners_are_evaluated_independently(self):
        self._write_json(os.path.join(self.data, "owner.json"),
                         {"owner_id": "owner-1",
                          "owner_ids": ["owner-1", "owner-2"]})
        t0 = 1800000000
        self._set_last_user("owner-1", t0 - 25 * HOUR)
        self._set_last_user("owner-2", t0)

        # owner-1 has been quiet > 24h already (expired); owner-2 is due.
        r = self._run(now=t0 + 23 * HOUR + 300)
        self.assertEqual(r["action"], "sent")
        self.assertEqual([s["to"] for s in self.sent], ["owner-2"])
        by_to = {x["to"]: x for x in r["results"]}
        self.assertEqual(by_to["owner-1"]["reason"], "window_expired")
        self.assertEqual(by_to["owner-2"]["action"], "sent")


class WindowNudgeCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-window-cli-")
        self.data = os.path.join(self.tmp, "data")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.data)
        os.makedirs(self.state)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        with open(os.path.join(self.data, "owner.json"), "w", encoding="utf-8") as f:
            json.dump({"owner_id": "owner-1", "owner_ids": ["owner-1"]}, f)
        with open(os.path.join(self.data, "contacts.json"), "w", encoding="utf-8") as f:
            json.dump({"owner-1": {"context_token": "ctx",
                                   "updated_at": int(time.time()) - 3600}}, f)
        self.capture = os.path.join(self.tmp, "sent.jsonl")
        self.fake = os.path.join(self.tmp, "fake_ilink.py")
        with open(self.fake, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"CAP = {self.capture!r}\n"
                "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
                "if cmd == 'proactive':\n"
                "    to = sys.argv[2]\n"
                "    text = sys.stdin.read()\n"
                "    key = sys.argv[sys.argv.index('--key') + 1] if '--key' in sys.argv else ''\n"
                "    with open(CAP, 'a', encoding='utf-8') as out:\n"
                "        out.write(json.dumps({'to': to, 'text': text, 'key': key}, ensure_ascii=False) + '\\n')\n"
                "    print('PROACTIVE_OK')\n"
                "    sys.exit(0)\n"
                "sys.exit(2)\n"
            )
        self.env = dict(os.environ)
        self.env.update({
            "ILINK_DATA_DIR": self.data,
            "ILINK_HOOK_STATE_DIR": self.state,
            "ILINK_CLIENT": self.fake,
            "ILINK_WINDOW_NUDGE_AFTER_SECS": "60",
            "ILINK_WINDOW_TTL_SECS": "7200",
            "ILINK_WINDOW_NUDGE_MARGIN_SECS": "60",
            "ILINK_WINDOW_CRON_MINUTE": "7",
        })

    def _run_cli(self, *args):
        return subprocess.run(
            [sys.executable, os.path.join(XIAODOU_DIR, "xiaodou_queue.py"), *args],
            text=True, capture_output=True, env=self.env, timeout=30,
        )

    def test_resident_worker_and_hourly_script_share_delivery(self):
        import daemon
        import threading
        done = threading.Event()
        stop = {"stop": False}

        def finish(seconds):
            self.assertEqual(seconds, 30)
            stop["stop"] = True
            done.set()

        with patch.dict(os.environ, self.env), patch.object(daemon, "time") as clock:
            clock.sleep.side_effect = finish
            worker = daemon._start_window_worker(self.state, self.data, stop)
            self.assertTrue(done.wait(5))
            worker.join(2)
        self.assertTrue(os.path.exists(os.path.join(self.state, "ilink-window-worker-heartbeat")))
        result = subprocess.run(["bash", os.path.join(XIAODOU_DIR, "xiaodou-window-nudge.sh")],
                                env=self.env, capture_output=True, text=True, check=True, timeout=10)
        self.assertEqual(json.loads(result.stdout)["reason"], "already_nudged")
        with open(self.capture, encoding="utf-8") as capture:
            self.assertEqual(len(capture.readlines()), 1)

    def test_cli_nudge_sends_once_and_persists_state(self):
        r = self._run_cli("window", "nudge")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        out = json.loads(r.stdout)
        self.assertEqual(out["action"], "sent")
        rec = out["results"][0]
        self.assertEqual(rec["to"], "owner-1")
        self.assertEqual(rec["trigger"], "threshold")
        self.assertTrue(rec["key"].startswith("window-nudge-"))

        with open(self.capture, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["to"], "owner-1")
        self.assertTrue(rows[0]["text"].strip())
        self.assertEqual(rows[0]["key"], rec["key"])

        with open(os.path.join(self.data, "chatlog.md"), encoding="utf-8") as f:
            self.assertIn("我：", f.read())

        r2 = self._run_cli("window", "nudge")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        out2 = json.loads(r2.stdout)
        self.assertEqual(out2["action"], "skip")
        self.assertEqual(out2["reason"], "already_nudged")
        with open(self.capture, encoding="utf-8") as f:
            self.assertEqual(len(f.readlines()), 1)

        r3 = self._run_cli("window", "status")
        self.assertEqual(r3.returncode, 0, r3.stderr)
        out3 = json.loads(r3.stdout)
        self.assertTrue(out3["dry_run"])

    def test_shell_wrapper_dry_run(self):
        wrapper = os.path.join(XIAODOU_DIR, "xiaodou-window-nudge.sh")
        r = subprocess.run(["bash", wrapper, "--dry-run"], text=True,
                           capture_output=True, env=self.env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        out = json.loads(r.stdout)
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["results"][0]["action"], "would_send")
        self.assertFalse(os.path.exists(self.capture))


if __name__ == "__main__":
    unittest.main()
