"""Async SQLAlchemy engine and session factory."""

from __future__ import annotations

import asyncio
from pathlib import Path
import socket
from typing import TYPE_CHECKING

from alembic.config import Config
from asyncpg import exceptions as pg_exc
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
import structlog

from alembic import command
from phaze.config import get_settings


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from types import TracebackType

    from phaze.config import BaseSettings


logger = structlog.get_logger(__name__)


def build_async_engine(cfg: BaseSettings) -> AsyncEngine:
    """Build an async SQLAlchemy engine from ``cfg``'s pool knobs (quick-260707-ryn).

    Shared (phaze-bk9el.12) by this module's own ``engine`` below (bound to this
    process's ``get_settings()`` result) AND the control worker's per-process task engine
    (``tasks/controller.py::startup``, bound to its own ``get_settings()`` call) -- both
    read the SAME ``BaseSettings`` db_* knobs. Since phaze-mvq8z.2 removed the separate
    import-time ``settings`` singleton, both resolve through the one process-wide
    ``lru_cache``d instance instead of two independently-constructed objects that could
    diverge at runtime. Extracted from a 25-line clone between the two call sites.

    Every pool kwarg is sourced from config so an operator can re-tune without a code
    change. max_overflow drops from a hardcoded 10 to the config default 5, and the
    three hygiene kwargs (pool_timeout / pool_recycle / pool_pre_ping) exist because
    phaze reaches Postgres through PgBouncer in SESSION mode, where every client
    connection pins one upstream server connection for its whole lifetime; the shared
    (phaze,phaze) session pool (cap ~55) deadlocked under normal multi-worker load and
    /health hung behind the exhausted pool. ``pool_pre_ping`` drops dead server conns
    before checkout, ``pool_recycle=1800`` frees an idle server slot after 30 min
    instead of pinning it, and ``pool_timeout=10`` bounds the acquire wait so a
    saturated pool fails fast. Homelab raises the pooler cap to ~80 in parallel, so
    these app-side reductions are HEADROOM, not a hard fit.
    """
    return create_async_engine(
        str(cfg.database_url),
        echo=cfg.debug,
        pool_size=cfg.db_pool_size,
        max_overflow=cfg.db_max_overflow,
        pool_timeout=cfg.db_pool_timeout,
        pool_recycle=cfg.db_pool_recycle,
        pool_pre_ping=cfg.db_pool_pre_ping,
    )


engine = build_async_engine(get_settings())

async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_session() -> AsyncGenerator[AsyncSession]:
    """Yield an async database session."""
    async with async_session() as session:
        yield session


# Resolve alembic.ini once at import time; the path is stable and the operation
# is cheap. ``parents[2]`` walks src/phaze/database.py -> src/phaze -> src -> repo-root.
_ALEMBIC_INI_PATH: Path = Path(__file__).resolve().parents[2] / "alembic.ini"


def _run_upgrade_head_sync() -> None:
    """Synchronous wrapper around ``alembic.command.upgrade(cfg, 'head')``.

    Kept private and sync because ``alembic/env.py`` already calls
    ``asyncio.run(run_async_migrations())`` under the hood; invoking it from a
    sync wrapper running inside ``asyncio.to_thread`` (the public entry point
    below) sidesteps the nested-event-loop conflict.
    """
    cfg = Config(str(_ALEMBIC_INI_PATH))
    # alembic/env.py overrides sqlalchemy.url from get_settings().database_url on every
    # run, so we don't need to set it here -- but setting it makes the cfg
    # honest for any caller that reads it back. The env-side override remains
    # authoritative.

    # Config is ConfigParser-backed, which applies %-interpolation on every value it stores.
    # A percent-encoded credential (e.g. password '@' -> '%40') is a valid SQLAlchemy URL but
    # invalid ConfigParser input, so escape '%' as '%%' here too -- this call runs BEFORE
    # env.py is ever imported (command.upgrade below triggers it), so an unescaped '%' here
    # crashes with ValueError('invalid interpolation syntax') before env.py's own escaping
    # is ever reached (phaze-7oya).
    cfg.set_main_option("sqlalchemy.url", str(get_settings().database_url).replace("%", "%%"))
    # This runs in-process inside the api's lifespan (run_migrations below), AFTER
    # configure_logging() has already installed the structlog JSON handler on the root
    # logger. alembic/env.py's module-level fileConfig() call would otherwise strip that
    # handler and reset root to alembic.ini's WARNING level for the rest of the process
    # lifetime. Setting the canonical Alembic ``configure_logger`` attribute to False
    # tells env.py to skip fileConfig entirely for this in-process run; the CLI
    # `alembic upgrade` path builds its own bare Config (no attributes set) and keeps
    # its logging output, since env.py defaults the guard to True (phaze-lhdj0).
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")


async def run_migrations() -> None:
    """Run ``alembic upgrade head`` against the configured database.

    UAT Gap 2: the api lifespan must bring the schema to head on a
    fresh DB before any router or session-using code touches the engine.
    Idempotent -- safe to call when already at head (alembic is a no-op).

    Invoked from :mod:`phaze.main` lifespan startup. Gated by
    ``get_settings().auto_migrate`` so operators can disable the auto-upgrade in
    environments that prefer a manual migration window.
    """
    if not get_settings().auto_migrate:
        logger.info("phaze.database.run_migrations skipped: settings.auto_migrate=false")
        return

    logger.info("phaze.database.run_migrations: running `alembic upgrade head`")
    # Run the sync alembic command in a worker thread to avoid nested asyncio
    # event-loop conflicts (alembic/env.py uses ``asyncio.run`` internally).
    await asyncio.to_thread(_run_upgrade_head_sync)
    logger.info("phaze.database.run_migrations: schema at head")


__all__ = [
    "async_session",
    "build_async_engine",
    "engine",
    "get_session",
    "run_migrations",
]


# ---------------------------------------------------------------------------------------------------
# Tell "the database cannot be reached" apart from every other failure (phaze-c38fj).
#
# The error pages use this to decide what to tell the operator. The rule is narrow on purpose: only a
# failure to reach or keep a connection to Postgres counts. A bad query, an integrity error, a pool
# timeout (usually our own leaked sessions) or any other bug is NOT reported as the database being down.
#
# What counts, each checked on the exception and on its whole cause/context chain:
#
# * a connection-level ``OSError`` (refused, reset, aborted, name not resolved, connect timeout) whose
#   traceback runs through the database driver (``asyncpg`` or ``sqlalchemy``). The driver frame is
#   required because the same exception types come from other clients too (Valkey, HTTP calls to
#   agents), and those are not a database problem. Measured with asyncpg 0.32 / SQLAlchemy 2.1: a
#   closed port raises a bare ``ConnectionRefusedError`` and an unknown host a bare ``socket.gaierror``;
#   SQLAlchemy does not wrap either.
# * an asyncpg error that means the server is unreachable or going away: the SQLSTATE class 08
#   connection errors, "cannot connect now" (starting up), admin and crash shutdown, and a connection
#   that closed in the middle of an operation.
# * a SQLAlchemy ``DBAPIError`` whose ``connection_invalidated`` is set, which is the dialect's own
#   verdict that the connection was lost.
# ---------------------------------------------------------------------------------------------------

_DRIVER_MODULE_PREFIXES = ("asyncpg", "sqlalchemy")

_CONNECTION_OS_ERRORS: tuple[type[BaseException], ...] = (ConnectionError, socket.gaierror, TimeoutError)

_UNREACHABLE_DRIVER_ERRORS: tuple[type[BaseException], ...] = (
    pg_exc.PostgresConnectionError,
    pg_exc.CannotConnectNowError,
    pg_exc.AdminShutdownError,
    pg_exc.CrashShutdownError,
    pg_exc.ConnectionDoesNotExistError,
)

# A cause chain longer than this is not a real one; stop rather than loop.
_MAX_CHAIN = 16


def _traceback_runs_through_driver(tb: TracebackType | None) -> bool:
    while tb is not None:
        module = tb.tb_frame.f_globals.get("__name__", "")
        if isinstance(module, str) and module.startswith(_DRIVER_MODULE_PREFIXES):
            return True
        tb = tb.tb_next
    return False


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    pending: list[BaseException] = [exc]
    while pending and len(seen) < _MAX_CHAIN:
        current = pending.pop(0)
        if any(current is known for known in seen):
            continue
        seen.append(current)
        orig = getattr(current, "orig", None) if isinstance(current, DBAPIError) else None
        pending.extend(link for link in (orig, current.__cause__, current.__context__) if isinstance(link, BaseException))
    return seen


def is_database_unavailable(exc: BaseException) -> bool:
    """True only when ``exc`` means Postgres could not be reached; see the module docstring for the rule."""
    for link in _chain(exc):
        if isinstance(link, DBAPIError) and link.connection_invalidated:
            return True
        if isinstance(link, _UNREACHABLE_DRIVER_ERRORS):
            return True
        if isinstance(link, _CONNECTION_OS_ERRORS) and _traceback_runs_through_driver(link.__traceback__):
            return True
    return False
