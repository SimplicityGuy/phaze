"""Migration 105 adds ``proposals.exec_started_at`` reversibly (phaze-o63kv)."""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from .conftest import MIGRATIONS_TEST_DATABASE_URL, _build_alembic_config, _reset_schema, downgrade_to, upgrade_to


_COLUMN = (
    "SELECT data_type, is_nullable, column_default FROM information_schema.columns WHERE table_name = 'proposals' AND column_name = 'exec_started_at'"
)
_PREVIOUS = "104"


async def test_rows_already_executing_read_as_started_the_rest_as_null_and_it_downgrades_away() -> None:
    cfg = _build_alembic_config(MIGRATIONS_TEST_DATABASE_URL)
    await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
    await asyncio.to_thread(upgrade_to, cfg, _PREVIOUS)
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
                text(
                    "INSERT INTO proposals (id, file_id, proposed_filename, status, exec_batch_id) "
                    "SELECT gen_random_uuid(), id, 'A.mp3', 'executing', gen_random_uuid() FROM files"
                )
            )
            await connection.execute(
                text("INSERT INTO proposals (id, file_id, proposed_filename, status) SELECT gen_random_uuid(), id, 'B.mp3', 'approved' FROM files")
            )
        await asyncio.to_thread(upgrade_to, cfg, "105")
        async with engine.connect() as connection:
            assert tuple((await connection.execute(text(_COLUMN))).one()) == ("timestamp with time zone", "YES", None)
            stamps = dict((await connection.execute(text("SELECT status, exec_started_at IS NOT NULL FROM proposals"))).tuples().all())
            # A row claimed before the column existed may be mid-move: unknown reads as started, so cancel leaves it alone.
            assert stamps == {"executing": True, "approved": False}
        async with engine.begin() as connection:
            await connection.execute(text("UPDATE proposals SET exec_started_at = NOW()"))
        await asyncio.to_thread(downgrade_to, cfg, _PREVIOUS)
        async with engine.connect() as connection:
            assert (await connection.execute(text(_COLUMN))).first() is None
            assert sorted((await connection.execute(text("SELECT status FROM proposals"))).scalars().all()) == ["approved", "executing"]
    finally:
        await engine.dispose()
