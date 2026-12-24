"""Add ``cue_write_log``: one row per CUE sheet generate click and the agent's outcome (phaze-bujj6).

Review R5 F5: generating a CUE sheet wrote ``<name>.cue``, then ``.v2.cue``, ``.v3.cue`` on each
further click, and nothing recorded any of it. This table is the record. The control plane inserts
a ``queued`` row before it enqueues ``write_cue_sheet`` (services/cue_writer.py), and the owning
agent reports ``written``, ``noop`` or ``failed`` through
``PATCH /api/internal/agent/cue-writes/{log_id}``. The partial unique index allows one ``queued``
row per file, so a second click while a write is pending is refused.

A new, empty table: the indexes are built in the same transaction, with no CONCURRENTLY needed.
No backfill: CUE writes before this revision left no trace to recover.

Revision ID: 104
Revises: 103
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op


revision: str = "104"
down_revision: str | None = "103"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "cue_write_log"


def upgrade() -> None:
    """Create the table, its CHECKs and its indexes."""
    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("file_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("files.id", name="fk_cue_write_log_file_id_files"), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("cue_path", sa.Text(), nullable=True),
        sa.Column("cue_version", sa.Integer(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("written_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        # BARE constraint names: the ck naming convention adds the table prefix (phaze-x8tof).
        sa.CheckConstraint("status IN ('failed', 'noop', 'queued', 'written')", name="known_status"),
        sa.CheckConstraint("(status = 'queued') = (written_at IS NULL)", name="written_at_iff_reported"),
        sa.CheckConstraint("(status IN ('noop', 'written')) = (cue_path IS NOT NULL AND cue_version IS NOT NULL)", name="path_iff_file"),
        sa.CheckConstraint("cue_version IS NULL OR cue_version >= 1", name="cue_version_positive"),
        sa.CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="content_sha256_hex"),
    )
    op.create_index("ix_cue_write_log_file_id", _TABLE, ["file_id"])
    op.create_index("ix_cue_write_log_created_at", _TABLE, ["created_at"])
    op.create_index("uq_cue_write_log_one_queued_per_file", _TABLE, ["file_id"], unique=True, postgresql_where=sa.text("status = 'queued'"))


def downgrade() -> None:
    """Drop the table and with it every recorded CUE write; no other table references it."""
    op.drop_index("uq_cue_write_log_one_queued_per_file", table_name=_TABLE)
    op.drop_index("ix_cue_write_log_created_at", table_name=_TABLE)
    op.drop_index("ix_cue_write_log_file_id", table_name=_TABLE)
    op.drop_table(_TABLE)
