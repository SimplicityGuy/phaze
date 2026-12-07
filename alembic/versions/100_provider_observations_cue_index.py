"""Add ``ix_provider_observations_cue`` -- the CUE observations as a partial index on ``id`` (phaze-lkkk3).

"CUE-linked media" (``services.pipeline.common.cue_linked_media_clause``) joins a recording candidate to its
observation and tests ``payload ->> 'source_format' = 'cue'``. ``payload`` is a large JSONB stored out of line
(TOAST), so every evaluation of that test detoasts a payload: production EXPLAIN of the cloud staging walk
(``get_cloud_staging_candidates``, every 5 min) spent 526 ms of a 741 ms CUE-band page detoasting all 159,546
observations to find 9,382 CUE ones (504,364 buffers). A partial index on ``id`` whose predicate IS the test
answers it from the index, so neither a per-row probe nor the CUE set ever reads a payload.

Index-only DDL; no data migration. Built CONCURRENTLY with an autocommit connection and the INVALID-leftover
self-heal, mirroring migrations 058, 081 and 097.

Revision ID: 100
Revises: 099
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import context, op


revision: str = "100"
down_revision: str | None = "099"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Static string-literal DDL -- no interpolation, no user input reaches this SQL (mirrors migrations 058, 081 and 097).
_CREATE_INDEX = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_provider_observations_cue ON public.provider_source_observations "
    "USING btree (id) WHERE ((payload ->> 'source_format'::text) = 'cue'::text)"
)
_DROP_INDEX = "DROP INDEX CONCURRENTLY IF EXISTS public.ix_provider_observations_cue"
_CHECK_INVALID = "SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass('public.ix_provider_observations_cue')"


def upgrade() -> None:
    """Create the partial index concurrently, self-healing an INVALID leftover first."""
    with op.get_context().autocommit_block():
        if not context.is_offline_mode() and op.get_bind().execute(sa.text(_CHECK_INVALID)).scalar():
            op.execute(_DROP_INDEX)
        op.execute(_CREATE_INDEX)


def downgrade() -> None:
    """Drop the index concurrently."""
    with op.get_context().autocommit_block():
        op.execute(_DROP_INDEX)
