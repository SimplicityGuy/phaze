"""The test harness's stand-in for the deployment's provisioning of ``analytics_ro`` (phaze-euo4a).

Migrations do not create, alter or drop roles: production's app role has no ``CREATEROLE``, and a migration that ran
``CREATE ROLE`` crash-looped the 2026.11.0 deploy. The role is provisioned OUTSIDE phaze, by a role that may create
roles, before phaze starts on a release that needs it (``docs/analytics-read-only-access.md``). Migration 095 refuses
to run without it.

The harness connects as its bootstrap superuser, so it plays that provisioning step here, with the same attributes the
documentation asks production for. A role is cluster-wide while every seat's database is not, so this only ever creates
the role when it is absent and never drops it: other seats' databases hold grants to it.
"""

from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool


ANALYTICS_ROLE = "analytics_ro"

# The deployment's own provisioning SQL, run verbatim: the harness provisions the role exactly as the documentation and the
# compose stack do, so the three cannot drift apart.
PROVISIONING_SQL = Path(__file__).resolve().parents[1] / "deploy" / "postgres-init" / "10-analytics-ro.sql"

# Two seats provisioning at once must not race check-then-create. An advisory lock cannot serialize them (its key is
# scoped to the current database), but a lock on the shared catalog pg_authid is cluster-wide. The harness user is a
# superuser, so it may take it here; no migration does (tests/shared/test_migrations_issue_no_role_ddl.py).
LOCK_ROLE_CATALOG = "LOCK TABLE pg_catalog.pg_authid IN SHARE UPDATE EXCLUSIVE MODE"


async def _run_locked(superuser_url: str, *statements: str) -> None:
    """Run ``statements`` in one transaction that holds the cluster-wide role-catalog lock."""
    url = make_url(superuser_url)
    engine = create_async_engine(url.set(drivername="postgresql+asyncpg"), poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(LOCK_ROLE_CATALOG)
            for statement in statements:
                await conn.exec_driver_sql(statement)
    finally:
        await engine.dispose()


async def ensure_analytics_role(superuser_url: str) -> None:
    """Create ``analytics_ro`` on the cluster behind ``superuser_url`` if it is absent, read-only by default."""
    await _run_locked(superuser_url, PROVISIONING_SQL.read_text(encoding="utf-8"))


async def set_analytics_role_password(superuser_url: str, password: str) -> None:
    """Give ``analytics_ro`` a login password, serialized with every other writer of the role on the cluster.

    ``ALTER ROLE`` rewrites the role's row in the shared ``pg_authid`` catalog, and two seats doing it at once fail with
    ``tuple concurrently updated``. A migration test that logs in as the role needs a password, so every such test sets it
    through here and never with a bare ``ALTER ROLE``. ``password`` is a test-only literal, never a secret.
    """
    literal = "'" + password.replace("'", "''") + "'"
    await _run_locked(superuser_url, f"ALTER ROLE {ANALYTICS_ROLE} PASSWORD {literal}")
