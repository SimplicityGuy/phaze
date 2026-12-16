"""Seats that set ``analytics_ro``'s password at once must not collide on the cluster-wide role row.

``analytics_ro`` is cluster-global while every seat's database is not, so two concurrent test seats running a bare
``ALTER ROLE analytics_ro PASSWORD`` raced on the shared ``pg_authid`` row and one died at fixture setup with
``tuple concurrently updated``. Every writer now goes through ``tests/analytics_role.py``, which holds a cluster-wide
lock on that catalog for the whole transaction. These tests run the real thing against real Postgres:

* a bare ``ALTER ROLE`` from many concurrent connections DOES raise the error (the control: the race exists here);
* the same number of concurrent ``set_analytics_role_password`` calls never does;
* the lock is held until COMMIT, not merely until the statement ran: a writer that already altered the role but has not
  committed still blocks the next one.
"""

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.analytics_role import ANALYTICS_ROLE, LOCK_ROLE_CATALOG, set_analytics_role_password

from .conftest import MIGRATIONS_TEST_DATABASE_URL


_PASSWORD = "analytics-ro-test-only"
_WRITERS = 16
_ROUNDS = 5


def _engine():  # type: ignore[no-untyped-def]
    url = make_url(MIGRATIONS_TEST_DATABASE_URL).set(drivername="postgresql+asyncpg")
    return create_async_engine(url, poolclass=NullPool)


async def _bare_alter() -> None:
    engine = _engine()
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"ALTER ROLE {ANALYTICS_ROLE} PASSWORD '{_PASSWORD}'"))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_unserialized_alter_role_collides() -> None:
    """The control: without the lock, concurrent writers hit ``tuple concurrently updated`` (so the guard below is not vacuous)."""
    errors: list[str] = []
    for _ in range(_ROUNDS):
        results = await asyncio.gather(*(_bare_alter() for _ in range(_WRITERS)), return_exceptions=True)
        errors += [str(r) for r in results if isinstance(r, BaseException)]
        if errors:
            break
    assert any("tuple concurrently updated" in e for e in errors), f"the race did not reproduce; saw {errors[:2]}"


@pytest.mark.asyncio
async def test_concurrent_password_setters_never_collide() -> None:
    for _ in range(_ROUNDS):
        await asyncio.gather(*(set_analytics_role_password(MIGRATIONS_TEST_DATABASE_URL, _PASSWORD) for _ in range(_WRITERS)))


@pytest.mark.asyncio
async def test_lock_is_held_until_commit() -> None:
    """A writer that has ALTERed but not committed still excludes the next writer: the lock outlives the statement."""
    holder = _engine()
    try:
        async with holder.connect() as conn:
            trans = await conn.begin()
            await conn.exec_driver_sql(LOCK_ROLE_CATALOG)
            await conn.execute(text(f"ALTER ROLE {ANALYTICS_ROLE} PASSWORD '{_PASSWORD}'"))
            waiter = asyncio.create_task(set_analytics_role_password(MIGRATIONS_TEST_DATABASE_URL, _PASSWORD))
            done, _ = await asyncio.wait({waiter}, timeout=1.5)
            assert not done, "the second writer ran while the first had an uncommitted ALTER ROLE: the lock is not held until commit"
            await trans.commit()
        await asyncio.wait_for(waiter, timeout=30)
    finally:
        await holder.dispose()
