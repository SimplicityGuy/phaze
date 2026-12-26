"""SAQ task: process_file -- essentia analysis of a music file, posted via HTTP.

Reads the file from local disk via payload.original_path, runs essentia in a dedicated child
process (``python -m phaze.analysis_child`` via the shared ``services.analysis_exec`` driver), and
posts the result via ctx["api_client"].put_analysis (PUT /api/internal/agent/analysis/{file_id}).
A fresh child per file is what recycles essentia's leak (~7 GiB/file); the ctx-provided
``analysis_semaphore`` (sized from ``worker_process_pool_size``) is the concurrency bound.

This module MUST NOT import phaze.database, phaze.models.*, or sqlalchemy.
Enforced by tests/shared/core/test_task_split.py.

Wire-format conversion (D-26):
- ``analyze_file`` returns ``mood``/``style`` as strings (dominant label).
- ``AnalysisWritePayload.mood`` carries ``dict[str, float]`` rebuilt from the
  positive-class predictions across the active model variants.
- ``style`` carries a ranked array of duration-weighted genre scores from coarse
  windows; ``dominant_style`` carries ``analyze_file``'s aggregate label.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any

from saq import Status
import structlog

from phaze.config import AgentSettings, get_settings
from phaze.constants import EXTENSION_MAP, FileCategory
from phaze.runtime_config import RuntimeConfig, current as current_runtime_config, effective_settings
from phaze.schemas.agent_analysis import (
    AnalysisFailurePayload,
    AnalysisProgressPayload,
    AnalysisWindowPayload,
    AnalysisWritePayload,
    StyleScore,
    decodable_duration_payload_fields,
    embedding_payload_fields,
    grid_payload_fields,
)
from phaze.schemas.agent_tasks import ProcessFilePayload
from phaze.services.analysis_exec import AnalysisSubprocessError, format_failure_detail, run_analysis_subprocess
from phaze.services.analysis_wire import _features_to_mood_dict, _features_to_style_dict, aggregate_style_scores
from phaze.services.hashing import compute_sha256
from phaze.services.media_path_resolve import resolve_media_path
from phaze.services.video_audio import AudioExtractionError, NoAudioTrackError, extract_audio_track


if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    import uuid

    from phaze.services.agent_client import PhazeAgentClient
    from phaze.services.resizable_limiter import ResizableLimiter


logger = structlog.get_logger(__name__)


# Cap the worker-side exception text before it crosses the HTTP
# boundary. The control-side `AnalysisFailurePayload.error` is the authoritative bound
# (max_length=2000); truncating here avoids shipping a huge traceback string at all.
_ERROR_DETAIL_MAX = 2000

# How many SAQ liveness touches must fit inside one job-heartbeat deadline (phaze-w55w1). 3 is
# the smallest value that tolerates a dropped touch: `_touch_job_heartbeat` swallows broker
# errors by design, so a cadence of exactly one-per-deadline would let a single transient
# failure sweep a healthy multi-hour analysis.
_HEARTBEAT_TOUCHES_PER_DEADLINE = 3


def _agent_settings() -> AgentSettings:
    """Return the AgentSettings for this worker process.

    ``process_file`` is registered ONLY on the agent worker (``PHAZE_ROLE=agent``), so
    ``effective_settings(get_settings())`` returns an :class:`AgentSettings`. The module-level ``settings``
    singleton is ``ControlSettings``-typed and intentionally lacks the agent-only
    ``analysis_*`` fields (config.py docstring), so we MUST resolve via ``effective_settings(get_settings())``
    and narrow — mirroring the agent_worker startup invariant.
    """
    cfg = effective_settings(get_settings())
    if not isinstance(cfg, AgentSettings):  # pragma: no cover - defensive; worker always agent-role
        msg = f"process_file requires PHAZE_ROLE=agent; effective_settings(get_settings()) returned {type(cfg).__name__}"
        raise RuntimeError(msg)
    return cfg


# Must equal the control plane's analyze pending set (services/pipeline.MUSIC_VIDEO_TYPES): music AND
# video, since essentia decodes video containers via ffmpeg. A type enqueued there but skipped here never
# clears its process_file:<id> scheduling-ledger row, so the analyze stage never converges, recovery
# re-enqueues the file forever, and a cloud-pushed file jams the bounded cloud window (phaze-p0l9). Both
# sets derive from EXTENSION_MAP so they cannot drift.
_ANALYZABLE_FILE_TYPES = frozenset(ext.lstrip(".") for ext, cat in EXTENSION_MAP.items() if cat in (FileCategory.MUSIC, FileCategory.VIDEO))

# _features_to_mood_dict / _features_to_style_dict live in phaze.services.analysis_wire (shared with
# the one-shot job_runner) and are re-exported from here for existing callers and
# tests/shared/tasks/test_functions.py.


async def _post_progress_count(api: PhazeAgentClient, file_id: uuid.UUID, count: tuple[int, int, int, int, int, int | None, int | None]) -> None:
    """Best-effort counter-only POST of a single fine+coarse count tuple (D-16).

    Swallows ANY error (the ``AgentApiError`` hierarchy from the client's single-attempt,
    short-timeout progress path (OBS-01), plus anything unexpected) so a dropped
    progress POST can never fail the analysis job — the completion ``put_analysis`` writes
    the final count regardless, so the bar still reaches 100% from completion.
    """
    fine_analyzed, fine_total, coarse_analyzed, coarse_total, coarse_work_percent, coarse_work_done, coarse_work_total = count
    try:
        await api.post_analysis_progress(
            file_id,
            AnalysisProgressPayload(
                fine_windows_analyzed=fine_analyzed,
                fine_windows_total=fine_total,
                coarse_windows_analyzed=coarse_analyzed,
                coarse_windows_total=coarse_total,
                coarse_work_percent=coarse_work_percent,
                coarse_work_done=coarse_work_done,
                coarse_work_total=coarse_work_total,
            ),
        )
    except Exception:  # best-effort progress; never fail the job (mirrors report_analysis_failed discipline)
        logger.debug("process_file: progress POST dropped (best-effort)", file_id=str(file_id))


async def _touch_job_heartbeat(job: Any, **fields: Any) -> None:
    """Best-effort SAQ heartbeat touch (phaze-w55w1).

    ``process_file`` runs ``timeout=0`` with a ``heartbeat`` instead (see
    ``services/analysis_enqueue.py``), so ``Job.stuck`` — and therefore SAQ's sweep and
    ``classify_process_file_collision`` — reads ``touched``. This is what keeps ``touched``
    fresh while a legitimately multi-hour analysis runs. Swallows every error for the same
    reason the progress POST does: a broker hiccup must not fail an analysis that is working.

    ``fields`` are set on the job by the same write (``Queue.update`` sets them on the job,
    then persists the whole serialized job) -- how :func:`_stamp_job_heartbeat_deadline`
    moves the stored ``heartbeat`` deadline.
    """
    try:
        await job.update(**fields)
    except Exception:  # best-effort liveness; never fail the job
        logger.debug("process_file: SAQ heartbeat touch dropped (best-effort)")


async def _stamp_job_heartbeat_deadline(job: Any, deadline_sec: int) -> None:
    """Re-stamp the job's SAQ ``heartbeat`` deadline to the one THIS job's watchdog needs (phaze-mvq8z.21).

    The enqueue stamped ``2 x`` the stall threshold in force at enqueue time, on whichever
    process enqueued it. ``analysis_stall_timeout_sec`` is hot-reloadable, and this job's
    watchdog is armed from the agent's live snapshot -- so after a live raise past 2x the old
    value the stored deadline would sit BELOW the watchdog, and SAQ's sweep would kill a job the
    watchdog is correctly holding alive (D-08; phaze-1b39). ``Job.stuck`` reads the deadline out
    of the stored job, and SAQ's sweep deserializes it per row, so one write moves it.

    Written only when it differs: the common case (no live change) costs no broker write. Pinned
    to the threshold this job was ARMED with, never re-read mid-job -- the watchdog does not
    re-read it either, so a later live CUT must not shrink this job's deadline below 2x its own
    watchdog. Best-effort like every touch: ``Queue.update`` sets the field on the job BEFORE the
    write, so a dropped stamp is still carried by the next successful touch. No wall-clock bound
    is added -- this moves a SILENCE deadline, never an elapsed one.
    """
    if job.heartbeat != deadline_sec:
        await _touch_job_heartbeat(job, heartbeat=deadline_sec)


async def _run_analysis_with_progress(
    api: PhazeAgentClient,
    cfg: AgentSettings,
    file_id: uuid.UUID,
    read_path: str,
    models_path: str,
    job: Any = None,
    *,
    runtime_cfg: RuntimeConfig,
) -> object:
    """Run exhaustive analysis in the child subprocess while relaying throttled progress.

    The shared driver (``run_analysis_subprocess``) execs the analysis child and invokes
    ``_progress`` ON the event loop per fine OR coarse window (phaze-bp9kz). Both tiers report
    because the coarse tier is most of the run (50.7% to 94.69% of wall clock depending on
    duration, docs/spikes/phaze-zaf2l-where-phaze-spends-time.md §3b). Throttling is
    parent-side: the FIRST emission always posts
    (``last_post`` starts ``None`` — a ``0.0`` baseline would throttle away the START on a
    freshly-booted host), later emissions post at most every ``interval_sec``, and the last
    seen count is flushed on the way out even when the throttle swallowed it (D-04 final
    flush) — belt-and-suspenders with the completion PUT.

    The LIVENESS relay rides alongside it (phaze-w55w1). The driver's ``heartbeat_cb`` fires on
    every unit of analysis progress (both tiers, chunk decodes, model sweeps) and this bridge
    turns it into ``job.update()`` — the SAQ-side touch that keeps ``Job.stuck`` false while
    the analysis is genuinely working. It rides the SAME throttle gate and the same
    fire-and-forget task set as the progress POST, so a chatty long file cannot turn liveness
    into a write storm on the broker.

    Returns the analysis child's decoded JSON value. The child normally emits the
    ``analyze_file`` result dict, but the subprocess boundary can yield another JSON
    shape; callers preserve that completed run as an empty partial result. Raises
    ``TimeoutError`` — specifically
    :class:`AnalysisStalledError`, when the driver kills a child that stopped reporting
    progress for ``analysis_stall_timeout_sec`` — and :class:`AnalysisSubprocessError`
    (child crash/nonzero exit — the ``ProcessExpired`` replacement) for ``process_file``'s
    terminal handlers; the progress bridge itself never alters the terminal mapping.
    """
    # `runtime_cfg` is the RELOADABLE snapshot, read once by the caller (not `cfg`, the start-time
    # settings), so a live reload of the stall timeout or thread counts applies to the NEXT job
    # (docs/design/0019-runtime-config-hot-reload.md §5/§7) while a running job keeps what it was
    # armed with. One read means the SAQ deadline the caller stamped and the watchdog armed here
    # agree (phaze-mvq8z.21). Passed as plain params so `analysis_exec.py` stays
    # config-source-agnostic and never pays the store's first-build cost on this hot path.
    interval_sec = cfg.analysis_progress_interval_sec
    # The SAQ liveness touch has its own cadence, never the UI progress throttle (phaze-w55w1):
    # `analysis_progress_interval_sec` is a display knob, and set above the heartbeat deadline it
    # would stop every healthy analysis touching in time, so SAQ sweeps it. The cadence is a third of
    # the deadline (>=3 touches, so two may drop) and the display knob may only tighten it. It uses
    # the LIVE deadline this job's watchdog was armed with, because a cadence fixed at start would
    # miss a deadline cut later (phaze-mvq8z.21).
    touch_interval_sec = runtime_cfg.analysis_job_heartbeat_sec / _HEARTBEAT_TOUCHES_PER_DEADLINE
    if interval_sec > 0.0:
        touch_interval_sec = min(interval_sec, touch_interval_sec)
    last_post: float | None = None
    last_count: tuple[int, int, int, int, int, int | None, int | None] | None = None
    last_posted: tuple[int, int, int, int, int, int | None, int | None] | None = None
    coarse_work_percent = 0
    coarse_work_steps: tuple[int, int] | None = None  # the heartbeat's done/total behind the percent (phaze-s03fz)
    last_touch: float | None = None
    pending: set[asyncio.Task[None]] = set()

    def _spawn(coro: Any) -> None:
        # Fire-and-forget loop task (we're ON the loop); strong-ref'd so it is never GC'd
        # mid-flight. Each coroutine swallows its own errors (best-effort, D-16).
        task = asyncio.get_running_loop().create_task(coro)
        pending.add(task)
        task.add_done_callback(pending.discard)

    def _progress(fine_analyzed: int, fine_total: int, coarse_analyzed: int, coarse_total: int) -> None:
        nonlocal last_post, last_count, last_posted
        work_done, work_total = coarse_work_steps or (None, None)
        count = (fine_analyzed, fine_total, coarse_analyzed, coarse_total, coarse_work_percent, work_done, work_total)
        last_count = count
        now = time.monotonic()
        if interval_sec > 0.0 and last_post is not None and (now - last_post) < interval_sec:
            return
        last_post = now
        last_posted = count
        _spawn(_post_progress_count(api, file_id, count))

    def _heartbeat(_stage: str, _done: int, _total: int) -> None:
        nonlocal last_touch, last_post, coarse_work_percent, coarse_work_steps
        if _stage == "coarse_work" and _total > 0:
            if coarse_work_steps is None:
                last_post = None  # Initial step sizing must reach the UI before expensive coarse work.
            coarse_work_percent = max(coarse_work_percent, min(99, _done * 100 // _total))
            coarse_work_steps = (max(_done, coarse_work_steps[0]) if coarse_work_steps else _done, _total)
            if last_count is not None:
                _progress(*last_count[:4])
        if job is None:
            return  # no SAQ job in this context (direct call / test harness): nothing to touch
        now = time.monotonic()
        if last_touch is not None and (now - last_touch) < touch_interval_sec:
            return
        last_touch = now
        _spawn(_touch_job_heartbeat(job))

    try:
        return await run_analysis_subprocess(
            read_path,
            models_path,
            progress_cb=_progress,
            heartbeat_cb=_heartbeat,
            stall_timeout=runtime_cfg.analysis_stall_timeout_sec,
            intra_op_threads=runtime_cfg.analysis_intra_op_threads,
            omp_threads=runtime_cfg.analysis_omp_threads,
            tf_batch_size=runtime_cfg.analysis_tf_batch_size,
        )
    finally:
        # Bounded, kill-safe teardown on every exit path (success, timeout kill, crash,
        # cancellation): drain in-flight POSTs, then flush the last seen count if the
        # throttle swallowed it. Best-effort by construction — never masks the outcome.
        with contextlib.suppress(Exception, asyncio.CancelledError):
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if last_count is not None and last_count != last_posted:
                await _post_progress_count(api, file_id, last_count)


async def _report_terminal_failure(api: PhazeAgentClient, file_id: uuid.UUID, failure: AnalysisFailurePayload, job: Any = None) -> None:
    """Deliver a TERMINAL failure report without letting delivery failure escape (phaze-x3dg).

    The inner-timeout and child-crash outcomes are terminal by design (T-43-08: no blind
    re-run of a >timeout file). A delivery failure that escaped into ``process_file``'s generic
    ``except Exception`` handler would turn a terminal outcome into a full SAQ retry of a
    deterministically doomed multi-hour analysis, and report ``reason="error"`` on the final
    attempt, losing the timeout/crashed distinction. So on delivery failure this logs and moves
    on: the caller still returns the terminal status dict, and queue-loss reconcile/Recover
    delivers the file's state later.
    """
    try:
        epoch = (getattr(job, "meta", None) or {}).get("phaze_attempt_enqueued_at")
        if isinstance(epoch, str):
            try:
                failure = AnalysisFailurePayload.model_validate({**failure.model_dump(), "attempt_enqueued_at": epoch})
            except ValueError:
                # A malformed legacy broker meta must not suppress the domain failure report.
                logger.warning("process_file: invalid attempt timestamp", file_id=str(file_id))
        await api.report_analysis_failed(file_id, failure)
    except Exception:
        logger.warning(
            "process_file: terminal failure report POST failed — keeping the terminal outcome "
            "(no re-analysis); reconcile/recovery will deliver the state later",
            file_id=str(file_id),
            reason=failure.reason,
        )


async def _verify_scratch_integrity(api: PhazeAgentClient, payload: ProcessFilePayload) -> dict[str, Any] | None:
    """CLOUDPIPE-03: verify a pushed scratch copy's bytes before trusting them.

    sha256 is computed OFF the event loop (chunked stdlib hash; the scan.py pattern). A
    mismatch means a corrupt/partial transfer -> delete it, report so the control plane
    re-pushes (the control plane caps attempts), and DO NOT analyze. Gated on both
    fields being present so the bulk local producer (neither set) takes none of this
    branch.

    Returns the ``push_mismatch`` response dict when ``process_file`` should return
    immediately, or ``None`` to continue on to analysis.
    """
    if not payload.scratch_path:
        return None
    if not payload.expected_sha256:
        # Scratch copy present but the control plane did not pin an expected sha256.
        # The control plane ALWAYS pins both (report_pushed reads the non-null sha256_hash), so
        # this is only reachable via a malformed payload. Analyze anyway (the documented skip
        # behavior) but WARN -- an unverified pushed copy is a defense-in-depth gap.
        logger.warning(
            "process_file: analyzing an unverified scratch copy (no expected_sha256 pinned)",
            file_id=str(payload.file_id),
        )
        return None

    try:
        actual_sha256 = await asyncio.to_thread(compute_sha256, Path(payload.scratch_path))
    except FileNotFoundError:
        # The scratch copy is gone (a prior attempt raced cleanup, or the push never landed).
        # Route to a re-pushable mismatch: an uncaught FileNotFoundError would strand the file in
        # PUSHED with no callback. A miss for every cloud file usually means the control plane's
        # PHAZE_COMPUTE_SCRATCH_DIR (which built this path) differs from the agent's
        # PHAZE_CLOUD_SCRATCH_DIR (where push_file wrote it), which otherwise shows only as a
        # silent endless re-push loop; the log names the path so that skew can be seen.
        logger.warning(
            "process_file: pushed scratch copy not found at the expected path — routing to "
            "push-mismatch for re-push. If this repeats for every cloud file, the control "
            "plane PHAZE_COMPUTE_SCRATCH_DIR does not match the agent PHAZE_CLOUD_SCRATCH_DIR.",
            file_id=str(payload.file_id),
            scratch_path=payload.scratch_path,
        )
        await api.report_push_mismatch(payload.file_id)
        return {"file_id": str(payload.file_id), "status": "push_mismatch"}

    if actual_sha256 != payload.expected_sha256:
        Path(payload.scratch_path).unlink(missing_ok=True)
        await api.report_push_mismatch(payload.file_id)
        return {"file_id": str(payload.file_id), "status": "push_mismatch"}

    return None


@dataclass
class _ExtractionOutcome:
    """Result of :func:`_extract_and_analyze`.

    ``terminal_response`` is set when a terminal extraction/analysis error was already
    reported via ``_report_terminal_failure`` and ``process_file`` should return it
    immediately. Otherwise ``analysis`` contains the decoded child result.
    """

    analysis: object | None = None
    terminal_response: dict[str, Any] | None = None


@contextlib.asynccontextmanager
async def _analysis_capacity(semaphore: asyncio.Semaphore | ResizableLimiter | None, job: Any, heartbeat_sec: int) -> AsyncIterator[None]:
    """Keep a dispatched job alive only until its local child permit is acquired.

    The relay is settled before extraction/analysis starts, so it cannot hide an
    admitted child's genuine progress stall. Cancellation also settles it before
    the limiter context releases its permit (or removes its pending waiter).
    """

    async def relay() -> None:
        while True:
            await asyncio.sleep(heartbeat_sec / _HEARTBEAT_TOUCHES_PER_DEADLINE)
            await _touch_job_heartbeat(job)

    task = asyncio.create_task(relay()) if semaphore is not None and job is not None else None

    async def settle() -> None:
        if task is not None:
            parent = asyncio.current_task()
            if parent is None:
                raise RuntimeError("analysis admission settlement requires an asyncio task")
            cancellation_count = parent.cancelling()
            parent_cancelled = False
            task.cancel()
            # Shield the relay's cleanup from a NEW parent cancellation. Expected
            # relay cancellation is consumed; cancellation delivered to this parent
            # must propagate after cleanup, before the admission context can yield.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    if parent.cancelling() > cancellation_count:
                        parent_cancelled = True
                        cancellation_count = parent.cancelling()
            with contextlib.suppress(asyncio.CancelledError):
                task.result()
            if parent_cancelled:
                raise asyncio.CancelledError

    try:
        async with semaphore if semaphore is not None else contextlib.nullcontext():
            await settle()
            yield
    finally:
        await settle()


async def _extract_and_analyze(
    api: PhazeAgentClient,
    cfg: AgentSettings,
    ctx: dict[str, Any],
    payload: ProcessFilePayload,
    read_path: str,
    scratch_state: dict[str, str | None],
) -> _ExtractionOutcome:
    """Extract the audio track, then run analysis, mapping terminal errors to a response.

    phaze-3ea41 (probe-based format scope): pre-analysis audio-track extraction is
    offered EVERY file (probed, then extracted only if it is not already plain audio), not
    just recognized video extensions. Offering it to EVERY file rather than only to video
    containers is the IMPLEMENTER's decision, not the operator's: the operator was asked which
    VIDEO containers to accept and answered "Probe-based, any container" (2026-08-12) -- see
    services/video_audio.py's D-09 "operator decisions of record", which is the durable record.
    That this lane extracts at all IS the operator's ("Both lanes", same answer set, record 2).
    ffprobe is the sole authority on whether read_path has an audio stream at all. Runs
    INSIDE the concurrency semaphore, same as the analysis it feeds, so a burst of files
    cannot spawn unbounded concurrent ffmpeg extractions alongside the essentia-bounded pool.

    phaze-l832u: ``extract_audio_track`` returns an ``AudioSource``, NOT a path -- its
    ``cleanup_path`` is ``None`` whenever nothing was created (the already-plain-audio skip),
    which is what keeps the caller's unconditional unlink off ``read_path``: on that lane,
    with no pushed copy, ``read_path`` IS the operator's archive original.

    ``scratch_state["extracted_audio_path"]`` is written the MOMENT extraction produces a
    cleanup path, before the analysis call that can fail. It is an out-parameter rather than a
    field on the return value because the caller's ``finally`` must find and remove that scratch
    file even when this function raises something none of the four handlers below catch.

    Each of NoAudioTrackError, AudioExtractionError, TimeoutError (stall kill) and
    AnalysisSubprocessError (child crash) is deterministic for the same input bytes, so
    T-43-08 treats every one as TERMINAL -- report once, no blind SAQ re-run. Any OTHER
    exception is left to propagate to the caller's generic handler unchanged.
    """
    semaphore: asyncio.Semaphore | ResizableLimiter | None = ctx.get("analysis_semaphore")
    job = ctx.get("job")
    # The ONE live snapshot read for this job (phaze-mvq8z.21). The watchdog it arms, the SAQ
    # deadline stamped below and both touch cadences all derive from it, so the 2x invariant
    # (`BaseSettings.analysis_job_heartbeat_sec`) holds for this job under any live change.
    runtime_cfg = current_runtime_config()
    job_heartbeat_sec = runtime_cfg.analysis_job_heartbeat_sec
    if job is not None:
        await _stamp_job_heartbeat_deadline(job, job_heartbeat_sec)

    async def _extraction_heartbeat() -> None:
        # Extraction runs before the analysis child exists, so the stall watchdog is not armed
        # yet and only the SAQ job's own heartbeat deadline can expire during a long extraction.
        # This keeps it touched, as _run_analysis_with_progress's _heartbeat does for analysis.
        await _touch_job_heartbeat(job)

    try:
        async with _analysis_capacity(semaphore, job, job_heartbeat_sec):
            audio_source = await extract_audio_track(
                read_path,
                file_id=str(payload.file_id),
                # The agent's scratch dir is provisioned for large files (push_file writes there);
                # bare /tmp is often a small tmpfs unfit for a multi-hour set's audio track
                # (phaze-3ea41). None (a local-only agent) falls back to tempfile.gettempdir().
                scratch_dir=cfg.cloud_scratch_dir,
                heartbeat_cb=_extraction_heartbeat if job is not None else None,
                heartbeat_interval_sec=job_heartbeat_sec / _HEARTBEAT_TOUCHES_PER_DEADLINE,
            )
            # Register the scratch file for cleanup BEFORE the analysis that can fail.
            scratch_state["extracted_audio_path"] = audio_source.cleanup_path
            analysis = await _run_analysis_with_progress(
                api,
                cfg,
                payload.file_id,
                audio_source.analysis_path,
                payload.models_path,
                job=job,
                runtime_cfg=runtime_cfg,
            )
        return _ExtractionOutcome(analysis=analysis)
    except NoAudioTrackError as exc:
        # The container has no audio stream at all -- deterministic and TERMINAL (retrying
        # ffprobe against the same bytes reports the same absence every time).
        await _report_terminal_failure(api, payload.file_id, AnalysisFailurePayload(reason="error", error=str(exc)[:_ERROR_DETAIL_MAX]), job)
        return _ExtractionOutcome(terminal_response={"file_id": str(payload.file_id), "status": "analysis_failed"})
    except AudioExtractionError as exc:
        # ffprobe/ffmpeg failed for a reason OTHER than "no audio track" -- dominantly a
        # corrupt/truncated container, just as deterministic as an essentia child crash.
        await _report_terminal_failure(api, payload.file_id, AnalysisFailurePayload(reason="error", error=str(exc)[:_ERROR_DETAIL_MAX]), job)
        return _ExtractionOutcome(terminal_response={"file_id": str(payload.file_id), "status": "analysis_failed"})
    except TimeoutError as exc:
        # STALL kill (phaze-w55w1): the driver killed a child that reported no progress for
        # analysis_stall_timeout_sec. reason stays "timeout", the stored vocabulary every consumer
        # reads, while error carries the stall detail, so the durable marker says "stopped making
        # progress", not merely "ran too long".
        await _report_terminal_failure(api, payload.file_id, AnalysisFailurePayload(reason="timeout", error=str(exc)[:_ERROR_DETAIL_MAX]), job)
        return _ExtractionOutcome(terminal_response={"file_id": str(payload.file_id), "status": "analysis_failed"})
    except AnalysisSubprocessError as exc:
        # essentia OOM/segfault/raise crashed the child (nonzero exit); the child's terminal
        # error line rides along as detail so the durable failure marker names the actual
        # cause -- e.g. phaze-zibn's AnalysisDecodeError is distinguishable from an essentia
        # segfault without re-running anything.
        await _report_terminal_failure(
            api, payload.file_id, AnalysisFailurePayload(reason="crashed", error=format_failure_detail(exc, _ERROR_DETAIL_MAX)), job
        )
        return _ExtractionOutcome(terminal_response={"file_id": str(payload.file_id), "status": "analysis_failed"})


def _analysis_reports_zero_natural_windows(fine_total: int | None, coarse_total: int | None) -> bool:
    """True only when BOTH coverage fields are EXPLICITLY present and zero (phaze-by30).

    Mirrors job_runner's zero-natural-window floor. phaze-zibn's guard in analyze_file
    (services/analysis.py) only fires when >=1 natural window existed (``fine_total > 0 or
    coarse_total > 0``); it is a no-op when the duration probe itself reads 0 seconds --
    e.g. a truncated download whose readable ID3 header nonetheless yields zero-length audio
    properties. Absence of either field (older/mocked analyzers) means "unknown", not "zero",
    and must keep falling through to the normal partial-PUT path (see
    test_process_file_coverage_fields_default_none_when_absent) -- hence the ``is None``
    escape hatch below rather than treating a missing field as zero.
    """
    if fine_total is None or coarse_total is None:
        return False
    return (fine_total or 0) == 0 and (coarse_total or 0) == 0


def _build_analysis_write_payload(analysis: object) -> AnalysisWritePayload:
    """Build the wire payload from the ``analyze_file`` result dict (D-26, CR-01).

    ``mood`` is rebuilt from ``analysis["features"]``; ``style`` is a ranked
    duration-weighted score array from coarse windows, with the top-level genre
    features used only when those windows are missing (phaze-z66hq). The separate
    ``dominant_style`` preserves ``analyze_file``'s aggregate category;
    ``windows`` is built from the plain per-window dicts -- NO ORM/database import (D-25 import
    boundary; tests/shared/core/test_task_split.py). ``exclude_unset`` on the resulting model
    preserves partial-PUT semantics for absent keys.
    """
    # Keep the guards: this is a subprocess JSON boundary, so a successfully decoded but
    # non-object value still represents a completed analysis run. Preserve it as an empty
    # partial PUT instead of raising AttributeError and causing the expensive work to retry.
    result = analysis if isinstance(analysis, dict) else {}
    features = result.get("features", {})
    mood_dict = _features_to_mood_dict(features) if isinstance(features, dict) else None
    raw_windows = result.get("windows", [])
    windows = [AnalysisWindowPayload(**w) for w in raw_windows]
    style_rows = aggregate_style_scores(raw_windows)
    if not style_rows and isinstance(features, dict):
        fallback = _features_to_style_dict(features) or {}
        style_rows = [{"name": name, "score": score} for name, score in sorted(fallback.items(), key=lambda item: (-item[1], item[0]))]
    style_scores = [StyleScore(**row) for row in style_rows] if style_rows else None
    dominant_style = result.get("style")
    return AnalysisWritePayload(
        bpm=result.get("bpm"),
        musical_key=result.get("musical_key"),
        mood=mood_dict,
        style=style_scores,
        dominant_style=dominant_style if isinstance(dominant_style, str) else None,
        danceability=result.get("danceability"),
        energy=result.get("energy"),
        fine_windows_analyzed=result.get("fine_windows_analyzed"),
        fine_windows_total=result.get("fine_windows_total"),
        coarse_windows_analyzed=result.get("coarse_windows_analyzed"),
        coarse_windows_total=result.get("coarse_windows_total"),
        windows=windows,
        **grid_payload_fields(result),
        **embedding_payload_fields(result),
        **decodable_duration_payload_fields(result),
    )


def _job_should_preserve_scratch_on_cancel(job: Any) -> bool:
    """True when a CANCELLED job is genuinely coming back for a SAQ retry (phaze-2cqx).

    SAQ cancellation (job-net timeout OR -- the routine case, since the agent worker is
    started without shutdown_grace_period_s and saq defaults that to a ZERO-second grace --
    every worker shutdown/restart) raises CancelledError, a BaseException the generic
    ``except Exception`` handler never sees. A job already ``ABORTING`` (Worker.abort()) is
    terminal with no retry, so only a retryable, non-aborting job should keep its pushed
    scratch copy alive for the retry to re-verify and analyze (CR-01); otherwise cleanup
    deletes the copy out from under a retry it turns out is not coming, or leaks scratch disk
    for one that will never use it (T-50-scratch-dos).
    """
    return job is not None and job.retryable and job.status is not Status.ABORTING


def _job_is_terminal_attempt(job: Any) -> bool:
    """True when this is the LAST SAQ attempt for the job (phaze-ys4d, WR-01).

    Report the terminal failure ONLY on the terminal attempt, so SAQ has already exhausted
    retries and the durable failure marker reflects a real, final outcome rather than one
    more re-run in flight. A retryable attempt must NOT report here -- it also keeps the
    pushed scratch copy (CR-01): the push_file task is not re-run, so a deleted copy can
    never be recovered for the in-place retry.
    """
    return job is not None and not job.retryable


def _cleanup_process_file_scratch(payload: ProcessFilePayload, *, cleanup_scratch: bool, extracted_audio_path: str | None) -> None:
    """Remove ``process_file``'s scratch files on the way out.

    CLOUDPIPE-04: bound scratch-dir disk to the in-flight set -- delete the pushed scratch
    copy on every TERMINAL exit path (success, timeout, crash, mismatch early-return,
    non-retryable failure); ``missing_ok`` absorbs the mismatch branch's explicit unlink and
    any local-file (no-scratch) job. A retryable failure leaves ``cleanup_scratch`` False so
    the copy survives for the retry (T-50-scratch-dos still holds: a terminal failure always
    reclaims the disk).

    phaze-3ea41: the video-audio extraction scratch file, if one was produced, is removed on
    EVERY exit path regardless of ``cleanup_scratch`` -- success, timeout, crash,
    no-audio-track, or a retryable failure (unlike the pushed scratch copy above,
    re-extracting from the still-present source is a cheap local operation, so there is no
    retry case worth preserving it for).
    """
    if payload.scratch_path and cleanup_scratch:
        Path(payload.scratch_path).unlink(missing_ok=True)
    if extracted_audio_path is not None:
        Path(extracted_audio_path).unlink(missing_ok=True)


async def _analyze_and_publish(
    api: PhazeAgentClient,
    cfg: AgentSettings,
    ctx: dict[str, Any],
    payload: ProcessFilePayload,
    read_path: str,
    scratch_state: dict[str, str | None],
) -> dict[str, Any]:
    """The analyze -> validate -> PUT sequence, i.e. everything ``process_file``'s try block guards.

    The happy path only. Every exception it raises -- ``CancelledError`` included -- propagates to
    ``process_file``, which owns the retry classification, the ``cleanup_scratch`` decision and the
    terminal-failure ack.
    """
    # ``None`` means the bytes are trusted (or there is no pushed copy) and analysis proceeds.
    early_return = await _verify_scratch_integrity(api, payload)
    if early_return is not None:
        return early_return

    outcome = await _extract_and_analyze(api, cfg, ctx, payload, read_path, scratch_state)
    if outcome.terminal_response is not None:
        return outcome.terminal_response
    analysis = outcome.analysis

    # phaze-by30: see _analysis_reports_zero_natural_windows's docstring. That leaves
    # analyze_file free to return a false "success" (windows=[], all-None aggregates) which
    # the completion PUT below would otherwise stamp as ``analysis_completed_at`` forever.
    fine_total = analysis.get("fine_windows_total") if isinstance(analysis, dict) else None
    coarse_total = analysis.get("coarse_windows_total") if isinstance(analysis, dict) else None
    if _analysis_reports_zero_natural_windows(fine_total, coarse_total):
        await _report_terminal_failure(
            api,
            payload.file_id,
            AnalysisFailurePayload(reason="crashed", error="zero natural analysis windows (undecodable or zero-length audio)"),
            ctx.get("job"),
        )
        return {"file_id": str(payload.file_id), "status": "analysis_failed"}

    # D-26 idempotent upsert; exclude_unset keeps partial-PUT semantics (CR-01).
    await api.put_analysis(payload.file_id, _build_analysis_write_payload(analysis))
    return {"file_id": str(payload.file_id), "status": "analyzed"}


async def process_file(ctx: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Run essentia analysis on a local file and post results via HTTP."""
    payload = ProcessFilePayload.model_validate(kwargs)

    # Skip only non-analyzable types (companion/unknown); see _ANALYZABLE_FILE_TYPES for why it must
    # match the pending set. Only music/video is enqueued, so for the real enqueue set this is a no-op.
    if payload.file_type not in _ANALYZABLE_FILE_TYPES:
        return {"file_id": str(payload.file_id), "status": "skipped", "reason": "not_analyzable"}

    api: PhazeAgentClient = ctx["api_client"]

    # CPU-bound analysis in a killable child process. The child is bounded by SILENCE, not by
    # elapsed time (phaze-w55w1): the driver kills it only after analysis_stall_timeout_sec with no
    # reported progress, so an exhaustive multi-hour analysis runs to completion
    # (``docs/design/0007-windowed-analysis.md`` §7). Never add a wall-clock bound. There is no
    # window cap: every file gets every window.
    cfg = _agent_settings()

    # A pinned scratch_path means the agent reads (and cleans) that pushed copy instead of
    # original_path (D-11); ``scratch_path is not None`` is itself the compute-read signal. Only the
    # media-mount `original_path` can hit a stored-NFC vs on-disk-NFD mismatch, so only it goes
    # through the resolver (phaze-9pg11). Not offloaded to a thread: the fast path is one
    # `Path.exists()` and the fallback one parent `iterdir()`, like tag_write's and cue_write's checks.
    read_path = payload.scratch_path or resolve_media_path(payload.original_path)
    # CLOUDPIPE-04 / CR-01: the scratch copy is deleted in the ``finally`` ONLY on a TERMINAL
    # outcome (success, sha256 mismatch, inner-timeout/crash, or a non-retryable failure). On a
    # RETRYABLE re-raise this flips to False so the copy SURVIVES for the in-place SAQ retry to
    # re-verify and analyze -- otherwise the retry hits a missing scratch file, raises an uncaught
    # FileNotFoundError, and strands the file in PUSHED forever (permanently jamming the bounded
    # cloud window). Default True: every terminal path cleans up.
    cleanup_scratch = True
    # The extraction scratch file is ALWAYS deleted in the ``finally``, retry or not: re-extracting
    # from the still-present source is cheap and local (unlike re-pushing ``scratch_path``), and
    # this bounds extraction scratch disk to one file's audio track (phaze-3ea41).
    #
    # It holds ``AudioSource.cleanup_path`` and NOTHING ELSE (phaze-l832u): it stays None when
    # extraction was skipped, because the ``finally`` unlinks it unconditionally and on the local
    # lane ``read_path`` is the operator's archive original. _extract_and_analyze writes it the
    # moment a scratch file exists, so the ``finally`` removes it however the try block exits.
    scratch_state: dict[str, str | None] = {"extracted_audio_path": None}
    try:
        return await _analyze_and_publish(api, cfg, ctx, payload, read_path, scratch_state)
    except asyncio.CancelledError:
        # See _job_should_preserve_scratch_on_cancel's docstring (phaze-2cqx). ``ctx["job"]`` is
        # always present under a real worker; absent only in a bare test ctx, where the
        # default-True cleanup is correct (nothing will retry it).
        if _job_should_preserve_scratch_on_cancel(ctx.get("job")):
            cleanup_scratch = False
        raise
    except Exception as exc:
        # Generic / possibly-transient error from the analysis pool OR the put_analysis callback
        # (the latter sits outside the inner pool try, so a put_analysis 5xx lands here too).
        # See _job_is_terminal_attempt's docstring (phaze-ys4d).
        if _job_is_terminal_attempt(ctx.get("job")):
            # An unguarded ack POST failure (E2) would propagate INSTEAD of the bare `raise` below,
            # so SAQ's recorded traceback leads with the ack's own error rather than the real
            # analysis failure (exc, E1) this handler exists to report. _report_terminal_failure
            # already swallows + logs E2.
            await _report_terminal_failure(
                api,
                payload.file_id,
                AnalysisFailurePayload(reason="error", error=str(exc)[:_ERROR_DETAIL_MAX]),
                ctx.get("job"),
            )
        else:
            # Retryable: do NOT delete the pushed scratch copy -- the in-place SAQ retry needs it
            # (CR-01). The push_file task is NOT re-run, so a deleted copy can never be recovered.
            cleanup_scratch = False
        raise
    finally:
        # See _cleanup_process_file_scratch's docstring for what gets removed and why.
        _cleanup_process_file_scratch(payload, cleanup_scratch=cleanup_scratch, extracted_audio_path=scratch_state["extracted_audio_path"])
