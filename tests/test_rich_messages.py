import asyncio
import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from sender.config import LocalSettings, Settings
from sender.delivery import Delivery
from sender.http_api import create_http
from sender.message_content import normalize_message
from sender.models import MessageMode, SendOutcome, TargetType
from sender.qq_api import QQApi
from sender.qq_auth import QQAuth
from sender.qq_gateway import qq_client_session
from sender.storage import OperationError, Repository, Storage

from test_batch_messages import add_target, allow, make_v1_database


def keyboard(kind=1, data="confirm:job-123"):
    return {"content": {"rows": [{"buttons": [{"id": "confirm", "render_data": {"label": "确认", "style": 1},
             "action": {"type": kind, "permission": {"type": 2}, "data": data}}]}]}}


CASES = [
    ({"text": "plain"}, {"msg_type": 0, "content": "plain"}),
    ({"type": "markdown", "text": "# 标题\n**消息**", "force_verify_image_resource": True},
     {"msg_type": 2, "markdown": {"content": "# 标题\n**消息**", "force_verify_image_resource": True}}),
    ({"type": "card", "title": "通知", "description": "查看结果", "url": "https://example.com/task",
      "image_url": "https://example.com/cover.jpg"},
     {"msg_type": 8, "card": {"type": "tuwen", "content": {"title": "通知", "description": "查看结果",
      "url": "https://example.com/task", "pic_url": "https://example.com/cover.jpg"}}}),
    *[({"type": kind, "url": "https://example.com/download?id=12", "filename": "附件.bin", "text": "说明"},
       {"msg_type": 7, "media": {"file_info": "target-specific-file"}, "content": "说明"})
      for kind in ("image", "video", "voice", "file")],
]


@pytest.mark.parametrize(("body", "expected"), CASES)
@pytest.mark.parametrize("scene", [TargetType.C2C, TargetType.GROUP])
async def test_http_queue_and_qq_payload_for_every_type(serve, qq_mock, tmp_path, body, expected, scene):
    calls = []

    async def upload(request):
        calls.append((request.path, await request.json()))
        return web.json_response({"file_info": "target-specific-file", "ttl": 300})

    async def send(request):
        calls.append((request.path, await request.json()))
        return web.json_response({"id": "sent-id"})

    mock = qq_mock(send=send)
    mock.router.add_post("/v2/{collection}/{openid}/files", upload)
    settings = replace(await serve(mock), data_dir=tmp_path)
    now = datetime.now(UTC)
    body = {**body, "keyboard": keyboard()}
    async with Storage(settings, Event()) as storage, qq_client_session() as session:
        await add_target(storage, now, "recipient", scene=scene)
        local = await serve(create_http(LocalSettings(), storage, SimpleNamespace(), asyncio.Event(), allows=allow))
        async with session.post(local.qq_api_base_url + "/v1/messages", json={"target": "recipient", **body}) as response:
            assert response.status == 202, await response.text()
            task_id = (await response.json())["id"]
        task = await storage.call(Repository.claim, now + timedelta(seconds=1), 10, True, {}, 0, 0, allow)
        api = QQApi(session, settings, QQAuth(session, settings))
        delivery = Delivery(settings, storage, SimpleNamespace(), api, asyncio.Event(), allows=allow)
        await delivery._send(task)
        state = await storage.call(Repository.message, task_id)
        assert state["status"] == "sent" and state["qq_msg_id"] == "sent-id"
        assert state["message_type"] == body.get("type", "text")
    prefix = "/v2/" + ("users" if scene == TargetType.C2C else "groups") + "/recipient/"
    assert calls[-1] == (prefix + "messages", {**expected, "keyboard": keyboard()})
    if body.get("type") in ("image", "video", "voice", "file"):
        assert calls[0] == (prefix + "files", {"file_type": {"image": 1, "video": 2, "voice": 3, "file": 4}[body["type"]],
                            "url": body["url"], "file_name": "附件.bin", "srv_send_msg": False})
        assert len(calls) == 2
    else:
        assert len(calls) == 1


@pytest.mark.parametrize("body", [
    {"type": "unknown", "text": "hi"}, {"type": [], "text": "hi"},
    {"type": "image", "url": "/local/file.jpg"}, {"type": "file", "url": "file:///etc/passwd"},
    {"type": "image", "url": "https://user:pass@example.com/file"},
    {"type": "video", "url": "https://example.com/f", "filename": "../video.mp4"},
    {"type": "voice", "url": "https://example.com/f", "srv_send_msg": True},
    {"text": "hi", "msg_id": "bypass"}, {"type": "markdown", "text": "hi", "force_verify_image_resource": 1},
    {"type": "markdown", "text": "\ud800"},
    {"type": "card", "title": "hi", "description": "desc", "url": "http://example.com", "image_url": "https://example.com/i"},
    {"text": "hi", "keyboard": {"id": "template", "content": {"rows": []}}},
    {"text": "hi", "keyboard": {"content": {"rows": [{"buttons": []}]}}},
    {"text": "hi", "keyboard": {"content": {"rows": [{"buttons": [keyboard()["content"]["rows"][0]["buttons"][0]] * 2}]}}},
])
async def test_invalid_rich_requests_do_not_enter_queue(serve, tmp_path, body):
    async with Storage(Settings("app", "secret", data_dir=tmp_path), Event()) as storage:
        endpoint = await serve(create_http(LocalSettings(), storage, SimpleNamespace(), asyncio.Event(), allows=allow))
        async with aiohttp.ClientSession(endpoint.qq_api_base_url) as client:
            async with client.post("/v1/messages?openid=user", json=body) as response:
                assert response.status == 422, await response.text()
        assert (await storage.call(Repository.status))["queue"]["queued"] == 0


@pytest.mark.parametrize("kind,data", [(0, "https://example.com"), (1, "confirm:123"), (2, "/ping")])
def test_all_button_actions_and_template_keyboard(kind, data):
    body = {"type": "markdown", "text": "选择操作", "keyboard": keyboard(kind, data)}
    assert normalize_message(body) == body
    assert normalize_message({"text": "hi", "keyboard": {"id": "preset"}})["keyboard"] == {"id": "preset"}


async def test_media_batch_restart_idempotency_upload_isolation_and_cleanup(serve, qq_mock, tmp_path):
    uploads, sends = [], []

    async def upload(request):
        uploads.append(request.match_info["openid"])
        return web.json_response({"file_info": "file-for-" + request.match_info["openid"]})

    async def send(request):
        data = await request.json()
        assert data["media"]["file_info"] == "file-for-" + request.match_info["openid"]
        sends.append(request.match_info["openid"])
        return web.json_response({"id": "sent-" + request.match_info["openid"]})

    mock = qq_mock(send=send)
    mock.router.add_post("/v2/{collection}/{openid}/files", upload)
    settings = replace(await serve(mock), data_dir=tmp_path)
    now = datetime.now(UTC)
    body = {"type": "file", "url": "https://example.com/report", "filename": "report.pdf", "keyboard": keyboard()}
    async with Storage(settings, Event()) as storage:
        for name in ("user-a", "user-b"):
            await add_target(storage, now, name)
        endpoint = await serve(create_http(LocalSettings(), storage, SimpleNamespace(), asyncio.Event(), allows=allow))
        async with aiohttp.ClientSession(endpoint.qq_api_base_url) as client:
            async with client.post("/v1/messages?openid=user-b&openid=user-a", json=body,
                                   headers={"Idempotency-Key": "key"}) as response:
                assert response.status == 202
                original = await response.json()
    async with Storage(settings, Event()) as storage, qq_client_session() as session:
        code, retry = await storage.call(Repository.enqueue_openids, ["user-a", "user-b"], body, "key", now, allow)
        assert code == 200
        assert [r["id"] for r in retry["items"]] == [r["id"] for r in original["items"]]
        for changes in ({"type": "image"}, {"url": "https://example.com/other"}, {"filename": "different.pdf"},
                        {"keyboard": keyboard(1, "different-action")}):
            with pytest.raises(OperationError) as caught:
                await storage.call(Repository.enqueue_openids, ["user-a", "user-b"], {**body, **changes}, "key", now, allow)
            assert caught.value.status == 409
        api = QQApi(session, settings, QQAuth(session, settings))
        delivery = Delivery(settings, storage, SimpleNamespace(), api, asyncio.Event(), allows=allow)
        for _ in range(2):
            task = await storage.call(Repository.claim, datetime.now(UTC), 10, True, {}, 0, 0, allow)
            await delivery._send(task)
        await storage.call(Repository.cleanup, now + timedelta(days=8))
        with sqlite3.connect(tmp_path / "sender.db") as db:
            assert db.execute("SELECT content,payload_json FROM messages").fetchall() == [(None, None)] * 2
        assert (await storage.call(Repository.enqueue_openids, ["user-b", "user-a"], body, "key", now, allow))[0] == 200
    assert uploads == sends == ["user-a", "user-b"]


@pytest.mark.parametrize("failure,expected", [
    ("timeout", SendOutcome.FAILED_RETRYABLE_PRE_SEND), ("malformed", SendOutcome.FAILED_RETRYABLE_PRE_SEND),
    ("server", SendOutcome.FAILED_RETRYABLE_PRE_SEND), ("reject", SendOutcome.FAILED_PERMANENT),
    ("quota", SendOutcome.FAILED_PERMANENT), ("redirect", SendOutcome.FAILED_PERMANENT),
    ("rate", SendOutcome.FAILED_RATE_LIMIT),
])
async def test_upload_failures_never_send_a_message(serve, qq_mock, monkeypatch, failure, expected):
    calls = []

    async def upload(request):
        calls.append(await request.json())
        if failure == "timeout":
            await asyncio.sleep(0.05)
            return web.json_response({"file_info": "too-late"})
        if failure == "server":
            return web.Response(status=503)
        if failure == "redirect":
            return web.Response(status=307, headers={"Location": "/should-not-follow"})
        if failure == "reject":
            return web.json_response({"code": 850019}, status=400)
        if failure == "quota":
            return web.json_response({"code": 40093002})
        if failure == "rate":
            return web.Response(status=429, headers={"Retry-After": "15"})
        return web.json_response({"ttl": 300})

    async def send(_):
        pytest.fail("failed upload must not send")

    if failure == "timeout":
        monkeypatch.setattr("sender.qq_api._UPLOAD_TIMEOUT", aiohttp.ClientTimeout(total=0.01))
    mock = qq_mock(send=send)
    mock.router.add_post("/v2/{collection}/{openid}/files", upload)
    settings = await serve(mock)
    async with qq_client_session() as session:
        result = await QQApi(session, settings, QQAuth(session, settings)).send_message(
            TargetType.C2C, "user", {"type": "image", "url": "https://example.com/i"}, mode=MessageMode.PROACTIVE)
    assert len(calls) == 1 and calls[0]["srv_send_msg"] is False
    assert result.outcome == expected


@pytest.mark.parametrize("step", ["upload", "send", "ambiguous-send", "expire-during-upload"])
async def test_media_auth_refresh_and_ambiguous_send(serve, qq_mock, step):
    calls, tokens = [], []

    async def token(_):
        tokens.append("token-" + str(len(tokens)))
        return web.json_response({"access_token": tokens[-1], "expires_in": 7200})

    async def upload(request):
        calls.append(("upload", request.headers["Authorization"]))
        if step == "upload" and len(calls) == 1:
            return web.Response(status=401)
        if step == "expire-during-upload":
            await asyncio.sleep(0.06)
        return web.json_response({"file_info": "uploaded"})

    async def send(request):
        calls.append(("send", request.headers["Authorization"]))
        assert await request.json() == {"msg_type": 7, "media": {"file_info": "uploaded"}, "msg_id": "origin", "msg_seq": 1}
        if step == "send" and len(tokens) == 1:
            return web.Response(status=401)
        if step == "ambiguous-send":
            return web.Response(status=500)
        return web.json_response({"id": "message-id"})

    mock = qq_mock(send=send, token=token)
    mock.router.add_post("/v2/{collection}/{openid}/files", upload)
    settings = await serve(mock)
    async with qq_client_session() as session:
        result = await QQApi(session, settings, QQAuth(session, settings)).send_message(
            TargetType.GROUP, "group", {"type": "file", "url": "https://example.com/f"}, mode=MessageMode.REPLY,
            source_msg_id="origin", expires_at=datetime.now(UTC) + timedelta(seconds=0.03 if step == "expire-during-upload" else 30))
    if step == "ambiguous-send":
        assert result.outcome == SendOutcome.UNKNOWN and len(calls) == 2
    elif step == "expire-during-upload":
        assert result.outcome == SendOutcome.EXPIRED and len(calls) == 1
    else:
        assert result.outcome == SendOutcome.SENT and len(tokens) == 2
        assert [c[0] for c in calls] == (["upload", "upload", "send"] if step == "upload" else ["upload", "send", "send"])
        assert calls[-1][1] == "QQBot token-1"


@pytest.mark.parametrize("version", [1, 2])
async def test_legacy_upgrade_preserves_text_idempotency(tmp_path, version):
    settings, task_id = make_v1_database(tmp_path)
    digest = hashlib.sha256(json.dumps({"target": "me", "text": "pending"}, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()
    with sqlite3.connect(tmp_path / "sender.db") as db:
        db.execute("UPDATE messages SET request_hash=? WHERE id=?", (digest, task_id))
        if version == 2:
            db.executescript(Path("src/sender/batch_schema.sql").read_text())
            db.execute("UPDATE schema_version SET version=2")
    async with Storage(settings, Event()) as storage:
        code, state = await storage.call(Repository.enqueue, "me", normalize_message({"type": "text", "text": "pending"}),
                                         "old-key", datetime.now(UTC), allow)
        assert code == 200 and state["id"] == task_id and state["message_type"] == "text"
        with sqlite3.connect(tmp_path / "sender.db") as db:
            assert db.execute("SELECT version FROM schema_version").fetchone() == (3,)
    backups = list(tmp_path.glob(f"sender.db.v{version}-*.bak"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as db:
        assert db.execute("SELECT version FROM schema_version").fetchone() == (version,)


async def test_failed_v2_upgrade_rolls_back_columns_and_version(tmp_path, monkeypatch):
    settings, _ = make_v1_database(tmp_path)
    with sqlite3.connect(tmp_path / "sender.db") as db:
        db.executescript(Path("src/sender/batch_schema.sql").read_text())
        db.execute("UPDATE schema_version SET version=2")
    read_text = Path.read_text

    def broken(path, *args, **kwargs):
        return read_text(path, *args, **kwargs) + ("; INVALID SQL;" if path.name == "rich_schema.sql" else "")

    monkeypatch.setattr(Path, "read_text", broken)
    with pytest.raises(sqlite3.OperationalError):
        async with Storage(settings, Event()):
            pytest.fail("must roll back")
    with sqlite3.connect(tmp_path / "sender.db") as db:
        assert db.execute("SELECT version FROM schema_version").fetchone() == (2,)
        assert "payload_json" not in {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='interactions'").fetchall()
