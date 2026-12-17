# 小豆云电脑专属驱动（`examples/xiaodou/`）

本目录是针对 **字节跳动“小豆”云电脑运行环境** 实测边界专门设计的生产级微信 iLink 驱动方案。

## 为什么单独做一套小豆驱动？

相比原版 Muse 环境的 5 秒原生 Hook（`$HATCH_HOOK_RUNTIME`），小豆云电脑（Ubuntu 22.04 容器）有以下实测边界：

1. **无系统 Hook / 无 `systemd`**：不能由外部 Webhook 或文件监听直连唤醒小豆，常驻后台进程在会话回收或容器重建后不会自动复活；
2. **`Monitor` 与 `Cron` 均硬锁 `minExecInterval >= 3600` 秒（1 小时）**：任何短于 1 小时的 Cron（如 `* * * * *`）会被系统以 `code=623030002` 拒绝；且 Cron 默认注入 `Asia/Shanghai`（回执为准，北京时间 `07:00–01:00` 用 `0,7-23`），Monitor 为 `UTC`；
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
        ▼ 全天 24h（每 1 小时 Monitor）    ▼ 白天错峰 1h 接力 Cron（最多 12 条）
  xiaodou-monitor.sh                0/5/10/.../55 0,7-23 * * *（Asia/Shanghai）
   · 严格只读、不留子进程              · 每条自身间隔严格 = 3600s 合规
   · 空闲 decision=silent（0 消耗）    · 调 xiaodou-check.sh 前台轻守 240s（<300s）
   · 有未读消息(pending_messages)/掉线/过期立刻 decision=wake
        │                                 │
        └────────────────┬────────────────┘
                         ▼
  小豆本体思考 & 回复（发前 recheck 合并连发 -> send --key -> complete 记 chatlog）
                         │
                         ▼
  xiaodou-warm-wait.sh（10 分钟分段热态：每段 200s < 300s，CONTINUE_WAIT + --continue 续接）
    · NEW_MESSAGES  -> 跳过重读上下文，直接 claim 秒回（5–15s）并重置 10 分钟
    · CONTINUE_WAIT -> 立即带 --continue 续接当前 10 分钟倒计时
    · IDLE_TIMEOUT / TOTAL_CAP -> 安静退出
```

### 关键机制说明

1. **收信零阻塞**：`daemon.py --queue-only` 收到消息 **< 1 秒**即写入 `state/ilink-pending.json` 并立刻点亮微信“正在输入...”，不做 25 秒阻塞合并（连发合并由小豆发前 `recheck` 完成）。
2. **合法错峰接力（`ILINK_CRON_WAIT_SECS=240`）**：每条 1 小时 Cron 间隔严格为 `3600s` 完全合规；启动后 `xiaodou-check.sh` 持非阻塞 `ilink-cron-wait.lock` 前台轻守 `240s`（安全低于 `300s` Bash 上限），最多 12 条分 3 批渐进错峰（每 5 分钟一班）即可覆盖白天 ~80% 时段，消息落地 1 秒内认领，冷启动压进 **10–30 秒级**。
3. **10 分钟分段热态守候（`ILINK_WARM_IDLE=600` / `ILINK_WARM_CALL_CAP=200`）**：为在不撞上 `300s` Bash 超时上限的前提下实现完整 **10 分钟热态连聊**，`xiaodou-warm-wait.sh` 每 200 秒输出一次 `CONTINUE_WAIT`（保留 `ilink-warm.json` 心跳），Agent 立即传 `--continue` 续接，连续 3 段正好覆盖 10 分钟，单局总上限默认 30 分钟（`1800s`）。
4. **Monitor 有未读消息立刻唤醒（`ILINK_MONITOR_PENDING_STALE_SECS=0`）**：`xiaodou-monitor.sh` 严格按小豆 Monitor 协议输出单行 UTF-8 JSON（`{"decision":"silent"|"wake","reason":"...","payload":{...}}`，`<= 16 KiB`）；每当巡检发现 `ilink-pending.json` 非空（且当前没有活跃热态 Worker 或正在处理的批次），立刻返回 `decision="wake"` + `reason="pending_messages"`，夜间与保底时段不再等 15 分钟积压阈值。
5. **可选 3–8 秒全天候模式（`XIAODOU_RECEIVER_MODE=llm`）**：在 `.env.xiaodou` 设置 `XIAODOU_RECEIVER_MODE=llm` 与 `LLM_API_KEY` 并执行 `xiaodou-receiver.sh restart`，即可全天秒回并自动把对话写进 `chatlog.md`，同时继续由 `xiaodou-monitor.sh` 每小时保活巡检。

## 文件清单

| 文件 | 作用 |
| --- | --- |
| `env.sh` | 统一路径与调优参数，自动加载仓库根目录可选 `.env.xiaodou` |
| `xiaodou-setup.sh` | 一键环境检查、安装依赖（`cryptography` + 可选 `qrcode[pil]`）与 `preflight` 预检 |
| `xiaodou-onboard.sh` / `xiaodou_onboard.py` | 非阻塞扫码登录 + 自动串联 600s Owner 绑定，1~2 秒返回本地二维码图不卡 Bash 超时 |
| `xiaodou-receiver.sh` | 管理后台收信进程（支持 `XIAODOU_RECEIVER_MODE=queue\|llm`，`ensure`/`start`/`stop`/`restart`/`status`） |
| `xiaodou-check.sh` | Cron / 手动巡检入口（自动保活收信 + 一步认领与上下文加载，支持 `--no-wait`） |
| `xiaodou-warm-wait.sh` | 小豆分段热态守候（默认 1s 轮询、10 分钟空闲 `600s`、每段 `200s` < `300s` 超时、`CONTINUE_WAIT` + `--continue`） |
| `xiaodou-monitor.sh` | 1 小时 `Monitor` 严格只读巡检脚本（不留常驻子进程，输出单行 JSON `{"decision":"silent"|"wake",...}`） |
| `xiaodou_queue.py` | 原子队列、锁、发前连发合并、安全发送、聊天落盘与共享记忆 CLI（纯 Python 标准库） |
| `xiaodou_memory.py` | 内置零依赖 **Mem0 风格上下文压缩与长期记忆引擎**（`ADD`/`UPDATE`/`DELETE`/`NOOP` 整合、BM25+实体混合检索、滚动摘要与热聊换轮控制） |
| `xiaodou-qrcode.py` | 扫码助手：当接口只返回 `QR_URL` 时自动尝试落盘本地 `qrcode.png` 供小豆发图展示 |

## Mem0 风格上下文压缩与自动触发节点

仓库开箱即自带纯 Python 标准库实现的 **Mem0 上下文压缩引擎**（零外部依赖、不强求额外 API Key，一句话部署时自动启用），借鉴 [mem0ai/mem0](https://github.com/mem0ai/mem0) 核心思想把冗长原始聊天流水压成「**原子事实记忆 + 滚动摘要 + 固定预算近期窗口**」：

| 触发节点 | 触发条件（默认阈值） | 自动执行动作 |
| --- | --- | --- |
| **1. 冷启动认领时** | `xiaodou-check.sh` / `check --auto-claim` | 根据来信内容做 **BM25（含中文二元词）+ 中文同义词簇 + 实体匹配 + 时间重要度衰减** 混合检索（含相关性硬门槛：无关问题严格返回 `[]` 绝不硬凑，如遇口语同义漏检由 `AGENTS.md` 自动回退 `memory list` 全量兜底），输出严格控制在 `3200` 字符内的压缩上下文（`relevant_memories` + `rolling_summary` + 最近 `6` 轮裁剪流水） |
| **2. 回复收尾与阈值压缩** | 每次 `complete` 后；且满足 **未压缩满 `8` 轮 / 未压缩流水 ≥ `4000` 字 / 活跃记忆 ≥ `80` 条** 任一条件 | 过滤密码/Token，归一化+包含去重，按互斥槽位跨分类覆盖旧偏好并对临时待办标记 `expires_at` 自动归档过期项，同时生成滚动摘要、合并近义重复、裁剪低分记忆 |
| **3. 热态长聊自动换轮** | 单轮热态会话累计达 **`10` 轮** 或 **`12000` 字符** | 强制完成一次摘要压缩并清除 `ilink-warm.json`，返回 `warm_handoff=true` 通知小豆结束本轮长会话，下一条微信以紧凑记忆全新冷启动（若尚有未处理 `pending` 会智能延后到清完队列再换轮） |
| **4. `--llm` 秒回模式 & 月度运维** | 每轮 `daemon.py --llm` 调用；或每月 1 日维护 Cron | 自动把长期记忆+滚动摘要拼入 system prompt，近期历史仅保留最后 `6` 条并按 `600` 字/条裁剪；维护 Cron 额外执行 `memory compact --force` |

常用记忆命令（先 `source examples/xiaodou/env.sh`）：

```bash
python3 examples/xiaodou/xiaodou_queue.py memory stats
python3 examples/xiaodou/xiaodou_queue.py memory search "<关键词>"
python3 examples/xiaodou/xiaodou_queue.py memory list
python3 examples/xiaodou/xiaodou_queue.py memory add "主人每周五下午4点要开周会" --category decision
python3 examples/xiaodou/xiaodou_queue.py memory delete <mem-id>
python3 examples/xiaodou/xiaodou_queue.py memory compact --force
```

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

# Cron 前台接力守候秒数（默认 240s < 300s 超时；传 --no-wait 可临时覆盖为 0）
ILINK_CRON_WAIT_SECS=240

# 热态守候参数（10 分钟空闲，每段 200s 安全低于 300s Bash 上限）
ILINK_WARM_IDLE=600
ILINK_WARM_CALL_CAP=200
ILINK_WARM_TOTAL=1800
ILINK_WARM_POLL=1

# Mem0 风格上下文压缩与长期记忆调优
ILINK_MEMORY_ENABLED=1               # 设为 0 可关闭压缩回退为原始流水
XIAODOU_MEMORY_ENGINE=builtin        # builtin（默认零依赖）| mem0（可选桥接官方 mem0ai SDK）
ILINK_CTX_CHAR_BUDGET=3200           # 冷启动压缩上下文字符预算
ILINK_RECENT_TURNS=6                 # 保留最近完整对话轮数（12 行）
ILINK_CHATLOG_LINE_MAX_CHARS=240     # 单行聊天记录最大裁剪字符
ILINK_MEMORY_TOP_K=8                 # 每次检索最多注入长期记忆条数
ILINK_COMPACT_EVERY_TURNS=8          # 每隔多少轮自动触发滚动摘要压缩
ILINK_COMPACT_CHATLOG_CHARS=4000     # 未压缩 chatlog 达多少字符立即触发压缩
ILINK_MEMORY_MAX_ACTIVE=80           # 活跃长期记忆上限（超出自动去重与淘汰低分项）
ILINK_WARM_MAX_TURNS=10              # 单次热态连聊最多承接多少轮后自动换轮释放上下文
ILINK_WARM_MAX_CHARS=12000           # 单次热态连聊累计字数上限
LLM_RECENT_MSGS=6                    # --llm 模式每次随请求发送的最近消息条数
LLM_MSG_MAX_CHARS=600                # --llm 模式单条历史消息最大字符数
```

## 共享锁与防重机制

- `state/ilink-driver.lock`：驱动互斥锁，保证全机至多运行一个收信驱动（不会与 `daemon.py --echo` 或旧版 hook 抢消息）；
- `state/ilink-queue.lock`：队列读写锁，`daemon.py --queue-only` 追加写与 `xiaodou_queue.py` 认领/复查/超时回收严格互斥，彻底杜绝竞态丢消息；
- `state/ilink-cron-wait.lock`：微守候互斥锁，确保多轮高频 Cron 绝不重叠排队；
- `data/send_ledger.json` + `--key <message_id>`：发送幂等账本，即使极端情况下发生重试也绝不向微信重复投递。
