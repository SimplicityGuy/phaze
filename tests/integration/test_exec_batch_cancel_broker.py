"""Cancel's broker half against a REAL ``PostgresQueue`` (phaze-o63kv, review R1 F3).

The pinned saq (0.26.5) ``Queue.abort`` on an ACTIVE job sets it ABORTING, and the worker's abort
timer then cancels the running task mid-move. So cancel aborts only jobs still QUEUED, under a row
lock (``execution_cancel.abort_queued_job``). This module pins that against SAQ's own tables and
blob format: a queued job ends ABORTED and can never be dequeued; an active job is left exactly as
it was; and the batch's jobs are found by the ``kwargs.batch_id`` SAQ really serializes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
import uuid

import pytest
from saq.job import Status

from phaze.services import execution_cancel
from phaze.tasks._shared import queue_defaults


if TYPE_CHECKING:
    from saq.queue.postgres import PostgresQueue
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _router(queue: PostgresQueue) -> SimpleNamespace:
    return SimpleNamespace(queue_for=lambda _agent_id, _lane: queue, legacy_base_queue=lambda _agent_id: queue)


async def test_only_a_queued_job_is_aborted_and_an_active_one_is_left_running(
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
) -> None:
    queue, session_factory = stage_env
    batch_id = uuid.uuid4()
    kwargs = {"batch_id": str(batch_id), "agent_id": "agent-x", "proposals": [], "sub_batch_index": 0}
    running = await queue.enqueue("execute_approved_batch", **kwargs, timeout=0, heartbeat=1800)
    assert running is not None
    dequeued = await queue.dequeue(timeout=5)
    assert dequeued is not None
    assert dequeued.key == running.key
    waiting = await queue.enqueue("execute_approved_batch", **{**kwargs, "sub_batch_index": 1}, timeout=0, heartbeat=1800)
    assert waiting is not None
    other = await queue.enqueue("execute_approved_batch", **{**kwargs, "batch_id": str(uuid.uuid4())})
    assert other is not None

    async with session_factory() as session:
        jobs = {job.key: job for job in await execution_cancel.find_batch_jobs(session, batch_id)}
    assert set(jobs) == {running.key, waiting.key}, "found by the kwargs.batch_id SAQ serializes, and only this batch's"
    assert (jobs[running.key].status, jobs[waiting.key].status) == ("active", "queued")
    assert jobs[running.key].agent_id == "agent-x"
    assert all(job.live for job in jobs.values())

    router = _router(queue)
    assert await execution_cancel.abort_queued_job(router, jobs[waiting.key]) is True  # type: ignore[arg-type]
    assert await execution_cancel.abort_queued_job(router, jobs[running.key]) is False  # type: ignore[arg-type]

    aborted = await queue.job(waiting.key)
    assert aborted is not None
    assert (aborted.status, aborted.error) == (Status.ABORTED, execution_cancel.ABORT_REASON)
    still = await queue.job(running.key)
    assert still is not None
    assert still.status == Status.ACTIVE, "an active job is never set ABORTING: that would cancel the move in flight"
    assert await queue.dequeue(timeout=1) is not None  # the OTHER batch's job; the aborted one is never dequeued
    assert await queue.dequeue(timeout=1) is None
    async with session_factory() as session:
        assert [job.key for job in await execution_cancel.find_batch_jobs(session, batch_id)] == [running.key]


async def test_a_queued_retry_whose_first_attempt_ran_is_never_aborted(
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A committed move whose report failed: the attempt died, SAQ re-queued the job, and cancel must leave it.

    The job is driven through SAQ's own worker bookkeeping (``attempts += 1`` and ACTIVE at start, as
    ``Worker.process`` does) and SAQ's own ``Queue.retry``, so the row is the one a real retry leaves.
    """
    # The 120 s wait before a retry (phaze-d3m3b) is not what this test is about: the replay is dequeued at once.
    monkeypatch.setitem(queue_defaults._FUNCTION_RETRY_DELAY_POLICY, "execute_approved_batch", 0)
    queue, session_factory = stage_env
    batch_id = uuid.uuid4()
    job = await queue.enqueue(
        "execute_approved_batch", batch_id=str(batch_id), agent_id="agent-x", proposals=[], sub_batch_index=0, timeout=0, heartbeat=1800, retries=3
    )
    assert job is not None
    started = await queue.dequeue(timeout=5)
    assert started is not None
    started.attempts += 1
    started.meta["moved:<uuid-1>"] = "1"  # what the move engine records once a file is committed
    await started.update(status=Status.ACTIVE)
    await queue.retry(started, "the report could not be delivered")
    requeued = await queue.job(job.key)
    assert requeued is not None
    assert (requeued.status, requeued.attempts) == (Status.QUEUED, 1)

    async with session_factory() as session:
        (found,) = await execution_cancel.find_batch_jobs(session, batch_id)
    assert (found.status, found.has_run, found.live) == ("queued", True, True)
    assert await execution_cancel.abort_queued_job(_router(queue), found) is False  # type: ignore[arg-type]
    # A caller snapshot taken before the job first ran is refused too: abort re-reads the job, before and under the lock.
    stale = execution_cancel.BatchJob(key=found.key, queue=found.queue, status="queued", blob={**found.blob, "attempts": 0}, now_ms=found.now_ms)
    assert await execution_cancel.abort_queued_job(_router(queue), stale) is False  # type: ignore[arg-type]

    still = await queue.job(job.key)
    assert still is not None
    assert (still.status, still.meta) == (Status.QUEUED, {"moved:<uuid-1>": "1"})
    replay = await queue.dequeue(timeout=5)
    assert replay is not None
    assert replay.key == job.key, "the replay runs, so it can report the file its first attempt moved"


async def test_a_job_a_worker_takes_between_the_read_and_the_lock_is_left_running(
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unlocked read sees QUEUED; a worker dequeues the job before the ``FOR UPDATE`` read. The locked read decides."""
    queue, session_factory = stage_env
    batch_id = uuid.uuid4()
    job = await queue.enqueue(
        "execute_approved_batch", batch_id=str(batch_id), agent_id="agent-x", proposals=[], sub_batch_index=0, timeout=0, heartbeat=1800
    )
    assert job is not None
    async with session_factory() as session:
        (found,) = await execution_cancel.find_batch_jobs(session, batch_id)
    real_job = queue.job

    async def _read_then_a_worker_takes_it(key: str) -> object:
        snapshot = await real_job(key)
        monkeypatch.setattr(queue, "job", real_job)  # only the first read races
        taken = await queue.dequeue(timeout=5)
        assert taken is not None
        assert taken.key == key
        return snapshot

    monkeypatch.setattr(queue, "job", _read_then_a_worker_takes_it)

    assert await execution_cancel.abort_queued_job(_router(queue), found) is False  # type: ignore[arg-type]
    still = await queue.job(job.key)
    assert still is not None
    assert (still.status, still.error) == (Status.ACTIVE, None), "the move that just started is never aborted under it"


async def test_a_job_that_runs_dies_and_is_requeued_between_the_read_and_the_lock_is_never_aborted(
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locked status read still says QUEUED, so only the re-read under the lock sees ``attempts == 1``: a retry."""
    # The 120 s wait before a retry (phaze-d3m3b) is not what this test is about: the replay is dequeued at once.
    monkeypatch.setitem(queue_defaults._FUNCTION_RETRY_DELAY_POLICY, "execute_approved_batch", 0)
    queue, session_factory = stage_env
    batch_id = uuid.uuid4()
    job = await queue.enqueue(
        "execute_approved_batch", batch_id=str(batch_id), agent_id="agent-x", proposals=[], sub_batch_index=0, timeout=0, heartbeat=1800, retries=3
    )
    assert job is not None
    async with session_factory() as session:
        (found,) = await execution_cancel.find_batch_jobs(session, batch_id)
    assert not found.has_run
    real_job = queue.job

    async def _read_then_it_runs_dies_and_is_requeued(key: str) -> object:
        snapshot = await real_job(key)
        monkeypatch.setattr(queue, "job", real_job)  # only the first read races
        started = await queue.dequeue(timeout=5)
        assert started is not None
        started.attempts += 1  # what Worker.process does as the job starts
        started.meta["moved:<uuid-1>"] = "1"
        await started.update(status=Status.ACTIVE)
        await queue.retry(started, "the agent died mid-batch")
        return snapshot

    monkeypatch.setattr(queue, "job", _read_then_it_runs_dies_and_is_requeued)

    assert await execution_cancel.abort_queued_job(_router(queue), found) is False  # type: ignore[arg-type]
    still = await queue.job(job.key)
    assert still is not None
    assert (still.status, still.attempts, still.meta) == (Status.QUEUED, 1, {"moved:<uuid-1>": "1"})
    replay = await queue.dequeue(timeout=5)
    assert replay is not None
    assert replay.key == job.key, "the replay runs, so it can report the file its first attempt moved"


async def test_a_job_on_a_queue_this_controller_does_not_build_is_left_alone(
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
) -> None:
    queue, session_factory = stage_env
    batch_id = uuid.uuid4()
    job = await queue.enqueue("execute_approved_batch", batch_id=str(batch_id), agent_id="agent-x", proposals=[], sub_batch_index=0)
    assert job is not None
    async with session_factory() as session:
        (found,) = await execution_cancel.find_batch_jobs(session, batch_id)
    elsewhere = SimpleNamespace(
        queue_for=lambda *_: SimpleNamespace(name="another-queue"), legacy_base_queue=lambda *_: SimpleNamespace(name="legacy")
    )

    assert await execution_cancel.abort_queued_job(elsewhere, found) is False  # type: ignore[arg-type]
    assert (
        await execution_cancel.abort_queued_job(elsewhere, execution_cancel.BatchJob(key="k", queue="q", status="queued", blob={}, now_ms=0)) is False
    )  # type: ignore[arg-type]
    refreshed = await queue.job(job.key)
    assert refreshed is not None
    assert refreshed.status == Status.QUEUED
