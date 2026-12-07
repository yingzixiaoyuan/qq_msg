import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

from .config import Settings
from .models import MessageMode, SendOutcome, SendResult, TargetType
from .qq_api import QQApi
from .qq_gateway import QQGateway
from .storage import Repository, Storage

log = logging.getLogger(__name__)
_PERMISSION_CODES = {40034105, 40054004, 40054013, 40034101, 40054003, 40054002, 40054016}


def retry_delay(result: SendResult, attempts: int) -> int | None:
    if result.outcome in (SendOutcome.FAILED_RATE_LIMIT, SendOutcome.FAILED_DAILY_QUOTA):
        if result.retry_after_sec is not None:
            return max(1, result.retry_after_sec)
        return 60 if result.outcome is SendOutcome.FAILED_RATE_LIMIT else None
    if result.outcome is SendOutcome.FAILED_RETRYABLE_PRE_SEND and attempts < 3:
        return (5, 15)[attempts - 1]
    return None


def disposition(task: dict, result: SendResult, now: datetime, delay: int | None):
    outcome = result.outcome
    if outcome is SendOutcome.SENT and result.qq_msg_id:
        return "sent", None, None
    if outcome in (SendOutcome.UNKNOWN, SendOutcome.SENT):
        return "unknown", "unknown", None
    if outcome is SendOutcome.EXPIRED:
        return "expired", "expired", None
    category = {
        SendOutcome.FAILED_AUTH: "auth",
        SendOutcome.FAILED_RETRYABLE_PRE_SEND: "network",
        SendOutcome.FAILED_DAILY_QUOTA: "daily_quota",
        SendOutcome.FAILED_RATE_LIMIT: "rate_limit",
        SendOutcome.FAILED_PERMANENT: "permission" if result.err_code in _PERMISSION_CODES
        or result.http_status == 403 else "permanent",
    }[outcome]
    remaining = (datetime.fromisoformat(task["expires_at"]) - now).total_seconds()
    if outcome is SendOutcome.FAILED_DAILY_QUOTA and delay is None:
        return "expired", category, None
    if delay is not None and task["attempts"] < 3:
        if delay >= remaining:
            return "expired", category, None
        return "retry_wait", category, now + timedelta(seconds=delay)
    return "failed", category, None


class Delivery:
    def __init__(self, settings: Settings, storage: Storage, gateway: QQGateway, api: QQApi,
                 stop: asyncio.Event, *, allows) -> None:
        self.settings = settings
        self.storage = storage
        self.gateway = gateway
        self.api = api
        self.stop = stop
        self.allows = allows
        self._proactive_after = 0.0
        self._rate_after = 0.0
        self._blocked: dict[tuple[str, str], float] = {}

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while not self.stop.is_set():
            clock = loop.time()
            self._blocked = {key: until for key, until in self._blocked.items() if until > clock}
            task = await self.storage.call(Repository.claim, datetime.now(UTC), clock, self.gateway.ready.is_set(),
                                           self._blocked, self._proactive_after, self._rate_after, self.allows)
            if task is None:
                try:
                    await asyncio.wait_for(self.stop.wait(), timeout=0.25)
                except TimeoutError:
                    pass
                continue
            if self.stop.is_set() or not self.gateway.ready.is_set():
                await self.storage.call(Repository.release_before_send, task)
                continue
            await self._send(task)

    async def _send(self, task: dict) -> None:
        clock = asyncio.get_running_loop().time
        key = (task["mode"], task["target_id"])
        if task["mode"] == MessageMode.PROACTIVE:
            started = clock()
            self._proactive_after = started + self.settings.global_send_interval_sec
            self._blocked[key] = started + self.settings.target_send_interval_sec
        try:
            result = await self.api.send_message(
                TargetType(task["target_type"]), task["target_openid"],
                json.loads(task["payload_json"]) if task.get("payload_json") else task["content"],
                mode=MessageMode(task["mode"]), source_msg_id=task["source_msg_id"],
                expires_at=datetime.fromisoformat(task["expires_at"]),
            )
        except Exception as error:
            log.error("Send task %s failed: %s", task["id"], type(error).__name__)
            result = SendResult(SendOutcome.UNKNOWN)
        delay = retry_delay(result, task["attempts"])
        if result.outcome is SendOutcome.FAILED_RATE_LIMIT and delay is not None:
            rate_until = clock() + delay
            if result.rate_limit_scope == "bot":
                self._rate_after = max(self._rate_after, rate_until)
            else:
                for mode in MessageMode:
                    blocked_key = (mode, task["target_id"])
                    self._blocked[blocked_key] = max(self._blocked.get(blocked_key, 0), rate_until)
        now = datetime.now(UTC)
        status, category, retry_at = disposition(task, result, now, delay)
        await self.storage.call(Repository.finish, task, result, now, status, category, retry_at)
        log.log(logging.INFO if status == "sent" else logging.WARNING,
                "Send task=%s mode=%s scene=%s outcome=%s status=%s http_status=%s err_code=%s",
                task["id"], task["mode"], task["target_type"], result.outcome, status,
                result.http_status, result.err_code)


async def maintain(storage: Storage) -> None:
    ticks = 0
    while True:
        await asyncio.sleep(1)
        ticks += 1
        operation = Repository.cleanup if ticks % 3600 == 0 else Repository.expire
        await storage.call(operation, datetime.now(UTC))
