import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event

import aiohttp
import pytest
from aiohttp import web

from sender.config import LocalSettings, Settings
from sender.models import TargetType
from sender.qq_api import QQApi
from sender.qq_auth import QQAuth
from sender.qq_events import parse_interaction
from sender.qq_gateway import qq_client_session
from sender.storage import Repository, Storage

from conftest import answer_heartbeats, message, online, open_ws
from test_notification_service import request, running, wait_for_request


def interaction(scene="c2c", *, interaction_id="click-123", kind=11, seq=2):
    return {"op": 0, "s": seq, "t": "INTERACTION_CREATE", "id": "INTERACTION_CREATE:wrong-outer-id", "d": {
        "id": interaction_id, "type": kind, "scene": scene,
        **({"user_openid": "user"} if scene == "c2c" else {"group_openid": "group", "group_member_openid": "member"}),
        "data": {"type": kind, "resolved": {"button_id": "confirm", "button_data": "confirm:123"}},
    }}


@pytest.mark.parametrize("scene", ["c2c", "group"])
@pytest.mark.parametrize("kind", [11, 12])
def test_interaction_identity_uses_inner_id(scene, kind):
    parsed = parse_interaction(interaction(scene, kind=kind))
    assert parsed.id == "click-123" and parsed.interaction_type == kind
    assert parsed.target_type == scene
    assert parsed.target_openid == ("user" if scene == "c2c" else "group")
    assert parsed.user_openid == ("user" if scene == "c2c" else "member")
    assert parsed.button_id == "confirm" and parsed.button_data == "confirm:123"


@pytest.mark.parametrize("changes", [
    {"id": None}, {"id": ".."}, {"type": 13}, {"type": True}, {"type": []}, {"scene": []},
    {"scene": "guild"}, {"user_openid": None}, {"user_openid": ".."},
])
def test_invalid_or_non_ack_events_ignored(changes):
    frame = interaction()
    frame["d"].update(changes)
    assert parse_interaction(frame) is None


@pytest.mark.parametrize("response_kind,expected", [
    ("empty", "acknowledged"), ("json", "acknowledged"), ("malformed", "unknown"),
    ("failure", "failed"), ("server", "unknown"), ("redirect", "unknown"), ("business", "failed"),
    ("refresh", "acknowledged"),
])
async def test_ack_empty_success_refresh_and_no_ambiguous_retry(serve, qq_mock, response_kind, expected):
    calls, tokens = [], []

    async def token(_):
        tokens.append(f"t{len(tokens)}")
        return web.json_response({"access_token": tokens[-1], "expires_in": 7200})

    async def ack(request):
        calls.append((request.path, await request.json(), request.headers["Authorization"]))
        if response_kind == "refresh" and len(calls) == 1:
            return web.Response(status=401)
        if response_kind in {"empty", "refresh"}:
            return web.Response(status=204)
        if response_kind == "json":
            return web.json_response({})
        if response_kind == "malformed":
            return web.Response(text="this is not json")
        if response_kind == "failure":
            return web.Response(status=403)
        if response_kind == "business":
            return web.json_response({"code": 999})
        if response_kind == "redirect":
            return web.Response(status=307, headers={"Location": "/wrong"})
        return web.Response(status=500)

    mock = qq_mock(token=token)
    mock.router.add_put("/interactions/{id}", ack)
    settings = await serve(mock)
    async with qq_client_session() as session:
        api = QQApi(session, settings, QQAuth(session, settings))
        assert await api.acknowledge_interaction("click-123") == expected
    assert len(calls) == (2 if response_kind == "refresh" else 1)
    assert all(c[:2] == ("/interactions/click-123", {"code": 0}) for c in calls)
    assert calls[-1][2] == ("QQBot t1" if response_kind == "refresh" else "QQBot t0")


async def test_button_event_service_ack_query_dedup_and_restart(serve, qq_mock, tmp_path, unused_tcp_port):
    acknowledgements, sent = [], []
    finish_ack = asyncio.Event()
    started_ack = asyncio.Event()

    async def socket(request):
        ws, handshake = await open_ws(request)
        assert handshake["d"]["intents"] == (1 << 25) | (1 << 26)
        await online(ws)
        await ws.send_json(interaction())
        await ws.send_json(interaction(seq=3))
        await ws.send_json(interaction("group", interaction_id="group-click", seq=4))
        await ws.send_json(interaction(kind=13, interaction_id="feedback", seq=5))
        # Ordinary command handling still works after interaction dispatches.
        await ws.send_json(message(TargetType.C2C, "user", "/ping", seq=6))
        await answer_heartbeats(ws)
        return ws

    async def ack(request):
        acknowledgements.append((request.path, await request.json()))
        started_ack.set()
        await finish_ack.wait()
        return web.Response(status=204)

    async def send(request):
        sent.append(await request.json())
        return web.json_response({"id": "pong-id"})

    mock = qq_mock(socket=socket, send=send)
    mock.router.add_put("/interactions/{id}", ack)
    settings = replace(await serve(mock), data_dir=tmp_path, local=LocalSettings("admin", unused_tcp_port))
    async with aiohttp.ClientSession(settings.local.base_url, headers={"Authorization": "Bearer admin"}) as client:
        async with running(settings):
            await wait_for_request(client, "/health/ready", lambda code, _: code == 200)
            await asyncio.wait_for(started_ack.wait(), timeout=2)
            # Cursor must not skip an event whose ACK is still in progress.
            assert await request(client, "GET", "/v1/interactions") == {"items": [], "next_after": 0}
            await request(client, "GET", "/v1/interactions", expected=401, headers={"Authorization": "wrong"})
            finish_ack.set()
            data = await wait_for_request(client, "/v1/interactions", lambda code, body: code == 200 and len(body["items"]) == 2)
            assert [r["id"] for r in data["items"]] == ["click-123", "group-click"]
            assert all(r["ack_status"] == "acknowledged" and r["button_data"] == "confirm:123" for r in data["items"])
            page = await request(client, "GET", "/v1/interactions?limit=1")
            second = await request(client, "GET", f"/v1/interactions?after={page['next_after']}&limit=1")
            assert second["items"][0]["id"] == "group-click"
            assert (await request(client, "GET", f"/v1/interactions?after={second['next_after']}"))["items"] == []
            for query in ("?after=-1", "?limit=0", "?limit=101", "?limit=1&limit=2", "?unknown=1"):
                await request(client, "GET", "/v1/interactions" + query, expected=422)
            async with asyncio.timeout(2):
                while not sent:
                    await asyncio.sleep(0.01)
        async with running(settings):
            await wait_for_request(client, "/health/ready", lambda code, _: code == 200)
            assert len((await request(client, "GET", "/v1/interactions"))["items"]) == 2
            await asyncio.sleep(0.05)
    assert acknowledgements == [("/interactions/click-123", {"code": 0}), ("/interactions/group-click", {"code": 0})]
    assert sent == [{"msg_type": 0, "content": "pong", "msg_id": "private-msg-6", "msg_seq": 1}]


async def test_interaction_crash_recovery_app_isolation_and_retention(tmp_path):
    settings = Settings("app-a", "secret", data_dir=tmp_path)
    now = datetime.now(UTC)
    event = parse_interaction(interaction())
    async with Storage(settings, Event()) as storage:
        assert await storage.call(Repository.receive_interaction, event, now)
        assert await storage.call(Repository.interactions, 0, 100) == []
    async with Storage(replace(settings, qq_app_id="app-b"), Event()) as storage:
        assert await storage.call(Repository.interactions, 0, 100) == []
        assert await storage.call(Repository.receive_interaction, event, now)
        await storage.call(Repository.finish_interaction, event.id, "acknowledged")
    async with Storage(settings, Event()) as storage:
        records = await storage.call(Repository.interactions, 0, 100)
        assert len(records) == 1 and records[0]["ack_status"] == "unknown"
        assert not await storage.call(Repository.receive_interaction, event, now)
        await storage.call(Repository.cleanup, now + timedelta(days=8))
        assert await storage.call(Repository.interactions, 0, 100) == []
    async with Storage(replace(settings, qq_app_id="app-b"), Event()) as storage:
        assert len(await storage.call(Repository.interactions, 0, 100)) == 1


async def test_replayed_unfinished_ack_does_not_block_cursor(tmp_path):
    now = datetime.now(UTC)
    async with Storage(Settings("app", "secret", data_dir=tmp_path), Event()) as storage:
        first = parse_interaction(interaction())
        second = parse_interaction(interaction(interaction_id="second"))
        assert await storage.call(Repository.receive_interaction, first, now)
        assert await storage.call(Repository.receive_interaction, second, now)
        await storage.call(Repository.finish_interaction, second.id, "acknowledged")
        assert await storage.call(Repository.interactions, 0, 100) == []
        assert not await storage.call(Repository.receive_interaction, first, now)
        records = await storage.call(Repository.interactions, 0, 100)
        assert [r["ack_status"] for r in records] == ["unknown", "acknowledged"]
