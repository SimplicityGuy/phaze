"""Review again: send a FAILED rename back to review, as PENDING, never as APPROVED (phaze-gj5rw, review R1 F2).

A FAILED proposal used to be a dead end. No transition leaves FAILED, and any proposal row counts as "proposed", so
the file could never get a new name or be moved through the app again. :func:`review_again` is the one way out:
FAILED to PENDING, with the batch claim cleared (``exec_batch_id``, ``exec_started_at``), so the row can be edited,
approved and executed like any other. It is deliberately NOT an edge in ``models.proposal.TRANSITIONS``: an edge
there would put FAILED into ``UNDO_FROM``, and the generic Undo would accept it with no version check of its own.

What it guards, and how:

* **The version.** The caller sends the FAILED row's ``updated_at`` (the token its row was rendered with). The row is
  locked (``SELECT ... FOR UPDATE``) and the token compared under the lock; the write bumps ``updated_at``, so every
  approve, edit or reject token minted before it is refused by those routes' own version checks.
* **A repeat.** A second press finds the row PENDING and returns it unchanged. Any other status is refused.
* **The old batch.** While the row's batch (``exec_batch_id``) still has an unfinished ``execute_approved_batch`` job
  in ``saq_jobs`` (queued, active or aborting: ``execution_cancel.find_batch_jobs``), the row is refused. Such a job
  replays its reports, and a replayed ``failed`` landing on the revived row once it is APPROVED again would carry
  audit evidence (the first failure's row) and be accepted. The check runs under the row lock, and the agent's report
  takes the same lock, so no report slips between the check and the write; no new batch can claim the row either,
  because a dispatch claims only APPROVED rows. A finished job never runs again, and a job row SAQ (or phaze-d3m3b)
  has deleted cannot run at all, so "no unfinished row" is the whole condition. An unreadable ``saq_jobs`` refuses.
* **One pending proposal per file.** ``uq_proposals_file_id_pending`` may already hold another PENDING row for the
  file; the write then refuses in plain words and changes nothing.

What the operator sees afterwards (:func:`attempt_evidence`, read by the row render):

* The error of the attempt that failed, on its own line ("The last attempt failed: ..."), apart from the model's
  "Why". The error is kept in ``context_used`` under :data:`EXECUTION_FAILURE_KEY`; ``routers/agent_proposals``
  writes it there on the FAILED report and leaves ``reason`` (the model's "Why") alone. A row that failed before that
  change has the error IN ``reason``; review again moves it to the key and clears ``reason``, because the model's
  words are gone and the error must not be shown as them. The error is also in the audit trail
  (``execution_log``): the agent's own FAILED row normally holds it, and review again writes one when none does.
* A move phaze can prove (a COMPLETED audit row of THIS proposal from the file's current path: the same rule the
  claim check answers with, ``routers/agent_proposals._prior_move``): the row says where the file went, keeps its
  name and folder (edit refuses it), and executing it lets the agent adopt the move once it has checked the bytes.
* A move phaze cannot prove but that may have happened (an attempt that never recorded its end, or a failure that
  found the source gone): the row tells the operator to look at the destination first.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from sqlalchemy.sql import func

from phaze.enums.execution import ExecutionStatus
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_proposals import MISSING_SOURCE_PHRASE, destination_display
from phaze.services.execution_cancel import BatchJobsUnreadableError, find_batch_jobs


if TYPE_CHECKING:
    from collections.abc import Iterable
    import datetime

    from sqlalchemy.ext.asyncio import AsyncSession


EXECUTION_FAILURE_KEY = "execution_failure"
"""``context_used`` key holding the last failed Execute attempt's error: ``{"error": "<text>"}``.

Written by the agent's FAILED report (``routers/agent_proposals.patch_proposal_state``) instead of overwriting the
model's ``reason``, and kept when the row is reviewed again, so the revived row can still say what went wrong. Never
rendered raw: :func:`last_failure_text` reads the one string out of it, and ``proposals/partials/row_detail.html``
lists only its own metadata keys. A new proposal for the file (``store_proposals``) replaces ``context_used`` whole,
so a fresh proposal carries no old error.
"""

CLAIM_REFUSAL_PREFIX = "claim:"
"""The prefix the agent puts on a refused claim's audit row (``tasks/execution._claim``): nothing moved, so no attempt."""

# A Review-again audit row gets this id: one per failed version, so a repeat inserts nothing.
_AUDIT_ROW_NAMESPACE = uuid.UUID("0b5f3c9e-2c41-4e8a-9d0f-5a7e6c1b2d34")


class ReviewAgainRefusedError(Exception):
    """Review again changed nothing. ``status_code`` is what the route answers; the message is for the operator."""

    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


def _failure_entry(proposal: RenameProposal) -> str | None:
    entry = (proposal.context_used or {}).get(EXECUTION_FAILURE_KEY)
    error = entry.get("error") if isinstance(entry, dict) else None
    return error if isinstance(error, str) and error else None


def _is_legacy_failed(proposal: RenameProposal) -> bool:
    """A FAILED row written before the error had its own key: its ``reason`` IS the error, not the model's words."""
    return ProposalStatus(proposal.status) == ProposalStatus.FAILED and EXECUTION_FAILURE_KEY not in (proposal.context_used or {})


def model_reason(proposal: RenameProposal) -> str | None:
    """The proposer's "Why", or ``None``. Never the error of a failed attempt (an older FAILED row holds that in ``reason``)."""
    if _is_legacy_failed(proposal):
        return None
    return proposal.reason or None


def last_failure_text(proposal: RenameProposal) -> str | None:
    """The error of the last failed Execute attempt, for a row where it still matters: FAILED, or reviewed again and not yet executed."""
    status = ProposalStatus(proposal.status)
    if status == ProposalStatus.FAILED:
        return _failure_entry(proposal) or (proposal.reason or None)
    if status in (ProposalStatus.PENDING, ProposalStatus.APPROVED):
        return _failure_entry(proposal)
    return None


@dataclass(frozen=True, slots=True)
class AttemptEvidence:
    """What the audit log says an earlier attempt did to the file at its current path.

    ``moved_to``: a COMPLETED audit row of this proposal from the current path, so phaze can prove the file left it,
    for this destination (the newest one, preferring the proposal's own destination). ``maybe_moved_to``: no such
    proof, but an attempt that never recorded its end, or a failure that found the source gone, so the file may be at
    this destination. ``moved_elsewhere``: ``moved_to`` is NOT the proposal's own destination (a move proven only after
    the row was renamed, e.g. a late report): the agent adopts a move only to the destination it is asked for, so the
    row must be edited to ``moved_to`` before it can be executed.
    """

    moved_to: str | None = None
    maybe_moved_to: str | None = None
    moved_elsewhere: bool = False


@dataclass(frozen=True)
class ProvenMove:
    """A move phaze can prove for a proposal (:func:`proven_move_of`); ``own``: to the proposal's own destination."""

    destination: str
    own: bool


async def attempt_evidence(session: AsyncSession, proposals: Iterable[RenameProposal]) -> dict[uuid.UUID, AttemptEvidence]:
    """:class:`AttemptEvidence` for every proposal in ``proposals`` with any, in one read. Needs ``proposal.file`` loaded.

    Only rows that can still be executed again are read (PENDING, APPROVED and FAILED): for the others the evidence
    changes nothing the operator can do.
    """
    wanted = {p.id: p for p in proposals if ProposalStatus(p.status) in (ProposalStatus.PENDING, ProposalStatus.APPROVED, ProposalStatus.FAILED)}
    if not wanted:
        return {}
    rows = (
        await session.execute(
            select(ExecutionLog.proposal_id, ExecutionLog.status, ExecutionLog.source_path, ExecutionLog.destination_path, ExecutionLog.error_message)
            .where(
                ExecutionLog.proposal_id.in_(list(wanted)),
                ExecutionLog.status.in_((ExecutionStatus.COMPLETED.value, ExecutionStatus.IN_PROGRESS.value, ExecutionStatus.FAILED.value)),
                or_(ExecutionLog.error_message.is_(None), ~ExecutionLog.error_message.startswith(CLAIM_REFUSAL_PREFIX)),
            )
            .order_by(ExecutionLog.executed_at.desc(), ExecutionLog.id)
        )
    ).all()
    moved: dict[uuid.UUID, str] = {}
    unfinished: dict[uuid.UUID, str] = {}
    for row in rows:
        proposal = wanted[row.proposal_id]
        if row.source_path != proposal.file.current_path:
            continue  # an attempt from a path the file no longer has proves nothing about where it is now
        own = destination_display(proposal.proposed_path or "", proposal.proposed_filename)
        if row.status == ExecutionStatus.COMPLETED.value:
            if row.proposal_id not in moved or row.destination_path == own:
                moved[row.proposal_id] = row.destination_path
        elif row.status == ExecutionStatus.IN_PROGRESS.value or MISSING_SOURCE_PHRASE in (row.error_message or ""):
            unfinished.setdefault(row.proposal_id, row.destination_path)
    found: dict[uuid.UUID, AttemptEvidence] = {}
    for proposal_id, proposal in wanted.items():
        if proposal_id in moved:
            own = destination_display(proposal.proposed_path or "", proposal.proposed_filename)
            found[proposal_id] = AttemptEvidence(moved_to=moved[proposal_id], moved_elsewhere=moved[proposal_id] != own)
            continue
        destination = unfinished.get(proposal_id)
        if destination is None and MISSING_SOURCE_PHRASE in (last_failure_text(proposal) or ""):
            destination = destination_display(proposal.proposed_path or "", proposal.proposed_filename)
        if destination is not None:
            found[proposal_id] = AttemptEvidence(maybe_moved_to=destination)
    return found


async def proven_move_of(session: AsyncSession, proposal_id: uuid.UUID) -> ProvenMove | None:
    """Where phaze can prove an earlier attempt moved this proposal's file from its current path, or ``None``.

    The newest such destination, preferring the proposal's own; ``own`` says whether it is the proposal's own.

    Plain columns, never an ORM entity: the edit route reads this before its own write, and an entity loaded here
    would sit in the identity map (``expire_on_commit=False``) and hand the route's re-select stale attributes.
    """
    rows = (
        await session.execute(
            select(ExecutionLog.destination_path, RenameProposal.proposed_path, RenameProposal.proposed_filename)
            .join(RenameProposal, RenameProposal.id == ExecutionLog.proposal_id)
            .join(FileRecord, FileRecord.id == RenameProposal.file_id)
            .where(
                ExecutionLog.proposal_id == proposal_id,
                ExecutionLog.status == ExecutionStatus.COMPLETED.value,
                ExecutionLog.source_path == FileRecord.current_path,
            )
            .order_by(ExecutionLog.executed_at.desc(), ExecutionLog.id)
        )
    ).all()
    if not rows:
        return None
    own = destination_display(rows[0].proposed_path or "", rows[0].proposed_filename)
    destinations: list[str] = [row.destination_path for row in rows]
    return ProvenMove(destination=own, own=True) if own in destinations else ProvenMove(destination=destinations[0], own=False)


def moved_notice(destination: str, *, failed: bool) -> str:
    """What a row says about a move phaze can prove (phaze-gj5rw). ``failed``: the row has not been reviewed again yet."""
    step = "Review it again, then approve and execute it under this name" if failed else "Approve and execute it under this name"
    return (
        f"phaze's audit log shows that an earlier attempt already moved this file to {destination}. {step}: the file server "
        "checks that the file there is this one, then records the move. If the file is no longer there, nothing is moved "
        "and the rename fails again."
    )


def moved_elsewhere_notice(destination: str, own: str, *, failed: bool) -> str:
    """What a row says when phaze can prove a move to a destination that is not the row's own (phaze-gj5rw)."""
    step = f"Review it again, then edit it to {destination}" if failed else f"Edit it to {destination}"
    return (
        f"phaze's audit log shows that an earlier attempt already moved this file to {destination}, not to {own}. "
        f"{step} and approve and execute it: the file server checks that the file there is this one, then records the "
        "move. Under any other name the rename fails again, because the file is no longer at its old path."
    )


def moved_elsewhere_edit_refusal(destination: str) -> str:
    """Why Edit refuses any destination but the proven one, on a row whose proven move is not to its own destination."""
    return (
        f"phaze's audit log shows that an earlier attempt already moved this file to {destination}. Until phaze records "
        f"that move, this rename can only be changed to {destination}: execute it there first, then rename it again."
    )


def moved_edit_refusal(destination: str) -> str:
    """Why Edit refuses a row reviewed again after a move phaze can prove."""
    return (
        f"phaze's audit log shows that an earlier attempt already moved this file to {destination}. Execute it under this "
        "name first, so phaze records where the file is; its name and folder cannot be changed before that."
    )


def maybe_moved_notice(destination: str, current_path: str) -> str:
    """What a row says when an earlier attempt may have moved the file, with no record that it finished (phaze-gj5rw)."""
    return (
        f"An earlier attempt to move this file to {destination} may have finished: phaze has no record either way. "
        f"Look there first. If the file is there, executing again moves nothing and fails; if it is still at {current_path}, "
        "approve as usual."
    )


async def _ensure_audit_row(session: AsyncSession, proposal: RenameProposal, error: str) -> None:
    """Make sure the audit trail holds ``error``: the agent's FAILED row normally does; when none does, write one."""
    held = await session.scalar(select(ExecutionLog.id).where(ExecutionLog.proposal_id == proposal.id, ExecutionLog.error_message == error).limit(1))
    if held is not None:
        return
    await session.execute(
        insert(ExecutionLog)
        .values(
            id=uuid.uuid5(_AUDIT_ROW_NAMESPACE, f"{proposal.id}:{proposal.updated_at.isoformat()}"),
            proposal_id=proposal.id,
            operation="move",
            source_path=proposal.file.current_path,
            destination_path=destination_display(proposal.proposed_path or "", proposal.proposed_filename),
            sha256_verified=False,
            status=ExecutionStatus.FAILED.value,
            error_message=error,
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )


async def _load(session: AsyncSession, proposal_id: uuid.UUID) -> RenameProposal | None:
    return (
        await session.execute(
            select(RenameProposal)
            .options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile))
            .where(RenameProposal.id == proposal_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


_STATUS_WORDS = {
    ProposalStatus.APPROVED: "approved",
    ProposalStatus.REJECTED: "rejected",
    ProposalStatus.EXECUTING: "being moved",
    ProposalStatus.EXECUTED: "already executed",
}


async def review_again(session: AsyncSession, proposal_id: uuid.UUID, expected_updated_at: datetime.datetime) -> RenameProposal:
    """Send a FAILED proposal back to review as PENDING. COMMITS. Raises :class:`ReviewAgainRefusedError`; see the module docstring."""
    locked = (
        await session.execute(
            select(RenameProposal.status, RenameProposal.updated_at, RenameProposal.exec_batch_id)
            .where(RenameProposal.id == proposal_id)
            .with_for_update()
        )
    ).first()
    if locked is None:
        await session.rollback()
        raise ReviewAgainRefusedError("Proposal not found", status_code=404)
    status = ProposalStatus(locked.status)
    if status == ProposalStatus.PENDING:
        await session.rollback()
        proposal = await _load(session, proposal_id)
        if proposal is None:  # pragma: no cover - deleted between the two reads
            raise ReviewAgainRefusedError("Proposal not found", status_code=404)
        return proposal  # a repeat: already back in review, nothing to change
    if status != ProposalStatus.FAILED:
        await session.rollback()
        raise ReviewAgainRefusedError(f"This rename is {_STATUS_WORDS[status]}, not failed, so it cannot be reviewed again. Refresh to see it.")
    if locked.updated_at != expected_updated_at:
        await session.rollback()
        raise ReviewAgainRefusedError("This proposal changed since you loaded it. Refresh to see it before reviewing it again.")
    if locked.exec_batch_id is not None:
        try:
            unfinished = await find_batch_jobs(session, locked.exec_batch_id)
        except BatchJobsUnreadableError as exc:
            await session.rollback()
            raise ReviewAgainRefusedError(
                "phaze could not check whether the Execute batch of this rename has finished. Try again in a minute."
            ) from exc
        if unfinished:
            await session.rollback()
            raise ReviewAgainRefusedError("The Execute batch that tried this rename is still running. Review it again when that batch has finished.")
    proposal = await _load(session, proposal_id)
    if proposal is None:  # pragma: no cover - the row is locked
        raise ReviewAgainRefusedError("Proposal not found", status_code=404)
    error = last_failure_text(proposal)
    context: dict[str, Any] = dict(proposal.context_used or {})
    reason = proposal.reason
    if _is_legacy_failed(proposal):
        reason = None  # the model's words were overwritten by the error; the error is kept below, not shown as "Why"
    if error is not None:
        context[EXECUTION_FAILURE_KEY] = {"error": error}
        await _ensure_audit_row(session, proposal, error)
    try:
        await session.execute(
            update(RenameProposal)
            .where(
                RenameProposal.id == proposal_id,
                RenameProposal.status == ProposalStatus.FAILED.value,
                RenameProposal.updated_at == expected_updated_at,
            )
            .values(
                status=ProposalStatus.PENDING.value,
                exec_batch_id=None,
                exec_started_at=None,
                # phaze-ys1oo: back in review, so the old approval's content is not inherited by the next approval.
                approved_sha256=None,
                sent_back_reason=None,
                reason=reason,
                context_used=context,
                # clock_timestamp, not now(): the new version must differ from every token minted before it, even one minted
                # earlier in the same transaction (now() is the transaction start).
                updated_at=func.clock_timestamp(),
            )
        )
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ReviewAgainRefusedError("This file already has another proposal waiting for review. Review that one; this one stays failed.") from exc
    revived = await _load(session, proposal_id)
    if revived is None:  # pragma: no cover - committed just now
        raise ReviewAgainRefusedError("Proposal not found", status_code=404)
    return revived
