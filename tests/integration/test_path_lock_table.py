"""phaze-9sftf.4: the file upsert's path locks are bounded, so concurrent scan chunks cannot fill Postgres's lock table.

Advisory locks live in the server-wide shared lock table, sized ``max_locks_per_transaction`` x
(backend slots + prepared transactions). On the ``postgres:19-alpine`` defaults this stack runs (128 x
(100 connections + 16 autovacuum + 8 worker + 10 WAL sender + 2 special slots)) that is 17,408 locks,
and a lone session measured "out of shared memory" after exactly 17,408 advisory locks. When the upsert
took one lock per posted path, 18 concurrent 1,000-path chunks overflowed it, and from then on every
session on the server failed, not only the upserts. ``services/file_path_locks.py`` now takes at most
``FILE_PATH_LOCK_BUCKETS`` per agent per transaction.

The concurrency test sizes its chunk count from the server's own settings, so it exceeds the table
under per-path locking on whatever server runs it. Before launching anything it measures one chunk's
footprint and refuses to go on if it is above the bound: on a shared harness, a regression must fail
here rather than exhaust the lock table under every other suite on the server.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from phaze.config import get_settings
from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.scan_batch import ScanBatch, ScanStatus
from phaze.routers.agent_files import _upsert_rows
from phaze.routers.agent_proposals import patch_proposal_state
from phaze.schemas.agent_files import FileUpsertRecord
from phaze.schemas.agent_proposals import ProposalStatePatch
from phaze.services.agent_upsert import file_row
from phaze.services.file_path_locks import FILE_PATH_LOCK_BUCKETS, FILE_PATH_LOCK_CLASS, lock_file_paths, path_lock_key
from tests._approved_content import approved_content
from tests._lock_barrier import WEDGED_CONTENDER_CEILING_SEC, wait_for_blocked_waiter


if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


pytestmark = pytest.mark.integration

Factory = tuple["AsyncEngine", "async_sessionmaker[AsyncSession]"]

_CHUNK = get_settings().agent_file_chunk_max
_HASH = "b" * 64

# Every backend slot the lock table is sized for, besides max_connections (Postgres 19: autovacuum
# workers, background workers, WAL senders, and two special worker processes). Missing settings read 0.
_LOCK_TABLE_SQL = text(
    "SELECT current_setting('max_locks_per_transaction')::int * ("
    "current_setting('max_connections')::int + current_setting('max_prepared_transactions')::int "
    "+ coalesce(current_setting('autovacuum_worker_slots', true), '0')::int "
    "+ current_setting('max_worker_processes')::int + current_setting('max_wal_senders')::int + 2)"
)
_OWN_PATH_LOCKS_SQL = text(
    "SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'advisory' AND classid = :lock_class AND objsubid = 2"
).bindparams(lock_class=FILE_PATH_LOCK_CLASS)
_DATABASE_PATH_LOCKS_SQL = text(
    "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
    "WHERE a.datname = current_database() AND l.locktype = 'advisory' AND l.granted "
    "AND l.classid = :lock_class AND l.objsubid = 2"
).bindparams(lock_class=FILE_PATH_LOCK_CLASS)


def _agent(index: int) -> str:
    return f"lock-table-agent-{index:02d}"


def _paths(index: int) -> list[str]:
    return [f"/music/lock-table/{index:02d}/track-{n:04d}.mp3" for n in range(_CHUNK)]


def _chunk(index: int, batch_id: uuid.UUID) -> list[dict[str, Any]]:
    records = (
        FileUpsertRecord(
            sha256_hash=_HASH, original_path=path, original_filename=path.rsplit("/", 1)[-1], current_path=path, file_type="mp3", file_size=4096
        )
        for path in _paths(index)
    )
    return [file_row(record, _agent(index), batch_id) for record in records]


async def _seed_agents(maker: async_sessionmaker[AsyncSession], count: int) -> list[uuid.UUID]:
    """``count`` agents, each with its LIVE batch; returns the batch ids in agent order."""
    async with maker() as session:
        session.add_all(Agent(id=_agent(i), name=_agent(i), kind="fileserver", scan_roots=[]) for i in range(count))
        await session.flush()
        batches = [
            ScanBatch(agent_id=_agent(i), scan_path="<watcher>", status=ScanStatus.LIVE.value, total_files=0, processed_files=0) for i in range(count)
        ]
        session.add_all(batches)
        await session.commit()
        return [batch.id for batch in batches]


async def test_a_full_chunk_takes_one_lock_per_bucket_not_one_per_path(committed_db: Factory) -> None:
    """The per-chunk footprint: a 1,000-path chunk holds ``FILE_PATH_LOCK_BUCKETS`` path locks (it was 1,000)."""
    _engine, maker = committed_db
    (batch_id,) = await _seed_agents(maker, 1)
    async with maker() as session:
        outcome = await _upsert_rows(session, _chunk(0, batch_id))
        held = await session.scalar(_OWN_PATH_LOCKS_SQL)
        await session.rollback()
    assert len(outcome.rows) == _CHUNK
    assert held == FILE_PATH_LOCK_BUCKETS, f"a {_CHUNK}-path chunk held {held} path locks; the bound is {FILE_PATH_LOCK_BUCKETS}"


async def test_more_concurrent_full_chunks_than_the_lock_table_holds_per_path_all_commit(committed_db: Factory) -> None:
    """N concurrent full chunks, N x chunk size above the server's lock table, all hold their locks at once and commit.

    Each chunk is a different agent (as several agents scanning at once are), so under the bucketed keys
    none waits on another, and every one is held open until all have taken their locks: the peak is
    what the table must hold. Under one lock per path that peak overflowed the table, and the chunk
    that overflowed it failed with "out of shared memory".
    """
    _engine, maker = committed_db
    async with maker() as session:
        lock_table = int(await session.scalar(_LOCK_TABLE_SQL) or 0)
    chunks = lock_table // _CHUNK + 2
    assert chunks * _CHUNK > lock_table
    # The test itself must not need more connections than the server has.
    assert chunks <= 60, f"{chunks} concurrent chunks for a {lock_table}-lock table is more connections than this test should open"
    agent_keys = [{path_lock_key(_agent(i), path) for path in _paths(i)} for i in range(chunks)]
    assert sum(len(keys) for keys in agent_keys) == len(set().union(*agent_keys)), "two test agents share a lock key"
    batch_ids = await _seed_agents(maker, chunks)

    # Refuse before launching anything if one chunk alone is over the bound (see the module docstring).
    async with maker() as session:
        await _upsert_rows(session, _chunk(0, batch_ids[0]))
        one_chunk = await session.scalar(_OWN_PATH_LOCKS_SQL)
        await session.rollback()
    assert one_chunk is not None
    assert one_chunk <= FILE_PATH_LOCK_BUCKETS, (
        f"one chunk holds {one_chunk} path locks; {chunks} of them at once would exhaust this server's {lock_table}-lock table"
    )

    locked = 0
    all_locked = asyncio.Event()
    release = asyncio.Event()

    async def _hold_chunk(index: int) -> None:
        nonlocal locked
        async with maker() as session:
            await _upsert_rows(session, _chunk(index, batch_ids[index]))
            locked += 1
            if locked == chunks:
                all_locked.set()
            await release.wait()
            await session.commit()

    tasks = [asyncio.create_task(_hold_chunk(i)) for i in range(chunks)]
    everyone = asyncio.create_task(all_locked.wait())
    try:
        done, _pending = await asyncio.wait([everyone, *tasks], timeout=WEDGED_CONTENDER_CEILING_SEC, return_when=asyncio.FIRST_COMPLETED)
        early = [task for task in tasks if task in done]
        failures = [task.exception() for task in early]
        assert everyone in done, f"only {locked} of {chunks} chunks took their locks; first failures: {failures[:3]!r}"
        async with maker() as probe:
            peak = await probe.scalar(_DATABASE_PATH_LOCKS_SQL)
    finally:
        release.set()
        everyone.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert [r for r in results if isinstance(r, BaseException)] == []
    assert peak == chunks * FILE_PATH_LOCK_BUCKETS
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(FileRecord)) == chunks * _CHUNK


async def test_the_execution_report_waits_for_its_path_lock_before_locking_the_proposal(committed_db: Factory) -> None:
    """While the PATCH queues behind a held path lock, its proposal row is still free: path lock first, then rows."""
    _engine, maker = committed_db
    (batch_id,) = await _seed_agents(maker, 1)
    agent_id, old, new = _agent(0), "/music/incoming/set.mp3", "/music/sorted/Artist - Set.mp3"
    async with maker() as session:
        record = FileRecord(
            agent_id=agent_id,
            batch_id=batch_id,
            sha256_hash=_HASH,
            original_path=old,
            original_filename="set.mp3",
            current_path=old,
            file_type="mp3",
            file_size=4096,
        )
        session.add(record)
        await session.flush()
        proposal = RenameProposal(
            file_id=record.id,
            proposed_filename="Artist - Set.mp3",
            proposed_path="/music/sorted",
            status=ProposalStatus.EXECUTING,
            approved_sha256=approved_content(record.id, ProposalStatus.EXECUTING),
        )
        session.add(proposal)
        await session.commit()
        file_id, proposal_id = record.id, proposal.id

    async def _report() -> Any:
        async with maker() as session:
            agent = await session.get(Agent, agent_id)
            assert agent is not None
            body = ProposalStatePatch(proposal_state="executed", file_state="moved", current_path=new)
            return await patch_proposal_state(proposal_id, body, agent, session)

    holder = maker()
    await lock_file_paths(holder, [(agent_id, new)])
    contender = asyncio.create_task(_report())
    try:
        await wait_for_blocked_waiter(maker, contender)
        async with maker() as probe:
            try:
                free = await probe.scalar(select(RenameProposal.id).where(RenameProposal.id == proposal_id).with_for_update(nowait=True))
            except DBAPIError as exc:
                pytest.fail(f"the waiting PATCH already holds the proposal row lock: {exc}")
            await probe.rollback()
        assert free == proposal_id
    finally:
        await holder.rollback()
        await holder.close()
    response = await contender
    assert response.current_path == new
    async with maker() as session:
        assert await session.scalar(select(FileRecord.current_path).where(FileRecord.id == file_id)) == new
        assert await session.scalar(select(RenameProposal.status).where(RenameProposal.id == proposal_id)) == ProposalStatus.EXECUTED.value
