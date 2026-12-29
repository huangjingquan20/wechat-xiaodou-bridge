# wechat-xiaodou-bridge

[![CI](https://github.com/huangjingquan20/wechat-xiaodou-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/huangjingquan20/wechat-xiaodou-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

[中文](README.md) | [English](README.en.md)

**一句话把字节跳动「小豆」（云电脑个人 AI 助理本体）接进微信。**

基于腾讯官方 **iLink / ClawBot 协议**（`ilinkai.weixin.qq.com`），扫码授权后，你可以直接在微信里和 **小豆本体** 实时聊天（保留小豆自己的记忆、联网与工具能力），小豆也能主动给你发微信提醒，实现小豆 App + 微信双通道。

<p align="center">
  <img src="docs/demo-chat-1.jpg" width="320" alt="微信消息列表中的小豆 AI 联系人" />
  &nbsp;&nbsp;&nbsp;&nbsp;
  <img src="docs/demo-chat-2.jpg" width="320" alt="微信内多图识别与小豆自然回复实拍" />
</p>

---

## 一句话快速接入（用户只需扫码）

直接把下面这句话发给你的 **小豆**：

```text
帮我根据 https://github.com/huangjingquan20/wechat-xiaodou-bridge 把微信接入你
```

接下来全程由小豆自动完成（遵循根目录 [`AGENTS.md`](AGENTS.md) 契约）：

1. **自动拉取与初始化**：小豆自动把仓库克隆到持久化盘 `/home/user/wechat-xiaodou-bridge`，安装依赖并完成预检；
2. **发二维码给你扫码**：小豆通过非阻塞引导脚本生成本地二维码图片发到聊天里（绝不卡死超时），你用手机微信扫一扫并点确认，顺手给机器人发任意一条消息（收到 2 条欢迎消息与 3 张无损小豆迎新图片即完成绑定）；
3. **自动上线**：你回小豆一句「好了」，小豆自动拉起常驻收信引擎、配置 **1 小时保底静默 Monitor（有消息立刻唤醒，空转 0 消耗）** 与 **白天错峰接力 Cron 组**，并进入 **50 分钟分段热态守候**，直接开聊！

> **如果你之前在小豆云电脑里已经扫码绑定过旧版桥接**：在仓库根目录放一个 `.env.xiaodou` 指向原来的 `ILINK_DATA_DIR`（含 `session.json` 和 `owner.json`），`xiaodou-onboard.sh` 会自动识别已有登录态，**免重扫、免重绑**直接升级。

---

## 架构设计：如何在 `minExecInterval=3600` 限制下做到 10–30 秒级快回？

经云电脑实测确认，字节小豆平台对 **Monitor 和 Cron 的最小间隔都硬限制为 `3600` 秒（1 小时）**（小于 1 小时的 Cron 会报错 `code=623030002`），Cron 默认按 **`Asia/Shanghai` 时区**注入（Monitor 为 `UTC`），单次 Bash 调用上限 `300` 秒。

为此，本仓库设计了 **「错峰合法接力 + 分段 50 分钟热态」** 机制（也支持一键切 `llm` 模式全天候秒回）：

```text
微信消息 ──> 腾讯 iLink ──getupdates 长轮询──> daemon.py（setsid 常驻后台）
                                                  │ <1s 落盘 + 秒亮“正在输入...”
                                                  ▼
                         ┌────────────────────────┴────────────────────────┐
                         ▼ 模式 A（默认）：小豆本体回复                    ▼ 模式 B（可选）：LLM API 秒回
              state/ilink-pending.json                           XIAODOU_RECEIVER_MODE=llm
                         │                                       （3–8 秒即时回复 + 同步写 chatlog.md）
        ┌────────────────┴────────────────┐
        ▼ 全天 1 小时 Monitor（0 消耗）    ▼ 白天错峰接力棒 Cron（必配 4 条，每 15 分钟无缝交棒）
  xiaodou-monitor.sh                0/15/30/45 0,7-23 * * *（Asia/Shanghai）
   · 严格只读、不留子进程              · 每条间隔均 = 3600s 完全合规
   · 空闲 decision=silent             · 240s 分段 continue_check 连续守候（单班最长 25 分钟抗抖动）
   · 有未读/掉线/过期立即 wake          · 下一班到点交棒，Linux 队列落盘触发检查
        │                                 │
        └────────────────┬────────────────┘
                         ▼
   xiaodou-warm-wait.sh（50 分钟热态连聊：每段 200s < 300s，CONTINUE_WAIT + --continue 无缝续接）
   · 回复后连续 50 分钟内发追问，文件通知触发，默认每 0.5 秒兜底检查（每段最多 200 秒，50 分钟为目标值）
```

| 方案 / 环节 | 模式 A：小豆本体回复（默认） | 模式 B：`XIAODOU_RECEIVER_MODE=llm`（可选） |
| --- | --- | --- |
| **谁来思考回复** | **小豆本体**（可用小豆自带工具/联网/连接器/记忆） | 任意 OpenAI 兼容 API（火山方舟豆包 / DeepSeek 等） |
| **冷启动首条等待** | 白天 `07:00–01:00` 守候脚本运行时，队列落盘即通知，平台续接可能有空档；凌晨依靠 1h Monitor 保底 | **随时 3–8 秒直接秒回**（`LLM_MERGE_WINDOW=3`） |
| **聊起来后的追问** | **50 分钟内 ~5–15 秒秒回**（`200s × 15` 分段热态守候，实测为 15 轮 × 180 秒，尚未验证 50 分钟） | **约 3–8 秒秒回** |
| **闲置额外消耗** | Monitor 闲置 `decision=silent` **0 消耗** | 0 小豆额度消耗，仅按实际消息调外部 API |
| **对话记录与保活** | 写入 `chatlog.md` + `memory-events.jsonl`，1h Monitor 保活 | 同样自动写入 `chatlog.md`，1h Monitor 保活 |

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
- **多模态与定时主动推送**：支持收发图片、文件、视频（AES-128-ECB 加密 CDN + 断点续传）、收语音自动转写；内置 `xiaodou-push.sh` 一键主动推微信（自动解析 Owner 并写回 `chatlog.md`）与 `xiaodou_queue.py schedule` 本地定时外发队列（常驻 `daemon.py` 每 5 秒检查到点秒发，突破平台 1 小时限制支持任意分钟级提醒与每日固定提醒）；`xiaodou-window-nudge.sh` 每小时兜底检查。常驻进程在最后来信后 22 小时 30 分提醒主人回一句，按实测最早关闭时间在 23 小时停止发送。
- **告警闭环**：Token 过期首次报 + 每小时复报、轮询连续失败满 10 分钟告警、恢复正常主动报平安、`TOKEN_STALE` 临时抖动不误报。
- **内置 Mem0 风格自动上下文压缩（零依赖开箱即用）**：借鉴 [mem0ai/mem0](https://github.com/mem0ai/mem0) 理念内置 `xiaodou_memory.py`（并支持 `XIAODOU_MEMORY_ENGINE=mem0` 可选对接官方 `mem0ai` SDK）：
  - **动态上下文和语义检索**。冷启动按来信选择历史上下文预算，独立问候、日常聊天、回忆、复杂任务默认分别最多带入 300、1000、2000、3200 字。内置中文概念向量结合 BM25、实体匹配、时间衰减检索，不需要下载模型或申请新密钥。
  - **回复耗时分析**。自动记录最近 500 次文本首条回复的分段耗时。可分别查看冷启动、热聊、独立模型模式的统计，详见[配置和诊断说明](examples/xiaodou/README.md#回复耗时分析)。
  - **白天记事实、凌晨 04:00 深度整理**：回复收尾自动做 `ADD`/`UPDATE`/`DELETE`/`NOOP` 实时记忆写入与密钥过滤；白天取消按轮频繁打断，仅在未压缩历史或热聊累计满 `30000` 字或活跃记忆满 `80` 条时紧急触发兜底压缩（`warm_handoff` 不限轮数），每天 `04:00` Cron 由小豆大模型静默复盘当天对话并写入高质量摘要（每月 1 日顺手归档），`--llm` 模式同步受控于 `LLM_RECENT_MSGS=6`。
- **多模式自由切换**：默认由小豆本体回复，也支持在 `.env.xiaodou` 中设 `XIAODOU_RECEIVER_MODE=llm` 一键切换任意 OpenAI 兼容 API（3–8 秒即时回复且对话照样写进 `chatlog.md`），同时保留 `daemon.py --echo` 与原 `examples/muse-hook/`。

---

## 小豆定时任务配置速查（已严格适配 `minExecInterval=3600s` + 时区回执）

| 任务类型 | 频率 / 参数 | 执行内容 | 作用 |
| --- | --- | --- | --- |
| **全天保活 + 唤醒 Monitor（必配）** | `poll_interval_secs=3600`（每 1 小时），`script_timeout_secs=60` | `bash <REPO>/examples/xiaodou/xiaodou-monitor.sh`（严格只读） | 0 消耗巡检；有未读消息、收信掉线或 Token 过期立即唤醒 |
| **白天接力棒 Cron（默认必配 4 条）** | `0/15/30/45 0,7-23 * * *`（`Asia/Shanghai` 回执；若回执为 `UTC` 则用 `0-16,23`） | `bash <REPO>/examples/xiaodou/xiaodou-check.sh`（分段 `continue_check` + 平滑交棒）与 `xiaodou-warm-wait.sh` | 每条间隔均 = 3600s 合规，文件通知唤醒 + 抗 10 分钟 jitter + 50 分钟热态连聊 |
| **凌晨深度整理 + 月度归档 Cron（必配）** | `0 4 * * *`（`Asia/Shanghai` 每天 04:00；`UTC` 写 `0 20 * * *`） | `memory review-pending` + 大模型复盘 + `compact --force --summary-stdin`（每月 1 日顺手归档清理） | 每天一次静默梳理长期记忆与滚动摘要，白天对话不频繁压缩 |
| **23 小时窗口保活提醒 Cron（必配）** | `7 * * * *`（每小时第 7 分钟，间隔 3600s；`*` 小时段任意时区一致） | `bash <REPO>/examples/xiaodou/xiaodou-window-nudge.sh`（常驻提醒异常时可提前发，同一条来信只提醒一次） | 常驻进程每 30 秒检查，默认满 22 小时 30 分提醒，满 23 小时停止 |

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
bash examples/xiaodou/xiaodou-check.sh                # 默认接力棒分段守候（240s/段，最长 1500s）并一步原子认领
bash examples/xiaodou/xiaodou-check.sh --continue     # 收到 continue_check 后无缝续接当前接力棒守候
bash examples/xiaodou/xiaodou-check.sh --no-wait      # 0 秒立即快检并原子认领
bash examples/xiaodou/xiaodou-monitor.sh              # 1 小时 Monitor 只读巡检（decision=silent|wake）
bash examples/xiaodou/xiaodou-warm-wait.sh            # 50 分钟分段热态守候（支持 CONTINUE_WAIT + --continue）

# 运维自检（先 source examples/xiaodou/env.sh）
source examples/xiaodou/env.sh
python3 ilink.py health                               # 全面健康自检（含收信心跳）
python3 ilink.py smoke-test [--no-send]               # 端到端冒烟测试
python3 ilink.py stats                                # 纯本地统计快照
python3 examples/xiaodou/xiaodou_queue.py memory stats  # 查看 Mem0 长期记忆与压缩率统计
python3 examples/xiaodou/xiaodou_queue.py latency       # 查看最近 100 条首条回复的耗时
bash examples/xiaodou/xiaodou-push.sh --text '你好'    # 一键主动推微信给主 Owner（自动记入 chatlog.md）
bash examples/xiaodou/xiaodou-window-nudge.sh --dry-run  # 只读查看 23 小时窗口提醒现在该不该发（不发送、不落状态）
python3 examples/xiaodou/xiaodou_queue.py schedule add --in 10m --text '10分钟提醒'   # 本地定时提醒（--at / --daily）
python3 examples/xiaodou/xiaodou_queue.py schedule list                            # 查看待触发定时推送
python3 ilink.py proactive <owner_id> -               # 底层主动推送文本（正文走 stdin）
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
  - **音频 / 语音**：腾讯 iLink 通道侧目前不支持出站原生语音条（SILK，`send-voice` / `proactive-voice` 会被静默丢弃、客户端不显示），但**直接发送 `.mp3` 音频文件**（`send-file` / `proactive-file` / `xiaodou-push.sh --file`）可在微信客户端内以音频文件形式直接点开收听（文件名应使用概括语音内容的中文名，并避免开头带“内容由豆包AI生成”类播报）。
  - **视频**：支持发送**不大于 256 KB** 的视频文件（`send-video` / `proactive-video`）。
- **工具进度条与出站引用**：均为腾讯 iLink 通道侧当前限制（进度以“正在输入...”表示）。
- **隐私与能力边界**：机器人仅接收发给机器人自身的消息，无法读取主号聊天记录、通讯录或朋友圈。

---

## 致谢

- 基于开源项目 [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)（MIT License）深度改造，致谢原作者提供了极其扎实的 `ilink.py` 协议客户端、两段式提交、幂等账本与拟人化回复设计。
- 上下文压缩与长期记忆架构参考并致谢开源项目 [mem0ai/mem0](https://github.com/mem0ai/mem0)。
- 微信官方协议来自腾讯 iLink / openclaw-weixin 生态。

## License

MIT
