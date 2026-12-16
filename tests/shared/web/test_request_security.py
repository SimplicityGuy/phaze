"""What the same-origin middleware lets through, and the hardening headers (phaze-zfbb0).

The refusal half -- every unsafe route refuses a cross-site request -- is owned by
``tests/shared/core/test_unsafe_route_origin_inventory.py``. This module pins the other half: the
requests the operator's own pages and the programmatic API send must keep working, and every
response carries the four frame/sniffing headers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from httpx import ASGITransport, AsyncClient
import pytest

from phaze.web.request_security import SECURITY_HEADERS, RequestSecurityMiddleware, is_exempt
from tests._background_drain import drain_router_background_tasks
from tests._same_origin import SAME_ORIGIN


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


EXPECTED_HEADERS = {
    "content-security-policy": "frame-ancestors 'none'",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
}


def _toy_app() -> FastAPI:
    """A minimal app behind the middleware, whose handlers record that they ran."""
    app = FastAPI()
    app.add_middleware(RequestSecurityMiddleware)
    app.state.calls = []

    @app.api_route("/mutate", methods=["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"])
    async def mutate(request: Request) -> PlainTextResponse:
        request.app.state.calls.append(request.method)
        return PlainTextResponse("ok")

    @app.post("/framed")
    async def framed(request: Request) -> HTMLResponse:
        request.app.state.calls.append("framed")
        return HTMLResponse("<p>x</p>", headers={"X-Frame-Options": "SAMEORIGIN"})

    @app.post("/api/internal/agent/thing")
    async def agent_thing(request: Request) -> PlainTextResponse:
        request.app.state.calls.append("agent")
        return PlainTextResponse("ok")

    @app.post("/api/internal/deployments")
    async def deployments(request: Request) -> PlainTextResponse:
        request.app.state.calls.append("deployments")
        return PlainTextResponse("ok")

    return app


@pytest.fixture
async def toy() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=_toy_app()), base_url="http://test") as ac:
        yield ac


def _calls(client: AsyncClient) -> list[str]:
    return client._transport.app.state.calls  # type: ignore[attr-defined,no-any-return]


# ---------------------------------------------------------------------------------------------
# Acceptance: the four headers on GET /
# ---------------------------------------------------------------------------------------------


async def test_get_root_carries_the_four_hardening_headers(client: AsyncClient) -> None:
    response = await client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    for name, value in EXPECTED_HEADERS.items():
        assert response.headers.get(name) == value, name


async def test_a_refused_request_and_an_htmx_partial_carry_the_headers_too(client: AsyncClient) -> None:
    refused = await client.post("/execution/start", headers={"Origin": "http://evil.example"})
    assert refused.status_code == 403
    partial = await client.get("/admin/runtime-config/_table", headers={"HX-Request": "true"})
    assert partial.status_code == 200
    for response in (refused, partial):
        for name, value in EXPECTED_HEADERS.items():
            assert response.headers.get(name) == value, name


def test_the_module_constant_is_the_contract_this_suite_checks() -> None:
    assert dict(SECURITY_HEADERS) == EXPECTED_HEADERS


async def test_a_header_the_handler_set_is_kept_not_duplicated(toy: AsyncClient) -> None:
    response = await toy.post("/framed", headers={"Origin": SAME_ORIGIN})
    assert response.status_code == 200
    assert response.headers.get_list("x-frame-options") == ["SAMEORIGIN"]
    assert response.headers["x-content-type-options"] == "nosniff"


# ---------------------------------------------------------------------------------------------
# Acceptance: same-origin HTMX form posts and header-less JSON still work
# ---------------------------------------------------------------------------------------------


SAME_ORIGIN_EVIDENCE: list[dict[str, str]] = [
    # What a same-origin htmx form post from the app's own page carries in a modern browser.
    {"Origin": SAME_ORIGIN, "Sec-Fetch-Site": "same-origin", "HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded"},
    # Origin alone (Fetch Metadata absent: an older browser).
    {"Origin": SAME_ORIGIN, "Content-Type": "application/x-www-form-urlencoded"},
    # No Origin, same-origin Referer.
    {"Referer": f"{SAME_ORIGIN}/s/execute", "Content-Type": "application/x-www-form-urlencoded"},
    # Fetch Metadata alone.
    {"Sec-Fetch-Site": "same-origin", "Content-Type": "multipart/form-data; boundary=x"},
    # Header-less JSON: the programmatic API contract (curl, scripts).
    {"Content-Type": "application/json"},
    {"Content-Type": "Application/JSON; charset=utf-8"},
]


@pytest.mark.parametrize("headers", SAME_ORIGIN_EVIDENCE)
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_same_origin_and_headerless_json_requests_reach_the_handler(toy: AsyncClient, method: str, headers: dict[str, str]) -> None:
    response = await toy.request(method, "/mutate", headers=headers, content=b"")
    assert response.status_code == 200, response.text
    assert _calls(toy) == [method]


REFUSED: list[dict[str, str]] = [
    {"Origin": "http://evil.example", "Content-Type": "application/x-www-form-urlencoded"},
    {"Content-Type": "text/plain"},
    {},
    # JSON with hostile evidence is checked, not waved through.
    {"Origin": "http://evil.example", "Content-Type": "application/json"},
    {"Sec-Fetch-Site": "cross-site", "Content-Type": "application/json"},
]


@pytest.mark.parametrize("headers", REFUSED)
async def test_refused_requests_never_reach_the_handler(toy: AsyncClient, headers: dict[str, str]) -> None:
    response = await toy.post("/mutate", headers=headers, content=b"")
    assert response.status_code == 403
    assert response.json() == {"detail": "Same-origin browser mutation required"}
    assert _calls(toy) == []


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
async def test_safe_methods_are_never_checked(toy: AsyncClient, method: str) -> None:
    response = await toy.request(method, "/mutate", headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 200
    assert _calls(toy) == [method]


@pytest.mark.parametrize("path", ["/api/internal/agent/thing", "/api/internal/deployments"])
async def test_exempt_paths_skip_the_check(toy: AsyncClient, path: str) -> None:
    response = await toy.post(path, headers={"Origin": "http://evil.example"}, content=b"x")
    assert response.status_code == 200
    assert len(_calls(toy)) == 1


@pytest.mark.parametrize(
    ("path", "exempt"),
    [
        ("/health", True),
        ("/api/internal/deployments", True),
        ("/api/internal/agent/files", True),
        ("/api/internal/deployments/", False),
        ("/api/internal/agentx/files", False),
        ("/api/internal/agent", False),
        ("/healthz", False),
        ("/execution/start", False),
    ],
)
def test_the_exempt_set_is_exact(path: str, exempt: bool) -> None:
    assert is_exempt(path) is exempt


async def test_non_http_scopes_pass_straight_through() -> None:
    seen: list[str] = []

    async def inner(scope: dict[str, Any], receive: Any, send: Any) -> None:
        seen.append(scope["type"])

    await RequestSecurityMiddleware(inner)({"type": "lifespan"}, None, None)
    assert seen == ["lifespan"]


async def test_headerless_json_to_the_public_api_still_enqueues(client: AsyncClient) -> None:
    """``/api/v1/*`` scripts send no browser evidence; with a JSON content type they still work."""
    del client.headers["Origin"]
    response = await client.post("/api/v1/analyze", headers={"Content-Type": "application/json"})
    assert response.status_code == 200, response.text
    assert "enqueued" in response.json()
    await drain_router_background_tasks()

    # The same call with no content type is a body-less "simple" request a page could forge: refused.
    refused = await client.post("/api/v1/analyze")
    assert refused.status_code == 403
