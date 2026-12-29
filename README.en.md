# wechat-xiaodou-bridge

[![CI](https://github.com/huangjingquan20/wechat-xiaodou-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/huangjingquan20/wechat-xiaodou-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

[中文](README.md) | [English](README.en.md)

**Connect ByteDance Xiaodou (cloud-computer Personal AI Agent) to WeChat in one sentence.**

Built on Tencent's official **iLink / ClawBot** protocol (`ilinkai.weixin.qq.com`) and adapted from [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge) specifically for Xiaodou's Ubuntu cloud-computer runtime.

<p align="center">
  <img src="docs/demo-chat-1.jpg" width="320" alt="Xiaodou AI bot in WeChat chat list" />
  &nbsp;&nbsp;&nbsp;&nbsp;
  <img src="docs/demo-chat-2.jpg" width="320" alt="Multi-image understanding and natural reply in WeChat" />
</p>

## Quick Start (One Sentence to Xiaodou)

Send this message to your Xiaodou assistant:

```text
帮我根据 https://github.com/huangjingquan20/wechat-xiaodou-bridge 把微信接入你
```

Xiaodou follows [`AGENTS.md`](AGENTS.md) end-to-end:
1. Clones this repository to persistent storage (`/home/user/wechat-xiaodou-bridge`) and runs `examples/xiaodou/xiaodou-setup.sh`.
2. Runs non-blocking `examples/xiaodou/xiaodou-onboard.sh start`, renders a local `qrcode.png`, and shows it to you in chat.
3. You scan the QR code in WeChat, send one message to the bot to bind as Owner, and reply "好了" — `xiaodou-onboard` clears any pre-scan token expiry flags, auto-starts the resident receiver (`daemon.py --queue-only`), and Xiaodou sets up the hourly read-only Monitor (`poll_interval_secs=3600` — wakes immediately on unread messages with 0 idle token cost), 4 staggered 1-hour daytime baton-relay Crons (`0/15/30/45 0,7-23 * * *` under `Asia/Shanghai`, or `0-16,23` under `UTC`) running segmented `240s` `continue_check` loops (up to `1500s` per shift) with smooth handoff using Linux file notifications during active waits with a 0.5-second polling fallback, followed by 50-minute segmented warm-wait, plus a silent daily `04:00` memory review Cron (`0 4 * * *` / `0 20 * * *` UTC, archiving chatlog/media on the 1st), plus an hourly 23-hour window keepalive Cron (`7 * * * *`) as a fallback for the resident reminder worker.

## Architecture Highlights (Adapted to `minExecInterval=3600s`)

- **Platform-verified scheduling & timezone awareness**: Both Cron and Monitor on Xiaodou enforce a hard `minExecInterval=3600s` (1 hour); Cron receipts inject `Asia/Shanghai` (use `0,7-23` for 07:00–01:00 Beijing time, or `0-16,23` if `UTC`).
- **Resident queue-only receiver (`daemon.py --queue-only`)**: persists inbound owner messages in `< 1s` under `state/ilink-queue.lock`, lights WeChat's "typing..." indicator immediately, and uses two-phase commit (`ilink-commit-pending.json`) so no message is silently lost.
- **Event-driven baton-relay wake + 50-minute segmented warm replies**: `examples/xiaodou/xiaodou-check.sh` runs segmented `240s` (`< 300s` Bash cap) loops via `continue_check` + `--continue` (`ILINK_CRON_RELAY_TOTAL=1500`, absorbing up to ~10 minutes of platform jitter) and yields gracefully in `< 1s` (`handed_off`) when the next 15-min Cron arrives, with Linux inotify enabled by default (`ILINK_QUEUE_NOTIFY=0` restores polling). Platform scheduling can still leave gaps between calls. After each reply, `examples/xiaodou/xiaodou-warm-wait.sh` keeps the turn hot for **50 minutes** (`ILINK_WARM_IDLE=3000`, `ILINK_WARM_TOTAL=0` so only the 50-min idle timeout or 30,000-char `warm_handoff` ends a warm session, segmented into `200s` calls via `CONTINUE_WAIT` + `--continue`) for ~5–15s follow-up replies.
- **Zero-cost hourly watchdog (`examples/xiaodou/xiaodou-monitor.sh`)**: strictly read-only, wakes immediately on unread messages (`ILINK_MONITOR_PENDING_STALE_SECS=0`) and stays `decision=silent` (0 token cost) when idle.
- **Optional 24/7 3–8s LLM mode (`XIAODOU_RECEIVER_MODE=llm`)**: set `XIAODOU_RECEIVER_MODE=llm` + `LLM_API_KEY` in `.env.xiaodou` to reply immediately via any OpenAI-compatible API while still syncing exchanges to `chatlog.md` and staying monitored by the 1h watchdog.
- **Scheduled & proactive WeChat delivery**: `examples/xiaodou/xiaodou-push.sh` pushes dynamic Cron summaries (daily news, briefings) directly to the bound Owner and appends to `chatlog.md`, while `xiaodou_queue.py schedule` (`--in` / `--at` / `--daily`) stores fixed reminders in `state/ilink-scheduled.json` dispatched every ~5s by resident `daemon.py` (bypassing the 1-hour platform Cron floor for minute-level reminders).
- **Window reminder** The daemon checks every 30 seconds and reminds each owner once after 22h30 of silence. A new inbound message resets the timer. The local cutoff is 23h based on observed delivery. The hourly fallback (`examples/xiaodou/xiaodou-window-nudge.sh`, `7 * * * *`) can send earlier if the worker is unavailable. Both paths share a lock and allow up to three attempts at least five minutes apart before cutoff.
- **Built-in Mem0-inspired context compression (`examples/xiaodou/xiaodou_memory.py`)**: zero-dependency out of the box (`XIAODOU_MEMORY_ENGINE=builtin`, with optional `mem0` SDK opt-in). Automatically performs secret-filtered fact extraction, `ADD`/`UPDATE`/`DELETE`/`NOOP` consolidation, hybrid BM25 + entity + recency retrieval under a `3200`-char cold-start budget, emergency safety-cap compaction (at `30,000` uncompacted chars / `80` active memories; `ILINK_COMPACT_EVERY_TURNS=0`), warm-session context handoff (`warm_handoff` unlimited turns, capped at `30,000` chars), daily silent `04:00` LLM semantic review (`memory review-pending` + `compact --force --summary-stdin`), and compact windowing (`LLM_RECENT_MSGS=6`) in `--llm` mode.
- **Standalone modes preserved**: `daemon.py --echo`, `daemon.py --llm`, and `examples/muse-hook/` remain intact and tested.

See [`AGENTS.md`](AGENTS.md) and [`examples/xiaodou/README.md`](examples/xiaodou/README.md) for the full Chinese deployment contract and tuning guide.

## Context, memory and reply timing

The 50-minute idle window is a target. The cloud test covered 15 separate 180-second calls. With an existing installation, refresh the Monitor and Cron prompts from AGENTS.md; the upgrade helper only updates local files and restarts an already running receiver. It does not edit platform tasks.

The default setup needs no additional API key or model download. Cold starts and direct LLM replies use up to 300 characters of history and memory for greetings, 1,000 for casual chat, 2,000 for recall and 3,200 for complex tasks. The current message is outside this budget. Cold starts discard older chat lines before trimming the rolling summary and preserve a prefix of fresh shared context even under tight budgets.

Retrieval combines BM25, entities and recency with sparse Chinese concept vectors. An optional local Chinese sentence encoder requires `sentence-transformers` and a trusted model directory. If loading or validation fails, the built-in retrieval still works.

Optional overrides in `.env.xiaodou` use these defaults.

```bash
ILINK_DYNAMIC_CONTEXT=1       # 0 uses the fixed ILINK_CTX_CHAR_BUDGET ceiling
ILINK_SEMANTIC_SEARCH=1       # 0 disables both vector methods
ILINK_EMBEDDING_MODEL_DIR=""  # Empty uses built-in concept vectors only
ILINK_LATENCY_ENABLED=1       # 0 stops recording new timing samples
```

`examples/xiaodou/xiaodou_latency.py` keeps up to 500 local samples without message content, account IDs or tokens. If the module is missing, the queue can still claim and send replies. Run these commands from the repository root to see mean, P50 and P95 durations in milliseconds for successful first text replies. Omit `--mode` to include all modes, or choose `cold`, `warm` or `llm`.

```bash
source examples/xiaodou/env.sh
python3 examples/xiaodou/xiaodou_queue.py latency --mode cold --limit 100
```

## Verified Media & Protocol Notes

- **Images**: supported (`send-image` / `proactive-image`).
- **Audio / Voice**: Tencent's iLink channel silently drops outbound native SILK voice bubbles (`send-voice` / `proactive-voice` — never shown on the client), but sending `.mp3` audio files via `send-file` / `proactive-file` / `xiaodou-push.sh --file` plays normally in WeChat (as an audio file card). Name the `.mp3` concisely in Chinese summarizing its content and omit AI-generated intro disclaimers at the start.
- **Video**: supports sending video files up to **256 KB** (`send-video` / `proactive-video`).

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Credits & License

- Adapted from [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge) under the MIT License.
- Built-in context compression and long-term memory design inspired by [mem0ai/mem0](https://github.com/mem0ai/mem0).
