"""Add ``proposals.exec_started_at``: when the agent's claim check let this row's move begin (phaze-o63kv).

An ``executing`` row used to be one state whether its job had not reached it yet or was already
copying its file. Cancelling a batch has to tell those apart: a row nobody has started can go back
to ``approved``, but one whose move is under way must stay ``executing`` until the agent reports,
or the next Execute would claim it again and two jobs would move one file.

The agent's claim check (``POST /api/internal/agent/proposals/{id}/claim``, phaze-hbfms) now stamps
this column in the same conditional ``UPDATE`` that answers it, and cancel releases only rows where
it is NULL. Nullable, no default. Every row already ``executing`` when this runs is backfilled as
started: its claims were answered by a controller that recorded nothing, so whether its move began is
unknown, and unknown must read as started. Cancel then leaves those rows alone (the agent reports them
as usual), and the stranded-batch reconciler still recovers them once no job for their batch is live.
Every other row stays NULL. No index: every reader filters by ``exec_batch_id`` (indexed by migration
103) first.

Revision ID: 105
Revises: 104
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


revision: str = "105"
down_revision: str | None = "104"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable claim-check timestamp, and mark every row already executing as started."""
    op.add_column("proposals", sa.Column("exec_started_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE proposals SET exec_started_at = NOW() WHERE status = 'executing' AND exec_started_at IS NULL")


def downgrade() -> None:
    """Remove the claim-check timestamp."""
    op.drop_column("proposals", "exec_started_at")
