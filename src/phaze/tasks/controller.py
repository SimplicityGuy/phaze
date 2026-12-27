"""SAQ controller settings: the entry point for ``saq phaze.tasks.controller.settings`` (``PHAZE_ROLE=control``).

The control role runs fileless tasks only; the ``settings`` dict below is the authoritative list of
its ``functions`` and ``cron_jobs``. It never imports the agent role's modules, and agent_worker never
imports this one (the import-boundary tests enforce both directions).

This module is a composition root: it never imports ``FileRecord``, but the task modules it registers
read and write the ``files`` table, so a new tracked-file signal usually lands together with a change
to the lists below (phaze-48ghg.7; ``FileRecord``'s docstring carries the matching note).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

import redis.asyncio as redis_async
from saq import CronJob
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
import structlog

from phaze.config import export_llm_api_keys, get_settings
from phaze.database import build_async_engine
from phaze.logging_config import configure_logging, log_level_applier
from phaze.runtime_config import get_runtime_config_store
from phaze.runtime_config_backends import build_backends_registry_reloader
from phaze.runtime_config_notify import install_runtime_config_overrides, start_runtime_config_listener
from phaze.runtime_config_triggers import build_backends_watcher, build_watcher, install_sighup_handler
from phaze.services import kube_staging, s3_staging
from phaze.services.agent_task_router import AgentTaskRouter
from phaze.services.discogs_matcher import DiscogsographyClient
from phaze.services.proposal import ProposalService, load_prompt_template
from phaze.services.remote_lookup import build_remote_lookup
from phaze.tasks._shared.deterministic_key import increment_completed
from phaze.tasks._shared.live_worker import install_live_concurrency
from phaze.tasks._shared.queue_factory import build_pipeline_queue
from phaze.tasks.aborting_reaper import reap_stuck_aborting_jobs
from phaze.tasks.active_reaper import reap_stranded_active_jobs
from phaze.tasks.companion_association import associate_agent_companions
from phaze.tasks.companion_import import import_agent_companions
from phaze.tasks.discogs import match_recording_source_to_discogs, match_tracklist_to_discogs
from phaze.tasks.exec_batch_reconciler import reconcile_stranded_exec_batches
from phaze.tasks.filename_convention import learn_filename_conventions
from phaze.tasks.junk_review_metrics import observe_junk_review_execution
from phaze.tasks.ledger_reaper import reap_resolved_ledger_rows
from phaze.tasks.proposal import generate_proposals
from phaze.tasks.reap_orphaned_backend_cloud_jobs import reap_orphaned_backend_cloud_jobs
from phaze.tasks.reconcile_cloud_jobs import reconcile_cloud_jobs
from phaze.tasks.reenqueue import backfill_ledger_from_saq_jobs, recover_orphaned_work
from phaze.tasks.release_awaiting_cloud import stage_cloud_window
from phaze.tasks.remote_lookup import expand_remote_lookup_batch, lookup_remote_tracklist, resume_remote_lookup_batches
from phaze.tasks.scan_reaper import reap_stalled_scans
from phaze.tasks.stage_park_reconcile import reconcile_stale_stage_parks
from phaze.tasks.staging_cleanup import reap_expired_staging
from phaze.tasks.submit_cloud_job import submit_cloud_job
from phaze.telemetry import configure_telemetry, shutdown_telemetry
from phaze.telemetry.db import instrument_engine
from phaze.telemetry.saq import after_process_chain, before_process as telemetry_before_process


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from phaze.config import ControlSettings


logger = structlog.get_logger(__name__)

# Compose can boot this worker before the api lifespan's `alembic upgrade head` lands (phaze-sekvl).
# The cron jobs retry themselves out of a pre-head schema, but the boot reconciles in `startup` are
# one-shot and swallow their failure (D-05: a reconcile never aborts controller boot), so without a
# retry a pre-head schema skips them for the whole process lifetime and orphaned work is never
# reconciled until the next restart. The retry is bounded so a persistent failure is still swallowed
# rather than hanging boot.
_BOOT_RECONCILE_RETRY_ATTEMPTS = 5
_BOOT_RECONCILE_RETRY_DELAY_SECONDS = 2.0
# Retry only what the race produces: a missing table/column or a refused connection, which arrive as
# DBAPIError subclasses (ProgrammingError, OperationalError). Any other failure is a real bug and is
# logged on the first attempt instead of spending the retry budget.
_RETRYABLE_BOOT_RECONCILE_EXCEPTIONS = (DBAPIError,)


async def _pause_before_boot_retry(description: str, attempt: int, attempts: int, delay_seconds: float) -> None:
    """One retryable boot-reconcile failure: warn + back off while budget remains, else log the final failure.

    Returns either way: exhausting the budget is not an exception, because a failed reconcile never
    aborts controller boot.
    """
    if attempt < attempts:
        logger.warning(f"{description} failed (schema not ready?), retrying", attempt=attempt, attempts=attempts)
        await asyncio.sleep(delay_seconds)
    else:
        logger.exception(f"{description} failed on final attempt", attempts=attempts)


async def _run_boot_reconcile_with_retry(
    description: str,
    attempt_fn: Callable[[], Awaitable[Any]],
    *,
    attempts: int = _BOOT_RECONCILE_RETRY_ATTEMPTS,
    delay_seconds: float = _BOOT_RECONCILE_RETRY_DELAY_SECONDS,
) -> Any | None:
    """Run a one-shot boot reconcile with bounded retry-with-backoff (phaze-sekvl).

    Retries ``attempt_fn`` up to ``attempts`` times on a :data:`_RETRYABLE_BOOT_RECONCILE_EXCEPTIONS`
    (schema-not-ready) failure, sleeping ``delay_seconds`` between attempts. ANY OTHER exception is
    logged once and NOT retried -- retrying it would not help, and consuming the retry budget on a
    non-transient bug would only delay surfacing it. Returns the successful result, or ``None`` if
    every attempt failed (or a non-retryable exception was raised). Never raises, so it never aborts
    controller boot.
    """
    for attempt in range(1, attempts + 1):
        try:
            return await attempt_fn()
        except _RETRYABLE_BOOT_RECONCILE_EXCEPTIONS:
            await _pause_before_boot_retry(description, attempt, attempts, delay_seconds)
        except Exception:
            logger.exception(f"{description} failed")
            break
    return None


async def _probe_kueue_local_queues(control_cfg: ControlSettings) -> None:
    """Per-cluster LocalQueue reachability probe, warn-only: an unreachable cluster never aborts controller boot."""
    # Logs name configuration only, never credentials. Log-only: the live alert belongs to the
    # dashboard probe (phaze-6r39), so this must not persist a Redis reachability snapshot that
    # would then go stale.
    kueue_kubes = [kube for entry in control_cfg.backends if entry.kind == "kueue" and (kube := getattr(entry, "kube", None)) is not None]
    for kube in kueue_kubes:
        try:
            await kube_staging.get_local_queue(kube)
        except Exception:
            logger.warning(
                "phaze.controller startup: a Kueue LocalQueue is unreachable -- check cluster connectivity "
                "and the backend's [kube] local_queue configuration; control plane boots regardless "
            )


async def _push_bucket_lifecycle_ttls(control_cfg: ControlSettings) -> set[str]:
    """Push the lifecycle-TTL backstop onto every configured staging bucket (phaze-cws5).

    The S3 staging pipeline's inline aborts and deletes rely on this TTL as the backstop for any
    object they miss, and this boot push is its only caller. Best-effort per bucket: a transient S3
    failure must never abort control-plane startup, and the next restart retries the same
    idempotent upsert.
    """
    fallback_ids: set[str] = set()
    for bucket in control_cfg.buckets:
        try:
            if await s3_staging.ensure_bucket_lifecycle_ttl(bucket) is False:
                fallback_ids.add(bucket.id)
                logger.warning("staging gateway lacks lifecycle API; hourly guarded expiration fallback enabled", bucket_id=bucket.id)
        except Exception as exc:
            cause = exc.__cause__ or exc
            logger.warning(
                "phaze.controller startup: could not configure the staging bucket's lifecycle TTL backstop; control plane boots regardless ",
                bucket_id=bucket.id,
                error_type=type(cause).__name__,
                operation=getattr(cause, "operation_name", None),
                error_code=getattr(cause, "response", {}).get("Error", {}).get("Code"),
            )
    return fallback_ids


async def startup(ctx: dict[str, Any]) -> None:
    """Initialize shared resources for fileless tasks (SAQ startup hook).

    Does NOT initialize: process pool, models check.
    Those belong to the agent role; the control role's worker never reads files.
    """
    cfg = get_settings()

    # The control worker is its own OS process: configure structlog before the first log so its
    # lines render through the same pipeline as the api and agent worker.
    configure_logging(level=cfg.log_level, json_logs=cfg.log_json)

    # phaze-m1drf.1: the control worker is its own OS process, so it installs its own SDK.
    # Off unless an OTLP endpoint is configured; never raises.
    configure_telemetry("controller")

    # The reloadable-config store and its SIGHUP + directory-watch triggers, as early as logging and
    # telemetry allow (same placement as the api lifespan). Its constructor validates the start-time
    # reloadable settings (e.g. WORKER_MAX_JOBS) and raises ValueError on an invalid one. Implementer
    # decision (phaze-mvq8z.5): let it propagate and refuse startup, the same fail-fast contract as
    # `get_settings()`; unlike the resilient boot reconciles (D-05), an invalid reloadable setting is
    # a misconfiguration that should stop the process, not run degraded.
    #
    # The DB-override provider is NOT installed yet (phaze-mvq8z.6, as in main.py): this process
    # boots racily against the api's migration run (phaze-sekvl), so the override table may not exist
    # and reading it would log a spurious "relation does not exist" warning on every fresh deploy.
    # This first reload covers the env/file layers; the override layer is folded into a second reload
    # after the boot-reconcile retries below.
    runtime_config_store = get_runtime_config_store()
    # Registered before reload("startup") so that reload's file/override-layer log_level takes effect
    # over the settings-only value configure_logging() used above.
    runtime_config_store.register_applier("log_level", log_level_applier(json_logs=cfg.log_json))
    await runtime_config_store.reload("startup")
    install_sighup_handler(asyncio.get_running_loop(), runtime_config_store)
    ctx["runtime_config_watcher"] = build_watcher(runtime_config_store)
    ctx["runtime_config_watcher"].start()
    # A reload of `worker_max_jobs` grows or shrinks the job loops (docs/design/0019-runtime-config-hot-reload.md §8).
    install_live_concurrency(ctx, runtime_config_store, lambda config: config.worker_max_jobs)

    # litellm reads provider credentials from os.environ, never from ControlSettings, where the
    # <VAR>_FILE secrets land as SecretStr. Without this bridge every generate_proposals
    # acompletion() raises AuthenticationError.
    export_llm_api_keys(anthropic_api_key=cfg.anthropic_api_key, openai_api_key=cfg.openai_api_key)  # type: ignore[attr-defined]

    # D-13 token-preview discipline: never log the full broker/cache DSN (either may carry
    # credentials -- queue_url is a SECRET_FILE_FIELDS member). Report the backend + queue name only.
    logger.info("phaze.controller startup role=control queue=controller backend=postgres")

    # Log the resolved backend registry once at boot, so the operator can see which backends are
    # active. The projection is secret-free by construction (id/kind/rank/cap only).
    cfg.log_effective_registry()  # type: ignore[attr-defined]

    # One engine pool for every fileless task, built exactly as the api's engine is
    # (``build_async_engine``'s docstring has the pool tuning).
    task_engine = build_async_engine(cfg)
    instrument_engine(task_engine)
    ctx["async_session"] = async_sessionmaker(task_engine, class_=AsyncSession, expire_on_commit=False)
    ctx["remote_lookup"] = build_remote_lookup(cfg.database_url, ctx["async_session"])
    ctx["task_engine"] = task_engine

    # The backends.toml registry hook needs ctx["async_session"] (cloud_job, for the in-flight-removal
    # veto), so it is registered here rather than beside the runtime-config store above.
    build_backends_registry_reloader(runtime_config_store, cast("ControlSettings", cfg), ctx["async_session"])
    ctx["runtime_config_backends_watcher"] = build_backends_watcher(runtime_config_store)
    ctx["runtime_config_backends_watcher"].start()

    ctx["discogs_client"] = DiscogsographyClient(base_url=cfg.discogsography_url)

    # llm_model / llm_max_rpm exist only on ControlSettings: booting this module under
    # PHAZE_ROLE=agent fails here at startup with AttributeError, which is the intended fail-fast.
    prompt_template = load_prompt_template()
    ctx["proposal_service"] = ProposalService(
        model=cfg.llm_model,  # type: ignore[attr-defined]
        prompt_template=prompt_template,
        max_rpm=cfg.llm_max_rpm,  # type: ignore[attr-defined]
    )

    # Cache-plane readers (the generate_proposals rate limit) read `ctx["redis"]`, never
    # `ctx["queue"].redis`: the broker is a PostgresQueue, which has no `.redis`. Closed in shutdown.
    ctx["redis"] = redis_async.Redis.from_url(cfg.redis_url)

    # The module-level PostgresQueue is still stashed for readers that enqueue follow-on work.
    ctx["queue"] = queue

    # The scheduling-ledger sessionmaker goes on the module-level queue and on every per-agent router
    # queue, so the before_enqueue hook records each control-side enqueue and the after_process hook
    # clears controller-stage rows on terminal status. The module-level queue is built at import time,
    # before the engine exists, which is why the handle is attached here.
    queue.ledger_sessionmaker = ctx["async_session"]  # type: ignore[attr-defined]

    # Build one per-agent task router for startup and cron use; constructing per call leaks pools.
    # It owns the Postgres broker, Redis cache, and ledger hook and is closed during shutdown.
    ctx["task_router"] = AgentTaskRouter(cfg.queue_url, cfg.redis_url, ledger_sessionmaker=ctx["async_session"])

    # D-01/D-02: Postgres-backed SAQ jobs survive restart, so no steady-state auto-advance cron is
    # allowed. Boot recovery runs only after the queue-loss detector proves work is orphaned; the
    # manual Recover action uses the same producer. Ledger backfill precedes recovery, is an
    # idempotent runtime reconcile rather than an Alembic step, and retries without blocking boot.
    async def _do_backfill() -> dict[str, int]:
        async with ctx["async_session"]() as session:
            tally = await backfill_ledger_from_saq_jobs(session)
            await session.commit()
        return tally

    # delay_seconds is passed explicitly because a default is bound at def time and would ignore a
    # test's monkeypatch of _BOOT_RECONCILE_RETRY_DELAY_SECONDS (phaze-vh38w).
    tally = await _run_boot_reconcile_with_retry("ledger backfill on startup", _do_backfill, delay_seconds=_BOOT_RECONCILE_RETRY_DELAY_SECONDS)
    if tally is not None:
        logger.info("phaze.controller startup ledger backfill", inserted=tally["inserted"], skipped=tally["skipped"])

    async def _do_recovery() -> dict[str, Any]:
        return await recover_orphaned_work(ctx)

    result = await _run_boot_reconcile_with_retry("recover_orphaned_work on startup", _do_recovery, delay_seconds=_BOOT_RECONCILE_RETRY_DELAY_SECONDS)
    if result is not None:
        logger.info("phaze.controller startup recovery", detected_loss=result["detected_loss"], stages=result["stages"])

    # Boot reaps already-eligible retired-backend rows; the periodic cleanup revisits rows protected
    # here by age or live broker ownership (phaze-33c4p).
    async def _do_orphan_reap() -> dict[str, int]:
        return await reap_orphaned_backend_cloud_jobs(ctx)

    orphan_tally = await _run_boot_reconcile_with_retry(
        "reap_orphaned_backend_cloud_jobs on startup", _do_orphan_reap, delay_seconds=_BOOT_RECONCILE_RETRY_DELAY_SECONDS
    )
    if orphan_tally is not None:
        logger.info("phaze.controller startup orphaned-backend reap", **orphan_tally)

    control_cfg = cast("ControlSettings", cfg)
    await _probe_kueue_local_queues(control_cfg)
    ctx["staging_lifecycle_fallback_buckets"] = await _push_bucket_lifecycle_ttls(control_cfg)

    # Now the DB-override layer, and this process's own LISTEN connection + fallback poll
    # (docs/design/0019-runtime-config-hot-reload.md §3/§14). The second "startup" reload: see the
    # comment above the first one for why they are separate.
    install_runtime_config_overrides(runtime_config_store, ctx["async_session"])
    ctx["runtime_config_listener"] = await start_runtime_config_listener(store=runtime_config_store, database_url=cfg.database_url)
    await runtime_config_store.reload("startup")


async def shutdown(ctx: dict[str, Any]) -> None:
    """Clean up shared resources (SAQ shutdown hook)."""
    logger.info("phaze.controller shutdown")
    if "remote_lookup" in ctx:
        await ctx["remote_lookup"].aclose()

    # Teardown runs in reverse of construction. The listener reloads through the engine, so it
    # stops before the engine is disposed.
    runtime_config_listener = ctx.get("runtime_config_listener")
    if runtime_config_listener is not None:
        await runtime_config_listener.stop()

    runtime_config_backends_watcher = ctx.get("runtime_config_backends_watcher")
    if runtime_config_backends_watcher is not None:
        await runtime_config_backends_watcher.stop()

    task_engine = ctx.get("task_engine")
    if task_engine is not None:
        await task_engine.dispose()

    discogs_client = ctx.get("discogs_client")
    if discogs_client is not None:
        await discogs_client.close()

    cache_redis = ctx.get("redis")
    if cache_redis is not None:
        await cache_redis.aclose()

    # The queue's factory-attached cache_redis (read by the counter hooks) is not closed by SAQ's
    # Worker.stop(), which closes only the psycopg3 pool.
    queue_cache_redis = getattr(queue, "cache_redis", None)
    if queue_cache_redis is not None:
        await queue_cache_redis.aclose()

    task_router = ctx.get("task_router")
    if task_router is not None:
        await task_router.close()

    # `.get` guards a startup that failed before building it.
    runtime_config_watcher = ctx.get("runtime_config_watcher")
    if runtime_config_watcher is not None:
        await runtime_config_watcher.stop()

    # LAST. Bounded flush, never raises -- see phaze/telemetry/bootstrap.py.
    shutdown_telemetry()


# SAQ's `saq <module>.settings` CLI reads `settings` as a module attribute. The factory owns the
# before_enqueue hook chain, so nothing is registered here. The 2/8 pool keeps the control role's
# psycopg3 budget under Postgres max_connections.
queue = build_pipeline_queue("controller", get_settings().queue_url, cache_redis_url=get_settings().redis_url, min_size=2, max_size=8)


settings = {
    "queue": queue,
    # `after_process` is a Worker constructor kwarg, not a register_* call; a list runs every hook in
    # order. increment_completed bumps the `completed` counter on each COMPLETE outcome.
    "before_process": telemetry_before_process,
    "after_process": [after_process_chain(increment_completed)],
    "functions": [
        expand_remote_lookup_batch,
        lookup_remote_tracklist,
        resume_remote_lookup_batches,
        generate_proposals,
        match_tracklist_to_discogs,
        match_recording_source_to_discogs,
        reap_expired_staging,
        # Operator-enqueueable with NO CronJob, deliberately (phaze-5fta.3, see the task module): it
        # sweeps the whole corpus and its output gates rename proposals, so recompute timing is
        # left to the operator to invoke at runtime. The table is a pure cache.
        learn_filename_conventions,
        # phaze-spd83: the automatic, coalesced companion association run for one agent. Enqueued by
        # the api after the events that can change a companion's links -- never by a cron.
        associate_agent_companions,
        import_agent_companions,
        # phaze-co6ad: read-only metrics, independent of admin UI polling. No recovery or reaping.
        observe_junk_review_execution,
        reap_stalled_scans,
        # phaze-o63kv: releases proposals a dead Execute batch left EXECUTING. Cron-only, NOT in CONTROLLER_TASKS.
        reconcile_stranded_exec_batches,
        # phaze-e57w: deletes SAQ rows stuck in 'aborting' to release their deterministic key.
        # Cron-only, NOT in enqueue_router.CONTROLLER_TASKS.
        reap_stuck_aborting_jobs,
        # phaze-o0n6: the 'active' twin of reap_stuck_aborting_jobs (both statuses are outside SAQ's
        # `_enqueue` overwrite allowlist, so a stranded row holds its key hostage). Deletes the
        # saq_jobs row ONLY: the scheduling_ledger row is the recovery source and is kept. Cron-only,
        # NOT in enqueue_router.CONTROLLER_TASKS.
        reap_stranded_active_jobs,
        # phaze-2u8v.2: clears scheduling_ledger rows whose stage finished and that run nowhere (a lost
        # terminal clear). Cron-only, NOT in enqueue_router.CONTROLLER_TASKS.
        reap_resolved_ledger_rows,
        recover_orphaned_work,
        # phaze-uqyn: un-parks backlog rows a stale per-process pause cache left SENTINEL-parked after a
        # resume. Cron-only, NOT in enqueue_router.CONTROLLER_TASKS; it enqueues nothing.
        reconcile_stale_stage_parks,
        stage_cloud_window,
        # Enqueued on demand, NO CronJob: stage_cloud_window is its live trigger.
        submit_cloud_job,
        # Cron-only (registered in both lists), NOT in enqueue_router.CONTROLLER_TASKS.
        reconcile_cloud_jobs,
        # Retired backends have no per-backend reconcile owner; also scheduled below so rows boot
        # left alone (by age or broker ownership) are revisited.
        reap_orphaned_backend_cloud_jobs,
    ],
    "concurrency": get_settings().worker_max_jobs,
    "cron_jobs": [
        CronJob(resume_remote_lookup_batches, cron="* * * * *"),  # type: ignore[type-var]
        # Control-only: the reapers need ctx["async_session"].
        CronJob(reap_stalled_scans, cron="* * * * *"),  # type: ignore[type-var]
        CronJob(reconcile_stranded_exec_batches, cron="* * * * *"),  # type: ignore[type-var]
        CronJob(observe_junk_review_execution, cron="* * * * *"),  # type: ignore[type-var]
        CronJob(reap_stuck_aborting_jobs, cron="* * * * *"),  # type: ignore[type-var]
        # Enqueues nothing (it only frees keys for the gated recovery path), so it is not the
        # forbidden auto-advance cron.
        CronJob(reap_stranded_active_jobs, cron="* * * * *"),  # type: ignore[type-var]
        # Not the forbidden auto-advance cron: it enqueues nothing and only touches rows whose stage
        # already completed. An ORPHANED row (scheduled, no outcome) is left for the gated Recover path.
        CronJob(reap_resolved_ledger_rows, cron="*/5 * * * *"),  # type: ignore[type-var]
        # Re-runs the sentinel-guarded un-park for every stage whose control row reads unpaused,
        # closing the TOCTOU window between resume_stage's one-shot un-park and the TTL-cached park
        # writers in every OTHER process (the api closes its own via clear_stage_control_cache()).
        # Never touches a genuinely paused stage's backlog or a genuine retry backoff.
        CronJob(reconcile_stale_stage_parks, cron="* * * * *"),  # type: ignore[type-var]
        # D-01: no periodic auto-advance. Queued/active jobs survive a restart on the Postgres broker,
        # so a steady-state re-enqueue loop would only churn the DB and risk doubling work. Recovery is
        # the gated boot pass (``startup`` -> ``recover_orphaned_work``) plus the manual "Recover"
        # button. DO NOT re-add a ``recover_orphaned_work`` CronJob here.
        #
        # stage_cloud_window is a NARROW cron for the bounded cloud-window top-up only: it stages
        # ``push_file`` for at most ``cloud_max_in_flight - window`` of the oldest held files, gated on
        # an online COMPUTE agent and fileserver, and advances no other stage. It is not a ledger
        # replay. DO NOT widen it into a general auto-advance cron.
        CronJob(stage_cloud_window, cron="*/5 * * * *"),  # type: ignore[type-var]
        # Every minute keeps durable admission/pod state close to Kueue truth (phaze-i3pkb.1); it owns
        # the Kueue Job lifecycle (see its module docstring). The out-of-band /api/internal/agent/*
        # callback stays the SOLE result writer: this cron drives only cleanup, re-drive and
        # alerting. NARROW: in-flight K8s reconcile only, never a general auto-advance.
        CronJob(reconcile_cloud_jobs, cron="* * * * *"),  # type: ignore[type-var]
        CronJob(reap_expired_staging, cron="17 * * * *"),  # type: ignore[type-var]
        # phaze-33c4p: narrow orphan cleanup, never a general auto-advance producer. Only
        # retired-backend staging rows can spill to awaiting, behind age/liveness/CAS guards;
        # submitted/running rows are surfaced only.
        CronJob(reap_orphaned_backend_cloud_jobs, cron="* * * * *"),  # type: ignore[type-var]
    ],
    "startup": startup,
    "shutdown": shutdown,
}
