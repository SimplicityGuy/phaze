"""Migration 103 adds ``proposals.exec_batch_id`` and its index reversibly (phaze-jm3z5)."""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from .conftest import MIGRATIONS_TEST_DATABASE_URL, _build_alembic_config, _reset_schema, downgrade_to, upgrade_to


_COLUMN = (
    "SELECT data_type, is_nullable, column_default FROM information_schema.columns WHERE table_name = 'proposals' AND column_name = 'exec_batch_id'"
)
_INDEX = "SELECT indisvalid, pg_get_indexdef(indexrelid) FROM pg_index WHERE indexrelid = to_regclass('public.ix_proposals_exec_batch_id')"


async def test_the_claim_column_is_null_on_existing_rows_indexed_and_downgrades_away() -> None:
    cfg = _build_alembic_config(MIGRATIONS_TEST_DATABASE_URL)
    await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
    await asyncio.to_thread(upgrade_to, cfg, "102")
    engine = create_async_engine(MIGRATIONS_TEST_DATABASE_URL)
    try:
        async with engine.begin() as connection:
            assert (await connection.execute(text(_COLUMN))).first() is None
            await connection.execute(
                text("INSERT INTO agents (id, name, kind, created_at, updated_at) VALUES ('a', 'a', 'fileserver', NOW(), NOW())")
            )
            await connection.execute(
                text(
                    "INSERT INTO files (id, sha256_hash, original_path, original_filename, current_path, file_type, file_size, agent_id) "
                    "VALUES (gen_random_uuid(), repeat('a', 64), '/x/a.mp3', 'a.mp3', '/x/a.mp3', 'mp3', 1, 'a')"
                )
            )
            await connection.execute(
                text("INSERT INTO proposals (id, file_id, proposed_filename, status) SELECT gen_random_uuid(), id, 'A.mp3', 'approved' FROM files")
            )
        await asyncio.to_thread(upgrade_to, cfg, "103")
        async with engine.connect() as connection:
            assert tuple((await connection.execute(text(_COLUMN))).one()) == ("uuid", "YES", None)
            assert (await connection.execute(text("SELECT exec_batch_id FROM proposals"))).scalar_one() is None
            valid, definition = (await connection.execute(text(_INDEX))).one()
        assert valid
        assert definition.endswith("USING btree (exec_batch_id)"), definition
        # The new status needs no DDL: proposals.status is a bare String(20), so a claimed row is storable.
        async with engine.begin() as connection:
            await connection.execute(text("UPDATE proposals SET status = 'executing', exec_batch_id = gen_random_uuid()"))
            await connection.execute(text("UPDATE proposals SET status = 'approved', exec_batch_id = NULL"))
        await asyncio.to_thread(downgrade_to, cfg, "102")
        async with engine.connect() as connection:
            assert (await connection.execute(text(_COLUMN))).first() is None
            assert (await connection.execute(text(_INDEX))).first() is None
        # An interrupted run: the column committed (autocommit_block commits it before the concurrent
        # build), the build left an INVALID index, and the revision was never stamped. The re-run must
        # get past the existing column and rebuild the index rather than skip it forever.
        async with engine.begin() as connection:
            await connection.execute(text("ALTER TABLE proposals ADD COLUMN exec_batch_id uuid"))
            await connection.execute(text("CREATE INDEX ix_proposals_exec_batch_id ON public.proposals USING btree (exec_batch_id)"))
            await connection.execute(
                text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass('public.ix_proposals_exec_batch_id')")
            )
        await asyncio.to_thread(upgrade_to, cfg, "103")
        async with engine.connect() as connection:
            assert (await connection.execute(text(_INDEX))).one()[0], "the invalid leftover was dropped and rebuilt"
            assert tuple((await connection.execute(text(_COLUMN))).one()) == ("uuid", "YES", None)
    finally:
        await engine.dispose()
        await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
