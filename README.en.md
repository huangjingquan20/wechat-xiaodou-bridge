# wechat-xiaodou-bridge

[![CI](https://github.com/huangjingquan20/wechat-xiaodou-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/huangjingquan20/wechat-xiaodou-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

[中文](README.md) | [English](README.en.md)

**Connect ByteDance Xiaodou (cloud-computer Personal AI Agent) to WeChat in one sentence.**

Built on Tencent's official **iLink / ClawBot** protocol (`ilinkai.weixin.qq.com`) and adapted from [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge) specifically for Xiaodou's Ubuntu cloud-computer runtime.

## Quick Start (One Sentence to Xiaodou)

Send this message to your Xiaodou assistant:

```text
帮我根据 https://github.com/huangjingquan20/wechat-xiaodou-bridge 把微信接入你
```

Xiaodou follows [`AGENTS.md`](AGENTS.md) end-to-end:
1. Clones this repository to persistent storage (`/home/user/wechat-xiaodou-bridge`) and runs `examples/xiaodou/xiaodou-setup.sh`.
2. Runs non-blocking `examples/xiaodou/xiaodou-onboard.sh start`, renders a local `qrcode.png`, and shows it to you in chat.
3. You scan the QR code in WeChat, send one message to the bot to bind as Owner, and reply "好了" — Xiaodou automatically starts the resident receiver (`daemon.py --queue-only`), sets up the hourly read-only Monitor (`poll_interval_secs=3600` — wakes immediately on unread messages with 0 idle token cost), and progressively configures staggered 1-hour daytime relay Crons (`0/5/10/.../55 0,7-23 * * *` under `Asia/Shanghai`, or `0-17,23` under `UTC`) with 240s relay checks and 10-minute segmented warm-wait.

## Architecture Highlights (Adapted to `minExecInterval=3600s`)

- **Platform-verified scheduling & timezone awareness**: Both Cron and Monitor on Xiaodou enforce a hard `minExecInterval=3600s` (1 hour); Cron receipts inject `Asia/Shanghai` (use `0,7-23` for 07:00–01:00 Beijing time, or `0-17,23` if `UTC`).
- **Resident queue-only receiver (`daemon.py --queue-only`)**: persists inbound owner messages in `< 1s` under `state/ilink-queue.lock`, lights WeChat's "typing..." indicator immediately, and uses two-phase commit (`ilink-commit-pending.json`) so no message is silently lost.
- **10–30s relay cold-start + 10-minute segmented warm replies**: `examples/xiaodou/xiaodou-check.sh` relays in the foreground for `240s` (`< 300s` Bash cap) inside staggered 1-hour Cron slots so most daytime messages wake Xiaodou within seconds of arrival. After each reply, `examples/xiaodou/xiaodou-warm-wait.sh` keeps the turn hot for **10 minutes** (`ILINK_WARM_IDLE=600`, segmented into `200s` calls via `CONTINUE_WAIT` + `--continue`) for ~5–15s follow-up replies.
- **Zero-cost hourly watchdog (`examples/xiaodou/xiaodou-monitor.sh`)**: strictly read-only, wakes immediately on unread messages (`ILINK_MONITOR_PENDING_STALE_SECS=0`) and stays `decision=silent` (0 token cost) when idle.
- **Optional 24/7 3–8s LLM mode (`XIAODOU_RECEIVER_MODE=llm`)**: set `XIAODOU_RECEIVER_MODE=llm` + `LLM_API_KEY` in `.env.xiaodou` to reply immediately via any OpenAI-compatible API while still syncing exchanges to `chatlog.md` and staying monitored by the 1h watchdog.
- **Built-in Mem0-inspired context compression (`examples/xiaodou/xiaodou_memory.py`)**: zero-dependency out of the box (`XIAODOU_MEMORY_ENGINE=builtin`, with optional `mem0` SDK opt-in). Automatically performs secret-filtered fact extraction, `ADD`/`UPDATE`/`DELETE`/`NOOP` consolidation, hybrid BM25 + entity + recency retrieval under a `3200`-char cold-start budget, rolling summary compaction (at `8` turns / `4000` uncompacted chars / `80` active memories), warm-session context handoff (`warm_handoff`), and compact windowing (`LLM_RECENT_MSGS=6`) in `--llm` mode.
- **Standalone modes preserved**: `daemon.py --echo`, `daemon.py --llm`, and `examples/muse-hook/` remain intact and tested.

See [`AGENTS.md`](AGENTS.md) and [`examples/xiaodou/README.md`](examples/xiaodou/README.md) for the full Chinese deployment contract and tuning guide.

## Verified Media & Protocol Notes

- **Images**: supported (`send-image` / `proactive-image`).
- **Audio / Voice**: Tencent's iLink channel silently drops outbound voice messages (`send-voice`), but sending `.mp3` audio files via `send-file` / `proactive-file` plays normally in WeChat.
- **Video**: supports sending video files up to **256 KB** (`send-video` / `proactive-video`).

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Credits & License

Adapted from [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge) under the MIT License.
