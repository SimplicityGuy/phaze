"""Error pages inside the shell: database unreachable, page not found, and unexpected errors (phaze-c38fj).

Before this module there was no exception handler in phaze. With Postgres down most screens answered
with Starlette's bare "Internal Server Error" text (no shell, no navigation, no viewport), and an
unknown address answered with FastAPI's raw ``{"detail":"Not Found"}``.

Who gets what. The status code never changes; only the body's shape follows the caller:

* a browser page request (``Accept`` names ``text/html``, not under ``/api/``) gets the full shell
  with the message in the workspace;
* an htmx request gets a fragment. When it targets ``#stage-workspace`` (a rail or palette
  navigation) the fragment is the workspace-sized panel and the response carries
  :data:`ERROR_PAGE_HEADER`, which is the only thing ``shell/partials/action_feedback.html``'s
  ``htmx:beforeSwap`` opt-in looks for. Any other target (a row action, a dialog, a poll) gets a
  short inline message and no header, so htmx keeps its default of not swapping a 4xx/5xx and that
  element's own error handling runs, as before;
* everything else (``/api/*``, agents, health checks, ``curl``) gets JSON, never HTML.

Three rules hold the pages honest:

1. "Database unreachable" is said only when :func:`phaze.database.is_database_unavailable`
   says so. Any other exception is a logged 500 that does not mention the database.
2. Rendering an error page never touches the database. The shell is rendered with no
   ``pipeline_seed``, so the rail and header counts show a dash, and ``force_local`` is passed as
   unknown (``False``) rather than read.
3. Only an address no route matches gets the new not-found page. A route that raises its own 404
   (``Proposal not found`` and the like) keeps FastAPI's JSON answer, which its callers rely on.
   ``/s/<unknown>`` is the one route-raised 404 that gets the page, because the shell route asks for
   it explicitly via :func:`render_not_found`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from asyncpg import exceptions as pg_exc
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.websockets import WebSocketClose
import structlog

from phaze.database import is_database_unavailable
from phaze.routers.response_shape import DUAL_SHAPE_RESPONSE_HEADERS, wants_fragment
from phaze.routers.shell.stage_maps import templates
from phaze.version import APP_VERSION
from phaze.web.request_security import SECURITY_HEADERS
from phaze.web.template_globals import PALETTE_PAGE_KEYS


if TYPE_CHECKING:
    from fastapi import FastAPI, Request
    from starlette.responses import Response
    from starlette.types import Receive, Scope, Send


logger = structlog.get_logger(__name__)

ErrorKind = Literal["database", "not_found", "server"]

ERROR_PAGE_HEADER = "X-Shell-Error-Page"
"""Set only on a workspace-sized error fragment; the client swaps a 4xx/5xx into ``#stage-workspace`` only when it is present."""

STAGE_WORKSPACE_TARGET = "stage-workspace"

ERROR_STATE_PARTIAL = "shell/partials/error_state.html"

_STATUS: dict[ErrorKind, int] = {"database": 500, "not_found": 404, "server": 500}

_TITLES: dict[ErrorKind, str] = {
    "database": "Database unreachable",
    "not_found": "Page not found",
    "server": "Something went wrong",
}

_JSON_DETAIL: dict[ErrorKind, str] = {
    "database": "Database unavailable",
    "not_found": "Not Found",
    "server": "Internal Server Error",
}

# The exception types a database failure can surface as. Each is handled inside the middleware
# stack (so the security headers and telemetry still apply); anything that is not a database
# failure is re-raised from the handler and ends up at the unexpected-error handler below.
_DATABASE_ERROR_TYPES: tuple[type[Exception], ...] = (OSError, SQLAlchemyError, pg_exc.PostgresError)


def _wants_html(request: Request) -> bool:
    """A browser page or htmx request -- never an API, agent or health-check caller."""
    if request.url.path.startswith("/api/") or request.url.path == "/api":
        return False
    if request.method not in {"GET", "HEAD"}:
        # A form POST is answered with a fragment only when htmx sent it; a bare POST is a machine caller.
        return wants_fragment(request)
    return wants_fragment(request) or "text/html" in request.headers.get("accept", "")


def _stage_links() -> list[str]:
    return list(PALETTE_PAGE_KEYS)


def render_error(request: Request, kind: ErrorKind) -> Response:
    """Answer ``request`` with the ``kind`` error in the shape its caller can use, without the database."""
    status = _STATUS[kind]
    if not _wants_html(request):
        return JSONResponse({"detail": _JSON_DETAIL[kind]}, status_code=status)
    context: dict[str, Any] = {
        "request": request,
        "error_kind": kind,
        "error_title": _TITLES[kind],
        "error_path": request.url.path,
        "error_stage_links": _stage_links(),
        "document_title": _TITLES[kind],
        "stage": "",
        "stage_partial": ERROR_STATE_PARTIAL,
        "app_version": APP_VERSION,
        "oob_counts": False,
        # Unknown, not read: rendering this page must never need the database (rule 2).
        "force_local": False,
        "pipeline_seed": None,
    }
    headers = dict(DUAL_SHAPE_RESPONSE_HEADERS)
    if wants_fragment(request):
        if request.headers.get("hx-target") == STAGE_WORKSPACE_TARGET:
            headers[ERROR_PAGE_HEADER] = kind
            name = "shell/_stage_fragment.html"
        else:
            context["error_compact"] = True
            name = ERROR_STATE_PARTIAL
        return templates.TemplateResponse(request=request, name=name, context=context, status_code=status, headers=headers)
    return templates.TemplateResponse(request=request, name="shell/shell.html", context=context, status_code=status, headers=headers)


def render_not_found(request: Request) -> Response:
    """The not-found page, for a route that wants it explicitly (``/s/<unknown stage>``)."""
    return render_error(request, "not_found")


class UnmatchedAddressError(StarletteHTTPException):
    """The 404 for an address no route or mount answers -- raised only by :func:`_unmatched_address`.

    A distinct type, so the handler can tell "nothing lives here" from a route's own 404 (``Proposal
    not found``) and from a mount's (a missing ``/static`` file) without inspecting routing internals.
    """


async def _unmatched_address(scope: Scope, receive: Receive, send: Send) -> None:
    """The router's fallback for an unmatched address: the same 404 as Starlette's, under its own type."""
    if scope["type"] != "http":
        await WebSocketClose()(scope, receive, send)
        return
    raise UnmatchedAddressError(status_code=404)


async def _http_exception(request: Request, exc: Exception) -> Response:
    if not isinstance(exc, StarletteHTTPException):  # registered for HTTPException only; never reached
        raise exc
    if isinstance(exc, UnmatchedAddressError) and _wants_html(request):
        return render_error(request, "not_found")
    return await http_exception_handler(request, exc)


async def _database_error(request: Request, exc: Exception) -> Response:
    if not is_database_unavailable(exc):
        # Not ours to explain: let it reach the unexpected-error handler, which logs the traceback.
        raise exc
    logger.warning("database_unavailable", method=request.method, path=request.url.path, error=f"{type(exc).__name__}: {exc}")
    return render_error(request, "database")


def _with_security_headers(response: Response) -> Response:
    # This handler runs in Starlette's outermost error middleware, OUTSIDE RequestSecurityMiddleware,
    # so the frame and sniffing headers every other response gets must be added here by hand.
    for name, value in SECURITY_HEADERS:
        response.headers.setdefault(name, value)
    return response


async def _unexpected_error(request: Request, exc: Exception) -> Response:
    # Starlette re-raises after this handler returns, so the server logs it as well. This log line is
    # the structured one, with the request it belongs to.
    logger.error("unhandled_request_error", method=request.method, path=request.url.path, exc_info=exc)
    if not _wants_html(request):
        return _with_security_headers(PlainTextResponse("Internal Server Error", status_code=500))
    try:
        return _with_security_headers(render_error(request, "server"))
    except Exception:
        logger.exception("error_page_render_failed", path=request.url.path)
        return _with_security_headers(PlainTextResponse("Internal Server Error", status_code=500))


def install_error_handlers(app: FastAPI) -> None:
    """Register the three handlers and the unmatched-address fallback on ``app``; called once from ``create_app``."""
    app.router.default = _unmatched_address
    app.add_exception_handler(StarletteHTTPException, _http_exception)
    for exc_type in _DATABASE_ERROR_TYPES:
        app.add_exception_handler(exc_type, _database_error)
    app.add_exception_handler(Exception, _unexpected_error)
