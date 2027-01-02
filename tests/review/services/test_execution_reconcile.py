# ruff: noqa: F811
"""The stranded-batch reconciler (phaze-o63kv, review R1 F3): dead is decided by job liveness, never by a clock.

Real PostgreSQL (rows and a SAQ-shaped ``saq_jobs`` read through the real query) and the real Redis
harness. Since phaze-3me4j an execute job runs with ``timeout=0`` and a 1800 s heartbeat, so a large
cross-filesystem batch can outlive the 24 h ``exec:`` hash TTL while still working: hash expiry alone
must never release its rows.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
import uuid

import pytest
from sqlalchemy import func, text, update

from phaze.models.agent import Agent
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.agent_exec_batches import ACTIVE_DISPATCH_KEY
from phaze.services import execution_cancel
from phaze.services.execution_cancel import BatchJob, reconcile_stranded_batches
from phaze.services.execution_dispatch import claim_approved_proposals, get_approved_dispatch_selection
from phaze.tasks.exec_batch_reconciler import reconcile_stranded_exec_batches
from tests._saq_jobs_seed import create_saq_jobs, now_ms, seed_job
from tests.review.routers.test_execution_claim import _agent, _proposal, _row, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession


pytestmark = pytest.mark.asyncio

_HOUR_MS = 3_600_000


async def _stranded(session: AsyncSession, *, started: bool = False) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """Two rows claimed by one batch (the second one's move begun when ``started``), with no hash yet. Its agent is alive."""
    await _agent(session)
    await session.execute(update(Agent).where(Agent.id == "agent-a").values(last_seen_at=func.now()))
    proposals = [await _proposal(session), await _proposal(session)]
    batch_id = uuid.uuid4()
    await claim_approved_proposals(session, batch_id)
    if started:
        await session.execute(update(RenameProposal).where(RenameProposal.id == proposals[1].id).values(exec_started_at=RenameProposal.created_at))
    await session.commit()
    await create_saq_jobs(session)
    return batch_id, [p.id for p in proposals]


async def _job(session: AsyncSession, batch_id: uuid.UUID, status: str, *, agent_id: str = "agent-a", **blob: Any) -> str:
    key = f"saq:job:{uuid.uuid4()}"
    await seed_job(
        session,
        f"phaze-agent-{agent_id}-meta",  # the execute lane's queue, the only one an execute job is ever routed to
        key=key,
        status=status,
        blob={"function": "execute_approved_batch", "kwargs": {"batch_id": str(batch_id), "agent_id": agent_id}, **blob},
    )
    return key


async def _job_keys(session: AsyncSession) -> set[str]:
    return set((await session.execute(text("SELECT key FROM saq_jobs"))).scalars())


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


async def test_a_released_row_whose_claim_recorded_no_approved_content_goes_back_to_review_at_the_next_execute(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """phaze-ys1oo, entry point: the reconcile put-back. A row claimed by an old controller during the upgrade has no
    ``approved_sha256`` (seeded NULL on purpose here); released, it is approved again, and Execute sends it back as
    ``approval_unrecorded`` instead of moving it."""
    batch_id, ids = await _stranded(session)
    await session.execute(update(RenameProposal).where(RenameProposal.id == ids[0]).values(approved_sha256=None))
    await session.commit()
    await _job(session, batch_id, "complete")

    assert await reconcile_stranded_batches(session, redis_client, grace_seconds=0) == {"batches": 1, "released": 2, "started": 0}

    selection = await get_approved_dispatch_selection(session)
    assert [(item.proposal_id, reason) for item, reason in selection.back_to_review] == [(ids[0], "approval_unrecorded")]
    assert [item.proposal_id for items in selection.groups.values() for item in items] == [ids[1]]


def _host_clock_skewed_by(monkeypatch: pytest.MonkeyPatch, delta: timedelta) -> None:
    """Make the module's host clock read ``delta`` away from the real time. The reconciler must not consult it."""

    class _SkewedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return datetime.now(tz or UTC) + delta

    monkeypatch.setattr(execution_cancel, "datetime", _SkewedDatetime)


@pytest.mark.parametrize("skew", [timedelta(hours=-1), timedelta(hours=1)], ids=["host-an-hour-behind", "host-an-hour-ahead"])
async def test_the_reconciler_ages_rows_by_the_database_clock_not_the_host_clock(
    session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch, skew: timedelta
) -> None:
    """phaze-rijfy: ``updated_at`` is stamped by the database, so the cutoff must be too. A stranded batch is released with no grace, and a
    batch inside the grace window is left alone, whatever the host clock says."""
    _host_clock_skewed_by(monkeypatch, skew)
    batch_id, ids = await _stranded(session)
    await _job(session, batch_id, "complete")

    assert await reconcile_stranded_batches(session, redis_client, grace_seconds=900) == {"batches": 0, "released": 0, "started": 0}
    assert await _statuses(session, ids) == ["executing", "executing"]

    assert await reconcile_stranded_batches(session, redis_client, grace_seconds=0) == {"batches": 1, "released": 2, "started": 0}
    assert await _statuses(session, ids) == ["approved", "approved"]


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


async def test_a_batch_whose_hash_still_says_running_but_has_no_job_is_released_and_stopped(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """phaze-d3m3b (review R1 F3): this test used to pin the opposite, which was the bug.

    A job that dies leaves its hash at ``running``, and the old rule waited for the hash to end, so the rows and the
    sentinel stayed held for the hash's whole 24 h TTL. Now the rows go back, the hash ends ``stopped`` with the reason,
    and the sentinel is freed.
    """
    batch_id, ids = await _stranded(session)
    key = f"exec:{batch_id}"
    await redis_client.hset(key, mapping={"status": "running"})
    await redis_client.set(ACTIVE_DISPATCH_KEY, str(batch_id))
    try:
        assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 2
        assert await _statuses(session, ids) == ["approved", "approved"]
        assert await redis_client.hget(key, "status") == "stopped"
        assert await redis_client.hget(key, "stopped_reason") == "No job of this batch is left."
        assert await redis_client.get(ACTIVE_DISPATCH_KEY) is None
    finally:
        await redis_client.delete(key, ACTIVE_DISPATCH_KEY)


@pytest.mark.parametrize("status", ["cancelled", "complete", "complete_with_errors", "stopped"])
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


# phaze-9sftf.6 (PR #860 review): a job that only a worker of its own queue would ever run again -- queued, or stuck
# but retryable -- is an orphan once its owning agent is gone. Gone starts from the fleet's one liveness rule
# (``agent_liveness.classify``): revoked, never seen or no row at once; ``dead`` only after ORPHAN_AGENT_SILENCE_SECONDS.

_STUCK_RETRYABLE = {"touched": -2 * _HOUR_MS, "heartbeat": 1800, "timeout": 0, "attempts": 1, "retries": 4}
_WAITING_FOR_A_WORKER = [
    pytest.param("active", _STUCK_RETRYABLE, id="active-stuck-retryable"),
    pytest.param("aborting", _STUCK_RETRYABLE, id="aborting-stuck-retryable"),
    pytest.param("queued", {"attempts": 1, "retries": 4}, id="queued-retry"),
    pytest.param("queued", {}, id="queued-never-run"),
]


async def _set_agent(session: AsyncSession, state: str) -> None:
    """Put ``agent-a`` in one of ``classify``'s states, on the database clock it is judged by."""
    values: dict[str, Any] = {
        "alive": {"last_seen_at": func.now()},
        "stale": {"last_seen_at": func.now() - text("interval '200 seconds'")},
        # classify says "dead" from 300 s; an orphan needs ORPHAN_AGENT_SILENCE_SECONDS (1800 s) of it.
        "dead-short": {"last_seen_at": func.now() - text("interval '301 seconds'")},
        "dead-at-bound-minus-1": {"last_seen_at": func.now() - text("interval '1799 seconds'")},
        "dead-at-bound": {"last_seen_at": func.now() - text("interval '1800 seconds'")},
        "dead": {"last_seen_at": func.now() - text("interval '7200 seconds'")},
        "revoked": {"last_seen_at": func.now(), "revoked_at": func.now()},
        "never": {"last_seen_at": None},
    }[state]
    await session.execute(update(Agent).where(Agent.id == "agent-a").values(**values))


async def _seed_waiting_job(session: AsyncSession, batch_id: uuid.UUID, status: str, blob: dict[str, int], *, agent_id: str = "agent-a") -> str:
    now = await now_ms(session)
    stamped = {k: (now + v if k in ("started", "touched") else v) for k, v in blob.items()}
    stamped.setdefault("started", now)
    return await _job(session, batch_id, status, agent_id=agent_id, **stamped)


@pytest.mark.parametrize("agent_state", ["dead", "dead-at-bound", "revoked", "never"])
@pytest.mark.parametrize(("status", "blob"), _WAITING_FOR_A_WORKER)
async def test_a_job_only_its_gone_agent_would_run_is_retired_and_the_batch_released(
    session: AsyncSession, redis_client: redis_async.Redis, agent_state: str, status: str, blob: dict[str, int]
) -> None:
    """Acceptance 1. Started rows go back too: operator decision 2026-12-23 on bead phaze-o63kv ("retrying is ok")."""
    batch_id, ids = await _stranded(session, started=True)
    key = await _seed_waiting_job(session, batch_id, status, blob)
    await _set_agent(session, agent_state)

    totals = await reconcile_stranded_batches(session, redis_client, grace_seconds=0)

    assert totals == {"batches": 1, "released": 2, "started": 1}
    assert await _statuses(session, ids) == ["approved", "approved"]
    assert key not in await _job_keys(session), "the orphan is deleted, so a returning agent's sweep can never replay it"


async def test_a_job_whose_agent_row_is_gone_is_an_orphan_too(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    batch_id, ids = await _stranded(session, started=True)
    other_agent_key = await _seed_waiting_job(session, batch_id, "active", _STUCK_RETRYABLE)
    # A second job naming an agent that has no row at all (decommissioned and deleted).
    now = await now_ms(session)
    missing_key = await _job(session, batch_id, "queued", agent_id="agent-gone", started=now)
    await _set_agent(session, "dead")

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 2
    assert await _statuses(session, ids) == ["approved", "approved"]
    assert {other_agent_key, missing_key}.isdisjoint(await _job_keys(session))


@pytest.mark.parametrize("agent_state", ["alive", "stale", "dead-short", "dead-at-bound-minus-1"])
@pytest.mark.parametrize(("status", "blob"), _WAITING_FOR_A_WORKER)
async def test_a_live_agents_waiting_job_is_left_to_saq(
    session: AsyncSession, redis_client: redis_async.Redis, agent_state: str, status: str, blob: dict[str, int]
) -> None:
    """Acceptance 2: an agent that is alive, stale (90-300 s) or silent under 1800 s keeps SAQ's own retry; nothing is raced.

    The 1799 s case is the slow restart or redeploy: its queued jobs survive it, and the operator need not press Execute again.
    """
    batch_id, ids = await _stranded(session, started=True)
    key = await _seed_waiting_job(session, batch_id, status, blob)
    await _set_agent(session, agent_state)
    before = (await session.execute(text("SELECT status, job FROM saq_jobs WHERE key = :key"), {"key": key})).one()

    assert await reconcile_stranded_batches(session, redis_client, grace_seconds=0) == {"batches": 0, "released": 0, "started": 0}
    assert await _statuses(session, ids) == ["executing", "executing"]
    assert (await session.execute(text("SELECT status, job FROM saq_jobs WHERE key = :key"), {"key": key})).one() == before


@pytest.mark.parametrize("agent_state", ["dead", "dead-at-bound", "revoked", "never", "missing"])
async def test_a_job_that_is_touching_its_heartbeat_is_never_retired_whatever_its_agent_says(
    session: AsyncSession, redis_client: redis_async.Redis, agent_state: str
) -> None:
    """Acceptance 3: a heartbeat touch is a broker write by a worker running the job now, so the job is live."""
    batch_id, ids = await _stranded(session, started=True)
    # "missing": the job names an agent that has no row at all (decommissioned and deleted).
    agent_id = "agent-gone" if agent_state == "missing" else "agent-a"
    heartbeating = {"touched": -60_000, "heartbeat": 1800, "timeout": 0, "attempts": 1, "retries": 4}
    key = await _seed_waiting_job(session, batch_id, "active", heartbeating, agent_id=agent_id)
    if agent_state != "missing":
        await _set_agent(session, agent_state)

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing", "executing"]
    assert key in await _job_keys(session)


async def test_one_live_job_keeps_the_batch_and_its_orphan_sibling(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    """Nothing is retired for a batch that is not over: the orphan's delete would only be undone work."""
    batch_id, ids = await _stranded(session, started=True)
    orphan = await _seed_waiting_job(session, batch_id, "active", _STUCK_RETRYABLE)
    await _job(session, batch_id, "queued", agent_id="agent-b")  # a live agent's job of the same batch
    await _agent(session, "agent-b")
    await session.execute(update(Agent).where(Agent.id == "agent-b").values(last_seen_at=func.now()))
    await _set_agent(session, "dead")

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing", "executing"]
    assert orphan in await _job_keys(session)


async def test_an_orphan_a_worker_wrote_to_since_the_read_is_left_alone_and_so_are_its_siblings(
    session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delete is a compare-and-swap on the stored blob: a returning worker's touch, dequeue or retry wins.

    Both orphans or neither: the first one's delete is rolled back with the savepoint when the second has changed.
    """
    batch_id, ids = await _stranded(session, started=True)
    first = await _seed_waiting_job(session, batch_id, "active", _STUCK_RETRYABLE)
    second = await _seed_waiting_job(session, batch_id, "active", _STUCK_RETRYABLE)
    await _set_agent(session, "dead")
    # phaze-yflu8.4: the reconciler reads the jobs under a row lock now (``lock_batch_jobs``), so no OTHER connection can
    # write between the read and the delete; the compare-and-swap still guards the read itself.
    real_lock = execution_cancel.lock_batch_jobs

    async def _read_then_a_worker_touches_the_second(s: AsyncSession, b: uuid.UUID) -> list[Any]:
        jobs = await real_lock(s, b)
        await s.execute(text("UPDATE saq_jobs SET job = convert_to(convert_from(job, 'UTF8') || ' ', 'UTF8') WHERE key = :key"), {"key": second})
        return jobs

    monkeypatch.setattr(execution_cancel, "lock_batch_jobs", _read_then_a_worker_touches_the_second)

    assert await reconcile_stranded_batches(session, redis_client, grace_seconds=0) == {"batches": 0, "released": 0, "started": 0}
    assert await _statuses(session, ids) == ["executing", "executing"]
    assert {first, second} <= await _job_keys(session)


async def test_unreadable_agents_leave_the_batch_alone(
    session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown is not gone."""
    batch_id, ids = await _stranded(session, started=True)
    key = await _seed_waiting_job(session, batch_id, "active", _STUCK_RETRYABLE)
    await _set_agent(session, "dead")
    broken = AsyncMock()
    broken.begin_nested.side_effect = ConnectionError("database gone")
    with pytest.raises(execution_cancel.BatchJobsUnreadableError):
        await execution_cancel.find_gone_agents(broken, {"agent-a"})

    async def _unreadable(_s: AsyncSession, _ids: set[str]) -> set[str]:
        raise execution_cancel.BatchJobsUnreadableError("agents unreadable")

    monkeypatch.setattr(execution_cancel, "find_gone_agents", _unreadable)

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing", "executing"]
    assert key in await _job_keys(session)


async def test_find_gone_agents_reads_nothing_for_no_ids() -> None:
    assert await execution_cancel.find_gone_agents(AsyncMock(), set()) == set()


async def test_retire_refuses_a_job_read_without_its_raw_blob_and_survives_a_broken_table(session: AsyncSession) -> None:
    from tests._saq_jobs_seed import drop_saq_jobs

    await create_saq_jobs(session)
    assert await execution_cancel.retire_orphaned_jobs(session, [BatchJob(key="k", queue="q", status="active", blob={}, now_ms=0)]) is False
    await drop_saq_jobs(session)
    assert await execution_cancel.retire_orphaned_jobs(session, [BatchJob(key="k", queue="q", status="active", blob={}, now_ms=0, raw="{}")]) is False
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1, "the savepoint keeps the caller's transaction usable"


def test_awaits_its_worker_is_queued_or_stuck_and_retryable() -> None:
    def job(status: str, **blob: int) -> BatchJob:
        return BatchJob(key="k", queue="q", status=status, blob=blob, now_ms=10_000_000)

    assert job("queued").awaits_its_worker
    assert job("new").awaits_its_worker
    assert job("active", timeout=0, heartbeat=1800, touched=0, attempts=1, retries=4).awaits_its_worker
    assert not job("active", timeout=0, heartbeat=1800, touched=10_000_000, attempts=1, retries=4).awaits_its_worker, "heartbeating: being run"
    assert not job("active", timeout=0, heartbeat=1800, touched=0, attempts=4, retries=4).awaits_its_worker, "stuck and spent: not live at all"


def test_the_orphan_bound_is_the_execute_jobs_own_silence_and_longer_than_the_reconcile_grace() -> None:
    from phaze.constants import AGENT_LIVENESS_STALE_SECONDS, EXECUTE_JOB_HEARTBEAT_SEC

    assert execution_cancel.ORPHAN_AGENT_SILENCE_SECONDS == EXECUTE_JOB_HEARTBEAT_SEC == 1800
    assert execution_cancel.ORPHAN_AGENT_SILENCE_SECONDS > execution_cancel.RECONCILE_GRACE_SECONDS > AGENT_LIVENESS_STALE_SECONDS
