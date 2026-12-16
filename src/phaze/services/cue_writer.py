"""CUE writer service -- the CONTROL-PLANE half of a CUE write: the ``cue_write_log`` row and the dispatch (phaze-bujj6).

Review R5 F5: ``POST /cue/files/{media_id}/generate`` enqueued ``write_cue_sheet`` and recorded
nothing, and every repeated click wrote another ``.vN.cue``. :func:`enqueue_cue_write` now creates a
``queued`` row first, refuses a second one for the same file, and hands the row's id to the agent,
which reports ``written`` / ``noop`` / ``failed`` through ``routers.agent_cue_writes``. The shape is
:func:`phaze.services.tag_writer.enqueue_tag_write`'s, including how a failed dispatch is recorded.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple
import uuid

from sqlalchemy import exists, func, select
import structlog

from phaze.enums.cue_write import CueWriteStatus
from phaze.models.cue_write_log import CueWriteLog
from phaze.models.file import FileRecord
from phaze.services.agent_task_router import AmbiguousEnqueueError


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.schemas.agent_tasks import WriteCueSheetPayload
    from phaze.services.agent_task_router import AgentTaskRouter

logger = structlog.get_logger(__name__)


class CueWriteAlreadyQueuedError(RuntimeError):
    """A CUE write is already ``queued`` for this file; a second click is refused until the agent reports.

    Two queued jobs for one recording would race the same version scan beside the same audio, and a
    double click would otherwise mint two files of identical content before either reported.
    """


async def enqueue_cue_write(
    session: AsyncSession, task_router: AgentTaskRouter, file_record: FileRecord, payload: WriteCueSheetPayload
) -> CueWriteLog:
    """Record a ``queued`` CUE write for ``file_record`` and dispatch it to the owning agent.

    ``payload`` is the validated job without a ``log_id``; this function stamps the new row's id on
    it. The caller has already checked the reviewed source binding, the applied state and the
    agent's capability.

    Returns the row: ``queued`` once the job is handed over (or when the hand-over is ambiguous, see
    below), ``failed`` with ``error_message`` when the enqueue provably never happened.

    Raises:
        CueWriteAlreadyQueuedError: this file already has a ``queued`` row.
    """
    if payload.source_binding is None:
        msg = "a recorded CUE write needs the reviewed source binding"
        raise ValueError(msg)
    # Serialize the enqueue DECISION for this file, exactly as services/tag_writer.py does: the
    # xact lock lives until the commit below, so a concurrent click either waits and then sees this
    # row (refused) or got here first and refuses this one. uq_cue_write_log_one_queued_per_file is
    # the database's own refusal if anything ever bypasses this function.
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"cuewrite:{file_record.id}"))))
    already_queued = await session.scalar(
        select(exists().where(CueWriteLog.file_id == file_record.id, CueWriteLog.status == CueWriteStatus.QUEUED.value))
    )
    if already_queued:
        msg = f"a CUE write is already queued for file {file_record.id}"
        raise CueWriteAlreadyQueuedError(msg)

    log_entry = CueWriteLog(
        id=uuid.uuid4(),
        file_id=file_record.id,
        content_sha256=payload.source_binding.content_sha256,
        status=CueWriteStatus.QUEUED.value,
    )
    session.add(log_entry)
    # Commit before the dispatch (phaze-ysnp's reasoning for tag writes): the agent can pick the
    # job up before this transaction would otherwise commit, and its report needs the row to exist.
    await session.commit()

    try:
        await task_router.enqueue_for_file(
            file_record=file_record, task_name="write_cue_sheet", payload=payload.model_copy(update={"log_id": log_entry.id})
        )
    except AmbiguousEnqueueError:
        # The job may already be in the broker (see AmbiguousEnqueueError). Marking the row failed
        # would let a retry queue a second job beside a possibly-live first one, so the row stays
        # queued: a retry is refused, and orphan recovery re-drives the ledger row if the job was
        # in fact lost. Same choice as services/tag_writer.py (phaze-9f82r).
        logger.error("cue write enqueue ambiguous -- leaving row queued", file_id=str(file_record.id), log_id=str(log_entry.id), exc_info=True)
        return log_entry
    except Exception as exc:
        # Provably before the broker: nothing was created, so the row is failed and a retry may queue.
        logger.warning("cue write enqueue failed", file_id=str(file_record.id), agent_id=file_record.agent_id, exc_info=True)
        log_entry.status = CueWriteStatus.FAILED.value
        log_entry.error_message = f"could not dispatch the CUE write to agent {file_record.agent_id!r}: {exc}"
        log_entry.written_at = func.now()
        await session.commit()
        return log_entry

    logger.info("cue write queued", file_id=str(file_record.id), log_id=str(log_entry.id), agent_id=file_record.agent_id)
    return log_entry


class CueWriteAuditRows(NamedTuple):
    """The newest CUE writes for the Audit pane, plus its honesty flag."""

    rows: list[dict[str, Any]]
    degraded: bool


AUDIT_CUE_WRITE_LIMIT = 25


async def get_recent_cue_writes(session: AsyncSession, limit: int = AUDIT_CUE_WRITE_LIMIT) -> CueWriteAuditRows:
    """The newest ``limit`` CUE writes, every status, newest first, for ``/s/audit`` (phaze-bujj6).

    One row per click: the recording, the outcome, the CUE path and version it wrote or matched,
    and the error for a failure. Read inside a SAVEPOINT so a failure degrades this section only,
    like ``review_tagwrite.get_recent_completed_tagwrite_links`` beside it.
    """
    try:
        async with session.begin_nested():
            records = (
                await session.execute(
                    select(
                        CueWriteLog.id,
                        CueWriteLog.file_id,
                        FileRecord.original_filename,
                        CueWriteLog.status,
                        CueWriteLog.cue_path,
                        CueWriteLog.cue_version,
                        CueWriteLog.error_message,
                        CueWriteLog.created_at,
                        CueWriteLog.written_at,
                    )
                    .join(FileRecord, FileRecord.id == CueWriteLog.file_id)
                    .order_by(CueWriteLog.created_at.desc(), CueWriteLog.id.desc())
                    .limit(limit)
                )
            ).all()
            return CueWriteAuditRows(rows=[dict(row._mapping) for row in records], degraded=False)
    except Exception:
        logger.warning("cue_write_audit_rows_degraded", exc_info=True)
        return CueWriteAuditRows(rows=[], degraded=True)
