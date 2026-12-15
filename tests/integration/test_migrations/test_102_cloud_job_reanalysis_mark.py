"""Migration 102 adds ``cloud_job.reanalysis`` (NOT NULL, default false) reversibly (phaze-zy3jk)."""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from .conftest import MIGRATIONS_TEST_DATABASE_URL, _build_alembic_config, _reset_schema, downgrade_to, upgrade_to


_COLUMN = (
    "SELECT data_type, is_nullable, column_default FROM information_schema.columns WHERE table_name = 'cloud_job' AND column_name = 'reanalysis'"
)


async def test_the_reanalysis_mark_defaults_false_on_existing_rows_and_downgrades_away() -> None:
    cfg = _build_alembic_config(MIGRATIONS_TEST_DATABASE_URL)
    await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
    await asyncio.to_thread(upgrade_to, cfg, "101")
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
            await connection.execute(text("INSERT INTO cloud_job (id, file_id, status) SELECT gen_random_uuid(), id, 'awaiting' FROM files"))
        await asyncio.to_thread(upgrade_to, cfg, "102")
        async with engine.connect() as connection:
            assert tuple((await connection.execute(text(_COLUMN))).one()) == ("boolean", "NO", "false")
            assert (await connection.execute(text("SELECT reanalysis FROM cloud_job"))).scalar_one() is False
        await asyncio.to_thread(downgrade_to, cfg, "101")
        async with engine.connect() as connection:
            assert (await connection.execute(text(_COLUMN))).first() is None
    finally:
        await engine.dispose()
        await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
