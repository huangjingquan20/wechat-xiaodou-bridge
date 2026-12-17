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

    def test_reply_at_49_minutes_and_relay(self):
        now = int(time.time())
        warm.renew(self.s, "A", now=now-2940)
        data = warm.read(self.marker)
        data["heartbeat"] = now
        self.marker.write_text(json.dumps(data))
        old = warm.renew(self.s, "A", now=now)
        self.assertEqual(warm.read(self.marker)["until"], now+3000)
        result = subprocess.run([sys.executable, str(XD / "xiaodou_queue.py"),
                                 "check", "--wait", "1", "--auto-claim"],
                                capture_output=True, text=True, check=True, timeout=5)
        action = json.loads(result.stdout)
        self.assertEqual(action["action"], "relay")
        token = action["warm_session"]
        self.assertNotEqual(token, old)
        self.assertEqual(warm.read(self.marker)["until"], now+3000)
        self.assertEqual(warm.wait(self.s, True, old), "TOTAL_CAP")
        self.add("A")
        self.assertEqual(warm.wait(self.s, True, token), "NEW_MESSAGES")
        self.assertFalse(q.claim_pending(self.s, self.d, session=old)["claimed"])
        batch = q.claim_pending(self.s, self.d, session=token)
        self.assertIn("context", batch)
        self.assertEqual(batch["from_user_id"], "A")

    def test_fifty_minute_clock_with_relay_and_hard_call_limit(self):
        clock = [100000]
        def advance(n):
            clock[0] += n

        with patch.object(time, "time", lambda: clock[0]), \
                patch.object(time, "monotonic", lambda: clock[0]), \
                patch.object(time, "sleep", advance), \
                patch.dict(os.environ, ILINK_WARM_CALL_CAP="200"):
            token = warm.renew(self.s, "A")
            for i in range(15):
                if i == 9:
                    token = warm.renew(self.s, relay=True)
                    self.assertTrue(token)
                output = warm.wait(self.s, i != 0, token)
                self.assertEqual(output, "CONTINUE_WAIT" if i < 14 else "IDLE_TIMEOUT")
                self.assertEqual(clock[0], 100000 + (i + 1) * 200)
            self.assertFalse(self.marker.exists())
            with patch.dict(os.environ, ILINK_WARM_CALL_CAP="999"):
                token = warm.renew(self.s, "A")
                self.assertEqual(warm.wait(self.s, False, token), "CONTINUE_WAIT")
                self.assertEqual(clock[0], 103240)

    def test_stale_marker_recovery_and_adaptive_idle(self):
        now = int(time.time())
        warm.renew(self.s, "A", now=now-7000)
        self.add("A")
        result = q._check_once(self.s, self.d, auto_claim=True)
        self.assertEqual(result["action"], "work")
        self.assertFalse(self.marker.exists())
        with patch.dict(os.environ, ILINK_WARM_ADAPTIVE="1"):
            q.complete_processing(self.s, self.d)
            self.assertEqual(warm.read(self.marker)["idle"], 900)
            warm.renew(self.s, "A")
            self.assertEqual(warm.read(self.marker)["idle"], 3000)

    def test_sender_scope_and_same_message_id(self):
        self.add("A")
        self.add("B")
        a = q.claim_pending(self.s, self.d)
        self.assertEqual((a["count"], a["latest_context_token"]), (1, "A1"))
        self.assertFalse(q.recheck_and_merge(self.s, self.d)["has_new"])
        self.add("A", "2")
        self.assertEqual(q.recheck_and_merge(self.s, self.d)["latest_context_token"], "A2")
        with patch.object(q.subprocess, "run") as send:
            for uid, ctx in [("A", "A1"), ("B", "B1")]:
                self.assertEqual(q.main(["send", "--to", uid, "--ctx", ctx, "--key", "1",
                                         "--text", "reply"]), 2)
            send.assert_not_called()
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
