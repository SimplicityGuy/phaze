"""Database-down, not-found and unexpected-error pages inside the shell (phaze-c38fj).

Acceptance criteria and the tests that cover them:

* database unreachable -> every /s/ screen is the shell with a plain message and how to check it:
  ``test_every_screen_shows_the_database_page_when_postgres_is_unreachable`` (the whole stage list),
  plus the fragment / row-action / poll / API / health shapes next to it.
* unknown page -> 404 in the shell with links to the stages; unknown /api/ path -> JSON 404:
  ``test_unknown_address_*`` and ``test_unknown_stage_*``.
* Dedupe and Cue show a dash when their read fails: ``test_dedupe_*`` / ``test_cue_*``.
* an unrelated exception is logged with its traceback and is not called a database problem:
  ``test_unrelated_exception_*`` and the ``is_database_unavailable`` unit tests.

The unreachable database is real, not mocked: an engine pointed at a loopback port nothing listens
on, so the exception is whatever asyncpg and SQLAlchemy actually raise.
"""

from __future__ import annotations

import re
import socket
from typing import TYPE_CHECKING, Any

from asyncpg import exceptions as pg_exc
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from structlog.testing import capture_logs

from phaze.database import get_session, is_database_unavailable
from phaze.main import create_app
from phaze.routers.shell import STAGE_PARTIALS, UTILITY_PANES, stage_context as shell_stage_context
from phaze.routers.shell.error_pages import ERROR_PAGE_HEADER
from phaze.web.request_security import SECURITY_HEADERS
from phaze.web.template_globals import PALETTE_PAGE_KEYS
from tests._queue_fakes import install_fake_queues
from tests._same_origin import SAME_ORIGIN_HEADERS


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


_ALL_SCREENS = [*STAGE_PARTIALS, *UTILITY_PANES]
_HTML = {"Accept": "text/html,application/xhtml+xml"}
_NAV_FRAGMENT = {"HX-Request": "true", "HX-Target": "stage-workspace"}


def _closed_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
async def down_client() -> AsyncGenerator[AsyncClient]:
    """A client whose database is unreachable: every connection attempt is refused."""
    engine = create_async_engine(f"postgresql+asyncpg://phaze:phaze@127.0.0.1:{_closed_loopback_port()}/phaze_down_test", pool_pre_ping=True)

    async def _session() -> AsyncGenerator[AsyncSession]:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_session] = _session
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test", headers=SAME_ORIGIN_HEADERS) as client:
        install_fake_queues(client)
        yield client
    await engine.dispose()


@pytest.fixture
async def lenient_client(session: AsyncSession) -> AsyncGenerator[AsyncClient]:
    """The normal test client, but an unhandled exception comes back as the response instead of raising."""
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test", headers=SAME_ORIGIN_HEADERS) as client:
        install_fake_queues(client)
        yield client


def _assert_database_page(body: str) -> None:
    assert "Database unreachable" in body
    assert "docker compose ps postgres" in body
    assert "Internal Server Error" not in body


# ---------------------------------------------------------------- database unreachable


@pytest.mark.parametrize("stage", _ALL_SCREENS)
async def test_every_screen_shows_the_database_page_when_postgres_is_unreachable(down_client: AsyncClient, stage: str) -> None:
    response = await down_client.get(f"/s/{stage}", headers=_HTML)

    assert response.status_code == 500
    assert response.headers["x-frame-options"] == "DENY"
    body = response.text
    _assert_database_page(body)
    # The whole shell: document, viewport, rail and workspace, so the operator can still navigate.
    assert "<html" in body
    assert 'name="viewport"' in body
    assert 'id="stage-workspace"' in body
    assert 'data-rail-stage="summary"' in body
    # Rendered without the database: the rail counts are dashes, not numbers.
    assert re.search(r'data-rail-stage="discover".*?>\s*—\s*</span>', body, re.S)


async def test_root_shows_the_database_page_when_postgres_is_unreachable(down_client: AsyncClient) -> None:
    response = await down_client.get("/", headers=_HTML)
    assert response.status_code == 500
    _assert_database_page(response.text)


async def test_rail_navigation_gets_a_workspace_fragment_that_htmx_is_told_to_swap(down_client: AsyncClient) -> None:
    response = await down_client.get("/s/dedupe", headers=_NAV_FRAGMENT)

    assert response.status_code == 500
    assert response.headers[ERROR_PAGE_HEADER] == "database"
    assert "<html" not in response.text
    assert '<h1 tabindex="-1"' in response.text
    _assert_database_page(response.text)


async def test_a_row_action_with_the_database_down_is_not_swapped_in_as_a_page(down_client: AsyncClient) -> None:
    response = await down_client.post(
        "/duplicates/" + "a" * 64 + "/review",
        data={"canonical_id": "00000000-0000-0000-0000-000000000001"},
        headers={"HX-Request": "true", "HX-Target": "dupe-group-" + "a" * 64},
    )

    assert response.status_code == 500
    assert ERROR_PAGE_HEADER not in response.headers
    assert "<html" not in response.text
    assert '<h1 tabindex="-1"' not in response.text
    assert "Database unreachable" in response.text


async def test_a_background_poll_with_the_database_down_is_not_swapped_in_as_a_page(down_client: AsyncClient) -> None:
    response = await down_client.get("/pipeline/stats", headers={"HX-Request": "true", "HX-Target": "pipeline-stats-poll"})

    assert ERROR_PAGE_HEADER not in response.headers
    assert "<html" not in response.text
    assert '<h1 tabindex="-1"' not in response.text


async def test_machine_callers_get_json_not_html_when_the_database_is_down(down_client: AsyncClient) -> None:
    api = await down_client.get("/api/internal/agent/whoami", headers={"Authorization": "Bearer not-a-real-token", **_HTML})
    health = await down_client.get("/health")

    for response in (api, health):
        assert response.status_code == 500
        assert response.headers["content-type"].startswith("application/json")
        assert response.json() == {"detail": "Database unavailable"}


# ---------------------------------------------------------------- not found


async def test_unknown_address_is_a_404_inside_the_shell_with_links_to_every_stage(client: AsyncClient) -> None:
    response = await client.get("/nope", headers=_HTML)

    assert response.status_code == 404
    body = response.text
    assert "<html" in body
    assert 'id="stage-workspace"' in body
    assert "Page not found" in body
    assert "<code" in body and "/nope" in body
    for key in PALETTE_PAGE_KEYS:
        assert f'<li><a href="/s/{key}"' in body, key


async def test_unknown_stage_is_a_404_inside_the_shell(client: AsyncClient) -> None:
    response = await client.get("/s/nope", headers=_HTML)

    assert response.status_code == 404
    assert "Page not found" in response.text
    assert '<li><a href="/s/summary"' in response.text


async def test_unknown_stage_fragment_for_the_workspace_is_swappable(client: AsyncClient) -> None:
    response = await client.get("/s/nope", headers=_NAV_FRAGMENT)

    assert response.status_code == 404
    assert response.headers[ERROR_PAGE_HEADER] == "not_found"
    assert "<html" not in response.text


async def test_unknown_api_path_is_still_a_json_404(client: AsyncClient) -> None:
    response = await client.get("/api/nope", headers=_HTML)

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


@pytest.mark.parametrize(
    ("method", "path", "headers"),
    [
        ("GET", "/nope", {"Accept": "application/json"}),
        ("GET", "/nope", {"Accept": "*/*"}),
        ("HEAD", "/nope", {}),
        ("GET", "/static/nope.css", _HTML),
        ("POST", "/nope", {"Content-Type": "application/json"}),
    ],
)
async def test_machine_callers_of_unknown_addresses_do_not_get_html(client: AsyncClient, method: str, path: str, headers: dict[str, str]) -> None:
    response = await client.request(method, path, headers=headers)

    assert response.status_code == 404
    assert not response.headers.get("content-type", "").startswith("text/html")


async def test_a_route_raised_404_keeps_its_own_json_answer(client: AsyncClient) -> None:
    response = await client.get("/audit/00000000-0000-0000-0000-000000000001/detail", headers=_HTML)

    assert response.status_code == 404
    assert response.json() == {"detail": "Audit log entry not found"}


# ---------------------------------------------------------------- unrelated exceptions


async def test_unrelated_exception_is_a_logged_500_and_not_called_a_database_problem(
    lenient_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _broken(*_args: Any) -> dict[str, Any]:
        msg = "a programming error"
        raise RuntimeError(msg)

    monkeypatch.setitem(shell_stage_context._STAGE_CONTEXT_BUILDERS, "cue", _broken)
    with capture_logs() as logs:
        response = await lenient_client.get("/s/cue", headers=_HTML)

    assert response.status_code == 500
    assert "Something went wrong" in response.text
    assert "Database unreachable" not in response.text
    # Built outside RequestSecurityMiddleware, so the handler must add the hardening headers itself.
    for name, value in SECURITY_HEADERS:
        assert response.headers[name] == value
    assert "database_unavailable" not in [entry["event"] for entry in logs]
    [entry] = [entry for entry in logs if entry["event"] == "unhandled_request_error"]
    assert entry["log_level"] == "error"
    assert entry["path"] == "/s/cue"
    exc = entry["exc_info"]
    assert isinstance(exc, RuntimeError)
    assert exc.__traceback__ is not None


async def test_a_query_error_is_not_called_a_database_problem(lenient_client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _bad_query(_request: Any, session: AsyncSession, _stage: str) -> dict[str, Any]:
        await session.execute(text("SELECT * FROM no_such_table_c38fj"))
        return {}

    monkeypatch.setitem(shell_stage_context._STAGE_CONTEXT_BUILDERS, "cue", _bad_query)
    with capture_logs() as logs:
        response = await lenient_client.get("/s/cue", headers=_HTML)

    assert response.status_code == 500
    assert "Database unreachable" not in response.text
    assert any(entry["event"] == "unhandled_request_error" for entry in logs)


async def _refused_connect_error() -> BaseException:
    engine = create_async_engine(f"postgresql+asyncpg://phaze:phaze@127.0.0.1:{_closed_loopback_port()}/phaze_down_test")
    try:
        async with engine.connect():
            pass
    except Exception as exc:
        return exc
    finally:
        await engine.dispose()
    pytest.fail("connecting to a closed port did not fail")


async def test_a_refused_connection_from_the_driver_is_database_unavailable() -> None:
    assert is_database_unavailable(await _refused_connect_error())


def test_the_same_os_error_from_elsewhere_is_not_database_unavailable() -> None:
    try:
        raise ConnectionRefusedError(61, "Connect call failed")  # e.g. a Valkey or agent client, not Postgres
    except ConnectionRefusedError as exc:
        assert not is_database_unavailable(exc)


@pytest.mark.parametrize(
    "exc",
    [
        IntegrityError("INSERT", {}, Exception("duplicate key")),
        PoolTimeoutError("QueuePool limit reached"),
        FileNotFoundError("missing.txt"),
        RuntimeError("bug"),
    ],
)
def test_other_failures_are_not_database_unavailable(exc: BaseException) -> None:
    assert not is_database_unavailable(exc)


@pytest.mark.parametrize(
    "cause", [pg_exc.CannotConnectNowError("starting up"), pg_exc.AdminShutdownError("shutdown"), pg_exc.ConnectionDoesNotExistError("closed")]
)
def test_server_going_away_is_database_unavailable(cause: BaseException) -> None:
    wrapped = DBAPIError("SELECT 1", {}, Exception("driver"))
    wrapped.__cause__ = cause
    assert is_database_unavailable(wrapped)


def test_a_connection_the_dialect_invalidated_is_database_unavailable() -> None:
    assert is_database_unavailable(DBAPIError("SELECT 1", {}, Exception("lost"), connection_invalidated=True))


# ---------------------------------------------------------------- Dedupe and Cue: unknown is a dash


async def test_dedupe_shows_a_dash_not_zero_when_its_read_fails(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fail(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        msg = "group read failed"
        raise RuntimeError(msg)

    monkeypatch.setattr("phaze.services.review.find_duplicate_groups_with_metadata", _fail)
    response = await client.get("/s/dedupe", headers=_NAV_FRAGMENT)

    assert response.status_code == 200
    body = response.text
    assert "Duplicate groups could not be read" in body
    assert "No duplicates found" not in body
    assert "Showing — of" in body


async def test_dedupe_load_more_says_the_read_failed_instead_of_ending_the_list(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fail(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        msg = "group read failed"
        raise RuntimeError(msg)

    monkeypatch.setattr("phaze.services.review.find_duplicate_groups_with_metadata", _fail)
    response = await client.get("/duplicates/groups?offset=100", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert "More duplicate groups could not be read" in response.text
    assert 'hx-get="/duplicates/groups?offset=100"' in response.text
    assert "stage-workspace-subcount" not in response.text


async def test_cue_shows_a_dash_not_zero_when_its_read_fails(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail() -> Any:
        msg = "cue read failed"
        raise RuntimeError(msg)

    monkeypatch.setattr("phaze.services.review.gated_tracklist_stmt", _fail)
    response = await client.get("/s/cue", headers=_NAV_FRAGMENT)

    assert response.status_code == 200
    body = response.text
    assert "Legacy tracklists could not be read" in body
    assert "— legacy tracklists" in body
    assert "0 legacy tracklists" not in body


async def test_cue_still_counts_real_zero_as_zero(client: AsyncClient) -> None:
    response = await client.get("/s/cue", headers=_NAV_FRAGMENT)

    assert "0 legacy tracklists" in response.text
    assert "could not be read" not in response.text
