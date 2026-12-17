# wechat-xiaodou-bridge

[![CI](https://github.com/huangjingquan20/wechat-xiaodou-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/huangjingquan20/wechat-xiaodou-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

[中文](README.md) | [English](README.en.md)

**一句话把字节跳动「小豆」（云电脑个人 AI 助理本体）接进微信。**

基于腾讯官方 **iLink / ClawBot 协议**（`ilinkai.weixin.qq.com`），扫码授权后，你可以直接在微信里和 **小豆本体** 实时聊天（保留小豆自己的记忆、联网与工具能力），小豆也能主动给你发微信提醒，实现小豆 App + 微信双通道。

---

## 一句话快速接入（用户只需扫码）

直接把下面这句话发给你的 **小豆**：

```text
帮我根据 https://github.com/huangjingquan20/wechat-xiaodou-bridge 把微信接入你
```

接下来全程由小豆自动完成（遵循根目录 [`AGENTS.md`](AGENTS.md) 契约）：

1. **自动拉取与初始化**：小豆自动把仓库克隆到持久化盘 `/home/user/wechat-xiaodou-bridge`，安装依赖并完成预检；
2. **发二维码给你扫码**：小豆通过非阻塞引导脚本生成本地二维码图片发到聊天里（绝不卡死超时），你用手机微信扫一扫并点确认，顺手给机器人发任意一条消息（收到 4 条欢迎消息即绑定 Owner）；
3. **自动上线**：你回小豆一句「好了」，小豆自动拉起常驻收信引擎、配置 `07:00–01:00` 高频 Cron 与全天 1 小时静默保活 Monitor，直接开聊！

> **如果你之前在小豆云电脑里已经扫码绑定过旧版桥接**：在仓库根目录放一个 `.env.xiaodou` 指向原来的 `ILINK_DATA_DIR`（含 `session.json` 和 `owner.json`），`xiaodou-onboard.sh` 会自动识别已有登录态，**免重扫、免重绑**直接升级。

---

## 为什么这套改造能把小豆回复压到 ~10–15 秒？

小豆云电脑（Ubuntu 22.04 容器）没有 `systemd` 和 5 秒原生 Hook，`Monitor` 最短硬限制 1 小时（3600s），`Cron` 最短 1 分钟，单次 Bash 调用上限 300 秒。如果直接拿普通 Cron 轮询，冷启动平均要等 40–70 秒。

本项目通过 **三层协同架构** 在完全遵守小豆平台边界的前提下，实现接近即时的微信回复体验：

```text
微信消息 ──> 腾讯 iLink ──getupdates 长轮询──> daemon.py --queue-only（setsid 后台常驻）
                                                  │ <1s 原子落盘 + 立刻点亮“正在输入...”
                                                  ▼
                                        state/ilink-pending.json（/home/user 持久化盘）
                                                  │
        ┌─────────────────────────────────────────┴────────────────────────────────┐
        ▼ 白天 07:00–01:00（每 1 分钟 Cron）                                        ▼ 全天 24h（每 1 小时 Monitor）
  examples/xiaodou/xiaodou-check.sh                                        examples/xiaodou/xiaodou-monitor.sh
   · 自动保活收信进程（容器重启自动 setsid 拉起）                             · 严格只读、不留后台子进程
   · 有热态 Worker 时毫秒级返回 no_work                                       · 正常 decision=silent（0 消耗）
   · 空闲时微守候 45s（ilink-cron-wait.lock 防重叠）                          · 挂了/过期 decision=wake 唤醒自愈
   · 消息落地 1s 内一步原子认领 + 载入最近聊天与共享记忆
        │
        ▼
  小豆本体思考回复（发前 recheck 合并连发 -> send --key 幂等防重 -> complete 落盘记忆）
        │
        ▼
  examples/xiaodou/xiaodou-warm-wait.sh（轮询 1s、空闲 180s、单次调用硬上限 210s < 300s）
   · NEW_MESSAGES -> 跳过冷启动重读，直接认领秒回（~5–15 秒）
   · IDLE_TIMEOUT / TOTAL_CAP -> 安静退场
```

| 环节 | 普通轮询 / 未调优 | 本项目小豆适配版 |
| --- | --- | --- |
| 首次接入操作 | 手动配路径、前台 `login`/`bind` 易超时卡死 | **一句话发给小豆 → 扫一次码 + 发条微信 → 自动上线** |
| 消息落盘 & 亮起“正在输入” | 等 25s 合并或等下一轮 Cron | **`< 1` 秒**（`daemon.py --queue-only` 实时落盘 + 立刻 `typing start`） |
| 白天冷启动首条消息回复 | 平均 40–70 秒 | **约 10–15 秒**（07:00–01:00 每分钟 Cron + 45s 微守候 + 一步认领与上下文加载） |
| 连续聊天第 2、3、4 条 | 每条冷启动或 5s 轮询延迟 | **约 5–15 秒**（1s 极速热态守候 + 180s 空闲窗口 + 210s 硬封顶防 300s 超时） |
| 夜间与容器重建自愈 | 进程挂掉后失联 | **每小时 0 消耗 Monitor 巡检 + 自动拉起** |
| 微信与小豆主聊天记忆 | 互相孤立 | **`chatlog.md` + `memory-events.jsonl` + `shared-context.md` 双向互通** |

---

## 核心特性

- **官方合规协议，扫码授权**：走腾讯官方 iLink / ClawBot 协议，不逆向、不挂个人号。
- **小豆本体回复**：真正由小豆思考并调用自带工具回复，支持图片/文档（PDF、Office、代码等）真实读取与本地引用还原。
- **一键非阻塞引导**：`xiaodou-setup.sh` 自动安装依赖与预检，`xiaodou-onboard.sh` 自动落盘本地 `qrcode.png` 并在后台串联 `login → bind`，绝不阻塞小豆工具调用。
- **全套防丢防重机制**：
  - `state/ilink-driver.lock` 驱动互斥锁，杜绝多实例抢消息；
  - `state/ilink-queue.lock` 队列排他锁，收信追加与小豆 `claim` / `recheck` / 超时回收零竞态；
  - `state/ilink-cron-wait.lock` 微守候锁，防止高频 Cron 重叠堆积；
  - 两段式提交 + `state/ilink-commit-pending.json` 待补交账本（崩溃不丢游标与消息）；
  - 发送幂等键 `--key <message_id>` + `xiaodou_queue.py send` 防呆封装；
  - 队列损坏自动隔离 `.corrupt-*`；`processing` 超 10 分钟自动无损合并回 `pending` 前部重试。
- **连发消息合并**：发送前调 `xiaodou_queue.py recheck`，思考期间新到的消息自动合并，一条综合回复（或自然 2–3 短气泡）应对整批连发。
- **多模态与主动推送**：支持收发图片、文件、视频（AES-128-ECB 加密 CDN + 断点续传）、收语音自动转写、主动推送文本与媒体。
- **告警闭环**：Token 过期首次报 + 每小时复报、轮询连续失败满 10 分钟告警、恢复正常主动报平安、`TOKEN_STALE` 临时抖动不误报。
- **向后兼容**：保留 `daemon.py --echo`、`daemon.py --llm`（任意 OpenAI 兼容 API）与原 `examples/muse-hook/`。

---

## 小豆定时任务配置速查

| 任务类型 | 频率 / 参数 | 执行内容 | 作用 |
| --- | --- | --- | --- |
| **白天高频 Cron** | `* 0,7-23 * * *`（07:00–00:59 每 1 分钟） | `bash <REPO>/examples/xiaodou/xiaodou-check.sh` + 热态守候 `xiaodou-warm-wait.sh` | 10–15s 级快速回复 + 白天收信自动保活 |
| **全天保活 Monitor** | `poll_interval_secs=3600`（每 1 小时），`script_timeout_secs=60` | `bash <REPO>/examples/xiaodou/xiaodou-monitor.sh`（严格只读） | 0 空转消耗巡检收信进程、登录态与积压 |
| **月度运维 Cron**（可选） | `0 4 1 * *`（每月 1 日 04:00） | `rotate-chatlog` + `prune-media` | 归档往月聊天记录并清理过期媒体 |

---

## 常用命令速查

```bash
# 首次一键初始化与非阻塞扫码绑定
bash examples/xiaodou/xiaodou-setup.sh                # 依赖安装 + 持久化检查 + preflight
bash examples/xiaodou/xiaodou-onboard.sh start        # 生成 qrcode.png 并后台串联 login->bind
bash examples/xiaodou/xiaodou-onboard.sh status       # 查扫码与绑定进度（DONE 即就绪）

# 收信守护进程管理
bash examples/xiaodou/xiaodou-receiver.sh ensure      # 幂等启动/保活 daemon.py --queue-only
bash examples/xiaodou/xiaodou-receiver.sh status      # 查看运行状态与心跳
bash examples/xiaodou/xiaodou-receiver.sh restart     # 重启收信进程
bash examples/xiaodou/xiaodou-receiver.sh stop        # 停止收信进程

# 队列与巡检（Cron / Monitor 入口）
bash examples/xiaodou/xiaodou-check.sh                # 完整检查（ensure + 45s 微守候 + 自动认领）
bash examples/xiaodou/xiaodou-check.sh --no-wait      # 0 秒快检（不微守候）
bash examples/xiaodou/xiaodou-monitor.sh              # 1 小时 Monitor 只读巡检（decision=silent|wake）
bash examples/xiaodou/xiaodou-warm-wait.sh            # 热态守候（NEW_MESSAGES / IDLE_TIMEOUT / TOTAL_CAP）

# 运维自检（先 source examples/xiaodou/env.sh）
source examples/xiaodou/env.sh
python3 ilink.py health                               # 全面健康自检（含收信心跳）
python3 ilink.py smoke-test [--no-send]               # 端到端冒烟测试
python3 ilink.py stats                                # 纯本地统计快照
python3 ilink.py proactive <owner_id> -               # 主动推送文本（正文走 stdin）
```

详细架构、环境变量调优与排障指南见 [`examples/xiaodou/README.md`](examples/xiaodou/README.md) 与 [`AGENTS.md`](AGENTS.md)。

---

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

---

## 已知限制与媒体实测说明

- **多媒体发送实测边界**：
  - **图片**：支持正常发送与接收（`send-image` / `proactive-image`）。
  - **音频 / 语音**：腾讯 iLink 通道侧目前不支持出站语音条（`send-voice` 会被服务端静默丢弃），但**直接发送 `.mp3` 等音频文件**（`send-file` / `proactive-file`）在微信客户端内可直接点开收听。
  - **视频**：支持发送**不大于 256 KB** 的视频文件（`send-video` / `proactive-video`）。
- **工具进度条与出站引用**：均为腾讯 iLink 通道侧当前限制（进度以“正在输入...”表示）。
- **登录态有效期不固定**：`bot_token` 由腾讯 iLink 服务端签发且协议未提供免扫码自动续期接口；实测一次扫码可稳定维持 3 天以上，真过期（超过 1 小时退避窗口仍返回 `-14`）后需人工重扫（已配置告警闭环与一键重扫 `xiaodou-onboard.sh start --force`）。
- **隐私与能力边界**：机器人仅接收发给机器人自身的消息，无法读取主号聊天记录、通讯录或朋友圈。

---

## 致谢

- 基于开源项目 [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)（MIT License）深度改造，致谢原作者提供了极其扎实的 `ilink.py` 协议客户端、两段式提交、幂等账本与拟人化回复设计。
- 微信官方协议来自腾讯 iLink / openclaw-weixin 生态。

## License

MIT
