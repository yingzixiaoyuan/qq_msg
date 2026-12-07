import asyncio
import fcntl
import logging
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Event

from aiohttp import ClientSession, web

from .commands import BindCommand, CommandRouter, HelpCommand, PingCommand
from .config import Settings
from .delivery import Delivery, maintain
from .http_api import create_http
from .logging_setup import service_log
from .models import ConfigError, QQAuthPermanentError, QQEvent, QQInteraction, TargetType
from .qq_api import QQApi
from .qq_auth import QQAuth
from .qq_gateway import QQGateway, qq_client_session
from .storage import Repository, Storage
from .targets import target_fingerprint, validate_fingerprint

log = logging.getLogger(__name__)
_SHUTDOWN_TIMEOUT = 15.0
_DB_CLOSE_RESERVE = 2.0


@dataclass(frozen=True, slots=True)
class ServiceOptions:
    targets: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        for target in self.targets:
            validate_fingerprint(target)

    def allows(self, settings: Settings, scene: TargetType, openid: str) -> bool:
        return not self.targets or target_fingerprint(settings, scene, openid) in self.targets


@contextmanager
def _instance_lock(settings: Settings) -> Iterator[None]:
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        fd = os.open(settings.data_dir / "sender.lock", flags, 0o600)
    except (OSError, ValueError):
        raise ConfigError("无法创建或写入 SENDER_DATA_DIR") from None
    with os.fdopen(fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock.truncate(0)
            lock.write(f"{os.getpid()}\n")
            lock.flush()
        except BlockingIOError:
            raise ConfigError("同一数据目录已有 Sender 实例运行") from None
        except OSError:
            raise ConfigError("无法写入 Sender 单实例锁") from None
        yield


async def run_service(
    settings: Settings, options: ServiceOptions, *, stop: asyncio.Event,
    register_token: Callable[[str], None] | None = None,
) -> bool:
    stopping = Event()
    with _instance_lock(settings), service_log(settings):
        try:
            async with Storage(settings, stopping) as storage, qq_client_session() as session:
                return await _run(settings, options, stop, stopping, storage, session, register_token)
        except sqlite3.Error as error:
            log.error("SQLite 服务错误：%s", type(error).__name__)
            return False


async def _run(
    settings: Settings, options: ServiceOptions, stop: asyncio.Event, stopping: Event,
    storage: Storage, session: ClientSession, register_token: Callable[[str], None] | None,
) -> bool:
    router = CommandRouter((PingCommand(), HelpCommand(), BindCommand()))
    auth = QQAuth(session, settings, register_token=register_token)
    api = QQApi(session, settings, auth)

    def allows(scene: TargetType, openid: str) -> bool:
        return options.allows(settings, scene, openid)

    async def on_event(event: QQEvent) -> None:
        if not stop.is_set() and allows(event.target_type, event.openid):
            now = datetime.now(UTC)
            await storage.call(Repository.receive, event, router.create_reply(event, now), now)

    async def on_interaction(event: QQInteraction) -> None:
        if stop.is_set():
            return
        inserted = await storage.call(Repository.receive_interaction, event, datetime.now(UTC))
        if inserted:
            status = await api.acknowledge_interaction(
                event.id, code=0 if allows(event.target_type, event.target_openid) else 4,
            )
            await storage.call(Repository.finish_interaction, event.id, status)

    gateway = QQGateway(session, auth, api, on_event, on_interaction=on_interaction)
    delivery = Delivery(settings, storage, gateway, api, stop, allows=allows)

    async def refresh_tokens() -> None:
        await gateway.ready.wait()
        try:
            while not stop.is_set():
                await auth.refresh_when_due()
        except QQAuthPermanentError as error:
            log.error("QQ token refresh stopped: %s", error)

    drain_timeout = _SHUTDOWN_TIMEOUT - _DB_CLOSE_RESERVE
    runner = web.AppRunner(create_http(settings.local, storage, gateway, stop, allows=allows), access_log=None,
                           shutdown_timeout=drain_timeout / 2 - 0.5, handler_cancellation=True)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", settings.local.port)
    try:
        await site.start()
    except OSError:
        await runner.cleanup()
        raise ConfigError("无法监听本地 HTTP 端口，请检查 SENDER_PORT 是否被占用") from None

    async def wait_for_stop() -> None:
        await stop.wait()
        stopping.set()

    log.info("Local API listening on 127.0.0.1:%s", settings.local.port)
    log.info("QQ gateway state=%s", gateway.state)
    gateway_task = asyncio.create_task(gateway.run())
    delivery_task = asyncio.create_task(delivery.run())
    maintenance = asyncio.create_task(maintain(storage))
    refresh = asyncio.create_task(refresh_tokens())
    jobs = (gateway_task, delivery_task, maintenance, refresh)
    signal = asyncio.create_task(wait_for_stop())
    try:
        done, _ = await asyncio.wait((*jobs, signal), return_when=asyncio.FIRST_COMPLETED)
        for job in jobs:
            if job in done:
                job.result()
        return stop.is_set()
    finally:
        stop.set()
        stopping.set()
        gateway_task.cancel()
        maintenance.cancel()
        refresh.cancel()
        await site.stop()
        http_cleanup = asyncio.create_task(runner.cleanup())
        # Share one window across HTTP draining and the in-flight delivery.
        tasks = (*jobs, signal, http_cleanup)
        _, pending = await asyncio.wait(tasks, timeout=drain_timeout)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
