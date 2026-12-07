# M1 实施记录 · 2026-12-07

**真号鉴权、网关、心跳、续传、退出、单聊和群的消息接收及被动回复、单聊主动发送均已通过。测试群的主动发送被 QQ 拒绝，Token 续期尚待真号验证，M1 尚未验收。** 已获维护者授权，仅在已确认的两个测试会话验证发送。使用 `--env-file .envrc` 解析现有凭证，不执行 `.envrc`、不输出凭证。下文时间均为北京时间。

| 项目 | 离线验证 | 真号验证 |
| --- | --- | --- |
| Access Token | 缓存、提前刷新、临时失败处理、并发 401 只刷新一次 | 16:32 初次签发 `expires_in=7200`。16:40 的探测返回 `6718`，16:46 停止以切换到发送验证。16:59 开始只读探测，17:15 暂停以复测群聊回复，17:16 恢复只读探测，初始 `expires_in=4562`；18:09 在提前刷新窗口前停止，因此尚未验证续期 |
| WebSocket | 握手超时、心跳 ACK、按最后已处理序列号续传、会话失效重登、SIGTERM 退出 | 16:39 重测收到 `READY`、`RESUMED`，续传前后各收到心跳 ACK；`ClientSession.closed=True`，`-W error` 与 asyncio 调试模式下未出现 socket 或 transport 泄漏 |
| 事件 | 两类消息和八类关系或开关事件的解析；未指定目标时只保留本轮口令样本；已指定目标时不记录其它会话 | 截至 16:46，指定单聊的 `C2C_MESSAGE_CREATE` 和测试群的 `GROUP_AT_MESSAGE_CREATE` 各收到一条匹配口令的完整文本样本；八类关系或开关事件待采样 |
| 文本发送 | 单聊和群聊各两种模式；被动请求带 `msg_id` / `msg_seq=1`，主动请求不带；不确定结果不重发 | 指定单聊和测试群的被动回复、指定单聊的主动发送均通过。测试群主动发送被拒绝（HTTP 400 / `40034105`）。回复时效和序号边界、实际拒收与频控错误码待验证 |

本机 Conda `sender`：macOS ARM64，Python 3.11.18，`aiohttp` 3.14.5。`conda run --no-capture-output -n sender python -m pytest -q -W error` 复跑 **72 项通过**，`pip check` 通过。新增 TLS 回归测试：模拟对端应答 WebSocket close、但不完成 TLS shutdown，复现修复前连接未释放；修复后退出会话即释放套接字。修复按 `aiohttp` 的运行时兼容判定启用清理，不依赖固定时长等待。

**真号消息字段（脱敏）：**两类事件均有字符串 `id`（信封和 `d.id`）、`d.content` 和可解析的 `d.timestamp`，以及整数 `d.message_type`（本轮为 `0`）。单聊目标在 `d.author.user_openid`，群目标在 `d.group_openid`，群内发送者在 `d.author.member_openid`，均为字符串。本轮样本无 `d.msg_type`、`d.attachments`、`d.message_reference` 或 `d.event_id`，不据此推断其它消息类型也无这些字段。

**探测进度：**16:40 开始的只读轮已于 16:46 正常停止（9 次心跳 ACK、2 条匹配样本、未尝试发送，未完成刷新）。本机临时脱敏日志：`${TMPDIR:-/tmp}/sender-m1.JKVoNonO/probe.log`。

16:46–16:49：指定单聊的回复轮首次收到未匹配口令的文本，未触发发送；随后匹配口令，携带原 `msg_id` 和 `msg_seq=1` 发送一次 `pong`。接口返回 HTTP 200 和有效的消息 ID，维护者确认收到。脱敏日志：`${TMPDIR:-/tmp}/sender-m1-reply.M04pw1y9/probe.log`。

16:50：测试群收到匹配口令的 @ 消息，携带原 `msg_id` 和 `msg_seq=1` 向原群回复一次 `pong`。接口返回 HTTP 200 和有效的消息 ID，维护者确认群里收到。脱敏日志：`${TMPDIR:-/tmp}/sender-m1-group-reply.YpsgXCYI/probe.log`。

16:52：指定单聊匹配口令后，使用主动接口发送一次 `[Sender M1] 主动通知测试`（不带 `msg_id` 或 `msg_seq`）。接口返回 HTTP 200 和有效的消息 ID，维护者确认收到。该轮已退出。脱敏日志：`${TMPDIR:-/tmp}/sender-m1-c2c-proactive.f9XGrQKL/probe.log`。

16:54–16:55，测试群收到 `GROUP_AT_MESSAGE_CREATE`，口令匹配，主动发送请求发出一次。QQ 返回 HTTP 400 / `40034105`，无消息 ID。该错误码表示「主动消息发送失败，无权限」。探测标记为 `failed_permanent` 并退出。当前证据只覆盖此机器人在此测试群的权限，具体配置原因待确认。脱敏日志 `${TMPDIR:-/tmp}/sender-m1-group-proactive.XsWTfMxc/probe.log`。见 [QQ 官方发送群聊消息接口](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html)。

16:59 恢复只读 Token 探测，WebSocket 收到 `READY`。17:15 退出该轮以复测群聊回复，当时累计 23 次心跳 ACK，尚未进入刷新窗口。日志 `${TMPDIR:-/tmp}/sender-m1-token-refresh.PLn4aK1w/probe.log`。

17:15 在同一测试群重新启动 `--send reply`。17:16 收到匹配本轮口令的 @ 消息，携带该消息的 `d.id` 作为 `msg_id`，并设置 `msg_seq=1`，向原群回复一次 `pong`。QQ 返回 HTTP 200 和有效的消息 ID，探测记录为 `outcome=sent` 并正常退出。维护者确认群里收到 `pong`。脱敏日志 `${TMPDIR:-/tmp}/sender-m1-group-recheck.9vMaDdVm/probe.log`。17:16 恢复只读 Token 探测，日志 `${TMPDIR:-/tmp}/sender-m1-token-resumed.Px2G6PxA/probe.log`。

群内 `pong` 回复使用触发这次指令的 `GROUP_AT_MESSAGE_CREATE.d.id` 作为 `msg_id`，并发送 `msg_seq=1`。QQ 文档规定该 ID 可用于在 60 分钟内回复对应消息。测试群的设置页未显示「机器人主动在群聊内发言」。该配置入口的出处是 QQ 面向 OpenClaw 的接入指南，尚无证据表明同一入口适用于当前自建机器人。群主动通知返回 `40034105` 的具体权限原因待查。

18:09:33：只读 Token 探测正常退出，累计 77 次心跳 ACK，`token_versions=1`；未到提前刷新窗口，不能记为续期通过。完整首版代码随后完成，按维护者要求将真号验收留待其自行执行。

下一轮联调仍需核对第二次签发时间与 `expires_in`，确认实际有效期延长。群主动通知权限若仍受限，记录平台拒绝结果，不改用被动接口。最新实现与验收步骤见[首版交付记录](delivery-status.md)。
