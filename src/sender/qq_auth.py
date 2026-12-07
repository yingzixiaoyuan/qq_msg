import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

import aiohttp

from .config import Settings
from .models import QQAuthPermanentError, QQAuthTransientError

log = logging.getLogger(__name__)
_AUTH_TIMEOUT = aiohttp.ClientTimeout(total=10)
_MAX_JSON_BYTES = 64 * 1024
_CREDENTIAL = re.compile(r"app[ _-]?id|client[ _-]?secret|app[ _-]?secret|credentials?|凭证", re.I)
_INVALID = re.compile(r"\b(?:invalid|incorrect|wrong|mismatch)\b|无效|错误|不匹配|不存在", re.I)
_DENIED = re.compile(r"\b(?:permission[ _-]+denied|forbidden|app[ _-]+disabled)\b|无权限|权限不足|已封禁|已禁用", re.I)


async def read_json_object(response: aiohttp.ClientResponse, *, allow_empty: bool = False) -> dict[str, Any] | None:
    # A normal EOF is different from a network-truncated body (ClientPayloadError).
    try:
        await response.content.readexactly(_MAX_JSON_BYTES + 1)
    except asyncio.IncompleteReadError as end:
        if allow_empty and not end.partial.strip():
            return {}
        try:
            value = json.loads(end.partial)
        except (ValueError, RecursionError):
            return None
        return value if isinstance(value, dict) else None
    return None  # Above the size limit; do not use a fragment as a result.


def _credential_rejection(status: int, body: dict[str, Any]) -> bool:
    if status not in {400, 401, 403}:
        return False
    evidence = " ".join(
        value
        for key in ("message", "err_msg", "errmsg", "error", "code")
        if isinstance(value := body.get(key), str)
    )
    return bool(_DENIED.search(evidence) or (_CREDENTIAL.search(evidence) and _INVALID.search(evidence)))


class QQAuth:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        settings: Settings,
        *,
        register_token: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session = session
        self._settings = settings
        self._register_token = register_token
        self._clock = clock
        self._lock = asyncio.Lock()
        self._token: str | None = None
        self._expires_at = 0.0
        self._refresh_at = 0.0
        self._version = 0

    @property
    def version(self) -> int:
        return self._version

    @property
    def refresh_in(self) -> float:
        return max(0.0, self._refresh_at - self._clock())

    async def get_token(self, failed_token: str | None = None) -> str:
        if failed_token is None and self._token and self._clock() < self._refresh_at:
            return self._token
        async with self._lock:
            if self._token and (
                (failed_token is None and self._clock() < self._refresh_at)
                or (failed_token is not None and self._token != failed_token and self._clock() < self._expires_at)
            ):
                return self._token

            issued_not_after = self._clock()
            token, ttl = await self._fetch()
            expires_at = issued_not_after + ttl
            if self._clock() >= expires_at:
                raise QQAuthTransientError("token lifetime elapsed during exchange")
            if self._register_token is not None:
                self._register_token(token)
            self._token = token
            self._expires_at = expires_at
            self._refresh_at = expires_at - min(60, max(ttl // 2, 1))
            self._version += 1
            log.info("QQ token version=%d expires_in=%ds", self.version, ttl)
            return token

    async def refresh_when_due(self) -> None:
        backoff = 1.0
        while True:
            await asyncio.sleep(max(0.1, self.refresh_in))
            if self.refresh_in > 0:
                continue  # Another caller renewed during the wait.
            previous_version = self.version
            try:
                await self.get_token()
            except QQAuthTransientError as error:
                log.warning("QQ token refresh retry in %.0fs: %s", backoff, error)
                await asyncio.sleep(backoff)
                backoff = min(30, backoff * 2)
            else:
                if self.version > previous_version:
                    return

    async def _fetch(self) -> tuple[str, int]:
        try:
            async with self._session.post(
                f"{self._settings.qq_api_base_url}/app/getAppAccessToken",
                json={"appId": self._settings.qq_app_id, "clientSecret": self._settings.qq_app_secret},
                timeout=_AUTH_TIMEOUT,
                allow_redirects=False,
            ) as response:
                status = response.status
                body = await read_json_object(response) or {}
        except (aiohttp.ClientError, TimeoutError) as error:
            raise QQAuthTransientError(f"token exchange: {type(error).__name__}") from None

        if _credential_rejection(status, body):
            raise QQAuthPermanentError(f"QQ rejected token exchange (HTTP {status})")
        if status != 200:
            raise QQAuthTransientError(f"token exchange HTTP {status}")

        token = body.get("access_token")
        ttl = body.get("expires_in")
        if isinstance(ttl, str) and re.fullmatch(r"[0-9]{1,10}", ttl):
            ttl = int(ttl)
        if not (
            isinstance(token, str)
            and re.fullmatch(r"[!-~]+", token)
            and type(ttl) is int
            and 0 < ttl <= 2**31 - 1
        ):
            raise QQAuthTransientError("invalid token response")
        return token, ttl
