import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
XD = ROOT / "examples/xiaodou"
sys.path.insert(0, str(XD))
sys.path.insert(0, str(ROOT))
import daemon
import xiaodou_queue as q
import xiaodou_warm as warm
import xiaodou_memory as mem
import xiaodou_latency as latency


class RelayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.s, self.d = str(self.root / "state"), str(self.root / "data")
        os.mkdir(self.d)
        os.mkdir(self.s)
        self.marker = Path(self.s, q.WARM_NAME)
        Path(self.d, "owner.json").write_text('{"owner_id":"A","owner_ids":["A","B"]}')
        env = patch.dict(os.environ, ILINK_DATA_DIR=self.d, ILINK_HOOK_STATE_DIR=self.s,
                         ILINK_WARM_TOTAL="6000", ILINK_WARM_IDLE="3000",
                         ILINK_WARM_ADAPTIVE="0", ILINK_WARM_RELAY_AFTER="1800")
        env.start()
        self.addCleanup(env.stop)

    def add(self, uid, mid="1"):
        daemon.enqueue_pending_msgs(self.s, self.d, [
            dict(from_user_id=uid, message_id=mid, text=uid, context_token=uid + mid)])

    def test_warm_wait_ignores_stale_session_and_claims_immediately(self):
        now = int(time.time())
        warm.renew(self.s, "A", now=now - 2940)
        warm.renew(self.s, "A", now=now)
        self.assertEqual(warm.read(self.marker)["until"], now + 3000)
        self.add("A")
        # Legacy --session flags must never cause TOTAL_CAP or block claim.
        self.assertEqual(warm.wait(self.s, True, "stale-session-id"), "NEW_MESSAGES")
        batch = q.claim_pending(self.s, self.d, session="stale-session-id")
        self.assertTrue(batch["claimed"])
        self.assertEqual(batch["from_user_id"], "A")
        # relay=True is disabled and never hijacks a cold check.
        self.assertIsNone(warm.renew(self.s, "A", relay=True, now=now + 2000))

    @unittest.skipUnless(sys.platform == "linux", "inotify requires Linux")
    def test_rename_before_wait_wakes_without_polling(self):
        with patch.dict(os.environ, ILINK_QUEUE_NOTIFY="1"), q.queue_wakeup(self.s) as wait:
            if wait is time.sleep:
                self.skipTest("inotify unavailable")
            self.add("A")
            start = time.monotonic()
            wait(2)
            self.assertLess(time.monotonic() - start, 1)
            self.assertTrue(q.claim_pending(self.s, self.d)["claimed"])

    def test_notify_unavailable_falls_back_to_bounded_sleep(self):
        with patch.dict(os.environ, ILINK_QUEUE_NOTIFY="1"), patch("ctypes.CDLL", side_effect=OSError):
            with q.queue_wakeup(self.s) as wait:
                self.assertIs(wait, time.sleep)
        with patch.dict(os.environ, ILINK_QUEUE_NOTIFY="0"), q.queue_wakeup(self.s) as wait:
            self.assertIs(wait, time.sleep)

    def test_unrelated_events_do_not_wake_queue(self):
        with q.queue_wakeup(self.s) as wait:
            (self.root / "state" / "other").write_text("noise")
            start = time.monotonic()
            wait(.08)
            self.assertGreaterEqual(time.monotonic() - start, .07)

    def test_relay_stays_across_warm_expiry(self):
        warm.renew(self.s)
        self.add("A")
        cmd = [sys.executable, str(XD / "xiaodou_queue.py"), "check", "--auto-claim",
               "--wait", "1", "--total-secs", "10"]
        first = json.loads(subprocess.check_output(cmd))
        self.assertEqual(first["action"], "continue_check")
        self.assertFalse(Path(self.s, q.PROCESSING_NAME).exists())
        self.marker.unlink()
        second = json.loads(subprocess.check_output(cmd + ["--continue"]))
        self.assertEqual(second["action"], "work")
        self.assertEqual(second["batch"]["from_user_id"], "A")

    def test_warm_auto_claim_only_same_sender(self):
        self.add("B")
        cmd = [sys.executable, str(XD / "xiaodou_warm.py"), "--auto-claim"]
        self.assertEqual(json.loads(subprocess.check_output(cmd + ["A"]))["action"], "no_work")
        self.assertFalse(self.marker.exists())
        result = json.loads(subprocess.check_output(cmd + ["B"]))
        self.assertEqual(result["action"], "work")
        self.assertEqual(result["batch"]["first_message_id"], "1")

    def test_reply_revises_then_sends_once_with_latest_token(self):
        self.add("A")
        q.claim_pending(self.s, self.d)
        draft = dict(from_user_id="A", first_message_id="1", count=1,
                     text="answer", user_text="question")
        self.add("A", "2")
        with patch.object(q, "cmd_send", return_value=0) as send:
            self.assertEqual(q.cmd_reply(self.s, self.d, draft), 0)
            send.assert_not_called()
            self.assertNotEqual(q.cmd_reply(self.s, self.d, draft), 0)
            send.assert_not_called()
            draft.update(count=2, text="revised")
            self.assertEqual(q.cmd_reply(self.s, self.d, draft), 0)
            self.assertNotEqual(q.cmd_reply(self.s, self.d, draft), 0)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0].ctx, "A2")
            self.assertEqual(send.call_args.args[0].text, "revised")
        self.assertFalse(Path(self.s, q.PROCESSING_NAME).exists())
        self.assertIn("revised", Path(self.d, q.CHATLOG_NAME).read_text())

    def test_cli_reply_single_json_and_latency(self):
        self.add("A")
        q.claim_pending(self.s, self.d)
        client = self.root / "fake.py"
        client.write_text("import sys, pathlib\n"
                          "if sys.argv[1]=='send':\n"
                          "    assert sys.argv[2:5]==['A','A1','-']\n"
                          "    pathlib.Path(__file__).with_suffix('.txt').write_text(sys.stdin.read())\n"
                          "print('OK')\n")
        result = subprocess.run([sys.executable, str(XD / "xiaodou_queue.py"), "reply"],
            input=json.dumps(dict(from_user_id="A", first_message_id="1", count=1,
                                  text="hello", user_text="question")),
            env=dict(os.environ, ILINK_CLIENT=str(client)), text=True, capture_output=True,
            check=True, timeout=10)
        self.assertEqual(json.loads(result.stdout)["action"], "sent")
        self.assertEqual(client.with_suffix(".txt").read_text(), "hello")
        self.assertEqual(latency.report(self.s, mode="warm")["samples"], 1)

    def test_reply_keeps_failed_batch_and_rejects_wrong_sender(self):
        self.add("A")
        q.claim_pending(self.s, self.d)
        draft = dict(from_user_id="B", first_message_id="1", count=1, text="answer")
        with patch.object(q, "cmd_send", return_value=3) as send:
            self.assertNotEqual(q.cmd_reply(self.s, self.d, draft), 0)
            send.assert_not_called()
            draft.update(from_user_id="A")
            self.assertEqual(q.cmd_reply(self.s, self.d, draft), 3)
        self.assertTrue(Path(self.s, q.PROCESSING_NAME).exists())
        self.assertFalse(Path(self.d, q.CHATLOG_NAME).exists())

    def test_fifty_minute_clock_and_hard_call_limit(self):
        clock = [100000]
        def advance(n):
            clock[0] += n

        with patch.object(time, "time", lambda: clock[0]), \
                patch.object(time, "monotonic", lambda: clock[0]), \
                patch.object(time, "sleep", advance), \
                patch.dict(os.environ, ILINK_WARM_CALL_CAP="200", ILINK_QUEUE_NOTIFY="0"):
            warm.renew(self.s, "A")
            for i in range(15):
                output = warm.wait(self.s, i != 0, "ignored-session")
                self.assertEqual(output, "CONTINUE_WAIT" if i < 14 else "IDLE_TIMEOUT")
                self.assertEqual(clock[0], 100000 + (i + 1) * 200)
            self.assertFalse(self.marker.exists())
            with patch.dict(os.environ, ILINK_WARM_CALL_CAP="999"):
                warm.renew(self.s, "A")
                self.assertEqual(warm.wait(self.s, False), "CONTINUE_WAIT")
                self.assertEqual(clock[0], 103240)

    def test_stale_marker_recovery_and_complete_leaves_no_phantom_warm_file(self):
        now = int(time.time())
        warm.renew(self.s, "A", now=now - 7000)
        self.add("A")
        result = q._check_once(self.s, self.d, auto_claim=True)
        self.assertEqual(result["action"], "work")
        self.assertFalse(self.marker.exists())
        comp = q.complete_processing(self.s, self.d, user_text="你好", bot_text="在呢")
        self.assertTrue(comp["processing_removed"])
        # complete_processing must not leave a phantom ilink-warm.json behind.
        self.assertFalse(self.marker.exists())
        with patch.dict(os.environ, ILINK_WARM_ADAPTIVE="1"):
            warm.renew(self.s, "A")
            self.assertEqual(warm.read(self.marker)["idle"], 900)
            warm.renew(self.s, "A")
            self.assertEqual(warm.read(self.marker)["idle"], 3000)

    def test_send_allows_flexibly_and_isolates_senders(self):
        # Empty / --flag bodies are still rejected before hitting ilink.py.
        self.assertEqual(q.main(["send", "--to", "A", "--ctx", "c1", "--key", "1",
                                 "--text=--oops"]), 2)
        self.assertEqual(q.main(["send", "--to", "A", "--ctx", "c1", "--key", "1",
                                 "--text=   "]), 2)
        # Missing processing file or different context token must NOT be blocked by cmd_send.
        with patch.object(q.subprocess, "run") as send:
            send.return_value = subprocess.CompletedProcess([], 0, "SEND_OK\n", "")
            self.assertEqual(q.main(["send", "--to", "A", "--ctx", "manual-ctx", "--key", "1",
                                     "--text", "hello"]), 0)
            send.assert_called_once()

        self.add("A")
        self.add("B")
        a = q.claim_pending(self.s, self.d)
        self.assertEqual((a["count"], a["latest_context_token"]), (1, "A1"))
        self.assertFalse(q.recheck_and_merge(self.s, self.d)["has_new"])
        self.add("A", "2")
        self.assertEqual(q.recheck_and_merge(self.s, self.d)["latest_context_token"], "A2")
        with patch.object(q.subprocess, "run") as send:
            send.return_value = subprocess.CompletedProcess([], 0, "SEND_OK\n", "")
            self.assertEqual(q.main(["send", "--to", "A", "--ctx", "A1", "--key", "1",
                                     "--text", "reply"]), 0)
            send.assert_called_once()
        result = q.complete_processing(self.s, self.d, user_text="我喜欢喝绿茶")
        self.assertTrue(result["warm_handoff"])
        b = q._check_once(self.s, self.d, auto_claim=True)
        self.assertEqual(b["batch"]["from_user_id"], "B")
        self.assertNotIn("绿茶", str(b["context"]))
        q.complete_processing(self.s, self.d, user_text="我喜欢拿铁")
        self.assertNotIn("拿铁", str(mem.list_memories(self.s)))
        self.assertIn("拿铁", str(mem.list_memories(q._sender_dirs(self.s, self.d, "B")[0])))

    def test_confidence_correction_and_missing_target(self):
        mem.record_turn(self.s, self.d, "我可能喜欢喝拿铁")
        self.assertFalse(mem.list_memories(self.s))
        mem.record_turn(self.s, self.d, "我喜欢喝美式咖啡")
        fact = mem.list_memories(self.s)[0]
        self.assertEqual(fact["confidence"], "inferred")
        for target in (fact["id"], "missing"):
            mem.ingest_memory_ops(self.s, [dict(op="UPDATE", target_id=target,
                content="我喜欢喝绿茶" if target == fact["id"] else "我喜欢喝红茶")])
        facts = mem.list_memories(self.s)
        self.assertEqual([(x["confidence"], x["content"]) for x in facts],
                         [("explicit", "我喜欢喝绿茶")])

    def test_latency_diagnosis(self):
        latency.record(self.s, "cold", True, queue=12000, processing=300, send=100)
        self.assertIn("Cron", latency.report(self.s)["diagnosis"])

    def test_upgrade_preserves_existing_login_and_custom_settings(self):
        origin = self.root / "origin"
        install = self.root / "install"
        scripts = origin / "examples/xiaodou"
        scripts.mkdir(parents=True)
        def git(*args):
            subprocess.run(["git", "-C", str(origin), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                            *args], check=True, capture_output=True)

        git("init")
        for name in ("xiaodou-setup.sh", "xiaodou-receiver.sh"):
            (scripts / name).write_text("exit 0\n")
        upgrade = scripts / "xiaodou-upgrade.sh"
        upgrade.write_bytes((XD / upgrade.name).read_bytes())
        git("add", ".")
        git("commit", "-m", "first")
        git("clone", str(origin), str(install))
        (origin / "revision").write_text("updated")
        git("add", "revision")
        git("commit", "-m", "second")
        config = install / ".env.xiaodou"
        config.write_text("ILINK_WARM_TOTAL=3000 # old\nILINK_WARM_IDLE=1234\nCUSTOM=value\n")
        session = install / "data/session.json"
        session.parent.mkdir()
        session.write_text("dummy")
        for _ in range(2):
            subprocess.run(["bash", str(install / upgrade.relative_to(origin)), "--migrate-warm"],
                           check=True, capture_output=True, timeout=15)
        self.assertEqual((install / "revision").read_text(), "updated")
        self.assertEqual(config.read_text(), "ILINK_WARM_TOTAL=6000 # old\nILINK_WARM_IDLE=1234\nCUSTOM=value\n")
        self.assertEqual(session.read_text(), "dummy")
