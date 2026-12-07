# 真实账号联调

请维护者先确认**测试单聊和测试群**及其收发授权，确认后台是 WebSocket 接入、已订阅所需事件（以及已配置 IP 白名单时，本机出口 IP 可用）。不要与正在运行的同一机器人实例并行探测。

## 1. 只观察，确认会话指纹

```sh
conda run --no-capture-output -n sender sender probe --env-file .envrc --confirm-live --duration 120
```

`--confirm-live` 允许连接真实平台；不加 `--send` 就不发送聊天消息。等待 `probe_ready`，在指定单聊中输入该行的 `marker`，或在指定群 @ 机器人后输入该 `marker`。未指定 `--target` 时，只输出匹配本轮口令的样本。从 `marker_matched: true` 的 `qq_sample` 记录 `target`，后续可用它过滤样本或指定收件会话。它是 `c2c:` 或 `group:` 加 24 位十六进制字符，不是 QQ 号、群号或 OpenID。

探测样本以 JSONL 输出到 stdout，状态日志走 stderr。`field_types` 仅展示白名单字段的类型或缺失情况。在指定 `--target` 的观察轮可采样关系或开关事件，也能看到已识别目标但缺少原消息 ID 的事件（`complete: false`，不会触发发送）。输出不记录消息正文、原始 OpenID 或凭证。观察时确认心跳已有 ACK；可用 Ctrl-C / SIGTERM 退出并检查 `probe_summary`。

## 2. 分别检查续传与提前刷新

以下命令分开运行，不发送聊天消息：

```sh
conda run --no-capture-output -n sender sender probe --env-file .envrc --confirm-live --reconnect-once
conda run --no-capture-output -n sender sender probe --env-file .envrc --confirm-live --watch-token --duration 7500
```

续传测试不采样会话，须看到 `resumed_seen: true`，重新登录不算续传成功。`--watch-token` 可以用同一轮的 `marker` 同时确认测试会话。刷新测试按平台返回的 `expires_in` 等到提前刷新窗口，不强制刷新；若初始 TTL 长于探测时长，请调整 `--duration`。核对两次请求的时间与 `expires_in`，确认有效期确实延长，不能只凭版本号递增判定续期成功。

## 3. 每轮只测试一个会话和一种发送模式

将 `TARGET` 设为步骤 1 中**已授权会话**的 `target` 值，再按需分别执行：

```sh
conda run --no-capture-output -n sender sender probe --env-file .envrc --confirm-live --target "$TARGET" --send reply
conda run --no-capture-output -n sender sender probe --env-file .envrc --confirm-live --target "$TARGET" --send proactive
```

测试群里 `@机器人` 后收到 `pong`，用 `--send reply`。它从本次群消息事件的 `d.id` 取得 `msg_id`，同时发送 `msg_seq=1`。`--send proactive` 用于验证没有关联原消息的通知，发送固定测试文本。

每轮在指定会话输入 `probe_ready` 给出的 `/ping <随机串>`（群内须 @ 机器人）。当前轮匹配的有效消息才会触发发送。每轮最多发送一条逻辑测试消息，仅明确的 HTTP 401 可在更新凭证后重发一次。

查看 `send_result` 的 `outcome`、`http_status` 和 `err_code`。`sent` 表示接口明确返回成功，不代表已读；`unknown` 不要直接重发，先在测试会话核对实际结果。在授权的测试会话内采样好友、群关系及主动消息开关事件，不为采样主动刷量触发频控。若某场景不允许主动发送，记录结果并由维护者决定是否缩减范围，不改用被动回复掩盖限制。
