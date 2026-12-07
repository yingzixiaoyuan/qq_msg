# M2 基础收发实施记录（2026-12-07）

本文件记录 M2 当时的阶段状态。后续已接入 SQLite 持久化、通知 API 和完整 CLI，最新结果见[首版交付记录](delivery-status.md)。

`sender serve` 已实现单聊和群 @ 的 `/ping`、`/help`，并输出连接状态与发送结果。离线回归 75 项通过，常驻入口的真号场景待联调。

`Command` 封装指令名、帮助说明和生成回复的方法。`PingCommand`、`HelpCommand` 继承并实现该接口，`CommandRouter` 按指令名调用对应实现。帮助内容从同一注册表生成。测试注册 `/echo` 后，路由和 `/help` 均能识别它。

探测与服务共用 `QQGateway`、事件解析、`QQEvent.reply_deadline()` 和 `QQApi.reply_to()`。被动回复始终使用触发消息的 `d.id` 作为 `msg_id`，并携带 `msg_seq=1`。离线联调通过 CLI 启动，检查了单聊与原群的实际 HTTP 路径和请求体、过期拦截、目标过滤和 SIGTERM 退出。早期的未绑定回复冷却已按维护者要求删除，单聊和群聊均允许连续多次触发指令。

M2 当时使用进程内发送队列，在本次运行中去重；M3 已将它替换为 SQLite，重启保留队列、去重和发送结果。

真号联调使用 README 中的 `--target` 参数限定到已授权的测试会话。只读 Token 探测已退出，完整服务与 Token 续期待维护者自行验证。群主动通知权限仍按 M1 的实际回执记录。
