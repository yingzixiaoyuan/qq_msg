# 消息类型与按钮

所有类型都使用 `POST /v1/messages`，QQ Token 由后端自动获取和续期，调用方无需 Token，也不必提供 `Idempotency-Key`。URL 通过 `?target=别名` 指定一个已绑定的单聊或群聊，或通过 `?openid=A&openid=B` 指定一个或多个已绑定、启用的单聊 OpenID。body 仅放消息内容；`target` 与 `openid` 不能混用。

```sh
curl 'http://127.0.0.1:8765/v1/messages?openid=OPENID_A&openid=OPENID_B' \
  --json '{"type":"image","url":"https://example.com/photo.jpg"}'
```

将 `example.com` 换成 QQ 平台能直接下载的真实公网地址。媒体不接受本地文件路径、Base64 或需要额外认证头的下载源。请求体最多 64 KiB，超限返回 `413`；参数错误返回 `422`。

## 支持的正文

| 类型 | JSON 正文示例 |
| --- | --- |
| 纯文本 | `{"text":"任务完成"}`，也可显式写 `"type":"text"` |
| Markdown | `{"type":"markdown","text":"# 任务完成\n**成功** 128 个文件"}` |
| 图片 | `{"type":"image","url":"https://example.com/photo.jpg"}` |
| 语音 | `{"type":"voice","url":"https://example.com/audio.silk"}` |
| 视频 | `{"type":"video","url":"https://example.com/video.mp4"}` |
| 普通文件 | `{"type":"file","url":"https://example.com/report.pdf","filename":"报告.pdf"}` |
| 图文卡片 | `{"type":"card","title":"任务完成","description":"点击查看报告","url":"https://example.com/report","image_url":"https://example.com/cover.jpg"}` |

每次 POST 发送一种类型到指定收件人。媒体类型都可附加 `text` 说明和 `filename`；`filename` 映射到 QQ 的 `file_name`。文本最多 2000 字符，Markdown 在 Sender 中最多 16000 字符，仍受整体请求体大小约束。媒体 URL 最多 4096 字符，文件名最多 255 字符且不能含路径。

图文卡片使用现行接口的 `msg_type=8`、`card.type=tuwen`，标题 1–50 字符、描述 1–200 字符，两项 URL 必须为 HTTPS、各最多 1024 字符。不是旧版 Ark 模板卡片。

Markdown 可嵌入公网图片和链接，例如 `![图](https://example.com/photo.jpg)`；可设置 `"force_verify_image_resource":true`，要求 QQ 图片转存失败时不发送这条 Markdown。个人认证机器人也可使用自定义 Markdown，无需申请模板。

通过别名单发（含群聊）使用 URL 参数 `target`：

```sh
curl 'http://127.0.0.1:8765/v1/messages?target=ops_group' --json '{"type":"markdown","text":"# 发布完成\n版本 **1.2.3**"}'
```

QQ 对格式、大小、主动发送权限和频次作最终校验。官方富媒体说明给出的图片/语音软限是 20 MB，视频 30 MB，普通文件及所有类型硬限是 200 MB；超过软限可能降级成普通文件。各官方页面列出的图片和语音格式不完全一致，Sender 不按 URL 扩展名拒绝请求，也不自动转码；以平台实际回执为准。

## 按钮

给正文附加 `keyboard`，字段使用 QQ 原生结构。推荐随 Markdown 一起发送：

```json
{
  "type": "markdown",
  "text": "任务完成，请选择操作。",
  "keyboard": {
    "content": {
      "rows": [{
        "buttons": [{
          "id": "confirm",
          "render_data": {"label": "确认", "visited_label": "已确认", "style": 1},
          "action": {"type": 1, "permission": {"type": 2}, "data": "confirm:job-123"}
        }]
      }]
    }
  }
}
```

`keyboard` 也可用 `{"id":"已有键盘模板ID"}`，与 `content` 二选一。Sender 允许 1–5 行、每行 1–5 个按钮；同一键盘的按钮 `id` 唯一，按钮文字最多 10 字符。

| `action.type` | 动作 | `action.data` 示例 |
| --- | --- | --- |
| `0` | 跳转链接/小程序 | `https://example.com/report` |
| `1` | 向机器人产生回调事件 | `confirm:job-123` |
| `2` | 将指令插入聊天输入框 | `/ping` |

`permission.type` 为 `2` 表示所有人，`1` 表示管理员，`0` 表示指定用户，须再传 `specify_user_ids` 数组。指令按钮可设置 `reply`；单聊可设 `enter:true` 直接发送，或 `anchor:1` 唤起选图。支持 `unsupport_tips`、`modal` 二次确认，以及回调按钮的 `group_id`。客户端版本及场景限制沿用 QQ 规则。

## 获取按钮点击

服务订阅 `INTERACTION_CREATE`，对消息按钮和快捷菜单事件使用事件体 `d.id` 自动应答。应答成功表示已记录点击，业务动作由调用方读取后执行。

```sh
curl 'http://127.0.0.1:8765/v1/interactions?after=0&limit=100'
```

这是管理接口：未配置 `SENDER_API_TOKEN` 时可直接调用；已配置时附加 `Authorization: Bearer <管理密钥>`。发送消息、查询发送结果依旧无需此密钥。

```json
{
  "items": [{
    "seq": 1,
    "id": "互动事件ID",
    "interaction_type": 11,
    "target_type": "c2c",
    "target_openid": "接收会话OpenID",
    "user_openid": "点击者OpenID",
    "button_id": "confirm",
    "button_data": "confirm:job-123",
    "received_at": "2026-12-07T12:00:00.000000+00:00",
    "ack_status": "acknowledged"
  }],
  "next_after": 1
}
```

下一次用返回的 `next_after` 作为 `after`，`limit` 为 1–100。群事件中 `target_openid` 为群标识，`user_openid` 为点击者的群成员标识；这不是可直接用于单聊投递的标识。业务应按事件 `id` 去重，并核对 `button_data` 和点击者权限。Sender 不执行回调数据里的命令或外部 URL。

同一 AppID、同一互动事件仅记录一次，重连和重启仍去重。`ack_status` 可为 `acknowledged`（QQ 已确认）、`rejected`（超出服务目标范围，回应无权限）、`failed`（明确拒绝）、`unknown`（应答结果无法确认）。没有完成本次应答尝试的记录暂不分页返回；应答期间崩溃或无法保存结果时，重启/重放将其标记为 `unknown`。除明确 HTTP 401 刷新凭证重试一次外，不重复应答同一个事件。记录保存七天，长期业务状态应由调用方自己保存。

## 队列、幂等和升级

- 单发返回任务 `id`；OpenID 模式返回每人的 `items`。`202` 仅表示入队，使用 `GET /v1/messages/{id}` 查结果；新增 `message_type` 字段说明消息类型，正文不会由状态接口返回。
- 同一幂等键的比较涵盖类型、正文、媒体 URL、文件名、卡片和按钮等全部字段；显式 `type:text` 与省略类型等价，升级前的文本请求哈希不变。不传键时相同内容的两次 POST 仍是两个通知。
- 每个收件人独立调用 `/files`（固定 `srv_send_msg:false`），取得 `file_info` 后再调用 `/messages`。上传结果不跨接收人复用。上传超时、5xx 等可按发送前失败重试，最多三次队列尝试；媒体上传完成后再次检查任务有效期。
- 最终发送超时、连接中断或不完整响应仍为 `unknown`，不自动重投。上传阶段进程崩溃也保守沿用在途任务 `unknown` 规则。
- SQLite v3 新增消息类型、结构化正文和互动记录。首次启动自动备份 v1/v2 到同目录 `sender.db.v1-*.bak` 或 `sender.db.v2-*.bak`，然后事务升级；绑定、历史任务与待发文本保留。结构化正文按终态消息七天规则清空，任务元数据按三十天规则清理。迁移备份保留升级前快照，不随在线清理自动删除。
- CLI `sender send` 保留文本快捷入口，其他类型使用上述 HTTP 接口。未实现本地二进制/分片上传与素材管理接口；它们不是发送这些消息类型的必要条件。

## 官方来源与验证范围

2026-12-07 核对现行官方端点文档；本轮只做本地模拟验证，没有向真实 QQ 收件人发送。真实展示和权限仍需在实际机器人上验收。

- [单聊发送](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html)、[群聊发送](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html)
- [单聊上传](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_files.post.html)、[群聊上传](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_files.post.html)、[富媒体说明](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/rich-media.html)
- [自定义 Markdown](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/type/markdown.html)
- [互动事件](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/interaction_create.html)、[互动应答](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/interactions_interaction_id.put.html)
