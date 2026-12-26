# ruff: noqa: F811
"""Cancel and recovery against the REAL execute task moving real files (phaze-o63kv, review R1 F3).

ADR-0012 (verification fidelity and operator attribution) rule 3: the artifact under test is the
row state cancel and the reconciler leave behind, and its real consumer is the move. So the REAL
dispatch claim builds the job, the REAL ``PhazeAgentClient`` talks over ASGI to the REAL controller
routes (claim, execution log, proposal state, batch progress on a real Valkey), the REAL task moves
real files under ``tmp_path``, and cancel / recovery are the real service functions. A batch "dies"
by a ``BaseException`` raised at a chosen step, which no handler in the task catches -- the same
shape as a worker killed mid-move: nothing after that step runs, nothing is reported.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select, text, update

from phaze.enums.execution import ExecutionStatus
from phaze.models.execution import ExecutionLog
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload
from phaze.services.agent_client import PhazeAgentClient
from phaze.services.execution_cancel import cancel_batch, reconcile_stranded_batches
from phaze.services.execution_dispatch import claim_approved_proposals
from phaze.tasks import execution, execution_filesystem
from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives
from tests._saq_jobs_seed import create_saq_jobs
from tests.review.tasks._execution_contract_scenarios import _make_job_mock, _patch_settings
from tests.review.tasks.test_execution_claim_check import _cleanup, _controller, _seed_three_approved, _start_counters, valkey  # noqa: F401


if TYPE_CHECKING:
    from pathlib import Path

    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


class _WorkerKilled(BaseException):
    """The worker died here: no ``except Exception`` in the task sees it, so nothing after this point runs."""


async def _claim(session: AsyncSession, agent_id: str) -> tuple[uuid.UUID, list[Any]]:
    batch_id = uuid.uuid4()
    groups = await claim_approved_proposals(session, batch_id)
    await session.commit()
    return batch_id, groups[agent_id]


async def _run(
    session: AsyncSession,
    valkey: redis_async.Redis,
    token: str,
    payload: ExecuteApprovedBatchPayload,
    job: Any,
    primitives: LocalFilesystemPrimitives | None = None,
) -> dict[str, Any]:
    async with AsyncClient(
        transport=ASGITransport(app=_controller(session, valkey)), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
    ) as http:
        api = PhazeAgentClient(base_url="http://test", token=token, _client=http)
        ctx: dict[str, Any] = {"api_client": api, "job": job}
        if primitives is not None:
            ctx["filesystem_primitives"] = primitives
        return await execution.execute_approved_batch(ctx, **payload.model_dump(mode="json"))


async def _rows(session: AsyncSession) -> dict[uuid.UUID, RenameProposal]:
    session.expire_all()
    return {row.id: row for row in (await session.execute(select(RenameProposal))).scalars()}


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*.mp3"))


_NO_BROKER = SimpleNamespace()  # cancel reads no job here: the seeded saq_jobs table is empty


@pytest.mark.parametrize("when", ["during_the_first_move", "after_the_first_report"])
async def test_cancel_lets_the_file_in_flight_finish_and_refuses_every_later_one(
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
    when: str,
) -> None:
    """Acceptance 2: a file moved (or moving) before cancel ends EXECUTED; the job's later items are not moved."""
    agent, token = seed_test_agent
    _patch_settings(monkeypatch, [str(tmp_path)])
    await _seed_three_approved(session, agent.id, tmp_path)
    await create_saq_jobs(session)
    batch_id, items = await _claim(session, agent.id)
    first, *later = (item.proposal_id for item in items)
    key = await _start_counters(valkey, batch_id, agent.id, total=3)
    outcomes: list[Any] = []

    async def _cancel() -> None:
        outcomes.append(await cancel_batch(session=session, redis_client=valkey, task_router=_NO_BROKER, batch_id=batch_id))  # type: ignore[arg-type]

    if when == "during_the_first_move":
        real_start_log = PhazeAgentClient.post_execution_log

        async def _start_log(self: PhazeAgentClient, start_log: Any) -> Any:
            response = await real_start_log(self, start_log)
            if start_log.proposal_id == first and not outcomes:
                await _cancel()  # the claim check said yes and the audit row is written: this file's move has begun
            return response

        monkeypatch.setattr(PhazeAgentClient, "post_execution_log", _start_log)
    else:
        real_claim = PhazeAgentClient.claim_execution_proposal

        async def _claim_execution_proposal(self: PhazeAgentClient, proposal_id: uuid.UUID, claim: Any) -> None:
            if proposal_id == later[0] and not outcomes:
                await _cancel()  # the first file is already moved AND reported; this one is not yet asked about
            await real_claim(self, proposal_id, claim)

        monkeypatch.setattr(PhazeAgentClient, "claim_execution_proposal", _claim_execution_proposal)

    job = _make_job_mock()
    try:
        payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent.id, proposals=items)
        result = await _run(session, valkey, token, payload, job)

        assert result["status"] == "completed_with_errors"
        (outcome,) = outcomes
        assert (outcome.released, outcome.still_moving) == ((2, 1) if when == "during_the_first_move" else (2, 0))
        rows = await _rows(session)
        assert rows[first].status == ProposalStatus.EXECUTED.value
        for proposal_id in later:
            assert (rows[proposal_id].status, rows[proposal_id].exec_batch_id) == (ProposalStatus.APPROVED.value, None)
        # Exactly one file moved; the two later ones are where they were.
        tree = _tree(tmp_path)
        assert len([p for p in tree if p.startswith("Clean/")]) == 1
        assert len([p for p in tree if p.startswith("incoming/")]) == 2
        logs = {log.proposal_id: log for log in (await session.execute(select(ExecutionLog))).scalars()}
        assert logs[first].status == "completed"
        for proposal_id in later:
            assert logs[proposal_id].error_message == "claim: refused by the controller, nothing was moved: proposal is approved, not executing"
        # The batch stays cancelled: the terminal report counted, but did not relabel it complete.
        counters = await valkey.hgetall(key)
        assert (counters["status"], counters["subjobs_completed"], counters["failed"]) == ("cancelled", "1", "2")
        assert await valkey.get("execdispatch:active") is None
    finally:
        await _cleanup(valkey, key, job)


def _kill_the_first_move_at(monkeypatch: pytest.MonkeyPatch, point: str, first: uuid.UUID, job: Any) -> LocalFilesystemPrimitives:
    """Kill the job at ``point`` of its first proposal's (forced cross-filesystem) move; every later call is real.

    Returns the primitives both batches run on, so the re-dispatched batch moves cross-filesystem too.
    """
    primitives = LocalFilesystemPrimitives()
    monkeypatch.setattr(primitives, "same_filesystem", lambda _src, _dst: False)
    killed: list[bool] = []
    if point == "after_marker_before_unlink":
        real_marker = execution_filesystem.LocalFilesystemPrimitives.write_commit_marker

        def _marker(self: Any, marker: Path, proposal_id: uuid.UUID) -> None:
            real_marker(self, marker, proposal_id)
            if proposal_id == first and not killed:
                killed.append(True)
                raise _WorkerKilled

        monkeypatch.setattr(execution_filesystem.LocalFilesystemPrimitives, "write_commit_marker", _marker)
    elif point == "after_publish_before_marker":
        real_verify = primitives.verify_hash_or_raise

        async def _verify(path: Path, expected_hash: str, *, label: str, suffix: str = "") -> None:
            if "post-publish" in suffix and not killed:
                killed.append(True)
                raise _WorkerKilled
            await real_verify(path, expected_hash, label=label, suffix=suffix)

        monkeypatch.setattr(primitives, "verify_hash_or_raise", _verify)
    else:  # "after_the_move_before_the_report": the file is fully moved, the report never sent
        real_patch_log = PhazeAgentClient.patch_execution_log

        async def _patch_log(self: PhazeAgentClient, execution_log_id: uuid.UUID, patch: Any) -> Any:
            # The first report after a committed move is its audit row's COMPLETED patch; a failed move cannot match.
            first_log_id = uuid.UUID(job.meta[f"log_id:{first}"])
            if execution_log_id == first_log_id and patch.status == ExecutionStatus.COMPLETED and not killed:
                killed.append(True)
                raise _WorkerKilled
            return await real_patch_log(self, execution_log_id, patch)

        monkeypatch.setattr(PhazeAgentClient, "patch_execution_log", _patch_log)
    return primitives


async def _die_reconcile_and_redispatch(
    session: AsyncSession, valkey: redis_async.Redis, token: str, agent_id: str, point: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[uuid.UUID, dict[str, Any]]:
    """Run batch 1 until it dies, let the reconciler release it, then run batch 2 on a fresh job. Returns (first proposal, batch 2 result)."""
    await create_saq_jobs(session)
    batch_id, items = await _claim(session, agent_id)
    first = items[0].proposal_id
    job = _make_job_mock()
    primitives = _kill_the_first_move_at(monkeypatch, point, first, job)
    key = await _start_counters(valkey, batch_id, agent_id, total=3)
    try:
        with pytest.raises(_WorkerKilled):
            await _run(session, valkey, token, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), job, primitives)
    finally:
        await _cleanup(valkey, key, job)  # the 24 h hash expires; the job is gone (no saq_jobs row is live)
    rows = await _rows(session)
    assert rows[first].status == ProposalStatus.EXECUTING.value
    assert rows[first].exec_started_at is not None, "the first file's move had begun"
    await session.execute(
        update(RenameProposal).where(RenameProposal.exec_batch_id == batch_id).values(updated_at=func.now() - text("interval '1 hour'"))
    )
    await session.commit()

    assert (await reconcile_stranded_batches(session, valkey))["released"] == 3

    second, items2 = await _claim(session, agent_id)
    assert {item.proposal_id for item in items2} == {item.proposal_id for item in items}
    key2 = await _start_counters(valkey, second, agent_id, total=3)
    job2 = _make_job_mock()
    try:
        result = await _run(
            session, valkey, token, ExecuteApprovedBatchPayload(batch_id=second, agent_id=agent_id, proposals=items2), job2, primitives
        )
    finally:
        await _cleanup(valkey, key2, job2)
    return first, result


async def test_a_move_killed_after_its_commit_marker_is_retried_to_one_file_and_executed(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """Operator decision 2026-12-23 on bead phaze-o63kv ("retrying is ok"): released and re-dispatched, the replay reclaims the published copy."""
    agent, token = seed_test_agent
    _patch_settings(monkeypatch, [str(tmp_path)])
    seeded = await _seed_three_approved(session, agent.id, tmp_path)
    contents = {p.proposed_filename: f"synthetic audio {p.proposed_filename.removeprefix('clean_').removesuffix('.mp3')}".encode() for p in seeded}

    first, result = await _die_reconcile_and_redispatch(session, valkey, token, agent.id, "after_marker_before_unlink", monkeypatch)

    assert result["status"] == "completed"
    rows = await _rows(session)
    assert {row.status for row in rows.values()} == {ProposalStatus.EXECUTED.value}
    # One file per proposal at its destination, none left at the source, none duplicated or lost.
    assert _tree(tmp_path) == ["Clean/clean_a.mp3", "Clean/clean_b.mp3", "Clean/clean_c.mp3"]
    for name, data in contents.items():
        assert (tmp_path / "Clean" / name).read_bytes() == data
    assert not [p for p in tmp_path.rglob("*") if p.is_file() and not p.name.endswith(".mp3")], "no commit marker or staging file left"
    assert rows[first].exec_started_at is not None


async def test_a_move_killed_between_publish_and_marker_ends_failed_with_both_copies_intact(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """The window this bead does NOT close (pre-existing engine rule): no marker, so the replay refuses the occupied destination.

    Visible FAILED, nothing lost: the source and the published copy are both present and byte-identical.
    A follow-up to reclaim a marker-less destination whose hash matches the intent hash is with the operator.
    """
    agent, token = seed_test_agent
    _patch_settings(monkeypatch, [str(tmp_path)])
    await _seed_three_approved(session, agent.id, tmp_path)

    first, result = await _die_reconcile_and_redispatch(session, valkey, token, agent.id, "after_publish_before_marker", monkeypatch)

    assert result["status"] == "completed_with_errors"
    rows = await _rows(session)
    assert rows[first].status == ProposalStatus.FAILED.value
    assert "destination already exists, refusing to overwrite" in (rows[first].reason or "")
    assert sorted(row.status for row in rows.values()) == ["executed", "executed", "failed"]
    letter = rows[first].proposed_filename.removeprefix("clean_").removesuffix(".mp3")
    source, published = tmp_path / "incoming" / f"messy_{letter}.mp3", tmp_path / "Clean" / f"clean_{letter}.mp3"
    assert source.read_bytes() == published.read_bytes() == f"synthetic audio {letter}".encode()
    statuses = sorted(log.status for log in (await session.execute(select(ExecutionLog).where(ExecutionLog.proposal_id == first))).scalars())
    # The dead attempt's audit row stays in progress (nothing reported it); the retry's row records the failure.
    assert statuses == ["failed", "in_progress"]


async def test_a_retried_move_whose_source_is_already_gone_ends_failed_visibly(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """The file was fully moved but never reported. The retry finds no source: FAILED with the reason on the row and the audit log."""
    agent, token = seed_test_agent
    _patch_settings(monkeypatch, [str(tmp_path)])
    await _seed_three_approved(session, agent.id, tmp_path)

    first, result = await _die_reconcile_and_redispatch(session, valkey, token, agent.id, "after_the_move_before_the_report", monkeypatch)

    assert result["status"] == "completed_with_errors"
    rows = await _rows(session)
    assert rows[first].status == ProposalStatus.FAILED.value
    assert rows[first].reason, "the failure names its cause"
    letter = rows[first].proposed_filename.removeprefix("clean_").removesuffix(".mp3")
    # Nothing lost: the one copy sits at its destination, byte-identical.
    assert (tmp_path / "Clean" / f"clean_{letter}.mp3").read_bytes() == f"synthetic audio {letter}".encode()
    assert not (tmp_path / "incoming" / f"messy_{letter}.mp3").exists()
    assert _tree(tmp_path) == ["Clean/clean_a.mp3", "Clean/clean_b.mp3", "Clean/clean_c.mp3"]
    failed_logs = (
        (await session.execute(select(ExecutionLog).where(ExecutionLog.proposal_id == first, ExecutionLog.status == "failed"))).scalars().all()
    )
    assert failed_logs, "the failure is on the audit log"


def test_the_seeded_files_are_hashed_as_the_dispatch_expects(tmp_path: Path) -> None:
    """Guard on the fixture the tests above share: the seeded hash is the file's real sha256 (else every move would fail verify)."""
    source = tmp_path / "x.mp3"
    source.write_bytes(b"synthetic audio x")
    assert hashlib.sha256(source.read_bytes()).hexdigest() == LocalFilesystemPrimitives().sha256_of_file(source)
