"""Add ``cloud_job.reanalysis``: marks a hold written by ``reanalyze-completed`` (phaze-zy3jk).

``phaze backfill reanalyze-completed --cancel`` has to release the cloud holds the producer wrote and nothing else.
It used to recognise them by shape (an ``awaiting`` row over an OLDER terminal analysis in bucket A or B), which cannot
tell a bucket C hold (an analysis that already has embeddings) from any other writer's hold over an older analysis.
The producer now records what it wrote: ``reanalysis`` is true on a hold ``reanalyze-completed`` wrote and false on every
other row, including every existing one (no backfill: holds written before this column are still recognised by the old
shape, which was sound for buckets A and B).

Additive and cheap: one NOT NULL boolean with a constant default, which Postgres adds without rewriting the table.
Operator decision 2026-12-15, recorded on bead phaze-zy3jk. Question as put: "Making undo cover the cloud holds means
storing a marker on each hold, which needs a database migration. How should the bead handle it?" Answer as given:
"Add the marker in this bead (Recommended)".

Revision ID: 102
Revises: 101
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


revision: str = "102"
down_revision: str | None = "101"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ANALYZE_EXEMPT_TABLES = {
    "cloud_job": "reanalysis is false on every existing row and read only by the operator's --cancel; no planner decision depends on it",
}


def upgrade() -> None:
    """Add the hold-origin marker."""
    op.add_column("cloud_job", sa.Column("reanalysis", sa.Boolean(), server_default="false", nullable=False))


def downgrade() -> None:
    """Remove the hold-origin marker."""
    op.drop_column("cloud_job", "reanalysis")
