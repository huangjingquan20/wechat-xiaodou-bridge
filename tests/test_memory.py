#!/usr/bin/env python3
"""Tests for Xiaodou's Mem0-inspired context compression & long-term memory."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
XIAODOU_DIR = os.path.join(ROOT, "examples", "xiaodou")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if XIAODOU_DIR not in sys.path:
    sys.path.insert(0, XIAODOU_DIR)

import daemon  # noqa: E402
import xiaodou_memory as xm  # noqa: E402
import xiaodou_queue as xq  # noqa: E402


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Mem0CoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-mem0-core-")
        self.data = os.path.join(self.tmp, "data")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.data)
        os.makedirs(self.state)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_dynamic_budgets_and_override(self):
        with open(os.path.join(self.data, xm.CHATLOG_NAME), "w", encoding="utf-8") as f:
            f.write(("长消息" * 110 + "\n") * 20)
        with mock.patch.dict(os.environ, {"ILINK_CTX_CHAR_BUDGET": "3200"}):
            for query, tier, cap in [("你好！", "greeting", 300), ("随便聊聊", "chat", 1000),
                                     ("上次我们约了哪天", "recall", 2000),
                                     ("帮我分析这份表格", "task", 3200)]:
                ctx = xm.build_compressed_context(self.state, self.data, query)
                info = ctx["compression"]
                self.assertEqual((info["profile"], info["char_budget"]), (tier, cap))
                self.assertLessEqual(info["compressed_chars"], cap)
        with mock.patch.dict(os.environ, {"ILINK_CTX_CHAR_BUDGET": "700"}):
            self.assertEqual(xm.context_policy("上次说的"), ("recall", 700))
            self.assertEqual(xm.context_policy("你好", 1200), ("fixed", 1200))
            with mock.patch.dict(os.environ, {"ILINK_DYNAMIC_CONTEXT": "0"}):
                self.assertEqual(xm.context_policy("你好"), ("fixed", 700))

    def test_semantic_paraphrase_filter_and_fallback(self):
        xm.record_turn(self.state, self.data, "我平时坐地铁。我喜欢养猫。")
        xm.record_turn(self.state, self.data, "今天坐地铁")
        self.assertEqual(len(xm.list_memories(self.state)), 2)
        query = "上班都怎么去"
        with mock.patch.dict(os.environ, {"ILINK_SEMANTIC_SEARCH": "0"}):
            self.assertFalse(xm.search_memories(self.state, query))
        with mock.patch.dict(os.environ, {"ILINK_EMBEDDING_MODEL_DIR": self.tmp}), \
                mock.patch.object(xm, "_local_encoder", side_effect=ImportError):
            hits = xm.search_memories(self.state, query)
        self.assertEqual([h["content"] for h in hits], ["我平时坐地铁"])
        self.assertEqual(hits[0]["semantic_score"], 1)
        self.assertFalse(xm.search_memories(self.state, query, user_id="someone_else"))
        self.assertFalse(xm.search_memories(self.state, "解释光合作用"))
        xm.delete_memory(self.state, hits[0]["id"])
        self.assertFalse(xm.search_memories(self.state, query))

    def test_local_encoder_rejects_missing_vocabulary_and_scores_dense_hits(self):
        encoder = mock.Mock()
        encoder.tokenizer.unk_token = "[UNK]"
        encoder.tokenizer.tokenize.return_value = ["[UNK]", "[UNK]"]
        package = mock.Mock()
        package.SentenceTransformer.return_value = encoder
        self.addCleanup(xm._local_encoder.cache_clear)
        with mock.patch.dict(sys.modules, {"sentence_transformers": package}):
            self.assertIsNone(xm._local_encoder(self.tmp))
            package.SentenceTransformer.assert_called_once_with(
                self.tmp, local_files_only=True, trust_remote_code=False)
        vector = mock.MagicMock()
        vector.__matmul__.return_value = 0.87
        encoder.encode.return_value = [vector, vector]
        xm.ingest_memory_ops(self.state, [{"content": "小区门禁卡在玄关抽屉"}])
        with mock.patch.dict(os.environ, {"ILINK_EMBEDDING_MODEL_DIR": self.tmp}), \
                mock.patch.object(xm, "_local_encoder", return_value=encoder):
            hits = xm.search_memories(self.state, "进楼要刷的东西放哪了")
        self.assertEqual(hits[0]["semantic_score"], 0.87)

    def test_queue_standalone_without_latency_module(self):
        script = shutil.copy(xq.__file__, self.tmp)
        client = os.path.join(self.tmp, "fake_client.py")
        with open(client, "w", encoding="utf-8") as f:
            f.write("print('SEND_OK')\n")
        env = dict(os.environ, ILINK_DATA_DIR=self.data, ILINK_HOOK_STATE_DIR=self.state,
                   ILINK_CLIENT=client)

        def run(*args):
            return subprocess.run([sys.executable, "-I", script, *args], env=env,
                                  capture_output=True, text=True, timeout=10)

        daemon.enqueue_pending_msgs(self.state, self.data, [
            {"from_user_id": "u", "message_id": "mid", "text": "消息"}])
        check = run("check", "--auto-claim")
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual(json.loads(check.stdout)["action"], "work")
        send = run("send", "--to", "u", "--ctx", "ctx", "--key", "mid", "--text", "测试")
        self.assertEqual(send.returncode, 0, send.stderr)
        self.assertIn("SEND_OK", send.stdout)
        report = run("latency")
        self.assertEqual(report.returncode, 1)
        self.assertFalse(json.loads(report.stdout)["available"])

    def test_warm_send_failure_and_duplicate(self):
        env = {"ILINK_DATA_DIR": self.data, "ILINK_HOOK_STATE_DIR": self.state}
        daemon.enqueue_pending_msgs(self.state, self.data, [
            {"from_user_id": "u", "message_id": "mid", "text": "消息"}])
        xq.claim_pending(self.state, self.data)
        args = ["send", "--to", "u", "--ctx", "ctx", "--key", "mid", "--text", "测试"]
        with mock.patch.dict(os.environ, env), mock.patch.object(
                xq.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 1, "", ""),
                    subprocess.CompletedProcess([], 0, "SEND_ALREADY_SENT", "")]):
            self.assertEqual(xq.main(args), 1)
            self.assertEqual(xq.main(args), 0)
        report = xq.latency.report(self.state, mode="warm")
        self.assertEqual((report["samples"], report["failed"]), (1, 1))

    def test_reply_timings_cold_merge_and_first_bubble_only(self):
        env = {"ILINK_DATA_DIR": self.data, "ILINK_HOOK_STATE_DIR": self.state}
        msg = {"from_user_id": "private_uid", "message_id": "private_mid",
               "text": "私人正文", "context_token": "private_ctx"}
        daemon.enqueue_pending_msgs(self.state, self.data, [msg])
        result = xq._check_once(self.state, self.data, auto_claim=True)
        self.assertNotIn("_received_ms", result["batch"]["msgs"][0])
        daemon.enqueue_pending_msgs(self.state, self.data, [dict(msg, message_id="next")])
        self.assertTrue(xq.recheck_and_merge(self.state, self.data)["has_new"])
        with mock.patch.dict(os.environ, env), mock.patch.object(
                xq.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            for key in ("private_mid-1", "private_mid-2"):
                self.assertEqual(xq.main(["send", "--to", "private_uid", "--ctx", "private_ctx",
                                          "--key", key, "--text", "回复正文"]), 0)
        report = xq.latency.report(self.state, mode="cold")
        self.assertEqual(report["samples"], 1)
        self.assertEqual(set(report["ms"]), {"queue", "context", "send", "processing", "total"})
        with open(os.path.join(self.state, xq.latency.NAME)) as f:
            contents = f.read()
            self.assertNotIn("private", contents)
            self.assertNotIn("正文", contents)

    def test_latency_failures_limits_and_percentiles(self):
        for i in range(1, 21):
            xq.latency.record(self.state, "warm", True, total=i, queue=i-1, send=1)
        xq.latency.record(self.state, "warm", False, total=9999)
        report = xq.latency.report(self.state)
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["ms"]["total"]["p95"], 19)
        self.assertEqual(report["slowest_by_mean"], "queue")
        self.assertEqual(xq.latency.report(self.state, limit=1)["ms"], {})
        self.assertEqual(xq.latency.report(self.state, mode="cold")["samples"], 0)
        xq.latency.record(os.path.join(self.state, xq.latency.NAME), "cold", True, send=1)

    def test_universal_statements_and_questions(self):
        for sentence in ("以后不管什么报告都先给结论", "不管去哪里出差我都只订靠窗座位",
                         "无论怎么出差我都喜欢靠窗", "凡是什么类型的报告都必须先给结论",
                         "任何情况下我都喜欢自己决定怎么做"):
            with self.subTest(sentence=sentence):
                facts = xm.extract_candidate_facts(sentence)
                self.assertEqual([f["content"] for f in facts], [sentence])
                for suffix in ("?", "？", "吗", "呢"):
                    self.assertFalse(xm.extract_candidate_facts(sentence + suffix))
        for question in ("以后不管什么报告都怎么写", "你还记得我不管去哪里都喜欢什么",
                         "任何报告我都喜欢什么格式", "我喜欢什么"):
            self.assertFalse(xm.extract_candidate_facts(question), question)

    def test_questions_and_bot_guesses_are_not_facts(self):
        for question in ("你还记得我喜欢喝什么吗？", "我住在哪里", "我喜欢拿铁？", "如果我搬到杭州"):
            self.assertEqual(xm.extract_candidate_facts(question, "我猜你喜欢喝美式咖啡"), [])
        facts = xm.extract_candidate_facts("我喜欢茶。你记得我住在哪里吗？")
        self.assertEqual([f["content"] for f in facts], ["我喜欢茶"])

    def test_compaction_does_not_restore_deleted_preference(self):
        old = "我喜欢喝美式咖啡"
        xm.record_turn(self.state, self.data, old)
        mid = xm.list_memories(self.state)[0]["id"]
        xm.compact_context(self.state, self.data, force=True)
        xm.record_turn(self.state, self.data, "忘掉我喜欢喝美式咖啡这件事",
                       events=[{"op": "DELETE", "target_id": mid}])
        with open(os.path.join(self.data, xm.CHATLOG_NAME), "w", encoding="utf-8") as f:
            f.write(f"[2026-12-17 10:00:00] 用户：{old}\n" + "其他话题\n" * 20)
        for _ in range(2):
            ctx = xm.build_compressed_context(self.state, self.data, query="咖啡")
            self.assertEqual(ctx["relevant_memories"], [])
            self.assertNotIn(old, ctx["rolling_summary"])
            xm.compact_context(self.state, self.data, force=True)

    def test_tail_multibyte_and_blank_lines(self):
        path = os.path.join(self.data, xm.CHATLOG_NAME)
        with open(path, "wb") as f:
            f.write(("首行\r\n" + "茶" * 12000 + "\r\n  \n末行").encode())
        self.assertEqual(xm._chatlog_tail(path, 2), ["茶" * 12000, "末行"])

    def test_fresh_shared_context_outlasts_old_chatlog(self):
        lines = [str(i) + "聊天" * 90 for i in range(12)]
        with open(os.path.join(self.data, xm.CHATLOG_NAME), "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        shared = "主聊天刚确认了周五的行程。" * 12
        with open(os.path.join(self.state, "shared-context.md"), "w", encoding="utf-8") as f:
            f.write(shared)
        ctx = xm.build_compressed_context(self.state, self.data, "聊聊天")
        self.assertEqual(ctx["shared_context_status"], "fresh")
        self.assertEqual(ctx["shared_context"], shared)
        self.assertEqual(ctx["recent_chatlog"][-2:], lines[-2:])
        self.assertLessEqual(ctx["compression"]["compressed_chars"], 1000)

    def test_empty_history_with_oversized_shared_context(self):
        with open(os.path.join(self.state, "shared-context.md"), "w", encoding="utf-8") as f:
            f.write("同步内容" * 500)
        ctx = xm.build_compressed_context(self.state, self.data, "你好")
        self.assertEqual(ctx["recent_chatlog"], [])
        self.assertTrue(ctx["shared_context"].startswith("同步内容"))
        self.assertLessEqual(ctx["compression"]["compressed_chars"], 300)

    def test_small_budget_and_single_store_read(self):
        with open(os.path.join(self.data, xm.CHATLOG_NAME), "w", encoding="utf-8") as f:
            f.write(("聊天" * 130 + "\n") * 12)
        with open(os.path.join(self.state, "shared-context.md"), "w", encoding="utf-8") as f:
            f.write("共享" * 500)
        xm._atomic_json_write(os.path.join(self.state, xm.MEMORY_SUMMARY_NAME),
                              {"summary": "摘" * 203})
        xm.record_turn(self.state, self.data, "我喜欢喝乌龙茶")
        with mock.patch.object(xm, "_load_store_locked", wraps=xm._load_store_locked) as load:
            ctx = xm.build_compressed_context(self.state, self.data, "乌龙茶", char_budget=300)
        self.assertEqual(load.call_count, 1)
        self.assertLessEqual(ctx["compression"]["compressed_chars"], 300)
        self.assertEqual(len(ctx["recent_chatlog"]), 2)
        self.assertTrue(ctx["shared_context"].startswith("共享"))
        self.assertIn("乌龙茶", ctx["relevant_memories"][0]["content"])
        for query in ("", "你好！"):
            ctx = xm.build_compressed_context(self.state, self.data, query, char_budget=5000)
            self.assertEqual(ctx["relevant_memories"], [])
            self.assertTrue(ctx["pinned_profile"])
            self.assertEqual(len(ctx["recent_chatlog"]), 2 if query else 12)

    def test_latest_clarification_survives_long_quote(self):
        q = xq._batch_query([{"text": "看这里", "quoted_text": "旧" * 900},
                             {"text": "背景" * 500 + "实际问的是周五预算"}])
        self.assertIn("周五预算", q)
        self.assertLessEqual(len(q), 500)

    def test_tokenization_entities_and_secret_filter(self):
        toks = xm.tokenize("把 xiaodou_memory.py 的压缩预算设成 3200")
        self.assertIn("xiaodou_memory.py", toks)
        self.assertIn("3200", toks)
        self.assertTrue(any("压缩" in t for t in toks))

        ents = xm.extract_entities(
            "修改 `/home/user/wechat-xiaodou-bridge/AGENTS.md` 中的 Mem0 配置"
        )
        self.assertTrue(any("agents.md" in e for e in ents))
        self.assertIn("mem0", ents)

        self.assertTrue(xm.contains_secret("我的密钥是 sk-abc1234567890abcdef1234"))
        self.assertTrue(xm.contains_secret("验证码：482910，别告诉别人"))
        self.assertTrue(xm.contains_secret("密码: MySecretPass99"))
        # Repository paths must NOT trigger the long-opaque-secret pattern.
        self.assertFalse(xm.contains_secret(
            "仓库在 /home/user/Doubao/chats/12345678901234567/bridge-work/wechat-xiaodou-bridge"
        ))

    def test_consolidation_add_noop_update_delete_and_history(self):
        # 1. ADD
        r1 = xm.ingest_memory_ops(
            self.state,
            [{"content": "主人住在北京市朝阳区，喜欢美式咖啡", "category": "profile"}],
            now=1000,
        )
        self.assertEqual(r1["added"], 1)
        mem_id = r1["ops"][0]["id"]

        # 2. Exact / near-duplicate -> NOOP
        r2 = xm.ingest_memory_ops(
            self.state,
            [{"content": "主人住在北京市朝阳区，喜欢美式咖啡", "category": "profile"}],
            now=1010,
        )
        self.assertEqual(r2["noop"], 1)
        self.assertEqual(r2["added"], 0)

        # 3. Update cue + overlap -> UPDATE in place
        r3 = xm.ingest_memory_ops(
            self.state,
            [{"content": "主人搬到上海市浦东新区，改喝美式咖啡", "category": "profile"}],
            now=1020,
        )
        self.assertEqual(r3["updated"], 1)
        rows = xm.list_memories(self.state)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], mem_id)
        self.assertIn("上海市浦东新区", rows[0]["content"])

        # 4. Secret should be skipped
        r4 = xm.ingest_memory_ops(
            self.state,
            [{"content": "我的 API key 是 sk-1234567890abcdefghij", "category": "fact"}],
            now=1030,
        )
        self.assertEqual(r4["skipped_secret"], 1)

        # 5. Soft DELETE with cascading entity cleanup
        del_res = xm.delete_memory(self.state, mem_id, now=1040)
        self.assertTrue(del_res["deleted"])
        self.assertEqual(xm.list_memories(self.state), [])
        self.assertEqual(xm.search_memories(self.state, "上海咖啡"), [])

        with open(os.path.join(self.state, xm.MEMORY_STORE_NAME), encoding="utf-8") as f:
            store = json.load(f)
        self.assertEqual(store["memories"][0]["entities"], [])
        self.assertEqual([h["op"] for h in store["history"]], ["ADD", "UPDATE", "DELETE"])

    def test_hybrid_search_ranks_relevant_cjk_and_entities_first(self):
        xm.ingest_memory_ops(
            self.state,
            [
                {"content": "猫粮买渴望鸡肉味，每月15号囤货", "category": "preference"},
                {"content": "每周五下午4点在腾讯会议开项目周会", "category": "decision"},
                {"content": "服务器日志目录在 /home/user/logs/app.log", "category": "fact"},
            ],
            now=2000,
        )
        hits = xm.search_memories(self.state, "猫粮买什么牌子", now=2010)
        self.assertGreaterEqual(len(hits), 1)
        self.assertIn("渴望鸡肉味", hits[0]["content"])

        hits_ent = xm.search_memories(self.state, "看下 /home/user/logs/app.log", now=2010)
        self.assertIn("/home/user/logs/app.log", hits_ent[0]["content"])

        # Short greeting query must NOT fabricate relevant_memories hits;
        # build_compressed_context puts them cleanly in pinned_profile instead.
        self.assertEqual(xm.search_memories(self.state, "在吗", now=2010), [])
        ctx_greet = xm.build_compressed_context(self.state, self.data, query="在吗", now=2010)
        self.assertEqual(ctx_greet["relevant_memories"], [])
        self.assertGreaterEqual(len(ctx_greet["pinned_profile"]), 1)

    def test_auto_extraction_legacy_migration_and_corrupt_recovery(self):
        # Legacy memory-events.jsonl should auto-migrate once when store is missing
        with open(os.path.join(self.state, xm.MEMORY_EVENTS_NAME), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "fact", "content": "旧决策：周报每周五交"}, ensure_ascii=False) + "\n")
            f.write(json.dumps({"type": "fact", "content": "密码: LeakSecret99"}, ensure_ascii=False) + "\n")

        rows = xm.list_memories(self.state)
        self.assertEqual(len(rows), 1)
        self.assertIn("周报", rows[0]["content"])

        # Greetings do not pollute memories; durable preferences do
        turn1 = xm.record_turn(self.state, self.data, user_text="在吗", bot_text="在的")
        self.assertEqual(turn1["memory"]["added"], 0)
        turn2 = xm.record_turn(
            self.state, self.data,
            user_text="记住以后每天早上8点给我发国际新闻摘要",
            bot_text="记下了，明早8点开始。",
            now=3000,
        )
        self.assertGreaterEqual(turn2["memory"]["added"], 1)

        # Corrupt store/summary files get quarantined instead of crashing
        store_path = os.path.join(self.state, xm.MEMORY_STORE_NAME)
        with open(store_path, "w", encoding="utf-8") as f:
            f.write("{corrupt-json")
        self.assertEqual(xm.list_memories(self.state), [])
        quarantined = [n for n in os.listdir(self.state) if n.startswith("memory-store.json.corrupt-")]
        self.assertEqual(len(quarantined), 1)

    def test_compaction_triggers_and_active_cap_pruning(self):
        # Seed long chatlog (> 20 lines) to exercise chatlog_chars & turn thresholds
        chatlog = os.path.join(self.data, xm.CHATLOG_NAME)
        with open(chatlog, "w", encoding="utf-8") as f:
            for i in range(18):
                f.write(f"[2026-12-17 10:00:{i:02d}] 用户：记住项目节点{i}需要每周核查进度{'详细说明' * 20}\n")
                f.write(f"[2026-12-17 10:00:{i:02d}] 我：收到，节点{i}已记录。{'确认细节' * 15}\n")

        with mock.patch.dict(os.environ, {
            "ILINK_COMPACT_EVERY_TURNS": "3",
            "ILINK_COMPACT_CHATLOG_CHARS": "800",
            "ILINK_MEMORY_MAX_ACTIVE": "6",
            "ILINK_RECENT_TURNS": "3",
        }):
            res = xm.compact_context(self.state, self.data, force=False, now=4000)
            self.assertTrue(res["compacted"])
            self.assertEqual(res["reason"], "chatlog_chars_threshold")
            self.assertLessEqual(res["active_memories"], 6)
            self.assertGreater(res["summary_chars"], 10)

            summary = xm.load_summary(self.state)
            self.assertGreater(summary["compacted_chatlog_lines"], 0)
            self.assertEqual(summary["turns_since_compact"], 0)

    def test_mem0_sdk_engine_falls_back_gracefully(self):
        xm.ingest_memory_ops(
            self.state, [{"content": "测试Mem0回退：喜欢喝乌龙茶"}], now=5000
        )
        with mock.patch.dict(os.environ, {"XIAODOU_MEMORY_ENGINE": "mem0"}):
            hits = xm.search_memories(self.state, "乌龙茶", now=5010)
        self.assertEqual(len(hits), 1)
        self.assertIn("乌龙茶", hits[0]["content"])

    def test_irrelevant_query_returns_empty(self):
        xm.ingest_memory_ops(
            self.state,
            [
                {"content": "猫粮买渴望鸡肉味，每月15号囤货", "category": "preference"},
                {"content": "每周五下午4点在腾讯会议开项目周会", "category": "decision"},
                {"content": "主人住在北京市朝阳区，喜欢美式咖啡", "category": "profile"},
            ],
            now=6000,
        )
        # Completely unrelated topic must return [] (no bogus 3-item fallback)
        self.assertEqual(xm.search_memories(self.state, "量子计算机的工作原理是什么", now=6010), [])
        # Single weak incidental stopword/token overlap must also be rejected
        self.assertEqual(xm.search_memories(self.state, "量子计算机项目研究前景", now=6010), [])

    def test_cross_category_preference_overwrite_and_supersede(self):
        r1 = xm.ingest_memory_ops(
            self.state,
            [{"content": "我喜欢喝美式咖啡", "category": "preference"}],
            now=7000,
        )
        self.assertEqual(r1["added"], 1)
        # Later explicit switch arrived under a different category ("fact") -> still overwrites!
        r2 = xm.ingest_memory_ops(
            self.state,
            [{"content": "我现在改喝拿铁了", "category": "fact"}],
            now=7010,
        )
        self.assertEqual(r2["updated"], 1)
        rows = xm.list_memories(self.state, now=7020)
        self.assertEqual(len(rows), 1)
        self.assertIn("拿铁", rows[0]["content"])
        self.assertNotIn("美式", rows[0]["content"])
        # Searching coffee/drinks returns ONLY the updated fact ("拿铁"), never stale "美式咖啡"
        coffee_hits = xm.search_memories(self.state, "平时喝什么咖啡", now=7020)
        self.assertEqual(len(coffee_hits), 1)
        self.assertIn("拿铁", coffee_hits[0]["content"])
        self.assertNotIn("美式", coffee_hits[0]["content"])

    def test_time_sensitive_memory_auto_expires_while_recurring_persists(self):
        t0 = 1765960000
        xm.ingest_memory_ops(
            self.state,
            [
                {"content": "提醒我明天早上8点开产品评审会", "category": "todo"},
                {"content": "每周五下午4点固定开项目周会", "category": "decision"},
            ],
            now=t0,
        )
        # Within 24h both are active & searchable
        self.assertEqual(len(xm.search_memories(self.state, "产品评审会", now=t0 + 3600)), 1)
        # 5 days later, one-off "明天" todo has auto-expired; recurring weekly rule stays
        later = t0 + 5 * 86400
        self.assertEqual(xm.search_memories(self.state, "产品评审会", now=later), [])
        self.assertEqual(len(xm.search_memories(self.state, "项目周会", now=later)), 1)

        comp = xm.compact_context(self.state, self.data, force=True, now=later)
        self.assertGreaterEqual(comp["pruned"], 1)

    def test_normalized_dedupe_and_enrichment_update(self):
        r1 = xm.ingest_memory_ops(
            self.state,
            [{"content": "我喜欢喝美式咖啡", "category": "preference"}],
            now=8000,
        )
        self.assertEqual(r1["added"], 1)
        # Rephrased with modal particles/pronouns -> normalized dedupe -> NOOP
        r2 = xm.ingest_memory_ops(
            self.state,
            [{"content": "嗯，主人喜欢喝美式咖啡呀！", "category": "preference"}],
            now=8010,
        )
        self.assertEqual(r2["noop"], 1)
        self.assertEqual(r2["added"], 0)

        # Strictly enriched version of same fact -> UPDATE in place (still 1 memory)
        r3 = xm.ingest_memory_ops(
            self.state,
            [{"content": "我喜欢喝美式咖啡，不要加糖", "category": "preference"}],
            now=8020,
        )
        self.assertEqual(r3["updated"], 1)
        rows = xm.list_memories(self.state, now=8030)
        self.assertEqual(len(rows), 1)
        self.assertIn("不要加糖", rows[0]["content"])

    def test_chinese_synonym_recall_without_exact_word_overlap(self):
        xm.ingest_memory_ops(
            self.state,
            [
                {"content": "主人不吃香菜和葱", "category": "preference"},
                {"content": "服务器日志目录在 /home/user/logs/app.log", "category": "fact"},
            ],
            now=9000,
        )
        # Query uses "忌口" while memory uses "不吃香菜和葱" -> synonym cluster matches!
        hits = xm.search_memories(self.state, "晚饭点菜有什么忌口", now=9010)
        self.assertGreaterEqual(len(hits), 1)
        self.assertIn("香菜", hits[0]["content"])


class QueueAndWarmHandoffIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-mem0-int-")
        self.data = os.path.join(self.tmp, "data")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.data)
        os.makedirs(self.state)
        self.env = dict(
            os.environ,
            ILINK_DATA_DIR=self.data,
            ILINK_HOOK_STATE_DIR=self.state,
        )
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run_q(self, *args, stdin_text=None, extra_env=None):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, os.path.join(XIAODOU_DIR, "xiaodou_queue.py"), *args],
            input=stdin_text, capture_output=True, text=True,
            env=env, timeout=15,
        )

    def test_cold_context_compression_budget_and_warm_handoff(self):
        # Populate bloated chatlog (30 verbose lines) and prior memory + summary
        with open(os.path.join(self.data, "chatlog.md"), "w", encoding="utf-8") as f:
            for i in range(15):
                f.write(f"[2026-12-17 09:{i:02d}:00] 用户：第{i}轮冗长讨论内容" + ("测试背景材料" * 35) + "\n")
                f.write(f"[2026-12-17 09:{i:02d}:05] 我：第{i}轮回复" + ("详尽解释内容" * 35) + "\n")

        r_add = self._run_q("memory", "add", "主人周五汇报需要包含本周预算数据", "--category", "decision")
        self.assertEqual(r_add.returncode, 0, r_add.stderr)
        r_comp = self._run_q("memory", "compact", "--force")
        self.assertEqual(r_comp.returncode, 0, r_comp.stderr)

        with open(os.path.join(self.state, "ilink-pending.json"), "w", encoding="utf-8") as f:
            json.dump({"msgs": [{
                "message_id": "m-cold-1",
                "from_user_id": "owner1",
                "context_token": "ctx-cold",
                "text": "帮我看看周五汇报的预算怎么写",
            }]}, f, ensure_ascii=False)

        r_chk = self._run_q("check", "--wait", "0", "--auto-claim", extra_env={
            "ILINK_CTX_CHAR_BUDGET": "2200",
            "ILINK_RECENT_TURNS": "4",
        })
        self.assertEqual(r_chk.returncode, 0, r_chk.stderr)
        chk = json.loads(r_chk.stdout)
        self.assertEqual(chk["action"], "work")
        ctx = chk["context"]
        comp = ctx["compression"]
        self.assertTrue(comp["enabled"])
        self.assertLessEqual(comp["compressed_chars"], 2200)
        self.assertGreater(comp["saved_pct"], 50.0)
        self.assertLessEqual(len(ctx["recent_chatlog"]), 8)
        self.assertTrue(any("预算" in m["content"] for m in ctx["relevant_memories"]))

        # Simulate active warm marker & complete turns hitting ILINK_WARM_MAX_TURNS=2
        with open(os.path.join(self.state, "ilink-warm.json"), "w", encoding="utf-8") as f:
            json.dump({"since": 1000, "activity": 1000, "heartbeat": 1000, "until": 9999999999}, f)

        # Turn 1 completes -> below warm limit (2), warm_handoff stays False
        r_c1 = self._run_q(
            "complete", "--stdin-json",
            stdin_text=json.dumps({"user_text": "预算多少", "bot_text": "两万", "events": []}),
            extra_env={"ILINK_WARM_MAX_TURNS": "2"},
        )
        c1 = json.loads(r_c1.stdout)
        self.assertFalse(c1["warm_handoff"])
        self.assertTrue(os.path.exists(os.path.join(self.state, "ilink-warm.json")))

        # Turn 2 completes WHILE pending still has a queued message -> deferred!
        with open(os.path.join(self.state, "ilink-pending.json"), "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": "m-pending", "text": "还有一句"}]}, f)
        r_c2 = self._run_q(
            "complete", "--stdin-json",
            stdin_text=json.dumps({"user_text": "继续", "bot_text": "好", "events": []}),
            extra_env={"ILINK_WARM_MAX_TURNS": "2"},
        )
        c2 = json.loads(r_c2.stdout)
        self.assertFalse(c2["warm_handoff"])
        self.assertTrue(os.path.exists(os.path.join(self.state, "ilink-warm.json")))

        # Drain pending queue, complete turn 3 -> triggers warm_handoff=True and clears ilink-warm.json
        os.remove(os.path.join(self.state, "ilink-pending.json"))
        r_c3 = self._run_q(
            "complete", "--stdin-json",
            stdin_text=json.dumps({"user_text": "明白了", "bot_text": "好的", "events": []}),
            extra_env={"ILINK_WARM_MAX_TURNS": "2"},
        )
        c3 = json.loads(r_c3.stdout)
        self.assertTrue(c3["warm_handoff"])
        self.assertEqual(c3["warm_handoff_reason"], "context_budget_reached")
        self.assertFalse(os.path.exists(os.path.join(self.state, "ilink-warm.json")))

    def test_memory_cli_crud_and_stats(self):
        r1 = self._run_q("memory", "add", "喜欢周五晚上看电影")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        mem_id = json.loads(r1.stdout)["ops"][0]["id"]

        r2 = self._run_q("memory", "search", "电影")
        self.assertEqual(json.loads(r2.stdout)["count"], 1)

        r3 = self._run_q("memory", "stats")
        stats = json.loads(r3.stdout)
        self.assertTrue(stats["enabled"])
        self.assertEqual(stats["active_memories"], 1)

        r4 = self._run_q("memory", "delete", mem_id)
        self.assertTrue(json.loads(r4.stdout)["deleted"])

    def test_warm_max_defaults(self):
        keys = (
            "ILINK_WARM_MAX_TURNS",
            "ILINK_WARM_MAX_CHARS",
            "ILINK_COMPACT_EVERY_TURNS",
            "ILINK_COMPACT_CHATLOG_CHARS",
        )
        saved = {k: os.environ.pop(k, None) for k in keys}
        try:
            self.assertEqual(xm.get_warm_max_turns(), 0)
            self.assertEqual(xm.get_warm_max_chars(), 30000)
            self.assertEqual(xm.get_compact_every_turns(), 0)
            self.assertEqual(xm.get_compact_chatlog_chars(), 30000)
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_daily_review_pending_and_custom_summary_compact(self):
        # Empty chatlog returns has_new=False immediately.
        r0 = self._run_q("memory", "review-pending")
        self.assertEqual(r0.returncode, 0, r0.stderr)
        self.assertFalse(json.loads(r0.stdout)["has_new"])

        # 12 short turns do NOT trigger daytime auto-compaction by turn count.
        chatlog = os.path.join(self.data, xm.CHATLOG_NAME)
        with open(chatlog, "w", encoding="utf-8") as f:
            for i in range(12):
                f.write(f"[2026-12-18 10:{i:02d}:00] 用户：第{i}轮问题\n")
                f.write(f"[2026-12-18 10:{i:02d}:05] 我：第{i}轮简答\n")
        for i in range(12):
            res = xm.record_turn(self.state, self.data, f"我住在杭州第{i}街", "收到")
            self.assertFalse(res["compacted"])

        # 40 short warm turns do NOT trigger warm_handoff when ILINK_WARM_MAX_TURNS=0,
        # until cumulative chars hit ILINK_WARM_MAX_CHARS (30000).
        xm.reset_warm_session(self.state)
        for _ in range(40):
            w = xm.record_warm_turn(self.state, chars_added=200)
            self.assertFalse(w["warm_handoff"])
        w_big = xm.record_warm_turn(self.state, chars_added=25000)
        self.assertTrue(w_big["warm_handoff"])

        # 04:00 review-pending detects all unreviewed chatlog turns + memories.
        r1 = self._run_q("memory", "review-pending")
        rev1 = json.loads(r1.stdout)
        self.assertTrue(rev1["has_new"])
        self.assertEqual(rev1["unreviewed_lines"], 24)
        self.assertGreaterEqual(len(rev1["active_memories"]), 1)

        # LLM writes curated rolling summary via compact --force --summary-stdin.
        curated = "主人当前在杭州，白天推进微信桥接稳定性优化，计划明早继续联调。"
        r_comp = self._run_q("memory", "compact", "--force", "--summary-stdin", stdin_text=curated)
        self.assertEqual(r_comp.returncode, 0, r_comp.stderr)
        comp_out = json.loads(r_comp.stdout)
        self.assertTrue(comp_out["compacted"])
        self.assertEqual(comp_out["reviewed_lines"], 24)

        # Subsequent review-pending is clean, and cold context surfaces curated summary.
        r2 = self._run_q("memory", "review-pending")
        self.assertFalse(json.loads(r2.stdout)["has_new"])
        ctx = xm.build_compressed_context(self.state, self.data, query="最近怎么样")
        self.assertEqual(ctx["rolling_summary"], curated)

        # Emergency 30000-char daytime compaction triggers once older history passes recent window.
        with open(chatlog, "a", encoding="utf-8") as f:
            f.write("[2026-12-18 15:00:00] 用户：" + ("长" * 31000) + "\n")
            for i in range(14):
                f.write(f"[2026-12-18 15:{i + 1:02d}:00] 用户：后续第{i}句\n")
        res_emg = xm.record_turn(self.state, self.data, "超长对话收尾", "好的")
        self.assertTrue(res_emg["compacted"])
        self.assertEqual(res_emg["compaction"]["reason"], "chatlog_chars_threshold")


class DaemonLlmMemoryIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-daemon-mem-")
        self.orig_data = daemon.DATA_DIR
        self.orig_hist_file = daemon.HISTORY_FILE
        self.orig_hist_cache = daemon._history
        self.orig_urlopen = urllib.request.urlopen

        daemon.DATA_DIR = self.tmp
        daemon.HISTORY_FILE = os.path.join(self.tmp, "llm_history.json")
        daemon._history = None
        self.requests = []

        def fake_urlopen(req, timeout=0):
            self.requests.append(json.loads(req.data))
            return _FakeResponse(json.dumps({
                "choices": [{"message": {"content": "收到，明白"}}]
            }).encode())

        urllib.request.urlopen = fake_urlopen
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        urllib.request.urlopen = self.orig_urlopen
        daemon.DATA_DIR = self.orig_data
        daemon.HISTORY_FILE = self.orig_hist_file
        daemon._history = self.orig_hist_cache
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_llm_timings_and_dynamic_window(self):
        with mock.patch.dict(os.environ, {"ILINK_HOOK_STATE_DIR": self.tmp}), \
                mock.patch.object(daemon.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, "", "")):
            daemon._history = {"u": [{"role": "user", "content": "旧" * 500}] * 6}
            daemon.handle_burst([{"from_user_id": "u", "text": "你好", "context_token": "t",
                                  "message_id": "1"}], llm=True)
        messages = self.requests[-1]["messages"]
        self.assertLessEqual(sum(len(m["content"]) for m in messages[1:-1]), 300)
        self.assertEqual(messages[-1]["content"], "你好")
        stats = xq.latency.report(self.tmp, mode="llm")
        self.assertEqual(stats["samples"], 1)
        self.assertIn("model", stats["ms"])

    def test_llm_does_not_inject_another_senders_summary(self):
        with mock.patch.dict(os.environ, {"ILINK_HOOK_STATE_DIR": self.tmp}):
            daemon.llm_reply("owner1", "我喜欢喝黑咖啡")
            xm.compact_context(self.tmp, self.tmp, user_id="owner1", force=True)
            self.assertIn("黑咖啡", xm.load_summary(self.tmp)["summary"])
            daemon.llm_reply("owner2", "我喜欢喝什么咖啡？")
        self.assertNotIn("黑咖啡", str(self.requests[-1]["messages"]))

    def test_llm_reply_windows_history_and_injects_mem0_memories(self):
        with mock.patch.dict(os.environ, {
            "ILINK_HOOK_STATE_DIR": self.tmp,
            "LLM_RECENT_MSGS": "4",
            "LLM_MSG_MAX_CHARS": "100",
        }):
            # Seed durable preference in turn 1
            daemon.llm_reply("owner1", "记住我每周一早上不吃早餐只喝黑咖啡")
            # Run 4 more verbose turns so turn 1 falls outside the 4-message recent window
            for i in range(4):
                daemon.llm_reply("owner1", f"聊聊今天第{i}个长话题：" + ("工作细节" * 40))

            # Turn 6 asks about breakfast/coffee -> must arrive via Mem0 system prompt injection
            daemon.llm_reply("owner1", "明天周一早餐安排什么好")

        last_messages = self.requests[-1]["messages"]
        sys_msg = last_messages[0]["content"]
        self.assertIn("[长期记忆]", sys_msg)
        self.assertIn("黑咖啡", sys_msg)
        # system + up to 4 clipped recent msgs + current user prompt <= 6 messages total
        self.assertLessEqual(len(last_messages), 6)
        for m in last_messages[1:-1]:
            self.assertLessEqual(len(m["content"]), 100)


if __name__ == "__main__":
    unittest.main()
