"""phaze-gj5rw: what ``proposal_review_again`` reads off a row and its audit log, case by case (real Postgres)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from phaze.enums.execution import ExecutionStatus
from phaze.models.execution import ExecutionLog
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_proposals import MISSING_SOURCE_PHRASE
from phaze.services.proposal_review_again import (
    EXECUTION_FAILURE_KEY,
    AttemptEvidence,
    ProvenMove,
    attempt_evidence,
    last_failure_text,
    model_reason,
    proven_move_of,
    review_again,
)
from tests.review.routers.test_proposal_review_again import WHY, _log, _seed


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _row(status: ProposalStatus, *, reason: str | None, context_used: dict[str, Any] | None) -> Any:
    return SimpleNamespace(status=status.value, reason=reason, context_used=context_used)


def test_an_older_failed_row_has_no_why_and_its_reason_is_the_failure() -> None:
    legacy = _row(ProposalStatus.FAILED, reason="move failed", context_used=None)
    assert (model_reason(legacy), last_failure_text(legacy)) == (None, "move failed")
    current = _row(ProposalStatus.FAILED, reason=WHY, context_used={EXECUTION_FAILURE_KEY: {"error": "move failed"}})
    assert (model_reason(current), last_failure_text(current)) == (WHY, "move failed")


def test_an_executed_or_rejected_row_shows_no_last_failure() -> None:
    for status in (ProposalStatus.EXECUTED, ProposalStatus.EXECUTING, ProposalStatus.REJECTED):
        row = _row(status, reason=WHY, context_used={EXECUTION_FAILURE_KEY: {"error": "move failed"}})
        assert last_failure_text(row) is None, status


async def _loaded(session: AsyncSession, *ids: uuid.UUID) -> list[RenameProposal]:
    session.expire_all()
    stmt = select(RenameProposal).options(selectinload(RenameProposal.file)).where(RenameProposal.id.in_(ids))
    return list((await session.execute(stmt)).scalars().all())


async def test_rows_that_cannot_be_executed_again_are_not_read(session: AsyncSession) -> None:
    executed = await _seed(session, status=ProposalStatus.EXECUTED)
    await _log(session, executed, ExecutionStatus.COMPLETED, destination="Artist/2024/Artist - Set.mp3")
    assert await attempt_evidence(session, await _loaded(session, executed.id)) == {}


async def test_only_an_attempt_from_the_files_current_path_counts_and_its_own_destination_wins(session: AsyncSession) -> None:
    proposal = await _seed(session)
    session.add(
        ExecutionLog(
            id=uuid.uuid4(),
            proposal_id=proposal.id,
            operation="move",
            source_path="/music/elsewhere/track.mp3",
            destination_path="Elsewhere/track.mp3",
            sha256_verified=True,
            status=ExecutionStatus.COMPLETED.value,
        )
    )
    await session.commit()
    assert await attempt_evidence(session, await _loaded(session, proposal.id)) == {}

    await _log(session, proposal, ExecutionStatus.COMPLETED, destination="Other/Name.mp3")
    evidence = await attempt_evidence(session, await _loaded(session, proposal.id))
    assert evidence == {proposal.id: AttemptEvidence(moved_to="Other/Name.mp3", moved_elsewhere=True)}, "proven, but not to its own destination"
    assert await proven_move_of(session, proposal.id) == ProvenMove(destination="Other/Name.mp3", own=False)

    await _log(session, proposal, ExecutionStatus.COMPLETED, destination="Artist/2024/Artist - Set.mp3")
    await _log(session, proposal, ExecutionStatus.COMPLETED, destination="Other/Name.mp3")
    assert await proven_move_of(session, proposal.id) == ProvenMove(destination="Artist/2024/Artist - Set.mp3", own=True)
    evidence = await attempt_evidence(session, await _loaded(session, proposal.id))
    assert evidence == {proposal.id: AttemptEvidence(moved_to="Artist/2024/Artist - Set.mp3")}


async def test_a_failure_that_found_the_source_missing_points_at_the_rows_own_destination(session: AsyncSession) -> None:
    """The process can die before the audit row is written; the failure text alone still says to look there first."""
    proposal = await _seed(session)
    session.expire_all()
    row = await session.get(RenameProposal, proposal.id)
    assert row is not None
    row.context_used = {EXECUTION_FAILURE_KEY: {"error": f"copy: {MISSING_SOURCE_PHRASE} and nothing is at the destination"}}
    await session.commit()
    evidence = await attempt_evidence(session, await _loaded(session, proposal.id))
    assert evidence == {proposal.id: AttemptEvidence(maybe_moved_to="Artist/2024/Artist - Set.mp3")}


async def test_an_older_failed_row_with_no_error_at_all_goes_back_without_an_audit_row(session: AsyncSession) -> None:
    proposal = await _seed(session, legacy=True)
    session.expire_all()
    row = await session.get(RenameProposal, proposal.id)
    assert row is not None
    row.reason = None
    await session.commit()
    session.expire_all()
    token = await session.scalar(select(RenameProposal.updated_at).where(RenameProposal.id == proposal.id))

    revived = await review_again(session, proposal.id, token)

    assert (revived.status, revived.reason, EXECUTION_FAILURE_KEY in (revived.context_used or {})) == (ProposalStatus.PENDING.value, None, False)
    assert await session.scalar(select(func.count()).select_from(ExecutionLog).where(ExecutionLog.proposal_id == proposal.id)) == 0
