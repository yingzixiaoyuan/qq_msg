import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

from sender.commands import BindCommand, CommandRouter, HelpCommand, PingCommand
from sender.config import Settings
from sender.models import QQEvent, SendOutcome, SendResult, TargetType
from sender.qq_events import parse_dispatch
from sender.storage import Repository, Storage

from conftest import message


ROUTER = CommandRouter((PingCommand(), HelpCommand(), BindCommand()))


def command(text, now, *, seq=1, openid="user", scene=TargetType.C2C):
    return parse_dispatch(message(scene, openid, text, seq=seq, when=now.isoformat()))


def allow(*_):
    return True


async def claim(storage, now):
    return await storage.call(Repository.claim, now, 10, True, {}, 0, 0, allow)


async def receive(storage, event, now):
    await storage.call(Repository.receive, event, ROUTER.create_reply(event, now), now)


async def reply_text(storage, now):
    task = await claim(storage, now)
    assert task is not None and task["mode"] == "reply"
    await storage.call(Repository.finish, task, SendResult(SendOutcome.SENT, "reply-id"), now, "sent", None)
    return task["content"]


@pytest.mark.parametrize(("text", "alias", "hint"), [
    (" /bind 123456789\n", "123456789", None),
    ("/bind\tmy_QQ-1", "my_QQ-1", None),
    ("/bind " + "a" * 64, "a" * 64, None),
    ("/bind", None, "用法"),
    ("/bind me extra", None, "别名须为"),
    ("/bind -me", None, "别名须为"),
    ("/bind 我的QQ", None, "别名须为"),
    ("/bind " + "a" * 65, None, "别名须为"),
])
def test_bind_command_arguments(text, alias, hint):
    now = datetime.now(UTC)
    reply = ROUTER.create_reply(command(text, now), now)
    assert reply.bind_alias == alias
    if hint:
        assert hint in reply.content


async def test_bind_conflicts_replays_and_disabled_target(tmp_path):
    settings = Settings("app-a", "secret", data_dir=tmp_path)
    now = datetime.now(UTC)
    first = command("/bind 123456789", now)
    async with Storage(settings, Event()) as storage:
        await receive(storage, first, now)
        assert "绑定成功：123456789" in await reply_text(storage, now)
        original = (await storage.call(Repository.targets, False))[0]
        assert original["openid"] == "user" and original["local_enabled"]
        assert original["proactive_state"] == "unknown"
        # The platform may replay one message; a second message still gets a reply.
        await receive(storage, first, now)
        assert await claim(storage, now) is None
        await receive(storage, command("/bind 123456789", now, seq=2), now)
        assert "绑定成功：123456789" in await reply_text(storage, now)
        assert (await storage.call(Repository.targets, False))[0]["bound_at"] == original["bound_at"]

        await receive(storage, command("/bind changed", now, seq=3), now)
        assert "不能通过 /bind 更换别名" in await reply_text(storage, now)
        await receive(storage, command("/bind 123456789", now, seq=4, openid="other-user"), now)
        assert "别名已被占用" in await reply_text(storage, now)
        assert len(await storage.call(Repository.targets, False)) == 1

        await storage.call(Repository.enable, "123456789", False, now)
        rejection = QQEvent("C2C_MSG_REJECT", TargetType.C2C, "user", {}, event_id="reject")
        await storage.call(Repository.receive, rejection, None, now)
        await receive(storage, command("/bind 123456789", now, seq=5), now)
        assert "接收已被停用" in await reply_text(storage, now)
        await receive(storage, command("/bind changed", now, seq=6), now)
        assert "不能通过 /bind 更换别名" in await reply_text(storage, now)
        row = (await storage.call(Repository.targets, False))[0]
        assert row["alias"] == "123456789" and row["openid"] == "user"
        assert not row["local_enabled"] and row["proactive_state"] == "rejected"

    async with Storage(settings, Event()) as storage:
        await receive(storage, first, now)
        assert await claim(storage, now) is None
        assert (await storage.call(Repository.targets, False))[0] == row
    # Another bot has a separate alias namespace and cannot change this binding.
    async with Storage(replace(settings, qq_app_id="app-b"), Event()) as storage:
        await receive(storage, command("/bind 123456789", now, openid="another-user"), now)
        assert "绑定成功" in await reply_text(storage, now)
        assert (await storage.call(Repository.targets, False))[0]["openid"] == "another-user"


async def test_group_bind_only_replies_and_cannot_claim_an_alias(tmp_path):
    now = datetime.now(UTC)
    async with Storage(Settings("app-a", "secret", data_dir=tmp_path), Event()) as storage:
        await receive(storage, command("/bind me", now, scene=TargetType.GROUP), now)
        assert "请在与机器人的单聊中" in await reply_text(storage, now)
        items = await storage.call(Repository.targets, None)
        assert len(items) == 1 and items[0]["target_type"] == "group" and items[0]["alias"] is None
        await receive(storage, command("/bind me", now, seq=2), now)
        assert "绑定成功：me" in await reply_text(storage, now)


async def test_concurrent_bind_and_existing_group_alias_conflict(tmp_path):
    now = datetime.now(UTC)
    async with Storage(Settings("app-a", "secret", data_dir=tmp_path), Event()) as storage:
        await asyncio.gather(*(
            receive(storage, command("/bind shared", now, seq=seq, openid=openid), now)
            for seq, openid in enumerate(("user-a", "user-b"), 1)
        ))
        replies = [await reply_text(storage, now), await reply_text(storage, now)]
        assert sum("绑定成功" in text for text in replies) == 1
        assert sum("别名已被占用" in text for text in replies) == 1
        assert len(await storage.call(Repository.targets, False)) == 1
        event = command("ordinary", now, seq=3, openid="group", scene=TargetType.GROUP)
        await receive(storage, event, now)
        group = next(row for row in await storage.call(Repository.targets, True) if row["target_type"] == "group")
        await storage.call(Repository.bind, group["id"], "group_alias", now)
        await receive(storage, command("/bind group_alias", now, seq=4, openid="user-c"), now)
        assert "别名已被占用" in await reply_text(storage, now)


@pytest.mark.parametrize("invalid", ["expired", "missing_time", "missing_id", "nontext", "bad_alias", "unknown"])
async def test_invalid_bind_cannot_mutate_bindings(tmp_path, invalid):
    now = datetime.now(UTC)
    event = command("/bind me", now)
    if invalid == "expired":
        event = replace(event, timestamp=now - timedelta(minutes=56))
    elif invalid == "missing_time":
        event = replace(event, timestamp=None)
    elif invalid == "missing_id":
        event = replace(event, msg_id=None)
    elif invalid == "nontext":
        event = replace(event, message_type=1)
    elif invalid == "bad_alias":
        event = replace(event, content="/bind me extra")
    else:
        event = replace(event, content="/bindme")
    async with Storage(Settings("app-a", "secret", data_dir=tmp_path), Event()) as storage:
        await receive(storage, event, now)
        assert await storage.call(Repository.targets, False) == []
        if invalid == "bad_alias":
            assert "别名须为" in await reply_text(storage, now)
        else:
            assert await claim(storage, now) is None


async def test_bind_and_confirmation_are_atomic_when_queue_full_or_insert_fails(tmp_path):
    now = datetime.now(UTC)
    settings = Settings("app-a", "secret", data_dir=tmp_path, outbox_limit=1, reply_reserve=0)
    async with Storage(settings, Event()) as storage:
        await receive(storage, command("/ping", now), now)
        await receive(storage, command("/bind me", now, seq=2), now)
        assert await storage.call(Repository.targets, False) == []
        assert await reply_text(storage, now) == "pong"
        with sqlite3.connect(tmp_path / "sender.db") as db:
            db.execute("""CREATE TRIGGER fail_reply BEFORE INSERT ON messages
                          BEGIN SELECT RAISE(ABORT, 'simulated outbox failure'); END""")
        event = command("/bind me", now, seq=3)
        with pytest.raises(sqlite3.IntegrityError, match="simulated outbox failure"):
            await receive(storage, event, now)
        assert await storage.call(Repository.targets, False) == []
        with sqlite3.connect(tmp_path / "sender.db") as db:
            db.execute("DROP TRIGGER fail_reply")
        # The failed transaction also rolled back deduplication, so retry can bind.
        await receive(storage, event, now)
        assert "绑定成功：me" in await reply_text(storage, now)
