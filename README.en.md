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
3. You scan the QR code in WeChat, send one message to the bot to bind as Owner, and reply "好了" — Xiaodou automatically starts the resident receiver (`daemon.py --queue-only`), configures the daytime 1-minute Cron (`* 0,7-23 * * *`) with 45s micro-wait + 1s warm-wait, and sets up the hourly read-only Monitor (`poll_interval_secs=3600`).

## Architecture Highlights

- **Resident queue-only receiver (`daemon.py --queue-only`)**: persists inbound owner messages in `< 1s` under `state/ilink-queue.lock`, lights WeChat's "typing..." indicator immediately, and uses two-phase commit (`ilink-commit-pending.json`) so no message is silently lost.
- **Fast replies (~10–15s cold, ~5–15s warm)**: `examples/xiaodou/xiaodou-check.sh` micro-waits up to 45s inside each 1-minute Cron turn (guarded by `ilink-cron-wait.lock` to prevent overlap), atomically claims + loads cold-start context in one step, and hands off to `examples/xiaodou/xiaodou-warm-wait.sh` (1s poll, 210s hard single-call cap safely below Xiaodou's 300s Bash tool timeout).
- **Zero-cost hourly watchdog (`examples/xiaodou/xiaodou-monitor.sh`)**: strictly read-only, spawns no resident children, outputs `decision=silent` when healthy and `decision=wake` to self-heal if the container restarts or the login token expires.
- **Standalone modes preserved**: `daemon.py --echo`, `daemon.py --llm`, and `examples/muse-hook/` remain intact and tested.

See [`AGENTS.md`](AGENTS.md) and [`examples/xiaodou/README.md`](examples/xiaodou/README.md) for the full Chinese deployment contract and tuning guide.

## Verified Media & Protocol Notes

- **Images**: supported (`send-image` / `proactive-image`).
- **Audio / Voice**: Tencent's iLink channel silently drops outbound voice messages (`send-voice`), but sending `.mp3` audio files via `send-file` / `proactive-file` plays normally in WeChat.
- **Video**: supports sending video files up to **256 KB** (`send-video` / `proactive-video`).
- **Login lifetime**: `bot_token` is issued by Tencent's iLink server without a silent refresh endpoint; once it truly expires after the 1-hour `-14` backoff window, a quick QR re-scan (`xiaodou-onboard.sh start --force`) is required.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Credits & License

Adapted from [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge) under the MIT License.
