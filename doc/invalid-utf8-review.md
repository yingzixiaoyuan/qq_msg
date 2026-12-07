# 非法 UTF-8 请求体审查复核

结论：所报告的“非法 UTF-8 请求体穿透异常处理并返回 HTTP 500”在当前实现中不成立。

Python 异常继承关系为：

```text
UnicodeDecodeError → UnicodeError → ValueError → Exception
```

`json.loads(b'\xff')` 确实抛出 `UnicodeDecodeError`，但它已经被
`src/sender/http_api.py` 中的 `except (ValueError, RecursionError)` 捕获，
随后转换为 `OperationError(422, "INVALID_ARGUMENT", "请求体须为 JSON 对象")`，
由中间件返回 JSON。额外列出 `UnicodeError` 不会扩大该分支的捕获范围。

已增加 HTTP 回归用例，向本地模拟服务直接发送原始字节 `b'\xff'` 和
`b'{"text":"\xff"}'`，覆盖以下四个入口：

- `POST /v1/messages?target=user-a`
- `POST /v1/messages?openid=user-a`
- `POST /v1/targets/bind`
- `PATCH /v1/targets/user-a`

所有用例均验证 HTTP 422、JSON 响应类型、`INVALID_ARGUMENT`、固定错误说明及
`request_id`，并确认任务未入队、绑定状态未改变。测试文件：
[test_batch_messages.py](../tests/test_batch_messages.py)。

验证命令：

```sh
conda run --no-capture-output -n sender python -m pytest -q -W error tests/test_batch_messages.py -k invalid_utf8
git diff --check
```

结果：8 项通过，29 项未选中；差异检查通过。本次只补充测试和核对记录，
生产异常处理保持原样；没有访问真实 QQ 或运行中的通知服务。
