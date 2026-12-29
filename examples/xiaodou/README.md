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
        ▼ 全天 24h（每 1 小时 Monitor）    ▼ 白天错峰接力棒 Cron（4 条，每 15 分钟无缝交棒）
  xiaodou-monitor.sh                0/15/30/45 0,7-23 * * *（Asia/Shanghai）
   · 严格只读、不留子进程              · 每条自身间隔严格 = 3600s 合规
   · 空闲 decision=silent（0 消耗）    · 240s 分段 continue_check + 平滑交棒，单班兜底 25 分钟抗抖动
   · 有未读消息(pending_messages)/掉线/过期立刻 decision=wake（queue 已有接力棒在守时静默不撞车）
        │                                 │
        └────────────────┬────────────────┘
                         ▼
  小豆本体思考 & 回复（发前 recheck 合并连发 -> send --key -> complete 记 chatlog）
                         │
                         ▼
  xiaodou-warm-wait.sh（50 分钟分段热态：每段 200s < 300s，CONTINUE_WAIT + --continue 续接）
    · NEW_MESSAGES  -> 跳过重读上下文，直接 claim 秒回（5–15s）并重置 50 分钟
    · CONTINUE_WAIT -> 立即带 --continue 续接当前 50 分钟倒计时
    · IDLE_TIMEOUT / TOTAL_CAP -> 安静退出
```

### 关键机制说明

1. **收信零阻塞**：`daemon.py --queue-only` 收到消息 **< 1 秒**即写入 `state/ilink-pending.json` 并立刻点亮微信“正在输入...”，不做 25 秒阻塞合并（连发合并由小豆发前 `recheck` 完成）。
2. **接力棒无缝守候（`ILINK_CRON_WAIT_SECS=240` / `ILINK_CRON_RELAY_TOTAL=1500`）**：只需 `0/15/30/45` 共 **4 条** 1 小时 Cron（每条间隔严格 `3600s` 合规）；每班通过 `xiaodou-check.sh` 持 `ilink-cron-wait.lock` 以 `240s` 分段循环守候（返回 `continue_check` 后传 `--continue` 续接，单班最长 25 分钟以吸收高达 ~10 分钟的平台 jitter）；下一班 Cron 到点写交棒信号后，上一班在 0.5 秒内返回 `handed_off` 和平交棒退出，下一班立刻接管，守候期间优先使用 Linux inotify 监听队列的原子替换，默认每 0.5 秒兜底检查。平台挂起或分段续接期间可能有空档。
3. **50 分钟分段热态守候（`ILINK_WARM_IDLE=3000` / `ILINK_WARM_CALL_CAP=200` / `ILINK_WARM_TOTAL=0`）**：为在不撞上 `300s` Bash 超时上限的前提下实现完整 **50 分钟热态连聊**，`xiaodou-warm-wait.sh` 每 200 秒输出一次 `CONTINUE_WAIT`（保留 `ilink-warm.json` 心跳），Agent 立即传 `--continue` 续接，目标空闲窗口 50 分钟，默认不设总时长上限（仅由 50 分钟空闲或单局 30,000 字 `warm_handoff` 结束）。云电脑实测的是 15 轮 × 180 秒，未验证 50 分钟。
4. **Monitor 有未读消息立刻唤醒（`ILINK_MONITOR_PENDING_STALE_SECS=0`）**：`xiaodou-monitor.sh` 严格按小豆 Monitor 协议输出单行 UTF-8 JSON（`{"decision":"silent"|"wake","reason":"...","payload":{...}}`，`<= 16 KiB`）；每当巡检发现 `ilink-pending.json` 非空（且当前没有活跃热态 Worker 或正在处理的批次），立刻返回 `decision="wake"` + `reason="pending_messages"`，夜间与保底时段不再等 15 分钟积压阈值。
5. **可选 3–8 秒全天候模式（`XIAODOU_RECEIVER_MODE=llm`）**：在 `.env.xiaodou` 设置 `XIAODOU_RECEIVER_MODE=llm` 与 `LLM_API_KEY` 并执行 `xiaodou-receiver.sh restart`，即可全天秒回并自动把对话写进 `chatlog.md`，同时继续由 `xiaodou-monitor.sh` 每小时保活巡检。
6. **会话窗口提醒**。常驻进程每 30 秒检查 `contacts.json` 的最后来信时间，缺失时回退到个人聊天日志。默认满 22 小时 30 分提醒，满 23 小时停止发送。主人回复后重新计时。常驻提醒心跳超过 90 秒未刷新时，每小时 Cron 可提前提醒，给截止时间留 15 分钟余量。两条路径共用锁和 `state/ilink-window-nudge.json`，失败间隔至少 5 分钟，最多尝试 3 次。升级后需重启收信进程，已有配置若写死旧值，请同步更新下方时间参数。

## 文件清单

| 文件 | 作用 |
| --- | --- |
| `env.sh` | 统一路径与调优参数，自动加载仓库根目录可选 `.env.xiaodou` |
| `xiaodou-setup.sh` | 一键环境检查、安装依赖（`cryptography` + 可选 `qrcode[pil]`）与 `preflight` 预检 |
| `xiaodou-onboard.sh` / `xiaodou_onboard.py` | 非阻塞扫码登录 + 自动串联 600s Owner 绑定，1~2 秒返回本地二维码图不卡 Bash 超时 |
| `xiaodou-receiver.sh` | 管理后台收信进程（支持 `XIAODOU_RECEIVER_MODE=queue\|llm`，`ensure`/`start`/`stop`/`restart`/`status`） |
| `xiaodou-check.sh` | 接力棒守候 / 快检入口（支持分段 `continue_check` + `--continue`、平滑交棒、`--no-wait`） |
| `xiaodou-warm-wait.sh` | 小豆分段热态守候（默认由队列落盘触发，0.5s 轮询兜底、50 分钟空闲 `3000s`、每段 `200s` < `300s` 超时、`CONTINUE_WAIT` + `--continue`） |
| `xiaodou-push.sh` | 一键主动推送文本/图片/文件/视频给主 Owner，支持 `--key` 幂等并自动写入 `chatlog.md` |
| `xiaodou-window-nudge.sh` | 每小时 Cron：常驻提醒异常时兜底，请主人在 23 小时前回复；支持 `--dry-run` / `--force` |
| `xiaodou-monitor.sh` | 1 小时 `Monitor` 严格只读巡检脚本（不留常驻子进程，输出单行 JSON `{"decision":"silent"|"wake",...}`） |
| `xiaodou_queue.py` | 原子队列、锁、发前连发合并、安全发送、聊天落盘与共享记忆 CLI（纯 Python 标准库） |
| `xiaodou_latency.py` | 本地记录文本首回复的分段耗时并计算分位数。缺少此模块时仍可认领和发送消息 |
| `xiaodou_memory.py` | 内置零依赖 **Mem0 风格上下文压缩与长期记忆引擎**（`ADD`/`UPDATE`/`DELETE`/`NOOP` 整合、BM25+实体混合检索、滚动摘要与热聊换轮控制） |
| `xiaodou_latency.py` | 本地回复分段耗时统计（仅记最近 500 条毫秒分布与状态，不落盘消息与 Token） |
| `xiaodou-qrcode.py` | 扫码助手：当接口只返回 `QR_URL` 时自动尝试落盘本地 `qrcode.png` 供小豆发图展示 |

## Mem0 风格上下文压缩与自动触发节点

仓库开箱即自带纯 Python 标准库实现的 **Mem0 上下文压缩引擎**（零外部依赖、不强求额外 API Key，一句话部署时自动启用），借鉴 [mem0ai/mem0](https://github.com/mem0ai/mem0) 核心思想把冗长原始聊天流水压成「**原子事实记忆 + 滚动摘要 + 固定预算近期窗口**」：

| 触发节点 | 触发条件（默认阈值） | 自动执行动作 |
| --- | --- | --- |
| **1. 冷启动认领时** | `xiaodou-check.sh` / `check --auto-claim` | 根据来信内容做 **BM25（含中文二元词）+ 中文同义词簇 + 实体匹配 + 时间重要度衰减** 混合检索（含相关性硬门槛：无关问题严格返回 `[]` 绝不硬凑，如遇口语同义漏检由 `AGENTS.md` 自动回退 `memory list` 全量兜底），输出严格控制在 `3200` 字符内的压缩上下文（`relevant_memories` + `rolling_summary` + 最近 `6` 轮裁剪流水） |
| **2. 实时写入 & 30000 字紧急兜底** | 每次 `complete` 实时更新事实；未压缩流水达 **`30000` 字** 或活跃记忆 ≥ `80` 条才紧急压缩（`ILINK_COMPACT_EVERY_TURNS=0` 白天不按轮打断） | 过滤密码/Token，归一化+包含去重，按互斥槽位覆盖旧偏好，仅在超大长聊时提前压缩防拖慢 |
| **3. 热态长聊自动换轮** | 单轮热态会话**不限轮数**（`ILINK_WARM_MAX_TURNS=0`），累计达 **`30000` 字符** | 强制完成一次摘要压缩并清除 `ilink-warm.json`，返回 `warm_handoff=true` 通知小豆结束本轮长会话，下一条微信以紧凑记忆全新冷启动（若尚有未处理 `pending` 会智能延后到清完队列再换轮） |
| **4. 每天 04:00 深度整理 & `--llm`** | 每天凌晨 `04:00` 静默 Cron（每月 1 日顺手归档）；`--llm` 每轮保留最后 `6` 条 | `04:00` 由小豆大模型调用 `memory review-pending` 通读当天新对话、精修记忆并用 `compact --force --summary-stdin` 写入高质量摘要，全程静默不打扰 |

冷启动只从日志末尾读取所需行数。“你好”“在吗”等独立问候只带最近两行，“好的”等承接上文的回复和无文字消息保留常规窗口。空查询和纯寒暄最多附带两条置顶档案。多条连发时优先检索最新正文，再考虑引用和文件名。检索词的裁剪不影响原始消息。

字符预算统计近期对话、记忆正文、摘要和共享上下文，不包含本次来信、JSON 字段名和元数据。历史摘要只带回近期话题，长期事实以当前有效的检索结果为准。删除记忆不会删除原始聊天记录。

冷启动超出预算时优先移除较早的聊天记录，再裁剪滚动摘要。对 6 小时内的共享上下文，至少保留其前缀，长度取原文长度和预算三分之一中的较小值。空间足够时可保留更多。过期快照仍会跳过。

填写 `complete` 的 `events` 时，请列全这轮要保留的变化。有明确事件时以事件为准。空数组才会触发用户陈述的自动提取，常见疑问句和机器人回复会被跳过。压缩旧日志时不再重新写入历史事实。

### 动态上下文和语义检索

冷启动和独立 LLM 模式按消息内容选择历史预算。独立问候最多 300 字，普通聊天 1000 字，回忆类问题 2000 字，长文、复杂工作和空查询使用 `ILINK_CTX_CHAR_BUDGET` 上限（默认 3200）。所有档位都受上限约束。队列热聊沿用已加载的上下文。可设置 `ILINK_DYNAMIC_CONTEXT=0` 固定使用上限。

内置检索把通勤、饮食、住址等常见意图编码为稀疏概念向量，按余弦相似度与 BM25、实体等信号共同排序。例如“上班都怎么去”可以匹配“我平时坐地铁”。`memory search` 输出中的 `semantic_score` 表示相似度，不表示事实可信度。未覆盖的表达仍可能漏检。`ILINK_SEMANTIC_SEARCH=0` 可关闭向量部分。

可选的通用句向量扩展需要已安装 `sentence-transformers`，并把 `ILINK_EMBEDDING_MODEL_DIR` 指向可信、完整、支持中文的本地模型目录。只从本地加载，禁用远程代码。加载失败、中文分词异常或无关探针相似度过高时继续使用内置检索。独立 LLM 进程会复用模型，队列冷启动每次会重新加载，建议先比较耗时再决定是否启用。

常用记忆命令（先 `source examples/xiaodou/env.sh`）：

```bash
python3 examples/xiaodou/xiaodou_queue.py memory stats
python3 examples/xiaodou/xiaodou_queue.py memory search "<关键词>"
python3 examples/xiaodou/xiaodou_queue.py memory list
python3 examples/xiaodou/xiaodou_queue.py memory add "主人每周五下午4点要开周会" --category decision
python3 examples/xiaodou/xiaodou_queue.py memory delete <mem-id>
python3 examples/xiaodou/xiaodou_queue.py memory review-pending
python3 examples/xiaodou/xiaodou_queue.py memory compact --force --summary "手动摘要"
```

## 回复耗时分析

在仓库根目录运行。默认查看最近 100 条，最多保留 500 条。以下命令均只读，不会发送微信。

```bash
source examples/xiaodou/env.sh
python3 examples/xiaodou/xiaodou_queue.py latency
python3 examples/xiaodou/xiaodou_queue.py latency --mode cold --limit 500
python3 examples/xiaodou/xiaodou_queue.py latency --mode warm
python3 examples/xiaodou/xiaodou_queue.py latency --mode llm
```

按模式查看 `slowest_by_mean` 和各阶段的平均值、P50（中位数）、P95（95% 的样本不超过该值），单位毫秒。`samples` 包括失败样本，耗时分布只统计成功样本，各阶段的 `n` 是可用样本数。

| 阶段 | 如何解读 |
|---|---|
| `queue` | 队列接收消息到认领，包含等待调度的时间 |
| `merge` | 独立 LLM 收到消息到开始处理，包含连发等待和前序用户处理 |
| `context` | 冷启动加载上下文，或独立 LLM 组装请求 |
| `processing` | 除上下文和独立模型请求以外的处理时间。队列模式包含小豆思考、工具调用、复查和进程启动 |
| `model` | 仅独立 LLM 模式能单独测量模型请求时间 |
| `send` | 文本发送命令执行时间 |
| `total` | 桥接收到本批首条消息到首条文本发送命令返回，不含接收前的网络延迟和微信客户端显示时间 |

队列模式按约定的消息键或第一个气泡的 `-1` 键计时。跳过重复发送、主动推送和媒体发送。统计文件 `$ILINK_HOOK_STATE_DIR/reply-latency.json` 只记录时间、模式、成功状态和分段耗时。写入失败时放弃该样本。设置 `ILINK_LATENCY_ENABLED=0` 可停止保存统计。

## 已部署实例升级和接力

已有新版脚本时，运行 `bash examples/xiaodou/xiaodou-upgrade.sh`。旧版本首次升级可在仓库根目录运行 `git pull --ff-only && bash examples/xiaodou/xiaodou-upgrade.sh`。脚本只做快进更新和预检，仅当收信服务处于运行状态时重启。保留登录、绑定、路径和自定义配置。加 `--migrate-warm` 可将配置文件中明确写出的旧默认值 IDLE 600、TOTAL 1800 或 3000 更新成 3000 和 6000。若有意使用这些旧值，请省略迁移参数。

旧实例还需同步 AGENTS.md 第 2.2、2.3、2.5、2.6 节的调度提示词（确保已创建错峰接力 Cron、凌晨 04:00 记忆整理 Cron 与每小时 23 小时窗口保活 Cron，而不只靠 1 小时 Monitor）。更新脚本不会修改云平台上的任务。UTC 小时段使用 `0-16,23`，上海时区使用 `0,7-23`。空闲倒计时从回复完成时开始，达到上下文限制或切换账号时结束当前会话。单个工作进程另有 6000 秒上限，这只是保护值，平台可能更早中断。

同一批只处理同一个发信人。主账号沿用原路径，其他账号的队列模式记忆和日志分别存放在对应根目录的 `senders/<账号哈希>/` 下。旧日志无法自动区分历史发信人。记忆的 `confidence` 表示来源，`explicit` 为显式写入，`inferred` 为规则提取，`unknown` 为来源未标注。纠错请优先传 UPDATE 和 target_id，目标不存在时不会改写其他记忆。

## 常用配置（`.env.xiaodou`）

在仓库根目录创建 `.env.xiaodou`（已被 `.gitignore` 忽略）即可覆盖默认参数：

```bash
# 例：无缝复用云电脑里之前已经扫码绑定的 data/ 目录（无需重新扫码）
ILINK_DATA_DIR=/home/user/Doubao/chats/<chat_id>/data
ILINK_HOOK_STATE_DIR=/home/user/Doubao/chats/<chat_id>/state

# Monitor 发现未读消息立即唤醒阈值（0 = 只要队列非空且无活跃 Worker 即唤醒）
ILINK_MONITOR_PENDING_STALE_SECS=0

# 可选：切换为 24 小时 3–8 秒即时回复模式（使用 OpenAI 兼容大模型 API）
# XIAODOU_RECEIVER_MODE=llm
# LLM_API_KEY=sk-...
# LLM_BASE_URL=https://ark.cn-beijing.volces.com/api/v3
# LLM_MODEL=<endpoint-or-model>
# LLM_MERGE_WINDOW=3

# Cron 接力棒分段守候参数（每段 240s < 300s 超时；单班最长 1500s=25min 抗平台 jitter；传 --no-wait 可 0s 快检）
ILINK_CRON_WAIT_SECS=240
ILINK_CRON_RELAY_TOTAL=1500

# 热态守候参数（50 分钟待机，每段 200s 安全低于 300s Bash 上限）
ILINK_WARM_IDLE=3000
ILINK_WARM_CALL_CAP=200
ILINK_WARM_TOTAL=0
ILINK_WARM_RELAY_AFTER=1800
ILINK_WARM_ADAPTIVE=0  # 1 表示首次短等，收到追问后恢复完整空闲窗口
ILINK_WARM_FIRST_IDLE=900
ILINK_QUEUE_NOTIFY=1    # Linux 文件通知，设为 0 可退回纯轮询
ILINK_WARM_POLL=0.5

# Mem0 风格上下文压缩与长期记忆调优
ILINK_MEMORY_ENABLED=1               # 设为 0 可关闭压缩回退为原始流水
XIAODOU_MEMORY_ENGINE=builtin        # builtin（默认零依赖）| mem0（可选桥接官方 mem0ai SDK）
ILINK_DYNAMIC_CONTEXT=1              # 1 按来信动态选 300/1000/2000/3200 预算；0 固定上限
ILINK_SEMANTIC_SEARCH=1              # 1 启用概念向量语义排序；0 仅 BM25+同义词+实体
ILINK_EMBEDDING_MODEL_DIR=""         # 可选本地可信句向量模型目录（留空仅用内置向量）
ILINK_LATENCY_ENABLED=1              # 1 记录本地首条回复耗时分布；0 停用
ILINK_CTX_CHAR_BUDGET=3200           # 冷启动压缩上下文字符预算
ILINK_RECENT_TURNS=6                 # 保留最近完整对话轮数（12 行）
ILINK_CHATLOG_LINE_MAX_CHARS=240     # 单行聊天记录最大裁剪字符
ILINK_MEMORY_TOP_K=8                 # 每次检索最多注入长期记忆条数
ILINK_COMPACT_EVERY_TURNS=0          # 0 表示白天不按轮数频繁压缩（交由 04:00 深度整理）
ILINK_COMPACT_CHATLOG_CHARS=30000    # 未压缩 chatlog 达多少字符触发白天紧急兜底压缩
ILINK_MEMORY_MAX_ACTIVE=80           # 活跃长期记忆上限（超出自动去重与淘汰低分项）
ILINK_WARM_MAX_TURNS=0               # 0 表示单次热态连聊不限轮数（仅按字符兜底）
ILINK_WARM_MAX_CHARS=30000           # 单次热态连聊累计字数上限（达标后触发 warm_handoff）
LLM_RECENT_MSGS=6                    # --llm 模式每次随请求发送的最近消息条数
LLM_MSG_MAX_CHARS=600                # --llm 模式单条历史消息最大字符数
ILINK_SCHEDULE_GRACE_SECS=3600       # 本地定时提醒过期宽限期（秒）；超期的一次性提醒跳过不误发，每日任务顺延明天

# 23 小时主动推送窗口保活（每小时第 7 分钟 Cron；每次来信重新计时）
ILINK_WINDOW_NUDGE_AFTER_SECS=81000  # 22 小时 30 分
ILINK_WINDOW_TTL_SECS=82800          # 23 小时停止自动发送
ILINK_WINDOW_NUDGE_MARGIN_SECS=900   # 下一班若落进截止线前这么久的安全边距，就在当前班提前发
ILINK_WINDOW_CRON_MINUTE=7           # 必须与窗口保活 Cron 的分钟一致（默认 7）
# ILINK_WINDOW_NUDGE_TEXT="在吗～回我一句呗，不然窗口就要过期啦"
```

## 共享锁与防重机制

- `state/ilink-driver.lock`：驱动互斥锁，保证全机至多运行一个收信驱动（不会与 `daemon.py --echo` 或旧版 hook 抢消息）；
- `state/ilink-queue.lock`：队列读写锁，`daemon.py --queue-only` 追加写与 `xiaodou_queue.py` 认领/复查/超时回收严格互斥，彻底杜绝竞态丢消息；
- `state/ilink-cron-wait.lock`：微守候互斥锁，确保多轮高频 Cron 绝不重叠排队；
- `data/send_ledger.json` + `--key <message_id>`：发送幂等账本，即使极端情况下发生重试也绝不向微信重复投递。
