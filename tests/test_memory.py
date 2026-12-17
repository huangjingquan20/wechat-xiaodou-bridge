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
            "仓库在 /home/user/Doubao/chats/38457887896921346/bridge-work/wechat-xiaodou-bridge"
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
