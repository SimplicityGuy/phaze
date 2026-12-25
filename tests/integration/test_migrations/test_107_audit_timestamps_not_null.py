"""Migration 107 sets NOT NULL on five audit timestamps, and refuses without changing anything when a NULL exists (phaze-soj2l)."""

import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .conftest import MIGRATIONS_TEST_DATABASE_URL, _build_alembic_config, _reset_schema, downgrade_to, upgrade_to


_PREVIOUS = "106"
_COLUMNS = (
    ("discogs_links", "created_at"),
    ("discogs_links", "updated_at"),
    ("tag_write_log", "created_at"),
    ("tag_write_log", "updated_at"),
    ("tag_write_log", "written_at"),
)
_NULLABLE = """
    SELECT table_name, column_name, is_nullable FROM information_schema.columns
     WHERE table_schema = 'public' AND (table_name, column_name) IN (
           ('discogs_links', 'created_at'), ('discogs_links', 'updated_at'),
           ('tag_write_log', 'created_at'), ('tag_write_log', 'updated_at'), ('tag_write_log', 'written_at'))
"""


async def _nullability(engine: AsyncEngine) -> dict[tuple[str, str], str]:
    async with engine.connect() as connection:
        rows = (await connection.execute(text(_NULLABLE))).tuples().all()
    return {(table, column): nullable for table, column, nullable in rows}


async def _version(engine: AsyncEngine) -> str:
    async with engine.connect() as connection:
        return str((await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar_one())


async def _seed(engine: AsyncEngine, rows: int) -> None:
    """``rows`` tag writes and ``rows`` Discogs candidates, every timestamp set by its ``now()`` default."""
    async with engine.begin() as connection:
        await connection.execute(text("INSERT INTO agents (id, name, kind, created_at, updated_at) VALUES ('a', 'a', 'fileserver', NOW(), NOW())"))
        file_id, tracklist_id, version_id, track_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await connection.execute(
            text(
                "INSERT INTO files (id, sha256_hash, original_path, original_filename, current_path, file_type, file_size, agent_id) "
                "VALUES (:id, repeat('a', 64), '/x/a.mp3', 'a.mp3', '/x/a.mp3', 'mp3', 1, 'a')"
            ),
            {"id": file_id},
        )
        await connection.execute(
            text(
                "INSERT INTO tracklists (id, external_id, source_url, auto_linked, source, status, created_at, updated_at) "
                "VALUES (:id, 'seed', 'https://example.com/tl', false, 'manual', 'approved', NOW(), NOW())"
            ),
            {"id": tracklist_id},
        )
        await connection.execute(
            text("INSERT INTO tracklist_versions (id, tracklist_id, version_number, scraped_at) VALUES (:id, :tid, 1, NOW())"),
            {"id": version_id, "tid": tracklist_id},
        )
        await connection.execute(
            text("INSERT INTO tracklist_tracks (id, version_id, position) VALUES (:id, :vid, 1)"), {"id": track_id, "vid": version_id}
        )
        for _ in range(rows):
            await connection.execute(
                text(
                    "INSERT INTO tag_write_log (id, file_id, before_tags, after_tags, source, status) VALUES (:id, :fid, '{}', '{}', 'manual', 'completed')"
                ),
                {"id": uuid.uuid4(), "fid": file_id},
            )
            await connection.execute(
                text("INSERT INTO discogs_links (id, track_id, discogs_release_id, confidence, status) VALUES (:id, :tid, 'r-1', 0.5, 'candidate')"),
                {"id": uuid.uuid4(), "tid": track_id},
            )


@pytest.mark.parametrize(("table", "column"), _COLUMNS)
async def test_a_null_in_any_column_refuses_the_upgrade_and_changes_nothing(table: str, column: str) -> None:
    cfg = _build_alembic_config(MIGRATIONS_TEST_DATABASE_URL)
    await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
    await asyncio.to_thread(upgrade_to, cfg, _PREVIOUS)
    engine = create_async_engine(MIGRATIONS_TEST_DATABASE_URL)
    try:
        await _seed(engine, rows=3)
        async with engine.begin() as connection:
            # Two of the three rows lose this column's value; the other four columns stay clean.
            # Identifiers come from the fixed _COLUMNS tuple, never from input.
            await connection.execute(text(f"UPDATE {table} SET {column} = NULL WHERE id IN (SELECT id FROM {table} LIMIT 2)"))  # noqa: S608
        before = await _nullability(engine)
        assert set(before.values()) == {"YES"}

        with pytest.raises(RuntimeError) as refused:
            await asyncio.to_thread(upgrade_to, cfg, "107")

        message = str(refused.value)
        assert f"{table}.{column}: 2 NULL row(s)" in message
        assert "nothing was changed" in message
        assert message.count("NULL row(s)") == 1, "only the column that holds NULLs is named"
        # Nothing partial: all five columns still allow NULL, the clean ones included, and the database is still at 106.
        assert await _nullability(engine) == before
        assert await _version(engine) == _PREVIOUS
    finally:
        await engine.dispose()
        await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)


async def test_nulls_in_several_columns_are_all_named() -> None:
    cfg = _build_alembic_config(MIGRATIONS_TEST_DATABASE_URL)
    await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
    await asyncio.to_thread(upgrade_to, cfg, _PREVIOUS)
    engine = create_async_engine(MIGRATIONS_TEST_DATABASE_URL)
    try:
        await _seed(engine, rows=2)
        async with engine.begin() as connection:
            await connection.execute(text("UPDATE discogs_links SET updated_at = NULL"))
            await connection.execute(text("UPDATE tag_write_log SET written_at = NULL WHERE id IN (SELECT id FROM tag_write_log LIMIT 1)"))
        with pytest.raises(RuntimeError) as refused:
            await asyncio.to_thread(upgrade_to, cfg, "107")
        message = str(refused.value)
        assert "discogs_links.updated_at: 2 NULL row(s)" in message
        assert "tag_write_log.written_at: 1 NULL row(s)" in message
        assert await _version(engine) == _PREVIOUS
    finally:
        await engine.dispose()
        await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)


async def test_clean_data_upgrades_to_not_null_keeps_every_row_and_downgrades() -> None:
    cfg = _build_alembic_config(MIGRATIONS_TEST_DATABASE_URL)
    await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
    await asyncio.to_thread(upgrade_to, cfg, _PREVIOUS)
    engine = create_async_engine(MIGRATIONS_TEST_DATABASE_URL)
    try:
        await _seed(engine, rows=3)
        await asyncio.to_thread(upgrade_to, cfg, "107")
        assert await _version(engine) == "107"
        assert set((await _nullability(engine)).values()) == {"NO"}
        async with engine.connect() as connection:
            counts = [(await connection.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one() for table in ("tag_write_log", "discogs_links")]  # noqa: S608
        assert counts == [3, 3]

        # The database now enforces what the models declare: a NULL is rejected.
        with pytest.raises(IntegrityError, match="not-null"):
            async with engine.begin() as connection:
                await connection.execute(text("UPDATE tag_write_log SET written_at = NULL"))

        await asyncio.to_thread(downgrade_to, cfg, _PREVIOUS)
        assert set((await _nullability(engine)).values()) == {"YES"}
        assert await _version(engine) == _PREVIOUS
    finally:
        await engine.dispose()
        await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
