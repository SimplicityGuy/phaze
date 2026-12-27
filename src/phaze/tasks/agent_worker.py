"""SAQ agent_worker settings -- entry point for ``saq phaze.tasks.agent_worker.settings`` (D-16, D-25).

CRITICAL: this module MUST NOT transitively import phaze.database,
phaze.tasks.session, or sqlalchemy.ext.asyncio. Enforced by tests/shared/core/test_task_split.py
(subprocess import-boundary test, D-25). The invariant guarantees the agent role
can run on a host with no Postgres reachability.

Startup sequence (D-16):
1. Models check -- agents need essentia .pb files mounted at MODELS_PATH.
2. Construct PhazeAgentClient(base_url=agent_api_url, token=agent_token, timeout=30.0).
3. Call client.whoami() with bounded exponential retry (1s, 2s, 4s, 8s, 16s, 32s
   = up to 63s total) -- raises RuntimeError if still failing.
4. Assert identity.agent_id matches the operator-supplied PHAZE_AGENT_QUEUE env
   suffix; if not, raise RuntimeError (anti-misconfiguration probe).
5. Create CPU-bound essentia process pool.

Queue name resolution (D-16 step 5 + D-18):
- SAQ requires the Queue at module-import time.
- Queue name comes from env var PHAZE_AGENT_QUEUE (operator-supplied; expected
  form `phaze-agent-<agent_id>`).
- Startup hook then verifies token-derived agent_id matches the env-supplied suffix.
- This dual-source design (env at import time, /whoami at startup) is the guard against
  operator misconfig. ``docker-compose.agent.yml`` sets the env.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path
import shutil
import time
from typing import TYPE_CHECKING, Any
import uuid

import redis.asyncio as redis_async
import structlog

from phaze.config import AgentSettings, get_settings
from phaze.logging_config import configure_logging, log_level_applier
from phaze.runtime_config import get_runtime_config_store
from phaze.runtime_config_triggers import build_watcher, install_sighup_handler
from phaze.services.enqueue_router import LANE_CONCURRENCY_SETTING, LANE_TASKS, LANES
from phaze.services.resizable_limiter import ResizableLimiter
from phaze.tasks._shared.agent_bootstrap import (
    _WHOAMI_BACKOFF_S,  # noqa: F401  # re-export for back-compat / test patching
    construct_agent_client,
    whoami_with_retry as _whoami_with_retry,
)
from phaze.tasks._shared.deterministic_key import increment_completed
from phaze.tasks._shared.live_worker import install_live_concurrency, lane_concurrency
from phaze.tasks._shared.model_bootstrap import ensure_models_present
from phaze.tasks._shared.queue_factory import build_pipeline_queue
from phaze.tasks._shared.stage_control import StagePausedRetry, enforce_stage_pause_on_process, repark_if_stage_paused
from phaze.tasks.companion_capture import capture_companion_source
from phaze.tasks.companion_features import extract_companion_features
from phaze.tasks.companion_read import read_companion_files
from phaze.tasks.cue_write import write_cue_sheet
from phaze.tasks.execution import execute_approved_batch
from phaze.tasks.functions import process_file
from phaze.tasks.heartbeat import _config_poll_loop, _heartbeat_loop
from phaze.tasks.junk_quarantine import quarantine_companion
from phaze.tasks.metadata_extraction import extract_file_metadata
from phaze.tasks.push import push_file
from phaze.tasks.s3_upload import upload_file_s3
from phaze.tasks.scan import scan_directory
from phaze.tasks.tag_write import write_file_tags
from phaze.telemetry import configure_telemetry, shutdown_telemetry, slots as telemetry_slots
from phaze.telemetry.saq import (
    after_process_chain,
    before_process as telemetry_before_process,
    mark_bounced as telemetry_mark_bounced,
)


if TYPE_CHECKING:
    from phaze.services.agent_client import PhazeAgentClient


logger = structlog.get_logger(__name__)


_RSYNC_PARTIAL_DIRNAME = ".rsync-partial"
"""Mirrors ``push.py``'s ``--partial-dir=.rsync-partial`` -- the single shared staging directory
name every push transfer resumes into. Not per-``file_id``, so it cannot be liveness-probed the
same way a scratch FILE entry can (phaze-5cvbz additional site); it is gated by
``push_file_active`` instead (see :func:`_maybe_sweep_scratch`)."""


def _stale_scratch_entries(scratch_dir: Path, min_age_sec: float) -> list[Path]:
    """Return scratch-dir entries whose mtime is at least ``min_age_sec`` old. Pure stdlib, sync.

    A "candidate for deletion" list ONLY -- the actual delete/keep decision additionally needs a
    liveness probe result the sync/filesystem layer cannot obtain on its own (D-25 import
    boundary; see :func:`_maybe_sweep_scratch`), so listing is split from deleting
    (:func:`_sweep_scratch`). Tolerates a missing dir so a fresh compute host (scratch volume not
    yet created) starts cleanly.
    """
    if not scratch_dir.exists():
        return []
    now = time.time()
    stale: list[Path] = []
    for entry in scratch_dir.iterdir():
        try:
            age_sec = now - entry.stat().st_mtime
        except OSError:
            # Vanished between iterdir() and stat() (e.g. raced by the job that owns it) --
            # nothing to sweep.
            continue
        if age_sec >= min_age_sec:
            stale.append(entry)
        # else: too young to safely assume orphaned -- may be a live in-flight push or a durable
        # queued/active process_file job's scratch_path (phaze-8z4u). Leave it for a later sweep.
    return stale


def _sweep_scratch(
    scratch_dir: Path,
    min_age_sec: float,
    *,
    live_file_ids: frozenset[str] = frozenset(),
    skip_partial: bool = False,
) -> None:
    """Delete age-eligible entries under the compute scratch dir, EXCEPT ones proven still-live (D-14).

    The compute-only startup janitor's worker. Bounds scratch disk to entries that can no longer
    be live work: a hard-killed worker can leave a half-pushed file or a ``.rsync-partial``
    directory behind. Queued/active ``process_file`` jobs SURVIVE a worker restart on the durable
    Postgres broker, and each pins ``scratch_path`` to a file this sweep would otherwise delete out
    from under it (phaze-8z4u).

    phaze-5cvbz: a fixed ``min_age_sec`` ceiling ALONE is not a safe liveness proxy -- a durable
    job can sit ``queued`` far longer than any finite ceiling (never dequeued behind a
    concurrency-1 clamp, or parked at the pause ``SENTINEL``) while its scratch copy's mtime stays
    frozen at push-completion. ``min_age_sec`` is kept as the cheap FIRST filter (age-eligible only
    == a real candidate, keeping this stdlib-only / Postgres-free per D-25), and the caller
    (:func:`_maybe_sweep_scratch`) additionally resolves ``live_file_ids`` / ``skip_partial`` via
    an HTTP probe to the control plane BEFORE calling this function -- an age-eligible FILE entry
    whose ``<file_id>`` (the filename stem -- ``push.py``'s deterministic ``<file_id>.<file_type>``
    naming) is in ``live_file_ids`` is kept; the ``.rsync-partial`` directory is kept whenever
    ``skip_partial`` is True (a ``push_file`` job is currently live, ANY file). Both default to the
    empty/False no-probe-result shape, so for callers that pass neither an age-eligible entry is
    swept. Tolerates a missing dir; stdlib-only -- keeps this function itself Postgres-free
    (tests/shared/core/test_task_split.py)."""
    for entry in _stale_scratch_entries(scratch_dir, min_age_sec):
        if entry.is_dir():
            if entry.name == _RSYNC_PARTIAL_DIRNAME and skip_partial:
                continue
            shutil.rmtree(entry, ignore_errors=True)
            continue
        if entry.stem in live_file_ids:
            # A durable queued/active process_file job still claims this scratch copy (phaze-5cvbz)
            # -- leave it for a later sweep instead of stranding that job's next retry/dequeue.
            continue
        entry.unlink(missing_ok=True)


_QUEUE_READY_BACKOFF_S: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)
"""Bounded retry budget for the startup dequeue-readiness probe (phaze-xuec1): ~15s total
wall-clock, deliberately short relative to whoami's ~63s (``_WHOAMI_BACKOFF_S``).

By the time this probe runs, SAQ's own ``worker.queue.connect()`` (``saq.worker.start()``,
called immediately before ``Worker.start()`` invokes this module's ``startup()``) has already
called ``pool.open(wait=False)`` -- a NON-BLOCKING call that always "succeeds" immediately
even when the network route to the broker is down; psycopg3 fills the pool lazily in the
background. So either the pool is already usable by the time we get here, or the route
genuinely will not come up in this window -- a short, clearly-logged budget is more useful to
an operator than a long silent hang before the eventual failure.
"""


async def _wait_for_queue_ready() -> None:
    """Bounded-retry probe that the worker can actually reach its broker (phaze-xuec1).

    ``startup complete`` must not be logged while the worker is unable to dequeue. SAQ's own
    queue.connect() proves nothing about that (see ``_QUEUE_READY_BACKOFF_S`` above): a broker
    or PgBouncer blip during startup can leave a worker that looks cleanly started but cannot
    consume its queue.

    ``queue.info()`` exercises the exact same psycopg3 pool ``_dequeue()`` needs (and the one
    the heartbeat's own broker probe re-checks every tick post-startup, see
    ``phaze.tasks.heartbeat.send_heartbeat``), so a successful call here is real evidence the
    worker can reach its broker -- not just that SAQ's non-blocking ``pool.open()`` returned.

    Raises:
        RuntimeError: the probe never succeeded within the retry budget. Uncaught, this
            propagates out of ``startup()`` and out of ``saq.worker.Worker.start()`` (which
            catches only ``asyncio.CancelledError``), crashing the process with a non-zero
            exit -- the existing "operator misconfiguration -- exiting non-zero" posture this
            module already uses for the queue/token mismatch guard below, applied here to
            "the broker was still unreachable after startup gave it ~15s to recover".
    """
    last_exc: Exception | None = None
    for delay in _QUEUE_READY_BACKOFF_S:
        try:
            await queue.info()
            return
        except Exception as e:
            last_exc = e
            logger.warning("queue readiness probe failed: %s; retrying in %.1fs", e, delay)
            await asyncio.sleep(delay)
    try:
        await queue.info()
        return
    except Exception as e:
        last_exc = e
    msg = f"agent worker cannot reach its broker after startup (~{sum(_QUEUE_READY_BACKOFF_S):.0f}s of retries); last error: {last_exc}"
    raise RuntimeError(msg)


def _parse_scratch_file_id(entry: Path) -> uuid.UUID | None:
    """Recover the ``file_id`` a scratch FILE entry was named for, or ``None`` if it isn't one.

    ``push.py::_build_rsync_argv`` names every pushed scratch copy deterministically as
    ``<file_id>.<file_type>`` (the server-generated UUID, never the untrusted original filename).
    ``Path.stem`` splits on the LAST dot, which is exactly right here since ``file_type`` is a bare
    extension (``mp3``, ``mp4``, ...) with no embedded dot. An entry whose stem does not parse as a
    UUID cannot be a legitimate scratch_path this pipeline ever wrote, so it is left unprobed --
    the caller falls back to age-only deletion for it.
    """
    try:
        return uuid.UUID(entry.stem)
    except ValueError:
        return None


async def _maybe_sweep_scratch(cfg: AgentSettings, client: PhazeAgentClient | None = None) -> None:
    """Compute-only startup janitor gate (D-14).

    Sweeps ONLY when ``cfg.kind == "compute"`` AND a ``cloud_scratch_dir`` is configured. The
    file-server agent runs this SAME module (zero compute-specific worker code) and owns no scratch
    dir, so it must NOT sweep. Runs off the event loop via ``asyncio.to_thread`` (parity with the
    ``ensure_models_present`` startup step).

    The age ceiling (phaze-8z4u) -- ``push_timeout_sec + analysis_stall_timeout_sec`` -- is the
    cheap FIRST filter (a young entry is never even a delete candidate), but it is not a SAFE proxy
    on its own (phaze-5cvbz): a durable ``process_file`` job can sit ``queued`` far longer than any
    finite ceiling (behind a concurrency-1 clamp, or parked at the pause ``SENTINEL`` -- both keep
    ``status = 'queued'``), while its scratch copy's mtime stays frozen at push-completion the whole
    time. So an age-eligible entry is not deleted outright: this function calls ``client.scratch_liveness`` (an HTTP probe to the control plane, the only way to
    ask "is a durable job still claiming this?" without pulling SQLAlchemy across the D-25 agent
    import boundary) and only :func:`_sweep_scratch`'s ACTUAL delete honors entries the probe
    confirms are not live.

    ``client`` is ``None`` only for direct unit-test callers; the real ``startup()`` call site
    always passes the already-constructed ``PhazeAgentClient``. If the probe raises (network
    hiccup, 5xx after retries, ...) this sweep pass is skipped ENTIRELY -- deferred to the next
    restart -- rather than falling back to age-only deletion, which is the unsafe behavior. No stale entries at all is a no-op that never calls the probe.
    """
    if not (cfg.kind == "compute" and cfg.cloud_scratch_dir):
        return
    scratch_dir = Path(cfg.cloud_scratch_dir)
    min_age_sec = cfg.push_timeout_sec + cfg.analysis_stall_timeout_sec
    stale = await asyncio.to_thread(_stale_scratch_entries, scratch_dir, min_age_sec)
    if not stale:
        return
    live_file_ids: frozenset[str] = frozenset()
    skip_partial = False
    if client is not None:
        candidate_ids = [file_id for entry in stale if not entry.is_dir() if (file_id := _parse_scratch_file_id(entry)) is not None]
        try:
            liveness = await client.scratch_liveness(candidate_ids)
        except Exception:
            logger.warning(
                "scratch liveness probe failed; deferring this sweep pass rather than risk deleting a live entry",
                exc_info=True,
            )
            return
        live_file_ids = frozenset(str(file_id) for file_id in liveness.live_file_ids)
        skip_partial = liveness.push_file_active
    await asyncio.to_thread(
        _sweep_scratch,
        scratch_dir,
        min_age_sec,
        live_file_ids=live_file_ids,
        skip_partial=skip_partial,
    )


async def startup(ctx: dict[str, Any]) -> None:
    """SAQ startup hook for the agent role (D-16)."""
    cfg = get_settings()
    if not isinstance(cfg, AgentSettings):
        msg = f"agent_worker requires PHAZE_ROLE=agent; get_settings() returned {type(cfg).__name__}"
        raise RuntimeError(msg)

    # Each SAQ worker is its OWN OS process and does NOT inherit
    # the api's logging config. Configure the central pipeline here, BEFORE the first
    # logger.info, so worker logs render through the same JSON/console pipeline.
    configure_logging(level=cfg.log_level, json_logs=cfg.log_json)

    # phaze-m1drf.1: the agent worker is its own OS process (and, on a compute agent, the
    # process that SPAWNS the analysis child), so it installs its own SDK. Off unless an
    # OTLP endpoint is configured; never raises. The child inherits the endpoint through
    # its environment and configures its own -- see phaze/telemetry/context.py.
    configure_telemetry("agent")

    # The reloadable-config store and its SIGHUP + directory-watch triggers, as early as
    # logging/telemetry allow (same placement as main.py and controller.py). RuntimeConfigStore's
    # constructor VALIDATES the process's start-time reloadable settings (e.g. WORKER_MAX_JOBS)
    # and raises ValueError on an invalid one. Implementer decision (phaze-mvq8z.5): let it
    # propagate and refuse agent-worker startup, the same fail-fast contract the
    # `isinstance(cfg, AgentSettings)` check just above already applies to a role mismatch --
    # an invalid reloadable setting is an operator misconfiguration that should stop the
    # process, not run degraded.
    runtime_config_store = get_runtime_config_store()
    # Registered before reload("startup") so that reload's file/override-layer log_level takes
    # effect over the settings-only value configure_logging() used above. No backends.toml wiring:
    # AgentSettings has no backend registry to reload.
    runtime_config_store.register_applier("log_level", log_level_applier(json_logs=cfg.log_json))
    await runtime_config_store.reload("startup")
    install_sighup_handler(asyncio.get_running_loop(), runtime_config_store)
    ctx["runtime_config_watcher"] = build_watcher(runtime_config_store)
    ctx["runtime_config_watcher"].start()
    # The store reaches the heartbeat loop via ctx: `phaze.tasks.heartbeat` reads only ctx, never a
    # settings-derived singleton (its import boundary). No DB-override provider here: an agent cannot
    # reach Postgres (docs/design/0019-runtime-config-hot-reload.md §14), so the heartbeat loop feeds
    # it from GET /api/internal/agent/config.
    ctx["runtime_config_store"] = runtime_config_store
    # This lane's SAQ concurrency, min(lane knob, worker_max_jobs) as `_concurrency` below but from
    # the snapshot, is live: a reload grows or shrinks the job loops
    # (docs/design/0019-runtime-config-hot-reload.md §8).
    install_live_concurrency(ctx, runtime_config_store, lambda config: lane_concurrency(config, _lane))

    # Log the EFFECTIVE dispatch concurrency (post-clamp), the lane, and whether the
    # worker_max_jobs ceiling bit, after configure_logging (never at import time), so a
    # single-job cap is auditable at boot.
    logger.info(
        "phaze.tasks.agent_worker concurrency effective=%s lane=%s worker_max_jobs_ceiling=%s clamped=%s",
        _concurrency,
        _lane or "<all-mode>",
        cfg.worker_max_jobs,
        _concurrency_clamped,
    )

    # D-13 invariant: NEVER log the full bearer; preview is first-12-chars + "..." only.
    # The variable name keeps `token_preview` for grepability of the D-13 invariant
    # in the codebase; the format-string key is "auth_id_prefix" (no secret keywords)
    # so static analyzers don't flag the format literal itself as a leak.
    token_preview = cfg.agent_token.get_secret_value()[:12] + "..."
    logger.info(
        "phaze.tasks.agent_worker startup role=agent api=%s auth_id_prefix=%s queue=%s lane=%s",
        cfg.agent_api_url,
        token_preview,
        _queue_name,
        _lane or "<all-mode>",
    )

    # Cache Redis is independent of the Postgres broker and has a symmetric shutdown close.
    # ``from_url`` is lazy, so startup opens no socket here.
    ctx["redis"] = redis_async.Redis.from_url(cfg.redis_url)

    # Construct the shared API client before the identity and provisioning guards.
    client = construct_agent_client(cfg)
    ctx["api_client"] = client

    # Authentication fails through a bounded retry before local provisioning checks.
    identity = await _whoami_with_retry(client)

    # phaze-ynv6w: validate the read-only model mount after whoami so auth fails first (~60s).
    # Four lane workers may run the 68 local stat calls concurrently because nothing writes;
    # offloading prevents them from blocking the event loop. Models are never downloaded here.
    await asyncio.to_thread(ensure_models_present, Path(cfg.models_path))

    # D-14: the compute-only scratch janitor, off-loop, BEFORE the worker dispatches jobs, so a
    # hard-killed prior worker cannot leak disk. ``client`` (already whoami-proven) lets it delete an
    # age-eligible entry only once the control plane confirms no durable job still claims it
    # (phaze-5cvbz; see _maybe_sweep_scratch's docstring).
    await _maybe_sweep_scratch(cfg, client)

    # Compare the base queue name (agent-level identity,
    # single across lanes) -- the lane suffix is orthogonal to the token->agent_id binding.
    expected_base = f"phaze-agent-{identity.agent_id}"
    if _base != expected_base:
        msg = (
            f"queue/token mismatch: token resolves to agent_id={identity.agent_id} "
            f"(expected PHAZE_AGENT_QUEUE={expected_base}), but env PHAZE_AGENT_QUEUE={_base}. "
            "Operator misconfiguration -- exiting non-zero."
        )
        raise RuntimeError(msg)
    ctx["agent_identity"] = identity
    # The effective consumed queue is the lane-suffixed name (or the base in all-mode).
    ctx["agent_queue_name"] = _queue_name

    # Heartbeats run outside the SAQ pool so multi-hour work cannot starve them (~50 min gaps versus
    # the 300s DEAD threshold). phaze-30fo has every lane report its own depth; ``last_seen_at`` is
    # naturally the maximum across lanes. The resulting ~4 writes/30s per agent are negligible.
    ctx["agent_lane"] = _lane
    if cfg.agent_heartbeat_enabled:
        ctx["heartbeat_task"] = asyncio.create_task(_heartbeat_loop(ctx))
    else:
        # phaze-mvq8z.21: the heartbeat loop is also the DB-override delivery path. A worker with
        # heartbeats off still runs jobs (worker-drain runs process_file), so it polls the config
        # on its own loop -- or an admin override would never reach it.
        ctx["config_poll_task"] = asyncio.create_task(_config_poll_loop(ctx))

    # Bound concurrent essentia analysis children to worker_process_pool_size. Sized from the
    # runtime-config snapshot, not the static `cfg`, and LIVE-resizable (phaze-mvq8z.7,
    # docs/design/0019-runtime-config-hot-reload.md §5/§7): grow wakes waiters immediately; shrink
    # only lowers the ceiling and drains by attrition -- an in-flight analysis is never cancelled.
    runtime_cfg = runtime_config_store.current()
    analysis_limiter = ResizableLimiter(runtime_cfg.worker_process_pool_size)
    ctx["analysis_semaphore"] = analysis_limiter
    runtime_config_store.register_applier(
        "analysis_semaphore",
        lambda _old, new: analysis_limiter.resize(new.worker_process_pool_size),
    )

    # ONE knob, read TWICE, on purpose. Every child this semaphore admits exports its own
    # cumulative counters, so the number of concurrent children is also the number of
    # distinct telemetry identities needed to keep those counters from overwriting each
    # other at the collector -- and therefore the cardinality multiplier on the analysis
    # role's 2,290-series block. Sizing the slot pool from `worker_process_pool_size`
    # itself is what stops the bound from becoming a second, drifting copy of the
    # concurrency limit: raise the pool and the identities follow. See
    # phaze.telemetry.slots and docs/design/0017-telemetry-export-topology.md section 8.
    #
    # phaze-mvq8z.7: also a registered applier -- a live pool-size reload calls
    # `set_default_pool_size` again, which resizes the pool IN PLACE with the limiter's own
    # semantics (grow now, shrink by attrition) and never reissues a slot that is currently
    # held, so the slot pool tracks the limiter even while children are in flight
    # (phaze-mvq8z.19; phaze.telemetry.slots.SlotPool.resize).
    telemetry_slots.set_default_pool_size(runtime_cfg.worker_process_pool_size)
    runtime_config_store.register_applier(
        "telemetry_slot_pool",
        lambda _old, new: telemetry_slots.set_default_pool_size(new.worker_process_pool_size),
    )

    # phaze-w15ju: this process ALLOCATES its children's slots, so it disowns any slot it was
    # handed. `slots.assign` now passes an inherited slot through untouched -- which is correct for
    # a burst pod, where the controller allocated it against the other in-flight pods -- but an
    # inherited value here would be handed to all `worker_process_pool_size` children at once,
    # collapsing them onto one identity. Ownership, not precedence: the seat that bounds the
    # concurrency is the seat whose slots count, and it logs the discard rather than ignoring it.
    telemetry_slots.disown_inherited_slot()
    # phaze-7nl67: likewise the LANE. This is the host lane's seat, so an inherited
    # `PHAZE_TELEMETRY_LANE=burst` would move every child into the burst lane's identity space,
    # where host slot 1 and burst slot 1 merge again.
    telemetry_slots.disown_inherited_lane()

    # phaze-xuec1: prove the worker can actually reach its broker BEFORE claiming
    # "startup complete" -- see _wait_for_queue_ready's docstring. Raises RuntimeError
    # (crashing the process, non-zero exit) if the broker is still unreachable after the
    # retry budget, rather than logging a clean startup that cannot dequeue.
    await _wait_for_queue_ready()

    logger.info(
        "phaze.tasks.agent_worker startup complete agent_id=%s queue=%s lane=%s",
        identity.agent_id,
        _queue_name,
        _lane or "<all-mode>",
    )


async def shutdown(ctx: dict[str, Any]) -> None:
    """SAQ shutdown hook for the agent role."""
    logger.info("phaze.tasks.agent_worker shutdown")

    # Cancel the background heartbeat FIRST, before closing api_client, so an
    # in-flight heartbeat POST never hits a closed client. Guarded: the key may be absent
    # if startup never reached the launch point.
    # phaze-mvq8z.21: the heartbeat-disabled worker's config poll uses the same client, so it goes too.
    for key in ("heartbeat_task", "config_poll_task"):
        task = ctx.get(key)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # No process pool to tear down: analysis children are per-file subprocesses owned and
    # reaped by services.analysis_exec.

    client = ctx.get("api_client")
    if client is not None:
        await client.close()

    # The dedicated cache-redis client.
    cache_redis = ctx.get("redis")
    if cache_redis is not None:
        await cache_redis.aclose()

    # The queue's factory-attached cache_redis (read by the counter hooks) is not closed by SAQ's
    # Worker.stop(), which closes only the psycopg3 pool.
    queue_cache_redis = getattr(queue, "cache_redis", None)
    if queue_cache_redis is not None:
        await queue_cache_redis.aclose()

    # Reverse of construction: built first, stopped last. `.get` guards a startup that failed
    # before building it.
    runtime_config_watcher = ctx.get("runtime_config_watcher")
    if runtime_config_watcher is not None:
        await runtime_config_watcher.stop()

    # LAST. Bounded flush, never raises -- see phaze/telemetry/bootstrap.py.
    shutdown_telemetry()


# SAQ's `saq <module>.settings` CLI reads `settings` as a module attribute. All four
# lanes share this SAME entry-point (`saq phaze.tasks.agent_worker.settings`); only the
# PHAZE_AGENT_LANE env differs, so `settings` stays a static top-level attribute.
# Queue name base comes from PHAZE_AGENT_QUEUE env (operator-supplied at deploy time).
# The startup hook re-validates the BASE against the token-derived agent_id (Step 4 above).
_base = os.environ.get("PHAZE_AGENT_QUEUE")
if not _base:
    # Module-import-time failure surface -- container exits before SAQ event loop starts.
    # Common during local dev when env isn't set; clearer than a runtime "queue is empty" mystery.
    msg = "PHAZE_AGENT_QUEUE env var is required for agent_worker. Expected form: phaze-agent-<agent_id>."
    raise RuntimeError(msg)

# Registration entry per SAQ task name. Plain function objects register
# under their __name__; s3_upload is a (name, func) tuple so its SAQ name is "s3_upload".
# The lane worker selects the subset for its lane from LANE_TASKS; add a lane -> update
# LANE_TASKS in enqueue_router.py (the single source of truth), never this dict alone.
_FUNCTIONS_BY_NAME: dict[str, Any] = {
    "process_file": process_file,
    "extract_file_metadata": extract_file_metadata,
    "scan_directory": scan_directory,  # D-13: chunked HTTP-only directory walk
    "execute_approved_batch": execute_approved_batch,
    # phaze-6bkk (DIST-01): archive-touching work moved off the fileless api/controller onto the
    # agent that actually mounts the media. MUST mirror LANE_TASKS["meta"] in enqueue_router.py.
    "write_file_tags": write_file_tags,
    "write_cue_sheet": write_cue_sheet,
    "read_companion_files": read_companion_files,
    "capture_companion_source": capture_companion_source,
    # phaze-osy6j: the backfill's per-page companion content read. MUST mirror LANE_TASKS["meta"].
    "extract_companion_features": extract_companion_features,
    # phaze-lwuf6: the junk quarantine move. MUST mirror LANE_TASKS["meta"].
    "quarantine_companion": quarantine_companion,
    "push_file": push_file,  # fileserver rsync-over-SSH push to the compute scratch dir
    # Fileserver httpx multipart-PUT upload to presigned S3 URLs, registered under the explicit SAQ
    # name "s3_upload" that the control-plane producer enqueues by. MUST mirror LANE_TASKS["io"] in
    # enqueue_router.py.
    "s3_upload": ("s3_upload", upload_file_s3),
}
# Preserve today's all-mode registration order (used when no lane is set).
_ALL_FUNCTION_NAMES: tuple[str, ...] = (
    "process_file",
    "extract_file_metadata",
    "scan_directory",
    "execute_approved_batch",
    "write_file_tags",
    "write_cue_sheet",
    "read_companion_files",
    "capture_companion_source",
    "extract_companion_features",
    "quarantine_companion",
    "push_file",
    "s3_upload",
)
# Per-lane concurrency knob attribute on Settings (design defaults 4/2/4). Sourced from
# enqueue_router (already imported for LANE_TASKS/LANES) so the control-side stranded-'active' guard
# in services/queue_introspection.py reads the SAME map this worker sizes itself from -- phaze-o0n6:
# a guard that says "more rows are stranded than the lane could ever have been running" is only as
# honest as its idea of the lane's concurrency.
_LANE_CONCURRENCY_ATTR: dict[str, str] = LANE_CONCURRENCY_SETTING

# Resolve the lane ONCE at import. Unset -> all-mode (back-compat: the
# single-worker behavior with the base queue, all 8 functions, worker_max_jobs concurrency).
_lane = os.environ.get("PHAZE_AGENT_LANE") or None
if _lane is not None and _lane not in LANES:
    # Fail loud at container boot (non-zero) rather than silently consuming an empty/wrong queue.
    msg = f"invalid PHAZE_AGENT_LANE={_lane!r}; valid lanes are {list(LANES)} (or unset for all-mode)."
    raise RuntimeError(msg)

_settings_obj = get_settings()
# Memory-safety ceiling: in lane mode WORKER_MAX_JOBS is a CEILING on the per-lane knob,
# concurrency = min(lane knob, worker_max_jobs), so an explicit lower cap is authoritative. Without
# it a 12 GB compute agent relying on WORKER_MAX_JOBS=1 (process_file peaks ~8 GB) runs 4
# concurrent analyze jobs and is OOM-killed. All-mode: concurrency == worker_max_jobs.
_lane_raw_concurrency: int | None = None
if _lane is not None:
    _queue_name = f"{_base}-{_lane}"
    _function_names: tuple[str, ...] = tuple(name for name in _ALL_FUNCTION_NAMES if name in LANE_TASKS[_lane])
    _lane_raw_concurrency = getattr(_settings_obj, _LANE_CONCURRENCY_ATTR[_lane])
    _concurrency: int = min(_lane_raw_concurrency, _settings_obj.worker_max_jobs)
else:
    _queue_name = _base
    _function_names = _ALL_FUNCTION_NAMES
    _concurrency = _settings_obj.worker_max_jobs
# True only when the worker_max_jobs ceiling actually clamped the lane knob (lane mode only).
_concurrency_clamped = _lane_raw_concurrency is not None and _concurrency < _lane_raw_concurrency

# Built by the `build_pipeline_queue` factory, which owns the hook chain, so dedup and counter
# INCRs are identical per lane. The agent shares the central cache-Redis, so its counters land
# where the dashboard reads them. The 1/4 pool keeps the psycopg3 budget under max_connections.
queue = build_pipeline_queue(_queue_name, _settings_obj.queue_url, cache_redis_url=_settings_obj.redis_url, min_size=1, max_size=4)


async def _before_process(ctx: dict[str, Any]) -> None:
    """``enforce_stage_pause_on_process`` then the telemetry hook, in that order.

    Composed here rather than passed as a list because SAQ's ``before_process`` is a
    single callable (only ``after_process`` accepts a list). Order is load-bearing: the
    pause check must run first, because it is what reparks a job that must not start.

    The pause check does NOT return on a bounce -- it raises ``StagePausedRetry``, so the
    telemetry hook below is SKIPPED and the attempt is never measured. A bounce ran no
    function, consumed no retry budget and is a no-op for both neighbouring ``after_process``
    hooks by design (D-02), so it is reported as nothing at all rather than as a job
    outcome: ``mark_bounced`` is what tells the after-hook that, and without it the
    after-hook counts every bounce as ``outcome="error"``: an error storm on a healthy,
    deliberately paused system (phaze-35eiv).
    """
    try:
        await enforce_stage_pause_on_process(ctx)
    except StagePausedRetry:
        telemetry_mark_bounced(ctx)
        raise
    await telemetry_before_process(ctx)


#: The agent worker's ``after_process`` hooks, in order, EXCLUDING telemetry's -- which
#: ``after_process_chain`` appends and runs in a ``finally`` (see that function: SAQ's own
#: hook list is a bare loop the first raising hook abandons).
#:
#: ``repark_if_stage_paused`` MUST run BEFORE ``increment_completed``: it authoritatively
#: restores a pause-bounced job to QUEUED/parked, so ``increment_completed`` never sees a
#: bounce as a genuine COMPLETE/FAILED terminal outcome (D-02 completed-counter +
#: scheduling-ledger clear must both stay no-ops for a bounce). That includes the case where
#: repark RAISES: the chain deliberately preserves SAQ's abort-on-first-raise between these
#: two, so a failed repark still skips the counter rather than letting it misread the bounce.
_AFTER_PROCESS_HOOKS = (repark_if_stage_paused, increment_completed)
_after_process = after_process_chain(*_AFTER_PROCESS_HOOKS)


settings = {
    "queue": queue,
    # phaze-geuq: re-check a stage's paused flag right before its function runs, so a job
    # that reached `status='queued'` via SAQ's `_retry` re-queue path (which bypasses
    # `before_enqueue` -- see tasks/_shared/stage_control.py module docstring) is reparked
    # instead of starting a fresh full-length attempt on a paused stage.
    # SAQ takes ONE before_process callable, not a list: see _before_process.
    "before_process": _before_process,
    # ONE entry, not three: `_after_process` is `_AFTER_PROCESS_HOOKS` followed by the
    # telemetry hook in a `finally`, so a raise from either neighbour can no longer abandon
    # the job's span and metrics (phaze-24dl8). Order and abort semantics: `_AFTER_PROCESS_HOOKS` above.
    "after_process": [_after_process],
    # Register ONLY this lane's functions (LANE_TASKS[_lane]); all-mode
    # registers all 8. The union of the four lanes' registered names == AGENT_TASKS (mirror
    # contract, asserted in tests/shared/core/test_task_split.py).
    "functions": [_FUNCTIONS_BY_NAME[name] for name in _function_names],
    # NO heartbeat CronJob. The liveness heartbeat runs as an asyncio
    # background task launched in startup (ctx["heartbeat_task"]) so it cannot be
    # starved by a saturated worker_max_jobs dispatch pool. SAQ's Worker treats
    # cron_jobs as optional (defaults to []), so the key is omitted entirely.
    "concurrency": _concurrency,
    "startup": startup,
    "shutdown": shutdown,
}
