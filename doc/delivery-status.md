# 首版交付记录 · 2026-12-07

首版功能代码已完成，等待维护者统一进行真实账号验收。此次按“补齐所有未完成功能，中间不用停止等待”的要求继续开发；没有追加真实 QQ 消息发送。启动入口仍为 `make start`。

账号已完成个人认证，这一前提已确认。官方现行文档支持个人认证机器人发送单聊和群聊主动消息，频控及错误码的复核结果见[接入记录](qq-bot-integration.md#主动消息个人认证)。不能将测试群的权限拒绝解释为个人认证不支持该能力。

## 已交付能力

| 范围 | 当前实现 |
| --- | --- |
| QQ 接入与基础指令 | Token 提前刷新、WS 心跳/续传/失效重登；单聊与群 @ 的 `/ping`、`/help`；群回复使用本次消息 `d.id` 和 `msg_seq=1` |
| 对象管理 | 从消息和关系事件发现候选；人工绑定别名即启用；支持停用/启用；关系状态、主动消息开关、本地启用分别保存 |
| 本地 HTTP 与 CLI | 固定回环监听和 Bearer 鉴权；状态、候选、绑定、通知提交、任务结果查询；本地 CLI 不另建 QQ 连接 |
| 持久化 | SQLite v1/WAL、单工作线程、单实例锁；对象与任务按 AppID 隔离；通知幂等与指令去重在事务中完成 |
| 投递恢复 | 回复优先、同对象同模式 FIFO、发送间隔与平台限流冷却、最多三次业务尝试；离线仍过期；`sending` 重启转 `unknown`，不自动重发 |
| 运行维护 | 15 秒停机预算、日志脱敏及轮转、7 天正文与去重清理、30 天任务元数据清理；安装、常驻和停机迁移说明 |

新增模块为 `storage.py`、`schema.sql`、`delivery.py` 和 `http_api.py`；现有 `app.py`、`cli.py`、配置、鉴权维护与日志接入同一服务。SQL 文件随 Python 包分发。没有引入新的运行依赖。

## 离线验证

完整回归 **96 项通过（11.46 秒，警告按错误处理）**，`pip check` 无依赖冲突。离线 wheel 构建成功，解包到独立临时目录后确认 `schema.sql` 随包分发，并从该包成功初始化、查询 SQLite v1。

在 Conda `sender` 环境执行，测试使用假凭证和 `127.0.0.1` 模拟 QQ API/WS：

```sh
conda run --no-capture-output -n sender python -m pytest -q -W error
conda run -n sender python -m pip check
```

测试覆盖并发相同幂等键只建一个任务、重复键冲突、停用后的幂等查询、双 AppID 隔离、满队列的回复预留与总容量、未绑定冷却、重启后回复去重、对象状态重新检查、未知发送结果、离线过期、数据留存及迁移新目录。

本轮补充服务级测试：

- 在途发送尚未返回时停止，窗口内完成的结果保存为 `sent`；窗口外保留 `sending`，重启后成为 `unknown`，实际请求次数仍为一次。
- 停机前尚未发送的任务保持 `queued`，重启后继续投递一次。
- 一个对象收到 `429` / `Retry-After` 后遵守等待时间，其他对象正常投递，同一对象后续任务不插队。

此前已用伪终端向实际 `make start` 输入 Ctrl+C，验证正常排空和超时退出均在 15 秒预算内、实例锁释放、重启不重复发送。Makefile 使用 Conda 激活后直接 `exec sender`，避免 `conda run` 抢先中断进程导致在途结果未落库。CLI 的 SIGTERM 关闭 WS 和资源释放另有自动化回归。

## 维护者真号验收步骤

1. 在项目根目录执行 `make start`，等日志出现 `state=ready`。需要限定测试对象时使用 README 的 `--target` 指纹参数。
2. 测试单聊 `/ping`、`/help`，群内 @ 机器人后测试相同指令，确认回复在原会话且只出现一次。未绑定会话两次指令至少间隔 30 秒。
3. 在另一个终端执行下列命令，将尖括号内容替换成实际返回的 ID：

   ```sh
   conda activate sender
   sender --env-file .envrc status
   sender --env-file .envrc targets list --pending
   sender --env-file .envrc targets bind <单聊候选ID> --alias me
   sender --env-file .envrc targets bind <群候选ID> --alias ops_group
   sender --env-file .envrc send --target me --text 'Sender 验收通知' --key acceptance-001
   sender --env-file .envrc message get <任务ID>
   ```

4. 确认测试单聊实际收到通知，任务最终为 `sent` 且 `qq_msg_id` 非空。重复执行相同 `send` 命令应返回原任务；相同键换正文应报 `IDEMPOTENCY_CONFLICT`。
5. `targets disable me` 后用新键提交应被拒绝；`targets enable me` 恢复。以上命令仍需带 `sender --env-file .envrc` 前缀。
6. Ctrl+C 停止，再 `make start`；原绑定、任务、相同幂等键结果应保留。已发送或 `unknown` 任务不应被自动再次投递。
7. 在测试群验证主动通知；若返回已有的 `40034105`，应查询到 `failed` / `permission`，保留该平台拒绝记录。完整服务的群主动发送仍不能记为验收通过。
8. 如需验证 Token 实际续期，先停止服务，再单独运行 README 的 `probe --watch-token`；核对两次签发时间和 `expires_in` 是否确实延长，然后退出探测再启动服务。

关系删除/恢复、主动消息拒收/恢复事件仍需在测试对象采样验证。详细消息格式、HTTP 状态、环境变量和迁移步骤见 [README](../README.md) 与[技术设计](design.md)。

## 已知边界与未通过的真号项目

- [M1](m1-status.md) 已验证真实单聊/群被动回复和单聊主动发送。测试群主动发送被 QQ 拒绝（HTTP 400 / `40034105`）；权限由平台决定，代码不改用历史 `msg_id` 绕过。
- Token 只读探测已于 18:09 停止，当时仅一次签发，实际续期待验收。八类关系/开关事件、真实频控与回复时限边界也未全部采样。
- 官方消息概述和两种发送接口已复核：它们未按日额度、Bot 级、单关系级细分 `40034100`。现有通用限流处理已实现，日额度和 Bot 级冷却为预留策略；不能把缺少上游区分信息说成等待用户确认身份或遗漏了已知错误码。真实返回包含 `Retry-After` 时仍遵守其等待时间。
- 单个任务的重试时刻持久化；全局/对象间隔和对象限流冷却是进程内状态，重启会重置。应正常运行服务等待平台恢复，不依赖反复重启控制频率。
- 当前支持 macOS/Linux 的单进程运行，单实例锁使用 `fcntl`。只支持 SQLite v1，不兼容版本会报错并保留原库；没有尚不存在的历史版本升级器。
- 服务退出、电脑休眠期间可能错过 QQ 事件；只保证恢复已经入库的任务。`unknown` 必须先核对 QQ 会话，再决定是否用新幂等键重发。

这份记录区分代码交付、离线验证和真实平台结果；完整服务的真号验收由维护者执行后补记。
