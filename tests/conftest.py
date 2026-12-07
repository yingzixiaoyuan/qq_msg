import asyncio
from datetime import UTC, datetime

import pytest
from aiohttp import web

from sender.config import Settings
from sender.models import TargetType


@pytest.fixture
async def serve():
    runners = []

    async def start(app: web.Application) -> Settings:
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.2)
        await runner.setup()
        runners.append(runner)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        return Settings("mock-app", "mock-secret", f"http://127.0.0.1:{runner.addresses[0][1]}")

    yield start
    for runner in reversed(runners):
        await runner.cleanup()


@pytest.fixture
def qq_mock():
    def app(*, token=None, gateway=None, socket=None, send=None):
        async def default_token(request):
            assert await request.json() == {"appId": "mock-app", "clientSecret": "mock-secret"}
            return web.json_response({"access_token": "mock-access-token", "expires_in": "7200"})

        async def default_gateway(request):
            assert request.headers["Authorization"].startswith("QQBot ")
            return web.json_response({"url": f"ws://{request.host}/socket"})

        mock = web.Application()
        mock.router.add_post("/app/getAppAccessToken", token or default_token)
        mock.router.add_get("/gateway", gateway or default_gateway)
        if socket is not None:
            mock.router.add_get("/socket", socket)
        if send is not None:
            mock.router.add_post("/v2/{collection}/{openid}/messages", send)
        return mock

    return app


async def open_ws(request, *, interval=5000):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws.send_json({"op": 10, "d": {"heartbeat_interval": interval}})
    handshake = await ws.receive_json(timeout=1)
    return ws, handshake


async def online(ws, *, session="mock-session", seq=1):
    await ws.send_json({"op": 0, "t": "READY", "s": seq, "d": {"session_id": session, "user": {"username": "mock-bot"}}})


async def answer_heartbeats(ws):
    async for frame in ws:
        if frame.json()["op"] == 1:
            await ws.send_json({"op": 11, "d": None})


async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.001)


def message(scene, openid, content, *, seq, when=None, kind=0):
    when = datetime.now(UTC).isoformat() if when is None else when
    data = {
        "id": f"private-msg-{seq}", "content": content, "timestamp": when,
        "author": {"member_openid": "private-member"} if scene is TargetType.GROUP else {"user_openid": openid},
    }
    if kind is not None:
        data["message_type"] = kind
    if scene is TargetType.GROUP:
        data["group_openid"] = openid
    return {
        "op": 0, "s": seq, "t": "GROUP_AT_MESSAGE_CREATE" if scene is TargetType.GROUP else "C2C_MESSAGE_CREATE",
        "id": f"private-event-{seq}", "d": data,
    }
