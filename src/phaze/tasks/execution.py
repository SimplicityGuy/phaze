"""SAQ orchestration and compatibility facade for approved file execution.

The local filesystem capability lives in :mod:`phaze.tasks.execution_filesystem`.
This adapter deliberately retains the established import and patch surface while
owning SAQ job metadata, API audit/report ordering, per-proposal isolation, and
the terminal progress token whose loss must make SAQ replay the job.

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
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import stat
from typing import TYPE_CHECKING, Any, Literal, cast
import uuid

import structlog

from phaze.config import AgentSettings, get_settings
from phaze.constants import EXECUTE_JOB_HEARTBEAT_SEC
from phaze.enums.execution import ExecutionStatus
from phaze.schemas.agent_exec_batches import ExecBatchProgressPayload
from phaze.schemas.agent_execution import ExecutionLogCreate, ExecutionLogPatch
from phaze.schemas.agent_proposals import ProposalExecutionClaim, ProposalStatePatch
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload, ExecuteBatchProposalItem
from phaze.services.agent_client import AgentApiClientError
from phaze.services.containment import resolve_contained_twin as _resolve_and_check_containment
from phaze.tasks import execution_filesystem as _filesystem


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from phaze.services.agent_client import PhazeAgentClient


logger = structlog.get_logger(__name__)

# Historical tests patch these module objects directly.  Both aliases reference
# the same stdlib module singletons used by the concrete filesystem adapter.
asyncio = _filesystem.asyncio
os = _filesystem.os

FailedAtStep = _filesystem.FailedAtStep
_MoveStep = _filesystem.MoveStep
_COPY_CHUNK_BYTES = _filesystem.COPY_CHUNK_BYTES
_COPY_TMP_SUFFIX = _filesystem.COPY_TMP_SUFFIX
_COMMIT_MARKER_SUFFIX = _filesystem.COMMIT_MARKER_SUFFIX

_MOVED_FLAG_PREFIX = "moved:"
_MOVE_INTENT_PREFIX = "move_intent_hash:"
_CLAIM_REFUSED_PREFIX = "claim_refused:"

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


class _FacadeFilesystemPrimitives(_filesystem.LocalFilesystemPrimitives):
    """Resolve historical facade patch points at call time.

    Tests and downstream diagnostics have long patched private names on
    ``phaze.tasks.execution``.  The engine receives this adapter instead of
    capturing implementation functions at import time, so those supported patch
    points continue to intercept the exact operation they intercepted before the
    extraction.
    """

    def resolve_containment(self, candidate: str, roots: list[str]) -> tuple[Path, Path]:
        return _resolve_and_check_containment(candidate, roots)

    def resolve_destination(
        self,
        item: ExecuteBatchProposalItem,
        original: Path,
        owning_root: Path,
        scan_roots: list[str],
    ) -> Path:
        return _resolve_destination(item, original, owning_root, scan_roots)

    def sha256_of_file(self, path: Path) -> str:
        return _sha256_of_file(path)

    def committed_copy_marker_path(self, proposed: Path, proposal_id: uuid.UUID) -> Path:
        return _committed_copy_marker_path(proposed, proposal_id)

    def unique_tmp_path(self, dst: Path) -> Path:
        return _unique_tmp_path(dst)

    def check_destination_name_fits(self, proposed: Path) -> None:
        _check_destination_name_fits(proposed)

    def same_filesystem(self, src: Path, dst_dir: Path) -> bool:
        return _same_filesystem(src, dst_dir)

    def is_same_file(self, a: Path, b: Path) -> bool:
        return _is_same_file(a, b)

    def is_case_only_same_entry(self, original: Path, proposed: Path) -> bool:
        return _is_case_only_same_entry(original, proposed)

    def destination_is_committed_copy(self, original: Path, proposed: Path, expected_hash: str | None) -> bool:
        return _destination_is_committed_copy(original, proposed, expected_hash)

    def streamed_copy(self, src: Path, dst: Path) -> None:
        _streamed_copy(src, dst)

    def claim_destination_by_link(self, src: Path, dst: Path) -> bool:
        return _claim_destination_by_link(src, dst)

    def atomic_cross_fs_copy(self, src: Path, dst: Path) -> None:
        _atomic_cross_fs_copy(src, dst)

    def atomic_same_fs_move(self, src: Path, dst: Path) -> None:
        _atomic_same_fs_move(src, dst)

    async def verify_hash_or_raise(self, path: Path, expected_hash: str, *, label: str, suffix: str = "") -> None:
        await _verify_hash_or_raise(path, expected_hash, label=label, suffix=suffix)

    @property
    def hash_file_for_offload(self) -> Callable[[Path], str]:
        return _sha256_of_file

    @property
    def cross_fs_copy_for_offload(self) -> Callable[[Path, Path], None]:
        return _atomic_cross_fs_copy


_FACADE_FILESYSTEM_PRIMITIVES = _FacadeFilesystemPrimitives()


def _filesystem_engine() -> _filesystem.ExecutionFilesystemEngine:
    return _filesystem.LocalExecutionFilesystemEngine(_FACADE_FILESYSTEM_PRIMITIVES)


# Compatibility facade.  Each wrapper delegates to the concrete engine adapter;
# the unbound calls deliberately preserve late-bound sibling patch points.
def _resolve_destination(
    item: ExecuteBatchProposalItem,
    original: Path,
    owning_root: Path,
    scan_roots: list[str],
) -> Path:
    return _filesystem.LocalFilesystemPrimitives.resolve_destination(
        _FACADE_FILESYSTEM_PRIMITIVES,
        item,
        original,
        owning_root,
        scan_roots,
    )


def _sha256_of_file(path: Path) -> str:
    return _filesystem.LocalFilesystemPrimitives.sha256_of_file(_FACADE_FILESYSTEM_PRIMITIVES, path)


def _committed_copy_marker_path(proposed: Path, proposal_id: uuid.UUID) -> Path:
    return _filesystem.LocalFilesystemPrimitives.committed_copy_marker_path(_FACADE_FILESYSTEM_PRIMITIVES, proposed, proposal_id)


def _unique_tmp_path(dst: Path) -> Path:
    return _filesystem.LocalFilesystemPrimitives.unique_tmp_path(_FACADE_FILESYSTEM_PRIMITIVES, dst)


def _commit_marker_present(proposed: Path, proposal_id: uuid.UUID) -> bool:
    return _filesystem.LocalFilesystemPrimitives.commit_marker_present(_FACADE_FILESYSTEM_PRIMITIVES, proposed, proposal_id)


def _check_destination_name_fits(proposed: Path) -> None:
    _filesystem.LocalFilesystemPrimitives.check_destination_name_fits(_FACADE_FILESYSTEM_PRIMITIVES, proposed)


def _moved_flag_key(proposal_id: uuid.UUID) -> str:
    return f"{_MOVED_FLAG_PREFIX}{proposal_id}"


def _same_filesystem(src: Path, dst_dir: Path) -> bool:
    return _filesystem.LocalFilesystemPrimitives.same_filesystem(_FACADE_FILESYSTEM_PRIMITIVES, src, dst_dir)


def _is_same_file(a: Path, b: Path) -> bool:
    return _filesystem.LocalFilesystemPrimitives.is_same_file(_FACADE_FILESYSTEM_PRIMITIVES, a, b)


def _is_case_only_same_entry(original: Path, proposed: Path) -> bool:
    return _filesystem.LocalFilesystemPrimitives.is_case_only_same_entry(_FACADE_FILESYSTEM_PRIMITIVES, original, proposed)


def _destination_is_committed_copy(original: Path, proposed: Path, expected_hash: str | None) -> bool:
    return _filesystem.LocalFilesystemPrimitives.destination_is_committed_copy(
        _FACADE_FILESYSTEM_PRIMITIVES,
        original,
        proposed,
        expected_hash,
    )


def _streamed_copy(src: Path, dst: Path) -> None:
    _filesystem.LocalFilesystemPrimitives.streamed_copy(_FACADE_FILESYSTEM_PRIMITIVES, src, dst)


def _claim_destination_by_link(src: Path, dst: Path) -> bool:
    return _filesystem.LocalFilesystemPrimitives.claim_destination_by_link(_FACADE_FILESYSTEM_PRIMITIVES, src, dst)


def _atomic_cross_fs_copy(src: Path, dst: Path) -> None:
    _filesystem.LocalFilesystemPrimitives.atomic_cross_fs_copy(_FACADE_FILESYSTEM_PRIMITIVES, src, dst)


def _atomic_same_fs_move(src: Path, dst: Path) -> None:
    _filesystem.LocalFilesystemPrimitives.atomic_same_fs_move(_FACADE_FILESYSTEM_PRIMITIVES, src, dst)


async def _verify_hash_or_raise(path: Path, expected_hash: str, *, label: str, suffix: str = "") -> None:
    await _filesystem.LocalFilesystemPrimitives.verify_hash_or_raise(
        _FACADE_FILESYSTEM_PRIMITIVES,
        path,
        expected_hash,
        label=label,
        suffix=suffix,
    )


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
    """Swallow telemetry loss but raise when the sub-batch completion event is lost."""
    if not is_last:
        logger.warning("execute_approved_batch: progress POST failed for %s: %s", item.proposal_id, exc)
        return
    logger.error(
        "execute_approved_batch: sub-batch terminal completion event lost for %s: %s -- failing the job so SAQ replays it",
        item.proposal_id,
        exc,
    )
    msg = f"sub_batch_terminal progress POST failed for proposal {item.proposal_id}: {exc}"
    raise ExecBatchTerminalReportError(msg) from exc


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
    terminal_step: Literal["deleted", "failed"],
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
            ProposalStatePatch(proposal_state="executed", file_state="moved", current_path=str(proposed)),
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
            ProposalStatePatch(proposal_state="failed", file_state=None, error_message=formatted_error),
        )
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


async def _claim_refusal(
    api: PhazeAgentClient,
    item: ExecuteBatchProposalItem,
    payload: ExecuteApprovedBatchPayload,
    job: Any | None,
) -> str | None:
    """Ask the controller whether ``item`` is still this batch's to move; ``None`` means yes, a string is the refusal.

    Review R1 F1, agent half: the job is frozen at dispatch, and the controller's only answer used to
    come in reply to the post-move report, after the file had already moved.

    Replay never re-asks for a proposal whose file work began. A proposal whose ``moved:`` or ``move_intent_hash:`` key
    is in the job's metadata passed this check on an earlier attempt and may already be on disk at
    its destination; its proposal row stays ``executing`` until this job reports, so re-asking could
    only refuse a move that has already happened and leave it unreported. The same holds for a
    ``failed_step:`` key, whose failure report is replayed as it was recorded. A refusal is persisted
    under ``claim_refused:`` and replayed from there, so a refused proposal is asked once. A proposal
    with none of these keys never reached its first file operation, so it is asked again -- the check
    is a read, and a fresh answer before the first write is the safer one.
    """
    job_meta = dict(getattr(job, "meta", None) or {}) if job is not None else {}
    refused_key = f"{_CLAIM_REFUSED_PREFIX}{item.proposal_id}"
    if refused_key in job_meta:
        return str(job_meta[refused_key])
    for prefix in (_MOVED_FLAG_PREFIX, _MOVE_INTENT_PREFIX, "failed_step:"):
        if f"{prefix}{item.proposal_id}" in job_meta:
            return None
    claim = ProposalExecutionClaim(batch_id=payload.batch_id, proposed_path=item.proposed_path, proposed_filename=item.proposed_filename)
    try:
        await api.claim_execution_proposal(item.proposal_id, claim)
    except AgentApiClientError as exc:
        if exc.status_code != 409:
            raise ExecClaimUnavailableError(f"claim check for proposal {item.proposal_id} gave no verdict: {exc}") from exc
        reason = f"claim: refused by the controller, nothing was moved: {exc.detail or 'no longer claimed for this batch'}"[:500]
    except Exception as exc:
        raise ExecClaimUnavailableError(f"claim check for proposal {item.proposal_id} gave no verdict: {exc}") from exc
    else:
        return None
    logger.warning("execute_approved_batch: proposal %s not moved: %s", item.proposal_id, reason)
    if job is not None:
        updated_job_meta = dict(getattr(job, "meta", None) or {})
        updated_job_meta[refused_key] = reason
        try:
            await job.update(meta=updated_job_meta)
        except Exception as persist_exc:
            raise ExecOutcomePersistenceError("claim refusal metadata was not acknowledged") from persist_exc
    return reason


async def _compute_proposed(
    item: ExecuteBatchProposalItem,
    scan_roots: list[str],
    job: Any | None,
    step: _MoveStep,
) -> Path:
    """Persist source identity before mutation, then retain committed SAQ corroboration."""
    job_meta = dict(getattr(job, "meta", None) or {}) if job is not None else {}
    intent_key = f"{_MOVE_INTENT_PREFIX}{item.proposal_id}"
    intent_hash = job_meta.get(intent_key)
    had_intent = intent_hash is not None
    hashed_now = False
    moved = job_meta.get(_moved_flag_key(item.proposal_id)) is not None
    if job is not None and intent_hash is None and not moved:
        # Write ahead of the destructive operation: a restart between rename and
        # moved:* persistence must still identify THIS proposal's destination.
        source, root = _resolve_and_check_containment(item.source_path, scan_roots)
        destination = _resolve_destination(item, source, root, scan_roots)
        # phaze-i2eqh: refuse a name the destination cannot hold before hashing the source,
        # so the failure is attributed to step "copy" and costs no read of a multi-GB set.
        _check_destination_name_fits(destination)
        legacy_marker = not source.exists() and _commit_marker_present(destination, item.proposal_id)
        if not legacy_marker:
            step.current = "verify"
            intent_hash = await _filesystem.offload_io(_hash_move_source, source)
            if item.sha256_hash is not None and intent_hash != item.sha256_hash:
                raise ValueError("sha256 mismatch for move source")
            hashed_now = True
            job_meta[intent_key] = intent_hash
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
        replay_corroborated=moved or had_intent,
        source_verified=hashed_now,
    )
    step.current = "copy"
    result = await _filesystem_engine().move(request, step)
    if result.committed_now and job is not None:
        updated_job_meta = dict(getattr(job, "meta", None) or {})
        updated_job_meta[_moved_flag_key(item.proposal_id)] = "1"
        try:
            await job.update(meta=updated_job_meta)
        except Exception as exc:
            raise ExecCommittedReportError("committed move metadata was not acknowledged") from exc
    return result.proposed


def _hash_move_source(source: Path) -> str:
    """Capture authoritative source identity with bounded, no-follow reads."""
    digest = hashlib.sha256()
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("move source is not a regular file")
        for chunk in iter(lambda: handle.read(_COPY_CHUNK_BYTES), b""):
            digest.update(chunk)
            _filesystem.report_io_progress(len(chunk))
    return digest.hexdigest()


async def _execute_one(
    api: PhazeAgentClient,
    item: ExecuteBatchProposalItem,
    scan_roots: list[str],
    payload: ExecuteApprovedBatchPayload,
    is_last: bool,
    execution_log_id: uuid.UUID,
    progress_request_id: uuid.UUID,
    job: Any | None,
) -> bool:
    """Execute and report one proposal, isolating ordinary failures to that proposal."""
    sha_verified = item.sha256_hash is not None
    dest_display = f"{item.proposed_path.rstrip('/')}/{item.proposed_filename}" if item.proposed_path else item.proposed_filename
    start_log = ExecutionLogCreate(
        id=execution_log_id,
        proposal_id=item.proposal_id,
        operation="move",
        source_path=item.source_path,
        destination_path=dest_display,
        sha256_verified=False,
        status=ExecutionStatus.IN_PROGRESS,
    )
    report_ctx = _ReportContext(api, item, execution_log_id, progress_request_id, payload, is_last, start_log)
    # phaze-hbfms: the claim check precedes every write, the audit row included, so a controller that
    # gives no verdict leaves nothing behind but the job's failure.
    refusal = await _claim_refusal(api, item, payload, job)
    if refusal is not None:
        await _report_claim_refused(report_ctx, refusal)
        return False
    start_logged = True
    try:
        await api.post_execution_log(start_log)
    except Exception as exc:
        start_logged = False
        logger.warning("execute_approved_batch: could not record start log for %s: %s", item.proposal_id, exc)

    job_meta = dict(getattr(job, "meta", None) or {}) if job is not None else {}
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
        return False

    step = _MoveStep()
    try:
        proposed = await _compute_proposed(item, scan_roots, job, step)
        await _report_success(report_ctx, proposed, start_logged=start_logged, sha_verified=sha_verified)
        return True
    except (ExecBatchTerminalReportError, ExecCommittedReportError, ExecOutcomePersistenceError):
        raise
    except Exception as exc:
        failed_step: FailedAtStep = _classify_failure_step(step.current, exc)
        formatted_error = f"{failed_step}: {exc!s}"[:500]
        logger.warning(
            "execute_approved_batch: proposal %s failed at step=%s: %s",
            item.proposal_id,
            failed_step,
            exc,
            exc_info=True,
        )
        if job is not None:
            updated_job_meta = dict(getattr(job, "meta", None) or {})
            updated_job_meta[failed_step_key] = failed_step
            updated_job_meta[failed_error_key] = formatted_error
            try:
                await job.update(meta=updated_job_meta)
            except Exception as persist_exc:
                raise ExecOutcomePersistenceError("terminal failure metadata was not acknowledged") from persist_exc
        await _report_failure(report_ctx, failed_step, formatted_error, start_logged=start_logged)
        return False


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
        log_key = f"log_id:{item.proposal_id}"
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
    total = len(payload.proposals)
    # phaze-3me4j (review R1 F4): the job runs with timeout=0 and a heartbeat, so it must touch
    # itself while it makes progress -- bytes hashed or copied inside a proposal, and each
    # proposal finished. Every touch is made from this coroutine, never alongside a meta write.
    liveness = _filesystem.IoLiveness(_job_toucher(job), _touch_interval_sec(job)) if job is not None else None
    with _filesystem.io_liveness(liveness):
        for index, item in enumerate(payload.proposals):
            ok = await _execute_one(
                api,
                item,
                scan_roots,
                payload,
                index == total - 1,
                log_ids[item.proposal_id],
                request_ids[item.proposal_id],
                job,
            )
            processed += 1
            if not ok:
                errors += 1
            if liveness is not None:
                liveness.advance(1)
                await liveness.maybe_touch()

    final_status = "completed" if errors == 0 else "completed_with_errors"
    logger.info(
        "execute batch completed",
        batch_id=str(payload.batch_id),
        status=final_status,
        processed_count=processed,
        error_count=errors,
    )
    return {
        "batch_id": str(payload.batch_id),
        "status": final_status,
        "processed_count": processed,
        "error_count": errors,
    }
