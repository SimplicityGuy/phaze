"""Central deterministic-key ``before_enqueue`` hook + completion ``after_process`` hook.

Deterministic keys for the WHOLE pipeline, enforced at the single SAQ ``before_enqueue``
chokepoint so no call site can drift back to a random-uuid key (D-05): a random-uuid job
cannot dedup against a deterministic re-enqueue, so the queue doubles. Centralizing key
construction here makes every routable task schedule-safe by construction.

Two hooks live here:

- :func:`apply_deterministic_key` (``before_enqueue``): for any function registered in
  :data:`_KEY_BUILDERS`, sets ``job.key = "<function>:<natural_id>"`` UNCONDITIONALLY
  (overriding any caller-supplied key -- anti-drift, threat T-35-01) and folds in the
  best-effort ``enqueued`` counter INCR. Functions absent from the registry keep SAQ's
  random-uuid default key.
- :func:`increment_completed` (``after_process``): bumps the ``completed`` counter only
  on a ``Status.COMPLETE`` terminal outcome.

The ``process_file`` builder MUST compute the IDENTICAL string the existing
:func:`phaze.services.analysis_enqueue.process_file_job_key` produces
(``process_file:<file_id>``), so the already-keyed path stays a no-op-equivalent.

NOTE -- ACCEPTED enqueued upward drift: this hook runs PRE-dedup, so a
duplicate-key re-enqueue that Redis dedup later no-ops STILL bumps ``enqueued``. That drift
is ACCEPTED: ``enqueued`` is a NON-AUTHORITATIVE soft hint only -- the UI renders the
em-dash ``-`` as the real denominator and ``get_stage_progress`` (DB-truth) owns
every rendered ``done``. Do NOT add pre-dedup detection to "fix" this.

NOTE -- ALL FOUR ``except Exception`` HANDLERS HERE ARE DELIBERATELY BROAD; DO NOT NARROW THEM
(phaze-bk9el.27). None is on the key path: :func:`apply_deterministic_key` assigns ``job.key``
unconditionally, from a pure in-memory builder, BEFORE any ``try``. Each handler wraps BOOKKEEPING
ONLY -- the best-effort counter INCR (a Redis cache) and the scheduling-ledger upsert / clear
(Postgres) -- so a failure degrades to "counter drifted" or "ledger row not written / not cleared",
both owned elsewhere: the counter is non-authoritative; an unwritten ledger row is re-seeded by the
startup backfill while its job is still queued or active; an uncleared one is removed by
``ledger_reaper`` once its work is complete. The
contract is T-45-03, and it is CATEGORICAL: a bookkeeping hiccup must NEVER block an enqueue or a job
teardown. A narrowed ``except (RedisError, SQLAlchemyError)`` would turn every unanticipated failure
(a DNS failure, a pool exhaustion of another class, a test fake) into a raise INTO SAQ's enqueue path,
and the handles are duck-typed, so no exception taxonomy is knowable here. Each handler wraps a few
statements, catches ``Exception`` not ``BaseException`` (cancellation still propagates), and logs
with ``exc_info=True``.

NOTE -- intent of the ``completed`` counter: :func:`increment_completed`
maintains ``phaze:pipeline:completed:<function>`` to satisfy D-02's mandate for MAINTAINED
per-function counters. No node renders it directly (every ``done`` renders from DB-truth
per D-03); it is a deliberate reconcile/backstop cache, NOT dead code: ``read_counters`` feeds
reconcile-on-read without overriding the DB-truth ``done``.
"""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
from typing import TYPE_CHECKING, Any

from saq.job import TERMINAL_STATUSES, Status
import structlog

from phaze.services.pipeline_counters import incr_completed, incr_enqueued
from phaze.tasks._shared.attempt_context import ATTEMPT_META_KEY, enqueue_authority, ledger_enqueue_session
from phaze.tasks._shared.replay_safety import LEDGER_REPLAY_REGENERATED, find_time_limited_paths
from phaze.tasks._shared.stage_control import REANALYSIS_META_KEY


if TYPE_CHECKING:
    from collections.abc import Callable

    from saq import Job


logger = structlog.get_logger(__name__)


def _hash_ids(file_ids: Any) -> str:
    """Return an order-independent sha256 hex digest of a batch of ids.

    ``generate_proposals`` is a batch task: its job identity is the
    SET of ``file_ids``, not any single file. Sorting before hashing makes
    ``[A, B, C]``, ``[C, B, A]`` and ``[B, A, C]`` collapse to the SAME key, so a
    re-enqueue of the same batch dedups regardless of caller ordering. Per-file
    idempotency lives in the proposals upsert, not in this key.
    """
    joined = ",".join(sorted(str(i) for i in file_ids))
    return hashlib.sha256(joined.encode()).hexdigest()


# Each builder maps a job's kwargs (the task payload) to the natural id that makes a re-enqueue
# of the same logical work dedup. MUST cover the drift-guard test's routable universe
# (CONTROLLER_TASKS | AGENT_TASKS) minus the documented _UNKEYED_TASKS exemptions. The first
# entries also back ``pipeline_counters.PIPELINE_FUNCTIONS`` (dashboard counters).
_KEY_BUILDERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "process_file": lambda k: str(k["file_id"]),
    "extract_file_metadata": lambda k: str(k["file_id"]),
    "match_tracklist_to_discogs": lambda k: str(k["tracklist_id"]),
    "match_recording_source_to_discogs": lambda k: f"{k['media_id']}:{k['expected_observation_id']}:{k['expected_selection_token']}",
    "generate_proposals": lambda k: _hash_ids(k["file_ids"]),
    # CLOUDPIPE-05: push_file:<file_id> dedup collapses a double-tick of the
    # bounded cloud-window staging cron to a no-op (T-50-double-enqueue).
    "push_file": lambda k: str(k["file_id"]),
    # KSTAGE-02: s3_upload:<file_id> dedup collapses a re-driven staging upload to a no-op and
    # persists the attempt counter the callback re-drive loop reads.
    "s3_upload": lambda k: str(k["file_id"]),
    # KSUBMIT-01: submit_cloud_job:<file_id> dedup collapses a double enqueue of an
    # already-submitting file to a no-op, mirroring s3_upload; the reconcile re-drive loop relies
    # on this key so a still-submitting file is never double-submitted.
    "submit_cloud_job": lambda k: str(k["file_id"]),
    # phaze-6bkk: keyed on the pre-minted TagWriteLog id, NOT file_id. A re-enqueue of the SAME
    # audit row (a duplicate dispatch of one operator click) dedups to a no-op; a genuinely new
    # write -- or an undo, which is a second write of the same file -- mints a new log_id and is
    # correctly a distinct job. Keying on file_id would make an undo silently collapse into the
    # write it is reverting.
    "write_file_tags": lambda k: str(k["log_id"]),
    # phaze-bujj6: keyed on the pre-minted CueWriteLog id, for the same reason as write_file_tags. Each
    # click mints a new row, so a re-generate is still a distinct job; a duplicate dispatch of ONE
    # click dedups, and the ledger row lets orphan recovery re-drive a job lost before it reported.
    "write_cue_sheet": lambda k: str(k["log_id"]),
    # phaze-5fta.3: a CONSTANT key -- the whole (release_group, date_order) key space is one
    # logical unit of work, and the task's only kwarg (batch_size) is a memory knob that does not
    # change what is computed. Keying it collapses an operator double-click into one full-corpus
    # sweep instead of two concurrent ones queueing behind the write phase's advisory lock. The key
    # frees itself the moment the job reaches a terminal status, so a genuine "recompute now that
    # the corpus changed" re-run is never blocked. The key text is a LITERAL rather than an import
    # of the learner's CONVENTION_SCOPE / CONVENTION_KIND: this module is ``_shared`` and the agent
    # worker imports it, so pulling in a service that imports ``phaze.models`` would break the
    # Postgres-free agent boundary (test_task_split). ``test_learner_key_matches_the_learner_module``
    # asserts the two agree, so the duplication cannot drift silently.
    "learn_filename_conventions": lambda _kwargs: "release_group:date_order",
    # phaze-lwuf6: keyed on the junk-review row. A second dispatch of the same approved row dedups to
    # a no-op; the row's own status machine already refuses a second claim.
    "quarantine_companion": lambda k: str(k["review_id"]),
    # phaze-spd83: one automatic companion association run per agent per coalescing WINDOW. Every
    # request in a window collapses onto this key while it is queued; a request made after the run
    # started falls in a later window and so gets its own key instead of being dropped against the
    # active one (services/companion_autolink.py, "COALESCING").
    "import_agent_companions": lambda k: f"{k['run_id']}:{k['step']}",
    "associate_agent_companions": lambda k: f"{k['agent_id']}:{k['window']}",
}


def _warn_if_payload_is_time_limited(function: str, key: str, kwargs: dict[str, Any]) -> None:
    """Log LOUDLY when a producer writes time-limited material into the durable ledger (phaze-71nz).

    THE WRITE-SIDE HALF of the replay-safety invariant: a ``scheduling_ledger`` payload must be
    replayable at an arbitrary future time. This is the exact point where that stops being true --
    the payload is about to become durable -- so it is where the violation is cheapest to see.
    Without it, rows carrying presigned URLs are written, orphaned, replayed and burned into
    terminal ``failed`` with no log line distinguishing them from rows that replay fine
    (``docs/design/0004-ledger-replay-safety.md``).

    DETECTS, never blocks. The ledger write itself is best-effort by contract (T-45-03) and an
    enqueue must never fail on a bookkeeping opinion; a producer that legitimately needs expiring
    material declares itself in ``replay_safety.LEDGER_REPLAY_REGENERATED`` (and is exempt here),
    and recovery's own :func:`phaze.tasks.reenqueue._replay_row` is the hard refusal.

    Only PATHS are logged -- the values are live credentials and must never reach a log sink.
    """
    if function in LEDGER_REPLAY_REGENERATED:
        return
    violations = find_time_limited_paths(kwargs)
    if not violations:
        return
    logger.error(
        "scheduling-ledger payload carries TIME-LIMITED material but its producer is declared replay-safe -- "
        "recovery will refuse to replay this row. A scheduling_ledger payload must be replayable "
        "at an arbitrary future time: store the durable inputs and re-derive, or declare the function in "
        "replay_safety.LEDGER_REPLAY_REGENERATED with a regenerator in reenqueue._REPLAY_REGENERATORS.",
        function=function,
        key=key,
        payload_paths=violations,
    )


async def apply_deterministic_key(job: Job) -> None:
    """SAQ ``before_enqueue`` hook -- set ``job.key`` deterministically + bump ``enqueued``.

    For a function in :data:`_KEY_BUILDERS`, sets ``job.key`` to
    ``"<function>:<natural_id>"`` UNCONDITIONALLY (overriding any caller-supplied key --
    anti-drift) so SAQ's per-queue ``incomplete``-set dedup collapses a repeat enqueue of
    the same logical work to a no-op. Functions NOT in the registry are left untouched
    (they keep SAQ's random-uuid default key).

    The ``enqueued`` counter INCR is folded in here (one hook does key + counter) and is
    strictly best-effort: the Redis handle is read from ``job.queue.cache_redis`` and any
    failure is logged, never raised -- a counter hiccup must never block an enqueue.
    """
    builder = _KEY_BUILDERS.get(job.function)
    if builder is None:
        return

    job.key = f"{job.function}:{builder(job.kwargs or {})}"

    # Best-effort enqueued counter. The cache client is the ``cache_redis`` handle the factory
    # attaches to the queue object (NOT ``job.queue.redis`` -- PostgresQueue has no such attribute).
    # Degrade silently if it is absent (e.g. a test fake without a wired cache_redis).
    try:
        redis = getattr(job.queue, "cache_redis", None)
        if redis is not None:
            await incr_enqueued(redis, job.function)
    except Exception:
        # Counter is a cache; never block the enqueue on a Redis hiccup.
        logger.warning("pipeline enqueued-counter increment failed", function=job.function, exc_info=True)

    # L-01: durable scheduling-ledger WRITE at the single before_enqueue chokepoint.
    # The DB handle hangs off the queue (symmetric with cache_redis); it is ONLY present on the
    # control-side queues (controller + per-agent router queues). On the agent worker queue (and
    # test fakes) it is absent, so this whole block degrades to a logged no-op -- the agent
    # boundary stays Postgres-free (T-45-02). The import is function-LOCAL so the module-level
    # graph never pulls phaze.services.scheduling_ledger (and thus phaze.models / sqlalchemy.ext
    # .asyncio) on the agent path -- it executes only when ledger_sessionmaker is present.
    try:
        sm = getattr(job.queue, "ledger_sessionmaker", None)
        authority = enqueue_authority.get()
        if job.function == "process_file" and authority is not None:
            # Incoming metadata may belong to a previous attempt. Only this call's
            # acquired serialization can mint a token or refresh ledger authority.
            job.meta = dict(job.meta or {})
            job.meta.pop(ATTEMPT_META_KEY, None)
            if not authority.serialized or authority.key != job.key or ledger_enqueue_session.get() is None:
                return
        if sm is not None:
            # INTENTIONAL function-local import (PLC0415 suppressed on the import line below):
            # this module is _shared (the agent worker imports it); a top-level import of the
            # ledger service would drag phaze.models / sqlalchemy.ext.asyncio into the agent graph
            # and break the Postgres-free boundary (test_task_split). It runs only when a
            # control-side ledger_sessionmaker is present.
            from phaze.services.scheduling_ledger import upsert_ledger_entry  # noqa: PLC0415

            kwargs = dict(job.kwargs or {})
            _warn_if_payload_is_time_limited(job.function, job.key, kwargs)
            # phaze-3wvoz: Job.meta dies with a lost broker row, so the re-analysis mark is ALSO kept on the
            # ledger payload (a copy: never job.kwargs, so never the agent). Recovery turns it back into meta.
            if job.function == "process_file" and (job.meta or {}).get(REANALYSIS_META_KEY):
                kwargs[REANALYSIS_META_KEY] = True
            borrowed = ledger_enqueue_session.get()
            async with nullcontext(borrowed) if borrowed is not None else sm() as session:
                # apply_project_job_defaults is registered BEFORE this hook (queue_factory), so
                # job.timeout / job.retries are the FINAL effective policy here -- capture them so
                # recovery replays the SAME bound, else a recovered long job falls back to the 600s
                # role default and times out. NOTE (phaze-w55w1): `heartbeat` is NOT captured here,
                # and process_file's liveness now depends on it (it runs timeout=0). That gap is
                # closed at the other end -- apply_project_job_defaults PINS the heartbeat on every
                # enqueue, replays included -- rather than by widening this table.
                epoch = await upsert_ledger_entry(
                    session,
                    key=job.key,
                    function=job.function,
                    kwargs=kwargs,
                    timeout=job.timeout,
                    retries=job.retries,
                )
                if job.function == "process_file":
                    job.meta[ATTEMPT_META_KEY] = epoch.isoformat()
                await session.commit()
    except Exception:
        # The ledger is best-effort here; a hiccup degrades to "row not written" (re-seeded by the
        # startup backfill while the job is still queued or active) and must NEVER block an enqueue (T-45-03).
        logger.warning("scheduling-ledger upsert failed", function=job.function, key=job.key, exc_info=True)


async def _bump_completed_counter(job: Job) -> None:
    """Best-effort ``completed`` counter INCR for one COMPLETE job (never raises).

    See the module docstring for why the catch is broad.
    """
    try:
        redis = getattr(job.queue, "cache_redis", None)
        if redis is not None:
            await incr_completed(redis, job.function)
    except Exception:
        # Counter is a cache; never block job teardown on a Redis hiccup.
        logger.warning("pipeline completed-counter increment failed", function=job.function, exc_info=True)


async def _clear_ledger_entry_for(job: Job) -> None:
    """Best-effort scheduling-ledger CLEAR for one job that reached a terminal status (never raises).

    The function-LOCAL import is load-bearing: it keeps
    ``phaze.services.scheduling_ledger`` (and thus ``phaze.models`` / ``sqlalchemy.ext.asyncio``) out of
    this ``_shared`` module's import graph on the agent path (``test_task_split``), and it executes only
    when a control-side ``ledger_sessionmaker`` is present.
    """
    try:
        sm = getattr(job.queue, "ledger_sessionmaker", None)
        if sm is not None:
            # INTENTIONAL function-local import (see apply_deterministic_key; PLC0415 suppressed
            # on the import line): keeps the ledger service out of the agent's _shared import
            # graph; runs only when a control-side ledger_sessionmaker is present.
            from phaze.services.scheduling_ledger import clear_ledger_entry  # noqa: PLC0415

            borrowed = ledger_enqueue_session.get()
            async with nullcontext(borrowed) if borrowed is not None else sm() as session:
                await clear_ledger_entry(session, job.key)
                await session.commit()
    except Exception:
        # Best-effort: a clear hiccup leaves the row for the next recovery; never raise (T-45-03).
        logger.warning("scheduling-ledger clear failed", function=job.function, key=job.key, exc_info=True)


async def increment_completed(ctx: dict[str, Any]) -> None:
    """SAQ ``after_process`` hook -- bump ``completed`` on COMPLETE + clear the ledger on terminal.

    Wired as a Worker constructor kwarg (``"after_process"``) in both worker settings dicts.
    ``after_process`` runs in a ``finally`` after EVERY outcome, so
    ``job.status`` is the authoritative terminal/non-terminal signal: ``finish()`` sets a
    terminal status, ``retry()`` sets ``Status.QUEUED``.

    Two best-effort actions, both gated on ``job.function in _KEY_BUILDERS`` and never raising:

    1. completed-counter INCR -- only on ``Status.COMPLETE``.
    2. L-02 scheduling-ledger CLEAR -- on ``job.status in TERMINAL_STATUSES`` {COMPLETE, FAILED,
       ABORTED}, NOT on a retry (Status.QUEUED). A terminal ``failed`` clears the row (no poison
       re-queue) just like success. The clear only reaches Postgres when ``ledger_sessionmaker`` is
       present (controller worker); on the agent worker it is a logged no-op -- agent-stage clears
       belong to the control-side callback handlers.

       phaze-3yln: this call is NOT an unconditional delete-by-key. ``clear_ledger_entry`` itself
       carries an ownership guard -- it no-ops when a same-key re-enqueue has already landed a
       LIVE (queued/active) ``saq_jobs`` row for this key between THIS job going terminal and this
       clear running (SAQ re-queues a terminal key via ``ON CONFLICT (key) DO UPDATE``, so that
       interleaving is reachable). See ``phaze.services.scheduling_ledger``'s module docstring
       INVARIANT paragraph and ``clear_ledger_entry``'s own docstring for the exact guard shape;
       this hook just calls the primitive.
    """
    job = ctx.get("job")
    if job is None or job.function not in _KEY_BUILDERS:
        return

    # The two actions are independent and each owns its own never-raise guard; neither can raise
    # into SAQ's after_process ``finally``.
    if job.status == Status.COMPLETE:
        await _bump_completed_counter(job)

    if job.status in TERMINAL_STATUSES:
        await _clear_ledger_entry_for(job)


__all__ = ["apply_deterministic_key", "increment_completed"]
