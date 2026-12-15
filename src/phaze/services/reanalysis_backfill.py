"""Re-enqueue analyses whose recorded windows do not cover the whole file (phaze-kj8dl).

Deployment ordering belongs to ``docs/runbook.md`` under "One-time exhaustive-analysis re-enqueue
backfill". The governing exhaustive-analysis and heartbeat-liveness decisions are in
``docs/design/0007-windowed-analysis.md``.

Selection uses only ``*_windows_analyzed < *_windows_total``; the retired ``sampled`` column must
never be queried. SQL's three-valued comparisons intentionally exclude rows with all four window
columns NULL, while a partially populated row remains eligible when its populated tier is
incomplete. Applied/moved files are also excluded and counted because ``original_path`` is no
longer analyzable after apply.

Routing retains the live duration threshold and force-local control. Both producers here compare the
decodable length where a decode has measured one, else ``metadata.duration`` (phaze-d164i). Active cloud jobs are skipped,
long files use the shared awaiting-cloud writer, and local files pass through the standard
ownership-affinity enqueue funnel. Deterministic job keys make reruns idempotent; enqueue and
collision-classification failures are contained per file, and ``on_outcome`` reports each result as
it happens. All selected local files are enqueued immediately; lane concurrency caps bound the
drain rate.

REANALYZE-COMPLETED (phaze-8zf3w) -- the second producer in this module, ``phaze backfill
reanalyze-completed``, lives in the section at the end of the file.

Re-enqueue analyses that already finished, for the one archive re-analysis (phaze-8zf3w, phaze-dqwcv).

Nothing else in phaze re-enqueues an analysis that COMPLETED: ``reenqueue-incomplete-analyses``
(:mod:`phaze.services.reanalysis_backfill`) selects only incomplete coverage, the Retry buttons only
failed files, and Run Analysis only files with no analysis. The server side was already ready: the
analysis PUT replaces windows, sub-windows, the beat grid and embeddings as a set, and a failed re-run
never downgrades a completed row (phaze-ts1d).

SELECTION, given an explicit ``cutoff`` (the run's start). Both buckets: the file is present
(``missing_at IS NULL``), of an analyzable type (music + video), not applied (no executed proposal, so
``original_path`` still names it), and analyze is not force-skipped.

- **Bucket A**: ``analysis_completed_at < cutoff`` and no ``analysis_embedding`` row -- analysed by a
  build that stored no embeddings, sub-windows or beat grid.
- **Bucket B**: ``failed_at < cutoff`` and the ``error_message`` is the child-died class ("... without
  a result", ``services/analysis_exec.py``). The ~1,417 other failures are out of scope.
- **Bucket C** (phaze-zy3jk, ``--stale-beat-grid``, selected INSTEAD of A and B): ``analysis_completed_at <
  cutoff`` and an ``analysis_embedding`` row EXISTS -- analysed by a build that stored embeddings but
  predates the beat-grid fixes of 2026.12.3 (#838, #840, #839). Bucket A is exactly its complement among
  completed analyses, so A and C never overlap and together cover every analysis completed before the
  cutoff. ``analysis`` carries no analyzer-version stamp, so "produced before 2026.12.3" can only be read
  from ``analysis_completed_at`` against the deploy time, which is why this selector takes the same
  explicit ``--cutoff``. ``--cancel`` releases a bucket C hold through ``cloud_job.reanalysis`` (migration 102): a
  hold over an older embedded analysis cannot be told from another writer's by shape, so the producer marks its
  own, and an unmarked one is left alone. The operator approved 2026.12.0-2026.12.2 only, so bucket C is bounded below by
  ``--since`` (default :data:`STALE_BEAT_GRID_DEFAULT_SINCE`, the 2026.12.0 deploy date); earlier embedded
  files are not selected unless the operator widens it. A file the phaze-dqwcv run re-analysed has ``analysis_completed_at >= cutoff``
  and is never picked; a file it (or this selector) has queued reads ``live_job`` / ``in_cloud_pipeline``.

The cutoff is what makes a re-run converge instead of loop: a file re-analysed after the cutoff has
``analysis_completed_at >= cutoff`` (or, if it failed again, ``failed_at >= cutoff``) and is not picked
again, even when it legitimately stores no embedding (a file with no coarse window stores none).

ROUTING is the existing per-file threshold routing (operator decision 2026-11-30 on phaze-dqwcv,
selected label "Split at 35 min, FIFO on vox"): the live ``cloud_route_threshold_sec`` with the
force-local fold, exactly as ``reenqueue-incomplete-analyses`` applies it.

- A file with a LIVE ``cloud_job`` (awaiting or in flight) or a LIVE ``process_file`` key
  (``queued``/``active`` in ``saq_jobs``) is skipped and counted (``in_cloud_pipeline`` /
  ``live_job``). A terminal (``succeeded``/``failed``) ``cloud_job`` row is not live.
- At or above the threshold: held for the cloud drain as a new chain
  (:func:`~phaze.services.reanalysis_backfill.hold_for_reanalysis`), which then offers it in the rest
  band, FIFO by ``files.created_at`` -- never CUE-first, since it already has analysis windows (phaze-5y7fg).
- Under the threshold, or with no duration: enqueued on the OWNING file server's analyze lane with
  ``reanalysis=True``, which queues it below every first-pass job of that lane
  (``tasks/_shared/stage_control.REANALYSIS_PRIORITY_OFFSET``).

IDEMPOTENT and re-runnable with the same cutoff: SAQ's deterministic key collapses a re-enqueue of a
live job to a no-op, a held file reads ``in_cloud_pipeline``, and a job lost to a restart is picked up
both by ``recover_orphaned_work`` (attempt-relative: an old completion does not satisfy a newer, lost
obligation) and by simply running this command again.

Bucket B is not cleared before routing: its ``failed_at`` / ``error_message`` stay visible until the
re-run succeeds (``put_analysis`` clears them) or fails again (``report_analysis_failed`` re-stamps
them, after the cutoff). This is the implementer's decision, not the operator's; the bulk Retry button
clears first because its files have nothing else to show.

CANCEL (phaze-3wvoz, ``reanalyze-completed --cancel``) aborts a run without touching first-pass work. It
removes, and only these: queued ``process_file`` jobs whose ``Job.meta`` carries the re-analysis mark, with
their ledger rows; marked ledger rows whose job is already lost (else ``recover_orphaned_work`` would
re-drive them after the abort); and ``awaiting`` cloud rows that satisfy a bucket's predicate with the
row's ``created_at`` as the cutoff, i.e. holds over an OLDER terminal analysis
(:func:`~phaze.services.stage_status.reanalysis_hold_clause`, narrowed to buckets A and B). A hold that
``reenqueue-incomplete-analyses`` wrote over a file that also fits a bucket has the same row shape and is
released with them. Running work is never interrupted: active jobs and in-flight cloud chains
are counted and left. Either can come back as queued or held (a SAQ retry, a cloud spill), so cancel is
safe to repeat. A job lost before the ledger carried the mark cannot be told from a first pass and is left.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
import uuid

from sqlalchemy import and_, delete, exists, func, or_, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
import structlog

from phaze.config import get_settings
from phaze.enums.stage import Stage
from phaze.models.analysis import AnalysisEmbedding, AnalysisResult
from phaze.models.cloud_job import CloudJob, CloudJobStatus
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.runtime_config import current as current_runtime_config
from phaze.services.analysis_attempt import try_lock_analysis_attempt
from phaze.services.analysis_enqueue import classify_process_file_collision, enqueue_process_file, process_file_job_key
from phaze.services.backends import hold_awaiting_cloud
from phaze.services.enqueue_router import NoActiveAgentError, resolve_queues_for_owned_files
from phaze.services.pipeline import _ACTIVE_CLOUD_STATUSES  # T-82-A1 double-dispatch guard, reused verbatim
from phaze.services.pipeline.common import DECODABLE_OR_ESTIMATED_DURATION, MUSIC_VIDEO_TYPES
from phaze.services.route_control import get_route_control
from phaze.services.stage_status import applied_clause, live_job_clause, skipped_clause
from phaze.tasks._shared.stage_control import REANALYSIS_META_KEY
from phaze.tasks.release_awaiting_cloud import _STAGE_CLOUD_WINDOW_ADVISORY_LOCK_KEY
from phaze.telemetry.pipeline import record_transition


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import InstrumentedAttribute
    from sqlalchemy.sql.elements import ColumnElement

    from phaze.config import ControlSettings


logger = structlog.get_logger(__name__)


_INCOMPLETE_COVERAGE_CLAUSE = or_(
    AnalysisResult.fine_windows_analyzed < AnalysisResult.fine_windows_total,
    AnalysisResult.coarse_windows_analyzed < AnalysisResult.coarse_windows_total,
)
"""``analyzed < total`` in either tier -- zero references to the dropped ``sampled`` column.

A superset predicate by design (migration 060's docstring): it also matches a row where
individual windows failed to decode, not only a deliberately-strided one. For a one-time
re-enqueue that over-selection is desirable -- a partially-failed file is worth re-analyzing too.
NULL columns compare UNKNOWN and are excluded by the surrounding ``WHERE``, which is exactly the
skip decision recorded in the module docstring above.
"""


async def select_incomplete_analyses(session: AsyncSession) -> list[tuple[FileRecord, float | None]]:
    """Return ``(FileRecord, duration)`` for every file whose ``AnalysisResult`` did not cover it.

    Selection is windows-columns only (:data:`_INCOMPLETE_COVERAGE_CLAUSE`) -- see the module
    docstring for why ``sampled`` is never read and why NULL-columns rows are correctly excluded
    without an explicit NULL check -- AND ``~applied_clause()``, excluding every file whose rename
    has already been executed (the already-executed/moved decision, module docstring). Duration is
    :data:`~phaze.services.pipeline.common.DECODABLE_OR_ESTIMATED_DURATION` over the LEFT OUTER JOINed
    metadata (``None`` when neither length is known),
    captured here (not read later) for the same reason ``get_discovered_files_with_duration`` does:
    ``FileRecord.file_metadata`` is ``lazy="noload"``. Ordered by file id for a deterministic,
    auditable run.
    """
    stmt = (
        select(FileRecord, DECODABLE_OR_ESTIMATED_DURATION)
        .join(AnalysisResult, AnalysisResult.file_id == FileRecord.id)
        .outerjoin(FileMetadata, FileMetadata.file_id == FileRecord.id)
        .where(_INCOMPLETE_COVERAGE_CLAUSE, ~applied_clause())
        .order_by(FileRecord.id)
    )
    result = await session.execute(stmt)
    return [(record, duration) for record, duration in result.all()]


async def count_null_windows_columns_rows(session: AsyncSession) -> int:
    """Count ``analysis`` rows whose windows columns are all NULL (legacy rows predating window counters).

    Diagnostic only -- see the module docstring's NULL-windows-columns decision. These rows are
    deliberately never selected by :func:`select_incomplete_analyses`; this count lets the
    operator see, before running the enqueue, how many rows that skip decision applies to.
    """
    stmt = (
        select(func.count())
        .select_from(AnalysisResult)
        .where(
            AnalysisResult.fine_windows_analyzed.is_(None),
            AnalysisResult.fine_windows_total.is_(None),
            AnalysisResult.coarse_windows_analyzed.is_(None),
            AnalysisResult.coarse_windows_total.is_(None),
        )
    )
    return (await session.scalar(stmt)) or 0


async def count_applied_incomplete_analyses_rows(session: AsyncSession) -> int:
    """Count incomplete-coverage rows whose file has ALREADY been applied/moved.

    Diagnostic only -- see the module docstring's already-executed/moved decision. These rows are
    deliberately excluded by :func:`select_incomplete_analyses` (``~applied_clause()``); this count
    lets the operator see, before running the enqueue, how many rows that exclusion applies to.
    """
    stmt = (
        select(func.count())
        .select_from(AnalysisResult)
        .join(FileRecord, FileRecord.id == AnalysisResult.file_id)
        .where(_INCOMPLETE_COVERAGE_CLAUSE, applied_clause())
    )
    return (await session.scalar(stmt)) or 0


_TERMINAL_CLOUD_STATUSES: tuple[str, ...] = (CloudJobStatus.SUCCEEDED.value, CloudJobStatus.FAILED.value)
"""``cloud_job`` statuses that END a chain: nothing is running on a compute lane for the file."""


async def hold_for_reanalysis(session: AsyncSession, file: FileRecord, *, mark: bool = False) -> None:
    """Hold an already-analyzed file for the cloud drain as a NEW chain (phaze-8zf3w). NEVER commits.

    Deletes a surviving terminal (``succeeded``/``failed``) ``cloud_job`` row first, then writes the hold
    through the single writer, :func:`~phaze.services.backends.hold_awaiting_cloud`. The delete is what
    makes the hold a fresh row whose ``created_at`` is NOW: both the drain's
    :func:`~phaze.services.stage_status.hold_superseded_clause` and reconcile's
    ``observe_analysis_completed`` treat a terminal analysis OLDER than ``created_at`` as the past, not
    as this chain's result. An upsert over the old row would keep the old ``created_at`` and the file's
    previous analysis would still read as this chain's outcome. Deleting a terminal row loses nothing the
    hold needs: ``routers/agent_analysis``'s D-14 reaper deletes the same rows at every analyze terminal,
    and a spent cloud budget lives in the durable ``cloud_budget`` ledger, not on the row.

    ``mark=True`` (``reanalyze-completed`` only, phaze-zy3jk) stamps ``cloud_job.reanalysis`` so ``--cancel`` can
    tell this producer's hold from another writer's.

    The caller must already have excluded files with a LIVE cloud job (awaiting or in flight); a live row
    is never touched here (the delete is status-scoped), and ``hold_awaiting_cloud`` would only re-stamp it.
    """
    await session.execute(delete(CloudJob).where(CloudJob.file_id == file.id, CloudJob.status.in_(_TERMINAL_CLOUD_STATUSES)))
    await hold_awaiting_cloud(session, file, reanalysis=mark)


@dataclass(frozen=True)
class ReanalysisOutcome:
    """One selected file's routing outcome, for the operator's per-file audit line."""

    file_id: uuid.UUID
    original_path: str
    outcome: str
    """One of:

    - ``"queued"`` -- a fresh ``process_file`` job was enqueued.
    - ``"in_flight"`` -- the deterministic key is already held by a live job (a prior run, or a
      concurrent trigger); no new job was enqueued.
    - ``"blocked"`` -- the deterministic key is held by a DEAD job (aborting/failed/stuck); see
      ``docs/runbook.md``'s outcomes section for remediation.
    - ``"unknown"`` -- the deterministic key collided but the diagnostic collision-classification
      probe itself failed (phaze-p2qvv containment); the file was NOT enqueued, but whether it is
      genuinely in-flight or blocked could not be determined this run.
    - ``"enqueue_error"`` -- the enqueue call itself raised (phaze-4ter containment); unknown
      whether a job now exists for this file.
    - ``"no_active_agent"`` -- the file's owning fileserver agent is offline; never rerouted.
    - ``"awaiting_cloud"`` -- the file is long enough to route to cloud analysis and was HELD
      (``cloud_job.status='awaiting'``) for the bounded drain, never enqueued locally
      (CLOUDROUTE-02 / T-49-03).
    - ``"in_cloud_pipeline"`` -- the file already carries an ACTIVE ``cloud_job`` (the T-82-A1
      double-dispatch guard); skipped without being routed again.
    - ``"vanished"`` -- the file was concurrently deleted while this run was holding it for cloud
      routing (an ``IntegrityError`` on the hold, mirroring
      ``routers/pipeline.py::_route_discovered_by_duration``'s own guard).
    - ``"live_job"`` -- (``reanalyze-completed`` only, phaze-8zf3w) a LIVE ``process_file`` job
      (``queued``/``active``) already holds the file's deterministic key; skipped, never held or
      re-enqueued.
    """

    bucket: str | None = None
    """``reanalyze-completed`` only (phaze-8zf3w): ``"A"`` (completed before the cutoff with no
    embedding) or ``"B"`` (failed before the cutoff, child died without a result) or ``"C"`` (phaze-zy3jk: completed before
    the cutoff with an embedding, a stale beat grid). ``None`` for
    ``reenqueue-incomplete-analyses``."""


_PRODUCTIVE_OUTCOMES: frozenset[str] = frozenset({"queued", "in_flight", "awaiting_cloud", "in_cloud_pipeline", "live_job"})
"""Outcomes that represent genuine progress (or "already being handled") -- see :func:`compute_exit_code`."""


def compute_exit_code(outcomes: Sequence[ReanalysisOutcome]) -> int:
    """Return the CLI's process exit code for one run (finding #7).

    - ``0`` -- either genuinely nothing to do (``outcomes`` empty -- :func:`enqueue_incomplete_reanalysis`
      returns ``[]`` exactly when :func:`select_incomplete_analyses` found no candidate, which is a
      success, not a failure) OR at least one outcome represents real progress
      (:data:`_PRODUCTIVE_OUTCOMES`: a fresh enqueue, an already-in-flight job from a prior run, a
      file newly held for the cloud drain, or a file already being handled by the cloud pipeline).
    - ``1`` -- candidates existed but NONE of them could be productively routed (every outcome was
      ``blocked``/``unknown``/``enqueue_error``/``no_active_agent``/``vanished``) -- e.g. every owning
      agent was offline. Worth an operator's attention, unlike "nothing to do".
    """
    if not outcomes:
        return 0
    return 0 if any(o.outcome in _PRODUCTIVE_OUTCOMES for o in outcomes) else 1


def _split_cloud_pipeline_candidates(
    candidates: list[tuple[FileRecord, float | None]],
    active_cloud_ids: set[uuid.UUID],
    record: Callable[[ReanalysisOutcome], None],
) -> list[tuple[FileRecord, float | None]]:
    """Split off every candidate already carrying an ACTIVE ``cloud_job`` (T-82-A1 double-dispatch
    guard, module docstring). Each is reported ``"in_cloud_pipeline"`` via ``record`` and routed no
    further; everything else is returned for the caller to route.
    """
    routable: list[tuple[FileRecord, float | None]] = []
    for f, duration in candidates:
        if f.id in active_cloud_ids:
            record(ReanalysisOutcome(f.id, f.original_path, "in_cloud_pipeline"))
            continue
        routable.append((f, duration))
    return routable


def _split_by_duration_threshold(
    routable: list[tuple[FileRecord, float | None]],
    *,
    cloud_enabled: bool,
    threshold: int,
) -> tuple[list[FileRecord], list[FileRecord]]:
    """Apply the SAME duration-threshold decision ``_route_discovered_by_duration`` does (module
    docstring, "CLOUD ROUTING"): ``(long_candidates, local_candidates)``.
    """
    long_candidates: list[FileRecord] = []
    local_candidates: list[FileRecord] = []
    for f, duration in routable:
        is_long = cloud_enabled and duration is not None and duration >= threshold
        (long_candidates if is_long else local_candidates).append(f)
    return long_candidates, local_candidates


async def _hold_long_candidates_for_cloud(
    session: AsyncSession,
    long_candidates: list[FileRecord],
    record: Callable[[ReanalysisOutcome], None],
    buckets: dict[uuid.UUID, str] | None = None,
    *,
    mark: bool = False,
) -> None:
    """Hold every long candidate for the bounded cloud drain via :func:`hold_for_reanalysis`, then
    commit once (module docstring, "CLOUD ROUTING" -- mirrors ``_route_discovered_by_duration``'s
    own commit placement). A concurrent delete during the hold is reported ``"vanished"``, mirroring
    that helper's own ``IntegrityError`` guard.

    phaze-8zf3w: every file reaching here already HAS an analysis row, so the hold must be a new chain
    (:func:`hold_for_reanalysis`); before that bead these holds were never drained at all, because the
    drain's candidacy excluded any file with a terminal analysis.
    """
    buckets = buckets or {}
    held = 0
    for f in long_candidates:
        try:
            async with session.begin_nested():
                await hold_for_reanalysis(session, f, mark=mark)
        except IntegrityError:
            logger.info("reanalysis hold: file deleted before hold could commit; skipping", file_id=str(f.id))
            record(ReanalysisOutcome(f.id, f.original_path, "vanished", bucket=buckets.get(f.id)))
            continue
        held += 1
        record(ReanalysisOutcome(f.id, f.original_path, "awaiting_cloud", bucket=buckets.get(f.id)))
    if held:
        # Commit the AWAITING_CLOUD holds BEFORE the local enqueues (mirrors
        # _route_discovered_by_duration: get_session-style callers never auto-commit).
        await session.commit()


async def _enqueue_local_candidates(
    routed_groups: Sequence[tuple[Any, list[FileRecord]]],
    skipped: Sequence[FileRecord],
    models_path: Any,
    record: Callable[[ReanalysisOutcome], None],
    *,
    reanalysis: bool = False,
    buckets: dict[uuid.UUID, str] | None = None,
) -> None:
    """Enqueue every short/null-duration candidate through the standard per-agent-routed funnel
    (module docstring, "ENQUEUE"). Both the enqueue call (phaze-4ter) and the collision-
    classification probe (phaze-p2qvv) are individually contained so one file's failure cannot
    abort the rest of the run.

    ``reanalysis=True`` (phaze-8zf3w, ``reanalyze-completed``) queues each job below every first-pass
    job of the lane (:func:`~phaze.services.analysis_enqueue.enqueue_process_file`'s ``reanalysis``).
    ``reenqueue-incomplete-analyses`` keeps its original, first-pass priority.
    """
    buckets = buckets or {}

    def _out(f: FileRecord, outcome: str) -> ReanalysisOutcome:
        return ReanalysisOutcome(f.id, f.original_path, outcome, bucket=buckets.get(f.id))

    for f in skipped:
        record(_out(f, "no_active_agent"))

    for routed, group in routed_groups:
        agent_id = cast("str", routed.agent_id)
        for f in group:
            try:
                job = await enqueue_process_file(routed.queue, f, agent_id, models_path, reanalysis=reanalysis)
            except Exception:
                # phaze-4ter containment: a transient broker/pool error at file N must not abort
                # every remaining file in this run.
                logger.exception("enqueue_incomplete_reanalysis: failed to enqueue process_file job", file_id=str(f.id))
                record(_out(f, "enqueue_error"))
                continue
            if job is not None:
                record(_out(f, "queued"))
                continue
            try:
                collision = classify_process_file_collision(await routed.queue.job(process_file_job_key(f.id)))
            except Exception:
                # phaze-p2qvv containment: the diagnostic probe is a SECOND await against the
                # broker and can independently raise; its failure must degrade to "unknown" for
                # this one file, never abort the run.
                logger.warning(
                    "enqueue_incomplete_reanalysis: collision-classification probe failed -- outcome unknown, enqueue outcome unaffected",
                    file_id=str(f.id),
                    key=process_file_job_key(f.id),
                )
                record(_out(f, "unknown"))
                continue
            record(_out(f, collision))


async def enqueue_incomplete_reanalysis(
    session: AsyncSession,
    app_state: Any,
    *,
    on_outcome: Callable[[ReanalysisOutcome], None] | None = None,
) -> list[ReanalysisOutcome]:
    """Select every incomplete-coverage, non-applied file and route it: hold long, enqueue short.

    ``app_state`` needs only a ``task_router`` attribute (an ``AgentTaskRouter`` or test double) --
    ``process_file`` is an agent task (``enqueue_router.AGENT_TASKS``), never a controller task, so
    ``app_state.controller_queue`` is never read on this path.

    ``on_outcome``, when given, is called with each :class:`ReanalysisOutcome` AS IT IS PRODUCED
    (before this coroutine returns) so a caller can print an incremental, crash-durable audit trail
    (module docstring, "individually contained"). The full list is always returned too.

    Routing, per selected ``(file, duration)`` pair, in order:

    1. A file already carrying an ACTIVE ``cloud_job`` (module docstring, "T-82-A1 double-dispatch
       guard") is reported ``"in_cloud_pipeline"`` and routed no further.
    2. Otherwise, the SAME duration-threshold decision ``routers/pipeline.py::
       _route_discovered_by_duration`` applies (module docstring, "CLOUD ROUTING"): long enough
       (with cloud enabled and not force-localed) -> HELD via ``services.backends.hold_awaiting_cloud``
       and reported ``"awaiting_cloud"``; a concurrent delete during the hold is reported
       ``"vanished"`` (mirrors that helper's own ``IntegrityError`` guard). Held rows are committed
       once, after the whole long-candidate loop (mirrors the same helper's commit placement).
    3. Short/null-duration files are grouped by owning agent via ``resolve_queues_for_owned_files``
       (phaze-c9w9 ownership affinity -- never rerouted to a different agent's mount). A file whose
       owner is offline is reported ``"no_active_agent"`` (never rerouted); if NO owner is live at
       all for the remaining short/null set, every one of them is reported ``"no_active_agent"``.
       Otherwise each file is enqueued individually via
       :func:`~phaze.services.analysis_enqueue.enqueue_process_file`, with BOTH the enqueue call and
       the collision-classification probe individually contained (module docstring, "ENQUEUE"): a
       fresh job is ``"queued"``; a deterministic-key collision is classified ``"in_flight"`` or
       ``"blocked"`` via :func:`~phaze.services.analysis_enqueue.classify_process_file_collision`; an
       enqueue-call failure is ``"enqueue_error"``; a probe failure is ``"unknown"``.

    Idempotent by construction: SAQ's deterministic-key dedup makes a repeat enqueue of a still-live
    file a clean no-op (tallied ``"in_flight"``), holding an already-held file is a plain re-stamp
    (``hold_awaiting_cloud``'s upsert), and the selection query always re-derives from the current
    ``analysis``/``proposals``/``cloud_job`` rows, so a re-run only ever touches files still
    genuinely incomplete, unmoved, and not already being handled elsewhere.
    """
    candidates = await select_incomplete_analyses(session)
    if not candidates:
        return []

    outcomes: list[ReanalysisOutcome] = []

    def _record(outcome: ReanalysisOutcome) -> None:
        outcomes.append(outcome)
        if on_outcome is not None:
            on_outcome(outcome)

    file_ids = [f.id for f, _ in candidates]
    active_cloud_ids: set[uuid.UUID] = set(
        (await session.scalars(select(CloudJob.file_id).where(CloudJob.file_id.in_(file_ids), CloudJob.status.in_(_ACTIVE_CLOUD_STATUSES)))).all()
    )

    routable = _split_cloud_pipeline_candidates(candidates, active_cloud_ids, _record)
    if not routable:
        return outcomes

    settings = cast("ControlSettings", get_settings())
    # BEUI-02/D-08 fold, same as every other duration-router caller: effective
    # cloud_enabled is "registry cloud_enabled AND NOT force_local".
    cloud_enabled = settings.cloud_enabled and not await get_route_control(session)
    threshold = current_runtime_config().cloud_route_threshold_sec

    long_candidates, local_candidates = _split_by_duration_threshold(routable, cloud_enabled=cloud_enabled, threshold=threshold)

    await _hold_long_candidates_for_cloud(session, long_candidates, _record)

    if not local_candidates:
        return outcomes

    try:
        routed_groups, skipped = await resolve_queues_for_owned_files("process_file", app_state, session, local_candidates)
    except NoActiveAgentError:
        for f in local_candidates:
            _record(ReanalysisOutcome(f.id, f.original_path, "no_active_agent"))
        return outcomes

    await _enqueue_local_candidates(routed_groups, skipped, settings.models_path, _record)
    return outcomes


# --- reanalyze-completed (phaze-8zf3w): re-enqueue analyses that already FINISHED ---------------------------


CHILD_DIED_ERROR_PATTERN = "%without a result%"
"""The bucket-B failure class: ``analysis_exec`` reports a child that died before printing a result as
``"analysis child exited <how> without a result"`` (or ``"... without a result line"``). Matched with
``ILIKE``, the same predicate phaze-dqwcv's population query (236 files on 2026-11-30) used."""

LIVE_CLOUD_STATUSES: tuple[str, ...] = (
    CloudJobStatus.AWAITING.value,
    CloudJobStatus.UPLOADING.value,
    CloudJobStatus.UPLOADED.value,
    CloudJobStatus.SUBMITTED.value,
    CloudJobStatus.RUNNING.value,
)
"""A ``cloud_job`` in one of these is live: held for the drain, or on a compute lane. ``succeeded`` and
``failed`` end a chain and are replaced by the hold (the spec's "overwrite a SUCCEEDED row")."""

ROUTE_LOCAL = "local"
ROUTE_CLOUD = "cloud"
ROUTE_LIVE_CLOUD = "in_cloud_pipeline"
ROUTE_LIVE_JOB = "live_job"
ROUTES: tuple[str, ...] = (ROUTE_LOCAL, ROUTE_CLOUD, ROUTE_LIVE_CLOUD, ROUTE_LIVE_JOB)

FIRST_RUN_BUCKETS: tuple[str, ...] = ("A", "B")
STALE_BEAT_GRID_BUCKETS: tuple[str, ...] = ("C",)
BUCKET_LABELS: dict[str, str] = {
    "A": "completed before cutoff, no embedding",
    "B": "failed before cutoff, child died",
    "C": "completed before cutoff, has embedding: beat grid predates the fixes",
}

_ID_CHUNK = 5000
"""Bound on one ``IN`` list: asyncpg refuses more than 32,767 bind parameters, and bucket A alone was
24,867 files."""


@dataclass(frozen=True)
class Candidate:
    """One selected file, its bucket, and the facts routing needs."""

    file: FileRecord
    duration: float | None
    bucket: str
    live_cloud: bool
    live_job: bool = False


@dataclass
class ReanalysisPlan:
    """The routing decision for every selected file -- what a dry run prints and a run executes."""

    routed: list[tuple[Candidate, str]] = field(default_factory=list)
    cloud_enabled: bool = False
    threshold_sec: int = 0
    stale_beat_grid: bool = False
    """True for a ``--stale-beat-grid`` run: the buckets are ``("C",)`` instead of ``("A", "B")``."""

    @property
    def buckets(self) -> tuple[str, ...]:
        return STALE_BEAT_GRID_BUCKETS if self.stale_beat_grid else FIRST_RUN_BUCKETS

    def counts(self) -> dict[str, Counter[str]]:
        """``{bucket: Counter(route -> files)}`` for this run's buckets, every route present."""
        out: dict[str, Counter[str]] = {bucket: Counter(dict.fromkeys(ROUTES, 0)) for bucket in self.buckets}
        for candidate, route in self.routed:
            out[candidate.bucket][route] += 1
        return out

    def lines(self) -> list[str]:
        """The per-bucket, per-route breakdown, one line per bucket plus a total."""
        counts = self.counts()
        rows = []
        for bucket in self.buckets:
            c = counts[bucket]
            rows.append(
                f"bucket {bucket} ({BUCKET_LABELS[bucket]}): {sum(c.values())} file(s) -- " + " ".join(f"{route}={c[route]}" for route in ROUTES)
            )
        total: Counter[str] = Counter()
        for bucket in self.buckets:
            total += counts[bucket]
        rows.append(f"total: {len(self.routed)} file(s) -- " + " ".join(f"{route}={total[route]}" for route in ROUTES))
        rows.append(f"routing: cloud_enabled={self.cloud_enabled} threshold_sec={self.threshold_sec}")
        return rows


def _bucket_a(cutoff: datetime | ColumnElement[datetime] | InstrumentedAttribute[datetime]) -> Any:
    """Completed before ``cutoff`` and no stored embedding."""
    return and_(
        AnalysisResult.analysis_completed_at < cutoff,
        ~exists(select(AnalysisEmbedding.file_id).where(AnalysisEmbedding.file_id == FileRecord.id)),
    )


STALE_BEAT_GRID_DEFAULT_SINCE = datetime(2026, 12, 2, tzinfo=UTC)
"""Default lower bound of bucket C: the 2026.12.0 deploy DATE (homelab ``docs/guides/phaze.md`` release log, which
records no time of day, so this is midnight UTC). The operator approved re-analysing files analysed on
2026.12.0-2026.12.2 (phaze-zy3jk); earlier embedded files are a separate question and need an explicit ``--since``."""


def _bucket_c(
    cutoff: datetime | ColumnElement[datetime] | InstrumentedAttribute[datetime],
    since: datetime | None = None,
) -> Any:
    """Completed in ``[since, cutoff)`` WITH a stored embedding (phaze-zy3jk): the complement of bucket A, bounded below.

    ``since=None`` is no lower bound (the cancel path, where ``cutoff`` is a hold's ``created_at``).
    """
    lower = [] if since is None else [AnalysisResult.analysis_completed_at >= since]
    return and_(
        *lower,
        AnalysisResult.analysis_completed_at < cutoff,
        exists(select(AnalysisEmbedding.file_id).where(AnalysisEmbedding.file_id == FileRecord.id)),
    )


def _bucket_b(cutoff: datetime | ColumnElement[datetime] | InstrumentedAttribute[datetime]) -> Any:
    """Failed before ``cutoff`` with the child-died class."""
    return and_(AnalysisResult.failed_at < cutoff, AnalysisResult.error_message.ilike(CHILD_DIED_ERROR_PATTERN))


async def select_reanalysis_candidates(
    session: AsyncSession,
    *,
    cutoff: datetime,
    file_ids: Sequence[uuid.UUID] | None = None,
    limit: int | None = None,
    stale_beat_grid: bool = False,
    since: datetime | None = None,
) -> list[Candidate]:
    """Return bucket A + bucket B, or with ``stale_beat_grid`` bucket C alone (module docstring), ordered by file id.

    ``file_ids`` (the CLI's repeatable ``--file-id``) restricts selection to those files -- a listed file
    outside both buckets is simply not selected. ``limit`` keeps the first ``limit`` selected files by id.
    Both apply BEFORE routing, so a sample's dry run and its run see the same files.
    """
    if cutoff.tzinfo is None:
        raise ValueError("cutoff must be timezone-aware")
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    a = _bucket_a(cutoff)
    if since is not None and since.tzinfo is None:
        raise ValueError("since must be timezone-aware")
    if since is not None and not stale_beat_grid:
        raise ValueError("since applies only to the stale-beat-grid selector")
    lower = since or STALE_BEAT_GRID_DEFAULT_SINCE
    if stale_beat_grid and lower >= cutoff:
        raise ValueError("since must be before cutoff")
    wanted = _bucket_c(cutoff, lower) if stale_beat_grid else or_(a, _bucket_b(cutoff))
    live_cloud = exists(select(CloudJob.id).where(CloudJob.file_id == FileRecord.id, CloudJob.status.in_(LIVE_CLOUD_STATUSES)))
    stmt = (
        select(FileRecord, DECODABLE_OR_ESTIMATED_DURATION, a.label("is_a"), live_cloud.label("live_cloud"))
        .join(AnalysisResult, AnalysisResult.file_id == FileRecord.id)
        .outerjoin(FileMetadata, FileMetadata.file_id == FileRecord.id)
        .where(
            FileRecord.missing_at.is_(None),
            FileRecord.file_type.in_(MUSIC_VIDEO_TYPES),
            ~applied_clause(),
            ~skipped_clause(Stage.ANALYZE),
            wanted,
        )
        .order_by(FileRecord.id)
    )
    if file_ids:
        stmt = stmt.where(FileRecord.id.in_(list(file_ids)))
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = (await session.execute(stmt)).all()
    live_jobs = await _live_process_file_ids(session, [row[0].id for row in rows])
    return [
        Candidate(
            file=record,
            duration=duration,
            bucket="C" if stale_beat_grid else ("A" if is_a else "B"),
            live_cloud=bool(cloud),
            live_job=record.id in live_jobs,
        )
        for record, duration, is_a, cloud in rows
    ]


async def _live_process_file_ids(session: AsyncSession, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
    """Return the ids among ``ids`` whose ``process_file`` key is LIVE in ``saq_jobs``.

    Reads the broker through the shared :func:`~phaze.services.stage_status.live_job_clause` (one
    spelling of the key and of "live"). Unlike ``get_live_job_keys`` this does NOT degrade to "nothing
    is live" on an unreadable broker -- holding a file whose local job is running would analyse it twice
    -- with the one exception ``tasks/awaiting_ownership.cloud_candidate_available`` also makes: a
    MISSING ``saq_jobs`` table (SQLSTATE 42P01) proves that no broker job exists.
    """
    live: set[uuid.UUID] = set()
    for start in range(0, len(ids), _ID_CHUNK):
        chunk = list(ids[start : start + _ID_CHUNK])
        try:
            async with session.begin_nested():
                live.update((await session.scalars(select(FileRecord.id).where(FileRecord.id.in_(chunk), live_job_clause(Stage.ANALYZE)))).all())
        except ProgrammingError as exc:
            if getattr(exc.orig, "sqlstate", None) != "42P01":
                raise
            return set()
    return live


def route_candidates(candidates: Iterable[Candidate], *, cloud_enabled: bool, threshold_sec: int) -> list[tuple[Candidate, str]]:
    """Pure routing (module docstring): live skips first, then the duration threshold."""
    routed: list[tuple[Candidate, str]] = []
    for c in candidates:
        if c.live_cloud:
            route = ROUTE_LIVE_CLOUD
        elif c.live_job:
            route = ROUTE_LIVE_JOB
        elif cloud_enabled and c.duration is not None and c.duration >= threshold_sec:
            route = ROUTE_CLOUD
        else:
            route = ROUTE_LOCAL
        routed.append((c, route))
    return routed


async def plan_completed_reanalysis(
    session: AsyncSession,
    *,
    cutoff: datetime,
    file_ids: Sequence[uuid.UUID] | None = None,
    limit: int | None = None,
    stale_beat_grid: bool = False,
    since: datetime | None = None,
) -> ReanalysisPlan:
    """Select and route without writing anything -- the dry run, and the first half of a run."""
    candidates = await select_reanalysis_candidates(
        session, cutoff=cutoff, file_ids=file_ids, limit=limit, stale_beat_grid=stale_beat_grid, since=since
    )
    settings = cast("ControlSettings", get_settings())
    # BEUI-02/D-08 fold, as every duration-router caller: effective cloud = registry cloud AND NOT force_local.
    cloud_enabled = settings.cloud_enabled and not await get_route_control(session)
    threshold = current_runtime_config().cloud_route_threshold_sec
    return ReanalysisPlan(
        routed=route_candidates(candidates, cloud_enabled=cloud_enabled, threshold_sec=threshold),
        cloud_enabled=cloud_enabled,
        threshold_sec=threshold,
        stale_beat_grid=stale_beat_grid,
    )


async def enqueue_completed_reanalysis(
    session: AsyncSession,
    app_state: Any,
    *,
    cutoff: datetime,
    file_ids: Sequence[uuid.UUID] | None = None,
    limit: int | None = None,
    stale_beat_grid: bool = False,
    since: datetime | None = None,
    on_outcome: Callable[[ReanalysisOutcome], None] | None = None,
) -> tuple[ReanalysisPlan, list[ReanalysisOutcome]]:
    """Plan, then execute: skip live files, hold long files for cloud, enqueue the rest locally at low priority.

    ``app_state`` needs only ``task_router`` (``process_file`` is an agent task). Holds are committed once,
    before any local enqueue, as in ``reenqueue-incomplete-analyses``. Every per-file failure is
    contained and reported, never raised (that module's ``"enqueue_error"`` / ``"unknown"`` /
    ``"vanished"`` containment, reused).
    """
    plan = await plan_completed_reanalysis(session, cutoff=cutoff, file_ids=file_ids, limit=limit, stale_beat_grid=stale_beat_grid, since=since)
    outcomes: list[ReanalysisOutcome] = []

    def _record(outcome: ReanalysisOutcome) -> None:
        outcomes.append(outcome)
        if on_outcome is not None:
            on_outcome(outcome)

    buckets = {c.file.id: c.bucket for c, _ in plan.routed}
    long_files: list[FileRecord] = []
    local_files: list[FileRecord] = []
    for c, route in plan.routed:
        if route in (ROUTE_LIVE_CLOUD, ROUTE_LIVE_JOB):
            _record(ReanalysisOutcome(c.file.id, c.file.original_path, route, bucket=c.bucket))
        elif route == ROUTE_CLOUD:
            long_files.append(c.file)
        else:
            local_files.append(c.file)

    await _hold_long_candidates_for_cloud(session, long_files, _record, buckets, mark=True)
    if not local_files:
        return plan, outcomes

    try:
        routed_groups, skipped = await resolve_queues_for_owned_files("process_file", app_state, session, local_files)
    except NoActiveAgentError:
        for f in local_files:
            _record(ReanalysisOutcome(f.id, f.original_path, "no_active_agent", bucket=buckets[f.id]))
        return plan, outcomes

    settings = cast("ControlSettings", get_settings())
    await _enqueue_local_candidates(routed_groups, skipped, settings.models_path, _record, reanalysis=True, buckets=buckets)
    return plan, outcomes


# --- reanalyze-completed --cancel (phaze-3wvoz): abort queued and held re-analysis work -------------------

_CANCEL_CHUNK = 500
"""Files per cancel transaction: each takes one advisory xact lock, and the shared lock table is finite."""

# The blob is SAQ's default JSON in BYTEA; the NUL-escape strip is the one ``services/stage_control`` needs
# before any ``::jsonb`` cast (phaze-a0m3z). The marked-job predicate is spelled out in both statements below
# rather than interpolated: every ``text()`` here stays a literal, so no scanner has to trust a format string.
_MARKED_JOBS_SQL = text(
    "SELECT key FROM saq_jobs WHERE status = :status AND key LIKE 'process_file:%' "
    "AND (replace(convert_from(job, 'UTF8'), '\\u0000', '')::jsonb -> 'meta' ->> :mark) = 'true'"
)
_ACTIVE_KEYS_SQL = text("SELECT key FROM saq_jobs WHERE status = 'active' AND key LIKE 'process_file:%'")
_LOST_OBLIGATIONS_SQL = text(
    "SELECT l.key FROM scheduling_ledger l WHERE l.function = 'process_file' AND l.payload ->> :mark = 'true' "
    "AND NOT EXISTS (SELECT 1 FROM saq_jobs s WHERE s.key = l.key AND s.status IN ('queued', 'active'))"
)
_DELETE_JOBS_SQL = text(
    "DELETE FROM saq_jobs WHERE status = 'queued' AND key = ANY(:keys) "
    "AND (replace(convert_from(job, 'UTF8'), '\\u0000', '')::jsonb -> 'meta' ->> :mark) = 'true' RETURNING key"
)
# A ledger row goes when this run removed its job, or when it is marked; never while a job holds the key.
_DELETE_OBLIGATIONS_SQL = text(
    "DELETE FROM scheduling_ledger l WHERE l.key = ANY(:keys) AND (l.key = ANY(:removed) OR l.payload ->> :mark = 'true') "
    "AND NOT EXISTS (SELECT 1 FROM saq_jobs s WHERE s.key = l.key AND s.status IN ('queued', 'active')) RETURNING l.key"
)


@dataclass(frozen=True)
class CancelPlan:
    """What a cancel would remove (the first three) and what it leaves running (the rest)."""

    queued_jobs: frozenset[uuid.UUID]
    lost_obligations: frozenset[uuid.UUID]
    holds: frozenset[uuid.UUID]
    active_jobs: int
    holds_under_active_job: int
    cloud_in_flight: int

    @property
    def file_ids(self) -> list[uuid.UUID]:
        return sorted(self.queued_jobs | self.lost_obligations | self.holds)

    def lines(self) -> list[str]:
        return [
            f"to remove: queued_jobs={len(self.queued_jobs)} lost_obligations={len(self.lost_obligations)} cloud_holds={len(self.holds)}",
            (
                f"left running: active_jobs={self.active_jobs} holds_under_active_job={self.holds_under_active_job} "
                f"cloud_in_flight={self.cloud_in_flight}"
            ),
        ]


@dataclass
class CancelResult:
    """What an applied cancel actually removed."""

    jobs_removed: int = 0
    obligations_removed: int = 0
    holds_released: int = 0
    busy: int = 0
    """Files skipped because a producer or the drain held their analysis lock. Re-run to pick them up."""

    def line(self) -> str:
        return (
            f"removed: queued_jobs={self.jobs_removed} ledger_rows={self.obligations_removed} "
            f"cloud_holds={self.holds_released} busy_skipped={self.busy}"
        )


def _key_file_id(key: str) -> uuid.UUID:
    return uuid.UUID(key.partition(":")[2])


def _reanalysis_cloud_rows(*statuses: str) -> Any:
    """File ids whose ``cloud_job`` (in ``statuses``) is a re-analysis chain: marked by the producer, or shaped like bucket A or B.

    The marker (phaze-zy3jk, migration 102) is what identifies a bucket C hold; the shape test stays for holds written
    before the column existed. A hold with neither -- another writer's hold over an older embedded analysis -- is not ours.
    """
    return (
        select(CloudJob.file_id)
        .join(FileRecord, FileRecord.id == CloudJob.file_id)
        .join(AnalysisResult, AnalysisResult.file_id == CloudJob.file_id)
        .where(CloudJob.status.in_(statuses), or_(CloudJob.reanalysis.is_(True), _bucket_a(CloudJob.created_at), _bucket_b(CloudJob.created_at)))
    )


async def _marked_job_ids(session: AsyncSession, status: str) -> set[uuid.UUID]:
    rows = await session.scalars(_MARKED_JOBS_SQL, {"status": status, "mark": REANALYSIS_META_KEY})
    return {_key_file_id(key) for key in rows.all()}


async def plan_reanalysis_cancel(session: AsyncSession) -> CancelPlan:
    """Select what a cancel would remove. Read-only. An unreadable broker raises: never read it as empty."""
    queued = await _marked_job_ids(session, "queued")
    active = await _marked_job_ids(session, "active")
    lost = {_key_file_id(key) for key in (await session.scalars(_LOST_OBLIGATIONS_SQL, {"mark": REANALYSIS_META_KEY})).all()}
    busy_keys = {_key_file_id(key) for key in (await session.scalars(_ACTIVE_KEYS_SQL)).all()}
    held = set((await session.scalars(_reanalysis_cloud_rows(CloudJobStatus.AWAITING.value))).all())
    in_flight = (await session.scalars(_reanalysis_cloud_rows(*(s for s in LIVE_CLOUD_STATUSES if s != CloudJobStatus.AWAITING.value)))).all()
    return CancelPlan(
        queued_jobs=frozenset(queued),
        lost_obligations=frozenset(lost - queued),
        holds=frozenset(held - busy_keys),
        active_jobs=len(active),
        holds_under_active_job=len(held & busy_keys),
        cloud_in_flight=len(in_flight),
    )


async def cancel_completed_reanalysis(session: AsyncSession) -> tuple[CancelPlan, CancelResult]:
    """Remove queued re-analysis jobs, their obligations and re-analysis cloud holds. COMMITS per chunk.

    Each chunk runs under the drain's advisory lock (so no tick dispatches or spills a hold mid-removal)
    and each file under its analysis-attempt lock (so no producer is between its ledger write and its
    broker insert). Every DELETE repeats its own predicate, so work that started after the plan was read
    (a dequeued job, a dispatched hold) is not removed.
    """
    plan = await plan_reanalysis_cancel(session)
    await session.commit()
    result = CancelResult()
    file_ids = plan.file_ids
    for start in range(0, len(file_ids), _CANCEL_CHUNK):
        await session.execute(select(func.pg_advisory_xact_lock(_STAGE_CLOUD_WINDOW_ADVISORY_LOCK_KEY)))
        locked: list[uuid.UUID] = []
        for file_id in file_ids[start : start + _CANCEL_CHUNK]:
            if await try_lock_analysis_attempt(session, process_file_job_key(file_id)):
                locked.append(file_id)
            else:
                result.busy += 1
        keys = [process_file_job_key(file_id) for file_id in locked]
        removed = list((await session.scalars(_DELETE_JOBS_SQL, {"keys": keys, "mark": REANALYSIS_META_KEY})).all())
        obligations = (await session.scalars(_DELETE_OBLIGATIONS_SQL, {"keys": keys, "removed": removed, "mark": REANALYSIS_META_KEY})).all()
        active = {_key_file_id(key) for key in (await session.scalars(_ACTIVE_KEYS_SQL)).all()}
        releasable = _reanalysis_cloud_rows(CloudJobStatus.AWAITING.value).where(CloudJob.file_id.in_([f for f in locked if f not in active]))
        released = (
            await session.scalars(
                delete(CloudJob)
                .where(CloudJob.file_id.in_(releasable), CloudJob.status == CloudJobStatus.AWAITING.value)
                .returning(CloudJob.file_id)
                .execution_options(synchronize_session=False)
            )
        ).all()
        await session.commit()
        if obligations:
            record_transition("process_file", "resolved", count=len(obligations))  # phaze-qyqig: bulk ledger deletes count
        result.jobs_removed += len(removed)
        result.obligations_removed += len(obligations)
        result.holds_released += len(released)
    logger.warning("cancel_completed_reanalysis: applied", **vars(result))
    return plan, result
