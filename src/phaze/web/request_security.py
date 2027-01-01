"""One same-origin check for every state-changing request, plus frame and sniffing headers (phaze-zfbb0).

WHY THIS EXISTS
---------------
The 2026-12-14 judge review (round 1 F5, round 2 F3) sent ``Origin: http://evil.example`` and
``Sec-Fetch-Site: cross-site`` at the operator surface and got ``200`` from ``POST /execution/start``,
``/tags/{id}/write``, ``/tags/{id}/undo``, ``/junk-review/bulk`` (quarantine),
``/admin/runtime-config/llm_model`` (row written), ``/pipeline/proposals`` and ``/pipeline/recover``.
The guard that refuses those requests already existed (:func:`require_same_origin_form`), but it was
opted into route by route, so the routes that move files were the ones without it. A per-route
opt-in fails open for every route nobody remembered; this middleware inverts the default, so a new
route is guarded the moment it is registered.

THE RULE
--------
* Every request whose method is not ``GET``/``HEAD``/``OPTIONS`` runs
  :func:`require_companion_command_origin` before routing: browser evidence (``Origin``, else
  ``Referer``, else ``Sec-Fetch-Site``) must name this server's own origin. A request with **no**
  browser evidence passes only when its ``Content-Type`` is ``application/json`` -- a browser cannot
  send that cross-origin without a CORS preflight, and phaze enables no CORS. Form, multipart,
  ``text/plain`` and body-less requests need same-origin evidence.
* Exempt: ``/api/internal/agent/*`` (bearer-authenticated remote-agent API, never a browser),
  ``/api/internal/deployments`` (the host-side reporter; its own token, phaze-nc9ib) and
  ``/health`` (orchestrator probe). The inventory test
  ``tests/shared/core/test_unsafe_route_origin_inventory.py`` owns the rule: it sends every other
  unsafe route a cross-site request and requires a 403 with nothing written or enqueued.
* Every response carries ``Content-Security-Policy: frame-ancestors 'none'``,
  ``X-Frame-Options: DENY``, ``X-Content-Type-Options: nosniff`` and
  ``Referrer-Policy: same-origin``. A full CSP is out of scope (Alpine's evaluator and the inline
  scripts need ``unsafe-eval``/``unsafe-inline`` first). A header a handler already set is kept.

THE HOST CHECK (phaze-ggg10)
----------------------------
The origin check compares ``Origin`` with the request's own ``Host``, so on its own it trusts any
Host: a page served from ``evil.example`` whose name is re-pointed (DNS rebinding) at this server
sends ``Host: evil.example`` and ``Origin: http://evil.example``, and the two match. The 2026-12-26
re-judge (round 3, F7) approved a proposal exactly that way. So before the origin check, every
request -- ``GET`` included -- must name phaze itself in its one ``Host`` header:

* The names are ``PHAZE_API_TLS_SANS`` (the certificate's names), ``PHAZE_API_HOST``, and always
  ``localhost``, ``127.0.0.1``, ``[::1]`` and ``api``; see
  :func:`phaze.routers.request_guards.allowed_api_hosts`. The port is ignored.
* A missing, doubled or malformed ``Host`` gets the same ``400``. ``X-Forwarded-Host`` and
  ``Forwarded`` are never read.
* ``/health`` is exempt, so a probe that addresses the server by its IP keeps working.
* The check is on whenever ``PHAZE_API_TLS_SANS`` is present in the environment. The container
  entrypoint always sets it and ``docker-compose.dev.yml`` sets it for ``just up-dev``; the test
  clients (``http://test``) leave it absent, and the middleware logs one warning at startup when
  it is off.

The login check (phaze-64ozp) belongs after both checks and before routing: add its middleware
BEFORE this one in ``phaze.main.create_app`` (Starlette runs the last-added middleware first).

Pure ASGI, like ``TelemetryMiddleware``, so a refused request never reads its body and an allowed
one is not buffered.
"""

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from fastapi import HTTPException
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
import structlog

from phaze.routers.request_guards import API_NAMES_SETTING, host_is_allowed, parse_host_header, require_companion_command_origin


__all__ = [
    "EXEMPT_PATHS",
    "EXEMPT_PREFIXES",
    "HOST_CHECK_EXEMPT_PATHS",
    "SAFE_METHODS",
    "SECURITY_HEADERS",
    "RequestSecurityMiddleware",
    "is_exempt",
    "unknown_host_message",
]


logger = structlog.get_logger(__name__)


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
"""Methods that never pass through the origin check. Everything else is treated as state-changing."""

EXEMPT_PREFIXES: tuple[str, ...] = ("/api/internal/agent/",)
"""Path prefixes whose callers are not browsers and authenticate with a bearer token."""

EXEMPT_PATHS = frozenset({"/api/internal/deployments", "/health"})
"""Exact paths exempt from the origin check (the deployment reporter and the liveness probe)."""

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("content-security-policy", "frame-ancestors 'none'"),
    ("x-frame-options", "DENY"),
    ("x-content-type-options", "nosniff"),
    ("referrer-policy", "same-origin"),
)
"""Header-only hardening sent on every response: no framing, no MIME sniffing, no cross-site referrer."""


HOST_CHECK_EXEMPT_PATHS = frozenset({"/health"})
"""Paths that skip the Host check: the liveness probe, which may address the server by any IP."""

_BAD_HOST_HEADER = "phaze needs exactly one valid Host header. The request had none, more than one, or one it could not read.\n"


def unknown_host_message(host: str) -> str:
    """The 400 body for a Host phaze does not answer to: it names the name and the setting that adds it."""
    shown = host if len(host) <= 100 else f"{host[:100]}..."
    return (
        f"phaze does not answer to the name {shown!r}. It answers to the names in {API_NAMES_SETTING} and PHAZE_API_HOST, "
        f"and to localhost, 127.0.0.1, [::1] and api. To open phaze by this name, add it to {API_NAMES_SETTING} in .env "
        "and restart the api service (the certificate is re-issued with the new name).\n"
    )


def _host_refusal(scope: dict[str, Any], allowed: frozenset[str]) -> str | None:
    """The 400 body when the request's one ``Host`` header does not name phaze, else ``None``."""
    values = [value for name, value in scope.get("headers", ()) if name.lower() == b"host"]
    if len(values) != 1:
        return _BAD_HOST_HEADER
    host = parse_host_header(values[0].decode("latin-1"))
    if host is None:
        return _BAD_HOST_HEADER
    return None if host_is_allowed(host, allowed) else unknown_host_message(host)


def is_exempt(path: str) -> bool:
    """Whether ``path`` is a non-browser endpoint the origin check deliberately skips."""
    return path in EXEMPT_PATHS or path.startswith(EXEMPT_PREFIXES)


class RequestSecurityMiddleware:
    """Refuse requests to a name phaze does not own and cross-site state-changing requests; add the hardening headers.

    ``allowed_hosts`` is :func:`phaze.routers.request_guards.allowed_api_hosts`: ``None`` switches
    the Host check off (the setting is absent), a set switches it on.
    """

    def __init__(self, app: Callable[..., Awaitable[None]], allowed_hosts: frozenset[str] | None = None) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts

    def _log_host_check(self) -> None:
        """One line at startup saying whether the Host check is on, so nobody runs without it unknowingly."""
        if self.allowed_hosts is None:
            logger.warning(
                f"host check OFF: {API_NAMES_SETTING} is not set, so the api answers to any Host name. "
                "The container entrypoint and docker-compose.dev.yml set it; a bare uvicorn does not."
            )
        else:
            logger.info(f"host check on: the api answers only to {', '.join(sorted(self.allowed_hosts))}")

    async def _lifespan(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        """Pass the lifespan through, logging the Host check's state once the app reports startup complete.

        Logged then, not at construction, because the app configures logging during its own startup.
        """

        async def _send(message: MutableMapping[str, Any]) -> None:
            if message.get("type") == "lifespan.startup.complete":
                self._log_host_check()
            await send(message)

        await self.app(scope, receive, _send)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def _send(message: MutableMapping[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS:
                    if name not in headers:
                        headers.append(name, value)
            await send(message)

        path = str(scope.get("path", ""))
        if self.allowed_hosts is not None and path not in HOST_CHECK_EXEMPT_PATHS:
            refusal = _host_refusal(scope, self.allowed_hosts)
            if refusal is not None:
                await PlainTextResponse(refusal, status_code=400)(scope, receive, _send)
                return

        if str(scope.get("method", "")).upper() not in SAFE_METHODS and not is_exempt(path):
            try:
                require_companion_command_origin(Request(scope))
            except HTTPException as denied:
                await JSONResponse({"detail": denied.detail}, status_code=denied.status_code)(scope, receive, _send)
                return

        await self.app(scope, receive, _send)
