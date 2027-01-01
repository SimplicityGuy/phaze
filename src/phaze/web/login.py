"""One shared operator password in front of every page and action (phaze-64ozp).

WHY THIS EXISTS
---------------
The 2026-12-26 re-judge (round 3, F6) showed that anyone who can reach phaze can edit a proposal,
approve it and start Execute with three ``curl`` calls. Operator decision, 2026-12-27. Question as
put: *"Add a shared password? Today, any device on your network that can reach phaze can approve
changes and start Execute."* Answer as given, verbatim: *"yes to all"* (it answered four questions;
durable record: epic ``phaze-yflu8``). Everything below -- scrypt, Valkey sessions, the attempt
limit, the names and the numbers -- is the **implementer's decision** (phaze-64ozp), not the
operator's.

THE RULE
--------
* **Deny by default.** :class:`LoginMiddleware` runs before routing, after the Host and same-origin
  checks (:mod:`phaze.web.request_security`). Every path needs a session except
  :func:`is_login_exempt`'s short list: ``/health``, ``/static/...``, ``/login``,
  ``/login/status``, ``/api/internal/agent/...`` and ``/api/internal/deployments`` (the last two keep
  their own bearer tokens). A route added tomorrow is protected the moment it is registered, and so
  is the ``/saq`` mount the lifespan adds.
* **The password** is ``PHAZE_OPERATOR_PASSWORD`` (or ``PHAZE_OPERATOR_PASSWORD_FILE``; an empty
  ``PHAZE_OPERATOR_PASSWORD`` beside it counts as unset, so the file is read). One of only spaces
  is refused; one under :data:`MIN_PASSWORD_LENGTH` characters starts, with a warning at startup. The process keeps only a scrypt key of it under a random
  per-process salt; an attempt is checked by scrypt plus :func:`hmac.compare_digest`, off the event
  loop, at most :data:`SCRYPT_CONCURRENCY` at a time.
* **A session** is a random 256-bit id in an ``HttpOnly``, ``SameSite=Strict`` cookie (``Secure``
  on HTTPS). Valkey holds only ``HMAC(record key, id)``. The record key is scrypt over the password
  and this install's random salt (:func:`derive_record_key`, :class:`LoginStore`) and lives only in
  this process, so changing the password ends every session and every known device at once, and
  nothing in Valkey depends on the password alone: a passive reader holds nothing to test a guess
  against. Accepted as low risk: a client that can run ``MONITOR`` on Valkey AND send phaze a cookie
  it chose sees the HMAC of an id it knows, and can test guesses at scrypt cost each, for this
  install only (a long passphrase answers it; the docs suggest 24 random bytes). It cannot simply
  SET the name it saw: a record counts only when its value is a second HMAC phaze never sends for
  an unknown id (:meth:`LoginStore.record_value`). A writer to Valkey
  (the file servers hold its password) can end sessions, delete attempt counters or set a salt it
  knows; none of that gives access by itself, because no record matches without the password. Its life is **fixed**: :data:`SESSION_LIFETIME_SEC`
  (7 days) from the login, never extended by use -- a 5-second poll would otherwise keep a session
  alive for ever. Logging out deletes it; "log out everywhere" deletes every session of the
  current password. A new id is minted at every login.
* **Attempts** are counted BEFORE scrypt runs, in one atomic Valkey step that sets the expiry with
  the first count, so a flood can neither race past the limit nor leave a key that never expires.
  :data:`MAX_ATTEMPTS` per :data:`ATTEMPT_WINDOW_SEC`, per *bucket*. The bucket is the browser's
  device cookie when Valkey knows it (one is given after the first good login, and lives
  :data:`DEVICE_LIFETIME_SEC`), else the client address. Behind Docker every client can arrive from
  one address, so keying on the address alone would let anybody lock the operator out by typing
  wrong passwords; with the device bucket, a flood can only block browsers that never logged in.
  A made-up or expired device cookie falls back to the address bucket, so minting cookies buys no
  extra tries.
* **Valkey down** refuses (503, with a message saying so). It never opens.
* **No password.** With ``PHAZE_CONTROL_ENV=production`` the API refuses to start, naming the
  setting (:func:`require_login_configured`, called from the API lifespan only: the controller, the
  CLI and scripts read the same settings and do not need it), and the middleware refuses every
  request in that state too. In ``dev`` phaze runs open, logs a warning at startup and shows "no
  password is set" on every page. An unset ``PHAZE_CONTROL_ENV`` is read as ``PHAZE_API_DEFAULT_ENV``
  (:func:`login_env`): the api image sets that to ``production``, so ``docker run``, a hand-written
  Compose file and ``docker-compose.yml`` all refuse to run open by leaving the password out. Dev is
  said openly: ``docker-compose.dev.yml`` and the test suite set ``PHAZE_CONTROL_ENV=dev``; a bare
  uvicorn from a checkout has no image default and is dev.

WHEN A SESSION ENDS
-------------------
* An HTMX request gets ``401`` with ``HX-Redirect`` to the login page, which says the session ended
  and that nothing was saved or started (the request never reached a handler). What the operator
  had typed on the page is not sent and is lost.
* A page ``GET`` gets ``303`` to ``/login?next=<this page>``; after the login it comes back
  (same-site paths only, :func:`safe_next`).
* An open event stream is ended within :data:`STREAM_RECHECK_SEC` of the session ending, with a
  last ``session-ended`` event, and the shell's ``htmx:sseError`` handler then asks
  ``/login/status`` and goes to the login page with the same message.
* Anything else (scripts, JSON) gets ``401`` JSON.

Agents and running batches never depend on a login: the agent API is exempt and a batch runs in
the workers, so a session ending stops nothing that was already started.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import hmac
import os
import re
import secrets
import time
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, urlsplit

from pydantic import SecretStr
import redis.asyncio as redis_async
from redis.client import NEVER_DECODE
from redis.exceptions import RedisError, ResponseError
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
import structlog


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, MutableMapping


__all__ = [
    "ATTEMPT_WINDOW_SEC",
    "DEVICE_COOKIE",
    "DEVICE_LIFETIME_SEC",
    "LOGIN_EXEMPT_PATHS",
    "LOGIN_EXEMPT_PREFIXES",
    "MAX_ATTEMPTS",
    "MIN_PASSWORD_LENGTH",
    "PASSWORD_SETTING",
    "SESSION_COOKIE",
    "SESSION_LIFETIME_SEC",
    "STREAM_RECHECK_SEC",
    "LoginCounterUnreadableError",
    "LoginMiddleware",
    "LoginState",
    "LoginStore",
    "LoginUnavailableError",
    "build_login_state",
    "is_login_exempt",
    "login_state_for",
    "require_login_configured",
    "safe_next",
]


logger = structlog.get_logger(__name__)


# The setting's name, not a password (S105/B105 read the name).
PASSWORD_SETTING = "PHAZE_OPERATOR_PASSWORD"  # noqa: S105  # nosec B105
"""The setting (or its ``_FILE`` sibling) that holds the shared operator password."""

MIN_PASSWORD_LENGTH = 12
"""A shorter password still starts the API, with a warning at startup (implementer's decision, phaze-64ozp)."""

MAX_PASSWORD_LENGTH = 1024
"""Longest password a login form or body may carry; a longer one is refused before scrypt runs."""

SESSION_COOKIE = "phaze_session"
DEVICE_COOKIE = "phaze_device"

SESSION_LIFETIME_SEC = 7 * 24 * 3600
"""A session lives 7 days from its login, fixed: use never extends it (implementer's decision)."""

DEVICE_LIFETIME_SEC = 90 * 24 * 3600
"""A browser that logged in once keeps its own attempt budget for 90 days (implementer's decision)."""

MAX_ATTEMPTS = 5
ATTEMPT_WINDOW_SEC = 15 * 60
"""Five login attempts per bucket per 15 minutes, counted from the bucket's first attempt (implementer's decision)."""

STREAM_RECHECK_SEC = 15.0
"""How often an open event stream re-checks its session (the stream's own pings set the pace)."""

SCRYPT_CONCURRENCY = 2
"""At most this many password checks run at once, each in a worker thread, so a flood cannot stall the API."""

# scrypt cost. The per-attempt check (n=2**14, r=8: 16 MiB, tens of ms) bounds online guessing. The
# record key (n=2**15: 32 MiB) is derived once per process, over the password and this install's random
# salt; Valkey sees only HMACs made with it.
_VERIFY_N, _VERIFY_R, _VERIFY_P = 2**14, 8, 1
_RECORD_N, _RECORD_R, _RECORD_P = 2**15, 8, 1
_RECORD_SALT_PREFIX = b"phaze-64ozp/login-record/v2:"
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_SALT_BYTES = 16
_SALT_PATTERN = re.compile(r"[0-9a-f]{32}")

_KEY_PREFIX = "phaze:login"
SALT_KEY = f"{_KEY_PREFIX}:salt"
"""This install's random record-key salt: 32 hex characters, set once, never expires."""

_SALT_SCRIPT = """
local kind = redis.call('TYPE', KEYS[1]).ok
if kind == 'none' then
  redis.call('SET', KEYS[1], ARGV[1])
  return {ARGV[1], 0}
end
if kind == 'string' then
  local current = redis.call('GET', KEYS[1])
  if #current == 32 and string.match(current, '^[0-9a-f]+$') then
    return {current, 0}
  end
end
redis.call('DEL', KEYS[1])
redis.call('SET', KEYS[1], ARGV[1])
return {ARGV[1], 1}
"""
"""Get this install's salt, setting ``ARGV[1]`` when there is none (SET NX then GET, as one atomic step, so
two starts at once agree), or replacing a value that is empty, malformed or of the wrong Valkey type.
Returns ``{salt, replaced}``."""

LOGIN_EXEMPT_PATHS = frozenset({"/health", "/login", "/login/status", "/api/internal/deployments"})
"""Exact paths that need no session."""

LOGIN_EXEMPT_PREFIXES: tuple[str, ...] = ("/static/", "/api/internal/agent/")
"""Path prefixes that need no session. Each ends in ``/``, so ``/staticX`` or ``/api/internal/agentX`` does not match."""

_ATTEMPT_SCRIPT = """
local n = redis.call('INCR', KEYS[1])
if redis.call('TTL', KEYS[1]) < 0 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return {n, redis.call('TTL', KEYS[1])}
"""
"""Count one attempt and make sure the counter expires, in ONE atomic step (a counter without an expiry would lock for ever)."""

SESSION_ENDED_EVENT = b"event: session-ended\ndata: Your phaze session ended. Log in again.\n\n"

ENDED_MESSAGE = "Your session ended, so phaze did not save or start anything. Log in again. Anything you had typed on the page was not sent."

UNAVAILABLE_MESSAGE = (
    "phaze cannot check your login right now because it cannot reach Valkey (the redis service). "
    "Nothing was done. Start or fix the redis service, then try again."
)


COUNTER_UNREADABLE_MESSAGE = (
    "phaze cannot read its login attempt counter in Valkey: it holds something that is not a count. Nothing was done. "
    "Clear the attempt counters with the command in docs/deployment.md (Locked out by the attempt limit), then try again."
)


REFUSED_WRITE_MESSAGE = (
    "phaze cannot count this login attempt because Valkey (the redis service) refused the write "
    "(out of memory, read-only, no permission, or a failed snapshot). Nothing was done. Check the redis service's log, then try again."
)


def _counter_unreadable(exc: ResponseError) -> bool:
    """Whether Valkey refused ``INCR`` because of what the counter HOLDS (wrong type, no integer, overflow).

    Everything else Valkey can answer -- OOM, READONLY, NOPERM, MISCONF -- is a refused write, not a
    bad counter, and clearing the counter would not help. Classified on redis-py's ``status_code``
    (the reply's first word), with the message only to tell the two ``ERR`` cases apart.
    """
    code = getattr(exc, "status_code", None) or str(exc).split(" ", 1)[0]
    text = str(exc)
    return code == "WRONGTYPE" or (code == "ERR" and ("not an integer" in text or "would overflow" in text))


class LoginUnavailableError(RuntimeError):
    """No login, session or attempt can be checked (Valkey could not be reached, or held something unreadable). ``str()`` is the message to show."""


class LoginCounterUnreadableError(LoginUnavailableError):
    """Valkey answered, but an attempt counter holds a wrong type or no number: still refused, with its own message."""


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    # surrogatepass: a lone surrogate (valid JSON, not valid UTF-8) is just a wrong password, never a 500.
    return hashlib.scrypt(password.encode("utf-8", "surrogatepass"), salt=salt, n=n, r=r, p=p, maxmem=_SCRYPT_MAXMEM, dklen=32)


def derive_record_key(password: str, install_salt: bytes) -> bytes:
    """The key every session and device record is stored under: scrypt over the password and this install's salt.

    Slow (n=2**15, 32 MiB) and salted per install, so a dictionary computed for one phaze install is
    worth nothing against another. CPU-bound: :class:`LoginStore` runs it once, in a thread.
    """
    return hashlib.scrypt(
        password.encode("utf-8", "surrogatepass"),
        salt=_RECORD_SALT_PREFIX + install_salt,
        n=_RECORD_N,
        r=_RECORD_R,
        p=_RECORD_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=32,
    )


def _salt_bytes(value: Any) -> bytes | None:
    """This install's salt from Valkey's value, or ``None`` when it is missing, empty or malformed."""
    if not isinstance(value, str) or not _SALT_PATTERN.fullmatch(value):
        return None
    return bytes.fromhex(value)


@dataclass(frozen=True)
class PasswordVerifier:
    """Holds only a scrypt key of the password under a random per-process salt."""

    salt: bytes
    key: bytes

    @classmethod
    def for_password(cls, password: str) -> PasswordVerifier:
        salt = os.urandom(16)
        return cls(salt=salt, key=_derive(password, salt, _VERIFY_N, _VERIFY_R, _VERIFY_P))

    def matches(self, attempt: str) -> bool:
        """Constant-time comparison of the attempt's scrypt key with the password's. CPU-bound: run it in a thread."""
        return hmac.compare_digest(_derive(attempt, self.salt, _VERIFY_N, _VERIFY_R, _VERIFY_P), self.key)


class LoginStore:
    """Sessions, known devices and attempt counters in Valkey. Every failure raises :class:`LoginUnavailableError` (an unreadable attempt counter, its subclass).

    Records are named ``phaze:login:session:<HMAC>`` and ``phaze:login:device:<HMAC>``, where the HMAC
    key comes from :func:`derive_record_key` over the password and this install's random salt
    (``phaze:login:salt``, set once with ``SET NX``, no expiry). The key is derived on first need,
    once, by one shared attempt, in a thread; until then the password is held here and dropped after. So the
    api starts with Valkey down (every login check answers 503) and needs no restart once Valkey is
    back. A missing, empty or malformed salt is replaced by a new random one (a warning: it ends
    every session); the fixed prefix is never used on its own.

    Once derived, the key stays in memory for the life of the process. Valkey emptied meanwhile: the
    records are gone, so every browser logs in again (the salt is set again at the next start, which
    ends those new sessions too). The salt changed meanwhile: live sessions go on until the next
    start, which derives a new key, so every record is dead and every browser logs in again. Neither
    opens a door: no record can match without the key. A start that fails (Valkey down) caches
    nothing: every check answers 503 and the next one tries again. Requests that arrive while the
    key is being derived share that ONE attempt (:meth:`_key`), so a Valkey that accepts connections and
    never answers costs them all one timeout together, not one timeout each in a queue.

    A password changed and then changed BACK gives the old key again (same password, same salt), so
    sessions and devices from the first period that are still inside their life come back, unless
    "log out everywhere" was used meanwhile (it deletes every ``phaze:login:session:*`` record,
    whatever password made it). Records carry no signed expiry of their own: a writer to Valkey
    who restores an ended record, or lengthens one, still needs the cookie that matches it.
    Accepted as low risk.
    """

    def __init__(self, redis: Any, password: str) -> None:
        self.redis = redis
        self._password: str | None = password
        self._record_key: bytes | None = None
        self._key_task: asyncio.Task[bytes] | None = None

    async def _install_salt(self) -> bytes:
        async def _get_or_set() -> bytes:
            value, replaced = await self.redis.eval(_SALT_SCRIPT, 1, SALT_KEY, secrets.token_hex(_SALT_BYTES))
            if int(replaced):
                logger.warning("login salt in Valkey was empty, malformed or of the wrong type; replaced it, which ends every session")
            salt = _salt_bytes(value.decode() if isinstance(value, bytes) else value)
            if salt is None:  # pragma: no cover -- the script only returns a value it checked or made
                raise RedisError("login salt still malformed after replacing it")
            return salt

        return bytes(await self._call(_get_or_set))

    async def _derive_key(self) -> bytes:
        salt = await self._install_salt()
        key = await asyncio.to_thread(derive_record_key, self._password or "", salt)
        self._record_key, self._password = key, None
        return key

    def _key_attempt_done(self, task: asyncio.Task[bytes]) -> None:
        # Runs before any waiter wakes. A failed attempt is forgotten at once, so the next request tries
        # again (recovery needs no restart) and nothing derived from a failure is ever cached.
        if self._key_task is task:
            self._key_task = None
        if not task.cancelled():
            task.exception()  # retrieved, so an attempt every waiter left is not reported as unhandled

    async def _key(self) -> bytes:
        """The record key, derived once. Every request that needs it meanwhile awaits the SAME attempt.

        A lock held across the Valkey call made requests queue one timeout each behind a Valkey that
        accepts and never answers (2, 4, 6, 8 s for four requests). Now they share one attempt and all
        get 503 after one timeout. ``asyncio.wait`` never cancels what it waits for, so a client that goes
        away does not cancel the attempt for the others. Not ``asyncio.shield``: in Python 3.14, once every
        waiter of a shield is cancelled, a failure is logged as "exception in shielded future", once per
        abandoned attempt while Valkey is down. ``_key_attempt_done`` retrieves it instead, silently.
        """
        if self._record_key is not None:
            return self._record_key
        task = self._key_task
        if task is None:
            task = asyncio.get_running_loop().create_task(self._derive_key())
            task.add_done_callback(self._key_attempt_done)
            self._key_task = task
        await asyncio.wait({task})
        return task.result()

    async def record_name(self, kind: str, token: str) -> str:
        """``HMAC-SHA256(record key, kind:id)``: the only form of a session or device id Valkey ever sees."""
        key = await self._key()
        return hmac.new(key, f"{kind}:{token}".encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()

    async def record_value(self, kind: str, token: str) -> str:
        """What a genuine record holds: a second HMAC, in its own domain, that phaze never sends for an unknown id.

        A record is accepted only when its value matches (:func:`hmac.compare_digest`), not merely when
        its name exists. Without this, a Valkey client that can run ``MONITOR`` could send phaze a
        cookie it chose, read the record NAME phaze looks up for it, ``SET`` that name, and be logged
        in. Phaze reads a record with ``GET`` and compares here, so the value for a chosen id never
        reaches Valkey; only the values of real sessions do, and those need their own cookie.
        """
        key = await self._key()
        return hmac.new(key, f"value:{kind}:{token}".encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()

    async def _genuine(self, name: str, kind: str, token: str) -> bool:
        """Whether the record at ``name`` holds the value a genuine record of ``token`` holds.

        Read as raw bytes (``NEVER_DECODE``), so a value that is not UTF-8 is a refused record, not a 500,
        and a record of the wrong Valkey type is refused too, never reported as Valkey being unreachable.
        """

        async def _read() -> Any:
            try:
                return await self.redis.execute_command("GET", name, **{NEVER_DECODE: True})
            except ResponseError as exc:
                if str(exc).startswith("WRONGTYPE"):
                    return None
                raise

        stored = await self._call(_read)
        if not isinstance(stored, bytes):
            return False
        return hmac.compare_digest(stored, (await self.record_value(kind, token)).encode())

    async def _session_key(self, token: str) -> str:
        return f"{_KEY_PREFIX}:session:{await self.record_name('session', token)}"

    async def _device_key(self, token: str) -> str:
        return f"{_KEY_PREFIX}:device:{await self.record_name('device', token)}"

    @staticmethod
    def attempt_key(bucket: str) -> str:
        return f"{_KEY_PREFIX}:attempts:{bucket}"

    async def _call(self, operation: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await operation()
        except (RedisError, OSError) as exc:
            # The exception names the server, never a session id or the password: only digests reach Valkey.
            logger.error("login store unreachable", error=type(exc).__name__)
            raise LoginUnavailableError(UNAVAILABLE_MESSAGE) from exc

    async def session_alive(self, token: str) -> bool:
        return await self._genuine(await self._session_key(token), "session", token)

    async def create_session(self) -> str:
        token = secrets.token_urlsafe(32)
        name, value = await self._session_key(token), await self.record_value("session", token)
        await self._call(lambda: self.redis.set(name, value, ex=SESSION_LIFETIME_SEC))
        return token

    async def end_session(self, token: str) -> None:
        name = await self._session_key(token)
        await self._call(lambda: self.redis.delete(name))

    async def end_all_sessions(self) -> int:
        """Delete every session record (a record of an older password is dead anyway); returns how many."""

        async def _sweep() -> int:
            keys = [key async for key in self.redis.scan_iter(match=f"{_KEY_PREFIX}:session:*", count=500)]
            return int(await self.redis.delete(*keys)) if keys else 0

        return int(await self._call(_sweep))

    async def device_known(self, token: str) -> bool:
        return await self._genuine(await self._device_key(token), "device", token)

    async def remember_device(self) -> str:
        token = secrets.token_urlsafe(32)
        name, value = await self._device_key(token), await self.record_value("device", token)
        await self._call(lambda: self.redis.set(name, value, ex=DEVICE_LIFETIME_SEC))
        return token

    async def count_attempt(self, bucket: str) -> tuple[int, int]:
        """Count one attempt for ``bucket``; returns ``(attempts so far in the window, seconds until it resets)``.

        A counter a Valkey writer set to a wrong type, to no number or to the edge of overflow makes
        ``INCR`` fail: still refused (no password is checked), but as :class:`LoginCounterUnreadableError`,
        whose message and log say the counter is unreadable and name the clear command. Any other
        refusal (OOM, READONLY, NOPERM, MISCONF) is refused the same way with :data:`REFUSED_WRITE_MESSAGE`
        and its error type and Valkey code in the log: clearing the counter would not help there.
        """

        async def _count() -> Any:
            try:
                return await self.redis.eval(_ATTEMPT_SCRIPT, 1, self.attempt_key(bucket), ATTEMPT_WINDOW_SEC)
            except ResponseError as exc:
                bucket_kind = bucket.split(":", 1)[0]
                valkey_code = getattr(exc, "status_code", None)
                if _counter_unreadable(exc):
                    logger.error(
                        "login attempt counter unreadable: it holds a wrong type or no number; "
                        "clear it with the command in docs/deployment.md (Locked out by the attempt limit)",
                        error=type(exc).__name__,
                        valkey_code=valkey_code,
                        bucket_kind=bucket_kind,
                    )
                    raise LoginCounterUnreadableError(COUNTER_UNREADABLE_MESSAGE) from None
                logger.error(
                    "login attempt not counted: Valkey refused the write", error=type(exc).__name__, valkey_code=valkey_code, bucket_kind=bucket_kind
                )
                raise LoginUnavailableError(REFUSED_WRITE_MESSAGE) from None

        result = await self._call(_count)
        return int(result[0]), max(int(result[1]), 1)

    async def clear_attempts(self, bucket: str) -> None:
        await self._call(lambda: self.redis.delete(self.attempt_key(bucket)))


@dataclass
class LoginState:
    """What the middleware and the login routes need: the mode, the password check and the store.

    ``mode`` is ``"on"`` (a password is set), ``"off"`` (none is set, ``dev``: open, with a notice on
    every page) or ``"refuse"`` (none is set, ``production``: every request refused).
    """

    mode: Literal["on", "off", "refuse"]
    verifier: PasswordVerifier | None = None
    store: LoginStore | None = None
    short_password: bool = False
    missing: str = f"{PASSWORD_SETTING} is not set"
    _scrypt_slots: asyncio.Semaphore | None = field(default=None, repr=False)

    async def password_matches(self, attempt: str) -> bool:
        """Run the scrypt check in a worker thread, at most :data:`SCRYPT_CONCURRENCY` at once."""
        if self.verifier is None:
            return False
        if self._scrypt_slots is None:
            self._scrypt_slots = asyncio.Semaphore(SCRYPT_CONCURRENCY)
        async with self._scrypt_slots:
            return await asyncio.to_thread(self.verifier.matches, attempt)

    async def aclose(self) -> None:
        if self.store is not None:
            await self.store.redis.aclose()


def _password_of(settings: Any) -> str:
    secret = getattr(settings, "operator_password", None)
    return secret.get_secret_value() if isinstance(secret, SecretStr) else ""


def login_env(settings: Any) -> str:
    """``production`` or ``dev`` for the login: ``PHAZE_CONTROL_ENV`` when it is set, else ``PHAZE_API_DEFAULT_ENV``.

    The api image sets ``PHAZE_API_DEFAULT_ENV=production`` (``Dockerfile``), so ``docker run`` of the
    image or a hand-written Compose file that never names ``PHAZE_CONTROL_ENV`` still refuses to run
    without a password. Only an explicit ``PHAZE_CONTROL_ENV=dev`` (the dev overlay says it) runs open.
    The default stays out of ``control_env`` itself, so the worker and the CLI in the same image keep
    their own rules (production there also demands a Redis password).
    """
    fields_set: set[str] = getattr(settings, "model_fields_set", set())
    if "control_env" in fields_set:
        return str(getattr(settings, "control_env", "dev"))
    return str(getattr(settings, "api_default_env", "dev"))


def _is_production(settings: Any) -> bool:
    return login_env(settings) == "production"


def _missing_password(settings: Any) -> str:
    """Why there is no password, in words: the setting is not set, or its ``_FILE`` names an empty file."""
    secret = getattr(settings, "operator_password", None)
    if isinstance(secret, SecretStr) and not secret.get_secret_value():
        # An empty direct value counts as unset (config_secrets), so an empty SecretStr came from the file.
        return f"{PASSWORD_SETTING}_FILE names an empty file"
    return f"{PASSWORD_SETTING} is not set"


def _password_problem(password: str) -> str | None:
    """Why ``password`` cannot be used, or ``None``. Spaces only is never a password."""
    if password and not password.strip():
        return f"{PASSWORD_SETTING} is only spaces. Set a real passphrase (at least {MIN_PASSWORD_LENGTH} characters)."
    return None


def require_login_configured(settings: Any) -> None:
    """Refuse API startup in production without a usable password, naming the setting (API lifespan only).

    A password of spaces only is refused anywhere. A short one starts, with a warning at startup.
    """
    password = _password_of(settings)
    problem = _password_problem(password)
    if problem:
        raise RuntimeError(problem)
    if not password and _is_production(settings):
        msg = (
            f"{_missing_password(settings)}. "
            f"PHAZE_CONTROL_ENV=production requires {PASSWORD_SETTING} (or {PASSWORD_SETTING}_FILE): the shared operator password. "
            f"Set it in .env (at least {MIN_PASSWORD_LENGTH} characters) and start the api again. "
            "(Unset PHAZE_CONTROL_ENV counts as production in the api image: PHAZE_API_DEFAULT_ENV=production.)"
        )
        raise RuntimeError(msg)


def build_login_state(settings: Any, *, redis: Any | None = None) -> LoginState:
    """The login state for ``settings``. Builds its own Valkey client unless ``redis`` is given."""
    password = _password_of(settings)
    if _password_problem(password):
        # Never run with an unusable password, even if startup's check was skipped.
        return LoginState(mode="refuse")
    if not password:
        return LoginState(mode="refuse" if _is_production(settings) else "off", missing=_missing_password(settings))
    client = redis or redis_async.Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
    return LoginState(
        mode="on",
        verifier=PasswordVerifier.for_password(password),
        store=LoginStore(client, password),
        short_password=len(password) < MIN_PASSWORD_LENGTH,
    )


def log_login_mode(state: LoginState) -> None:
    """One line at startup saying whether the login is on."""
    if state.mode == "on":
        logger.info("login on: every page and action needs the operator password")
        if state.short_password:
            logger.warning(f"{PASSWORD_SETTING} is shorter than {MIN_PASSWORD_LENGTH} characters; use a longer passphrase")
    elif state.mode == "off":
        logger.warning(f"login OFF: {state.missing} and PHAZE_CONTROL_ENV=dev, so anyone who can reach the api can use it. Every page says so.")
    else:
        logger.error(f"login REFUSING every request: {state.missing}, or the password is only spaces")


def login_state_for(app: Any) -> LoginState:
    """The app's login state: the one the lifespan built, else one built from the settings now (test clients)."""
    state = getattr(app.state, "login", None)
    if state is None:
        from phaze.config import get_settings  # noqa: PLC0415 -- deferred: phaze.config imports the settings machinery

        state = build_login_state(get_settings())
        app.state.login = state
    return state


def is_login_exempt(path: str) -> bool:
    """Whether ``path`` needs no session: an exact listed path, or a listed prefix ending in ``/``.

    A path that is not in normal form (``//``, ``.`` or ``..`` segments, a backslash) is never
    exempt, so no spelling of a protected route can borrow an exempt prefix.
    """
    if "//" in path or "\\" in path:
        return False
    if any(segment in {".", ".."} for segment in path.split("/")):
        return False
    return path in LOGIN_EXEMPT_PATHS or path.startswith(LOGIN_EXEMPT_PREFIXES)


def safe_next(target: str | None) -> str:
    """A same-site path to go back to after the login, or ``/``.

    Only a path that starts with one ``/``, has no scheme or host, and holds no backslash or control
    character is kept. ``//host``, ``/\\host``, ``https://host`` and their encoded forms all give ``/``.
    """
    if not target or len(target) > 2048:
        return "/"
    if any(ord(char) < 0x20 or ord(char) == 0x7F or 0xD800 <= ord(char) <= 0xDFFF for char in target) or "\\" in target:
        return "/"
    if not target.startswith("/") or target.startswith("//"):
        return "/"
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return "/"
    # An encoded slash or backslash in the path could be decoded into ``//host`` or ``/\\host`` by some hop.
    lowered_path = parts.path.lower()
    if "%2f" in lowered_path or "%5c" in lowered_path:
        return "/"
    return target


def login_url(next_target: str, *, ended: bool) -> str:
    """``/login?next=...`` (plus ``reason=ended`` when a session had ended)."""
    url = f"/login?next={quote(safe_next(next_target), safe='/')}"
    return f"{url}&reason=ended" if ended else url


def _request_target(scope: MutableMapping[str, Any]) -> str:
    path = str(scope.get("path", "/"))
    query = scope.get("query_string", b"").decode("latin-1")
    return f"{path}?{query}" if query else path


def _hx_current_target(request: Request) -> str | None:
    current = request.headers.get("hx-current-url")
    if not current:
        return None
    parts = urlsplit(current)
    return f"{parts.path}?{parts.query}" if parts.query else parts.path


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


def _refusal(scope: MutableMapping[str, Any], request: Request, *, ended: bool) -> Response:
    """The answer to a request with no live session, shaped for who asked."""
    method = str(scope.get("method", "GET")).upper()
    headers = {"Cache-Control": "no-store", "X-Login": "required"}
    if request.headers.get("hx-request") == "true":
        # An HTMX request comes from a page that was open, so its session ended (expired, or logged out in another tab).
        ended = True
        target = _hx_current_target(request) or _request_target(scope)
        headers["HX-Redirect"] = login_url(target, ended=ended)
        return PlainTextResponse(ENDED_MESSAGE if ended else "Log in to phaze first.", status_code=401, headers=headers)
    if _wants_html(request) and "text/event-stream" not in request.headers.get("accept", ""):
        target = _request_target(scope) if method in {"GET", "HEAD"} else "/"
        return RedirectResponse(login_url(target, ended=ended), status_code=303, headers=headers)
    detail = ENDED_MESSAGE if ended else "Log in to phaze first: POST /login with the operator password (see docs/deployment.md)."
    return JSONResponse({"detail": detail}, status_code=401, headers=headers)


def _unavailable(request: Request, message: str = UNAVAILABLE_MESSAGE) -> Response:
    headers = {"Cache-Control": "no-store", "Retry-After": "30"}
    if _wants_html(request) and request.headers.get("hx-request") != "true":
        return PlainTextResponse(message, status_code=503, headers=headers)
    return JSONResponse({"detail": message}, status_code=503, headers=headers)


_REFUSE_MESSAGE = f"phaze refuses every request: {PASSWORD_SETTING} is missing, or only spaces. Set it and restart the api."


class LoginMiddleware:
    """Require a live session for every path :func:`is_login_exempt` does not list (pure ASGI)."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def _lifespan(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        async def _send(message: MutableMapping[str, Any]) -> None:
            if message.get("type") == "lifespan.startup.complete" and "app" in scope:
                log_login_mode(login_state_for(scope["app"]))
            await send(message)

        await self.app(scope, receive, _send)

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        if scope.get("type") == "websocket":
            await self._websocket(scope, receive, send)
            return
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        state = login_state_for(scope["app"])
        path = str(scope.get("path", ""))
        scope.setdefault("state", {})
        if state.mode == "off":
            scope["state"]["phaze_login_off"] = True
            await self.app(scope, receive, send)
            return
        if is_login_exempt(path):
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        if state.mode == "refuse" or state.store is None:
            await _unavailable(request, _REFUSE_MESSAGE)(scope, receive, send)
            return

        token = request.cookies.get(SESSION_COOKIE, "")
        try:
            alive = bool(token) and await state.store.session_alive(token)
        except LoginUnavailableError:
            await _unavailable(request)(scope, receive, send)
            return
        if not alive:
            await _refusal(scope, request, ended=bool(token))(scope, receive, send)
            return

        scope["state"]["phaze_logged_in"] = True
        await self.app(scope, receive, _StreamGuard(state.store, token, send))

    async def _websocket(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        """A websocket needs a live session too (phaze has none today; one added later is protected).

        No session, Valkey down or the refuse mode: the handshake is closed with 1008 (policy
        violation) before the app sees it, which the server answers with 403. Login off: passed on.
        The session is checked at the handshake only; nothing re-checks an open socket.
        """
        state = login_state_for(scope["app"])
        if state.mode == "off":
            await self.app(scope, receive, send)
            return
        token = HTTPConnection(scope).cookies.get(SESSION_COOKIE, "")
        alive = False
        if state.mode == "on" and state.store is not None and token:
            try:
                alive = await state.store.session_alive(token)
            except LoginUnavailableError:
                alive = False
        if not alive:
            await send({"type": "websocket.close", "code": 1008, "reason": "log in to phaze first"})
            return
        await self.app(scope, receive, send)


class _StreamGuard:
    """Wraps ``send`` so an event stream whose session ends is closed with a last ``session-ended`` event.

    Only a response whose content type is ``text/event-stream`` is watched. The session is re-checked
    at most every :data:`STREAM_RECHECK_SEC`, on the stream's own sends (sse-starlette pings every 15 s).
    After the close every later send is dropped; the server then reports the client gone, which ends
    the stream's generator.
    """

    def __init__(self, store: LoginStore, token: str, send: Any) -> None:
        self.store = store
        self.token = token
        self.send = send
        self.streaming = False
        self.closed = False
        self.checked_at = time.monotonic()

    async def __call__(self, message: MutableMapping[str, Any]) -> None:
        if self.closed:
            return
        if message.get("type") == "http.response.start":
            content_type = next((value for name, value in message.get("headers", ()) if name.lower() == b"content-type"), b"")
            self.streaming = content_type.startswith(b"text/event-stream")
        elif self.streaming and message.get("type") == "http.response.body" and message.get("more_body", False):
            now = time.monotonic()
            if now - self.checked_at >= STREAM_RECHECK_SEC:
                self.checked_at = now
                try:
                    alive = await self.store.session_alive(self.token)
                except LoginUnavailableError:
                    alive = False
                if not alive:
                    self.closed = True
                    await self.send({"type": "http.response.body", "body": SESSION_ENDED_EVENT, "more_body": False})
                    return
        await self.send(message)
