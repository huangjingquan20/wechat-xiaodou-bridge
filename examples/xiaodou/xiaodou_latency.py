"""Bounded, local reply timings. No user, message, token or request fields."""
import json
import math
import os
import time

try:
    import fcntl
except ImportError:
    fcntl = None

NAME = "reply-latency.json"
STAGES = ("queue", "merge", "context", "processing", "model", "send", "total")


def now_ms():
    return time.time_ns() // 1_000_000


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
    except (OSError, ValueError):
        pass
    return []


def record(state_dir, mode, ok, **durations):
    """Telemetry must never change delivery, even if storage is unavailable."""
    if os.getenv("ILINK_LATENCY_ENABLED", "1") == "0":
        return
    try:
        row = {"at": int(time.time()), "mode": mode, "ok": bool(ok)}
        for key in STAGES:
            value = durations.get(key)
            if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
                row[key] = round(value, 2)
        os.makedirs(state_dir, exist_ok=True)
        path = os.path.join(state_dir, NAME)
        with open(path + ".lock", "a") as lock:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rows = _read(path)[-499:] + [row]
            tmp = path + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rows, f, separators=(",", ":"))
            os.replace(tmp, path)
    except (OSError, ValueError, TypeError):
        pass


def report(state_dir, limit=100, mode=None):
    rows = _read(os.path.join(state_dir, NAME))
    rows = [r for r in rows if not mode or r.get("mode") == mode][-max(1, limit):]
    success = [r for r in rows if r.get("ok") is True]
    stats = {}
    for key in STAGES:
        values = sorted(r[key] for r in success if isinstance(r.get(key), (int, float)))
        if values:
            stats[key] = {"n": len(values), "p50": values[(len(values)-1)//2],
                          "p95": values[math.ceil(len(values)*0.95)-1],
                          "mean": round(sum(values)/len(values), 2)}
    stages = [k for k in stats if k != "total"]
    slowest = max(stages, key=lambda k: stats[k]["mean"], default=None)
    hints = {
        "queue": "检查收信心跳、Cron 时区和热态接力间隔",
        "merge": "检查连发合并窗口和前序用户处理耗时",
        "context": "比较本地模型加载时间和上下文预算",
        "model": "检查模型服务响应时间和网络",
        "processing": "检查思考、工具调用和发前复查耗时",
        "send": "检查微信发送接口和网络",
    }
    diagnosis = hints.get(slowest, "暂无成功样本")
    if 0 < len(success) < 5:
        diagnosis = "成功样本少于 5 条，仅供参考。" + diagnosis
    if len(rows) > len(success):
        diagnosis = "存在失败记录，请先检查发送或模型错误。" + diagnosis
    return {"samples": len(rows), "failed": len(rows)-len(success),
            "diagnosis": diagnosis,
            "mode": mode or "all", "ms": stats, "slowest_by_mean": slowest}
