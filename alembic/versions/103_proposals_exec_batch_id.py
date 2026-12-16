"""Add ``proposals.exec_batch_id`` and its index: the Execute batch that claimed a proposal (phaze-jm3z5).

POST /execution/start now claims the rows it dispatches: one conditional ``UPDATE`` moves them
``approved -> executing`` and stamps this column with the batch id (the ``exec:{batch_id}`` Redis
hash's id), committed before any job is enqueued. Undo, edit and reject refuse an ``executing`` row,
which closes review R1 F1 (an undo after dispatch let the queued job move the file anyway). The new
status itself needs no DDL: ``proposals.status`` is ``String(20)`` with no CHECK constraint.

The column ties a claimed row to its batch, so the dispatcher can release exactly the rows whose job
never reached the broker, and a later cancel or recovery can find a batch's rows. Nullable with no
default: every existing row is unclaimed. The index is built CONCURRENTLY with the INVALID-leftover
self-heal (migrations 058, 081, 097): ``proposals`` takes proposal-generation writes, and a plain
``CREATE INDEX`` would block them for the length of the build.

Revision ID: 103
Revises: 102
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import context, op


revision: str = "103"
down_revision: str | None = "102"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The column is added with raw DDL (see _ADD_COLUMN), which the add-column ANALYZE guard does not parse;
# the exemption is recorded anyway, at the call site, so the reasoning survives a switch to op.add_column.
ANALYZE_EXEMPT_TABLES = {
    "proposals": "exec_batch_id is NULL on every existing row; only dispatch claims write it, and those UPDATEs count toward autoanalyze",
}

# Static string-literal DDL -- no interpolation, no user input reaches this SQL (mirrors migrations 058, 081, 097).
# IF NOT EXISTS on the column too, not only the index: ``autocommit_block`` commits the column BEFORE
# the concurrent build, and the revision is stamped only after it, so a build interrupted part-way
# leaves the column in place and the revision unapplied. The re-run must get past the column to reach
# the INVALID-index self-heal below; a bare ADD COLUMN would fail there instead.
_ADD_COLUMN = "ALTER TABLE public.proposals ADD COLUMN IF NOT EXISTS exec_batch_id uuid"
_CREATE_INDEX = "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_proposals_exec_batch_id ON public.proposals USING btree (exec_batch_id)"
_DROP_INDEX = "DROP INDEX CONCURRENTLY IF EXISTS public.ix_proposals_exec_batch_id"
_CHECK_INVALID = "SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass('public.ix_proposals_exec_batch_id')"


def upgrade() -> None:
    """Add the claim column, then build its index concurrently, self-healing an INVALID leftover first."""
    op.execute(_ADD_COLUMN)
    with op.get_context().autocommit_block():
        if not context.is_offline_mode() and op.get_bind().execute(sa.text(_CHECK_INVALID)).scalar():
            op.execute(_DROP_INDEX)
        op.execute(_CREATE_INDEX)


def downgrade() -> None:
    """Drop the index concurrently, then the column.

    A downgrade with rows still ``executing`` leaves them in a status the previous code does not
    know; release or finish the batch first.
    """
    with op.get_context().autocommit_block():
        op.execute(_DROP_INDEX)
    op.drop_column("proposals", "exec_batch_id")
