"""Migration 104 creates ``cue_write_log`` reversibly, with one queued row per file and CHECKed outcomes (phaze-bujj6)."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from .conftest import MIGRATIONS_TEST_DATABASE_URL, _build_alembic_config, _reset_schema, downgrade_to, upgrade_to


_AT = datetime(2026, 12, 16, tzinfo=UTC)
_FILE_ID = "00000000-0000-0000-0000-000000000001"
_INSERT = (
    "INSERT INTO cue_write_log (id, file_id, content_sha256, status, cue_path, cue_version, written_at) "
    "VALUES (gen_random_uuid(), :file_id, :sha, :status, :cue_path, :cue_version, :written_at)"
)
_QUEUED = {"file_id": _FILE_ID, "sha": "b" * 64, "status": "queued", "cue_path": None, "cue_version": None, "written_at": None}
_WRITTEN = {**_QUEUED, "status": "written", "cue_path": "/archive/<set-01>.cue", "cue_version": 1, "written_at": _AT}


async def _tables(connection: object) -> set[str]:
    rows = await connection.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))  # type: ignore[attr-defined]
    return set(rows.scalars().all())


async def test_the_table_holds_one_queued_row_per_file_refuses_impossible_rows_and_downgrades_away() -> None:
    cfg = _build_alembic_config(MIGRATIONS_TEST_DATABASE_URL)
    await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
    await asyncio.to_thread(upgrade_to, cfg, "103")
    engine = create_async_engine(MIGRATIONS_TEST_DATABASE_URL)
    try:
        async with engine.begin() as connection:
            assert "cue_write_log" not in await _tables(connection)
            await connection.execute(
                text("INSERT INTO agents (id, name, kind, created_at, updated_at) VALUES ('a', 'a', 'fileserver', NOW(), NOW())")
            )
            await connection.execute(
                text(
                    "INSERT INTO files (id, sha256_hash, original_path, original_filename, current_path, file_type, file_size, agent_id) "
                    "VALUES (:file_id, repeat('a', 64), '/archive/<set-01>.mp3', '<set-01>.mp3', '/archive/<set-01>.mp3', 'mp3', 1, 'a')"
                ),
                {"file_id": _FILE_ID},
            )
        await asyncio.to_thread(upgrade_to, cfg, "104")
        async with engine.begin() as connection:
            await connection.execute(text(_INSERT), _WRITTEN)
            await connection.execute(text(_INSERT), {**_WRITTEN, "status": "noop"})
            await connection.execute(text(_INSERT), _QUEUED)
        for overrides in (
            {},  # a second queued row for the same file
            {"status": "written", "written_at": _AT},  # written with no path
            {"status": "failed"},  # an outcome with no reported time
            {"status": "deleted", "written_at": _AT},
            {**_WRITTEN, "cue_version": 0},
            {**_WRITTEN, "sha": "B" * 64},
            {**_WRITTEN, "file_id": "00000000-0000-0000-0000-000000000009"},  # no such file
        ):
            with pytest.raises(IntegrityError):
                async with engine.begin() as connection:
                    await connection.execute(text(_INSERT), {**_QUEUED, **overrides})
        async with engine.connect() as connection:
            assert (await connection.execute(text("SELECT count(*) FROM cue_write_log"))).scalar_one() == 3
        await asyncio.to_thread(downgrade_to, cfg, "103")
        async with engine.connect() as connection:
            assert "cue_write_log" not in await _tables(connection)
        await asyncio.to_thread(upgrade_to, cfg, "104")
        async with engine.connect() as connection:
            assert "cue_write_log" in await _tables(connection)
    finally:
        await engine.dispose()
