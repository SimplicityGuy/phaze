# ruff: noqa: F811
"""The commit flag of an unreported move outlives SAQ's retention, against a REAL ``PostgresQueue`` (phaze-7c4gr).

A finished SAQ job's row is kept only until ``expire_at = finish + ttl``, and the sweep of the job's own queue (the
agent's worker, every 60 s) deletes it after that. Execute jobs get ``ttl = worker_keep_result`` (3600 s), while the
controller releases a stranded batch only once its ``exec:`` hash is gone (24 h). So a job that moved a file and
then lost every report would have had its ``moved:`` flag swept long before anyone read it. The agent now pins its
own row (``ttl 0``, no expiry) as it writes the flag; the controller's reconciler harvests the flag into the audit
log, then gives the row its expiry back.

Dispatcher condition 5 (2026-12-27): a short ttl, the controller down for longer than it, the worker's sweep run,
the controller back -> EXECUTED. Every write COMMITS: SAQ writes on its own psycopg connection, the controller
through SQLAlchemy. The job is SAQ's own (``enqueue``, ``dequeue``, ``finish``, ``sweep``), and the task that pins
it is the real ``execute_approved_batch`` moving real files.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import secrets
from typing import TYPE_CHECKING, Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from saq.job import Status
from sqlalchemy import func, select, text, update

from phaze.models.agent import Agent
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_proposals import RECOVERED_MOVE_OPERATION
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload
from phaze.services.agent_client import PhazeAgentClient
from phaze.services.execution_cancel import reconcile_stranded_batches
from phaze.services.execution_dispatch import claim_approved_proposals
from phaze.tasks import execution
from phaze.tasks._shared.queue_factory import build_pipeline_queue
from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives
from tests._execute_capability import execute_capable_status
from tests.integration.conftest import BROKER_DSN, CACHE_REDIS_URL
from tests.review.tasks._execution_contract_scenarios import _make_job_mock, _patch_settings
from tests.review.tasks.test_execution_claim_check import _cleanup, _controller, _seed_three_approved, _start_counters, valkey  # noqa: F401
from tests.review.tasks.test_execution_lost_report_recovery import _lose_reports


if TYPE_CHECKING:
    from pathlib import Path

    import redis.asyncio as redis_async
    from saq.job import Job
    from saq.queue.postgres import PostgresQueue
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class _NoBatchHash:
    """The batch's ``exec:`` hash has expired (its 24 h TTL), which is all the reconciler asks of Redis here."""

    async def hget(self, _key: str, _field: str) -> None:
        return None

    async def exists(self, _key: str) -> int:
        return 0


@pytest.fixture
async def agent_queue() -> Any:
    """The execute lane's real queue for a fresh agent id, named as ``AgentTaskRouter`` names it."""
    agent_id = f"agent-pin-{uuid.uuid4().hex[:8]}"
    queue = build_pipeline_queue(f"phaze-agent-{agent_id}-meta", BROKER_DSN, cache_redis_url=CACHE_REDIS_URL)
    try:
        await queue.connect()
    except Exception as exc:  # pragma: no cover - harness down
        pytest.skip(f"Postgres broker unavailable: {exc}")
    try:
        yield agent_id, queue
    finally:
        with contextlib.suppress(Exception):
            async with queue.pool.connection() as conn:
                await conn.execute("DELETE FROM saq_jobs WHERE queue = %s", (queue.name,))
        await queue.disconnect()


async def _agent(session: AsyncSession, agent_id: str, *, last_seen_ago_s: int = 0) -> str:
    token = "phaze_agent_" + secrets.token_urlsafe(32)
    session.add(
        Agent(
            id=agent_id,
            name=agent_id,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            scan_roots=["/music"],
            last_status=execute_capable_status(),
        )
    )
    await session.commit()
    await session.execute(
        update(Agent).where(Agent.id == agent_id).values(last_seen_at=func.now() - text(f"interval '{int(last_seen_ago_s)} seconds'"))
    )
    await session.commit()
    return token


async def _started(queue: PostgresQueue, payload: ExecuteApprovedBatchPayload | dict[str, Any], *, ttl: int, retries: int = 1) -> Job:
    kwargs = payload if isinstance(payload, dict) else payload.model_dump(mode="json")
    job = await queue.enqueue("execute_approved_batch", **kwargs, timeout=0, heartbeat=1800, retries=retries)
    assert job is not None
    started = await queue.dequeue(timeout=5)
    assert started is not None
    assert started.key == job.key
    started.attempts += 1  # what Worker.process does as the job starts
    await started.update(status=Status.ACTIVE, ttl=ttl)
    return started


async def _run(session: AsyncSession, redis: redis_async.Redis, token: str, payload: ExecuteApprovedBatchPayload, job: Any) -> dict[str, Any]:
    async with AsyncClient(
        transport=ASGITransport(app=_controller(session, redis)), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
    ) as http:
        api = PhazeAgentClient(base_url="http://test", token=token, _client=http)
        return await execution.execute_approved_batch(
            {"api_client": api, "job": job, "filesystem_primitives": LocalFilesystemPrimitives()}, **payload.model_dump(mode="json")
        )


async def test_a_pinned_job_outlives_its_ttl_and_its_flag_proves_the_move_when_the_controller_returns(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    agent_queue: tuple[str, PostgresQueue],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
) -> None:
    _, maker = committed_db
    agent_id, queue = agent_queue
    _patch_settings(monkeypatch, [str(tmp_path)])
    async with maker() as session:
        token = await _agent(session, agent_id)
        seeded = await _seed_three_approved(session, agent_id, tmp_path)
        files = {p.id: p.file_id for p in seeded}
        batch_id = uuid.uuid4()
        items = (await claim_approved_proposals(session, batch_id))[agent_id]
        await session.commit()
        first = items[0].proposal_id
        payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items)

        # The controller goes down right after the first move commits; the job's retries are used up.
        job = await _started(queue, payload, ttl=1)
        key = await _start_counters(valkey, batch_id, agent_id, total=3)
        restore = _lose_reports(first, "outage")
        try:
            with pytest.raises(execution.ExecCommittedReportError):
                await _run(session, valkey, token, payload, job)
            await queue.finish(job, Status.FAILED, error="ExecCommittedReportError")
        finally:
            restore()
            await _cleanup(valkey, key, job)
        control = await _started(queue, {"batch_id": str(uuid.uuid4()), "agent_id": agent_id, "proposals": []}, ttl=1)
        await queue.finish(control, Status.FAILED, error="a job with nothing to prove")

    # Longer than the ttl, then the agent's own worker sweeps its queue.
    await asyncio.sleep(2.2)
    await queue.sweep(abort=0.1)
    assert await queue.job(control.key) is None, "an unpinned finished job is swept once its ttl is up"
    pinned = await queue.job(job.key)
    assert pinned is not None, "the pinned job survived its own ttl"
    assert (pinned.status, pinned.ttl, pinned.meta[f"moved:{first}"], pinned.meta["ttl_before_pin"]) == (Status.FAILED, 0, "1", "1")

    # The controller is back: its reconciler harvests the flag, then releases the batch.
    async with maker() as session:
        totals = await reconcile_stranded_batches(session, _NoBatchHash(), grace_seconds=0)  # type: ignore[arg-type]
    assert totals["released"] == 3
    async with maker() as session:
        logs = (await session.execute(select(ExecutionLog.status, ExecutionLog.operation).where(ExecutionLog.proposal_id == first))).all()
        assert sorted(tuple(row) for row in logs) == [("completed", RECOVERED_MOVE_OPERATION)]
        expire_at = (await session.execute(text("SELECT expire_at FROM saq_jobs WHERE key = :k"), {"k": job.key})).scalar_one()
    assert expire_at is not None, "harvested, so SAQ may expire the row again"
    await asyncio.sleep(1.2)
    await queue.sweep(abort=0.1)
    assert await queue.job(job.key) is None, "and the next sweep does"

    # The next Execute adopts the proven move and moves the rest.
    async with maker() as session:
        batch_2 = uuid.uuid4()
        items_2 = (await claim_approved_proposals(session, batch_2))[agent_id]
        await session.commit()
        key = await _start_counters(valkey, batch_2, agent_id, total=3)
        job_2 = _make_job_mock()
        try:
            result = await _run(session, valkey, token, ExecuteApprovedBatchPayload(batch_id=batch_2, agent_id=agent_id, proposals=items_2), job_2)
        finally:
            await _cleanup(valkey, key, job_2)
    assert result["status"] == "completed", result
    async with maker() as session:
        statuses = (await session.execute(select(RenameProposal.status))).scalars().all()
        path = (await session.execute(select(FileRecord.current_path).where(FileRecord.id == files[first]))).scalar_one()
    assert set(statuses) == {ProposalStatus.EXECUTED.value}
    assert path.startswith(str(tmp_path / "Clean"))
    assert sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()) == [
        "Clean/clean_a.mp3",
        "Clean/clean_b.mp3",
        "Clean/clean_c.mp3",
    ]


async def test_a_retired_orphan_keeps_its_commit_flags(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], agent_queue: tuple[str, PostgresQueue], tmp_path: Path
) -> None:
    """A gone agent's stuck job is DELETEd by the reconciler (phaze-9sftf.6); its flags are copied to the audit log first."""
    _, maker = committed_db
    agent_id, queue = agent_queue
    async with maker() as session:
        await _agent(session, agent_id, last_seen_ago_s=3_600)
        await _seed_three_approved(session, agent_id, tmp_path)
        await session.execute(update(Agent).where(Agent.id == agent_id).values(last_seen_at=func.now() - text("interval '3600 seconds'")))
        batch_id = uuid.uuid4()
        items = (await claim_approved_proposals(session, batch_id))[agent_id]
        await session.commit()
    first = items[0].proposal_id
    job = await _started(queue, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), ttl=3600, retries=4)
    job.meta.update({f"moved:{first}": "1", "ttl_before_pin": "3600"})
    await job.update(meta=job.meta, ttl=0)
    await queue.update(job, touched=job.touched - 2 * 3_600_000)

    async with maker() as session:
        totals = await reconcile_stranded_batches(session, _NoBatchHash(), grace_seconds=0)  # type: ignore[arg-type]

    assert totals["released"] == 3
    assert await queue.job(job.key) is None, "the orphan was retired"
    async with maker() as session:
        logs = (await session.execute(select(ExecutionLog.status, ExecutionLog.operation).where(ExecutionLog.proposal_id == first))).all()
    assert [tuple(row) for row in logs] == [("completed", RECOVERED_MOVE_OPERATION)]
