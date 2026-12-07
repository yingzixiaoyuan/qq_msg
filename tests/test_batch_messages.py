import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import aiohttp
import pytest

from sender.config import LocalSettings, Settings
from sender.http_api import create_http
from sender.models import QQEvent, SendOutcome, SendResult, TargetType
from sender.qq_events import parse_dispatch
from sender.storage import OperationError, Repository, Storage, stamp
from sender import storage as storage_module

from conftest import message


def allow(*_):
    return True


async def add_target(storage, now, openid, *, bound=True, scene=TargetType.C2C):
    event = parse_dispatch(message(scene, openid, "discover", seq=1, when=now.isoformat()))
    await storage.call(Repository.receive, event, None, now)
    row = next(row for row in await storage.call(Repository.targets, None)
               if row["openid"] == openid and row["target_type"] == scene)
    if bound:
        return await storage.call(Repository.bind, row["id"], openid, now)
    return row


@pytest.fixture
async def batch_api(serve, tmp_path):
    now = datetime.now(UTC)
    settings = Settings("app-a", "secret", data_dir=tmp_path)
    async with Storage(settings, Event()) as storage:
        for openid in ("user-a", "user-b"):
            await add_target(storage, now, openid)
        app = create_http(LocalSettings("local-key"), storage, SimpleNamespace(), asyncio.Event(), allows=allow)
        endpoint = await serve(app)
        async with aiohttp.ClientSession(endpoint.qq_api_base_url) as client:
            yield storage, client, now


async def post(client, query, *, key="batch-key", body=None, expected=202, auth=None):
    headers = {"Idempotency-Key": key}
    if auth is not None:
        headers["Authorization"] = auth
    async with client.post("/v1/messages" + query, json={"text": "notice"} if body is None else body,
                           headers=headers) as response:
        data = await response.json()
        assert response.status in (expected if isinstance(expected, tuple) else (expected,)), data
        return data


async def test_batch_http_query_deduplication_and_idempotency(batch_api):
    storage, client, now = batch_api
    responses = await asyncio.gather(*(post(client, "?openid=user-b&openid=user-a&openid=user-a", expected=(202, 200))
                                       for _ in range(3)))
    first, *retries = responses
    assert [item["openid"] for item in first["items"]] == ["user-a", "user-b"]
    ids = [item["id"] for item in first["items"]]
    assert all([item["id"] for item in retry["items"]] == ids for retry in retries)
    assert (await storage.call(Repository.status))["queue"]["queued"] == 2
    # Comma-separated query values normalize to the same batch as repeated keys.
    retry = await post(client, "?openid=user-a,user-b", expected=200)
    assert [item["id"] for item in retry["items"]] == ids
    await post(client, "?openid=user-a", expected=409)
    await post(client, "?openid=user-a,user-b", body={"text": "changed"}, expected=409)
    await post(client, "", body={"target": "user-a", "text": "notice"}, expected=409)
    await storage.call(Repository.enable, "user-a", False, now)
    assert [item["id"] for item in (await post(client, "?openid=user-a,user-b", expected=200))["items"]] == ids
    await post(client, "?openid=user-a,user-b", key="disabled", expected=403)
    # Single-recipient query mode has the same response shape as multi-recipient mode.
    single = await post(client, "?openid=user-b", key="single")
    assert len(single["items"]) == 1
    await post(client, "", key="alias-key", body={"target": "user-b", "text": "notice"})
    await post(client, "?openid=user-b", key="alias-key", expected=409)


@pytest.mark.parametrize(("query", "body"), [
    ("?openid=", {"text": "notice"}),
    ("?openid=user-a,", {"text": "notice"}),
    ("?openid=user-a&openid=", {"text": "notice"}),
    ("?openid=..", {"text": "notice"}),
    ("?openid=user%2Fa", {"text": "notice"}),
    ("?openid=" + "a" * 129, {"text": "notice"}),
    ("?openid=" + ",".join(["user-a"] * 101), {"text": "notice"}),
    ("?openid=user-a&other=x", {"text": "notice"}),
    ("?openid=user-a", {"target": "user-b", "text": "notice"}),
    ("?openid=user-a", {"text": " "}),
    ("?openid=user-a", {"text": "x" * 2001}),
])
async def test_batch_invalid_request_never_queues(batch_api, query, body):
    storage, client, _ = batch_api
    await post(client, query, body=body, expected=422)
    assert (await storage.call(Repository.status))["queue"]["queued"] == 0


@pytest.mark.parametrize("raw", [
    pytest.param(b"\xff", id="invalid-leading-byte"),
    pytest.param(b'{"text":"\xff"}', id="invalid-byte-in-json-string"),
])
@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/messages?target=user-a"),
    ("POST", "/v1/messages?openid=user-a"),
    ("POST", "/v1/targets/bind"),
    ("PATCH", "/v1/targets/user-a"),
])
async def test_invalid_utf8_returns_json_client_error_without_mutation(batch_api, raw, method, path):
    storage, client, _ = batch_api
    targets_before = await storage.call(Repository.targets, None)
    async with client.request(method, path, data=raw, headers={
        "Content-Type": "application/json", "Authorization": "Bearer local-key",
    }) as response:
        assert response.status == 422
        assert response.content_type == "application/json"
        error = await response.json()
    assert error["code"] == "INVALID_ARGUMENT"
    assert error["message"] == "请求体须为 JSON 对象"
    assert error["request_id"].startswith("req_")
    assert (await storage.call(Repository.status))["queue"]["queued"] == 0
    assert await storage.call(Repository.targets, None) == targets_before


async def test_batch_checks_every_recipient_before_queueing(batch_api):
    storage, client, now = batch_api
    await post(client, "?openid=user-a,user-b", key="", expected=422)
    await post(client, "?openid=user-a,unknown", expected=404)
    await add_target(storage, now, "pending", bound=False)
    await post(client, "?openid=user-a,pending", expected=403)
    await add_target(storage, now, "group", scene=TargetType.GROUP)
    await post(client, "?openid=user-a,group", expected=404)
    for event_type in ("C2C_MSG_REJECT", "FRIEND_DEL"):
        await storage.call(Repository.receive, QQEvent(event_type, TargetType.C2C, "user-b", {}), None, now)
        await post(client, "?openid=user-a,user-b", expected=403)
    assert (await storage.call(Repository.status))["queue"]["queued"] == 0


@pytest.mark.parametrize(("query", "body", "recipients"), [
    ("", {"target": "user-a", "text": "same notice"}, 1),
    ("?target=user-a", {"text": "same notice"}, 1),
    ("?openid=user-a,user-b", {"text": "same notice"}, 2),
])
async def test_simple_posts_get_distinct_tasks_and_optional_retry_key(batch_api, query, body, recipients):
    storage, client, _ = batch_api

    async def submit():
        async with client.post("/v1/messages" + query, json=body) as response:
            assert response.status == 202
            return response.headers["Idempotency-Key"], await response.json()

    results = await asyncio.gather(*(submit() for _ in range(3)))
    assert len({key for key, _ in results}) == 3
    ids = [item["id"] for _, data in results for item in data.get("items", [data])]
    assert len(set(ids)) == 3 * recipients
    assert (await storage.call(Repository.status))["queue"]["queued"] == 3 * recipients
    key, original = results[0]
    retried = await post(client, query, key=key, body=body, expected=200)
    assert [item["id"] for item in retried.get("items", [retried])] == [
        item["id"] for item in original.get("items", [original])
    ]
    async with client.get(f"/v1/messages/{ids[0]}") as response:
        assert response.status == 200
        assert (await response.json())["id"] == ids[0]
    async with client.get("/v1/messages/nonexistent") as response:
        assert response.status == 404
    # A configured management key still protects target discovery and mutation.
    async with client.get("/v1/targets") as response:
        assert response.status == 401
    async with client.patch("/v1/targets/user-a", json={"local_enabled": False}) as response:
        assert response.status == 401
    async with client.get("/v1/targets", headers={"Authorization": "Bearer local-key"}) as response:
        assert response.status == 200
    async with client.post("/v1/messages" + query, json=body,
                           headers=[("Idempotency-Key", "first"), ("Idempotency-Key", "second")]) as response:
        assert response.status == 422


async def test_batch_capacity_scope_and_insert_failure_are_atomic(tmp_path):
    now = datetime.now(UTC)
    settings = Settings("app-a", "secret", data_dir=tmp_path, outbox_limit=3, reply_reserve=1)
    async with Storage(settings, Event()) as storage:
        for openid in ("user-a", "user-b", "user-c"):
            await add_target(storage, now, openid)
        with pytest.raises(OperationError) as rejected:
            await storage.call(Repository.enqueue_openids, ["user-a", "user-b"], "notice", "key", now,
                               lambda scene, openid: openid != "user-b")
        assert rejected.value.status == 403
        assert (await storage.call(Repository.enqueue_openids, ["user-a", "user-b", "user-c"], "notice", "key", now, allow))[0] == 429
        assert (await storage.call(Repository.status))["queue"]["queued"] == 0
        with sqlite3.connect(tmp_path / "sender.db") as db:
            db.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON messages WHEN NEW.target_openid='user-b'
                          BEGIN SELECT RAISE(ABORT, 'simulated second insert failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="simulated second insert failure"):
            await storage.call(Repository.enqueue_openids, ["user-a", "user-b"], "notice", "key", now, allow)
        assert (await storage.call(Repository.status))["queue"]["queued"] == 0
        with sqlite3.connect(tmp_path / "sender.db") as db:
            assert db.execute("SELECT COUNT(*) FROM message_batches").fetchone()[0] == 0
            db.execute("DROP TRIGGER fail_second")
        code, first = await storage.call(Repository.enqueue_openids, ["user-a", "user-b"], "notice", "key", now, allow)
        assert code == 202
        assert (await storage.call(Repository.enqueue_openids, ["user-a"], "notice", "other", now, allow))[0] == 429
    async with Storage(replace(settings, qq_app_id="app-b"), Event()) as storage:
        with pytest.raises(OperationError) as missing:
            await storage.call(Repository.enqueue_openids, ["user-a", "user-b"], "notice", "key", now, allow)
        assert missing.value.status == 404
        for openid in ("user-a", "user-b"):
            await add_target(storage, now, openid)
        assert (await storage.call(Repository.enqueue_openids, ["user-a", "user-b"], "notice", "key", now, allow))[0] == 202
    async with Storage(settings, Event()) as storage:
        code, replay = await storage.call(Repository.enqueue_openids, ["user-b", "user-a"], "notice", "key", now, allow)
        assert code == 200
        assert [item["id"] for item in replay["items"]] == [item["id"] for item in first["items"]]


async def test_batch_cleanup_preserves_complete_retry_until_all_deliveries_finish(tmp_path):
    now = datetime.now(UTC)
    async with Storage(Settings("app-a", "secret", data_dir=tmp_path), Event()) as storage:
        for openid in ("user-a", "user-b"):
            await add_target(storage, now, openid)
        _, first = await storage.call(Repository.enqueue_openids, ["user-a", "user-b"], "notice", "key", now, allow)
        tasks = [await storage.call(Repository.claim, now, 10, True, {}, 0, 0, allow) for _ in range(2)]
        await storage.call(Repository.finish, tasks[0], SendResult(SendOutcome.SENT, "sent"), now, "sent", None)
        later = now + timedelta(days=31)
        await storage.call(Repository.cleanup, later)
        code, replay = await storage.call(Repository.enqueue_openids, ["user-a", "user-b"], "notice", "key", later, allow)
        assert code == 200 and len(replay["items"]) == 2
        assert {item["status"] for item in replay["items"]} == {"sent", "sending"}
        await storage.call(Repository.finish, tasks[1], SendResult(SendOutcome.UNKNOWN), later, "unknown", "unknown")
        await storage.call(Repository.cleanup, later)
        with sqlite3.connect(tmp_path / "sender.db") as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute("SELECT COUNT(*) FROM message_batches").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM message_batch_items").fetchone()[0] == 0
        for item in first["items"]:
            with pytest.raises(OperationError):
                await storage.call(Repository.message, item["id"])


def make_v1_database(tmp_path):
    now = datetime.now(UTC)
    settings = Settings("app-a", "secret", data_dir=tmp_path)
    schema = Path(storage_module.__file__).with_name("schema.sql").read_text()
    with sqlite3.connect(tmp_path / "sender.db") as db:
        db.row_factory = sqlite3.Row
        db.executescript(schema)
        db.execute("INSERT INTO schema_version VALUES (1,?)", (stamp(now),))
        db.commit()
        repo = Repository(db, settings, Event())
        repo.receive(parse_dispatch(message(TargetType.C2C, "user", "discover", seq=1)), None, now)
        target = repo.bind(repo.targets(True)[0]["id"], "me", now)
        task_id = repo._enqueue(target, "pending", stamp(now), stamp(now + timedelta(hours=1)), key="old-key")
    return settings, task_id


async def test_v1_database_upgrade_backs_up_and_preserves_pending_tasks(tmp_path):
    settings, task_id = make_v1_database(tmp_path)
    async with Storage(settings, Event()) as storage:
        assert (await storage.call(Repository.targets, False))[0]["alias"] == "me"
        assert (await storage.call(Repository.message, task_id))["status"] == "queued"
        with sqlite3.connect(tmp_path / "sender.db") as db:
            assert db.execute("SELECT version FROM schema_version").fetchall() == [(3,)]
    backups = list(tmp_path.glob("sender.db.v1-*.bak"))
    assert len(backups) == 1 and backups[0].stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(backups[0]) as db:
        assert db.execute("SELECT version FROM schema_version").fetchall() == [(1,)]
        assert db.execute("SELECT content FROM messages WHERE id=?", (task_id,)).fetchone()[0] == "pending"
    async with Storage(settings, Event()):
        pass
    assert len(list(tmp_path.glob("sender.db.v1-*.bak"))) == 1


async def test_failed_v1_upgrade_rolls_back_original_database(tmp_path, monkeypatch):
    settings, task_id = make_v1_database(tmp_path)
    read_text = Path.read_text

    def broken_schema(path, *args, **kwargs):
        if path.name == "batch_schema.sql":
            return "CREATE TABLE partial_migration(id TEXT); INVALID SQL;"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", broken_schema)
    with pytest.raises(sqlite3.OperationalError):
        async with Storage(settings, Event()):
            pytest.fail("migration unexpectedly succeeded")
    with sqlite3.connect(tmp_path / "sender.db") as db:
        assert db.execute("SELECT version FROM schema_version").fetchall() == [(1,)]
        assert db.execute("SELECT name FROM sqlite_master WHERE name='partial_migration'").fetchall() == []
        assert db.execute("SELECT content FROM messages WHERE id=?", (task_id,)).fetchone()[0] == "pending"


@pytest.mark.parametrize("query,body", [
    ("?target=", {"text": "notice"}),
    ("?target=user-a&target=user-b", {"text": "notice"}),
    ("?target=user-a&target=user-a", {"text": "notice"}),
    ("?target=user-a,user-b", {"text": "notice"}),
    ("?target=user-a&openid=user-a", {"text": "notice"}),
    ("?target=user-a&other=x", {"text": "notice"}),
    ("?target=user-a", {"target": "user-a", "text": "notice"}),
    ("?target=bad%2Falias", {"text": "notice"}),
])
async def test_target_query_rejects_ambiguous_recipients(batch_api, query, body):
    storage, client, _ = batch_api
    await post(client, query, body=body, expected=422)
    assert (await storage.call(Repository.status))["queue"]["queued"] == 0


async def test_target_query_reuses_legacy_request_key_and_checks_availability(batch_api):
    storage, client, now = batch_api
    original = await post(client, "", body={"target": "user-a", "text": "notice"})
    retried = await post(client, "?target=user-a", expected=200)
    assert retried["id"] == original["id"]
    await post(client, "?target=user-b", expected=409)
    await post(client, "?target=user-a", body={"text": "different"}, expected=409)
    await post(client, "?target=missing", key="missing", expected=404)
    await storage.call(Repository.enable, "user-a", False, now)
    await post(client, "?target=user-a", key="disabled", expected=403)
    assert (await post(client, "?target=user-a", expected=200))["id"] == original["id"]
