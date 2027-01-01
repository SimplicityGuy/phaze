"""The Host check in ``RequestSecurityMiddleware``: phaze answers only to its own names (phaze-ggg10).

The 2026-12-26 re-judge (round 3, F7) approved a proposal with ``Host: evil.example:8765`` and
``Origin: http://evil.example:8765``: the same-origin check compares the two and they matched. These
tests pin the fix on a toy app: a Host that is not one of phaze's names gets 400 on every method,
before the origin check and before any handler; every configured name, ``localhost``, ``[::1]`` and
``api`` still work; ``/health`` answers its probes by any address. The helpers are pinned in
``tests/shared/routers/test_host_allow_list.py``, the real app in
``tests/integration/test_host_check_real_app.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from httpx import ASGITransport, AsyncClient
import pytest
from structlog.testing import capture_logs

from phaze.routers.request_guards import allowed_api_hosts
from phaze.web.request_security import SECURITY_HEADERS, RequestSecurityMiddleware


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, MutableMapping


ALLOWED = allowed_api_hosts({"PHAZE_API_TLS_SANS": "phaze.lan,192.168.1.50", "PHAZE_API_HOST": "phaze-cn.lan"})


def _toy_app(allowed_hosts: frozenset[str] | None = ALLOWED) -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestSecurityMiddleware, allowed_hosts=allowed_hosts)
    app.state.calls = []

    @app.api_route("/mutate", methods=["GET", "HEAD", "POST", "PATCH"])
    async def mutate(request: Request) -> PlainTextResponse:
        request.app.state.calls.append(request.method)
        return PlainTextResponse("ok")

    @app.get("/health")
    async def health(request: Request) -> PlainTextResponse:
        request.app.state.calls.append("health")
        return PlainTextResponse("ok")

    @app.post("/api/internal/agent/thing")
    async def agent_thing(request: Request) -> PlainTextResponse:
        request.app.state.calls.append("agent")
        return PlainTextResponse("ok")

    return app


@pytest.fixture
async def toy() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=_toy_app()), base_url="http://phaze.lan") as ac:
        yield ac


def _calls(client: AsyncClient) -> list[str]:
    return client._transport.app.state.calls  # type: ignore[attr-defined,no-any-return]


@pytest.mark.parametrize(
    ("host", "name"),
    [
        ("evil.example", "evil.example"),
        ("evil.example:8765", "evil.example"),
        ("phaze.attacker.test:8765", "phaze.attacker.test"),
        ("192.168.1.51:8000", "192.168.1.51"),
        ("phaze.lan.evil.example", "phaze.lan.evil.example"),
        ("[fd00::1]:8000", "fd00::1"),
    ],
)
async def test_a_made_up_host_gets_400_on_get_before_the_handler(toy: AsyncClient, host: str, name: str) -> None:
    response = await toy.get("/mutate", headers={"Host": host})
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("text/plain")
    assert f"phaze does not answer to the name {name!r}" in response.text
    assert "add it to PHAZE_API_TLS_SANS" in response.text
    assert _calls(toy) == []
    for name, value in SECURITY_HEADERS:
        assert response.headers.get(name) == value, name


@pytest.mark.parametrize("method", ["POST", "PATCH"])
async def test_a_made_up_host_with_a_matching_origin_gets_400_on_a_changing_route(toy: AsyncClient, method: str) -> None:
    """The round-3 F7 reproduction: Host and Origin agree, so the origin check alone let it through."""
    headers = {"Host": "evil.example:8765", "Origin": "http://evil.example:8765", "Content-Type": "application/x-www-form-urlencoded"}
    response = await toy.request(method, "/mutate", headers=headers, content=b"x=1")
    assert response.status_code == 400
    assert _calls(toy) == []


@pytest.mark.parametrize(
    "host",
    [
        "phaze.lan",
        "PHAZE.LAN:8443",
        "phaze.lan.",
        "192.168.1.50:8000",
        "phaze-cn.lan",
        "localhost",
        "localhost:8000",
        "127.0.0.1:8000",
        "[::1]:8000",
        "api:8000",
    ],
)
async def test_every_configured_name_localhost_ipv6_loopback_and_api_work(toy: AsyncClient, host: str) -> None:
    assert (await toy.get("/mutate", headers={"Host": host})).status_code == 200
    origin = f"http://{host}"
    posted = await toy.post("/mutate", headers={"Host": host, "Origin": origin, "Content-Type": "application/x-www-form-urlencoded"}, content=b"x=1")
    assert posted.status_code == 200, posted.text
    assert _calls(toy) == ["GET", "POST"]


async def test_the_origin_check_still_runs_for_an_allowed_host(toy: AsyncClient) -> None:
    response = await toy.post(
        "/mutate", headers={"Origin": "http://evil.example", "Content-Type": "application/x-www-form-urlencoded"}, content=b"x=1"
    )
    assert response.status_code == 403
    assert _calls(toy) == []


@pytest.mark.parametrize("host", ["10.9.8.7:8000", "evil.example"])
async def test_health_answers_its_probes_by_any_address(toy: AsyncClient, host: str) -> None:
    response = await toy.get("/health", headers={"Host": host})
    assert response.status_code == 200
    assert _calls(toy) == ["health"]


async def test_the_bearer_agent_api_is_host_checked_too(toy: AsyncClient) -> None:
    refused = await toy.post("/api/internal/agent/thing", headers={"Host": "evil.example"}, content=b"x")
    assert refused.status_code == 400
    allowed = await toy.post("/api/internal/agent/thing", headers={"Host": "api:8000"}, content=b"x")
    assert allowed.status_code == 200
    assert _calls(toy) == ["agent"]


async def test_x_forwarded_host_is_never_trusted(toy: AsyncClient) -> None:
    refused = await toy.get("/mutate", headers={"Host": "evil.example", "X-Forwarded-Host": "phaze.lan", "Forwarded": "host=phaze.lan"})
    assert refused.status_code == 400
    allowed = await toy.get("/mutate", headers={"Host": "phaze.lan", "X-Forwarded-Host": "evil.example"})
    assert allowed.status_code == 200
    assert _calls(toy) == ["GET"]


async def test_an_absent_setting_answers_any_host() -> None:
    """How the ~240 test clients on ``http://test`` run: no setting, no Host check."""
    async with AsyncClient(transport=ASGITransport(app=_toy_app(None)), base_url="http://test") as ac:
        assert (await ac.get("/mutate", headers={"Host": "evil.example"})).status_code == 200


async def test_an_empty_setting_still_checks_with_the_default_names() -> None:
    async with AsyncClient(transport=ASGITransport(app=_toy_app(allowed_api_hosts({"PHAZE_API_TLS_SANS": " , "}))), base_url="http://test") as ac:
        assert (await ac.get("/mutate", headers={"Host": "evil.example"})).status_code == 400
        assert (await ac.get("/mutate", headers={"Host": "localhost:8000"})).status_code == 200


# ---------------------------------------------------------------------------------------------
# Missing, doubled and malformed Host headers: httpx always sends one Host, so drive ASGI directly
# ---------------------------------------------------------------------------------------------


async def _raw_status(headers: list[tuple[bytes, bytes]], method: str = "GET") -> tuple[int, bytes, list[str]]:
    app = _toy_app()
    messages: list[MutableMapping[str, Any]] = []
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http", "path": "/mutate"}
    scope |= {"raw_path": b"/mutate", "query_string": b"", "headers": headers, "server": ("127.0.0.1", 8000), "client": ("127.0.0.1", 5000)}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: MutableMapping[str, Any]) -> None:
        messages.append(message)

    await app(scope, receive, send)
    body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
    return messages[0]["status"], body, app.state.calls


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"host", b"phaze.lan"), (b"host", b"phaze.lan")],
        [(b"host", b"phaze.lan"), (b"Host", b"evil.example")],
        [(b"host", b"")],
        [(b"host", b"phaze.lan:notaport")],
        [(b"host", b"user@phaze.lan")],
        [(b"host", "pházé.lan".encode())],
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_a_missing_doubled_or_malformed_host_gets_400(headers: list[tuple[bytes, bytes]], method: str) -> None:
    status, body, calls = await _raw_status(headers, method)
    assert status == 400
    assert b"exactly one valid Host header" in body
    assert calls == []


async def test_one_good_host_header_passes_at_the_asgi_level() -> None:
    status, body, calls = await _raw_status([(b"host", b"phaze.lan:8000")])
    assert (status, body, calls) == (200, b"ok", ["GET"])


# ---------------------------------------------------------------------------------------------
# One line at startup saying whether the check is on
# ---------------------------------------------------------------------------------------------


async def _start(middleware: RequestSecurityMiddleware) -> list[str]:
    sent: list[str] = []

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message["type"])

    await middleware({"type": "lifespan"}, None, send)
    return sent


async def _inner_lifespan(scope: dict[str, Any], receive: Any, send: Any) -> None:
    await send({"type": "lifespan.startup.complete"})
    await send({"type": "lifespan.shutdown.complete"})


async def test_startup_warns_once_when_the_check_is_off() -> None:
    with capture_logs() as logs:
        sent = await _start(RequestSecurityMiddleware(_inner_lifespan, allowed_hosts=None))
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert len(logs) == 1
    assert logs[0]["log_level"] == "warning"
    assert "host check OFF" in logs[0]["event"]
    assert "PHAZE_API_TLS_SANS is not set" in logs[0]["event"]


async def test_startup_names_the_allowed_hosts_when_the_check_is_on() -> None:
    with capture_logs() as logs:
        await _start(RequestSecurityMiddleware(_inner_lifespan, allowed_hosts=ALLOWED))
    assert len(logs) == 1
    assert logs[0]["log_level"] == "info"
    assert "host check on" in logs[0]["event"]
    assert "phaze.lan" in logs[0]["event"]


async def test_a_websocket_scope_passes_straight_through() -> None:
    """Only ``http`` is checked; phaze serves no websocket, and the lifespan has its own path above."""
    seen: list[str] = []

    async def inner(scope: dict[str, Any], receive: Any, send: Any) -> None:
        seen.append(scope["type"])

    await RequestSecurityMiddleware(inner, allowed_hosts=ALLOWED)({"type": "websocket", "headers": [(b"host", b"evil.example")]}, None, None)
    assert seen == ["websocket"]


@pytest.mark.parametrize("host", ["test:", "test:0"])
async def test_with_the_check_off_an_unreadable_own_origin_still_fails_closed(host: str) -> None:
    """Without the Host check, a Host the origin check cannot read as an origin is still refused (403).

    With the check on, the same Host never gets this far: it is a malformed Host, refused with 400.
    """
    app = _toy_app(None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post(
            "/mutate", headers={"Host": host, "Origin": "http://test", "Content-Type": "application/x-www-form-urlencoded"}, content=b"x=1"
        )
    assert response.status_code == 403
    assert app.state.calls == []
    async with AsyncClient(transport=ASGITransport(app=_toy_app()), base_url="http://test") as ac:
        assert (await ac.post("/mutate", headers={"Host": host, "Origin": "http://test"}, content=b"x=1")).status_code == 400
