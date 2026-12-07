import asyncio
import json
import os
import shutil
import socket as sockets
import sqlite3
import sys
from contextlib import asynccontextmanager
from dataclasses import replace

import aiohttp
import pytest
from aiohttp import web

from sender.app import ServiceOptions, run_service
from sender.config import LocalSettings
from sender.models import ConfigError, TargetType

from conftest import answer_heartbeats, message, online, open_ws


@asynccontextmanager
async def running(settings):
    stop = asyncio.Event()
    service = asyncio.create_task(run_service(settings, ServiceOptions(), stop=stop))
    try:
        yield stop
    finally:
        stop.set()
        assert await asyncio.wait_for(service, timeout=20)


async def request(client, method, path, *, expected=200, **kwargs):
    async with client.request(method, path, **kwargs) as response:
        data = await response.json()
        assert response.status == expected, data
        if expected >= 400 and path.startswith("/v1/"):
            assert data.get("request_id", "").startswith("req_")
        return data


async def wait_for_request(client, path, predicate):
    async with asyncio.timeout(5):
        while True:
            try:
                async with client.get(path) as response:
                    data = await response.json()
                if predicate(response.status, data):
                    return data
            except aiohttp.ClientConnectorError:
                pass
            await asyncio.sleep(0.02)


async def cli(env_file, *args, expect=0):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "sender", "--env-file", str(env_file), *args,
        env={}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5)
    assert proc.returncode == expect, (stdout, stderr)
    return json.loads(stdout if expect == 0 else stderr)


async def test_notification_http_cli_and_restart(serve, qq_mock, tmp_path, unused_tcp_port):
    handshake = asyncio.Event()
    posts = []
    connections = 0

    async def socket(request):
        nonlocal connections
        connections += 1
        ws, _ = await open_ws(request)
        await handshake.wait()
        await online(ws)
        await ws.send_json(message(TargetType.C2C, "user", "ordinary text", seq=2))
        await ws.send_json(message(TargetType.GROUP, "group", "ordinary text", seq=3))
        await answer_heartbeats(ws)
        return ws

    async def send(request):
        data = await request.json()
        posts.append((request.path, data))
        if data["content"] == "ambiguous":
            return web.Response(status=500)
        if request.path.startswith("/v2/groups/"):
            return web.json_response({"code": 40034105}, status=400)
        return web.json_response({"id": "qq-notification-id"})

    settings = await serve(qq_mock(socket=socket, send=send))
    local = LocalSettings("mock-local-token", unused_tcp_port)
    settings = replace(settings, local=local, data_dir=tmp_path, global_send_interval_sec=0.1,
                       target_send_interval_sec=0.1)
    # The CLI's own config needs only the local token and port.
    client_env = tmp_path / "client.env"
    client_env.write_text(f"SENDER_API_TOKEN={local.api_token}\nSENDER_PORT={local.port}\n")
    auth = {"Authorization": f"Bearer {local.api_token}"}
    async with aiohttp.ClientSession(local.base_url, headers=auth) as client:
        async with running(settings):
            assert await wait_for_request(client, "/health/live", lambda code, _: code == 200) == {"alive": True}
            assert await request(client, "GET", "/health/ready", expected=503) == {"ready": False}
            assert (await request(client, "GET", "/v1/status", headers={"Authorization": "Bearer wrong"},
                                  expected=401))["code"] == "UNAUTHORIZED"
            handshake.set()
            await wait_for_request(client, "/health/ready", lambda code, _: code == 200)
            status = await cli(client_env, "status")
            assert status["connection_state"] == "ready" and status["bot_name"] == "mock-bot"
            items = (await cli(client_env, "targets", "list", "--pending"))["items"]
            for row in items:
                alias = "me" if row["target_type"] == "c2c" else "ops_group"
                result = await cli(client_env, "targets", "bind", row["id"], "--alias", alias)
                assert result["alias"] == alias and result["local_enabled"] and result["proactive_state"] == "unknown"
            assert len(items) == 2
            bodies = [
                (await response.json(), response.status)
                for response in await asyncio.gather(*(client.post(
                    "/v1/messages", json={"target": "me", "text": "notice"}, headers={"Idempotency-Key": "same"}
                ) for _ in range(12)))
            ]
            assert sorted(code for _, code in bodies) == [200] * 11 + [202]
            task_id = bodies[0][0]["id"]
            assert {body["id"] for body, _ in bodies} == {task_id}
            sent = await wait_for_request(client, f"/v1/messages/{task_id}", lambda _, body: body["status"] == "sent")
            assert sent["qq_msg_id"] == "qq-notification-id"
            assert await cli(client_env, "message", "get", task_id) == sent
            await cli(client_env, "targets", "disable", "me")
            retry = await cli(client_env, "send", "--target", "me", "--text", "notice", "--key", "same")
            assert retry == sent
            conflict = await request(client, "POST", "/v1/messages", expected=409,
                                     headers={"Idempotency-Key": "same"}, json={"target": "me", "text": "different"})
            assert conflict["code"] == "IDEMPOTENCY_CONFLICT"
            blocked = await cli(client_env, "send", "--target", "me", "--text", "notice", "--key", "another", expect=1)
            assert blocked["code"] == "TARGET_UNAVAILABLE"
            await cli(client_env, "targets", "enable", "me")
            for key, alias, text, final in (("unknown", "me", "ambiguous", "unknown"),
                                            ("group", "ops_group", "group notice", "failed")):
                queued = await cli(client_env, "send", "--target", alias, "--text", text, "--key", key)
                assert queued["status"] == "queued"
                state = await wait_for_request(client, f"/v1/messages/{queued['id']}", lambda _, r: r["status"] == final)
                assert state["attempts"] == 1
                if final == "failed":
                    assert state["error_category"] == "permission" and state["qq_err_code"] == 40034105
            for data, code in (({"target": "me", "text": "x" * 70_000}, 413),
                               ({"target": "me", "text": "x" * 2001}, 422),
                               ({"target": "me", "text": " \n "}, 422)):
                await request(client, "POST", "/v1/messages", json=data, expected=code,
                              headers={"Idempotency-Key": "too-long"})
            assert connections == 1
        # With the old service fully stopped, move just the durable data to a new directory.
        migrated = tmp_path / "migrated"
        migrated.mkdir()
        shutil.copy2(tmp_path / "sender.db", migrated / "sender.db")
        async with running(replace(settings, data_dir=migrated)):
            await wait_for_request(client, "/health/ready", lambda code, _: code == 200)
            assert sorted(row["alias"] for row in (await cli(client_env, "targets", "list"))["items"]) == ["me", "ops_group"]
            assert await cli(client_env, "message", "get", task_id) == sent
            assert await cli(client_env, "send", "--target", "me", "--text", "notice", "--key", "same") == sent
    assert posts == [
        ("/v2/users/user/messages", {"msg_type": 0, "content": "notice"}),
        ("/v2/users/user/messages", {"msg_type": 0, "content": "ambiguous"}),
        ("/v2/groups/group/messages", {"msg_type": 0, "content": "group notice"}),
    ]


async def test_chat_bind_then_http_send_survives_migration(serve, qq_mock, tmp_path, unused_tcp_port):
    posts = []
    bind_event = message(TargetType.C2C, "user", "/bind 123456789", seq=2)

    async def socket(request):
        ws, _ = await open_ws(request)
        await online(ws)
        # Also replay on restart: binding and its confirmation must not repeat.
        await ws.send_json(bind_event)
        await ws.send_json(bind_event)
        await answer_heartbeats(ws)
        return ws

    async def send(request):
        assert request.headers["Authorization"] == "QQBot mock-access-token"
        posts.append((request.path, await request.json()))
        return web.json_response({"id": "qq-result"})

    settings = await serve(qq_mock(socket=socket, send=send))
    local = LocalSettings(port=unused_tcp_port)
    settings = replace(settings, local=local, data_dir=tmp_path, global_send_interval_sec=0.1,
                       target_send_interval_sec=0.1)
    client_env = tmp_path / "client.env"
    client_env.write_text(f"SENDER_PORT={local.port}\n")
    async with aiohttp.ClientSession(local.base_url) as client:
        async with running(settings):
            rows = await wait_for_request(client, "/v1/targets?pending=false",
                                          lambda code, data: code == 200 and len(data["items"]) == 1)
            assert rows["items"][0]["alias"] == "123456789"
            assert rows["items"][0]["openid"] == "user"
            sent = await request(client, "POST", "/v1/messages?target=123456789", expected=202,
                                 json={"text": "first notice"})
            await wait_for_request(client, f"/v1/messages/{sent['id']}", lambda _, data: data["status"] == "sent")
            cli_sent = await cli(client_env, "send", "--target", "123456789", "--text", "CLI notice")
            delivered = await wait_for_request(client, f"/v1/messages/{cli_sent['id']}", lambda _, data: data["status"] == "sent")
            assert await cli(client_env, "message", "get", cli_sent["id"]) == delivered
        migrated = tmp_path / "migrated"
        migrated.mkdir()
        shutil.copy2(tmp_path / "sender.db", migrated / "sender.db")
        async with running(replace(settings, data_dir=migrated)):
            await wait_for_request(client, "/health/ready", lambda code, _: code == 200)
            sent = await request(client, "POST", "/v1/messages?target=123456789", expected=202,
                                 json={"text": "second notice"})
            await wait_for_request(client, f"/v1/messages/{sent['id']}", lambda _, data: data["status"] == "sent")
    assert posts == [
        ("/v2/users/user/messages", {"msg_type": 0, "msg_id": "private-msg-2", "msg_seq": 1,
                                     "content": "绑定成功：123456789\n发送通知时使用 /v1/messages?target=123456789。"}),
        ("/v2/users/user/messages", {"msg_type": 0, "content": "first notice"}),
        ("/v2/users/user/messages", {"msg_type": 0, "content": "CLI notice"}),
        ("/v2/users/user/messages", {"msg_type": 0, "content": "second notice"}),
    ]


async def test_batch_openids_send_to_each_user_once_after_restart(serve, qq_mock, tmp_path, unused_tcp_port):
    posts = []
    events = [message(TargetType.C2C, openid, f"/bind {alias}", seq=seq)
              for seq, openid, alias in ((2, "user-a", "111111"), (3, "user-b", "222222"))]

    async def socket(request):
        ws, _ = await open_ws(request)
        await online(ws)
        for event in events:
            await ws.send_json(event)
        await answer_heartbeats(ws)
        return ws

    async def send(request):
        body = await request.json()
        posts.append((request.path, body))
        if body["content"] == "batch notice" and request.match_info["openid"] == "user-b":
            return web.json_response({"code": 40054013}, status=403)
        return web.json_response({"id": "qq-result"})

    settings = await serve(qq_mock(socket=socket, send=send))
    local = LocalSettings("mock-local-token", unused_tcp_port)
    settings = replace(settings, local=local, data_dir=tmp_path, global_send_interval_sec=0.1,
                       target_send_interval_sec=0.1)
    async with aiohttp.ClientSession(local.base_url, headers={"Authorization": f"Bearer {local.api_token}"}) as client:
        async with running(settings):
            await wait_for_request(client, "/v1/targets?pending=false", lambda code, data: code == 200 and len(data["items"]) == 2)
            batch = await request(client, "POST", "/v1/messages?openid=user-b&openid=user-a&openid=user-a", expected=202,
                                  headers={"Idempotency-Key": "batch-key"}, json={"text": "batch notice"})
            assert [item["openid"] for item in batch["items"]] == ["user-a", "user-b"]
            for item, final in zip(batch["items"], ("sent", "failed")):
                result = await wait_for_request(client, f"/v1/messages/{item['id']}", lambda _, data: data["status"] == final)
                assert result["attempts"] == 1
        async with running(settings):
            await wait_for_request(client, "/health/ready", lambda code, _: code == 200)
            retried = await request(client, "POST", "/v1/messages?openid=user-a,user-b",
                                    headers={"Idempotency-Key": "batch-key"}, json={"text": "batch notice"})
            assert [item["id"] for item in retried["items"]] == [item["id"] for item in batch["items"]]
            assert [item["status"] for item in retried["items"]] == ["sent", "failed"]
    assert len(posts) == 4
    assert [(path, body) for path, body in posts if "msg_id" not in body] == [
        ("/v2/users/user-a/messages", {"msg_type": 0, "content": "batch notice"}),
        ("/v2/users/user-b/messages", {"msg_type": 0, "content": "batch notice"}),
    ]


async def test_service_rejects_second_instance_and_occupied_port(serve, qq_mock, tmp_path, unused_tcp_port):
    async def socket(request):
        ws, _ = await open_ws(request)
        await online(ws)
        await answer_heartbeats(ws)
        return ws

    settings = await serve(qq_mock(socket=socket))
    local = LocalSettings("mock-key", unused_tcp_port)
    settings = replace(settings, local=local, data_dir=tmp_path)
    async with running(settings), aiohttp.ClientSession(local.base_url) as client:
        await wait_for_request(client, "/health/ready", lambda code, _: code == 200)
        with pytest.raises(ConfigError, match="已有 Sender 实例"):
            await run_service(settings, ServiceOptions(), stop=asyncio.Event())
        with pytest.raises(ConfigError, match="SENDER_PORT"):
            await run_service(replace(settings, data_dir=tmp_path / "other"), ServiceOptions(), stop=asyncio.Event())
    # The service released both the port and the lock.
    with sockets.socket() as listener:
        listener.setsockopt(sockets.SOL_SOCKET, sockets.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", local.port))
    assert (tmp_path / "sender.lock").read_text().strip() == str(os.getpid())


@pytest.mark.parametrize("complete_in_time", [True, False])
async def test_shutdown_preserves_inflight_result_and_restart_does_not_resend(
    serve, qq_mock, tmp_path, unused_tcp_port, monkeypatch, complete_in_time,
):
    # Shorten only the shutdown budget; the send remains pending until explicitly released.
    monkeypatch.setattr("sender.app._SHUTDOWN_TIMEOUT", 2.2)
    monkeypatch.setattr("sender.app._DB_CLOSE_RESERVE", 0.2)
    entered = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    posts = []

    async def socket(request):
        ws, _ = await open_ws(request)
        await online(ws)
        await ws.send_json(message(TargetType.C2C, "user", "discover", seq=2))
        await answer_heartbeats(ws)
        closed.set()
        return ws

    async def send(request):
        data = await request.json()
        posts.append(data["content"])
        if data["content"] == "inflight":
            entered.set()
            await release.wait()
        return web.json_response({"id": "qq-result"})

    settings = await serve(qq_mock(socket=socket, send=send))
    local = LocalSettings("mock-local-token", unused_tcp_port)
    settings = replace(settings, local=local, data_dir=tmp_path, global_send_interval_sec=0.1,
                       target_send_interval_sec=0.1)
    auth = {"Authorization": f"Bearer {local.api_token}"}
    try:
        async with aiohttp.ClientSession(local.base_url, headers=auth) as client:
            async with running(settings) as stop:
                candidates = await wait_for_request(client, "/v1/targets", lambda code, data: code == 200 and data["items"])
                await request(client, "POST", "/v1/targets/bind", expected=201,
                              json={"candidate_id": candidates["items"][0]["id"], "alias": "me"})
                inflight = await request(client, "POST", "/v1/messages", expected=202,
                                         headers={"Idempotency-Key": "inflight"}, json={"target": "me", "text": "inflight"})
                await asyncio.wait_for(entered.wait(), timeout=5)
                queued = await request(client, "POST", "/v1/messages", expected=202,
                                       headers={"Idempotency-Key": "queued"}, json={"target": "me", "text": "queued"})
                stop.set()
                await asyncio.wait_for(closed.wait(), timeout=1)
                if complete_in_time:
                    release.set()
            with sqlite3.connect(tmp_path / "sender.db") as db:
                state = db.execute("SELECT status FROM messages WHERE id=?", (inflight["id"],)).fetchone()[0]
                assert state == ("sent" if complete_in_time else "sending")
                assert db.execute("SELECT status FROM messages WHERE id=?", (queued["id"],)).fetchone()[0] == "queued"
            release.set()
            async with running(settings):
                await wait_for_request(client, "/health/ready", lambda code, _: code == 200)
                previous = await request(client, "GET", f"/v1/messages/{inflight['id']}")
                assert previous["status"] == ("sent" if complete_in_time else "unknown")
                assert previous["attempts"] == 1
                assert previous["error_category"] == (None if complete_in_time else "process_crash_during_send")
                resumed = await wait_for_request(client, f"/v1/messages/{queued['id']}", lambda _, data: data["status"] == "sent")
                assert resumed["attempts"] == 1
        assert posts == ["inflight", "queued"]
    finally:
        release.set()


async def test_rate_limited_target_keeps_fifo_without_blocking_other_target(serve, qq_mock, tmp_path, unused_tcp_port):
    calls = []

    async def socket(request):
        ws, _ = await open_ws(request)
        await online(ws)
        for seq, openid in enumerate(("limited", "free"), 2):
            await ws.send_json(message(TargetType.C2C, openid, "discover", seq=seq))
        await answer_heartbeats(ws)
        return ws

    async def send(request):
        data = await request.json()
        calls.append((data["content"], asyncio.get_running_loop().time()))
        if len(calls) == 1:
            return web.json_response({"code": 40034100}, status=429, headers={"Retry-After": "1"})
        return web.json_response({"id": "qq-result"})

    settings = await serve(qq_mock(socket=socket, send=send))
    local = LocalSettings("mock-local-token", unused_tcp_port)
    settings = replace(settings, local=local, data_dir=tmp_path, global_send_interval_sec=0.1,
                       target_send_interval_sec=0.1)
    async with running(settings), aiohttp.ClientSession(
        local.base_url, headers={"Authorization": f"Bearer {local.api_token}"},
    ) as client:
        candidates = await wait_for_request(client, "/v1/targets", lambda code, data: code == 200 and len(data["items"]) == 2)
        for row in candidates["items"]:
            await request(client, "POST", "/v1/targets/bind", expected=201,
                          json={"candidate_id": row["id"], "alias": row["openid"]})
        tasks = []
        for alias, key in (("limited", "first"), ("limited", "second"), ("free", "other")):
            tasks.append(await request(client, "POST", "/v1/messages", expected=202,
                                       headers={"Idempotency-Key": key}, json={"target": alias, "text": key}))
        for task, attempts in zip(tasks, (2, 1, 1)):
            sent = await wait_for_request(client, f"/v1/messages/{task['id']}", lambda _, data: data["status"] == "sent")
            assert sent["attempts"] == attempts
    assert [text for text, _ in calls] == ["first", "other", "first", "second"]
    assert calls[2][1] - calls[0][1] >= 1


async def test_cli_send_places_target_in_url_and_only_content_in_body(serve, tmp_path):
    received = []

    async def enqueue(request):
        received.append((list(request.query.items()), await request.json()))
        return web.json_response({"id": "msg_mock", "status": "queued"}, status=202)

    app = web.Application()
    app.router.add_post('/v1/messages', enqueue)
    settings = await serve(app)
    env_file = tmp_path / 'client.env'
    env_file.write_text(f'SENDER_PORT={settings.qq_api_base_url.rsplit(":", 1)[1]}\n')
    assert (await cli(env_file, 'send', '--target', '123456789', '--text', 'notice'))['id'] == 'msg_mock'
    assert received == [([('target', '123456789')], {'text': 'notice'})]
