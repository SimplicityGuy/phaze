"""phaze-g6is1: execution's current-path report, the watcher move and a scan of the same path, on real connections.

The agent hard-links a moved file at its destination BEFORE it PATCHes the new ``current_path``, so a
scan or watcher post of the destination can land in between. Row locks alone cannot order the two --
until the PATCH commits no row is at the destination, so the upsert would lock nothing and insert a
second row. Every writer that resolves a path to a row takes the path lock first
(``services/file_path_locks.py``), then row locks in ``original_path`` order. Each race below holds
one side's transaction open, launches the other on its own connection, and releases only once the
contender is observed queued (``tests/_lock_barrier.py``): whichever order they run in, one row is
left and nothing deadlocks.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, text

from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.scan_batch import ScanBatch, ScanStatus
from phaze.routers import agent_files
from phaze.routers.agent_files import UpsertOutcome, _upsert_rows
from phaze.schemas.agent_files import FileMoveRequest, FileUpsertRecord
from phaze.services.agent_upsert import file_row
from phaze.services.file_path_locks import FILE_PATH_LOCK_CLASS, CurrentPathOutcome, point_row_at_current_path
from tests._approved_content import approved_content
from tests._lock_barrier import run_contender_behind_held_lock, wait_for_blocked_waiter


if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


pytestmark = pytest.mark.integration

_AGENT = "test-fileserver"
_OLD = "/music/incoming/set.mp3"
_NEW = "/music/sorted/Artist - Set.mp3"
_HASH = "a" * 64

Factory = tuple["AsyncEngine", "async_sessionmaker[AsyncSession]"]


def _wire(path: str) -> FileUpsertRecord:
    return FileUpsertRecord(
        sha256_hash=_HASH, original_path=path, original_filename=path.rsplit("/", 1)[-1], current_path=path, file_type="mp3", file_size=4096
    )


async def _seed(maker: async_sessionmaker[AsyncSession], *, current_path: str = _OLD, claimed: bool = True) -> tuple[uuid.UUID, uuid.UUID]:
    """The agent, its LIVE batch and one file discovered at ``_OLD``; returns ``(file_id, live_batch_id)``."""
    async with maker() as session:
        session.add(Agent(id=_AGENT, name=_AGENT, kind="fileserver", scan_roots=[]))
        await session.flush()
        live = ScanBatch(agent_id=_AGENT, scan_path="<watcher>", status=ScanStatus.LIVE.value, total_files=0, processed_files=0)
        session.add(live)
        await session.flush()
        record = FileRecord(
            agent_id=_AGENT,
            batch_id=live.id,
            sha256_hash=_HASH,
            original_path=_OLD,
            original_filename="set.mp3",
            current_path=current_path,
            file_type="mp3",
            file_size=4096,
        )
        session.add(record)
        await session.flush()
        if claimed:
            session.add(
                RenameProposal(
                    file_id=record.id,
                    proposed_filename="Artist - Set.mp3",
                    proposed_path="/music/sorted",
                    status=ProposalStatus.EXECUTING,
                    approved_sha256=approved_content(record.id, ProposalStatus.EXECUTING),
                )
            )
        await session.commit()
        return record.id, live.id


async def _upsert(maker: async_sessionmaker[AsyncSession], batch_id: uuid.UUID) -> UpsertOutcome:
    async with maker() as session:
        outcome = await _upsert_rows(session, [file_row(_wire(_NEW), _AGENT, batch_id)])
        await session.commit()
        return outcome


async def _report_moved(maker: async_sessionmaker[AsyncSession], file_id: uuid.UUID) -> CurrentPathOutcome:
    async with maker() as session:
        record = await session.get(FileRecord, file_id)
        assert record is not None
        outcome = await point_row_at_current_path(session, record, _NEW)
        await session.commit()
        return outcome


async def _paths(maker: async_sessionmaker[AsyncSession]) -> list[tuple[uuid.UUID, str, str]]:
    async with maker() as session:
        rows = (
            await session.execute(select(FileRecord.id, FileRecord.original_path, FileRecord.current_path).order_by(FileRecord.original_path))
        ).all()
        return [tuple(row) for row in rows]  # type: ignore[misc]


async def test_a_scan_waiting_on_the_execution_report_updates_the_moved_row(committed_db: Factory) -> None:
    """Execution reports first: the scan queues on the path lock, then finds the row at its new path."""
    _engine, maker = committed_db
    file_id, live_id = await _seed(maker)
    holder = maker()
    record = await holder.get(FileRecord, file_id)
    assert record is not None
    await point_row_at_current_path(holder, record, _NEW)

    outcome = await run_contender_behind_held_lock(maker, holder, _upsert(maker, live_id), release=holder.commit)

    assert [(row.id, row.inserted) for row in outcome.rows] == [(file_id, False)]
    assert await _paths(maker) == [(file_id, _OLD, _NEW)]


async def test_an_execution_report_waiting_on_a_scan_retires_the_row_the_scan_made(committed_db: Factory) -> None:
    """The scan reaches the hard link first: the report queues on the path lock, then folds the scan's row away."""
    _engine, maker = committed_db
    file_id, live_id = await _seed(maker)
    holder = maker()
    held = await _upsert_rows(holder, [file_row(_wire(_NEW), _AGENT, live_id)])
    assert [row.inserted for row in held.rows] == [True]

    outcome = await run_contender_behind_held_lock(maker, holder, _report_moved(maker, file_id), release=holder.commit)

    assert (outcome.duplicates_retired, outcome.duplicates_kept) == (1, 0)
    assert await _paths(maker) == [(file_id, _OLD, _NEW)]


async def test_a_watcher_move_waiting_on_a_scan_of_its_new_path_leaves_one_row(committed_db: Factory, monkeypatch: pytest.MonkeyPatch) -> None:
    """The move route takes the same path locks first, so it sees the scan's committed row and retires the old one."""
    _engine, maker = committed_db
    _file_id, live_id = await _seed(maker, claimed=False)
    monkeypatch.setattr(agent_files, "request_association", AsyncMock())
    holder = maker()
    await _upsert_rows(holder, [file_row(_wire(_NEW), _AGENT, live_id)])

    async def _move() -> Any:
        async with maker() as session:
            agent = await session.get(Agent, _AGENT)
            assert agent is not None
            request: Any = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
            return await agent_files.move_file(FileMoveRequest(previous_paths=[_OLD], file=_wire(_NEW)), request, agent, session)

    response = await run_contender_behind_held_lock(maker, holder, _move(), release=holder.commit)

    assert response.retired == 1
    (only,) = await _paths(maker)
    assert only[1:] == (_NEW, _NEW)
    assert only[0] == response.file_id


async def test_the_upsert_takes_its_path_locks_before_any_row_lock(committed_db: Factory) -> None:
    """While the upsert waits on a moved row's row lock, it already holds its path lock -- the one shared order."""
    _engine, maker = committed_db
    file_id, live_id = await _seed(maker, current_path=_NEW)
    holder = maker()
    await holder.execute(select(FileRecord.id).where(FileRecord.id == file_id).with_for_update())
    contender = asyncio.create_task(_upsert(maker, live_id))
    try:
        await wait_for_blocked_waiter(maker, contender)
        async with maker() as probe:
            path_locks = await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                    "WHERE a.datname = current_database() AND l.locktype = 'advisory' AND l.granted "
                    "AND l.classid = :lock_class AND l.objsubid = 2"
                ),
                {"lock_class": FILE_PATH_LOCK_CLASS},
            )
        assert path_locks == 1, "the waiting upsert holds its path lock, in the two-key space"
    finally:
        await holder.rollback()
        await holder.close()
    outcome = await contender
    assert [(row.id, row.inserted) for row in outcome.rows] == [(file_id, False)]
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(FileRecord)) == 1
