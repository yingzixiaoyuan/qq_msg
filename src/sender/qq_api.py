import math
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import aiohttp

from .config import Settings, parse_endpoint
from .message_content import MEDIA_TYPES, message_body, qq_payload
from .models import (
    GatewayDiscoveryError,
    MessageMode,
    QQAuthPermanentError,
    QQAuthTransientError,
    QQEvent,
    SendOutcome,
    SendResult,
    TargetType,
)
from .qq_auth import QQAuth, read_json_object

_SEND_TIMEOUT = aiohttp.ClientTimeout(connect=5, sock_connect=5, sock_read=15, total=20)
_UPLOAD_TIMEOUT = aiohttp.ClientTimeout(connect=5, sock_connect=5, sock_read=55, total=60)
_ACK_TIMEOUT = aiohttp.ClientTimeout(total=5)
_DISCOVERY_TIMEOUT = aiohttp.ClientTimeout(total=10)
_EXPIRED_CODES = {304103, 40034005, 40034026}
_UNKNOWN_CODES = {50055001, 50055002, 50055006}
_REJECTION_CODES = {
    40034105, 40054004, 40054013, 40034101, 40054003, 40054002, 40054016, 40034128,
    22006, 304061, 40034006, 40034024, 40054005, 40054007, 40054010, 40054018,
}


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"QQBot {token}", "Content-Type": "application/json; charset=utf-8"}


def _retry_after(headers: Mapping[str, str]) -> int | None:
    value = headers.get("Retry-After", "").strip()
    if re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    try:
        timestamp = parsedate_to_datetime(value)
        if timestamp.tzinfo is None:
            return None
        return max(0, math.ceil((timestamp - datetime.now(UTC)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() and value.isprintable() else None


def classify_send_response(
    status: int, body: dict[str, Any] | None, headers: Mapping[str, str]
) -> SendResult:
    source = body if body is not None else {}
    trace = _safe_identifier(source.get("trace_id")) or _safe_identifier(headers.get("X-Tps-trace-ID"))
    raw_code = source.get("err_code", source.get("code"))
    if isinstance(raw_code, str) and re.fullmatch(r"-?[0-9]{1,10}", raw_code):
        raw_code = int(raw_code)
    code = raw_code if type(raw_code) is int else None
    metadata = {"http_status": status, "err_code": code, "trace_id": trace}

    if 300 <= status < 400:
        return SendResult(SendOutcome.UNKNOWN, **metadata)
    if status == 401:
        return SendResult(SendOutcome.FAILED_AUTH, **metadata)
    if 200 <= status < 300 and (raw_code is None or code == 0):
        if msg_id := _safe_identifier(source.get("id")):
            return SendResult(SendOutcome.SENT, qq_msg_id=msg_id, **metadata)
        return SendResult(SendOutcome.UNKNOWN, **metadata)
    if code in _EXPIRED_CODES:
        return SendResult(SendOutcome.EXPIRED, **metadata)
    if code in _UNKNOWN_CODES:
        return SendResult(SendOutcome.UNKNOWN, **metadata)
    # No validated QQ business code uniquely identifies a daily reset at this stage.
    if code == 40034100 or status == 429:
        return SendResult(SendOutcome.FAILED_RATE_LIMIT, retry_after_sec=_retry_after(headers), rate_limit_scope="unknown", **metadata)
    if code in _REJECTION_CODES or 400 <= status < 500:
        return SendResult(SendOutcome.FAILED_PERMANENT, **metadata)
    return SendResult(SendOutcome.UNKNOWN, **metadata)


class QQApi:
    def __init__(self, session: aiohttp.ClientSession, settings: Settings, auth: QQAuth) -> None:
        self._session = session
        self._settings = settings
        self._auth = auth

    async def get_gateway_url(self) -> str:
        token = await self._auth.get_token()
        for attempt in range(2):
            async with self._session.get(
                f"{self._settings.qq_api_base_url}/gateway",
                headers=_headers(token),
                timeout=_DISCOVERY_TIMEOUT,
                allow_redirects=False,
            ) as response:
                status = response.status
                body = await read_json_object(response) if status == 200 else None
            if status != 401:
                break
            if attempt == 1:
                raise QQAuthPermanentError("GET /gateway rejected after token refresh (HTTP 401)")
            token = await self._auth.get_token(failed_token=token)
        if status != 200:
            raise GatewayDiscoveryError(f"GET /gateway returned HTTP {status}")
        value = body.get("url") if body else None
        url = parse_endpoint(value) if isinstance(value, str) else None
        if url and (
            (self._settings.mock and url.scheme == "ws" and url.hostname == "127.0.0.1")
            or (not self._settings.mock and url.scheme == "wss")
        ):
            return value
        raise GatewayDiscoveryError("GET /gateway did not return an allowed WebSocket URL")

    async def reply_to(self, event: QQEvent, content: str, *, expires_at: datetime) -> SendResult:
        return await self.send_message(
            event.target_type, event.openid, content,
            mode=MessageMode.REPLY, source_msg_id=event.msg_id, expires_at=expires_at,
        )

    async def send_message(
        self,
        target_type: TargetType,
        openid: str,
        content: str | dict,
        *,
        mode: MessageMode,
        source_msg_id: str | None = None,
        expires_at: datetime | None = None,
    ) -> SendResult:
        collection = {TargetType.C2C: "users", TargetType.GROUP: "groups"}[target_type]
        if not _safe_identifier(openid) or openid in {".", ".."}:
            raise ValueError("invalid target OpenID")
        url = f"{self._settings.qq_api_base_url}/v2/{collection}/{quote(openid, safe='')}/messages"
        body = message_body(content)
        reply_fields = {}
        if mode == MessageMode.REPLY and _safe_identifier(source_msg_id):
            reply_fields.update(msg_id=source_msg_id, msg_seq=1)
        elif mode != MessageMode.PROACTIVE or source_msg_id is not None:
            raise ValueError("only reply mode accepts and requires a source msg_id")

        if expires_at is not None and datetime.now(UTC) >= expires_at:
            return SendResult(SendOutcome.EXPIRED)
        file_info = None
        if body.get("type") in MEDIA_TYPES:
            uploaded = await self._upload(url.removesuffix("messages") + "files", body)
            if isinstance(uploaded, SendResult):
                return uploaded
            file_info = uploaded
        payload = {**qq_payload(body, file_info=file_info), **reply_fields}
        failed_token = None
        for attempt in range(2):
            try:
                if expires_at is not None and datetime.now(UTC) >= expires_at:
                    return SendResult(SendOutcome.EXPIRED)
                token = await self._auth.get_token(failed_token=failed_token)
                if expires_at is not None and datetime.now(UTC) >= expires_at:
                    return SendResult(SendOutcome.EXPIRED)
                result = await self._send_once(url, token, payload)
            except QQAuthPermanentError:
                return SendResult(SendOutcome.FAILED_AUTH)
            except (QQAuthTransientError, aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError):
                return SendResult(SendOutcome.FAILED_RETRYABLE_PRE_SEND)
            except (aiohttp.ClientError, TimeoutError):
                return SendResult(SendOutcome.UNKNOWN)
            if result.http_status != 401 or attempt == 1:
                return result
            # The HTTP 401 was a definite rejection. This is the only allowed resend.
            failed_token = token
        raise AssertionError("unreachable send attempt")

    async def _send_once(self, url: str, token: str, payload: dict[str, Any]) -> SendResult:
        async with self._session.post(
            url,
            json=payload,
            headers=_headers(token),
            timeout=_SEND_TIMEOUT,
            allow_redirects=False,
        ) as response:
            if response.status == 401 or 300 <= response.status < 400:
                body = None
            else:
                try:
                    body = await read_json_object(response)
                except (aiohttp.ClientError, TimeoutError):
                    return SendResult(
                        SendOutcome.UNKNOWN, http_status=response.status,
                        trace_id=_safe_identifier(response.headers.get("X-Tps-trace-ID")),
                    )
            return classify_send_response(response.status, body, response.headers)

    async def _upload(self, url: str, body: dict) -> str | SendResult:
        payload = {"file_type": MEDIA_TYPES[body["type"]], "url": body["url"], "srv_send_msg": False}
        if "filename" in body:
            payload["file_name"] = body["filename"]
        failed_token = None
        for attempt in range(2):
            try:
                token = await self._auth.get_token(failed_token=failed_token)
                async with self._session.post(url, json=payload, headers=_headers(token),
                                              timeout=_UPLOAD_TIMEOUT, allow_redirects=False) as response:
                    status, headers = response.status, response.headers
                    data = await read_json_object(response) if status != 401 else None
                # Uploading never sends a chat message (srv_send_msg=false).
                result = classify_send_response(status, data, headers)
                if status == 401 and attempt == 0:
                    failed_token = token
                    continue
                if status == 401:
                    return result
                code = data.get("err_code", data.get("code")) if data else None
                if 200 <= status < 300 and code in (None, 0, "0"):
                    info = data.get("file_info") if data else None
                    if isinstance(info, str) and info.strip():
                        return info
                    return replace(result, outcome=SendOutcome.FAILED_RETRYABLE_PRE_SEND, qq_msg_id=None)
                if status >= 500 or result.err_code in {850026, 850027, 40093001}:
                    return replace(result, outcome=SendOutcome.FAILED_RETRYABLE_PRE_SEND, qq_msg_id=None)
                if result.outcome in {SendOutcome.UNKNOWN, SendOutcome.SENT}:
                    return replace(result, outcome=SendOutcome.FAILED_PERMANENT, qq_msg_id=None)
                return result
            except QQAuthPermanentError:
                return SendResult(SendOutcome.FAILED_AUTH)
            except (QQAuthTransientError, aiohttp.ClientError, TimeoutError):
                return SendResult(SendOutcome.FAILED_RETRYABLE_PRE_SEND)
        raise AssertionError("unreachable upload attempt")

    async def acknowledge_interaction(self, interaction_id: str, *, code: int = 0) -> str:
        if not _safe_identifier(interaction_id) or interaction_id in {".", ".."}:
            raise ValueError("invalid interaction id")
        url = f"{self._settings.qq_api_base_url}/interactions/{quote(interaction_id, safe='')}"
        failed_token = None
        for attempt in range(2):
            try:
                token = await self._auth.get_token(failed_token=failed_token)
                async with self._session.put(url, json={"code": code}, headers=_headers(token),
                                             timeout=_ACK_TIMEOUT, allow_redirects=False) as response:
                    status = response.status
                    body = await read_json_object(response, allow_empty=True) if status != 401 else None
                if status == 401 and attempt == 0:
                    failed_token = token
                    continue
                if 200 <= status < 300 and body is not None and body.get("err_code", body.get("code")) in (None, 0, "0"):
                    return "acknowledged" if code == 0 else "rejected"
                return "failed" if 400 <= status < 500 or (body and status < 300) else "unknown"
            except QQAuthPermanentError:
                return "failed"
            except (QQAuthTransientError, aiohttp.ClientError, TimeoutError):
                return "unknown"
        raise AssertionError("unreachable acknowledgement attempt")
