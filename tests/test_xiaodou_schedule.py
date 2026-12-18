#!/usr/bin/env python3
"""Tests for proactive push (`xiaodou-push.sh` / `push`) and local schedule outbox."""
from datetime import datetime, timedelta
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
XIAODOU_DIR = os.path.join(ROOT, "examples", "xiaodou")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if XIAODOU_DIR not in sys.path:
    sys.path.insert(0, XIAODOU_DIR)

import daemon  # noqa: E402
import ilink  # noqa: E402
import xiaodou_queue as xq  # noqa: E402


class XiaodouScheduleUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-sched-")
        self.data = os.path.join(self.tmp, "data")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.data)
        os.makedirs(self.state)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        with open(os.path.join(self.data, "owner.json"), "w", encoding="utf-8") as f:
            json.dump({"owner_id": "owner-1", "owner_ids": ["owner-1"]}, f)
        self.env = dict(os.environ)
        self.env.update({
            "ILINK_DATA_DIR": self.data,
            "ILINK_HOOK_STATE_DIR": self.state,
        })

    def _make_fake_ilink(self, capture_name="sent.jsonl"):
        script = os.path.join(self.tmp, "fake_ilink.py")
        cap = os.path.join(self.tmp, capture_name)
        with open(script, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                f"CAP = {cap!r}\n"
                "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
                "if cmd in ('proactive', 'proactive-file'):\n"
                "    to = sys.argv[2]\n"
                "    arg3 = sys.argv[3]\n"
                "    text = sys.stdin.read() if (cmd == 'proactive' and arg3 == '-') else arg3\n"
                "    key = sys.argv[sys.argv.index('--key') + 1] if '--key' in sys.argv else ''\n"
                "    seen_path = CAP + '.keys'\n"
                "    keys = set(open(seen_path).read().splitlines()) if os.path.exists(seen_path) else set()\n"
                "    if key and key in keys:\n"
                "        print('SEND_ALREADY_SENT')\n"
                "        sys.exit(0)\n"
                "    if key:\n"
                "        with open(seen_path, 'a', encoding='utf-8') as kf:\n"
                "            kf.write(key + '\\n')\n"
                "    with open(CAP, 'a', encoding='utf-8') as out:\n"
                "        out.write(json.dumps({'cmd': cmd, 'to': to, 'text': text, 'key': key}, ensure_ascii=False) + '\\n')\n"
                "    print('PROACTIVE_OK')\n"
                "    sys.exit(0)\n"
                "sys.exit(2)\n"
            )
        return script, cap

    def _run_q(self, *args, stdin_text=None, extra_env=None):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, os.path.join(XIAODOU_DIR, "xiaodou_queue.py"), *args],
            input=stdin_text, text=True, capture_output=True, env=env, timeout=15,
        )

    def test_push_resolves_owner_logs_chatlog_and_honors_idempotency(self):
        script, cap = self._make_fake_ilink()
        r1 = self._run_q(
            "push", "--key", "news-2026-12-18",
            stdin_text="今早新闻：\n1. 第一条\n2. 第二条",
            extra_env={"ILINK_CLIENT": script},
        )
        self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
        out1 = json.loads(r1.stdout)
        self.assertTrue(out1["ok"])
        self.assertEqual(out1["to"], "owner-1")
        self.assertFalse(out1["already_sent"])
        self.assertEqual(out1["chatlog_written"], 1)

        with open(cap, encoding="utf-8") as f:
            sent_rows = [json.loads(line) for line in f]
        self.assertEqual(len(sent_rows), 1)
        self.assertEqual(sent_rows[0]["text"], "今早新闻：\n1. 第一条\n2. 第二条")

        with open(os.path.join(self.data, "chatlog.md"), encoding="utf-8") as f:
            log_lines = f.readlines()
        self.assertEqual(len(log_lines), 1)
        self.assertIn("今早新闻：", log_lines[0])

        # Second call with same key returns SEND_ALREADY_SENT and does not duplicate chatlog.
        r2 = self._run_q(
            "push", "--key", "news-2026-12-18", "--text", "重复新闻",
            extra_env={"ILINK_CLIENT": script},
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        out2 = json.loads(r2.stdout)
        self.assertTrue(out2["ok"])
        self.assertTrue(out2["already_sent"])
        self.assertEqual(out2["chatlog_written"], 0)

        # Rejects empty or flag-like text cleanly (via '=' and stdin).
        r_bad = self._run_q("push", "--text=--oops", extra_env={"ILINK_CLIENT": script})
        self.assertEqual(r_bad.returncode, 2)
        self.assertIn("SEND_REJECTED", r_bad.stdout)
        r_empty = self._run_q("push", stdin_text="   ", extra_env={"ILINK_CLIENT": script})
        self.assertEqual(r_empty.returncode, 2)
        self.assertIn("SEND_REJECTED", r_empty.stdout)

    def test_schedule_add_list_cancel_and_time_parsing(self):
        base = 1797500000
        j1 = xq.add_scheduled_message(
            self.state, self.data, "十分钟提醒", delay_secs="10m", now=base, label="cook"
        )
        self.assertEqual(j1["due_at"], base + 600)
        self.assertEqual(j1["to"], "owner-1")

        j2 = xq.add_scheduled_message(
            self.state, self.data, "早安", daily="09:00", now=base
        )
        self.assertEqual(j2["daily"], "09:00")
        self.assertGreater(j2["due_at"], base)

        j3 = xq.add_scheduled_message(
            self.state, self.data, "指定时间", due_at="2026-12-20 09:30", now=base
        )
        expected_ts = int(datetime(2026, 12, 20, 9, 30, 0).timestamp())
        self.assertEqual(j3["due_at"], expected_ts)

        listed = xq.list_scheduled_messages(self.state)
        self.assertEqual(len(listed), 3)

        c = xq.cancel_scheduled_message(self.state, j1["id"])
        self.assertTrue(c["removed"])
        self.assertEqual(len(xq.list_scheduled_messages(self.state)), 2)

    def test_run_due_schedules_oneshot_daily_grace_retry_and_concurrency(self):
        noon = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        now = int(noon.timestamp())

        j_one = xq.add_scheduled_message(
            self.state, self.data, "一次性提醒", delay_secs="10", now=now - 20
        )
        j_daily = xq.add_scheduled_message(
            self.state, self.data, "每日新闻", daily="11:55",
            now=int((noon - timedelta(minutes=10)).timestamp()),
        )
        j_expired = xq.add_scheduled_message(
            self.state, self.data, "过期提醒", delay_secs="10", now=now - 7200
        )
        j_future = xq.add_scheduled_message(
            self.state, self.data, "未来提醒", delay_secs="600", now=now
        )

        sent_calls = []

        def fake_pusher(state_dir, ddir, text=None, to_user_id=None, key=None):
            sent_calls.append((text, to_user_id, key))
            # Concurrent add while dispatching must not be lost on writeback.
            if len(sent_calls) == 1:
                xq.add_scheduled_message(
                    state_dir, ddir, "并发新增", delay_secs="900", now=now
                )
            return {"ok": True}

        res = xq.run_due_schedules(
            self.state, self.data, now=now, grace_secs=3600, pusher=fake_pusher
        )
        self.assertEqual(res["sent"], 2)
        self.assertEqual(res["expired"], 1)
        self.assertEqual(res["failed"], 0)
        self.assertEqual(len(sent_calls), 2)
        sent_texts = {t for t, _, _ in sent_calls}
        self.assertEqual(sent_texts, {"一次性提醒", "每日新闻"})

        remaining = xq.list_scheduled_messages(self.state)
        by_id = {j["id"]: j for j in remaining}
        self.assertNotIn(j_one["id"], by_id)
        self.assertNotIn(j_expired["id"], by_id)
        self.assertIn(j_future["id"], by_id)
        self.assertIn(j_daily["id"], by_id)
        self.assertGreater(by_id[j_daily["id"]]["due_at"], now)
        # Concurrent add survived!
        self.assertTrue(any(j["text"] == "并发新增" for j in remaining))

        # Verify retry bookkeeping on transient failure.
        j_fail = xq.add_scheduled_message(
            self.state, self.data, "重试消息", delay_secs="5", now=now - 10
        )
        res_fail = xq.run_due_schedules(
            self.state, self.data, now=now,
            pusher=lambda *a, **kw: {"ok": False, "error": "net_down"},
        )
        self.assertEqual(res_fail["failed"], 1)
        after_fail = {j["id"]: j for j in xq.list_scheduled_messages(self.state)}
        self.assertEqual(after_fail[j_fail["id"]]["retries"], 1)
        self.assertEqual(after_fail[j_fail["id"]]["retry_after"], now + 60)

    def test_daemon_schedule_worker_dispatches_due_job(self):
        script, cap = self._make_fake_ilink()
        orig_client = os.environ.get("ILINK_CLIENT")
        os.environ["ILINK_CLIENT"] = script
        try:
            xq.add_scheduled_message(
                self.state, self.data, "守护线程定时推", delay_secs="1",
                now=int(time.time()) - 5,
            )
            stop_flag = {"stop": False}
            t = daemon._start_schedule_worker(
                self.state, self.data, stop_flag, interval_secs=0.05
            )
            self.assertIsNotNone(t)
            try:
                for _ in range(60):
                    if os.path.exists(cap):
                        break
                    time.sleep(0.05)
            finally:
                stop_flag["stop"] = True
                t.join(timeout=3)
            self.assertTrue(os.path.exists(cap))
            with open(cap, encoding="utf-8") as f:
                rows = [json.loads(line) for line in f]
            self.assertEqual(rows[0]["text"], "守护线程定时推")
            self.assertEqual(xq.list_scheduled_messages(self.state), [])
        finally:
            if orig_client is None:
                os.environ.pop("ILINK_CLIENT", None)
            else:
                os.environ["ILINK_CLIENT"] = orig_client

    @unittest.skipUnless(
        os.name == "posix" and shutil.which("bash"),
        "POSIX bash tests",
    )
    def test_xiaodou_push_sh_and_schedule_cli_e2e(self):
        script, cap = self._make_fake_ilink()
        env = dict(self.env, ILINK_CLIENT=script)
        push_sh = os.path.join(XIAODOU_DIR, "xiaodou-push.sh")
        r = subprocess.run(
            ["bash", push_sh, "--key", "sh-1"],
            input="脚本推送\n第二行", text=True, capture_output=True, env=env, timeout=15,
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertTrue(json.loads(r.stdout)["ok"])
        with open(cap, encoding="utf-8") as f:
            row = json.loads(f.readline())
        self.assertEqual(row["text"], "脚本推送\n第二行")

        r_add = self._run_q("schedule", "add", "--in", "1m", "--text", "CLI定时")
        self.assertEqual(r_add.returncode, 0, r_add.stderr + r_add.stdout)
        jid = json.loads(r_add.stdout)["job"]["id"]
        r_list = self._run_q("schedule", "list")
        self.assertEqual(json.loads(r_list.stdout)["count"], 1)
        r_cancel = self._run_q("schedule", "cancel", jid)
        self.assertTrue(json.loads(r_cancel.stdout)["removed"])

    def test_chinese_mp3_file_push_and_media_item(self):
        # 1. Verify ilink._media_item preserves descriptive Chinese .mp3 filename verbatim.
        up = {"media": {"aes_key": "k"}, "md5": "abc", "rawsize": 1234, "cipher_size": 1248}
        mp3_path = os.path.join(self.tmp, "晚安问候.mp3")
        item = ilink._media_item(mp3_path, up, 4)
        self.assertEqual(item["type"], 4)
        self.assertEqual(item["file_item"]["file_name"], "晚安问候.mp3")

        # 2. Verify xiaodou_queue push --file dispatches Chinese .mp3 via proactive-file & logs basename.
        script, cap = self._make_fake_ilink()
        news_mp3 = os.path.join(self.tmp, "今日新闻播报.mp3")
        with open(news_mp3, "wb") as f:
            f.write(b"ID3fake-mp3-bytes")
        r = self._run_q(
            "push", "--file", news_mp3, "--key", "mp3-1",
            extra_env={"ILINK_CLIENT": script},
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        out = json.loads(r.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["chatlog_written"], 1)
        with open(cap, encoding="utf-8") as f:
            row = json.loads(f.readline())
        self.assertEqual(row["cmd"], "proactive-file")
        self.assertTrue(row["text"].endswith("今日新闻播报.mp3"))
        with open(os.path.join(self.data, "chatlog.md"), encoding="utf-8") as f:
            self.assertIn("[proactive-file: 今日新闻播报.mp3]", f.read())


if __name__ == "__main__":
    unittest.main()
