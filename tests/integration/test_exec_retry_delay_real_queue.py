# ruff: noqa: F811
"""A controller outage shorter than the retry window does not fail an Execute batch, on a REAL queue (phaze-d3m3b).

Review R1 F3: execute jobs retried with SAQ's default ``retry_delay`` of 0 and the agent client gives up in about
4 s, so a controller restart of under a minute used every retry and failed the batch. ``apply_project_job_defaults``
now pins a fixed delay (``constants.EXECUTE_JOB_RETRY_DELAY_SEC``) on every execute enqueue.

Real: the ``PostgresQueue`` built by ``build_pipeline_queue`` (the project hooks, the delay pin among them), a real
SAQ ``Worker`` that dequeues, runs, fails and retries the job, the real ``execute_approved_batch`` moving real files,
and the real ``PhazeAgentClient`` talking to the real controller routes over ASGI. The outage is the transport
refusing every request, which is what the agent sees while the controller is down. Only two numbers are scaled for
test time: the pinned delay (3 s instead of 120 s; ``scheduled`` is whole seconds, so a retry runs 2 to 3 s later)
and the client's own backoff sleep (skipped). The control: the same outage with the delay of 0 SAQ ships with fails
the job and the batch.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any
import uuid

import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from saq import Worker
from saq.job import Status
from sqlalchemy import select

from phaze.constants import EXECUTE_JOB_RETRY_DELAY_SEC
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload
from phaze.services.agent_client import PhazeAgentClient
from phaze.services.execution_dispatch import claim_approved_proposals
from phaze.tasks import execution
from phaze.tasks._shared import queue_defaults
from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives
from tests.integration.test_exec_commit_flag_retention import _agent, agent_queue  # noqa: F401  (fixture)
from tests.review.tasks._execution_contract_scenarios import _patch_settings
from tests.review.tasks.test_execution_claim_check import _controller, _seed_three_approved, _start_counters, valkey  # noqa: F401


if TYPE_CHECKING:
    from pathlib import Path

    import redis.asyncio as redis_async
    from saq.queue.postgres import PostgresQueue
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_OUTAGE_S = 1.0
_SCALED_DELAY_S = 3


class _ControllerDown(httpx.AsyncBaseTransport):
    """The controller's transport, refusing every request until the outage is over."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.up_at = 0.0
        self.refused = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if time.monotonic() < self.up_at:
            self.refused += 1
            raise httpx.ConnectError("connection refused", request=request)
        return await self.inner.handle_async_request(request)


async def _no_sleep(_seconds: float) -> None:
    return None


async def _run_batch_through_a_worker(
    maker: async_sessionmaker[AsyncSession], queue: PostgresQueue, agent_id: str, root: Path, valkey: redis_async.Redis
) -> tuple[Any, list[str], int]:
    """Claim three approved proposals, enqueue the batch's job, start the outage, let a real Worker run it to the end."""
    async with maker() as session:
        token = await _agent(session, agent_id)
        await _seed_three_approved(session, agent_id, root)
        batch_id = uuid.uuid4()
        items = (await claim_approved_proposals(session, batch_id))[agent_id]
        await session.commit()
        key = await _start_counters(valkey, batch_id, agent_id, total=3)
        payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items)

        down = _ControllerDown(ASGITransport(app=_controller(session, valkey)))
        http = AsyncClient(transport=down, base_url="http://test", headers={"Authorization": f"Bearer {token}"})
        api = PhazeAgentClient(base_url="http://test", token=token, _client=http, _retry_sleep=_no_sleep)

        async def _startup(ctx: dict[str, Any]) -> None:
            ctx["api_client"] = api
            ctx["filesystem_primitives"] = LocalFilesystemPrimitives()

        worker = Worker(queue, functions=[execution.execute_approved_batch], concurrency=1, dequeue_timeout=0.2, startup=_startup)
        job = await queue.enqueue("execute_approved_batch", **payload.model_dump(mode="json"))
        assert job is not None
        down.up_at = time.monotonic() + _OUTAGE_S
        running = asyncio.create_task(worker.start())
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                await asyncio.sleep(0.2)
                await job.refresh()
                if job.status in (Status.COMPLETE, Status.FAILED):
                    break
        finally:
            await worker.stop()
            running.cancel()
            with contextlib.suppress(BaseException):
                await running
            await http.aclose()
        statuses = list((await session.execute(select(RenameProposal.status).order_by(RenameProposal.proposed_filename))).scalars())
        batch_status = await valkey.hget(key, "status")
        await valkey.delete(key)
    assert down.refused > 0, "the outage refused the first attempt"
    return job, statuses, 0 if batch_status is None else 1 if batch_status == "complete" else 2


def test_the_production_delay_gives_a_window_of_minutes_and_backoff_is_off() -> None:
    """The pin itself: a fixed delay (never SAQ's full-jitter backoff), 6 minutes of retries at the default 4."""
    assert queue_defaults._FUNCTION_RETRY_DELAY_POLICY == {"execute_approved_batch": EXECUTE_JOB_RETRY_DELAY_SEC}
    assert EXECUTE_JOB_RETRY_DELAY_SEC == 120
    assert (4 - 1) * EXECUTE_JOB_RETRY_DELAY_SEC == 360


async def test_an_outage_shorter_than_the_retry_window_does_not_fail_the_batch(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    agent_queue: tuple[str, PostgresQueue],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
) -> None:
    """Acceptance 4. The first attempt meets the outage and fails; SAQ runs the retry after the delay; the batch completes."""
    _, maker = committed_db
    agent_id, queue = agent_queue
    _patch_settings(monkeypatch, [str(tmp_path)])
    monkeypatch.setitem(queue_defaults._FUNCTION_RETRY_DELAY_POLICY, "execute_approved_batch", _SCALED_DELAY_S)

    job, statuses, batch = await _run_batch_through_a_worker(maker, queue, agent_id, tmp_path, valkey)

    assert (job.retry_delay, job.retry_backoff, job.retries) == (_SCALED_DELAY_S, False, 4), "the hook pinned the delay on the real enqueue"
    assert job.status == Status.COMPLETE, job.error
    assert job.attempts == 2, "one attempt in the outage, the retry after it"
    assert statuses == [ProposalStatus.EXECUTED.value] * 3
    assert batch == 1, "the batch hash ended complete"
    assert sorted(path.name for path in (tmp_path / "Clean").iterdir()) == ["clean_a.mp3", "clean_b.mp3", "clean_c.mp3"]


async def test_without_the_delay_the_same_outage_fails_the_batch(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    agent_queue: tuple[str, PostgresQueue],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
) -> None:
    """The control: SAQ's own delay of 0 runs every retry inside the outage, so the job fails and nothing moves."""
    _, maker = committed_db
    agent_id, queue = agent_queue
    _patch_settings(monkeypatch, [str(tmp_path)])
    monkeypatch.setitem(queue_defaults._FUNCTION_RETRY_DELAY_POLICY, "execute_approved_batch", 0)

    job, statuses, batch = await _run_batch_through_a_worker(maker, queue, agent_id, tmp_path, valkey)

    assert job.status == Status.FAILED
    assert job.attempts == 4
    assert statuses == [ProposalStatus.EXECUTING.value] * 3, "stranded: the batch never finished"
    assert batch == 2, "the batch hash is still running"
