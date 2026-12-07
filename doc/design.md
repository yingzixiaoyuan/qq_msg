# Sender：QQ 机器人服务详细技术设计

版本：v0.2  
日期：2026-12-07  
需求主文档：[需求方案](requirements.md)  
选型背景：[QQ 机器人接入调研与技术选型记录](qq-bot-integration.md)  
审查修订依据：[文档审查记录](review-2026-12-07.md)

首版实现与验证状态：[交付记录](delivery-status.md)。当前使用 SQLite v3，保留基础表和批次表，增加结构化消息及互动记录；真实平台验收状态单独记录，不由离线测试替代。

## 1. 设计目标与架构概览

`sender` 是一个单进程、单事件循环的本地异步服务（Python 3.11 + `aiohttp` + SQLite），直接基于 QQ 官方 OpenAPI v2 与 WebSocket 协议实现，不引入第三方 QQ SDK。

### 1.1 系统组件架构

```mermaid
flowchart LR
    subgraph External["外部系统"]
        QQAuth["QQ 鉴权接口\nPOST /app/getAppAccessToken"]
        QQGW["QQ WebSocket 网关\nwss://api.bot.qq.com/websocket/"]
        QQAPI["QQ OpenAPI v2\nPOST /v2/users|groups/.../messages"]
        LocalCaller["本机调用方\n脚本 / CLI"]
    end

    subgraph Process["sender 单进程 (asyncio 主循环 + 单 SQLite 工作线程)"]
        App["app.py\n生命周期 / 单实例锁 / 状态"]
        HTTP["http_api.py\naiohttp.web (127.0.0.1:8765)"]
        Gateway["qq_gateway.py\nWS 握手 / 心跳 / Resume"]
        Auth["qq_auth.py\nToken 缓存与并发刷新"]
        Api["qq_api.py\nREST 发送与错误分类"]
        Cmd["commands.py\n/ping /help /bind 解析"]
        Targets["targets.py\n发现 / 绑定 / 状态管理"]
        Delivery["delivery.py\n调度 / 限流 / 重试 / 状态机"]
        Storage["storage.py\n单线程串行 SQLite 与迁移"]
    end

    DB[("SQLite\nsender.db (WAL)")]

    LocalCaller -->|"HTTP + Bearer Token"| HTTP
    HTTP --> Targets
    HTTP --> Delivery
    HTTP --> Storage

    QQGW <-->|"WSS (Op 0/1/2/6/7/9/10/11)"| Gateway
    Gateway --> Auth
    Gateway --> Targets
    Gateway --> Cmd
    Cmd --> Storage

    Delivery --> Storage
    Delivery --> Targets
    Delivery --> Api
    Api --> Auth
    Auth --> QQAuth
    Api --> QQAPI

    App --> HTTP
    App --> Gateway
    App --> Delivery
    App --> Storage
    Storage --> DB
```

### 1.2 核心约束与并发模型

- **单事件循环 + 单 SQLite 工作线程**：所有网络协程（`aiohttp.web` 服务端、QQ WebSocket 读取/心跳协程、投递调度协程、过期/清理协程）运行在同一个 `asyncio` 主事件循环中，共享一个 `aiohttp.ClientSession`。所有标准库 `sqlite3` 调用统一派发到一个专用的单工作线程（`ThreadPoolExecutor(max_workers=1)`）串行执行，避免同步磁盘 I/O 或 `busy_timeout` 阻塞主事件循环及 WS 心跳。
- **单实例互斥**：同一 `SENDER_DATA_DIR` 下通过文件锁（`sender.lock`）防止双进程启动，避免重复建连与双份投递。
- **短事务原则**：SQLite 事务保持极短；严禁在数据库事务内发起任何 QQ 网络请求。
- **无导入期副作用**：所有连接、锁、定时器、线程池和数据库句柄均在 `App.start()` 中显式初始化。

---

## 2. 目录结构与模块依赖

### 2.1 项目目录布局

```text
sender/
├── environment.yml             # Conda 环境定义（name: sender, python=3.11）
├── pyproject.toml              # 包配置、直接依赖与 console_scripts 入口
├── requirements.lock.txt       # 经兼容验证后的锁定依赖快照
├── .env.example                # 配置模板（不含真实密钥）
├── .gitignore                  # 忽略 .envrc、.env、*.db*、logs/、__pycache__/ 等
├── doc/
│   ├── qq-bot-integration.md   # 调研与技术选型记录
│   ├── requirements.md         # 需求规格与验收标准
│   └── design.md               # 本文档（详细技术设计）
├── src/sender/
│   ├── __init__.py
│   ├── __main__.py             # python -m sender 入口
│   ├── config.py               # 配置读取、别名兼容与校验
│   ├── logging_setup.py        # 日志格式、脱敏过滤器与文件轮转
│   ├── models.py               # 领域数据结构、枚举与错误类型
│   ├── storage.py              # 单线程 SQLite 连接、Schema 初始化/校验与事务操作
│   ├── qq_auth.py              # Access Token 获取、缓存与并发刷新
│   ├── qq_api.py               # OpenAPI v2 发送封装与错误映射
│   ├── qq_gateway.py           # WebSocket 网关状态机与事件解析
│   ├── targets.py              # 对象发现、绑定、停启用与平台状态更新
│   ├── commands.py             # 指令解析与回复生成
│   ├── delivery.py             # 发送调度、优先级、频控、重试与过期清理
│   ├── http_api.py             # 本地 HTTP 接口与鉴权中间件
│   ├── app.py                  # 服务组装、启停编排、单实例锁与运行状态
│   └── cli.py                  # 命令行入口（serve + HTTP 客户端子命令）
└── tests/
    ├── test_config.py
    ├── test_storage.py
    ├── test_qq_auth.py
    ├── test_qq_api.py
    ├── test_qq_gateway.py
    ├── test_commands.py
    ├── test_targets.py
    ├── test_delivery.py
    └── test_http_api.py
```

### 2.2 模块职责与依赖方向

依赖严格自上而下，禁止循环导入：

| 模块 | 职责 | 允许依赖的内部模块 |
| --- | --- | --- |
| `models.py` | 枚举（`TargetType`、`MessageMode`、`MessageStatus`、`ConnectionState`、`SendOutcome`）、dataclass 与异常基类 | 无 |
| `config.py` | 从环境变量与 `.env` 加载并校验配置，输出不可变 `Settings` | `models` |
| `logging_setup.py` | 脱敏过滤（屏蔽 `Authorization`、`AppSecret`、`access_token`、`SENDER_API_TOKEN`）与 `RotatingFileHandler` | `config` |
| `storage.py` | 单工作线程 SQLite v3 建表/校验、v1/v2 备份升级、原子事务封装（AppID 隔离、单发/批量幂等、去重、容量、状态流转、清理） | `models` |
| `qq_auth.py` | `POST /app/getAppAccessToken` 鉴权、缓存、临时/永久错误区分与 `asyncio.Lock` 并发刷新 | `config`, `models` |
| `qq_api.py` | `GET /gateway`、`POST /v2/users|groups/.../messages`、`allow_redirects=False` 与 `err_code` 决策表 | `config`, `models`, `qq_auth` |
| `qq_gateway.py` | WS 生命周期、握手超时、心跳、`acked_seq` 续传、关闭码分类与标准化事件分发 | `config`, `models`, `qq_auth`, `qq_api` |
| `targets.py` | 候选对象登记、人工绑定（原子启用）/停启用、好友/群管理事件状态维护 | `models`, `storage` |
| `commands.py` | 校验 `message_type=0`、解析 `/ping` `/help` `/bind`、原消息 `timestamp` TTL 计算、生成回复或绑定意图；交由 `storage.py` 同事务执行绑定、去重入队 | `models`, `targets` |
| `delivery.py` | 后台调度循环、独立过期扫描、严格同目标 FIFO、回复优先、频控、重试、`unknown` 判定与数据清理 | `config`, `models`, `storage`, `targets`, `qq_api` |
| `http_api.py` | 本地 `aiohttp.web` 路由、Bearer 鉴权、请求体 64 KiB 限制与统一错误响应 | `config`, `models`, `storage`, `targets`, `delivery` |
| `app.py` | 单实例锁、组件装配、启动顺序、信号处理、`stopping` 门禁与 15 秒总预算优雅停机 | 以上全部业务模块 |
| `cli.py` | `serve` 启动 `app.py`；其余子命令仅通过 HTTP 请求 `127.0.0.1:{port}` | `config`, `app` |

---

## 3. 配置、单实例锁与日志脱敏

### 3.1 配置加载与校验（`config.py`）

配置加载顺序：`os.environ`（含用户本地 `direnv` 加载的 `.envrc`） > 显式读取的 `.env`（若存在） > 默认值。

| 字段（`Settings`） | 环境变量（按优先级） | 类型与校验 | 默认值 |
| --- | --- | --- | --- |
| `qq_app_id` | `QQ_APP_ID`, `AppID` | 非空字符串 | 必填 |
| `qq_app_secret` | `QQ_APP_SECRET`, `AppSecret` | 非空字符串 | 必填 |
| `qq_api_base_url` | `QQ_API_BASE_URL` | `https://` 或测试用 `http://127.0.0.1` URL，去末尾 `/` | `https://api.bot.qq.com` |
| `api_token` | `SENDER_API_TOKEN` | 可选的管理接口密钥，配置时须为可见 ASCII 字符串 | 空字符串 |
| `bind_host` | `SENDER_BIND_HOST` | 首版固定仅允许 `127.0.0.1`（非 `127.0.0.1` 拒绝启动） | `127.0.0.1` |
| `port` | `SENDER_PORT` | 整数 `1..65535` | `8765` |
| `data_dir` | `SENDER_DATA_DIR` | 展开 `~` 并转为绝对路径，自动创建且校验可写 | `~/.local/share/sender` |
| `log_level` | `SENDER_LOG_LEVEL` | `DEBUG/INFO/WARNING/ERROR` | `INFO` |
| `outbox_limit` | `SENDER_OUTBOX_LIMIT` | 正整数（≥ 1） | `1000` |
| `reply_reserve` | `SENDER_REPLY_RESERVE` | 整数 `0 <= reply_reserve < outbox_limit`（在 `outbox_limit` 内为指令回复预留名额） | `20`（当 `outbox_limit <= 20` 时为 `0`） |
| `message_ttl_seconds` | `SENDER_MESSAGE_TTL_SECONDS` | 整数 `1..604800`（不得超过 7 天正文留存窗口） | `86400` |
| `global_send_interval_sec` | `SENDER_GLOBAL_SEND_INTERVAL_SEC` | 浮点数 ≥ 0.1 | `3.0` |
| `target_send_interval_sec` | `SENDER_TARGET_SEND_INTERVAL_SEC` | 浮点数 ≥ 0.1 | `4.0` |

校验失败时抛出 `ConfigError`，错误信息仅列出缺失/非法变量名，绝不打印变量值。

### 3.2 单实例锁（`app.py`）

- 锁文件路径：`{data_dir}/sender.lock`。
- 在 macOS / Linux 上使用 `fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)` 获取非阻塞排他锁，并写入当前 PID。
- 获取失败时打印清晰错误（提示同一数据目录已有实例运行）并以非零状态退出；进程退出时释放文件锁。

### 3.3 日志与脱敏（`logging_setup.py`）

- 输出目标：stderr（方便前台调试与 `launchd`/`systemd` 采集）+ `{data_dir}/logs/sender.log`（`RotatingFileHandler`，单文件 10 MiB，最多保留 5 个归档，上限约 60 MiB）。
- 强制脱敏过滤器：
  1. 维护当前运行时的敏感词集合（`qq_app_secret`、`api_token` 及最近签发的 `access_token`），在格式化后的日志文本中统一替换为 `***`。
  2. 正则额外兜底替换 `Authorization:\s*(Bearer|QQBot)\s+\S+` 与 `"clientSecret"\s*:\s*"[^"]+"`。
  3. 业务日志只记录 `message_id`、`target_alias`、`event_id`、`err_code`、`trace_id`，默认不输出聊天或通知正文；持久化字段 `messages.error_message` 同样严禁拼接用户或通知正文副本。

---

## 4. QQ 官方 API v2 接入层设计

### 4.1 Access Token 管理（`qq_auth.py`）

- **接口**：`POST {qq_api_base_url}/app/getAppAccessToken`（显式 `allow_redirects=False`，超时 10 秒）
- **请求体**：`{"appId": "<qq_app_id>", "clientSecret": "<qq_app_secret>"}`
- **成功响应**：`{"access_token": "...", "expires_in": 7200}`（兼容字符串或整型 `expires_in`，需校验 `access_token` 非空且 `expires_in > 0`）。
- **错误分类（严格区分永久与临时故障）**：
  - `QQAuthPermanentError`（不可重试，触发服务切 `failed` 并停止无意义重试）：HTTP `400/401/403` 且响应明确表明 `appId`/`clientSecret` 无效或应用被禁/无权限。
  - `QQAuthTransientError`（可退避恢复，**不得覆盖内存中尚未过期的缓存 token**）：DNS/连接错误、请求超时、HTTP `429`、`5xx`、响应体被截断或非合法 JSON、或 200 但缺 `access_token`。
- **缓存与并发刷新策略**：
  - 内存保存 `token`、`version`（单调递增整型）与 `expires_at`（基于 `time.monotonic()`）。
  - `get_token(failed_token: str | None = None) -> str`：
    1. 无锁快路径：当 `failed_token is None` 且当前缓存存在且距离过期 > 60 秒时，直接返回缓存 `token`。
    2. 进入 `async with self._lock:` 二次复核：
       - 若因 `401` 触发（`failed_token is not None`），检查 `self._token != failed_token` 且未临期——若已有并发协程刷新出了新 token，**直接复用新 token**，避免把并发 `401` 变成串行重复刷新。
       - 若非 `401` 触发，复核缓存已有效则直接返回。
    3. 发起刷新请求；成功则原子更新 `_token`、`_version += 1`、`_expires_at`（提前刷新窗口为 `min(60, max(expires_in // 2, 1))`），并将新 token 注册进日志脱敏器。
    4. 刷新遇 `QQAuthTransientError` 时抛出给调用方按退避策略处理，保留旧缓存（若旧缓存未真正过期）。

### 4.2 OpenAPI v2 发送封装（`qq_api.py`）

#### 支持的端点

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/gateway` | 获取 WSS 网关地址（返回 `{"url": "wss://..."}`） |
| `POST` | `/v2/users/{user_openid}/messages` | 发送单聊主动/被动消息 |
| `POST` | `/v2/groups/{group_openid}/messages` | 发送群聊主动/被动消息 |
| `POST` | `/v2/users/{user_openid}/files`、`/v2/groups/{group_openid}/files` | 上传公网 URL 媒体，固定 `srv_send_msg:false` |
| `PUT` | `/interactions/{interaction_id}` | 应答按钮/快捷菜单互动 |

所有请求头固定携带：`Authorization: QQBot {access_token}`、`Content-Type: application/json; charset=utf-8`，且发送 `POST` 显式设置 `allow_redirects=False`。

#### 请求体构造规则

严格只写入当前模式所需字段，不提交任何 `None` 字段：

- **主动通知（`mode = proactive`）**：
  ```json
  {
    "msg_type": 0,
    "content": "备份任务已完成，共处理 128 个文件。"
  }
  ```
- **被动回复（`mode = reply`）**：
  ```json
  {
    "msg_type": 0,
    "content": "pong",
    "msg_id": "<source_msg_id>",
    "msg_seq": 1
  }
  ```

消息体由 `message_content.py` 校验并转换：文本 `msg_type=0`，Markdown `2`，媒体 `7`，图文卡片 `8`；可附加键盘。媒体每目标独立上传，取得 `file_info` 后再发送；上传最多 60 秒，上传失败按发送前失败判断，最终发送不明确仍记 `unknown`。字段、限额与官方来源见[消息类型与按钮](message-types.md)。

#### 超时、401 续期与链路追踪 ID

- 单次发送超时：`aiohttp.ClientTimeout(connect=5, sock_connect=5, sock_read=15, total=20)`。
- **严禁底层对非幂等发送做隐式重试**。唯一例外：收到 HTTP `401` 且本次调用尚未做过凭证续期时，调用 `auth.get_token(failed_token=used_token)` 后仅重发一次；该次凭证续期归属当前同一次投递尝试（不额外消耗 3 次业务重试额度）；若刷新遇临时故障则本次返回 `FAILED_RETRYABLE_PRE_SEND`（因 `401` 明确被网关鉴权拒绝、未进入投递），若刷新遇永久凭证错误或重发仍 `401` 则返回 `FAILED_AUTH`。
- **追踪 ID 提取**：优先从响应 JSON 的 `trace_id` 读取；若缺失，回退读取响应头 `X-Tps-trace-ID`（大小写不敏感）。

#### 响应结果模型 `SendResult`

- `outcome`：`SENT` | `EXPIRED` | `FAILED_AUTH` | `FAILED_PERMANENT` | `FAILED_RATE_LIMIT` | `FAILED_DAILY_QUOTA` | `FAILED_RETRYABLE_PRE_SEND` | `UNKNOWN`
- `qq_msg_id: str | None`
- `http_status: int | None`
- `err_code: int | None`
- `err_message: str | None`（仅存平台简短错误描述，绝不拼入用户正文）
- `trace_id: str | None`
- `retry_after_sec: int | None`
- `rate_limit_scope: str | None`（`target` | `bot` | `unknown`）

#### 有优先级、互斥且带兜底的结果决策表

按自上而下顺序匹配，命中即止：

| 优先级 | 触发条件 | 判定 `outcome` | 说明 |
| --- | --- | --- | --- |
| 1 | DNS 解析失败、TCP/TLS 建连前失败（`ClientConnectorError` 等确认请求尚未发出）；或刷新 Token 时遇 `QQAuthTransientError` | `FAILED_RETRYABLE_PRE_SEND` | 请求未达 QQ，可按 5s / 15s 重试 |
| 2 | 请求发出后的超时（`TimeoutError`）、连接中断（`ServerDisconnectedError`）、读取响应包体中断（`ClientPayloadError`）、3xx 重定向 | `UNKNOWN` | 无法确认 QQ 是否已投递，绝不自动重发 |
| 3 | HTTP `401`（续期后仍 `401`）或刷新 Token 抛出 `QQAuthPermanentError` | `FAILED_AUTH` | 明确凭证/鉴权失败，停止重试并告警 |
| 4 | HTTP `2xx` 且成功解析 JSON，且无非零 `err_code`，且 `body.get("id")` 为非空字符串 | `SENT` | 唯一可判定发送成功的路径，记录 `qq_msg_id` |
| 5 | HTTP `2xx` 但响应体为空、非合法 JSON、或缺少非空 `id`（且无非零 `err_code`） | `UNKNOWN` | 严禁误判成功，不自动重发 |
| 6 | JSON 含明确 QQ 过期业务码：`304103`、`40034005`（`msg_id` 过期）、`40034026`（`event_id` 过期） | `EXPIRED` | 被动回复标记 `expired`，不自动改主动 |
| 7 | JSON 含 QQ 服务端发送不确定异常码：`50055001`、`50055002`、`50055006` | `UNKNOWN` | 平台内部发送异常，无法确认是否已落库投递，不自动重发 |
| 8 | JSON 含明确日额度耗尽码（若后续平台区分专用码并可确认次日重置时间） | `FAILED_DAILY_QUOTA` | 超过 `expires_at` 直接 `expired`，不按短周期反复重试 |
| 9 | JSON 含通用频控码 `40034100` 或 HTTP `429` | `FAILED_RATE_LIMIT` | 读取 `Retry-After`（若有），无指示按至少 60 秒退避且受总尝试 3 次与 `expires_at` 约束；不能仅凭通用 `40034100` 臆断具体恢复窗口 |
| 10 | JSON 含明确永久拒绝业务码：权限/关系/拒收（`40034105`、`40054004`、`40054013`、`40034101`、`40054003`、`40054002`、`40054016`）、被动回复超限（`40034128`，可能为时间或次数超限，不硬判过期）、内容/参数/去重（`22006`、`304061`、`40034006`、`40034024`、`40054005`、`40054007`、`40054010`、`40054018`） | `FAILED_PERMANENT` | 明确拒绝，不自动重试；若为 `40054013` / `40054004` / `40034101` / `40054003` 可同步回标目标状态 |
| 11 | HTTP `5xx`（含空 `500`、无上述明确拒绝业务码的 `500/502/503/504`） | `UNKNOWN` | 服务端异常且无法确认是否已投递，不自动重发 |
| 12 | 其他 HTTP `4xx`（含未收录的 4xx 业务码） | `FAILED_PERMANENT` | 明确客户端/业务拒绝，不盲目重试 |
| 13 | 兜底（其他未覆盖状态） | `UNKNOWN` | 保守原则：不确定即 `unknown`，绝不误重发 |

### 4.3 WebSocket 网关状态机（`qq_gateway.py`）

#### 连接状态转换

```mermaid
stateDiagram-v2
    [*] --> starting
    starting --> ready: 收到 Dispatch READY
    starting --> reconnecting: 临时故障 / 握手超时 / 可重试关闭码
    starting --> failed: 不可恢复凭证错误或永久关闭码
    ready --> reconnecting: 断线 / Op 7 Reconnect / 心跳 ACK 超时 / 事件处理失败
    reconnecting --> ready: Resume 收到 RESUMED 或重新 Identify 收到 READY
    reconnecting --> failed: 不可恢复凭证错误或永久关闭码
    ready --> stopping: 收到停止信号
    reconnecting --> stopping: 收到停止信号
    starting --> stopping: 收到停止信号
    stopping --> [*]
```

#### 双序列号与协议循环细节

1. **双序列号分离（防 Resume 漏事件）**：
   - `recv_seq: int | None`：收到任何带 `s` 的 `Op 0 Dispatch` 时更新，**仅用于 `Op 1 Heartbeat` 上报**。
   - `acked_seq: int | None`：网关按单协程顺序调用业务事件处理器；**只有在当前事件处理完成且对应 SQLite 事务已提交（或该事件明确被忽略）后**，才将 `acked_seq` 推进至该事件的 `s`。若某事件处理抛异常（如数据库错误），**不推进 `acked_seq`**，主动断开连接进入重连，使后续 `Resume` 从最后连续成功提交的 `acked_seq` 恢复，绝不越过未提交事件。
2. **获取接入点与握手超时**：
   - 调用 `qq_api.get_gateway_url()` 获取 `wss_url`（遇临时故障按退避重试，遇 `QQAuthPermanentError` 切 `failed`）。
   - WS 建连超时 15 秒；建连后等待首条 `Op 10 Hello` 超时 15 秒；发送 `Op 2 Identify` 或 `Op 6 Resume` 后等待 `READY` / `RESUMED` 超时 15 秒。任一阶段超时均关闭连接并进入带抖动的指数退避。
3. **鉴权或续传**：
   - 若无有效 `session_id` 或被要求丢弃旧会话：发送 `Op 2 Identify`（`token = "QQBot <access_token>"`、完整服务 `intents = (1 << 25) | (1 << 26)`（消息及互动事件），探测器仅订阅 `1 << 25`、`shard = [0, 1]`）。
   - 若已有有效 `session_id`：发送 `Op 6 Resume`（`token = "QQBot <access_token>"`、`session_id`、`seq = acked_seq`；若 `acked_seq is None` 则直接走 `Identify`）。
4. **心跳任务**：
   - 收到 `Op 10 Hello` 后启动独立心跳协程，首次随机抖动 `0.5 * interval`，之后每隔 `heartbeat_interval` 发送 `{"op": 1, "d": recv_seq}`。
   - 维护 `awaiting_ack` 标志：下次发送心跳前若仍未收到上一次 `Op 11 Heartbeat ACK`，判定连接僵死，主动关闭 WS 触发重连。
5. **事件分发与字段容错（`Op 0 Dispatch`）**：
   - `t == "READY"`：记录 `session_id = d["session_id"]`、机器人名称 `d.get("user", {}).get("username")`，切至 `ready`，重置退避计数。
   - `t == "RESUMED"`：切至 `ready`，重置退避计数。
   - 业务事件解析（缺关键字段时记录 `WARNING` 并安全跳过，**绝不使网关主循环崩溃**）：

| 事件名 `t` | 关键解析字段（来自 `d` 与外层 `id`） | 用途 |
| --- | --- | --- |
| `C2C_MESSAGE_CREATE` | `msg_id=d["id"]`, `openid=d["author"]["user_openid"]`, `content=d.get("content","")`, `message_type=d.get("message_type")`, `timestamp=d.get("timestamp")` | 单聊发现候选 + 指令处理 |
| `GROUP_AT_MESSAGE_CREATE` | `msg_id=d["id"]`, `group_openid=d["group_openid"]`, `sender_openid=d.get("author",{}).get("member_openid")`, `content=d.get("content","")`, `message_type=d.get("message_type")`, `timestamp=d.get("timestamp")` | 群聊发现候选 + 指令处理 |
| `FRIEND_ADD` | `openid=d["openid"]` | 标记 `relation_state=active` |
| `FRIEND_DEL` | `openid=d["openid"]` | 标记 `relation_state=removed` |
| `C2C_MSG_REJECT` | `openid=d["openid"]` | 标记 `proactive_state=rejected` |
| `C2C_MSG_RECEIVE` | `openid=d["openid"]` | 标记 `proactive_state=allowed` |
| `GROUP_ADD_ROBOT` | `group_openid=d["group_openid"]` | 标记 `relation_state=active` |
| `GROUP_DEL_ROBOT` | `group_openid=d["group_openid"]` | 标记 `relation_state=removed` |
| `GROUP_MSG_REJECT` | `group_openid=d["group_openid"]` | 标记 `proactive_state=rejected` |
| `GROUP_MSG_RECEIVE` | `group_openid=d["group_openid"]` | 标记 `proactive_state=allowed` |

6. **WebSocket 关闭码与重连策略（按官方关闭码表）**：

| 触发来源 / 关闭码 | 会话处置 | 重连动作 |
| --- | --- | --- |
| `Op 7 Reconnect`、关闭码 `4008` / `4009`、普通网络异常/心跳超时 | 保留 `session_id` 与 `acked_seq` | 切 `reconnecting`，带抖动指数退避（`1s, 2s, 4s, 8s, 16s, 30s` 封顶；`Op 7` 首次立即可试）后 `Resume` |
| `Op 9 Invalid Session`、关闭码 `4006`（无效 session）、`4007`（seq 错误）、`4900~4913`（平台内部错误） | **清空 `session_id`、`recv_seq`、`acked_seq`** | 切 `reconnecting`，等待 `2–5s` 起步的指数退避后重新 `Identify` |
| 关闭码 `4001`、`4002`、`4010`、`4011`、`4012`、`4013`（无效 intent）、`4014`（intent 无权限）、`4914`（已下架）、`4915`（已封禁）或 `QQAuthPermanentError` | 清空会话 | 切 `failed`，停止自动重连并输出明确错误日志 |

---

## 5. SQLite 数据模型与持久化设计（`storage.py`）

### 5.1 单工作线程访问与迁移策略

- 文件路径：`{data_dir}/sender.db`。
- 由 `Storage` 内部持有一个专用单线程执行器 `ThreadPoolExecutor(max_workers=1, thread_name_prefix="sender-db")`，连接仅在该线程内创建、使用与关闭，天然保证串行访问且绝不阻塞主事件循环。
- 打开连接后执行 PRAGMA：
  ```sql
  PRAGMA journal_mode = WAL;
  PRAGMA synchronous = NORMAL;
  PRAGMA foreign_keys = ON;
  PRAGMA busy_timeout = 2000;
  ```
- **迁移流程**：
  1. 空库在事务中执行 `schema.sql`、`batch_schema.sql` 和 `rich_schema.sql`，初始化 Schema v3；已有库必须包含 `schema_version`，版本记录为 `[1]`、`[2]` 或 `[3]`。
  2. 其他版本不兼容或缺少版本信息时直接报错退出，**绝不覆盖或新建空库**；启动执行 `quick_check` 和外键完整性检查。
  3. v1/v2 库先通过 SQLite backup API 生成同目录带原版本号的 `.bak`（权限 0600），再在单个事务中执行缺少的迁移并更新版本号为 3；失败回滚并中止启动。升级前的绑定、任务和文本幂等哈希保留。

v3 迁移见 [rich_schema.sql](../src/sender/rich_schema.sql)：增加 `messages.message_type`、`payload_json` 和 `interactions`。富消息的规范化内容所有字段纳入请求哈希；正文和互动七天清理，消息元数据仍三十天清理。

### 5.2 基础表结构 DDL（v1 沿用，含 AppID 复合外键强隔离）

```sql
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS targets (
    id TEXT PRIMARY KEY,                     -- 例如 tgt_01...
    app_id TEXT NOT NULL,
    target_type TEXT NOT NULL CHECK (target_type IN ('c2c', 'group')),
    openid TEXT NOT NULL,                    -- c2c 为 user_openid，group 为 group_openid
    alias TEXT,                              -- 未绑定为 NULL；绑定后同 app_id 内唯一
    local_enabled INTEGER NOT NULL DEFAULT 0 CHECK (local_enabled IN (0, 1)),
    relation_state TEXT NOT NULL DEFAULT 'active'
        CHECK (relation_state IN ('active', 'removed', 'unknown')),
    proactive_state TEXT NOT NULL DEFAULT 'unknown'
        CHECK (proactive_state IN ('allowed', 'rejected', 'unknown')),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    bound_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (app_id, id),                     -- 供 messages 复合外键引用，强制同 AppID 隔离
    UNIQUE (app_id, target_type, openid),
    UNIQUE (app_id, alias)
);

CREATE INDEX IF NOT EXISTS idx_targets_app_alias ON targets (app_id, alias);
CREATE INDEX IF NOT EXISTS idx_targets_pending ON targets (app_id, bound_at, last_seen_at);

CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,   -- 严格单调入队次序，用于同目标 FIFO 决胜
    id TEXT NOT NULL UNIQUE,                 -- 对外暴露任务 ID，例如 msg_01...
    app_id TEXT NOT NULL,
    idempotency_key TEXT,                    -- 别名单发的请求键；批量通知在 message_batches 保存请求键
    request_hash TEXT,                       -- SHA-256(canonical_json(target, text))
    mode TEXT NOT NULL CHECK (mode IN ('proactive', 'reply')),
    target_id TEXT NOT NULL,                 -- 创建时关联的 targets.id
    target_alias TEXT,                       -- 创建时快照的别名（未绑定回复可为 NULL）
    target_type TEXT NOT NULL CHECK (target_type IN ('c2c', 'group')),
    target_openid TEXT NOT NULL,             -- 创建时快照的 openid
    source_msg_id TEXT,                      -- 被动回复对应的平台 msg_id
    msg_seq INTEGER,                         -- 被动回复固定为 1
    content TEXT,                            -- 7 天后清理正文置 NULL
    content_purged_at TEXT,
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'sending', 'retry_wait', 'sent', 'failed', 'unknown', 'expired'
    )),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    qq_msg_id TEXT,
    error_category TEXT,                     -- auth / permission / rate_limit / daily_quota / network / unknown / expired / ...
    qq_err_code INTEGER,
    qq_trace_id TEXT,
    error_message TEXT,                      -- 仅存简短技术错误，严禁包含消息正文
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (app_id, id),                     -- 供 received_events 复合外键引用
    UNIQUE (app_id, idempotency_key),
    FOREIGN KEY (app_id, target_id) REFERENCES targets (app_id, id)
);

CREATE INDEX IF NOT EXISTS idx_messages_app_status_exp
    ON messages (app_id, status, expires_at);
CREATE INDEX IF NOT EXISTS idx_messages_target_fifo
    ON messages (app_id, target_id, mode, status, seq);
CREATE INDEX IF NOT EXISTS idx_messages_cleanup
    ON messages (created_at, content_purged_at);

CREATE TABLE IF NOT EXISTS received_events (
    dedup_key TEXT PRIMARY KEY,              -- "{app_id}:{scene}:{openid}:{event_type}:{msg_id}"
    app_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    reply_message_id TEXT,
    FOREIGN KEY (app_id, reply_message_id) REFERENCES messages (app_id, id)
);

CREATE INDEX IF NOT EXISTS idx_received_events_app_time ON received_events (app_id, received_at);
```

v2 增加 `message_batches`（AppID、请求键、规范化请求哈希、创建时间）和 `message_batch_items`（批次、顺序、消息 ID），DDL 见 [batch_schema.sql](../src/sender/batch_schema.sql)。批量任务的 `messages.idempotency_key` 为 NULL，由批次统一去重；别名单发仍使用原有列。批次与消息通过 AppID 复合外键隔离。

### 5.3 AppID 隔离与关键原子事务边界

**全局 AppID 隔离原则**：所有业务查询、绑定、状态修改、容量统计、队列调度、发送前检查、崩溃恢复与状态汇报均强制附带 `WHERE app_id = :current_app_id`。更换 `QQ_APP_ID` 后，旧 AppID 的绑定、候选和队列不会被新 AppID 读取、绑定或发送。

1. **统一容量清理前置操作（事务内共享）**：
   - 在主动通知或被动回复入队写事务（`BEGIN IMMEDIATE`）内，先执行过期收敛：
     ```sql
     UPDATE messages
     SET status = 'expired', error_category = 'expired', updated_at = :now
     WHERE app_id = :app_id
       AND status IN ('queued', 'retry_wait')
       AND expires_at <= :now;
     ```
     （注意：绝不修改 `status = 'sending'` 的任务。）
   - 再统计当前活跃队列数：`active_count = COUNT(*) WHERE app_id = :app_id AND status IN ('queued', 'sending', 'retry_wait')`。
2. **指令事件去重 + 回复任务创建（`commands.py` → `storage.py`）**：
   - `BEGIN IMMEDIATE` 单事务：
     1. 复核服务未进入 `stopping`（进入 `stopping` 则拒绝入队）。
     2. `INSERT OR IGNORE INTO received_events (dedup_key, app_id, received_at, reply_message_id) VALUES (...)`，若受影响行数为 0 说明重复事件，直接提交返回。
     3. 若不需要生成回复（非指令、原消息已过期或缺失有效时间戳），到此提交返回。
     4. 执行步骤 1 的过期收敛并检查 `active_count < outbox_limit`：若总容量已满，仅保留 `received_events` 去重记录并写 `WARNING` 日志（标注因队列满未回复），不执行绑定、不突破总上限；若未满，先执行可选的单聊绑定意图并生成结果，再插入 `messages (mode='reply', ...)` 并回填 `received_events.reply_message_id`。绑定与确认回复一起提交或回滚。
3. **主动通知幂等校验 + 队列容量检查 + 入队（`http_api.py` → `storage.py`）**：
   - `BEGIN IMMEDIATE` 单事务：
     1. 复核服务未进入 `stopping`（否则返回 `503`）。
     2. 按 `(app_id, idempotency_key)` 查询已有记录：若存在且 `request_hash` 相同，直接返回原记录（HTTP `200`）；若 `request_hash` 不同，返回 `409 Conflict`。
     3. 按 `(app_id, alias)` 校验目标存在、已绑定（`bound_at IS NOT NULL`）、`local_enabled = 1`、`relation_state != 'removed'`、`proactive_state != 'rejected'`。
     4. 执行步骤 1 的过期收敛并检查 `active_count < (outbox_limit - reply_reserve)`：若已达主动通知额度，返回 `429`。
     5. 插入新任务（`status='queued'`）并提交事务后才返回 `202 Accepted`。
4. **启动时崩溃恢复（`app.py` → `storage.py`）**：
   - 启动完成数据库迁移后、投递协程启动前，将当前 `app_id` 下遗留的 `status = 'sending'` 批量更新为 `status = 'unknown'`, `error_category = 'process_crash_during_send'`，绝不盲目重投。
5. **数据留存清理（后台每小时执行一次，且不依赖 WS 在线）**：
   - 正文清理：创建超过 7 天且已处于终态（`sent/failed/unknown/expired`）的消息，将在线库的 `content = NULL`, `content_purged_at = now`（保留 `idempotency_key` 与 `request_hash`，不破坏幂等窗口；注：此项指在线表字段清空，不承诺对历史 WAL/迁移备份文件做物理擦除）。由于配置约束 `message_ttl_seconds <= 7 天` 且离线也会定时执行过期扫描，待发任务不会越过 7 天留存窗口。
   - 元数据清理：创建超过 30 天的终态消息，先清理引用它的 `received_events` 记录，再物理删除。批次仅在超过 30 天且所有成员任务终态时删除批次和关联，再删任务；仍有未完成任务时保留整批元数据，避免幂等重试只返回部分接收人。
   - 去重表清理：`received_events` 超过 7 天的记录物理删除。
   - 未绑定候选清理：`bound_at IS NULL` 且 `last_seen_at` 超过 7 天且无关联 `messages` 的候选记录物理删除。

---

## 6. 投递调度、限流与指令处理设计

### 6.1 指令解析、TTL 起点与连续触发（`commands.py`）

- `Command` 定义指令名、帮助说明、是否接收参数和生成回复的方法。`PingCommand`、`HelpCommand` 与 `BindCommand` 实现该接口。`CommandRouter` 按指令名查找已注册的实现并执行 TTL 校验，`HelpCommand` 从同一注册表生成帮助内容。`BindCommand` 校验单聊和别名格式，返回带 `bind_alias` 的回复意图，实际绑定由 `storage.py` 在接收事务内完成。
- 探测与常驻服务共用 `QQGateway` 来接收标准化的 `QQEvent`，通过 `QQEvent.reply_deadline()` 计算截止时间。探测调用 `QQApi.reply_to()`，常驻服务把回复入库后由 `Delivery` 调用 `QQApi.send_message()`；两者共用请求构造、`msg_seq=1`、鉴权和错误分类。
- `sender serve` 在前台运行，指令去重和回复入队在同一 SQLite 事务中提交，后台投递与本地 HTTP 共用该数据库。真号联调通过 `--target` 复用探测得到的会话指纹，同时限制事件处理与投递。
- **消息类型准入**：首版仅当 `message_type == 0`（普通文本）时进入指令匹配；富媒体、卡片、引用等其他类型（或 `message_type` 缺失）仅更新候选对象 `last_seen_at`，不触发指令回复。
- **文本归一化**：
  - 单聊与群聊均直接取 `content.strip()`（按官方 `GROUP_AT_MESSAGE_CREATE` 文档，`content` 已自动去除 `@机器人` 前缀；不得盲目剥离正文中的其他 `@`）。
  - `/ping` 与 `/help` 不接受参数；`/bind` 接受一个符合本地 API 别名规则的参数（QQ 号也作为别名）。缺少或非法参数回复用法，群内回复转单聊提示，其余普通文本和未知指令默认忽略。
- **单聊自助绑定**：使用本次单聊事件的 `user_openid`，不从正文接收 OpenID。当前 AppID 下别名被其他对象占用时拒绝；当前对象已绑定其他别名时拒绝；同一别名重复绑定只回复确认，已停用则提示联系管理员。首次绑定启用本地接收，不改变平台关系和主动消息开关。详见[绑定指令说明](bind-command.md)。
- **被动回复有效期起点（按原消息时间，防延迟重放续命）**：
  - 解析事件中的 RFC3339 `d.timestamp` 为 UTC 时间 `msg_ts`，以 `base_ts = min(msg_ts, now)` 计算 `expires_at = base_ts + 55 分钟`（相对平台 60 分钟上限预留 5 分钟余量）。
  - 若 `d.timestamp` 缺失或无法解析，采用保守策略：记录 `WARNING` 告警，不按 `now + 55 分钟` 当作新消息放行（不创建回复任务）。
  - 若计算出的 `expires_at <= now`，直接记去重并记录已过期日志，不创建待发任务。
- **连续触发**：单聊和群聊的每条新指令消息均独立入队，不设置基于会话、指令或绑定状态的本地回复冷却。相同文本的多条消息拥有不同 `msg_id`，应各回复一次；平台重复推送同一 `msg_id` 时仍通过事务去重。队列总容量、原消息时效和平台明确返回的限流规则继续适用。

### 6.2 投递调度器（`delivery.py`）

#### 任务状态机

```mermaid
stateDiagram-v2
    [*] --> queued: 入队提交
    queued --> expired: 超过 expires_at
    queued --> failed: 发送前目标不可用 / 已退群 / 已拒收
    queued --> sending: 抢占发送权 (attempts += 1)
    sending --> sent: QQ 返回 2xx 且含有效 id
    sending --> expired: QQ 返回 304103/40034005/40034026 或下次重试越过 expires_at
    sending --> retry_wait: 建连前失败或限流且 attempts < 3 且未过期
    sending --> failed: 明确拒绝 / 鉴权永久失败 / 达重试上限
    sending --> unknown: 发送后超时 / 断连 / 空 500 / 2xx 无 id / 崩溃重启
    retry_wait --> expired: 超过 expires_at
    retry_wait --> sending: 到达 next_attempt_at
    sent --> [*]
    failed --> [*]
    unknown --> [*]
    expired --> [*]
```

#### 独立过期扫描与严格 FIFO 调度算法

1. **独立过期扫描（不依赖 WS 就绪）**：
   - 独立维护协程每秒执行一次：无论 WS 当前是 `ready`、`reconnecting` 还是 `starting`，都对当前 `app_id` 下 `status IN ('queued', 'retry_wait') AND expires_at <= now` 批量置为 `expired`（绝不修改 `sending`），及时释放队列容量。投递循环每 250ms 检查一次待发任务，领取任务和新入队事务也会执行过期收敛。
2. **WS 在线门禁**：
   - 只有当服务未进入 `stopping` 且网关处于 `ready` 状态时，才继续挑选并向 QQ 发送任务。
3. **严格同目标 FIFO（防止旧任务 `retry_wait` 时新任务插队）**：
   - 必须先按 `(target_id, mode)` 选出**未完成任务的绝对队首**（按入队序号 `seq ASC` 最小），**再**判断该队首是否满足发送条件——严禁先用 `next_attempt_at <= now` 过滤再取队首：
     ```sql
     WITH heads AS (
         SELECT id,
                ROW_NUMBER() OVER (
                    PARTITION BY target_id, mode
                    ORDER BY seq ASC
                ) AS rn
         FROM messages
         WHERE app_id = :app_id
           AND status IN ('queued', 'sending', 'retry_wait')
     )
     SELECT m.*
     FROM messages m
     JOIN heads h ON m.id = h.id AND h.rn = 1
     WHERE m.status IN ('queued', 'retry_wait')
       AND m.next_attempt_at <= :now
     ORDER BY CASE WHEN m.mode = 'reply' THEN 0 ELSE 1 END, m.seq ASC;
     ```
   - 遍历上述候选队首列表：
     - 若队首为 `mode = 'reply'` 且未受该目标限流冷却阻塞，立即选中发送（被动回复优先于主动通知，不受主动通知 3s/4s 节流限制）。
     - 若队首为 `mode = 'proactive'`，需同时满足 `now >= global_next_send_at` 且 `now >= target_next_send_at[target_id]`；若某目标处于冷却中则跳过该目标，继续检查其他目标（**单目标限流不阻塞其他目标**）。
4. **发送前实时状态二次检查**：
   - 对 `mode = 'proactive'`，在把任务更新为 `sending` 的同一短事务内，按 `(app_id, target_id)` 重新检查 `targets` 表：若 `local_enabled = 0`、`relation_state = 'removed'` 或 `proactive_state = 'rejected'`，直接标记 `failed`（`error_category = 'target_unavailable'`），不调用 QQ 接口。
5. **重试、限流范围与日额度处理**：
   - `FAILED_RETRYABLE_PRE_SEND`：总尝试上限 3 次，等待 `5s`（第 1 次失败后）、`15s`（第 2 次失败后）；若 `next_attempt_at >= expires_at` 直接标 `expired`。
   - `FAILED_RATE_LIMIT`：优先采用响应 `Retry-After`，无指示至少等 `60s`；按 `rate_limit_scope` 同步更新 `target_next_send_at[target_id]`（单关系或未知范围）或 `global_next_send_at`（Bot 级）；总尝试上限 3 次，若 `next_attempt_at >= expires_at` 直接标 `expired`。
   - `FAILED_DAILY_QUOTA`：若能确定次日恢复时间且早于 `expires_at` 则安排在该恢复时间之后再试；若无法确认恢复时间或已超过 `expires_at`，直接标 `expired`（绝不按 60 秒短周期反复重试）。
   - `retry_wait.next_attempt_at` 持久化，重启不会提前重试该任务。全局与对象发送间隔、平台限流的对象冷却保存在当前进程内，重启会重置；它们不能代替平台额度管理。
   - 已确认本项目为个人认证账号，其主动消息限额见[接入记录](qq-bot-integration.md#主动消息个人认证)。2026-12-07 复核的官方消息概述及两种发送接口文档只提供通用 `40034100`，未细分日额度、Bot 级和单关系级错误码；普通 `429` / `40034100` 按未知范围的对象限流处理。日额度和 Bot 级冷却属于预留策略，日额度分支已有离线测试；当前没有依据把通用错误映射为其中某一种，不属于待用户确认的认证信息。

---

## 7. 本地 HTTP API 与 CLI 详细契约

### 7.1 公共约定（`http_api.py`）

- 监听地址：固定 `http://127.0.0.1:{SENDER_PORT}`（默认 `8765`）。
- 请求体上限：`client_max_size = 64 * 1024 + 1`（64 KiB），超限返回 `413`。
- 鉴权：健康检查、`POST /v1/messages` 和 `GET /v1/messages/{id}` 无需 Token。仅在配置了 `SENDER_API_TOKEN` 时保护其余管理接口，使用 `hmac.compare_digest` 校验 `Authorization: Bearer <SENDER_API_TOKEN>`，失败返回 `401`；未配置时管理接口也免鉴权。QQ Token 仍由后端自动获取和刷新，不向调用方暴露。
- 统一错误响应体与固定错误 `code` 约定：
  ```json
  {
    "code": "INVALID_ARGUMENT",
    "message": "text must not be empty",
    "request_id": "req_01..."
  }
  ```

| HTTP 状态 | `code` | 含义 |
| --- | --- | --- |
| `401` | `UNAUTHORIZED` | 配置了管理密钥的管理接口缺少或携带错误 Token |
| `403` | `TARGET_UNAVAILABLE` | 目标已停用、退群/删好友或拒收主动消息 |
| `404` | `NOT_FOUND` | 目标候选、别名或任务 ID 不存在（限定当前 AppID） |
| `409` | `CONFLICT` / `IDEMPOTENCY_CONFLICT` | 别名冲突、候选已绑定、或同幂等键但请求内容不同 |
| `413` | `PAYLOAD_TOO_LARGE` | 请求体超过 64 KiB |
| `422` | `INVALID_ARGUMENT` | 显式幂等键非法、JSON 非法、字段缺失或文本超 2000 字符 |
| `429` | `QUEUE_FULL` | 活跃待发任务已达容量上限 |
| `503` | `SERVICE_UNAVAILABLE` | 服务正在停机、数据库不可用或 readiness 未就绪 |

### 7.2 端点详细定义

1. **`GET /health/live`**（无鉴权）
   - 返回 `200`：`{"alive": true}`
2. **`GET /health/ready`**（无鉴权）
   - 服务未停机、数据库可用且网关处于 `ready` 返回 `200`：`{"ready": true}`；否则返回 `503`：`{"ready": false}`。
3. **`GET /v1/status`**（配置管理密钥时鉴权，数据按当前 `app_id` 统计）
   - 返回 `200`：
     ```json
     {
       "connection_state": "ready",
       "bot_name": "my-bot",
       "uptime_seconds": 3620,
       "last_event_at": "2026-12-07T15:00:00+08:00",
       "queue": {"queued": 0, "sending": 0, "retry_wait": 0, "unknown": 1},
       "last_error": {"category": "rate_limit", "qq_err_code": 40034100, "at": "..."}
     }
     ```
4. **`GET /v1/targets`**（配置管理密钥时鉴权，仅返回当前 `app_id`）
   - 查询参数 `pending`：
     - 缺省（不传）：返回全部（含待绑定与已绑定）；
     - `pending=true`：仅返回 `bound_at IS NULL` 的候选；
     - `pending=false`：仅返回 `bound_at IS NOT NULL` 的已绑定对象；
     - 其他非法值返回 `422`。
   - 返回 `200`：`{"items": [{"id": "tgt_...", "target_type": "c2c", "openid": "...", "alias": "me", "local_enabled": true, "relation_state": "active", "proactive_state": "unknown", "first_seen_at": "...", "last_seen_at": "...", "bound_at": "..."}]}`
5. **`POST /v1/targets/bind`**（配置管理密钥时鉴权，限定当前 `app_id`）
   - 请求：`{"candidate_id": "tgt_...", "alias": "me"}`（`alias` 校验正则 `^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$`）。
   - 原子语义：在同一写事务中校验候选属于当前 `app_id` 且尚未绑定、别名未被占用，并**原子设置 `alias`、`bound_at = now` 且 `local_enabled = 1`**（绑定后立即可用，与需求 F03 一致）。
   - 成功返回 `201` 与目标详情；候选不存在或不属于当前 `app_id` 返回 `404`；别名冲突或候选已绑定返回 `409`。
6. **`PATCH /v1/targets/{alias}`**（配置管理密钥时鉴权，限定当前 `app_id`）
   - 请求：`{"local_enabled": false}`。
   - 成功返回 `200` 与更新后的目标详情；不存在返回 `404`。
7. **`POST /v1/messages`**（无需鉴权；Header `Idempotency-Key` 可选，显式提供时长度 `1..128`）
   - 未提供去重键时生成 `auto_<UUID>`，每次 POST 都是新通知，不按正文或接收人合并。成功响应头 `Idempotency-Key` 返回实际使用的键；显式键的校验和重试语义保持不变。若未传键且未收到响应，再次 POST 会创建新通知，后端不推断它是否为重试。
   - 可选 URL query：`?openid=A&openid=B` 或 `?openid=A,B`。该模式接收消息内容字段（不含 `target`），例如 `{"text":"..."}`；所有消息类型均可批量发送。单聊 OpenID 共 1–100 个，重复去除；接收人须已绑定且启用，未知对象 `404`，未绑定/停用/拒收/范围外对象 `403`，任一失败整批不入队。其他 query、混用正文 `target`、空值或非法格式返回 `422`。
   - OpenID 模式在同一事务检查每个人和整批容量（保留回复预留量），创建独立消息任务及批次记录。`202` 返回 `{"items":[{"openid":"A","id":"msg_...","status":"queued"},...]}`；相同幂等键重试返回 `200` 和每个原任务当前元数据。接收人按 OpenID 排序输出。单个 OpenID 也使用 `items` 格式。
   - OpenID 模式的 `request_hash` 使用规范化 JSON `{"openids":sorted(set(openids)),"text":text}` 的 SHA-256。别名单发与批量共享请求键空间；跨模式复用或正文/接收人集合改变返回 `409`。批量入队不保证所有 QQ 投递同时成功，结果逐个任务查询。完整示例见[批量接口说明](batch-messages.md)。
   - 富消息沿用上述哈希算法，但将 `text` 替换为完整规范化内容字段；`type:text` 规范化为省略 `type`，保持旧文本重试兼容。
   - 别名单发使用 URL query `?target=me`，每次只能一个别名，支持单聊及群聊；不能与 `openid` 混用，也不能同时在 body 中指定 `target`。缺失、空值、重复 `target` 或非法别名返回 `422`。
   - 请求：`POST /v1/messages?target=me` + `{"text": "..."}`（`text` 为字符串、去除前后空白后非空、长度 ≤ 2000 Unicode 字符，不截断）。
   - 为兼容已部署调用方，无 query 时仍接受旧正文 `target` 形式；旧、新形式按相同逻辑内容计算哈希，原键重试返回原任务。CLI 和文档统一使用 URL 参数。
   - `request_hash` 计算：`SHA-256(json.dumps({"target": target, "text": text}, ensure_ascii=False, separators=(",", ":"), sort_keys=True))`。
   - 响应：
     - 首次入队：`202` `{"id": "msg_...", "status": "queued"}`
     - 相同幂等键且内容一致：`200`，返回与 `GET /v1/messages/{id}` 相同结构的完整任务元数据（包含 `id`、`status`、`target_alias`、`attempts`、`qq_msg_id`、`error_category` 等）
     - 相同幂等键但内容不同：`409`（`IDEMPOTENCY_CONFLICT`）
8. **`GET /v1/messages/{id}`**（无需鉴权，限定当前 `app_id`）
   - 成功返回 `200`：
     ```json
     {
       "id": "msg_...",
       "target_alias": "me",
       "mode": "proactive",
       "message_type": "text",
       "status": "sent",
       "attempts": 1,
       "qq_msg_id": "ROBOT1.0_...",
       "error_category": null,
       "qq_err_code": null,
       "qq_trace_id": null,
       "created_at": "...",
       "updated_at": "...",
       "expires_at": "..."
     }
     ```
   - 不存在或不属于当前 `app_id` 返回 `404`。

9. **`GET /v1/interactions?after=0&limit=100`**（配置管理密钥时鉴权，限定当前 AppID）
   - 返回 `items` 和 `next_after`；记录包含事件 ID、类型、会话及点击者 OpenID、按钮 ID/data、接收时间和应答结果，详见[点击查询契约](message-types.md#获取按钮点击)。
   - 只处理需 ACK 的互动类型 11/12，使用 `d.id` 应答；先保存后应答，重放去重，失败不重复执行。未结束应答尝试的记录暂不暴露游标；重放/重启后以 `unknown` 释放。

### 7.3 命令行入口（`cli.py`）

- `sender serve`：前台启动完整服务进程。
- `sender status` / `sender targets list [--pending]` / `sender targets bind <candidate_id> --alias <alias>` / `sender targets disable <alias>` / `sender targets enable <alias>` / `sender send --target <alias> --text <text> [--key <idempotency_key>]` / `sender message get <id>`：
  - 仅作为本地 HTTP 客户端请求 `http://127.0.0.1:{SENDER_PORT}`，不建立 QQ 连接、不直连 SQLite。
  - `send` 和 `message get` 不发送 Authorization；`status` 和 `targets` 仅在配置了管理密钥时携带。`send --key` 可选，省略时由服务生成新通知的键。
  - 退出码约定：成功 `0`，参数错误 `2`，业务/HTTP 错误 `1`。

---

## 8. 启停与优雅停机时序（`app.py`）

### 8.1 启动顺序

1. 加载并校验配置（`config.py`）→ 初始化脱敏日志（`logging_setup.py`）。
2. 确保 `data_dir` 可写并获取 `sender.lock` 单实例排他锁。
3. 启动单工作线程 `Storage`，初始化或校验 Schema v3；已有 v1/v2 先备份升级，再对当前 `app_id` 执行崩溃恢复（`sending -> unknown`）及留存清理。
4. 创建共享 `aiohttp.ClientSession` 及 `QQAuth` / `QQApi` / `QQGateway`。
5. 启动本地 HTTP 服务（此时 `/health/live` 返回 `200`，`/health/ready` 返回 `503`）。
6. 启动 WebSocket 网关、投递调度和定期维护协程；网关收到 `READY` 后 `/health/ready` 返回 `200`，Token 维护协程开始按有效期提前刷新。

### 8.2 优雅停机（`SIGINT` / `SIGTERM`，统一 15 秒总预算）

1. 收到停止信号立即设置停止标记，并通知 SQLite 工作线程停止接单：
   - `/health/ready` 立刻返回 `503`；
   - `/v1/messages` 拒绝新入队（返回 `503`）；
   - `commands.py` 停止接收新 QQ 指令回复入队，且 `storage.py` 两个入队写事务提交前均复核 `not stopping`。
2. 停止拉取新任务和接受新 HTTP 连接，取消网关、维护和 Token 刷新；在途 HTTP 请求与单次发送共用 13 秒排空窗口，另外预留 2 秒用于数据库关闭。
3. 排空窗口结束后，取消剩余任务并 `await` 它们退出；未获确定结果的在途发送保持 `sending`（下次启动转为 `unknown`）。窗口内取得明确发送结果则落库保存。
4. 关闭 WebSocket、本地 HTTP Server 与 `ClientSession`。
5. 等待 `Storage` 单工作线程排空未决短事务后关闭 SQLite 连接，最后释放 `sender.lock`。

---

## 9. 测试策略

1. **单元测试与本地集成测试（纯离线、`pytest` + `pytest-asyncio`）**：
   - `config.py`：优先级（`QQ_APP_ID` vs `AppID`）、非 `127.0.0.1` 拒绝、`message_ttl_seconds > 604800` 拒绝、缺失密钥不泄漏值。
   - `storage.py`：Schema 迁移与高版本拒绝、**复合外键拦截跨 AppID 任务引用**、双 AppID 同别名/旧候选/旧队列严格隔离、幂等并发竞争、事件去重+回复同事务原子性、**满队列时回复入队不突破 `outbox_limit`**、`sending -> unknown` 崩溃恢复、7 天正文清理不破坏幂等键。
   - `qq_auth.py`：短时 `502`/`429` 后退避成功且保留有效缓存、并发收到同一旧 token 的 `401` 只刷新一次、明确凭证拒绝抛永久错误。
   - `qq_api.py`：主动/被动 JSON 洁净度、`allow_redirects=False`、空 `500` / 响应体中断 / `2xx` 无 `id` / `50055002` 均判 `UNKNOWN`、`40034005` 判 `EXPIRED`、`40034128` 判 `FAILED_PERMANENT`、`X-Tps-trace-ID` 回退提取、日志脱敏。
   - `qq_gateway.py`：本地 mock WS Server 验证 `Hello`/`READY` 握手超时、事件落盘失败时不推进 `acked_seq` 重连重放、`4006/4007` 无 `Op 9` 直接重走 `Identify`、`4014`/`4915` 停在 `failed`、缺字段事件不崩溃。
   - `commands.py`：非 `message_type=0` 忽略、延迟事件按 `d.timestamp + 55m` 判定过期不续命、缺失 `timestamp` 保守拦截。
   - `delivery.py`：**同目标旧任务 `retry_wait` 时新任务不插队且其他目标不被阻塞**、离线期间过期任务自动释放容量、日额度耗尽不按 60 秒循环打、回复优先。
   - `http_api.py` & `app.py`：鉴权、64 KiB 限制、`bind` 原子启用、`pending` 三态过滤、`200` 幂等完整返回、停机信号到达时同时有 HTTP 提交 + QQ 指令 + 长时发送的 15 秒收口行为。
2. **真实环境联调（M1 最小探测 / M2 收发）**：
   - 仅在维护者指定的测试单聊和测试群验收。M1 已完成部分协议探测；按维护者要求，其余开发先完成，Token 实际续期、完整服务收发与关系事件等真号项目留待维护者统一验证。
