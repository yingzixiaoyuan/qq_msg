import asyncio
import json
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .config import Settings
from .models import ConfigError, MessageMode, QQAuthPermanentError, QQAuthTransientError, QQEvent, SendOutcome, SendResult
from .qq_api import QQApi
from .qq_auth import QQAuth
from .qq_events import IncompleteDispatch
from .qq_gateway import QQGateway, qq_client_session
from .targets import target_fingerprint, validate_fingerprint

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProbeOptions:
    duration: float = 120
    confirm_live: bool = False
    target: str | None = None
    mode: MessageMode | None = None
    reconnect_once: bool = False
    watch_token: bool = False

    def validate(self, settings: Settings) -> None:
        if not 0 < self.duration <= 86400:
            raise ConfigError("--duration 必须在 1 至 86400 秒之间")
        if self.target is not None:
            validate_fingerprint(self.target)
        if self.mode is not None and not self.target:
            raise ConfigError("--send 必须同时指定测试会话的 --target")
        if sum((self.mode is not None, self.reconnect_once, self.watch_token)) > 1:
            raise ConfigError("--send、--reconnect-once、--watch-token 不能同时使用")
        if not settings.mock and not self.confirm_live:
            raise ConfigError("非本地模拟地址需要 --confirm-live；请先确认测试对象与授权")


def _emit_json(record: dict[str, Any]) -> None:
    print(json.dumps(record, ensure_ascii=False, separators=(",", ":")), flush=True)


async def _check_resume(gateway: QQGateway) -> bool:
    await gateway.ready.wait()
    if gateway.acked_seq is None:
        log.error("QQ Resume probe requires a dispatch sequence; none was received")
        return False
    gateway.request_reconnect()
    await gateway.resumed.wait()
    return True


async def _watch_refresh(gateway: QQGateway, auth: QQAuth) -> bool:
    await gateway.ready.wait()
    backoff = 1.0
    while True:
        await asyncio.sleep(max(0.1, auth.refresh_in))
        if auth.refresh_in > 0:
            # Discovery may have refreshed the cache during reconnect. Wait
            # for this token's actual refresh window instead of counting that.
            continue
        previous_version = auth.version
        try:
            await auth.get_token()
        except QQAuthPermanentError as error:
            log.error("QQ token refresh stopped: %s", error)
            return False
        except QQAuthTransientError as error:
            log.warning("QQ token refresh retry in %.0fs: %s", backoff, error)
            await asyncio.sleep(backoff)
            backoff = min(30, backoff * 2)
        else:
            if auth.version > previous_version:
                return True


async def run_probe(
    settings: Settings,
    options: ProbeOptions,
    *,
    stop: asyncio.Event | None = None,
    emit: Callable[[dict[str, Any]], None] = _emit_json,
    register_token: Callable[[str], None] | None = None,
) -> bool:
    options.validate(settings)
    stopped = asyncio.Event() if stop is None else stop
    loop = asyncio.get_running_loop()
    deadline = loop.time() + options.duration
    marker = f"/ping {secrets.token_hex(6)}"
    result: asyncio.Future[SendResult] = loop.create_future()
    send_task: asyncio.Task[None] | None = None
    sample_count = 0
    mode = options.mode

    async with qq_client_session() as session:
        auth = QQAuth(session, settings, register_token=register_token)
        api = QQApi(session, settings, auth)

        async def send_once(event: QQEvent, mode: MessageMode, expires_at: datetime) -> None:
            try:
                if mode is MessageMode.REPLY:
                    outcome = await api.reply_to(event, "pong", expires_at=expires_at)
                else:
                    outcome = await api.send_message(
                        event.target_type, event.openid, "[Sender M1] 主动通知测试", mode=mode,
                    )
            except Exception as error:
                log.error("unexpected QQ send error: %s", type(error).__name__)
                outcome = SendResult(SendOutcome.UNKNOWN)
            result.set_result(outcome)

        def emit_sample(
            event_type: str, target: str | None, field_types: dict[str, str], *,
            complete: bool, matched: bool = False, text_message: bool = False, timestamp_valid: bool = False,
        ) -> None:
            nonlocal sample_count
            sample_count += 1
            emit({
                "event": "qq_sample", "event_type": event_type, "target": target,
                "field_types": field_types, "complete": complete, "marker_matched": matched,
                "text_message": text_message, "timestamp_valid": timestamp_valid,
            })

        def on_incomplete(sample: IncompleteDispatch) -> None:
            if options.reconnect_once or options.target is None or sample.openid is None:
                return
            target = target_fingerprint(settings, sample.target_type, sample.openid)
            if target == options.target:
                emit_sample(sample.event_type, target, sample.field_types, complete=False)

        async def on_event(event: QQEvent) -> None:
            nonlocal send_task
            if options.reconnect_once:
                return
            matched = (event.content or "").strip() == marker
            # Before a test chat has been selected, only sample a message whose
            # author has opted in by entering this run's challenge.
            if options.target is None and not matched:
                return
            target = target_fingerprint(settings, event.target_type, event.openid)
            if options.target is not None and target != options.target:
                return
            now = datetime.now(UTC)
            expires_at = event.reply_deadline(now)
            valid_text = event.message_type == 0 and expires_at is not None and expires_at > now
            emit_sample(
                event.event_type, target, event.field_types, complete=True, matched=matched,
                text_message=event.message_type == 0, timestamp_valid=event.timestamp is not None,
            )
            if (
                mode is not None and send_task is None and valid_text and matched
                and gateway.ready.is_set() and not stopped.is_set() and loop.time() < deadline
            ):
                # Set the one-shot gate before yielding. Duplicates will not create a send.
                send_task = asyncio.create_task(send_once(event, mode, expires_at))

        gateway = QQGateway(session, auth, api, on_event, on_incomplete=on_incomplete)

        async def announce_ready() -> None:
            await gateway.ready.wait()
            if not options.reconnect_once and not stopped.is_set():
                emit({"event": "probe_ready", "target": options.target, "mode": mode or "observe", "marker": marker})

        check = None
        if options.reconnect_once:
            check = asyncio.create_task(_check_resume(gateway))
        elif options.watch_token:
            check = asyncio.create_task(_watch_refresh(gateway, auth))
        gateway_task = asyncio.create_task(gateway.run())
        signal_task = asyncio.create_task(stopped.wait())
        ready_task = asyncio.create_task(announce_ready())
        waiters = {gateway_task, signal_task, check or (result if mode is not None else signal_task)}
        try:
            done, _ = await asyncio.wait(waiters, timeout=options.duration, return_when=asyncio.FIRST_COMPLETED)
            if gateway_task in done:
                gateway_task.result()
                ok = False
            elif check is not None:
                ok = check in done and check.result()
            elif mode is not None:
                ok = result.done() and result.result().outcome is SendOutcome.SENT
            else:
                ok = gateway.ever_ready
        finally:
            tasks = [task for task in (gateway_task, signal_task, ready_task, check, send_task) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        if send_task is not None:
            outcome = result.result() if result.done() else SendResult(SendOutcome.UNKNOWN)
            emit({
                "event": "send_result", "target": options.target, "mode": mode,
                "outcome": outcome.outcome, "http_status": outcome.http_status, "err_code": outcome.err_code,
                "qq_msg_id_present": bool(outcome.qq_msg_id), "trace_id_present": bool(outcome.trace_id),
                "retry_after_sec": outcome.retry_after_sec,
            })
        emit({
            "event": "probe_summary", "ok": ok, "ready_seen": gateway.ever_ready,
            "heartbeat_acks": gateway.heartbeat_acks, "resumed_seen": gateway.resumed.is_set(),
            "token_versions": auth.version, "samples": sample_count, "send_attempted": send_task is not None,
        })
        return ok
