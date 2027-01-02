"""phaze-g6is1: a scan or watcher post at a moved file's current path updates that file instead of adding a second row.

Review R2 F2: execution rewrites ``current_path`` and never ``original_path``, so the upsert, keyed on
``(agent_id, original_path)``, inserted the moved file again the next time anything posted its new path,
and Duplicates listed the file as its own copy. Every move here goes through the real execution PATCH
(``/api/internal/agent/proposals/{id}/state``), and every post through the real upsert or move route.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from phaze.database import get_session
from phaze.enums.tag_write import TagWriteStatus
from phaze.models.analysis import AnalysisResult
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.scan_batch import ScanBatch, ScanStatus
from phaze.models.tag_write_log import TagWriteLog
from phaze.routers import agent_files, agent_proposals
from phaze.services.dedup import find_duplicate_groups
from tests._approved_content import approved_content


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


pytestmark = pytest.mark.asyncio

_OLD = "/music/incoming/set.mp3"
_NEW = "/music/sorted/Artist - Set.mp3"
_HASH = "a" * 64
_OTHER_HASH = "b" * 64


def _record(path: str, sha256: str = _HASH, size: int = 4096) -> dict[str, Any]:
    return {
        "sha256_hash": sha256,
        "original_path": path,
        "original_filename": path.rsplit("/", 1)[-1],
        "current_path": path,
        "file_type": "mp3",
        "file_size": size,
    }


@pytest_asyncio.fixture
async def client(session: AsyncSession, seed_test_agent: tuple[Agent, str], monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[AsyncClient]:
    """The real upsert, move and proposal-state routes, with the agent's LIVE sentinel batch seeded."""
    agent, raw_token = seed_test_agent
    session.add(ScanBatch(agent_id=agent.id, scan_path="<watcher>", status=ScanStatus.LIVE.value, total_files=0, processed_files=0))
    await session.commit()
    app = FastAPI(title="agent-files-current-path", version="test")
    app.include_router(agent_files.router)
    app.include_router(agent_proposals.router)
    app.dependency_overrides[get_session] = lambda: session
    monkeypatch.setattr(agent_files, "request_association", AsyncMock())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {raw_token}"}) as ac:
        yield ac


async def _post(client: AsyncClient, *records: dict[str, Any], batch_id: uuid.UUID | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"files": list(records)}
    if batch_id is not None:
        body["batch_id"] = str(batch_id)
    response = await client.post("/api/internal/agent/files", json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def _claimed_proposal(session: AsyncSession, file_id: uuid.UUID) -> uuid.UUID:
    proposal = RenameProposal(
        file_id=file_id,
        proposed_filename=_NEW.rsplit("/", 1)[-1],
        proposed_path="/music/sorted",
        status=ProposalStatus.EXECUTING,
        approved_sha256=approved_content(file_id, ProposalStatus.EXECUTING),
    )
    session.add(proposal)
    await session.commit()
    return proposal.id


async def _report_moved(client: AsyncClient, proposal_id: uuid.UUID, new_path: str = _NEW) -> dict[str, Any]:
    response = await client.patch(
        f"/api/internal/agent/proposals/{proposal_id}/state",
        json={"proposal_state": "executed", "file_state": "moved", "current_path": new_path},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _executed_move(client: AsyncClient, session: AsyncSession) -> FileRecord:
    """Discover a file at ``_OLD``, then execute its move to ``_NEW`` the way the agent reports it."""
    await _post(client, _record(_OLD))
    (row,) = await _rows(session)
    await _report_moved(client, await _claimed_proposal(session, row.id))
    (row,) = await _rows(session)
    assert (row.original_path, row.current_path) == (_OLD, _NEW)
    return row


async def _rows(session: AsyncSession) -> list[FileRecord]:
    session.expire_all()
    return list((await session.execute(select(FileRecord).order_by(FileRecord.original_path))).scalars().all())


async def _count(session: AsyncSession, model: Any) -> int:
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_a_scan_of_a_moved_files_new_path_updates_that_row_and_adds_none(client: AsyncClient, session: AsyncSession) -> None:
    """The review's reproduction: posting the current path answered inserted=1 and Duplicates showed two copies."""
    moved = await _executed_move(client, session)
    moved.missing_at = func.now()
    scan = ScanBatch(agent_id=moved.agent_id, scan_path="/music", status=ScanStatus.RUNNING.value, total_files=1, processed_files=0)
    session.add(scan)
    await session.commit()
    scan_id, moved_id = scan.id, moved.id

    body = await _post(client, _record(_NEW), batch_id=scan_id)

    assert (body["upserted"], body["inserted"], body["content_held"]) == (1, 0, 0)
    (row,) = await _rows(session)
    assert row.id == moved_id
    assert (row.original_path, row.current_path, row.sha256_hash) == (_OLD, _NEW, _HASH)
    assert row.batch_id == scan_id, "the rescan's batch is stamped, as for an unmoved file"
    assert row.missing_at is None
    assert await find_duplicate_groups(session) == [], "Duplicates must not list the file as its own copy"


async def test_a_genuinely_new_file_is_still_inserted_beside_the_moved_one(client: AsyncClient, session: AsyncSession) -> None:
    moved = await _executed_move(client, session)

    body = await _post(client, _record(_NEW), _record("/music/sorted/another.mp3", sha256=_OTHER_HASH))

    assert (body["upserted"], body["inserted"]) == (2, 1)
    rows = await _rows(session)
    assert [(row.original_path, row.current_path) for row in rows] == [(_OLD, _NEW), ("/music/sorted/another.mp3", "/music/sorted/another.mp3")]
    assert rows[0].id == moved.id


async def test_a_changed_hash_at_the_current_path_invalidates_content_state(client: AsyncClient, session: AsyncSession) -> None:
    """The bytes at the new path changed: the new hash is recorded and everything computed from the old bytes goes."""
    moved = await _executed_move(client, session)
    session.add_all([FileMetadata(file_id=moved.id, artist="Old Artist"), AnalysisResult(file_id=moved.id, bpm=128.0)])
    await session.commit()

    body = await _post(client, _record(_NEW, sha256=_OTHER_HASH, size=8192))

    assert (body["upserted"], body["inserted"], body["content_held"]) == (1, 0, 0)
    (row,) = await _rows(session)
    assert (row.id, row.sha256_hash, row.file_size) == (moved.id, _OTHER_HASH, 8192)
    assert await _count(session, FileMetadata) == 0
    assert await _count(session, AnalysisResult) == 0
    statuses = (await session.execute(select(RenameProposal.status).where(RenameProposal.file_id == moved.id))).scalars().all()
    assert statuses == [ProposalStatus.EXECUTED.value], "the record of the executed move is kept"


async def test_a_changed_hash_on_a_row_with_reviewed_state_is_held_not_duplicated(client: AsyncClient, session: AsyncSession) -> None:
    """A tag write is reviewed state: the row keeps its hash and analysis, nothing is inserted, and the reply counts it."""
    moved = await _executed_move(client, session)
    moved.missing_at = func.now()
    session.add_all(
        [
            AnalysisResult(file_id=moved.id, bpm=128.0),
            TagWriteLog(file_id=moved.id, before_tags={}, after_tags={"artist": "A"}, source="manual", status=TagWriteStatus.COMPLETED),
        ]
    )
    await session.commit()

    body = await _post(client, _record(_NEW, sha256=_OTHER_HASH))

    assert (body["upserted"], body["inserted"], body["content_held"]) == (1, 0, 1)
    (row,) = await _rows(session)
    assert (row.id, row.sha256_hash) == (moved.id, _HASH), "the recorded hash is kept, so execute's source check refuses a move"
    assert row.missing_at is None, "the file is present, whatever its bytes"
    assert await _count(session, AnalysisResult) == 1


async def test_an_ordinary_rescan_of_an_unmoved_file_is_unchanged(client: AsyncClient, session: AsyncSession) -> None:
    """The population this does not change: a row whose path never moved is upserted on its original path as before."""
    await _post(client, _record(_OLD))
    (before,) = await _rows(session)
    session.add(AnalysisResult(file_id=before.id, bpm=128.0))
    await session.commit()

    body = await _post(client, _record(_OLD, sha256=_OTHER_HASH))

    assert (body["upserted"], body["inserted"], body["content_held"]) == (1, 0, 0)
    (after,) = await _rows(session)
    assert (after.id, after.sha256_hash) == (before.id, _OTHER_HASH)
    assert await _count(session, AnalysisResult) == 1, "the original-path upsert never invalidated content, and still does not"


async def test_only_the_row_now_at_the_path_is_updated_not_the_one_moved_away_from_it(client: AsyncClient, session: AsyncSession) -> None:
    """One row moved OUT of a path, another moved INTO it: a post of that path is the second row's file."""
    moved_in = await _executed_move(client, session)
    moved_away = FileRecord(
        agent_id=moved_in.agent_id,
        sha256_hash="c" * 64,
        original_path=_NEW,  # discovered at _NEW, later moved away from it
        original_filename="x.mp3",
        current_path="/music/archive/x.mp3",
        file_type="mp3",
        file_size=1,
    )
    session.add(moved_away)
    moved_in.missing_at = moved_away.missing_at = func.now()
    await session.commit()
    moved_in_id, moved_away_id = moved_in.id, moved_away.id

    body = await _post(client, _record(_NEW))

    assert (body["upserted"], body["inserted"]) == (1, 0)
    rows = {row.id: row for row in await _rows(session)}
    assert set(rows) == {moved_in_id, moved_away_id}
    assert rows[moved_in_id].missing_at is None
    assert rows[moved_away_id].missing_at is not None, "the row moved away from the path is not the file there"
    assert (rows[moved_away_id].sha256_hash, rows[moved_away_id].file_size) == ("c" * 64, 1)


async def test_a_duplicate_an_earlier_rescan_left_is_still_refreshed(client: AsyncClient, session: AsyncSession) -> None:
    """Rows sharing a current path predate the fix; neither is deleted or left behind by the next scan."""
    moved = await _executed_move(client, session)
    duplicate = FileRecord(
        agent_id=moved.agent_id, sha256_hash=_HASH, original_path=_NEW, original_filename="x.mp3", current_path=_NEW, file_type="mp3", file_size=4096
    )
    duplicate.missing_at = func.now()
    session.add(duplicate)
    await session.commit()

    body = await _post(client, _record(_NEW))

    assert (body["upserted"], body["inserted"]) == (2, 0)
    assert all(row.missing_at is None for row in await _rows(session))


async def test_a_watcher_move_onto_a_moved_files_current_path_keeps_one_row(client: AsyncClient, session: AsyncSession) -> None:
    """The move route's fallback upsert goes through the same current-path match."""
    moved = await _executed_move(client, session)

    response = await client.post("/api/internal/agent/files/move", json={"previous_paths": [_OLD], "file": _record(_NEW)})

    assert response.status_code == 200, response.text
    assert response.json()["file_id"] == str(moved.id)
    assert [row.id for row in await _rows(session)] == [moved.id]


async def test_the_execution_report_retires_the_row_a_racing_scan_made_at_the_destination(client: AsyncClient, session: AsyncSession) -> None:
    """The scan reached the hard-linked destination before the agent's PATCH: the PATCH folds the scan's row away."""
    await _post(client, _record(_OLD))
    (row,) = await _rows(session)
    proposal_id = await _claimed_proposal(session, row.id)
    await _post(client, _record(_NEW))
    assert len(await _rows(session)) == 2

    body = await _report_moved(client, proposal_id)

    assert (body["duplicates_retired"], body["duplicates_kept"]) == (1, 0)
    rows = await _rows(session)
    assert [(r.id, r.original_path, r.current_path) for r in rows] == [(row.id, _OLD, _NEW)]
    assert await find_duplicate_groups(session) == []


@pytest.mark.parametrize("difference", ["hash", "reviewed state"])
async def test_the_execution_report_keeps_a_destination_row_it_cannot_prove_is_the_same_file(
    client: AsyncClient, session: AsyncSession, difference: str
) -> None:
    await _post(client, _record(_OLD))
    (row,) = await _rows(session)
    proposal_id = await _claimed_proposal(session, row.id)
    row_id = row.id
    await _post(client, _record(_NEW, sha256=_OTHER_HASH if difference == "hash" else _HASH))
    other_id = next(r.id for r in await _rows(session) if r.id != row_id)
    if difference == "reviewed state":
        session.add(TagWriteLog(file_id=other_id, before_tags={}, after_tags={"artist": "A"}, source="manual", status=TagWriteStatus.COMPLETED))
        await session.commit()

    body = await _report_moved(client, proposal_id)

    assert (body["duplicates_retired"], body["duplicates_kept"]) == (0, 1)
    rows = {r.id: r for r in await _rows(session)}
    assert set(rows) == {row_id, other_id}, "both rows are kept"
    assert rows[row_id].current_path == _NEW, "the move itself is still recorded"


async def test_the_execution_report_leaves_a_row_that_was_moved_away_from_the_destination(client: AsyncClient, session: AsyncSession) -> None:
    """A row discovered at the destination but since moved elsewhere is not the file there: neither retired nor counted."""
    await _post(client, _record(_OLD))
    (row,) = await _rows(session)
    row_id, agent_id = row.id, row.agent_id
    proposal_id = await _claimed_proposal(session, row_id)
    session.add(
        FileRecord(
            agent_id=agent_id,
            sha256_hash=_HASH,
            original_path=_NEW,
            original_filename="x.mp3",
            current_path="/music/archive/x.mp3",
            file_type="mp3",
            file_size=4096,
        )
    )
    await session.commit()

    body = await _report_moved(client, proposal_id)

    assert (body["duplicates_retired"], body["duplicates_kept"]) == (0, 0)
    assert len(await _rows(session)) == 2
