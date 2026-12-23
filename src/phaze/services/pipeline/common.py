"""Cross-cutting pipeline read primitives -- the corpus scope, the cloud double-dispatch
guard, and the degrade-safe COUNT wrapper every other pipeline read module composes against.

These three are the only names shared by more than a couple of domain modules; keeping them here lets each
domain module stay narrow instead of re-deriving them.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, Select as _Select, exists, func, select
import structlog

from phaze.constants import EXTENSION_MAP, FileCategory
from phaze.models.analysis import AnalysisResult
from phaze.models.cloud_job import CloudJobStatus
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.provider_source import ProviderRecordingCandidate, ProviderSourceObservation
from phaze.tasks._shared.stage_control import STAGE_TO_FUNCTION


if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterator

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import Select


logger = structlog.get_logger(__name__)
_read_degradations: ContextVar[list[str] | None] = ContextVar("pipeline_read_degradations", default=None)


@contextmanager
def capture_read_degradations() -> Iterator[list[str]]:
    """Observe fallback reads in this snapshot and its child tasks without changing legacy defaults."""
    failures: list[str] = []
    token = _read_degradations.set(failures)
    try:
        yield failures
    finally:
        _read_degradations.reset(token)


def mark_read_degraded(node: str) -> None:
    """Record a degraded source only when a caller is measuring snapshot availability."""
    failures = _read_degradations.get()
    if failures is not None:
        failures.append(node)


async def measure_read[T](read_failures: dict[str, tuple[str, ...]], source: str, read: Awaitable[T]) -> T:
    """Await one degrade-safe read and record, under ``source``, exactly the fallbacks IT took.

    The generic markers (``source_session``, ``stage_bucket``, ``stage_orphan_split``) say that
    SOME read fell back, never which one, and a gather of sibling reads appends them all to one
    inherited list. This captures the read's markers in a collector of its own, so ``source``
    owns them: an empty tuple means the read was measured, a non-empty one names its fallbacks,
    and an absent key (the read raised) means it was never measured. The markers are then
    replayed into the enclosing collector, so a caller measuring the whole snapshot still sees
    every failure. The read's return value -- including its legacy zero default -- is untouched.
    """
    with capture_read_degradations() as local:
        result = await read
    read_failures[source] = tuple(local)
    for node in local:
        mark_read_degraded(node)
    return result


DECODABLE_OR_ESTIMATED_DURATION = func.coalesce(AnalysisResult.decodable_duration_sec, FileMetadata.duration)
"""A file's length once a decode has measured it (phaze-d164i): the decodable seconds, else the header estimate.

``analysis.decodable_duration_sec`` is set only for audio that stops decoding before its estimated end, where
``metadata.duration`` can be too long, too short or NULL. The selecting statement must join both tables.
Only a COMPLETED analysis carries it, so first-pass routing reads ``metadata.duration`` alone."""


# Music + video file types -- the shared denominator for the per-file parallel
# stages (Metadata/Analyze). Mirrors the filter the trigger endpoints
# use at routers/pipeline.py:318-319 so the dashboard denominator matches the set
# of files those stages are actually enqueued for.
MUSIC_VIDEO_TYPES = [ext.lstrip(".") for ext, cat in EXTENSION_MAP.items() if cat in (FileCategory.MUSIC, FileCategory.VIDEO)]


# T-82-A1 (double-dispatch guard): a file whose ``cloud_job`` row is in any of these ACTIVE (non-terminal)
# statuses is currently being handled by the cloud path and MUST NOT be a local analyze candidate. The
# analyze-set trace (82-02 SUMMARY): the cloud hand-off enqueues ``push_file`` (never ``process_file``)
# and holds ``AWAITING_CLOUD``/``PUSHING`` with NO ``process_file:<id>`` scheduling-ledger row, so
# ``~inflight_clause(ANALYZE)`` alone does NOT exclude a cloud-dispatched file -- this explicit conjunct
# is load-bearing. ``FAILED`` is deliberately EXCLUDED: a terminally-failed cloud burst with no
# ``AnalysisResult`` is a legitimate local-retry candidate (the spill/recovery paths re-home it). A
# genuinely-done cloud burst (``SUCCEEDED`` with a landed ``AnalysisResult``) is already excluded by
# ``~done_clause`` inside ``eligible_clause``; listing ``SUCCEEDED`` here is the belt-and-suspenders that
# also covers the compute ``PUSHED`` window (``cloud_job.status='succeeded'`` while analysis still runs on
# the agent, before its ``process_file`` ledger row lands).
_ACTIVE_CLOUD_STATUSES: tuple[str, ...] = (
    CloudJobStatus.AWAITING.value,
    CloudJobStatus.UPLOADING.value,
    CloudJobStatus.UPLOADED.value,
    CloudJobStatus.SUBMITTED.value,
    CloudJobStatus.RUNNING.value,
    CloudJobStatus.SUCCEEDED.value,
)


async def _safe_count(session: AsyncSession, stmt: Select[*tuple[Any, ...]], *, node: str) -> int:
    """Run a single-scalar COUNT statement, degrading to 0 on any failure.

    Per-source failure isolation mirroring :func:`get_queue_activity`: a bad source
    (a DB hiccup, an aborted transaction from a prior failed source) must degrade
    THIS node to 0, never raise into the 5s dashboard poll.

    The COUNT runs inside a SAVEPOINT (``session.begin_nested()``), mirroring
    :func:`get_stage_busy_counts`. On ANY error the nested scope is rolled back ALONE --
    recovering a Postgres "current transaction is aborted" state (so it cannot poison the
    COUNT queries for every subsequent stage) WITHOUT expiring the caller's already-loaded
    ORM objects. Several direct-request-session callers (``build_dashboard_context`` et al.)
    run this AFTER loading ``agents`` / ``recent_scans`` into the same session -- a plain
    ``session.rollback()`` would expire those rows and 500 the dashboard render on the next
    lazy load.
    """
    try:
        async with session.begin_nested():
            return int((await session.execute(stmt)).scalar() or 0)
    except Exception:
        mark_read_degraded(node)
        logger.warning("stage_progress_degraded", node=node, exc_info=True)
        return 0


# Reverse of STAGE_TO_FUNCTION -- shared by jobs/orphans/stages, so it lives in the
# package's lowest-level module rather than in any one consumer (jobs <-> stages would cycle).
_BUSY_FUNCTION_TO_STAGE: dict[str, str] = {fn: stage for stage, fn in STAGE_TO_FUNCTION.items()}


# CUE-first scheduling (phaze-tdton): shared by the pending set and the cloud staging walk so they cannot drift.


def cue_linked_media_clause() -> ColumnElement[bool]:
    """``EXISTS`` a recording candidate for this file whose observation was parsed from a CUE sheet.

    This is "CUE-linked media" (phaze-tdton): the media a CUE observation targets, at ANY review status.
    A CUE's track offsets can only be paired with analysis windows once the media it points at is
    analysed, so these files are scheduled ahead of the general backlog. ``source_format`` is the same
    payload key ``services/source_workspace.py`` uses to recognise a CUE observation.

    The documented count query (before/after a run) is
    ``cue_linked_analysis_coverage_stmt`` below.

    The cloud staging walk uses it to split the awaiting set into its ``cue`` and ``rest`` bands
    (``services/pipeline/cloud.py::get_cloud_staging_candidates``).
    """
    return exists(
        select(ProviderRecordingCandidate.id)
        .join(ProviderSourceObservation, ProviderSourceObservation.id == ProviderRecordingCandidate.observation_id)
        .where(
            ProviderRecordingCandidate.media_id == FileRecord.id,
            ProviderSourceObservation.payload["source_format"].as_string() == "cue",
        )
    )


def cue_linked_analysis_coverage_stmt() -> _Select[int, int, int]:
    """Counts of CUE-linked media: ``total``, ``with_analysis`` (a completed analysis row) and ``without_analysis``.

    Read-only; run it before and after an analysis pass to report coverage. "With analysis" means an
    ``analysis`` row with ``analysis_completed_at`` set and no ``failed_at`` (the row alone is not
    enough: a stamped-failed row carries no windows).
    """
    done = exists(
        select(AnalysisResult.id).where(
            AnalysisResult.file_id == FileRecord.id,
            AnalysisResult.analysis_completed_at.is_not(None),
            AnalysisResult.failed_at.is_(None),
        )
    )
    return select(
        func.count().label("total"),
        func.count().filter(done).label("with_analysis"),
        func.count().filter(~done).label("without_analysis"),
    ).where(FileRecord.missing_at.is_(None), cue_linked_media_clause())
