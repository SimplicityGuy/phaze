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

**The release rule** (phaze-yflu8.4): :func:`save_batch_move_proofs`. The cron pass below reads only FINISHED
jobs, and runs before the release in its own transactions, so it cannot be what stands between a flag and a
release: a job that died active on its last try (stuck, no tries left: not live, not an orphan) was never read,
and a job that finished between the pass and the release was read before it finished. Either way its row was
released and its flag refused for ever, since a flag counts only while its proposal is EXECUTING. So every path
that takes a row out of EXECUTING in a batch -- the reconciler (orphans included), cancel, the claim check's
set-aside release, the dispatcher's release of rows it never sent, and later the dead-batch cleanup (phaze-d3m3b)
-- first calls :func:`save_batch_move_proofs` (or :func:`lock_batch_jobs` then :func:`save_locked_proofs`) in the
SAME transaction as its release: it locks every execute job row of the batch FOR UPDATE, whatever its status,
records the flags those rows carry, and the caller commits the flags and the release together. Lock order is job
rows first, then proposal rows, on every path; nothing takes a job row while holding a proposal row. A lock or
database failure raises :class:`BatchProofsUnavailableError` and the caller releases nothing (the next tick tries
again); a blob that can never be read is logged and skipped, so it cannot hold the batch for ever -- the next
Execute then names the destination in its FAILED reason.

A worker that wakes up late. A stuck job with no tries left is released while its worker may still be running
(a paused host). Its flag write waits for the release's row lock, then lands on a row whose proposal is no longer
EXECUTING in that batch, so no later harvest records it. What decides the file is the worker's own report: it
writes its audit row's COMPLETED end before the proposal report, so the report on the now-APPROVED row is
accepted as a late report with evidence (``routers/agent_proposals``), and a re-dispatched row's claim names
that move. If its reports are lost again, the next Execute ends FAILED naming the destination: never EXECUTED
without proof.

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

from dataclasses import dataclass
import json
import math
import time
from typing import TYPE_CHECKING, Any
import uuid

from saq import Job
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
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
    from collections.abc import Collection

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

# SAQ's ``expire_at`` is epoch SECONDS (``now_seconds() + job.ttl`` in ``PostgresQueue._finish``), and SAQ's sweep
# compares it with ``time.time()``, the HOST clock. phaze-yflu8.4 (F5): this used ``EXTRACT(EPOCH FROM NOW())::bigint``,
# the DATABASE clock at the transaction's START, cast with rounding: up to half a second late from the rounding, plus
# however far the database's clock runs ahead of the host's (measured 50 ms in the Docker harness, more under load),
# so a row unpinned with ttl 1 could still be there at the sweep 1.2 s later. The expiry is now the host clock,
# floored (:func:`_expiry_from_now`): never later than ``ttl`` after the unpin, on the clock the sweep reads. In
# production the sweep runs on the AGENT's host and this on the controller's; their clocks may differ by a few
# seconds, which against the 3600 s ``worker_keep_result`` ttl only moves the row's deletion by those seconds.
_UNPIN_SQL = text(
    """
    UPDATE saq_jobs
    SET expire_at = :expire_at
    WHERE key = :key
      AND expire_at IS NULL
    """
)


def _expiry_from_now(ttl: int) -> int:
    """SAQ's ``expire_at`` for a row that may go ``ttl`` seconds from now, on the clock SAQ's sweep reads."""
    return math.floor(time.time()) + ttl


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


async def record_commit_flags(
    session: AsyncSession, job_key: str, queue: str, blob: dict[str, Any], *, only: Collection[uuid.UUID] | None = None
) -> int:
    """Write the audit rows the ``moved:`` flags in one execute job's ``blob`` prove. Does NOT commit. Returns rows written.

    ``only``: record just these proposals' flags (a release that takes only some rows out of EXECUTING); ``None``: all.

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
        if only is not None and proposal_id not in only:
            continue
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


_INT64_MAX = 2**63 - 1
"""``saq_jobs.expire_at`` is a BIGINT."""


async def _unpin_recorded(session: AsyncSession, key: str, blob: dict[str, Any]) -> None:
    """Give a finished, pinned job its expiry back, in a SAVEPOINT of its own. Call it only once EVERY flag of the job is recorded.

    Only the harvest and the strict release (``only=None``) get here: a release that records some rows' flags must
    not hand the row back to SAQ's sweep while it carries another row's unrecorded flag (independent check of
    phaze-yflu8.4, finding 1), and the strict lock query no longer reads a finished row once it has an expiry.

    Never costs the proof (finding 4): the flags are recorded in their own savepoint before this runs. A ttl that
    cannot be read (not an integer, or an expiry past BIGINT) or that the database refuses is logged, and the row
    stays pinned; the next harvest tries again. A negative ttl ("delete at once") expires it now.
    """
    meta = blob.get("meta")
    raw = meta.get(EXEC_TTL_BEFORE_PIN_KEY) if isinstance(meta, dict) else None
    if raw is None:
        return  # never pinned: an older agent, or no committed move
    try:
        if isinstance(raw, bool) or not isinstance(raw, (int, str)):
            raise TypeError(type(raw).__name__)
        ttl = int(raw)
    except (TypeError, ValueError):
        logger.warning("exec evidence: a finished execute job's pinned ttl cannot be read; the row stays pinned", job_key=key, ttl=repr(raw)[:64])
        return
    if ttl == 0:
        return  # kept forever by the operator's worker_keep_result; nothing to give back
    expire_at = _expiry_from_now(max(ttl, 0))
    if expire_at > _INT64_MAX:
        logger.warning("exec evidence: a finished execute job's pinned ttl is past any expiry; the row stays pinned", job_key=key, ttl=repr(raw)[:64])
        return
    try:
        async with session.begin_nested():
            await session.execute(_UNPIN_SQL, {"key": key, "expire_at": expire_at})
    except (DataError, IntegrityError):
        logger.warning("exec evidence: the database refused a finished execute job's expiry; the row stays pinned", job_key=key, exc_info=True)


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
    async with session.begin_nested():
        written = await record_commit_flags(session, key, row.queue, blob)
    if row.expire_at is None:
        # Every flag is in the audit log now: let SAQ expire the row as it would have, from now.
        await _unpin_recorded(session, key, blob)
    if written:
        logger.warning("exec evidence: recorded committed moves from a finished execute job's flags", job_key=key, rows=written)
    return written


# --- the release rule (phaze-yflu8.4) ------------------------------------------------------------------------------

UNFINISHED_STATUSES = ("new", "queued", "active", "aborting")
"""SAQ statuses a worker may still run or write."""

BATCH_JOB_LOCK_TIMEOUT_MS = 5_000
"""How long a release waits for one of its batch's job rows. SAQ's own writes hold a job row for one statement, and
every other holder (a harvest, a cancel's abort, another release) for one short transaction, so a wait this long
means a stuck holder: the release gives up, releases nothing, and the next tick (or the next claim) tries again.
Without it, a claim check answering a set-aside copy could hang on a row an idle-in-transaction connection holds."""


class BatchProofsUnavailableError(RuntimeError):
    """The batch's execute job rows could not be locked or read, or a flag could not be written: release nothing."""


@dataclass(frozen=True, slots=True)
class LockedExecuteJob:
    """One ``saq_jobs`` row of a batch's execute job, locked FOR UPDATE by the transaction that is about to release."""

    key: str
    queue: str
    status: str
    raw: str | None
    """The stored blob as text, for the compare-and-swap that retires an orphan; ``None`` when it is not UTF-8."""
    blob: dict[str, Any] | None
    """The decoded blob, read the way SAQ reads it (:func:`decode_job`); ``None`` when SAQ cannot read it either."""
    expire_at: int | None
    now_ms: int
    """The database clock (``NOW()``) at the read, in SAQ's epoch milliseconds."""
    data: bytes = b""
    """The stored bytes exactly as read, for a compare-and-swap that must hold whatever they are (phaze-d3m3b)."""


# Which rows. Every UNFINISHED row that names the batch, on any queue: those are the jobs that may still run, and the
# reconciler judges liveness from exactly this set. And every FINISHED row on the execute queues of the agents whose
# files the batch holds that is still pinned (``expire_at IS NULL``), or, for a release that retires the batch's dead
# job rows (``all_finished``, phaze-d3m3b), every finished one: a finished job with no pin, or one a harvest already
# unpinned, has nothing left to save, but a Retry in /saq could still replay it. A job of another agent cannot vouch for
# this batch's rows. Index plan: both arms lead with ``status`` (and the second with ``queue``), the leading columns of
# SAQ's ``(status, queue, ...)`` indexes, so Postgres reads the broker's backlog and those agents' retained execute-lane
# rows, never the whole table; the batch id's bytes are matched before anything is decoded.
#
# Which bytes. SAQ's loader is ``json.loads`` on the stored bytes, which reads UTF-8 (with or without a BOM), UTF-16
# and UTF-32 (either byte order, with or without a BOM). A row is matched on the batch id in any of those five byte
# forms, and decoded with that same loader (:func:`decode_job`). NOT covered: a blob that spells the batch id with JSON
# ``\u`` escapes, and a row whose bytes do not hold the batch id at all (a poison row of no batch); SAQ writes its blobs
# with ``json.dumps``, which never escapes the ASCII of a UUID.
_BATCH_JOBS_SELECT = """
    SELECT key, queue, status, job, expire_at, (EXTRACT(EPOCH FROM NOW()) * 1000)::bigint AS now_ms
    FROM saq_jobs
    WHERE (
            status = ANY(:unfinished)
            AND (
                position(convert_to(:batch_id, 'UTF8') IN job) > 0
                OR position(CAST(:utf16le AS bytea) IN job) > 0
                OR position(CAST(:utf16be AS bytea) IN job) > 0
                OR position(CAST(:utf32le AS bytea) IN job) > 0
                OR position(CAST(:utf32be AS bytea) IN job) > 0
            )
        )
       OR (
            status = ANY(:finished)
            AND queue = ANY(:queues)
            AND (expire_at IS NULL OR CAST(:all_finished AS boolean))
            AND (
                position(convert_to(:batch_id, 'UTF8') IN job) > 0
                OR position(CAST(:utf16le AS bytea) IN job) > 0
                OR position(CAST(:utf16be AS bytea) IN job) > 0
                OR position(CAST(:utf32le AS bytea) IN job) > 0
                OR position(CAST(:utf32be AS bytea) IN job) > 0
            )
        )
    ORDER BY key
"""
# nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text -- two module constants joined; every value is a bound parameter.
_LOCK_BATCH_JOBS_SQL = text(_BATCH_JOBS_SELECT + "    FOR UPDATE\n")
_READ_BATCH_JOBS_SQL = text(_BATCH_JOBS_SELECT)


_WIDE_NEEDLES = (("utf16le", "utf-16-le"), ("utf16be", "utf-16-be"), ("utf32le", "utf-32-le"), ("utf32be", "utf-32-be"))


def decode_job(job: bytes, queue: str, status: str) -> dict[str, Any] | None:
    """The blob as SAQ reads it, or ``None`` if SAQ cannot read it either. The same steps as ``Queue.deserialize``.

    SAQ 0.26.5: ``json.loads`` on the stored bytes (UTF-8, UTF-16 or UTF-32, with or without a BOM), the ``queue`` key
    popped and compared with the queue that fetched it, then ``Job(**blob, status=<row status>)``. Any of those failing
    makes SAQ raise, inside the dequeue's own transaction, which rolls back: no worker can ever start such a row
    (``tests/integration/test_saq_abort_unreadable_job.py``). phaze-d3m3b: ONE loader, SAQ's own. Before, phaze read
    UTF-8 first, so a UTF-16 row that SAQ still runs read as unknown and held its batch for ever.
    """
    if not job:
        return None
    try:
        blob = json.loads(bytes(job))
        if not isinstance(blob, dict) or blob.get("queue") != queue:
            return None
        fields: dict[str, Any] = {str(name): value for name, value in blob.items() if name != "queue"}
        fields["status"] = status
        Job(**fields)
    except Exception:  # anything SAQ's own load would raise on: ValueError, RecursionError, TypeError, KeyError
        return None
    return blob


def _text(job: bytes) -> str | None:
    try:
        return bytes(job).decode("utf-8")
    except UnicodeDecodeError:
        return None


def _is_batch_job(blob: dict[str, Any] | None, batch_id: uuid.UUID) -> bool:
    kwargs = blob.get("kwargs") if blob is not None else None
    return blob is not None and blob.get("function") == EXECUTE_TASK and isinstance(kwargs, dict) and kwargs.get("batch_id") == str(batch_id)


async def lock_batch_jobs(
    session: AsyncSession, batch_id: uuid.UUID, *, lock_timeout_ms: int | None = None, all_finished: bool = False
) -> list[LockedExecuteJob]:
    """Lock every execute job row of ``batch_id``, whatever its status, in key order. Does NOT commit.

    Returns the rows this batch's execute jobs own, plus any row whose blob SAQ cannot read (``blob is None``). The
    locks are held until the caller's transaction ends, so no worker can write a flag between this read and the
    caller's release (which rows: see ``_BATCH_JOBS_SELECT``; ``all_finished`` adds the batch's unpinned finished
    rows). Raises :class:`BatchProofsUnavailableError` on a lock timeout or any database failure, a missing
    ``saq_jobs`` table included (unknown is not empty); the savepoint it runs in is rolled back, so the caller's
    transaction stays usable.
    """
    return await _batch_jobs(session, batch_id, lock=True, lock_timeout_ms=lock_timeout_ms, all_finished=all_finished)


async def read_batch_jobs(session: AsyncSession, batch_id: uuid.UUID) -> list[LockedExecuteJob]:
    """The rows :func:`lock_batch_jobs` would lock, read WITHOUT a lock: for a page that only describes the batch, and for cancel.

    Raises :class:`BatchProofsUnavailableError` as :func:`lock_batch_jobs` does. Nothing may be released on this read.
    """
    return await _batch_jobs(session, batch_id, lock=False, lock_timeout_ms=None, all_finished=False)


async def _batch_jobs(
    session: AsyncSession, batch_id: uuid.UUID, *, lock: bool, lock_timeout_ms: int | None, all_finished: bool
) -> list[LockedExecuteJob]:
    try:
        async with session.begin_nested():
            agent_ids = sorted(
                (
                    await session.execute(
                        select(FileRecord.agent_id)
                        .join(RenameProposal, RenameProposal.file_id == FileRecord.id)
                        .where(RenameProposal.exec_batch_id == batch_id)
                        .distinct()
                    )
                ).scalars()
            )
            previous = (await session.execute(select(func.current_setting("lock_timeout")))).scalar_one()
            # Transaction-local, and undone with the savepoint if the lock fails; restored below if it does not.
            await session.execute(
                select(func.set_config("lock_timeout", f"{int(BATCH_JOB_LOCK_TIMEOUT_MS if lock_timeout_ms is None else lock_timeout_ms)}ms", True))
            )
            rows = (
                await session.execute(
                    _LOCK_BATCH_JOBS_SQL if lock else _READ_BATCH_JOBS_SQL,
                    {
                        "unfinished": list(UNFINISHED_STATUSES),
                        "finished": list(FINISHED_STATUSES),
                        "queues": execute_queue_names(agent_ids),
                        "batch_id": str(batch_id),
                        "all_finished": all_finished,
                        **{name: str(batch_id).encode(codec) for name, codec in _WIDE_NEEDLES},
                    },
                )
            ).all()
            await session.execute(select(func.set_config("lock_timeout", previous, True)))
    except SQLAlchemyError as exc:
        raise BatchProofsUnavailableError(f"could not lock the execute jobs of batch {batch_id}: {exc}") from exc
    jobs = []
    for row in rows:
        data = bytes(row.job)
        raw, blob = _text(data), decode_job(data, row.queue, row.status)
        if blob is None or _is_batch_job(blob, batch_id):
            jobs.append(LockedExecuteJob(row.key, row.queue, row.status, raw, blob, row.expire_at, int(row.now_ms), data))
    return jobs


async def save_locked_proofs(session: AsyncSession, jobs: list[LockedExecuteJob], *, only: Collection[uuid.UUID] | None = None) -> int:
    """Record the ``moved:`` flags of ``jobs`` (from :func:`lock_batch_jobs`) in the caller's transaction. Returns rows written.

    Each job in its own SAVEPOINT. A blob that can never be read -- not JSON, a flag naming a proposal the job does not
    carry, a forged ``log_id``, a value the database refuses -- is logged and skipped: it cannot hold the batch for
    ever, and without its proof the next Execute ends that row FAILED naming the destination. Any other database
    failure raises :class:`BatchProofsUnavailableError`, and the caller releases nothing.

    Only a save of EVERY flag (``only=None``) gives a finished job its expiry back, after the flags, in a savepoint
    of its own (:func:`_unpin_recorded`). A save with ``only`` leaves the row pinned: it may carry a started row's
    flag that this release did not record, and the harvest unpins it once it has recorded them all.
    """
    written = 0
    for job in jobs:
        if job.blob is None:
            logger.warning("exec evidence: an execute job of the released batch cannot be read; released without its flags", job_key=job.key)
            continue
        try:
            async with session.begin_nested():
                written += await record_commit_flags(session, job.key, job.queue, job.blob, only=only)
        except (DataError, IntegrityError):
            logger.warning("exec evidence: the database refused an execute job's flags; released without them", job_key=job.key, exc_info=True)
            continue
        except SQLAlchemyError as exc:
            raise BatchProofsUnavailableError(f"could not record the flags of execute job {job.key}: {exc}") from exc
        except Exception:  # a blob that can never be read; see the docstring
            logger.warning("exec evidence: an execute job's flags cannot be read; released without them", job_key=job.key, exc_info=True)
            continue
        if only is None and job.status in FINISHED_STATUSES and job.expire_at is None:
            try:
                await _unpin_recorded(session, job.key, job.blob)
            except SQLAlchemyError as exc:
                raise BatchProofsUnavailableError(f"could not give execute job {job.key} its expiry back: {exc}") from exc
    return written


async def save_batch_move_proofs(session: AsyncSession, batch_id: uuid.UUID, *, only: Collection[uuid.UUID] | None = None) -> list[LockedExecuteJob]:
    """THE RELEASE RULE, strict form: call this, in the same transaction, right before an UPDATE that takes rows of ``batch_id`` out of EXECUTING.

    When to use which. THIS function for any release that may take a STARTED row (``exec_started_at`` set) out of
    EXECUTING -- the reconciler, and the dead-batch cleanup (phaze-d3m3b) -- and stop on its error: such a row's move
    may have committed, and its flag may be the only proof. :func:`save_proofs_before_unstarted_release` only for a
    release whose own UPDATE says ``exec_started_at IS NULL``, which no flag can concern.

    Locks every execute job row of the batch (:func:`lock_batch_jobs`), records their flags (:func:`save_locked_proofs`;
    ``only`` limits that to the rows the caller releases), and returns the locked rows. The caller then releases and
    COMMITS: the flags and the release land together, and the row locks keep every worker's write out until they have.
    Raises :class:`BatchProofsUnavailableError`: release nothing, and let the next attempt try again.
    """
    jobs = await lock_batch_jobs(session, batch_id)
    await save_locked_proofs(session, jobs, only=only)
    return jobs


async def save_proofs_before_unstarted_release(session: AsyncSession, batch_id: uuid.UUID, proposal_ids: Collection[uuid.UUID]) -> None:
    """THE RELEASE RULE, unstarted-release form: for a release whose UPDATE itself says ``exec_started_at IS NULL``. Never blocks it.

    When to use which. THIS function only when the releasing UPDATE carries ``exec_started_at IS NULL`` in its WHERE
    (decided in the write, never in an earlier read: a claim that lands between the two keeps its row). Any release
    that may take a STARTED row must use :func:`save_batch_move_proofs` and stop on its error.

    Used by cancel, the claim check's set-aside release, and the dispatcher's release of rows it never sent. Such a
    row cannot carry a flag: a job writes ``moved:`` only after the claim check said yes, and that yes stamps
    ``exec_started_at`` in the same UPDATE (``routers/agent_proposals``); nothing clears the stamp but a release that
    also takes the row out of the batch. No path writes a flag without that stamp: the legacy commit-marker replay
    writes none (``tasks/execution._compute_proposed`` flags only a commit or a match with this job's own intent hash),
    an agent older than phaze-7c4gr writes no flags at all, one older than phaze-hbfms is never dispatched to
    (phaze-xxmru), and a replay that skips the claim does so only for a proposal whose move began in that same job,
    after its claim. So the proofs are saved, under the same locks and in the same transaction,
    whenever the broker can be read, and when it cannot the release goes ahead, as these paths always have (a cancel
    with an unreadable broker still releases its unstarted rows, phaze-o63kv). A release of STARTED rows (the
    reconciler, the dead-batch cleanup) must use :func:`save_batch_move_proofs` and stop on its error.
    """
    if not proposal_ids:
        return
    try:
        await save_batch_move_proofs(session, batch_id, only=proposal_ids)
    except BatchProofsUnavailableError:
        logger.warning(
            "exec evidence: the batch's job rows could not be locked; releasing rows whose move never began anyway",
            batch_id=str(batch_id),
            exc_info=True,
        )
