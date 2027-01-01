"""Agent proposal endpoints: the pre-move claim check, and the proposal-status transition.

POST /api/internal/agent/proposals/{proposal_id}/claim (phaze-hbfms) -- see :func:`claim_proposal_for_execution`.

PATCH /api/internal/agent/proposals/{proposal_id}/state -- proposal-status transition (Phase 26 D-28; Phase 86 SIDECAR-03 cutover).

Allowed transitions (derived from ``phaze.models.proposal.TRANSITIONS``, the single source of truth):
  ProposalStatus.EXECUTING -> {EXECUTED, FAILED}   (a row claimed at dispatch, phaze-jm3z5)
  ProposalStatus.APPROVED  -> {EXECUTED, FAILED}   (a late report on a row its batch released, or a job queued
                                                   before EXECUTING existed -- only with audit-log evidence that the
                                                   move started, else 409: phaze-7c4gr, review R1 F5)

Side effect on the FileRecord (when body.file_state is provided):
  EXECUTED + file_state="moved"     -> FileRecord.current_path=body.current_path (the real move destination)
The proposal->FileRecord.state cascade was removed in Phase 86 (SIDECAR-03): the handler no
longer mirrors the proposal outcome into FileRecord.state. The response `file_state` is now a
byte-for-byte echo of the request's `body.file_state` (the only caller discards it), so the wire
contract is unchanged.

Same-state PATCH (e.g., EXECUTED -> EXECUTED): 200 idempotent no-op (per D-28).
Other transitions: 409 with detail `"illegal transition {cur} -> {new}"`.

A report that names its batch (``body.batch_id``, phaze-d3m3b): the row's outcome follows the evidence, not the order
of the reports (:func:`_judge_batch_report`):
  FAILED from a batch that does not hold the row now (the row is not EXECUTING under that batch) -> 409, logged
  FAILED -> EXECUTED (a late success after another job's failure) -> only with the same audit-log proof a late report
                                                   on a released row needs (:func:`_approved_report_has_evidence`), else
                                                   409; the stored failure text is cleared
A report without ``batch_id`` comes from an agent older than the field and is handled as it was before.
proposal_id not found: 404.

Joint update is atomic: ONE session.commit() at the end of the handler.
RESEARCH Pitfall 6 (joint partial-commit): violated only by inserting an extra
commit between row mutations.

This module deliberately omits `from __future__ import annotations` so FastAPI
can resolve `Annotated[AsyncSession, Depends(get_session)]` at app-build time
(matches the agent_execution.py / agent_auth.py convention).
"""

from typing import TYPE_CHECKING, Annotated, Any, cast
import unicodedata
import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from phaze.database import get_session
from phaze.enums.execution import ExecutionStatus
from phaze.models.agent import Agent
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal, allowed_from
from phaze.routers.agent_auth import get_authenticated_agent
from phaze.schemas.agent_proposals import (
    ALREADY_EXECUTED_BY_THIS_BATCH,
    RECOVERED_MOVE_OPERATION,
    PriorMove,
    ProposalClaimAnswer,
    ProposalExecutionClaim,
    ProposalStatePatch,
    ProposalStateResponse,
    destination_display,
)
from phaze.services.execution_evidence import save_proofs_before_unstarted_release
from phaze.services.file_path_locks import lock_file_paths, point_row_at_current_path
from phaze.services.pg_text import sanitize_pg_text
from phaze.services.proposal_review_again import CLAIM_REFUSAL_PREFIX, EXECUTION_FAILURE_KEY
from phaze.services.stage_status import dedup_resolved_clause


router = APIRouter(prefix="/api/internal/agent/proposals", tags=["agent-internal"])
logger = structlog.get_logger(__name__)

if TYPE_CHECKING:
    from sqlalchemy.engine import CursorResult


# D-28 allowed transitions: the agent may only REPORT an outcome, so the targets are the two terminal
# statuses, and each target's from-states come from the model's TRANSITIONS table (phaze-jm3z5) --
# EXECUTING for a row claimed at dispatch, and APPROVED for a job queued before that claim existed
# (the deploy-boundary case the epic's design keeps landing). Nothing else reaches either target.
_PROPOSAL_TRANSITIONS: dict[ProposalStatus, frozenset[ProposalStatus]] = {
    source: frozenset(target for target in (ProposalStatus.EXECUTED, ProposalStatus.FAILED) if source in allowed_from(target))
    for source in ProposalStatus
    if source in allowed_from(ProposalStatus.EXECUTED) | allowed_from(ProposalStatus.FAILED)
}

# phaze-d55hu: bound the persisted failure detail to the same wire bound the sibling failure
# writers use (agent_metadata.py / agent_analysis.py `_ERROR_MESSAGE_MAX`). Its destination (since phaze-gj5rw the
# `execution_failure` entry of `RenameProposal.context_used`, JSONB; `RenameProposal.reason` before)
# is unbounded (wire_bounds rule 2 forbids a wire `max_length` cap on it --
# `tests/shared/schemas/test_wire_bounds_contract.py` registers this exact field as a deliberate
# exception), so this is the DoS-via-huge-string guard, not a column-width echo.
_ERROR_MESSAGE_MAX = 2000


@router.post(
    "/{proposal_id}/claim",
    status_code=status.HTTP_204_NO_CONTENT,
    description=(
        "204 when the proposal is still claimed for this batch with this reviewed destination; 200 with the earlier "
        "finished move when the audit log has one; 409 otherwise."
    ),
)
async def claim_proposal_for_execution(
    proposal_id: uuid.UUID,
    body: ProposalExecutionClaim,
    agent: Annotated[Agent, Depends(get_authenticated_agent)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Answer the agent's last question before it touches a file: is this proposal still mine to move? (phaze-hbfms).

    Review R1 F1, agent half. The execute job is frozen at dispatch, and the agent's only report used
    to come AFTER the move, so a proposal the controller no longer wanted moved was moved anyway and
    the 409 arrived too late to stop anything. ``tasks/execution._execute_one`` now asks here first.

    204 only when the row is ``executing``, its ``exec_batch_id`` is the job's batch, and its reviewed
    ``proposed_filename`` and ``proposed_path`` (NULL folded to ``""``, as dispatch folds it) equal
    what the job is about to write. Every other answer is a 409 whose detail names the reason -- the
    agent records it on the proposal's audit row and moves on to the next proposal:

    * the row is gone (404 would be indistinguishable from a controller that predates this route,
      which the agent must treat as "fail the job closed", so a missing row is a 409 instead);
    * the row is not ``executing`` -- released back to ``approved`` and perhaps re-reviewed, or
      already terminal;
    * the row is claimed by a different batch (released and re-dispatched);
    * the destination differs from the job's.

    403, before any state is read, when the proposal's file belongs to another agent -- the same
    cross-tenant guard as the state PATCH below, so a leaked id cannot be probed by 409 detail.

    phaze-o63kv: a 204 is also the moment the row's move BEGINS, so the answer is now a write. One
    conditional ``UPDATE`` re-asserts every condition above and stamps ``exec_started_at``; cancelling
    a batch releases only rows where that stamp is NULL. The two statements serialize on the row, so
    either the claim stamps first (cancel leaves the row ``executing`` and the move finishes and
    reports), or the cancel releases first (the stamp matches nothing and this answers 409). The
    stamp is ``COALESCE``-d, so asking again for a row this batch already started -- a retry after a
    lost response, or an SAQ replay -- is the same 204 with the first stamp kept. Wire shape unchanged:
    an agent built before this bead parses the same 204 / 409 / 403, and a controller built before it
    answered the same codes without the stamp (deploy the controller first, as phaze-hbfms says).

    phaze-lolyg: a copy set aside on the Duplicates page is not moved. The guarantee, in plain words:
    if the set-aside is committed before this check answers, the file does not move; if it is committed
    after this check said 204, the move has begun and it finishes and reports normally. The stamping
    UPDATE carries the condition, so it is decided at the write. A row whose move this batch already
    began (``exec_started_at`` set: a retry after a lost 204, or an SAQ replay) is answered 204 again
    whatever happened since, with its first stamp kept, so a begun move is never stranded.

    The refusal is the one 409 that WRITES. Every other refusal means the row is no longer this batch's,
    so the agent leaves its state alone; a set-aside row still IS this batch's, and left ``executing``
    it would read as Moving until the stranded-batch reconciler ran. So in the same transaction it is
    released back to ``approved`` (``exec_batch_id`` and ``exec_started_at`` cleared), guarded exactly
    like cancel's release (``executing``, this batch, not started), which keeps the two safe against
    each other: whichever commits first wins and the other matches nothing. The agent records the
    reason as a refused claim; the approval stands and returns to Execute if the group is undone.

    phaze-7c4gr (review R1 F1, F4). Two more answers. A yes for a proposal whose earlier attempt already
    finished a move from the file's current path (a COMPLETED audit row, see :func:`_prior_move`) is a 200
    whose body (:class:`ProposalClaimAnswer`) names that move, so an agent finding the source gone can tell
    "this proposal moved it" from "some file with the same bytes is there". An agent built before this bead
    reads only the status code (``PhazeAgentClient._request`` raises on a non-2xx and the caller discards the
    response), so it ignores the body and behaves exactly as before. And a row this same batch already
    EXECUTED is refused with :data:`ALREADY_EXECUTED_BY_THIS_BATCH`, which the agent skips without counting
    it as a failure.
    """
    # populate_existing: the verdict is about the row as committed NOW, never an identity-map copy a
    # longer-lived session loaded before a dispatch, release or re-review changed it.
    proposal = await session.get(RenameProposal, proposal_id, populate_existing=True)
    if proposal is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="proposal no longer exists")
    file_record = await session.get(FileRecord, proposal.file_id)
    if file_record is None or file_record.agent_id != agent.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="proposal does not belong to authenticated agent")
    stamped = await session.execute(
        update(RenameProposal)
        .where(
            RenameProposal.id == proposal_id,
            RenameProposal.status == ProposalStatus.EXECUTING.value,
            RenameProposal.exec_batch_id == body.batch_id,
            RenameProposal.proposed_filename == body.proposed_filename,
            func.coalesce(RenameProposal.proposed_path, "") == body.proposed_path,
            or_(~dedup_resolved_clause(RenameProposal.file_id), RenameProposal.exec_started_at.is_not(None)),
        )
        .values(exec_started_at=func.coalesce(RenameProposal.exec_started_at, func.now()))
        .returning(RenameProposal.id)
    )
    if stamped.first() is not None:
        prior = await _prior_move(session, proposal_id, file_record.current_path, destination_display(body.proposed_path, body.proposed_filename))
        await session.commit()
        if prior is None:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        return JSONResponse(status_code=status.HTTP_200_OK, content=ProposalClaimAnswer(prior_move=prior).model_dump(mode="json"))
    set_aside = (
        RenameProposal.id == proposal_id,
        RenameProposal.status == ProposalStatus.EXECUTING.value,
        RenameProposal.exec_batch_id == body.batch_id,
        RenameProposal.exec_started_at.is_(None),
        dedup_resolved_clause(RenameProposal.file_id),
    )
    if (await session.execute(select(RenameProposal.id).where(*set_aside))).first() is not None:
        # phaze-yflu8.4, the release rule (its unstarted-release form: this row's move never began). The batch's job rows
        # are locked, and whatever they prove for this row recorded, in this transaction before the release; the lock
        # wait is bounded (``BATCH_JOB_LOCK_TIMEOUT_MS``), so a job row held elsewhere cannot make this answer hang.
        await save_proofs_before_unstarted_release(session, body.batch_id, [proposal_id])
        released = await session.execute(
            update(RenameProposal)
            .where(*set_aside)
            .values(status=ProposalStatus.APPROVED.value, exec_batch_id=None, exec_started_at=None, updated_at=func.now())
            .returning(RenameProposal.id)
        )
        if released.first() is not None:
            await session.commit()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SET_ASIDE_REFUSAL)
    # Refused: name the reason from the row as committed now (the UPDATE above matched nothing, so it wrote nothing).
    proposal = await session.get(RenameProposal, proposal_id, populate_existing=True)
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_claim_refusal_reason(proposal, body))


SET_ASIDE_REFUSAL = "the file was set aside as a duplicate copy on the Duplicates page; its approval is kept"
"""The claim check's answer for a copy set aside before its move began (phaze-lolyg)."""


def _claim_refusal_reason(proposal: RenameProposal | None, body: ProposalExecutionClaim) -> str:
    """Why the claim check refused ``proposal``, in the words the agent records on its audit row."""
    if proposal is None:
        return "proposal no longer exists"
    if proposal.status == ProposalStatus.EXECUTED.value and proposal.exec_batch_id == body.batch_id:
        # phaze-7c4gr (review R1 F4): a second delivery of a job this batch already finished. The agent skips it.
        return ALREADY_EXECUTED_BY_THIS_BATCH
    if proposal.status != ProposalStatus.EXECUTING.value:
        return f"proposal is {proposal.status}, not executing"
    if proposal.exec_batch_id != body.batch_id:
        return "proposal is claimed by a different batch"
    if proposal.proposed_filename != body.proposed_filename:
        return "proposed filename changed since dispatch"
    if (proposal.proposed_path or "") != body.proposed_path:
        return "proposed path changed since dispatch"
    # The row matched every condition when re-read: it changed between the UPDATE and this read.
    return "proposal changed while it was being claimed"


async def _prior_move(session: AsyncSession, proposal_id: uuid.UUID, source_path: str, destination: str) -> PriorMove | None:
    """The audit log's record that an earlier attempt of ``proposal_id`` finished moving the file away from ``source_path``.

    phaze-7c4gr (review R1 F1). Only a COMPLETED row counts: the agent writes one after the move commits on
    disk, and ``services.execution_evidence`` writes one from the job's own commit flag when the job died
    before reporting. An IN_PROGRESS row proves only that an attempt was recorded: an agent writes one for a
    refused claim too, and an attempt that died before touching the file leaves one. A row for ``destination``
    is preferred; otherwise the newest, so the agent can name where phaze last moved the file.
    """
    row = (
        await session.execute(
            select(ExecutionLog.id, ExecutionLog.destination_path, ExecutionLog.operation)
            .where(
                ExecutionLog.proposal_id == proposal_id,
                ExecutionLog.status == ExecutionStatus.COMPLETED.value,
                ExecutionLog.source_path == source_path,
            )
            .order_by(case((ExecutionLog.destination_path == destination, 0), else_=1), ExecutionLog.executed_at.desc(), ExecutionLog.id)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return PriorMove(execution_log_id=row.id, destination_path=row.destination_path, recovered=row.operation == RECOVERED_MOVE_OPERATION)


# The prefix the agent puts on a refused claim's audit row (``tasks/execution._claim``). Such a row records
# that nothing moved, so it is no evidence that a move started.
_CLAIM_REFUSAL_PREFIX = CLAIM_REFUSAL_PREFIX


async def _approved_report_has_evidence(session: AsyncSession, proposal_id: uuid.UUID, file_id: uuid.UUID, body: ProposalStatePatch) -> bool:
    """Whether the audit log shows that a move of this APPROVED proposal really started (phaze-7c4gr, review R1 F5).

    A row is APPROVED with no batch behind it after its batch was cancelled or released. A late report from
    the job that ran it is still true and is accepted; anything else would write a move record that never
    happened. ``executed`` needs this proposal's COMPLETED audit row from the file's current path (to the
    reported destination, when one is sent); ``failed`` needs a FAILED row that is not a refused claim.
    """
    if body.proposal_state == ProposalStatus.EXECUTED.value:
        # The file's current path, read in the query: no file row, no match.
        current_path = select(FileRecord.current_path).where(FileRecord.id == file_id).scalar_subquery()
        rows = (
            await session.execute(
                select(ExecutionLog.destination_path).where(
                    ExecutionLog.proposal_id == proposal_id,
                    ExecutionLog.status == ExecutionStatus.COMPLETED.value,
                    ExecutionLog.source_path == current_path,
                )
            )
        ).scalars()
        # phaze-yflu8.4 (F3): ``body.current_path`` is NFC (``ProposalStatePatch``), while the audit row's destination is
        # the proposal's name as stored, which may be NFD; both sides are compared in NFC.
        reported = body.current_path
        return any(
            reported is None or reported == destination or reported.endswith(f"/{destination}")
            for destination in (unicodedata.normalize("NFC", row) for row in rows)
        )
    found = await session.execute(
        select(ExecutionLog.id)
        .where(
            ExecutionLog.proposal_id == proposal_id,
            ExecutionLog.status == ExecutionStatus.FAILED.value,
            or_(ExecutionLog.error_message.is_(None), ~ExecutionLog.error_message.startswith(_CLAIM_REFUSAL_PREFIX)),
        )
        .limit(1)
    )
    return found.first() is not None


async def _judge_batch_report(
    session: AsyncSession, proposal: RenameProposal, cur: ProposalStatus, new: ProposalStatus, body: ProposalStatePatch
) -> bool:
    """Judge a report that names its batch (phaze-d3m3b, dispatcher rule of 2026-12-31). True: a proven late success corrects a FAILED row.

    The row's outcome follows the evidence, not the order of the reports. Two jobs can move the same proposal: a job of a
    batch the reconciler released (its agent lost Postgres, so it read as dead) and the job of a new Execute. The one that
    loses the race for the destination fails, and its report can arrive first.

    * A ``failed`` report from a batch that does not hold the row now is refused (409). Holding means the row is
      EXECUTING under that batch. Such a report says only that this job did not move the file; the batch that holds the
      row reports its own outcome, and a row released to APPROVED stays approved, so the next Execute tries it again.
      The refusal is not silent: it is logged here, and the attempt's audit row ends FAILED with the report's error --
      by the agent's own audit-log report, or, when that was lost, here (``body.execution_log_id``). The agent takes the
      409 as final: it logs it, does not retry, and still counts the proposal as failed in its batch's progress
      (``tasks/execution._report_failure``).
    * An ``executed`` report on a FAILED row is accepted only with the audit-log proof a late report on a released row
      needs (:func:`_approved_report_has_evidence`, phaze-yflu8.4): this proposal's COMPLETED row from the file's current
      path to the reported destination. Without it: 409, as before.

    A report without ``batch_id`` (an agent older than the field) is not judged here, so it behaves as it did before.
    """
    if body.batch_id is None:
        return False
    if new is ProposalStatus.FAILED and not (cur is ProposalStatus.EXECUTING and proposal.exec_batch_id == body.batch_id):
        error = None if body.error_message is None else sanitize_pg_text(body.error_message)[:_ERROR_MESSAGE_MAX]
        closed = 0
        if body.execution_log_id is not None:
            # The attempt's audit row normally already says FAILED (the agent ends it before it reports); when that report
            # was lost, the refusal ends it here, so the attempt never stays IN_PROGRESS. Only this proposal's row, and
            # only while it is open: a terminal row is never rewritten.
            result = await session.execute(
                update(ExecutionLog)
                .where(
                    ExecutionLog.id == body.execution_log_id,
                    ExecutionLog.proposal_id == proposal.id,
                    ExecutionLog.status.in_((ExecutionStatus.PENDING.value, ExecutionStatus.IN_PROGRESS.value)),
                )
                .values(status=ExecutionStatus.FAILED.value, error_message=error)
            )
            closed = cast("CursorResult[Any]", result).rowcount
        await session.commit()  # the audit row, and nothing else: the proposal row is not touched
        logger.warning(
            "agent proposal state: a failure report from a batch that does not hold the row was refused",
            proposal_id=str(proposal.id),
            report_batch_id=str(body.batch_id),
            row_status=cur.value,
            row_batch_id=None if proposal.exec_batch_id is None else str(proposal.exec_batch_id),
            execution_log_id=None if body.execution_log_id is None else str(body.execution_log_id),
            audit_row_closed_here=bool(closed),
            error=error,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"batch {body.batch_id} does not hold this proposal ({cur.value}); its failure report is refused",
        )
    if cur is ProposalStatus.FAILED and new is ProposalStatus.EXECUTED:
        if not await _approved_report_has_evidence(session, proposal.id, proposal.file_id, body):
            return False
        logger.warning(
            "agent proposal state: a late success with proof corrects a FAILED row",
            proposal_id=str(proposal.id),
            report_batch_id=str(body.batch_id),
            current_path=body.current_path,
        )
        return True
    return False


@router.patch(
    "/{proposal_id}/state",
    status_code=status.HTTP_200_OK,
    response_model=ProposalStateResponse,
    description="Proposal status transition, plus an optional FileRecord.current_path update, in one transaction.",
)
async def patch_proposal_state(
    proposal_id: uuid.UUID,
    body: ProposalStatePatch,
    agent: Annotated[Agent, Depends(get_authenticated_agent)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ProposalStateResponse:
    """Proposal status transition, plus an optional FileRecord.current_path update, in one transaction (D-28; Phase 86 SIDECAR-03)."""
    # 404 if proposal_id does not exist.
    #
    # phaze-jlu6: take a row lock (SELECT ... FOR UPDATE) so the read-check-write transition guard
    # is atomic. Without it two concurrent PATCHes (the phaze-fa2p double-dispatch: one job reports
    # EXECUTED, the other FAILED) both read cur=EXECUTING, both pass the EXECUTING->{EXECUTED,FAILED}
    # guard, and the last committer silently overwrites the winner -- a FAILED row whose file has
    # actually moved. Locking the proposal row serializes the two: the loser blocks until the winner
    # commits, then re-reads status=EXECUTED/FAILED, and its now-terminal from-state fails the guard
    # (409) instead of clobbering the authoritative record.
    #
    # phaze-9sftf.4: the new current path's lock comes first, before the proposal row lock. Path locks
    # are per bucket, so an in-flight scan chunk of this agent almost always holds this one; waiting for it
    # while holding no row lock keeps the one order (services/file_path_locks.py), and
    # point_row_at_current_path below re-takes the same key without waiting (agent.id is the file's
    # agent_id, or the 403 below answers first).
    if body.file_state is not None and body.current_path is not None:
        await lock_file_paths(session, [(agent.id, body.current_path)])
    proposal = await session.get(RenameProposal, proposal_id, with_for_update=True)
    if proposal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="proposal not found")

    # W1 / T-26-08-S2: cross-tenant guard. Load FileRecord.agent_id and reject if
    # the proposal's file belongs to a different agent than the authenticated one.
    # Single-operator deployment makes this low-impact today, but the structural
    # check matters for future multi-tenant. Returns 403 BEFORE state-machine logic
    # so a leaked proposal_id cannot be probed via 409 timing.
    file_record = await session.get(FileRecord, proposal.file_id)
    if file_record is not None and file_record.agent_id != agent.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="proposal does not belong to authenticated agent",
        )

    cur = ProposalStatus(proposal.status)
    new = ProposalStatus(body.proposal_state)

    # Same-state PATCH is idempotent 200 no-op (D-28 invariant). Echo current row
    # state without DB writes -- the SAQ retry's previous successful PATCH already
    # persisted the canonical state, so we just report it back.
    if cur == new:
        # Pure replay: no outcome was requested, so echo file_state=None (SIDECAR-03 cutover --
        # the handler no longer reads the FileRecord row's state). current_path is a real path, not a
        # cascade, so it MAY still be echoed from the row.
        current_path_str: str | None = None
        if file_record is not None:
            current_path_str = file_record.current_path
        return ProposalStateResponse(
            proposal_id=proposal_id,
            proposal_state=cur.value,
            file_state=None,
            current_path=current_path_str,
        )

    corrects_failure = await _judge_batch_report(session, proposal, cur, new, body)

    # Disallowed transition: 409 with explicit detail.
    allowed = _PROPOSAL_TRANSITIONS.get(cur, frozenset())
    if new not in allowed and not corrects_failure:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"illegal transition {cur.value} -> {new.value}",
        )
    if cur is ProposalStatus.APPROVED and not await _approved_report_has_evidence(session, proposal_id, proposal.file_id, body):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"no record that a move of this proposal started; {cur.value} -> {new.value} refused",
        )

    # Apply joint mutation in one transaction (Pitfall 6: ONE commit only).
    proposal.status = new.value
    if corrects_failure:
        # The move happened after all: the failure text no longer describes this row. A new dict, so JSONB is written.
        proposal.context_used = {key: value for key, value in (proposal.context_used or {}).items() if key != EXECUTION_FAILURE_KEY}
    if body.error_message is not None:
        # phaze-d55hu: unlike the sibling metadata, analysis, and tag-write failure writers, this assignment used to write
        # `body.error_message` straight into `proposal.reason` (Text). A NUL passes Pydantic
        # string validation (only lone surrogates are rejected there) but PostgreSQL rejects it
        # with `CharacterNotInRepertoireError`, aborting this handler's ONE joint commit (Pitfall
        # 6) -- rolling back BOTH the proposal.status transition and the FileRecord.current_path
        # update below, and 500ing every identical retry. Sanitize BEFORE truncating (stripping
        # can only shorten, so the bound still holds).
        #
        # phaze-gj5rw (review R1 F2): the error goes under its own ``context_used`` key, never into ``reason``. ``reason`` is
        # the model's "Why"; overwriting it lost those words for good, and a row reviewed again then showed the error as the
        # model's reasoning. A new dict, so the JSONB column is written (in-place mutation is not tracked).
        error = sanitize_pg_text(body.error_message)[:_ERROR_MESSAGE_MAX]
        proposal.context_used = {**(proposal.context_used or {}), EXECUTION_FAILURE_KEY: {"error": error}}

    response_file_state: str | None = None
    response_current_path: str | None = None
    duplicates_retired = duplicates_kept = 0

    if body.file_state is not None and file_record is not None:
        # SIDECAR-03 cutover: the proposal outcome is NO LONGER mirrored into the FileRecord row's state.
        # The response echoes the request's file_state (byte-identical wire contract, D-02);
        # current_path is the real move destination and IS still persisted. This comment used to
        # cite "(Pitfall 3)" while nothing on this path normalized anything (phaze-sy8z3) -- the
        # NFC fold now happens in `ProposalStatePatch._nfc_normalize_current_path`, so `body`
        # arrives already in the form every other path writer stores. Named here rather than
        # re-asserted, because a bare rule name at a site that does not implement it is exactly
        # what let this ship.
        response_file_state = body.file_state
        if body.current_path is not None:
            # phaze-g6is1: under the path lock the agent file upsert also takes, so a scan or watcher post
            # of the destination that raced this move cannot leave a second row there.
            settled = await point_row_at_current_path(session, file_record, body.current_path)
            duplicates_retired, duplicates_kept = settled.duplicates_retired, settled.duplicates_kept
            response_current_path = body.current_path
        else:
            response_current_path = file_record.current_path
    # If file_record is None (FK orphan), skip the file update but still update the proposal.
    # This is a data-integrity warning case; the FK constraint should prevent it.

    await session.commit()
    return ProposalStateResponse(
        proposal_id=proposal_id,
        proposal_state=new.value,
        file_state=response_file_state,
        current_path=response_current_path,
        duplicates_retired=duplicates_retired,
        duplicates_kept=duplicates_kept,
    )
