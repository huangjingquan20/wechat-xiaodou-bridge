#!/usr/bin/env python3
"""Mem0-inspired context compression & long-term memory engine for Xiaodou.

Designed for ByteDance Xiaodou's cloud-computer runtime:
  * Default engine (`builtin`): 100% Python stdlib, atomic file writes under
    `fcntl.flock`, zero external dependencies or mandatory API keys.
  * Absorbs Mem0's core architecture:
      1. Atomic fact extraction + secret filtering (`contains_secret`).
      2. Semantic consolidation (`ADD` / `UPDATE` / `DELETE` / `NOOP`) with
         auditable history and cascading entity cleanup on deletion.
      3. Multi-signal hybrid retrieval (Okapi BM25 with CJK bigrams + entity
         overlap + recency/importance decay).
      4. Rolling summary compaction + character-budgeted cold-start context.
      5. Warm-session context budget handoff so long live chats never bloat
         Xiaodou's agent context window.
  * Optional opt-in (`XIAODOU_MEMORY_ENGINE=mem0`): lazily bridges to the
    official `mem0ai` Python SDK (`Memory` / `MemoryClient`) with automatic
    fallback to `builtin` on import/runtime errors.
"""
import contextlib
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import math
import os
import re
import time

try:
    import fcntl
except ImportError:  # non-Unix fallback for local tests
    fcntl = None

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, "..", ".."))

MEMORY_LOCK_NAME = "ilink-memory.lock"
MEMORY_STORE_NAME = "memory-store.json"
MEMORY_SUMMARY_NAME = "memory-summary.json"
WARM_SESSION_NAME = "ilink-warm-session.json"
MEMORY_EVENTS_NAME = "memory-events.jsonl"
CHATLOG_NAME = "chatlog.md"
SHARED_CONTEXT_NAME = "shared-context.md"

_EN_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "you", "your", "are", "was",
    "were", "have", "has", "had", "not", "but", "can", "will", "just", "from",
    "what", "when", "where", "who", "how", "all", "any", "been", "into",
    "about", "more", "some", "very", "also", "then", "than", "its", "out",
    "get", "got", "use", "using", "yes", "ok", "okay", "hi", "hello",
})

_CN_STOPWORDS = frozenset({
    "我", "你", "他", "她", "它", "们", "的", "了", "吗", "呢", "吧", "啊",
    "呀", "哦", "嗯", "是", "在", "有", "和", "与", "或", "就", "都", "也",
    "还", "把", "被", "让", "给", "对", "到", "去", "来", "上", "下", "中",
    "个", "这", "那", "什么", "怎么", "为什么", "可以", "是不是", "一下",
    "好的", "收到", "谢谢", "你好", "在吗", "是的", "没有", "不要", "已经",
    "现在", "然后", "因为", "所以", "如果", "但是", "不过", "或者", "虽然",
})

_UPDATE_CUES = (
    "改成", "改到", "改为", "改喝", "改吃", "换到", "换成", "换了", "搬到",
    "移到", "调整为", "更新为", "现在用", "改用", "不再", "不喝", "不吃",
    "戒了", "停掉", "不喜欢", "取消", "其实", "实际上", "目前改", "现在是",
    "moved to", "switched to", "changed to", "updated to", "instead of",
    "no longer", "quit", "stopped",
)

_SYNONYM_GROUPS = (
    ("syn:diet_restriction", ("忌口", "不吃", "过敏", "不能吃", "少放", "别放", "不要放", "戒口", "素食")),
    ("syn:beverage", ("美式", "拿铁", "咖啡", "乌龙茶", "绿茶", "红茶", "奶茶", "饮品", "饮料", "喝什么", "喝啥", "喝咖啡")),
    ("syn:location", ("住在", "住址", "地址", "搬到", "城市", "哪儿", "居住", "搬去", "常驻")),
    ("syn:schedule", ("日程", "安排", "会议", "开会", "提醒", "待办", "周会", "什么时候", "几点")),
    ("syn:pet", ("猫粮", "狗粮", "猫砂", "猫咪", "宠物", "养猫", "养狗")),
    ("syn:work_repo", ("仓库", "代码库", "路径", "git", "github", "repo", "部署目录")),
    ("syn:budget_report", ("周报", "汇报", "报告", "预算", "费用", "报销")),
)

_EXCLUSIVE_SLOTS = (
    ("slot:location", re.compile(r"(?:住在|搬到|移到|迁到|搬去|住址|常驻)", re.IGNORECASE)),
    ("slot:beverage", re.compile(r"(?:美式|拿铁|卡布奇诺|咖啡|乌龙茶|绿茶|红茶|奶茶|饮品|饮料)", re.IGNORECASE)),
    ("slot:weekly_meeting", re.compile(r"(?:周会|项目会|例会)", re.IGNORECASE)),
    ("slot:repo_path", re.compile(r"(?:仓库在|路径在|目录在|部署目录)", re.IGNORECASE)),
)

_RECURRING_PAT = re.compile(
    r"(?:每天|每日|每周|每月|每年|工作日|每晚|每早|always|daily|weekly|monthly|every\s+(?:day|week|month))",
    re.IGNORECASE,
)

_DATE_PAT = re.compile(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b")

_DEDUPE_STRIP_RE = re.compile(r"[，。！？、,.!?；;：:“”\"'‘’()（）【】\[\]`\s]+")
_DEDUPE_PREFIX_RE = re.compile(r"^(?:嗯+|哦+|好吧|好的|收到|记住|记得|其实|那个|主人|用户|我)+")
_DEDUPE_SUFFIX_RE = re.compile(r"(?:呀|啊|呢|吧|啦|哦|了|嘛)+$")

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}", re.IGNORECASE),
    re.compile(r"\bbot_token\b", re.IGNORECASE),
    re.compile(
        r"(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|"
        r"密码|口令|密钥)\s*[:=：是为]?\s*[\"']?[A-Za-z0-9!@#$%^&*._-]{6,}",
        re.IGNORECASE,
    ),
    re.compile(r"(?:验证码|动态码|otp)\s*[:=：是为]?\s*\d{4,8}\b", re.IGNORECASE),
    re.compile(r"(?<![/\w.-])[A-Za-z0-9+/]{40,}={1,2}(?![/\w.-])"),
    re.compile(r"(?<![/\w.-])[A-Za-z0-9_=+-]{48,}(?![/\w.-])"),
    re.compile(r"(?<![/\w-])[0-9a-fA-F]{40,}(?![/\w-])"),
)

_GREETING_ONLY = frozenset({
    "在吗", "在不在", "你好", "您好", "早", "早安", "晚安", "好的", "好",
    "嗯", "嗯嗯", "哦", "哦哦", "收到", "谢谢", "多谢", "ok", "okay", "hi",
    "hello", "hey", "thanks", "thx", "哈哈", "哈哈哈",
})

_FACT_RULES = (
    (
        "decision",
        0.90,
        re.compile(
            r"(以后都?|统一|约定|记住|别忘了|不要再|尽量不要|必须|规定|决定|"
            r"上限|阈值|时区|always|never|decided|deadline|budget)",
            re.IGNORECASE,
        ),
    ),
    (
        "todo",
        0.85,
        re.compile(
            r"(提醒我|待办|明天|明早|后天|下周|每周|每月|记得|要交|安排在|"
            r"remind me|todo|schedule)",
            re.IGNORECASE,
        ),
    ),
    (
        "profile",
        0.85,
        re.compile(
            r"(我叫|我是|我住在|我在.{1,16}(?:工作|上学|住)|搬到|换到|改用|"
            r"现在用|路径在|目录在|仓库在|my name is|i live in|moved to|"
            r"i work)",
            re.IGNORECASE,
        ),
    ),
    (
        "preference",
        0.80,
        re.compile(
            r"(?:我|平时|一般|比较|更)?(?:喜欢|习惯|偏好|爱吃|爱喝|不喜欢|"
            r"讨厌|忌口|不吃|常用|prefer|favorite|allergic)",
            re.IGNORECASE,
        ),
    ),
)

_CHATLOG_PREFIX_RE = re.compile(
    r"^\[[0-9]{4}-[0-9]{2}-[0-9]{2}\s+[0-9]{2}:[0-9]{2}:[0-9]{2}\]\s*"
    r"(?:用户|主人|我|Bot|assistant|user)\s*[：:]\s*"
)


def _env_int(name, default, minimum=1):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def is_memory_enabled():
    return os.environ.get("ILINK_MEMORY_ENABLED", "1").strip() != "0"


def get_memory_engine():
    eng = os.environ.get("XIAODOU_MEMORY_ENGINE", "builtin").strip().lower()
    return eng if eng in ("builtin", "mem0") else "builtin"


def get_ctx_char_budget():
    return _env_int("ILINK_CTX_CHAR_BUDGET", 3200, minimum=400)


def get_recent_turns():
    return _env_int("ILINK_RECENT_TURNS", 6, minimum=1)


def get_chatlog_line_max_chars():
    return _env_int("ILINK_CHATLOG_LINE_MAX_CHARS", 240, minimum=40)


def get_memory_top_k():
    return _env_int("ILINK_MEMORY_TOP_K", 8, minimum=1)


def get_compact_every_turns():
    return _env_int("ILINK_COMPACT_EVERY_TURNS", 8, minimum=2)


def get_compact_chatlog_chars():
    return _env_int("ILINK_COMPACT_CHATLOG_CHARS", 4000, minimum=200)


def get_memory_max_active():
    return _env_int("ILINK_MEMORY_MAX_ACTIVE", 80, minimum=5)


def get_warm_max_turns():
    return _env_int("ILINK_WARM_MAX_TURNS", 10, minimum=2)


def get_warm_max_chars():
    return _env_int("ILINK_WARM_MAX_CHARS", 12000, minimum=500)


def get_memory_history_max():
    return _env_int("MEMORY_HISTORY_MAX", 300, minimum=20)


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
def memory_lock(state_dir):
    """Exclusive flock guarding Mem0 store, summary, and warm-session files."""
    os.makedirs(state_dir, exist_ok=True)
    if fcntl is None:
        yield
        return
    lock_path = os.path.join(state_dir, MEMORY_LOCK_NAME)
    with open(lock_path, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _clone_default(default):
    return json.loads(json.dumps(default))


def _read_json_or_quarantine(path, default):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return _clone_default(default), False
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, type(default)):
            return data, False
    except Exception:
        pass
    iso = f"{path}.corrupt-{int(time.time())}-{os.getpid()}"
    try:
        os.replace(path, iso)
    except OSError:
        pass
    return _clone_default(default), True


def contains_secret(text):
    """Return True if text appears to contain API keys, passwords, or OTPs."""
    if not text:
        return False
    s = str(text)
    return any(pat.search(s) for pat in _SECRET_PATTERNS)


def tokenize(text):
    """Tokenize mixed Chinese/English text into normalized lexical units."""
    if not text:
        return []
    s = str(text).lower()
    tokens = []

    # English / numeric / identifier words
    for raw in re.findall(r"[a-z0-9][a-z0-9_.-]{1,}", s):
        w = raw.strip(".-_")
        if len(w) >= 2 and w not in _EN_STOPWORDS:
            tokens.append(w)

    # Chinese character runs -> overlapping bigrams (or unigram if length == 1)
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(run) == 1:
            if run not in _CN_STOPWORDS:
                tokens.append(run)
            continue
        if len(run) <= 3 and run not in _CN_STOPWORDS:
            tokens.append(run)
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in _CN_STOPWORDS:
                tokens.append(bg)
    return tokens


def extract_entities(text):
    """Extract normalized entities (paths, URLs, quoted terms, technical IDs)."""
    if not text:
        return []
    s = str(text)
    found = []
    seen = set()

    def _push(val):
        cleaned = str(val).strip("`「」《》\"'.,:;!?()[]{}")
        if len(cleaned) < 2:
            return
        key = cleaned.lower()
        if key in _EN_STOPWORDS or key in _CN_STOPWORDS or key in seen:
            return
        seen.add(key)
        found.append(key)

    for m in re.findall(r"https?://[^\s)\]>]+", s):
        _push(m)
    for m in re.findall(r"(?:/[A-Za-z0-9_.-]+){2,}/?", s):
        _push(m)
    for m in re.findall(
        r"\b[A-Za-z0-9_-]+\.(?:py|sh|md|json|jsonl|log|png|jpg|mp3|mp4|pdf|"
        r"xlsx|csv|yaml|yml)\b",
        s,
    ):
        _push(m)
    for pat in (
        r"`([^`]{2,40})`",
        r"「([^」]{2,24})」",
        r"《([^》]{2,32})》",
    ):
        for m in re.findall(pat, s):
            _push(m)
    for m in re.findall(r"\b(?:[A-Z][A-Za-z0-9_]{1,}|[A-Z0-9_]{3,})\b", s):
        _push(m)
    for m in re.findall(r"\d{4}-\d{2}-\d{2}|\d{1,2}:\d{2}", s):
        _push(m)
    # Compact CJK segments adjacent to markers (e.g. places/topics)
    for m in re.findall(r"(?:住在|搬到|在|去|用|叫)([\u4e00-\u9fff]{2,6})", s):
        if m not in _CN_STOPWORDS:
            _push(m)

    return found[:12]


_FACET_PATTERNS = (
    ("location", re.compile(r"(?:住在|搬到|移到|迁到|市|区|省|live in|moved to)", re.IGNORECASE)),
    ("diet", re.compile(r"(?:咖啡|茶|早餐|午餐|晚餐|吃|喝|忌口|口味|辣|甜|allerg)", re.IGNORECASE)),
    ("schedule", re.compile(r"(?:每天|每周|每月|周[一二三四五六日天]|早上|下午|晚上|\d{1,2}点|提醒|会议|周报)")),
    ("workspace", re.compile(r"(?:仓库|目录|路径|工作|公司|branch|repo|path|cron|monitor)", re.IGNORECASE)),
)


def _has_update_cue(text):
    low = str(text or "").lower()
    return any(cue in low for cue in _UPDATE_CUES)


def _detect_facets(text):
    s = str(text or "")
    return {name for name, pat in _FACET_PATTERNS if pat.search(s)}


def _jaccard(set_a, set_b):
    if not set_a or not set_b:
        return 0.0
    inter = len(set_a & set_b)
    if inter == 0:
        return 0.0
    return inter / float(len(set_a | set_b))


def _expand_synonym_tags(text):
    low = str(text or "").lower()
    if not low:
        return set()
    return {
        tag for tag, kws in _SYNONYM_GROUPS
        if any(kw in low for kw in kws)
    }


def _detect_exclusive_slots(text):
    s = str(text or "")
    return {name for name, pat in _EXCLUSIVE_SLOTS if pat.search(s)}


def _normalize_for_dedupe(text):
    s = _DEDUPE_STRIP_RE.sub("", str(text or "").lower())
    prev = None
    while s and s != prev:
        prev = s
        s = _DEDUPE_PREFIX_RE.sub("", s)
        s = _DEDUPE_SUFFIX_RE.sub("", s)
    return s


def _infer_expires_at(content, category, cur_now):
    s = str(content or "")
    if not s or _RECURRING_PAT.search(s):
        return None
    m_date = _DATE_PAT.search(s)
    if m_date and (category == "todo" or any(k in s for k in ("开会", "截止", "提醒", "截止到", "deadline", "meeting", "到期"))):
        try:
            y, mo, d = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
            tz8 = timezone(timedelta(hours=8))
            dt = datetime(y, mo, d, 23, 59, 59, tzinfo=tz8)
            return int(dt.timestamp()) + 86400
        except ValueError:
            pass
    if any(k in s for k in ("今晚", "今天", "今早", "today", "tonight")) and (category == "todo" or any(k in s for k in ("开会", "提醒", "交", "安排"))):
        return int(cur_now) + 36 * 3600
    if any(k in s for k in ("明早", "明天", "明晚", "tomorrow")):
        return int(cur_now) + 60 * 3600
    if "后天" in s:
        return int(cur_now) + 84 * 3600
    if "下周" in s and (category == "todo" or any(k in s for k in ("开会", "提醒", "交", "安排"))):
        return int(cur_now) + 10 * 86400
    return None


def _is_active(mem, cur_now):
    if mem.get("deleted"):
        return False
    exp = mem.get("expires_at")
    if exp:
        try:
            if int(exp) <= int(cur_now):
                return False
        except (TypeError, ValueError):
            pass
    return True


def _char_jaccard(text_a, text_b):
    """Character-level overlap for CJK phrases where bigrams shift on edits."""
    ca = {ch for ch in str(text_a or "").lower() if "\u4e00" <= ch <= "\u9fff" and ch not in _CN_STOPWORDS}
    cb = {ch for ch in str(text_b or "").lower() if "\u4e00" <= ch <= "\u9fff" and ch not in _CN_STOPWORDS}
    return _jaccard(ca, cb)


def extract_candidate_facts(user_text, bot_text=""):
    """Extract at most 2 concise durable facts from one user/bot turn."""
    candidates = []
    seen = set()
    sources = ((str(user_text or ""), True), (str(bot_text or ""), False))

    for raw_block, is_user in sources:
        if not raw_block.strip():
            continue
        for seg in re.split(r"[。\n!?！？;；]+", raw_block):
            sent = " ".join(seg.split()).strip()
            if len(sent) < 6 or sent.lower() in _GREETING_ONLY:
                continue
            if contains_secret(sent):
                continue
            # Only extract bot text if it states explicit decisions/paths/reminders
            for cat, imp, pat in _FACT_RULES:
                if not is_user and cat == "profile":
                    continue
                if pat.search(sent):
                    clipped = sent[:160].rstrip("，, ")
                    norm = clipped.lower()
                    if norm in seen:
                        break
                    seen.add(norm)
                    candidates.append({
                        "content": clipped,
                        "category": cat,
                        "importance": imp,
                        "op_hint": "UPDATE" if _has_update_cue(clipped) else "ADD",
                    })
                    break
            if len(candidates) >= 2:
                return candidates
    return candidates


def _default_store():
    return {
        "version": 1,
        "next_id": 1,
        "memories": [],
        "history": [],
        "migrated_events_count": 0,
    }


def _default_summary():
    return {
        "version": 1,
        "summary": "",
        "recent_topics": [],
        "compacted_chatlog_lines": 0,
        "turns_since_compact": 0,
        "total_compactions": 0,
        "updated_at": 0,
    }


def _migrate_legacy_events_locked(store, state_dir, now):
    """Import legacy state/memory-events.jsonl once when store is empty."""
    if store.get("migrated_events_count", 0) > 0 or store.get("memories"):
        return False
    ev_path = os.path.join(state_dir, MEMORY_EVENTS_NAME)
    if not os.path.exists(ev_path):
        return False
    ops = []
    try:
        with open(ev_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-100:]
    except OSError:
        return False
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except Exception:
            continue
        content = str(row.get("content") or "").strip()
        if content and not contains_secret(content):
            ops.append({
                "content": content,
                "category": str(row.get("type") or "fact"),
                "ref": str(row.get("ref") or ""),
                "source": str(row.get("source") or "legacy"),
            })
    if not ops:
        store["migrated_events_count"] = len(lines)
        return len(lines) > 0
    _ingest_locked(store, ops, user_id="owner", source="legacy", now=now)
    store["migrated_events_count"] = len(lines)
    return True


def _load_store_locked(state_dir, now=None):
    cur_now = int(time.time()) if now is None else int(now)
    path = os.path.join(state_dir, MEMORY_STORE_NAME)
    fresh_missing = (not os.path.exists(path)) or (os.path.getsize(path) == 0)
    store, corrupt = _read_json_or_quarantine(path, _default_store())
    store.setdefault("version", 1)
    store.setdefault("next_id", 1)
    if not isinstance(store.get("memories"), list):
        store["memories"] = []
    if not isinstance(store.get("history"), list):
        store["history"] = []
    store.setdefault("migrated_events_count", 0)
    migrated = False
    if fresh_missing and not corrupt:
        migrated = _migrate_legacy_events_locked(store, state_dir, cur_now)
    if corrupt or migrated:
        _atomic_json_write(path, store)
    return store


def _save_store_locked(state_dir, store):
    max_hist = get_memory_history_max()
    if len(store.get("history") or []) > max_hist:
        store["history"] = store["history"][-max_hist:]
    path = os.path.join(state_dir, MEMORY_STORE_NAME)
    _atomic_json_write(path, store)


def _ingest_locked(store, ops, user_id="owner", source="wechat", ref="", now=None):
    cur_now = int(time.time()) if now is None else int(now)
    stats = {
        "added": 0,
        "updated": 0,
        "deleted": 0,
        "noop": 0,
        "skipped_secret": 0,
        "ops": [],
    }
    memories = store["memories"]

    def _active_for_user():
        return [
            m for m in memories
            if _is_active(m, cur_now) and m.get("user_id") == user_id
        ]

    for item in ops or []:
        if not isinstance(item, dict):
            continue
        explicit_op = str(item.get("op") or "").strip().upper()
        target_id = str(item.get("target_id") or item.get("id") or "").strip()
        content = " ".join(str(item.get("content") or "").splitlines()).strip()
        cat = str(item.get("category") or item.get("type") or "fact").strip() or "fact"
        try:
            imp = float(item.get("importance") or (0.85 if cat == "decision" else 0.75))
        except (TypeError, ValueError):
            imp = 0.75
        imp = max(0.1, min(1.0, imp))
        item_ref = str(item.get("ref") or ref or "")
        item_src = str(item.get("source") or source or "wechat")

        if explicit_op == "DELETE":
            target = None
            active = _active_for_user()
            if target_id:
                for m in active:
                    if m.get("id") == target_id:
                        target = m
                        break
            elif content:
                c_toks = set(tokenize(content))
                best_sim = 0.0
                for m in active:
                    sim = _jaccard(c_toks, set(tokenize(m.get("content", ""))))
                    if sim > best_sim:
                        best_sim = sim
                        target = m
                if best_sim < 0.35:
                    target = None
            if target is not None:
                target["deleted"] = True
                target["deleted_at"] = cur_now
                target["updated_at"] = cur_now
                target["entities"] = []
                store["history"].append({
                    "ts": cur_now,
                    "op": "DELETE",
                    "id": target["id"],
                    "content": target.get("content", ""),
                })
                stats["deleted"] += 1
                stats["ops"].append({"op": "DELETE", "id": target["id"]})
            else:
                stats["noop"] += 1
                stats["ops"].append({"op": "NOOP", "reason": "delete_target_missing"})
            continue

        if not content:
            continue
        if contains_secret(content):
            stats["skipped_secret"] += 1
            continue
        content = content[:240]

        active = _active_for_user()
        if explicit_op == "UPDATE" and target_id:
            target = next((m for m in active if m.get("id") == target_id), None)
            if target is not None:
                prev = target.get("content", "")
                if prev == content:
                    target["updated_at"] = cur_now
                    target["access_count"] = int(target.get("access_count") or 1) + 1
                    stats["noop"] += 1
                    stats["ops"].append({"op": "NOOP", "id": target["id"]})
                else:
                    target["content"] = content
                    target["category"] = cat
                    target["importance"] = max(float(target.get("importance") or 0.7), imp)
                    target["entities"] = extract_entities(content)
                    target["updated_at"] = cur_now
                    target["expires_at"] = _infer_expires_at(content, cat, cur_now)
                    target["ref"] = item_ref or target.get("ref", "")
                    store["history"].append({
                        "ts": cur_now,
                        "op": "UPDATE",
                        "id": target["id"],
                        "prev_content": prev,
                        "content": content,
                    })
                    stats["updated"] += 1
                    stats["ops"].append({"op": "UPDATE", "id": target["id"]})
                continue

        c_toks = set(tokenize(content))
        c_ents = set(extract_entities(content))
        c_facets = _detect_facets(content)
        c_slots = _detect_exclusive_slots(content)
        c_norm = _normalize_for_dedupe(content)
        update_cue = _has_update_cue(content) or (explicit_op == "UPDATE") or (
            str(item.get("op_hint") or "").upper() == "UPDATE"
        )

        best_mem = None
        best_sim = 0.0
        best_char_sim = 0.0
        best_ent_ov = 0
        best_facet_ov = 0
        best_slot_ov = 0
        exact_dedupe = False
        subsumed_by_old = False
        enriches_old = False

        for m in active:
            m_content = m.get("content", "")
            m_norm = _normalize_for_dedupe(m_content)
            if m_content.strip().lower() == content.lower() or (
                c_norm and m_norm and c_norm == m_norm
            ):
                best_mem = m
                best_sim = 1.0
                best_char_sim = 1.0
                exact_dedupe = True
                break
            if c_norm and m_norm and len(c_norm) >= 4 and len(m_norm) >= 4:
                if c_norm in m_norm:
                    best_mem = m
                    best_sim = 0.85
                    best_char_sim = 0.85
                    subsumed_by_old = True
                    break
                if m_norm in c_norm:
                    best_mem = m
                    best_sim = 0.75
                    best_char_sim = 0.80
                    enriches_old = True
                    best_slot_ov = len(c_slots & _detect_exclusive_slots(m_content))
                    break

            sim = _jaccard(c_toks, set(tokenize(m_content)))
            char_sim = _char_jaccard(content, m_content)
            ent_ov = len(c_ents & set(m.get("entities") or []))
            facet_ov = len(c_facets & _detect_facets(m_content))
            slot_ov = len(c_slots & _detect_exclusive_slots(m_content))
            score = (
                sim
                + 0.25 * char_sim
                + 0.08 * min(ent_ov, 3)
                + 0.08 * min(facet_ov, 2)
                + 0.45 * min(slot_ov, 1)
            )
            best_score = (
                best_sim
                + 0.25 * best_char_sim
                + 0.08 * min(best_ent_ov, 3)
                + 0.08 * min(best_facet_ov, 2)
                + 0.45 * min(best_slot_ov, 1)
            )
            if score > best_score:
                best_mem = m
                best_sim = sim
                best_char_sim = char_sim
                best_ent_ov = ent_ov
                best_facet_ov = facet_ov
                best_slot_ov = slot_ov

        if best_mem is not None and (exact_dedupe or subsumed_by_old or (best_sim >= 0.72 and not enriches_old)):
            best_mem["updated_at"] = cur_now
            best_mem["access_count"] = int(best_mem.get("access_count") or 1) + 1
            stats["noop"] += 1
            stats["ops"].append({"op": "NOOP", "id": best_mem["id"]})
            continue

        should_update = False
        if best_mem is not None and explicit_op != "ADD":
            if enriches_old:
                should_update = True
            elif explicit_op == "UPDATE" and (best_slot_ov > 0 or max(best_sim, best_char_sim) >= 0.25):
                should_update = True
            elif best_slot_ov > 0 and (update_cue or best_ent_ov > 0 or max(best_sim, best_char_sim) >= 0.20):
                should_update = True
            elif best_sim >= 0.42 and (
                update_cue
                or (best_mem.get("category") == cat and (best_ent_ov > 0 or best_sim >= 0.55))
            ):
                should_update = True
            elif (
                update_cue
                and (best_mem.get("category") == cat or best_slot_ov > 0)
                and (best_facet_ov > 0 or best_ent_ov >= 1 or best_char_sim >= 0.30)
                and max(best_sim, best_char_sim) >= 0.22
            ):
                should_update = True

        if should_update and best_mem is not None:
            prev = best_mem.get("content", "")
            best_mem["content"] = content
            best_mem["category"] = cat
            best_mem["importance"] = max(float(best_mem.get("importance") or 0.7), imp)
            best_mem["entities"] = extract_entities(content)
            best_mem["updated_at"] = cur_now
            best_mem["expires_at"] = _infer_expires_at(content, cat, cur_now)
            best_mem["access_count"] = int(best_mem.get("access_count") or 1) + 1
            if item_ref:
                best_mem["ref"] = item_ref
            store["history"].append({
                "ts": cur_now,
                "op": "UPDATE",
                "id": best_mem["id"],
                "prev_content": prev,
                "content": content,
            })
            # Supersede any other older memories colliding on the same exclusive slot
            if best_slot_ov > 0 and (update_cue or explicit_op == "UPDATE"):
                shared_slots = c_slots & _detect_exclusive_slots(prev)
                if shared_slots:
                    for extra in active:
                        if extra.get("id") == best_mem.get("id") or extra.get("deleted"):
                            continue
                        if _detect_exclusive_slots(extra.get("content", "")) & shared_slots:
                            extra["deleted"] = True
                            extra["deleted_at"] = cur_now
                            extra["updated_at"] = cur_now
                            extra["superseded_by"] = best_mem["id"]
                            extra["entities"] = []
                            store["history"].append({
                                "ts": cur_now,
                                "op": "DELETE",
                                "id": extra["id"],
                                "content": extra.get("content", ""),
                                "reason": "superseded",
                            })
            stats["updated"] += 1
            stats["ops"].append({"op": "UPDATE", "id": best_mem["id"]})
            continue

        next_id = int(store.get("next_id") or 1)
        mem_id = f"mem-{next_id}"
        store["next_id"] = next_id + 1
        rec = {
            "id": mem_id,
            "user_id": user_id,
            "content": content,
            "category": cat,
            "importance": imp,
            "entities": sorted(c_ents)[:12],
            "source": item_src,
            "ref": item_ref,
            "created_at": cur_now,
            "updated_at": cur_now,
            "expires_at": _infer_expires_at(content, cat, cur_now),
            "access_count": 1,
            "deleted": False,
        }
        memories.append(rec)
        store["history"].append({
            "ts": cur_now,
            "op": "ADD",
            "id": mem_id,
            "content": content,
        })
        stats["added"] += 1
        stats["ops"].append({"op": "ADD", "id": mem_id})

    return stats


def ingest_memory_ops(state_dir, ops, user_id="owner", source="wechat", ref="",
                      now=None):
    """Apply Mem0-style ADD/UPDATE/DELETE/NOOP consolidation safely under lock."""
    cur_now = int(time.time()) if now is None else int(now)
    with memory_lock(state_dir):
        store = _load_store_locked(state_dir, now=cur_now)
        res = _ingest_locked(
            store, ops, user_id=user_id, source=source, ref=ref, now=cur_now
        )
        _save_store_locked(state_dir, store)

    if get_memory_engine() == "mem0":
        _Mem0Adapter.best_effort_sync(ops, user_id=user_id)
    return res


def delete_memory(state_dir, mem_id, user_id=None, now=None):
    """Soft-delete one memory by ID with cascading entity unlink."""
    cur_now = int(time.time()) if now is None else int(now)
    with memory_lock(state_dir):
        store = _load_store_locked(state_dir, now=cur_now)
        for m in store["memories"]:
            if m.get("deleted"):
                continue
            if m.get("id") != mem_id:
                continue
            if user_id and m.get("user_id") != user_id:
                continue
            m["deleted"] = True
            m["deleted_at"] = cur_now
            m["updated_at"] = cur_now
            m["entities"] = []
            store["history"].append({
                "ts": cur_now,
                "op": "DELETE",
                "id": m["id"],
                "content": m.get("content", ""),
            })
            _save_store_locked(state_dir, store)
            return {"ok": True, "deleted": True, "id": mem_id}
    return {"ok": False, "deleted": False, "id": mem_id, "reason": "not_found"}


def list_memories(state_dir, user_id="owner", limit=20, include_deleted=False,
                  now=None):
    cur_now = int(time.time()) if now is None else int(now)
    with memory_lock(state_dir):
        store = _load_store_locked(state_dir, now=cur_now)
    rows = [
        m for m in store.get("memories", [])
        if (include_deleted or _is_active(m, cur_now))
        and (not user_id or m.get("user_id") == user_id)
    ]
    rows.sort(
        key=lambda m: (int(m.get("updated_at") or 0), float(m.get("importance") or 0)),
        reverse=True,
    )
    return rows[:max(1, int(limit))]


def _recency_importance(mem, cur_now):
    imp = float(mem.get("importance") or 0.7)
    updated = int(mem.get("updated_at") or cur_now)
    age_days = max(0.0, (cur_now - updated) / 86400.0)
    rec = math.exp(-age_days / 30.0)
    return 0.6 * imp + 0.4 * rec


def _score_memories_bm25(active, query, cur_now):
    q_tokens = tokenize(query)
    q_set = set(q_tokens)
    q_ents = set(extract_entities(query))
    q_syns = _expand_synonym_tags(query)
    if not active:
        return []

    doc_tokens = []
    df = Counter()
    total_len = 0
    for m in active:
        toks = tokenize(m.get("content", "")) + [e.lower() for e in (m.get("entities") or [])]
        doc_tokens.append(toks)
        total_len += len(toks)
        for t in set(toks):
            df[t] += 1

    n_docs = len(active)
    avgdl = max(1.0, total_len / float(n_docs))
    k1 = 1.5
    b = 0.75

    scored = []
    for m, toks in zip(active, doc_tokens):
        tf = Counter(toks)
        dl = max(1, len(toks))
        bm25 = 0.0
        matched_terms = 0
        for qt in q_set:
            if qt not in tf:
                continue
            matched_terms += 1
            f_qt = tf[qt]
            idf = math.log((n_docs - df[qt] + 0.5) / (df[qt] + 0.5) + 1.0)
            bm25 += idf * (f_qt * (k1 + 1.0)) / (f_qt + k1 * (1.0 - b + b * dl / avgdl))

        coverage = (matched_terms / float(len(q_set))) if q_set else 0.0
        m_ents = set(m.get("entities") or [])
        ent_score = (len(q_ents & m_ents) / float(len(q_ents))) if (q_ents and m_ents) else 0.0
        m_syns = _expand_synonym_tags(m.get("content", ""))
        syn_hits = len(q_syns & m_syns)

        # Strict precision gate: reject zero or weak incidental matches so
        # unrelated queries (e.g. "量子计算机") never hallucinate high scores.
        passes_gate = (
            ent_score >= 0.30
            or syn_hits >= 1
            or (
                bm25 > 0.0
                and (
                    matched_terms >= 2
                    or coverage >= 0.50
                    or (bm25 >= 0.65 and coverage >= 0.25)
                )
            )
        )
        if not passes_gate:
            continue

        bm_sat = (bm25 / (bm25 + 1.5)) if bm25 > 0.0 else 0.0
        lex_score = (0.65 * bm_sat + 0.35 * coverage) if matched_terms > 0 else 0.0
        sem_signal = max(ent_score, 0.72 if syn_hits >= 1 else 0.0)
        rec_imp = _recency_importance(m, cur_now)
        total = 0.55 * lex_score + 0.30 * sem_signal + 0.15 * rec_imp
        if total < 0.22:
            continue
        scored.append((total, bm25, m))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return scored


def search_memories(state_dir, query, user_id="owner", top_k=None, now=None):
    """Precision-gated hybrid search (BM25 + CN synonyms + entity + recency).

    Non-empty queries with no relevant hits return `[]` instead of fabricating
    high-scoring unrelated results.
    """
    cur_now = int(time.time()) if now is None else int(now)
    k = get_memory_top_k() if top_k is None else max(1, int(top_k))
    with memory_lock(state_dir):
        store = _load_store_locked(state_dir, now=cur_now)
    active = [
        m for m in store.get("memories", [])
        if _is_active(m, cur_now) and (not user_id or m.get("user_id") == user_id)
    ]
    if not active:
        return []

    q_clean = str(query or "").strip()
    results = []
    if q_clean:
        hits = _score_memories_bm25(active, q_clean, cur_now)
        for score, _rb, m in hits[:k]:
            results.append({
                "id": m["id"],
                "content": m["content"],
                "category": m.get("category", "fact"),
                "importance": m.get("importance", 0.7),
                "entities": m.get("entities", []),
                "score": round(score, 4),
                "updated_at": m.get("updated_at", 0),
                "match_type": "hybrid",
            })
    else:
        ranked = sorted(
            active,
            key=lambda m: (_recency_importance(m, cur_now), int(m.get("updated_at") or 0)),
            reverse=True,
        )
        for m in ranked[:k]:
            results.append({
                "id": m["id"],
                "content": m["content"],
                "category": m.get("category", "fact"),
                "importance": m.get("importance", 0.7),
                "entities": m.get("entities", []),
                "score": round(_recency_importance(m, cur_now), 4),
                "updated_at": m.get("updated_at", 0),
                "match_type": "listing",
            })

    if get_memory_engine() == "mem0" and q_clean:
        extra = _Mem0Adapter.best_effort_search(q_clean, user_id=user_id, top_k=k)
        seen_text = {r["content"].lower() for r in results}
        for row in extra:
            txt = row.get("content", "").strip()
            if txt and txt.lower() not in seen_text and not contains_secret(txt):
                seen_text.add(txt.lower())
                results.append(row)
        results = results[:k]
    return results


def load_summary(state_dir):
    with memory_lock(state_dir):
        path = os.path.join(state_dir, MEMORY_SUMMARY_NAME)
        data, corrupt = _read_json_or_quarantine(path, _default_summary())
        if corrupt:
            _atomic_json_write(path, data)
        return data


def _strip_chatlog_prefix(line):
    return _CHATLOG_PREFIX_RE.sub("", line.strip())


def _compact_locked(store, summary_state, ddir, user_id="owner", force=False, now=None):
    cur_now = int(time.time()) if now is None else int(now)
    chatlog_path = os.path.join(ddir, CHATLOG_NAME)
    chatlog_lines = []
    try:
        with open(chatlog_path, "r", encoding="utf-8", errors="replace") as f:
            chatlog_lines = [ln.rstrip("\r\n") for ln in f if ln.strip()]
    except OSError:
        chatlog_lines = []

    recent_keep = max(2, get_recent_turns() * 2)
    older_end = max(0, len(chatlog_lines) - recent_keep)
    cursor = int(summary_state.get("compacted_chatlog_lines") or 0)
    if cursor > len(chatlog_lines):
        cursor = 0  # chatlog rotated
    cursor = min(cursor, older_end)
    uncompacted = chatlog_lines[cursor:older_end]
    uncompacted_chars = sum(len(x) for x in uncompacted)

    # Sweep expired time-sensitive entries cleanly before checking thresholds.
    pruned = 0
    for m in store["memories"]:
        if not m.get("deleted") and m.get("user_id") == user_id and not _is_active(m, cur_now):
            m["deleted"] = True
            m["expired"] = True
            m["deleted_at"] = cur_now
            m["updated_at"] = cur_now
            m["entities"] = []
            store["history"].append({
                "ts": cur_now,
                "op": "EXPIRE",
                "id": m["id"],
                "content": m.get("content", ""),
            })
            pruned += 1

    active = [
        m for m in store["memories"]
        if _is_active(m, cur_now) and m.get("user_id") == user_id
    ]
    turns_since = int(summary_state.get("turns_since_compact") or 0)

    reason = None
    if force:
        reason = "forced"
    elif turns_since >= get_compact_every_turns():
        reason = "turn_threshold"
    elif uncompacted_chars >= get_compact_chatlog_chars():
        reason = "chatlog_chars_threshold"
    elif len(active) >= get_memory_max_active():
        reason = "active_cap_threshold"

    if reason is None:
        return {
            "compacted": False,
            "reason": "below_threshold",
            "active_memories": len(active),
            "turns_since_compact": turns_since,
            "uncompacted_chars": uncompacted_chars,
            "expired_archived": pruned,
        }

    # 1. Extract facts from uncompacted chatlog lines
    ops = []
    for raw in uncompacted:
        clean = _strip_chatlog_prefix(raw)
        is_user = "用户：" in raw[:30] or "主人：" in raw[:30] or "user:" in raw[:30].lower()
        extracted = extract_candidate_facts(clean if is_user else "", "" if is_user else clean)
        for item in extracted:
            ops.append({**item, "source": "compaction"})
    if ops:
        _ingest_locked(store, ops, user_id=user_id, source="compaction", now=cur_now)

    # 2. Dedupe near-identical active memories and enforce cap
    active = [
        m for m in store["memories"]
        if _is_active(m, cur_now) and m.get("user_id") == user_id
    ]
    max_active = get_memory_max_active()
    if len(active) > max_active:
        # Merge high-overlap duplicates first (>= 0.62)
        active.sort(
            key=lambda m: (float(m.get("importance") or 0.7), int(m.get("updated_at") or 0)),
            reverse=True,
        )
        kept = []
        for m in active:
            toks_m = set(tokenize(m.get("content", "")))
            dup = False
            for k in kept:
                if _jaccard(toks_m, set(tokenize(k.get("content", "")))) >= 0.62:
                    m["deleted"] = True
                    m["deleted_at"] = cur_now
                    m["entities"] = []
                    pruned += 1
                    dup = True
                    break
            if not dup:
                kept.append(m)

        # If still over cap, soft-prune lowest score memories
        if len(kept) > max_active:
            kept.sort(key=lambda m: _recency_importance(m, cur_now))
            excess = len(kept) - max_active
            for m in kept[:excess]:
                m["deleted"] = True
                m["deleted_at"] = cur_now
                m["entities"] = []
                store["history"].append({
                    "ts": cur_now,
                    "op": "DELETE",
                    "id": m["id"],
                    "content": m.get("content", ""),
                    "reason": "capacity_prune",
                })
                pruned += 1

    # 3. Rebuild bounded rolling summary (<= 800 chars)
    active_after = [
        m for m in store["memories"]
        if _is_active(m, cur_now) and m.get("user_id") == user_id
    ]
    active_after.sort(
        key=lambda m: (float(m.get("importance") or 0.7), int(m.get("updated_at") or 0)),
        reverse=True,
    )
    parts = []
    seen_parts = set()
    for m in active_after[:10]:
        c = m.get("content", "").strip()
        if c and c.lower() not in seen_parts and len(c) <= 120:
            seen_parts.add(c.lower())
            parts.append(c)

    # Also keep recent uncompacted topic hints (user side preferred)
    topics = list(summary_state.get("recent_topics") or [])
    for raw in uncompacted:
        if "用户：" in raw[:30] or "主人：" in raw[:30]:
            t = _strip_chatlog_prefix(raw)[:48].strip()
            if t and not contains_secret(t) and t.lower() not in _GREETING_ONLY:
                if t not in topics:
                    topics.append(t)
    topics = topics[-8:]

    if len(parts) < 4 and topics:
        for t in topics[-4:]:
            if t.lower() not in seen_parts:
                seen_parts.add(t.lower())
                parts.append(t)

    summary_text = ""
    for p in parts:
        candidate = f"{summary_text}；{p}" if summary_text else p
        if len(candidate) > 800:
            break
        summary_text = candidate

    summary_state["summary"] = summary_text
    summary_state["recent_topics"] = topics
    summary_state["compacted_chatlog_lines"] = max(cursor, older_end)
    summary_state["turns_since_compact"] = 0
    summary_state["total_compactions"] = int(summary_state.get("total_compactions") or 0) + 1
    summary_state["updated_at"] = cur_now

    return {
        "compacted": True,
        "reason": reason,
        "compacted_lines": len(uncompacted),
        "active_memories": len(active_after),
        "pruned": pruned,
        "summary_chars": len(summary_text),
    }


def compact_context(state_dir, ddir, user_id="owner", force=False, now=None):
    """Run rolling summary compaction & memory pruning if triggered (or forced)."""
    cur_now = int(time.time()) if now is None else int(now)
    with memory_lock(state_dir):
        store = _load_store_locked(state_dir, now=cur_now)
        sum_path = os.path.join(state_dir, MEMORY_SUMMARY_NAME)
        summary_state, _ = _read_json_or_quarantine(sum_path, _default_summary())
        res = _compact_locked(
            store, summary_state, ddir, user_id=user_id, force=force, now=cur_now
        )
        _save_store_locked(state_dir, store)
        _atomic_json_write(sum_path, summary_state)
    return res


def _read_shared_context(state_dir, shared_max_age_hours=6, now=None):
    cur_now = int(time.time()) if now is None else int(now)
    shared_path = os.path.join(state_dir, SHARED_CONTEXT_NAME)
    shared_text = None
    shared_status = "missing"
    raw_len = 0
    if os.path.exists(shared_path):
        try:
            with open(shared_path, "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
            raw_len = len(raw)
            updated_at = None
            for ln in raw.splitlines()[:30]:
                if ln.startswith("updated_at:"):
                    updated_at = ln.split(":", 1)[1].strip()
                    break
            if updated_at:
                ts = datetime.fromisoformat(
                    updated_at.replace("Z", "+00:00")
                ).timestamp()
                age = max(0, cur_now - int(ts))
            else:
                age = max(0, cur_now - int(os.stat(shared_path).st_mtime))
            if age <= int(shared_max_age_hours * 3600):
                shared_text = raw
                shared_status = "fresh"
            else:
                shared_status = "stale"
        except Exception:
            shared_status = "unreadable"
    return shared_path, shared_status, shared_text, raw_len


def _clip_line(line, max_chars):
    if len(line) <= max_chars:
        return line
    return line[: max(1, max_chars - 3)].rstrip() + "..."


def build_compressed_context(state_dir, ddir, query="", user_id="owner",
                             chatlog_lines=30, shared_max_age_hours=6,
                             char_budget=None, top_k=None, now=None):
    """Build strictly budgeted cold-start context for Xiaodou."""
    cur_now = int(time.time()) if now is None else int(now)
    budget = get_ctx_char_budget() if char_budget is None else max(300, int(char_budget))
    k = get_memory_top_k() if top_k is None else max(1, int(top_k))
    line_cap = get_chatlog_line_max_chars()

    chatlog_path = os.path.join(ddir, CHATLOG_NAME)
    all_lines = []
    try:
        with open(chatlog_path, "r", encoding="utf-8", errors="replace") as f:
            all_lines = [ln.rstrip("\r\n") for ln in f if ln.strip()]
    except OSError:
        all_lines = []

    raw_tail = all_lines[-max(1, int(chatlog_lines)):]
    shared_path, shared_status, shared_text, raw_shared_len = _read_shared_context(
        state_dir, shared_max_age_hours=shared_max_age_hours, now=cur_now
    )
    raw_chars = sum(len(ln) for ln in raw_tail) + (raw_shared_len if shared_status == "fresh" else 0)

    keep_lines_n = min(max(1, int(chatlog_lines)), get_recent_turns() * 2)
    recent_chatlog = [_clip_line(ln, line_cap) for ln in all_lines[-keep_lines_n:]]

    if shared_text and len(shared_text) > 1500:
        shared_text = shared_text[:1497].rstrip() + "..."

    with memory_lock(state_dir):
        store = _load_store_locked(state_dir, now=cur_now)
        sum_path = os.path.join(state_dir, MEMORY_SUMMARY_NAME)
        summary_state, _ = _read_json_or_quarantine(sum_path, _default_summary())

    active_mems = [
        m for m in store.get("memories", [])
        if _is_active(m, cur_now) and m.get("user_id") == user_id
    ]
    active_count = len(active_mems)
    rolling_summary = str(summary_state.get("summary") or "")
    mem_hits = search_memories(state_dir, query, user_id=user_id, top_k=k, now=cur_now)
    relevant_memories = [
        {
            "id": m["id"],
            "content": m["content"],
            "category": m["category"],
            "score": m["score"],
        }
        for m in mem_hits
    ]
    pinned_profile = []
    q_stripped = str(query or "").strip()
    if not relevant_memories and (not q_stripped or q_stripped.lower() in _GREETING_ONLY):
        prof = [
            m for m in active_mems
            if m.get("category") in ("profile", "preference", "decision")
        ]
        prof.sort(
            key=lambda m: (float(m.get("importance") or 0.7), int(m.get("updated_at") or 0)),
            reverse=True,
        )
        pinned_profile = [
            {"id": m["id"], "content": m["content"], "category": m.get("category", "profile")}
            for m in prof[:2]
        ]

    def _total_chars():
        return (
            len(shared_text or "")
            + len(rolling_summary)
            + sum(len(m["content"]) for m in relevant_memories)
            + sum(len(m["content"]) for m in pinned_profile)
            + sum(len(ln) for ln in recent_chatlog)
        )

    # Enforce strict character budget cleanly while keeping core recent context.
    while _total_chars() > budget:
        if pinned_profile:
            pinned_profile.pop()
        elif len(relevant_memories) > 2:
            relevant_memories.pop()
        elif len(recent_chatlog) > 2:
            recent_chatlog.pop(0)
        elif len(rolling_summary) > 200:
            rolling_summary = rolling_summary[: max(200, len(rolling_summary) - 150)].rstrip() + "..."
        elif shared_text and len(shared_text) > 400:
            shared_text = shared_text[: max(400, len(shared_text) - 200)].rstrip() + "..."
        elif relevant_memories:
            relevant_memories.pop()
        else:
            break

    compressed_chars = _total_chars()
    if raw_chars > 0:
        saved_pct = round(max(0.0, (raw_chars - compressed_chars) * 100.0 / raw_chars), 1)
    else:
        saved_pct = 0.0

    return {
        "chatlog_path": chatlog_path,
        "recent_chatlog": recent_chatlog,
        "shared_context_path": shared_path,
        "shared_context_status": shared_status,
        "shared_context": shared_text,
        "rolling_summary": rolling_summary,
        "relevant_memories": relevant_memories,
        "pinned_profile": pinned_profile,
        "compression": {
            "enabled": True,
            "engine": get_memory_engine(),
            "char_budget": budget,
            "raw_chars": raw_chars,
            "compressed_chars": compressed_chars,
            "saved_pct": saved_pct,
            "active_memories": active_count,
            "compacted_turns": int(summary_state.get("total_compactions") or 0),
            "summary_updated_at": int(summary_state.get("updated_at") or 0),
        },
    }


def reset_warm_session(state_dir, now=None):
    cur_now = int(time.time()) if now is None else int(now)
    with memory_lock(state_dir):
        _atomic_json_write(
            os.path.join(state_dir, WARM_SESSION_NAME),
            {"started_at": cur_now, "turns": 0, "chars": 0, "updated_at": cur_now},
        )


def record_warm_turn(state_dir, chars_added, pending_remaining=False, now=None):
    """Track cumulative warm-session weight and trigger context handoff cleanly."""
    cur_now = int(time.time()) if now is None else int(now)
    path = os.path.join(state_dir, WARM_SESSION_NAME)
    default = {"started_at": cur_now, "turns": 0, "chars": 0, "updated_at": cur_now}
    with memory_lock(state_dir):
        sess, _ = _read_json_or_quarantine(path, default)
        turns = int(sess.get("turns") or 0) + 1
        chars = int(sess.get("chars") or 0) + max(0, int(chars_added or 0))
        sess["turns"] = turns
        sess["chars"] = chars
        sess["updated_at"] = cur_now
        _atomic_json_write(path, sess)

    max_turns = get_warm_max_turns()
    max_chars = get_warm_max_chars()
    hard_turns = max_turns + 4
    over_budget = (turns >= max_turns) or (chars >= max_chars)

    if not over_budget:
        return {
            "turns": turns,
            "chars": chars,
            "warm_handoff": False,
            "warm_handoff_deferred": False,
            "warm_handoff_reason": None,
        }
    if pending_remaining and turns < hard_turns:
        return {
            "turns": turns,
            "chars": chars,
            "warm_handoff": False,
            "warm_handoff_deferred": True,
            "warm_handoff_reason": "deferred_for_pending",
        }
    return {
        "turns": turns,
        "chars": chars,
        "warm_handoff": True,
        "warm_handoff_deferred": False,
        "warm_handoff_reason": "context_budget_reached",
    }


def record_turn(state_dir, ddir, user_text="", bot_text="", events=None,
                user_id="owner", source="wechat", ref="", now=None):
    """Ingest turn events + extracted facts and auto-compact when thresholds hit."""
    cur_now = int(time.time()) if now is None else int(now)
    ops = []
    for ev in events or []:
        if isinstance(ev, dict):
            ops.append(ev)
    for item in extract_candidate_facts(user_text, bot_text):
        ops.append({**item, "ref": ref, "source": source})

    with memory_lock(state_dir):
        store = _load_store_locked(state_dir, now=cur_now)
        ingest_res = _ingest_locked(
            store, ops, user_id=user_id, source=source, ref=ref, now=cur_now
        )
        sum_path = os.path.join(state_dir, MEMORY_SUMMARY_NAME)
        summary_state, _ = _read_json_or_quarantine(sum_path, _default_summary())
        summary_state["turns_since_compact"] = int(
            summary_state.get("turns_since_compact") or 0
        ) + 1
        compact_res = _compact_locked(
            store, summary_state, ddir, user_id=user_id, force=False, now=cur_now
        )
        _save_store_locked(state_dir, store)
        _atomic_json_write(sum_path, summary_state)

    if get_memory_engine() == "mem0" and ops:
        _Mem0Adapter.best_effort_sync(ops, user_id=user_id)

    return {
        "memory": ingest_res,
        "compacted": bool(compact_res.get("compacted")),
        "compaction": compact_res,
    }


def get_memory_stats(state_dir, ddir, user_id="owner"):
    with memory_lock(state_dir):
        store = _load_store_locked(state_dir)
        sum_path = os.path.join(state_dir, MEMORY_SUMMARY_NAME)
        summary_state, _ = _read_json_or_quarantine(sum_path, _default_summary())
        warm_path = os.path.join(state_dir, WARM_SESSION_NAME)
        warm_sess, _ = _read_json_or_quarantine(
            warm_path, {"started_at": 0, "turns": 0, "chars": 0}
        )

    cur_now = int(time.time())
    mems = store.get("memories", [])
    active = [
        m for m in mems
        if _is_active(m, cur_now) and (not user_id or m.get("user_id") == user_id)
    ]
    deleted_cnt = sum(1 for m in mems if m.get("deleted"))
    chatlog_lines = 0
    chatlog_chars = 0
    try:
        with open(os.path.join(ddir, CHATLOG_NAME), "r", encoding="utf-8",
                  errors="replace") as f:
            lines = [ln for ln in f if ln.strip()]
            chatlog_lines = len(lines)
            chatlog_chars = sum(len(ln) for ln in lines)
    except OSError:
        pass

    return {
        "enabled": is_memory_enabled(),
        "engine": get_memory_engine(),
        "active_memories": len(active),
        "deleted_memories": deleted_cnt,
        "history_entries": len(store.get("history", [])),
        "summary_chars": len(summary_state.get("summary") or ""),
        "turns_since_compact": int(summary_state.get("turns_since_compact") or 0),
        "total_compactions": int(summary_state.get("total_compactions") or 0),
        "compacted_chatlog_lines": int(summary_state.get("compacted_chatlog_lines") or 0),
        "chatlog_lines": chatlog_lines,
        "chatlog_chars": chatlog_chars,
        "warm_session_turns": int(warm_sess.get("turns") or 0),
        "warm_session_chars": int(warm_sess.get("chars") or 0),
        "char_budget": get_ctx_char_budget(),
    }


class _Mem0Adapter:
    """Optional lazy bridge to official `mem0ai` SDK; never raises."""

    _client = None
    _init_attempted = False

    @classmethod
    def _get_client(cls):
        if cls._init_attempted:
            return cls._client
        cls._init_attempted = True
        try:
            import mem0  # type: ignore
        except Exception:
            cls._client = None
            return None
        try:
            api_key = os.environ.get("MEM0_API_KEY", "").strip()
            if api_key and hasattr(mem0, "MemoryClient"):
                cls._client = mem0.MemoryClient(api_key=api_key)
                return cls._client
            if os.environ.get("OPENAI_API_KEY", "").strip() and hasattr(mem0, "Memory"):
                cls._client = mem0.Memory()
                return cls._client
        except Exception:
            cls._client = None
        return None

    @classmethod
    def best_effort_sync(cls, ops, user_id="owner"):
        client = cls._get_client()
        if client is None:
            return False
        texts = [
            str(op.get("content") or "").strip()
            for op in ops or []
            if isinstance(op, dict)
            and str(op.get("op") or "ADD").upper() != "DELETE"
            and str(op.get("content") or "").strip()
            and not contains_secret(op.get("content"))
        ]
        if not texts:
            return False
        try:
            messages = [{"role": "user", "content": "\n".join(texts)}]
            client.add(messages, user_id=user_id)
            return True
        except Exception:
            return False

    @classmethod
    def best_effort_search(cls, query, user_id="owner", top_k=5):
        client = cls._get_client()
        if client is None:
            return []
        try:
            raw = client.search(query, user_id=user_id, limit=top_k)
        except Exception:
            return []
        items = raw.get("results", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        out = []
        for idx, item in enumerate(items[:top_k]):
            if not isinstance(item, dict):
                continue
            txt = str(item.get("memory") or item.get("text") or "").strip()
            if not txt:
                continue
            out.append({
                "id": str(item.get("id") or f"mem0-{idx}"),
                "content": txt[:240],
                "category": "mem0",
                "importance": 0.8,
                "entities": [],
                "score": round(float(item.get("score") or 0.7), 4),
                "updated_at": int(time.time()),
                "match_type": "mem0",
            })
        return out
