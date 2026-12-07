import asyncio
import json
import signal
import sys
from datetime import UTC, datetime, timedelta

import pytest
from aiohttp import web

from sender.config import Settings
from sender.models import ConfigError, MessageMode, TargetType
from sender.probe import ProbeOptions, run_probe, target_fingerprint
from sender.qq_events import parse_dispatch

from conftest import answer_heartbeats, message, online, open_ws


@pytest.mark.parametrize(("name", "scene"), [
    ("FRIEND_ADD", TargetType.C2C), ("FRIEND_DEL", TargetType.C2C),
    ("C2C_MSG_REJECT", TargetType.C2C), ("C2C_MSG_RECEIVE", TargetType.C2C),
    ("GROUP_ADD_ROBOT", TargetType.GROUP), ("GROUP_DEL_ROBOT", TargetType.GROUP),
    ("GROUP_MSG_REJECT", TargetType.GROUP), ("GROUP_MSG_RECEIVE", TargetType.GROUP),
])
def test_normalizes_relation_events(name, scene):
    key = "group_openid" if scene is TargetType.GROUP else "openid"
    event = parse_dispatch({"op": 0, "t": name, "id": "metadata", "d": {key: "subject"}})
    assert (event.event_type, event.target_type, event.openid) == (name, scene, "subject")
    assert event.field_types[f"d.{key}"] == "string"


async def test_non_mock_requires_live_confirmation():
    with pytest.raises(ConfigError, match="--confirm-live"):
        await run_probe(Settings("fake-id", "fake-secret"), ProbeOptions())


async def test_default_probe_is_read_only_and_redacted(serve, qq_mock):
    stop = asyncio.Event()
    records = []
    posts = []
    markers = asyncio.Queue()

    async def socket(request):
        ws, _ = await open_ws(request)
        await online(ws)
        marker = await markers.get()
        await ws.send_json(message(TargetType.C2C, "other-user", "private-chat", seq=2))
        await ws.send_json({"op": 0, "s": 3, "t": "FRIEND_ADD", "d": {"openid": "other-user"}})
        await ws.send_json(message(TargetType.C2C, "private-user", marker + " extra", seq=4))
        await ws.send_json(message(TargetType.C2C, "private-user", marker, seq=5))
        await answer_heartbeats(ws)
        return ws

    async def send(request):
        posts.append(await request.json())
        return web.json_response({"id": "must-not-send"})

    def emit(record):
        records.append(record)
        if record["event"] == "probe_ready":
            markers.put_nowait(record["marker"])
        elif record["event"] == "qq_sample":
            stop.set()

    settings = await serve(qq_mock(socket=socket, send=send))
    assert await run_probe(settings, ProbeOptions(duration=1), stop=stop, emit=emit)
    assert not posts
    sample, = [record for record in records if record["event"] == "qq_sample"]
    assert sample["marker_matched"]
    assert sample["field_types"]["d.content"] == "string"
    assert sample["target"] == target_fingerprint(settings, TargetType.C2C, "private-user")
    output = json.dumps(records)
    for private in ("other-user", "private-user", "private-chat", "private-event", "private-msg", "mock-secret", "mock-access-token"):
        assert private not in output


async def test_observes_only_selected_targets_incomplete_dispatch_without_echoing_payload(serve, qq_mock):
    stop = asyncio.Event()
    records = []

    async def socket(request):
        ws, _ = await open_ws(request)
        await online(ws)
        empty = message(TargetType.GROUP, "private-group", "private-content", seq=2)
        empty["d"] = None
        await ws.send_json(empty)
        unrelated = message(TargetType.GROUP, "other-group", "private-content", seq=3)
        del unrelated["d"]["id"]
        await ws.send_json(unrelated)
        incomplete = message(TargetType.GROUP, "private-group", "private-content", seq=4)
        del incomplete["d"]["id"]
        incomplete["d"]["private-extra-key"] = "private-extra-value"
        await ws.send_json(incomplete)
        await ws.send_json(message(TargetType.GROUP, "private-group", "private-content", seq=5))
        await answer_heartbeats(ws)
        return ws

    def emit(record):
        records.append(record)
        if record["event"] == "qq_sample" and record["complete"]:
            stop.set()

    settings = await serve(qq_mock(socket=socket))
    target = target_fingerprint(settings, TargetType.GROUP, "private-group")
    options = ProbeOptions(duration=2, target=target)
    assert await run_probe(settings, options, stop=stop, emit=emit)
    samples = [record for record in records if record["event"] == "qq_sample"]
    assert [record["target"] for record in samples] == [target, target]
    assert not samples[-2]["complete"] and samples[-2]["field_types"]["d.id"] == "absent"
    assert samples[-1]["complete"] and samples[-1]["field_types"]["d.id"] == "string"
    assert "private-" not in json.dumps(records)


@pytest.mark.parametrize("scene", list(TargetType))
@pytest.mark.parametrize("mode", list(MessageMode))
async def test_one_shot_probe_requires_target_marker_type_and_fresh_timestamp(serve, qq_mock, scene, mode):
    markers = asyncio.Queue()
    posts = []
    records = []

    async def socket(request):
        ws, _ = await open_ws(request)
        await online(ws)
        marker = await markers.get()
        await ws.send_json(message(scene, "different-chat", marker, seq=2))
        await ws.send_json(message(scene, "test-chat", marker, seq=3, kind=None))
        await ws.send_json(message(scene, "test-chat", marker, seq=4, when="invalid"))
        stale = datetime.now(UTC) - timedelta(minutes=56)
        await ws.send_json(message(scene, "test-chat", marker, seq=5, when=stale.isoformat()))
        await ws.send_json(message(scene, "test-chat", f"@other {marker}", seq=6))
        await ws.send_json(message(scene, "test-chat", f"  {marker}\n", seq=7))
        await ws.send_json(message(scene, "test-chat", marker, seq=8))
        await answer_heartbeats(ws)
        return ws

    async def send(request):
        posts.append((request.match_info["collection"], request.match_info["openid"], await request.json()))
        return web.json_response({"id": "private-result", "trace_id": "private-trace"})

    def emit(record):
        records.append(record)
        if record["event"] == "probe_ready":
            markers.put_nowait(record["marker"])

    settings = await serve(qq_mock(socket=socket, send=send))
    target = target_fingerprint(settings, scene, "test-chat")
    assert await run_probe(settings, ProbeOptions(duration=1, target=target, mode=mode), emit=emit)
    payload = {"msg_type": 0, "content": "[Sender M1] 主动通知测试"}
    if mode is MessageMode.REPLY:
        payload = {"msg_type": 0, "content": "pong", "msg_id": "private-msg-7", "msg_seq": 1}
    assert posts == [("groups" if scene is TargetType.GROUP else "users", "test-chat", payload)]
    result = next(record for record in records if record["event"] == "send_result")
    assert result["outcome"] == "sent" and result["qq_msg_id_present"] and result["trace_id_present"]
    assert "private-result" not in json.dumps(records)


async def test_requested_reconnect_probe(serve, qq_mock):
    handshakes = []
    records = []

    async def socket(request):
        ws, handshake = await open_ws(request)
        handshakes.append(handshake)
        if handshake["op"] == 2:
            await online(ws, seq=6)
        else:
            await ws.send_json({"op": 0, "t": "RESUMED", "s": 7, "d": {}})
        await answer_heartbeats(ws)
        return ws

    settings = await serve(qq_mock(socket=socket))
    assert await run_probe(settings, ProbeOptions(duration=1, reconnect_once=True), emit=records.append)
    assert [frame["op"] for frame in handshakes] == [2, 6] and handshakes[1]["d"]["seq"] == 6
    assert records[-1]["resumed_seen"]


async def test_watch_token_waits_for_early_refresh(serve, qq_mock):
    exchanges = []
    records = []
    markers = asyncio.Queue()

    async def issue(_):
        exchanges.append(asyncio.get_running_loop().time())
        return web.json_response({"access_token": f"token-{len(exchanges)}", "expires_in": 4})

    async def socket(request):
        ws, _ = await open_ws(request)
        await online(ws)
        marker = await markers.get()
        await ws.send_json(message(TargetType.GROUP, "other-group", "unrelated", seq=2))
        await ws.send_json(message(TargetType.GROUP, "test-group", marker, seq=3))
        await answer_heartbeats(ws)
        return ws

    def emit(record):
        records.append(record)
        if record["event"] == "probe_ready":
            markers.put_nowait(record["marker"])

    settings = await serve(qq_mock(token=issue, socket=socket))
    assert await run_probe(settings, ProbeOptions(duration=5, watch_token=True), emit=emit)
    assert len(exchanges) == records[-1]["token_versions"] == 2
    assert 1.9 <= exchanges[1] - exchanges[0] < 4
    assert records[-1]["ready_seen"] and not records[-1]["send_attempted"]
    sample, = [record for record in records if record["event"] == "qq_sample"]
    assert sample["marker_matched"]
    assert sample["target"] == target_fingerprint(settings, TargetType.GROUP, "test-group")


async def test_cli_sigterm_closes_connection(serve, qq_mock, tmp_path):
    closed = asyncio.Event()

    async def socket(request):
        ws, _ = await open_ws(request)
        await online(ws)
        await answer_heartbeats(ws)
        closed.set()
        return ws

    settings = await serve(qq_mock(socket=socket))
    env_file = tmp_path / "mock.env"
    env_file.write_text(
        f"QQ_APP_ID={settings.qq_app_id}\nQQ_APP_SECRET={settings.qq_app_secret}\nQQ_API_BASE_URL={settings.qq_api_base_url}\n"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "sender", "probe", "--env-file", str(env_file),
        env={}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(4):
            ready = json.loads(await process.stdout.readline())
            assert ready["event"] == "probe_ready"
            process.send_signal(signal.SIGTERM)
            stdout, stderr = await process.communicate()
            await closed.wait()
        assert process.returncode == 0
        assert json.loads(stdout)["event"] == "probe_summary"
        assert b"state=stopping" in stderr and b"mock-access-token" not in stderr
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
