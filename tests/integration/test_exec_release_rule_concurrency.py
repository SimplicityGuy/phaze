# ruff: noqa: F811
"""The release rule under concurrency, against a REAL ``PostgresQueue`` and real connections (phaze-yflu8.4).

Every release locks its batch's ``saq_jobs`` rows (job rows first, then proposal rows, on every path) and records
their ``moved:`` flags in its own transaction. These tests run the pieces that can meet at once on independent
connections that see each other's COMMITTED writes: two reconcilers, two cron harvests, a claim against a cancel,
a worker writing its own job row the whole time, and a job row held by a stuck transaction. Each is bounded by
``asyncio.wait_for``, so a deadlock or a hang fails the test instead of the run.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any
import uuid

from httpx import ASGITransport, AsyncClient
import psycopg
import pytest
from saq.job import Status
from sqlalchemy import func, select, text, update

from phaze.models.dedup_resolution import DedupResolution
from phaze.models.execution import ExecutionLog
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_proposals import RECOVERED_MOVE_OPERATION
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload
from phaze.services import execution_evidence
from phaze.services.execution_cancel import cancel_batch, reconcile_stranded_batches
from phaze.services.execution_dispatch import claim_approved_proposals
from phaze.services.execution_evidence import harvest_commit_flags
from tests.integration.conftest import BROKER_DSN
from tests.integration.test_exec_commit_flag_retention import _agent, _NoBatchHash, _started, agent_queue  # noqa: F401
from tests.review.tasks.test_execution_claim_check import _controller, _seed_three_approved, valkey  # noqa: F401


if TYPE_CHECKING:
    from pathlib import Path

    import redis.asyncio as redis_async
    from saq.job import Job
    from saq.queue.postgres import PostgresQueue
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_BOUND_S = 30.0
"""Far longer than any of these steps takes; reaching it means something waited on a lock for ever."""

_NO_TASK_ROUTER: Any = type("_NoTaskRouter", (), {})()
"""Cancel's aborts need a router only for a queued, never-run job; these batches' jobs are always running."""


async def _batch(maker: async_sessionmaker[AsyncSession], agent_id: str, tmp_path: Path) -> tuple[uuid.UUID, list[Any]]:
    async with maker() as session:
        await _agent(session, agent_id)
        await _seed_three_approved(session, agent_id, tmp_path)
        batch_id = uuid.uuid4()
        items = (await claim_approved_proposals(session, batch_id))[agent_id]
        await session.commit()
    return batch_id, items


async def _stuck_on_its_last_try(queue: PostgresQueue, payload: ExecuteApprovedBatchPayload, flagged: uuid.UUID | None) -> Job:
    """A running job whose worker went silent two hours ago with no tries left: neither live nor an orphan."""
    job = await _started(queue, payload, ttl=3600, retries=1)
    if flagged is not None:
        job.meta.update({f"moved:{flagged}": "1", "ttl_before_pin": "3600"})
        await job.update(meta=job.meta, ttl=0)
    # SAQ counts a try as it starts one; on the last, attempts == retries (the project's default retries apply).
    await queue.update(job, attempts=job.retries, touched=job.touched - 2 * 3_600_000)
    return job


async def _age(maker: async_sessionmaker[AsyncSession], batch_id: uuid.UUID) -> None:
    async with maker() as session:
        await session.execute(
            update(RenameProposal).where(RenameProposal.exec_batch_id == batch_id).values(updated_at=func.now() - text("interval '1 hour'"))
        )
        await session.commit()


async def _recovered(maker: async_sessionmaker[AsyncSession], proposal_id: uuid.UUID) -> list[tuple[str, str]]:
    async with maker() as session:
        rows = await session.execute(select(ExecutionLog.status, ExecutionLog.operation).where(ExecutionLog.proposal_id == proposal_id))
        return sorted((row.status, row.operation) for row in rows)


async def _statuses(maker: async_sessionmaker[AsyncSession], ids: list[uuid.UUID]) -> list[tuple[str, uuid.UUID | None, object]]:
    async with maker() as session:
        rows = {
            row.id: (row.status, row.exec_batch_id, row.exec_started_at)
            for row in await session.execute(
                select(RenameProposal.id, RenameProposal.status, RenameProposal.exec_batch_id, RenameProposal.exec_started_at)
            )
        }
    return [rows[i] for i in ids]


async def _reconcile(maker: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    async with maker() as session:
        return await reconcile_stranded_batches(session, _NoBatchHash(), grace_seconds=0)  # type: ignore[arg-type]


async def _harvest(maker: async_sessionmaker[AsyncSession]) -> int:
    async with maker() as session:
        return await harvest_commit_flags(session)


async def _claim(maker: async_sessionmaker[AsyncSession], redis: redis_async.Redis, token: str, batch_id: uuid.UUID, item: Any) -> int:
    async with maker() as session:
        app = _controller(session, redis)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {token}"}) as http:
            body = {"batch_id": str(batch_id), "proposed_path": item.proposed_path, "proposed_filename": item.proposed_filename}
            response = await http.post(f"/api/internal/agent/proposals/{item.proposal_id}/claim", json=body)
    return response.status_code


async def _cancel(maker: async_sessionmaker[AsyncSession], redis: redis_async.Redis, batch_id: uuid.UUID) -> Any:
    async with maker() as session:
        return await cancel_batch(session=session, redis_client=redis, task_router=_NO_TASK_ROUTER, batch_id=batch_id)


async def test_two_reconcilers_at_once_record_one_proof_and_release_the_batch_once(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], agent_queue: tuple[str, PostgresQueue], tmp_path: Path
) -> None:
    _, maker = committed_db
    agent_id, queue = agent_queue
    batch_id, items = await _batch(maker, agent_id, tmp_path)
    first = items[0].proposal_id
    await _stuck_on_its_last_try(queue, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), first)
    await _age(maker, batch_id)

    totals = await asyncio.wait_for(asyncio.gather(_reconcile(maker), _reconcile(maker)), _BOUND_S)

    assert sum(t["released"] for t in totals) == 3, totals
    assert await _recovered(maker, first) == [("completed", RECOVERED_MOVE_OPERATION)]
    assert {status for status, _, _ in await _statuses(maker, [i.proposal_id for i in items])} == {ProposalStatus.APPROVED.value}


async def test_two_cron_harvests_at_once_record_one_proof(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], agent_queue: tuple[str, PostgresQueue], tmp_path: Path
) -> None:
    _, maker = committed_db
    agent_id, queue = agent_queue
    batch_id, items = await _batch(maker, agent_id, tmp_path)
    first = items[0].proposal_id
    job = await _stuck_on_its_last_try(queue, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), first)
    await queue.finish(job, Status.FAILED, error="ExecCommittedReportError")

    written = await asyncio.wait_for(asyncio.gather(_harvest(maker), _harvest(maker)), _BOUND_S)

    assert sorted(written) == [0, 1]
    assert await _recovered(maker, first) == [("completed", RECOVERED_MOVE_OPERATION)]


async def test_a_claim_against_a_cancel_either_starts_the_row_or_releases_it_never_both(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    agent_queue: tuple[str, PostgresQueue],
    tmp_path: Path,
    valkey: redis_async.Redis,
) -> None:
    """The claim stamps the start and the cancel's release says ``exec_started_at IS NULL``: they serialize on the row.

    The batch's job is running (its worker is the one asking), and touches its own row the whole time.
    """
    _, maker = committed_db
    agent_id, queue = agent_queue
    async with maker() as session:
        token = await _agent(session, agent_id)
        seeded = await _seed_three_approved(session, agent_id, tmp_path)
    ids = [p.id for p in seeded]
    outcomes: set[tuple[int, str]] = set()
    for _ in range(10):
        async with maker() as session:
            await session.execute(
                update(RenameProposal)
                .where(RenameProposal.id.in_(ids))
                .values(status=ProposalStatus.APPROVED.value, exec_batch_id=None, exec_started_at=None)
            )
            await session.commit()
            batch_id = uuid.uuid4()
            items = (await claim_approved_proposals(session, batch_id))[agent_id]
            await session.commit()
        job = await _started(queue, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), ttl=3600)
        stop = asyncio.Event()

        async def _touching(job: Job = job, stop: asyncio.Event = stop) -> int:
            touches = 0
            while not stop.is_set():
                await job.update()
                touches += 1
                await asyncio.sleep(0)
            return touches

        worker = asyncio.create_task(_touching())
        try:
            code, _outcome = await asyncio.wait_for(
                asyncio.gather(_claim(maker, valkey, token, batch_id, items[0]), _cancel(maker, valkey, batch_id)), _BOUND_S
            )
        finally:
            stop.set()
            touches = await asyncio.wait_for(worker, _BOUND_S)
        assert touches > 0
        status, owner, started = (await _statuses(maker, [items[0].proposal_id]))[0]
        if code == 204:
            assert (status, owner, started is not None) == (ProposalStatus.EXECUTING.value, batch_id, True), "a started row stays the job's"
        else:
            assert (code, status, owner) == (409, ProposalStatus.APPROVED.value, None), "a refused claim finds its row released"
        outcomes.add((code, status))
        await queue.finish(job, Status.COMPLETE)
    assert outcomes <= {(204, ProposalStatus.EXECUTING.value), (409, ProposalStatus.APPROVED.value)}


@contextlib.asynccontextmanager
async def _held(key: str) -> Any:
    """Another connection holds the job's row lock and sits idle in its transaction: a stuck holder."""
    conn = await psycopg.AsyncConnection.connect(BROKER_DSN)
    try:
        await conn.execute("BEGIN")
        await conn.execute("SELECT 1 FROM saq_jobs WHERE key = %s FOR UPDATE", (key,))
        yield
    finally:
        await conn.rollback()
        await conn.close()


async def test_a_held_job_row_cannot_make_a_claim_hang_and_a_reconcile_waits_for_the_next_tick(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    agent_queue: tuple[str, PostgresQueue],
    tmp_path: Path,
    valkey: redis_async.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock wait is bounded (``BATCH_JOB_LOCK_TIMEOUT_MS``, shortened here). A plain claim never touches job rows.

    The set-aside claim answers its refusal within the bound and still releases the row (its move never began). The
    reconciler, whose release may take started rows, releases nothing while the row is held, then releases next tick.
    """
    monkeypatch.setattr(execution_evidence, "BATCH_JOB_LOCK_TIMEOUT_MS", 300)
    _, maker = committed_db
    agent_id, queue = agent_queue
    async with maker() as session:
        token = await _agent(session, agent_id)
        await _seed_three_approved(session, agent_id, tmp_path)
        batch_id = uuid.uuid4()
        items = (await claim_approved_proposals(session, batch_id))[agent_id]
        await session.commit()
    first, set_aside, _third = items
    async with maker() as session:
        file_id = (await session.execute(select(RenameProposal.file_id).where(RenameProposal.id == set_aside.proposal_id))).scalar_one()
        session.add(DedupResolution(id=uuid.uuid4(), file_id=file_id, canonical_file_id=None))
        await session.commit()
    job = await _stuck_on_its_last_try(queue, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), None)
    await _age(maker, batch_id)

    async with _held(job.key):
        began = time.monotonic()
        assert await asyncio.wait_for(_claim(maker, valkey, token, batch_id, first), _BOUND_S) == 204
        assert time.monotonic() - began < 2.0, "a plain claim does not wait on job rows"
        began = time.monotonic()
        assert await asyncio.wait_for(_claim(maker, valkey, token, batch_id, set_aside), _BOUND_S) == 409
        assert time.monotonic() - began < 3.0, "the set-aside claim's lock wait is bounded"
        assert (await asyncio.wait_for(_reconcile(maker), _BOUND_S))["released"] == 0
    assert (await _statuses(maker, [set_aside.proposal_id]))[0][0] == ProposalStatus.APPROVED.value
    assert (await _statuses(maker, [first.proposal_id]))[0][0] == ProposalStatus.EXECUTING.value

    assert (await _reconcile(maker))["released"] == 2


async def test_a_late_worker_writes_its_flag_after_the_release_and_no_harvest_records_it(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], agent_queue: tuple[str, PostgresQueue], tmp_path: Path
) -> None:
    """A stuck job on its last try is released while its worker sleeps; the worker then wakes and writes its flag.

    The write is not refused and not lost (it waits for the release's row lock, then lands), but the proposal is no
    longer EXECUTING in that batch, so no harvest records it, even after the row is dispatched again. What then
    decides the file is that worker's own report (its COMPLETED audit row is the late report's evidence), or, if
    that is lost too, the next Execute's FAILED naming the destination. Never EXECUTED without a proof.
    """
    _, maker = committed_db
    agent_id, queue = agent_queue
    batch_id, items = await _batch(maker, agent_id, tmp_path)
    first = items[0].proposal_id
    job = await _stuck_on_its_last_try(queue, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), None)
    await _age(maker, batch_id)
    assert (await _reconcile(maker))["released"] == 3

    job.meta.update({f"moved:{first}": "1", "ttl_before_pin": "3600"})
    await asyncio.wait_for(job.update(meta=job.meta, ttl=0), _BOUND_S)
    async with maker() as session:
        batch_2 = uuid.uuid4()
        assert len((await claim_approved_proposals(session, batch_2))[agent_id]) == 3
        await session.commit()
    assert await _harvest(maker) == 0, "an unfinished job is not the cron pass's"
    await queue.finish(job, Status.FAILED, error="ExecCommittedReportError")
    assert await _harvest(maker) == 0, "its flag names the released batch, not the row's new one"
    assert await _recovered(maker, first) == []


# --- an unstarted release never unpins a job whose other flags are not recorded (independent check, finding 1) -----


async def _expire_at(maker: async_sessionmaker[AsyncSession], key: str) -> list[Any]:
    async with maker() as session:
        return [row.expire_at for row in await session.execute(text("SELECT expire_at FROM saq_jobs WHERE key = :k"), {"k": key})]


@pytest.mark.parametrize("ttl_before_pin", [-1, 3600], ids=["delete-at-once", "keep-an-hour"])
@pytest.mark.parametrize("caller", ["cancel", "set-aside-claim", "release-unsent"])
async def test_an_unstarted_release_leaves_the_job_pinned_while_a_started_rows_flag_is_unrecorded(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    agent_queue: tuple[str, PostgresQueue],
    tmp_path: Path,
    valkey: redis_async.Redis,
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    ttl_before_pin: int,
) -> None:
    """A lost report: the first row moved (flagged, started), the job died, and a release of the UNSTARTED rows comes first.

    That release records only its own rows' flags, so it must not hand the row back to SAQ's sweep: the first row's
    flag is the only proof, and the reconciler reads a finished row only while it is pinned. SAQ's real sweep runs
    past the job's own ttl, then the reconciler releases the first row with its proof.
    """
    import saq.queue.postgres as saq_postgres

    _, maker = committed_db
    agent_id, queue = agent_queue
    async with maker() as session:
        token = await _agent(session, agent_id)
        await _seed_three_approved(session, agent_id, tmp_path)
        batch_id = uuid.uuid4()
        items = (await claim_approved_proposals(session, batch_id))[agent_id]
        await session.commit()
    first, second = items[0].proposal_id, items[1].proposal_id
    async with maker() as session:
        await session.execute(update(RenameProposal).where(RenameProposal.id == first).values(exec_started_at=func.now()))
        await session.commit()
    job = await _started(queue, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), ttl=3600, retries=1)
    job.meta.update({f"moved:{first}": "1", "ttl_before_pin": str(ttl_before_pin)})
    await job.update(meta=job.meta, ttl=0)
    await queue.finish(job, Status.FAILED, error="ExecCommittedReportError")
    assert await _expire_at(maker, job.key) == [None], "pinned"

    if caller == "cancel":
        assert (await _cancel(maker, valkey, batch_id)).released == 2
    elif caller == "set-aside-claim":
        async with maker() as session:
            proposal = await session.get(RenameProposal, second)
            assert proposal is not None
            session.add(DedupResolution(id=uuid.uuid4(), file_id=proposal.file_id, canonical_file_id=None))
            await session.commit()
        assert await _claim(maker, valkey, token, batch_id, items[1]) == 409
    else:
        from phaze.services.execution_dispatch import release_unsent_proposals

        async with maker() as session:
            assert await release_unsent_proposals(session, batch_id, [second]) == 1
    assert (await _statuses(maker, [second]))[0][0] == ProposalStatus.APPROVED.value
    assert await _expire_at(maker, job.key) == [None], "still pinned: the first row's flag is not recorded yet"
    assert await _recovered(maker, first) == []

    real_now = saq_postgres.now_seconds
    monkeypatch.setattr(saq_postgres, "now_seconds", lambda: real_now() + 3_601)
    await queue.sweep()
    monkeypatch.setattr(saq_postgres, "now_seconds", real_now)
    assert await _expire_at(maker, job.key) == [None], "SAQ's sweep left the pinned row alone"

    await _age(maker, batch_id)
    assert (await _reconcile(maker))["released"] >= 1
    assert await _recovered(maker, first) == [("completed", RECOVERED_MOVE_OPERATION)]
    assert (await _statuses(maker, [first]))[0][0] == ProposalStatus.APPROVED.value
    expired = await _expire_at(maker, job.key)
    assert expired != [None], "the strict release recorded every flag, then gave the row its expiry back"
