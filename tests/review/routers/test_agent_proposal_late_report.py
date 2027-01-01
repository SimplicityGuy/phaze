"""The controller's half of phaze-7c4gr: the claim answer carries a recorded move, and an APPROVED row needs evidence.

Review R1 F1: the claim check answers 200 with the audit log's record of an earlier finished move of this
proposal from the file's current path (``ProposalClaimAnswer.prior_move``), and a bare 204 otherwise.
Review R1 F5: ``PATCH .../state`` from APPROVED (a row its batch released, or a job queued before EXECUTING) is
accepted only with audit-log evidence that the move started; without it, 409 and nothing changes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
import uuid

import pytest
from sqlalchemy import select

from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_proposals import RECOVERED_MOVE_OPERATION
from tests.review.routers.test_agent_proposal_claim import _body, _client, _seed


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


async def _log(
    session: AsyncSession,
    proposal: RenameProposal,
    *,
    status: str,
    source: str | None = None,
    destination: str = "Artist/2024/Artist - Set.mp3",
    operation: str = "move",
    error: str | None = None,
) -> uuid.UUID:
    file_path = (await session.execute(select(FileRecord.current_path).where(FileRecord.id == proposal.file_id))).scalar_one()
    log_id = uuid.uuid4()
    session.add(
        ExecutionLog(
            id=log_id,
            proposal_id=proposal.id,
            operation=operation,
            source_path=source or file_path,
            destination_path=destination,
            sha256_verified=True,
            status=status,
            error_message=error,
        )
    )
    await session.commit()
    return log_id


# --- the claim answer -------------------------------------------------------------------------------------------


async def test_a_completed_move_from_the_current_path_is_named_in_a_200(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    log_id = await _log(session, proposal, status="completed", operation=RECOVERED_MOVE_OPERATION)
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert response.status_code == 200, response.text
    assert response.json() == {"prior_move": {"execution_log_id": str(log_id), "destination_path": "Artist/2024/Artist - Set.mp3", "recovered": True}}


@pytest.mark.parametrize(
    "case",
    ["no_log", "in_progress", "failed", "other_source"],
)
async def test_no_finished_move_from_the_current_path_is_a_bare_204(session: AsyncSession, seed_test_agent: tuple[Agent, str], case: str) -> None:
    """IN_PROGRESS proves only that an attempt was recorded; a move from another path is about another location."""
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    if case == "in_progress":
        await _log(session, proposal, status="in_progress")
    elif case == "failed":
        await _log(session, proposal, status="failed", error="copy: destination already exists, refusing to overwrite")
    elif case == "other_source":
        await _log(session, proposal, status="completed", source="/music/somewhere-else.mp3")
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert response.status_code == 204, response.text
    assert response.content == b""


async def test_the_move_to_the_claimed_destination_is_preferred_over_a_newer_one_elsewhere(
    session: AsyncSession, seed_test_agent: tuple[Agent, str]
) -> None:
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    mine = await _log(session, proposal, status="completed")
    await _log(session, proposal, status="completed", destination="Elsewhere/Artist - Set.mp3")
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert response.json()["prior_move"]["execution_log_id"] == str(mine)


async def test_a_refused_claim_carries_no_evidence(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """Evidence rides only on a yes: a row released from the batch is still refused, whatever its audit log says."""
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, status=ProposalStatus.APPROVED)
    await _log(session, proposal, status="completed")
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert response.status_code == 409
    assert response.json()["detail"] == "proposal is approved, not executing"


# --- the late report on an APPROVED row (F5) -------------------------------------------------------------------


async def _patch(session: AsyncSession, token: str, proposal_id: uuid.UUID, body: dict[str, str]) -> tuple[int, str]:
    async with _client(session, token) as ac:
        response = await ac.patch(f"/api/internal/agent/proposals/{proposal_id}/state", json=body)
    return response.status_code, response.text


async def _state(session: AsyncSession, proposal_id: uuid.UUID, file_id: uuid.UUID) -> tuple[str, str]:
    session.expire_all()
    status = (await session.execute(select(RenameProposal.status).where(RenameProposal.id == proposal_id))).scalar_one()
    path = (await session.execute(select(FileRecord.current_path).where(FileRecord.id == file_id))).scalar_one()
    return status, path


_EXECUTED = {"proposal_state": "executed", "file_state": "moved", "current_path": "/music/Artist/2024/Artist - Set.mp3"}
_FAILED = {"proposal_state": "failed", "file_state": "unchanged", "error_message": "copy: no space left on device"}


@pytest.mark.parametrize(
    ("evidence", "body"),
    [
        ("none", _EXECUTED),
        ("in_progress", _EXECUTED),
        ("completed_from_another_path", _EXECUTED),
        ("completed_to_another_destination", _EXECUTED),
        ("none", _FAILED),
        ("refused_claim", _FAILED),
        ("in_progress", _FAILED),
    ],
)
async def test_an_approved_row_without_evidence_of_a_started_move_is_409_and_unchanged(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], evidence: str, body: dict[str, str]
) -> None:
    """Acceptance 5, first half (review R1 F5): an APPROVED row with no batch, and no record that its move ran."""
    agent, token = seed_test_agent
    proposal = await _seed(session, agent.id, status=ProposalStatus.APPROVED)
    proposal_id, file_id = proposal.id, proposal.file_id
    if evidence == "in_progress":
        await _log(session, proposal, status="in_progress")
    elif evidence == "completed_from_another_path":
        await _log(session, proposal, status="completed", source="/music/somewhere-else.mp3")
    elif evidence == "completed_to_another_destination":
        await _log(session, proposal, status="completed", destination="Elsewhere/Artist - Set.mp3")
    elif evidence == "refused_claim":
        await _log(
            session, proposal, status="failed", error="claim: refused by the controller, nothing was moved: proposal is approved, not executing"
        )
    before = await _state(session, proposal_id, file_id)

    status_code, text = await _patch(session, token, proposal_id, body)

    assert status_code == 409, text
    assert "no record that a move of this proposal started" in text
    assert await _state(session, proposal_id, file_id) == before


@pytest.mark.parametrize("body", [_EXECUTED, _FAILED], ids=["executed", "failed"])
async def test_a_late_true_report_on_a_released_row_is_accepted(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], body: dict[str, str]
) -> None:
    """Acceptance 5, second half: the job that ran the move wrote its audit row's end before its report, as ``tasks/execution`` does."""
    agent, token = seed_test_agent
    proposal = await _seed(session, agent.id, status=ProposalStatus.APPROVED)
    proposal_id, file_id = proposal.id, proposal.file_id
    if body is _EXECUTED:
        await _log(session, proposal, status="completed")
    else:
        await _log(session, proposal, status="failed", error=body["error_message"])

    status_code, text = await _patch(session, token, proposal_id, body)

    assert status_code == 200, text
    status, path = await _state(session, proposal_id, file_id)
    assert status == body["proposal_state"]
    if body is _EXECUTED:
        assert path == _EXECUTED["current_path"]


# --- a report that names its batch (phaze-d3m3b, the dispatcher's rule of 2026-12-31) --------------------------


async def _context(session: AsyncSession, proposal_id: uuid.UUID) -> dict[str, object] | None:
    session.expire_all()
    return (await session.execute(select(RenameProposal.context_used).where(RenameProposal.id == proposal_id))).scalar_one()


@pytest.mark.parametrize("holder", ["another_batch", "released"])
async def test_a_failure_report_from_a_batch_that_does_not_hold_the_row_is_refused_and_changes_nothing(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], holder: str
) -> None:
    """Rule (1): the late job of a released batch lost the race; its FAILED must not overwrite the new batch's outcome.

    ``another_batch``: a new Execute holds the row. ``released``: nobody holds it (APPROVED), and it stays approved --
    even with the FAILED audit row that, without a ``batch_id``, is enough for the late-report path.
    """
    agent, token = seed_test_agent
    late_batch = uuid.uuid4()
    if holder == "another_batch":
        proposal = await _seed(session, agent.id, batch_id=uuid.uuid4())
    else:
        proposal = await _seed(session, agent.id, status=ProposalStatus.APPROVED)
    proposal_id, file_id = proposal.id, proposal.file_id
    await _log(session, proposal, status="failed", error=_FAILED["error_message"])
    before = await _state(session, proposal_id, file_id)

    status_code, text = await _patch(session, token, proposal_id, {**_FAILED, "batch_id": str(late_batch)})

    assert status_code == 409, text
    assert f"batch {late_batch} does not hold this proposal" in text
    assert await _state(session, proposal_id, file_id) == before
    assert await _context(session, proposal_id) is None, "no failure text is stored for a refused report"


async def test_a_failure_report_from_the_batch_that_holds_the_row_is_recorded(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    proposal_id, file_id = proposal.id, proposal.file_id

    status_code, text = await _patch(session, token, proposal_id, {**_FAILED, "batch_id": str(batch_id)})

    assert status_code == 200, text
    assert (await _state(session, proposal_id, file_id))[0] == ProposalStatus.FAILED.value
    assert await _context(session, proposal_id) == {"execution_failure": {"error": _FAILED["error_message"]}}


async def test_a_late_success_with_proof_corrects_a_failed_row_and_clears_its_failure_text(
    session: AsyncSession, seed_test_agent: tuple[Agent, str]
) -> None:
    """Rule (2): the new job failed first (the late job had won the destination); the late job's EXECUTED then arrives."""
    agent, token = seed_test_agent
    proposal = await _seed(session, agent.id, status=ProposalStatus.FAILED, batch_id=uuid.uuid4())
    proposal.context_used = {"model": "kept", "execution_failure": {"error": "copy: the source is missing and ..."}}
    await session.commit()
    proposal_id, file_id = proposal.id, proposal.file_id
    await _log(session, proposal, status="completed")

    status_code, text = await _patch(session, token, proposal_id, {**_EXECUTED, "batch_id": str(uuid.uuid4())})

    assert status_code == 200, text
    assert await _state(session, proposal_id, file_id) == (ProposalStatus.EXECUTED.value, _EXECUTED["current_path"])
    assert await _context(session, proposal_id) == {"model": "kept"}, "only the failure text goes"


@pytest.mark.parametrize("evidence", ["none", "in_progress", "completed_from_another_path", "completed_to_another_destination", "no_batch_id"])
async def test_a_late_success_without_proof_or_without_a_batch_leaves_a_failed_row_as_it_is(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], evidence: str
) -> None:
    """Rule (2)'s proof is the late-report path's, reused; rule (3): an agent that sends no batch is handled as before."""
    agent, token = seed_test_agent
    proposal = await _seed(session, agent.id, status=ProposalStatus.FAILED, batch_id=uuid.uuid4())
    proposal.context_used = {"execution_failure": {"error": "copy: it failed"}}
    await session.commit()
    proposal_id, file_id = proposal.id, proposal.file_id
    if evidence == "in_progress":
        await _log(session, proposal, status="in_progress")
    elif evidence == "completed_from_another_path":
        await _log(session, proposal, status="completed", source="/music/somewhere-else.mp3")
    elif evidence == "completed_to_another_destination":
        await _log(session, proposal, status="completed", destination="Elsewhere/Artist - Set.mp3")
    elif evidence == "no_batch_id":
        await _log(session, proposal, status="completed")
    before = await _state(session, proposal_id, file_id)
    body = dict(_EXECUTED) if evidence == "no_batch_id" else {**_EXECUTED, "batch_id": str(uuid.uuid4())}

    status_code, text = await _patch(session, token, proposal_id, body)

    assert status_code == 409, text
    assert "illegal transition failed -> executed" in text
    assert await _state(session, proposal_id, file_id) == before
    assert await _context(session, proposal_id) == {"execution_failure": {"error": "copy: it failed"}}


async def test_an_agent_that_sends_no_batch_is_handled_as_before(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """Rule (3): the late FAILED on a released row with its audit row is still accepted from an older agent."""
    agent, token = seed_test_agent
    proposal = await _seed(session, agent.id, status=ProposalStatus.APPROVED)
    proposal_id, file_id = proposal.id, proposal.file_id
    await _log(session, proposal, status="failed", error=_FAILED["error_message"])

    status_code, text = await _patch(session, token, proposal_id, _FAILED)

    assert status_code == 200, text
    assert (await _state(session, proposal_id, file_id))[0] == ProposalStatus.FAILED.value


@pytest.mark.parametrize("row", ["open", "already_failed", "another_proposals"])
async def test_a_refused_failure_ends_only_its_own_open_audit_row(session: AsyncSession, seed_test_agent: tuple[Agent, str], row: str) -> None:
    """The refusal is not silent: the attempt's audit row, still IN_PROGRESS when its own report was lost, ends FAILED.

    A terminal row is never rewritten, and the id can only reach a row of this proposal.
    """
    agent, token = seed_test_agent
    proposal = await _seed(session, agent.id, batch_id=uuid.uuid4())
    proposal_id = proposal.id
    other = await _seed(session, agent.id, batch_id=uuid.uuid4())
    owner = other if row == "another_proposals" else proposal
    log_id = await _log(session, owner, status="failed" if row == "already_failed" else "in_progress", error="verify: the first text")

    status_code, text = await _patch(session, token, proposal_id, {**_FAILED, "batch_id": str(uuid.uuid4()), "execution_log_id": str(log_id)})

    assert status_code == 409, text
    session.expire_all()
    stored = (await session.execute(select(ExecutionLog.status, ExecutionLog.error_message).where(ExecutionLog.id == log_id))).one()
    if row == "open":
        assert tuple(stored) == ("failed", _FAILED["error_message"])
    elif row == "already_failed":
        assert tuple(stored) == ("failed", "verify: the first text")
    else:
        assert stored.status == "in_progress", "another proposal's audit row was touched"
