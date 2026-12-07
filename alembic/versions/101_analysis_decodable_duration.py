"""Add ``analysis.decodable_duration_sec``: the length of the audio that decodes, when it ends early (phaze-sx6xf).

Some mp3s turn undecodable part-way through while every header reader estimates their full length from bitrate x size
(phaze-9aife's production examples: estimated 5,336.9 s, audio ending at about 262 s). ``analyze_file`` now finds where
the decode stops and counts its windows over that length. This column records it, set ONLY for such a file and NULL
for every other one, including every existing row. ``metadata.duration`` keeps the estimate unchanged, so the pair is
the flag: a non-NULL value here means the stored duration is an estimate longer than the audio.

Additive only: one nullable column, no backfill (a re-analysis fills it). Operator decision 2026-12-07, recorded on
bead phaze-sx6xf: "A: new analysis column (Recommended)".

Revision ID: 101
Revises: 100
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


revision: str = "101"
down_revision: str | None = "100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ANALYZE_EXEMPT_TABLES = {
    "analysis": "decodable_duration_sec is display-only and NULL on every existing row; no filter, join, or sort reads it",
}


def upgrade() -> None:
    """Add the nullable decodable-duration column."""
    op.add_column("analysis", sa.Column("decodable_duration_sec", sa.Float(), nullable=True))


def downgrade() -> None:
    """Remove the decodable-duration column."""
    op.drop_column("analysis", "decodable_duration_sec")
