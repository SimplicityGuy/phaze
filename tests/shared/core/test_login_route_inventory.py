"""Every route needs an operator session unless it is on the exempt list (phaze-64ozp).

THE inventory for :class:`phaze.web.login.LoginMiddleware`. It walks the live ``create_app()`` --
every API route and method, FastAPI's own ``/docs``, ``/redoc`` and ``/openapi.json``, the
``/static`` mount and a ``/saq`` mount like the one the lifespan adds -- and sends each a request
with no session. A route that answers it without the login's refusal, and is not on the exempt list,
fails this test by name. Nothing is hand-listed except the exemptions, so a route added tomorrow is
covered the day it is registered.

"Refused before routing" is measured two ways: the response carries the middleware's
``X-Login: required`` header, and no handler opened a database session.
"""

from __future__ import annotations

import os
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
import uuid

from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
import pytest
import redis.asyncio as redis_async
from starlette.routing import Mount, Route

from phaze.database import get_session
from phaze.main import create_app
from phaze.web.login import LoginMiddleware, build_login_state, is_login_exempt
from phaze.web.saq_mount import build_saq_app
from tests._queue_fakes import FakeQueue, install_fake_queues
from tests._route_introspection import iter_effective_routes


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession


REDIS_URL = os.environ.get("PHAZE_REDIS_URL", "redis://localhost:6380/0")
PASSWORD = "test-only-operator-password"
_PARAM = re.compile(r"\{([^}:]+)(?::[^}]+)?\}")

# The whole exempt list, as served routes. Anything else must refuse a request with no session.
EXPECTED_EXEMPT_ROUTES = {
    "GET /health",
    "GET /login",
    "POST /login",
    "GET /login/status",
    "POST /api/internal/deployments",
    # The static mount answers files only; a POST there gets StaticFiles' own 405.
    "GET /static/x",
    "POST /static/x",
}


def _concrete(path: str) -> str:
    return _PARAM.sub(lambda m: str(uuid.uuid4()) if m.group(1).endswith("_id") else "x", path)


def _endpoints(app: FastAPI) -> list[tuple[str, str]]:
    """``(method, concrete path)`` for every route and mount the app serves."""
    found: list[tuple[str, str]] = []
    for route in iter_effective_routes(app):
        if isinstance(route, Mount):
            found.extend((method, f"{route.path}/x") for method in ("GET", "POST"))
        elif isinstance(route, (APIRoute, Route)):
            found.extend((method, _concrete(route.path)) for method in sorted(route.methods or {"GET"}))
    return found


async def _sweep() -> None:
    client = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        keys = [key async for key in client.scan_iter(match="phaze:login:*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


class _Probe:
    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session_opens = 0

        async def _counted() -> AsyncIterator[AsyncSession]:
            self.session_opens += 1
            yield session

        app.dependency_overrides[get_session] = _counted
        # Same-origin evidence on every request, so the origin check passes and only the login can refuse.
        self.client = AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test", headers={"Origin": "http://test"}
        )
        self.queues = install_fake_queues(self.client)

    async def send(self, method: str, path: str) -> Any:
        return await self.client.request(method, path, json={} if method not in {"GET", "HEAD", "OPTIONS"} else None)


@pytest.fixture
async def probe(session: AsyncSession) -> AsyncIterator[_Probe]:
    await _sweep()
    app = create_app()
    app.state.login = build_login_state(SimpleNamespace(operator_password=SecretStr(PASSWORD), control_env="dev", redis_url=REDIS_URL))
    # The lifespan mounts the SAQ dashboard; mount the real one over a fake queue the same way.
    app.mount("/saq", build_saq_app([FakeQueue("controller")]))
    p = _Probe(app, session)
    try:
        async with p.client:
            yield p
    finally:
        await app.state.login.aclose()
        await _sweep()


async def test_every_route_without_a_session_is_refused_unless_exempt(probe: _Probe) -> None:
    endpoints = _endpoints(probe.app)
    served = {f"{method} {path}" for method, path in endpoints}
    for expected in ("GET /saq/x", "GET /docs", "GET /openapi.json", "GET /redoc", "POST /execution/start", "GET /s/x", "GET /static/x"):
        assert expected in served, f"{expected} is missing from the walk -- the route table looks truncated"
    assert len(endpoints) >= 150, f"only {len(endpoints)} endpoints walked"

    leaks, exempt = [], set()
    for method, path in endpoints:
        if is_login_exempt(path):
            exempt.add(f"{method} {path}")
            continue
        response = await probe.send(method, path)
        if response.headers.get("x-login") != "required" or response.status_code not in (303, 401):
            leaks.append(f"{method} {path} -> {response.status_code}")

    assert leaks == [], "routes that answered without a session:\n" + "\n".join(leaks)
    assert probe.session_opens == 0, "a refused request still reached a handler"
    assert probe.queues[0].captured == []
    agent = {route for route in exempt if route.split(" ", 1)[1].startswith("/api/internal/agent/")}
    assert len(agent) >= 20
    assert exempt - agent == EXPECTED_EXEMPT_ROUTES


@pytest.mark.parametrize(
    "path",
    [
        "/api/internal/agentX",
        "/api/internal/agentX/config",
        "//s/apply",
        "/static/../s/apply",
        "/api/internal/agent/../../s/apply",
        "/api/internal/agent/%2e%2e/%2e%2e/s/apply",
        "/api/internal/agent%2F..%2F..%2Fs%2Fapply",
        "/static%2F..%2Fs%2Fapply",
        "/health/",
        "/login/x",
        "/saq/",
        "/saq/api/queues",
        "/s/apply/",
    ],
)
@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def test_no_spelling_or_method_borrows_an_exemption(probe: _Probe, path: str, method: str) -> None:
    response = await probe.send(method, path)
    assert response.headers.get("x-login") == "required", f"{method} {path} -> {response.status_code}"
    assert probe.session_opens == 0


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH"])
async def test_other_methods_on_exempt_paths_reach_no_handler(probe: _Probe, method: str) -> None:
    for path in ("/health", "/login", "/login/status"):
        response = await probe.send(method, path)
        assert response.status_code == 405, f"{method} {path} -> {response.status_code}"
    assert probe.session_opens == 0


async def test_health_agent_and_reporter_calls_work_with_no_session(
    probe: _Probe, seed_test_agent: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    health = await probe.client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    _agent, token = seed_test_agent
    whoami = await probe.client.get("/api/internal/agent/whoami", headers={"Authorization": f"Bearer {token}"})
    assert whoami.status_code == 200
    assert "x-login" not in whoami.headers

    report_token = "test-only-report-token"
    monkeypatch.setenv("PHAZE_DEPLOYMENT_REPORT_TOKEN", report_token)
    from phaze.config import get_settings

    get_settings.cache_clear()
    try:
        report = await probe.client.post(
            "/api/internal/deployments", headers={"Authorization": f"Bearer {report_token}"}, json={"host": "host-prod", "containers": []}
        )
    finally:
        get_settings.cache_clear()
    assert report.status_code == 204
    assert "x-login" not in report.headers


async def test_a_route_added_later_is_protected_without_being_listed(probe: _Probe) -> None:
    async def _new_page() -> dict[str, str]:  # pragma: no cover - must never run
        raise AssertionError("the login let a request with no session through")

    probe.app.add_api_route("/zz-new-page/{item_id}", _new_page, methods=["GET", "POST"])
    for method in ("GET", "POST"):
        response = await probe.send(method, f"/zz-new-page/{uuid.uuid4()}")
        assert response.headers.get("x-login") == "required"


async def test_the_inventory_fails_when_the_login_is_removed(session: AsyncSession) -> None:
    """Negative control: without the middleware the same walk reaches handlers."""
    app = create_app()
    app.user_middleware = [m for m in app.user_middleware if m.cls is not LoginMiddleware]
    p = _Probe(app, session)
    async with p.client:
        response = await p.send("GET", "/openapi.json")
    assert response.status_code == 200
    assert "x-login" not in response.headers
