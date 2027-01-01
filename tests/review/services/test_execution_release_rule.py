# ruff: noqa: F811
"""The release rule (phaze-yflu8.4): no row of a batch leaves EXECUTING before the moved: flags of its jobs are recorded.

Every release path, each shown to save the proof first, in its own transaction:

* the reconciler (``reconcile_stranded_batches``), orphans included -- strict form, ``save_batch_move_proofs``'s halves;
* cancel's release of unstarted rows (``release_unstarted_proposals_with_proofs``) -- unstarted-release form;
* the claim check's set-aside release (``routers/agent_proposals``) -- unstarted-release form;
* the dispatcher's release of rows it never sent (``release_unsent_proposals``) -- unstarted-release form;
* NOT the dispatch claim's own put-back of rows that break a name rule: they were claimed in the same transaction
  under a batch id minted for it, so no job of that batch exists yet (``execution_dispatch``, one-line comment there).

The flags in these tests sit on rows whose move never began, which cannot happen in production (no claim, no move,
no flag); they are planted to show that each unstarted-release path saves before it releases.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
import uuid

from asyncpg import exceptions as pg_exc
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DataError, OperationalError
from structlog.testing import capture_logs

from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers import agent_proposals
from phaze.schemas.agent_proposals import RECOVERED_MOVE_OPERATION
from phaze.services import execution_cancel, execution_dispatch, execution_evidence
from phaze.services.execution_cancel import reconcile_stranded_batches
from phaze.services.execution_evidence import (
    BatchProofsUnavailableError,
    lock_batch_jobs,
    save_batch_move_proofs,
    save_locked_proofs,
    save_proofs_before_unstarted_release,
)
from tests._saq_jobs_seed import drop_saq_jobs
from tests.review.routers.test_execution_claim import redis_client  # noqa: F401  (fixture)
from tests.review.services.test_execution_evidence import _BATCH, _blob, _executing, _item, _job, _logs, agent_id  # noqa: F401


if TYPE_CHECKING:
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


pytestmark = pytest.mark.asyncio


class _NoHash:
    async def hget(self, _key: str, _field: str) -> None:
        return None

    async def exists(self, _key: str) -> int:
        return 0


async def _status(session: AsyncSession, proposal_id: uuid.UUID) -> str:
    stmt = select(RenameProposal.status).where(RenameProposal.id == proposal_id).execution_options(populate_existing=True)
    return (await session.execute(stmt)).scalar_one()


async def _flagged(session: AsyncSession, agent_id: str, *, status: str = "failed", **job: Any) -> tuple[uuid.UUID, str]:
    proposal_id = await _executing(session, agent_id)
    key = await _job(session, agent_id, _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1"}), status=status, **job)
    return proposal_id, key


async def _age(session: AsyncSession) -> None:
    await session.execute(update(RenameProposal).where(RenameProposal.exec_batch_id == _BATCH).values(updated_at=text("now() - interval '1 hour'")))
    await session.commit()


def _saved_before(spied: list[tuple[str, list[tuple[str, str, bool]]]], proposal_id: uuid.UUID) -> None:
    assert spied, "the release rule was never called"
    status, logs = spied[0]
    assert status == ProposalStatus.EXECUTING.value, "the proof was saved while the row was still EXECUTING"
    assert logs == [("completed", RECOVERED_MOVE_OPERATION, True)], f"{proposal_id}'s proof was saved before its release"


def _spy(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, session: AsyncSession, proposal_id: uuid.UUID) -> list[Any]:
    """Wrap ``module.name`` (a release-rule call) to record the row's state and audit rows right after it ran."""
    real = getattr(module, name)
    seen: list[Any] = []

    async def _wrapped(*args: Any, **kwargs: Any) -> Any:
        result = await real(*args, **kwargs)
        seen.append((await _status(session, proposal_id), await _logs(session, proposal_id)))
        return result

    monkeypatch.setattr(module, name, _wrapped)
    return seen


# --- every release path saves the proof first --------------------------------------------------------------------


@pytest.mark.parametrize("status", ["active", "failed", "complete", "aborted"])
async def test_the_reconciler_saves_every_jobs_flag_whatever_its_status_before_it_releases(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """An ``active`` job here is stuck on its last try (no heartbeat for days, ``attempts == retries``): not live."""
    stuck = {"timeout": 0, "heartbeat": 1800, "started": 1, "touched": 1, "attempts": 4, "retries": 4}
    proposal_id = await _executing(session, agent_id)
    blob = _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1"})
    if status == "active":
        blob = {**blob, **stuck, "kwargs": {**blob["kwargs"], "agent_id": agent_id}}
    await _job(session, agent_id, blob, status=status)
    await _age(session)
    seen = _spy(monkeypatch, execution_cancel, "save_locked_proofs", session, proposal_id)

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1

    _saved_before(seen, proposal_id)
    assert await _status(session, proposal_id) == ProposalStatus.APPROVED.value


async def test_cancel_saves_the_proof_of_a_row_it_releases_first(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    proposal_id, _key = await _flagged(session, agent_id)
    seen = _spy(monkeypatch, execution_cancel, "save_proofs_before_unstarted_release", session, proposal_id)

    outcome = await execution_cancel.cancel_batch(session=session, redis_client=redis_client, task_router=SimpleNamespace(), batch_id=_BATCH)  # type: ignore[arg-type]

    assert outcome.released == 1
    _saved_before(seen, proposal_id)
    assert await _status(session, proposal_id) == ProposalStatus.APPROVED.value


async def test_the_set_aside_release_saves_the_proof_first(
    session: AsyncSession, agent_id: str, seed_test_agent: tuple[Agent, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from phaze.models.file import FileRecord
    from tests.review.routers.test_agent_proposal_claim import _client, _set_aside

    proposal_id, _key = await _flagged(session, agent_id)
    proposal = await session.get(RenameProposal, proposal_id)
    assert proposal is not None
    await _set_aside(session, proposal)
    item = _item(proposal_id)
    assert (await session.get(FileRecord, proposal.file_id)) is not None
    seen = _spy(monkeypatch, agent_proposals, "save_proofs_before_unstarted_release", session, proposal_id)

    async with _client(session, seed_test_agent[1]) as ac:
        response = await ac.post(
            f"/api/internal/agent/proposals/{proposal_id}/claim",
            json={"batch_id": str(_BATCH), "proposed_path": item["proposed_path"], "proposed_filename": item["proposed_filename"]},
        )

    assert (response.status_code, response.json()["detail"]) == (409, agent_proposals.SET_ASIDE_REFUSAL)
    _saved_before(seen, proposal_id)
    assert await _status(session, proposal_id) == ProposalStatus.APPROVED.value


async def test_the_release_of_unsent_rows_saves_the_proof_first(session: AsyncSession, agent_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal_id, _key = await _flagged(session, agent_id)
    seen = _spy(monkeypatch, execution_dispatch, "save_proofs_before_unstarted_release", session, proposal_id)

    assert await execution_dispatch.release_unsent_proposals(session, _BATCH, [proposal_id]) == 1

    _saved_before(seen, proposal_id)


async def test_the_release_of_no_unsent_rows_touches_nothing(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("nothing to release, so nothing to save")

    monkeypatch.setattr(execution_dispatch, "save_proofs_before_unstarted_release", _never)
    assert await execution_dispatch.release_unsent_proposals(session, _BATCH, []) == 0


# --- "unstarted" is decided by the releasing UPDATE, not by an earlier read ---------------------------------------


@pytest.mark.parametrize("path", ["cancel", "unsent"])
async def test_a_claim_that_lands_between_the_read_and_the_release_keeps_its_row(
    session: AsyncSession, agent_id: str, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The rule's read picks the unstarted rows; a claim's 204 stamps one right after; the release must leave it EXECUTING."""
    claimed = await _executing(session, agent_id)
    other = await _executing(session, agent_id)
    module = execution_cancel if path == "cancel" else execution_dispatch
    real = module.save_proofs_before_unstarted_release

    async def _then_a_claim_lands(s: AsyncSession, batch_id: uuid.UUID, proposal_ids: Any) -> None:
        assert claimed in set(proposal_ids)
        await real(s, batch_id, proposal_ids)
        await s.execute(update(RenameProposal).where(RenameProposal.id == claimed).values(exec_started_at=text("now()")))

    monkeypatch.setattr(module, "save_proofs_before_unstarted_release", _then_a_claim_lands)
    if path == "cancel":
        released = await execution_cancel.release_unstarted_proposals_with_proofs(session, _BATCH)
    else:
        released = await execution_dispatch.release_unsent_proposals(session, _BATCH, [claimed, other])

    assert released == 1
    assert (await _status(session, claimed), await _status(session, other)) == (ProposalStatus.EXECUTING.value, ProposalStatus.APPROVED.value)


async def test_a_set_aside_row_released_elsewhere_between_the_read_and_the_release_is_refused_for_what_it_is_now(
    session: AsyncSession, agent_id: str, seed_test_agent: tuple[Agent, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.review.routers.test_agent_proposal_claim import _client, _set_aside

    proposal_id = await _executing(session, agent_id)
    proposal = await session.get(RenameProposal, proposal_id)
    assert proposal is not None
    await _set_aside(session, proposal)
    item = _item(proposal_id)
    real = agent_proposals.save_proofs_before_unstarted_release

    async def _then_cancel_releases_it(s: AsyncSession, batch_id: uuid.UUID, proposal_ids: Any) -> None:
        await real(s, batch_id, proposal_ids)
        await s.execute(
            update(RenameProposal).where(RenameProposal.id == proposal_id).values(status=ProposalStatus.APPROVED.value, exec_batch_id=None)
        )

    monkeypatch.setattr(agent_proposals, "save_proofs_before_unstarted_release", _then_cancel_releases_it)
    async with _client(session, seed_test_agent[1]) as ac:
        response = await ac.post(
            f"/api/internal/agent/proposals/{proposal_id}/claim",
            json={"batch_id": str(_BATCH), "proposed_path": item["proposed_path"], "proposed_filename": item["proposed_filename"]},
        )

    assert response.status_code == 409
    assert response.json()["detail"] != agent_proposals.SET_ASIDE_REFUSAL, "the UPDATE matched nothing, so the answer names the row as it is now"


# --- (a): a database failure releases nothing; a blob that can never be read does not hold the batch -------------


async def test_a_lock_or_database_failure_releases_nothing_and_the_next_tick_releases(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposal_id, _key = await _flagged(session, agent_id)
    await _age(session)
    real = execution_evidence.record_commit_flags

    async def _database_gone(*_args: Any, **_kwargs: Any) -> int:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    monkeypatch.setattr(execution_evidence, "record_commit_flags", _database_gone)
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _status(session, proposal_id) == ProposalStatus.EXECUTING.value
    assert await _logs(session, proposal_id) == []

    monkeypatch.setattr(execution_evidence, "record_commit_flags", real)
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1
    assert await _logs(session, proposal_id) == [("completed", RECOVERED_MOVE_OPERATION, True)]


async def test_a_missing_broker_table_is_unknown_not_empty(session: AsyncSession, agent_id: str) -> None:
    await _executing(session, agent_id)
    await drop_saq_jobs(session)
    with pytest.raises(BatchProofsUnavailableError):
        await save_batch_move_proofs(session, _BATCH)


def _unreadable(blob: str) -> bytes:
    if blob == "not json":
        return f'{{"kwargs": {{"batch_id": "{_BATCH}"'.encode()
    if blob == "not utf-8":
        return b"\xff\xfe" + str(_BATCH).encode()
    return ("[" * 100_000 + f'"{_BATCH}"' + "]" * 100_000).encode()  # nested too deep: json raises RecursionError


@pytest.mark.parametrize("blob", ["not json", "not utf-8", "nested too deep", "flag for a proposal it does not carry", "nul in a path"])
async def test_a_job_whose_flags_can_never_be_read_is_skipped_and_the_batch_is_released(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, blob: str
) -> None:
    """The row without a proof is released anyway; its next Execute ends FAILED naming the destination (tasks/execution)."""
    readable, _key = await _flagged(session, agent_id)
    broken = await _executing(session, agent_id)
    key = f"saq:job:phaze-agent-{agent_id}-meta:{uuid.uuid4()}"
    if blob in ("not json", "not utf-8", "nested too deep"):
        raw = _unreadable(blob)
    elif blob == "flag for a proposal it does not carry":
        raw = json.dumps(_blob([], {f"moved:{broken}": "1"})).encode()
    else:
        item = _item(broken) | {"source_path": "/music/in/\x00.mp3"}
        raw = json.dumps(_blob([item], {f"moved:{broken}": "1"})).encode()
    await session.execute(
        text("INSERT INTO saq_jobs (key, job, queue, status) VALUES (:k, :j, :q, 'failed')"),
        {"k": key, "j": raw, "q": f"phaze-agent-{agent_id}-meta"},
    )
    await session.commit()
    await _age(session)

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 2
    assert await _logs(session, readable) == [("completed", RECOVERED_MOVE_OPERATION, True)]
    assert await _logs(session, broken) == []


@pytest.mark.parametrize("status", ["active"])
@pytest.mark.parametrize("blob", ["not json", "not utf-8", "nested too deep"])
async def test_an_unfinished_job_that_cannot_be_read_holds_the_batch_until_it_is_gone(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, blob: str, status: str
) -> None:
    """Fail closed: a RUNNING row SAQ cannot read holds the batch until it is gone, or until Cancel and the wait.

    phaze-d3m3b: one loader, SAQ's own, so "unreadable" now means "SAQ cannot load it either". A QUEUED such row can
    never run, and is taken out of the queue instead (``tests/review/services/test_execution_dead_batch.py``).
    """
    proposal_id, _key = await _flagged(session, agent_id)
    key = f"saq:job:phaze-agent-{agent_id}-meta:{uuid.uuid4()}"
    await session.execute(
        text("INSERT INTO saq_jobs (key, job, queue, status) VALUES (:k, :j, :q, :s)"),
        {"k": key, "j": _unreadable(blob), "q": f"phaze-agent-{agent_id}-meta", "s": status},
    )
    await session.commit()
    await _age(session)

    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _status(session, proposal_id) == ProposalStatus.EXECUTING.value
    # The finished job's flag may already be harvested (the cron pass); what matters is that nothing is released.

    await session.execute(text("DELETE FROM saq_jobs WHERE key = :k"), {"k": key})
    await session.commit()
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1
    assert await _logs(session, proposal_id) == [("completed", RECOVERED_MOVE_OPERATION, True)]


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_a_non_finite_number_in_a_job_reads_as_its_default(value: float) -> None:
    """SAQ's loader takes NaN and Infinity, and ``int()`` of either raises: one such blob must not stop the reconciler."""
    job = execution_cancel.BatchJob(
        key="k",
        queue="q",
        status="active",
        now_ms=0,
        raw="",
        blob={"timeout": value, "heartbeat": value, "started": value, "touched": value, "retries": value, "attempts": value},
    )
    assert job.stuck is False, "timeout falls back to SAQ's default, which a job started at 0 and read at 0 has not passed"
    assert job.retryable is True, "retries and attempts fall back to SAQ's defaults"
    assert job.has_run is False


def test_a_finite_float_in_a_job_reads_as_its_integer() -> None:
    job = execution_cancel.BatchJob(key="k", queue="q", status="active", now_ms=0, raw="", blob={"retries": 2.9, "attempts": 2.0})
    assert job.retryable is False, "int(2.9) == 2, not more than 2 attempts"


@pytest.mark.parametrize("value", [10**400, -(10**400), 2**63, -(2**63), 1e300, -1e300, float(2**63)])
def test_a_number_past_64_bits_in_a_job_reads_as_its_default(value: float) -> None:
    """SAQ writes 64-bit integers. ``(now_ms - started) / 1000`` with ``started = 10**400`` raised OverflowError and ended the pass."""
    job = execution_cancel.BatchJob(
        key="k",
        queue="q",
        status="active",
        now_ms=0,
        raw="",
        blob={"timeout": value, "heartbeat": value, "started": value, "touched": value, "retries": value, "attempts": value},
    )
    assert job.stuck is False, "every field falls back to its default: a job started at 0 and read at 0 is not past SAQ's timeout"
    assert job.retryable is True
    assert job.has_run is False


@pytest.mark.parametrize("value", [2**63 - 1, -(2**63 - 1)])
def test_the_largest_64_bit_numbers_are_read_as_they_are(value: int) -> None:
    assert execution_cancel._as_int(value, 7) == value
    assert execution_cancel._as_int(float(2**62), 7) == 2**62


async def _stuck_on_its_last_try(session: AsyncSession, agent_id: str, batch_id: uuid.UUID) -> uuid.UUID:
    """An EXECUTING row of ``batch_id`` whose one job is active, stuck and has no tries left: only the release saves its flag."""
    proposal_id = await _executing(session, agent_id)
    await session.execute(update(RenameProposal).where(RenameProposal.id == proposal_id).values(exec_batch_id=batch_id))
    blob = _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1"}, batch_id=batch_id) | {"retries": 1, "attempts": 1, "heartbeat": 1, "touched": 1}
    await _job(session, agent_id, blob, status="active")
    await session.execute(update(RenameProposal).where(RenameProposal.id == proposal_id).values(updated_at=text("now() - interval '1 hour'")))
    await session.commit()
    return proposal_id


async def test_a_failure_after_the_lock_rolls_back_the_savepoint_and_releases_nothing(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposal_id = await _stuck_on_its_last_try(session, agent_id, _BATCH)

    async def _boom(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("counting failed")

    monkeypatch.setattr(execution_cancel, "count_started_proposals", _boom)
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _status(session, proposal_id) == ProposalStatus.EXECUTING.value
    assert await _logs(session, proposal_id) == [], "the proof saved under the lock went back with the savepoint"


async def test_one_batchs_unexpected_error_does_not_end_the_pass(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad batch between two good ones: both good ones are released, the bad one keeps its row and gets a log line."""
    first, bad, last = sorted(uuid.uuid4() for _ in range(3))
    rows = {batch_id: await _stuck_on_its_last_try(session, agent_id, batch_id) for batch_id in (first, bad, last)}
    real = execution_cancel.count_started_proposals
    seen: list[uuid.UUID] = []

    async def _fails_for_one_batch(session_: AsyncSession, batch_id: uuid.UUID) -> int:
        seen.append(batch_id)
        if batch_id == bad:
            raise RuntimeError("an unexpected fault in one batch")
        return await real(session_, batch_id)

    monkeypatch.setattr(execution_cancel, "count_started_proposals", _fails_for_one_batch)
    with capture_logs() as captured:
        totals = await reconcile_stranded_batches(session, redis_client, grace_seconds=0)

    assert seen == [first, bad, last], "the bad batch is judged between the two good ones"
    assert totals == {"batches": 2, "released": 2, "started": 0}
    for good in (first, last):
        assert await _status(session, rows[good]) == ProposalStatus.APPROVED.value
        assert await _logs(session, rows[good]) == [("completed", RECOVERED_MOVE_OPERATION, True)]
    assert await _status(session, rows[bad]) == ProposalStatus.EXECUTING.value, "fail closed: nothing of the bad batch is released"
    assert await _logs(session, rows[bad]) == [], "its savepoint, and the proof saved under it, went back"
    failures = [entry for entry in captured if entry.get("batch_id") == str(bad) and entry["log_level"] == "error"]
    assert len(failures) == 1, captured
    assert failures[0]["exc_info"] is True, "the line carries the traceback"
    assert "failed" in failures[0]["event"]

    monkeypatch.setattr(execution_cancel, "count_started_proposals", real)
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1, "the next pass releases it"
    assert await _logs(session, rows[bad]) == [("completed", RECOVERED_MOVE_OPERATION, True)]


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("SELECT", {}, Exception("connection lost")),
        pg_exc.PostgresError("server closed the connection"),
        pg_exc.InterfaceError("connection is closed"),
        ConnectionResetError("reset by peer"),
        asyncio.CancelledError(),
    ],
    ids=["sqlalchemy", "asyncpg-server", "asyncpg-interface", "connection", "cancelled"],
)
async def test_a_database_connection_or_cancel_error_still_ends_the_pass(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    proposal_id = await _stuck_on_its_last_try(session, agent_id, _BATCH)

    async def _raises(*_args: Any, **_kwargs: Any) -> int:
        raise error

    monkeypatch.setattr(execution_cancel, "count_started_proposals", _raises)
    with pytest.raises(type(error)):
        await reconcile_stranded_batches(session, redis_client, grace_seconds=0)
    assert await _status(session, proposal_id) == ProposalStatus.EXECUTING.value
    assert await _logs(session, proposal_id) == []


async def test_a_job_whose_flags_raise_a_non_database_error_is_skipped(session: AsyncSession, agent_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal_id, key = await _flagged(session, agent_id)

    async def _unreadable_flags(*_args: Any, **_kwargs: Any) -> int:
        raise ValueError("a flag that can never be read")

    monkeypatch.setattr(execution_evidence, "record_commit_flags", _unreadable_flags)
    assert [job.key for job in await save_batch_move_proofs(session, _BATCH)] == [key], "skipped with a warning, not raised"
    assert await _logs(session, proposal_id) == []


async def test_a_job_whose_flags_the_database_refuses_is_skipped(session: AsyncSession, agent_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal_id, key = await _flagged(session, agent_id)

    async def _refused(*_args: Any, **_kwargs: Any) -> int:
        raise DataError("INSERT", {}, Exception("invalid byte sequence"))

    monkeypatch.setattr(execution_evidence, "record_commit_flags", _refused)
    assert [job.key for job in await save_batch_move_proofs(session, _BATCH)] == [key], "skipped with a warning, not raised"
    assert await _logs(session, proposal_id) == []


# --- which rows the rule locks ------------------------------------------------------------------------------------


async def test_the_rule_locks_every_job_of_the_batch_that_can_still_matter_and_nothing_else(session: AsyncSession, agent_id: str) -> None:
    proposal_id = await _executing(session, agent_id)
    flags = {f"moved:{proposal_id}": "1", f"log_id:{proposal_id}": str(uuid.uuid4())}  # one job's attempts share one audit row
    mine = _blob([_item(proposal_id)], flags)
    queued_elsewhere = await _job(session, agent_id, mine, status="queued", queue="phaze-agent-some-other-agent-meta")
    pinned = await _job(session, agent_id, mine, status="failed")
    legacy = await _job(session, agent_id, mine, status="complete", queue=f"phaze-agent-{agent_id}")
    await _job(session, agent_id, mine, status="complete", expire_at=4_000_000_000)  # unpinned: nothing left to save
    await _job(session, agent_id, mine, status="failed", queue="phaze-agent-some-other-agent-meta")  # not this batch's agent
    await _job(session, agent_id, _blob([_item(proposal_id)], flags, batch_id=uuid.uuid4()), status="failed")  # another batch
    await _job(session, agent_id, _blob([_item(proposal_id)], flags, function="write_file_tags"), status="failed")

    locked = await lock_batch_jobs(session, _BATCH)

    assert sorted(job.key for job in locked) == sorted([queued_elsewhere, pinned, legacy])
    assert await save_locked_proofs(session, locked, only={uuid.uuid4()}) == 0, "only: another row's release saves nothing of this one"
    assert await save_locked_proofs(session, locked) == 1


async def test_the_unstarted_form_never_blocks_its_release(session: AsyncSession, agent_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal_id = await _executing(session, agent_id)

    async def _unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise BatchProofsUnavailableError("lock timeout")

    monkeypatch.setattr(execution_evidence, "save_batch_move_proofs", _unavailable)
    await save_proofs_before_unstarted_release(session, _BATCH, [proposal_id])
    await save_proofs_before_unstarted_release(session, _BATCH, [])
    assert await execution_cancel.release_unstarted_proposals(session, _BATCH) == 1


# --- F4: the folder is part of the destination a flag vouches for -------------------------------------------------


async def test_a_flag_whose_job_names_another_folder_is_skipped(session: AsyncSession, agent_id: str) -> None:
    """F4: only ``proposed_path`` differs. Dropping that condition from ``_flag_is_this_jobs`` turns this red."""
    proposal_id = await _executing(session, agent_id)
    item = _item(proposal_id) | {"proposed_path": "performances/Somewhere Else"}
    await _job(session, agent_id, _blob([item], {f"moved:{proposal_id}": "1"}))

    assert await save_locked_proofs(session, await lock_batch_jobs(session, _BATCH)) == 0
    assert await _logs(session, proposal_id) == []
    assert await execution_evidence.harvest_commit_flags(session) == 0
    assert await _logs(session, proposal_id) == []


# --- F5: the unpin's expiry is on the sweep's clock ---------------------------------------------------------------


def test_an_unpinned_rows_expiry_is_the_host_clock_floored(monkeypatch: pytest.MonkeyPatch) -> None:
    """SAQ's sweep deletes a row once ``time.time() >= expire_at``; the expiry must never land later than ``ttl`` on that clock."""
    monkeypatch.setattr(execution_evidence.time, "time", lambda: 1_000.9)
    assert execution_evidence._expiry_from_now(1) == 1_001
    assert execution_evidence._expiry_from_now(0) == 1_000


# --- independent check of fa9a6859 ---------------------------------------------------------------------------------


async def _expire_at(session: AsyncSession, key: str) -> list[Any]:
    session.expire_all()
    return [row.expire_at for row in await session.execute(text("SELECT expire_at FROM saq_jobs WHERE key = :k"), {"k": key})]


async def test_a_save_of_some_rows_leaves_the_job_pinned_and_a_save_of_all_unpins_it(session: AsyncSession, agent_id: str) -> None:
    """Finding 1: a release of some rows records only theirs; the job may carry another row's flag, so it stays pinned."""
    started = await _executing(session, agent_id)
    unstarted = await _executing(session, agent_id)
    key = await _job(session, agent_id, _blob([_item(started), _item(unstarted)], {f"moved:{started}": "1", "ttl_before_pin": "-1"}))

    assert await save_locked_proofs(session, await lock_batch_jobs(session, _BATCH), only={unstarted}) == 0
    await session.commit()
    assert await _expire_at(session, key) == [None], "the started row's flag is not recorded yet"

    assert await save_locked_proofs(session, await lock_batch_jobs(session, _BATCH)) == 1
    await session.commit()
    assert await _expire_at(session, key) != [None], "every flag recorded: the row gets its expiry back"
    assert await _logs(session, started) == [("completed", RECOVERED_MOVE_OPERATION, True)]


@pytest.mark.parametrize("codec", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be"])
async def test_an_unfinished_job_in_a_wide_encoding_is_found_and_holds_the_batch(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, codec: str
) -> None:
    """Finding 3: SAQ's ``json.loads`` reads these bytes; the lock query must find the row, and (phaze-d3m3b) read it the same way.

    Read, the row is judged like any job: queued, so live, so the batch is held.
    """
    proposal_id = await _executing(session, agent_id)
    raw = json.dumps({"queue": f"phaze-agent-{agent_id}-meta"} | _blob([_item(proposal_id)], {})).encode(codec)
    assert json.loads(raw)["kwargs"]["batch_id"] == str(_BATCH), "SAQ's loader reads it"
    key = await _job(session, agent_id, {}, status="queued")
    await session.execute(text("UPDATE saq_jobs SET job = :j WHERE key = :k"), {"j": raw, "k": key})
    await session.commit()
    await _age(session)

    (locked,) = await lock_batch_jobs(session, _BATCH)
    assert (locked.key, locked.blob is not None) == (key, True), "read with SAQ's own loader"
    await session.rollback()
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _status(session, proposal_id) == ProposalStatus.EXECUTING.value


@pytest.mark.parametrize("ttl", ["99999999999999999999", "abc", "1e9", 3600.5, True], ids=["past-bigint", "text", "float-text", "float", "bool"])
@pytest.mark.parametrize("path", ["release", "harvest"])
async def test_a_bad_pinned_ttl_loses_the_unpin_never_the_proof(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, ttl: object, path: str
) -> None:
    """Finding 4: the expiry is written in a savepoint of its own, after the flags; a ttl it cannot use keeps the row pinned."""
    proposal_id = await _executing(session, agent_id)
    key = await _job(
        session, agent_id, _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1"}) | {"meta": {f"moved:{proposal_id}": "1", "ttl_before_pin": ttl}}
    )

    if path == "release":
        await _age(session)
        assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1
    else:
        assert await execution_evidence.harvest_commit_flags(session) == 1

    assert await _logs(session, proposal_id) == [("completed", RECOVERED_MOVE_OPERATION, True)]
    if path == "release":
        # phaze-d3m3b: a release deletes its dead job rows once their proofs are saved, so a /saq Retry has nothing to replay.
        assert await _expire_at(session, key) == [], "proved, then deleted with the release"
    else:
        assert await _expire_at(session, key) == [None], "the unpin is lost, and the row stays pinned for the next harvest"


@pytest.mark.parametrize("path", ["release", "harvest"])
async def test_an_expiry_the_database_refuses_loses_the_unpin_never_the_proof(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    proposal_id, key = await _flagged(session, agent_id)
    await session.execute(
        text("UPDATE saq_jobs SET job = :j WHERE key = :k"),
        {"j": json.dumps(_blob([_item(proposal_id)], {f"moved:{proposal_id}": "1", "ttl_before_pin": "3600"})).encode(), "k": key},
    )
    await session.commit()
    monkeypatch.setattr(execution_evidence, "_UNPIN_SQL", text("UPDATE saq_jobs SET expire_at = CAST(:expire_at AS bigint) / 0 WHERE key = :key"))

    if path == "release":
        await _age(session)
        assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 1
    else:
        assert await execution_evidence.harvest_commit_flags(session) == 1

    assert await _logs(session, proposal_id) == [("completed", RECOVERED_MOVE_OPERATION, True)]
    assert await _expire_at(session, key) == [None]


@pytest.mark.parametrize("before", ["0", "1234ms", "7s"])
async def test_the_lock_leaves_the_callers_lock_timeout_as_it_found_it(session: AsyncSession, agent_id: str, before: str) -> None:
    """Finding 5: the 5 s lock_timeout is for the job rows only; the caller's release and commit run under its own."""
    await _flagged(session, agent_id)
    await session.execute(select(func.set_config("lock_timeout", before, True)))
    expected = (await session.execute(select(func.current_setting("lock_timeout")))).scalar_one()

    assert len(await lock_batch_jobs(session, _BATCH, lock_timeout_ms=4321)) == 1

    assert (await session.execute(select(func.current_setting("lock_timeout")))).scalar_one() == expected
    await session.rollback()


async def test_a_job_kept_for_ever_by_its_own_ttl_is_never_given_an_expiry(session: AsyncSession, agent_id: str) -> None:
    proposal_id = await _executing(session, agent_id)
    key = await _job(session, agent_id, _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1", "ttl_before_pin": "0"}))

    assert await save_locked_proofs(session, await lock_batch_jobs(session, _BATCH)) == 1
    await session.commit()
    assert await _expire_at(session, key) == [None], "the operator's worker_keep_result of 0 keeps the row"


async def test_a_database_failure_while_unpinning_releases_nothing_and_keeps_nothing(
    session: AsyncSession, agent_id: str, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a refused value: the database is gone. The strict release stops, its savepoint goes back, the next tick retries."""
    proposal_id, key = await _flagged(session, agent_id)
    await _age(session)

    async def _connection_lost(*_args: Any, **_kwargs: Any) -> None:
        raise OperationalError("UPDATE", {}, Exception("connection lost"))

    monkeypatch.setattr(execution_evidence, "_unpin_recorded", _connection_lost)
    monkeypatch.setattr(execution_cancel, "harvest_commit_flags", _no_harvest)
    with pytest.raises(BatchProofsUnavailableError, match="its expiry back"):
        await save_locked_proofs(session, await lock_batch_jobs(session, _BATCH))
    await session.rollback()
    assert (await reconcile_stranded_batches(session, redis_client, grace_seconds=0))["released"] == 0
    assert await _status(session, proposal_id) == ProposalStatus.EXECUTING.value
    assert await _logs(session, proposal_id) == []
    assert await _expire_at(session, key) == [None]


async def _no_harvest(*_args: Any, **_kwargs: Any) -> int:
    return 0
