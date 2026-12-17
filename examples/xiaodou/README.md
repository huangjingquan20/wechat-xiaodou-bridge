# 小豆云电脑专属驱动（`examples/xiaodou/`）

本目录是针对 **字节跳动“小豆”云电脑运行环境** 实测边界专门设计的生产级微信 iLink 驱动方案。

## 为什么单独做一套小豆驱动？

相比原版 Muse 环境的 5 秒原生 Hook（`$HATCH_HOOK_RUNTIME`），小豆云电脑（Ubuntu 22.04 容器）有以下实测边界：

1. **无系统 Hook / 无 `systemd`**：不能由外部 Webhook 或文件监听直连唤醒小豆，常驻后台进程在会话回收或容器重建后不会自动复活；
2. **`Monitor` 间隔硬锁 `3600 ~ 604800` 秒（最短 1 小时）**：空转 `decision=silent` 不耗模型额度，但做不了秒级聊天唤醒；且脚本必须在超时前退出、不能留下常驻子进程；
3. **`Cron` 最小粒度 1 分钟**：每轮都会进入 Agent 执行，单次 Bash 工具调用上限实测为 **300 秒（5 分钟）**；
4. **`/home/user` 为独立持久化盘**：`/` 是 overlay，所有登录态、队列、锁、日志、记忆文件必须落在 `/home/user` 下。

## 架构与极速响应原理（冷启动 ~10–15s，连聊 ~5–15s）

```text
微信消息 ──> 腾讯 iLink ──getupdates 长轮询──> daemon.py --queue-only（setsid 常驻）
                                                  │ <1s 锁内落盘 + 秒亮“正在输入...”
                                                  ▼
                                        state/ilink-pending.json
                                                  │
        ┌─────────────────────────────────────────┴──────────────────────────────────┐
        ▼ 白天 07:00–01:00（每 1 分钟 Cron）                                          ▼ 全天 24h（每 1 小时 Monitor）
  xiaodou-check.sh                                                            xiaodou-monitor.sh
    1. ensure 收信进程（容器重启自动拉起）                                       · 严格只读、不留子进程
    2. 有 warm_worker / processing -> 毫秒级返回 no_work                        · 查收信锁+心跳/健康探活/积压
    3. 空闲时进入 45s 微守候（ilink-cron-wait.lock 防重叠）                      · 正常 decision=silent（0 消耗）
    4. 消息落地 1s 内一步原子 claim + 载入冷启动上下文                            · 异常 decision=wake（唤醒自愈）
        │
        ▼
  小豆本体思考 & 回复（发前 recheck 合并连发 -> send --key -> complete 记 chatlog）
        │
        ▼
  xiaodou-warm-wait.sh（轮询 1s、空闲 180s、单次调用硬封顶 210s < 300s Bash 上限）
    · NEW_MESSAGES -> 跳过重读上下文，直接 claim 秒回（5–15s）
    · IDLE_TIMEOUT / TOTAL_CAP -> 安静退出
```

### 为什么比普通“每分钟查一次队列”快 3 倍？

1. **收信零阻塞**：`daemon.py --queue-only` 收到消息 **< 1 秒**即写入 `state/ilink-pending.json` 并立刻点亮微信“正在输入...”，不做 25 秒阻塞合并（连发合并由小豆发前 `recheck` 完成）。
2. **45 秒微守候（`ILINK_CRON_WAIT_SECS=45`）**：每分钟 Cron 触发后，如果当前空闲且没有其他守候者，`xiaodou-check.sh` 会持非阻塞 `ilink-cron-wait.lock` 轻守 45 秒（每 1 秒检队列）。这 45 秒内发来的消息 **1 秒内唤醒小豆**，无需傻等下一分钟整点，同时预留 15 秒缓冲绝不与下一分钟 Cron 撞车。（如需关闭微守候，可在 `.env.xiaodou` 中设 `ILINK_CRON_WAIT_SECS=0`。）
3. **一步原子认领 + 载入上下文**：`xiaodou-check.sh` 命中消息时在同一个 `ilink-queue.lock` 下直接认领进 `ilink-processing.json` 并一次性带回最近 30 行 `chatlog.md` 和新鲜的 `shared-context.md`，省掉 2 次大模型工具往返（直接提速 4–8 秒）。
4. **1 秒级热态守候**：回复完成后进入 `xiaodou-warm-wait.sh`，检测周期从原版 5 秒缩短为 1 秒，单次调用受 `ILINK_WARM_CALL_CAP=210` 秒硬封顶保护，永远不会撞上小豆 300 秒 Bash 工具超时限制。

## 文件清单

| 文件 | 作用 |
| --- | --- |
| `env.sh` | 统一路径与调优参数，自动加载仓库根目录可选 `.env.xiaodou` |
| `xiaodou-setup.sh` | 一键环境检查、安装依赖（`cryptography` + 可选 `qrcode[pil]`）与 `preflight` 预检 |
| `xiaodou-onboard.sh` / `xiaodou_onboard.py` | 非阻塞扫码登录 + 自动串联 600s Owner 绑定，1~2 秒返回本地二维码图不卡 Bash 超时 |
| `xiaodou-receiver.sh` | 管理 `daemon.py --queue-only` 后台收信进程（`ensure` / `start` / `stop` / `restart` / `status`） |
| `xiaodou-check.sh` | 07:00–01:00 每分钟 Cron 唯一入口（自动保活收信 + 微守候 + 一步认领与上下文加载） |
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

# 微守候秒数（默认 45；设为 0 退回秒退快检模式）
ILINK_CRON_WAIT_SECS=45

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
