"""The scannable per-file overview -- the bounded, per-row-derived files page plus the
single-file stage matrix and orphan diagnostics behind the record slide-in.

"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import and_, exists, false, func, or_, select
from sqlalchemy.orm import selectinload
import structlog

from phaze.enums.stage import Stage, Status
from phaze.models.agent import Agent
from phaze.models.analysis import AnalysisResult, AnalysisWindow
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import RenameProposal
from phaze.models.scan_batch import ScanBatch
from phaze.models.scheduling_ledger import SchedulingLedger
from phaze.models.tracklist import Tracklist
from phaze.services.like_escape import LIKE_ESCAPE_CHAR, like_wildcard
from phaze.services.pagination import DEFAULT_PAGE_SIZE, clamp_page, clamp_page_size, paged_stmt, split_sentinel
from phaze.services.pipeline.buckets import ORPHANED_BUCKET
from phaze.services.pipeline.common import MUSIC_VIDEO_TYPES
from phaze.services.stage_status import (
    display_status_case,
    orphaned_clause,
    stage_status_case,
)


if TYPE_CHECKING:
    import uuid

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import Select

    from phaze.routers.column_sort import SortState


logger = structlog.get_logger(__name__)


# The scannable, per-row-derived files page (UI-01 / D-02 / PERF-01).
#
# The operator's "where's this file at?" overview. Two anti-features are forbidden by the phase's
# anti-feature table and BOTH are honoured here: (1) "rendering raw internal status strings" -- every
# per-stage cell is the DERIVED stage_status_case bucket, never FileRecord.state; (2) "a stats poll
# that scans the whole corpus" -- the query is LIMIT-bounded, keyset/offset-paginated, and NEVER emits
# an unbounded whole-corpus COUNT (the +1 sentinel below computes has_next instead). Membership is
# materialized before output derivation: an outer LIMIT alone lets PostgreSQL plan full-table hashed
# subplans and expensive JIT compilation for otherwise page-local badges/history. Stage predicates
# needed for filtering or ordering still evaluate across the matching corpus.

# The stage columns the Files table shows, in column order. `.value` keys the row dict so the template
# reads buckets.review for the "Review" column and buckets.apply for "Execute". phaze-o71bf added
# TRACKLIST (it was omitted while its status could only say "has a row or not"); the five-pill
# _stage_matrix.html and _files_current_status.html still name their own five stages explicitly, so
# the extra key here changes neither.
#
# TRACKLIST is therefore also a disjunct of the "any stage = <status>" OR below (phaze-7sdwt) -- an
# implementer's decision, not an operator one: the OR means "some stage column on this page shows that
# status", and a Tracklist column that could show "failed" while "any stage = failed" hid the row would
# make the filter disagree with the table it filters.
_FILES_PAGE_STAGES: tuple[Stage, ...] = (
    Stage.METADATA,
    Stage.ANALYZE,
    Stage.TRACKLIST,
    Stage.PROPOSE,
    Stage.REVIEW,
    Stage.APPLY,
)

# phaze-7sdwt: the stages ORPHANED_BUCKET is a defined concept for -- the same two enrich stages
# orphaned_clause raises on any other stage for (see its docstring). "any stage = orphaned" is an OR
# over exactly this pair, never all of _FILES_PAGE_STAGES (propose/review/apply orphaned is not a
# defined concept, so it must not silently join the OR as an always-false no-op disjunct).
_ORPHAN_ELIGIBLE_STAGES: tuple[Stage, ...] = (Stage.METADATA, Stage.ANALYZE)


def file_stage_applicability(file_type: str | None, buckets: dict[str, str], history: dict[str, bool] | None = None) -> dict[str, bool]:
    """Display scope for untouched media stages, without changing status or action eligibility.

    Downstream proposal/review/execution work is type-agnostic. Real history takes precedence
    over ordinary media scope, and an absent type is unknown rather than measured out of scope.
    """
    return {
        stage.value: not (
            file_type is not None
            and file_type not in MUSIC_VIDEO_TYPES
            and stage in (Stage.METADATA, Stage.ANALYZE, Stage.TRACKLIST)
            and buckets.get(stage.value) == Status.NOT_STARTED.value
            and history is not None
            and history.get(stage.value) is False
        )
        for stage in _FILES_PAGE_STAGES
    }


def _stage_history_columns() -> list[ColumnElement[bool]]:
    """Bounded file-correlated output-presence facts, including partial/non-authoritative output."""
    return [
        exists(select(FileMetadata.id).where(FileMetadata.file_id == FileRecord.id)),
        or_(
            exists(select(AnalysisResult.id).where(AnalysisResult.file_id == FileRecord.id)),
            exists(select(AnalysisWindow.id).where(AnalysisWindow.file_id == FileRecord.id)),
        ),
        exists(select(Tracklist.id).where(Tracklist.file_id == FileRecord.id)),
    ]


# phaze-1cbyn: the stages whose failure has a STORED reason, in column order, and how much of it a row
# reads. A row shows only the first line, so the query never ships a whole traceback per file.
_FAILURE_REASON_STAGES: tuple[str, ...] = ("metadata", "analyze", "apply")
_FAILURE_REASON_READ_CHARS = 1000


def _failure_reason_columns() -> list[ColumnElement[str | None]]:
    """Per-file stored failure text for metadata, analyze and execute, correlated to ``FileRecord``.

    Each column is NULL unless that stage has a failure row, so it lines up with ``failed_clause``:
    ``FileMetadata`` / ``AnalysisResult`` with ``failed_at`` set, and the latest failed ``ExecutionLog``
    reached through the file's proposals (``execution_log`` has no ``file_id``). Propose and Review have
    no stored reason: their only failure marker is a proposal's ``status``.
    """
    return [
        select(func.left(FileMetadata.error_message, _FAILURE_REASON_READ_CHARS))
        .where(FileMetadata.file_id == FileRecord.id, FileMetadata.failed_at.isnot(None))
        .limit(1)
        .scalar_subquery(),
        select(func.left(AnalysisResult.error_message, _FAILURE_REASON_READ_CHARS))
        .where(AnalysisResult.file_id == FileRecord.id, AnalysisResult.failed_at.isnot(None))
        .limit(1)
        .scalar_subquery(),
        select(func.left(ExecutionLog.error_message, _FAILURE_REASON_READ_CHARS))
        .join(RenameProposal, ExecutionLog.proposal_id == RenameProposal.id)
        .where(RenameProposal.file_id == FileRecord.id, ExecutionLog.status == "failed")
        .order_by(ExecutionLog.created_at.desc(), ExecutionLog.id.desc())
        .limit(1)
        .scalar_subquery(),
    ]


def first_line(message: str | None) -> str:
    """The first non-blank line of a stored error, stripped; empty when nothing was recorded."""
    for line in (message or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _failure_reasons(values: tuple[str | None, ...] | list[str | None]) -> dict[str, str]:
    """``{stage: first line}`` for each stage that has a failure row (``None`` values are dropped)."""
    return {stage: first_line(value) for stage, value in zip(_FAILURE_REASON_STAGES, values, strict=True) if value is not None}


def _orphan_row_clause(stage: Stage) -> ColumnElement[bool]:
    """One stage's row-level orphaned predicate: in-flight per the CASE ladder AND orphaned_clause.

    Mirrors ``_files_page_stmt``'s existing single-stage orphaned branch exactly (the stage_status_case
    ``== IN_FLIGHT`` conjunct plus ``orphaned_clause``), extracted so both the single-stage and the
    any-stage (OR) lenses share ONE spelling of the per-stage orphaned test.
    """
    return and_(stage_status_case(stage) == Status.IN_FLIGHT.value, orphaned_clause(stage))


# phaze-1yx8q: the longest name filter the Files page accepts. A filename is at most 255 bytes on every
# filesystem phaze scans, so a longer needle can never match one name; the cap bounds the LIKE pattern.
MAX_NAME_FILTER_LENGTH = 255


def normalize_name_filter(raw: str | None) -> str | None:
    """Trim a typed name filter; an empty or whitespace-only one means "no filter".

    Over-long input is truncated, never rejected: a 422 on the Files page would replace the table with an
    error for what is only a long search.
    """
    if raw is None:
        return None
    text = raw.strip()[:MAX_NAME_FILTER_LENGTH].strip()
    return text or None


def _current_name_expr() -> ColumnElement[str]:
    """The name the File cell shows: the last segment of ``current_path`` (no folder part)."""
    return func.regexp_replace(FileRecord.current_path, "^.*/", "")


def _name_clause(name: str) -> ColumnElement[bool]:
    """Match the name the row shows OR the name the file had when it was found; never a folder name.

    Percent, underscore and backslash are plain text (``like_wildcard`` escapes them).
    """
    pattern = like_wildcard(name)
    return or_(
        _current_name_expr().ilike(pattern, escape=LIKE_ESCAPE_CHAR),
        FileRecord.original_filename.ilike(pattern, escape=LIKE_ESCAPE_CHAR),
    )


@dataclass
class FilesPageRow:
    """One rendered file row: the ORM record + its DERIVED per-stage buckets (keyed by Stage value)."""

    file: FileRecord
    buckets: dict[str, str]
    scan_root: str = "Unassigned scan root"
    stage_history: dict[str, bool] | None = None
    # phaze-1cbyn: the first line of each failed stage's stored error, keyed by Stage value. A key is
    # present only when the stage has a failure row; an empty string means no text was recorded.
    failure_reasons: dict[str, str] = field(default_factory=dict)
    # phaze-1yx8q: set only when a name filter matched this row by its OLD name alone (the shown name
    # does not contain the text), so the row can say why it is listed.
    matched_old_name: str | None = None

    @property
    def stage_applicability(self) -> dict[str, bool]:
        """Presentation only; controls and filters continue to use the raw buckets."""
        return file_stage_applicability(self.file.file_type, self.buckets, self.stage_history)

    @property
    def filename(self) -> str:
        """Display the current basename, including after an approved rename."""
        return PurePosixPath(self.file.current_path).name


@dataclass
class FilesPage:
    """A bounded, derive-per-row page of files. ``has_next`` comes from a +1 sentinel row -- never a COUNT."""

    rows: list[FilesPageRow] = field(default_factory=list)
    page: int = 1
    # Contract rule 3: the page size is owned by phaze.services.pagination, never re-spelled here.
    page_size: int = DEFAULT_PAGE_SIZE
    has_next: bool = False

    @property
    def groups(self) -> list[tuple[str, str, list[FilesPageRow]]]:
        """Group this bounded page by owner and root, preserving sort order inside each section."""
        grouped: dict[tuple[str, str], list[FilesPageRow]] = {}
        for row in self.rows:
            grouped.setdefault((row.file.agent_id, row.scan_root), []).append(row)
        return [(agent_id, root, rows) for (agent_id, root), rows in grouped.items()]


def _scan_root(path: str, roots: list[str], batch_root: str | None) -> str:
    """Use the recorded scan root, or the deepest owner root for watcher and unbatched files."""
    source = PurePosixPath(path)
    if batch_root and source.is_relative_to(PurePosixPath(batch_root)):
        return str(PurePosixPath(batch_root))
    matches = [PurePosixPath(root) for root in roots if source.is_relative_to(PurePosixPath(root))]
    if matches:
        return str(max(matches, key=lambda root: len(root.parts)))
    return "Unassigned scan root"


def _files_page_stmt(
    *,
    page: int,
    page_size: int,
    stage: Stage | None,
    bucket: str | None,
    sort: SortState | None = None,
    media_only: bool = False,
    name: str | None = None,
) -> Select[*tuple[Any, ...]]:
    """Build the bounded per-page derivation SELECT (extracted so the EXPLAIN test can probe it directly).

    A materialized ID-only CTE owns filtering, ordering and the ``page_size + 1`` sentinel LIMIT.
    The outer SELECT derives badges/history and loads owner/root facts for only those IDs. Both
    halves share one statement snapshot: no delete, rename or status change can move membership
    between separate READ COMMITTED reads. Stage-dependent membership/order expressions remain
    inside the CTE; the outer order repeats the same sort and unique ID tiebreaker for the bounded
    result, since CTE scan order is not guaranteed. The optional ``stage``+``bucket`` filter is
    applied as ``display_status_case(stage) == bucket`` -- a pure
    ORM bound-param comparison (never f-string SQL, T-87-14); the caller validates ``stage``/``bucket``
    against the ``Stage``/``Status`` allowlists (plus :data:`ORPHANED_BUCKET`, below).

    phaze-7sdwt (operator report 2026-09-27): ``bucket`` alone -- "any stage = <status>" -- is a REAL
    filter, implemented as "some stage has that status": an OR of ``stage_status_case(s) == bucket``
    across every :data:`_FILES_PAGE_STAGES` member. Before this it was silently dropped (only a
    ``stage``+``bucket`` PAIR filtered anything), so picking a status with "any stage" returned the
    whole unfiltered corpus while the UI still looked filtered (a pushed URL, a "Clear filter"
    control, the filtered empty-state copy). The REVERSE case -- ``stage`` alone, "any status" -- stays
    a deliberate no-op (there is no status to compare against), so the caller must not report that a
    filter applied from ``stage`` alone; ``bucket is not None`` is the sole signal that a filter ran.

    phaze-cavai (the orphaned lens): ``bucket == ORPHANED_BUCKET`` is NOT a sixth per-row CASE arm --
    D-01a deliberately keeps ``saq_jobs`` out of the hot per-row derivation, so the matrix pills stay
    five-bucket. The lens instead narrows the ``in_flight`` rows through :func:`orphaned_clause`
    (the per-file twin of recovery's work set) as a WHERE-only refinement: the unfiltered poll pays
    nothing, and the filtered listing is exactly the stage's recovery candidate set.
    ``orphaned_clause`` is defined only for the two enrich stages (``domain_completed_clause`` raises
    otherwise), so any other stage -- or "any stage" itself -- narrows to exactly
    :data:`_ORPHAN_ELIGIBLE_STAGES` (METADATA + ANALYZE), never all five: a propose/review/apply
    orphan is not a defined concept, so those three must not join the OR as always-false disjuncts,
    and a single ineligible stage yields the empty set via ``false()`` rather than a 500 into the
    SAVEPOINT degrade path.
    """
    stmt = select(FileRecord.id)
    # Summary stage counts cover music/video, while the general Files history includes every category.
    if media_only:
        stmt = stmt.where(FileRecord.file_type.in_(MUSIC_VIDEO_TYPES))
    if name:
        stmt = stmt.where(_name_clause(name))
    # phaze-7sdwt: `bucket is not None` is the WHOLE gate -- `stage` alone ("any status") stays a
    # deliberate no-op, matching the caller contract stated above.
    if bucket is not None:
        if bucket == ORPHANED_BUCKET:
            if stage is None:
                orphan_stages: tuple[Stage, ...] = _ORPHAN_ELIGIBLE_STAGES
            elif stage in _ORPHAN_ELIGIBLE_STAGES:
                orphan_stages = (stage,)
            else:
                orphan_stages = ()
            stmt = stmt.where(or_(*(_orphan_row_clause(s) for s in orphan_stages)) if orphan_stages else false())
        elif stage is not None:
            stmt = stmt.where(display_status_case(stage) == bucket)
        else:
            stmt = stmt.where(or_(*(display_status_case(s) == bucket for s in _FILES_PAGE_STAGES)))
    # The paging contract (phaze.services.pagination): OFFSET + a page_size+1 sentinel for has_next
    # (never a whole-corpus COUNT -- T-87-11). FileRecord.id is the mandatory unique tiebreaker
    # (paging contract rule 4) regardless of `sort` -- an operator-chosen column ties far more often
    # than the PK does (column_sort contract, SortState.order_by docstring).
    order_by = sort.order_by() if sort is not None else ()
    members = (
        paged_stmt(
            stmt,
            page=page,
            page_size=page_size,
            order_by=order_by,
            tiebreaker=(FileRecord.id,),
        )
        .cte("files_page_members")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    cols: list[ColumnElement[Any]] = [display_status_case(s) for s in _FILES_PAGE_STAGES]
    # Exactly one additional selectinload for the bounded page, including its sentinel; never N+1.
    return cast(
        "Select[*tuple[Any, ...]]",
        select(FileRecord, *cols, *_stage_history_columns(), *_failure_reason_columns(), Agent.scan_roots, ScanBatch.configured_root)
        .join(members, members.c.id == FileRecord.id)
        .outerjoin(Agent, Agent.id == FileRecord.agent_id)
        .outerjoin(ScanBatch, ScanBatch.id == FileRecord.batch_id)
        .options(selectinload(FileRecord.set_profile))
        .order_by(*order_by, FileRecord.id),
    )


async def get_files_page(
    session: AsyncSession,
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    stage: Stage | None = None,
    bucket: str | None = None,
    sort: SortState | None = None,
    media_only: bool = False,
    name: str | None = None,
) -> FilesPage:
    """Return one bounded, per-row-derived page of files -- SAVEPOINT degrade-safe, never a whole-corpus scan.

    Clamps ``page``/``page_size`` via the :mod:`phaze.services.pagination` contract, builds the bounded :func:`_files_page_stmt`, and
    runs it inside a ``begin_nested()`` SAVEPOINT so ANY error (a DB hiccup, an aborted transaction, a
    build-time raise) rolls back the nested scope ALONE, logs a warning, and returns a safe EMPTY page --
    it NEVER 500s the poll (INFLIGHT-02 / D-00c / T-87-12). ``has_next`` is derived from the LIMIT+1
    sentinel row, so pagination costs no COUNT. The five correlated ``stage_status_case`` columns are read
    back into each row's ``buckets`` dict keyed by ``Stage`` value (metadata/analyze/propose/review/apply) -- the derived buckets the ``_stage_pill`` cells render (never ``FileRecord.state``).

    ``stage``+``bucket`` are accepted NOW (plumbed straight through to :func:`_files_page_stmt`) so the
    status filter bar remains templates-only. ``bucket`` alone filters -- "any stage = <status>",
    implemented as "some stage has that status" (phaze-7sdwt); ``stage`` alone ("any status") stays a
    no-op, since there is no status to compare against. ``bucket is not None`` is therefore the caller's
    signal that a filter actually applied -- see :func:`_files_page_stmt`.

    ``sort`` (phaze-a6hm.3) is an already-resolved :class:`~phaze.routers.column_sort.SortState` from
    the router's ``FILES_SORT`` contract -- this layer never sees the raw wire ``sort``/``order``
    strings, only the whitelisted expression :meth:`~phaze.routers.column_sort.SortState.order_by`
    hands back. ``None`` (e.g. a caller that predates phaze-a6hm.3) falls back to the original
    ``FileRecord.id`` order.
    """
    page = clamp_page(page)
    page_size = clamp_page_size(page_size)
    try:
        async with session.begin_nested():
            stmt = _files_page_stmt(page=page, page_size=page_size, stage=stage, bucket=bucket, sort=sort, media_only=media_only, name=name)
            result = (await session.execute(stmt)).all()
            page_rows, has_next = split_sentinel(result, page_size)
    except Exception:
        logger.warning("files_page_degraded", page=page, page_size=page_size, exc_info=True)
        return FilesPage(rows=[], page=page, page_size=page_size, has_next=False)
    needle = name.casefold() if name else None
    rows = [
        FilesPageRow(
            file=row[0],
            matched_old_name=(row[0].original_filename if needle and needle not in PurePosixPath(row[0].current_path).name.casefold() else None),
            buckets={stage_member.value: row[idx + 1] for idx, stage_member in enumerate(_FILES_PAGE_STAGES)},
            scan_root=_scan_root(row[0].original_path, row[-2] or [], row[-1]),
            stage_history={key: bool(row[len(_FILES_PAGE_STAGES) + idx + 1]) for idx, key in enumerate(("metadata", "analyze", "tracklist"))},
            failure_reasons=_failure_reasons(row[len(_FILES_PAGE_STAGES) + 4 : len(_FILES_PAGE_STAGES) + 4 + len(_FAILURE_REASON_STAGES)]),
        )
        for row in page_rows
    ]
    return FilesPage(rows=rows, page=page, page_size=page_size, has_next=has_next)


async def get_file_stage_buckets(session: AsyncSession, file_id: uuid.UUID, *, history: dict[str, bool] | None = None) -> dict[str, str]:
    """Return ONE file's six derived per-stage buckets (keyed by ``Stage`` value) — the matrix row, single-file.

    The record slide-in's Stage-Eligibility pills must show the SAME derived status the Files matrix
    renders for that file (CONSOLE-01: one status source, no divergent second derivation), so this is
    the same six correlated ``stage_status_case`` CASE columns as :func:`_files_page_stmt`, scoped to
    a single ``FileRecord.id`` — an O(1) single-row read, never a corpus scan. Degrades to an
    all-``not_started`` mapping on any error (the pane renders, never 500s) — mirroring
    :func:`get_files_page`'s SAVEPOINT degrade posture.
    """
    cols: list[ColumnElement[Any]] = [display_status_case(s) for s in _FILES_PAGE_STAGES]
    if history is not None:
        history.clear()
        cols.extend(_stage_history_columns())
    try:
        async with session.begin_nested():
            row = (await session.execute(select(*cols).where(FileRecord.id == file_id))).one_or_none()
    except Exception:
        logger.warning("file_stage_buckets_degraded", file_id=str(file_id), exc_info=True)
        row = None
    if row is None:
        return dict.fromkeys((s.value for s in _FILES_PAGE_STAGES), "not_started")
    if history is not None:
        history.update({key: bool(row[len(_FILES_PAGE_STAGES) + idx]) for idx, key in enumerate(("metadata", "analyze", "tracklist"))})
    return {stage_member.value: row[idx] for idx, stage_member in enumerate(_FILES_PAGE_STAGES)}


async def get_file_failure_reasons(session: AsyncSession, file_id: uuid.UUID) -> dict[str, str]:
    """ONE file's ``{stage: first line of its stored error}`` -- the same columns the Files page reads.

    Used where a writer re-renders a single row's current-state summary (the per-row Retry OOB), so the
    pushed summary carries the same reasons a fresh page load would. Degrades to ``{}`` on any error.
    """
    try:
        async with session.begin_nested():
            row = (await session.execute(select(*_failure_reason_columns()).where(FileRecord.id == file_id))).one_or_none()
    except Exception:
        logger.warning("file_failure_reasons_degraded", file_id=str(file_id), exc_info=True)
        return {}
    return _failure_reasons(tuple(row)) if row is not None else {}


# phaze-cavai: the (stage -> ledger function) pairs orphan diagnostics can explain. Exactly the two
# enrich stages orphaned_clause is defined for; the key format is the deterministic-key contract's
# "<function>:<natural_id>" with natural_id == file_id for both.
_ORPHAN_DETAIL_STAGES: tuple[tuple[Stage, str], ...] = ((Stage.METADATA, "extract_file_metadata"), (Stage.ANALYZE, "process_file"))


async def get_file_orphan_details(session: AsyncSession, file_id: uuid.UUID) -> dict[str, dict[str, Any] | None]:
    """Return ONE file's per-enrich-stage orphan diagnostics, or ``None`` per non-orphaned stage (phaze-cavai).

    Evaluates :func:`~phaze.services.stage_status.orphaned_clause` single-file — the SAME predicate the
    Files orphaned lens filters on and recovery re-drives, so this pane can never disagree with either —
    and, for an orphaned stage, reads the ``scheduling_ledger`` facts that explain the strand: when it
    was scheduled (``enqueued_at``), and the ``timeout`` / ``retries`` / ``redrive_attempt`` replay
    budget captured at enqueue time. The record pane pairs this with its own already-loaded
    started-vs-never-started evidence (partial analysis / windows), which this read does not duplicate.

    Degrade-safe (mirrors :func:`get_file_stage_buckets`): ANY error rolls back the SAVEPOINT alone and
    returns the all-``None`` mapping — the record pane renders without diagnostics, never a 500.
    """
    out: dict[str, dict[str, Any] | None] = {stage_member.value: None for stage_member, _fn in _ORPHAN_DETAIL_STAGES}
    try:
        async with session.begin_nested():
            flags = (
                await session.execute(
                    select(*[orphaned_clause(stage_member) for stage_member, _fn in _ORPHAN_DETAIL_STAGES]).where(FileRecord.id == file_id)
                )
            ).one_or_none()
            if flags is None:
                return out
            for idx, (stage_member, function) in enumerate(_ORPHAN_DETAIL_STAGES):
                if not flags[idx]:
                    continue
                ledger = (await session.execute(select(SchedulingLedger).where(SchedulingLedger.key == f"{function}:{file_id}"))).scalar_one_or_none()
                out[stage_member.value] = {
                    "enqueued_at": ledger.enqueued_at if ledger is not None else None,
                    "timeout": ledger.timeout if ledger is not None else None,
                    "retries": ledger.retries if ledger is not None else None,
                    "redrive_attempt": ledger.redrive_attempt if ledger is not None else None,
                }
    except Exception:
        logger.warning("file_orphan_details_degraded", file_id=str(file_id), exc_info=True)
        return {stage_member.value: None for stage_member, _fn in _ORPHAN_DETAIL_STAGES}
    return out
