"""The controller's harvest of commit flags from finished execute jobs (phaze-7c4gr, ``services/execution_evidence``).

A job that committed a move writes ``moved:<proposal>`` into its SAQ metadata and pins its own row (ttl 0) until
the controller has the proof. These tests seed ``saq_jobs`` rows in the shape SAQ stores and drive the harvest
directly; the real-``PostgresQueue`` retention test is ``tests/integration/test_exec_commit_flag_retention.py``.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any
import uuid

import pytest
from sqlalchemy import select, text, update

from phaze.enums.execution import ExecutionStatus
from phaze.models.execution import ExecutionLog
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_proposals import RECOVERED_MOVE_OPERATION
from phaze.services import execution_evidence
from phaze.services.agent_task_router import AgentTaskRouter
from phaze.services.execution_evidence import harvest_commit_flags, record_commit_flags
from tests._saq_jobs_seed import create_saq_jobs
from tests.review.routers.test_execution_claim import _proposal


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


# Every seeded proposal is EXECUTING in this batch, and the job blobs below name it: the shape dispatch builds.
_BATCH = uuid.uuid4()
_SEEDED: dict[uuid.UUID, str] = {}


def _item(proposal_id: uuid.UUID, *, sha: str | None = "0" * 64) -> dict[str, Any]:
    name = _SEEDED.get(proposal_id, "a")
    return {
        "proposal_id": str(proposal_id),
        "file_id": str(uuid.uuid4()),
        "source_path": f"/music/in/{name}.mp3",
        "proposed_path": "performances/Example",
        "proposed_filename": f"Renamed {name}.mp3",
        "sha256_hash": sha,
    }


def _blob(
    items: list[dict[str, Any]], meta: dict[str, str], *, function: str = "execute_approved_batch", batch_id: uuid.UUID | None = None
) -> dict[str, Any]:
    return {"function": function, "kwargs": {"batch_id": str(batch_id or _BATCH), "proposals": items}, "meta": meta}


async def _job(
    session: AsyncSession, agent_id: str, blob: dict[str, Any], *, status: str = "failed", expire_at: int | None = None, queue: str | None = None
) -> str:
    key = f"saq:job:phaze-agent-{agent_id}-meta:{uuid.uuid4()}"
    queue = queue or f"phaze-agent-{agent_id}-meta"
    # The blob names its own queue, as every blob SAQ writes does: SAQ's loader refuses one that does not (phaze-d3m3b).
    await session.execute(
        text("INSERT INTO saq_jobs (key, job, queue, status, expire_at) VALUES (:key, :job, :queue, :status, :expire_at)"),
        {"key": key, "job": json.dumps({"queue": queue, **blob}).encode(), "queue": queue, "status": status, "expire_at": expire_at},
    )
    await session.commit()
    return key


async def _executing(session: AsyncSession, agent_id: str) -> uuid.UUID:
    name = uuid.uuid4().hex[:12]
    handle = await _proposal(session, agent_id=agent_id, status=ProposalStatus.EXECUTING, name=name)
    await session.execute(update(RenameProposal).where(RenameProposal.id == handle.id).values(exec_batch_id=_BATCH))
    await session.commit()
    _SEEDED[handle.id] = name
    return handle.id


async def _logs(session: AsyncSession, proposal_id: uuid.UUID) -> list[tuple[str, str, bool]]:
    session.expire_all()
    rows = await session.execute(
        select(ExecutionLog.status, ExecutionLog.operation, ExecutionLog.sha256_verified).where(ExecutionLog.proposal_id == proposal_id)
    )
    return sorted((row.status, row.operation, row.sha256_verified) for row in rows)


async def _in_progress_log(session: AsyncSession, proposal_id: uuid.UUID, *, status: str = "in_progress") -> uuid.UUID:
    log_id = uuid.uuid4()
    session.add(
        ExecutionLog(
            id=log_id,
            proposal_id=proposal_id,
            operation="move",
            source_path="/music/in/a.mp3",
            destination_path="performances/Example/Renamed a.mp3",
            sha256_verified=False,
            status=status,
            error_message="verify: sha256 mismatch" if status == "failed" else None,
        )
    )
    await session.commit()
    return log_id


async def _expire_at(session: AsyncSession, key: str) -> int | None:
    return (await session.execute(text("SELECT expire_at FROM saq_jobs WHERE key = :key"), {"key": key})).scalar_one()


@pytest.fixture
async def agent_id(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> str:
    await create_saq_jobs(session)
    return seed_test_agent[0].id


@pytest.mark.parametrize("sha", ["0" * 64, None], ids=["hash-known", "hash-unknown"])
async def test_an_in_progress_row_becomes_completed_and_reads_as_recovered(session: AsyncSession, agent_id: str, sha: str | None) -> None:
    """Condition 2: the row is the attempt's own, now COMPLETED, labelled as recovered; ``sha256_verified`` only when it was."""
    proposal_id = await _executing(session, agent_id)
    log_id = await _in_progress_log(session, proposal_id)
    await _job(session, agent_id, _blob([_item(proposal_id, sha=sha)], {f"moved:{proposal_id}": "1", f"log_id:{proposal_id}": str(log_id)}))

    assert await harvest_commit_flags(session) == 1

    assert await _logs(session, proposal_id) == [("completed", RECOVERED_MOVE_OPERATION, sha is not None)]
    row = (await session.execute(select(ExecutionLog).where(ExecutionLog.id == log_id))).scalar_one()
    assert row.error_message is None, "a recovered row is not an error"


async def test_a_missing_row_is_inserted_with_the_jobs_own_log_id(session: AsyncSession, agent_id: str) -> None:
    """The agent's start-log POST was lost too: the row is created under the id the job meant to use."""
    proposal_id = await _executing(session, agent_id)
    log_id = uuid.uuid4()
    await _job(session, agent_id, _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1", f"log_id:{proposal_id}": str(log_id)}))

    assert await harvest_commit_flags(session) == 1

    row = (await session.execute(select(ExecutionLog).where(ExecutionLog.id == log_id))).scalar_one()
    assert (row.status, row.operation, row.source_path, row.destination_path) == (
        "completed",
        RECOVERED_MOVE_OPERATION,
        f"/music/in/{_SEEDED[proposal_id]}.mp3",
        f"performances/Example/Renamed {_SEEDED[proposal_id]}.mp3",
    )


async def test_a_job_without_a_log_id_still_gets_one_stable_row(session: AsyncSession, agent_id: str) -> None:
    proposal_id = await _executing(session, agent_id)
    await _job(session, agent_id, _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1"}))

    assert await harvest_commit_flags(session) == 1
    assert await harvest_commit_flags(session) == 0, "idempotent: the second pass finds the row it wrote"
    assert await _logs(session, proposal_id) == [("completed", RECOVERED_MOVE_OPERATION, True)]


async def test_a_flag_beside_a_failed_row_adds_one_recovered_row_and_keeps_the_failure_as_history(session: AsyncSession, agent_id: str) -> None:
    """Condition 3: the committed move wins; the FAILED row stays; a repeat adds nothing."""
    proposal_id = await _executing(session, agent_id)
    log_id = await _in_progress_log(session, proposal_id, status="failed")
    await _job(session, agent_id, _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1", f"log_id:{proposal_id}": str(log_id)}))

    assert await harvest_commit_flags(session) == 1
    assert await harvest_commit_flags(session) == 0
    assert await _logs(session, proposal_id) == [("completed", RECOVERED_MOVE_OPERATION, True), ("failed", "move", False)]


async def test_a_completed_row_and_a_terminal_proposal_are_left_alone(session: AsyncSession, agent_id: str) -> None:
    done = await _executing(session, agent_id)
    done_log = await _in_progress_log(session, done)
    await session.execute(update(ExecutionLog).where(ExecutionLog.id == done_log).values(status=ExecutionStatus.COMPLETED.value))
    reported = await _executing(session, agent_id)
    await session.execute(update(RenameProposal).where(RenameProposal.id == reported).values(status=ProposalStatus.EXECUTED.value))
    await session.commit()
    meta = {f"moved:{done}": "1", f"log_id:{done}": str(done_log), f"moved:{reported}": "1"}
    await _job(session, agent_id, _blob([_item(done), _item(reported)], meta))

    assert await harvest_commit_flags(session) == 0
    assert await _logs(session, done) == [("completed", "move", False)]
    assert await _logs(session, reported) == [], "its report landed: that report is the record"


@pytest.mark.parametrize("status", ["queued", "active", "new"])
async def test_an_unfinished_job_is_never_touched(session: AsyncSession, agent_id: str, status: str) -> None:
    """Condition 1: a queued, active or retrying job may still report for itself."""
    proposal_id = await _executing(session, agent_id)
    key = await _job(session, agent_id, _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1", "ttl_before_pin": "3600"}), status=status)

    assert await harvest_commit_flags(session) == 0
    assert await _logs(session, proposal_id) == []
    assert await _expire_at(session, key) is None


async def test_jobs_on_other_queues_and_other_functions_are_ignored(session: AsyncSession, agent_id: str) -> None:
    proposal_id = await _executing(session, agent_id)
    meta = {f"moved:{proposal_id}": "1"}
    await _job(session, agent_id, _blob([_item(proposal_id)], meta), queue="phaze-agent-someone-else-meta")
    await _job(session, agent_id, _blob([_item(proposal_id)], meta, function="process_file"))

    assert await harvest_commit_flags(session) == 0
    assert await _logs(session, proposal_id) == []


async def test_an_unreadable_job_is_skipped_and_the_others_are_harvested(session: AsyncSession, agent_id: str) -> None:
    """Condition 6: one bad row is logged and skipped; it neither stops the pass nor rolls back the good rows."""
    good = await _executing(session, agent_id)
    other = await _executing(session, agent_id)
    await _job(session, agent_id, _blob([_item(good)], {f"moved:{good}": "1"}))
    await _job(session, agent_id, _blob([], {f"moved:{other}": "1"}))  # flags a proposal it does not carry
    queue = f"phaze-agent-{agent_id}-meta"
    await session.execute(
        text("INSERT INTO saq_jobs (key, job, queue, status) VALUES (:key, :job, :queue, 'failed')"),
        {"key": f"saq:job:{queue}:garbage", "job": b'{"meta": {"moved:x"', "queue": queue},
    )
    await session.commit()

    assert await harvest_commit_flags(session) == 1
    assert await _logs(session, good) == [("completed", RECOVERED_MOVE_OPERATION, True)]
    assert await _logs(session, other) == []


async def test_an_unreadable_saq_jobs_harvests_nothing_and_does_not_raise(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """Condition 3 of the second approval: a missing broker table never blocks the reconciler's releases."""
    await _executing(session, seed_test_agent[0].id)
    await session.execute(text("DROP TABLE IF EXISTS saq_jobs"))
    await session.commit()
    assert await harvest_commit_flags(session) == 0
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1, "the session is still usable"


async def test_a_pinned_finished_job_is_unpinned_once_harvested(session: AsyncSession, agent_id: str) -> None:
    """Condition 4: a job whose ttl restore failed is left pinned; the harvest gives SAQ its expiry back, from now."""
    proposal_id = await _executing(session, agent_id)
    key = await _job(session, agent_id, _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1", "ttl_before_pin": "3600"}), status="complete")
    now = (await session.execute(text("SELECT EXTRACT(EPOCH FROM NOW())::bigint"))).scalar_one()

    await harvest_commit_flags(session)

    expire_at = await _expire_at(session, key)
    assert expire_at is not None
    assert now + 3600 - 5 <= expire_at <= now + 3600 + 5


async def test_a_pin_with_a_negative_ttl_expires_at_once_and_an_unpinned_job_keeps_its_expiry(session: AsyncSession, agent_id: str) -> None:
    proposal_id = await _executing(session, agent_id)
    deleted_at_once = await _job(session, agent_id, _blob([_item(proposal_id)], {f"moved:{proposal_id}": "1", "ttl_before_pin": "-1"}))
    other = await _executing(session, agent_id)
    old_agent = await _job(session, agent_id, _blob([_item(other)], {f"moved:{other}": "1"}), expire_at=4_000_000_000)
    now = (await session.execute(text("SELECT EXTRACT(EPOCH FROM NOW())::bigint"))).scalar_one()

    assert await harvest_commit_flags(session) == 2

    assert (await _expire_at(session, deleted_at_once) or 0) <= now + 5
    assert await _expire_at(session, old_agent) == 4_000_000_000, "condition 7: an agent without the pin is harvested, expiry untouched"
    assert await _logs(session, other) == [("completed", RECOVERED_MOVE_OPERATION, True)]


async def test_record_commit_flags_ignores_a_blob_without_meta(session: AsyncSession, agent_id: str) -> None:
    assert await record_commit_flags(session, "k", f"phaze-agent-{agent_id}-meta", {"function": "execute_approved_batch"}) == 0
    assert agent_id


def test_the_harvested_queue_names_are_the_ones_the_router_enqueues_to() -> None:
    """``execute_queue_names`` mirrors ``AgentTaskRouter._queue_for``; a rename there must fail here."""
    router = AgentTaskRouter(
        queue_url="postgresql://unused/phaze_test", cache_redis_url=os.environ.get("PHAZE_REDIS_URL", "redis://localhost:6380/0")
    )
    lane = execution_evidence.lane_for_task(execution_evidence.EXECUTE_TASK)
    names = execution_evidence.execute_queue_names(["a1"])
    assert names == [router._queue_for("a1", lane).name, router._queue_for("a1", "").name]


async def test_a_job_without_a_proposal_list_is_skipped_and_a_locked_job_is_left_to_its_holder(
    session: AsyncSession, agent_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blob whose ``kwargs`` carry no proposal list cannot vouch for a flag; a row another harvest holds is not waited on."""
    proposal_id = await _executing(session, agent_id)
    no_list = _blob([], {f"moved:{proposal_id}": "1"})
    no_list["kwargs"] = {"proposals": "not-a-list"}
    await _job(session, agent_id, no_list)
    assert await harvest_commit_flags(session) == 0
    assert await _logs(session, proposal_id) == []

    real_execute = session.execute

    async def _locked(statement: Any, params: Any = None, **kwargs: Any) -> Any:
        if statement is execution_evidence._LOCK_SQL:
            return await real_execute(text("SELECT 1 WHERE false"))
        return await real_execute(statement, params, **kwargs)

    monkeypatch.setattr(session, "execute", _locked)
    assert await execution_evidence._harvest_one(session, "any-key") == 0


async def test_with_nothing_executing_the_broker_table_is_not_read_and_the_next_execute_unpins(session: AsyncSession, agent_id: str) -> None:
    """The cost gate: no EXECUTING proposal, no ``saq_jobs`` read. A row left pinned by a lost ttl restore waits for the next Execute."""
    reported = await _executing(session, agent_id)
    await session.execute(update(RenameProposal).where(RenameProposal.id == reported).values(status=ProposalStatus.EXECUTED.value))
    await session.commit()
    key = await _job(session, agent_id, _blob([_item(reported)], {f"moved:{reported}": "1", "ttl_before_pin": "3600"}), status="complete")
    statements: list[str] = []
    real_execute = session.execute

    async def _spy(statement: Any, params: Any = None, **kwargs: Any) -> Any:
        statements.append(str(statement))
        return await real_execute(statement, params, **kwargs)

    session.execute = _spy  # type: ignore[method-assign]
    try:
        assert await harvest_commit_flags(session) == 0
    finally:
        del session.execute
    assert not [sql for sql in statements if "saq_jobs" in sql]
    assert await _expire_at(session, key) is None

    await _executing(session, agent_id)  # the next Execute claims a row
    assert await harvest_commit_flags(session) == 0, "nothing to record: the flagged proposal's report landed"
    assert await _expire_at(session, key) is not None, "but the leftover pin is released"


@pytest.mark.parametrize("mismatch", ["other_agents_queue", "other_batch", "other_source", "other_destination", "released"])
async def test_a_flag_that_is_not_this_jobs_to_give_is_skipped(
    session: AsyncSession, agent_id: str, seed_test_agent: tuple[Agent, str], mismatch: str
) -> None:
    """The blob is written by an agent: it vouches only for its own agent's file, in its own batch, at the paths it was given."""
    proposal_id = await _executing(session, agent_id)
    item = _item(proposal_id)
    queue = None
    batch_id = None
    if mismatch == "other_agents_queue":
        from phaze.models.agent import Agent

        session.add(Agent(id="another-agent", name="another-agent", scan_roots=["/music"]))
        await session.commit()
        queue = "phaze-agent-another-agent-meta"
    elif mismatch == "other_batch":
        batch_id = uuid.uuid4()
    elif mismatch == "other_source":
        item["source_path"] = "/music/in/some-other-file.mp3"
    elif mismatch == "other_destination":
        item["proposed_filename"] = "Somewhere else.mp3"
    else:
        await session.execute(
            update(RenameProposal).where(RenameProposal.id == proposal_id).values(status=ProposalStatus.APPROVED.value, exec_batch_id=None)
        )
        await session.commit()
    await _job(session, agent_id, _blob([item], {f"moved:{proposal_id}": "1"}, batch_id=batch_id), queue=queue)

    assert await harvest_commit_flags(session) == 0
    assert await _logs(session, proposal_id) == []


async def test_a_log_id_naming_another_proposals_row_rejects_the_job(session: AsyncSession, agent_id: str) -> None:
    """A forged ``log_id`` cannot flip another proposal's open audit row to COMPLETED."""
    victim = await _executing(session, agent_id)
    victim_log = await _in_progress_log(session, victim)
    flagged = await _executing(session, agent_id)
    await _job(session, agent_id, _blob([_item(flagged)], {f"moved:{flagged}": "1", f"log_id:{flagged}": str(victim_log)}))

    assert await harvest_commit_flags(session) == 0
    assert await _logs(session, victim) == [("in_progress", "move", False)]
    assert await _logs(session, flagged) == []
