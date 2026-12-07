# Sender

通过 HTTP 向 QQ 发送通知。支持文本、Markdown、图片、语音、视频、文件、图文卡片，以及链接、指令和回调按钮。

Sender 使用 Python 3.11 和 `aiohttp` 连接 QQ 官方机器人，后台自动获取、续期 QQ Token，并用 SQLite 保存绑定、发送队列和结果。调用方只需提供接收对象和消息，发送与结果查询都不需要 Token。

- 支持单聊和群聊；单聊可按多个 OpenID 批量发送。
- 在机器人单聊中用 `/bind <QQ号或别名>` 绑定接收人。
- 不传去重键时，每次 POST 都是新通知；需要重试去重时再传 `Idempotency-Key`。
- 当前适用于 macOS/Linux 单进程运行，HTTP 固定监听本机 `127.0.0.1:8765`。

## 快速开始

### 1. 安装

在项目根目录执行，需要已安装 Conda：

```sh
conda env create -f environment.yml
conda run -n sender python -m pip install -r requirements.lock.txt
conda run -n sender python -m pip install --no-deps --no-build-isolation -e .
```

已有可用的 `sender` 环境时跳过第一条。`sender` 和 `python -m sender` 是同一命令行入口。

### 2. 配置机器人

首次配置时，复制模板并填写 `.envrc`；已有配置时直接编辑，不覆盖凭证：

```sh
cp -n .env.example .envrc
```

最少只需填写：

```dotenv
QQ_APP_ID=你的机器人AppID
QQ_APP_SECRET=你的机器人AppSecret
```

项目使用已完成个人认证的 QQ 官方机器人。后台接入方式使用 WebSocket；已设置 QQ 出口 IP 白名单时，需允许运行机器的出口 IP。配置文件和数据库已被 Git 忽略。

### 3. 启动

```sh
make start
```

`make start` 自动激活 Conda `sender` 环境并读取 `.envrc`。日志出现 `state=ready` 后即可使用。按 Ctrl+C 停止；更新代码后需停止旧服务再重新启动。

指定其他配置文件：

```sh
make start SENDER_ENV_FILE=/absolute/path/sender.env
```

也可直接运行：

```sh
conda run --no-capture-output -n sender sender serve --env-file .envrc
```

同一机器人不要同时启动服务和探测进程。

### 4. 绑定接收人

在与机器人的 QQ 单聊中发送：

```text
/bind me
```

收到绑定成功的回复后，`me` 就可以作为接收别名。也可以使用 `/bind 123456789`，后续使用 URL 参数 `?target=123456789`。

QQ 号在这里是自行填写的本地别名，服务不验证号码归属。实际投递依赖绑定的 OpenID，不能仅凭任意 QQ 号找到用户。

### 5. 发送第一条通知

在另一个终端运行：

```sh
curl 'http://127.0.0.1:8765/v1/messages?target=me' --json '{"text":"任务完成"}'
```

`--json` 自动使用 POST，并设置 JSON 请求头，无需另外指定 `-X POST` 或 `Content-Type`；需要 curl 7.82.0 或更新版本。接收对象放在 URL，消息内容放在 JSON body。

接单后返回 HTTP `202`：

```json
{"id":"msg_实际任务ID","status":"queued"}
```

`queued` 表示已入队。将返回的 `id` 放入下面的地址查询结果：

```sh
curl 'http://127.0.0.1:8765/v1/messages/msg_实际任务ID'
```

只有 `status` 为 `sent` 时，才表示 QQ 接口已确认发送成功。

## 按 OpenID 单发或批量发送

查询接收对象：

```sh
conda run -n sender sender --env-file .envrc targets list
```

使用 QQ 号别名时直接写 `?target=已绑定的QQ号`。需要按 OpenID 发送时，从单聊对象记录中取 `openid` 字段。`tgt_…` 是本地候选 ID，`msg_…` 是发送任务 ID，都不能当 OpenID 使用。

将示例中的 `OPENID_A`、`OPENID_B` 替换为真实、已绑定且启用的单聊 OpenID：

```sh
curl 'http://127.0.0.1:8765/v1/messages?openid=OPENID_A&openid=OPENID_B' --json '{"text":"任务完成"}'
```

也支持 `?openid=OPENID_A,OPENID_B`；只发给一个人时使用 `?openid=OPENID_A`。使用 query 时，正文不再传 `target`。

```json
{
  "items": [
    {"openid":"OPENID_A","id":"msg_任务A","status":"queued"},
    {"openid":"OPENID_B","id":"msg_任务B","status":"queued"}
  ]
}
```

每次最多输入 100 个 OpenID，重复值只投递一次。所有对象和整批容量校验通过后才入队；实际发送按人独立处理，结果按每个任务 ID 查询。群聊使用下文的群别名发送方式。

## 消息类型

所有消息的接收对象都放在 URL：绑定别名使用 `?target=me` 或 `?target=ops_group`，真实单聊 OpenID 使用 `?openid=OPENID_A`。body 只放下表中的消息内容。`target` 每次指定一个别名，`openid` 可指定多个接收人，两种参数不能混用。

| 类型 | JSON 正文 |
| --- | --- |
| 文本 | `{"text":"任务完成"}` |
| Markdown | `{"type":"markdown","text":"# 任务完成\n\n**成功** 128 个文件"}` |
| 图片 | `{"type":"image","url":"https://example.com/photo.jpg"}` |
| 语音 | `{"type":"voice","url":"https://example.com/audio.silk"}` |
| 视频 | `{"type":"video","url":"https://example.com/video.mp4"}` |
| 文件 | `{"type":"file","url":"https://example.com/report.pdf","filename":"报告.pdf"}` |
| 图文卡片 | `{"type":"card","title":"任务完成","description":"查看报告","url":"https://example.com/report","image_url":"https://example.com/cover.jpg"}` |

媒体 URL 必须换成 QQ 能直接下载的真实公网地址。后端负责上传，不接受本地文件路径或 Base64，也不自动转码。图片、语音、视频和文件均可附加 `text` 说明与 `filename`。

文本最多 2000 字符，Markdown 最多 16000 字符，请求体最多 64 KiB。图文卡片的标题为 1–50 字符、描述为 1–200 字符，两个 URL 都必须为 HTTPS、各不超过 1024 字符。平台另有媒体格式、大小和权限限制，详见[消息类型与按钮](doc/message-types.md)。

### 直接测试 Markdown

完成 `/bind me` 后，直接复制下面的一行命令。若绑定的是 QQ 号别名，将 URL 中的 `me` 换成该别名：

```sh
curl 'http://127.0.0.1:8765/v1/messages?target=me' --json '{"type":"markdown","text":"# Markdown 测试\n\n**这是加粗文字**\n\n*这是斜体文字*\n\n- 第一项\n- 第二项\n\n> 这是一段引用"}'
```

也可以在项目根目录读取[同一条测试消息 JSON](examples/markdown-message.json)：

```sh
curl 'http://127.0.0.1:8765/v1/messages?target=me' --json @examples/markdown-message.json
```

测试内容包括标题、加粗、斜体、列表和引用。两种写法都会把 JSON 放入请求体。JSON 字符串内的换行写为 `\n`，不要在双引号内部直接插入真实换行。

## 按钮与点击回调

在消息正文附加 `keyboard`。例如，发送一个“确认”按钮：

```sh
curl 'http://127.0.0.1:8765/v1/messages?target=me' --json '{"type":"markdown","text":"任务完成，请确认。","keyboard":{"content":{"rows":[{"buttons":[{"id":"confirm","render_data":{"label":"确认","style":1},"action":{"type":1,"permission":{"type":2},"data":"confirm:job-123"}}]}]}}}'
```

| `action.type` | 动作 | `data` 示例 |
| --- | --- | --- |
| `0` | 跳转链接或小程序 | `https://example.com/report` |
| `1` | 产生点击回调 | `confirm:job-123` |
| `2` | 将指令插入聊天输入框 | `/ping` |

回调按钮的点击由 Sender 自动应答并保存，业务端轮询读取：

```sh
curl 'http://127.0.0.1:8765/v1/interactions?after=0&limit=100'
```

响应包含 `items` 和 `next_after`。每条记录提供 `id`、`button_id`、`button_data`、点击者 `user_openid`、会话 `target_openid` 和 `ack_status`。下一次将 `next_after` 作为 `after`；业务动作由调用方处理并按事件 ID 去重，点击记录保存七天。

此接口属于管理接口，配置 `SENDER_API_TOKEN` 后需携带管理密钥。按钮布局、权限和回调状态详见[完整说明](doc/message-types.md#获取按钮点击)。

## 接收对象管理

### 用 QQ 号作为本地接收别名

候选 ID 可通过 `sender --env-file .envrc targets list --pending` 或鉴权后的 `GET /v1/targets?pending=true` 查询。目标用户先与机器人建立好友关系并发送一条消息，服务从事件中取得其 OpenID。确认候选对应的实际会话后，可以把目标 QQ 号作为别名绑定一次：

```sh
sender --env-file .envrc targets bind <单聊候选ID> --alias <目标QQ号>
```

以后向 `POST /v1/messages?target=<目标QQ号>` 提交 `{"text":"任务完成"}` 即可，无需提供 Token 或幂等键。这里的 QQ 号是人工指定的本地别名，服务仍按绑定的 OpenID 投递；没有这次绑定时，填写 QQ 号会返回对象不存在。

官方[用户信息接口](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_info.get.html)可按 OpenID 查询昵称、头像和主动消息接收开关，同样需要已有 OpenID。当前公开文档未提供 QQ 号转 OpenID 的查询接口，不能通过普通 QQ 号直接发现任意用户。Sender 当前的候选列表展示本地发现记录，尚未接入该昵称/头像查询接口。

### 在单聊中绑定

`/bind me` 会从当前消息取得发送者 OpenID，登记、绑定并启用接收人，无需提前发送 `/ping`。别名为 1–64 个字母、数字、下划线或连字符，以字母或数字开头。

别名冲突不会覆盖已有对象；已绑定对象不能通过 `/bind` 改名；管理员停用后重复绑定也不会恢复启用。详细规则见[绑定指令](doc/bind-command.md)。

机器人同时支持 `/ping` 和 `/help`，单聊及群 @ 均可连续触发，不设置本地回复冷却；同一平台消息重放会去重。

### 绑定群聊

先在群里 @ 机器人并发送 `/ping`，再查询候选并绑定。以下命令在已激活的 `sender` 环境中执行，将 `tgt_实际群候选ID` 替换为对应群记录的 `id`：

```sh
conda activate sender
sender --env-file .envrc targets list --pending
sender --env-file .envrc targets bind tgt_实际群候选ID --alias ops_group
```

发送群通知：

```sh
curl 'http://127.0.0.1:8765/v1/messages?target=ops_group' --json '{"type":"markdown","text":"# 发布完成\n\n版本 **1.2.3**"}'
```

群主动发送与群 @ 回复的权限分别判断。已有真号记录中，测试群 @ 回复成功，但主动发送返回 `40034105`，按 `failed` / `permission` 记录；不要把绑定成功当作平台已授权。

### 停用与启用

```sh
sender --env-file .envrc targets disable me
sender --env-file .envrc targets enable me
```

CLI 通过本地 HTTP 管理运行中的服务，不另建 QQ 连接。文本通知也可使用 CLI：

```sh
sender --env-file .envrc send --target me --text '备份完成'
sender --env-file .envrc message get msg_实际任务ID
```

## 发送结果与重试

| 任务状态 | 含义 |
| --- | --- |
| `queued` | 等待发送 |
| `sending` | 正在上传或发送 |
| `retry_wait` | 等待允许的重试 |
| `sent` | QQ 确认成功，已保存平台消息 ID；不代表用户已读 |
| `failed` | 明确失败，可查看 `error_category` 和 `qq_err_code` |
| `expired` | 已过有效期，不再发送 |
| `unknown` | 无法确认是否已发送，停止自动重投；先核对 QQ 会话 |

默认每次 POST 都创建新通知，相同正文也可重复发送。需要对同一次通知重试去重时，才增加可选请求头：

```sh
curl 'http://127.0.0.1:8765/v1/messages?target=me' -H 'Idempotency-Key: backup-20261207-001' --json '{"text":"备份完成"}'
```

相同键、相同接收对象和完整内容返回原任务 `200`，不重复发送；同键改内容返回 `409`。不同通知使用不同键。未提供键时，后端生成新键并放在响应头 `Idempotency-Key` 中；不带原键重新 POST 会创建新通知。

## HTTP 接口

默认地址为 `http://127.0.0.1:8765`。下面标为“管理”的接口仅在配置 `SENDER_API_TOKEN` 时需要 `Authorization: Bearer <管理密钥>`。

| 方法与路径 | 用途 | 鉴权 |
| --- | --- | --- |
| `GET /health/live` | 进程存活 | 无 |
| `GET /health/ready` | QQ 连接及存储就绪 | 无 |
| `POST /v1/messages` | 单发或批量通知 | 无 |
| `GET /v1/messages/{id}` | 查询发送结果 | 无 |
| `GET /v1/status` | 运行状态 | 管理 |
| `GET /v1/targets` | 接收对象，支持 `?pending=true` | 管理 |
| `POST /v1/targets/bind` | 绑定候选与别名 | 管理 |
| `PATCH /v1/targets/{alias}` | 启用或停用 | 管理 |
| `GET /v1/interactions` | 读取按钮点击 | 管理 |

常见错误：`401` 管理密钥错误，`403` 对象不可用，`404` 对象或任务不存在，`409` 别名或幂等键冲突，`413` 请求体过大，`422` JSON/字段无效（例如混用 `target` 和 `openid`），`429` 本地队列满，`503` 服务停止或存储不可用。详细契约见[技术设计](doc/design.md#7-本地-http-api-与-cli-详细契约)。

## 配置项

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `QQ_APP_ID` | 必填 | 机器人 AppID，兼容 `AppID` |
| `QQ_APP_SECRET` | 必填 | 机器人密钥，兼容 `AppSecret` |
| `SENDER_PORT` | `8765` | 本地 HTTP 端口 |
| `SENDER_DATA_DIR` | `~/.local/share/sender` | 数据库和日志目录 |
| `SENDER_API_TOKEN` | 空 | 可选管理接口密钥；发送和结果查询无需此密钥 |
| `SENDER_LOG_LEVEL` | `INFO` | 日志级别 |
| `SENDER_OUTBOX_LIMIT` | `1000` | 活跃发送任务上限 |
| `SENDER_REPLY_RESERVE` | `20` | 指令回复预留容量；总容量不超过 20 时默认 0 |
| `SENDER_MESSAGE_TTL_SECONDS` | `86400` | 主动通知有效期，最多七天 |
| `SENDER_GLOBAL_SEND_INTERVAL_SEC` | `3.0` | 主动消息的全局发送间隔（秒） |
| `SENDER_TARGET_SEND_INTERVAL_SEC` | `4.0` | 同一对象主动发送间隔（秒） |

完整模板见 [.env.example](.env.example)。配置文件支持普通赋值和 `export`；进程环境优先于文件，同一来源内 `QQ_APP_ID` / `QQ_APP_SECRET` 优先于兼容别名。直接执行 `sender` 时，未指定 `--env-file` 则尝试读取当前目录的 `.env`；`make start` 默认读取 `.envrc`。

## 常驻和迁移

常驻运行可交给 macOS launchd 或 Linux systemd。使用 Conda `sender` 环境中可执行文件的绝对路径，命令为 `sender serve --env-file /absolute/path/sender.env`，停止信号用 `SIGTERM`，留出至少 15 秒停止窗口。

健康检查使用 `/health/live` 与 `/health/ready`；QQ 暂时离线时，服务可以继续接单，但发送会等待连接恢复。日志默认位于 `~/.local/share/sender/logs/sender.log`。

换机器或重新部署时：

1. 停止旧实例，确认进程退出。
2. 备份并复制 `SENDER_DATA_DIR` 中的 `sender.db`；若存在 `sender.db-wal`、`sender.db-shm`，一并复制。配置文件单独迁移。
3. 在新机器重建 Conda 环境并安装项目，配置相同 AppID，更新数据目录及必要的 QQ 出口 IP 白名单。
4. 启动新实例，检查绑定、任务和 readiness，再切换调用方。

绑定与 OpenID 对应关系在数据库中，重新部署时保留或迁移数据库即可沿用。不要直接复制 Conda 环境，也不要在服务运行时只复制单个数据库文件。

当前数据库为 SQLite v3。首次打开 v1/v2 库会自动创建同目录 `.bak` 备份并事务升级，保留绑定和任务；旧程序无法直接读取 v3。回退时先停止新服务并核对升级后新增任务，再使用兼容版本的数据库备份。

终态消息正文及互动记录按七天规则清理，任务元数据按三十天规则清理；绑定保留。升级备份不会随在线清理自动删除。

## 开发与验证

```sh
conda run --no-capture-output -n sender python -m pytest -q -W error
```

功能回归覆盖消息收发、幂等、异常恢复和数据库迁移，测试使用本地 QQ API/WebSocket 模拟服务和假凭证。完整记录见[交付记录](doc/delivery-status.md)；媒体展示及实际平台权限仍需真实账号验收。

真实账号探测、会话指纹、续传和 Token 刷新验证已整理到[联调说明](doc/live-validation.md)。探测过程与正常通知调用分开使用。

## 进一步阅读

- [消息类型、媒体限制与按钮回调](doc/message-types.md)
- [批量发送与幂等规则](doc/batch-messages.md)
- [单聊绑定规则](doc/bind-command.md)
- [需求说明](doc/requirements.md)
- [技术设计与接口约定](doc/design.md)
- [QQ 官方接口调研](doc/qq-bot-integration.md)
