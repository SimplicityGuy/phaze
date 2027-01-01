# ruff: noqa: F811
"""A move that finished but whose reports were lost ends EXECUTED at its real destination (phaze-7c4gr, review R1 F1).

The finding: a batch's job moved a file and lost its report; the batch was released; the next Execute ran a fresh
job with no memory, found the source gone, and ended the row FAILED with ``files.current_path`` naming a path that
no longer existed. A later scan then added a second row for the moved file.

ADR-0012 (verification fidelity and operator attribution) rule 3: the artifact is the row state after recovery,
and its consumer is the move. So the REAL dispatch claim builds both jobs, the REAL ``PhazeAgentClient`` talks over
ASGI to the REAL controller routes (claim, execution log, proposal state, batch progress on a real Valkey, file
upsert for the rescan), the REAL task moves real files under ``tmp_path`` (same- and cross-filesystem), and the
release is the real reconciler, whose first step is the real harvest of the dead job's ``saq_jobs`` row.

Equal bytes alone never adopt a move: the cases with another file at the destination end FAILED and leave that
file's row as it was.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select, text, update

from phaze.database import get_session
from phaze.enums.execution import ExecutionStatus
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.scan_batch import ScanBatch, ScanStatus
from phaze.routers import agent_exec_batches, agent_execution, agent_files, agent_proposals
from phaze.schemas.agent_proposals import MISSING_SOURCE_PHRASE, RECOVERED_MOVE_OPERATION
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload
from phaze.services.agent_client import AgentApiServerError, PhazeAgentClient
from phaze.services.execution_cancel import reconcile_stranded_batches
from phaze.services.execution_dispatch import claim_approved_proposals
from phaze.services.proposal_review_again import last_failure_text
from phaze.tasks import execution
from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives
from tests._saq_jobs_seed import create_saq_jobs, seed_job
from tests.review.tasks._execution_contract_scenarios import _make_job_mock, _patch_settings
from tests.review.tasks.test_execution_claim_check import _cleanup, _seed_three_approved, _start_counters, valkey  # noqa: F401


if TYPE_CHECKING:
    from pathlib import Path

    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


class _WorkerKilled(BaseException):
    """The worker died here: no ``except Exception`` in the task sees it, so nothing after this point runs."""


def _app(session: AsyncSession, redis: redis_async.Redis) -> FastAPI:
    app = FastAPI()
    for router in (agent_execution.router, agent_proposals.router, agent_exec_batches.router, agent_files.router):
        app.include_router(router)
    app.dependency_overrides[get_session] = lambda: session
    app.state.redis = redis
    return app


async def _run(
    session: AsyncSession, redis: redis_async.Redis, token: str, payload: ExecuteApprovedBatchPayload, job: Any, primitives: LocalFilesystemPrimitives
) -> dict[str, Any]:
    async with AsyncClient(
        transport=ASGITransport(app=_app(session, redis)), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
    ) as http:
        api = PhazeAgentClient(base_url="http://test", token=token, _client=http)
        return await execution.execute_approved_batch(
            {"api_client": api, "job": job, "filesystem_primitives": primitives}, **payload.model_dump(mode="json")
        )


async def _rescan(session: AsyncSession, redis: redis_async.Redis, token: str, path: str, data: bytes) -> None:
    """What the next scan posts for the file now at ``path``: the real upsert route."""
    record = {
        "sha256_hash": hashlib.sha256(data).hexdigest(),
        "original_path": path,
        "original_filename": path.rsplit("/", 1)[-1],
        "current_path": path,
        "file_type": "mp3",
        "file_size": len(data),
    }
    async with AsyncClient(
        transport=ASGITransport(app=_app(session, redis)), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
    ) as http:
        response = await http.post("/api/internal/agent/files", json={"files": [record]})
    assert response.status_code == 200, response.text


def _primitives(monkeypatch: pytest.MonkeyPatch, fs: str) -> LocalFilesystemPrimitives:
    primitives = LocalFilesystemPrimitives()
    if fs == "cross_fs":
        monkeypatch.setattr(primitives, "same_filesystem", lambda _src, _dst: False)
    return primitives


async def _world(session: AsyncSession, agent: Agent, root: Path, monkeypatch: pytest.MonkeyPatch) -> dict[uuid.UUID, SimpleNamespace]:
    """Three approved proposals; returns plain handles (``letter``, ``file_id``) that never expire under a later commit."""
    _patch_settings(monkeypatch, [str(root)])
    monkeypatch.setattr(agent_files, "request_association", AsyncMock())
    session.add(ScanBatch(agent_id=agent.id, scan_path="<watcher>", status=ScanStatus.LIVE.value, total_files=0, processed_files=0))
    await create_saq_jobs(session)
    seeded = await _seed_three_approved(session, agent.id, root)
    return {p.id: SimpleNamespace(id=p.id, file_id=p.file_id, letter=p.proposed_filename.removeprefix("clean_").removesuffix(".mp3")) for p in seeded}


async def _claim(session: AsyncSession, agent_id: str) -> tuple[uuid.UUID, list[Any]]:
    batch_id = uuid.uuid4()
    groups = await claim_approved_proposals(session, batch_id)
    await session.commit()
    return batch_id, groups[agent_id]


def _lose_reports(first: uuid.UUID, how: str) -> Any:
    """After ``first``'s move commits, its reports are lost: only the proposal report (``report``), or every one (``outage``)."""
    real_log, real_state = PhazeAgentClient.patch_execution_log, PhazeAgentClient.patch_proposal_state
    down: list[bool] = []

    async def _patch_log(self: PhazeAgentClient, log_id: uuid.UUID, patch: Any) -> Any:
        if how == "outage" and patch.status == ExecutionStatus.COMPLETED and not down:
            down.append(True)  # the controller goes away right after this file's move committed
        if down:
            raise AgentApiServerError("PATCH /execution-log -> connection refused")
        return await real_log(self, log_id, patch)

    async def _patch_state(self: PhazeAgentClient, proposal_id: uuid.UUID, patch: Any) -> Any:
        if down:
            raise AgentApiServerError("PATCH /proposals/state -> connection refused")
        if proposal_id == first and how == "report":
            raise _WorkerKilled
        return await real_state(self, proposal_id, patch)

    PhazeAgentClient.patch_execution_log = _patch_log  # type: ignore[method-assign]
    PhazeAgentClient.patch_proposal_state = _patch_state  # type: ignore[method-assign]

    def _restore() -> None:  # the controller is back
        PhazeAgentClient.patch_execution_log = real_log  # type: ignore[method-assign]
        PhazeAgentClient.patch_proposal_state = real_state  # type: ignore[method-assign]

    return _restore


async def _dead_job_row(session: AsyncSession, agent_id: str, payload: ExecuteApprovedBatchPayload, job: Any, *, status: str = "failed") -> None:
    """The dead job's ``saq_jobs`` row as SAQ leaves it once its retries are used up: its blob keeps the job's metadata."""
    blob = {"function": "execute_approved_batch", "kwargs": payload.model_dump(mode="json"), "meta": dict(job.meta), "ttl": job.ttl}
    await seed_job(session, f"phaze-agent-{agent_id}-meta", key=f"execute_approved_batch:{uuid.uuid4()}", status=status, blob=blob)
    await session.commit()


async def _release(session: AsyncSession, batch_id: uuid.UUID) -> None:
    await session.execute(
        update(RenameProposal).where(RenameProposal.exec_batch_id == batch_id).values(updated_at=func.now() - text("interval '1 hour'"))
    )
    await session.commit()
    totals = await reconcile_stranded_batches(session, _NoHash())  # type: ignore[arg-type]
    assert totals["released"] == 3


class _NoHash:
    """The batch's ``exec:`` hash has expired (its 24 h TTL), which is all the reconciler asks of Redis here."""

    async def hget(self, _key: str, _field: str) -> None:
        return None

    async def exists(self, _key: str) -> int:
        return 0


async def _first_dies_unreported(
    session: AsyncSession, redis: redis_async.Redis, token: str, agent_id: str, monkeypatch: pytest.MonkeyPatch, fs: str, how: str
) -> tuple[uuid.UUID, ExecuteApprovedBatchPayload, Any, LocalFilesystemPrimitives]:
    """Batch 1: the first file moves on disk, then its reports are lost and the job dies. Returns (first, payload, job, primitives)."""
    batch_id, items = await _claim(session, agent_id)
    first = items[0].proposal_id
    payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items)
    primitives = _primitives(monkeypatch, fs)
    job = _make_job_mock()
    job.ttl = 3600  # worker_keep_result, as apply_project_job_defaults sets it
    restore = _lose_reports(first, how)
    key = await _start_counters(redis, batch_id, agent_id, total=3)
    try:
        expected = _WorkerKilled if how == "report" else execution.ExecCommittedReportError
        with pytest.raises(expected):
            await _run(session, redis, token, payload, job, primitives)
    finally:
        restore()
        await _cleanup(redis, key, job)
    return first, payload, job, primitives


async def _redispatch(
    session: AsyncSession, redis: redis_async.Redis, token: str, agent_id: str, primitives: LocalFilesystemPrimitives
) -> tuple[dict[str, Any], dict[str, str]]:
    batch_id, items = await _claim(session, agent_id)
    assert len(items) == 3
    key = await _start_counters(redis, batch_id, agent_id, total=3)
    job = _make_job_mock()
    try:
        result = await _run(
            session, redis, token, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), job, primitives
        )
        counters = await redis.hgetall(key)
    finally:
        await _cleanup(redis, key, job)
    return result, counters


async def _proposals(session: AsyncSession) -> dict[uuid.UUID, RenameProposal]:
    session.expire_all()
    return {row.id: row for row in (await session.execute(select(RenameProposal))).scalars()}


async def _files(session: AsyncSession) -> list[FileRecord]:
    session.expire_all()
    return list((await session.execute(select(FileRecord).order_by(FileRecord.current_path))).scalars())


async def _logs(session: AsyncSession, proposal_id: uuid.UUID) -> list[tuple[str, str]]:
    rows = (await session.execute(select(ExecutionLog.status, ExecutionLog.operation).where(ExecutionLog.proposal_id == proposal_id))).all()
    return sorted((row.status, row.operation) for row in rows)


@pytest.mark.parametrize("fs", ["same_fs", "cross_fs"])
@pytest.mark.parametrize("how", ["report", "outage"])
async def test_a_move_whose_reports_were_lost_ends_executed_at_its_real_destination(
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
    fs: str,
    how: str,
) -> None:
    """Acceptance 1 (replaces test_a_retried_move_whose_source_is_already_gone_ends_failed_visibly), plus the full outage.

    ``report``: only the proposal report is lost, so the agent's own audit row says COMPLETED (the round-1 repro).
    ``outage``: the controller is unreachable from right after the commit, so the audit row stays IN_PROGRESS and the
    only proof is the dead job's ``moved:`` flag, which the reconciler harvests from ``saq_jobs`` before it releases.
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    first, payload, job, primitives = await _first_dies_unreported(session, valkey, token, agent_id, monkeypatch, fs, how)
    letter = seeded[first].letter
    data = f"synthetic audio {letter}".encode()
    assert not (tmp_path / "incoming" / f"messy_{letter}.mp3").exists()
    assert (tmp_path / "Clean" / f"clean_{letter}.mp3").read_bytes() == data
    if how == "outage":
        assert job.ttl == 0, "the job holding an unreported committed move pinned its row"
        assert await _logs(session, first) == [("in_progress", "move")]
        await _dead_job_row(session, agent_id, payload, job)

    await _release(session, payload.batch_id)
    result, counters = await _redispatch(session, valkey, token, agent_id, primitives)

    assert result["status"] == "completed", result
    assert (counters["status"], counters["completed"], counters.get("failed", "0")) == ("complete", "3", "0")
    rows = await _proposals(session)
    assert {row.status for row in rows.values()} == {ProposalStatus.EXECUTED.value}
    files = await _files(session)
    moved = next(f for f in files if f.id == seeded[first].file_id)
    assert moved.current_path.endswith(f"/Clean/clean_{letter}.mp3")
    assert (tmp_path / "Clean" / f"clean_{letter}.mp3").read_bytes() == data
    # One COMPLETED audit row for the one move: the agent's own, or the controller's recovered copy of the flag.
    expected_logs = [("completed", "move")] if how == "report" else [("completed", RECOVERED_MOVE_OPERATION)]
    assert await _logs(session, first) == expected_logs
    assert sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()) == [
        "Clean/clean_a.mp3",
        "Clean/clean_b.mp3",
        "Clean/clean_c.mp3",
    ], "no source left, no commit marker or staging file left"

    await _rescan(session, valkey, token, moved.current_path, data)
    assert len(await _files(session)) == 3, "the rescan of the moved file updates its row and adds none"


@pytest.mark.parametrize("how", ["report", "outage"])
async def test_a_proven_move_is_still_adopted_after_its_emptied_source_folder_was_removed(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis, how: str
) -> None:
    """Independent check of phaze-d3m3b, F1 (its repro, kept): adoption needs the proof, never the source's folder.

    The move happened, its reports were lost, the batch was released, and then the folder the file came from was
    removed (with the two other sources in it). The next Execute adopts the proven move. The two files that had not
    moved fail, naming their destination, and do not say "the source is missing": their folder is not there, which is
    also what a mount that is down looks like.
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    first, payload, job, primitives = await _first_dies_unreported(session, valkey, token, agent_id, monkeypatch, "same_fs", how)
    letter = seeded[first].letter
    assert (tmp_path / "Clean" / f"clean_{letter}.mp3").is_file(), "the first file moved on disk"
    if how == "outage":
        await _dead_job_row(session, agent_id, payload, job)
    await _release(session, payload.batch_id)
    shutil.rmtree(tmp_path / "incoming")

    await _redispatch(session, valkey, token, agent_id, primitives)

    rows = await _proposals(session)
    assert rows[first].status == ProposalStatus.EXECUTED.value, last_failure_text(rows[first])
    assert last_failure_text(rows[first]) is None
    for proposal_id, row in rows.items():
        if proposal_id == first:
            continue
        failure = last_failure_text(row) or ""
        assert row.status == ProposalStatus.FAILED.value, failure
        assert f"clean_{seeded[proposal_id].letter}.mp3" in failure, f"the destination is named: {failure}"
        assert MISSING_SOURCE_PHRASE not in failure, failure


@pytest.mark.parametrize("fs", ["same_fs", "cross_fs"])
async def test_a_rescan_row_at_the_destination_before_recovery_is_retired_when_the_move_is_proven(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis, fs: str
) -> None:
    """The finding's second half: a scan that ran before recovery added a row for the moved file; with proof, one row is left."""
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    first, payload, job, primitives = await _first_dies_unreported(session, valkey, token, agent_id, monkeypatch, fs, "outage")
    letter = seeded[first].letter
    data = f"synthetic audio {letter}".encode()
    destination = next(p for p in (tmp_path / "Clean").iterdir())
    await _rescan(session, valkey, token, str(destination), data)
    assert len(await _files(session)) == 4, "the duplicate the finding saw"
    await _dead_job_row(session, agent_id, payload, job)

    await _release(session, payload.batch_id)
    result, _ = await _redispatch(session, valkey, token, agent_id, primitives)

    assert result["status"] == "completed", result
    files = await _files(session)
    assert len(files) == 3, "the scan's row for the moved file is retired; the moved row keeps its history"
    assert next(f for f in files if f.id == seeded[first].file_id).current_path == str(destination)


@pytest.mark.parametrize("proof", ["no_log", "in_progress_only"])
async def test_another_file_with_the_same_bytes_at_the_destination_is_never_adopted_without_proof(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis, proof: str
) -> None:
    """Acceptance 2, and the outage with no surviving flag: FAILED naming the destination, the other file's row untouched.

    ``no_log``: the source vanished outside phaze and another copy of the same bytes, with its own row, sits at the
    destination. ``in_progress_only``: the outage case whose job row was swept before the controller returned (an
    agent without the pin): the audit row says only that an attempt started.
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    primitives = LocalFilesystemPrimitives()
    if proof == "no_log":
        target = next(iter(seeded.values()))
        letter = target.letter
        data = f"synthetic audio {letter}".encode()
        (tmp_path / "incoming" / f"messy_{letter}.mp3").unlink()
        destination = tmp_path / "Clean" / f"clean_{letter}.mp3"
        destination.parent.mkdir()
        destination.write_bytes(data)
        first = target.id
    else:
        first, payload, _job, primitives = await _first_dies_unreported(session, valkey, token, agent_id, monkeypatch, "same_fs", "outage")
        letter = seeded[first].letter
        data = f"synthetic audio {letter}".encode()
        destination = tmp_path / "Clean" / f"clean_{letter}.mp3"
        await _release(session, payload.batch_id)  # no saq_jobs row: nothing to harvest
    await _rescan(session, valkey, token, str(destination), data)
    other_before = (
        (
            await session.execute(
                select(FileRecord.id, FileRecord.current_path, FileRecord.original_path, FileRecord.sha256_hash).where(
                    FileRecord.current_path == str(destination)
                )
            )
        )
        .one()
        ._tuple()
    )

    result, counters = await _redispatch(session, valkey, token, agent_id, primitives)

    assert result["status"] == "completed_with_errors"
    assert (counters["completed"], counters["failed"]) == ("2", "1")
    row = (await _proposals(session))[first]
    assert row.status == ProposalStatus.FAILED.value
    assert str(destination) in (last_failure_text(row) or "")
    assert "no record that this proposal moved it there" in (last_failure_text(row) or "")
    files = {f.id: f for f in await _files(session)}
    other = files[other_before[0]]
    assert (other.id, other.current_path, other.original_path, other.sha256_hash) == other_before, "the other file's row is untouched"
    assert files[seeded[first].file_id].current_path.endswith(f"/incoming/messy_{letter}.mp3"), "no new path was reported"
    assert destination.read_bytes() == data, "nothing at the destination was touched"


async def test_a_missing_source_with_nothing_at_the_destination_fails_with_a_clear_reason(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """Acceptance 3: the source is gone and nothing is where it was going. FAILED at step copy, both paths in words."""
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    target = next(iter(seeded.values()))
    letter = target.letter
    (tmp_path / "incoming" / f"messy_{letter}.mp3").unlink()

    result, counters = await _redispatch(session, valkey, token, agent_id, LocalFilesystemPrimitives())

    assert result["error_count"] == 1
    assert (counters["failed"], counters.get("copied")) == ("1", "2"), "a failure at step copy implies no copy"
    row = (await _proposals(session))[target.id]
    assert row.status == ProposalStatus.FAILED.value
    assert last_failure_text(row) is not None
    assert (last_failure_text(row) or "").startswith("copy: the source is missing and nothing is at the destination ")
    assert (last_failure_text(row) or "").endswith(f"/Clean/clean_{letter}.mp3; nothing was moved.")
    assert await _logs(session, target.id) == [("failed", "move")]


async def test_a_flag_beside_a_failed_audit_row_still_proves_the_move(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """Dispatcher condition 3: a replay of the dead job recorded FAILED (its proposal report lost too); the commit flag wins.

    The FAILED row stays as history and a recovered COMPLETED row is added, so the move still has one COMPLETED row.
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    await _world(session, agent, tmp_path, monkeypatch)
    first, payload, job, primitives = await _first_dies_unreported(session, valkey, token, agent_id, monkeypatch, "same_fs", "outage")
    log_id = uuid.UUID(job.meta[f"log_id:{first}"])
    await session.execute(update(ExecutionLog).where(ExecutionLog.id == log_id).values(status="failed", error_message="verify: sha256 mismatch"))
    await session.commit()
    await _dead_job_row(session, agent_id, payload, job)

    await _release(session, payload.batch_id)
    result, _ = await _redispatch(session, valkey, token, agent_id, primitives)

    assert result["status"] == "completed"
    assert (await _proposals(session))[first].status == ProposalStatus.EXECUTED.value
    assert await _logs(session, first) == [("completed", RECOVERED_MOVE_OPERATION), ("failed", "move")]


async def test_an_agent_without_this_bead_ends_failed_as_before(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """Acceptance 6 and dispatcher point 4: a client from 5dd69b9c reads only the claim's status code.

    ``PhazeAgentClient.claim_execution_proposal`` at 5dd69b9c awaited ``self._request(...)`` and returned ``None``;
    ``_request`` calls ``response.raise_for_status()``, so the 200 with evidence is a plain yes to it. That body is
    pasted here verbatim and driven against the new controller: the job is not failed closed, and without the
    evidence the move is not adopted and the row ends FAILED, as it did at 5dd69b9c (whose task then failed at step
    verify on the missing source; the reason text here is this task's).
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    await _world(session, agent, tmp_path, monkeypatch)
    first, payload, _job, primitives = await _first_dies_unreported(session, valkey, token, agent_id, monkeypatch, "same_fs", "report")
    await _release(session, payload.batch_id)

    async def _claim_at_5dd69b9c(self: PhazeAgentClient, proposal_id: uuid.UUID, claim: Any) -> None:
        await self._request("POST", f"/api/internal/agent/proposals/{proposal_id}/claim", json=claim.model_dump(mode="json"))

    monkeypatch.setattr(PhazeAgentClient, "claim_execution_proposal", _claim_at_5dd69b9c)
    seen: list[int] = []
    real_request = PhazeAgentClient._request

    async def _spy(self: PhazeAgentClient, method: str, path: str, **kwargs: Any) -> Any:
        response = await real_request(self, method, path, **kwargs)
        if path.endswith("/claim"):
            seen.append(response.status_code)
        return response

    monkeypatch.setattr(PhazeAgentClient, "_request", _spy)
    result, _ = await _redispatch(session, valkey, token, agent_id, primitives)

    assert sorted(seen) == [200, 204, 204], "the controller offered the evidence; the old client took the 200 as a plain yes"
    assert result["error_count"] == 1, "no fail-closed job: the claim gave a verdict"
    row = (await _proposals(session))[first]
    assert row.status == ProposalStatus.FAILED.value, "without the evidence the move is not adopted, as before"
    assert not (last_failure_text(row) or "").startswith("claim:")


def test_the_seeded_dead_job_blob_is_the_shape_saq_stores(tmp_path: Path) -> None:
    """Guard on ``_dead_job_row``: SAQ's ``Job.to_dict`` keys the harvest reads are the ones seeded (saq 0.26.5)."""
    from saq.job import Job

    job = Job(function="execute_approved_batch", kwargs={"proposals": []}, meta={"moved:x": "1"}, ttl=0)
    stored = json.loads(json.dumps(job.to_dict()))
    assert {"function", "kwargs", "meta"} <= set(stored)
    assert stored["meta"] == {"moved:x": "1"}
    assert tmp_path.exists()


@pytest.mark.parametrize("restore", ["works", "fails"])
async def test_a_job_that_reports_every_move_gives_its_ttl_back_and_a_failed_restore_never_fails_it(
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
    restore: str,
) -> None:
    """Dispatcher condition 4: the pin lasts only while a committed move is unreported.

    ``works``: the ttl is back before SAQ finishes the job, so its row expires as before. ``fails``: the write is
    lost; the job still completes, and the row left pinned is released by the controller's harvest
    (tests/review/services/test_execution_evidence.py::test_a_pinned_finished_job_is_unpinned_once_harvested).
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    await _world(session, agent, tmp_path, monkeypatch)
    batch_id, items = await _claim(session, agent_id)
    job = _make_job_mock()
    job.ttl = 3600
    pins: list[object] = []
    apply = job.update.side_effect

    async def _update(**kwargs: object) -> None:
        if "ttl" in kwargs:
            pins.append(kwargs["ttl"])
            if restore == "fails" and kwargs["ttl"] != 0:
                raise ConnectionError("saq_jobs unreachable")
        await apply(**kwargs)

    job.update.side_effect = _update
    key = await _start_counters(valkey, batch_id, agent_id, total=3)
    try:
        result = await _run(
            session,
            valkey,
            token,
            ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items),
            job,
            LocalFilesystemPrimitives(),
        )
    finally:
        await _cleanup(valkey, key, job)

    assert result["status"] == "completed"
    assert pins == [0, 0, 0, 3600], "pinned with each commit flag, restored once at the end"
    assert job.meta["ttl_before_pin"] == "3600"
    assert job.ttl == (3600 if restore == "works" else 0)


@pytest.mark.parametrize("ttl", [0, None, True, "3600"])
def test_a_job_whose_ttl_is_already_forever_or_unreadable_is_not_pinned(ttl: object) -> None:
    job = _make_job_mock()
    job.ttl = ttl
    meta: dict[str, str] = {}
    assert execution._pin_ttl(job, meta) == {}
    assert meta == {}


async def test_restoring_a_job_that_was_never_pinned_writes_nothing() -> None:
    job = _make_job_mock()
    await execution._restore_ttl(job)
    job.update.assert_not_called()


async def test_a_proven_move_whose_destination_now_holds_other_bytes_is_not_adopted(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """The audit row proves this proposal moved a file there, but the file there now differs: FAILED at verify, nothing touched."""
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    first, payload, _job, primitives = await _first_dies_unreported(session, valkey, token, agent_id, monkeypatch, "same_fs", "report")
    destination = tmp_path / "Clean" / f"clean_{seeded[first].letter}.mp3"
    destination.write_bytes(b"something else entirely")
    await _release(session, payload.batch_id)

    result, _ = await _redispatch(session, valkey, token, agent_id, primitives)

    assert result["error_count"] == 1
    row = (await _proposals(session))[first]
    assert row.status == ProposalStatus.FAILED.value
    assert (last_failure_text(row) or "").startswith(
        f"verify: the source is missing and {destination} holds different content from this file (sha256 "
    )
    assert destination.read_bytes() == b"something else entirely"


def _adoptable(tmp_path: Path) -> tuple[ExecuteApprovedBatchPayload, Path]:
    from phaze.schemas.agent_tasks import ExecuteBatchProposalItem

    data = b"synthetic audio x"
    destination = tmp_path / "Clean" / "clean_x.mp3"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(data)
    item = ExecuteBatchProposalItem(
        proposal_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        source_path=str(tmp_path / "incoming" / "messy_x.mp3"),
        proposed_path="Clean",
        proposed_filename="clean_x.mp3",
        sha256_hash=hashlib.sha256(data).hexdigest(),
    )
    return ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="a", proposals=[item]), destination


def _api_with_prior_move(destination: Path) -> Any:
    from phaze.schemas.agent_proposals import PriorMove, ProposalClaimAnswer
    from tests.review.tasks._execution_contract_scenarios import _make_api_client_mock

    api = _make_api_client_mock()
    prior = PriorMove(execution_log_id=uuid.uuid4(), destination_path=f"Clean/{destination.name}", recovered=True)
    api.claim_execution_proposal = AsyncMock(return_value=ProposalClaimAnswer(prior_move=prior))
    return api


async def test_an_adoption_whose_report_is_lost_is_replayed_from_the_job_meta_without_a_second_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_settings(monkeypatch, [str(tmp_path)])
    payload, destination = _adoptable(tmp_path)
    api = _api_with_prior_move(destination)
    api.patch_proposal_state = AsyncMock(side_effect=[AgentApiServerError("down"), None])
    job = _make_job_mock()
    ctx = {"api_client": api, "job": job}

    with pytest.raises(execution.ExecCommittedReportError):
        await execution.execute_approved_batch(ctx, **payload.model_dump(mode="json"))
    proposal_id = payload.proposals[0].proposal_id
    assert job.meta[f"adopted:{proposal_id}"] == str(destination)

    result = await execution.execute_approved_batch(ctx, **payload.model_dump(mode="json"))

    assert (result["status"], result["error_count"]) == ("completed", 0)
    assert api.claim_execution_proposal.await_count == 1, "the replay reports the adoption; it does not claim again"
    patch = api.patch_proposal_state.await_args_list[-1].args[1]
    assert (patch.proposal_state, patch.file_state, patch.current_path) == ("executed", "moved", str(destination))
    api.post_execution_log.assert_not_called()
    assert destination.read_bytes() == b"synthetic audio x"


async def test_an_adoption_whose_meta_write_fails_raises_for_replay_and_reports_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_settings(monkeypatch, [str(tmp_path)])
    payload, destination = _adoptable(tmp_path)
    api = _api_with_prior_move(destination)
    job = _make_job_mock()
    apply = job.update.side_effect

    async def _update(**kwargs: Any) -> None:
        if any(name.startswith("adopted:") for name in kwargs.get("meta", {}) or {}):
            raise ConnectionError("saq_jobs unreachable")
        await apply(**kwargs)

    job.update.side_effect = _update

    with pytest.raises(execution.ExecOutcomePersistenceError):
        await execution.execute_approved_batch({"api_client": api, "job": job}, **payload.model_dump(mode="json"))
    api.patch_proposal_state.assert_not_called()


async def test_an_adoption_without_a_saq_job_still_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_settings(monkeypatch, [str(tmp_path)])
    payload, destination = _adoptable(tmp_path)
    api = _api_with_prior_move(destination)

    result = await execution.execute_approved_batch({"api_client": api}, **payload.model_dump(mode="json"))

    assert result["status"] == "completed"
    assert api.patch_proposal_state.await_args.args[1].current_path == str(destination)
