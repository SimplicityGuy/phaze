"""The shared operator password (phaze-64ozp): login, logout, the attempt limit, expiry, Valkey down.

Every test drives the REAL app (``create_app()``) with a login state built for a test-only password
against this seat's own Valkey (``PHAZE_REDIS_URL``), so the attempt counter, the session keys and
their expiry are Valkey's, not a fake's. The route-by-route inventory is
``tests/shared/core/test_login_route_inventory.py``.
"""

from __future__ import annotations

import asyncio
import gc
import hashlib
import hmac
import html
import os
from pathlib import Path
import re
import socket
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
import pytest
from redis._parsers.base import BaseParser  # redis-py's own reply parser: the real consumer of Valkey's error text
import redis.asyncio as redis_async
from sse_starlette.sse import EventSourceResponse
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect
from structlog.testing import capture_logs

from phaze import cli
from phaze.config_control import ControlSettings
from phaze.main import create_app, lifespan
from phaze.web import login as login_module
from phaze.web.login import (
    ATTEMPT_WINDOW_SEC,
    DEVICE_COOKIE,
    MAX_ATTEMPTS,
    SESSION_COOKIE,
    SESSION_LIFETIME_SEC,
    LoginMiddleware,
    LoginState,
    build_login_state,
    is_login_exempt,
    require_login_configured,
    safe_next,
)


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


REDIS_URL = os.environ.get("PHAZE_REDIS_URL", "redis://localhost:6380/0")
# Test-only values. Never a real password.
PASSWORD = "test-only-operator-password"
OTHER_PASSWORD = "test-only-second-password"
GUESS_NOT_THE_PASSWORD = "not-the-password"
GUESS_WRONG = "wrong"
GUESS_WRONG_BUT_SECRET_GUESS = "wrong-but-secret-guess"
GUESS_WRONG_GUESS = "wrong-guess"
SAME_ORIGIN = {"Origin": "http://test"}
_REPO = Path(__file__).resolve().parents[3]


def _settings(password: str | None = PASSWORD, *, env: str = "dev", redis_url: str = REDIS_URL) -> SimpleNamespace:
    # model_fields_set says PHAZE_CONTROL_ENV was given, as an explicit setting is (see login_env).
    return SimpleNamespace(
        operator_password=SecretStr(password) if password else None, control_env=env, redis_url=redis_url, model_fields_set={"control_env"}
    )


async def _sweep_login_keys() -> None:
    client = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        keys = [key async for key in client.scan_iter(match="phaze:login:*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


def _client(app: FastAPI, *, base_url: str = "http://test", client_addr: tuple[str, int] = ("127.0.0.1", 50000)) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=client_addr), base_url=base_url, headers=SAME_ORIGIN)


@pytest.fixture
async def login_app() -> AsyncIterator[FastAPI]:
    await _sweep_login_keys()
    app = create_app()
    app.state.login = build_login_state(_settings())
    try:
        yield app
    finally:
        await app.state.login.aclose()
        await _sweep_login_keys()


async def _log_in(client: AsyncClient, password: str = PASSWORD, **extra: str) -> Any:
    return await client.post("/login", data={"password": password, **extra})


def _set_cookie(response: Any, name: str) -> str:
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(f"{name}="):
            return str(header)
    raise AssertionError(f"no Set-Cookie for {name}: {response.headers.get_list('set-cookie')}")


# --------------------------------------------------------------------------------------------------
# Exempt paths and the next= target (pure functions)
# --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/health",
        "/login",
        "/login/status",
        "/static/css/app.css",
        "/static/vendor/fonts/fonts.css",
        "/api/internal/agent/heartbeat",
        "/api/internal/deployments",
    ],
)
def test_listed_paths_are_exempt(path: str) -> None:
    assert is_login_exempt(path)


@pytest.mark.parametrize(
    "path",
    [
        "/api/internal/agentX",
        "/api/internal/agent",
        "/api/internal/agentX/heartbeat",
        "/api/internal/deploymentsX",
        "/api/internal/deployments/x",
        "/staticx/app.css",
        "/static",
        "/health/",
        "/HEALTH",
        "/login/",
        "/login/statusx",
        "/loginx",
        "//health",
        "//static/app.css",
        "/static//app.css",
        "/static/../s/apply",
        "/api/internal/agent/../../s/apply",
        "/api/internal/agent/./x",
        "/static/..",
        "/static\\..\\s\\apply",
        "/",
        "/s/apply",
        "/saq/",
        "/docs",
        "/openapi.json",
    ],
)
def test_other_spellings_are_not_exempt(path: str) -> None:
    assert not is_login_exempt(path)


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/s/apply", "/s/apply"),
        ("/s/files?q=a%20b&page=2", "/s/files?q=a%20b&page=2"),
        ("/", "/"),
        ("//evil.example", "/"),
        ("//evil.example/s/apply", "/"),
        ("/\\evil.example", "/"),
        ("\\\\evil.example", "/"),
        ("https://evil.example/", "/"),
        ("http:/evil.example", "/"),
        ("javascript:alert(1)", "/"),
        ("evil.example", "/"),
        ("/%2Fevil.example", "/"),
        ("/%2f%2fevil.example", "/"),
        ("/%5Cevil.example", "/"),
        ("/s/apply\r\nSet-Cookie: x=1", "/"),
        ("/s/apply\x00", "/"),
        ("/s/\tapply", "/"),
        ("/s/apply\x7f", "/"),
        ("", "/"),
        (None, "/"),
        ("/" + "a" * 3000, "/"),
    ],
)
def test_safe_next_keeps_only_same_site_paths(target: str | None, expected: str) -> None:
    assert safe_next(target) == expected


# --------------------------------------------------------------------------------------------------
# Logging in and out
# --------------------------------------------------------------------------------------------------


async def test_without_a_session_a_page_goes_to_the_login_page_and_comes_back(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        first = await client.get("/openapi.json?x=1", headers={"accept": "text/html"})
        assert first.status_code == 303
        assert first.headers["location"] == "/login?next=/openapi.json%3Fx%3D1"

        page = await client.get(first.headers["location"])
        assert page.status_code == 200
        assert 'autocomplete="current-password"' in page.text
        assert 'value="/openapi.json?x=1"' in page.text
        assert page.headers["cache-control"] == "no-store"

        logged_in = await _log_in(client, next="/openapi.json?x=1")
        assert logged_in.status_code == 303
        assert logged_in.headers["location"] == "/openapi.json?x=1"
        assert (await client.get("/openapi.json")).status_code == 200


async def test_the_wrong_password_is_refused_and_starts_no_session(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        response = await _log_in(client, password=GUESS_NOT_THE_PASSWORD)
        assert response.status_code == 401
        assert "That password is not right." in response.text
        assert SESSION_COOKIE not in response.headers.get("set-cookie", "")
        assert (await client.get("/openapi.json")).status_code == 401
        json_response = await client.post("/login", json={"password": "not-the-password"})
        assert json_response.status_code == 401
        assert json_response.json() == {"detail": "That password is not right."}


async def test_a_script_logs_in_with_json_and_no_origin(login_app: FastAPI) -> None:
    """The documented script path: JSON body, no Origin (curl sends none), then the cookie jar."""
    async with AsyncClient(transport=ASGITransport(app=login_app), base_url="http://test") as client:
        response = await client.post("/login", json={"password": PASSWORD})
        assert response.status_code == 204
        assert (await client.get("/openapi.json")).status_code == 200
        # A form login with no browser evidence is still refused by the same-origin check.
        form = await client.post("/login", data={"password": PASSWORD})
        assert form.status_code == 403


async def test_the_session_cookie_is_httponly_strict_and_secure_on_https(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        plain = _set_cookie(await _log_in(client), SESSION_COOKIE)
    assert "HttpOnly" in plain
    assert "SameSite=strict" in plain
    assert f"Max-Age={SESSION_LIFETIME_SEC}" in plain
    assert "Path=/" in plain
    assert "Secure" not in plain
    async with AsyncClient(transport=ASGITransport(app=login_app), base_url="https://test", headers={"Origin": "https://test"}) as client:
        secure = await _log_in(client)
    assert "Secure" in _set_cookie(secure, SESSION_COOKIE)
    assert "Secure" in _set_cookie(secure, DEVICE_COOKIE)


async def test_every_login_gets_a_new_session_id_and_ends_the_old_one(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        await _log_in(client)
        first = client.cookies[SESSION_COOKIE]
        await _log_in(client)
        second = client.cookies[SESSION_COOKIE]
    assert first != second
    async with _client(login_app) as replay:
        replay.cookies.set(SESSION_COOKIE, first)
        assert (await replay.get("/openapi.json")).status_code == 401


async def test_a_session_id_set_before_login_is_never_adopted(login_app: FastAPI) -> None:
    """Session fixation: a cookie planted before the login is not the one the login hands out."""
    async with _client(login_app) as client:
        client.cookies.set(SESSION_COOKIE, "planted-by-someone-else")
        response = await _log_in(client)
    issued = _set_cookie(response, SESSION_COOKIE)
    assert issued.startswith(f"{SESSION_COOKIE}=")
    assert "planted-by-someone-else" not in issued


async def test_logout_ends_the_session_and_is_under_the_origin_check(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        await _log_in(client)
        token = client.cookies[SESSION_COOKIE]
        cross_site = await client.post("/logout", headers={"Origin": "http://evil.example"})
        assert cross_site.status_code == 403
        assert (await client.get("/openapi.json")).status_code == 200
        response = await client.post("/logout")
        assert response.status_code == 303
        assert response.headers["location"] == "/login?reason=logged_out"
        assert "You are logged out." in (await client.get(response.headers["location"])).text
    async with _client(login_app) as replay:
        replay.cookies.set(SESSION_COOKIE, token)
        assert (await replay.get("/openapi.json")).status_code == 401


async def test_logout_everywhere_ends_every_session(login_app: FastAPI) -> None:
    async with _client(login_app) as laptop, _client(login_app, client_addr=("10.0.0.7", 1)) as phone:
        await _log_in(laptop)
        await _log_in(phone)
        assert (await phone.get("/openapi.json")).status_code == 200
        response = await laptop.post("/logout", data={"everywhere": "1"})
        assert response.headers["location"] == "/login?reason=logged_out_everywhere"
        assert (await phone.get("/openapi.json")).status_code == 401
        assert (await laptop.get("/openapi.json")).status_code == 401


async def test_a_password_change_ends_every_session_and_every_known_device(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        await _log_in(client)
        session, device = client.cookies[SESSION_COOKIE], client.cookies[DEVICE_COOKIE]
    await login_app.state.login.aclose()
    login_app.state.login = build_login_state(_settings(OTHER_PASSWORD))
    async with _client(login_app) as client:
        client.cookies.set(SESSION_COOKIE, session)
        assert (await client.get("/openapi.json")).status_code == 401
        assert not await login_app.state.login.store.device_known(device)
        assert (await _log_in(client)).status_code == 401
        assert (await _log_in(client, password=OTHER_PASSWORD)).status_code == 303
    # The names keep their shape: no password-dependent part, only the HMAC changes.
    names = await _login_names()
    assert names, names
    assert all(re.fullmatch(r"phaze:login:(salt|(session|device):[0-9a-f]{64}|attempts:.+)", name) for name in names), names


async def test_the_session_lasts_a_fixed_seven_days_that_use_does_not_extend(login_app: FastAPI) -> None:
    store = login_app.state.login.store
    async with _client(login_app) as client:
        await _log_in(client)
        key = await store._session_key(client.cookies[SESSION_COOKIE])
        ttl_before = await store.redis.ttl(key)
        assert SESSION_LIFETIME_SEC - 60 <= ttl_before <= SESSION_LIFETIME_SEC
        await store.redis.expire(key, 1000)
        for _ in range(3):
            assert (await client.get("/openapi.json")).status_code == 200
        assert await store.redis.ttl(key) <= 1000


async def test_login_status_says_only_yes_or_no(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        no = await client.get("/login/status")
        assert no.status_code == 200
        assert no.json() == {"logged_in": False}
        await _log_in(client)
        yes = await client.get("/login/status")
        assert yes.json() == {"logged_in": True}
        assert yes.headers["cache-control"] == "no-store"


async def test_an_open_redirect_through_next_is_refused(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        page = await client.get("/login", params={"next": "//evil.example/x"})
        assert 'name="next" value="/"' in page.text
        for target in ("//evil.example", "/\\evil.example", "https://evil.example", "/%2F%2Fevil.example", "/x\r\nLocation: //evil.example"):
            await _sweep_login_keys()
            response = await _log_in(client, next=target)
            assert response.status_code == 303
            assert response.headers["location"] == "/", target


async def test_an_absurd_body_is_refused_before_any_password_check(login_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    checks: list[str] = []
    monkeypatch.setattr(login_app.state.login.verifier.__class__, "matches", lambda _self, attempt: checks.append(attempt) or False)
    async with _client(login_app) as client:
        assert (await client.post("/login", json={"password": "x" * 2000})).status_code == 422
        assert (await client.post("/login", json=["not", "an", "object"])).status_code == 422
        assert (await client.post("/login", content=b"a" * 20000, headers={"content-type": "application/json"})).status_code == 422
        assert (await client.post("/login", json={"password": 12345})).status_code == 422
        assert (await client.post("/login", data={f"field{n}": "x" for n in range(20)})).status_code == 422
    assert checks == []


# --------------------------------------------------------------------------------------------------
# The attempt limit
# --------------------------------------------------------------------------------------------------


def _count_checks(state: LoginState, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real = type(state.verifier).matches

    def _counting(self: Any, attempt: str) -> bool:
        seen.append(attempt)
        return real(self, attempt)

    monkeypatch.setattr(type(state.verifier), "matches", _counting)
    return seen


async def test_the_sixth_try_is_refused_without_running_scrypt_even_with_the_right_password(
    login_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks = _count_checks(login_app.state.login, monkeypatch)
    async with _client(login_app) as client:
        for _ in range(MAX_ATTEMPTS):
            assert (await _log_in(client, password=GUESS_WRONG_GUESS)).status_code == 401
        refused = await _log_in(client)
        assert refused.status_code == 429
        assert "Too many tries" in refused.text
        assert 0 < int(refused.headers["retry-after"]) <= ATTEMPT_WINDOW_SEC
        json_refused = await client.post("/login", json={"password": PASSWORD})
        assert json_refused.status_code == 429
    assert len(checks) == MAX_ATTEMPTS
    ttl = await login_app.state.login.store.redis.ttl(login_app.state.login.store.attempt_key("addr:127.0.0.1"))
    assert 0 < ttl <= ATTEMPT_WINDOW_SEC


async def test_a_flood_cannot_race_past_the_limit(login_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    checks = _count_checks(login_app.state.login, monkeypatch)
    async with _client(login_app) as client:
        responses = await asyncio.gather(*(_log_in(client, password=f"guess-{n}") for n in range(30)))
    codes = sorted(response.status_code for response in responses)
    assert codes.count(401) == MAX_ATTEMPTS
    assert codes.count(429) == 30 - MAX_ATTEMPTS
    assert len(checks) == MAX_ATTEMPTS


async def test_the_counter_always_carries_an_expiry(login_app: FastAPI) -> None:
    """A counter left without an expiry (say, by a crash between two commands) would lock for ever; the script repairs it."""
    store = login_app.state.login.store
    key = store.attempt_key("addr:203.0.113.9")
    await store.redis.set(key, 2)
    assert await store.redis.ttl(key) == -1
    count, retry_after = await store.count_attempt("addr:203.0.113.9")
    assert count == 3
    assert 0 < await store.redis.ttl(key) <= ATTEMPT_WINDOW_SEC
    assert 0 < retry_after <= ATTEMPT_WINDOW_SEC


async def test_a_good_login_resets_the_count(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        for _ in range(MAX_ATTEMPTS - 1):
            await _log_in(client, password=GUESS_WRONG_GUESS)
        assert (await _log_in(client)).status_code == 303
        for _ in range(MAX_ATTEMPTS):
            assert (await _log_in(client, password=GUESS_WRONG_GUESS)).status_code == 401


async def test_a_flood_from_the_shared_address_cannot_lock_out_a_browser_that_logged_in_before(login_app: FastAPI) -> None:
    """Behind Docker every client can be one address: the operator's known browser keeps its own budget."""
    async with _client(login_app) as operator:
        await _log_in(operator)
        await operator.post("/logout")
        assert DEVICE_COOKIE in operator.cookies
        async with _client(login_app) as attacker:
            for _ in range(MAX_ATTEMPTS + 3):
                await _log_in(attacker, password=GUESS_WRONG_GUESS)
            assert (await _log_in(attacker)).status_code == 429
        assert (await _log_in(operator)).status_code == 303


async def test_a_made_up_device_cookie_buys_no_extra_tries(login_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Minting a new device cookie per try falls back to the address bucket, so the limit still holds."""
    checks = _count_checks(login_app.state.login, monkeypatch)
    async with _client(login_app) as attacker:
        codes = []
        for n in range(MAX_ATTEMPTS + 4):
            attacker.cookies.set(DEVICE_COOKIE, f"made-up-device-{n}")
            codes.append((await _log_in(attacker, password=GUESS_WRONG_GUESS)).status_code)
    assert codes == [401] * MAX_ATTEMPTS + [429] * 4
    assert len(checks) == MAX_ATTEMPTS


async def test_an_expired_device_cookie_falls_back_to_the_address(login_app: FastAPI) -> None:
    store = login_app.state.login.store
    async with _client(login_app) as client:
        await _log_in(client)
        device = client.cookies[DEVICE_COOKIE]
        await store.redis.delete(await store._device_key(device))
        await client.post("/logout")
        for _ in range(MAX_ATTEMPTS):
            await _log_in(client, password=GUESS_WRONG_GUESS)
        assert (await _log_in(client)).status_code == 429


async def test_password_checks_run_off_the_event_loop_at_most_two_at_a_time(login_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    state: LoginState = login_app.state.login
    running = 0
    peak = 0
    loop_thread = __import__("threading").get_ident()
    threads: set[int] = set()

    def _slow(self: Any, attempt: str) -> bool:
        nonlocal running, peak
        threads.add(__import__("threading").get_ident())
        running += 1
        peak = max(peak, running)
        __import__("time").sleep(0.3)
        running -= 1
        return False

    monkeypatch.setattr(type(state.verifier), "matches", _slow)
    clients = [_client(login_app, client_addr=(f"10.1.0.{n}", 1)) for n in range(6)]
    try:
        await asyncio.gather(*(_log_in(client, password=GUESS_WRONG) for client in clients))
    finally:
        for client in clients:
            await client.aclose()
    # Exactly two: more means the cap is gone, fewer means checks were serialized somewhere else.
    assert login_module.SCRYPT_CONCURRENCY == 2
    assert peak == 2
    assert loop_thread not in threads


# --------------------------------------------------------------------------------------------------
# When a session ends: HTMX, page, stream, script
# --------------------------------------------------------------------------------------------------


async def test_an_ended_session_sends_htmx_to_the_login_page_with_one_clear_message(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        await _log_in(client)
        await login_app.state.login.store.end_session(client.cookies[SESSION_COOKIE])
        response = await client.post(
            "/openapi.json",
            headers={"hx-request": "true", "hx-current-url": "http://test/s/rename?page=2"},
            data={"proposed_filename": "typed by the operator"},
        )
    assert response.status_code == 401
    redirect = response.headers["hx-redirect"]
    assert redirect == "/login?next=/s/rename%3Fpage%3D2&reason=ended"
    assert "did not save or start anything" in response.text
    async with _client(login_app) as client:
        page = await client.get(redirect)
    assert "Your session ended, so phaze did not save or start anything." in page.text
    assert "Anything you had typed on the page was not sent." in page.text
    query = parse_qs(urlsplit(redirect).query)
    assert query["next"] == ["/s/rename?page=2"]


async def test_an_ended_session_sends_a_page_get_to_the_login_page_and_back(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        await _log_in(client)
        await login_app.state.login.store.end_session(client.cookies[SESSION_COOKIE])
        response = await client.get("/docs", headers={"accept": "text/html,application/xhtml+xml"})
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/docs&reason=ended"


async def test_a_script_without_a_session_gets_json_401(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        response = await client.get("/openapi.json")
    assert response.status_code == 401
    assert response.headers["x-login"] == "required"
    assert "POST /login" in response.json()["detail"]


def _stream_app(state: LoginState, *, delete_after_first: bool) -> FastAPI:
    app = FastAPI()
    app.add_middleware(LoginMiddleware)
    app.state.login = state

    @app.get("/stream")
    async def stream() -> EventSourceResponse:
        async def _events() -> AsyncIterator[dict[str, str]]:
            yield {"event": "progress", "data": "1"}
            if delete_after_first:
                await state.store.end_session(token_holder["token"])
            n = 1
            while True:
                n += 1
                await asyncio.sleep(0.01)
                yield {"event": "progress", "data": str(n)}

        return EventSourceResponse(_events(), ping=1)

    token_holder: dict[str, str] = {}
    app.state.token_holder = token_holder
    return app


async def test_an_open_stream_ends_with_a_session_ended_event_when_the_session_ends(login_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(login_module, "STREAM_RECHECK_SEC", 0.0)
    state: LoginState = login_app.state.login
    token = await state.store.create_session()
    app = _stream_app(state, delete_after_first=True)
    app.state.token_holder["token"] = token
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.cookies.set(SESSION_COOKIE, token)
        response = await asyncio.wait_for(client.get("/stream", headers={"accept": "text/event-stream"}), timeout=10)
    assert response.status_code == 200
    assert response.text.rstrip().endswith("data: Your phaze session ended. Log in again.")
    assert "event: session-ended" in response.text
    # Reopening the stream is refused, which is what the shell's htmx:sseError check then finds.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.cookies.set(SESSION_COOKIE, token)
        again = await client.get("/stream", headers={"accept": "text/event-stream"})
    assert again.status_code == 401


async def test_the_shell_checks_the_login_when_a_stream_fails() -> None:
    shell = (_REPO / "src/phaze/templates/shell/shell.html").read_text(encoding="utf-8")
    script = shell[shell.index("htmx:sseError', function") :]
    assert "fetch('/login/status'" in script
    assert "body.logged_in === false" in script
    assert "reason=ended" in script


# --------------------------------------------------------------------------------------------------
# Valkey down
# --------------------------------------------------------------------------------------------------


async def test_valkey_down_refuses_with_a_clear_message_and_never_opens() -> None:
    app = create_app()
    app.state.login = build_login_state(_settings(redis_url="redis://127.0.0.1:1/0"))
    try:
        async with _client(app) as client:
            client.cookies.set(SESSION_COOKIE, "any-session-id")
            for response in (
                await client.get("/openapi.json"),
                await client.get("/s/apply", headers={"accept": "text/html"}),
                await client.get("/s/apply", headers={"hx-request": "true"}),
                await client.post("/execution/start", data={"x": "1"}),
            ):
                assert response.status_code == 503
                assert "cannot reach Valkey" in response.text
            login = await _log_in(client)
            assert login.status_code == 503
            assert "cannot reach Valkey" in login.text
            assert SESSION_COOKIE not in login.headers.get("set-cookie", "")
            status = await client.get("/login/status")
            assert status.status_code == 503
            assert status.json() == {"logged_in": False}
    finally:
        await app.state.login.aclose()


# --------------------------------------------------------------------------------------------------
# No password: production refuses, dev runs open and says so
# --------------------------------------------------------------------------------------------------


def test_production_without_a_password_refuses_to_start_naming_the_setting() -> None:
    with pytest.raises(RuntimeError, match=r"PHAZE_OPERATOR_PASSWORD \(or PHAZE_OPERATOR_PASSWORD_FILE\)"):
        require_login_configured(_settings(None, env="production"))
    for blank in (" " * 12, "\t \t"):
        for env in ("dev", "production"):
            with pytest.raises(RuntimeError, match="only spaces"):
                require_login_configured(_settings(blank, env=env))
    # A short password starts (with a warning, below); no password in dev starts open.
    require_login_configured(_settings("short", env="production"))
    require_login_configured(_settings(None, env="dev"))
    require_login_configured(_settings(PASSWORD, env="production"))


async def test_a_short_password_starts_with_a_warning_and_dev_without_one_warns_too() -> None:
    short = build_login_state(_settings("short-pw", env="production"))
    try:
        assert short.mode == "on"
        with capture_logs() as logs:
            login_module.log_login_mode(short)
        assert any(entry["log_level"] == "warning" and "shorter than 12" in entry["event"] for entry in logs), logs
        assert all("short-pw" not in str(entry) for entry in logs)
    finally:
        await short.aclose()
    # Dev with no password: the startup log warns, through the middleware's own lifespan hook.
    inner_sent: list[str] = []

    async def _app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await send({"type": "lifespan.startup.complete"})

    async def _send(message: dict[str, Any]) -> None:
        inner_sent.append(message["type"])

    holder = SimpleNamespace(state=SimpleNamespace(login=LoginState(mode="off")))
    with capture_logs() as logs:
        await LoginMiddleware(_app)({"type": "lifespan", "app": holder}, None, _send)
    assert inner_sent == ["lifespan.startup.complete"]
    assert any(entry["log_level"] == "warning" and entry["event"].startswith("login OFF") for entry in logs), logs


def test_the_api_image_is_production_unless_told_dev(monkeypatch: pytest.MonkeyPatch) -> None:
    """``docker run`` of the image, or a hand-written Compose file without PHAZE_CONTROL_ENV, refuses to run open."""
    dockerfile = (_REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "\nENV PHAZE_API_DEFAULT_ENV=production\n" in dockerfile
    for name in ("PHAZE_OPERATOR_PASSWORD", "PHAZE_OPERATOR_PASSWORD_FILE", "PHAZE_CONTROL_ENV"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PHAZE_API_DEFAULT_ENV", "production")
    image = ControlSettings()
    assert image.control_env == "dev"  # the worker and the CLI keep their own rules
    assert login_module.login_env(image) == "production"
    with pytest.raises(RuntimeError, match="PHAZE_OPERATOR_PASSWORD"):
        require_login_configured(image)
    assert build_login_state(image).mode == "refuse"
    monkeypatch.setenv("PHAZE_CONTROL_ENV", "dev")
    told_dev = ControlSettings()
    assert login_module.login_env(told_dev) == "dev"
    require_login_configured(told_dev)
    assert build_login_state(told_dev).mode == "off"
    # A checkout with no image default (bare uvicorn, the tests) is dev.
    monkeypatch.delenv("PHAZE_CONTROL_ENV")
    monkeypatch.delenv("PHAZE_API_DEFAULT_ENV")
    assert login_module.login_env(ControlSettings()) == "dev"


def test_an_empty_password_beside_its_file_counts_as_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret_file = tmp_path / "operator_password"
    secret_file.write_text(f"{PASSWORD}\n", encoding="utf-8")
    monkeypatch.setenv("PHAZE_OPERATOR_PASSWORD", "")
    monkeypatch.setenv("PHAZE_OPERATOR_PASSWORD_FILE", str(secret_file))
    settings = ControlSettings()
    assert settings.operator_password is not None
    assert settings.operator_password.get_secret_value() == PASSWORD
    # A real value beside the file still wins, as for every other secret.
    monkeypatch.setenv("PHAZE_OPERATOR_PASSWORD", OTHER_PASSWORD)
    assert ControlSettings().operator_password.get_secret_value() == OTHER_PASSWORD  # type: ignore[union-attr]
    # Empty and no file: unset.
    monkeypatch.setenv("PHAZE_OPERATOR_PASSWORD", "")
    monkeypatch.delenv("PHAZE_OPERATOR_PASSWORD_FILE")
    assert ControlSettings().operator_password is None


async def test_the_api_lifespan_refuses_production_without_a_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refusal is the first thing the API lifespan does, before any database or queue is opened."""
    monkeypatch.setattr(
        "phaze.main.get_settings", lambda: SimpleNamespace(**vars(_settings(None, env="production")), log_level="INFO", log_json=False)
    )
    monkeypatch.setattr("phaze.main.configure_logging", lambda **_: None)
    monkeypatch.setattr("phaze.main.get_runtime_config_store", lambda: pytest.fail("the lifespan went on past the refusal"))
    with pytest.raises(RuntimeError, match="PHAZE_OPERATOR_PASSWORD"):
        async with lifespan(create_app()):
            pytest.fail("the API started without a password in production")


async def test_production_state_refuses_every_protected_request_even_if_startup_was_skipped() -> None:
    app = create_app()
    app.state.login = build_login_state(_settings(None, env="production"))
    assert app.state.login.mode == "refuse"
    async with _client(app) as client:
        response = await client.get("/openapi.json")
        assert response.status_code == 503
        assert "PHAZE_OPERATOR_PASSWORD" in response.text
    blank = build_login_state(_settings(" " * 16, env="dev"))
    assert blank.mode == "refuse"


async def test_dev_without_a_password_runs_open_and_says_so_on_every_page(client: AsyncClient) -> None:
    """The ~240 ``http://test`` tests run this way: ``dev`` and no password. Production cannot (the tests above)."""
    response = await client.get("/s/summary")
    assert response.status_code == 200
    assert 'id="no-password-notice"' in response.text
    assert "No operator password is set" in response.text
    assert 'id="logout-button"' not in response.text


async def test_a_logged_in_page_has_a_logout_button_and_no_notice(login_app: FastAPI, session: Any) -> None:
    from phaze.database import get_session

    login_app.dependency_overrides[get_session] = lambda: session
    from tests._queue_fakes import install_fake_queues

    async with _client(login_app) as client:
        install_fake_queues(client)
        await _log_in(client)
        response = await client.get("/s/summary")
    assert response.status_code == 200
    assert 'id="logout-button"' in response.text
    assert 'action="/logout"' in response.text
    assert 'id="no-password-notice"' not in response.text


def test_controller_and_cli_settings_need_no_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """ControlSettings in production without a password still builds: only the API's lifespan asks for one."""
    monkeypatch.delenv("PHAZE_OPERATOR_PASSWORD", raising=False)
    monkeypatch.delenv("PHAZE_OPERATOR_PASSWORD_FILE", raising=False)
    settings = ControlSettings(control_env="production", redis_url="redis://default:test-only@redis:6379/0")
    assert settings.operator_password is None
    callers = [
        path.relative_to(_REPO).as_posix()
        for path in (_REPO / "src/phaze").rglob("*.py")
        if "require_login_configured(" in path.read_text(encoding="utf-8") and path.name != "login.py"
    ]
    assert callers == ["src/phaze/main.py"]


def test_phaze_agents_add_runs_in_production_without_a_password(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("PHAZE_CONTROL_ENV", "production")
    monkeypatch.delenv("PHAZE_OPERATOR_PASSWORD", raising=False)
    # Rejected by its own id check before any database use: what matters is that it got that far.
    rc = cli.main(["agents", "add", "--id", "Bad_Id", "--scan-roots", "/data/music"])
    assert rc == 1
    assert "invalid agent id" in capsys.readouterr().err


def test_compose_makes_the_shipped_api_production_and_the_dev_overlay_dev() -> None:
    base = (_REPO / "docker-compose.yml").read_text(encoding="utf-8")
    dev = (_REPO / "docker-compose.dev.yml").read_text(encoding="utf-8")
    api = base[base.index("\n  api:") : base.index("\n  worker:")]
    assert '- "PHAZE_CONTROL_ENV=${PHAZE_CONTROL_ENV:-production}"' in api
    assert '- "PHAZE_CONTROL_ENV=${PHAZE_CONTROL_ENV:-dev}"' in dev[dev.index("  api:") : dev.index("  worker:")]


# --------------------------------------------------------------------------------------------------
# The password and the session ids never show
# --------------------------------------------------------------------------------------------------


async def test_the_password_and_session_ids_never_reach_the_logs_or_a_response_body(login_app: FastAPI) -> None:
    with capture_logs() as logs:
        async with _client(login_app) as client:
            await _log_in(client, password=GUESS_WRONG_BUT_SECRET_GUESS)
            await _log_in(client)
            token, device = client.cookies[SESSION_COOKIE], client.cookies[DEVICE_COOKIE]
            bodies = [
                (await client.get("/login/status")).text,
                (await client.get("/no-such-page", headers={"accept": "text/html"})).text,
                (await client.get("/openapi.json")).text,
            ]
            await client.post("/logout")
            bodies.append((await client.get("/openapi.json")).text)
    text = repr(logs) + "".join(bodies)
    for secret in (PASSWORD, "wrong-but-secret-guess", token, device):
        assert secret not in text
    assert any(entry["event"] == "login succeeded" for entry in logs)
    keys = [key async for key in login_app.state.login.store.redis.scan_iter(match="phaze:login:*")]
    assert all(token not in key and device not in key for key in keys)


async def test_runtime_config_never_shows_the_password(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHAZE_OPERATOR_PASSWORD", PASSWORD)
    from phaze.config import get_settings

    get_settings.cache_clear()
    assert get_settings().operator_password.get_secret_value() == PASSWORD  # type: ignore[attr-defined]
    # The page itself is reached with the login open; what is checked is what it shows of the settings.
    client._transport.app.state.login = LoginState(mode="off")  # type: ignore[attr-defined]
    try:
        for url in ("/admin/runtime-config/_table", "/s/runtime-config"):
            response = await client.get(url)
            assert response.status_code == 200, url
            assert PASSWORD not in response.text
    finally:
        get_settings.cache_clear()


def test_the_login_page_works_without_htmx_or_alpine_and_loads_only_static_files() -> None:
    page = (_REPO / "src/phaze/templates/login/login.html").read_text(encoding="utf-8")
    sources = re.findall(r'(?:href|src)="([^"]+)"', page)
    assert sources
    assert all(source.startswith("{{ static_url(") or source == "/login" for source in sources), sources
    assert "vendor/htmx" not in page
    assert "vendor/alpine" not in page
    assert "x-data" not in page
    assert 'autocomplete="current-password"' in page
    assert 'autocomplete="username"' in page
    assert '<form method="post" action="/login"' in page


# --------------------------------------------------------------------------------------------------
# What a writer to Valkey can and cannot do; what Valkey ever sees
# --------------------------------------------------------------------------------------------------


async def test_a_record_written_by_a_valkey_writer_gives_no_access(login_app: FastAPI) -> None:
    """The file servers hold the Valkey password. Knowing the key names and SHA-256 must not be enough."""
    chosen = "attacker-chosen-session-id"
    chosen_device = "attacker-chosen-device-id"
    plain = hashlib.sha256(chosen.encode()).hexdigest()
    plain_device = hashlib.sha256(chosen_device.encode()).hexdigest()
    writer = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        for key in (
            f"phaze:login:session:{plain}",
            f"phaze:login:session:{chosen}",
            f"phaze:login:device:{plain_device}",
            f"phaze:login:device:{chosen_device}",
        ):
            await writer.set(key, "1", ex=600)
    finally:
        await writer.aclose()
    async with _client(login_app, client_addr=("10.9.0.1", 1)) as client:
        client.cookies.set(SESSION_COOKIE, chosen)
        refused = await client.get("/openapi.json")
        assert refused.status_code == 401
        assert (await client.get("/login/status")).json() == {"logged_in": False}
        # The forged device record buys no tries of its own: it falls back to this address's bucket.
        client.cookies.set(DEVICE_COOKIE, chosen_device, path="/login")
        for _ in range(MAX_ATTEMPTS):
            await _log_in(client, password=GUESS_WRONG)
    async with _client(login_app, client_addr=("10.9.0.1", 1)) as other:
        assert (await _log_in(other)).status_code == 429


async def test_valkey_never_holds_a_session_or_device_id(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        response = await client.post("/login", json={"password": PASSWORD})
        assert response.status_code == 204
        token = response.cookies[SESSION_COOKIE]
        device = response.cookies[DEVICE_COOKIE]
    reader = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        keys = [key async for key in reader.scan_iter(match="phaze:login:*")]
        values = [str(await reader.get(key)) for key in keys if await reader.type(key) == "string"]
    finally:
        await reader.aclose()
    assert any(":session:" in key for key in keys) and any(":device:" in key for key in keys), keys
    for secret in (token, device, hashlib.sha256(token.encode()).hexdigest(), hashlib.sha256(device.encode()).hexdigest()):
        assert all(secret not in key for key in keys), keys
        assert all(secret not in value for value in values)


async def _login_names() -> set[str]:
    reader = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        return {key async for key in reader.scan_iter(match="phaze:login:*")}
    finally:
        await reader.aclose()


async def _login_contents() -> set[str]:
    reader = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        return {f"{key}={await reader.get(key)}" async for key in reader.scan_iter(match="phaze:login:*")}
    finally:
        await reader.aclose()


async def _store_for(password: str) -> Any:
    return build_login_state(_settings(password)).store


async def test_no_name_or_value_in_valkey_depends_on_the_password_alone() -> None:
    """Two fresh installs, same password, same steps: nothing in common but the attempt counter's name."""
    seen: list[set[str]] = []
    for _ in range(2):
        await _sweep_login_keys()
        app = create_app()
        app.state.login = build_login_state(_settings())
        try:
            async with _client(app) as client:
                await _log_in(client, password=GUESS_WRONG)
                await _log_in(client)
        finally:
            await app.state.login.aclose()
        seen.append(await _login_contents())
    first_names = {item.split("=", 1)[0] for item in seen[0]}
    second_names = {item.split("=", 1)[0] for item in seen[1]}
    shared = (first_names & second_names) - {"phaze:login:salt"}
    assert shared <= {"phaze:login:attempts:addr:127.0.0.1"}, shared
    first_salt = next(item for item in seen[0] if item.startswith("phaze:login:salt="))
    second_salt = next(item for item in seen[1] if item.startswith("phaze:login:salt="))
    assert first_salt != second_salt, "every install draws its own salt"
    await _sweep_login_keys()


def _independent_record_key(salt_hex: str, password: str = PASSWORD) -> bytes:
    """The record key computed here, from the spec (not by phaze's code): scrypt over the password and the install salt."""
    return hashlib.scrypt(
        password.encode(), salt=b"phaze-64ozp/login-record/v2:" + bytes.fromhex(salt_hex), n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32
    )


def _hmac_hex(key: bytes, message: str) -> str:
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


async def test_the_record_key_is_a_slow_scrypt_over_the_password_and_this_installs_salt() -> None:
    await _sweep_login_keys()
    store = await _store_for(PASSWORD)
    try:
        name = await store.record_name("session", "known-id")
        salt_hex = await store.redis.get(login_module.SALT_KEY)
        assert re.fullmatch(r"[0-9a-f]{32}", salt_hex), salt_hex
        assert await store.redis.ttl(login_module.SALT_KEY) == -1, "the salt never expires"
        assert name == _hmac_hex(_independent_record_key(salt_hex), "session:known-id")
        assert store._password is None, "the password is dropped once the key is derived"
    finally:
        await store.redis.aclose()
        await _sweep_login_keys()


async def test_the_key_is_derived_once_by_one_shared_attempt_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    await _sweep_login_keys()
    store = await _store_for(PASSWORD)
    threads: list[int] = []
    real = login_module.derive_record_key

    def _counted(password: str, salt: bytes) -> bytes:
        threads.append(threading.get_ident())
        return real(password, salt)

    monkeypatch.setattr(login_module, "derive_record_key", _counted)
    try:
        results = await asyncio.gather(*(store.session_alive(f"id-{n}") for n in range(10)))
        assert results == [False] * 10
        assert len(threads) == 1
        assert threading.get_ident() not in threads
    finally:
        await store.redis.aclose()
        await _sweep_login_keys()


async def test_valkey_down_at_start_refuses_then_works_once_it_is_back_without_a_restart() -> None:
    await _sweep_login_keys()
    app = create_app()
    app.state.login = build_login_state(_settings())
    store = app.state.login.store
    real_redis = store.redis
    store.redis = redis_async.Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=1)
    try:
        async with _client(app) as client:
            assert (await _log_in(client)).status_code == 503
            client.cookies.set(SESSION_COOKIE, "any")
            assert (await client.get("/openapi.json")).status_code == 503
            await store.redis.aclose()
            store.redis = real_redis
            client.cookies.clear()
            assert (await _log_in(client)).status_code == 303
            assert (await client.get("/openapi.json")).status_code == 200
            token = client.cookies[SESSION_COOKIE]
        # Nothing derived while Valkey was down was kept: the session is stored under the key of the salt now
        # in Valkey, not under a key of an empty or made-up salt from the failed start.
        salt_hex = await real_redis.get(login_module.SALT_KEY)
        assert salt_hex is not None and re.fullmatch(r"[0-9a-f]{32}", salt_hex), salt_hex
        key = _independent_record_key(salt_hex)
        assert key != _independent_record_key("")
        assert await real_redis.get(f"phaze:login:session:{_hmac_hex(key, f'session:{token}')}") == _hmac_hex(key, f"value:session:{token}")
    finally:
        await app.state.login.aclose()
        await _sweep_login_keys()


async def test_requests_behind_a_valkey_that_never_answers_share_one_timeout_and_recover_without_a_restart() -> None:
    """A Valkey that accepts connections and never answers: N requests at once all get 503 in about ONE timeout.

    With the lock held across the Valkey call they queued, one timeout each (the checker measured 2, 4, 6, 8 s).
    "One timeout" is measured here first, as one request alone, with the api's own client settings.
    """
    await _sweep_login_keys()
    silent = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    silent.bind(("127.0.0.1", 0))
    silent.listen(64)  # the kernel completes every handshake; nothing ever reads or answers
    app = create_app()
    app.state.login = build_login_state(_settings(redis_url=f"redis://127.0.0.1:{silent.getsockname()[1]}/0"))
    store = app.state.login.store
    try:
        async with _client(app) as client:
            client.cookies.set(SESSION_COOKIE, "any-session-id")
            started = time.monotonic()
            alone = await client.get("/openapi.json")
            one_timeout = time.monotonic() - started
            assert alone.status_code == 503 and "cannot reach Valkey" in alone.text
            started = time.monotonic()
            together = await asyncio.gather(*(client.get("/openapi.json") for _ in range(6)))
            elapsed = time.monotonic() - started
            assert [response.status_code for response in together] == [503] * 6
            assert all("cannot reach Valkey" in response.text for response in together)
            assert elapsed < 2 * one_timeout + 0.5, f"6 requests took {elapsed:.1f}s against one timeout of {one_timeout:.1f}s: they queued"
            # Valkey answers again: the next request derives the key; no restart.
            await store.redis.aclose()
            store.redis = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
            client.cookies.clear()
            assert (await _log_in(client)).status_code == 303
            assert (await client.get("/openapi.json")).status_code == 200
    finally:
        await app.state.login.aclose()
        silent.close()
        await _sweep_login_keys()


async def _gated_store(monkeypatch: pytest.MonkeyPatch, outcome: bytes | Exception) -> tuple[Any, asyncio.Event, list[int]]:
    """A store whose salt read waits on ``gate`` and then returns ``outcome`` (or raises it); counts the attempts."""
    store = await _store_for(PASSWORD)
    gate, attempts = asyncio.Event(), []

    async def _install_salt() -> bytes:
        attempts.append(1)
        await gate.wait()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(store, "_install_salt", _install_salt)
    return store, gate, attempts


async def test_the_request_that_started_the_shared_attempt_can_go_away_and_the_others_still_get_their_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, gate, attempts = await _gated_store(monkeypatch, bytes(16))
    try:
        starter = asyncio.create_task(store.record_name("session", "starter"))
        await asyncio.sleep(0)  # the starter has begun the attempt
        others = [asyncio.create_task(store.record_name("session", f"other-{n}")) for n in range(3)]
        await asyncio.sleep(0)
        starter.cancel()  # its client went away
        await asyncio.sleep(0)
        gate.set()
        names = await asyncio.gather(*others)
        with pytest.raises(asyncio.CancelledError):
            await starter
        key = _independent_record_key(bytes(16).hex())
        assert names == [_hmac_hex(key, f"session:other-{n}") for n in range(3)]
        assert attempts == [1], "one shared attempt"
    finally:
        await store.redis.aclose()


async def test_an_attempt_every_waiter_left_fails_without_an_unretrieved_exception_and_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, gate, attempts = await _gated_store(monkeypatch, login_module.LoginUnavailableError("down"))
    loop = asyncio.get_running_loop()
    reported: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reported.append(context))

    async def _every_waiter_leaves_then_it_fails() -> None:
        # In its own frame, so nothing here keeps a waiter (whose traceback holds the attempt) alive afterwards.
        waiters = [asyncio.create_task(store.record_name("session", f"gone-{n}")) for n in range(3)]
        await asyncio.sleep(0)
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
        gate.set()  # nobody is left to hear it fail
        for _ in range(5):
            await asyncio.sleep(0)

    try:
        await _every_waiter_leaves_then_it_fails()
        gc.collect()  # an unretrieved failure is reported when its task is collected
        await asyncio.sleep(0)
        assert reported == [], [context.get("message") for context in reported]
        assert store._key_task is None, "a failed attempt is forgotten"
        with pytest.raises(login_module.LoginUnavailableError):
            await store.record_name("session", "next")  # a NEW attempt, which fails in its turn
        assert len(attempts) == 2
    finally:
        loop.set_exception_handler(previous)
        await store.redis.aclose()


async def test_a_session_survives_an_api_restart(login_app: FastAPI) -> None:
    """A normal restart keeps the install's salt, so the same password derives the same key and the session goes on."""
    async with _client(login_app) as client:
        await _log_in(client)
        session = client.cookies[SESSION_COOKIE]
    salt_before = await login_app.state.login.store.redis.get(login_module.SALT_KEY)
    await login_app.state.login.aclose()
    login_app.state.login = build_login_state(_settings())
    async with _client(login_app) as client:
        client.cookies.set(SESSION_COOKIE, session)
        assert (await client.get("/openapi.json")).status_code == 200
    assert await login_app.state.login.store.redis.get(login_module.SALT_KEY) == salt_before


async def test_every_record_holds_the_hmac_of_its_kind_and_id_under_the_record_key(login_app: FastAPI) -> None:
    """Name AND value of each record, recomputed here from the salt in Valkey: a constant key or a value without its kind is red."""
    async with _client(login_app) as client:
        response = await client.post("/login", json={"password": PASSWORD})
        assert response.status_code == 204
        ids = {"session": response.cookies[SESSION_COOKIE], "device": response.cookies[DEVICE_COOKIE]}
    reader = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        key = _independent_record_key(await reader.get(login_module.SALT_KEY))
        for kind, token in ids.items():
            stored = await reader.get(f"phaze:login:{kind}:{_hmac_hex(key, f'{kind}:{token}')}")
            assert stored == _hmac_hex(key, f"value:{kind}:{token}"), kind
            other = "device" if kind == "session" else "session"
            assert stored != _hmac_hex(key, f"value:{other}:{token}")
    finally:
        await reader.aclose()


async def test_phaze_never_sends_valkey_the_value_it_expects_for_a_chosen_id(login_app: FastAPI) -> None:
    """What a MONITOR client sees while phaze checks a chosen session and device cookie: the names, never the expected values."""
    store = login_app.state.login.store
    chosen, chosen_device = "attacker-chosen-session-id", "attacker-chosen-device-id"
    await store.record_name("session", "warm-up")  # the key exists before MONITOR starts
    expected = [await store.record_value("session", chosen), await store.record_value("device", chosen_device)]
    names = [await store._session_key(chosen), await store._device_key(chosen_device)]
    marker = f"phaze-64ozp-monitor-end-{os.getpid()}-{time.monotonic_ns()}"
    watcher = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    seen: list[str] = []
    try:
        async with watcher.monitor() as monitor:

            async def _collect() -> None:
                async for command in monitor.listen():
                    seen.append(str(command["command"]))
                    if marker in seen[-1]:
                        return

            collector = asyncio.create_task(_collect())
            async with _client(login_app, client_addr=("10.8.0.1", 1)) as client:
                client.cookies.set(SESSION_COOKIE, chosen)
                assert (await client.get("/openapi.json")).status_code == 401
                client.cookies.set(DEVICE_COOKIE, chosen_device, path="/login")
                assert (await _log_in(client, password=GUESS_WRONG)).status_code == 401
            await store.redis.echo(marker)
            await asyncio.wait_for(collector, timeout=30)
    finally:
        await watcher.aclose()
    for name in names:
        assert any(name in command for command in seen), f"MONITOR never showed the lookup of {name}: the capture saw nothing"
    for value in expected:
        assert all(value not in command for command in seen), "phaze sent Valkey the value it expects for a chosen id"


@pytest.mark.parametrize("shape", ["not-utf8", "wrong-type"])
async def test_an_unreadable_record_is_a_refused_record_never_a_500(login_app: FastAPI, shape: str) -> None:
    """A Valkey writer can put bytes that are not UTF-8, or a list, at a record's name: refused, not 500 or "Valkey unreachable"."""
    store = login_app.state.login.store
    chosen, chosen_device = "attacker-chosen-session-id", "attacker-chosen-device-id"
    raw = redis_async.Redis.from_url(REDIS_URL)  # bytes in, bytes out
    try:
        for name in (await store._session_key(chosen), await store._device_key(chosen_device)):
            if shape == "not-utf8":
                await raw.set(name, b"\xff\xfe\x80", ex=600)
            else:
                await raw.rpush(name, b"x")
                await raw.expire(name, 600)
        async with _client(login_app, client_addr=("10.6.0.1", 1)) as client:
            client.cookies.set(SESSION_COOKIE, chosen)
            assert (await client.get("/openapi.json")).status_code == 401
            assert (await client.get("/login/status")).json() == {"logged_in": False}
            client.cookies.set(DEVICE_COOKIE, chosen_device, path="/login")
            assert (await _log_in(client, password=GUESS_WRONG)).status_code == 401
            assert (await _log_in(client)).status_code == 303
    finally:
        await raw.aclose()


@pytest.mark.parametrize("shape", ["wrong-type", "not-a-number", "overflow"])
async def test_an_unreadable_attempt_counter_refuses_and_says_so(login_app: FastAPI, monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    """Real Valkey answers each case: WRONGTYPE, "value is not an integer", and INCR past the int64 maximum."""
    store = login_app.state.login.store
    key = store.attempt_key("addr:10.5.0.1")
    if shape == "wrong-type":
        await store.redis.rpush(key, "x")
    elif shape == "not-a-number":
        await store.redis.set(key, "not-a-count")
    else:
        await store.redis.set(key, str(2**63 - 1))
    checks = _count_checks(login_app.state.login, monkeypatch)
    with capture_logs() as logs:
        async with _client(login_app, client_addr=("10.5.0.1", 1)) as client:
            refused = [await _log_in(client), await client.post("/login", json={"password": PASSWORD})]  # the RIGHT password
    for response in refused:
        assert response.status_code == 503
        assert login_module.COUNTER_UNREADABLE_MESSAGE in response.text  # it names the clear command's doc (test_login_documented_clear.py)
        assert "cannot reach Valkey" not in response.text
        assert SESSION_COOKIE not in response.headers.get("set-cookie", "")
    assert checks == [], "no password is checked while the counter is unreadable"
    events = [str(entry["event"]) for entry in logs]
    assert any("attempt counter unreadable" in event and "deployment.md (Locked out by the attempt limit)" in event for event in events), events
    assert not any("unreachable" in event for event in events), events
    # Clearing it (tests/shared/web/test_login_documented_clear.py runs the documented command itself) lets the login through.
    await store.redis.delete(key)
    async with _client(login_app, client_addr=("10.5.0.1", 1)) as client:
        assert (await _log_in(client)).status_code == 303


@pytest.mark.parametrize(
    ("wire", "error_type", "code"),
    [
        ("OOM command not allowed when used memory > 'maxmemory'. script: 1a2b, on @user_script:3.", "OutOfMemoryError", "OOM"),
        ("READONLY You can't write against a read only replica. script: 1a2b, on @user_script:3.", "ReadOnlyError", "READONLY"),
        ("NOPERM User default has no permissions to run the 'incr' command script: 1a2b, on @user_script:3.", "NoPermissionError", "NOPERM"),
        ("MISCONF Errors writing to the AOF file: No space left on device script: 1a2b, on @user_script:3.", "ResponseError", "MISCONF"),
    ],
    ids=["oom", "readonly", "noperm", "misconf"],
)
async def test_a_counter_write_valkey_refuses_says_so_and_never_blames_the_counter(
    login_app: FastAPI, monkeypatch: pytest.MonkeyPatch, wire: str, error_type: str, code: str
) -> None:
    """Valkey refusing the INCR (memory, replica, ACL, snapshot) is not a bad counter: clearing it would not help.

    The error is what redis-py 8 itself makes of that reply (its own parser), raised for the attempt script only;
    nothing here can fill or lock the shared test Valkey for real.
    """
    store = login_app.state.login.store
    real_eval = store.redis.eval

    async def _eval(script: str, *args: Any) -> Any:
        if script == login_module._ATTEMPT_SCRIPT:
            raise BaseParser.parse_error(wire)
        return await real_eval(script, *args)

    monkeypatch.setattr(store.redis, "eval", _eval)
    checks = _count_checks(login_app.state.login, monkeypatch)
    with capture_logs() as logs:
        async with _client(login_app, client_addr=("10.5.0.2", 1)) as client:
            refused = [await _log_in(client), await client.post("/login", json={"password": PASSWORD})]  # the RIGHT password
    for response in refused:
        assert response.status_code == 503
        shown = html.unescape(response.text)  # what the operator reads: the form page escapes the apostrophe
        assert login_module.REFUSED_WRITE_MESSAGE in shown
        assert login_module.COUNTER_UNREADABLE_MESSAGE not in shown
        assert "cannot reach Valkey" not in shown
        assert SESSION_COOKIE not in response.headers.get("set-cookie", "")
    assert checks == [], "no password is checked when the attempt was not counted"
    refusals = [entry for entry in logs if "Valkey refused the write" in str(entry["event"])]
    assert refusals and all(entry["error"] == error_type and entry["valkey_code"] == code for entry in refusals), logs
    assert not any("counter unreadable" in str(entry["event"]) or "unreachable" in str(entry["event"]) for entry in logs), logs


@pytest.mark.parametrize("bad", ["", "not-hex-at-all-not-hex-at-all-xx", "abcd", "A" * 32, "0" * 31, "0" * 33])
async def test_a_malformed_salt_is_replaced_never_used(bad: str) -> None:
    await _sweep_login_keys()
    writer = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    await writer.set(login_module.SALT_KEY, bad)
    store = await _store_for(PASSWORD)
    try:
        with capture_logs() as logs:
            await store.record_name("session", "x")
        replaced = await writer.get(login_module.SALT_KEY)
        assert replaced != bad and re.fullmatch(r"[0-9a-f]{32}", replaced)
        assert any(entry["log_level"] == "warning" and "salt" in entry["event"] for entry in logs), logs
    finally:
        await store.redis.aclose()
        await writer.aclose()
        await _sweep_login_keys()


async def test_valkey_emptied_while_running_ends_sessions_and_opens_nothing(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        await _log_in(client)
        session = client.cookies[SESSION_COOKIE]
        assert (await client.get("/openapi.json")).status_code == 200
        await _sweep_login_keys()  # every phaze:login:* key, the salt included
        assert (await client.get("/openapi.json")).status_code == 401
        assert (await _log_in(client)).status_code == 303
        fresh = client.cookies[SESSION_COOKIE]
        assert (await client.get("/openapi.json")).status_code == 200
    # Next start: a new salt, so the session from before the restart is dead too.
    await login_app.state.login.aclose()
    login_app.state.login = build_login_state(_settings())
    async with _client(login_app) as client:
        for old in (session, fresh):
            client.cookies.set(SESSION_COOKIE, old)
            assert (await client.get("/openapi.json")).status_code == 401


async def test_a_changed_salt_keeps_live_sessions_until_the_next_start_and_opens_nothing(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        await _log_in(client)
        session = client.cookies[SESSION_COOKIE]
        writer = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
        try:
            await writer.set(login_module.SALT_KEY, "0" * 32)  # a salt the writer knows
        finally:
            await writer.aclose()
        assert (await client.get("/openapi.json")).status_code == 200, "the running api keeps its key"
        client.cookies.set(SESSION_COOKIE, "attacker-chosen-id")
        assert (await client.get("/openapi.json")).status_code == 401
    await login_app.state.login.aclose()
    login_app.state.login = build_login_state(_settings())
    async with _client(login_app) as client:
        client.cookies.set(SESSION_COOKIE, session)
        assert (await client.get("/openapi.json")).status_code == 401, "the next start derives a new key"
        assert (await _log_in(client)).status_code == 303


async def test_every_refusal_says_no_store(login_app: FastAPI) -> None:
    async with _client(login_app, client_addr=("10.8.0.1", 1)) as client:
        client.cookies.set(SESSION_COOKIE, "ended-session-id")
        refusals = [
            await client.get("/openapi.json"),
            await client.get("/s/apply", headers={"accept": "text/html"}),
            await client.get("/s/apply", headers={"hx-request": "true"}),
            await client.post("/login", json={"password": GUESS_WRONG}),
            await client.post("/login", json={"password": 1}),
        ]
        for _ in range(MAX_ATTEMPTS):
            await _log_in(client, password=GUESS_WRONG)
        refusals.append(await _log_in(client, password=GUESS_WRONG))
    assert [response.status_code for response in refusals] == [401, 303, 401, 401, 422, 429]
    for response in refusals:
        assert "no-store" in response.headers.get("cache-control", ""), (response.request.url, response.headers)


async def test_an_open_stream_is_closed_when_valkey_goes_down(login_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stream must not stay open on a session nobody can check any more."""
    monkeypatch.setattr(login_module, "STREAM_RECHECK_SEC", 0.0)
    state: LoginState = login_app.state.login
    token = await state.store.create_session()
    real_alive = state.store.session_alive
    calls = 0

    async def _alive_then_down(checked: str) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            return await real_alive(checked)
        raise login_module.LoginUnavailableError("down")

    monkeypatch.setattr(state.store, "session_alive", _alive_then_down)
    app = _stream_app(state, delete_after_first=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.cookies.set(SESSION_COOKIE, token)
        response = await asyncio.wait_for(client.get("/stream", headers={"accept": "text/event-stream"}), timeout=10)
    assert response.status_code == 200
    assert "event: session-ended" in response.text
    assert calls >= 2


async def test_a_lone_surrogate_is_a_wrong_password_never_a_500(login_app: FastAPI) -> None:
    async with _client(login_app) as client:
        wrong = await client.post("/login", content=b'{"password": "\\ud800x"}', headers={"content-type": "application/json"})
        assert wrong.status_code == 401
        odd_next = await client.post(
            "/login", content=b'{"password": "' + PASSWORD.encode() + b'", "next": "/s/\\udc80"}', headers={"content-type": "application/json"}
        )
        assert odd_next.status_code == 204
    assert safe_next("/s/\udc80") == "/"


def test_a_websocket_route_added_later_needs_a_session_too() -> None:
    """phaze has no websocket route today; one added tomorrow is closed without a session."""

    # TestClient and the websocket types are imported at module level: under `from __future__ import annotations`
    # FastAPI resolves the handler's `WebSocket` annotation from module globals, and a local import would make it a
    # missing query parameter, which FastAPI also answers with close code 1008.
    class _Store:
        def __init__(self, live: set[str], down: bool = False) -> None:
            self.live, self.down = live, down

        async def session_alive(self, token: str) -> bool:
            if self.down:
                raise login_module.LoginUnavailableError("down")
            return token in self.live

    def _ws_app(state: LoginState) -> FastAPI:
        app = FastAPI()
        app.add_middleware(LoginMiddleware)
        app.state.login = state

        @app.websocket("/ws")
        async def ws(socket: WebSocket) -> None:
            await socket.accept()
            await socket.send_text("hello")
            await socket.close()

        return app

    def _opens(app: FastAPI, cookie: str | None) -> bool:
        with TestClient(app) as client:
            if cookie:
                client.cookies.set(SESSION_COOKIE, cookie)
            try:
                with client.websocket_connect("/ws") as socket:
                    return socket.receive_text() == "hello"
            except WebSocketDisconnect as closed:
                assert (closed.code, closed.reason) == (1008, "log in to phaze first")
                return False

    live = _ws_app(LoginState(mode="on", store=_Store({"live-session"})))  # type: ignore[arg-type]
    assert _opens(live, "live-session")
    assert not _opens(live, None)
    assert not _opens(live, "made-up-session")
    assert not _opens(_ws_app(LoginState(mode="on", store=_Store({"live-session"}, down=True))), "live-session")  # type: ignore[arg-type]
    assert not _opens(_ws_app(LoginState(mode="refuse")), "live-session")
    assert _opens(_ws_app(LoginState(mode="off")), None)


async def test_a_salt_key_of_the_wrong_type_is_replaced_and_logins_work(login_app: FastAPI) -> None:
    writer = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        await writer.delete(login_module.SALT_KEY)
        await writer.hset(login_module.SALT_KEY, mapping={"not": "a salt"})
        with capture_logs() as logs:
            async with _client(login_app) as client:
                assert (await _log_in(client)).status_code == 303
                assert (await client.get("/openapi.json")).status_code == 200
        assert await writer.type(login_module.SALT_KEY) == "string"
        assert re.fullmatch(r"[0-9a-f]{32}", await writer.get(login_module.SALT_KEY))
        assert any(entry["log_level"] == "warning" and "wrong type" in entry["event"] for entry in logs), logs
    finally:
        await writer.aclose()


def test_an_empty_password_file_is_named_as_empty(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    empty = tmp_path / "operator_password"
    empty.write_text("\n", encoding="utf-8")
    monkeypatch.delenv("PHAZE_OPERATOR_PASSWORD", raising=False)
    monkeypatch.setenv("PHAZE_OPERATOR_PASSWORD_FILE", str(empty))
    monkeypatch.setenv("PHAZE_CONTROL_ENV", "dev")
    state = build_login_state(ControlSettings())
    assert state.mode == "off"
    with capture_logs() as logs:
        login_module.log_login_mode(state)
    assert any("PHAZE_OPERATOR_PASSWORD_FILE names an empty file" in entry["event"] for entry in logs), logs
    monkeypatch.setenv("PHAZE_CONTROL_ENV", "production")
    monkeypatch.setenv("PHAZE_REDIS_URL", "redis://default:test-only@valkey.invalid:6379/0")
    with pytest.raises(RuntimeError, match="PHAZE_OPERATOR_PASSWORD_FILE names an empty file"):
        require_login_configured(ControlSettings())
    monkeypatch.delenv("PHAZE_OPERATOR_PASSWORD_FILE")
    with pytest.raises(RuntimeError, match="PHAZE_OPERATOR_PASSWORD is not set"):
        require_login_configured(ControlSettings())


async def test_a_monitor_reader_cannot_forge_the_record_it_saw_phaze_look_up(login_app: FastAPI) -> None:
    """MONITOR shows the record NAME phaze checks for a chosen cookie; setting that name must still give no access."""
    store = login_app.state.login.store
    chosen = "attacker-chosen-session-id"
    async with _client(login_app, client_addr=("10.7.0.1", 1)) as client:
        await _log_in(client)
        real_token = client.cookies[SESSION_COOKIE]
    observed = await store._session_key(chosen)  # exactly what EXISTS/GET showed under MONITOR
    real_value = await store.redis.get(await store._session_key(real_token))  # a genuine value MONITOR also saw
    writer = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        for forged in ("1", observed.rsplit(":", 1)[1], real_value, ""):
            await writer.set(observed, forged, ex=600)
            async with _client(login_app, client_addr=("10.7.0.2", 1)) as client:
                client.cookies.set(SESSION_COOKIE, chosen)
                assert (await client.get("/openapi.json")).status_code == 401, forged
        # The same for a device record: a forged one buys no attempt budget.
        await writer.set(await store._device_key("chosen-device"), real_value, ex=600)
        assert not await store.device_known("chosen-device")
    finally:
        await writer.aclose()
