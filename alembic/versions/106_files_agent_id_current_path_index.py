"""Add ``ix_files_agent_id_current_path``: find the row a moved file now lives at (phaze-g6is1).

Execution moves a file by rewriting ``files.current_path`` and never ``original_path``, so a later scan
or watcher event at the new path used to insert the file a second time. The agent file upsert
(``routers/agent_files.py``) now looks up every posted path against ``(agent_id, current_path)`` before
inserting, once per chunk; without this index that lookup is a sequential scan of ``files`` on every
chunk of every scan.

Deliberately NOT unique: rows sharing a ``current_path`` already exist wherever a rescan ran after an
applied move, and a unique index would fail to build on them. Count them first (the query is in the
bead) and dedupe before any constraint is considered.

Index-only DDL; no data migration. Built CONCURRENTLY with an autocommit connection and the INVALID-leftover
self-heal, mirroring migrations 058, 081 and 097: ``files`` takes every scan and watcher insert, and a plain
``CREATE INDEX`` would block them for the length of the build.

Revision ID: 106
Revises: 105
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import context, op


revision: str = "106"
down_revision: str | None = "105"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Static string-literal DDL -- no interpolation, no user input reaches this SQL (mirrors migrations 058, 081 and 097).
_CREATE_INDEX = "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_files_agent_id_current_path ON public.files USING btree (agent_id, current_path)"
_DROP_INDEX = "DROP INDEX CONCURRENTLY IF EXISTS public.ix_files_agent_id_current_path"
_CHECK_INVALID = "SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass('public.ix_files_agent_id_current_path')"


def upgrade() -> None:
    """Create the current-path index concurrently, self-healing an INVALID leftover first."""
    with op.get_context().autocommit_block():
        if not context.is_offline_mode() and op.get_bind().execute(sa.text(_CHECK_INVALID)).scalar():
            op.execute(_DROP_INDEX)
        op.execute(_CREATE_INDEX)


def downgrade() -> None:
    """Drop the index concurrently."""
    with op.get_context().autocommit_block():
        op.execute(_DROP_INDEX)
