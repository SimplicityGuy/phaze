"""The login page, the login and logout actions, and the yes/no session probe (phaze-64ozp).

The rules (what needs a session, how long one lives, the attempt limit) are in
:mod:`phaze.web.login`. ``GET /login``, ``POST /login`` and ``GET /login/status`` need no session;
``POST /logout`` does. ``POST /login`` and ``POST /logout`` are still under the same-origin check
(:mod:`phaze.web.request_security`): a browser form sends its own ``Origin``, and a script sends
JSON, which that check accepts without one.

A script logs in with::

    curl --cacert ./certs/phaze-ca.crt -c phaze.cookies -H 'Content-Type: application/json' \\
      --data @login.json https://localhost:8000/login

where ``login.json`` is ``{"password": "..."}``, and then sends ``-b phaze.cookies`` on every call.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
import structlog

from phaze.web.login import (
    ATTEMPT_WINDOW_SEC,
    DEVICE_COOKIE,
    DEVICE_LIFETIME_SEC,
    ENDED_MESSAGE,
    MAX_ATTEMPTS,
    MAX_PASSWORD_LENGTH,
    SESSION_COOKIE,
    SESSION_LIFETIME_SEC,
    UNAVAILABLE_MESSAGE,
    LoginUnavailableError,
    login_state_for,
    safe_next,
)
from phaze.web.static import static_asset_url
from phaze.web.template_globals import register_page_name_globals, register_set_glyph_globals


if TYPE_CHECKING:
    from phaze.web.login import LoginState, LoginStore


logger = structlog.get_logger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["static_url"] = static_asset_url
register_set_glyph_globals(templates.env)
register_page_name_globals(templates.env)

router = APIRouter(tags=["login"])

_MAX_BODY_BYTES = 8 * 1024
_NO_STORE = {"Cache-Control": "no-store"}

LOGGED_OUT_MESSAGE = "You are logged out."
LOGGED_OUT_EVERYWHERE_MESSAGE = "You are logged out on every device."
# A message, not a password (S105/B105 read the name).
WRONG_PASSWORD_MESSAGE = "That password is not right."  # noqa: S105  # nosec B105


def _too_many_message(retry_after: int) -> str:
    minutes = max(1, -(-retry_after // 60))
    return f"Too many tries. phaze checks at most {MAX_ATTEMPTS} passwords every {ATTEMPT_WINDOW_SEC // 60} minutes. Try again in {minutes} min."


_REASONS = {"ended": ENDED_MESSAGE, "logged_out": LOGGED_OUT_MESSAGE, "logged_out_everywhere": LOGGED_OUT_EVERYWHERE_MESSAGE}


def _wants_json(request: Request) -> bool:
    return request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json"


def _page(request: Request, *, next_target: str, message: str | None = None, error: str | None = None, status_code: int = 200) -> HTMLResponse:
    response = templates.TemplateResponse(
        request,
        "login/login.html",
        {"next_target": next_target, "message": message, "error": error},
        status_code=status_code,
        headers=_NO_STORE,
    )
    return response


def _secure(request: Request) -> bool:
    return request.url.scheme == "https"


async def _read_body(request: Request) -> dict[str, Any] | None:
    """The login body as a dict, or ``None`` when it is too big or not the declared shape."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_BODY_BYTES:
            return None
    if _wants_json(request):
        try:
            parsed = json.loads(body or b"{}")
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    try:
        fields = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True, max_num_fields=8)
    except ValueError:  # more fields than a login or logout form has
        return None
    return {name: values[0] for name, values in fields.items() if values}


async def _attempt_bucket(request: Request, store: LoginStore) -> str:
    """The device bucket when Valkey knows this browser's device cookie, else the client address.

    The address is uvicorn's: it takes ``X-Forwarded-For`` when the peer is in ``FORWARDED_ALLOW_IPS``
    (default ``127.0.0.1,::1``). So a client on the api container's own loopback, or any local program
    under a bare ``uvicorn``, can name a new address, and get a new budget, per try. Through Docker's
    published port the peer is the bridge address and the header is ignored. Accepted as low
    (implementer's decision, phaze-64ozp); docs/deployment.md says the same.
    """
    device = request.cookies.get(DEVICE_COOKIE, "")
    if device and len(device) <= 128 and await store.device_known(device):
        # nosemgrep: python.flask.security.audit.directly-returned-format-string.directly-returned-format-string -- rate-limit key, never sent to a browser.
        return f"device:{await store.record_name('device', device)}"
    host = request.client.host if request.client is not None else "unknown"
    return f"addr:{host}"


def _refuse(request: Request, *, as_json: bool, next_target: str, message: str, status_code: int, headers: dict[str, str] | None = None) -> Response:
    if as_json:
        return JSONResponse({"detail": message}, status_code=status_code, headers={**_NO_STORE, **(headers or {})})
    response = _page(request, next_target=next_target, error=message, status_code=status_code)
    response.headers.update(headers or {})
    return response


@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request,
    next: Annotated[str, Query(max_length=2048)] = "/",
    reason: Annotated[str, Query(max_length=32)] = "",
) -> Response:
    """The login form. Already logged in (or no password set): straight on to ``next``."""
    state = login_state_for(request.app)
    target = safe_next(next)
    if state.mode == "off":
        return RedirectResponse(target, status_code=303)
    token = request.cookies.get(SESSION_COOKIE, "")
    if state.mode == "on" and state.store is not None and token:
        try:
            if await state.store.session_alive(token):
                return RedirectResponse(target, status_code=303)
        except LoginUnavailableError:
            return _page(request, next_target=target, error=UNAVAILABLE_MESSAGE, status_code=503)
    return _page(request, next_target=target, message=_REASONS.get(reason))


@router.post("/login")
async def login(request: Request) -> Response:
    """Check the password and start a session: a form gets ``303`` to ``next``, JSON gets ``204`` and the cookies."""
    state: LoginState = login_state_for(request.app)
    as_json = _wants_json(request)
    body = await _read_body(request)
    next_target = safe_next(str(body.get("next", "/")) if body else "/")
    if state.mode == "off":
        return Response(status_code=204) if as_json else RedirectResponse(next_target, status_code=303)
    if state.mode == "refuse" or state.store is None:
        return _refuse(request, as_json=as_json, next_target=next_target, message=UNAVAILABLE_MESSAGE, status_code=503)
    password = body.get("password") if body else None
    if not isinstance(password, str) or not password or len(password) > MAX_PASSWORD_LENGTH:
        return _refuse(request, as_json=as_json, next_target=next_target, message="Type the operator password.", status_code=422)

    store = state.store
    try:
        bucket = await _attempt_bucket(request, store)
        # Counted BEFORE scrypt runs, atomically: a flood cannot race past the limit.
        attempts, retry_after = await store.count_attempt(bucket)
        if attempts > MAX_ATTEMPTS:
            logger.warning("login refused: too many attempts", bucket_kind=bucket.split(":", 1)[0], attempts=attempts)
            return _refuse(
                request,
                as_json=as_json,
                next_target=next_target,
                message=_too_many_message(retry_after),
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        if not await state.password_matches(password):
            logger.info("login failed: wrong password", bucket_kind=bucket.split(":", 1)[0], attempts=attempts)
            return _refuse(request, as_json=as_json, next_target=next_target, message=WRONG_PASSWORD_MESSAGE, status_code=401)
        await store.clear_attempts(bucket)
        # A new id at every login; the one this browser held before (if any) is ended, not reused.
        old = request.cookies.get(SESSION_COOKIE, "")
        if old and len(old) <= 128:
            await store.end_session(old)
        token = await store.create_session()
        new_device = None if bucket.startswith("device:") else await store.remember_device()
    except LoginUnavailableError as exc:
        # Its own words: Valkey unreachable, or an attempt counter it holds is unreadable (and how to clear it).
        return _refuse(request, as_json=as_json, next_target=next_target, message=str(exc), status_code=503)

    logger.info("login succeeded")
    response: Response = (
        Response(status_code=204, headers=_NO_STORE) if as_json else RedirectResponse(next_target, status_code=303, headers=_NO_STORE)
    )
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_LIFETIME_SEC, httponly=True, samesite="strict", secure=_secure(request), path="/")
    if new_device is not None:
        response.set_cookie(
            DEVICE_COOKIE, new_device, max_age=DEVICE_LIFETIME_SEC, httponly=True, samesite="strict", secure=_secure(request), path="/login"
        )
    return response


@router.post("/logout")
async def logout(request: Request) -> Response:
    """End this session (``everywhere=1``: every session of the current password) and go to the login page."""
    state = login_state_for(request.app)
    as_json = _wants_json(request)
    body = await _read_body(request) or {}
    everywhere = str(body.get("everywhere", "")) in {"1", "true", "on"}
    reason = "logged_out_everywhere" if everywhere else "logged_out"
    if state.mode == "on" and state.store is not None:
        try:
            if everywhere:
                ended = await state.store.end_all_sessions()
                logger.info("logged out everywhere", sessions=ended)
            else:
                token = request.cookies.get(SESSION_COOKIE, "")
                if token:
                    await state.store.end_session(token)
        except LoginUnavailableError:
            return JSONResponse({"detail": UNAVAILABLE_MESSAGE}, status_code=503, headers=_NO_STORE)
    response: Response = (
        Response(status_code=204, headers=_NO_STORE) if as_json else RedirectResponse(f"/login?reason={reason}", status_code=303, headers=_NO_STORE)
    )
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict", secure=_secure(request))
    return response


@router.get("/login/status")
async def login_status(request: Request) -> JSONResponse:
    """``{"logged_in": true|false}`` and nothing else: the shell asks this after an event stream fails."""
    state = login_state_for(request.app)
    if state.mode == "off":
        return JSONResponse({"logged_in": True}, headers=_NO_STORE)
    token = request.cookies.get(SESSION_COOKIE, "")
    if state.mode != "on" or state.store is None or not token:
        return JSONResponse({"logged_in": False}, headers=_NO_STORE)
    try:
        alive = await state.store.session_alive(token)
    except LoginUnavailableError:
        return JSONResponse({"logged_in": False}, status_code=503, headers=_NO_STORE)
    return JSONResponse({"logged_in": alive}, headers=_NO_STORE)
