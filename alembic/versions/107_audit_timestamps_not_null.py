"""Make the five audit timestamps the models call required NOT NULL in the database (phaze-soj2l).

Migration 039 created ``discogs_links.created_at`` / ``updated_at`` and ``tag_write_log.created_at`` /
``updated_at`` / ``written_at`` with a ``now()`` default but without NOT NULL, while the models have
always declared them required. That is the last difference ``alembic check`` reports between the models
and a migrated database once the by-design objects are filtered out.

No backfill. Every writer goes through the ORM or the ``now()`` default, so no NULL is expected; if one
exists anyway, inventing a timestamp for an audit row would be worse than stopping. The upgrade counts
the NULLs in all five columns first and raises, naming each table, column and count, before it changes
anything; the operator decides what each row's time should be. Only when every count is zero does it
set NOT NULL, inside the migration's transaction.

``SET NOT NULL`` takes an ACCESS EXCLUSIVE lock on each table for the length of one full scan. Both
are audit tables that gain one row per tag write or Discogs candidate, so the scan is of that size.
The pre-deploy NULL count is in the bead, for running against production before the upgrade.

Revision ID: 107
Revises: 106
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import context, op


revision: str = "107"
down_revision: str | None = "106"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS: tuple[tuple[str, str], ...] = (
    ("discogs_links", "created_at"),
    ("discogs_links", "updated_at"),
    ("tag_write_log", "created_at"),
    ("tag_write_log", "updated_at"),
    ("tag_write_log", "written_at"),
)


class NullAuditTimestampsError(RuntimeError):
    """Raised before any change when a column about to become NOT NULL still holds NULLs."""


def _null_counts() -> list[tuple[str, str, int]]:
    """``(table, column, count)`` for every listed column that holds at least one NULL."""
    bind = op.get_bind()
    found = []
    for table, column in COLUMNS:
        # Identifiers come from the fixed COLUMNS tuple above, never from input.
        count = bind.execute(sa.text(f"SELECT count(*) FROM {table} WHERE {column} IS NULL")).scalar_one()  # noqa: S608
        if count:
            found.append((table, column, int(count)))
    return found


def upgrade() -> None:
    """Refuse if any of the five columns holds a NULL; otherwise make all five NOT NULL."""
    if not context.is_offline_mode():
        found = _null_counts()
        if found:
            detail = "; ".join(f"{table}.{column}: {count} NULL row(s)" for table, column, count in found)
            raise NullAuditTimestampsError(
                f"migration 107 refused, nothing was changed: {detail}. "
                "Set each of these rows to its real time (or delete it) and run the upgrade again."
            )
    for table, column in COLUMNS:
        op.alter_column(table, column, existing_type=sa.DateTime(timezone=True), existing_server_default=sa.text("now()"), nullable=False)


def downgrade() -> None:
    """Allow NULLs in the five columns again, as migration 039 left them."""
    for table, column in reversed(COLUMNS):
        op.alter_column(table, column, existing_type=sa.DateTime(timezone=True), existing_server_default=sa.text("now()"), nullable=True)
