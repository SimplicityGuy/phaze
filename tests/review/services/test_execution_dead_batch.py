# ruff: noqa: F811
"""A batch whose job died releases its files and stops blocking Execute (phaze-d3m3b, review R1 F3).

Real PostgreSQL (rows and a SAQ-shaped ``saq_jobs`` read through the real query) and the seat's real Redis, with
the real Lua scripts. Before this bead the reconciler judged a batch only once its ``exec:`` hash was gone or
terminal, so a job that died left the hash at ``running`` and its rows and the ``execdispatch:active`` sentinel held
for the hash's whole 24 h TTL.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any
import uuid

import pytest
from sqlalchemy import func, select, text, update
from structlog.testing import capture_logs

from phaze.models.agent import Agent
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers import agent_exec_batches
from phaze.routers.agent_exec_batches import (
    _APPLY_INCREMENTS_LUA,
    _CANCEL_BATCH_LUA,
    ACTIVE_DISPATCH_KEY,
    BATCH_KEY_PREFIX,
    DISPATCH_CLAIM_TTL_SECONDS,
    _get_claim_dispatch_script,
)
from phaze.schemas.agent_proposals import RECOVERED_MOVE_OPERATION
from phaze.services import execution_cancel
from phaze.services.execution_cancel import (
    QUARANTINE_TTL_SECONDS,
    UNREADABLE_WAIT_KEY_PREFIX,
    UNREADABLE_WAIT_SECONDS,
    BatchJob,
    batch_job_notes,
    cancel_batch,
    reconcile_stranded_batches,
    stop_reason,
)
from phaze.services.execution_dispatch import claim_approved_proposals
from tests._saq_jobs_seed import create_saq_jobs, drop_saq_jobs, now_ms, seed_job
from tests.review.routers.test_execution_claim import _agent, _proposal, _row, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession


pytestmark = pytest.mark.asyncio

_HOUR_MS = 3_600_000
_QUEUE = "phaze-agent-{agent}-meta"


async def _batch(session: AsyncSession, *, agents: tuple[str, ...] = ("agent-a",), started: bool = False) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """One row per agent, claimed by one batch; its agents are alive. The first row's move has begun when ``started``."""
    ids = []
    for agent_id in agents:
        await _agent(session, agent_id)
        await session.execute(update(Agent).where(Agent.id == agent_id).values(last_seen_at=func.now()))
        ids.append((await _proposal(session, agent_id=agent_id)).id)
    batch_id = uuid.uuid4()
    await claim_approved_proposals(session, batch_id)
    if started:
        await session.execute(update(RenameProposal).where(RenameProposal.id == ids[0]).values(exec_started_at=RenameProposal.created_at))
    await session.commit()
    await create_saq_jobs(session)
    return batch_id, ids


async def _job(session: AsyncSession, batch_id: uuid.UUID, status: str, *, agent_id: str = "agent-a", **blob: Any) -> str:
    key = f"saq:job:{uuid.uuid4()}"
    await seed_job(
        session,
        _QUEUE.format(agent=agent_id),
        key=key,
        status=status,
        blob={"function": "execute_approved_batch", "kwargs": {"batch_id": str(batch_id), "agent_id": agent_id}, **blob},
    )
    await session.commit()
    return key


async def _raw_job(session: AsyncSession, status: str, data: bytes, *, agent_id: str = "agent-a") -> str:
    key = f"saq:job:{uuid.uuid4()}"
    await session.execute(
        text("INSERT INTO saq_jobs (key, job, queue, status) VALUES (:k, :j, :q, :s)"),
        {"k": key, "j": data, "q": _QUEUE.format(agent=agent_id), "s": status},
    )
    await session.commit()
    return key


def _poison(batch_id: uuid.UUID) -> bytes:
    """Bytes no encoding ``json.loads`` detects can start with, with the batch id still in them: nothing can read it."""
    return b"\x80" + json.dumps({"function": "execute_approved_batch", "kwargs": {"batch_id": str(batch_id)}}).encode()


async def _statuses(session: AsyncSession, ids: list[uuid.UUID]) -> list[str]:
    return [(await _row(session, proposal_id)).status for proposal_id in ids]


async def _saq_row(session: AsyncSession, key: str) -> tuple[Any, ...] | None:
    row = (await session.execute(text("SELECT status, job, expire_at FROM saq_jobs WHERE key = :k"), {"k": key})).first()
    return None if row is None else (row.status, bytes(row.job), row.expire_at)


async def _running_hash(redis_client: redis_async.Redis, batch_id: uuid.UUID, *, started_at: str | None = None) -> str:
    key = f"{BATCH_KEY_PREFIX}{batch_id}"
    await redis_client.hset(
        key,
        mapping={
            "status": "running",
            "total": "1",
            "subjobs_expected": "1",
            "subjobs_completed": "0",
            "started_at": started_at or "2026-01-01T00:00:00+00:00",
        },
    )
    await redis_client.set(ACTIVE_DISPATCH_KEY, str(batch_id))
    return key


async def _new_execute(redis_client: redis_async.Redis) -> int:
    """The Redis half of a new Execute: 1 or 2 is a claim, 0 a refusal (a batch still holds the sentinel)."""
    new_batch = str(uuid.uuid4())
    claimed = int(
        await _get_claim_dispatch_script(redis_client)(
            keys=[ACTIVE_DISPATCH_KEY], args=[new_batch, DISPATCH_CLAIM_TTL_SECONDS, BATCH_KEY_PREFIX], client=redis_client
        )
    )
    if claimed:
        await redis_client.delete(ACTIVE_DISPATCH_KEY)
    return claimed


# --- acceptance 1: hash running, job failed or gone, grace passed -------------------------------------------------


@pytest.mark.parametrize("job", ["failed", "gone"])
async def test_a_dead_batch_is_released_its_hash_ends_stopped_and_a_new_execute_works(
    session: AsyncSession, redis_client: redis_async.Redis, job: str
) -> None:
    batch_id, ids = await _batch(session, started=True)
    key = await _running_hash(redis_client, batch_id)
    job_key = None
    if job == "failed":
        job_key = await _job(session, batch_id, "failed", error="Traceback (most recent call last):\n  ...\nOSError: [Errno 5] Input/output error")
    assert await _new_execute(redis_client) == 0, "before: the dead batch blocks every Execute"
    await redis_client.set(ACTIVE_DISPATCH_KEY, str(batch_id))

    with capture_logs() as logs:
        totals = await reconcile_stranded_batches(session, redis_client, grace_seconds=0)

    assert totals == {"batches": 1, "released": 1, "started": 1}
    row = await _row(session, ids[0])
    assert (row.status, row.exec_batch_id, row.exec_started_at) == (ProposalStatus.APPROVED, None, None)
    assert await redis_client.hget(key, "status") == "stopped"
    reason = await redis_client.hget(key, "stopped_reason")
    if job == "failed":
        assert reason == "The job on agent agent-a failed: OSError: [Errno 5] Input/output error"
        assert job_key is not None
        assert await _saq_row(session, job_key) is None, "deleted with the release, so a Retry in /saq has nothing to replay"
        (deleted,) = [entry for entry in logs if entry["event"].startswith("exec reconcile: deleted a dead execute job")]
        assert deleted["job_key"] == job_key
        assert deleted["error"].endswith("OSError: [Errno 5] Input/output error"), "its error is kept in the log before its row goes"
    else:
        assert reason == "No job of this batch is left."
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) is None, "lock freed"
    assert await _new_execute(redis_client) == 1, "a new Execute claims at once"
    again = [str(item.proposal_id) for items in (await claim_approved_proposals(session, uuid.uuid4())).values() for item in items]
    assert again == [str(proposal_id) for proposal_id in ids], "and its rows can be claimed again"


# --- acceptance 2: a live job, a batch inside the grace, and an unreadable store are left alone ---------------------


@pytest.mark.parametrize(
    ("status", "blob"),
    [
        pytest.param("queued", {}, id="queued"),
        pytest.param("active", {"touched": -60_000, "heartbeat": 1800, "timeout": 0, "attempts": 1}, id="heartbeating"),
        pytest.param("active", {"touched": -2 * _HOUR_MS, "heartbeat": 1800, "timeout": 0, "attempts": 1, "retries": 4}, id="stuck-retryable"),
    ],
)
async def test_a_live_job_keeps_its_batch_running_whatever_the_hash_says(
    session: AsyncSession, redis_client: redis_async.Redis, status: str, blob: dict[str, int]
) -> None:
    batch_id, ids = await _batch(session)
    key = await _running_hash(redis_client, batch_id)
    now = await now_ms(session)
    job_key = await _job(session, batch_id, status, **{k: (now + v if k == "touched" else v) for k, v in blob.items()}, started=now)

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing"]
    assert await redis_client.hget(key, "status") == "running"
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) == str(batch_id)
    assert await _saq_row(session, job_key) is not None


async def test_a_batch_inside_the_grace_is_left_alone(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    batch_id, ids = await _batch(session)
    key = await _running_hash(redis_client, batch_id, started_at="2099-01-01T00:00:00+00:00")
    await _job(session, batch_id, "failed")

    assert (await reconcile_stranded_batches(session, redis_client))["released"] == 0
    assert await _statuses(session, ids) == ["executing"]
    assert await redis_client.hget(key, "status") == "running"
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) == str(batch_id)


async def test_a_missing_job_store_is_unknown_and_left_alone(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    batch_id, ids = await _batch(session)
    key = await _running_hash(redis_client, batch_id)
    await drop_saq_jobs(session)
    await session.commit()
    try:
        assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
        assert await _statuses(session, ids) == ["executing"]
        assert await redis_client.hget(key, "status") == "running"
        assert await redis_client.get(ACTIVE_DISPATCH_KEY) == str(batch_id)
    finally:
        await create_saq_jobs(session)
        await session.commit()


class _RedisDown:
    async def hget(self, *_args: Any) -> None:
        raise ConnectionError("valkey down")

    async def get(self, *_args: Any) -> None:
        raise ConnectionError("valkey down")


async def test_an_unreadable_valkey_is_unknown_and_left_alone(session: AsyncSession) -> None:
    batch_id, ids = await _batch(session)
    job_key = await _job(session, batch_id, "failed")

    assert (await reconcile_stranded_batches(session, _RedisDown(), grace_seconds=0))["released"] == 0  # type: ignore[arg-type]
    assert await _statuses(session, ids) == ["executing"]
    assert await _saq_row(session, job_key) is not None


# --- (d) a job waiting out its retry delay is not dead --------------------------------------------------------------


async def test_a_job_waiting_out_its_retry_delay_is_live_and_its_card_says_waiting_to_try_again(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    batch_id, ids = await _batch(session)
    key = await _running_hash(redis_client, batch_id)
    scheduled = (await now_ms(session)) // 1000 + 120
    await _job(session, batch_id, "queued", attempts=1, retries=4, scheduled=scheduled, error="ConnectError: controller down")

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing"]
    assert await redis_client.hget(key, "status") == "running"
    (note,) = await batch_job_notes(session, batch_id)
    assert (note["kind"], note["agent"], note["error"]) == ("retry", "agent-a", "ConnectError: controller down")


# --- (f) two agents, one dead and one live ---------------------------------------------------------------------------


async def test_a_batch_with_one_dead_and_one_live_agent_is_left_alone_until_the_live_one_ends(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    batch_id, ids = await _batch(session, agents=("agent-a", "agent-b"))
    key = await _running_hash(redis_client, batch_id)
    await session.execute(update(Agent).where(Agent.id == "agent-a").values(last_seen_at=func.now() - text("interval '7200 seconds'")))
    await session.commit()
    orphan = await _job(session, batch_id, "queued", agent_id="agent-a")
    now = await now_ms(session)
    live = await _job(session, batch_id, "active", agent_id="agent-b", started=now, touched=now - 60_000, heartbeat=1800, timeout=0, attempts=1)

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing", "executing"]
    assert await _saq_row(session, orphan) is not None, "the dead agent's job is not even retired while the batch lives"
    assert await redis_client.hget(key, "status") == "running"

    await session.execute(text("UPDATE saq_jobs SET status = 'complete' WHERE key = :k"), {"k": live})
    await session.commit()
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 2
    assert await _saq_row(session, orphan) is None
    assert await _saq_row(session, live) is None
    assert await redis_client.hget(key, "stopped_reason") == (
        "Agent agent-a is gone (removed, revoked or silent for 30 minutes), so its job will not run."
        " The job on agent agent-b ended without reporting every file."
    )


# --- (g) the commit, then a crash before the Redis stop, and a new Execute in that gap -------------------------------


async def test_a_crash_between_the_release_and_the_redis_stop_is_finished_by_the_next_pass(
    session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch_id, ids = await _batch(session)
    key = await _running_hash(redis_client, batch_id)
    await _job(session, batch_id, "failed")
    real = agent_exec_batches._get_stop_batch_script

    def _crash(_client: Any) -> Any:
        raise ConnectionError("the controller dies here")

    monkeypatch.setattr(execution_cancel, "_get_stop_batch_script", _crash)
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1
    assert await _statuses(session, ids) == ["approved"], "committed"
    assert await redis_client.hget(key, "status") == "running"
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) == str(batch_id)

    assert await _new_execute(redis_client) == 0, "an Execute pressed in the gap is refused: the sentinel still names the batch"
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) == str(batch_id)
    assert await _statuses(session, ids) == ["approved"], "and the released rows are untouched by the refusal"

    monkeypatch.setattr(execution_cancel, "_get_stop_batch_script", real)
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0, "nothing left to release"
    assert await redis_client.hget(key, "status") == "stopped"
    assert await redis_client.hget(key, "stopped_reason") == execution_cancel.SENTINEL_STOP_REASON
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) is None
    assert await _new_execute(redis_client) == 1


@pytest.mark.parametrize("case", ["held-row", "live-job", "young", "terminal", "no-hash", "not-a-uuid"])
async def test_the_sentinel_pass_leaves_a_batch_alone_unless_it_is_dead_and_holds_nothing(
    session: AsyncSession, redis_client: redis_async.Redis, case: str
) -> None:
    batch_id, ids = await _batch(session)
    key = await _running_hash(redis_client, batch_id, started_at="2099-01-01T00:00:00+00:00" if case == "young" else None)
    if case != "held-row":
        await session.execute(update(RenameProposal).where(RenameProposal.id == ids[0]).values(status=ProposalStatus.EXECUTED.value))
        await session.commit()
    if case == "live-job":
        await _job(session, batch_id, "queued")
    if case == "terminal":
        await redis_client.hset(key, "status", "complete")
    if case == "no-hash":
        await redis_client.delete(key)
    if case == "not-a-uuid":
        await redis_client.set(ACTIVE_DISPATCH_KEY, "not-a-uuid")

    assert await execution_cancel._stop_sentinel_batch(session, redis_client, grace_seconds=60, skip=set()) is False
    assert await redis_client.hget(key, "status") in ({"terminal": "complete", "no-hash": None}.get(case, "running"),)
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) is not None


# --- (i) one loader, SAQ's own ---------------------------------------------------------------------------------------


async def test_a_utf16_job_carrying_a_moved_flag_is_read_its_proof_saved_and_its_row_deleted(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    batch_id, ids = await _batch(session, started=True)
    row = (
        await session.execute(
            select(RenameProposal.file_id, RenameProposal.proposed_path, RenameProposal.proposed_filename, FileRecord.current_path)
            .join(FileRecord, FileRecord.id == RenameProposal.file_id)
            .where(RenameProposal.id == ids[0])
        )
    ).one()
    item = {
        "proposal_id": str(ids[0]),
        "file_id": str(row.file_id),
        "source_path": row.current_path,
        "proposed_path": row.proposed_path,
        "proposed_filename": row.proposed_filename,
        "sha256_hash": "0" * 64,
    }
    blob = {
        "queue": _QUEUE.format(agent="agent-a"),
        "function": "execute_approved_batch",
        "kwargs": {"batch_id": str(batch_id), "agent_id": "agent-a", "proposals": [item]},
        "meta": {f"moved:{ids[0]}": "1"},
    }
    key = await _raw_job(session, "failed", json.dumps(blob).encode("utf-16"))

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1
    logs = (await session.execute(select(ExecutionLog.status, ExecutionLog.operation).where(ExecutionLog.proposal_id == ids[0]))).all()
    assert [tuple(log) for log in logs] == [("completed", RECOVERED_MOVE_OPERATION)], "the UTF-16 row's proof is saved"
    assert await _saq_row(session, key) is None


# --- (ii) a queued row nothing can read is taken out of the queue ----------------------------------------------------


async def test_a_queued_job_nothing_can_read_is_taken_out_of_the_queue_and_its_bytes_kept(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    batch_id, ids = await _batch(session)
    key = await _running_hash(redis_client, batch_id)
    data = _poison(batch_id)
    job_key = await _raw_job(session, "queued", data)
    assert (await batch_job_notes(session, batch_id))[0]["kind"] == "unreadable_queued"
    before_s = (await now_ms(session)) // 1000

    with capture_logs() as logs:
        assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1

    status, stored, expire_at = await _saq_row(session, job_key)  # type: ignore[misc]
    assert (status, stored) == ("aborted", data), "out of the queue, the bytes as they were"
    assert before_s + QUARANTINE_TTL_SECONDS - 5 <= expire_at <= before_s + QUARANTINE_TTL_SECONDS + 5, "kept 30 days"
    assert await _statuses(session, ids) == ["approved"]
    assert await redis_client.hget(key, "stopped_reason") == "A job of this batch could not be read, so no agent could run it."
    (taken,) = [entry for entry in logs if entry["event"].startswith("exec reconcile: took an execute job SAQ cannot read")]
    assert (taken["job_key"], taken["batch_id"], taken["length"]) == (job_key, str(batch_id), len(data))
    assert not any(str(batch_id) in repr(value) for entry in logs for name, value in entry.items() if name not in ("batch_id",)), (
        "the bytes themselves are never logged"
    )


async def test_a_finished_job_nothing_can_read_is_left_where_it_is_and_logged(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    batch_id, _ids = await _batch(session)
    data = _poison(batch_id)
    job_key = await _raw_job(session, "failed", data)

    with capture_logs() as logs:
        assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1

    assert await _saq_row(session, job_key) == ("failed", data, None)
    assert any(entry["event"].startswith("exec reconcile: a finished execute job SAQ cannot read is left") for entry in logs)


# --- (iii) a running row nothing can read: only after Cancel, and only once unchanged for the wait ----------------


async def _age_stamp(redis_client: redis_async.Redis, batch_id: uuid.UUID, job_key: str, data: bytes, *, seconds: int) -> None:
    """The stamp an earlier pass wrote ``seconds`` ago (the database clock is not ours to move)."""
    field = f"job:{job_key}"
    stamped_ms = int((await redis_client.hget(f"{UNREADABLE_WAIT_KEY_PREFIX}{batch_id}", field) or "x:0").partition(":")[2])
    await redis_client.hset(f"{UNREADABLE_WAIT_KEY_PREFIX}{batch_id}", field, f"{hashlib.sha256(data).hexdigest()}:{stamped_ms - seconds * 1000}")


async def test_a_running_job_nothing_can_read_holds_its_batch_until_cancel_and_the_wait(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    batch_id, ids = await _batch(session, started=True)
    key = await _running_hash(redis_client, batch_id)
    data = _poison(batch_id)
    job_key = await _raw_job(session, "active", data)
    (note,) = await batch_job_notes(session, batch_id)
    assert (note["kind"], note["key"], note["wait_minutes"]) == ("unreadable", job_key, 30), "the card names the job and says press Cancel"

    for _ in range(2):
        assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0, "never without Cancel"
    assert not await redis_client.exists(f"{UNREADABLE_WAIT_KEY_PREFIX}{batch_id}")

    outcome = await cancel_batch(session=session, redis_client=redis_client, task_router=None, batch_id=batch_id)  # type: ignore[arg-type]
    assert outcome.unreadable_running == 1
    assert await _statuses(session, ids) == ["executing"], "the started row stays with the unreadable job"

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0, "the first pass only stamps"
    await _age_stamp(redis_client, batch_id, job_key, data, seconds=UNREADABLE_WAIT_SECONDS - 60)
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0, "29 minutes is not enough"
    await _age_stamp(redis_client, batch_id, job_key, data, seconds=120)

    with capture_logs() as logs:
        assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1
    assert await _statuses(session, ids) == ["approved"]
    assert (await _saq_row(session, job_key))[:2] == ("aborted", data)  # type: ignore[index]
    assert await redis_client.hget(key, "status") == "cancelled", "Cancel ended the hash; the release does not overwrite it"
    assert any("released the EXECUTING rows" in entry["event"] for entry in logs), "no row goes back without a log line"
    assert not await redis_client.exists(f"{UNREADABLE_WAIT_KEY_PREFIX}{batch_id}")


async def test_a_running_unreadable_job_whose_bytes_change_starts_its_wait_again(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    batch_id, ids = await _batch(session, started=True)
    await _running_hash(redis_client, batch_id)
    data = _poison(batch_id)
    job_key = await _raw_job(session, "active", data)
    await cancel_batch(session=session, redis_client=redis_client, task_router=None, batch_id=batch_id)  # type: ignore[arg-type]
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    await _age_stamp(redis_client, batch_id, job_key, data, seconds=UNREADABLE_WAIT_SECONDS + 60)

    changed = data + b" "  # a worker wrote it: whatever it is, it is alive
    await session.execute(text("UPDATE saq_jobs SET job = :j WHERE key = :k"), {"j": changed, "k": job_key})
    await session.commit()
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing"]
    stamp = await redis_client.hget(f"{UNREADABLE_WAIT_KEY_PREFIX}{batch_id}", f"job:{job_key}")
    assert stamp is not None
    assert stamp.startswith(hashlib.sha256(changed).hexdigest()), "the new bytes are stamped, from now"


async def test_a_lost_wait_key_starts_the_wait_again_from_cancel_never_early(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    batch_id, ids = await _batch(session, started=True)
    await _running_hash(redis_client, batch_id)
    data = _poison(batch_id)
    await _raw_job(session, "active", data)
    await cancel_batch(session=session, redis_client=redis_client, task_router=None, batch_id=batch_id)  # type: ignore[arg-type]
    await redis_client.delete(f"{BATCH_KEY_PREFIX}{batch_id}")  # the batch hash is lost; the wait has its own key
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await redis_client.hexists(f"{UNREADABLE_WAIT_KEY_PREFIX}{batch_id}", "cancelled_at")

    await redis_client.delete(f"{UNREADABLE_WAIT_KEY_PREFIX}{batch_id}")  # and now the wait's key too
    for _ in range(2):
        assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing"]


async def test_a_redis_fault_while_reading_the_wait_is_unknown_and_left_alone(
    session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch_id, ids = await _batch(session, started=True)
    data = _poison(batch_id)
    await _raw_job(session, "active", data)

    async def _down(*_args: Any) -> bool:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(execution_cancel, "_unreadable_wait_over", _down)
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await execution_cancel._waited_out(None, batch_id, []) is False
    assert await _statuses(session, ids) == ["executing"]


# --- (c) "stopped" in every Lua script --------------------------------------------------------------------------------


async def test_no_script_overwrites_a_stopped_batch_and_a_claim_takes_its_sentinel_over(redis_client: redis_async.Redis) -> None:
    batch_id = str(uuid.uuid4())
    key = f"{BATCH_KEY_PREFIX}{batch_id}"
    await redis_client.hset(key, mapping={"status": "stopped", "subjobs_expected": "1", "subjobs_completed": "0", "failed": "0"})
    await redis_client.set(ACTIVE_DISPATCH_KEY, batch_id)

    # A late report of the dead job: its counters apply, its promotion must not turn "stopped" into "complete".
    applied = await redis_client.eval(
        _APPLY_INCREMENTS_LUA,
        3,
        key,
        f"exec_progress_req:{uuid.uuid4()}",
        ACTIVE_DISPATCH_KEY,
        60,
        "1",
        batch_id,
        "completed",
        1,
        "subjobs_completed",
        1,
    )
    assert applied == 1
    assert await redis_client.hget(key, "status") == "stopped"
    # Cancel of a stopped batch marks nothing.
    assert await redis_client.eval(_CANCEL_BATCH_LUA, 2, key, ACTIVE_DISPATCH_KEY, batch_id, "2026-12-31T00:00:00+00:00") == [0, 1]
    assert await redis_client.hget(key, "status") == "stopped"
    # And a new Execute reconciles a sentinel a stopped batch still holds.
    await redis_client.set(ACTIVE_DISPATCH_KEY, batch_id)
    assert await _new_execute(redis_client) == 2


# --- the words ----------------------------------------------------------------------------------------------------------


def _dead(status: str, agent: str = "agent-a", **blob: Any) -> BatchJob:
    return BatchJob(key=f"k-{uuid.uuid4()}", queue="q", status=status, blob={"kwargs": {"agent_id": agent}, **blob}, now_ms=0)


def test_the_stop_reason_names_each_cause_once_in_plain_words() -> None:
    long_error = "ValueError: " + "x" * 400
    assert stop_reason(dead=[], orphans=[], gone=set(), unreadable=[]) == "No job of this batch is left."
    assert stop_reason(dead=[_dead("aborted"), _dead("aborted")], orphans=[], gone=set(), unreadable=[]) == "The job on agent agent-a was stopped."
    assert (
        stop_reason(dead=[_dead("active")], orphans=[], gone=set(), unreadable=[])
        == "The job on agent agent-a stopped answering and has no tries left."
    )
    assert stop_reason(dead=[_dead("failed")], orphans=[], gone=set(), unreadable=[]) == "The job on agent agent-a failed."
    failed = stop_reason(dead=[_dead("failed", error=long_error)], orphans=[], gone=set(), unreadable=[])
    assert failed.startswith("The job on agent agent-a failed: ValueError: xxx")
    assert failed.endswith("\u2026")
    assert len(failed) < 260
    many = stop_reason(dead=[_dead("failed", agent=f"agent-{n}", error=long_error) for n in range(5)], orphans=[], gone=set(), unreadable=[])
    assert len(many) == 600
    assert many.endswith("\u2026")
    assert execution_cancel._last_line("\n \n") is None
    assert execution_cancel._last_line(None) is None


def test_waiting_to_retry_needs_a_queued_retry_whose_time_has_not_come() -> None:
    def job(status: str, **blob: int) -> BatchJob:
        return BatchJob(key="k", queue="q", status=status, blob=blob, now_ms=10_000_000)

    assert job("queued", attempts=1, scheduled=10_001).waiting_to_retry
    assert not job("queued", attempts=1, scheduled=10_000).waiting_to_retry, "due now"
    assert not job("queued", attempts=0, scheduled=10_001).waiting_to_retry, "never ran: scheduled, not retrying"
    assert not job("active", attempts=1, scheduled=10_001).waiting_to_retry


# --- every way out of the new paths fails closed ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param(
            "SELECT CAST(NULL AS text) WHERE CAST(:key AS text) IS NOT NULL AND CAST(:status AS text) IS NOT NULL"
            " AND CAST(:data AS bytea) IS NOT NULL AND CAST(:expire_at AS bigint) IS NOT NULL",
            id="changed-since-read",
        ),
        pytest.param("SELECT key FROM no_such_table_d3m3b", id="database-refuses"),
    ],
)
async def test_a_quarantine_that_cannot_happen_releases_nothing(
    session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch, sql: str
) -> None:
    batch_id, ids = await _batch(session)
    job_key = await _raw_job(session, "queued", _poison(batch_id))
    monkeypatch.setattr(execution_cancel, "_QUARANTINE_JOB_SQL", text(sql))

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing"]
    assert (await _saq_row(session, job_key))[0] == "queued"  # type: ignore[index]


async def test_a_dead_row_that_cannot_be_deleted_releases_nothing(
    session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch_id, ids = await _batch(session)
    job_key = await _job(session, batch_id, "failed")

    async def _changed(_session: AsyncSession, _jobs: list[BatchJob]) -> bool:
        return False

    monkeypatch.setattr(execution_cancel, "retire_orphaned_jobs", _changed)
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing"]
    assert await _saq_row(session, job_key) is not None


async def test_faults_around_the_wait_key_never_fail_a_cancel_or_a_stop(
    session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch_id, ids = await _batch(session)
    key = await _running_hash(redis_client, batch_id)

    async def _down(*_args: Any, **_kwargs: Any) -> None:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(execution_cancel, "mark_cancel_for_unreadable_wait", _down)
    outcome = await cancel_batch(session=session, redis_client=redis_client, task_router=None, batch_id=batch_id)  # type: ignore[arg-type]
    assert (outcome.marked, outcome.released) == (True, 1)

    await redis_client.hset(key, "status", "running")
    await redis_client.set(ACTIVE_DISPATCH_KEY, str(batch_id))
    monkeypatch.setattr(redis_client, "delete", _down)
    await execution_cancel._stop_in_redis(redis_client, batch_id, "No job of this batch is left.")
    monkeypatch.undo()  # the fixture's own teardown deletes keys with this client
    assert await redis_client.hget(key, "status") == "stopped"
    assert ids


async def test_the_sentinel_pass_fails_closed_on_a_bad_start_time_or_an_unreadable_job_store(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    batch_id, ids = await _batch(session)
    key = await _running_hash(redis_client, batch_id, started_at="not a time")
    await session.execute(update(RenameProposal).where(RenameProposal.id == ids[0]).values(status=ProposalStatus.EXECUTED.value))
    await session.commit()
    assert await execution_cancel._stop_sentinel_batch(session, redis_client, grace_seconds=0, skip=set()) is False

    await redis_client.hset(key, "started_at", "2026-01-01T00:00:00+00:00")
    await drop_saq_jobs(session)
    await session.commit()
    try:
        assert await execution_cancel._stop_sentinel_batch(session, redis_client, grace_seconds=0, skip=set()) is False
        assert await batch_job_notes(session, batch_id) == [], "the card says nothing it cannot read"
        await session.rollback()
    finally:
        await create_saq_jobs(session)
        await session.commit()
    assert await redis_client.hget(key, "status") == "running"
    assert await execution_cancel._stop_sentinel_batch(session, redis_client, grace_seconds=0, skip={batch_id}) is False, "already handled"


async def test_the_card_notes_only_what_needs_saying(session: AsyncSession) -> None:
    batch_id, _ids = await _batch(session)
    now = await now_ms(session)
    await _job(session, batch_id, "active", started=now, touched=now, heartbeat=1800, timeout=0, attempts=1)
    assert await batch_job_notes(session, batch_id) == [], "a job running normally needs no note"


def test_an_empty_blob_is_one_saq_cannot_read() -> None:
    from phaze.services.execution_evidence import decode_job

    assert decode_job(b"", "q", "queued") is None
    assert decode_job(b'{"queue": "q", "function": "f", "no_such_field": 1}', "q", "queued") is None, "Job(**blob) raises"
    assert decode_job(b'{"queue": "other", "function": "f"}', "q", "queued") is None, "fetched by the wrong queue"
    assert decode_job(b'{"queue": "q", "function": "f"}', "q", "queued") == {"queue": "q", "function": "f"}


# --- independent check F7 ---------------------------------------------------------------------------------------------


async def test_the_stop_script_never_frees_another_batchs_lock_and_never_recreates_a_missing_hash(redis_client: redis_async.Redis) -> None:
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    key = f"{BATCH_KEY_PREFIX}{mine}"
    await redis_client.hset(key, mapping={"status": "running", "total": "1"})
    await redis_client.set(ACTIVE_DISPATCH_KEY, str(theirs))
    script = agent_exec_batches._get_stop_batch_script(redis_client)
    try:
        marked, released = await script(keys=[key, ACTIVE_DISPATCH_KEY], args=[str(mine), "2026-12-31T00:00:00+00:00", "why"], client=redis_client)
        assert (marked, released) == (1, 0)
        assert await redis_client.get(ACTIVE_DISPATCH_KEY) == str(theirs), "another batch's Execute lock was freed"

        gone = f"{BATCH_KEY_PREFIX}{uuid.uuid4()}"
        marked, released = await script(keys=[gone, ACTIVE_DISPATCH_KEY], args=[str(mine), "2026-12-31T00:00:00+00:00", "why"], client=redis_client)
        assert (marked, released) == (0, 0)
        assert await redis_client.exists(gone) == 0, "a missing hash was recreated"
    finally:
        await redis_client.delete(key, ACTIVE_DISPATCH_KEY)


async def test_an_unreadable_queued_row_is_not_taken_out_while_its_batch_has_a_live_job(
    session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    batch_id, ids = await _batch(session)
    now = await now_ms(session)
    await _job(session, batch_id, "active", started=now, touched=now, heartbeat=1800, timeout=0, attempts=1)
    poison = _poison(batch_id)
    job_key = await _raw_job(session, "queued", poison)

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _statuses(session, ids) == ["executing"]
    status, data, expire_at = await _saq_row(session, job_key)  # type: ignore[misc]
    assert (status, data, expire_at) == ("queued", poison, None), "an unreadable row was taken out under a live batch"
