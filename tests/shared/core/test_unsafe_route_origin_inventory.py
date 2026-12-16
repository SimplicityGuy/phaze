"""Every state-changing route refuses a cross-site request, with nothing written or enqueued (phaze-zfbb0).

The 2026-12-14 judge review (round 1 F5, round 2 F3) reached ``POST /execution/start``,
``/tags/{id}/write``, ``/tags/{id}/undo``, ``/junk-review/bulk``, ``/admin/runtime-config/{key}``,
``/pipeline/proposals`` and ``/pipeline/recover`` from a foreign origin and got ``200``. The guard
existed; it was opted into per route, so most routes never opted in. ``phaze.web.request_security``
now applies it to every unsafe method at once, and THIS module owns the rule.

It is built on the same route table ``test_route_reachability`` walks (``app_route_table`` over the
live ``create_app()``), so the inventory is never a hand-kept list: a route added tomorrow is in it
the moment it is registered, and it either answers the cross-site request with the guard's 403 or
this test fails naming it. The only routes not held to the 403 are the exempt ones
(``request_security.is_exempt``), and those are held to a different rule below: an unauthenticated
request must not get through them either.

What "nothing happened" is measured by, each independent of the status code:

* the request never reached a handler that opens a database session -- ``get_session`` is
  overridden with a counter that must stay at zero;
* no queue saw an enqueue -- the controller queue and every per-agent queue are fakes whose
  capture lists must stay empty;
* no table changed size -- a row count of every table in ``Base.metadata`` before and after.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select

from phaze.database import get_session
from phaze.main import create_app
from phaze.models.base import Base
from phaze.web.request_security import EXEMPT_PATHS, EXEMPT_PREFIXES, SAFE_METHODS, RequestSecurityMiddleware, is_exempt
from tests._queue_fakes import install_fake_queues
from tests._route_introspection import AppRoute, app_route_table


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession


GUARD_DETAIL = "Same-origin browser mutation required"

# The request shapes a hostile page (or a stripped-down client) can produce. Every one must be
# refused on every guarded route. Bodies are the "simple request" content types a browser sends
# cross-site with no CORS preflight -- the whole CSRF surface -- plus JSON carrying hostile
# evidence (evidence, when present, is always checked).
HOSTILE: list[tuple[str, dict[str, str], dict[str, Any]]] = [
    ("cross-site form", {"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"}, {"data": {"value": "x"}}),
    ("foreign origin, text/plain", {"Origin": "http://evil.example", "Content-Type": "text/plain"}, {"content": b'{"value": "x"}'}),
    ("foreign referer, no origin", {"Referer": "http://evil.example/page"}, {"data": {"value": "x"}}),
    ("sibling site", {"Origin": "http://test", "Sec-Fetch-Site": "same-site"}, {"data": {"value": "x"}}),
    ("no evidence, multipart", {}, {"files": {"f": ("a.txt", b"x")}}),
    ("no evidence, no body", {}, {}),
    ("foreign origin, json", {"Origin": "http://evil.example", "Content-Type": "application/json"}, {"content": b"{}"}),
]

_PARAM = re.compile(r"\{([^}:]+)(?::[^}]+)?\}")


def _concrete(path: str) -> str:
    """Fill a route template's path parameters with plausible values (a uuid for ids)."""
    return _PARAM.sub(lambda m: str(uuid.uuid4()) if m.group(1).endswith("_id") else "x", path)


def unsafe_routes(app: FastAPI) -> tuple[AppRoute, ...]:
    """Every application-owned route answering a method outside ``SAFE_METHODS``."""
    return tuple(route for route in app_route_table(app) if route.method not in SAFE_METHODS)


async def _table_sizes(session: AsyncSession) -> dict[str, int]:
    return {table.name: int(await session.scalar(select(func.count()).select_from(table)) or 0) for table in Base.metadata.sorted_tables}


class _Probe:
    """A test client over ``app`` with no default browser evidence, and the side-effect counters."""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session_opens = 0

        async def _counted_session() -> AsyncIterator[AsyncSession]:
            self.session_opens += 1
            yield session

        app.dependency_overrides[get_session] = _counted_session
        self.client = AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")
        self.controller_queue, self.task_router = install_fake_queues(self.client)

    def enqueued(self) -> list[Any]:
        return [*self.controller_queue.captured, *self.task_router.captures]

    async def not_refused(self, routes: tuple[AppRoute, ...]) -> list[str]:
        """Every (route, hostile shape) the guard did NOT refuse with its own 403."""
        leaks = []
        for route in routes:
            url = _concrete(route.path)
            for label, headers, body in HOSTILE:
                response = await self.client.request(route.method, url, headers=headers, **body)
                refused = response.status_code == 403 and response.json().get("detail") == GUARD_DETAIL
                if not refused:
                    leaks.append(f"{route} [{label}] -> {response.status_code}")
        return leaks


@pytest.fixture
async def probe(session: AsyncSession) -> AsyncIterator[_Probe]:
    p = _Probe(create_app(), session)
    async with p.client:
        yield p


async def test_every_unsafe_non_exempt_route_refuses_cross_site_with_nothing_written_or_enqueued(probe: _Probe, session: AsyncSession) -> None:
    """THE inventory: every unsafe route outside the exempt set answers every hostile shape with the guard's 403."""
    guarded = tuple(route for route in unsafe_routes(probe.app) if not is_exempt(route.path))
    # The judge's own repro list must be in the inventory -- a guard on a table that lost these
    # routes would pass vacuously.
    named = {str(route) for route in guarded}
    for expected in (
        "POST /execution/start",
        "POST /tags/{file_id}/write",
        "POST /tags/{file_id}/undo",
        "POST /junk-review/bulk",
        "POST /admin/runtime-config/{key}",
        "POST /pipeline/proposals",
        "POST /pipeline/recover",
    ):
        assert expected in named, f"{expected} is missing from the route table"
    assert len(guarded) >= 60, f"only {len(guarded)} guarded routes -- the route table looks truncated"

    before = await _table_sizes(session)

    leaks = await probe.not_refused(guarded)

    assert leaks == [], "unsafe routes that accepted a cross-site request:\n" + "\n".join(leaks)
    assert probe.session_opens == 0, "a refused request still reached a handler that opened a session"
    assert probe.enqueued() == []
    assert await _table_sizes(session) == before


async def test_exempt_routes_refuse_an_unauthenticated_request(probe: _Probe) -> None:
    """The exemption is safe only because these callers authenticate; an unauthenticated cross-site request gets nothing.

    ``POST /api/internal/deployments`` is the one exempt route not held to this here: its own
    reporter token is phaze-nc9ib's to add and test.
    """
    exempt = tuple(route for route in unsafe_routes(probe.app) if is_exempt(route.path))
    agent = tuple(route for route in exempt if route.path.startswith(EXEMPT_PREFIXES))
    assert {str(route) for route in exempt} - {str(route) for route in agent} <= {f"POST {path}" for path in EXEMPT_PATHS}
    assert len(agent) >= 20, f"only {len(agent)} agent routes -- the route table looks truncated"

    let_through = []
    for route in agent:
        response = await probe.client.request(
            route.method,
            _concrete(route.path),
            headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site", "Content-Type": "application/json"},
            content=b"{}",
        )
        if response.status_code not in (401, 403):
            let_through.append(f"{route} -> {response.status_code}")
    assert let_through == [], "exempt agent routes that did not demand a bearer token:\n" + "\n".join(let_through)
    assert probe.enqueued() == []


async def test_a_route_added_later_is_guarded_without_being_listed(probe: _Probe) -> None:
    """A new unsafe route joins the inventory by being registered, and is refused without opting in."""

    async def _new_mutation() -> dict[str, str]:  # pragma: no cover - must never run
        raise AssertionError("the guard let a cross-site request through")

    probe.app.add_api_route("/zz-new-mutation/{item_id}", _new_mutation, methods=["POST", "DELETE"])

    added = {str(route) for route in unsafe_routes(probe.app)} - {str(route) for route in unsafe_routes(create_app())}
    assert added == {"POST /zz-new-mutation/{item_id}", "DELETE /zz-new-mutation/{item_id}"}
    assert await probe.not_refused(tuple(route for route in unsafe_routes(probe.app) if route.path.startswith("/zz-new"))) == []


async def test_the_inventory_fails_when_the_guard_is_removed(session: AsyncSession) -> None:
    """Negative control: the same inventory over an app WITHOUT the middleware names the unguarded routes.

    Without this, a green inventory could mean the probe never sends what it claims to. Only the
    judge's settings route is driven through its handler here (its handler validates the value
    before writing, and this one is invalid), so the control itself writes nothing.
    """
    app = create_app()
    app.user_middleware = [m for m in app.user_middleware if m.cls is not RequestSecurityMiddleware]
    p = _Probe(app, session)
    async with p.client:
        target = tuple(route for route in unsafe_routes(app) if str(route) == "POST /admin/runtime-config/{key}")
        assert len(target) == 1
        leaks = await p.not_refused(target)
    assert leaks, "the inventory reported no leak on an app with the guard removed"
    assert all(leak.startswith("POST /admin/runtime-config/{key}") for leak in leaks)
