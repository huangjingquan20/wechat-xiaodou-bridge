# 第 2 课：协议与多模态引擎——深扒 ilink.py 如何与腾讯官方服务器对话

> **本课学习目标**
> 1. 掌握腾讯 iLink / ClawBot 协议的 HTTP 鉴权头、核心 API 端点和长轮询（Long-Polling）通信原理。
> 2. 看懂微信图片、文件、视频和语音背后的 **AES-128-ECB + PKCS7 加密** 与 **HTTP Range 断点续传**。
> 3. 记住实测验证过的通道边界（语音条发送限制、视频大小限制、微信客户端 Markdown 渲染边界），以及引用还原、送达回声和 Token `-14` 退避机制。

---

## 1. 不靠逆向，靠什么和微信服务器说话？

打开 `ilink.py`（全项目最核心的协议客户端，共 4010 行），前 100 行就亮明了所有底牌：

- **API 根地址**：`BASE_URL = "https://ilinkai.weixin.qq.com"`
- **CDN 媒体地址**：`CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"`
- **依赖极其轻量**：所有 HTTP 请求直接基于 Python 标准库 `urllib.request`，只用到了一个外部密码学库 `cryptography` 来做 AES-ECB 加解密。

### 1.1 请求头里的「暗号」（`headers()`）

每次调用 `api(method, path, body, token)`，客户端都会在 HTTP Header 中带上固定标识：

| Header 字段 | 取值规则 | 作用 |
| :--- | :--- | :--- |
| `Content-Type` | `application/json` | 统一 JSON 荷载 |
| `AuthorizationType` | `ilink_bot_token` | 声明这是官方 Bot Token 认证类型 |
| `X-WECHAT-UIN` | 随机 32 位无符号整数转字符串后 Base64 | 每次请求生成的临时 UIN 标识 |
| `Authorization` | `Bearer <bot_token>` | 扫码登录成功后持久化在 `data/session.json` 里的访问令牌 |

### 1.2 五大核心接口端点

| 接口路径 | HTTP 方法 | 对应 `ilink.py` 能力 |
| :--- | :--- | :--- |
| `ilink/bot/get_bot_qrcode?bot_type=3` | `GET` | 申请登录二维码（返回 `qrcode`、`qrcode_img_content`） |
| `ilink/bot/get_qrcode_status?qrcode=<id>` | `GET` | 轮询扫码确认状态（`confirmed` / `expired` / `canceled` / `binded` / 重定向与风控校验） |
| `ilink/bot/getupdates` | `POST` | 携带 `get_updates_buf` 游标进行 HTTP 长轮询拉取新消息与机器人回声 |
| `ilink/bot/sendmessage` | `POST` | 发送文本或多媒体消息（支持携带 `context_token` 回复与 `client_id` 幂等去重） |
| `ilink/bot/getuploadurl` | `POST` | 申请微信 CDN 媒体上传授权参数（`upload_param` / `upload_full_url`） |

---

## 2. 没有公网 IP 和 Webhook，怎么做到实时收信？

很多同学会好奇：小豆云电脑是一个内网容器，既没有公网域名，也没有配置 HTTPS Webhook 回调，腾讯服务器是怎么把微信消息送过来的？

答案在 `cmd_poll()` 里——**HTTP 长轮询（Long-Polling）**：

1. 客户端拿着本地保存的增量游标 `cursor`（即 `get_updates_buf`），调用 `POST ilink/bot/getupdates`，HTTP 超时设置为 **40 秒**。
2. 腾讯服务器收到请求后**不会立刻返回空结果**，而是把这条连接挂起等待；一旦主人发送微信消息，服务端**毫秒级立即返回**这条新消息以及新的 `get_updates_buf`。
3. 如果 40 秒内一直没消息，连接正常返回空列表，外层的 `daemon.py` 紧接着发起下一轮 `getupdates`——就像一根不断续接的电话线，从而实现**无需公网服务器、却有准推送级的秒级感知**。

> **为什么还要带 `context_token`？**
> 每次收到主人发来的消息，`ilink.py` 都会把最新的 `context_token` 合并写入 `data/contacts.json`（注意是 **合并更新 `update()` 而非整条覆盖**，以免把缓存的 `typing_ticket` 搞丢）。回消息时带上 `context_token` 属于会话内回复；主动推送时则从 `contacts.json` 读取缓存的 `context_token`（若遇 `ret == -2` 或 `"prepare failed"` 说明 token 过期，自动去掉 `context_token` 重试一次）。

---

## 3. 多模态加解密与 CDN 传输全链路

微信里传的图片、语音、文件、视频，**并不是直接把字节流塞进 `sendmessage` 的 JSON 里**，而是全部走微信 C2C 加密 CDN，加密算法为 **AES-128-ECB + PKCS7 填充**。

### 3.1 消息类型枚举 vs 上传类型枚举（实战大坑）

在 `ilink.py` 的 `_upload_media()` 里专门有一句注释提醒了一个极其容易写错的映射关系：

| 媒体种类 | 消息体 `MessageItem.type` | `getuploadurl` 的 `media_type` | 解密后默认扩展名 |
| :--- | :---: | :---: | :--- |
| **文本 (TEXT)** | `1` | — | — |
| **图片 (IMAGE)** | `2` | `1` | `.jpg` |
| **语音 (VOICE)** | `3` | `4` | `.silk` |
| **文件 (FILE)** | `4` | `3` | 按原文件名后缀（缺省 `.bin`） |
| **视频 (VIDEO)** | `5` | `2` | `.mp4` |

可以看到，除了文本外，**消息里的 `type` 和申请上传时的 `media_type` 是两套完全不同的枚举数字**！代码里必须用 `{2: 1, 3: 4, 4: 3, 5: 2}[media_type]` 做显式转换。

### 3.2 加密上传与 Range 断点续传全流程

1. **出站上传（`_upload_media`）**：
   - 生成随机 16 字节 AES 密钥 `key` 和随机 128 位 `filekey`；
   - 读取文件全量字节（前置检查 **`MEDIA_MAX_BYTES = 100 MB`** 防内存爆炸），用 `_aes_ecb_encrypt` 加密；
   - 计算明文 MD5 和密文大小，调 `ilink/bot/getuploadurl` 拿到上传地址；
   - 把密文 `POST` 到微信 CDN，从响应头 **`x-encrypted-param`** 提取出下载凭证；
   - 构造 `CDNMedia` 时，注意 `aes_key` 要传 **`base64(aeskey_hex.encode("ascii"))`**（即先转 32 位十六进制 ASCII 字符串，再做 Base64 编码），这在 `_parse_aes_key` 中有 16 字节与 32 字节 hex 双兼容校验。
2. **入站下载（`download_media_item` + `_http_get_range`）**：
   - 解析 `full_url` 或用 `encrypt_query_param` 拼出 CDN 下载 URL；
   - 遇到弱网 `IncompleteRead` 时，通过 HTTP `Range: bytes=<len>-` 头触发 **`206 Partial Content` 断点续传**（最多重试 4 次，间隔退避 `2 * (attempt + 1)` 秒）；
   - 下载过程同样卡死 `100 MB` 上限（防止服务端省略或虚报 `Content-Length` 撑爆内存）；
   - 解密后写入 `data/media/<时间戳>_<随机hex>.<ext>`，并调用 `os.chmod(path, 0o600)` 锁定文件仅当前用户可读。
   - 还有一个工程细节：`download_media_item` 的所有错误日志**只允许打印到 `stderr`**，绝对不能污染 `stdout`——因为 `cmd_poll()` 的 `stdout` 是给下游程序解析的纯净 JSON 通道！

```mermaid
sequenceDiagram
    participant Bot as ilink.py (本地进程)
    participant API as iLink API (ilinkai.weixin.qq.com)
    participant CDN as 微信 C2C CDN (novac2c.cdn.weixin.qq.com)

    Note over Bot,CDN: 出站场景: 发送图片 / 文件 / 视频 (上限 100 MB)
    Bot->>Bot: 生成随机 16字节 AES 密钥 + AES-128-ECB + PKCS7 加密
    Bot->>API: POST ilink/bot/getuploadurl (带映射后的 media_type 与 rawfilemd5)
    API-->>Bot: 返回 upload_full_url 或 upload_param
    Bot->>CDN: POST 密文流 (application/octet-stream)
    CDN-->>Bot: 响应头返回 x-encrypted-param 下载参数
    Bot->>API: POST ilink/bot/sendmessage (携带 encrypt_query_param + base64(aeskey_hex))

    Note over Bot,CDN: 入站场景: 接收微信多模态文件
    API-->>Bot: getupdates 返回 media.encrypt_query_param + aes_key
    loop 最多 4 次 Range 断点续传 (206 Partial Content)
        Bot->>CDN: GET 下载密文 (Range: bytes=已收字节-)
        CDN-->>Bot: 返回分片密文 (校验总长 <= 100 MB)
    end
    Bot->>Bot: _aes_ecb_decrypt 解密落盘至 data/media/ (chmod 0600)
```

![微信多图识别与自然回复实测效果](../docs/demo-chat-2.jpg)
*▲ 实测截图：微信端一次性给「小豆 AI」发送 3 张图片，小豆真实读取全部图片内容并逐张描述回复（来自 `docs/demo-chat-2.jpg`）。*

---

## 4. 实测出来的通道边界（做视频最干货的避坑素材）

仓库在 `README.md`、`AGENTS.md` 和 `ilink.py` 源码注释里沉淀了大量真机实测结果，非常重要：

### 4.1 多媒体发送边界
- **图片**：支持正常收发（`send-image` / `proactive-image`），迎新图片可无损直传。
- **语音 / 音频（必踩坑）**：
  - **收语音**：腾讯服务端通常自带语音转写文本，入站 `voice_item` 会同时给出 `text`（转写文本）和 `playtime`，还会下载 `.silk` 原始文件；
  - **发语音**：虽然代码保留了 SILK@24kHz 的 `send-voice`，但实测证实 **iLink 通道会静默丢弃出站原生语音条**（接口返回成功，微信客户端却完全不显示）！
  - **推荐绕行规范**：收到发语音请求时直接用 **`send-file` / `proactive-file` / `xiaodou-push.sh --file` 发送 `.mp3` 音频文件**（微信聊天窗里显示为音频文件卡片，点开即可播放，不是语音条气泡）；且 `.mp3` 文件名必须使用概括语音内容的简洁中文名（如 `晚安问候.mp3`），生成 TTS 时开头禁止带“以下内容由豆包AI生成”类声明播报。
- **视频**：实测支持发送 **不大于 256 KB** 的小视频文件（`send-video` / `proactive-video`）。

### 4.2 微信客户端 Markdown 渲染边界
微信里的机器人气泡其实自带相当不错的 Markdown 渲染器，但有明确边界（见 `AGENTS.md` 第 3.4 节）：
- **支持渲染**：多级标题、粗体、斜体（英文更明显）、行内代码、**带语言标签和复制按钮的代码块**、列表、超链接、表格、删除线、引用块、分割线。
- **禁止使用**：
  1. 任务列表 `- [ ]` / `- [x]`（会退化成丑陋的字面方括号）；
  2. Markdown 图片 `![](url)`（只会显示 alt 文字，发图必须走 `send-image`）；
  3. `$...$` LaTeX 数学公式（定界符被剥掉原样暴露）；
  4. **严禁转义 `\n`**：组装命令行正文必须用 `<<'EOF'` 真实换行，否则微信气泡里会出现满屏字面 `\n`。

---

## 5. 引用还原、送达回声与 Token `-14` 容错机制

除了收发消息，`ilink.py` 还有三个提升“高级感”和稳定性的隐藏组件：

1. **引用回复还原（`data/quote_cache.json`）**：
   - 主人在微信里长按某条历史消息点「引用」并问“这条什么意思？”，协议只带一个 `ref_msg_id` 或 `svr_id`。
   - `ilink.py` 在本地维护了一个最多 **10,000 条、有效期 30 天**的引用缓存（采用懒加载，只在消息包含 `ref_msg` 时才读取磁盘），并且会动态学习 `svr_id -> msg_id` 的映射。无论是主人自己发的还是机器人以前发的文本/图片/文件，都能自动还原出 `quoted_text`、`quoted_kind` 与 `quoted_media_path`。
2. **异步送达回声校验（`data/delivery_pending.json`）**：
   - 发完消息拿到 `message_id` 后会登记进 `delivery_pending.json`（保留上限 200 条）。后续 `getupdates` 收到 `message_type == 2`（机器人自身发送的消息回声）时，自动核销确认消息真正在微信侧落袋；超时 120 秒未见回声则会记为 `no_echo` 供健康诊断。
3. **Token `-14` 抖动退避状态机（`TOKEN_STALE` vs `TOKEN_EXPIRED`）**：
   - 早期遇到接口返回 `code == -14` 就立刻告警催主人重扫二维码，结果偶尔一次服务端临时抖动就折腾人。
   - 现在改为两段判定：首次见到 `-14` 时写入 `data/token_stale.json` 记录 `first_seen`，在 **`TOKEN_STALE_WINDOW = 3600` 秒（1 小时）** 退避窗口内只打印 `TOKEN_STALE`（退出码 `3`），系统保持静默继续尝试轮询等待自愈；只要任意一次调用成功就立刻删除标记恢复正常；只有连续 `-14` 超过 1 小时，才真正打印 `TOKEN_EXPIRED`（退出码 `2`）并通知主人重新扫码。

```mermaid
stateDiagram-v2
    [*] --> Healthy: 扫码登录写入 session.json
    Healthy --> TokenStale: 接口返回 code == -14
    TokenStale --> Healthy: 3600s内任意请求成功 -> 清除 token_stale.json
    TokenStale --> TokenStale: 持续 -14 且耗时 < 3600s (返回 TOKEN_STALE, 静默容错)
    TokenStale --> TokenExpired: 连续 -14 >= 3600s (返回 TOKEN_EXPIRED)
    TokenExpired --> Healthy: 主人重新扫码 -> 覆盖新 bot_token
```

---

## 6. 本课知识卡片

- **通讯方式**：`ilinkai.weixin.qq.com` 官方 HTTP 接口 + 40 秒 `getupdates` 长轮询，零公网 IP 也能秒收。
- **文件安全**：微信 CDN 走 **AES-128-ECB + PKCS7** 加密，支持 `Range` 断点续传与 100 MB 内存保护上限，落盘权限 `0600`。
- **最实用绕行技巧**：出站语音条会被通道静默丢弃，改用 `send-file` 发 `.mp3` 文件即可在微信直接播放。
- **工程防误报**：`-14` 错误先给 1 小时 `TOKEN_STALE` 宽限期自愈，不随便打扰用户重扫。

---

## 🎬 本课视频讲解与画面建议

- **核心爆点金句**：
  > “不用 Webhook，不用公网服务器，甚至不用第三方库发 HTTP 请求——4000 行纯 Python 是怎么靠一条不断续命的 40 秒长连接和 AES 加密通道，把微信消息稳稳拽进云电脑的？”
- **推荐展示的反常识细节（很吸赞）**：
  1. **两个枚举数字对不上**：展示 `upload_type = {2: 1, 3: 4, 4: 3, 5: 2}` 这行代码，吐槽“如果没看过源码或抓包，发视频和发文件直接填 `type` 必报错！”
  2. **发语音的秘密绕行**：直接演示“调 `send-voice` 接口返回成功但微信收不到”，然后切到“用 `send-file` 发 `.mp3` 微信直接能点开听”的对比。
  3. **Token `-14` 退避状态机**：讲清楚为什么优秀开源项目不会一报错就弹窗让用户重新扫码，而是用 1 小时退避窗优雅容错。
- **画面建议**：
  - 配合上面的 `sequenceDiagram` 动画拆解“上传加密 -> 拿 `x-encrypted-param` -> 发消息”三步；
  - 配合上面 `docs/demo-chat-2.jpg` 展示手机微信里连发 3 张图片后小豆精准识图回复的实拍效果，并录制一段机器人发出带高亮代码块的画面。
