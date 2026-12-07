import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from .commands import CommandReply, CommandRouter, HelpCommand, PingCommand
from .config import Settings
from .models import QQEvent, REPLY_TTL, SendOutcome, TargetType
from .qq_api import QQApi
from .qq_auth import QQAuth
from .qq_gateway import QQGateway, qq_client_session
from .targets import target_fingerprint, validate_fingerprint

log = logging.getLogger(__name__)
_COOLDOWN_SECONDS = 30


@dataclass(frozen=True, slots=True)
class ServiceOptions:
    targets: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        for target in self.targets:
            validate_fingerprint(target)


class _ReplyInbox:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[CommandReply] = asyncio.Queue(maxsize=100)
        self._seen: OrderedDict[tuple[TargetType, str, str, str], float] = OrderedDict()
        self._cooldowns: OrderedDict[tuple[TargetType, str], float] = OrderedDict()

    def offer(self, reply: CommandReply, *, clock: float) -> None:
        for records in (self._seen, self._cooldowns):
            while records and next(iter(records.values())) <= clock:
                records.popitem(last=False)

        event = reply.event
        assert event.msg_id is not None
        target = event.target_type, event.openid
        key = (*target, event.event_type, event.msg_id)
        if key in self._seen:
            return
        # Keep the ID until the latest possible local deadline for this arrival.
        self._seen[key] = clock + REPLY_TTL.total_seconds()
        if target in self._cooldowns:
            return
        try:
            self.queue.put_nowait(reply)
        except asyncio.QueueFull:
            log.warning("QQ command ignored: reply queue full")
        else:
            self._cooldowns[target] = clock + _COOLDOWN_SECONDS


async def _send_replies(gateway: QQGateway, api: QQApi, inbox: _ReplyInbox) -> None:
    while True:
        reply = await inbox.queue.get()
        scene = reply.event.target_type
        try:
            await gateway.ready.wait()
            try:
                result = await api.reply_to(reply.event, reply.content, expires_at=reply.expires_at)
            except asyncio.CancelledError:
                log.warning("QQ command reply interrupted scene=%s outcome=%s", scene, SendOutcome.UNKNOWN)
                raise
            except Exception as error:
                log.error("QQ command reply failed scene=%s outcome=%s error=%s", scene, SendOutcome.UNKNOWN, type(error).__name__)
                continue
            level = logging.INFO if result.outcome is SendOutcome.SENT else logging.WARNING
            log.log(level, "QQ command reply scene=%s outcome=%s http_status=%s err_code=%s",
                    scene, result.outcome, result.http_status, result.err_code)
        finally:
            inbox.queue.task_done()


async def run_service(
    settings: Settings, options: ServiceOptions, *, stop: asyncio.Event,
    register_token: Callable[[str], None] | None = None,
) -> bool:
    router = CommandRouter((PingCommand(), HelpCommand()))
    inbox = _ReplyInbox()
    loop = asyncio.get_running_loop()

    async def on_event(event: QQEvent) -> None:
        if stop.is_set():
            return
        if options.targets and target_fingerprint(settings, event.target_type, event.openid) not in options.targets:
            return
        reply = router.create_reply(event, datetime.now(UTC))
        if reply is not None:
            inbox.offer(reply, clock=loop.time())

    async with qq_client_session() as session:
        auth = QQAuth(session, settings, register_token=register_token)
        api = QQApi(session, settings, auth)
        gateway = QQGateway(session, auth, api, on_event)
        log.info("QQ gateway state=%s", gateway.state)
        gateway_task = asyncio.create_task(gateway.run())
        worker = asyncio.create_task(_send_replies(gateway, api, inbox))
        signal_task = asyncio.create_task(stop.wait())
        tasks = (gateway_task, worker, signal_task)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in (gateway_task, worker):
                if task in done:
                    task.result()
                    return False
            return True
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
