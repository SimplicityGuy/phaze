"""Add ``proposals.approved_sha256`` and ``proposals.sent_back_reason`` (phaze-ys1oo).

An in-place rescan rewrites ``files.sha256_hash`` and never writes the file's proposal. Execute used to read that
hash at dispatch and hand it to the agent, whose pre-move check then passed against the NEW content, so a file could
be moved under a name that was proposed and approved for other content. ``approved_sha256`` records which content
was approved: the approving UPDATE writes the hash the reviewed digest was checked against. Execute moves a row
only while it still equals ``files.sha256_hash``, and sends any other back to review, with ``sent_back_reason``
saying why, so the review row can tell the operator.

Backfill (operator decision 2027-01-01, bead phaze-ys1oo, selected option "Keep the approvals (Recommended)"): every
row ``approved`` or ``executing`` at the upgrade gets its file's CURRENT ``sha256_hash``. So every approval made
before the upgrade stands and moves as before. A rescan that changed a file between its approval and this upgrade is
not detected: that is the accepted gap. Every other row stays NULL.

Both columns are nullable with no default, so the DDL itself is catalog-only. It still takes an ACCESS EXCLUSIVE
lock on ``proposals``, and that lock is held until the transaction commits. ``alembic/env.py`` runs every pending
revision in one transaction, so reads and writes of ``proposals`` are blocked for the whole backfill (one UPDATE of
the approved and executing rows) and any later revision in the same upgrade. No index: every reader already filters
by ``status``.

Revision ID: 108
Revises: 107
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


revision: str = "108"
down_revision: str | None = "107"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the approved content hash and the sent-back reason, and keep every approval standing at the upgrade."""
    op.add_column("proposals", sa.Column("approved_sha256", sa.String(64), nullable=True))
    op.add_column("proposals", sa.Column("sent_back_reason", sa.String(32), nullable=True))
    op.execute(
        "UPDATE proposals SET approved_sha256 = files.sha256_hash FROM files "
        "WHERE proposals.file_id = files.id AND proposals.status IN ('approved', 'executing')"
    )


def downgrade() -> None:
    """Remove both columns."""
    op.drop_column("proposals", "sent_back_reason")
    op.drop_column("proposals", "approved_sha256")
