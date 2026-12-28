"""Copy a dead execute job's commit flags into the audit log before SAQ deletes its row (phaze-7c4gr, review R1 F1).

The agent writes ``moved:<proposal_id>`` into its job's metadata right after that proposal's move commits on
disk, before it reports anything (``tasks/execution._compute_proposed``). When the controller is unreachable
the reports are lost, the job uses up its retries, and the batch is later released; the next Execute finds the
source gone. The flag is then the one proof that THIS proposal's move happened -- equal bytes at the
destination are not, since another file can have the same content. But it lives in ``saq_jobs``, and SAQ
deletes a finished row ``ttl`` seconds after it finishes (default ``worker_keep_result``, 3600 s), long before a
batch whose hash lives 24 h is released. So:

* the agent pins the job's ttl to 0 in the same write as the flag, so the row stays (``_pin_ttl``);
* this module copies every flag of a FINISHED execute job (complete / failed / aborted -- never a queued,
  active or retrying one, which may still report for itself) into the audit log as a COMPLETED row with
  ``operation`` :data:`~phaze.schemas.agent_proposals.RECOVERED_MOVE_OPERATION`, then lets SAQ expire the row;
* the claim check answers with that row (``routers/agent_proposals._prior_move``), and the agent adopts the
  move only when the destination holds the file's bytes.

Which audit row. The flagged attempt's own row (``log_id:<proposal_id>``): written if missing, moved from
IN_PROGRESS to COMPLETED if it never got its end. A row that already says COMPLETED is left as it is. A row that
says FAILED (a later retry of the same job found the destination's bytes changed, or the source back, and its
proposal report was lost too) stays as history, and a second, recovered COMPLETED row records the committed
move beside it: the commit happened, and the agent still checks the destination's bytes before adopting it. So
one move never has two COMPLETED rows. Proposals that are already EXECUTED or FAILED are skipped: their report
landed, and it is the record.

Which flags. The blob is written by an agent, so a flag is trusted only for a proposal that is still EXECUTING in
the batch the job names, whose file belongs to the agent owning the row's ``saq_jobs.queue`` column, and whose
current path and destination are the ones the job carries; a ``log_id`` naming another proposal's audit row
rejects the job (``record_commit_flags``).

``sha256_verified`` is True exactly when the job carried the file's hash: the engine verifies the source (and,
across filesystems, the published copy) against it before it writes the flag, the same rule
``tasks/execution`` applies to the rows it reports itself.

Each job is harvested in its own short transaction (a SAVEPOINT, then a commit), under ``FOR UPDATE SKIP
LOCKED`` on its ``saq_jobs`` row, so a cron tick, a reconciler release and a claim running together cannot
double-write, and a row that cannot be read is logged and skipped without stopping the others or the
releases after them. Every write is idempotent: ``INSERT ... ON CONFLICT DO NOTHING`` and an ``UPDATE`` guarded
on the status it changes.

When it runs. A flag can change an outcome only while its proposal is EXECUTING (the reconciler harvests before
it releases), so the pass reads ``saq_jobs`` only while some proposal is EXECUTING -- one probe of
``ix_proposals_status`` otherwise. The candidate scan filters on ``status`` and ``queue`` (the leading columns
of SAQ's ``saq_jobs_status_queue_*`` indexes, naming only the execute lane's queues, two per agent) and looks
for the flag's bytes in the blob before decoding any JSON; it still reads the finished rows of those queues, so
it is not free on a large broker table, and gating it keeps that cost to the minutes an Execute is in flight. A
row a job left pinned after it reported everything (its ttl restore was lost) is unpinned by the first pass of
the next Execute.

CONTROL-ONLY: reads ``saq_jobs`` and writes ``execution_log`` through the controller's own session.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
import structlog

from phaze.enums.execution import ExecutionStatus
from phaze.models.agent import Agent
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_proposals import RECOVERED_MOVE_OPERATION, destination_display
from phaze.schemas.agent_tasks import EXEC_LOG_ID_PREFIX, EXEC_MOVED_FLAG_PREFIX, EXEC_TTL_BEFORE_PIN_KEY
from phaze.services.enqueue_router import lane_for_task


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


logger = structlog.get_logger(__name__)

EXECUTE_TASK = "execute_approved_batch"

FINISHED_STATUSES = ("complete", "failed", "aborted")
"""SAQ statuses no worker runs again. Only such a job is harvested: an unfinished one may still report for itself."""

# A recovered row for an attempt whose own row says FAILED gets this id: one per attempt, so a repeat inserts nothing.
_RECOVERED_ROW_NAMESPACE = uuid.UUID("6f1f6c3e-6d2b-4a8e-9a57-7c4a1d3f0e21")

_CANDIDATES_SQL = text(
    """
    SELECT key
    FROM saq_jobs
    WHERE status IN ('complete', 'failed', 'aborted')
      AND queue = ANY(:queues)
      AND position(convert_to(:needle, 'UTF8') IN job) > 0
    ORDER BY key
    """
)

_LOCK_SQL = text(
    """
    SELECT job, queue, expire_at
    FROM saq_jobs
    WHERE key = :key
      AND status IN ('complete', 'failed', 'aborted')
    FOR UPDATE SKIP LOCKED
    """
)

# SAQ's ``expire_at`` is epoch SECONDS (``now_seconds() + job.ttl`` in ``PostgresQueue._finish``).
_UNPIN_SQL = text(
    """
    UPDATE saq_jobs
    SET expire_at = EXTRACT(EPOCH FROM NOW())::bigint + :ttl
    WHERE key = :key
      AND expire_at IS NULL
    """
)


def execute_queue_names(agent_ids: list[str]) -> list[str]:
    """Every queue an execute job of these agents can sit on: the execute lane's, and the legacy unlaned one.

    Mirrors ``AgentTaskRouter._queue_for``'s naming (``phaze-agent-<id>-<lane>``; ``phaze-agent-<id>`` for the
    legacy base queue), which a test pins.
    """
    lane = lane_for_task(EXECUTE_TASK)
    return [name for agent_id in agent_ids for name in (f"phaze-agent-{agent_id}-{lane}", f"phaze-agent-{agent_id}")]


def _proposal_items(blob: dict[str, Any]) -> dict[str, dict[str, Any]]:
    kwargs = blob.get("kwargs")
    proposals = kwargs.get("proposals") if isinstance(kwargs, dict) else None
    if not isinstance(proposals, list):
        return {}
    return {str(item["proposal_id"]): item for item in proposals if isinstance(item, dict) and "proposal_id" in item}


async def record_commit_flags(session: AsyncSession, job_key: str, queue: str, blob: dict[str, Any]) -> int:
    """Write the audit rows the ``moved:`` flags in one execute job's ``blob`` prove. Does NOT commit. Returns rows written.

    ``queue`` is the job row's own ``saq_jobs.queue`` column, never a value from the blob. A flag is trusted only
    for a proposal that is still EXECUTING in the batch the job names, whose file belongs to the agent that owns
    ``queue``, and whose current path and destination are the ones the job carries -- what the claim check
    required before the move. Any other flag is logged and skipped: the blob is written by an agent, and one agent
    must not be able to vouch for another's move, or for a move this job was never given. Raises on a blob it
    cannot read (a flag whose proposal is not in the job, a malformed id, a ``log_id`` naming another proposal's
    audit row), so the caller's savepoint rolls back that job alone.
    """
    meta = blob.get("meta")
    if not isinstance(meta, dict):
        return 0
    items = _proposal_items(blob)
    kwargs = blob.get("kwargs")
    batch_id = kwargs.get("batch_id") if isinstance(kwargs, dict) else None
    written = 0
    for key in sorted(meta):
        if not key.startswith(EXEC_MOVED_FLAG_PREFIX):
            continue
        proposal_key = key.removeprefix(EXEC_MOVED_FLAG_PREFIX)
        proposal_id = uuid.UUID(proposal_key)
        item = items.get(proposal_key)
        if item is None:
            msg = f"job {job_key} flags proposal {proposal_key} as moved, but does not carry it"
            raise ValueError(msg)
        if not await _flag_is_this_jobs(session, proposal_id, item, queue, batch_id):
            logger.warning(
                "exec evidence: a commit flag does not match its proposal's batch, agent or paths; skipped", job_key=job_key, proposal_id=proposal_key
            )
            continue
        log_id_raw = meta.get(f"{EXEC_LOG_ID_PREFIX}{proposal_key}")
        log_id = uuid.UUID(str(log_id_raw)) if log_id_raw is not None else uuid.uuid5(_RECOVERED_ROW_NAMESPACE, f"{job_key}:{proposal_key}")
        written += await _record_one(session, log_id, proposal_id, item)
    return written


async def _flag_is_this_jobs(session: AsyncSession, proposal_id: uuid.UUID, item: dict[str, Any], queue: str, batch_id: object) -> bool:
    """Whether ``proposal_id`` is EXECUTING in ``batch_id``, its file is owned by ``queue``'s agent, and ``item`` names its paths.

    A proposal that is gone, or whose report landed (EXECUTED / FAILED), is skipped here too: that report is the record.
    """
    row = (
        await session.execute(
            select(
                RenameProposal.status,
                RenameProposal.exec_batch_id,
                RenameProposal.proposed_path,
                RenameProposal.proposed_filename,
                FileRecord.agent_id,
                FileRecord.current_path,
            )
            .join(FileRecord, FileRecord.id == RenameProposal.file_id)
            .where(RenameProposal.id == proposal_id)
        )
    ).first()
    if row is None or row.status != ProposalStatus.EXECUTING.value:
        return False
    return (
        str(row.exec_batch_id) == str(batch_id)
        and queue in execute_queue_names([row.agent_id])
        and item.get("source_path") == row.current_path
        and (item.get("proposed_path") or "") == (row.proposed_path or "")
        and item.get("proposed_filename") == row.proposed_filename
    )


async def _record_one(session: AsyncSession, log_id: uuid.UUID, proposal_id: uuid.UUID, item: dict[str, Any]) -> int:
    verified = item.get("sha256_hash") is not None
    existing = (await session.execute(select(ExecutionLog.status, ExecutionLog.proposal_id).where(ExecutionLog.id == log_id))).first()
    if existing is not None and existing.proposal_id != proposal_id:
        msg = f"audit row {log_id} belongs to another proposal, not {proposal_id}"
        raise ValueError(msg)
    status = existing.status if existing is not None else None
    if status == ExecutionStatus.COMPLETED.value:
        return 0
    if status in (ExecutionStatus.PENDING.value, ExecutionStatus.IN_PROGRESS.value):
        result = await session.execute(
            update(ExecutionLog)
            .where(
                ExecutionLog.id == log_id,
                ExecutionLog.proposal_id == proposal_id,
                ExecutionLog.status.in_((ExecutionStatus.PENDING.value, ExecutionStatus.IN_PROGRESS.value)),
            )
            .values(status=ExecutionStatus.COMPLETED.value, operation=RECOVERED_MOVE_OPERATION, sha256_verified=verified)
            .returning(ExecutionLog.id)
        )
        return 1 if result.first() is not None else 0
    row_id = log_id if status is None else uuid.uuid5(_RECOVERED_ROW_NAMESPACE, str(log_id))
    result = await session.execute(
        insert(ExecutionLog)
        .values(
            id=row_id,
            proposal_id=proposal_id,
            operation=RECOVERED_MOVE_OPERATION,
            source_path=str(item["source_path"]),
            destination_path=destination_display(str(item.get("proposed_path") or ""), str(item["proposed_filename"])),
            sha256_verified=verified,
            status=ExecutionStatus.COMPLETED.value,
        )
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(ExecutionLog.id)
    )
    return 1 if result.first() is not None else 0


def _pinned_ttl(blob: dict[str, Any]) -> int | None:
    """The ttl the agent pinned away, or ``None`` when this job was never pinned (an older agent, or no committed move)."""
    meta = blob.get("meta")
    raw = meta.get(EXEC_TTL_BEFORE_PIN_KEY) if isinstance(meta, dict) else None
    return None if raw is None else int(raw)


async def harvest_commit_flags(session: AsyncSession) -> int:
    """Harvest every finished execute job that carries ``moved:`` flags. COMMITS per job. Returns audit rows written.

    Reads nothing while no proposal is EXECUTING. Never raises: an unreadable ``saq_jobs`` is logged and harvests
    nothing; an unreadable job is logged and skipped.
    """
    try:
        async with session.begin_nested():
            executing = select(RenameProposal.id).where(RenameProposal.status == ProposalStatus.EXECUTING.value).limit(1)
            if (await session.execute(executing)).first() is None:
                return 0  # nothing a flag could still settle; the broker table is not read
            agent_ids = list((await session.execute(select(Agent.id))).scalars())
            keys = (
                list(
                    (
                        await session.execute(_CANDIDATES_SQL, {"queues": execute_queue_names(agent_ids), "needle": f'"{EXEC_MOVED_FLAG_PREFIX}'})
                    ).scalars()
                )
                if agent_ids
                else []
            )
    except Exception:  # an unreadable broker table harvests nothing this tick; the next tick tries again
        logger.warning("exec evidence: could not read saq_jobs; nothing harvested this tick", exc_info=True)
        return 0
    written = 0
    for key in keys:
        try:
            async with session.begin_nested():
                written += await _harvest_one(session, key)
            await session.commit()
        except Exception:  # one unreadable job must not stop the others, nor the releases after this pass
            logger.warning("exec evidence: could not harvest an execute job's commit flags; skipped", job_key=key, exc_info=True)
    return written


async def _harvest_one(session: AsyncSession, key: str) -> int:
    row = (await session.execute(_LOCK_SQL, {"key": key})).first()
    if row is None:
        return 0  # gone, no longer finished, or another harvest holds it
    blob = json.loads(bytes(row.job).decode("utf-8"))
    if not isinstance(blob, dict) or blob.get("function") != EXECUTE_TASK:
        return 0
    written = await record_commit_flags(session, key, row.queue, blob)
    pinned = _pinned_ttl(blob)
    if row.expire_at is None and pinned is not None and pinned != 0:
        # The flags are in the audit log now: let SAQ expire the row as it would have, from now (a negative ttl,
        # "delete at once", expires it now).
        await session.execute(_UNPIN_SQL, {"key": key, "ttl": max(pinned, 0)})
    if written:
        logger.warning("exec evidence: recorded committed moves from a finished execute job's flags", job_key=key, rows=written)
    return written
