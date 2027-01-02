"""Review again and the retry bead's evidence rule, together (phaze-gj5rw acceptance 4, phaze-7c4gr).

A FAILED row can belong to a file that DID move: an earlier attempt committed the move, its reports were lost, and a
later attempt found the source gone and could not adopt the move (here: the destination's bytes had changed). After
Review again, the same proposal (same id, same name and folder) is approved and executed, and the claim check answers
with the audit log's record of that earlier move, so the agent adopts it once the bytes match: EXECUTED at the real
path, one COMPLETED audit row, nothing moved twice. Real routes, real Postgres, the real agent task on real files.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from phaze.models.execution import ExecutionLog
from phaze.models.proposal import APPROVE_REJECT_FROM, ProposalStatus, RenameProposal
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload
from phaze.services.proposal_queries import update_proposal_status
from phaze.services.proposal_review_again import ProvenMove, attempt_evidence, last_failure_text, proven_move_of, review_again
from phaze.services.review_changes import attempt_context
from tests.review.tasks import test_execution_claim_check
from tests.review.tasks._execution_contract_scenarios import _make_job_mock
from tests.review.tasks.test_execution_claim_check import _cleanup, _start_counters
from tests.review.tasks.test_execution_lost_report_recovery import (
    _claim,
    _files,
    _first_dies_unreported,
    _primitives,
    _proposals,
    _redispatch,
    _release,
    _run,
    _world,
)


if TYPE_CHECKING:
    from pathlib import Path
    import uuid

    from httpx import AsyncClient
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent
    from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives


valkey = test_execution_claim_check.valkey  # the real-Valkey fixture, shared by name


async def _failed_row(session: AsyncSession, proposal_id: uuid.UUID) -> RenameProposal:
    """The row with its file, as the row render reads it."""
    session.expire_all()
    return (
        await session.execute(select(RenameProposal).options(selectinload(RenameProposal.file)).where(RenameProposal.id == proposal_id))
    ).scalar_one()


async def _revive_and_approve(session: AsyncSession, proposal_id: uuid.UUID) -> dict[str, Any]:
    """Review again, read what the revived row says, then approve it with its new version. Returns the row's attempt context."""
    failed = await _failed_row(session, proposal_id)
    checked_sha256 = failed.file.sha256_hash  # phaze-ys1oo: the hash an approval stores; read before review_again commits
    revived = await review_again(session, proposal_id, failed.updated_at)
    assert (revived.status, revived.exec_batch_id) == (ProposalStatus.PENDING.value, None)
    context = attempt_context(revived, (await attempt_evidence(session, [revived])).get(proposal_id))
    approved = await update_proposal_status(
        session,
        proposal_id,
        ProposalStatus.APPROVED,
        allowed_from=APPROVE_REJECT_FROM,
        expected_updated_at=revived.updated_at,
        approved_sha256=checked_sha256,
    )
    assert approved is not None and approved.status == ProposalStatus.APPROVED.value
    return context


async def _execute_one(
    session: AsyncSession, redis: redis_async.Redis, token: str, agent_id: str, primitives: LocalFilesystemPrimitives
) -> dict[str, Any]:
    batch_id, items = await _claim(session, agent_id)
    assert len(items) == 1, "only the reviewed-again row is approved"
    key = await _start_counters(redis, batch_id, agent_id, total=1)
    job = _make_job_mock()
    try:
        return await _run(session, redis, token, ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items), job, primitives)
    finally:
        await _cleanup(redis, key, job)


async def _completed_rows(session: AsyncSession, proposal_id: uuid.UUID) -> int:
    rows = (await session.execute(select(ExecutionLog.status).where(ExecutionLog.proposal_id == proposal_id))).scalars().all()
    return sum(1 for status in rows if status == "completed")


async def _failed_after_a_proven_move(
    session: AsyncSession, redis: redis_async.Redis, token: str, agent: Agent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[uuid.UUID, uuid.UUID, Path, bytes, LocalFilesystemPrimitives]:
    """Batch 1 moves ``first`` and loses its reports; its destination's bytes change; batch 2 ends it FAILED."""
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    first, payload, _job, primitives = await _first_dies_unreported(session, redis, token, agent_id, monkeypatch, "same_fs", "report")
    letter = seeded[first].letter
    data = f"synthetic audio {letter}".encode()
    destination = tmp_path / "Clean" / f"clean_{letter}.mp3"
    destination.write_bytes(b"something else entirely")
    await _release(session, payload.batch_id)
    result, _ = await _redispatch(session, redis, token, agent_id, primitives)
    assert result["error_count"] == 1
    row = (await _proposals(session))[first]
    assert row.status == ProposalStatus.FAILED.value
    assert (last_failure_text(row) or "").startswith("verify: the source is missing")
    return first, seeded[first].file_id, destination, data, primitives


async def test_a_failed_row_whose_file_did_move_is_adopted_after_review_again_once_its_bytes_match(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    agent, token = seed_test_agent
    agent_id = agent.id
    first, file_id, destination, data, primitives = await _failed_after_a_proven_move(session, valkey, token, agent, tmp_path, monkeypatch)
    assert await proven_move_of(session, first) == ProvenMove(destination="Clean/" + destination.name, own=True)
    destination.write_bytes(data)  # the operator put the right file back where phaze moved it

    context = await _revive_and_approve(session, first)
    assert context["moved_to"] == "Clean/" + destination.name, "the revived row names where the file went, not its old path as if nothing happened"
    assert "already moved this file to Clean/" in (context["attempt_notice"] or "")

    result = await _execute_one(session, valkey, token, agent_id, primitives)

    assert result["status"] == "completed", result
    row = (await _proposals(session))[first]
    assert row.status == ProposalStatus.EXECUTED.value
    moved = next(f for f in await _files(session) if f.id == file_id)
    assert moved.current_path == str(destination)
    assert destination.read_bytes() == data
    assert await _completed_rows(session, first) == 1, "one move, one COMPLETED audit row: the adopted move writes none"


async def test_a_move_proven_to_another_destination_ends_executed_once_the_row_is_edited_to_it(
    client: AsyncClient,
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
) -> None:
    """The proven move is to D1, but the row was renamed to D2 before that move was proven (a late report). The agent
    adopts a move only to the destination it is asked for, so D2 can never succeed: the row is edited to D1 through the
    real edit route (which refuses D2), approved, and the real claim adopts the move: EXECUTED at D1, nothing moved."""
    agent, token = seed_test_agent
    agent_id = agent.id
    first, file_id, destination, data, primitives = await _failed_after_a_proven_move(session, valkey, token, agent, tmp_path, monkeypatch)
    destination.write_bytes(data)
    await session.execute(update(RenameProposal).where(RenameProposal.id == first).values(proposed_filename="renamed.mp3"))
    await session.commit()
    proven = "Clean/" + destination.name
    assert await proven_move_of(session, first) == ProvenMove(destination=proven, own=False)

    failed = await _failed_row(session, first)
    revived = await review_again(session, first, failed.updated_at)
    context = attempt_context(revived, (await attempt_evidence(session, [revived])).get(first))
    assert (context["moved_to"], context["move_edit"]) == (None, {"filename": destination.name, "folder": "Clean"})
    assert f"already moved this file to {proven}, not to Clean/renamed.mp3" in (context["attempt_notice"] or "")

    headers = {"HX-Target": f"rename-row-{first}"}
    refused = await client.patch(
        f"/proposals/{first}/edit",
        data={"proposed_filename": "renamed.mp3", "proposed_path": "Clean", "expected_updated_at": revived.updated_at.isoformat()},
        headers=headers,
    )
    assert refused.status_code == 409, refused.text
    edited = await client.patch(
        f"/proposals/{first}/edit",
        data={"proposed_filename": destination.name, "proposed_path": "Clean", "expected_updated_at": revived.updated_at.isoformat()},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    row = await _failed_row(session, first)
    assert (row.status, row.proposed_filename, row.proposed_path) == (ProposalStatus.PENDING.value, destination.name, "Clean")
    approved = await update_proposal_status(
        session,
        first,
        ProposalStatus.APPROVED,
        allowed_from=APPROVE_REJECT_FROM,
        expected_updated_at=row.updated_at,
        approved_sha256=row.file.sha256_hash,
    )
    assert approved is not None

    result = await _execute_one(session, valkey, token, agent_id, primitives)

    assert result["status"] == "completed", result
    assert (await _proposals(session))[first].status == ProposalStatus.EXECUTED.value
    moved = next(f for f in await _files(session) if f.id == file_id)
    assert moved.current_path == str(destination)
    assert destination.read_bytes() == data
    assert await _completed_rows(session, first) == 1, "the adopted move writes no second COMPLETED row"


async def test_a_proven_move_whose_destination_is_now_empty_fails_again_and_says_so(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """(e): the row said the file was moved there and that a missing file fails again with nothing moved; it does."""
    agent, token = seed_test_agent
    agent_id = agent.id
    first, file_id, destination, _data, primitives = await _failed_after_a_proven_move(session, valkey, token, agent, tmp_path, monkeypatch)
    destination.unlink()

    notice = (await _revive_and_approve(session, first))["attempt_notice"] or ""
    assert "If the file is no longer there, nothing is moved and the rename fails again." in notice

    result = await _execute_one(session, valkey, token, agent_id, primitives)

    assert result["error_count"] == 1
    row = (await _proposals(session))[first]
    assert row.status == ProposalStatus.FAILED.value
    failure = last_failure_text(row) or ""
    assert failure.startswith("copy: the source is missing and nothing is at the destination ")
    moved = next(f for f in await _files(session) if f.id == file_id)
    assert moved.current_path.endswith("/incoming/" + moved.original_filename), "no new path was reported"
    assert not destination.exists()


async def test_an_unproven_attempt_tells_the_operator_to_look_at_the_destination_and_leaves_the_name_editable(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> None:
    """(f): the controller was gone right after the commit and the job row with its flag was swept, so only an
    IN_PROGRESS audit row is left: no proof, but the file may be at the destination. The FAILED row, and the row once
    reviewed again, both tell the operator to look there first; nothing is proven, so Edit stays open."""
    agent, token = seed_test_agent
    agent_id = agent.id
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    first, payload, _job, primitives = await _first_dies_unreported(session, valkey, token, agent_id, monkeypatch, "same_fs", "outage")
    await _release(session, payload.batch_id)  # no saq_jobs row: nothing to harvest
    await _redispatch(session, valkey, token, agent_id, primitives)
    failed = await _failed_row(session, first)
    assert failed.status == ProposalStatus.FAILED.value
    destination = f"Clean/clean_{seeded[first].letter}.mp3"
    evidence = (await attempt_evidence(session, [failed])).get(first)
    assert evidence is not None and (evidence.moved_to, evidence.maybe_moved_to) == (None, destination)
    assert "Look there first" in (attempt_context(failed, evidence)["attempt_notice"] or "")

    revived = await review_again(session, first, failed.updated_at)

    context = attempt_context(revived, (await attempt_evidence(session, [revived])).get(first))
    assert context["moved_to"] is None
    assert f"to {destination} may have finished" in (context["attempt_notice"] or "")
    assert await proven_move_of(session, first) is None, "Edit is not refused"


async def test_an_unproven_replay_refusal_shows_whole_on_review_again_and_says_look_there_first(
    client: AsyncClient,
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
) -> None:
    """phaze-yflu8.4's refusal meets Review again. A file with the same bytes was already at the destination; the job
    is killed after its intent, before the copy; the source is deleted by hand; the retry ends FAILED with "the source is
    missing, and the destination already held a file ...". Pressed through the real route, the revived row shows that
    reason whole on its own line (never as Why) and tells the operator to look at the destination first."""
    agent, token = seed_test_agent
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    batch_id, items = await _claim(session, agent.id)
    first = items[0].proposal_id
    letter = seeded[first].letter
    src, dst = tmp_path / "incoming" / f"messy_{letter}.mp3", tmp_path / "Clean" / f"clean_{letter}.mp3"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
    foreign_inode = dst.stat().st_ino
    payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent.id, proposals=items)
    primitives = _primitives(monkeypatch, "same_fs")
    job = _make_job_mock()
    job.ttl = 3600
    real_update = job.update

    async def _killed_after_the_intent(**kwargs: Any) -> Any:
        result = await real_update(**kwargs)
        if any(k.startswith("move_intent_hash:") for k in kwargs.get("meta") or {}):
            raise KeyboardInterrupt
        return result

    job.update = _killed_after_the_intent
    key = await _start_counters(valkey, batch_id, agent.id, total=3)
    try:
        with pytest.raises(KeyboardInterrupt):
            await _run(session, valkey, token, payload, job, primitives)
        src.unlink()  # deleted by hand as a duplicate
        job.update = real_update
        await _run(session, valkey, token, payload, job, primitives)
    finally:
        await _cleanup(valkey, key, job)

    reason = job.meta[f"failed_error:{first}"]
    assert reason.startswith("verify: the source is missing, and the destination already held a file"), reason
    assert reason.endswith(str(dst))
    failed = await _failed_row(session, first)
    assert failed.status == ProposalStatus.FAILED.value
    assert last_failure_text(failed) == reason
    why = failed.reason

    response = await client.patch(
        f"/proposals/{first}/review-again",
        data={"expected_updated_at": failed.updated_at.isoformat()},
        headers={"HX-Target": f"rename-row-{first}"},
    )

    assert response.status_code == 200, response.text
    revived = await _failed_row(session, first)
    assert (revived.status, revived.exec_batch_id, revived.reason) == (ProposalStatus.PENDING.value, None, why)
    row_html = BeautifulSoup(response.text, "html.parser").find(id=f"rename-row-{first}")
    assert row_html is not None
    failure_line = row_html.find(attrs={"data-row-last-failure": True})
    assert failure_line is not None
    assert " ".join(failure_line.get_text().split()) == f"The last attempt failed: {reason}", "the whole reason, destination last"
    assert " ".join(row_html.get_text().split()).count(reason) == 1, "shown once, on its own line: never as the model's Why"
    notice = row_html.find(attrs={"data-row-attempt-notice": True})
    assert notice is not None
    assert f"to Clean/{dst.name} may have finished" in notice.get_text()
    assert "Look there first." in notice.get_text()
    assert row_html.find(attrs={"data-review-action": "edit"}) is not None, "nothing is proven, so Edit stays open"
    assert dst.stat().st_ino == foreign_inode, "the file that was already there is left as it was"
