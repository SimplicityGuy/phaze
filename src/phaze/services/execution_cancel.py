"""Cancel an Execute batch, and recover proposals a dead batch left in EXECUTING (phaze-o63kv, review R1 F3).

Review R1 F3: ``execdispatch:active`` is held for ``DISPATCH_CLAIM_TTL_SECONDS`` (24 h), so a batch
whose agent never reports blocked every later Execute for a day, and nothing could cancel one. Since
phaze-jm3z5 a dispatched row is EXECUTING, so a dead batch also strands its rows there, where undo,
edit and reject all refuse them.

**Cancel** (:func:`cancel_batch`, behind ``POST /execution/batches/{batch_id}/cancel``) means "start no
new file". A file whose move has already begun finishes and is reported as usual:

1. Redis, atomically: mark ``exec:{batch_id}`` ``cancelled`` (only if it exists and is not terminal) and
   CAS-release the sentinel (only if it still names this batch).
2. Abort the batch's QUEUED ``execute_approved_batch`` jobs, each under a row lock that re-checks it is
   still queued (:func:`abort_queued_job`). An ACTIVE job is deliberately NOT aborted: in the pinned
   saq (0.26.5), ``Queue.abort`` on an active job sets it ABORTING, and the agent worker's abort timer
   then ``task.cancel()``s the job within a second -- cutting the move in flight off at its current
   await, after the copy but before the verify, the source unlink and the report. Left running, the
   job reaches its next proposal, whose claim check (phaze-hbfms) is refused because step 3 took the
   row back, and drains in milliseconds per remaining proposal. A QUEUED job that has already run
   (``attempts > 0``, a retry) is not aborted either: its earlier attempt may have moved a file without
   reporting it, and its replay is what reports that file.
3. Return to APPROVED (``exec_batch_id`` cleared) every row of the batch still EXECUTING that no job
   has STARTED (``exec_started_at IS NULL``). The agent's claim check stamps that column in the same
   conditional UPDATE that says yes (``routers/agent_proposals``), so claim and cancel serialize on
   the row: a row is either started (and stays EXECUTING until the agent reports) or released (and its
   claim is refused). A row the agent reported EXECUTED or FAILED is not EXECUTING, so the release's
   ``WHERE status = 'executing'`` leaves it alone however the two race.

**Recovery** (:func:`reconcile_stranded_batches`, the controller cron in
``tasks/exec_batch_reconciler``) releases the EXECUTING rows of a batch that is provably over:
its ``exec:`` hash is gone (or terminal), AND no job for it is live. Liveness is SAQ's own, never a
clock: a job is live while it is queued, or active/aborting and not ``Job.stuck`` by its own
heartbeat, or stuck but still retryable (SAQ's sweep is about to requeue it, and a replay never
re-asks the claim for a file whose move began). A batch whose hash expired while its job is still
heartbeating -- a large cross-filesystem batch can legitimately outlive the 24 h TTL since
phaze-3me4j -- is left alone.

**A job whose agent is gone** (phaze-9sftf.6, PR #860 review). "Queued" and "stuck but retryable" both
mean "SAQ will run this again", and only a worker of the job's own queue ever does: the sweep that
requeues a stuck job (``PostgresQueue.sweep``) and the dequeue that starts a queued one run inside that
queue's worker, and every agent has its own queues. When the agent host dies or is revoked, nothing
ever runs such a job again, so counting it live kept its batch's started rows EXECUTING forever. Such a
job is an *orphan* when its owning agent (``kwargs.agent_id``) is gone (:func:`find_gone_agents`). The
verdict starts from the fleet's one liveness rule, :func:`phaze.services.agent_liveness.classify`:

- ``revoked``, ``never`` seen, or no agent row at all: gone at once. Revocation (and deleting the row) is
  a deliberate act, and such an agent can no longer authenticate, so it can neither claim nor report;
  waiting buys nothing.
- ``dead`` (silent for ``AGENT_LIVENESS_STALE_SECONDS``, 300 s): gone only once it has been silent for
  :data:`ORPHAN_AGENT_SILENCE_SECONDS` (1800 s, ``EXECUTE_JOB_HEARTBEAT_SEC``). 300 s is the right
  bound for a status pill, not for deleting work: an agent restart or redeploy that takes over five
  minutes would otherwise lose its queued execute jobs and send their rows back to APPROVED, so the
  operator would have to press Execute again after every slow deploy. 1800 s is the silence a RUNNING
  job is already given before SAQ calls it stuck, so a queued job's agent gets the same, and it is
  longer than the 900 s reconcile grace.

The reconciler DELETEs an orphan's ``saq_jobs`` row, then releases the batch's rows in the same
transaction. How that relates to the other clocks:

- An ACTIVE job only becomes an orphan once ``Job.stuck`` says so, i.e. after
  ``EXECUTE_JOB_HEARTBEAT_SEC`` (1800 s) without a touch. A job that touches its heartbeat is never
  an orphan, whatever its agent's own heartbeat says: the touch is a broker write by a live worker.
- A live agent's own worker sweeps its queue every 60 s (SAQ's default ``sweep`` timer), so it requeues a
  stuck job within a minute of it going stuck. A live, ``stale`` (90-300 s) or recently ``dead`` (under
  1800 s) agent's job is left to SAQ's retry, untouched. An agent whose broker is wedged stops beating
  and exits on its own after 300 s (``AGENT_BROKER_EXIT_BEATS``), so by 1800 s of silence no worker of
  its is left to sweep or dequeue.
- The 900 s ``RECONCILE_GRACE_SECONDS`` still applies to the rows. Release therefore needs the hash
  gone or terminal, the rows 900 s old, the job 1800 s silent (if it was active), and the agent 1800 s
  silent (or revoked, or unknown), all at once.

Why the controller deletes the job rather than only ignoring it: if a gone agent comes back, its
worker's first sweep would requeue a stuck job it can still see, and the replay skips the claim check
for every proposal whose move began -- so a row the reconciler had released (and the next Execute may
have re-dispatched) would be moved by two jobs. The DELETE is a compare-and-swap on the job's status and
its whole stored blob, so it loses to any write a worker makes first (a touch, a dequeue, a sweep's
retry) and that job stays live. A worker that wins the other way finds no row: SAQ's sweep, retry,
heartbeat touch and finish are all ``UPDATE ... WHERE key = ...``, which do nothing on a missing key
(``Job.refresh`` raises, ending that sweep pass), and dequeue cannot select it. The two reapers
already release ``saq_jobs`` rows by DELETE for the same reason (``tasks/active_reaper``).

Started rows of a dead batch go back to APPROVED too, so the next Execute retries the move; the move
engine is built for replay (intent hash, commit marker, re-verify). Operator decision 2026-12-23,
recorded on bead phaze-o63kv. Question as put: "when a batch dies partway through a move, the row for
the file being moved goes back to approved, and the next Execute retries the move ... Is retrying OK,
or do you want it marked failed instead?" Answer as given: "retrying is ok".

CONTROL-ONLY: reads ``saq_jobs`` and the proposals table through the controller's own session; never
imported by the agent worker.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import math
from typing import TYPE_CHECKING, Any, cast

from asyncpg import exceptions as pg_exc
from saq.job import Status
from sqlalchemy import CursorResult, func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
import structlog

from phaze.constants import EXECUTE_JOB_HEARTBEAT_SEC
from phaze.models.agent import Agent
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.agent_exec_batches import ACTIVE_DISPATCH_KEY, BATCH_KEY_PREFIX, CANCELLED_STATUS, _get_cancel_batch_script
from phaze.services.agent_liveness import AgentStatus, classify
from phaze.services.enqueue_router import lane_for_task
from phaze.services.execution_evidence import (
    UNFINISHED_STATUSES,
    BatchProofsUnavailableError,
    LockedExecuteJob,
    harvest_commit_flags,
    lock_batch_jobs,
    save_locked_proofs,
    save_proofs_before_unstarted_release,
)


if TYPE_CHECKING:
    import uuid

    from redis.asyncio import Redis
    from saq import Queue
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.services.agent_task_router import AgentTaskRouter


logger = structlog.get_logger(__name__)

EXECUTE_TASK = "execute_approved_batch"

TERMINAL_BATCH_STATUSES = frozenset({"complete", "complete_with_errors", CANCELLED_STATUS})
"""``exec:{batch_id}`` statuses no sub-job report changes any more."""

ABORT_REASON = "cancelled by the operator"

# SAQ's ``Job`` dataclass defaults (saq/job.py, 0.26.5). ``Job.to_dict`` omits a field equal to its
# default, so a blob without the key carries this value.
_SAQ_DEFAULT_TIMEOUT = 10
_SAQ_DEFAULT_RETRIES = 1

# Unfinished SAQ statuses. ``complete`` / ``failed`` / ``aborted`` are terminal: SAQ never runs such a row again.
_UNFINISHED = ("new", "queued", "active", "aborting")

# ``kwargs.batch_id`` is the ``ExecuteApprovedBatchPayload.batch_id`` the dispatcher enqueued (``model_dump(mode="json")``,
# so a plain string). Only unfinished rows are read: a finished one can no longer move anything, and filtering on the
# status column first keeps the blob decode off the bulk of ``saq_jobs``.
_BATCH_JOBS_SQL = text(
    """
    SELECT key, queue, status, convert_from(job, 'UTF8') AS blob, (EXTRACT(EPOCH FROM NOW()) * 1000)::bigint AS now_ms
    FROM saq_jobs
    WHERE status IN ('new', 'queued', 'active', 'aborting')
      AND convert_from(job, 'UTF8')::jsonb->>'function' = :function
      AND convert_from(job, 'UTF8')::jsonb->'kwargs'->>'batch_id' = :batch_id
    ORDER BY key
    """
)


@dataclass(frozen=True, slots=True)
class BatchJob:
    """One unfinished ``execute_approved_batch`` row in ``saq_jobs``, with the database clock it was read at."""

    key: str
    queue: str
    status: str
    blob: dict[str, Any]
    now_ms: int
    raw: str | None = None
    """The stored blob exactly as read, for the compare-and-swap that retires an orphan. ``None``: never retired."""

    @property
    def agent_id(self) -> str | None:
        kwargs = self.blob.get("kwargs") or {}
        agent_id = kwargs.get("agent_id") if isinstance(kwargs, dict) else None
        return agent_id if isinstance(agent_id, str) else None

    @property
    def stuck(self) -> bool:
        """``saq.Job.stuck``, evaluated on the stored blob: active or aborting, and past its timeout or heartbeat."""
        if self.status not in ("active", "aborting"):
            return False
        timeout = _as_int(self.blob.get("timeout"), _SAQ_DEFAULT_TIMEOUT)
        heartbeat = _as_int(self.blob.get("heartbeat"), 0)
        started = _as_int(self.blob.get("started"), 0)
        touched = _as_int(self.blob.get("touched"), 0)
        return bool((timeout and (self.now_ms - started) / 1000 > timeout) or (heartbeat and (self.now_ms - touched) / 1000 > heartbeat))

    @property
    def retryable(self) -> bool:
        """``saq.Job.retryable``: SAQ's sweep requeues a stuck job while ``retries > attempts``."""
        return _as_int(self.blob.get("retries"), _SAQ_DEFAULT_RETRIES) > _as_int(self.blob.get("attempts"), 0)

    @property
    def live(self) -> bool:
        """Whether this job may still move a file: queued, running and heartbeating, or stuck but about to be retried."""
        if self.status in ("new", "queued"):
            return True
        if not self.stuck:
            return True
        # SAQ's sweep retries a stuck job while ``retries > attempts`` (``Job.retryable``); the replay then skips the
        # claim check for every proposal whose move began, so releasing those rows now could move a file twice.
        return self.retryable

    @property
    def awaits_its_worker(self) -> bool:
        """Live only because a worker of its own queue will run it again: queued, or stuck but retryable.

        A job that is active and touching its heartbeat is not here: it is being run right now.
        """
        return self.live and (self.status in ("new", "queued") or self.stuck)

    @property
    def has_run(self) -> bool:
        """Whether a worker has ever started this job (SAQ counts ``attempts`` when it starts one, and a retry keeps it)."""
        return _as_int(self.blob.get("attempts"), 0) > 0


def _batch_job(locked: LockedExecuteJob) -> BatchJob:
    return BatchJob(key=locked.key, queue=locked.queue, status=locked.status, blob=locked.blob or {}, now_ms=locked.now_ms, raw=locked.raw)


# SAQ stores these fields as 64-bit integers. A value past that range is not one SAQ wrote, and an unbounded int past
# ~1e308 makes ``(now_ms - started) / 1000`` raise OverflowError, which would stop the whole reconcile pass.
_INT64_MAX = 2**63 - 1


def _as_int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if abs(value) <= _INT64_MAX else default
    if isinstance(value, float) and math.isfinite(value) and abs(value) <= _INT64_MAX:  # SAQ's loader takes NaN and Infinity; int() of either raises
        return int(value)
    return default


class BatchJobsUnreadableError(RuntimeError):
    """``saq_jobs`` could not be read, so whether the batch's jobs are live is unknown."""


async def find_batch_jobs(session: AsyncSession, batch_id: uuid.UUID) -> list[BatchJob]:
    """Every unfinished ``execute_approved_batch`` job for ``batch_id``. Raises :class:`BatchJobsUnreadableError`.

    Runs in a SAVEPOINT so a missing table or a malformed blob leaves the caller's transaction usable.
    """
    try:
        async with session.begin_nested():
            rows = (await session.execute(_BATCH_JOBS_SQL, {"function": EXECUTE_TASK, "batch_id": str(batch_id)})).all()
    except Exception as exc:  # any failure here means "unknown"; callers fail closed on it
        raise BatchJobsUnreadableError(f"could not read saq_jobs for batch {batch_id}: {exc}") from exc
    jobs = []
    for row in rows:
        try:
            blob = json.loads(row.blob)
        except ValueError:
            blob = {}
        jobs.append(
            BatchJob(
                key=row.key, queue=row.queue, status=row.status, blob=blob if isinstance(blob, dict) else {}, now_ms=int(row.now_ms), raw=row.blob
            )
        )
    return jobs


# ``classify`` verdicts under which an agent is gone at once: revoked (its certificate no longer authenticates, so it
# can neither claim nor report) or never seen at all. A ``dead`` agent is gone only after ORPHAN_AGENT_SILENCE_SECONDS.
_GONE_AGENT_STATUSES: frozenset[AgentStatus] = frozenset({"revoked", "never"})

ORPHAN_AGENT_SILENCE_SECONDS = EXECUTE_JOB_HEARTBEAT_SEC
"""How long a ``dead`` agent must have been silent before its jobs are orphans: the silence a running job is given."""


def _agent_is_gone(agent: Agent | None, db_now: datetime) -> bool:
    if agent is None:
        return True
    verdict = classify(agent, db_now)
    if verdict in _GONE_AGENT_STATUSES:
        return True
    return verdict == "dead" and agent.last_seen_at is not None and (db_now - agent.last_seen_at).total_seconds() >= ORPHAN_AGENT_SILENCE_SECONDS


async def find_gone_agents(session: AsyncSession, agent_ids: set[str]) -> set[str]:
    """The ids in ``agent_ids`` whose agent is gone: no agent row, revoked, never seen, or silent for 1800 s.

    Judged against the DATABASE clock, the one ``last_seen_at`` is stamped with (``routers/agent_heartbeat``).
    Raises :class:`BatchJobsUnreadableError` when the agents cannot be read: unknown is not gone.
    """
    if not agent_ids:
        return set()
    try:
        async with session.begin_nested():
            db_now = (await session.execute(select(func.now()))).scalar_one()
            agents = {
                agent.id: agent
                for agent in (await session.execute(select(Agent).where(Agent.id.in_(agent_ids)).execution_options(populate_existing=True))).scalars()
            }
    except Exception as exc:  # any failure here means "unknown"; callers fail closed on it
        raise BatchJobsUnreadableError(f"could not read the agents {sorted(agent_ids)}: {exc}") from exc
    return {agent_id for agent_id in agent_ids if _agent_is_gone(agents.get(agent_id), db_now)}


# The orphan's DELETE is a compare-and-swap on status AND the whole stored blob: any write a worker made since the
# read (a heartbeat touch, a dequeue, a sweep's abort or retry) changes one of them, and that job is then left alone.
_RETIRE_ORPHANED_JOB_SQL = text(
    """
    DELETE FROM saq_jobs
    WHERE key = :key
      AND status = :status
      AND job = convert_to(:raw, 'UTF8')
    RETURNING key
    """
)


class _OrphanChangedError(Exception):
    """An orphan's row changed (or vanished) since it was read; the batch is left for the next tick."""


async def retire_orphaned_jobs(session: AsyncSession, jobs: list[BatchJob]) -> bool:
    """DELETE every one of ``jobs``' ``saq_jobs`` rows, or none of them. Does NOT commit. Returns whether all went.

    Runs in a SAVEPOINT: if any row has changed since it was read, or the delete fails, nothing is deleted and the
    caller leaves the batch alone. The caller commits the deletes together with the rows it releases.
    """
    try:
        async with session.begin_nested():
            for job in jobs:
                if job.raw is None:
                    raise _OrphanChangedError(job.key)
                # phaze-7c4gr / phaze-yflu8.4: a queued or stuck job can carry ``moved:`` flags -- the one proof that its
                # move happened. The caller has already recorded them, under the lock these rows are still held by, in
                # this same transaction (``save_locked_proofs``). ANY new code that deletes execute ``saq_jobs`` rows
                # (phaze-d3m3b: dead job rows) must call ``save_batch_move_proofs`` first, the same way.
                deleted = (
                    await session.execute(_RETIRE_ORPHANED_JOB_SQL, {"key": job.key, "status": job.status, "raw": job.raw})
                ).scalar_one_or_none()
                if deleted is None:
                    raise _OrphanChangedError(job.key)
    except _OrphanChangedError as exc:
        logger.warning("exec reconcile: an orphaned execute job changed since it was read; batch left alone", job_key=str(exc))
        return False
    except Exception:  # unknown is not retired
        logger.warning("exec reconcile: could not retire orphaned execute jobs; batch left alone", exc_info=True)
        return False
    return True


def _queue_for_job(task_router: AgentTaskRouter, job: BatchJob) -> Queue | None:
    """The producer Queue object that owns ``job``'s row, or ``None`` if it is not one this router builds."""
    if job.agent_id is None:
        return None
    for queue in (task_router.queue_for(job.agent_id, lane_for_task(EXECUTE_TASK)), task_router.legacy_base_queue(job.agent_id)):
        if queue.name == job.queue:
            return queue
    return None


async def abort_queued_job(task_router: AgentTaskRouter, job: BatchJob, *, reason: str = ABORT_REASON) -> bool:
    """Abort ``job`` if, and only if, it is still QUEUED and has never run. Returns whether it was aborted.

    A queued job that has run before (``attempts > 0``) is a retry, and its earlier attempt may have moved a
    file and died before reporting it. Its replay is what reports that file (from the move meta it kept), so
    it is left queued: the claim check refuses every proposal cancel released, and only the started ones are
    reported. Aborting it would leave the started row to the reconciler, and the retried move would then end
    FAILED on a missing source instead of EXECUTED.

    The same write as ``PostgresQueue.abort``'s queued branch (``finish(ABORTED)``), but inside a transaction
    that holds the row ``FOR UPDATE`` and re-reads its status first. Dequeue claims rows with
    ``FOR UPDATE SKIP LOCKED``, so a job cannot start between the check and the abort; and a job that
    started before the lock is seen as active and left alone. ``Queue.abort`` itself is not used because
    on an active job it would cancel the move in flight (see the module docstring).
    """
    queue = _queue_for_job(task_router, job)
    if queue is None:
        logger.warning("cancel: execute job is on a queue this controller does not build; left alone", job_key=job.key, queue=job.queue)
        return False
    await queue.connect()
    saq_job = await queue.job(job.key)
    if saq_job is None or saq_job.status != Status.QUEUED or saq_job.attempts > 0:
        return False
    pool = queue.pool  # type: ignore[attr-defined]  # PostgresQueue's psycopg pool
    queue_any = cast("Any", queue)
    async with pool.connection() as conn, conn.transaction():
        current = await queue_any.get_job_status(job.key, for_update=True, connection=conn)
        if current != Status.QUEUED:
            return False
        # Re-read under the lock: the job may have run, died and been re-queued since the read above. Nothing
        # can change the row while this transaction holds it, so this read is the state the abort applies to.
        locked = await queue.job(job.key)
        if locked is None or locked.status != Status.QUEUED or locked.attempts > 0:
            return False
        await queue.finish(locked, Status.ABORTED, error=reason, connection=conn)
    return True


async def release_unstarted_proposals(session: AsyncSession, batch_id: uuid.UUID) -> int:
    """``executing -> approved`` for every row of ``batch_id`` no job has started. Does NOT commit. Returns how many.

    ``WHERE status = 'executing' AND exec_batch_id = batch_id AND exec_started_at IS NULL``: a row the agent
    already reported on, a row another batch has claimed, and a row whose move has begun are all left alone.
    """
    result = await session.execute(
        update(RenameProposal)
        .where(
            RenameProposal.exec_batch_id == batch_id,
            RenameProposal.status == ProposalStatus.EXECUTING.value,
            RenameProposal.exec_started_at.is_(None),
        )
        .values(status=ProposalStatus.APPROVED.value, exec_batch_id=None, updated_at=func.now())
    )
    return cast("CursorResult[Any]", result).rowcount


async def release_unstarted_proposals_with_proofs(session: AsyncSession, batch_id: uuid.UUID) -> int:
    """The release rule (its unstarted-release form), then :func:`release_unstarted_proposals`. Does NOT commit.

    Returns how many rows went back. The job rows are locked AFTER :func:`cancel_batch`'s aborts, which write them on
    their own connections, so this transaction never waits on itself.
    """
    unstarted = select(RenameProposal.id).where(
        RenameProposal.exec_batch_id == batch_id,
        RenameProposal.status == ProposalStatus.EXECUTING.value,
        RenameProposal.exec_started_at.is_(None),
    )
    await save_proofs_before_unstarted_release(session, batch_id, set((await session.execute(unstarted)).scalars()))
    return await release_unstarted_proposals(session, batch_id)


async def count_started_proposals(session: AsyncSession, batch_id: uuid.UUID) -> int:
    """Rows of ``batch_id`` still EXECUTING whose move has begun: the files a cancel lets finish."""
    stmt = (
        select(func.count())
        .select_from(RenameProposal)
        .where(
            RenameProposal.exec_batch_id == batch_id,
            RenameProposal.status == ProposalStatus.EXECUTING.value,
            RenameProposal.exec_started_at.is_not(None),
        )
    )
    return int((await session.execute(stmt)).scalar_one())


@dataclass(frozen=True, slots=True)
class CancelOutcome:
    """What one cancel did, in the terms the Execute page reports."""

    batch_id: uuid.UUID
    marked: bool
    """The batch hash existed, was not yet terminal, and is now ``cancelled``."""
    released_lock: bool
    """The sentinel named this batch and is now free: a new Execute can dispatch."""
    aborted_jobs: int
    """Queued jobs aborted before they started."""
    running_jobs: int
    """Jobs already running, left to drain: each finishes its file in flight, and every later claim is refused."""
    jobs_unknown: bool
    """``saq_jobs`` could not be read, so no job was aborted. The claim check still refuses every released row."""
    released: int
    """Rows returned to APPROVED."""
    still_moving: int
    """Rows whose move had begun; they stay EXECUTING until the agent reports them."""


async def cancel_batch(*, session: AsyncSession, redis_client: Redis, task_router: AgentTaskRouter, batch_id: uuid.UUID) -> CancelOutcome:
    """Cancel ``batch_id``: Redis first, then its queued jobs, then its unstarted rows. COMMITS. Idempotent.

    Safe to repeat and safe on a batch that is already over: every step is conditional on the state it changes.
    """
    marked, released_lock = await _get_cancel_batch_script(redis_client)(
        keys=[f"{BATCH_KEY_PREFIX}{batch_id}", ACTIVE_DISPATCH_KEY],
        args=[str(batch_id), datetime.now(UTC).isoformat()],
        client=redis_client,
    )
    aborted = running = 0
    jobs_unknown = False
    try:
        jobs = await find_batch_jobs(session, batch_id)
    except BatchJobsUnreadableError:
        logger.warning("cancel: could not read the batch's jobs; none aborted, the claim check refuses every released row", batch_id=str(batch_id))
        jobs, jobs_unknown = [], True
    for job in jobs:
        if job.status in ("new", "queued") and not job.has_run:
            try:
                if await abort_queued_job(task_router, job):
                    aborted += 1
                    continue
            except Exception:  # an abort that fails leaves a job that will be refused at every claim; never fail the cancel
                logger.exception("cancel: could not abort a queued execute job", batch_id=str(batch_id), job_key=job.key)
        running += 1
    released = await release_unstarted_proposals_with_proofs(session, batch_id)
    still_moving = await count_started_proposals(session, batch_id)
    await session.commit()
    outcome = CancelOutcome(
        batch_id=batch_id,
        marked=bool(marked),
        released_lock=bool(released_lock),
        aborted_jobs=aborted,
        running_jobs=running,
        jobs_unknown=jobs_unknown,
        released=released,
        still_moving=still_moving,
    )
    logger.warning(
        "execute batch cancelled",
        batch_id=str(batch_id),
        marked=outcome.marked,
        released_lock=outcome.released_lock,
        aborted_jobs=aborted,
        running_jobs=running,
        jobs_unknown=jobs_unknown,
        released=released,
        still_moving=still_moving,
    )
    return outcome


# A dispatch commits its claim before it seeds the batch hash and enqueues (``routers/execution.start_execution``),
# so a row claimed a moment ago has neither yet. The reconciler leaves rows younger than this alone.
RECONCILE_GRACE_SECONDS = 900


async def _batch_hash_over(redis_client: Redis, batch_id: uuid.UUID) -> bool:
    """True when ``exec:{batch_id}`` is gone or terminal. A Redis fault raises: the caller fails closed."""
    status = await redis_client.hget(f"{BATCH_KEY_PREFIX}{batch_id}", "status")
    exists = status is not None or bool(await redis_client.exists(f"{BATCH_KEY_PREFIX}{batch_id}"))
    if not exists:
        return True
    text_status = status.decode() if isinstance(status, bytes) else status
    return text_status in TERMINAL_BATCH_STATUSES


@dataclass(frozen=True, slots=True)
class _Released:
    """What one batch's release did."""

    released: int
    started: int
    jobs: list[BatchJob]
    orphans: list[BatchJob]
    gone: set[str]


async def _release_if_over(session: AsyncSession, batch_id: uuid.UUID) -> _Released | None:
    """Release ``batch_id``'s EXECUTING rows if none of its jobs is live, under the release rule. Does NOT commit.

    phaze-yflu8.4: EVERY execute job row of the batch, whatever its status, is locked before liveness is judged, and
    the locks are held until the caller commits the release. No worker can then finish, retry or write a flag between
    this read and the release, and the flags of every job -- one stuck on its last try, one that finished a moment
    ago -- are recorded in the release's own transaction. All of it runs in a SAVEPOINT: a batch that is left alone
    (still live, or its state unknown) rolls it back, which drops its locks at once. ``None``: left alone.
    """
    held = await session.begin_nested()
    try:
        outcome = await _judge_and_release(session, batch_id)
    except BaseException:
        await held.rollback()
        raise
    if outcome is None:
        await held.rollback()  # still running, or its state unknown: drop the locks
    else:
        await held.commit()
    return outcome


async def _judge_and_release(session: AsyncSession, batch_id: uuid.UUID) -> _Released | None:
    """The body of :func:`_release_if_over`, inside its SAVEPOINT, which the caller rolls back on ``None`` or an error."""
    try:
        locked = await lock_batch_jobs(session, batch_id)
        unreadable = [job.key for job in locked if job.blob is None and job.status in UNFINISHED_STATUSES]
        if unreadable:
            # Fail closed: an unfinished row we cannot read may still be run, since SAQ's own loader takes bytes
            # ours does not (``json.loads`` on bytes also reads UTF-16 and UTF-32; the lock query finds such a row by
            # the batch id in all five byte forms, see ``_LOCK_BATCH_JOBS_SQL``). As before phaze-yflu8.4, when
            # such a row made the job query raise. Only a FINISHED unreadable row, which nothing runs again, is
            # skipped and released (``save_locked_proofs``). No way out is built here; phaze-d3m3b (dead batches) owns it.
            logger.warning("exec reconcile: an unfinished job of the batch cannot be read; left alone", batch_id=str(batch_id), keys=unreadable)
            return None
        jobs = [_batch_job(job) for job in locked if job.blob is not None and job.status in UNFINISHED_STATUSES]
        # Only a job that waits for its own worker can be an orphan; a heartbeating one is being run right now.
        gone = await find_gone_agents(session, {job.agent_id for job in jobs if job.awaits_its_worker and job.agent_id is not None})
    except (BatchProofsUnavailableError, BatchJobsUnreadableError):
        logger.warning("exec reconcile: could not lock the batch's jobs or read their agents; left alone", batch_id=str(batch_id), exc_info=True)
        return None
    orphans = [job for job in jobs if job.awaits_its_worker and job.agent_id in gone]
    orphan_keys = {job.key for job in orphans}
    if any(job.live for job in jobs if job.key not in orphan_keys):
        return None
    try:
        await save_locked_proofs(session, locked)
    except BatchProofsUnavailableError:
        logger.warning("exec reconcile: could not save the batch's move proofs; left alone", batch_id=str(batch_id), exc_info=True)
        return None
    if orphans and not await retire_orphaned_jobs(session, orphans):
        return None
    started = await count_started_proposals(session, batch_id)
    result = await session.execute(
        update(RenameProposal)
        .where(RenameProposal.exec_batch_id == batch_id, RenameProposal.status == ProposalStatus.EXECUTING.value)
        .values(status=ProposalStatus.APPROVED.value, exec_batch_id=None, exec_started_at=None, updated_at=func.now())
    )
    return _Released(cast("CursorResult[Any]", result).rowcount, started, jobs, orphans, gone)


# Database and connection faults end the pass as before: the session may be unusable, and the next tick retries the
# whole pass. Cancellation is a BaseException and is never caught. Anything else is one batch's own fault (below).
_RECONCILE_PROPAGATES: tuple[type[Exception], ...] = (SQLAlchemyError, pg_exc.PostgresError, pg_exc.InterfaceError, OSError)


async def reconcile_stranded_batches(session: AsyncSession, redis_client: Redis, *, grace_seconds: int = RECONCILE_GRACE_SECONDS) -> dict[str, int]:
    """Release the EXECUTING rows of every batch that is over: hash gone or terminal, and no live job. COMMITS.

    Returns ``{"batches": released batches, "released": rows released, "started": of which had begun moving}``.
    A batch whose state cannot be read (Redis or ``saq_jobs`` unreadable) is left alone. A batch whose release raises
    anything else is logged with its id and traceback, keeps every row, and the pass goes on to the next batch;
    database and connection errors, and cancellation, end the pass (``_RECONCILE_PROPAGATES``).
    """
    # phaze-rijfy: ``updated_at`` is written by the DATABASE clock (``now()`` in the claim), so the cutoff is read from that same clock. The host
    # clock can differ by tens of milliseconds, which with a zero grace made a just-claimed row look too new. ``clock_timestamp()``, not ``now()``:
    # ``now()`` is the transaction start, which a row written in this same transaction would equal and fail the strict ``<``.
    cutoff = func.clock_timestamp() - timedelta(seconds=grace_seconds)
    # phaze-7c4gr: first, copy the commit flags of every finished execute job into the audit log, each in its own short
    # transaction, and give harvested rows their expiry back. This pass is no longer what protects a release: each
    # release below saves its own batch's proofs under its own locks (phaze-yflu8.4). Any deletion of dead execute
    # job rows added here (phaze-d3m3b) must call ``save_batch_move_proofs`` in its own transaction first.
    await harvest_commit_flags(session)
    candidates = (
        (
            await session.execute(
                select(RenameProposal.exec_batch_id)
                .where(
                    RenameProposal.status == ProposalStatus.EXECUTING.value,
                    RenameProposal.exec_batch_id.is_not(None),
                    RenameProposal.updated_at < cutoff,
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    totals = {"batches": 0, "released": 0, "started": 0}
    for batch_id in sorted(candidate for candidate in candidates if candidate is not None):  # a stable order, pass to pass
        try:
            if not await _batch_hash_over(redis_client, batch_id):
                continue
        except Exception:  # unknown is not over
            logger.warning("exec reconcile: could not read the batch hash; left alone", batch_id=str(batch_id), exc_info=True)
            continue
        try:
            outcome = await _release_if_over(session, batch_id)
        except _RECONCILE_PROPAGATES:
            raise
        except Exception:
            # One batch's unexpected fault must not end the pass for every other batch. Fail closed: its savepoint is
            # already rolled back (``_release_if_over``), so nothing of it is released and its proofs stay where they were.
            logger.exception("exec reconcile: releasing the batch failed; nothing of it is released, next batch", batch_id=str(batch_id))
            continue
        if outcome is None:
            continue
        await session.commit()
        released, started = outcome.released, outcome.started
        if not released:
            continue
        totals["batches"] += 1
        totals["released"] += released
        totals["started"] += min(started, released)
        logger.warning(
            "exec reconcile: released the EXECUTING rows of a batch whose hash is gone and whose jobs are not live",
            batch_id=str(batch_id),
            released=released,
            stale_jobs=len(outcome.jobs),
            orphaned_jobs_retired=len(outcome.orphans),
            gone_agents=sorted(outcome.gone),
        )
        if started:
            # These files' moves had begun when the batch died. The next Execute retries each one; the engine replays
            # from the intent hash and commit marker (operator decision 2026-12-23, bead phaze-o63kv).
            logger.warning(
                "exec reconcile: released rows whose move had begun; the next Execute retries them", batch_id=str(batch_id), started=started
            )
    return totals
