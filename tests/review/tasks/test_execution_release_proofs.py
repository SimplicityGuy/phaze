# ruff: noqa: F811
"""A finished move keeps its proof when the file server dies on its last try (phaze-yflu8.4, the check of phaze-7c4gr).

F1: a job that is ACTIVE, stuck and out of tries is neither live nor an orphan, so the reconciler releases its rows;
the cron harvest reads only finished jobs, so its ``moved:`` flag was never recorded, and once the row left EXECUTING
the flag was refused for ever. The same loss happened when the job finished between the harvest and the release.
Now every release locks the batch's job rows, whatever their status, and records their flags in its own transaction.

F2: a retry that proved the move from this job's own intent hash (the first try's rename committed, its flag write
was lost) wrote no flag and left the ttl unpinned. It now writes both.

The real task moves real files under ``tmp_path``, the real ``PhazeAgentClient`` talks to the real controller routes,
and the release is the real reconciler, as in ``test_execution_lost_report_recovery`` (whose helpers these reuse).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
import uuid

import pytest
from sqlalchemy import text

from phaze.models.proposal import ProposalStatus
from phaze.schemas.agent_proposals import RECOVERED_MOVE_OPERATION
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload
from phaze.services import execution_cancel
from phaze.services.execution_evidence import harvest_commit_flags
from phaze.services.proposal_review_again import last_failure_text
from phaze.tasks import execution
from tests._saq_jobs_seed import seed_job
from tests.review.tasks._execution_contract_scenarios import _make_job_mock
from tests.review.tasks.test_execution_claim_check import _cleanup, _start_counters, valkey  # noqa: F401
from tests.review.tasks.test_execution_lost_report_recovery import (
    _claim,
    _files,
    _first_dies_unreported,
    _logs,
    _lose_reports,
    _NoHash,
    _primitives,
    _proposals,
    _redispatch,
    _run,
    _world,
)


if TYPE_CHECKING:
    from pathlib import Path

    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


def _blob(payload: ExecuteApprovedBatchPayload, job: Any, **fields: Any) -> dict[str, Any]:
    return {"function": "execute_approved_batch", "kwargs": payload.model_dump(mode="json"), "meta": dict(job.meta), "ttl": 0, **fields}


# The worker host died on the job's 4th and last try: the row is still ``active``, its heartbeat long stale.
_STUCK_LAST_TRY = {"timeout": 0, "heartbeat": 1800, "started": 1, "touched": 1, "attempts": 4, "retries": 4}


async def _age(session: AsyncSession, batch_id: uuid.UUID) -> None:
    await session.execute(text("UPDATE proposals SET updated_at = now() - interval '1 hour' WHERE exec_batch_id = :b"), {"b": batch_id})
    await session.commit()


async def _set_status(session: AsyncSession, key: str, status: str) -> None:
    await session.execute(text("UPDATE saq_jobs SET status = :s WHERE key = :k"), {"s": status, "k": key})
    await session.commit()


@pytest.mark.parametrize("fs", ["same_fs", "cross_fs"])
@pytest.mark.parametrize("when", ["dies_on_its_last_try", "finishes_after_the_cron_harvest"])
async def test_a_move_whose_job_dies_on_its_last_try_ends_executed_at_its_real_path(
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
    fs: str,
    when: str,
) -> None:
    """F1, both repros. They fail on phaze-7c4gr's code with "phaze has no record that this proposal moved it there".

    ``dies_on_its_last_try``: the job stays ``active`` and stuck with no tries left, so it is not live and not an
    orphan, and no cron pass ever reads it. ``finishes_after_the_cron_harvest``: the job finishes the moment after the
    cron pass ran, before the release.
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    first, payload, job, primitives = await _first_dies_unreported(session, valkey, token, agent_id, monkeypatch, fs, "outage")
    key = f"execute_approved_batch:{uuid.uuid4()}"
    await seed_job(session, f"phaze-agent-{agent_id}-meta", key=key, status="active", blob=_blob(payload, job, **_STUCK_LAST_TRY))
    await session.commit()
    await _age(session, payload.batch_id)
    if when == "finishes_after_the_cron_harvest":
        real = execution_cancel.harvest_commit_flags

        async def _harvest_then_the_job_finishes(s: AsyncSession) -> int:
            written = await real(s)
            await _set_status(s, key, "aborted")
            return written

        monkeypatch.setattr(execution_cancel, "harvest_commit_flags", _harvest_then_the_job_finishes)

    totals = await execution_cancel.reconcile_stranded_batches(session, _NoHash())  # type: ignore[arg-type]

    assert totals["released"] == 3
    assert await _logs(session, first) == [("completed", RECOVERED_MOVE_OPERATION)], "the flag was recorded with the release"
    await _set_status(session, key, "aborted")  # the agent comes back and its sweep ends the job
    assert await harvest_commit_flags(session) == 0
    result, _ = await _redispatch(session, valkey, token, agent_id, primitives)
    assert result["status"] == "completed", result
    rows = await _proposals(session)
    assert {row.status for row in rows.values()} == {ProposalStatus.EXECUTED.value}
    files = {f.id: f.current_path for f in await _files(session)}
    assert files[seeded[first].file_id] == str(tmp_path / "Clean" / f"clean_{seeded[first].letter}.mp3")


async def test_a_retry_that_proves_the_move_from_its_intent_writes_the_flag_and_pins_the_ttl(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """F2: try 1 moves the file and its flag write fails; try 2 finds the move by its intent hash with the controller down.

    Try 2 writes the flag and pins the ttl, so the release records it and the next Execute ends EXECUTED.
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    batch_id, items = await _claim(session, agent_id)
    first = items[0].proposal_id
    payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items)
    primitives = _primitives(monkeypatch, "same_fs")
    job = _make_job_mock()
    job.ttl = 3600

    async def _broker_loses_the_flag_write(**kwargs: Any) -> None:
        meta = kwargs.get("meta")
        if meta and any(k.startswith("moved:") for k in meta):
            raise RuntimeError("broker write lost")
        if meta is not None:
            job.meta = dict(meta)
        if "ttl" in kwargs:
            job.ttl = kwargs["ttl"]

    real_update = job.update
    job.update = _broker_loses_the_flag_write
    key = await _start_counters(valkey, batch_id, agent_id, total=3)
    try:
        with pytest.raises(execution.ExecCommittedReportError):
            await _run(session, valkey, token, payload, job, primitives)
        assert f"moved:{first}" not in job.meta
        assert f"move_intent_hash:{first}" in job.meta
        assert (tmp_path / "Clean" / f"clean_{seeded[first].letter}.mp3").exists(), "try 1's rename committed"
        job.update = real_update  # the broker is back; the controller is not
        restore = _lose_reports(first, "outage")
        try:
            with pytest.raises(execution.ExecCommittedReportError):
                await _run(session, valkey, token, payload, job, primitives)
        finally:
            restore()
    finally:
        await _cleanup(valkey, key, job)

    assert job.meta[f"moved:{first}"] == "1"
    assert (job.ttl, job.meta["ttl_before_pin"]) == (0, "3600")
    await seed_job(session, f"phaze-agent-{agent_id}-meta", key=f"execute_approved_batch:{uuid.uuid4()}", status="failed", blob=_blob(payload, job))
    await session.commit()
    await _age(session, batch_id)
    assert (await execution_cancel.reconcile_stranded_batches(session, _NoHash()))["released"] == 3  # type: ignore[arg-type]
    result, _ = await _redispatch(session, valkey, token, agent_id, primitives)
    assert result["status"] == "completed", result
    assert (await _proposals(session))[first].status == ProposalStatus.EXECUTED.value


async def test_a_replay_proven_only_by_a_legacy_commit_marker_writes_no_flag(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """Dispatcher check (c), the case that tells the rule apart from "any replay": no intent hash of ours, only a marker.

    A pre-intent attempt's commit marker sits beside the published copy and the source is gone. The engine still
    adopts that move (its long-standing legacy replay) and the job reports it itself, but it is not proven by this
    job's own intent hash, so it writes no ``moved:`` flag. Writing one on any replay would turn this test red.
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    batch_id, items = await _claim(session, agent_id)
    first = items[0].proposal_id
    letter = seeded[first].letter
    src, dst = tmp_path / "incoming" / f"messy_{letter}.mp3", tmp_path / "Clean" / f"clean_{letter}.mp3"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
    src.unlink()
    primitives = _primitives(monkeypatch, "same_fs")
    primitives.committed_copy_marker_path(dst, first).write_bytes(b"")
    job = _make_job_mock()
    job.ttl = 3600
    key = await _start_counters(valkey, batch_id, agent_id, total=3)
    try:
        result = await _run(
            session, valkey, token, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), job, primitives
        )
    finally:
        await _cleanup(valkey, key, job)

    assert result["status"] == "completed", result
    assert (await _proposals(session))[first].status == ProposalStatus.EXECUTED.value
    assert f"moved:{first}" not in job.meta
    assert job.ttl == 3600, "nothing pinned"


@pytest.mark.parametrize("source", ["gone", "still_there"])
async def test_the_same_bytes_put_at_the_destination_by_someone_else_write_no_flag(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis, source: str
) -> None:
    """Dispatcher check (c): only this job's own intent hash, compared by the engine, makes a replay a proof.

    No intent of ours, and a file with the same bytes at the destination: ``gone`` -- the source is missing too, so
    the job ends FAILED naming the destination; ``still_there`` -- the engine refuses to overwrite. Neither flags.
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    batch_id, items = await _claim(session, agent_id)
    first = items[0].proposal_id
    letter = seeded[first].letter
    src, dst = tmp_path / "incoming" / f"messy_{letter}.mp3", tmp_path / "Clean" / f"clean_{letter}.mp3"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
    if source == "gone":
        src.unlink()
    job = _make_job_mock()
    job.ttl = 3600
    key = await _start_counters(valkey, batch_id, agent_id, total=3)
    try:
        await _run(
            session,
            valkey,
            token,
            ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items),
            job,
            _primitives(monkeypatch, "same_fs"),
        )
    finally:
        await _cleanup(valkey, key, job)

    assert f"moved:{first}" not in job.meta
    row = (await _proposals(session))[first]
    assert row.status == ProposalStatus.FAILED.value
    assert str(dst) in (last_failure_text(row) or "")
