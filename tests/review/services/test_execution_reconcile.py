# ruff: noqa: F811
"""The stranded-batch reconciler (phaze-o63kv, review R1 F3): dead is decided by job liveness, never by a clock.

Real PostgreSQL (rows and a SAQ-shaped ``saq_jobs`` read through the real query) and the real Redis
harness. Since phaze-3me4j an execute job runs with ``timeout=0`` and a 1800 s heartbeat, so a large
cross-filesystem batch can outlive the 24 h ``exec:`` hash TTL while still working: hash expiry alone
must never release its rows.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
import uuid

import pytest
from sqlalchemy import func, text, update

from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services import execution_cancel
from phaze.services.execution_cancel import BatchJob, reconcile_stranded_batches
from phaze.services.execution_dispatch import claim_approved_proposals
from phaze.tasks.exec_batch_reconciler import reconcile_stranded_exec_batches
from tests._saq_jobs_seed import create_saq_jobs, now_ms, seed_job
from tests.review.routers.test_execution_claim import _agent, _proposal, _row, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession


pytestmark = pytest.mark.asyncio

_HOUR_MS = 3_600_000


async def _stranded(session: AsyncSession, *, started: bool = False) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """Two rows claimed by one batch (the second one's move begun when ``started``), with no hash yet."""
    await _agent(session)
    proposals = [await _proposal(session), await _proposal(session)]
    batch_id = uuid.uuid4()
    await claim_approved_proposals(session, batch_id)
    if started:
        await session.execute(update(RenameProposal).where(RenameProposal.id == proposals[1].id).values(exec_started_at=RenameProposal.created_at))
    await session.commit()
    await create_saq_jobs(session)
    return batch_id, [p.id for p in proposals]


async def _job(session: AsyncSession, batch_id: uuid.UUID, status: str, **blob: Any) -> None:
    await seed_job(
        session,
        "phaze-agent-agent-a-io",
        key=f"saq:job:{uuid.uuid4()}",
        status=status,
        blob={"function": "execute_approved_batch", "kwargs": {"batch_id": str(batch_id), "agent_id": "agent-a"}, **blob},
    )


async def _statuses(session: AsyncSession, ids: list[uuid.UUID]) -> list[str]:
    return [(await _row(session, proposal_id)).status for proposal_id in ids]


async def test_a_batch_whose_hash_expired_and_whose_jobs_are_gone_is_released_started_rows_included(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """Acceptance 3, first half. Started rows go back too: operator decision 2026-12-23 on bead phaze-o63kv ("retrying is ok")."""
    batch_id, ids = await _stranded(session, started=True)
    await _job(session, batch_id, "complete")
    await _job(session, batch_id, "aborted")

    totals = await reconcile_stranded_batches(session, redis_client, grace_seconds=0)

    assert totals == {"batches": 1, "released": 2, "started": 1}
    for proposal_id in ids:
        row = await _row(session, proposal_id)
        assert (row.status, row.exec_batch_id, row.exec_started_at) == (ProposalStatus.APPROVED, None, None)


async def test_a_batch_whose_hash_expired_but_whose_job_is_alive_and_heartbeating_is_left_alone(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """Acceptance 3, second half: the job outlived the 24 h hash TTL and is still touching its heartbeat."""
    batch_id, ids = await _stranded(session, started=True)
    now = await now_ms(session)
    await _job(session, batch_id, "active", started=now - 30 * _HOUR_MS, touched=now - 60_000, timeout=0, heartbeat=1800, attempts=1, retries=1)

    assert await reconcile_stranded_batches(session, redis_client, grace_seconds=0) == {"batches": 0, "released": 0, "started": 0}
    assert await _statuses(session, ids) == ["executing", "executing"]


async def test_a_row_reported_between_the_candidate_read_and_the_release_keeps_its_status(
    session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent's reports land after the reconciler picked the batch. The release UPDATE re-checks EXECUTING, so it
    overwrites neither report and counts nothing."""
    batch_id, ids = await _stranded(session, started=True)
    await _job(session, batch_id, "complete")
    real_count = execution_cancel.count_started_proposals

    async def _count_then_the_reports_land(s: AsyncSession, b: uuid.UUID) -> int:
        started = await real_count(s, b)
        await s.execute(update(RenameProposal).where(RenameProposal.id == ids[0]).values(status=ProposalStatus.EXECUTED.value))
        await s.execute(update(RenameProposal).where(RenameProposal.id == ids[1]).values(status=ProposalStatus.FAILED.value))
        return started

    monkeypatch.setattr(execution_cancel, "count_started_proposals", _count_then_the_reports_land)

    assert await reconcile_stranded_batches(session, redis_client, grace_seconds=0) == {"batches": 0, "released": 0, "started": 0}
    assert await _statuses(session, ids) == ["executed", "failed"]


@pytest.mark.parametrize(
    ("status", "blob", "live"),
    [
        ("queued", {}, True),
        ("new", {}, True),
        ("active", {"touched": -60_000, "heartbeat": 1800, "timeout": 0, "attempts": 1}, True),
        ("aborting", {"touched": -60_000, "heartbeat": 1800, "timeout": 0, "attempts": 1}, True),
        # Stuck by its own heartbeat and out of retries: SAQ's sweep will abort it, never run it again.
        ("active", {"touched": -2 * _HOUR_MS, "heartbeat": 1800, "timeout": 0, "attempts": 4, "retries": 4}, False),
        # Stuck but still retryable: the sweep requeues it, and the replay would not re-ask the claim.
        ("active", {"touched": -2 * _HOUR_MS, "heartbeat": 1800, "timeout": 0, "attempts": 1, "retries": 4}, True),
        # A job with a wall-clock timeout past it, and SAQ's default single attempt.
        ("active", {"started": -60_000, "touched": 0, "timeout": 10, "attempts": 1}, False),
    ],
)
async def test_liveness_is_saqs_job_stuck_plus_retryable(
    session: AsyncSession, redis_client: redis_async.Redis, status: str, blob: dict[str, int], live: bool
) -> None:
    batch_id, ids = await _stranded(session)
    now = await now_ms(session)
    stamped = {k: (now + v if k in ("started", "touched") else v) for k, v in blob.items()}
    stamped.setdefault("started", now)
    await _job(session, batch_id, status, **stamped)

    totals = await reconcile_stranded_batches(session, redis_client, grace_seconds=0)

    assert totals["released"] == (0 if live else 2)
    assert await _statuses(session, ids) == (["executing"] * 2 if live else ["approved"] * 2)


async def test_a_batch_whose_hash_is_still_running_is_left_alone_even_with_no_job(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    batch_id, ids = await _stranded(session)
    await redis_client.hset(f"exec:{batch_id}", mapping={"status": "running"})

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing", "executing"]


@pytest.mark.parametrize("status", ["cancelled", "complete", "complete_with_errors"])
async def test_a_terminal_hash_counts_as_over(session: AsyncSession, redis_client: redis_async.Redis, status: str) -> None:
    """A cancelled batch whose running job then died has started rows left; they need not wait out the 24 h TTL."""
    batch_id, ids = await _stranded(session, started=True)
    await redis_client.hset(f"exec:{batch_id}", mapping={"status": status})

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 2
    assert await _statuses(session, ids) == ["approved", "approved"]


async def test_a_row_claimed_moments_ago_is_left_alone(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    """A dispatch commits its claim before it seeds the hash and enqueues; the grace window covers that gap."""
    _batch_id, ids = await _stranded(session)

    assert (await reconcile_stranded_batches(session, redis_client))["released"] == 0
    assert await _statuses(session, ids) == ["executing", "executing"]


async def test_an_unreadable_broker_or_redis_leaves_everything_alone(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    """Unknown is not dead: the reconciler fails closed."""
    from tests._saq_jobs_seed import drop_saq_jobs

    _batch_id, ids = await _stranded(session)
    await drop_saq_jobs(session)
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0

    broken_redis = AsyncMock()
    broken_redis.hget.side_effect = ConnectionError("redis down")
    assert (await reconcile_stranded_batches(session, broken_redis, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing", "executing"]


async def test_only_executing_rows_of_the_dead_batch_are_touched(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    batch_id, ids = await _stranded(session)
    await session.execute(update(RenameProposal).where(RenameProposal.id == ids[0]).values(status=ProposalStatus.EXECUTED.value))
    other = await _proposal(session)
    await session.commit()

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1
    assert await _statuses(session, [*ids, other.id]) == ["executed", "approved", "approved"]
    assert (await _row(session, ids[0])).exec_batch_id == batch_id, "a terminal row keeps its batch id"


async def test_the_cron_never_raises_and_reports_nothing_on_a_failed_pass() -> None:
    def _broken_session() -> object:
        raise RuntimeError("database down")

    assert await reconcile_stranded_exec_batches({"async_session": _broken_session, "redis": object()}) == {"batches": 0, "released": 0, "started": 0}


async def test_the_cron_runs_the_pass_on_its_own_session(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    from contextlib import asynccontextmanager

    batch_id, ids = await _stranded(session)
    # Claimed an hour ago: past the cron's default grace window.
    await session.execute(
        update(RenameProposal).where(RenameProposal.exec_batch_id == batch_id).values(updated_at=func.now() - text("interval '1 hour'"))
    )
    await session.commit()

    @asynccontextmanager
    async def _factory():  # type: ignore[no-untyped-def]
        yield session

    totals = await reconcile_stranded_exec_batches({"async_session": _factory, "redis": redis_client})
    assert totals == {"batches": 1, "released": 2, "started": 0}
    assert await _statuses(session, ids) == ["approved", "approved"]


def test_the_cron_is_registered_on_the_controller_every_minute() -> None:
    from phaze.tasks import controller

    assert reconcile_stranded_exec_batches in controller.settings["functions"]
    assert any(job.function is reconcile_stranded_exec_batches and job.cron == "* * * * *" for job in controller.settings["cron_jobs"])


def test_a_blob_without_kwargs_or_with_odd_values_reads_safely() -> None:
    job = BatchJob(
        key="k", queue="q", status="active", blob={"kwargs": "not-a-dict", "timeout": True, "heartbeat": "x", "attempts": 1}, now_ms=10_000_000
    )
    assert job.agent_id is None
    # timeout=True is not an int: SAQ's default 10 s applies, started=0 is far past it, and its one attempt is spent.
    assert job.stuck
    assert not job.live
    assert BatchJob(key="k", queue="q", status="complete", blob={}, now_ms=0).stuck is False
