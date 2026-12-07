import asyncio
import hmac
import json
import logging
import re
import sqlite3
import time
from datetime import UTC, datetime
from uuid import uuid4

from aiohttp import web

from .config import LocalSettings
from .qq_gateway import QQGateway
from .storage import OperationError, Repository, Storage
from .targets import ALIAS_HELP, valid_alias

log = logging.getLogger(__name__)
_REQUEST_LIMIT = 16 * 1024
_MAX_OPENIDS = 100


def invalid(message: str) -> OperationError:
    return OperationError(422, "INVALID_ARGUMENT", message)


def _alias(alias) -> str:
    if not valid_alias(alias):
        raise invalid(ALIAS_HELP)
    return alias


async def _body(request: web.Request, *fields: str) -> dict:
    if request.content_length is not None and request.content_length > _REQUEST_LIMIT:
        raise web.HTTPRequestEntityTooLarge(max_size=_REQUEST_LIMIT, actual_size=request.content_length)
    try:
        async with asyncio.timeout(5):
            raw = await request.read()
        if len(raw) > _REQUEST_LIMIT:
            raise web.HTTPRequestEntityTooLarge(max_size=_REQUEST_LIMIT, actual_size=len(raw))
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise invalid("请求体须为 JSON 对象") from None
    if not isinstance(body, dict) or set(body) != set(fields):
        raise invalid("请求字段无效")
    return body


def create_http(settings: LocalSettings, storage: Storage, gateway: QQGateway,
                stop: asyncio.Event, *, allows) -> web.Application:
    start = time.monotonic()
    expected = f"Bearer {settings.api_token}".encode()

    @web.middleware
    async def guard(request, handler):
        try:
            if settings.api_token and handler not in (live, ready, enqueue, message):
                headers = request.headers.getall("Authorization", [])
                if len(headers) != 1 or not hmac.compare_digest(headers[0].encode("utf-8", "surrogateescape"), expected):
                    raise OperationError(401, "UNAUTHORIZED", "本地 API 密钥无效")
            if request.method in {"POST", "PATCH"} and stop.is_set():
                raise OperationError(503, "SERVICE_UNAVAILABLE", "服务正在停止")
            return await handler(request)
        except TimeoutError:
            error = OperationError(408, "REQUEST_TIMEOUT", "读取请求超时")
        except web.HTTPRequestEntityTooLarge:
            error = OperationError(413, "PAYLOAD_TOO_LARGE", "请求体超过 16 KiB")
        except web.HTTPException as exc:
            code = "NOT_FOUND" if exc.status == 404 else "HTTP_ERROR"
            error = OperationError(exc.status, code, "请求路径或方法无效")
        except OperationError as exc:
            error = exc
        except sqlite3.Error as exc:
            log.error("Local API storage error: %s", type(exc).__name__)
            error = OperationError(503, "SERVICE_UNAVAILABLE", "SQLite 暂不可用")
        return web.json_response({"code": error.code, "message": str(error), "request_id": f"req_{uuid4().hex}"},
                                 status=error.status)

    async def live(_):
        return web.json_response({"alive": True})

    async def ready(_):
        healthy = False
        if not stop.is_set() and gateway.ready.is_set():
            try:
                await storage.call(Repository.ping)
                healthy = not stop.is_set() and gateway.ready.is_set()
            except sqlite3.Error:
                pass
        return web.json_response({"ready": healthy}, status=200 if healthy else 503)

    async def status(_):
        data = await storage.call(Repository.status)
        return web.json_response({"connection_state": "stopping" if stop.is_set() else gateway.state,
                                  "bot_name": gateway.bot_name, "uptime_seconds": int(time.monotonic() - start),
                                  "last_event_at": gateway.last_event_at, **data})

    async def targets(request):
        options = request.query.getall("pending", [])
        if not options:
            pending = None
        elif options in (["true"], ["false"]):
            pending = options == ["true"]
        else:
            raise invalid("pending 须为 true 或 false")
        return web.json_response({"items": await storage.call(Repository.targets, pending)})

    async def bind(request):
        body = await _body(request, "candidate_id", "alias")
        candidate = body["candidate_id"]
        if not isinstance(candidate, str) or not candidate or len(candidate) > 128 or not candidate.isprintable():
            raise invalid("candidate_id 无效")
        target = await storage.call(Repository.bind, candidate, _alias(body["alias"]), datetime.now(UTC))
        return web.json_response(target, status=201)

    async def enable(request):
        body = await _body(request, "local_enabled")
        enabled = body["local_enabled"]
        if type(enabled) is not bool:
            raise invalid("local_enabled 须为布尔值")
        target = await storage.call(Repository.enable, _alias(request.match_info["alias"]), enabled, datetime.now(UTC))
        return web.json_response(target)

    async def enqueue(request):
        keys = request.headers.getall("Idempotency-Key", [])
        if keys and (len(keys) != 1 or not re.fullmatch(r"[!-~]{1,128}", keys[0])):
            raise invalid("Idempotency-Key 须为 1–128 个可见 ASCII 字符")
        key = keys[0] if keys else f"auto_{uuid4().hex}"
        if set(request.query) - {"openid"}:
            raise invalid("发送接口仅支持 openid 查询参数")
        openids = None
        if "openid" in request.query:
            openids = [value for part in request.query.getall("openid") for value in part.split(",")]
            if not 1 <= len(openids) <= _MAX_OPENIDS or any(
                re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value) is None for value in openids
            ):
                raise invalid("openid 须为 1–100 个单聊标识，每个由 1–128 个字母、数字、下划线或连字符组成")
        fields = ("text",) if openids is not None else ("target", "text")
        body = await _body(request, *fields)
        text = body["text"]
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise invalid("text 须为 1–2000 个字符且包含非空白内容")
        try:
            text.encode("utf-8")
        except UnicodeError:
            raise invalid("text 含有无效 Unicode 字符") from None
        if openids is not None:
            code, result = await storage.call(Repository.enqueue_openids, openids, text, key, datetime.now(UTC), allows)
        else:
            code, result = await storage.call(Repository.enqueue, _alias(body["target"]), text, key,
                                              datetime.now(UTC), allows)
        if code == 429:
            raise OperationError(429, "QUEUE_FULL", "待发送队列已满")
        return web.json_response(result, status=code, headers={"Idempotency-Key": key})

    async def message(request):
        return web.json_response(await storage.call(Repository.message, request.match_info["id"]))

    app = web.Application(client_max_size=_REQUEST_LIMIT + 1, middlewares=[guard])
    app.add_routes([
        web.get("/health/live", live), web.get("/health/ready", ready), web.get("/v1/status", status),
        web.get("/v1/targets", targets), web.post("/v1/targets/bind", bind),
        web.patch("/v1/targets/{alias}", enable), web.post("/v1/messages", enqueue),
        web.get("/v1/messages/{id}", message),
    ])
    return app
