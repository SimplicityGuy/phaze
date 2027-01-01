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
``tasks/exec_batch_reconciler``) releases the EXECUTING rows of a batch that is provably dead: its rows
are past the 900 s grace AND no job for it is live, whatever its ``exec:`` hash says. phaze-d3m3b
(review R1 F3): it used to wait for the hash to be gone or terminal too, so a batch whose job died left
its hash at ``running`` and held its rows and the sentinel for the hash's 24 h TTL. The release now also
deletes the batch's dead job rows (after their proofs, in the same transaction, so a Retry in /saq has
nothing to replay), takes rows SAQ cannot read out of the queue (``aborted``, kept 30 days), and AFTER the
commit marks the hash ``stopped`` with the reason in plain words and frees the sentinel. A crash between
commit and Redis is finished by the next pass, which finds the batch through the sentinel. A running job
SAQ cannot read holds the batch until the operator presses Cancel and the job then sits byte-for-byte
unchanged for 30 minutes (``exec_unreadable_wait:{batch_id}``). Liveness is SAQ's own, never a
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
- The 900 s ``RECONCILE_GRACE_SECONDS`` still applies to the rows. Release of an orphan's batch therefore
  needs the rows 900 s old, the job 1800 s silent (if it was active), and the agent 1800 s silent (or
  revoked, or unknown), all at once.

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

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import hashlib
import math
from typing import TYPE_CHECKING, Any, cast
import uuid

from asyncpg import exceptions as pg_exc
from saq.job import Status
from sqlalchemy import CursorResult, func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
import structlog

from phaze.constants import EXECUTE_JOB_HEARTBEAT_SEC
from phaze.models.agent import Agent
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.agent_exec_batches import (
    ACTIVE_DISPATCH_KEY,
    BATCH_KEY_PREFIX,
    CANCELLED_STATUS,
    STOPPED_STATUS,
    _get_cancel_batch_script,
    _get_stop_batch_script,
)
from phaze.services.agent_liveness import AgentStatus, classify
from phaze.services.enqueue_router import lane_for_task
from phaze.services.execution_evidence import (
    UNFINISHED_STATUSES,
    BatchProofsUnavailableError,
    LockedExecuteJob,
    harvest_commit_flags,
    lock_batch_jobs,
    read_batch_jobs,
    save_locked_proofs,
    save_proofs_before_unstarted_release,
)


if TYPE_CHECKING:
    from collections.abc import Mapping

    from redis.asyncio import Redis
    from saq import Queue
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.services.agent_task_router import AgentTaskRouter


logger = structlog.get_logger(__name__)

EXECUTE_TASK = "execute_approved_batch"

TERMINAL_BATCH_STATUSES = frozenset({"complete", "complete_with_errors", CANCELLED_STATUS, STOPPED_STATUS})
"""``exec:{batch_id}`` statuses no sub-job report changes any more."""

ABORT_REASON = "cancelled by the operator"

# SAQ's ``Job`` dataclass defaults (saq/job.py, 0.26.5). ``Job.to_dict`` omits a field equal to its
# default, so a blob without the key carries this value.
_SAQ_DEFAULT_TIMEOUT = 10
_SAQ_DEFAULT_RETRIES = 1


@dataclass(frozen=True, slots=True)
class BatchJob:
    """One unfinished ``execute_approved_batch`` row in ``saq_jobs``, with the database clock it was read at."""

    key: str
    queue: str
    status: str
    blob: dict[str, Any]
    now_ms: int
    raw: str | None = None
    """The stored blob as UTF-8 text, when it is. Only for a caller that has no :attr:`data`."""
    data: bytes | None = None
    """The stored bytes exactly as read, for the compare-and-swap that retires the row. ``None`` (and no ``raw``): never retired."""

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
    def waiting_to_retry(self) -> bool:
        """Queued again after a failed try, and SAQ's retry delay has not run out yet (``scheduled`` is epoch seconds)."""
        return self.status == "queued" and self.has_run and _as_int(self.blob.get("scheduled"), 0) * 1000 > self.now_ms

    @property
    def error(self) -> str | None:
        """The last line of the error SAQ stored for this job's last try, or ``None``."""
        return _last_line(self.blob.get("error"))

    @property
    def has_run(self) -> bool:
        """Whether a worker has ever started this job (SAQ counts ``attempts`` when it starts one, and a retry keeps it)."""
        return _as_int(self.blob.get("attempts"), 0) > 0


def _batch_job(locked: LockedExecuteJob) -> BatchJob:
    return BatchJob(
        key=locked.key, queue=locked.queue, status=locked.status, blob=locked.blob or {}, now_ms=locked.now_ms, raw=locked.raw, data=locked.data
    )


_ERROR_LINE_CHARS = 200


def _last_line(error: object) -> str | None:
    """The last non-blank line of a stored error (a traceback ends with the exception), cut to a length a card can show."""
    if not isinstance(error, str):
        return None
    lines = [line.strip() for line in error.splitlines() if line.strip()]
    if not lines:
        return None
    last = lines[-1]
    return last if len(last) <= _ERROR_LINE_CHARS else last[: _ERROR_LINE_CHARS - 1] + "\u2026"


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
    """Every unfinished ``execute_approved_batch`` job for ``batch_id`` that SAQ can read. Raises :class:`BatchJobsUnreadableError`.

    Read without a lock (:func:`~phaze.services.execution_evidence.read_batch_jobs`), in a SAVEPOINT so a missing table
    leaves the caller's transaction usable. A row SAQ cannot read is not here (phaze-d3m3b: :func:`batch_job_notes` and the reconciler read those).
    """
    return [_batch_job(job) for job in await _read_unfinished(session, batch_id) if job.blob is not None]


async def _read_unfinished(session: AsyncSession, batch_id: uuid.UUID) -> list[LockedExecuteJob]:
    try:
        rows = await read_batch_jobs(session, batch_id)
    except BatchProofsUnavailableError as exc:  # any failure here means "unknown"; callers fail closed on it
        raise BatchJobsUnreadableError(f"could not read saq_jobs for batch {batch_id}: {exc}") from exc
    return [job for job in rows if job.status in UNFINISHED_STATUSES]


async def batch_job_notes(session: AsyncSession, batch_id: uuid.UUID) -> list[dict[str, object]]:
    """What the running batch's card says about its jobs (phaze-d3m3b). Read-only, no lock; ``[]`` when unknown.

    ``retry``: a job failed and waits out its retry delay (it is not dead, and the card must not say stopped).
    ``unreadable``: a running job SAQ cannot read; the operator is told to press Cancel, and how long the wait is.
    ``unreadable_queued``: a queued job SAQ cannot read; it can never run, and the reconciler takes it out by itself.
    """
    try:
        rows = await _read_unfinished(session, batch_id)
    except BatchJobsUnreadableError:
        return []
    notes: list[dict[str, object]] = []
    for row in rows:
        if row.blob is None:
            kind = "unreadable_queued" if row.status in ("new", "queued") else "unreadable"
            notes.append({"kind": kind, "key": row.key, "wait_minutes": UNREADABLE_WAIT_SECONDS // 60})
            continue
        job = _batch_job(row)
        if job.waiting_to_retry:
            at = datetime.fromtimestamp(_as_int(job.blob.get("scheduled"), 0), UTC)
            notes.append({"kind": "retry", "agent": job.agent_id or "unknown", "error": job.error, "at": at})
    return notes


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


# The DELETE of a dead job's row is a compare-and-swap on status AND the exact stored bytes: any write a worker made
# since the read (a heartbeat touch, a dequeue, a sweep's abort or retry) changes one of them, and that job is then left
# alone. phaze-d3m3b: on the bytes, not their UTF-8 text, so a row in another encoding SAQ reads is retired the same way.
_RETIRE_JOB_SQL = text(
    """
    DELETE FROM saq_jobs
    WHERE key = :key
      AND status = :status
      AND job = :data
    RETURNING key
    """
)


class _OrphanChangedError(Exception):
    """An orphan's row changed (or vanished) since it was read; the batch is left for the next tick."""


def _stored_bytes(job: BatchJob) -> bytes | None:
    if job.data is not None:
        return job.data
    return job.raw.encode("utf-8") if job.raw is not None else None


async def retire_orphaned_jobs(session: AsyncSession, jobs: list[BatchJob]) -> bool:
    """DELETE every one of ``jobs``' ``saq_jobs`` rows, or none of them. Does NOT commit. Returns whether all went.

    Runs in a SAVEPOINT: if any row has changed since it was read, or the delete fails, nothing is deleted and the
    caller leaves the batch alone. The caller commits the deletes together with the rows it releases. phaze-d3m3b:
    the same for every dead job row of a released batch, finished ones included, so a Retry in /saq has no row left
    to replay (a replay skips the claim check for each file whose move began in that job).
    """
    try:
        async with session.begin_nested():
            for job in jobs:
                data = _stored_bytes(job)
                if data is None:
                    raise _OrphanChangedError(job.key)
                # phaze-7c4gr / phaze-yflu8.4: a queued or stuck job can carry ``moved:`` flags -- the one proof that its
                # move happened. The caller has already recorded them, under the lock these rows are still held by, in
                # this same transaction (``save_locked_proofs``). ANY new code that deletes execute ``saq_jobs`` rows
                # must record them first, the same way.
                deleted = (await session.execute(_RETIRE_JOB_SQL, {"key": job.key, "status": job.status, "data": data})).scalar_one_or_none()
                if deleted is None:
                    raise _OrphanChangedError(job.key)
    except _OrphanChangedError as exc:
        logger.warning("exec reconcile: a dead execute job changed since it was read; batch left alone", job_key=str(exc))
        return False
    except Exception:  # unknown is not retired
        logger.warning("exec reconcile: could not retire dead execute jobs; batch left alone", exc_info=True)
        return False
    return True


QUARANTINE_TTL_SECONDS = 30 * 86400
"""How long a job row SAQ cannot read stays in ``saq_jobs`` once it is taken out of the queue: 30 days to look at it."""

# phaze-d3m3b: a row SAQ cannot read can never run (its dequeue raises and rolls back), and while it is queued it is a
# poison row: every dequeue of its queue raises on it, so the agent's later execute jobs never start either. It is
# taken out of the queue, not deleted: ``aborted`` with an expiry, its bytes kept as they are, so SAQ's sweep removes it
# in 30 days and a person can look at it until then. A compare-and-swap on key, status and bytes, under the row lock.
_QUARANTINE_JOB_SQL = text(
    """
    UPDATE saq_jobs
    SET status = 'aborted', expire_at = :expire_at
    WHERE key = :key
      AND status = :status
      AND job = :data
    RETURNING key
    """
)


async def _quarantine_jobs(session: AsyncSession, batch_id: uuid.UUID, jobs: list[LockedExecuteJob]) -> bool:
    """Take every one of ``jobs`` out of the queue (``aborted``, 30-day expiry), or none of them. Does NOT commit.

    Only a row found through its batch is ever taken out: the lock query matches rows on the batch id's bytes. A poison
    row whose bytes do not hold the id of a batch with EXECUTING rows is NOT found, and still blocks its queue.
    """
    try:
        async with session.begin_nested():
            for job in jobs:
                params = {
                    "key": job.key,
                    "status": job.status,
                    "data": job.data,
                    "expire_at": math.floor(datetime.now(UTC).timestamp()) + QUARANTINE_TTL_SECONDS,
                }
                if (await session.execute(_QUARANTINE_JOB_SQL, params)).scalar_one_or_none() is None:
                    raise _OrphanChangedError(job.key)
    except _OrphanChangedError as exc:
        logger.warning("exec reconcile: an unreadable execute job changed since it was read; batch left alone", job_key=str(exc))
        return False
    except Exception:  # unknown is not quarantined
        logger.warning("exec reconcile: could not take unreadable execute jobs out of the queue; batch left alone", exc_info=True)
        return False
    for job in jobs:
        # Key, batch and length only: the bytes are not ours to log, and may hold anything.
        logger.warning(
            "exec reconcile: took an execute job SAQ cannot read out of the queue (aborted, kept 30 days)",
            job_key=job.key,
            queue=job.queue,
            was=job.status,
            batch_id=str(batch_id),
            length=len(job.data),
        )
    return True


UNREADABLE_WAIT_KEY_PREFIX = "exec_unreadable_wait:"
"""``exec_unreadable_wait:{batch_id}``: the Redis hash that times the wait on a running job SAQ cannot read (phaze-d3m3b)."""

UNREADABLE_WAIT_SECONDS = EXECUTE_JOB_HEARTBEAT_SEC
"""How long a running job SAQ cannot read must stay byte-for-byte unchanged, after Cancel, before its batch is released."""

UNREADABLE_WAIT_TTL_SECONDS = QUARANTINE_TTL_SECONDS


async def mark_cancel_for_unreadable_wait(redis_client: Redis, batch_id: uuid.UUID, cancelled_at: str) -> None:
    """Record that the operator pressed Cancel, in the wait's own key, so a lost batch hash cannot lose it. Raises on a Redis fault."""
    key = f"{UNREADABLE_WAIT_KEY_PREFIX}{batch_id}"
    async with redis_client.pipeline(transaction=True) as pipe:
        pipe.hsetnx(key, "cancelled_at", cancelled_at)
        pipe.expire(key, UNREADABLE_WAIT_TTL_SECONDS)
        await pipe.execute()


async def _unreadable_wait_over(redis_client: Redis, batch_id: uuid.UUID, held: list[LockedExecuteJob]) -> bool:
    """Whether every running job in ``held`` (SAQ cannot read it) has sat byte-for-byte unchanged long enough. Raises on a Redis fault.

    Only after Cancel: without ``cancelled_at`` nothing is stamped and the batch is left alone. Each job's stamp is the
    SHA-256 of its bytes and the database clock it was read at. A job whose bytes differ from its stamp (a worker wrote
    it: the job is alive) starts its wait again. Over only when every job's bytes match its stamp and the stamp is more
    than :data:`UNREADABLE_WAIT_SECONDS` old: a worker running a job touches it every heartbeat, which rewrites the
    bytes, so two equal reads that far apart mean no worker has it. A lost key starts the wait again from Cancel.
    """
    key = f"{UNREADABLE_WAIT_KEY_PREFIX}{batch_id}"
    stamps = {_text_of(name): _text_of(value) for name, value in (await redis_client.hgetall(key)).items()}
    if "cancelled_at" not in stamps:
        return False
    over = True
    fresh: dict[str, str] = {}
    for job in held:
        digest = hashlib.sha256(job.data).hexdigest()
        stamp = stamps.get(f"job:{job.key}", "")
        stamped_digest, _, stamped_ms = stamp.partition(":")
        if stamped_digest != digest or not stamped_ms.isdigit():
            fresh[f"job:{job.key}"] = f"{digest}:{job.now_ms}"
            over = False
        elif job.now_ms - int(stamped_ms) <= UNREADABLE_WAIT_SECONDS * 1000:
            over = False
    if fresh:
        async with redis_client.pipeline(transaction=True) as pipe:
            pipe.hset(
                key,
                mapping=cast(
                    "Mapping[bytes | bytearray | memoryview[int] | str | int | float, bytes | bytearray | memoryview[int] | str | int | float]", fresh
                ),
            )
            pipe.expire(key, UNREADABLE_WAIT_TTL_SECONDS)
            await pipe.execute()
    return over


def _text_of(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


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
    unreadable_running: int = 0
    """Running jobs SAQ cannot read (phaze-d3m3b). Their batch's rows go back once each has sat unchanged for 30 minutes."""


async def cancel_batch(*, session: AsyncSession, redis_client: Redis, task_router: AgentTaskRouter, batch_id: uuid.UUID) -> CancelOutcome:
    """Cancel ``batch_id``: Redis first, then its queued jobs, then its unstarted rows. COMMITS. Idempotent.

    Safe to repeat and safe on a batch that is already over: every step is conditional on the state it changes.
    """
    marked, released_lock = await _get_cancel_batch_script(redis_client)(
        keys=[f"{BATCH_KEY_PREFIX}{batch_id}", ACTIVE_DISPATCH_KEY],
        args=[str(batch_id), datetime.now(UTC).isoformat()],
        client=redis_client,
    )
    try:
        await mark_cancel_for_unreadable_wait(redis_client, batch_id, datetime.now(UTC).isoformat())
    except Exception:  # the wait on a running job SAQ cannot read then starts at the next Cancel; nothing else depends on it
        logger.warning("cancel: could not record the cancel for the unreadable-job wait", batch_id=str(batch_id), exc_info=True)
    aborted = running = unreadable_running = 0
    jobs_unknown = False
    try:
        rows = await _read_unfinished(session, batch_id)
    except BatchJobsUnreadableError:
        logger.warning("cancel: could not read the batch's jobs; none aborted, the claim check refuses every released row", batch_id=str(batch_id))
        rows, jobs_unknown = [], True
    jobs = [_batch_job(row) for row in rows if row.blob is not None]
    unreadable_running = sum(1 for row in rows if row.blob is None and row.status in ("active", "aborting"))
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
        unreadable_running=unreadable_running,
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
        unreadable_running=unreadable_running,
    )
    return outcome


# A dispatch commits its claim before it seeds the batch hash and enqueues (``routers/execution.start_execution``),
# so a row claimed a moment ago has neither yet. The reconciler leaves rows younger than this alone.
RECONCILE_GRACE_SECONDS = 900


async def _batch_hash_status(redis_client: Redis, batch_id: uuid.UUID) -> str | None:
    """``exec:{batch_id}``'s status, or ``None`` when the hash is gone. A Redis fault raises: the caller fails closed."""
    status = await redis_client.hget(f"{BATCH_KEY_PREFIX}{batch_id}", "status")
    return _text_of(status) if status is not None else None


@dataclass(frozen=True, slots=True)
class _Released:
    """What one batch's release did."""

    released: int
    started: int
    jobs: list[BatchJob]
    orphans: list[BatchJob]
    gone: set[str]
    reason: str = ""
    """Why the batch stopped, in plain words, for ``stopped_reason`` on its hash."""
    retired: list[BatchJob] = field(default_factory=list)
    quarantined: list[LockedExecuteJob] = field(default_factory=list)


async def _release_if_over(session: AsyncSession, batch_id: uuid.UUID, redis_client: Redis | None = None) -> _Released | None:
    """Release ``batch_id``'s EXECUTING rows if none of its jobs is live, under the release rule. Does NOT commit.

    phaze-yflu8.4: EVERY execute job row of the batch, whatever its status, is locked before liveness is judged, and
    the locks are held until the caller commits the release. No worker can then finish, retry or write a flag between
    this read and the release, and the flags of every job -- one stuck on its last try, one that finished a moment
    ago -- are recorded in the release's own transaction. All of it runs in a SAVEPOINT: a batch that is left alone
    (still live, or its state unknown) rolls it back, which drops its locks at once. ``None``: left alone.
    ``redis_client`` times the wait on a running job SAQ cannot read; without it such a batch is left alone.
    """
    held = await session.begin_nested()
    try:
        outcome = await _judge_and_release(session, batch_id, redis_client)
    except BaseException:
        await held.rollback()
        raise
    if outcome is None:
        await held.rollback()  # still running, or its state unknown: drop the locks
    else:
        await held.commit()
    return outcome


async def _judge_and_release(session: AsyncSession, batch_id: uuid.UUID, redis_client: Redis | None) -> _Released | None:
    """The body of :func:`_release_if_over`, inside its SAVEPOINT, which the caller rolls back on ``None`` or an error.

    phaze-d3m3b, in this order, all under the job rows' locks and in one transaction: judge (no live job, after the
    orphans; a running job SAQ cannot read only once the post-Cancel wait is over), save every proof, delete the dead
    job rows SAQ can read (so a Retry in /saq has nothing to replay), take the ones it cannot read out of the queue,
    then release the rows. A FINISHED row SAQ cannot read is left where it is and logged: nothing runs it again.
    """
    try:
        locked = await lock_batch_jobs(session, batch_id, all_finished=True)
        jobs = [_batch_job(job) for job in locked if job.blob is not None and job.status in UNFINISHED_STATUSES]
        # Only a job that waits for its own worker can be an orphan; a heartbeating one is being run right now.
        gone = await find_gone_agents(session, {job.agent_id for job in jobs if job.awaits_its_worker and job.agent_id is not None})
    except (BatchProofsUnavailableError, BatchJobsUnreadableError):
        logger.warning("exec reconcile: could not lock the batch's jobs or read their agents; left alone", batch_id=str(batch_id), exc_info=True)
        return None
    unreadable = [job for job in locked if job.blob is None and job.status in UNFINISHED_STATUSES]
    running_unreadable = [job for job in unreadable if job.status not in ("new", "queued")]
    if running_unreadable and not await _waited_out(redis_client, batch_id, running_unreadable):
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
    finished = [_batch_job(job) for job in locked if job.blob is not None and job.status not in UNFINISHED_STATUSES]
    dead = jobs + finished
    if dead and not await retire_orphaned_jobs(session, dead):
        return None
    if unreadable and not await _quarantine_jobs(session, batch_id, unreadable):
        return None
    for row in locked:
        if row.blob is None and row.status not in UNFINISHED_STATUSES:
            logger.warning(
                "exec reconcile: a finished execute job SAQ cannot read is left in saq_jobs",
                job_key=row.key,
                batch_id=str(batch_id),
                length=len(row.data),
            )
    for job in dead:
        # Its error goes into the log and the stop reason before its row goes.
        logger.warning(
            "exec reconcile: deleted a dead execute job's row after saving its proofs",
            job_key=job.key,
            queue=job.queue,
            status=job.status,
            batch_id=str(batch_id),
            error=job.blob.get("error") if isinstance(job.blob.get("error"), str) else None,
        )
    started = await count_started_proposals(session, batch_id)
    result = await session.execute(
        update(RenameProposal)
        .where(RenameProposal.exec_batch_id == batch_id, RenameProposal.status == ProposalStatus.EXECUTING.value)
        .values(status=ProposalStatus.APPROVED.value, exec_batch_id=None, exec_started_at=None, updated_at=func.now())
    )
    reason = stop_reason(dead=dead, orphans=orphans, gone=gone, unreadable=unreadable)
    return _Released(cast("CursorResult[Any]", result).rowcount, started, jobs, orphans, gone, reason, dead, unreadable)


async def _waited_out(redis_client: Redis | None, batch_id: uuid.UUID, running_unreadable: list[LockedExecuteJob]) -> bool:
    keys = [job.key for job in running_unreadable]
    if redis_client is None:
        return False
    try:
        over = await _unreadable_wait_over(redis_client, batch_id, running_unreadable)
    except Exception:  # unknown is not over
        logger.warning("exec reconcile: could not read the unreadable-job wait; left alone", batch_id=str(batch_id), keys=keys, exc_info=True)
        return False
    if not over:
        logger.warning(
            "exec reconcile: a running job of the batch cannot be read; left alone until Cancel and a 30-minute wait",
            batch_id=str(batch_id),
            keys=keys,
        )
    return over


_REASON_CHARS = 600


def stop_reason(*, dead: list[BatchJob], orphans: list[BatchJob], gone: set[str], unreadable: list[LockedExecuteJob]) -> str:
    """Why a released batch stopped, in plain words: one sentence per cause, the error of a failed job included."""
    minutes = ORPHAN_AGENT_SILENCE_SECONDS // 60
    parts: list[str] = []
    if any(job.status in ("new", "queued") for job in unreadable):
        parts.append("A job of this batch could not be read, so no agent could run it.")
    if any(job.status not in ("new", "queued") for job in unreadable):
        parts.append(f"A job of this batch could not be read, and it did not change for {UNREADABLE_WAIT_SECONDS // 60} minutes after Cancel.")
    orphan_keys = {job.key for job in orphans}
    for agent_id in sorted({job.agent_id or "unknown" for job in orphans} & (gone | {"unknown"})):
        parts.append(f"Agent {agent_id} is gone (removed, revoked or silent for {minutes} minutes), so its job will not run.")
    for job in dead:
        if job.key in orphan_keys:
            continue
        agent = job.agent_id or "unknown"
        if job.status == "failed":
            parts.append(f"The job on agent {agent} failed: {job.error}" if job.error else f"The job on agent {agent} failed.")
        elif job.status == "aborted":
            parts.append(f"The job on agent {agent} was stopped.")
        elif job.status == "complete":
            parts.append(f"The job on agent {agent} ended without reporting every file.")
        else:
            parts.append(f"The job on agent {agent} stopped answering and has no tries left.")
    if not parts:
        parts.append("No job of this batch is left.")
    text_ = " ".join(dict.fromkeys(parts))
    return text_ if len(text_) <= _REASON_CHARS else text_[: _REASON_CHARS - 1] + "\u2026"


async def _stop_in_redis(redis_client: Redis, batch_id: uuid.UUID, reason: str) -> None:
    """Mark the hash ``stopped`` with ``reason`` and free the sentinel. A fault is logged: the next pass finishes it."""
    try:
        marked, released_lock = await _get_stop_batch_script(redis_client)(
            keys=[f"{BATCH_KEY_PREFIX}{batch_id}", ACTIVE_DISPATCH_KEY],
            args=[str(batch_id), datetime.now(UTC).isoformat(), reason],
            client=redis_client,
        )
    except Exception:
        logger.warning(
            "exec reconcile: rows released, but the batch could not be marked stopped; the next pass does it", batch_id=str(batch_id), exc_info=True
        )
        return
    logger.warning("exec reconcile: batch stopped", batch_id=str(batch_id), marked=bool(marked), released_lock=bool(released_lock), reason=reason)
    try:
        await redis_client.delete(f"{UNREADABLE_WAIT_KEY_PREFIX}{batch_id}")
    except Exception:  # it expires by itself
        logger.warning("exec reconcile: could not drop the unreadable-job wait key", batch_id=str(batch_id), exc_info=True)


SENTINEL_STOP_REASON = "Its jobs ended, but the end of the batch was never recorded."


async def _stop_sentinel_batch(session: AsyncSession, redis_client: Redis, *, grace_seconds: int, skip: set[uuid.UUID]) -> bool:
    """Stop the batch the sentinel names if it is dead and holds no row. Returns whether it ran the stop.

    phaze-d3m3b: the release commits before the hash is marked (``_stop_in_redis``), so a crash in between leaves rows
    released, a hash that says running and a sentinel that blocks every Execute. No row is EXECUTING any more, so the
    row pass never sees that batch again; this does. Left alone unless ALL hold: the hash exists and is not terminal (a
    gone or terminal one the claim script already takes over), it started more than the grace ago, no row is EXECUTING
    in it, and no unfinished job of it is left at all (a live one, an orphan, or one SAQ cannot read).
    """
    try:
        held = await redis_client.get(ACTIVE_DISPATCH_KEY)
        if held is None:
            return False
        batch_id = uuid.UUID(_text_of(held))
        if batch_id in skip:
            return False
        data = {_text_of(name): _text_of(value) for name, value in (await redis_client.hgetall(f"{BATCH_KEY_PREFIX}{batch_id}")).items()}
    except ValueError:
        return False
    except Exception:  # unknown is not dead
        logger.warning("exec reconcile: could not read the sentinel's batch; left alone", exc_info=True)
        return False
    if not data or data.get("status") in TERMINAL_BATCH_STATUSES:
        return False
    try:
        started_at = datetime.fromisoformat(data.get("started_at", ""))
    except ValueError:
        return False
    if started_at.tzinfo is None or datetime.now(UTC) - started_at < timedelta(seconds=grace_seconds):
        return False
    holding = (
        select(func.count())
        .select_from(RenameProposal)
        .where(RenameProposal.exec_batch_id == batch_id, RenameProposal.status == ProposalStatus.EXECUTING.value)
    )
    if (await session.execute(holding)).scalar_one():
        return False
    try:
        unfinished = await _read_unfinished(session, batch_id)
    except BatchJobsUnreadableError:
        logger.warning("exec reconcile: could not read the sentinel batch's jobs; left alone", batch_id=str(batch_id), exc_info=True)
        return False
    if unfinished:
        return False
    await _stop_in_redis(redis_client, batch_id, SENTINEL_STOP_REASON)
    return True


# Database and connection faults end the pass as before: the session may be unusable, and the next tick retries the
# whole pass. Cancellation is a BaseException and is never caught. Anything else is one batch's own fault (below).
_RECONCILE_PROPAGATES: tuple[type[Exception], ...] = (SQLAlchemyError, pg_exc.PostgresError, pg_exc.InterfaceError, OSError)


async def reconcile_stranded_batches(session: AsyncSession, redis_client: Redis, *, grace_seconds: int = RECONCILE_GRACE_SECONDS) -> dict[str, int]:
    """Release the EXECUTING rows of every batch that is dead -- no live job -- whatever its hash says, then stop it. COMMITS.

    Returns ``{"batches": released batches, "released": rows released, "started": of which had begun moving}``.
    phaze-d3m3b (review R1 F3): a batch used to be judged only once its hash was gone or terminal, so a batch whose
    job died with the hash still ``running`` held its rows and the sentinel for the hash's whole 24 h TTL. Now, once
    its rows are past the grace and no job of it is live, the rows are released (the release rule, in one transaction
    with deleting the dead job rows), and AFTER the commit its hash is marked ``stopped`` with the reason and the
    sentinel is freed. A crash in between is finished by the next pass (:func:`_stop_sentinel_batch`). A batch whose
    state cannot be read (Redis or ``saq_jobs`` or the agents unreadable) is left alone. A batch whose release raises
    anything else is logged with its id and traceback, keeps every row, and the pass goes on to the next batch;
    database and connection errors, and cancellation, end the pass (``_RECONCILE_PROPAGATES``).
    """
    # phaze-rijfy: ``updated_at`` is written by the DATABASE clock (``now()`` in the claim), so the cutoff is read from that same clock. The host
    # clock can differ by tens of milliseconds, which with a zero grace made a just-claimed row look too new. ``clock_timestamp()``, not ``now()``:
    # ``now()`` is the transaction start, which a row written in this same transaction would equal and fail the strict ``<``.
    cutoff = func.clock_timestamp() - timedelta(seconds=grace_seconds)
    # phaze-7c4gr: first, copy the commit flags of every finished execute job into the audit log, each in its own short
    # transaction, and give harvested rows their expiry back. This pass is no longer what protects a release: each
    # release below saves its own batch's proofs under its own locks (phaze-yflu8.4), before it deletes any job row.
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
    released_batches: set[uuid.UUID] = set()
    for batch_id in sorted(candidate for candidate in candidates if candidate is not None):  # a stable order, pass to pass
        try:
            hash_status = await _batch_hash_status(redis_client, batch_id)
        except Exception:  # unknown Redis: the stop cannot be written, and the wait cannot be read
            logger.warning("exec reconcile: could not read the batch hash; left alone", batch_id=str(batch_id), exc_info=True)
            continue
        try:
            outcome = await _release_if_over(session, batch_id, redis_client)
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
        released_batches.add(batch_id)
        await _stop_in_redis(redis_client, batch_id, outcome.reason)
        released, started = outcome.released, outcome.started
        if not released:
            continue
        totals["batches"] += 1
        totals["released"] += released
        totals["started"] += min(started, released)
        logger.warning(
            "exec reconcile: released the EXECUTING rows of a batch none of whose jobs is live",
            batch_id=str(batch_id),
            hash_status=hash_status,
            released=released,
            stale_jobs=len(outcome.jobs),
            orphaned_jobs_retired=len(outcome.orphans),
            dead_jobs_deleted=len(outcome.retired),
            unreadable_jobs_taken_out=len(outcome.quarantined),
            gone_agents=sorted(outcome.gone),
            reason=outcome.reason,
        )
        if started:
            # These files' moves had begun when the batch died. The next Execute retries each one; the engine replays
            # from the intent hash and commit marker (operator decision 2026-12-23, bead phaze-o63kv).
            logger.warning(
                "exec reconcile: released rows whose move had begun; the next Execute retries them", batch_id=str(batch_id), started=started
            )
    await _stop_sentinel_batch(session, redis_client, grace_seconds=grace_seconds, skip=released_batches)
    return totals
