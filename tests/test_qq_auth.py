import asyncio

import pytest
from aiohttp import web

from sender.models import QQAuthPermanentError, QQAuthTransientError
from sender.qq_auth import QQAuth
from sender.qq_gateway import qq_client_session


async def test_concurrent_401_refreshes_once(serve, qq_mock):
    calls = []

    async def issue(request):
        calls.append(await request.json())
        return web.json_response({"access_token": f"token-{len(calls)}", "expires_in": 7200})

    settings = await serve(qq_mock(token=issue))
    async with qq_client_session() as session:
        auth = QQAuth(session, settings)
        assert len(set(await asyncio.gather(*[auth.get_token() for _ in range(10)]))) == 1
        old = await auth.get_token()
        refreshed = await asyncio.gather(*[auth.get_token(failed_token=old) for _ in range(12)])
        assert set(refreshed) == {"token-2"}
        assert len(calls) == auth.version == 2


@pytest.mark.parametrize("status", [429, 502])
async def test_early_refresh_failure_does_not_replace_cached_token(serve, qq_mock, status):
    calls = 0

    async def issue(_):
        nonlocal calls
        calls += 1
        if calls == 2:
            return web.Response(status=status)
        return web.json_response({"access_token": f"token-{calls}", "expires_in": "7200"})

    settings = await serve(qq_mock(token=issue))
    now = 0.0
    async with qq_client_session() as session:
        auth = QQAuth(session, settings, clock=lambda: now)
        assert await auth.get_token() == "token-1"
        now = 7139
        assert await auth.get_token() == "token-1"
        assert calls == 1
        now = 7140
        with pytest.raises(QQAuthTransientError):
            await auth.get_token()
        assert auth._token == "token-1" and auth._expires_at == 7200 and auth.version == 1
        assert await auth.get_token() == "token-3"
        assert auth.version == 2


@pytest.mark.parametrize(("status", "body", "error"), [
    (400, {"message": "invalid clientSecret: mock-secret"}, QQAuthPermanentError),
    (403, {"message": "应用无权限"}, QQAuthPermanentError),
    (401, {}, QQAuthTransientError),
    (502, {"message": "invalid AppID"}, QQAuthTransientError),
    (200, {"access_token": "valid-looking"}, QQAuthTransientError),
    (200, {"access_token": "evil\nsecret", "expires_in": 3600}, QQAuthTransientError),
])
async def test_error_classification_and_safe_message(serve, qq_mock, status, body, error):
    async def issue(_):
        return web.json_response(body, status=status)

    settings = await serve(qq_mock(token=issue))
    async with qq_client_session() as session:
        with pytest.raises(error) as result:
            await QQAuth(session, settings).get_token()
    assert "mock-secret" not in str(result.value)
