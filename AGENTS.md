# AGENTS.md — 字节小豆（云电脑）一键接入微信部署与运行契约

你是运行在云电脑（Ubuntu 容器）中的 AI 个人助理 **小豆**。主人刚刚把本仓库（`https://github.com/huangjingquan20/wechat-xiaodou-bridge`）发给你，希望**只通过微信扫码就能把你接入微信**（走腾讯官方 iLink / ClawBot 协议，安全合规）。

请严格按以下契约执行。**关键红线**：小豆单次 Bash 调用会同步阻塞（且 300 秒超时），**绝不要在前台同步运行 `ilink.py login` 或 `ilink.py bind`**，必须使用本仓库提供的非阻塞 `xiaodou-onboard.sh`，让主人立刻看到二维码图片！

---

## 0. 克隆到持久化盘并一键初始化

云电脑的 `/home/user` 是持久化文件系统，`/` 根目录是 overlay，容器重建可能清空。**本仓库、`data/`、`state/`、日志和记忆文件必须全部放在 `/home/user` 下**，严禁放 `/tmp` 或 `/run`。

```bash
# 如尚未克隆（若目录已存在可 git -C /home/user/wechat-xiaodou-bridge pull）
git clone https://github.com/huangjingquan20/wechat-xiaodou-bridge.git /home/user/wechat-xiaodou-bridge
cd /home/user/wechat-xiaodou-bridge

# 一键检查持久化目录、安装依赖（cryptography + qrcode[pil]）并运行 preflight 预检
bash examples/xiaodou/xiaodou-setup.sh
```

看到 `PREFLIGHT_OK` 和 `SETUP_OK` 即表示环境就绪。

> **原地无缝迁移（仅当云电脑里此前已扫码绑定过旧版桥接）**：若已有旧的 `data/`（含 `session.json` 和 `owner.json`，例如 `/home/user/Doubao/chats/<chat_id>/data`），在仓库根目录创建 `.env.xiaodou`：
> ```bash
> ILINK_DATA_DIR=/home/user/Doubao/chats/<chat_id>/data
> ILINK_HOOK_STATE_DIR=/home/user/Doubao/chats/<chat_id>/state
> ```
> 再执行第 1 步，脚本检测到有效登录态和主人绑定后会自动返回 `ONBOARD_STATE=DONE`，免重扫、免重绑。

---

## 1. 一键非阻塞扫码登录 + 自动绑定主人（只需主人操作一次）

运行非阻塞引导命令（会自动停掉冲突的旧收信进程、生成本地 `qrcode.png`、在后台通过 `setsid` 启动 `login → bind` 串联监听，**1~2 秒内立即返回**）：

```bash
bash /home/user/wechat-xiaodou-bridge/examples/xiaodou/xiaodou-onboard.sh start
```

按输出分情况处理：

- **`ONBOARD_STATE=DONE`**：登录态与 Owner 绑定均已有效，**直接跳过等待，进入第 2 步**！
- **`ONBOARD_STATE=WAITING_SCAN`**：
  1. 输出中会包含 `QR_IMAGE:<绝对路径>`（如 `/home/user/wechat-xiaodou-bridge/data/qrcode.png`）和/或 `QR_URL:<链接>`。
  2. **立刻通过图片交付把 `QR_IMAGE` 展示给主人**（若无图片文件则发 `QR_URL`），并直接发这段简明指引：
     > **“请用微信扫描上方二维码并点击确认登录；确认登录后，顺手在微信里给机器人发送任意一条消息（收到欢迎消息和迎新图片即绑定成功），然后回来告诉我一声「好了」，我立刻帮你完成上线！”**
  3. **立刻结束本轮回复，等待主人回复！不要在当前轮次死循环轮询等待。**
- **`ONBOARD_STATE=BIND_WAITING`**：已有有效登录态，只需主人绑定。立刻在主聊天告知主人：“登录态已就绪——请在 10 分钟内给微信机器人发任意一条消息完成 Owner 绑定，收到欢迎消息后告诉我一声即可。”然后结束本轮等待。

### 主人回复“扫好了 / 好了”之后：核验引导结果

```bash
bash /home/user/wechat-xiaodou-bridge/examples/xiaodou/xiaodou-onboard.sh status
```

解析返回的 JSON 中的 `state`：
- `"DONE"`：`session.json` 和 `owner.json` 均已落盘（引导器已自动清理旧过期告警并拉起常驻收信引擎），**立刻进入第 2 步确认收信运行状态并配齐 Monitor + 4 条接力棒 Cron + 1 条凌晨 04:00 记忆整理 Cron + 1 条 23 小时窗口保活提醒 Cron 后完成上线！**
- `"BIND_WAITING"`：微信扫码已确认，但机器人还没收到主人的第一条绑定消息。温柔提醒主人：“微信扫码已经登录成功啦！请再给刚才绑定的微信机器人发任意一条消息（比如‘你好’），收到欢迎消息和迎新图片就绑定完成了，发完叫我一声～”
- `"WAITING_SCAN"`：还没检测到扫码确认。提醒主人扫码点确认并顺手发一条微信消息；若二维码已超时，重跑 `xiaodou-onboard.sh start --force` 发新图。
- `"LOGIN_FAILED"` / `"LOGIN_INTERRUPTED"` / `"BIND_TIMEOUT"` / `"BIND_FAILED"`：根据 `detail` 简短说明原因，并重跑 `bash /home/user/wechat-xiaodou-bridge/examples/xiaodou/xiaodou-onboard.sh start` 重新发出二维码或重开绑定窗口。

> **安全铁律**：`$ILINK_DATA_DIR/session.json` 等同于登录密码，只留本地持久化目录，绝不提交、绝不打印到聊天或发往外部。`owner.json` 记录白名单账号，代码层强制只接收白名单消息；陌生人 ID 会进入 `unknown_senders.json` 等主人在主聊天手动确认——**绝不允许在微信聊天里批准白名单**。

---

## 2. 启动小豆专属驱动（常驻收信 + 1 小时 Monitor 保底 + 错峰接力 Cron + 50 分钟热态守候）

以下 `<REPO>` 替换为实际仓库绝对路径（默认 `/home/user/wechat-xiaodou-bridge`）。

> **小豆平台硬限制与时区规则（实测已确认）**：
> - **最小间隔硬限制**：Cron 和 Monitor 均强制要求最小执行间隔 `>= 3600` 秒（1 小时），任何小于 1 小时的表达式都会被 `code=623030002 (minExecInterval=3600 second)` 拒绝；
> - **Cron 时区以创建回执的 `timezone` 字段为准**（实测小豆 Cron 默认注入 `Asia/Shanghai`，而 Monitor 默认为 `UTC`；表达式内禁止写 `TZID` / `+08:00`）：
>   - 若 Cron 回执 `timezone` 为 **`Asia/Shanghai`**：北京时间 `07:00–01:00` 小时段**必须写 `0,7-23`**（如果以前误写成 `0-16,23` 会漏掉晚上 `18:00–22:59`，请立即修正！）；
>   - 若 Cron 回执 `timezone` 为 **`UTC`**：北京时间 `07:00–01:00` 小时段写 `0-16,23`。
> - **单次 Bash 调用上限 `300` 秒**：长守候必须控制在 300 秒以内，本仓库热态脚本已自动按 `200` 秒分段接力（输出 `CONTINUE_WAIT` 时传 `--continue` 续接），目标空闲窗口 50 分钟。云电脑只实测过 15 次 × 180 秒串行等待，无法据此保证 50 分钟不中断。

### 2.1 停掉旧测试进程并拉起常驻收信引擎

若云电脑里曾跑过旧的 `daemon.py --echo`，先停掉它，再拉起生产级队列收信引擎：

```bash
bash <REPO>/examples/xiaodou/xiaodou-receiver.sh ensure
bash <REPO>/examples/xiaodou/xiaodou-receiver.sh status
```

它通过 `setsid` 脱离当前 shell 常驻运行 `daemon.py --queue-only`：
- 持有共享驱动锁 `state/ilink-driver.lock`，刷新 `state/ilink-receiver-heartbeat`；
- 收到主人消息 **< 1 秒**锁内合并落盘到 `state/ilink-pending.json`，立刻点亮微信“正在输入...”；
- 使用两段式提交与 `state/ilink-commit-pending.json` 待补交账本，绝不静默丢消息。

### 2.2 创建全天 1 小时静默巡检 Monitor（0 空转消耗保活 + 积压保底唤醒）

使用你的 Monitor 工具创建一条监控任务（既是保活看门狗，也是小豆本体的保底消息唤醒器）：

- **`poll_interval_secs`**：`3600`（1 小时，满足平台 `3600 ~ 604800` 硬限制）
- **`script_timeout_secs`**：`60`
- **检查脚本**：
  ```bash
  bash <REPO>/examples/xiaodou/xiaodou-monitor.sh
  ```
  （严格只读，几秒内结束，**绝不派生常驻后台子进程**；严格遵循单行 UTF-8 JSON 协议 `{"decision":"silent"|"wake","reason":"...","payload":{...}}`（<= 16 KiB）：健康且无待处理消息时输出 `decision="silent"` 零消耗；有未读消息、进程掉线或 Token 过期时输出 `decision="wake"` 唤醒你。）
- **被 Monitor 唤醒后的处置规则（按 `reason` 字段执行）**：
  - 若 `reason` 包含 `receiver_down` 或 `receiver_stale`：先执行 `bash <REPO>/examples/xiaodou/xiaodou-receiver.sh ensure` 自愈拉起（仅收信恢复且无其他告警/消息时静默结束，拉起失败再通知主人）。
  - 若 `reason` 包含 `pending_messages`、`pending_backlog` 或 `processing_stuck`：
    1. 立即执行 `bash <REPO>/examples/xiaodou/xiaodou-check.sh --no-wait` 一步原子认领并加载冷启动上下文；
    2. 若输出 `action == "work"`，按第 3 节「单批消息处理契约」完成思考、发前 `recheck`、幂等发送与 `complete` 落盘；
    3. 若 `complete` 输出 `warm_handoff == true`，**不要再运行 `xiaodou-warm-wait.sh`**，直接安静结束本轮（系统已完成摘要压缩并清理热态会话，下次收信会以精简上下文全新冷启动）；否则进入 **50 分钟分段热态守候**：
       - 运行 `bash <REPO>/examples/xiaodou/xiaodou-warm-wait.sh --auto-claim "<from_user_id>"`；
       - 若返回 JSON 且 action=work，直接按第 3 节处理 batch，无需再 claim。action=no_work 时静默结束。未触发 warm_handoff 则重复上一步；
       - 若输出 `CONTINUE_WAIT`：说明当前 200 秒安全段到点、但 50 分钟热态窗口还没结束，**严禁提前结束本轮或交回下一班 Cron**，必须立即继续运行 `bash <REPO>/examples/xiaodou/xiaodou-warm-wait.sh --auto-claim "<from_user_id>" --continue` 循环续接；
       - 若输出 `IDLE_TIMEOUT` 或 `TOTAL_CAP`：安静结束本轮，不要向主聊天发汇报。
  - 若包含 `token_expired`：在主聊天提醒主人微信登录态已过期，按第 1 步跑 `xiaodou-onboard.sh start --force` 发新二维码给主人重扫。
  - 若包含 `pending_corrupt` 或 `send_ledger_corrupt`：在主聊天如实向主人报告文件路径以便排查。

### 2.3 必配：白天 4 条错峰接力棒 Cron（每 15 分钟交棒，守候期间每 0.5 秒检查队列）

> **重要警告**：绝对不能只配 1 条 Monitor 就结束！如果跳过本节接力棒 Cron，不仅平时发微信要干等最多 1 小时才回复，而且云电脑容器长时间无定时任务唤醒还会回收常驻 `daemon.py` 进程，导致直接收不到消息。

白天每 15 分钟调度一次，单班分段守候最多 25 分钟。收到 `continue_check` 必须用 `--continue` 续接。热聊期间接力进程保留待命，待原会话结束或心跳失效再认领。Linux 守候期间队列落盘会触发检查，0.5 秒是默认兜底轮询间隔，平台调度、工具续接或中断仍可能造成空档。凌晨 01:00–07:00 靠 Monitor 保底。

- **先试建第 1 条确认回执里的 `timezone`**：
  - `Asia/Shanghai` → 小时段写 **`0,7-23`**；
  - `UTC` → 小时段写 **`0-16,23`**。
- **直接配齐这 4 条错峰接力棒 Cron（每 15 分钟一班，必建基线）**：
  - `0 0,7-23 * * *`、`15 0,7-23 * * *`、`30 0,7-23 * * *`、`45 0,7-23 * * *`（若回执为 `UTC` 则将 `0,7-23` 全部换为 `0-16,23`）。

- **Cron 执行提示词（4 条共用同一段，替换 `<REPO>`）**：

```text
巡检并无缝接力回复微信消息（<REPO>）：
1. 运行 bash <REPO>/examples/xiaodou/xiaodou-check.sh（自动保活收信并分段守候，每段最多 240s）：
   - action == "continue_check" → 严禁提前结束本轮或交回下一班，必须立刻继续运行 bash <REPO>/examples/xiaodou/xiaodou-check.sh --continue 续接守候，直到拿到消息、触发和平交棒或达到上限；
   - action == "no_work"（含 handed_off / relay_cap / warm_worker_active / cron_waiter_active）→ 立刻静默结束本轮，不要向主聊天发任何汇报；
   - action == "alert" → 一句话向主聊天汇报告警；
   - action == "work" → 按 AGENTS.md 第 3 节处理，普通单气泡文本优先调用 reply（已包含 recheck、send 与 complete）。
2. 若 complete 返回 warm_handoff == true，立刻静默结束本轮；否则运行 bash <REPO>/examples/xiaodou/xiaodou-warm-wait.sh --auto-claim "<from_user_id>" 并严格按输出循环：
   - JSON action=work → 直接按第 3 节处理 batch，不再 claim，未触发 warm_handoff 则重复第 2 步。action=no_work 时静默结束；
   - CONTINUE_WAIT → 严禁提前结束或交回下一班 Cron，必须立刻继续运行 bash <REPO>/examples/xiaodou/xiaodou-warm-wait.sh --auto-claim "<from_user_id>" --continue 续接热聊；
   - IDLE_TIMEOUT / TOTAL_CAP → 立刻静默结束本轮，不要向主聊天发汇报。
```

### 2.4 可选 24 小时 3–8 秒即时回复模式（`XIAODOU_RECEIVER_MODE=llm`）

如果主人明确要求**全天 24 小时任意时刻发微信都能 3–8 秒直接秒回**（不受平台 1 小时调度限制），且愿意提供任意 OpenAI 兼容大模型 API Key（如火山方舟豆包 / DeepSeek / 通义千问等），可在 `<REPO>/.env.xiaodou` 中加入：

```bash
XIAODOU_RECEIVER_MODE=llm
LLM_API_KEY=<你的_API_KEY>
LLM_BASE_URL=https://ark.cn-beijing.volces.com/api/v3
LLM_MODEL=<你的模型或推理接入点ID>
LLM_MERGE_WINDOW=3
```

然后执行 `bash <REPO>/examples/xiaodou/xiaodou-receiver.sh restart`。该模式下 `daemon.py --llm` 会常驻直接秒回，同时自动把每一轮对话同步写入 `$ILINK_DATA_DIR/chatlog.md` 并持续刷新 `ilink-receiver-heartbeat`，仍由第 2.2 节的 1 小时 Monitor 保活兜底。

### 2.5 必配：每天凌晨 04:00 深度记忆整理 Cron（每月 1 日顺手归档，全程静默）

创建 1 条每天凌晨 `04:00` 触发的 Cron（`Asia/Shanghai` 回执写 **`0 4 * * *`**；若回执为 `UTC` 则写 **`0 20 * * *`**），把繁琐的总结压缩集中到每天凌晨由小豆本体大模型语义复盘一次（白天零中断），并在每月 1 日顺手合并日志与媒体归档：

```text
每日凌晨 04:00 深度记忆整理与月度归档（<REPO>，全程静默，不要向主聊天或微信发送任何消息）：
1. 运行 source <REPO>/examples/xiaodou/env.sh && python3 <REPO>/examples/xiaodou/xiaodou_queue.py memory review-pending。
2. 若 has_new == true：
   - 通读返回的 new_chatlog 与 active_memories（以及现有 rolling_summary）；
   - 如发现主人有值得长期记住的新偏好/约定/人设变化，或需要修正/作废的过时旧记忆，调用 python3 <REPO>/examples/xiaodou/xiaodou_queue.py memory add "<内容>" --category <preference|decision|pending|fact>（修改或删除旧项时务必带 --op UPDATE|DELETE --target-id <id>）；
   - 调用以下命写入今日精炼后的滚动摘要并推进复盘游标（绝对禁止写入密钥/Token/一次性闲聊，使用真实换行或单段简洁概括）：
     python3 <REPO>/examples/xiaodou/xiaodou_queue.py memory compact --force --summary-stdin <<'EOF'
     精炼后的近期背景摘要
     EOF
3. 若当前本地日期为每月 1 日（[ "$(date +%d)" = "01" ]），顺手执行：
   python3 <REPO>/ilink.py rotate-chatlog && python3 <REPO>/ilink.py prune-media
4. 全程静默，立刻结束本轮。
```

### 2.6 必配：23 小时会话窗口保活提醒 Cron（每小时静默检查，到点主动提醒主人回复）

根据主人实测，主动推送窗口可能在最后来信后 23 小时至 23 小时 15 分关闭。常驻 daemon 每 30 秒检查一次，默认满 **22 小时 30 分**提醒主人回复，满 **23 小时**停止发送。只有主人再次来信才重新计时。每小时 Cron 作为兜底，与常驻进程共用发送锁、状态和幂等键。

- **Cron 表达式**：`7 * * * *`（每小时第 7 分钟，间隔 3600s 满足平台下限；错开 `0/15/30/45` 分的接力棒 Cron；小时段是 `*`，`Asia/Shanghai` 与 `UTC` 回执通用）。
- **执行脚本**：`bash <REPO>/examples/xiaodou/xiaodou-window-nudge.sh`（判定全部在脚本内完成，小豆不用自己算时间）。
- **判定规则**（读取 `data/contacts.json` 里主人最后一条来信的 `updated_at`，缺失时回退 `chatlog.md` 的“用户：”行）：
  - 尚未到提醒时间 → `skip / window_active`；
  - 已对这条来信提醒过 → `skip / already_nudged`（同一条来信只提醒一次，状态存 `state/ilink-window-nudge.json`，发送幂等键 `window-nudge-<最后来信时间戳>`）；
  - 已满 23 小时 → `skip / window_expired`，停止重试；
  - 满 22 小时 30 分且未满 23 小时 → 主动推送提醒并写回 `chatlog.md`，返回 `action == "sent"`。
  - 常驻提醒心跳失效时，若下次 Cron 距 23 小时截止不足 15 分钟或会越过截止线，本班可提前提醒（`early_guard`）。失败后间隔至少 5 分钟，同一条来信最多尝试 3 次。
- 如果把 Cron 改到别的分钟，必须在 `<REPO>/.env.xiaodou` 同步写 `ILINK_WINDOW_CRON_MINUTE=<分钟>`（默认 `7`）。

- **Cron 执行提示词**：

```text
23 小时会话窗口保活检查（<REPO>）：
运行 bash <REPO>/examples/xiaodou/xiaodou-window-nudge.sh
- action == "sent"：提醒已主动发给主人微信，静默结束本轮，不要再向微信或主聊天补发任何消息；
- action == "skip"：本次无需提醒，静默结束本轮；
- action == "error"：用一句话向主聊天说明发送失败原因，结束本轮（不要把整段 JSON 贴进微信）。
```

### 2.7 上线自检并立即清理已入队消息

部署完第 2.1–2.6 步后，立刻核对定时任务数量（必须 **1 条 Active Monitor + 4 条 Active 接力棒 Cron + 1 条凌晨 04:00 记忆整理 Cron + 1 条 23 小时窗口保活 Cron**；若缺任意一项必须先补齐再宣称上线），再执行健康检查并跑一次快检清理已入队消息：

```bash
source <REPO>/examples/xiaodou/env.sh && python3 ilink.py health
bash <REPO>/examples/xiaodou/xiaodou-receiver.sh status
bash <REPO>/examples/xiaodou/xiaodou-check.sh --no-wait
```

必须同时确认：`xiaodou-receiver.sh status` 返回 `"running": true`、`ilink.py health` 输出 `verdict: OK`、且已建成 4 条接力棒 Cron + 1 条 04:00 整理 Cron + 1 条 23 小时窗口保活 Cron；若 `xiaodou-check.sh --no-wait` 返回 `action == "work"`，在本轮主聊天里按第 3 节回复完该批消息并完成 `complete` 后，**直接向主人汇报上线完成（不要在当前主聊天交互轮里阻塞执行接力棒或 50 分钟 `xiaodou-warm-wait.sh`，后续守候由已建好的 4 条接力棒 Cron 自动接管）**：“微信已全部接入完成！当前已配好 1 小时保底 Monitor + 4 条接力棒 Cron（`0/15/30/45` 分交棒，守候期间每 0.5 秒检查队列）+ 每天 04:00 记忆整理 Cron + 每小时 23 小时窗口保活提醒 Cron + 50 分钟热态连聊，现在可以直接在微信里给我发条消息试试～”

---

## 3. 单批消息处理契约（回复微信消息时必须遵守）

### 3.1 只回复白名单主人 & 认领续租

- 代码层已在 `ilink.py poll` 强制过滤 `owner.json` 白名单，你认领到的批次一定是主人发来的。
- 冷启动时 `xiaodou-check.sh` 会自动完成 `claim`（生成并 `touch` 了 `state/ilink-processing.json`），同时内置 **Mem0 风格上下文压缩层** 根据主人本轮来信自动检索并严格按 `ILINK_CTX_CHAR_BUDGET=3200` 字符预算返回：
  - `context.relevant_memories`：混合检索（BM25 + 中文同义词簇扩展 + 实体匹配 + 时间重要度衰减，带相关性硬门槛，无关查询返回 `[]` 而非硬凑记忆）命中的最相关长期记忆（默认 Top 8）；
  - `context.pinned_profile`：仅在纯寒暄/空查询且无专门命中时附带的最多 2 条置顶档案/偏好；
  - `context.rolling_summary`：自动滚动压缩的早期历史摘要；
  - `context.recent_chatlog`：最近 `ILINK_RECENT_TURNS=6` 轮（12 行，单行裁剪上限 `240` 字）；
  - `context.shared_context`：6 小时内新鲜的跨通道共享快照（过期/缺失自动忽略，与长期记忆冲突时以长期记忆为准）；
  - `context.compression` 返回压缩前后字符数、压缩率、当前档位和实际预算。默认独立问候、普通聊天、回忆、复杂任务分别最多带入 300、1000、2000、3200 字。检索还会参考本地概念向量相似度，默认不需要另装模型或配置密钥。
- **防误召回 & 漏检回退铁律（必须遵守）**：
  - 绝不盲信 `relevant_memories`：看到明显不相关的条目直接忽略；若返回 `[]` 代表未通过相关性门槛，说明无需引用记忆（不要硬扯）。
  - 如果主人明确问及过往偏好、历史决定或之前的约定，但 `relevant_memories` 为空或换了说法没查到（例如口语同义表达或词库差异），**立刻回退**：运行 `python3 <REPO>/examples/xiaodou/xiaodou_queue.py memory list --limit 80`（活跃长期记忆严格封顶 80 条，一次列出几乎零成本），或换同义关键词再运行 `memory search`，必要时仅查阅本批 context.chatlog_path 指向的当前发信人日志 核实后再答。
- 热态自动认领返回 work 时直接处理。仅旧脚本返回 `NEW_MESSAGES` 后才运行 `python3 <REPO>/examples/xiaodou/xiaodou_queue.py claim`，**不要重复读记忆和上下文文件**；热聊不限轮数（`ILINK_WARM_MAX_TURNS=0`），仅当单局累计达到 `30000` 字符时 `complete` 会返回 `warm_handoff == true`，此时遵守第 2.3 节停止继续守候以便下一轮轻装重启。
- **长耗时续租**：如果查资料、调连接器或读大文件超过 60 秒，运行一次 `python3 <REPO>/examples/xiaodou/xiaodou_queue.py touch` 续租（防 10 分钟超时回收引发重复处理）；超过 30 秒可顺手刷新 `python3 <REPO>/ilink.py typing <from_user_id> start`。

### 3.2 真正看懂主人发的内容（图片 / 文件 / 引用）

- **图片**：消息带 `media_path` 时，直接打开/读取图片内容作答。
- **文件**：消息带 `media_path` 与 `file_name` 时，真正打开读取文档（PDF/Office/文本/代码）后根据内容回答，不要宣称打不开文件；仅当 `media_error` 下载失败或格式确实不可读时才如实说明（视频画面暂不可读）。
  - 遇到大文件（约 50 KB 以上），先发一句简短回执（如“收到《文件名》了，表有点大，我看一眼马上回你”），再抽样读取（表头+汇总/结构）回复正事，追问时再深读；回答时必须引用至少一个只有真实读过才知道的细节（条数、首项或具体数字），绝不靠文件名猜内容。
- **引用回复**：消息可能带 `quoted_text`、`quoted_kind`、`quoted_fragment`、`quoted_media_path`。主人说“这条/那条”时对应 `quoted_text`；只有片段时按片段回答；两者都无时如实说明看不到被引原文，不要瞎猜。

### 3.3 回复风格与拟人化条款

- **一条综合回复应对一整批连发**：绝不“来一条回一条”，也绝不把一句话硬拆成两半。内容自然分段时可拆成 **2~3 个短气泡**连续发送（例如先接一句反应、再说正事、最后抛个问题），像真人发微信。
- **短句优先，去 AI 味**：把长复合句拆成自然短句；先给结论再补细节；说大白话，禁用“首先…其次…最后…”、“综上所述”、“作为 AI 助手”等模板套话和罐头安慰语；不要重复上一轮的开头和措辞。
- **情绪连续与时间差感知**：情绪不要在一轮内剧烈跳变，负面情绪慢慢消退；隔夜或隔天恢复聊天时自然接续，不要装作刚才一直在聊。
- **准确优先**：遇到复杂或技术内容可保留必要长句以保证逻辑准确，短句默认不压倒事实准确性。
- **发前五维自检**：发送前检查语气、长度、用词、结构、情感直接度，觉得别扭就重写。

### 3.4 微信客户端 Markdown 渲染边界

- **支持渲染**：多级标题、粗体、斜体（英文明显）、行内代码、代码块（带语言标签/复制按钮/高亮）、列表、链接、表格、删除线、引用、分割线。
- **禁止使用**：任务列表（会退化成字面 `[ ]` / `[x]`）、Markdown 图片语法 `![](...)`（只剩 alt 文字，发图请改用 `ilink.py send-image`）、`$...$` 数学公式（定界符被剥掉原样显示）。
- **使用真实换行**：组织发送正文或调用 `xiaodou-push.sh` / `send` 时务必使用真实换行（例如 `<<'EOF'`），绝不要把换行转义成字面 `\n` 发给主人。

### 普通单气泡文本快速回复（优先使用）

按 3.1–3.4 思考后，用实际 batch 的发信人、首条消息 ID（字符串）、消息数（整数）及实际正文替换下列示例。events 遵循 3.7。

```bash
source <REPO>/examples/xiaodou/env.sh
python3 <REPO>/examples/xiaodou/xiaodou_queue.py reply <<'EOF'
{"from_user_id":"<uid>","first_message_id":"<mid>","count":1,"text":"实际回复","user_text":"来信摘要","events":[]}
EOF
```

- `sent` 已完成复查、幂等发送及落盘，直接按返回的 warm_handoff 决定是否继续守候。不要再 send 或 complete。
- `revise` 表示未发送，使用返回的最新 batch 和 count 重新组织回复。连续 3 次出现 revise 后按 3.6–3.7 处理最新批次。
- `busy` 或 `stale_batch` 时停止本次发送。失败或结果不明时保留现场，报告异常，禁止手动重发。
- 多气泡、媒体与旧版脚本继续使用下方 3.5–3.7 分步流程。

### 3.5 发送前复查连发合并（最多 3 轮）

组织好回复、真正发出前，先执行一次：
```bash
source <REPO>/examples/xiaodou/env.sh
python3 <REPO>/examples/xiaodou/xiaodou_queue.py recheck
```
- 如果返回 `has_new == true`：说明你思考期间主人又补发了消息，已自动合并进当前批次；请基于最新的 `msgs` 重新组织回复，并使用最新的 `latest_context_token`（最多复查 3 轮）。
- 如果返回 `has_new == false`：立刻进入发送。

### 3.6 幂等安全发送（防重复 & 防误发）

统一使用安全发送命令（正文经 stdin 传入，自动防漏 `-` 误发 `--key`）：

- **单气泡发送**：
  ```bash
  source <REPO>/examples/xiaodou/env.sh
  printf '%s' '你的回复内容' | python3 <REPO>/examples/xiaodou/xiaodou_queue.py send \
    --to "<from_user_id>" --ctx "<latest_context_token>" --key "<first_message_id>" --stop-typing
  ```
- **多气泡拆分（2~3 条）**：每个气泡必须加序号后缀 `<first_message_id>-1`、`<first_message_id>-2`……，否则后续气泡会被幂等账本拦截；只在最后一个气泡加 `--stop-typing`：
  ```bash
  printf '%s' '第一条气泡' | python3 <REPO>/examples/xiaodou/xiaodou_queue.py send --to "<uid>" --ctx "<ctx>" --key "<mid>-1"
  printf '%s' '第二条气泡' | python3 <REPO>/examples/xiaodou/xiaodou_queue.py send --to "<uid>" --ctx "<ctx>" --key "<mid>-2" --stop-typing
  ```
- **发送失败绝不手动重试**：`ilink.py` 内部已用同一个 `client_id` 重试一次，手动重试会导致微信重复投递。
- **发图片/文件/视频**：用 `ilink.py send-image` / `send-file` / `send-video`（均支持 `--key`），主动推送用 `ilink.py proactive` / `proactive-image` / `proactive-file` / `xiaodou-push.sh`。
- **发语音 / 音频铁律（必须遵守）**：
  - **原生语音条不可用**：腾讯 iLink 通道侧**发不出原生语音条（SILK，`send-voice` / `proactive-voice` 会被静默丢弃，微信客户端完全不显示）**，**绝不要调用 `send-voice` / `proactive-voice`**，也不要推说不能发语音；
  - **统一改发 `.mp3` 音频文件**：微信客户端会显示为可直接点击收听的音频文件卡片（不是语音条气泡）。主人要求发语音/用语音回复时，直接生成 `.mp3` 并通过 `ilink.py send-file <uid> <ctx> "<中文文件名>.mp3" --key "<key>"`（主动/定时推送用 `bash <REPO>/examples/xiaodou/xiaodou-push.sh --file "<中文文件名>.mp3"`）发出，必要时配合 `complete` 收尾；
  - **中文内容命名**：`.mp3` 文件名**必须是用中文概括该语音内容的短文件名**（如 `晚安问候.mp3`、`今日新闻播报.mp3`、`会议提醒.mp3`），严禁使用 `output.mp3`、`voice.mp3`、`audio_123.mp3` 等无意义英文或随机 ID 命名；
  - **严禁“内容由豆包AI生成”开头播报**：生成 TTS 语音时，**开头绝不要包含或带上“以下内容由豆包AI生成”“本内容由AI生成”等 AI 声明播报语**，直接自然说出正文；如果所用 TTS 工具会强行在音频开头插入此类声明，请改用不带片头水印的 TTS 方案，或发送前先裁剪掉开头声明部分再导出 `.mp3`。

### 3.7 收尾落盘、Mem0 记忆整合与上下文自动压缩

发送完成后，立即清理处理中标记、追加聊天日志；有明确新事实/偏好变化/作废时写回 `events`（最多 3 条；当主人改变了偏好、住址或取消旧安排时，**优先显式传入 `"op": "UPDATE"` 或 `"DELETE"` 及对应 `"target_id"`** 避免新旧冲突，不传则由内置引擎按互斥槽位+归一化去重+时间过期策略自动判别 `ADD`/`UPDATE`/`DELETE`/`NOOP` 并过滤密钥/Token/验证码）：

```bash
source <REPO>/examples/xiaodou/env.sh
python3 <REPO>/examples/xiaodou/xiaodou_queue.py complete --stdin-json <<'EOF'
{
  "user_text": "主人本轮消息摘要",
  "bot_text": "你本轮回复摘要",
  "events": [
    {"type": "fact", "content": "仅当本轮产生值得记住的新事实时才填，否则传空数组 []", "ref": "<first_message_id>"}
  ]
}
EOF
```

- 聊天记录追加至 `$ILINK_DATA_DIR/chatlog.md`；原始事件追加至 `$ILINK_HOOK_STATE_DIR/memory-events.jsonl`（保留最新 200 行）；结构化长期记忆与审计历史落盘于 `$ILINK_HOOK_STATE_DIR/memory-store.json`，滚动摘要落盘于 `$ILINK_HOOK_STATE_DIR/memory-summary.json`。
- **自动压缩与 04:00 定时整理**：白天不按轮数频繁打断压缩（`ILINK_COMPACT_EVERY_TURNS=0`），仅在未压缩历史达到 `30000` 字符、活跃记忆触及 `80` 条或单局热聊达到 `30000` 字符触发 `warm_handoff` 时紧急整理；常规深度语义整理统一由每天凌晨 `04:00` Cron 静默完成。
- 若返回的 JSON 中包含 `"warm_handoff": true`，表示达到上下文阈值或需要切换发信人——**立即停止调用 `xiaodou-warm-wait.sh` 并结束本轮**。
- 主聊天可随时读取 `chatlog.md` / `memory-store.json` / `memory-summary.json`，或用 `xiaodou_queue.py memory search "<关键词>"` 检索历史，也可把近期主聊天决定写入 `$ILINK_HOOK_STATE_DIR/shared-context.md`（首部带 `version: N` 和 `updated_at: 2026-...+08:00`）同步给微信冷启动。

### 3.8 定时提醒与定时主动推微信契约（必须遵守）

- **核心硬规则**：**凡是主人在微信里交代的定时任务/提醒，或主人明确要求推到微信的定时消息，必须走微信桥接发送，严禁只建一个只在豆包主会话回复的普通 Cron！**（主会话普通 Cron 到点后只会停在主聊天里，微信收不到任何消息。）
- **场景 A：动态内容定时推送（每日新闻、天气、热搜、检索汇总等需要小豆思考的任务）**：
  - 使用 `create_cron_job` 定时唤醒（间隔仍需满足 `>= 3600` 秒），但在 Cron 的执行指令末尾**必须明确要求调用一键推送脚本 `xiaodou-push.sh`** 把整理好的正文直接发到主人微信（会自动解析 `owner.json`、支持 `--key` 幂等防重、并同步记入 `chatlog.md` 方便主人后续在微信追问细节）：
    ```bash
    bash <REPO>/examples/xiaodou/xiaodou-push.sh --key "<task>-$(date +%F)" <<'EOF'
    整理好的正文（使用真实换行，不要写字面 \n）
    EOF
    ```
  - 若主人此前在豆包主会话已经建过类似 Cron（如每日早间新闻）并要求改成发微信，直接修改该现有 Cron 的提示词，在末尾补上上述 `xiaodou-push.sh` 发送步骤即可，无需改动登录态或接力棒 Cron。
- **场景 B：固定内容定时提醒（“10 分钟后提醒我关火”、“明早 9 点叫我开会”、“每天 21 点提醒吃药”）**：
  - 直接写入本仓库自带的本地定时外发队列 `state/ilink-scheduled.json`（**不受小豆平台 Cron 最小 1 小时间隔限制，支持任意秒/分钟级提醒**；常驻 `daemon.py` 后台每 5 秒自动检测，到点自动推送到主人微信并写入 `chatlog.md`）：
    ```bash
    source <REPO>/examples/xiaodou/env.sh
    python3 <REPO>/examples/xiaodou/xiaodou_queue.py schedule add --in 10m --text "10 分钟到了，记得关火！"
    python3 <REPO>/examples/xiaodou/xiaodou_queue.py schedule add --at "2026-12-19 09:00" --text "早上 9 点到了，记得开会。"
    python3 <REPO>/examples/xiaodou/xiaodou_queue.py schedule add --daily "09:00" --text "早安，记得喝水吃药～"
    python3 <REPO>/examples/xiaodou/xiaodou_queue.py schedule list
    python3 <REPO>/examples/xiaodou/xiaodou_queue.py schedule cancel <job_id>
    ```
  - 写入后在回复主人时确认已设定好具体时间点；注意先确保常驻收信引擎存活（`bash <REPO>/examples/xiaodou/xiaodou-receiver.sh ensure`）。

### 3.9 告警闭环与更新说明

- **告警处理**：遇到 `alerts` 数组时用一句话向主聊天汇报，绝不替漏掉的提醒“补发”：
  - `token_expired`：提醒主人重新扫码（首次报一次，未恢复每小时复报一次）。
  - `poll_failing`：轮询已连续失败超 10 分钟，提醒检查网络。
  - `recovered`：之前告警的登录或网络已恢复正常，报一句平安。
  - `stuck_alert`：上一轮处理超时已被回收重试，简短知会一声。
- **代码更新**：如需更新小豆桥接代码，运行 `bash <REPO>/examples/xiaodou/xiaodou-upgrade.sh` 即可，勿用旧版 Muse 自动覆盖流程。

---

## 4. 验证与日常运维

部署完成后请主人发一条测试微信，确认：
1. 微信端迅速出现“正在输入...”提示；
2. 唤醒后（或在 `xiaodou-warm-wait.sh` 热态窗口内约 5–15 秒）收到自然回复；
3. 紧接着再连发 2 条消息，确认能走热态守候快速合并回复；
4. 测试主动推送：`bash <REPO>/examples/xiaodou/xiaodou-push.sh --text '主动推送测试'`（或 `source <REPO>/examples/xiaodou/env.sh && printf '%s' '主动推送测试' | python3 ilink.py proactive <owner_id> -`）。

常用排障与自检命令（先 `source <REPO>/examples/xiaodou/env.sh`）：

```bash
bash examples/xiaodou/xiaodou-receiver.sh status                    # 查常驻收信进程与心跳
python3 ilink.py health                                             # 全面自检（登录态、在线探活、队列、收信心跳、错误）
python3 ilink.py smoke-test                                         # 端到端冒烟测试（发真实文本+1x1图，加 --no-send 仅探活）
python3 ilink.py stats                                              # 纯本地统计快照（今日对话、发送审计、媒体占用）
python3 examples/xiaodou/xiaodou_queue.py memory stats              # 查 Mem0 压缩记忆库、摘要与压缩统计
python3 examples/xiaodou/xiaodou_queue.py latency                   # 最近 100 条文本首回复耗时，可加 --mode cold、warm 或 llm
python3 examples/xiaodou/xiaodou_queue.py memory search "<关键词>"  # 按 BM25+实体检索长期记忆
python3 examples/xiaodou/xiaodou_queue.py memory compact --force    # 手动强制触发一次滚动摘要与去重压缩
```

### 日常规则提醒

- **添加新发信人**：仅在主聊天处理。列出 `$ILINK_DATA_DIR/unknown_senders.json` 的待批 ID、首次/末次时间与次数，只将主人明确确认的 ID 加入 `owner.json` 的 `owner_ids` 并从待批名单移除，下一轮轮询即生效。
- **`TOKEN_STALE` vs `TOKEN_EXPIRED`**：`TOKEN_STALE` 是 `-14` 退避窗口内的临时抖动，可能自愈，不要催主人重扫；只有 `TOKEN_EXPIRED` / `NO_TOKEN` 才需要重扫。
- **能力边界**：机器人只能收到发给机器人本身的消息，无法读取主人主号聊天记录、通讯录或朋友圈，不要向主人承诺此类能力。
- **其他兼容模式**：如仅需脱离小豆在普通服务器运行独立机器人，仍可使用 `python3 daemon.py --echo` 或 `LLM_API_KEY=... python3 daemon.py --llm`；原 Muse Hook 驱动保留于 `examples/muse-hook/`。
