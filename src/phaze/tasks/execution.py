"""SAQ orchestration for approved file execution.

The local filesystem capability lives in :mod:`phaze.tasks.execution_filesystem`.
This module owns SAQ job metadata, API audit/report ordering, per-proposal
isolation, and the terminal progress token whose loss must make SAQ replay the
job. Every filesystem operation goes through one ``FilesystemPrimitives`` object:
a plain ``LocalFilesystemPrimitives``, unless a test hands in its own as
``ctx["filesystem_primitives"]``. Nothing in production sets that key.

The task reads paths from its payload and never imports application ORM models,
the database layer, or SQLAlchemy (D-23 and the agent import-boundary guard).
Filesystem failures remain isolated per proposal. A committed move's inventory
report must succeed before its progress acknowledgement; either lost report or
lost ``sub_batch_terminal`` event raises for replay.

Before touching a proposal's file the task asks the controller whether that
proposal is still claimed for this batch with this destination (phaze-hbfms,
:func:`_claim_refusal`). A 409 is that one proposal's outcome -- recorded with its
reason, nothing moved, the job carries on with the next proposal. Any other
answer, a 404 from a controller older than the check above all, fails the job
closed before the file is touched.

A move that finished but whose reports were lost (phaze-7c4gr, review R1 F1). The job writes
``moved:<proposal_id>`` right after the commit and, in the same write, pins its SAQ ttl to 0, so the
row and that flag outlive the job; the controller copies the flag into the audit log
(``services.execution_evidence``). When the batch is released and the proposal re-dispatched, the
fresh job finds the source gone; the claim answer names the recorded move, and the job adopts it
only when the destination holds the file's bytes (:func:`_settle_missing_source`). Without that
record it fails visibly, naming the destination, and touches no other file's row.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import stat
from typing import TYPE_CHECKING, Any, Literal, cast
import uuid

import structlog

from phaze.config import AgentSettings, get_settings
from phaze.constants import EXECUTE_JOB_HEARTBEAT_SEC
from phaze.enums.execution import ExecutionStatus
from phaze.schemas.agent_exec_batches import BATCH_NOT_FOUND_DETAIL, ExecBatchProgressPayload
from phaze.schemas.agent_execution import ExecutionLogCreate, ExecutionLogPatch
from phaze.schemas.agent_proposals import (
    ALREADY_EXECUTED_BY_THIS_BATCH,
    MISSING_SOURCE_PHRASE,
    PriorMove,
    ProposalExecutionClaim,
    ProposalStatePatch,
    destination_display,
)
from phaze.schemas.agent_tasks import (
    EXEC_LOG_ID_PREFIX,
    EXEC_MOVED_FLAG_PREFIX,
    EXEC_TTL_BEFORE_PIN_KEY,
    ExecuteApprovedBatchPayload,
    ExecuteBatchProposalItem,
)
from phaze.services.agent_client import AgentApiClientError
from phaze.tasks import execution_filesystem as _filesystem


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from phaze.services.agent_client import PhazeAgentClient


logger = structlog.get_logger(__name__)

FailedAtStep = _filesystem.FailedAtStep
_MoveStep = _filesystem.MoveStep

_MOVED_FLAG_PREFIX = EXEC_MOVED_FLAG_PREFIX
_MOVE_INTENT_PREFIX = "move_intent_hash:"
# phaze-yflu8.4 (independent check, finding 2): what was at the destination when the intent hash was taken, written in
# the SAME ``job.update`` as the hash and never apart from it. The hash proves what the source was; only this says
# whether a file found at the destination on a replay can be this job's. See ``_destination_state_at_intent``.
_MOVE_INTENT_DEST_PREFIX = "move_intent_dest:"
_DEST_ABSENT = "absent"
_DEST_SAME_FILE = "same_file"
_DEST_OURS = "ours"
_DEST_OCCUPIED = "occupied"
_DEST_UNKNOWN = "unknown"
_DEST_STATES_THAT_PROVE = frozenset({_DEST_ABSENT, _DEST_SAME_FILE, _DEST_OURS})
_UNPROVEN_DEST_WHY = {
    _DEST_OCCUPIED: "already held a file before this job's first write",
    _DEST_UNKNOWN: "could not be read before this job's first write",
    None: "was not checked before this job's first write (an intent written by an older agent)",
}
_CLAIM_REFUSED_PREFIX = "claim_refused:"
# phaze-7c4gr: the job's SAQ ``ttl`` before the first ``moved:`` flag pinned it to 0 (keep the row forever). A job
# that dies with a committed move unreported keeps its row, flags included, until the controller has copied them
# into the audit log (``services.execution_evidence``); a job that returns normally gets this value back.
TTL_BEFORE_PIN_KEY = EXEC_TTL_BEFORE_PIN_KEY

# How many SAQ heartbeat touches fit in one heartbeat deadline (phaze-3me4j). 3 tolerates a dropped
# touch, the same cadence ``process_file`` keeps (``tasks/functions._HEARTBEAT_TOUCHES_PER_DEADLINE``).
_HEARTBEAT_TOUCHES_PER_DEADLINE = 3

# The progress event's ``failed_at_step`` for a proposal the controller refused before any file
# operation. Not a ``FailedAtStep``: those name steps of a move, and this proposal never began one.
_CLAIM_STEP: Literal["claim"] = "claim"


class ExecCommittedReportError(RuntimeError):
    """A committed move needs report-only replay, never a failed-move report."""


class ExecOutcomePersistenceError(RuntimeError):
    """Write-ahead identity or a terminal failure needs persistence before acknowledgement."""


class ExecUnprovenReplayError(RuntimeError):
    """A replay found the source gone and a file at the destination that this job's intent cannot vouch for."""


class ExecBatchTerminalReportError(RuntimeError):
    """The sub-batch completion event could not be delivered, so SAQ must replay."""


class ExecClaimUnavailableError(RuntimeError):
    """The controller gave no claim verdict (404, auth, 5xx, transport), so nothing may move (phaze-hbfms).

    A 404 means a controller older than the claim route: the agent was deployed first. Moving
    anyway would reopen review R1 F1; failing that one proposal terminally would strand an
    operator's approval over a rollout-order mistake. So the job fails before the file is touched,
    and SAQ's retry or dead letter costs availability, never integrity -- the same trade the
    ``source_path`` wire rename makes (``schemas/agent_tasks.ExecuteBatchProposalItem``).
    """


# One process-wide instance, as the engine has always had: ``fsync_directory`` warns once per
# directory for the life of the process. A test hands in its own as ``ctx["filesystem_primitives"]``.
_DEFAULT_FILESYSTEM_PRIMITIVES: _filesystem.FilesystemPrimitives = _filesystem.LocalFilesystemPrimitives()


def _moved_flag_key(proposal_id: uuid.UUID) -> str:
    return f"{_MOVED_FLAG_PREFIX}{proposal_id}"


def _classify_failure_step(current_step: FailedAtStep, exc: BaseException) -> FailedAtStep:
    if "sha256 mismatch" in str(exc):
        return "verify"
    return current_step


async def _ensure_start_log(api: PhazeAgentClient, start_log: ExecutionLogCreate, *, start_logged: bool) -> bool:
    """Re-create a missing write-ahead audit row before the terminal patch."""
    if start_logged:
        return True
    try:
        await api.post_execution_log(start_log)
    except Exception as exc:
        logger.error(
            "execute_approved_batch: audit row for %s could not be created -- this committed move will have NO audit trail: %s",
            start_log.proposal_id,
            exc,
        )
        return False
    logger.info(
        "execute_approved_batch: recovered the missing audit row for %s before its terminal report",
        start_log.proposal_id,
    )
    return True


def _report_progress_failure(item: ExecuteBatchProposalItem, is_last: bool, exc: BaseException) -> None:
    """Swallow telemetry loss but raise when the sub-batch completion event is lost.

    Except when the batch is gone (phaze-d3m3b): the progress route's own 404 (``BATCH_NOT_FOUND_DETAIL``) means the
    controller has no hash for it -- it expired, or the batch was released long ago and a late job of it is only now
    ending. Nothing counts that batch any more and a replay gets the same 404, so the event is final: logged, not
    raised, and the job is not failed for it. Any other 404 (a route that is not there, a proxy) raises as before.
    """
    if not is_last:
        logger.warning("execute_approved_batch: progress POST failed for %s: %s", item.proposal_id, exc)
        return
    if isinstance(exc, AgentApiClientError) and exc.status_code == 404 and exc.detail == BATCH_NOT_FOUND_DETAIL:
        logger.warning(
            "execute_approved_batch: the batch of %s is gone (no hash on the controller); its completion event is dropped: %s",
            item.proposal_id,
            exc,
        )
        return
    logger.error(
        "execute_approved_batch: sub-batch terminal completion event lost for %s: %s -- failing the job so SAQ replays it",
        item.proposal_id,
        exc,
    )
    msg = f"sub_batch_terminal progress POST failed for proposal {item.proposal_id}: {exc}"
    raise ExecBatchTerminalReportError(msg) from exc


@dataclass(frozen=True)
class _ClaimVerdict:
    """The controller's answer to the pre-move claim check, as this job acts on it."""

    refusal: str | None = None
    # phaze-7c4gr (review R1 F4): this batch already executed the proposal; a second delivery skips it.
    already_executed: bool = False
    # phaze-7c4gr (review R1 F1): an earlier attempt of this proposal finished a move, per the controller's audit log.
    prior_move: PriorMove | None = None


@dataclass
class _ReportContext:
    """Per-proposal API/reporting values shared by both terminal paths."""

    api: PhazeAgentClient
    item: ExecuteBatchProposalItem
    execution_log_id: uuid.UUID
    progress_request_id: uuid.UUID
    payload: ExecuteApprovedBatchPayload
    is_last: bool
    start_log: ExecutionLogCreate


async def _finalize_execution_log(
    ctx: _ReportContext,
    patch: ExecutionLogPatch,
    *,
    start_logged: bool,
    terminal_label: str,
) -> bool:
    start_logged = await _ensure_start_log(ctx.api, ctx.start_log, start_logged=start_logged)
    try:
        await ctx.api.patch_execution_log(ctx.execution_log_id, patch)
    except Exception as patch_exc:
        logger.warning(
            "execute_approved_batch: could not patch %s log for %s: %s",
            terminal_label,
            ctx.item.proposal_id,
            patch_exc,
        )
    return start_logged


async def _post_exec_batch_progress_terminal(
    ctx: _ReportContext,
    *,
    terminal_step: Literal["deleted", "failed", "skipped"],
    failed_at_step: FailedAtStep | Literal["claim"] | None = None,
) -> None:
    try:
        await ctx.api.post_exec_batch_progress(
            ctx.payload.batch_id,
            ExecBatchProgressPayload(
                request_id=ctx.progress_request_id,
                batch_id=ctx.payload.batch_id,
                agent_id=ctx.payload.agent_id,
                sub_batch_index=ctx.payload.sub_batch_index,
                proposal_id=ctx.item.proposal_id,
                terminal_step=terminal_step,
                failed_at_step=failed_at_step,
                sub_batch_terminal=ctx.is_last,
            ),
        )
    except Exception as progress_exc:
        _report_progress_failure(ctx.item, ctx.is_last, progress_exc)


async def _report_success(
    ctx: _ReportContext,
    proposed: Path,
    *,
    start_logged: bool,
    sha_verified: bool,
) -> None:
    await _finalize_execution_log(
        ctx,
        ExecutionLogPatch(status=ExecutionStatus.COMPLETED, sha256_verified=sha_verified),
        start_logged=start_logged,
        terminal_label="completed",
    )
    try:
        await ctx.api.patch_proposal_state(
            ctx.item.proposal_id,
            ProposalStatePatch(proposal_state="executed", file_state="moved", current_path=str(proposed), batch_id=ctx.payload.batch_id),
        )
    except Exception as report_exc:
        logger.error(
            "execute_approved_batch: move committed but reporting executed state failed for %s: %s",
            ctx.item.proposal_id,
            report_exc,
        )
        raise ExecCommittedReportError("committed move inventory report was not acknowledged") from report_exc
    await _post_exec_batch_progress_terminal(ctx, terminal_step="deleted")


async def _report_failure(
    ctx: _ReportContext,
    failed_step: FailedAtStep,
    formatted_error: str,
    *,
    start_logged: bool,
) -> None:
    await _finalize_execution_log(
        ctx,
        ExecutionLogPatch(status=ExecutionStatus.FAILED, error_message=formatted_error),
        start_logged=start_logged,
        terminal_label="failed",
    )
    try:
        await ctx.api.patch_proposal_state(
            ctx.item.proposal_id,
            ProposalStatePatch(
                proposal_state="failed",
                file_state=None,
                error_message=formatted_error,
                batch_id=ctx.payload.batch_id,
                execution_log_id=ctx.execution_log_id,
            ),
        )
    except AgentApiClientError as refused:
        # phaze-d3m3b: a 409 is final -- most often this batch was released and another batch holds the row now, which
        # reports its own outcome. Not retried and not raised; the controller has ended this attempt's audit row.
        logger.warning("execute_approved_batch: the controller refused the failure report for %s: %s", ctx.item.proposal_id, refused)
    except Exception as report_exc:
        logger.error("execute_approved_batch: failed to report failure for %s: %s", ctx.item.proposal_id, report_exc)
    await _post_exec_batch_progress_terminal(ctx, terminal_step="failed", failed_at_step=failed_step)


async def _report_claim_refused(ctx: _ReportContext, reason: str) -> None:
    """Record a refused claim: an audit row with the reason, and a failed progress event -- never a proposal state.

    The proposal's state is deliberately NOT patched. The controller refused because the row is no
    longer this job's -- released to ``approved``, re-reviewed, or claimed by another batch -- and a
    ``failed`` report would either 409 or, on a row released back to ``approved``, turn the
    operator's live approval into a terminal FAILED that nothing can leave.
    """
    await _finalize_execution_log(
        ctx,
        ExecutionLogPatch(status=ExecutionStatus.FAILED, error_message=reason),
        start_logged=False,
        terminal_label="refused",
    )
    await _post_exec_batch_progress_terminal(ctx, terminal_step="failed", failed_at_step=_CLAIM_STEP)


async def _claim(
    api: PhazeAgentClient,
    item: ExecuteBatchProposalItem,
    payload: ExecuteApprovedBatchPayload,
    job: Any | None,
) -> _ClaimVerdict:
    """Ask the controller whether ``item`` is still this batch's to move; a verdict with no refusal means yes.

    The job is frozen at dispatch, so without this ask the controller's only answer would come in reply
    to the post-move report, after the file had already moved.

    Replay never re-asks for a proposal whose file work began. A proposal whose ``moved:`` or ``move_intent_hash:`` key
    is in the job's metadata passed this check on an earlier attempt and may already be on disk at
    its destination; its proposal row stays ``executing`` until this job reports, so re-asking could
    only refuse a move that has already happened and leave it unreported. The same holds for a
    ``failed_step:`` key, whose failure report is replayed as it was recorded. A refusal is persisted
    under ``claim_refused:`` and replayed from there, so a refused proposal is asked once. A proposal
    with none of these keys never reached its first file operation, so it is asked again -- the check
    is a read, and a fresh answer before the first write is the safer one.

    phaze-7c4gr. A refusal whose detail is :data:`ALREADY_EXECUTED_BY_THIS_BATCH` is not persisted: it is a
    second delivery of a job this batch already finished, and asking again gives the same answer. A yes may
    carry the controller's record of an earlier finished move (``prior_move``), which only a missing source
    consults (:func:`_settle_missing_source`).
    """
    job_meta = dict(getattr(job, "meta", None) or {}) if job is not None else {}
    refused_key = f"{_CLAIM_REFUSED_PREFIX}{item.proposal_id}"
    if refused_key in job_meta:
        return _ClaimVerdict(refusal=str(job_meta[refused_key]))
    if _move_began_in_this_job(item, job_meta):
        return _ClaimVerdict()
    claim = ProposalExecutionClaim(batch_id=payload.batch_id, proposed_path=item.proposed_path, proposed_filename=item.proposed_filename)
    try:
        answer = await api.claim_execution_proposal(item.proposal_id, claim)
    except AgentApiClientError as exc:
        if exc.status_code != 409:
            raise ExecClaimUnavailableError(f"claim check for proposal {item.proposal_id} gave no verdict: {exc}") from exc
        if exc.detail == ALREADY_EXECUTED_BY_THIS_BATCH:
            logger.info("execute_approved_batch: proposal %s was already executed by this batch; skipped", item.proposal_id)
            return _ClaimVerdict(already_executed=True)
        reason = f"claim: refused by the controller, nothing was moved: {exc.detail or 'no longer claimed for this batch'}"[:500]
    except Exception as exc:
        raise ExecClaimUnavailableError(f"claim check for proposal {item.proposal_id} gave no verdict: {exc}") from exc
    else:
        # ``getattr``: a client from before phaze-7c4gr returns ``None`` for a yes, which carries no earlier move.
        return _ClaimVerdict(prior_move=getattr(answer, "prior_move", None))
    logger.warning("execute_approved_batch: proposal %s not moved: %s", item.proposal_id, reason)
    if job is not None:
        updated_job_meta = dict(getattr(job, "meta", None) or {})
        updated_job_meta[refused_key] = reason
        try:
            await job.update(meta=updated_job_meta)
        except Exception as persist_exc:
            raise ExecOutcomePersistenceError("claim refusal metadata was not acknowledged") from persist_exc
    return _ClaimVerdict(refusal=reason)


def _move_began_in_this_job(item: ExecuteBatchProposalItem, job_meta: dict[str, Any]) -> bool:
    """Whether an earlier attempt of THIS job reached ``item``'s first file operation (its keys are in the job's metadata)."""
    return any(f"{prefix}{item.proposal_id}" in job_meta for prefix in (_MOVED_FLAG_PREFIX, _MOVE_INTENT_PREFIX, "failed_step:"))


def _destination_state_at_intent(primitives: _filesystem.FilesystemPrimitives, source: Path, destination: Path, proposal_id: uuid.UUID) -> str:
    """What is at ``destination`` before this job's first write, for the intent (``_MOVE_INTENT_DEST_PREFIX``).

    ``absent``: nothing. ``same_file``: the source's own entry (a hard link, or a case-only rename), which a commit
    of ours only unlinks the source from. ``ours``: this proposal's commit marker is there, so the copy is the one an
    earlier job published, which this job reclaims. ``occupied``: anything else; our move refuses to overwrite it, so
    no commit of ours can follow, and a replay that finds the source gone cannot tell it from this file.
    ``unknown``: it could not be read (permission, a stale mount); a replay treats it as ``occupied``, never as absent.
    """
    try:
        try:
            destination.lstat()
        except FileNotFoundError:
            return _DEST_ABSENT
        if primitives.is_same_file(source, destination):
            return _DEST_SAME_FILE
        if primitives.commit_marker_present(destination, proposal_id):
            return _DEST_OURS
    except OSError:
        return _DEST_UNKNOWN
    return _DEST_OCCUPIED


def _refuse_an_unproven_replay(
    item: ExecuteBatchProposalItem, scan_roots: list[str], primitives: _filesystem.FilesystemPrimitives, dest_state: object, step: _MoveStep
) -> None:
    """Raise when the source is gone and a file is at the destination that this job's intent cannot vouch for.

    A marker of this proposal at the destination is left to the engine, which has always adopted it (an older
    agent's cross-filesystem move that died before removing its marker); no flag is written for it. The reason
    carries "the source is missing", the words Review again reads as "a move that may have happened: look there first".
    """
    source, root = primitives.resolve_containment(item.source_path, scan_roots)
    destination = primitives.resolve_destination(item, source, root, scan_roots)
    if source.exists() or not destination.exists() or primitives.commit_marker_present(destination, item.proposal_id):
        return
    step.current = "verify"
    why = _UNPROVEN_DEST_WHY.get(dest_state if isinstance(dest_state, str) else None, _UNPROVEN_DEST_WHY[_DEST_UNKNOWN])
    msg = f"the source is missing, and the destination {why}, so phaze cannot prove this file was moved there; nothing was adopted: {destination}"
    raise ExecUnprovenReplayError(msg)


async def _compute_proposed(
    item: ExecuteBatchProposalItem,
    scan_roots: list[str],
    job: Any | None,
    step: _MoveStep,
    primitives: _filesystem.FilesystemPrimitives,
) -> Path:
    """Persist source identity before mutation, then retain committed SAQ corroboration.

    The intent (phaze-yflu8.4, independent check, finding 2). Before its first write, a job stores the source's
    hash AND what was at the destination (:func:`_destination_state_at_intent`), in one ``job.update``; a retry keeps
    both as stored. On a replay that finds the source gone and a file at the destination, the stored hash counts as
    proof that this job moved it there -- for the engine's replay check, the report and the ``moved:`` flag -- only
    when the destination was absent, the source's own entry, or this proposal's marked copy. Otherwise the proposal
    ends FAILED naming the destination (:func:`_refuse_an_unproven_replay`). An intent without the destination state
    (an older agent's) is treated as occupied: it costs only a job killed between its commit and its flag write.

    The case that stays open: the destination is absent at intent time, then somebody else puts identical bytes
    there and deletes the source before the retry. The hash matches, and that file is counted as this job's move.
    """
    job_meta = dict(getattr(job, "meta", None) or {}) if job is not None else {}
    intent_key = f"{_MOVE_INTENT_PREFIX}{item.proposal_id}"
    dest_key = f"{_MOVE_INTENT_DEST_PREFIX}{item.proposal_id}"
    intent_hash = job_meta.get(intent_key)
    had_intent = intent_hash is not None
    hashed_now = False
    moved = job_meta.get(_moved_flag_key(item.proposal_id)) is not None
    intent_proves = had_intent and job_meta.get(dest_key) in _DEST_STATES_THAT_PROVE
    if had_intent and not intent_proves and not moved:
        _refuse_an_unproven_replay(item, scan_roots, primitives, job_meta.get(dest_key), step)
    if job is not None and intent_hash is None and not moved:
        # Write ahead of the destructive operation: a restart between rename and
        # moved:* persistence must still identify THIS proposal's destination.
        source, root = primitives.resolve_containment(item.source_path, scan_roots)
        destination = primitives.resolve_destination(item, source, root, scan_roots)
        # phaze-i2eqh: refuse a name the destination cannot hold before hashing the source,
        # so the failure is attributed to step "copy" and costs no read of a multi-GB set.
        primitives.check_destination_name_fits(destination)
        legacy_marker = not source.exists() and primitives.commit_marker_present(destination, item.proposal_id)
        if not legacy_marker:
            step.current = "verify"
            intent_hash = await _filesystem.offload_io(primitives.hash_move_source, source)
            if item.sha256_hash is not None and intent_hash != item.sha256_hash:
                raise ValueError("sha256 mismatch for move source")
            hashed_now = True
            # The hash and the destination's state are written together, in this one update, and never apart.
            job_meta[intent_key] = intent_hash
            job_meta[dest_key] = _destination_state_at_intent(primitives, source, destination, item.proposal_id)
            try:
                await job.update(meta=job_meta)
            except Exception as exc:
                raise ExecOutcomePersistenceError("move intent metadata was not acknowledged") from exc
    checked_item = item.model_copy(update={"sha256_hash": intent_hash}) if intent_hash is not None else item
    # phaze-3me4j (review R1 F4): the source was read in full just above, so the engine must not
    # read it again to learn the same hash. Only this attempt's own hash counts: a replay's stored
    # intent hash may be hours old, and the engine re-verifies the source against it.
    request = _filesystem.FilesystemMoveRequest(
        item=checked_item,
        scan_roots=scan_roots,
        replay_corroborated=moved or intent_proves,
        source_verified=hashed_now,
    )
    step.current = "copy"
    result = await _filesystem.LocalExecutionFilesystemEngine(primitives).move(request, step)
    # phaze-yflu8.4 (F2): the flag records that THIS proposal's move happened, whichever attempt did it. An attempt
    # whose rename committed knows it; so does a replay the engine let through with our stored intent hash -- it
    # found the source gone and the destination's sha256 equal to the hash this job took before its first write
    # (``checked_item`` carries that hash, and the engine verifies against it). Without the flag, an earlier
    # attempt whose flag write was lost leaves no proof once the batch is released. Nothing else is flagged: bytes at
    # the destination that no intent of ours vouches for, and a replay proven only by a legacy commit marker (the
    # engine adopts that one and this job reports it, but this job's own hash never saw the source). Since the
    # independent check (finding 2), the stored intent proves the replay only with a destination state that says the
    # file there can be this job's (``intent_proves``); every other such replay was refused above.
    if job is not None and not moved and (result.committed_now or intent_proves):
        updated_job_meta = dict(getattr(job, "meta", None) or {})
        updated_job_meta[_moved_flag_key(item.proposal_id)] = "1"
        try:
            await job.update(meta=updated_job_meta, **_pin_ttl(job, updated_job_meta))
        except Exception as exc:
            raise ExecCommittedReportError("committed move metadata was not acknowledged") from exc
    return result.proposed


def _pin_ttl(job: Any, job_meta: dict[str, Any]) -> dict[str, int]:
    """Keep this job's SAQ row until the controller has read its ``moved:`` flags (phaze-7c4gr).

    Returns the ``ttl=0`` keyword for the same ``job.update`` that writes a ``moved:`` flag, and records the
    job's own ttl under :data:`TTL_BEFORE_PIN_KEY` in ``job_meta`` the first time. SAQ deletes a finished row
    ``ttl`` seconds after it finishes (``PostgresQueue._finish``); a dead job's flag is the one proof that THIS
    proposal's move happened, and the batch it belongs to may be released a day later. A job whose ttl is
    already 0 (kept forever by the operator's ``worker_keep_result``) needs no pin.
    """
    ttl = getattr(job, "ttl", None)
    if TTL_BEFORE_PIN_KEY not in job_meta:
        if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl == 0:
            return {}
        job_meta[TTL_BEFORE_PIN_KEY] = str(ttl)
    return {"ttl": 0}


async def _restore_ttl(job: Any) -> None:
    """Give a job that returns normally its own ttl back; every committed move it made has been reported.

    Best effort: the job's work is done and reported, so a lost write must not fail it. ``Queue.update`` sets the
    attribute before it writes, so the worker's own finish still uses the restored ttl; a row left pinned anyway is
    released by the controller's harvest (``services.execution_evidence``).
    """
    stored = dict(getattr(job, "meta", None) or {}).get(TTL_BEFORE_PIN_KEY)
    if stored is None:
        return
    try:
        await job.update(ttl=int(stored))
    except Exception as exc:  # the moves are reported; never turn a finished job into a failed one
        logger.warning("execute_approved_batch: could not restore the job's ttl; the controller's harvest releases its row: %s", exc)


_Outcome = Literal["done", "failed", "skipped"]

_ADOPTED_PREFIX = "adopted:"


async def _execute_one(
    api: PhazeAgentClient,
    item: ExecuteBatchProposalItem,
    scan_roots: list[str],
    payload: ExecuteApprovedBatchPayload,
    is_last: bool,
    execution_log_id: uuid.UUID,
    progress_request_id: uuid.UUID,
    job: Any | None,
    primitives: _filesystem.FilesystemPrimitives,
) -> _Outcome:
    """Execute and report one proposal, isolating ordinary failures to that proposal."""
    sha_verified = item.sha256_hash is not None
    start_log = ExecutionLogCreate(
        id=execution_log_id,
        proposal_id=item.proposal_id,
        operation="move",
        source_path=item.source_path,
        destination_path=destination_display(item.proposed_path, item.proposed_filename),
        sha256_verified=False,
        status=ExecutionStatus.IN_PROGRESS,
    )
    report_ctx = _ReportContext(api, item, execution_log_id, progress_request_id, payload, is_last, start_log)
    job_meta = dict(getattr(job, "meta", None) or {}) if job is not None else {}
    adopted = job_meta.get(f"{_ADOPTED_PREFIX}{item.proposal_id}")
    if adopted is not None:
        # An earlier attempt of this job adopted the finished move; only its report is replayed.
        await _report_adoption(report_ctx, adopted)
        return "done"
    # phaze-hbfms: the claim check precedes every write, the audit row included, so a controller that
    # gives no verdict leaves nothing behind but the job's failure.
    verdict = await _claim(api, item, payload, job)
    if verdict.already_executed:
        await _report_skipped(report_ctx)
        return "skipped"
    if verdict.refusal is not None:
        await _report_claim_refused(report_ctx, verdict.refusal)
        return "failed"
    began_earlier = _move_began_in_this_job(item, job_meta)
    if not began_earlier:
        missing = _missing_source_destination(item, scan_roots, primitives)
        if missing is not None:
            destination, gone = missing
            return await _settle_missing_source(report_ctx, job, destination, verdict.prior_move, primitives, source_gone=gone)
    start_logged = True
    try:
        await api.post_execution_log(start_log)
    except Exception as exc:
        start_logged = False
        logger.warning("execute_approved_batch: could not record start log for %s: %s", item.proposal_id, exc)

    failed_step_key = f"failed_step:{item.proposal_id}"
    failed_error_key = f"failed_error:{item.proposal_id}"
    if failed_step_key in job_meta:
        # A later proposal may force the whole batch to retry. A terminal failed
        # proposal must only replay its reports, even if its transient cause is gone.
        await _report_failure(
            report_ctx,
            cast("FailedAtStep", job_meta[failed_step_key]),
            job_meta[failed_error_key],
            start_logged=start_logged,
        )
        return "failed"

    step = _MoveStep()
    try:
        proposed = await _compute_proposed(item, scan_roots, job, step, primitives)
        await _report_success(report_ctx, proposed, start_logged=start_logged, sha_verified=sha_verified)
        return "done"
    except (ExecBatchTerminalReportError, ExecCommittedReportError, ExecOutcomePersistenceError):
        raise
    except Exception as exc:
        failed_step: FailedAtStep = _classify_failure_step(step.current, exc)
        logger.warning(
            "execute_approved_batch: proposal %s failed at step=%s: %s",
            item.proposal_id,
            failed_step,
            exc,
            exc_info=True,
        )
        # phaze-d3m3b: the source went away while this attempt was moving it (another job of this proposal moved it, or
        # somebody else did). That is the missing-source case, settled by its one rule: adopted only with the recorded
        # proof, else FAILED naming the destination. Not when an earlier attempt of this job began the move (the replay
        # rules above judge that), and not once this attempt has published its own entry there, which may be incomplete.
        if not began_earlier and not step.published and not isinstance(exc, ExecUnprovenReplayError):
            missing = _missing_source_destination(item, scan_roots, primitives)
            if missing is not None:
                destination, gone = missing
                return await _settle_missing_source(
                    report_ctx, job, destination, verdict.prior_move, primitives, start_logged=start_logged, source_gone=gone
                )
        await _fail(report_ctx, job, failed_step, f"{failed_step}: {exc!s}"[:500], start_logged=start_logged)
        return "failed"


async def _fail(ctx: _ReportContext, job: Any | None, failed_step: FailedAtStep, formatted_error: str, *, start_logged: bool) -> None:
    """Persist a terminal failure in the job's metadata (so a replay only re-reports it), then report it."""
    if job is not None:
        updated_job_meta = dict(getattr(job, "meta", None) or {})
        updated_job_meta[f"failed_step:{ctx.item.proposal_id}"] = failed_step
        updated_job_meta[f"failed_error:{ctx.item.proposal_id}"] = formatted_error
        try:
            await job.update(meta=updated_job_meta)
        except Exception as persist_exc:
            raise ExecOutcomePersistenceError("terminal failure metadata was not acknowledged") from persist_exc
    await _report_failure(ctx, failed_step, formatted_error, start_logged=start_logged)


async def _report_skipped(ctx: _ReportContext) -> None:
    """A proposal this batch already executed (phaze-7c4gr, review R1 F4): nothing moved, nothing written, nothing counted.

    Only the sub-batch's LAST item reports, and only so ``sub_batch_terminal`` still reaches the controller and the
    batch can end; terminal step ``skipped`` adds no count. A controller older than that step answers 422, which,
    being the terminal event, raises for SAQ replay as any lost terminal event does: no count changes and the batch
    is never marked failed by it (the controller is deployed first).
    """
    if ctx.is_last:
        await _post_exec_batch_progress_terminal(ctx, terminal_step="skipped")


_SOURCE_FOLDER_ABSENT = "the source cannot be found because its folder or its scan root is not there (a mount may be down)"
"""The lead of a missing-source failure when the source is not provably gone (:func:`_source_is_gone`): never the words
Review again reads as "look at the destination first" (``MISSING_SOURCE_PHRASE``), which this phrase must not contain."""


def _source_entry_missing(source: Path) -> bool:
    """Whether the source's own entry answers "no such file" (phaze-d3m3b). A permission or I/O error is not an answer.

    This alone opens the missing-source rule (:func:`_settle_missing_source`): a move this proposal is recorded to have
    made is adopted with its proof whatever became of the source's folder. Whether a failure may say "the source is
    missing" is :func:`_source_is_gone`'s, a stricter question.
    """
    try:
        source.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _source_is_gone(source: Path, root: Path) -> bool:
    """Whether ``source`` is really gone, so a failure may say "the source is missing" (phaze-d3m3b, condition c).

    Gone: the source's own entry answers "no such file", its directory is there, and its scan root holds something. An
    unreadable entry (a permission error, a stale network mount's I/O error) is not gone, and neither is a file whose
    directory has vanished or whose scan root is empty: that is what a mount that is down looks like from here. Review
    again reads "the source is missing" as "the file may be at its destination: look there first", so those words are
    kept for a source that really is gone; the other failures still name the destination. This decides only the words,
    never an adoption (:func:`_source_entry_missing`).

    Not told apart (accepted, independent check F2): the empty folder of a nested mount that is not mounted. It looks
    exactly like a folder that our own move emptied, so such a source reads as gone.
    """
    if not _source_entry_missing(source):
        return False
    try:
        if not stat.S_ISDIR(source.parent.stat().st_mode):
            return False
        with os.scandir(root) as entries:
            return next(entries, None) is not None
    except OSError:
        return False


def _missing_source_destination(
    item: ExecuteBatchProposalItem, scan_roots: list[str], primitives: _filesystem.FilesystemPrimitives
) -> tuple[Path, bool] | None:
    """The destination of a proposal whose source entry is missing, and whether the source is really gone; else ``None``.

    ``None`` when the source's entry is there or cannot be read (:func:`_source_entry_missing`), when a commit marker of
    this proposal sits at the destination (the engine's legacy-marker replay reclaims that one), and when the paths
    cannot be resolved, so the normal path reports the same error it always has.
    """
    try:
        source, root = primitives.resolve_containment(item.source_path, scan_roots)
        if not _source_entry_missing(source):
            return None
        destination = primitives.resolve_destination(item, source, root, scan_roots)
        if primitives.commit_marker_present(destination, item.proposal_id):
            return None
        gone = _source_is_gone(source, root)
    except Exception:  # the move path below reports it, at the step it has always been attributed to
        return None
    return destination, gone


async def _settle_missing_source(
    ctx: _ReportContext,
    job: Any | None,
    destination: Path,
    prior: PriorMove | None,
    primitives: _filesystem.FilesystemPrimitives,
    *,
    start_logged: bool = False,
    source_gone: bool,
) -> _Outcome:
    """Decide a proposal whose source is gone (phaze-7c4gr, review R1 F1): adopt a move phaze recorded, or fail visibly.

    Reached before the move (the source was gone when this job came to it) and, since phaze-d3m3b, after a move that
    failed because the source went away during it (``start_logged``: that attempt's audit row was opened, and is closed).

    Equal bytes are never enough on their own: another file can have the same content. The move is adopted only
    when the controller's audit log records an earlier attempt of THIS proposal finishing a move from the file's
    current path to THIS destination (``prior``: the agent's own COMPLETED row, or the controller's copy of the
    dead job's ``moved:`` flag), the destination holds a regular file, and its sha256 is the file's. The adopted
    move is reported with no new audit row, so one move keeps exactly one COMPLETED row. Every other case ends
    FAILED with a reason naming the destination, and reports no new path, so no other file's row is touched.

    Reached whenever the source's own entry answers "no such file", whatever became of its folder (independent check
    F1): a proven move is adopted even after its emptied source folder was removed. ``source_gone`` (:func:`_source_is_gone`)
    decides only the words of a failure: "the source is missing" when it really is gone, else that its folder or scan
    root is not there, so a mount that is down is never called a missing file. Both name the destination.
    """
    item = ctx.item
    lead = MISSING_SOURCE_PHRASE if source_gone else _SOURCE_FOLDER_ABSENT
    display = destination_display(item.proposed_path, item.proposed_filename)
    recorded = (
        f" phaze's record shows this file was moved to {prior.destination_path}." if prior is not None and prior.destination_path != display else ""
    )
    if not destination.is_file():
        what = "nothing is" if not destination.exists() else "something that is not a regular file is"
        reason = f"copy: {lead} and {what} at the destination {destination}; nothing was moved.{recorded}"
        await _fail(ctx, job, "copy", reason[:500], start_logged=start_logged)
        return "failed"
    if prior is None or prior.destination_path != display or item.sha256_hash is None:
        recorded_here = prior is not None and prior.destination_path == display
        why = "its content hash is unknown" if recorded_here else "phaze has no record that this proposal moved it there"
        reason = f"copy: {lead} and {destination} already holds a file, but {why}, so it was not adopted.{recorded}"
        await _fail(ctx, job, "copy", reason[:500], start_logged=start_logged)
        return "failed"
    actual = await _filesystem.offload_io(primitives.hash_file_for_offload, destination)
    if actual != item.sha256_hash:
        reason = f"verify: {lead} and {destination} holds different content from this file (sha256 {actual}), so it was not adopted."
        await _fail(ctx, job, "verify", reason[:500], start_logged=start_logged)
        return "failed"
    primitives.remove_commit_markers(destination, item.proposal_id)
    if start_logged:
        # This attempt opened its own audit row before the source went away; it moved nothing, so it ends FAILED and the
        # earlier attempt's COMPLETED row stays the one record of the move.
        await _finalize_execution_log(
            ctx,
            ExecutionLogPatch(status=ExecutionStatus.FAILED, error_message=f"copy: {lead}; the earlier move to {destination} is adopted"),
            start_logged=True,
            terminal_label="adopted",
        )
    logger.warning(
        "execute_approved_batch: proposal %s was already moved by an earlier attempt (audit row %s%s); adopting it",
        item.proposal_id,
        prior.execution_log_id,
        ", recovered from the job's commit flag" if prior.recovered else "",
    )
    if job is not None:
        updated_job_meta = dict(getattr(job, "meta", None) or {})
        updated_job_meta[f"{_ADOPTED_PREFIX}{item.proposal_id}"] = str(destination)
        try:
            await job.update(meta=updated_job_meta)
        except Exception as exc:
            raise ExecOutcomePersistenceError("adopted move metadata was not acknowledged") from exc
    await _report_adoption(ctx, str(destination))
    return "done"


async def _report_adoption(ctx: _ReportContext, destination: str) -> None:
    """Report an adopted move: the proposal executed at ``destination``, then the progress event. No audit row is written."""
    try:
        await ctx.api.patch_proposal_state(
            ctx.item.proposal_id,
            ProposalStatePatch(proposal_state="executed", file_state="moved", current_path=destination, batch_id=ctx.payload.batch_id),
        )
    except Exception as report_exc:
        logger.error("execute_approved_batch: reporting the adopted move of %s failed: %s", ctx.item.proposal_id, report_exc)
        raise ExecCommittedReportError("adopted move inventory report was not acknowledged") from report_exc
    await _post_exec_batch_progress_terminal(ctx, terminal_step="deleted")


def _touch_interval_sec(job: Any) -> float:
    """Seconds between heartbeat touches: a third of the job's own SAQ heartbeat deadline.

    A job enqueued before execute jobs carried a heartbeat has none (0); it still gets touched at
    the current policy's cadence, which costs nothing.
    """
    deadline = getattr(job, "heartbeat", 0)
    if isinstance(deadline, bool) or not isinstance(deadline, int | float) or deadline <= 0:
        deadline = EXECUTE_JOB_HEARTBEAT_SEC
    return deadline / _HEARTBEAT_TOUCHES_PER_DEADLINE


def _job_toucher(job: Any) -> Callable[[], Awaitable[None]]:
    """Best-effort SAQ touch: ``Queue.update`` stamps ``touched``, which is what ``Job.stuck`` reads under ``timeout=0``."""

    async def touch() -> None:
        try:
            await job.update()
        except Exception:  # best-effort liveness; a broker hiccup must not fail a job that is working
            logger.debug("execute_approved_batch: SAQ heartbeat touch dropped (best-effort)")

    return touch


def _load_or_seed_uuids(
    job: Any,
    proposals: list[ExecuteBatchProposalItem],
) -> tuple[dict[uuid.UUID, uuid.UUID], dict[uuid.UUID, uuid.UUID], dict[str, str], bool]:
    """Load or seed retry-stable audit and progress identifiers in SAQ metadata."""
    existing_meta: dict[str, str] = dict(getattr(job, "meta", None) or {})
    log_ids: dict[uuid.UUID, uuid.UUID] = {}
    request_ids: dict[uuid.UUID, uuid.UUID] = {}
    changed = False
    for item in proposals:
        log_key = f"{EXEC_LOG_ID_PREFIX}{item.proposal_id}"
        request_key = f"req_id:{item.proposal_id}"
        if log_key in existing_meta:
            log_ids[item.proposal_id] = uuid.UUID(existing_meta[log_key])
        else:
            log_id = uuid.uuid4()
            existing_meta[log_key] = str(log_id)
            log_ids[item.proposal_id] = log_id
            changed = True
        if request_key in existing_meta:
            request_ids[item.proposal_id] = uuid.UUID(existing_meta[request_key])
        else:
            request_id = uuid.uuid4()
            existing_meta[request_key] = str(request_id)
            request_ids[item.proposal_id] = request_id
            changed = True
    return log_ids, request_ids, existing_meta, changed


async def execute_approved_batch(ctx: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Execute one agent sub-batch while preserving retry and failure isolation."""
    payload = ExecuteApprovedBatchPayload.model_validate(kwargs)
    api: PhazeAgentClient = ctx["api_client"]
    logger.info(
        "execute batch started",
        batch_id=str(payload.batch_id),
        agent=payload.agent_id,
        proposals=len(payload.proposals),
    )

    cfg = get_settings()
    scan_roots: list[str] = list(cfg.scan_roots) if isinstance(cfg, AgentSettings) else []
    if not scan_roots:
        msg = "agent has no scan_roots configured; cannot execute batch"
        raise RuntimeError(msg)

    primitives: _filesystem.FilesystemPrimitives = ctx.get("filesystem_primitives", _DEFAULT_FILESYSTEM_PRIMITIVES)
    job = ctx.get("job")
    if job is not None:
        log_ids, request_ids, updated_meta, changed = _load_or_seed_uuids(job, list(payload.proposals))
        if changed:
            await job.update(meta=updated_meta)
    else:
        logger.debug("execute_approved_batch: ctx has no 'job' key -- using fresh UUIDs (legacy ctx).")
        log_ids = {item.proposal_id: uuid.uuid4() for item in payload.proposals}
        request_ids = {item.proposal_id: uuid.uuid4() for item in payload.proposals}

    processed = 0
    errors = 0
    skipped = 0
    total = len(payload.proposals)
    # phaze-3me4j (review R1 F4): the job runs with timeout=0 and a heartbeat, so it must touch
    # itself while it makes progress -- bytes hashed or copied inside a proposal, and each
    # proposal finished. Every touch is made from this coroutine, never alongside a meta write.
    liveness = _filesystem.IoLiveness(_job_toucher(job), _touch_interval_sec(job)) if job is not None else None
    with _filesystem.io_liveness(liveness):
        for index, item in enumerate(payload.proposals):
            outcome = await _execute_one(
                api,
                item,
                scan_roots,
                payload,
                index == total - 1,
                log_ids[item.proposal_id],
                request_ids[item.proposal_id],
                job,
                primitives,
            )
            processed += 1
            if outcome == "failed":
                errors += 1
            elif outcome == "skipped":
                skipped += 1
            if liveness is not None:
                liveness.advance(1)
                await liveness.maybe_touch()

    if job is not None:
        await _restore_ttl(job)
    final_status = "completed" if errors == 0 else "completed_with_errors"
    logger.info(
        "execute batch completed",
        batch_id=str(payload.batch_id),
        status=final_status,
        processed_count=processed,
        error_count=errors,
        skipped_count=skipped,
    )
    return {
        "batch_id": str(payload.batch_id),
        "status": final_status,
        "processed_count": processed,
        "error_count": errors,
    }
