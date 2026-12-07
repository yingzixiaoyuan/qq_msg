# Sender

Sender 使用 Python 和 `aiohttp` 直连 QQ 机器人 OpenAPI v2 与 WebSocket。服务处理单聊和群 @ 的 `/ping`、`/help`，支持单聊 `/bind` 自助绑定，通过本地 HTTP 按别名单发或按多个 OpenID 批量发送文本通知，使用 SQLite 保存绑定、发送队列和结果。

参见[需求](doc/requirements.md)、[技术设计](doc/design.md)和[首版交付记录](doc/delivery-status.md)。

## 安装与离线测试

在项目根目录执行。已有可用的 Conda `sender` 环境时，跳过创建；迁移到另一台机器时，重新创建环境，不复制原环境目录。

```sh
conda env create -f environment.yml
conda run -n sender python -m pip install -r requirements.lock.txt
conda run -n sender python -m pip install --no-deps --no-build-isolation -e .
conda run -n sender sender --help
conda run -n sender python -m pytest -q -W error
```

测试使用本地回环模拟服务和假凭证。`python -m sender` 和 `sender` 使用同一命令行入口。

## 凭证配置

在 `.envrc` 配置 `QQ_APP_ID`、`QQ_APP_SECRET` 和 `SENDER_API_TOKEN`。后者是本机 HTTP 密钥，可用 `openssl rand -hex 32` 生成。已有 `.envrc` 时，在原文件中补齐缺项。[配置示例](.env.example)

- 配置文件支持简单赋值和 `export`。进程环境优先于配置文件，同一来源内 `QQ_APP_ID` / `QQ_APP_SECRET` 优先于 `AppID` / `AppSecret`。
- `make start` 默认读取 `.envrc`。直接运行 `sender` 时，用 `--env-file` 指定文件。省略该参数时只尝试读取当前目录的 `.env`。
- `serve` 需要三项凭证。`status`、`targets`、`send` 和 `message get` 只读取本地 API 密钥和端口。`probe` 只需要 QQ 凭证。
- 本地接口固定监听 `127.0.0.1`，默认端口 `8765`。`SENDER_DATA_DIR` 默认是 `~/.local/share/sender`，数据库和日志分别位于其中的 `sender.db`、`logs/sender.log`。

## 启动与验收

```sh
make start
```

在项目根目录执行。`make` 会激活 Conda `sender` 环境。用 `make start SENDER_ENV_FILE=/path/to/sender.env` 指定其他配置，按 Ctrl+C 停止。启动前先结束同一机器人的探测和旧服务。

1. 等待日志出现 `state=ready`。如需限定到授权的测试会话，先用下面的只读探测获取指纹，再用 `make start ARGS="--target $TEST_C2C --target $TEST_GROUP"` 启动。该参数同时限定 QQ 事件处理和发送。
2. 在测试单聊发送 `/ping`，在测试群 @ 机器人并发送 `/ping`，确认两处分别收到 `pong`。可以接着发送 `/help`，也可以连续多次触发同一指令；每条新指令消息单独回复，无需绑定或等待本地回复冷却。
3. 在另一个终端激活 `sender`，用下面的命令查询状态、绑定接收对象并提交一条测试通知。

```sh
conda activate sender
sender --env-file .envrc status
sender --env-file .envrc targets list --pending
sender --env-file .envrc targets bind <单聊候选ID> --alias me
sender --env-file .envrc targets bind <群聊候选ID> --alias ops_group
sender --env-file .envrc send --target me --text '备份完成' --key backup-run-001
sender --env-file .envrc message get <发送返回的任务ID>
```

将 `<…>` 替换为实际 ID。用 `targets list` 查看绑定，用 `targets disable me` 或 `targets enable me` 停用或启用接收对象。先退出服务再重启，确认绑定、发送记录和幂等结果仍可查询。

### 在单聊中绑定

直接给机器人发送 `/bind 123456789` 或 `/bind me`，收到绑定成功后，即可在 HTTP 正文中指定 `{"target":"123456789","text":"任务完成"}`。无需先查询候选 ID。QQ 号只作为自行填写的本地别名，不验证归属；别名冲突不会覆盖，重复绑定不会恢复管理员停用，群绑定仍使用本机管理端。详见[绑定指令](doc/bind-command.md)。

### URL 指定一个或多个 OpenID

```sh
curl --request POST 'http://127.0.0.1:8765/v1/messages?openid=OPENID_A&openid=OPENID_B' \
  --header "Authorization: Bearer $SENDER_API_TOKEN" \
  --header 'Content-Type: application/json' \
  --header 'Idempotency-Key: batch-notice-001' \
  --data '{"text":"任务完成"}'
```

也支持 `?openid=OPENID_A,OPENID_B`；仅一个接收人时写 `?openid=OPENID_A`。填真实单聊 OpenID，可从鉴权后的 `GET /v1/targets` 查询；此参数不接受 QQ 号别名或群标识。接收人须已绑定且启用，每次最多 100 个，重复标识只投递一次。正文只含 `text`，返回 `{"items":[{"openid":"...","id":"msg_...","status":"queued"},...]}`。

所有接收人校验通过且队列有足够容量才整批入队；QQ 投递结果按人独立查询。用相同幂等键和相同接收人集合、正文重试会返回原任务，即使参数顺序不同也不会重复发送。详见[批量接口说明](doc/batch-messages.md)。

### 调用方如何判断结果

本机程序可向 `POST /v1/messages` 提交 `{"target":"me","text":"备份完成"}`，附上 `Content-Type: application/json`、`Authorization: Bearer <本地密钥>` 和 `Idempotency-Key: <业务任务唯一键>`。首次 `202` 表示已入队。使用同一个键和相同内容重试时返回原任务，用相同键提交不同内容返回 `409`。队列满时返回 `429`，重试时继续使用同一个键。其他接口见设计文档第 7 节。[HTTP 接口约定](doc/design.md#7-本地-http-api-与-cli-详细契约)

通过 `GET /v1/messages/{id}` 查询最终状态。`sent` 表示 QQ 接口确认并返回平台消息 ID，`failed` 或 `expired` 可查看 `error_category` 和 `qq_err_code`。`unknown` 表示需要核对 QQ 会话里的实际投递情况，服务会停止自动重投。

群 @ 回复使用本次 @ 消息的 `d.id` 作为 `msg_id`，并发送 `msg_seq=1`。群主动通知有独立权限。真号探测中，测试群的被动回复成功，主动发送返回 `40034105`，服务会将这个错误记录为 `failed` / `permission`。测试单聊的主动发送已在探测中通过。

## 常驻和迁移

使用本机进程管理器时，将项目目录设为工作目录，用 Conda `sender` 环境中 `sender` 的绝对路径执行 `sender serve --env-file /absolute/path/sender.env`。设置失败重启间隔和适当的重试上限，停止信号使用 `SIGTERM`，留出至少 15 秒。进程管理器可检查 `GET /health/live` 和 `GET /health/ready`，详细状态通过鉴权接口查询。退出期间可能错过新的 QQ 事件，本地队列只恢复已经入库的任务。

迁移时停止旧服务，备份并复制 `sender.db`，若还存在 `sender.db-wal`、`sender.db-shm`，将配套文件一并复制。新机器重新安装 Conda 环境和项目，单独传输配置并更新 `SENDER_DATA_DIR`，使用同一 AppID 启动。若配置了 QQ 出口 IP 白名单，也要更新。核对绑定、任务和 `ready` 后再切换本机调用方。当前使用 SQLite v2，首次打开 v1 库时自动生成同目录 `sender.db.v1-*.bak` 备份，并在事务中增加批次表；其他不兼容版本会保留原库并报错。旧代码不能读取 v2 库；若要回退，先停止新实例，核对并保留升级后新增任务，再使用升级前备份，不直接覆盖正在使用的数据库。

## 真实账号联调（仅在获得授权后执行）

请维护者先确认**测试单聊和测试群**及其收发授权，确认后台是 WebSocket 接入、已订阅所需事件（以及已配置 IP 白名单时，本机出口 IP 可用）。不要与正在运行的同一机器人实例并行探测。

### 1. 只观察，确认会话指纹

```sh
conda run --no-capture-output -n sender sender probe --env-file .envrc --confirm-live --duration 120
```

`--confirm-live` 允许连接真实平台；不加 `--send` 就不发送聊天消息。等待 `probe_ready`，在指定单聊中输入该行的 `marker`，或在指定群 @ 机器人后输入该 `marker`。未指定 `--target` 时，只输出匹配本轮口令的样本。从 `marker_matched: true` 的 `qq_sample` 记录 `target`，后续可用它过滤样本或指定收件会话。它是 `c2c:` 或 `group:` 加 24 位十六进制字符，不是 QQ 号、群号或 OpenID。

探测样本以 JSONL 输出到 stdout，状态日志走 stderr。`field_types` 仅展示白名单字段的类型或缺失情况。在指定 `--target` 的观察轮可采样关系或开关事件，也能看到已识别目标但缺少原消息 ID 的事件（`complete: false`，不会触发发送）。输出不记录消息正文、原始 OpenID 或凭证。观察时确认心跳已有 ACK；可用 Ctrl-C / SIGTERM 退出并检查 `probe_summary`。

### 2. 分别检查续传与提前刷新

以下命令分开运行，不发送聊天消息：

```sh
conda run --no-capture-output -n sender sender probe --env-file .envrc --confirm-live --reconnect-once
conda run --no-capture-output -n sender sender probe --env-file .envrc --confirm-live --watch-token --duration 7500
```

续传测试不采样会话，须看到 `resumed_seen: true`，重新登录不算续传成功。`--watch-token` 可以用同一轮的 `marker` 同时确认测试会话。刷新测试按平台返回的 `expires_in` 等到提前刷新窗口，不强制刷新；若初始 TTL 长于探测时长，请调整 `--duration`。核对两次请求的时间与 `expires_in`，确认有效期确实延长，不能只凭版本号递增判定续期成功。

### 3. 每轮只测试一个会话和一种发送模式

将 `TARGET` 设为步骤 1 中**已授权会话**的 `target` 值，再按需分别执行：

```sh
conda run --no-capture-output -n sender sender probe --env-file .envrc --confirm-live --target "$TARGET" --send reply
conda run --no-capture-output -n sender sender probe --env-file .envrc --confirm-live --target "$TARGET" --send proactive
```

测试群里 `@机器人` 后收到 `pong`，用 `--send reply`。它从本次群消息事件的 `d.id` 取得 `msg_id`，同时发送 `msg_seq=1`。`--send proactive` 用于验证没有关联原消息的通知，发送固定测试文本。

每轮在指定会话输入 `probe_ready` 给出的 `/ping <随机串>`（群内须 @ 机器人）。当前轮匹配的有效消息才会触发发送。每轮最多发送一条逻辑测试消息，仅明确的 HTTP 401 可在更新凭证后重发一次。

查看 `send_result` 的 `outcome`、`http_status` 和 `err_code`。`sent` 表示接口明确返回成功，不代表已读；`unknown` 不要直接重发，先在测试会话核对实际结果。在授权的测试会话内采样好友、群关系及主动消息开关事件，不为采样主动刷量触发频控。若某场景不允许主动发送，记录结果并由维护者决定是否缩减范围，不改用被动回复掩盖限制。
