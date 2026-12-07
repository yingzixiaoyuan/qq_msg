import asyncio
import json
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiohttp
from aiohttp.connector import NEEDS_CLEANUP_CLOSED

from .models import (
    ConnectionState, GatewayDiscoveryError, QQAuthPermanentError, QQAuthTransientError, QQEvent, QQInteraction,
)
from .qq_api import QQApi
from .qq_auth import QQAuth
from .qq_events import IncompleteDispatch, identifier, parse_dispatch, parse_interaction

log = logging.getLogger(__name__)
_INTENTS = 1 << 25
_RESET_SESSION = {4006, 4007, *range(4900, 4914)}
_STOP_RECONNECTING = {4001, 4002, 4010, 4011, 4012, 4013, 4014, 4914, 4915}


class _Reconnect(Exception):
    def __init__(self, reason: str, *, code: int | None = None, reset: bool = False, immediate: bool = False) -> None:
        super().__init__(reason)
        self.code = code
        self.reset = reset or code in _RESET_SESSION
        self.immediate = immediate


@dataclass(slots=True)
class _Heartbeat:
    interval: float
    awaiting_ack: bool = False


@asynccontextmanager
async def qq_client_session() -> AsyncIterator[aiohttp.ClientSession]:
    # ws_connect does not expose allow_redirects. Block upgrade redirects before
    # sending Identify/Resume to any different endpoint. REST also disables them.
    trace = aiohttp.TraceConfig()

    async def deny_redirect(*_: Any) -> None:
        raise aiohttp.ClientConnectionError("QQ endpoint redirects are disabled")

    trace.on_request_redirect.append(deny_redirect)
    # Older asyncio can leave a released WebSocket's TLS transport pending if
    # the peer doesn't finish the TLS shutdown after the WebSocket close.
    connector = aiohttp.TCPConnector(enable_cleanup_closed=NEEDS_CLEANUP_CLOSED)
    try:
        async with aiohttp.ClientSession(
            connector=connector, trace_configs=[trace], trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            yield session
    finally:
        # Let asyncio run the transport abort callbacks scheduled by close().
        await asyncio.sleep(0)


class QQGateway:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        auth: QQAuth,
        api: QQApi,
        on_event: Callable[[QQEvent], Awaitable[None]],
        *,
        on_interaction: Callable[[QQInteraction], Awaitable[None]] | None = None,
        on_incomplete: Callable[[IncompleteDispatch], None] | None = None,
        connect_timeout: float = 15.0,
        handshake_timeout: float = 15.0,
    ) -> None:
        self._session = session
        self._auth = auth
        self._api = api
        self._on_event = on_event
        self._on_interaction = on_interaction
        self._on_incomplete = on_incomplete
        self._connect_timeout = connect_timeout
        self._handshake_timeout = handshake_timeout
        self._failures = 0
        self._reconnect_requested = asyncio.Event()
        self.state = ConnectionState.STARTING
        self.ready = asyncio.Event()
        self.ever_ready = False
        self.resumed = asyncio.Event()
        self.session_id: str | None = None
        self.recv_seq: int | None = None
        self.acked_seq: int | None = None
        self.bot_name: str | None = None
        self.last_event_at: str | None = None
        self.heartbeat_acks = 0

    def request_reconnect(self) -> None:
        self._reconnect_requested.set()

    def _set_state(self, state: ConnectionState) -> None:
        self.state = state
        if state is ConnectionState.READY:
            self._failures = 0
            self.ever_ready = True
            self.ready.set()
        else:
            self.ready.clear()
        log.info("QQ gateway state=%s", state)

    def _clear_session(self) -> None:
        self.session_id = self.recv_seq = self.acked_seq = self.bot_name = None

    def _backoff(self, cause: _Reconnect) -> float:
        if cause.immediate and self._failures == 0:
            return 0
        base = random.uniform(2.0, 5.0) if cause.reset else random.uniform(0.8, 1.2)
        return min(30.0, base * 2 ** min(self._failures, 5))

    async def run(self) -> None:
        try:
            while True:
                try:
                    await self._connect_once()
                except QQAuthPermanentError as error:
                    self._clear_session()
                    log.error("QQ gateway stopped: %s", error)
                    self._set_state(ConnectionState.FAILED)
                    return
                except _Reconnect as error:
                    cause = error
                except (QQAuthTransientError, GatewayDiscoveryError) as error:
                    cause = _Reconnect(str(error))
                except (TimeoutError, aiohttp.ClientError, OSError) as error:
                    cause = _Reconnect(type(error).__name__)

                if cause.code in _STOP_RECONNECTING:
                    self._clear_session()
                    log.error("QQ gateway stopped: close_code=%d", cause.code)
                    self._set_state(ConnectionState.FAILED)
                    return
                if cause.reset:
                    self._clear_session()
                self._reconnect_requested.clear()
                self._set_state(ConnectionState.RECONNECTING)
                delay = self._backoff(cause)
                self._failures += 1
                log.warning("QQ gateway retry in %.2fs: %s close_code=%s", delay, cause, cause.code)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            self._set_state(ConnectionState.STOPPING)
            raise

    async def _connect_once(self) -> None:
        url = await self._api.get_gateway_url()
        token = await self._auth.get_token()
        resuming = self.session_id is not None and self.acked_seq is not None
        if resuming:
            self.recv_seq = self.acked_seq
        else:
            self._clear_session()
        async with asyncio.timeout(self._connect_timeout):
            ws = await self._session.ws_connect(
                url, timeout=aiohttp.ClientWSTimeout(ws_close=1.0), max_msg_size=256 * 1024,
            )
        tasks: list[asyncio.Task[Any]] = []
        try:
            try:
                async with asyncio.timeout(self._handshake_timeout):
                    hello = await self._read_frame(ws)
            except TimeoutError:
                raise _Reconnect("Hello timeout") from None
            data = hello.get("d")
            milliseconds = data.get("heartbeat_interval") if isinstance(data, dict) else None
            if hello["op"] in {7, 9}:
                raise _Reconnect("reconnect before Hello", reset=hello["op"] == 9, immediate=hello["op"] == 7)
            if hello["op"] != 10 or type(milliseconds) is not int or not 0 < milliseconds <= 2**31 - 1:
                raise _Reconnect("invalid Hello")

            handshake: dict[str, Any] = {"token": f"QQBot {token}"}
            if resuming:
                handshake.update(session_id=self.session_id, seq=self.acked_seq)
            else:
                handshake.update(intents=_INTENTS | ((1 << 26) if self._on_interaction else 0), shard=[0, 1])
            async with asyncio.timeout(self._handshake_timeout):
                await ws.send_json({"op": 6 if resuming else 2, "d": handshake})
            hb = _Heartbeat(milliseconds / 1000)
            tasks = [
                asyncio.create_task(self._receive(ws, hb, expected="RESUMED" if resuming else "READY")),
                asyncio.create_task(self._heartbeat(ws, hb)),
                asyncio.create_task(self._reconnect_requested.wait()),
            ]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks[:2]:
                if task in done:
                    task.result()  # Re-raise the receiver or heartbeat's reason for disconnecting.
            raise _Reconnect("requested reconnect", immediate=True)
        finally:
            self.ready.clear()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await ws.close()

    async def _read_frame(self, ws: aiohttp.ClientWebSocketResponse) -> dict[str, Any]:
        while True:
            msg = await ws.receive()
            if msg.type is aiohttp.WSMsgType.TEXT:
                try:
                    frame = json.loads(msg.data)
                except (ValueError, RecursionError):
                    frame = None
                if isinstance(frame, dict) and type(frame.get("op")) is int:
                    return frame
                log.warning("ignoring malformed QQ gateway frame")
            elif msg.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR}:
                code = msg.data if msg.type is aiohttp.WSMsgType.CLOSE else ws.close_code
                raise _Reconnect("WebSocket closed", code=code if isinstance(code, int) else None)

    async def _heartbeat(self, ws: aiohttp.ClientWebSocketResponse, hb: _Heartbeat) -> None:
        await asyncio.sleep(random.uniform(0, 0.5 * hb.interval))
        while True:
            if hb.awaiting_ack:
                raise _Reconnect("heartbeat ACK timeout")
            hb.awaiting_ack = True
            await ws.send_json({"op": 1, "d": self.recv_seq})
            await asyncio.sleep(hb.interval)

    async def _receive(self, ws: aiohttp.ClientWebSocketResponse, hb: _Heartbeat, *, expected: str) -> None:
        try:
            async with asyncio.timeout(self._handshake_timeout):
                while not await self._process(await self._read_frame(ws), hb, expected):
                    pass
        except TimeoutError:
            raise _Reconnect(f"{expected} timeout", reset=expected == "RESUMED") from None
        while True:
            await self._process(await self._read_frame(ws), hb)

    def _acknowledge(self, seq: int | None) -> None:
        if seq is not None and (self.acked_seq is None or seq > self.acked_seq):
            self.acked_seq = seq

    async def _process(self, frame: dict[str, Any], hb: _Heartbeat, expected: str | None = None) -> bool:
        op = frame["op"]
        if op == 11:
            if hb.awaiting_ack:
                self.heartbeat_acks += 1
            hb.awaiting_ack = False
        if op in {7, 9}:
            raise _Reconnect(f"QQ Op {op}", reset=op == 9, immediate=op == 7)
        if op != 0:
            return False
        seq = frame.get("s")
        seq = seq if type(seq) is int and seq >= 0 else None
        if seq is not None:
            self.recv_seq = seq
        name = frame.get("t")
        if name in ("READY", "RESUMED"):
            if name != expected:
                raise _Reconnect("unexpected session response", reset=True)
            if name == "READY":
                data = frame.get("d")
                session_id = identifier(data.get("session_id")) if isinstance(data, dict) else None
                if not session_id:
                    raise _Reconnect("READY is missing a session_id", reset=True)
                self.session_id = session_id
                user = data.get("user")
                self.bot_name = identifier(user.get("username")) if isinstance(user, dict) else None
            else:
                self.resumed.set()
            self._acknowledge(seq)
            self.last_event_at = datetime.now(UTC).isoformat()
            log.info("QQ gateway received %s bot_name=%s", name, self.bot_name)
            self._set_state(ConnectionState.READY)
            return True
        if expected == "READY":
            raise _Reconnect("dispatch before READY")
        # RESUME may replay events before RESUMED. Stay at the last committed
        # sequence if any callback fails, rather than skipping the failed event.
        try:
            interaction = parse_interaction(frame) if self._on_interaction else None
            if interaction is not None:
                await self._on_interaction(interaction)
                self.last_event_at = datetime.now(UTC).isoformat()
            event = parse_dispatch(frame, on_incomplete=self._on_incomplete)
            if event is not None:
                await self._on_event(event)
                self.last_event_at = datetime.now(UTC).isoformat()
        except Exception as error:
            raise _Reconnect(f"event processing failed: {type(error).__name__}") from None
        self._acknowledge(seq)
        return False
