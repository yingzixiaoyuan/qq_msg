import asyncio
from contextlib import asynccontextmanager

import pytest
from aiohttp import web

from sender.models import ConnectionState
from sender.qq_api import QQApi
from sender.qq_auth import QQAuth
from sender.qq_gateway import QQGateway, qq_client_session

from conftest import answer_heartbeats, online, open_ws, until


async def ignore(_):
    pass


@pytest.fixture
def connect(monkeypatch):
    monkeypatch.setattr(QQGateway, "_backoff", lambda *_: 0.005)

    @asynccontextmanager
    async def start(settings, handler=ignore, **kwargs):
        async with qq_client_session() as session:
            auth = QQAuth(session, settings)
            gateway = QQGateway(session, auth, QQApi(session, settings, auth), handler, **kwargs)
            running = asyncio.create_task(gateway.run())
            try:
                yield gateway, running
            finally:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)

    return start


async def test_heartbeat_and_identify(serve, qq_mock, connect):
    received = []

    async def socket(request):
        ws, handshake = await open_ws(request, interval=25)
        received.append(handshake)
        await online(ws, seq=9)
        async for msg in ws:
            received.append(msg.json())
            await ws.send_json({"op": 11})
        return ws

    settings = await serve(qq_mock(socket=socket))
    async with connect(settings) as (gateway, _):
        await until(lambda: gateway.heartbeat_acks > 0 and {"op": 1, "d": 9} in received)
        assert gateway.state is ConnectionState.READY and gateway.bot_name == "mock-bot"
        assert received[0] == {"op": 2, "d": {"token": "QQBot mock-access-token", "intents": 1 << 25, "shard": [0, 1]}}
    assert gateway.state is ConnectionState.STOPPING


async def test_missing_heartbeat_ack_reconnects(serve, qq_mock, connect):
    handshakes = []

    async def socket(request):
        ws, handshake = await open_ws(request, interval=25)
        handshakes.append(handshake)
        if len(handshakes) == 1:
            await online(ws, seq=9)
            async for _ in ws:
                pass  # Do not ACK this connection.
        else:
            await ws.send_json({"op": 0, "t": "RESUMED", "s": 10, "d": {}})
            await answer_heartbeats(ws)
        return ws

    settings = await serve(qq_mock(socket=socket))
    async with connect(settings) as (gateway, _):
        await asyncio.wait_for(gateway.resumed.wait(), timeout=2)
        assert handshakes[1]["op"] == 6 and handshakes[1]["d"]["seq"] == 9


async def test_failed_callback_does_not_skip_replayed_event(serve, qq_mock, connect):
    handshakes = []
    handled = []

    def frame(seq, event_id, data):
        return {"op": 0, "t": "C2C_MESSAGE_CREATE", "s": seq, "id": event_id, "d": data}

    async def socket(request):
        ws, handshake = await open_ws(request)
        handshakes.append(handshake)
        data = {"id": "mock-message", "author": {"user_openid": "mock-user"}}
        if len(handshakes) == 1:
            await online(ws, seq=10)
            await ws.send_json(frame(11, "missing-key", {}))  # Deliberately ignored, safe to ACK.
            await ws.send_json(frame(12, "replay-me", data))
            await ws.send_json(frame(13, "after-replay", data))
        else:
            await ws.send_json(frame(12, "replay-me", data))
            await ws.send_json(frame(13, "after-replay", data))
            await ws.send_json({"op": 0, "t": "RESUMED", "s": 14, "d": {}})
        await answer_heartbeats(ws)
        return ws

    async def handle(event):
        handled.append(event.event_id)
        if len(handled) == 1:
            raise RuntimeError("synthetic persistence failure")

    settings = await serve(qq_mock(socket=socket))
    async with connect(settings, handle) as (gateway, _):
        await asyncio.wait_for(gateway.resumed.wait(), timeout=2)
        assert handshakes[1] == {"op": 6, "d": {"token": "QQBot mock-access-token", "session_id": "mock-session", "seq": 11}}
        assert handled == ["replay-me", "replay-me", "after-replay"]
        assert gateway.acked_seq == gateway.recv_seq == 14


@pytest.mark.parametrize("reset", [4006, 4007, 4903, "op9"])
async def test_invalid_session_identifies_again(serve, qq_mock, connect, reset):
    handshakes = []

    async def socket(request):
        ws, handshake = await open_ws(request)
        handshakes.append(handshake)
        if len(handshakes) == 1:
            await online(ws, session="old-session")
            if reset == "op9":
                await ws.send_json({"op": 9})
            else:
                await ws.close(code=reset)
                return ws
        else:
            await online(ws, session="new-session")
        await answer_heartbeats(ws)
        return ws

    settings = await serve(qq_mock(socket=socket))
    async with connect(settings) as (gateway, _):
        await until(lambda: gateway.session_id == "new-session")
        assert [frame["op"] for frame in handshakes] == [2, 2]
        assert not gateway.resumed.is_set()


@pytest.mark.parametrize("close_code", [4014, 4915])
async def test_permanent_gateway_error_stops(serve, qq_mock, connect, close_code):
    calls = 0

    async def socket(request):
        nonlocal calls
        calls += 1
        ws, _ = await open_ws(request)
        await ws.close(code=close_code)
        return ws

    settings = await serve(qq_mock(socket=socket))
    async with connect(settings) as (gateway, task):
        await asyncio.wait_for(task, timeout=2)
        assert calls == 1
        assert gateway.state is ConnectionState.FAILED and not gateway.ready.is_set()


@pytest.mark.parametrize("stall_at", ["Hello", "READY", "RESUMED"])
async def test_handshake_timeout_recovers(serve, qq_mock, connect, stall_at):
    connections = 0
    opcodes = []

    async def socket(request):
        nonlocal connections
        connections += 1
        if connections == 1 and stall_at == "Hello":
            ws = web.WebSocketResponse()
            await ws.prepare(request)
        else:
            ws, handshake = await open_ws(request)
            opcodes.append(handshake["op"])
            if connections == 1 and stall_at == "RESUMED":
                await online(ws, session="previous")
                await ws.send_json({"op": 7})
            elif connections >= (3 if stall_at == "RESUMED" else 2):
                await online(ws, session="recovered")
        await answer_heartbeats(ws)
        return ws

    settings = await serve(qq_mock(socket=socket))
    async with connect(settings, handshake_timeout=0.1) as (gateway, _):
        await until(lambda: gateway.session_id == "recovered")
        assert opcodes == {"Hello": [2], "READY": [2, 2], "RESUMED": [2, 6, 2]}[stall_at]


async def test_websocket_upgrade_redirect_is_not_followed(serve, qq_mock, connect):
    requested = []

    async def socket(_):
        requested.append("socket")
        return web.Response(status=302, headers={"Location": "/other"})

    async def other(_):
        requested.append("other")
        return web.Response()

    app = qq_mock(socket=socket)
    app.router.add_get("/other", other)
    settings = await serve(app)
    async with connect(settings) as (gateway, _):
        await until(lambda: gateway.state is ConnectionState.RECONNECTING)
        assert requested == ["socket"]
