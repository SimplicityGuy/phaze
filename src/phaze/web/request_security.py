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

Pure ASGI, like ``TelemetryMiddleware``, so a refused request never reads its body and an allowed
one is not buffered.
"""

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from fastapi import HTTPException
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse

from phaze.routers.request_guards import require_companion_command_origin


__all__ = ["EXEMPT_PATHS", "EXEMPT_PREFIXES", "SAFE_METHODS", "SECURITY_HEADERS", "RequestSecurityMiddleware", "is_exempt"]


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


def is_exempt(path: str) -> bool:
    """Whether ``path`` is a non-browser endpoint the origin check deliberately skips."""
    return path in EXEMPT_PATHS or path.startswith(EXEMPT_PREFIXES)


class RequestSecurityMiddleware:
    """Refuse cross-site state-changing requests before routing; add the hardening headers to every response."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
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

        if str(scope.get("method", "")).upper() not in SAFE_METHODS and not is_exempt(str(scope.get("path", ""))):
            try:
                require_companion_command_origin(Request(scope))
            except HTTPException as denied:
                await JSONResponse({"detail": denied.detail}, status_code=denied.status_code)(scope, receive, _send)
                return

        await self.app(scope, receive, _send)
