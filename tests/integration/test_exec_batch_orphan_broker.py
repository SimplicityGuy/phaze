"""A batch whose agent never returns, against a REAL ``PostgresQueue`` (phaze-9sftf.6, PR #860 review).

``PostgresQueue.sweep`` -- the only thing that requeues a stuck job -- runs inside a worker of that job's
own queue (``saq/worker.py``), and every agent has its own queues. So when an agent host dies or is
revoked, its stuck execute job is never swept, and counting it live (it is still retryable) kept the
batch's started rows EXECUTING forever. The reconciler now retires such an orphan (a DELETE that is a
compare-and-swap on the stored job) and releases the rows; a live agent's stuck job is left to SAQ.

Every write here COMMITS: the broker writes on its own psycopg connection, and the reconciler reads
``saq_jobs`` through SQLAlchemy, so one shared rolled-back transaction would not exercise either. The
job is driven through SAQ's own bookkeeping (``dequeue``; ``attempts += 1`` and ACTIVE at start, as
``Worker.process`` does; ``Queue.update`` for the heartbeat touch), so every row is one SAQ really writes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
import uuid

import pytest
from saq.job import Status
from sqlalchemy import func, select, text, update

from phaze.models.agent import Agent
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services import execution_cancel
from phaze.services.execution_cancel import reconcile_stranded_batches
from phaze.services.execution_dispatch import claim_approved_proposals
from phaze.tasks._shared import queue_defaults
from tests._execute_capability import execute_capable_status
from tests.review.routers.test_execution_claim import _proposal


if TYPE_CHECKING:
    from saq import Job
    from saq.queue.postgres import PostgresQueue
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_AGENT = "agent-orphan"
_TWO_HOURS_MS = 2 * 3_600_000


class _NoBatchHash:
    """Redis with the batch's ``exec:`` hash expired (its 24 h TTL), which is all the reconciler asks of it here."""

    async def hget(self, _key: str, _field: str) -> None:
        return None

    async def exists(self, _key: str) -> int:
        return 0


async def _world(maker: async_sessionmaker[AsyncSession], *, last_seen_ago_s: int | None, revoked: bool = False) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """An agent, two proposals claimed by one batch while it was alive, the second one's move begun; then the agent's state."""
    async with maker() as session:
        session.add(Agent(id=_AGENT, name=_AGENT, scan_roots=["/music"], last_status=execute_capable_status()))
        await session.commit()
        await session.execute(update(Agent).where(Agent.id == _AGENT).values(last_seen_at=func.now()))
        proposals = [await _proposal(session, agent_id=_AGENT), await _proposal(session, agent_id=_AGENT)]
        batch_id = uuid.uuid4()
        claimed = await claim_approved_proposals(session, batch_id)
        assert sum(len(items) for items in claimed.values()) == 2
        await session.execute(update(RenameProposal).where(RenameProposal.id == proposals[1].id).values(exec_started_at=func.now()))
        await session.execute(
            update(Agent)
            .where(Agent.id == _AGENT)
            .values(
                last_seen_at=None if last_seen_ago_s is None else func.now() - text(f"interval '{int(last_seen_ago_s)} seconds'"),
                revoked_at=func.now() if revoked else None,
            )
        )
        await session.commit()
    return batch_id, [p.id for p in proposals]


async def _started_job(queue: PostgresQueue, batch_id: uuid.UUID, *, silent_for_ms: int) -> Job:
    """The batch's execute job, started by a worker that then fell silent for ``silent_for_ms``."""
    job = await queue.enqueue(
        "execute_approved_batch", batch_id=str(batch_id), agent_id=_AGENT, proposals=[], sub_batch_index=0, timeout=0, heartbeat=1800, retries=4
    )
    assert job is not None
    started = await queue.dequeue(timeout=5)
    assert started is not None
    assert started.key == job.key
    started.attempts += 1  # what Worker.process does as the job starts
    started.meta["move_intent_hash:<uuid-2>"] = "<hash-1>"  # the second proposal's move had begun
    await started.update(status=Status.ACTIVE)
    await queue.update(started, touched=started.touched - silent_for_ms)
    stored = await queue.job(job.key)
    assert stored is not None
    assert stored.heartbeat == 1800, "the project hook pins the execute heartbeat"
    assert (stored.status, stored.attempts, stored.retryable, stored.stuck) == (Status.ACTIVE, 1, True, silent_for_ms > 1_800_000)
    return stored


async def _rows(maker: async_sessionmaker[AsyncSession], ids: list[uuid.UUID]) -> list[tuple[Any, ...]]:
    async with maker() as session:
        result = await session.execute(
            select(RenameProposal.status, RenameProposal.exec_batch_id, RenameProposal.exec_started_at).where(RenameProposal.id.in_(ids))
        )
        return sorted((row.status, row.exec_batch_id, row.exec_started_at is not None) for row in result)


async def _reconcile(maker: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    async with maker() as session:
        return await reconcile_stranded_batches(session, _NoBatchHash(), grace_seconds=0)  # type: ignore[arg-type]


@pytest.mark.parametrize(("last_seen_ago_s", "revoked"), [(3_600, False), (None, False), (5, True)], ids=["dead", "never-seen", "revoked"])
async def test_a_gone_agents_stuck_retryable_job_is_retired_and_its_rows_released(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
    last_seen_ago_s: int | None,
    revoked: bool,
) -> None:
    """Acceptance 1: agent gone, job active with attempts < retries and a stale heartbeat -> rows released.

    Started rows go back too: operator decision 2026-12-23 on bead phaze-o63kv ("retrying is ok").
    """
    _, maker = committed_db
    queue, _ = stage_env
    batch_id, ids = await _world(maker, last_seen_ago_s=last_seen_ago_s, revoked=revoked)
    job = await _started_job(queue, batch_id, silent_for_ms=_TWO_HOURS_MS)

    assert await _reconcile(maker) == {"batches": 1, "released": 2, "started": 1}

    assert await _rows(maker, ids) == [(ProposalStatus.APPROVED, None, False)] * 2
    assert await queue.job(job.key) is None
    # The agent comes back: its worker's first sweep finds nothing to requeue, and nothing can be dequeued.
    assert await queue.sweep(abort=0.1) == []
    assert await queue.dequeue(timeout=1) is None


async def test_a_sweep_that_read_the_job_before_it_was_retired_cannot_requeue_it(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
) -> None:
    """Acceptance 3, the race the other way: a returning worker's sweep SELECTed the stuck job, then the reconciler ran.

    The sweep's remaining steps for that row are SAQ's own: ``abort`` (an UPDATE by key), ``refresh``, and ``retry``
    (an UPDATE by key). On a deleted key none of them writes a row, so the job is never replayed.
    """
    _, maker = committed_db
    queue, _ = stage_env
    batch_id, ids = await _world(maker, last_seen_ago_s=3_600)
    await _started_job(queue, batch_id, silent_for_ms=_TWO_HOURS_MS)
    (seen_by_the_sweep,) = [job for job in await queue.jobs([j.key for j in await _batch_jobs(maker, batch_id)]) if job is not None]

    assert (await _reconcile(maker))["released"] == 2

    await queue.abort(seen_by_the_sweep, error=queue.swept_error_message)
    with pytest.raises(RuntimeError, match="doesn't exist"):
        await seen_by_the_sweep.refresh(0.1)
    assert seen_by_the_sweep.retryable
    await queue.retry(seen_by_the_sweep, error=queue.swept_error_message)
    assert await queue.job(seen_by_the_sweep.key) is None
    assert await queue.dequeue(timeout=1) is None
    assert await _rows(maker, ids) == [(ProposalStatus.APPROVED, None, False)] * 2


async def test_the_old_job_reconnecting_after_its_retire_writes_nothing_back(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
) -> None:
    """A partitioned (not dead) agent whose job was retired reconnects, and its coroutine carries on.

    Every SAQ write that job makes from here is SAQ's own UPDATE by key: the move engine's heartbeat touch, a
    progress update, and the worker's ``finish`` when the coroutine ends. On the deleted key none of them
    recreates the row, so the job is never requeued, and the worker's abort timer (which looks the job up by
    key) finds nothing to act on. What the coroutine does to FILES is decided elsewhere: every later proposal's
    claim is refused, since its row is no longer this batch's (``routers/agent_proposals``).
    """
    _, maker = committed_db
    queue, _ = stage_env
    batch_id, ids = await _world(maker, last_seen_ago_s=3_600)
    old = await _started_job(queue, batch_id, silent_for_ms=_TWO_HOURS_MS)
    assert (await _reconcile(maker))["released"] == 2

    await old.update()  # the move engine's touch (tasks/execution._job_toucher)
    await queue.update(old, progress=0.5)
    assert await queue.jobs([old.key]) == [None], "the worker's abort timer finds no row, so it cancels nothing"
    await queue.finish(old, Status.COMPLETE, result={"executed": 1})

    assert await queue.job(old.key) is None
    assert await queue.sweep(abort=0.1) == []
    assert await queue.dequeue(timeout=1) is None
    assert await _rows(maker, ids) == [(ProposalStatus.APPROVED, None, False)] * 2


@pytest.mark.parametrize("last_seen_ago_s", [0, 200], ids=["alive", "stale"])
async def test_a_live_agents_stuck_job_is_left_to_its_own_sweep_and_replay(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
    last_seen_ago_s: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 2: an agent that is alive but whose worker has not swept yet keeps SAQ's own retry; no row is touched."""
    # The 120 s wait before a retry (phaze-d3m3b) is not what this test is about: the replay is dequeued at once.
    monkeypatch.setitem(queue_defaults._FUNCTION_RETRY_DELAY_POLICY, "execute_approved_batch", 0)
    _, maker = committed_db
    queue, _ = stage_env
    batch_id, ids = await _world(maker, last_seen_ago_s=last_seen_ago_s)
    job = await _started_job(queue, batch_id, silent_for_ms=_TWO_HOURS_MS)
    before = (await queue.job(job.key)).to_dict()  # type: ignore[union-attr]

    assert await _reconcile(maker) == {"batches": 0, "released": 0, "started": 0}
    assert (await queue.job(job.key)).to_dict() == before  # type: ignore[union-attr]
    assert await _rows(maker, ids) == [(ProposalStatus.EXECUTING, batch_id, False), (ProposalStatus.EXECUTING, batch_id, True)]

    # The agent's own worker now sweeps: SAQ requeues the stuck job, and the replay keeps the started move's metadata.
    assert await queue.sweep(abort=0.1) == [job.key]
    requeued = await queue.job(job.key)
    assert requeued is not None
    assert (requeued.status, requeued.attempts, requeued.meta) == (Status.QUEUED, 1, {"move_intent_hash:<uuid-2>": "<hash-1>"})
    assert await _reconcile(maker) == {"batches": 0, "released": 0, "started": 0}, "a queued replay is live"
    replay = await queue.dequeue(timeout=5)
    assert replay is not None
    assert replay.key == job.key


async def test_a_job_its_worker_is_still_touching_is_never_retired_even_if_the_agent_reads_dead(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
) -> None:
    """Acceptance 3: a heartbeat touch is a broker write by the worker running the job, so it cannot be double-run."""
    _, maker = committed_db
    queue, _ = stage_env
    batch_id, ids = await _world(maker, last_seen_ago_s=3_600)
    job = await _started_job(queue, batch_id, silent_for_ms=60_000)

    assert (await _reconcile(maker))["released"] == 0
    still = await queue.job(job.key)
    assert still is not None
    assert still.status == Status.ACTIVE
    assert [status for status, _, _ in await _rows(maker, ids)] == [ProposalStatus.EXECUTING] * 2


async def test_a_worker_that_touches_the_job_after_the_read_wins_over_the_retire(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 3: the reconciler read a stuck job, then its worker came back to life and touched it (SAQ's own write).

    The DELETE compares the whole stored job, so it deletes nothing, the rows stay, and the job keeps running.

    phaze-yflu8.4: the reconciler now reads the jobs WITH a row lock (``lock_batch_jobs``), so the worker's own write
    can no longer land between the read and the delete: it lands before the lock, and is seen, or waits until the
    reconciler commits (the late worker, ``tests/integration/test_exec_release_rule_concurrency.py``). This is the first
    case: the worker comes back after the reconciler found the batch over, just before its jobs are read.
    """
    _, maker = committed_db
    queue, _ = stage_env
    batch_id, ids = await _world(maker, last_seen_ago_s=3_600)
    job = await _started_job(queue, batch_id, silent_for_ms=_TWO_HOURS_MS)
    real_lock = execution_cancel.lock_batch_jobs

    async def _the_worker_touches_it_then_read(session: AsyncSession, b: uuid.UUID, **kwargs: Any) -> list[Any]:
        running = await queue.job(job.key)
        assert running is not None
        await running.update()  # the move engine's progress touch (tasks/execution._job_toucher)
        return await real_lock(session, b, **kwargs)

    monkeypatch.setattr(execution_cancel, "lock_batch_jobs", _the_worker_touches_it_then_read)

    assert await _reconcile(maker) == {"batches": 0, "released": 0, "started": 0}
    still = await queue.job(job.key)
    assert still is not None
    assert (still.status, still.stuck) == (Status.ACTIVE, False)
    assert [status for status, _, _ in await _rows(maker, ids)] == [ProposalStatus.EXECUTING] * 2


async def _batch_jobs(maker: async_sessionmaker[AsyncSession], batch_id: uuid.UUID) -> list[execution_cancel.BatchJob]:
    async with maker() as session:
        return await execution_cancel.find_batch_jobs(session, batch_id)
