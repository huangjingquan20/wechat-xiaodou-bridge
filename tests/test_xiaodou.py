#!/usr/bin/env python3
"""Tests for the Xiaodou cloud-computer WeChat iLink bridge adaptation.

Covers:
  * daemon.py --queue-only production receiver (atomic enqueue, commit ledger,
    corrupt queue quarantine, stale processing merge-recovery, alert state
    machine, distinct ilink-receiver-heartbeat that never triggers Muse hook
    self-lock)
  * ilink.py health receiver-heartbeat integration
  * examples/xiaodou/xiaodou_queue.py (check, micro-wait lock, auto-claim +
    cold context, recheck burst merge, safe send guard, complete + chatlog /
    memory-events trimming, strictly read-only monitor-check)
  * examples/xiaodou/xiaodou-warm-wait.sh (1s poll, hard call-cap below
    Xiaodou's 300s Bash limit, works with or without jq)
  * examples/xiaodou/xiaodou-receiver.sh + xiaodou-monitor.sh real process
    lifecycle (setsid start, idempotent ensure, monitor silent, clean stop)
"""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

try:
    import fcntl
except ImportError:
    fcntl = None

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
XIAODOU_DIR = os.path.join(ROOT, "examples", "xiaodou")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if XIAODOU_DIR not in sys.path:
    sys.path.insert(0, XIAODOU_DIR)

import daemon  # noqa: E402
import ilink  # noqa: E402
import xiaodou_queue as xq  # noqa: E402


class QueueOnlyReceiverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-xiaodou-recv-")
        self.data = os.path.join(self.tmp, "data")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.data)
        os.makedirs(self.state)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_enqueue_commits_and_touches_only_receiver_heartbeat(self):
        msgs = [{"message_id": "m1", "from_user_id": "u1",
                 "context_token": "c1", "text": "你好"}]
        commit = {"cursor": "C1", "ids": ["m1"]}
        committed = []

        with mock.patch.object(
            daemon, "poll_once_detailed",
            return_value=("ok", msgs, commit, ""),
        ), mock.patch.object(
            daemon, "_commit_batch_env",
            side_effect=lambda c, s, d: committed.append(c) or True,
        ), mock.patch.object(daemon, "_light_typing_async") as mock_typing:
            outcome, count = daemon.queue_only_step(self.state, self.data, now=1000)

        self.assertEqual((outcome, count), ("enqueued", 1))
        self.assertEqual(committed, [commit])
        mock_typing.assert_called_once()
        # Pending file has the batch; commit-pending ledger cleaned up.
        with open(os.path.join(self.state, "ilink-pending.json"),
                  encoding="utf-8") as f:
            queued = json.load(f)
            self.assertGreater(queued["msgs"][0].pop("_received_ms"), 0)
            self.assertEqual(queued, {"msgs": msgs})
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "ilink-commit-pending.json")))
        # Receiver heartbeat refreshed, Muse hook heartbeat untouched.
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "ilink-receiver-heartbeat")))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "ilink-heartbeat")))

    def test_multiple_polls_merge_and_dedupe_without_blocking(self):
        m1 = {"message_id": "m1", "from_user_id": "u1", "text": "第一句"}
        m2 = {"message_id": "m2", "from_user_id": "u1", "text": "第二句"}
        daemon.enqueue_pending_msgs(self.state, self.data, [m1])
        total = daemon.enqueue_pending_msgs(self.state, self.data, [m1, m2])
        self.assertEqual(total, 2)
        with open(os.path.join(self.state, "ilink-pending.json"),
                  encoding="utf-8") as f:
            got = json.load(f)["msgs"]
        self.assertEqual([m["message_id"] for m in got], ["m1", "m2"])

    def test_commit_failure_blocks_next_poll_until_flushed(self):
        msgs = [{"message_id": "m10", "from_user_id": "u1", "text": "hi"}]
        commit = {"cursor": "C10", "ids": ["m10"]}

        # Round 1: enqueue succeeds, commit fails -> ledger remains.
        with mock.patch.object(
            daemon, "poll_once_detailed",
            return_value=("ok", msgs, commit, ""),
        ), mock.patch.object(daemon, "_commit_batch_env", return_value=False), \
                mock.patch.object(daemon, "_light_typing_async"):
            outcome, count = daemon.queue_only_step(self.state, self.data, now=2000)
        self.assertEqual((outcome, count), ("enqueued", 1))
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "ilink-commit-pending.json")))

        # Round 2: retry still fails -> poll MUST NOT be called.
        with mock.patch.object(daemon, "poll_once_detailed") as mock_poll, \
                mock.patch.object(daemon, "_commit_batch_env", return_value=False):
            outcome2, _ = daemon.queue_only_step(self.state, self.data, now=2010)
        self.assertEqual(outcome2, "commit_pending")
        mock_poll.assert_not_called()

        # Round 3: retry succeeds -> ledger removed and poll runs again.
        with mock.patch.object(
            daemon, "poll_once_detailed",
            return_value=("ok", [], None, ""),
        ) as mock_poll, mock.patch.object(daemon, "_commit_batch_env",
                                          return_value=True):
            outcome3, _ = daemon.queue_only_step(self.state, self.data, now=2020)
        self.assertEqual(outcome3, "empty")
        mock_poll.assert_called_once()
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "ilink-commit-pending.json")))

    def test_corrupt_pending_quarantined_and_new_batch_enqueued(self):
        pending_path = os.path.join(self.state, "ilink-pending.json")
        with open(pending_path, "w", encoding="utf-8") as f:
            f.write("{corrupt json")
        daemon.enqueue_pending_msgs(
            self.state, self.data, [{"message_id": "m99", "text": "fresh"}]
        )
        corrupts = [n for n in os.listdir(self.state)
                    if n.startswith("ilink-pending.json.corrupt-")]
        self.assertEqual(len(corrupts), 1)
        with open(pending_path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["msgs"][0]["message_id"], "m99")
        with open(os.path.join(self.data, "poll.log"), encoding="utf-8") as f:
            self.assertIn("PENDING_CORRUPT", f.read())

    def test_stale_processing_recovered_ahead_of_newer_pending(self):
        proc = os.path.join(self.state, "ilink-processing.json")
        pend = os.path.join(self.state, "ilink-pending.json")
        with open(proc, "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": "old1", "text": "早到的"}]}, f)
        with open(pend, "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": "new2", "text": "后到的"}]}, f)
        future = int(os.stat(proc).st_ctime) + 700
        recovered = daemon.recover_stale_processing(
            self.state, self.data, now=future
        )
        self.assertTrue(recovered)
        self.assertFalse(os.path.exists(proc))
        with open(pend, encoding="utf-8") as f:
            ids = [m["message_id"] for m in json.load(f)["msgs"]]
        self.assertEqual(ids, ["old1", "new2"])
        st = daemon._load_alert_state(self.data)
        self.assertGreater(int(st.get("stuck_since") or 0), 0)

    def test_token_stale_expired_and_recovery_bookkeeping(self):
        # TOKEN_STALE is silent backoff (no alert state change).
        with mock.patch.object(
            daemon, "poll_once_detailed",
            return_value=("stale", [], None, "TOKEN_STALE"),
        ):
            outcome, _ = daemon.queue_only_step(self.state, self.data, now=3000)
        self.assertEqual(outcome, "stale")
        self.assertEqual(daemon._load_alert_state(self.data), {})

        # TOKEN_EXPIRED records exp_since and rescan_notified.
        with mock.patch.object(
            daemon, "poll_once_detailed",
            return_value=("expired", [], None, "TOKEN_EXPIRED"),
        ):
            outcome, _ = daemon.queue_only_step(self.state, self.data, now=3100)
        self.assertEqual(outcome, "expired")
        self.assertTrue(os.path.exists(os.path.join(self.data, "rescan_notified")))
        self.assertEqual(daemon._load_alert_state(self.data).get("exp_since"), 3100)

        # Next OK poll clears rescan_notified and records pending_recovered.
        with mock.patch.object(
            daemon, "poll_once_detailed",
            return_value=("ok", [], None, ""),
        ):
            outcome, _ = daemon.queue_only_step(self.state, self.data, now=3700)
        self.assertEqual(outcome, "empty")
        self.assertFalse(os.path.exists(os.path.join(self.data, "rescan_notified")))
        st = daemon._load_alert_state(self.data)
        self.assertEqual(st.get("exp_since"), 0)
        self.assertEqual(st.get("pending_recovered", {}).get("kind"), "token")
        self.assertEqual(st.get("pending_recovered", {}).get("minutes"), 10)

    def test_health_reports_receiver_heartbeat_fresh_and_stale(self):
        old_bridge = ilink.BRIDGE
        old_sess = ilink.SESSION_FILE
        old_contacts = ilink.CONTACTS_FILE
        old_seen = ilink.SEEN_FILE
        old_ledger = ilink.SEND_LEDGER_FILE
        try:
            ilink.BRIDGE = self.data
            ilink.SESSION_FILE = os.path.join(self.data, "session.json")
            ilink.CONTACTS_FILE = os.path.join(self.data, "contacts.json")
            ilink.SEEN_FILE = os.path.join(self.data, "seen_ids.json")
            ilink.SEND_LEDGER_FILE = os.path.join(self.data, "send_ledger.json")
            with open(ilink.SESSION_FILE, "w", encoding="utf-8") as f:
                json.dump({"bot_token": "tok", "login_at": int(time.time())}, f)
            hb = os.path.join(self.state, "ilink-receiver-heartbeat")
            with open(hb, "w", encoding="utf-8"):
                pass

            with mock.patch.dict(os.environ, {"ILINK_HOOK_STATE_DIR": self.state}):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = ilink.cmd_health(offline=True)
                self.assertEqual(code, 0)
                self.assertIn("receiver: heartbeat", buf.getvalue())

                # Backdate heartbeat past stale threshold -> warning (exit 1).
                old_ts = time.time() - 600
                os.utime(hb, (old_ts, old_ts))
                buf2 = io.StringIO()
                with contextlib.redirect_stdout(buf2):
                    code2 = ilink.cmd_health(offline=True)
                self.assertEqual(code2, 1)
                self.assertIn("queue receiver heartbeat is stale", buf2.getvalue())
        finally:
            ilink.BRIDGE = old_bridge
            ilink.SESSION_FILE = old_sess
            ilink.CONTACTS_FILE = old_contacts
            ilink.SEEN_FILE = old_seen
            ilink.SEND_LEDGER_FILE = old_ledger

    def test_llm_mode_appends_chatlog_and_touches_receiver_heartbeat(self):
        msgs = [{
            "from_user_id": "u1", "context_token": "c1",
            "text": "在吗\n你是谁", "message_id": "llm-m1",
        }]
        fake_ok = mock.Mock(returncode=0, stdout="SEND_OK", stderr="")
        with mock.patch.dict(os.environ, {
            "ILINK_DATA_DIR": self.data,
            "ILINK_HOOK_STATE_DIR": self.state,
        }), mock.patch.object(
            daemon, "llm_reply", return_value="我在呢，是小豆分身！"
        ), mock.patch.object(
            daemon.subprocess, "run", return_value=fake_ok
        ):
            daemon.handle_burst(msgs, llm=True)

        chatlog_path = os.path.join(self.data, "chatlog.md")
        self.assertTrue(os.path.exists(chatlog_path))
        with open(chatlog_path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("] 用户：在吗 你是谁", content)
        self.assertIn("] 我：我在呢，是小豆分身！", content)

        r_stats = subprocess.run(
            [sys.executable, os.path.join(ROOT, "ilink.py"), "stats"],
            capture_output=True, text=True,
            env=dict(os.environ, ILINK_DATA_DIR=self.data,
                     ILINK_HOOK_STATE_DIR=self.state),
            timeout=15,
        )
        self.assertEqual(r_stats.returncode, 0)
        self.assertIn("chatlog today: 1 user / 1 bot lines", r_stats.stdout)

        # main() in --llm mode touches ilink-receiver-heartbeat and cleans pid on exit.
        orig_argv = sys.argv
        sys.argv = ["daemon.py", "--llm"]
        self.addCleanup(setattr, sys, "argv", orig_argv)
        with mock.patch.dict(os.environ, {
            "ILINK_DATA_DIR": self.data,
            "ILINK_HOOK_STATE_DIR": self.state,
        }), mock.patch.object(daemon, "LLM_API_KEY", "test-key"), \
                mock.patch.object(daemon, "acquire_driver_lock_or_exit", return_value=None), \
                mock.patch.object(daemon, "poll_once", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                daemon.main()
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "ilink-receiver-heartbeat")))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "ilink-heartbeat")))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "ilink-receiver.pid")))


class XiaodouQueueCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-xiaodou-queue-")
        self.data = os.path.join(self.tmp, "data")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.data)
        os.makedirs(self.state)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = dict(os.environ)
        self.env.update({
            "ILINK_DATA_DIR": self.data,
            "ILINK_HOOK_STATE_DIR": self.state,
        })

    def _run_q(self, *args, stdin_text=None, timeout=15):
        return subprocess.run(
            [sys.executable, os.path.join(XIAODOU_DIR, "xiaodou_queue.py"), *args],
            input=stdin_text, text=True, capture_output=True,
            env=self.env, timeout=timeout,
        )

    def test_check_auto_claim_with_cold_context_fresh_and_stale(self):
        with open(os.path.join(self.data, "chatlog.md"), "w", encoding="utf-8") as f:
            f.write("[2026-12-17 10:00:00] 用户：早安\n[2026-12-17 10:00:05] 我：早！\n")
        fresh_ts = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
        with open(os.path.join(self.state, "shared-context.md"), "w",
                  encoding="utf-8") as f:
            f.write(f"version: 2\nupdated_at: {fresh_ts}\n\n今天下午三点开会。\n")
        with open(os.path.join(self.state, "ilink-pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"msgs": [{
                "message_id": "msg-1", "from_user_id": "owner1",
                "context_token": "ctx-1", "text": "帮我看看下午安排",
            }]}, f, ensure_ascii=False)

        r = self._run_q("check", "--auto-claim")
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual(res["action"], "work")
        self.assertTrue(res["claimed"])
        self.assertEqual(res["batch"]["first_message_id"], "msg-1")
        self.assertEqual(res["batch"]["latest_context_token"], "ctx-1")
        self.assertEqual(len(res["context"]["recent_chatlog"]), 2)
        self.assertEqual(res["context"]["shared_context_status"], "fresh")
        self.assertIn("今天下午三点开会", res["context"]["shared_context"])
        # Pending moved to processing.
        self.assertFalse(os.path.exists(os.path.join(self.state, "ilink-pending.json")))
        self.assertTrue(os.path.exists(os.path.join(self.state, "ilink-processing.json")))

        # A concurrent check while processing is in flight returns no_work.
        r2 = self._run_q("check", "--auto-claim")
        self.assertEqual(json.loads(r2.stdout),
                         {"action": "no_work", "reason": "processing_in_flight"})

        # Stale shared-context (> 6h) is skipped silently.
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=10)).isoformat()
        with open(os.path.join(self.state, "shared-context.md"), "w",
                  encoding="utf-8") as f:
            f.write(f"version: 1\nupdated_at: {old_ts}\n\n过期信息\n")
        ctx = xq.load_cold_context(self.state, self.data)
        self.assertEqual(ctx["shared_context_status"], "stale")
        self.assertIsNone(ctx["shared_context"])

    def test_check_respects_active_warm_worker(self):
        now = int(time.time())
        with open(os.path.join(self.state, "ilink-warm.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"since": now - 10, "activity": now - 5,
                       "heartbeat": now, "until": now + 600}, f)
        with open(os.path.join(self.state, "ilink-pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": "m2", "text": "在吗"}]}, f)
        r = self._run_q("check", "--auto-claim")
        self.assertEqual(json.loads(r.stdout),
                         {"action": "no_work", "reason": "warm_worker_active"})
        # Batch must remain untouched for the warm worker to claim.
        self.assertTrue(os.path.exists(os.path.join(self.state, "ilink-pending.json")))

    @unittest.skipUnless(fcntl is not None, "needs POSIX flock")
    def test_check_micro_wait_wakes_fast_and_blocks_overlapping_cron(self):
        p1 = subprocess.Popen(
            [sys.executable, os.path.join(XIAODOU_DIR, "xiaodou_queue.py"),
             "check", "--wait", "6", "--auto-claim"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=self.env,
        )
        time.sleep(0.35)
        # Second overlapping Cron must immediately exit cron_waiter_active.
        r2 = self._run_q("check", "--wait", "6", "--auto-claim")
        self.assertEqual(json.loads(r2.stdout),
                         {"action": "no_work", "reason": "cron_waiter_active"})
        # Now drop a message -> first waiter wakes up quickly and claims it.
        with open(os.path.join(self.state, "ilink-pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"msgs": [{
                "message_id": "fast-1", "from_user_id": "u1",
                "context_token": "ctx-fast", "text": "秒回测试",
            }]}, f, ensure_ascii=False)
        out1, err1 = p1.communicate(timeout=8)
        self.assertEqual(p1.returncode, 0, err1)
        res1 = json.loads(out1)
        self.assertEqual(res1["action"], "work")
        self.assertTrue(res1["claimed"])
        self.assertEqual(res1["batch"]["first_message_id"], "fast-1")
        self.assertLess(res1.get("waited_secs", 99), 4.0)

    def test_recheck_merges_burst_and_updates_latest_ctx(self):
        with open(os.path.join(self.state, "ilink-processing.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"msgs": [{
                "message_id": "m1", "from_user_id": "u1",
                "context_token": "ctx1", "text": "刚吃完饭",
            }]}, f, ensure_ascii=False)
        with open(os.path.join(self.state, "ilink-pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"msgs": [
                {"message_id": "m1", "from_user_id": "u1",
                 "context_token": "ctx1", "text": "刚吃完饭"},
                {"message_id": "m2", "from_user_id": "u1",
                 "context_token": "ctx2", "text": "顺便帮我定个闹钟"},
            ]}, f, ensure_ascii=False)
        r = self._run_q("recheck")
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertTrue(res["has_new"])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["latest_context_token"], "ctx2")
        self.assertFalse(os.path.exists(os.path.join(self.state, "ilink-pending.json")))

    def test_complete_writes_chatlog_for_stats_and_trims_memory_events(self):
        with open(os.path.join(self.state, "ilink-processing.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": "m1"}]}, f)
        # Pre-seed 199 events to verify 200-line cap trimming.
        ev_path = os.path.join(self.state, "memory-events.jsonl")
        with open(ev_path, "w", encoding="utf-8") as f:
            for i in range(199):
                f.write(json.dumps({"content": f"old-{i}"}) + "\n")

        payload = json.dumps({
            "user_text": "明天早上8点提醒我",
            "bot_text": "好，记下了，明早8点叫你。",
            "events": [
                {"type": "pending", "content": "明早8点提醒", "ref": "m1"},
                {"type": "fact", "content": "第二条事件", "ref": "m1"},
            ],
        }, ensure_ascii=False)
        r = self._run_q("complete", "--stdin-json", stdin_text=payload)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertTrue(res["processing_removed"])
        self.assertEqual(res["chatlog_lines_written"], 2)
        self.assertEqual(res["events_written"], 2)
        self.assertFalse(os.path.exists(os.path.join(self.state, "ilink-processing.json")))

        with open(ev_path, encoding="utf-8") as f:
            ev_lines = f.readlines()
        self.assertEqual(len(ev_lines), 200)
        self.assertIn("第二条事件", ev_lines[-1])

        # Verify ilink.py stats parses the written chatlog lines properly.
        r_stats = subprocess.run(
            [sys.executable, os.path.join(ROOT, "ilink.py"), "stats"],
            capture_output=True, text=True, env=self.env, timeout=15,
        )
        self.assertEqual(r_stats.returncode, 0)
        self.assertIn("chatlog today: 1 user / 1 bot lines", r_stats.stdout)

    def test_send_wrapper_rejects_empty_or_flag_body(self):
        for bad in ("", "   ", "--key", "--stop-typing"):
            with self.subTest(bad=bad):
                r = self._run_q(
                    "send", "--to", "u1", "--ctx", "c1", "--key", "k1",
                    stdin_text=bad,
                )
                self.assertEqual(r.returncode, 2)
                self.assertIn("SEND_REJECTED", r.stderr)

    def test_monitor_check_silent_and_wake_reasons(self):
        # 1. Healthy: receiver running (mocked) + health exit 0 -> silent.
        with mock.patch.object(
            xq, "get_receiver_status",
            return_value={"running": True, "lock_held": True, "stale": False},
        ):
            decision, reasons, _ = xq.evaluate_monitor_check(
                self.state, self.data, offline=True, now=5000,
                health_runner=lambda: (0, "verdict: OK"),
            )
        self.assertEqual(decision, "silent")
        self.assertEqual(reasons, [])

        # 2. Receiver down + token expired + pending backlog -> wake with all reasons.
        pend = os.path.join(self.state, "ilink-pending.json")
        with open(pend, "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": "m1"}]}, f)
        os.utime(pend, (3000, 3000))
        with mock.patch.object(
            xq, "get_receiver_status",
            return_value={"running": False, "lock_held": False, "stale": False},
        ):
            decision, reasons, _ = xq.evaluate_monitor_check(
                self.state, self.data, offline=True, now=5000,
                health_runner=lambda: (2, "verdict: BAD"),
            )
        self.assertEqual(decision, "wake")
        self.assertIn("receiver_down", reasons)
        self.assertIn("pending_backlog", reasons)
        self.assertIn("token_expired", reasons)

    def test_monitor_check_ignores_stale_token_expired_when_health_probe_valid(self):
        with open(os.path.join(self.data, "alert-state.json"), "w", encoding="utf-8") as f:
            json.dump({"exp_since": 1000, "exp_last": 1000}, f)
        with mock.patch.object(
            xq, "get_receiver_status",
            return_value={"running": True, "lock_held": True, "stale": False},
        ):
            decision, reasons, details = xq.evaluate_monitor_check(
                self.state, self.data, offline=True, now=5000,
                health_runner=lambda: (0, "probe: token valid (getconfig OK)\nverdict: OK"),
            )
        self.assertEqual(decision, "silent")
        self.assertEqual(reasons, [])
        self.assertNotIn("token_expired_mins", details)

    def test_monitor_wakes_immediately_on_fresh_pending_unless_warm_or_processing(self):
        pend = os.path.join(self.state, "ilink-pending.json")
        with open(pend, "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": "fresh-1", "text": "在吗"}]}, f)
        now = int(time.time()) + 5
        os.utime(pend, (now - 5, now - 5))

        with mock.patch.object(
            xq, "get_receiver_status",
            return_value={"running": True, "lock_held": True, "stale": False},
        ):
            # 1. Idle: fresh pending (5s old) wakes immediately with pending_messages.
            decision, reasons, _ = xq.evaluate_monitor_check(
                self.state, self.data, offline=True, now=now,
                health_runner=lambda: (0, "verdict: OK"),
            )
            self.assertEqual(decision, "wake")
            self.assertEqual(reasons, ["pending_messages"])

            # 2. Active warm worker: stays silent so Monitor does not double-wake.
            warm = os.path.join(self.state, "ilink-warm.json")
            with open(warm, "w", encoding="utf-8") as f:
                json.dump({"since": now - 10, "activity": now - 5,
                           "heartbeat": now - 2, "until": now + 600}, f)
            decision_warm, reasons_warm, _ = xq.evaluate_monitor_check(
                self.state, self.data, offline=True, now=now,
                health_runner=lambda: (0, "verdict: OK"),
            )
            self.assertEqual(decision_warm, "silent")
            self.assertEqual(reasons_warm, [])
            os.remove(warm)

            # 3. Active baton relay holding lock: stays silent.
            with mock.patch.object(xq, "_is_flock_held_by_other", return_value=True):
                decision_relay, reasons_relay, details_relay = xq.evaluate_monitor_check(
                    self.state, self.data, offline=True, now=now,
                    health_runner=lambda: (0, "verdict: OK"),
                )
            self.assertEqual(decision_relay, "silent")
            self.assertEqual(reasons_relay, [])
            self.assertTrue(details_relay["cron_relay_active"])

            # 4. Fresh processing in flight: stays silent.
            proc = os.path.join(self.state, "ilink-processing.json")
            with open(proc, "w", encoding="utf-8") as f:
                json.dump({"msgs": [{"message_id": "in-flight"}]}, f)
            decision_proc, reasons_proc, _ = xq.evaluate_monitor_check(
                self.state, self.data, offline=True, now=now,
                health_runner=lambda: (0, "verdict: OK"),
            )
            self.assertEqual(decision_proc, "silent")
            self.assertEqual(reasons_proc, [])


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash"),
    "POSIX bash tests (run in Linux/WSL/Xiaodou container)",
)
class XiaodouShellScriptsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-xiaodou-sh-")
        self.data = os.path.join(self.tmp, "data")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.data)
        os.makedirs(self.state)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = dict(os.environ)
        self.env.update({
            "ILINK_DATA_DIR": self.data,
            "ILINK_HOOK_STATE_DIR": self.state,
            "ILINK_WARM_POLL": "1",
            "ILINK_WARM_TOTAL": "1500",
        })

    def test_warm_wait_call_cap_protects_bash_timeout(self):
        # Even if ILINK_WARM_IDLE is 600s, ILINK_WARM_CALL_CAP (2s) ends the call
        # safely with CONTINUE_WAIT and keeps the warm marker alive.
        env = dict(self.env, ILINK_WARM_IDLE="600", ILINK_WARM_CALL_CAP="2")
        t0 = time.monotonic()
        r = subprocess.run(
            ["bash", os.path.join(XIAODOU_DIR, "xiaodou-warm-wait.sh")],
            env=env, capture_output=True, text=True, timeout=10,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "CONTINUE_WAIT")
        self.assertLess(elapsed, 6.0)
        warm_path = os.path.join(self.state, "ilink-warm.json")
        self.assertTrue(os.path.exists(warm_path))
        with open(warm_path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertGreaterEqual(data["heartbeat"], data["since"])

    def test_warm_wait_segmented_continue_until_idle_timeout(self):
        # Segmented 4s idle window across 2s CALL_CAP segments:
        #   Segment 1 -> CONTINUE_WAIT (keeps marker)
        #   Segment 2 (--continue) -> IDLE_TIMEOUT (removes marker)
        env = dict(self.env, ILINK_WARM_IDLE="4", ILINK_WARM_CALL_CAP="2")
        warm_path = os.path.join(self.state, "ilink-warm.json")

        r1 = subprocess.run(
            ["bash", os.path.join(XIAODOU_DIR, "xiaodou-warm-wait.sh")],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(r1.stdout.strip(), "CONTINUE_WAIT")
        self.assertTrue(os.path.exists(warm_path))
        with open(warm_path, encoding="utf-8") as f:
            m1 = json.load(f)

        r2 = subprocess.run(
            ["bash", os.path.join(XIAODOU_DIR, "xiaodou-warm-wait.sh"), "--continue"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(r2.stdout.strip(), "IDLE_TIMEOUT")
        self.assertFalse(os.path.exists(warm_path))

        # Calling without --continue after a reply preserves `since` and resets `activity`.
        now = int(time.time())
        old_since = now - 100
        with open(warm_path, "w", encoding="utf-8") as f:
            json.dump({"since": old_since, "activity": old_since,
                       "heartbeat": now - 5, "until": old_since + 1500}, f)
        env_short = dict(self.env, ILINK_WARM_IDLE="3", ILINK_WARM_CALL_CAP="1")
        r3 = subprocess.run(
            ["bash", os.path.join(XIAODOU_DIR, "xiaodou-warm-wait.sh")],
            env=env_short, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(r3.stdout.strip(), "CONTINUE_WAIT")
        with open(warm_path, encoding="utf-8") as f:
            m3 = json.load(f)
        self.assertEqual(m3["since"], old_since)
        self.assertGreaterEqual(m3["activity"], now)
        self.assertEqual(m1["since"], m1["activity"])

    def test_check_sh_wait_flag_parsing(self):
        check_sh = os.path.join(XIAODOU_DIR, "xiaodou-check.sh")
        r_ok = subprocess.run(
            ["bash", check_sh, "--no-ensure", "--wait", "0"],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(json.loads(r_ok.stdout.strip()),
                         {"action": "no_work", "reason": "idle"})

        r_bad = subprocess.run(
            ["bash", check_sh, "--no-ensure", "--wait", "abc"],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r_bad.returncode, 2)

    def test_check_relay_continue_check_and_relay_cap(self):
        check_sh = os.path.join(XIAODOU_DIR, "xiaodou-check.sh")
        r1 = subprocess.run(
            ["bash", check_sh, "--no-ensure", "--wait", "1", "--total-secs", "3"],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        res1 = json.loads(r1.stdout.strip())
        self.assertEqual(res1["action"], "continue_check")
        self.assertGreaterEqual(res1["remaining_secs"], 1)
        relay_path = os.path.join(self.state, "ilink-cron-relay.json")
        self.assertTrue(os.path.exists(relay_path))

        r2 = subprocess.run(
            ["bash", check_sh, "--no-ensure", "--wait", "5", "--continue"],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        res2 = json.loads(r2.stdout.strip())
        self.assertEqual(res2, {
            "action": "no_work",
            "reason": "relay_cap",
            "waited_secs": res2.get("waited_secs"),
        })
        self.assertFalse(os.path.exists(relay_path))

    def test_check_relay_baton_handoff_zero_gap(self):
        check_sh = os.path.join(XIAODOU_DIR, "xiaodou-check.sh")
        relay_path = os.path.join(self.state, "ilink-cron-relay.json")

        p1 = subprocess.Popen(
            ["bash", check_sh, "--no-ensure", "--wait", "8", "--total-secs", "30"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        # Wait until shift 1 has acquired the relay lock and written metadata.
        for _ in range(40):
            if os.path.exists(relay_path):
                break
            time.sleep(0.05)
        self.assertTrue(os.path.exists(relay_path))
        with open(relay_path, encoding="utf-8") as f:
            owner1 = json.load(f)["owner"]

        p2 = subprocess.Popen(
            ["bash", check_sh, "--no-ensure", "--wait", "8", "--total-secs", "30"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        out1, err1 = p1.communicate(timeout=8)
        self.assertEqual(p1.returncode, 0, err1)
        res1 = json.loads(out1.strip())
        self.assertEqual(res1["action"], "no_work")
        self.assertEqual(res1["reason"], "handed_off")

        # Wait for shift 2 to write its own owner before dropping a message.
        owner2 = owner1
        for _ in range(40):
            if os.path.exists(relay_path):
                try:
                    with open(relay_path, encoding="utf-8") as f:
                        owner2 = json.load(f).get("owner", owner1)
                except Exception:
                    pass
                if owner2 != owner1:
                    break
            time.sleep(0.05)
        self.assertNotEqual(owner2, owner1)

        with open(os.path.join(self.state, "ilink-pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"msgs": [{
                "message_id": "baton-1", "from_user_id": "u1",
                "context_token": "ctx-b1", "text": "接棒秒回测试",
            }]}, f, ensure_ascii=False)

        out2, err2 = p2.communicate(timeout=8)
        self.assertEqual(p2.returncode, 0, err2)
        res2 = json.loads(out2.strip())
        self.assertEqual(res2["action"], "work")
        self.assertTrue(res2["claimed"])
        self.assertEqual(res2["batch"]["first_message_id"], "baton-1")

    def test_check_relay_continue_yields_when_successor_took_over(self):
        check_sh = os.path.join(XIAODOU_DIR, "xiaodou-check.sh")
        relay_path = os.path.join(self.state, "ilink-cron-relay.json")

        p_succ = subprocess.Popen(
            ["bash", check_sh, "--no-ensure", "--wait", "6", "--total-secs", "20"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            for _ in range(40):
                if os.path.exists(relay_path):
                    break
                time.sleep(0.05)
            self.assertTrue(os.path.exists(relay_path))

            r_cont = subprocess.run(
                ["bash", check_sh, "--no-ensure", "--wait", "4", "--continue"],
                env=self.env, capture_output=True, text=True, timeout=6,
            )
            self.assertEqual(r_cont.returncode, 0, r_cont.stderr)
            self.assertEqual(
                json.loads(r_cont.stdout.strip()),
                {"action": "no_work", "reason": "handed_off"},
            )

            # Also verify Monitor stays silent on fresh pending while relay holds lock.
            pend = os.path.join(self.state, "ilink-pending.json")
            with open(pend, "w", encoding="utf-8") as f:
                json.dump({"msgs": [{"message_id": "m-relay"}]}, f)
            p_succ.communicate(timeout=8)
        finally:
            if p_succ.poll() is None:
                p_succ.kill()
                p_succ.wait()

    def test_warm_wait_detects_new_messages_within_seconds(self):
        env = dict(self.env, ILINK_WARM_IDLE="10", ILINK_WARM_CALL_CAP="10")
        proc = subprocess.Popen(
            ["bash", os.path.join(XIAODOU_DIR, "xiaodou-warm-wait.sh")],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.4)
        with open(os.path.join(self.state, "ilink-pending.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": "w1"}]}, f)
        out, err = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), "NEW_MESSAGES")
        self.assertTrue(os.path.exists(os.path.join(self.state, "ilink-warm.json")))

    def test_warm_wait_total_cap_exits_immediately(self):
        now = int(time.time())
        with open(os.path.join(self.state, "ilink-warm.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"since": now - 3600, "activity": now - 3600,
                       "heartbeat": now - 3600, "until": now - 100}, f)
        env = dict(self.env, ILINK_WARM_IDLE="10", ILINK_WARM_CALL_CAP="10")
        r = subprocess.run(
            ["bash", os.path.join(XIAODOU_DIR, "xiaodou-warm-wait.sh"), "--continue"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r.stdout.strip(), "TOTAL_CAP")
        self.assertFalse(os.path.exists(os.path.join(self.state, "ilink-warm.json")))

    def test_warm_wait_zero_total_disables_total_cap(self):
        now = int(time.time())
        with open(os.path.join(self.state, "ilink-warm.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"since": now - 86400, "activity": now,
                       "heartbeat": now, "until": now + 2}, f)
        env = dict(self.env, ILINK_WARM_IDLE="1", ILINK_WARM_CALL_CAP="10",
                   ILINK_WARM_TOTAL="0")
        r = subprocess.run(
            ["bash", os.path.join(XIAODOU_DIR, "xiaodou-warm-wait.sh"), "--continue"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r.stdout.strip(), "IDLE_TIMEOUT")
        self.assertFalse(os.path.exists(os.path.join(self.state, "ilink-warm.json")))

    def test_env_sh_warm_standby_defaults(self):
        env_sh = os.path.join(XIAODOU_DIR, "env.sh")
        r = subprocess.run(
            [
                "bash", "-c",
                'unset ILINK_WARM_IDLE ILINK_WARM_CALL_CAP ILINK_WARM_TOTAL '
                'ILINK_CRON_WAIT_SECS ILINK_CRON_RELAY_TOTAL '
                'ILINK_DYNAMIC_CONTEXT ILINK_SEMANTIC_SEARCH ILINK_LATENCY_ENABLED; '
                f'ILINK_DATA_DIR={self.data!r} ILINK_HOOK_STATE_DIR={self.state!r} '
                f'source {env_sh!r}; '
                'printf "%s %s %s %s %s %s %s %s\\n" "$ILINK_WARM_IDLE" '
                '"$ILINK_WARM_CALL_CAP" "$ILINK_WARM_TOTAL" '
                '"$ILINK_CRON_WAIT_SECS" "$ILINK_CRON_RELAY_TOTAL" '
                '"$ILINK_DYNAMIC_CONTEXT" "$ILINK_SEMANTIC_SEARCH" '
                '"$ILINK_LATENCY_ENABLED"',
            ],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "3000 200 0 240 1500 1 1 1")

    def test_receiver_sh_ensure_monitor_and_stop_end_to_end(self):
        # Provide a fast fake ilink.py so daemon.py --queue-only loops cleanly offline.
        fake_ilink = os.path.join(self.tmp, "fake_ilink.py")
        with open(fake_ilink, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import json, sys, time\n"
                "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
                "if cmd == 'poll':\n"
                "    time.sleep(0.2)\n"
                "    print(json.dumps({'msgs': [], 'commit': None}))\n"
                "elif cmd == 'health':\n"
                "    print('verdict: OK')\n"
                "    sys.exit(0)\n"
                "elif cmd == 'commit':\n"
                "    print('COMMIT_OK')\n"
            )
        os.chmod(fake_ilink, 0o755)
        with open(os.path.join(self.data, "session.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"bot_token": "tok", "login_at": int(time.time())}, f)

        env = dict(self.env, ILINK_CLIENT=fake_ilink)
        recv_sh = os.path.join(XIAODOU_DIR, "xiaodou-receiver.sh")
        mon_sh = os.path.join(XIAODOU_DIR, "xiaodou-monitor.sh")

        try:
            r1 = subprocess.run(["bash", recv_sh, "ensure"], env=env,
                                capture_output=True, text=True, timeout=15)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertTrue(r1.stdout.strip().startswith("RECEIVER_STARTED:"),
                            r1.stdout)

            # Second ensure is idempotent.
            r2 = subprocess.run(["bash", recv_sh, "ensure"], env=env,
                                capture_output=True, text=True, timeout=15)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(r2.stdout.strip(), "RECEIVER_RUNNING")

            # Monitor check sees live receiver + OK health -> single-line JSON decision="silent".
            rm = subprocess.run(["bash", mon_sh, "--offline"], env=env,
                                capture_output=True, text=True, timeout=15)
            self.assertEqual(rm.returncode, 0, rm.stderr)
            self.assertTrue(rm.stdout.endswith("\n"), rm.stdout)
            self.assertEqual(len(rm.stdout.splitlines()), 1, rm.stdout)
            self.assertLessEqual(len(rm.stdout.encode("utf-8")), 16384)
            mon_ok = json.loads(rm.stdout)
            self.assertEqual(mon_ok["decision"], "silent")
            self.assertEqual(mon_ok["reason"], "ok")
            self.assertIsInstance(mon_ok["payload"], dict)
        finally:
            rs = subprocess.run(["bash", recv_sh, "stop"], env=env,
                                capture_output=True, text=True, timeout=15)
            self.assertEqual(rs.returncode, 0, rs.stderr)

        # After stop, monitor check sees receiver_down -> single-line JSON decision="wake".
        rm2 = subprocess.run(["bash", mon_sh, "--offline"], env=env,
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(rm2.returncode, 0, rm2.stderr)
        self.assertTrue(rm2.stdout.endswith("\n"), rm2.stdout)
        self.assertEqual(len(rm2.stdout.splitlines()), 1, rm2.stdout)
        self.assertLessEqual(len(rm2.stdout.encode("utf-8")), 16384)
        mon_wake = json.loads(rm2.stdout)
        self.assertEqual(mon_wake["decision"], "wake")
        self.assertIn("receiver_down", mon_wake["reason"])
        self.assertIsInstance(mon_wake["payload"], dict)

    def test_check_sh_full_pipeline_receiver_to_auto_claim(self):
        # Fake ilink.py delivers one owner message on its first poll, then empty.
        flag = os.path.join(self.tmp, "polled_once")
        fake_ilink = os.path.join(self.tmp, "fake_ilink_msg.py")
        with open(fake_ilink, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import json, os, sys, time\n"
                f"FLAG = {flag!r}\n"
                "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
                "if cmd == 'poll':\n"
                "    if not os.path.exists(FLAG):\n"
                "        open(FLAG, 'w').close()\n"
                "        print(json.dumps({'msgs': [{'message_id': 'e2e-1', 'from_user_id': 'owner1', 'context_token': 'ctx-e2e', 'text': '小豆在吗'}], 'commit': {'cursor': 'E1', 'ids': ['e2e-1']}}))\n"
                "    else:\n"
                "        time.sleep(0.3)\n"
                "        print(json.dumps({'msgs': [], 'commit': None}))\n"
                "elif cmd == 'commit':\n"
                "    print('COMMIT_OK')\n"
                "elif cmd == 'typing':\n"
                "    print('TYPING_OK')\n"
            )
        os.chmod(fake_ilink, 0o755)
        with open(os.path.join(self.data, "owner.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"owner_id": "owner1", "owner_ids": ["owner1"]}, f)

        env = dict(self.env, ILINK_CLIENT=fake_ilink, ILINK_CRON_WAIT_SECS="5")
        check_sh = os.path.join(XIAODOU_DIR, "xiaodou-check.sh")
        recv_sh = os.path.join(XIAODOU_DIR, "xiaodou-receiver.sh")

        try:
            r = subprocess.run(["bash", check_sh], env=env,
                               capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            # stdout must be pure JSON (receiver ensure status goes to stderr).
            res = json.loads(r.stdout.strip())
            self.assertEqual(res["action"], "work")
            self.assertTrue(res["claimed"])
            self.assertEqual(res["batch"]["first_message_id"], "e2e-1")
            self.assertEqual(res["batch"]["msgs"][0]["text"], "小豆在吗")
        finally:
            subprocess.run(["bash", recv_sh, "stop"], env=env,
                           capture_output=True, text=True, timeout=15)

    def test_onboard_sh_nonblocking_login_then_bind_to_done(self):
        # Fake ilink.py: qrcode -> data-URI PNG; login -> writes session.json
        # after 0.3s; bind -> writes owner.json after 0.3s; health -> OK.
        png_b64 = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
            "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        )
        fake_ilink = os.path.join(self.tmp, "fake_ilink_onboard.py")
        with open(fake_ilink, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import base64, json, os, sys, time\n"
                "ddir = os.environ['ILINK_DATA_DIR']\n"
                "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
                "if cmd == 'qrcode':\n"
                "    p = os.path.join(ddir, 'qrcode.png')\n"
                f"    open(p, 'wb').write(base64.b64decode({png_b64!r}))\n"
                "    print(f'QR_IMAGE:{p}')\n"
                "    print('QR_CODE:qr-test-123')\n"
                "elif cmd == 'login':\n"
                "    time.sleep(0.3)\n"
                "    with open(os.path.join(ddir, 'session.json'), 'w') as out:\n"
                "        json.dump({'bot_token': 'tok-ok', 'login_at': int(time.time())}, out)\n"
                "    print('LOGIN_OK')\n"
                "elif cmd == 'bind':\n"
                "    time.sleep(0.3)\n"
                "    with open(os.path.join(ddir, 'owner.json'), 'w') as out:\n"
                "        json.dump({'owner_id': 'owner-99', 'owner_ids': ['owner-99']}, out)\n"
                "    print('BIND_OK:owner-99')\n"
                "elif cmd == 'health':\n"
                "    print('probe: token valid (getconfig OK)')\n"
                "    print('verdict: OK')\n"
                "    sys.exit(0)\n"
                "elif cmd == 'poll':\n"
                "    time.sleep(0.2)\n"
                "    print(json.dumps({'msgs': [], 'commit': None}))\n"
            )
        os.chmod(fake_ilink, 0o755)
        with open(os.path.join(self.data, "alert-state.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"exp_since": 12345, "exp_last": 12345}, f)
        with open(os.path.join(self.data, "rescan-needed"), "w",
                  encoding="utf-8") as f:
            f.write("1")
        env = dict(self.env, ILINK_CLIENT=fake_ilink)
        onboard_sh = os.path.join(XIAODOU_DIR, "xiaodou-onboard.sh")
        recv_sh = os.path.join(XIAODOU_DIR, "xiaodou-receiver.sh")

        try:
            # 1. Start returns quickly without blocking on login/bind.
            t0 = time.monotonic()
            r = subprocess.run(["bash", onboard_sh, "start"], env=env,
                               capture_output=True, text=True, timeout=15)
            elapsed = time.monotonic() - t0
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertLess(elapsed, 5.0)
            self.assertIn("ONBOARD_STATE=WAITING_SCAN", r.stdout)
            self.assertIn("QR_IMAGE:", r.stdout)
            self.assertIn("QR_CODE:qr-test-123", r.stdout)

            # 2. Poll status until detached runner completes login -> bind -> DONE.
            final = {}
            for _ in range(30):
                rs = subprocess.run(["bash", onboard_sh, "status"], env=env,
                                    capture_output=True, text=True, timeout=10)
                self.assertEqual(rs.returncode, 0, rs.stderr)
                final = json.loads(rs.stdout)
                if final.get("state") == "DONE":
                    break
                time.sleep(0.2)
            self.assertEqual(final.get("state"), "DONE", final)
            self.assertEqual(final.get("owner_id"), "owner-99")
            self.assertTrue(final.get("has_session"))
            # Stale token expiry markers must be cleared and receiver auto-started.
            self.assertFalse(os.path.exists(os.path.join(self.data, "rescan-needed")))
            with open(os.path.join(self.data, "alert-state.json"), encoding="utf-8") as f:
                self.assertEqual(json.load(f).get("exp_since"), 0)
            rr = subprocess.run(["bash", recv_sh, "status"], env=env,
                                capture_output=True, text=True, timeout=10)
            self.assertEqual(rr.returncode, 0, rr.stdout + rr.stderr)

            # 3. Calling start again with valid session+owner returns DONE and keeps receiver up.
            r2 = subprocess.run(["bash", onboard_sh, "start"], env=env,
                                capture_output=True, text=True, timeout=15)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("ONBOARD_STATE=DONE", r2.stdout)
            rr2 = subprocess.run(["bash", recv_sh, "status"], env=env,
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(rr2.returncode, 0, rr2.stdout + rr2.stderr)
        finally:
            subprocess.run(["bash", onboard_sh, "stop"], env=env,
                           capture_output=True, text=True, timeout=10)
            subprocess.run(["bash", recv_sh, "stop"], env=env,
                           capture_output=True, text=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
