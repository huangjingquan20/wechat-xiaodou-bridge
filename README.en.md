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
3. You scan the QR code in WeChat, send one message to the bot to bind as Owner, and reply "好了" — Xiaodou automatically starts the resident receiver (`daemon.py --queue-only`), sets up the hourly read-only Monitor (`poll_interval_secs=3600` — wakes immediately on unread messages with 0 idle token cost), and optionally adds staggered hourly daytime Crons (`0/15/30/45 0-17,23 * * *` UTC).

## Architecture Highlights (Adapted to `minExecInterval=3600s`)

- **Platform-verified scheduling**: Both Cron and Monitor on Xiaodou enforce a hard `minExecInterval=3600s` (1 hour) and run in UTC.
- **Resident queue-only receiver (`daemon.py --queue-only`)**: persists inbound owner messages in `< 1s` under `state/ilink-queue.lock`, lights WeChat's "typing..." indicator immediately, and uses two-phase commit (`ilink-commit-pending.json`) so no message is silently lost.
- **Immediate wake + ~5–15s warm replies**: `examples/xiaodou/xiaodou-monitor.sh` wakes immediately whenever unread messages exist (`pending_messages`, with `ILINK_MONITOR_PENDING_STALE_SECS=0` by default) while costing zero tokens when idle (`decision=silent`). Once woken, `examples/xiaodou/xiaodou-warm-wait.sh` keeps the session hot (1s poll, 210s single-call cap safely below Xiaodou's 300s Bash timeout) for ~5–15s follow-up replies.
- **Optional 24/7 3–8s LLM mode (`XIAODOU_RECEIVER_MODE=llm`)**: set `XIAODOU_RECEIVER_MODE=llm` + `LLM_API_KEY` in `.env.xiaodou` to reply immediately via any OpenAI-compatible API while still syncing exchanges to `chatlog.md` and staying monitored by the 1h watchdog.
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
