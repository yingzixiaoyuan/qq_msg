# QQ 机器人接入调研与技术选型记录

核实日期：2026-12-07  
文档定位：记录 QQ 官方机器人接入约束与前期选型决策。功能需求与验收标准见 [需求方案](requirements.md)，模块架构、协议封装与数据表设计见 [详细技术设计](design.md)。

## 已确认结论

- **账号与主体**：已创建 QQ 官方机器人并完成**个人认证**（暂不支持公开上架，进群数量上限 2000，支持单聊与群聊）。
- **接入方式**：首版采用 **WebSocket 长连接**，无需公网域名或 HTTPS 回调，适合本机开发与后续迁移部署。
- **实现路线**：**不引入官方 `qq-botpy` SDK**，直接使用 **Python 3.11 + `aiohttp`** 基于 QQ 官方 OpenAPI v2 与 WebSocket 协议自行封装，运行于 Conda `sender` 环境。

## 为什么选择直连官方 API 自封装，而不是 `botpy`

1. **官方 SDK 已长期停更**：`tencent-connect/botpy` 最近一次代码推送停留在 2024-09-14（PyPI 最新版为 `1.2.1`），且官方启动接入文档明确说明“SDK 仅提供接入参考，详情能力以官方文档能力描述为准”。
2. **接口与域名已演进**：现行官方文档的统一接口域名已更新为 `https://api.bot.qq.com`（包括 Access Token 获取接口 `POST https://api.bot.qq.com/app/getAppAccessToken`），且新增或更新了被动回复时效、互动召回（`is_wakeup`）、Webhook 回调等能力。
3. **规避 SDK 历史包袱**：`botpy` 的 `client.run()` 会独占事件循环，`http.py` 存在超时返回空值、DEBUG 输出请求头及隐式重试等行为，发送接口通过 `locals()` 打包参数（默认带 `msg_seq=1` 及未过滤字段）。对要求严格区分 `sent` / `failed` / `unknown` 且与本地 HTTP 服务共用事件循环的 `sender` 而言，自己封装反而更可控。
4. **代码量小、依赖极简**：首版仅涉及 Access Token 刷新、单聊/群聊文本发送和 `GROUP_AND_C2C_EVENT (1 << 25)` 事件接收，一个 `aiohttp` 即可同时承担 QQ REST 客户端、WebSocket 客户端和本地 HTTP 服务，未来切 Webhook 或扩展富媒体也无第三方 SDK 掣肘。

`botpy` 仅作为协议细节和事件载荷的辅助参考，不作为运行依赖。

## 接入前提与后台配置

在开发与部署前，需确认 QQ 开放平台后台的基础设置：

1. **凭证**：获取已创建机器人的 `AppID` 与 `AppSecret`，使用 Access Token（`Authorization: QQBot {ACCESS_TOKEN}`）鉴权；旧版静态 Token 已废弃。
2. **事件回调方式**：在管理端「事件订阅与回调地址」中切换为 **WebSocket**（切换立即生效）。Webhook 需公网 HTTPS 服务，留作后续服务器部署可选方案。
3. **服务器 IP 白名单**：仅支持单个 IPv4（最多 50 个，不支持 CIDR）。未配置时允许任意来源 IP；若开启白名单，本机宽带动态 IP 变化或迁移服务器时需同步更新。
4. **内部体验号码**：最多可配置 20 个 QQ 号用于开发测试，不受服务范围限制，适合早期单聊联调。

## 消息能力与频控约束

### 主动消息（个人认证）

官方消息概述列出了单聊与群的主动发送能力。用户可在 QQ 客户端设置是否接收主动消息。QQ 的 [OpenClaw 群聊配置指南](https://bot.q.qq.com/wiki/agent-qqbot/#群聊配置-群全量消息模式-always-模式)列出了群内的「机器人主动在群聊内发言」开关。当前自建机器人在测试群的设置页未显示此项，适用范围待核实。实测权限见 [M1 实施记录](m1-status.md)。

| 场景 | Bot 维度频控 | 单关系维度频控 | 每日上限 |
| --- | --- | --- | --- |
| QQ 单聊 | 10 / 秒 | 20 / 分钟 | 1000 条 / 用户 |
| QQ 群聊 | 60 / 分钟 | 20 / 分钟 | 1000 条 / 群 |

2026-12-07 再次核对官方[消息概述](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/overview.html)、[单聊发送](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html)和[群聊发送](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html)，三页均明确列出个人认证的主动发送能力及上述限额。账号的个人认证身份已经由维护者确认，不是待确认事项。测试群的单次权限拒绝不表示个人认证机器人一律不能主动发送群消息。

两种发送接口的错误表都将 `40034100` 定义为「主动消息发送超过频控限制」，建议「降低发送频率或等待配额恢复」；这些页面没有为 Bot 级、单关系级或日额度分别列出专用错误码，也没有说明日额度重置时区。`40034105` 则定义为「主动消息发送失败，无权限」，建议检查机器人权限设置，不能凭该码进一步断言认证类型不足或某个具体开关未开启。

因此，当前代码按已公开的通用限流错误处理：遵守 `Retry-After`，无指示时等待至少 60 秒，最多三次业务尝试且受任务有效期限制。`FAILED_DAILY_QUOTA` 和 Bot 级冷却是预留策略，不能为了填满映射表虚构官方未细分的错误码。此处属于上游返回信息的边界，不应再报告为等待维护者确认身份或遗漏了已知错误码的功能。

另支持互动召回消息（`is_wakeup=true`，用户主动对话后 30 天内分 4 个周期各发 1 条），首版不依赖该能力。实际调用仍需按平台返回的 `err_code` 处理权限、拒收与限流错误，且官方接口使用 `openid` / `group_openid`，不能直接对任意普通 QQ 号或群号投递。

### 被动回复

| 场景 | 有效期 | 每条消息可回复次数 |
| --- | --- | --- |
| QQ 单聊 | 60 分钟 | 4 次 |
| QQ 群聊 | 60 分钟 | 5 次（机器人管理员为该群群主/管理员时为 50 次） |

群聊被动回复使用所回复消息的 `GROUP_AT_MESSAGE_CREATE.d.id` 作为 `msg_id`，同时携带回复序号 `msg_seq`。重复使用同一组 `msg_id` 和 `msg_seq` 会失败。见 [QQ 官方发送群聊消息接口](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html)。

## 非官方普通 QQ 账号路线（已排除）

控制普通 QQ 账号属于非官方协议路线，与本项目“长期稳定运行、合规可控”的目标不符。核查时，原 `NapNeko/NapCatQQ` 仓库已停止维护（仅剩结束说明且原文档首页返回 404），故不采用非官方协议方案。

## 一手参考来源

- [QQ Bot 介绍与接入指南](https://bot.q.qq.com/wiki/)（页面更新于 2026-11-13）
- [开发启动接入](https://bot.q.qq.com/wiki/develop/api-v2/)（页面更新于 2026-07-21）
- [接口调用与鉴权（获取 Access Token）](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/interface-framework/api-use.html)（页面更新于 2026-07-30）
- [API 调用指南与响应错误结构](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/api-call-guide.html)
- [事件订阅与通知（Payload / OpCode / Intents）](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/event-emit/payload.html)
- [WebSocket 接入方式](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/event-emit/websocket.html)
- [消息收发概述及频控](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/overview.html)（页面更新于 2026-11-17）
- [NapCatQQ 原仓库](https://github.com/NapNeko/NapCatQQ)
