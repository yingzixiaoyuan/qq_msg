import asyncio
import signal
import sys
from datetime import UTC, datetime, timedelta

from aiohttp import web

from sender.commands import Command, CommandRouter, HelpCommand, PingCommand
from sender.models import TargetType
from sender.qq_events import parse_dispatch
from sender.targets import target_fingerprint

from conftest import answer_heartbeats, message, online, open_ws


def test_new_command_dispatch_and_help_share_registration():
    class EchoCommand(Command):
        name = "/echo"
        summary = "示例指令"

        def response(self, commands):
            return "echo"

    router = CommandRouter((HelpCommand(), EchoCommand()))
    now = datetime.now(UTC)
    echo = parse_dispatch(message(TargetType.C2C, "user", "/echo", seq=2))
    help_event = parse_dispatch(message(TargetType.C2C, "user", "/help", seq=3))
    assert router.create_reply(echo, now + timedelta(seconds=1)).content == "echo"
    assert "/echo  示例指令" in router.create_reply(help_event, now + timedelta(seconds=1)).content


async def test_serve_cli_routes_exact_commands_to_original_chats(serve, qq_mock, tmp_path, unused_tcp_port):
    posts = []
    closed = asyncio.Event()

    async def socket(request):
        ws, handshake = await open_ws(request)
        assert handshake["op"] == 2
        await online(ws)
        stale = datetime.now(UTC) - timedelta(minutes=56)
        events = [
            message(TargetType.GROUP, "outside-scope", "/ping", seq=2),
            message(TargetType.C2C, "outside-scope", "/bind outsider", seq=14),
            message(TargetType.C2C, "user", "/ping more", seq=3),
            message(TargetType.C2C, "user", "/ping", seq=4, kind=1),
            message(TargetType.C2C, "user", "/ping", seq=5, when="invalid"),
            message(TargetType.C2C, "user", "/ping", seq=6, when=stale.isoformat()),
            message(TargetType.C2C, "user", "@other /ping", seq=7),
            message(TargetType.C2C, "user", " /ping\n", seq=8),
            message(TargetType.C2C, "user", "/help", seq=9),
            message(TargetType.C2C, "user", "/ping", seq=10),
            message(TargetType.GROUP, "group", "/ping", seq=11),
            message(TargetType.GROUP, "group", " /help", seq=12),
            message(TargetType.GROUP, "group", "/help", seq=13),
        ]
        incomplete = message(TargetType.C2C, "user", "/ping", seq=3)
        del incomplete["d"]["id"]
        events.insert(2, incomplete)
        for event in events:
            await ws.send_json(event)
        await answer_heartbeats(ws)
        closed.set()
        return ws

    async def send(request):
        posts.append((request.path, await request.json()))
        return web.json_response({"id": "sent-id"})

    settings = await serve(qq_mock(socket=socket, send=send))
    config = tmp_path / "mock.env"
    config.write_text(
        f"QQ_APP_ID={settings.qq_app_id}\nQQ_APP_SECRET={settings.qq_app_secret}\n"
        f"QQ_API_BASE_URL={settings.qq_api_base_url}\nSENDER_PORT={unused_tcp_port}\n"
        f"SENDER_DATA_DIR={tmp_path / 'state'}\nSENDER_API_TOKEN=mock-local-token\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "sender", "serve", "--env-file", str(config),
        "--target", target_fingerprint(settings, TargetType.C2C, "user"),
        "--target", target_fingerprint(settings, TargetType.GROUP, "group"),
        env={}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(4):
            logs = b""
            while logs.count(b"outcome=sent status=sent") < 6:
                line = await proc.stderr.readline()
                assert line, logs.decode()
                logs += line
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = await proc.communicate()
            await closed.wait()
        assert proc.returncode == 0
        assert stdout == b""
        assert b"state=ready" in logs and b"state=stopping" in stderr
        assert b"mock-access-token" not in logs + stderr
        assert b"private-msg-" not in logs + stderr
        help_text = ("可用指令\n/ping  检查机器人是否在线\n/help  查看可用指令"
                     "\n/bind  绑定通知接收别名（仅单聊）：/bind <QQ号或别名>")
        assert posts == [
            (f"/v2/{target}/messages", {"msg_type": 0, "msg_id": f"private-msg-{seq}", "msg_seq": 1, "content": text})
            for target, seq, text in (
                ("users/user", 8, "pong"), ("users/user", 9, help_text), ("users/user", 10, "pong"),
                ("groups/group", 11, "pong"), ("groups/group", 12, help_text), ("groups/group", 13, help_text),
            )
        ]
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
