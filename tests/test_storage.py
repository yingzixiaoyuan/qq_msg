import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

from sender.commands import CommandRouter, HelpCommand, PingCommand
from sender.config import Settings
from sender.delivery import disposition, retry_delay
from sender.models import ConfigError, QQEvent, SendOutcome, SendResult, TargetType
from sender.qq_events import parse_dispatch
from sender.storage import OperationError, Repository, Storage

from conftest import message


def allow(*_):
    return True


async def target(storage, openid, now, *, alias=None, seq=1):
    event = parse_dispatch(message(TargetType.C2C, openid, "", seq=seq, when=now.isoformat()))
    await storage.call(Repository.receive, event, None, now)
    item = next(item for item in await storage.call(Repository.targets, None) if item["openid"] == openid)
    return await storage.call(Repository.bind, item["id"], alias, now) if alias else item


async def claim(storage, now, *, ready=True, blocked=None, proactive_after=0):
    return await storage.call(Repository.claim, now, 10, ready, blocked or {}, proactive_after, 0, allow)


async def enqueue(storage, now, alias, key):
    status, body = await storage.call(Repository.enqueue, alias, "test text", key, now, allow)
    assert status == 202
    return body["id"]


@pytest.mark.parametrize("scene", [TargetType.C2C, TargetType.GROUP])
async def test_repeated_commands_reply_individually_and_replayed_events_stay_deduplicated(tmp_path, scene):
    settings = Settings("app-a", "secret", data_dir=tmp_path)
    now = datetime.now(UTC)
    router = CommandRouter((PingCommand(), HelpCommand()))
    events = [
        parse_dispatch(message(scene, "chat", command, seq=seq, when=now.isoformat()))
        for seq, command in enumerate(("/ping", "/ping", "/help", "/help"), 2)
    ]
    async with Storage(settings, Event()) as storage:
        for event in events:
            for _ in range(2):
                await storage.call(Repository.receive, event, router.create_reply(event, now), now)
        assert (await storage.call(Repository.targets, True))[0]["bound_at"] is None
        for event in events:
            task = await claim(storage, now)
            assert task is not None, "Every distinct command message needs its own reply"
            assert task["source_msg_id"] == event.msg_id
            assert task["msg_seq"] == 1
            assert task["content"] == router.create_reply(event, now).content
            await storage.call(Repository.finish, task, SendResult(SendOutcome.SENT, "reply-id"), now, "sent", None)
        assert await claim(storage, now) is None
    later = now + timedelta(seconds=1)
    async with Storage(settings, Event()) as storage:
        for event in events:
            await storage.call(Repository.receive, event, router.create_reply(event, later), later)
        assert await claim(storage, later) is None
        assert (await storage.call(Repository.message, task["id"]))["qq_msg_id"] == "reply-id"
        fresh = parse_dispatch(message(scene, "chat", "/help", seq=6, when=later.isoformat()))
        await storage.call(Repository.receive, fresh, router.create_reply(fresh, later), later)
        assert (await claim(storage, later))["source_msg_id"] == fresh.msg_id


async def test_fifo_reply_priority_and_queued_permission_check(tmp_path):
    settings = Settings("app-a", "secret", data_dir=tmp_path)
    now = datetime.now(UTC)
    async with Storage(settings, Event()) as storage:
        a = await target(storage, "user-a", now, alias="a")
        await target(storage, "user-b", now, alias="b")
        retry = await enqueue(storage, now, "a", "first")
        behind = await enqueue(storage, now, "a", "second")
        other = await enqueue(storage, now, "b", "other")
        task = await claim(storage, now)
        assert task["id"] == retry
        await storage.call(Repository.finish, task, SendResult(SendOutcome.FAILED_RETRYABLE_PRE_SEND),
                           now, "retry_wait", "network", now + timedelta(seconds=5))
        reply = parse_dispatch(message(TargetType.C2C, "user-a", "/ping", seq=2, when=now.isoformat()))
        await storage.call(Repository.receive, reply, CommandRouter((PingCommand(),)).create_reply(reply, now), now)
        assert (await claim(storage, now, proactive_after=20))["mode"] == "reply"
        assert (await claim(storage, now))["id"] == other
        assert await claim(storage, now + timedelta(seconds=5), blocked={("proactive", a["id"]): 11}) is None
        rejection = QQEvent("C2C_MSG_REJECT", TargetType.C2C, "user-a", {}, event_id="reject")
        await storage.call(Repository.receive, rejection, None, now)
        assert await claim(storage, now + timedelta(seconds=5)) is None
        assert await claim(storage, now + timedelta(seconds=6)) is None
        for task_id in (retry, behind):
            assert (await storage.call(Repository.message, task_id))["error_category"] == "target_unavailable"
        item = next(row for row in await storage.call(Repository.targets, False) if row["alias"] == "a")
        assert item["local_enabled"] and item["relation_state"] == "active" and item["proactive_state"] == "rejected"


async def test_restart_recovery_and_scope_isolation(tmp_path):
    settings = Settings("app-a", "secret", data_dir=tmp_path)
    now = datetime.now(UTC)
    async with Storage(settings, Event()) as storage:
        first = await target(storage, "same-user", now, alias="me")
        interrupted = await enqueue(storage, now, "me", "same-key")
        pending = await enqueue(storage, now, "me", "pending")
        assert (await claim(storage, now))["id"] == interrupted
    async with Storage(replace(settings, qq_app_id="app-b"), Event()) as storage:
        assert await storage.call(Repository.targets, None) == []
        assert await claim(storage, now) is None
        for operation, args in ((Repository.message, (pending,)), (Repository.bind, (first["id"], "x", now))):
            with pytest.raises(OperationError) as error:
                await storage.call(operation, *args)
            assert error.value.status == 404
        await target(storage, "same-user", now, alias="me")
        assert await enqueue(storage, now, "me", "same-key") != interrupted
    async with Storage(settings, Event()) as storage:
        code, previous = await storage.call(Repository.enqueue, "me", "test text", "same-key", now, allow)
        assert (code, previous["status"], previous["id"]) == (200, "unknown", interrupted)
        assert previous["error_category"] == "process_crash_during_send"
        assert (await claim(storage, now))["id"] == pending


async def test_expiry_capacity_reserve_and_retention_while_offline(tmp_path):
    settings = Settings("app-a", "secret", data_dir=tmp_path, outbox_limit=2, reply_reserve=1, message_ttl_seconds=1)
    now = datetime.now(UTC)
    async with Storage(settings, Event()) as storage:
        await target(storage, "user", now, alias="me")
        await target(storage, "unused", now)
        task_id = await enqueue(storage, now, "me", "full")
        assert (await storage.call(Repository.enqueue, "me", "text", "wait", now, allow))[0] == 429
        router = CommandRouter((PingCommand(),))
        for seq in (2, 3):
            event = parse_dispatch(message(TargetType.C2C, "user", "/ping", seq=seq, when=now.isoformat()))
            await storage.call(Repository.receive, event, router.create_reply(event, now), now)
        assert (await storage.call(Repository.status))["queue"]["queued"] == 2
        await storage.call(Repository.expire, now + timedelta(seconds=1))
        assert (await storage.call(Repository.status))["queue"]["queued"] == 1
        assert (await storage.call(Repository.message, task_id))["status"] == "expired"
        assert await claim(storage, now + timedelta(seconds=1), ready=False) is None
        await storage.call(Repository.cleanup, now + timedelta(days=7, seconds=1))
        assert await storage.call(Repository.targets, True) == []
        assert (await storage.call(Repository.enqueue, "me", "test text", "full", now, allow))[1]["id"] == task_id
        with sqlite3.connect(tmp_path / "sender.db") as connection:
            assert connection.execute("SELECT COUNT(*) FROM messages WHERE content IS NOT NULL").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM received_events").fetchone()[0] == 0
        await storage.call(Repository.cleanup, now + timedelta(days=30, seconds=1))
        with pytest.raises(OperationError, match="任务不存在"):
            await storage.call(Repository.message, task_id)


async def test_unknown_database_version_preserved(tmp_path):
    path = tmp_path / "sender.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE schema_version(version INTEGER)")
        connection.execute("INSERT INTO schema_version VALUES (999)")
    before = path.read_bytes()
    with pytest.raises(ConfigError, match="版本"):
        async with Storage(Settings("app-a", "secret", data_dir=tmp_path), Event()):
            pytest.fail("unexpected startup")
    assert path.read_bytes() == before


@pytest.mark.parametrize(("outcome", "attempts", "remaining", "retry_after", "status", "wait"), [
    (SendOutcome.UNKNOWN, 1, 100, None, "unknown", None),
    (SendOutcome.FAILED_AUTH, 1, 100, None, "failed", None),
    (SendOutcome.FAILED_RETRYABLE_PRE_SEND, 1, 100, None, "retry_wait", 5),
    (SendOutcome.FAILED_RETRYABLE_PRE_SEND, 2, 100, None, "retry_wait", 15),
    (SendOutcome.FAILED_RETRYABLE_PRE_SEND, 3, 100, None, "failed", None),
    (SendOutcome.FAILED_RATE_LIMIT, 1, 100, None, "retry_wait", 60),
    (SendOutcome.FAILED_RATE_LIMIT, 1, 60, None, "expired", None),
    (SendOutcome.FAILED_RATE_LIMIT, 1, 100, 2, "retry_wait", 2),
    (SendOutcome.FAILED_RATE_LIMIT, 3, 100, 2, "failed", None),
    (SendOutcome.FAILED_DAILY_QUOTA, 1, 100, None, "expired", None),
    (SendOutcome.FAILED_DAILY_QUOTA, 1, 100, 70, "retry_wait", 70),
])
def test_retry_policy(outcome, attempts, remaining, retry_after, status, wait):
    now = datetime.now(UTC)
    task = {"attempts": attempts, "expires_at": (now + timedelta(seconds=remaining)).isoformat()}
    result = SendResult(outcome, retry_after_sec=retry_after)
    actual, _, retry_at = disposition(task, result, now, retry_delay(result, attempts))
    assert actual == status
    assert retry_at == (now + timedelta(seconds=wait) if wait else None)
