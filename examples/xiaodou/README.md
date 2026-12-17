# 小豆云电脑专属驱动（`examples/xiaodou/`）

本目录是针对 **字节跳动“小豆”云电脑运行环境** 实测边界专门设计的生产级微信 iLink 驱动方案。

## 为什么单独做一套小豆驱动？

相比原版 Muse 环境的 5 秒原生 Hook（`$HATCH_HOOK_RUNTIME`），小豆云电脑（Ubuntu 22.04 容器）有以下实测边界：

1. **无系统 Hook / 无 `systemd`**：不能由外部 Webhook 或文件监听直连唤醒小豆，常驻后台进程在会话回收或容器重建后不会自动复活；
2. **`Monitor` 与 `Cron` 均硬锁 `minExecInterval >= 3600` 秒（1 小时）**，且按 **UTC 时区** 调度：任何短于 1 小时的 Cron（如 `* * * * *`）会被系统以 `code=623030002` 拒绝；`Monitor` 空转 `decision=silent` 不耗模型额度，且脚本必须在超时前退出、不能留下常驻子进程；
3. **单次 Bash 工具调用上限 300 秒（5 分钟）**；
4. **`/home/user` 为独立持久化盘**：`/` 是 overlay，所有登录态、队列、锁、日志、记忆文件必须落在 `/home/user` 下。

## 架构与响应原理

```text
微信消息 ──> 腾讯 iLink ──getupdates 长轮询──> daemon.py（setsid 常驻）
                                                  │ <1s 锁内落盘 + 秒亮“正在输入...”
                                                  ▼
                         ┌────────────────────────┴────────────────────────┐
                         ▼ 模式 A（默认）：小豆本体回复                    ▼ 模式 B（可选）：LLM API 秒回
              state/ilink-pending.json                           XIAODOU_RECEIVER_MODE=llm
                         │                                       （3–8s 即时回复 + 同步写 chatlog.md）
        ┌────────────────┴────────────────┐
        ▼ 全天 24h（每 1 小时 Monitor）    ▼ 白天错峰 1h Cron（可选，最多 4 条）
  xiaodou-monitor.sh                0/15/30/45 0-17,23 * * *（UTC）
   · 严格只读、不留子进程              · 每条自身间隔严格 = 3600s 合规
   · 空闲 decision=silent（0 消耗）    · 调 xiaodou-check.sh --no-wait
   · 有未读消息(pending_messages)/掉线/过期立刻 decision=wake
        │                                 │
        └────────────────┬────────────────┘
                         ▼
  小豆本体思考 & 回复（发前 recheck 合并连发 -> send --key -> complete 记 chatlog）
                         │
                         ▼
  xiaodou-warm-wait.sh（轮询 1s、空闲 180s、单次调用硬封顶 210s < 300s Bash 上限）
    · NEW_MESSAGES -> 跳过重读上下文，直接 claim 秒回（5–15s）
    · IDLE_TIMEOUT / TOTAL_CAP -> 安静退出
```

### 关键机制说明

1. **收信零阻塞**：`daemon.py --queue-only` 收到消息 **< 1 秒**即写入 `state/ilink-pending.json` 并立刻点亮微信“正在输入...”，不做 25 秒阻塞合并（连发合并由小豆发前 `recheck` 完成）。
2. **Monitor 有未读消息立刻唤醒（`ILINK_MONITOR_PENDING_STALE_SECS=0`）**：每当 `xiaodou-monitor.sh` 巡检发现 `ilink-pending.json` 非空（且当前没有活跃热态 Worker 或正在处理的批次），立刻返回 `decision=wake` + `reason=pending_messages`，不再傻等 15 分钟积压阈值。
3. **一步原子认领 + 载入上下文**：`xiaodou-check.sh --no-wait` 命中消息时在同一个 `ilink-queue.lock` 下直接认领进 `ilink-processing.json` 并一次性带回最近 30 行 `chatlog.md` 和新鲜的 `shared-context.md`，省掉 2 次大模型工具往返。
4. **1 秒级热态守候**：回复完成后进入 `xiaodou-warm-wait.sh`，检测周期缩短为 1 秒，单次调用受 `ILINK_WARM_CALL_CAP=210` 秒硬封顶保护，永远不会撞上小豆 300 秒 Bash 工具超时限制。
5. **可选 3–8 秒全天候模式（`XIAODOU_RECEIVER_MODE=llm`）**：在 `.env.xiaodou` 设置 `XIAODOU_RECEIVER_MODE=llm` 与 `LLM_API_KEY` 并执行 `xiaodou-receiver.sh restart`，即可全天秒回并自动把对话写进 `chatlog.md`，同时继续由 `xiaodou-monitor.sh` 每小时保活巡检。

## 文件清单

| 文件 | 作用 |
| --- | --- |
| `env.sh` | 统一路径与调优参数，自动加载仓库根目录可选 `.env.xiaodou` |
| `xiaodou-setup.sh` | 一键环境检查、安装依赖（`cryptography` + 可选 `qrcode[pil]`）与 `preflight` 预检 |
| `xiaodou-onboard.sh` / `xiaodou_onboard.py` | 非阻塞扫码登录 + 自动串联 600s Owner 绑定，1~2 秒返回本地二维码图不卡 Bash 超时 |
| `xiaodou-receiver.sh` | 管理后台收信进程（支持 `XIAODOU_RECEIVER_MODE=queue\|llm`，`ensure`/`start`/`stop`/`restart`/`status`） |
| `xiaodou-check.sh` | Cron / 手动巡检入口（自动保活收信 + 一步认领与上下文加载，支持 `--no-wait`） |
| `xiaodou-warm-wait.sh` | 小豆调优版热态守候（1s 轮询、180s 空闲、210s 单次调用硬封顶、无 `jq` 自动降级） |
| `xiaodou-monitor.sh` | 1 小时 `Monitor` 严格只读巡检脚本（不留常驻子进程，输出 `decision=silent|wake`） |
| `xiaodou_queue.py` | 原子队列、锁、发前连发合并、安全发送、聊天落盘与共享记忆 CLI（纯 Python 标准库） |
| `xiaodou-qrcode.py` | 扫码助手：当接口只返回 `QR_URL` 时自动尝试落盘本地 `qrcode.png` 供小豆发图展示 |

## 常用配置（`.env.xiaodou`）

在仓库根目录创建 `.env.xiaodou`（已被 `.gitignore` 忽略）即可覆盖默认参数：

```bash
# 例：无缝复用云电脑里之前已经扫码绑定的 data/ 目录（无需重新扫码）
ILINK_DATA_DIR=/home/user/Doubao/chats/38457887896921346/data
ILINK_HOOK_STATE_DIR=/home/user/Doubao/chats/38457887896921346/state

# Monitor 发现未读消息立即唤醒阈值（0 = 只要队列非空且无活跃 Worker 即唤醒）
ILINK_MONITOR_PENDING_STALE_SECS=0

# 可选：切换为 24 小时 3–8 秒即时回复模式（使用 OpenAI 兼容大模型 API）
# XIAODOU_RECEIVER_MODE=llm
# LLM_API_KEY=sk-...
# LLM_BASE_URL=https://ark.cn-beijing.volces.com/api/v3
# LLM_MODEL=<endpoint-or-model>
# LLM_MERGE_WINDOW=3

# 热态守候参数（单次调用受 ILINK_WARM_CALL_CAP 封顶保护，务必 < 260）
ILINK_WARM_IDLE=180
ILINK_WARM_CALL_CAP=210
ILINK_WARM_TOTAL=1500
ILINK_WARM_POLL=1
```

## 共享锁与防重机制

- `state/ilink-driver.lock`：驱动互斥锁，保证全机至多运行一个收信驱动（不会与 `daemon.py --echo` 或旧版 hook 抢消息）；
- `state/ilink-queue.lock`：队列读写锁，`daemon.py --queue-only` 追加写与 `xiaodou_queue.py` 认领/复查/超时回收严格互斥，彻底杜绝竞态丢消息；
- `state/ilink-cron-wait.lock`：微守候互斥锁，确保多轮高频 Cron 绝不重叠排队；
- `data/send_ledger.json` + `--key <message_id>`：发送幂等账本，即使极端情况下发生重试也绝不向微信重复投递。
