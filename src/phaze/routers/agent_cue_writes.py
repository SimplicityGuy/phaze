"""PATCH /api/internal/agent/cue-writes/{log_id} -- agent -> control CUE-write outcome callback (phaze-bujj6)."""

from typing import Annotated
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from phaze.database import get_session
from phaze.enums.cue_write import CueWriteStatus
from phaze.models.agent import Agent
from phaze.models.cue_write_log import CueWriteLog
from phaze.models.file import FileRecord
from phaze.routers.agent_auth import get_authenticated_agent
from phaze.schemas.agent_cue_writes import ERROR_MESSAGE_MAX, CueWriteResultPayload, CueWriteResultResponse
from phaze.services.pg_text import sanitize_pg_text
from phaze.services.scheduling_ledger import clear_ledger_entry


router = APIRouter(prefix="/api/internal/agent/cue-writes", tags=["agent-internal"])


@router.patch(
    "/{log_id}",
    status_code=status.HTTP_200_OK,
    response_model=CueWriteResultResponse,
    description="Move a ``queued`` ``CueWriteLog`` row to the outcome the owning agent observed.",
)
async def patch_cue_write(
    log_id: uuid.UUID,
    body: CueWriteResultPayload,
    agent: Annotated[Agent, Depends(get_authenticated_agent)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CueWriteResultResponse:
    """Record what ``write_cue_sheet`` did: ``written``, ``noop`` or ``failed``.

    **Idempotent on ``log_id``**: the id is minted by the control plane and carried in the job, so a
    SAQ retry reports against the same row. A row that already left ``queued`` is not rewritten; the
    call returns 200 with ``applied=false`` rather than an error the agent would retry forever.
    ``SELECT ... FOR UPDATE`` serializes two concurrent reports for one row (same reason as
    ``agent_tag_writes.patch_tag_write``). The ``agent`` comes from the token (AUTH-01): only the
    file's owning agent may report on its row.
    """
    log_entry = (await session.execute(select(CueWriteLog).where(CueWriteLog.id == log_id).with_for_update())).scalar_one_or_none()
    if log_entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="cue write log not found")
    owner = await session.scalar(select(FileRecord.agent_id).where(FileRecord.id == log_entry.file_id))
    if owner != agent.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="cue write log does not belong to authenticated agent")

    if log_entry.status != CueWriteStatus.QUEUED:
        return CueWriteResultResponse(agent_id=agent.id, log_id=log_id, status=CueWriteStatus(log_entry.status), applied=False)

    log_entry.status = body.status.value
    log_entry.cue_path = body.cue_path
    log_entry.cue_version = body.cue_version
    # Sanitize before truncating: a NUL from a mangled filename in an OSError string passes pydantic
    # but aborts the transaction in Postgres, which would strand the row in ``queued``.
    log_entry.error_message = sanitize_pg_text(body.error_message)[:ERROR_MESSAGE_MAX] if body.error_message else None
    log_entry.written_at = func.now()
    # Same transaction as the outcome: the job's scheduling-ledger row is what orphan recovery would
    # replay, and a replay of a write that already reported would only re-ask the same question.
    await clear_ledger_entry(session, f"write_cue_sheet:{log_id}", from_running_job=True)
    await session.commit()
    return CueWriteResultResponse(agent_id=agent.id, log_id=log_id, status=body.status, applied=True)
