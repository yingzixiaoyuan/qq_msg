# 按 OpenID 批量发送通知

向同一条 URL 通过 query 指定一个或多个单聊 `user_openid`，POST 正文只传消息文本：

```sh
curl --request POST 'http://127.0.0.1:8765/v1/messages?openid=OPENID_A&openid=OPENID_B' \
  --header "Authorization: Bearer $SENDER_API_TOKEN" \
  --header 'Content-Type: application/json' \
  --header 'Idempotency-Key: job-20261207-001' \
  --data '{"text":"任务完成"}'
```

也可以写成 `?openid=OPENID_A,OPENID_B`，或仅写 `?openid=OPENID_A`。填实际 OpenID，不填 QQ 号、别名或群 OpenID；可以通过鉴权后的 `GET /v1/targets` 查询。先在单聊发送 `/bind <QQ号或别名>`，或在本机管理端绑定；此接口沿用绑定和启用规则。

首次接收返回 HTTP `202`：

```json
{
  "items": [
    {"openid":"OPENID_A","id":"msg_...","status":"queued"},
    {"openid":"OPENID_B","id":"msg_...","status":"queued"}
  ]
}
```

每个接收人拥有独立任务。用鉴权后的 `GET /v1/messages/{id}` 查询结果：`sent` 为 QQ 确认成功，`failed`、`expired`、`unknown` 按原任务规则处理。批量提交后仍由现有队列按平台频控逐条投递，不保证所有接收人同时收到或全部成功。

## 请求与重试规则

- 每次输入 1–100 个 OpenID，每个 1–128 位字母、数字、下划线或连字符。重复值去重，输出按 OpenID 排序。空值、未知 query、混用正文 `target` 返回 `422`。
- `text` 为非空字符串，最多 2000 字符，请求体最多 16 KiB。
- 目标限当前 AppID 下已发现、已绑定且启用的单聊。未知目标返回 `404`；未绑定、停用、删好友、拒收主动消息或超出服务 `--target` 范围返回 `403`。
- 所有目标通过校验且队列可容纳整批时，在同一事务中全部入队；容量不足返回 `429`，保留指令回复预留量，不会只接收前几个目标。
- 同一个 `Idempotency-Key`、相同 OpenID 集合及相同正文重试，返回 `200` 和每个原任务的最新状态，不重复发送。顺序变化或重复值不影响判断；改变集合或正文返回 `409`。
- 与别名单发共享当前 AppID 的幂等键空间，不能用同一个键在两种模式间切换。新通知使用新键。
- 重试查询在目标状态校验前执行，因此目标后来被停用，仍可用原键取回原批次。发送前会再次检查目标状态。

原有 `POST /v1/messages` + `{"target":"me","text":"任务完成"}` 和 CLI 单发继续使用原响应格式；群通知继续按别名单发。

## 持久化与升级

批次请求键及成员关联持久化，重启或迁移后重试仍不会重复入队。批次仅在超过 30 天且所有成员任务终态时一并清理；正文仍按原来的 7 天规则清空。

空库创建 SQLite v2；已有 v1 库首次启动时，通过 SQLite backup API 在原目录生成 `sender.db.v1-*.bak`，再事务升级并保留原绑定、队列和历史任务。备份失败或升级失败时停止启动；升级 SQL 失败会回滚。v2 数据库不可由旧程序直接打开，回退前须停止新实例并核对升级后新增任务。
