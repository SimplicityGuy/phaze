"""Migration 108 adds ``proposals.approved_sha256`` and ``proposals.sent_back_reason`` reversibly (phaze-ys1oo).

Operator decision 2027-01-01 (AskUserQuestion, dispatch session; durable record: the comments of bead phaze-ys1oo). Question
as put: "phaze will soon check at Execute that a file still has the content you approved. For files you approved BEFORE this
upgrade, phaze has no record of that content. What should happen to them?" Answer (selected option label, verbatim): "Keep the
approvals (Recommended)". So the upgrade stores each approved or executing row's file hash as its approved content.
"""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from .conftest import MIGRATIONS_TEST_DATABASE_URL, _build_alembic_config, _reset_schema, downgrade_to, upgrade_to


_COLUMNS = (
    "SELECT column_name, data_type, character_maximum_length, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_name = 'proposals' AND column_name IN ('approved_sha256', 'sent_back_reason') ORDER BY column_name"
)
_PREVIOUS = "107"
_STATUSES = ("pending", "approved", "executing", "executed", "failed", "rejected")


async def test_rows_approved_or_executing_at_the_upgrade_keep_their_approval_the_rest_stay_null_and_it_downgrades_away() -> None:
    cfg = _build_alembic_config(MIGRATIONS_TEST_DATABASE_URL)
    await _reset_schema(MIGRATIONS_TEST_DATABASE_URL)
    await asyncio.to_thread(upgrade_to, cfg, _PREVIOUS)
    engine = create_async_engine(MIGRATIONS_TEST_DATABASE_URL)
    try:
        async with engine.begin() as connection:
            assert (await connection.execute(text(_COLUMNS))).all() == []
            await connection.execute(
                text("INSERT INTO agents (id, name, kind, created_at, updated_at) VALUES ('a', 'a', 'fileserver', NOW(), NOW())")
            )
            # One file per status, each with its own hash, so a backfill that read the wrong file would show.
            for index, status in enumerate(_STATUSES):
                digit = "0123456789abcdef"[index]
                await connection.execute(
                    text(
                        "INSERT INTO files (id, sha256_hash, original_path, original_filename, current_path, file_type, file_size, agent_id) "
                        "VALUES (gen_random_uuid(), repeat(:digit, 64), :path, 'x.mp3', :path, 'mp3', 1, 'a')"
                    ),
                    {"digit": digit, "path": f"/x/{status}.mp3"},
                )
                await connection.execute(
                    text(
                        "INSERT INTO proposals (id, file_id, proposed_filename, status) "
                        "SELECT gen_random_uuid(), id, 'A.mp3', :status FROM files WHERE current_path = :path"
                    ),
                    {"status": status, "path": f"/x/{status}.mp3"},
                )
            # The accepted gap: a file rescanned with new content AFTER its approval and BEFORE the upgrade. Nothing recorded
            # what was approved, so the upgrade stores the new hash and the approval stands.
            await connection.execute(text("UPDATE files SET sha256_hash = repeat('e', 64) WHERE current_path = '/x/approved.mp3'"))
        await asyncio.to_thread(upgrade_to, cfg, "108")
        async with engine.connect() as connection:
            assert [tuple(row) for row in (await connection.execute(text(_COLUMNS))).all()] == [
                ("approved_sha256", "character varying", 64, "YES", None),
                ("sent_back_reason", "character varying", 32, "YES", None),
            ]
            stored = dict(
                (
                    await connection.execute(
                        text("SELECT p.status, p.approved_sha256 = f.sha256_hash FROM proposals p JOIN files f ON f.id = p.file_id")
                    )
                )
                .tuples()
                .all()
            )
            assert stored == {"approved": True, "executing": True, "pending": None, "executed": None, "failed": None, "rejected": None}
            assert (await connection.execute(text("SELECT count(*) FROM proposals WHERE sent_back_reason IS NOT NULL"))).scalar_one() == 0
            rescanned = "SELECT p.approved_sha256 FROM proposals p JOIN files f ON f.id = p.file_id WHERE f.current_path = '/x/approved.mp3'"
            assert (await connection.execute(text(rescanned))).scalar_one() == "e" * 64, "the accepted gap: the approval is kept"
        async with engine.begin() as connection:
            await connection.execute(text("UPDATE proposals SET sent_back_reason = 'content_changed' WHERE status = 'pending'"))
        await asyncio.to_thread(downgrade_to, cfg, _PREVIOUS)
        async with engine.connect() as connection:
            assert (await connection.execute(text(_COLUMNS))).all() == []
            assert sorted((await connection.execute(text("SELECT status FROM proposals"))).scalars().all()) == sorted(_STATUSES)
    finally:
        await engine.dispose()
