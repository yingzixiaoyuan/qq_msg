import asyncio
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from aiohttp import web

from sender.models import GatewayDiscoveryError, MessageMode, SendOutcome, TargetType
from sender.qq_api import QQApi, classify_send_response
from sender.qq_auth import QQAuth
from sender.qq_gateway import qq_client_session


@pytest.mark.parametrize(("status", "body", "outcome"), [
    (200, {"id": "platform-id", "err_code": "0"}, SendOutcome.SENT),
    (200, None, SendOutcome.UNKNOWN),
    (200, {"id": "  "}, SendOutcome.UNKNOWN),
    (200, {"id": "platform-id", "err_code": "bad"}, SendOutcome.UNKNOWN),
    (500, None, SendOutcome.UNKNOWN),
    (503, {"err_code": 50055002}, SendOutcome.UNKNOWN),
    (429, None, SendOutcome.FAILED_RATE_LIMIT),
    (400, {"err_code": 40034005}, SendOutcome.EXPIRED),
    (400, {"err_code": 40034128}, SendOutcome.FAILED_PERMANENT),
    (200, {"id": "platform-id", "err_code": 40034100}, SendOutcome.FAILED_RATE_LIMIT),
    (403, {"err_code": 40054004}, SendOutcome.FAILED_PERMANENT),
    (401, {"err_code": 40034005}, SendOutcome.FAILED_AUTH),
    (307, {"err_code": 40034100}, SendOutcome.UNKNOWN),
])
def test_send_decision_table(status, body, outcome):
    result = classify_send_response(status, body, {"X-Tps-trace-ID": "header-trace", "Retry-After": "90"})
    assert result.outcome == outcome
    assert result.trace_id == "header-trace"
    assert result.retry_after_sec == (90 if outcome is SendOutcome.FAILED_RATE_LIMIT else None)
    assert result.qq_msg_id == ("platform-id" if outcome is SendOutcome.SENT else None)


async def test_401_allows_one_resend_with_new_token(serve, qq_mock):
    calls = []
    exchanges = 0

    async def token(_):
        nonlocal exchanges
        exchanges += 1
        return web.json_response({"access_token": f"test-token-{exchanges}", "expires_in": 7200})

    async def send(request):
        calls.append((request.headers["Authorization"], request.match_info["collection"], await request.json()))
        return web.Response(status=401)

    settings = await serve(qq_mock(token=token, send=send))
    async with qq_client_session() as session:
        api = QQApi(session, settings, QQAuth(session, settings))
        result = await api.send_message(TargetType.GROUP, "g", "pong", mode=MessageMode.REPLY, source_msg_id="origin")
    assert result.outcome is SendOutcome.FAILED_AUTH
    assert exchanges == 2
    payload = {"msg_type": 0, "content": "pong", "msg_id": "origin", "msg_seq": 1}
    assert calls == [("QQBot test-token-1", "groups", payload), ("QQBot test-token-2", "groups", payload)]


@pytest.mark.parametrize("failure", ["redirect", "empty", "truncated", "timeout"])
async def test_ambiguous_responses_are_not_retried(serve, qq_mock, monkeypatch, failure):
    calls = []

    async def send(request):
        calls.append(await request.json())
        if failure == "redirect":
            return web.Response(status=307, headers={"Location": "/v2/users/wrong/messages"})
        if failure == "empty":
            return web.Response(status=500)
        if failure == "timeout":
            await asyncio.sleep(0.12)
            return web.json_response({"id": "too-late"})
        response = web.StreamResponse(status=200, headers={"Content-Length": "500", "X-Tps-trace-id": "truncated-trace"})
        await response.prepare(request)
        await response.write(b'{"id":"not-fully-confirmed"}')
        request.transport.close()
        return response

    if failure == "timeout":
        monkeypatch.setattr("sender.qq_api._SEND_TIMEOUT", aiohttp.ClientTimeout(total=0.04))
    settings = await serve(qq_mock(send=send))
    async with qq_client_session() as session:
        api = QQApi(session, settings, QQAuth(session, settings))
        result = await api.send_message(TargetType.C2C, "target", "notice", mode=MessageMode.PROACTIVE)
    assert calls == [{"msg_type": 0, "content": "notice"}]
    assert result.outcome is SendOutcome.UNKNOWN and result.qq_msg_id is None
    if failure == "truncated":
        assert result.trace_id == "truncated-trace"


async def test_expired_reply_does_not_contact_qq(serve):
    settings = await serve(web.Application())
    async with qq_client_session() as session:
        auth = QQAuth(session, settings)
        result = await QQApi(session, settings, auth).send_message(
            TargetType.C2C, "target", "pong", mode=MessageMode.REPLY, source_msg_id="expired",
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
        )
    assert result.outcome is SendOutcome.EXPIRED and auth.version == 0


async def test_mock_gateway_cannot_leave_loopback(serve, qq_mock):
    async def gateway(_):
        return web.json_response({"url": "wss://example.invalid/socket"})

    settings = await serve(qq_mock(gateway=gateway))
    async with qq_client_session() as session:
        with pytest.raises(GatewayDiscoveryError, match="allowed WebSocket"):
            await QQApi(session, settings, QQAuth(session, settings)).get_gateway_url()
