"""Read models for the Changes Review, Rename/Move, and Propose operator workspaces."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import selectinload
import structlog

from phaze.models.dedup_resolution import DedupResolution
from phaze.models.file import FileRecord
from phaze.models.proposal import TERMINAL_STATUSES, ProposalStatus, RenameProposal
from phaze.services.destination_validation import source_name_of, validate_proposed_destination
from phaze.services.proposal_persistence import LLM_MODEL_CONTEXT_KEY
from phaze.services.proposal_queries import Pagination, ProposalStats
from phaze.services.stage_status import set_aside_marker_onclause, set_aside_proposal_clause, set_aside_proposal_flag


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

logger = structlog.get_logger(__name__)


class PendingProposalRows(NamedTuple):
    """Pending proposal rows plus the corpus-wide totals used by their headers."""

    rows: list[dict[str, Any]]
    total_pending: int
    high_confidence_pending: int


class ChangesReviewStats(NamedTuple):
    """Canonical operator vocabulary over persisted proposal states."""

    all: int
    needs_review: int
    approved: int
    blocked: int
    rejected: int
    # phaze-lolyg: rows for a copy set aside on the Duplicates page. Listed in the Blocked tab after the
    # failures, but counted apart, so they never raise a number that asks for the operator's attention.
    set_aside: int = 0


class ChangesReviewPage(NamedTuple):
    """One bounded Changes Review page and its corpus-wide status counts."""

    rows: list[dict[str, Any]]
    pagination: Pagination
    stats: ChangesReviewStats


class ProposalWorkspacePage(NamedTuple):
    """One filtered Propose page and the tab counts from the same read boundary."""

    rows: list[dict[str, Any]]
    pagination: Pagination
    stats: ProposalStats


class ChangesReviewReader(Protocol):
    """Consumer-facing port for proposal-backed review workspace reads."""

    async def get_changes_review_page(
        self,
        session: AsyncSession,
        *,
        status: str,
        page: int,
        page_size: int,
        threshold: int = 90,
    ) -> ChangesReviewPage: ...

    async def get_pending_proposal_rows(self, session: AsyncSession, *, confidence_threshold: float = 0.9) -> PendingProposalRows: ...

    async def get_proposal_workspace_page(
        self,
        session: AsyncSession,
        *,
        status: str,
        search: str,
        page: int,
        page_size: int,
        sort: object | None = None,
    ) -> ProposalWorkspacePage: ...


# ADR-0008 (changes review approval boundary): the operator's *Approved* covers every row whose move
# was authorized -- still to dispatch, claimed by a running batch (EXECUTING, phaze-jm3z5), or done.
# Every ProposalStatus member is mapped here; _REVIEW_STATUS_FOR is total over the enum, so a status
# added later fails loudly at import rather than falling through to a default bucket.
_CHANGES_STATUS_MAP: dict[str, tuple[ProposalStatus, ...]] = {
    "needs_review": (ProposalStatus.PENDING,),
    "approved": (ProposalStatus.APPROVED, ProposalStatus.EXECUTING, ProposalStatus.EXECUTED),
    "blocked": (ProposalStatus.FAILED,),
    "rejected": (ProposalStatus.REJECTED,),
}
_REVIEW_STATUS_FOR: dict[ProposalStatus, str] = {status: label for label, statuses in _CHANGES_STATUS_MAP.items() for status in statuses}
if set(_REVIEW_STATUS_FOR) != set(ProposalStatus):  # pragma: no cover - an import-time guard; the enum test proves it holds
    raise RuntimeError(f"_CHANGES_STATUS_MAP does not map {sorted(set(ProposalStatus) - set(_REVIEW_STATUS_FOR))}")


# phaze-lolyg: the SET-ASIDE OVERLAY. A pending or approved row for a copy set aside on the Duplicates page
# (``set_aside_proposal_clause``) is taken out of whatever tab the status map above gives it and shown in
# the Blocked tab, after the real failures. It is applied on top of the map, never written into it, so it
# holds whatever statuses each tab maps.
_SET_ASIDE_TAB = "blocked"


def _tab_members(label: str, set_aside: ColumnElement[bool] | None = None) -> ColumnElement[bool]:
    """The rows a tab COUNTS: its mapped statuses, less the set-aside rows (counted apart as ``set_aside``).

    ``set_aside`` defaults to the correlated :func:`set_aside_proposal_clause`; the stats aggregate passes the
    joined :func:`set_aside_proposal_flag` instead, so it tests one join per row rather than a subquery per count.
    """
    marked = set_aside_proposal_clause() if set_aside is None else set_aside
    return and_(RenameProposal.status.in_([status.value for status in _CHANGES_STATUS_MAP[label]]), ~marked)


def _tab_rows(label: str) -> ColumnElement[bool]:
    """The rows a tab LISTS: its counted rows, plus the set-aside rows in the Blocked tab."""
    if label == _SET_ASIDE_TAB:
        return or_(_tab_members(label), set_aside_proposal_clause())
    return _tab_members(label)


async def _changes_review_stats(session: AsyncSession) -> ChangesReviewStats:
    set_aside = set_aside_proposal_flag()
    count_stmt = select(
        func.count().label("all"),
        *(func.count(case((_tab_members(label, set_aside), 1))).label(label) for label in _CHANGES_STATUS_MAP),
        func.count(case((set_aside, 1))).label("set_aside"),
    ).select_from(RenameProposal.__table__.outerjoin(DedupResolution.__table__, set_aside_marker_onclause()))
    aggregate = (await session.execute(count_stmt)).one()
    return ChangesReviewStats(all=aggregate.all, **{label: getattr(aggregate, label) for label in _CHANGES_STATUS_MAP}, set_aside=aggregate.set_aside)


class SetAsideNote(NamedTuple):
    """Why a row is set aside: the keeper it is a copy of (None when the marker names none) and the decision it keeps."""

    keeper: str | None
    decision: str


async def _set_aside_notes(session: AsyncSession, proposals: list[RenameProposal]) -> dict[uuid.UUID, SetAsideNote]:
    """The set-aside note for each listed proposal whose copy is set aside. One query for the page, never per row."""
    file_ids = [proposal.file_id for proposal in proposals if ProposalStatus(proposal.status) in (ProposalStatus.PENDING, ProposalStatus.APPROVED)]
    if not file_ids:
        return {}
    keeper = FileRecord.__table__.alias("keeper")
    rows = (
        await session.execute(
            select(DedupResolution.file_id, keeper.c.original_filename)
            .outerjoin(keeper, keeper.c.id == DedupResolution.canonical_file_id)
            .where(DedupResolution.file_id.in_(file_ids))
        )
    ).all()
    keepers: dict[uuid.UUID, str | None] = {row[0]: row[1] for row in rows}
    return {
        proposal.id: SetAsideNote(keepers[proposal.file_id], "approved" if proposal.status == ProposalStatus.APPROVED.value else "pending")
        for proposal in proposals
        if proposal.file_id in keepers and ProposalStatus(proposal.status) in (ProposalStatus.PENDING, ProposalStatus.APPROVED)
    }


def _changes_review_warnings(proposal: RenameProposal, *, threshold: int = 90, include_confidence: bool = True) -> list[str]:
    warnings: list[str] = []
    if include_confidence and proposal.confidence is None:
        warnings.append("Confidence unavailable; individual review required.")
    elif include_confidence and proposal.confidence is not None and proposal.confidence < threshold / 100:
        warnings.append(f"Below the {threshold}% bulk-approval threshold; individual review required.")
    if proposal.proposed_path is None:
        warnings.append("No destination change; the file will be renamed in its current directory.")
    if proposal.reason:
        warnings.append(proposal.reason)
    return warnings


def destination_violation_messages(proposal: RenameProposal) -> list[str]:
    """Each name or folder rule a live proposal breaks, as the sentence its row shows (phaze-vecbf).

    Operator decision "Block at approve" (2026-12-14, epic phaze-9sftf): a stored row that breaks a rule stays, shows why, and
    cannot be approved, singly or in bulk, until it is edited. A terminal row is a record of what
    happened and is not judged. Needs ``proposal.file`` loaded.
    """
    if ProposalStatus(proposal.status) in TERMINAL_STATUSES:
        return []
    violations = validate_proposed_destination(proposal.proposed_filename, proposal.proposed_path, source_name_of(proposal.file.current_path))
    return [violation.message for violation in violations]


def _build_changes_review_row(
    proposal: RenameProposal,
    collision_ids: set[str],
    proposal_review_digest: Callable[[RenameProposal], str],
    *,
    threshold: int = 90,
    set_aside: SetAsideNote | None = None,
) -> dict[str, Any]:
    raw_status = ProposalStatus(proposal.status)
    review_status = _SET_ASIDE_TAB if set_aside is not None else _REVIEW_STATUS_FOR[raw_status]
    conflicts = ["Destination collides with another pending or approved operation; approval is blocked."] if str(proposal.id) in collision_ids else []
    violations = destination_violation_messages(proposal)
    return {
        "id": proposal.id,
        "file_id": proposal.file_id,
        "filename": proposal.file.original_filename,
        "current_path": proposal.file.current_path,
        "proposed_filename": proposal.proposed_filename,
        "proposed_path": proposal.proposed_path,
        "confidence": proposal.confidence,
        "status": review_status,
        "raw_status": proposal.status,
        "warnings": _changes_review_warnings(proposal, threshold=threshold),
        "other_warnings": _changes_review_warnings(proposal, threshold=threshold, include_confidence=False),
        "conflicts": conflicts,
        "violations": violations,
        "set_aside": set_aside,
        "bulk_eligible": (
            set_aside is None
            and raw_status == ProposalStatus.PENDING
            and proposal.confidence is not None
            and proposal.confidence >= threshold / 100
            and not conflicts
            and not violations
        ),
        "updated_at": proposal.updated_at,
        "review_token": f"{proposal.id}|{proposal.updated_at.isoformat()}|{proposal_review_digest(proposal)}",
        "set_profile": proposal.file.set_profile,
    }


def _proposal_row_base(proposal: RenameProposal) -> dict[str, Any]:
    """Build the shared six-key row shape used by pending and Propose workspace reads.

    ``current_path`` is intentionally absent: the Propose list renders ``filename`` as its
    tooltip, while the separate Changes Review row retains ``current_path`` for its Destination
    facet. Keeping the path here would expose a documented value with no consumer.
    """
    return {
        "id": proposal.id,
        "filename": proposal.file.original_filename,
        "proposed_filename": proposal.proposed_filename,
        "proposed_path": proposal.proposed_path,
        "confidence": proposal.confidence,
        "status": proposal.status,
    }


def _propose_workspace_row(proposal: RenameProposal) -> dict[str, Any]:
    """The shared row plus ``llm_model``: the model that wrote this proposal, or ``None`` when unrecorded (phaze-qe6dp).

    Read from ``context_used``, which the proposal task fills at write time. A row written before that
    has no key, and ``None`` is shown as "not recorded" rather than guessed from today's setting.
    """
    row = _proposal_row_base(proposal)
    recorded = (proposal.context_used or {}).get(LLM_MODEL_CONTEXT_KEY)
    row["llm_model"] = recorded if isinstance(recorded, str) and recorded else None
    return row


def _pending_proposal_row(proposal: RenameProposal) -> dict[str, Any]:
    row = _proposal_row_base(proposal)
    row["updated_at"] = proposal.updated_at
    return row


class SqlChangesReviewReader:
    """SQLAlchemy implementation of :class:`ChangesReviewReader`.

    Collaborators are injected by the compatibility facade so patches applied at
    ``phaze.services.review`` continue to intercept the same calls.
    """

    def __init__(
        self,
        *,
        get_review_collision_ids: Callable[[AsyncSession], Awaitable[set[str]]],
        proposal_review_digest: Callable[[RenameProposal], str],
        get_proposals_page: Callable[..., Awaitable[tuple[list[RenameProposal], Pagination]]],
        count_pending_above_confidence: Callable[..., Awaitable[int]],
        get_proposal_stats: Callable[[AsyncSession], Awaitable[ProposalStats]],
    ) -> None:
        self._get_review_collision_ids = get_review_collision_ids
        self._proposal_review_digest = proposal_review_digest
        self._get_proposals_page = get_proposals_page
        self._count_pending_above_confidence = count_pending_above_confidence
        self._get_proposal_stats = get_proposal_stats

    async def get_changes_review_page(
        self,
        session: AsyncSession,
        *,
        status: str,
        page: int,
        page_size: int,
        threshold: int = 90,
    ) -> ChangesReviewPage:
        active_status = status if status in {"all", *_CHANGES_STATUS_MAP} else "needs_review"
        try:
            async with session.begin_nested():
                stats = await _changes_review_stats(session)
                query = select(RenameProposal).options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile))
                if active_status != "all":
                    query = query.where(_tab_rows(active_status))
                filtered_total = getattr(stats, active_status) if active_status != "all" else stats.all
                if active_status == _SET_ASIDE_TAB:
                    filtered_total += stats.set_aside
                total_pages = max(1, (filtered_total + page_size - 1) // page_size)
                current_page = min(max(page, 1), total_pages)
                # phaze-lolyg: in the Blocked tab, set-aside rows sort after the real failures.
                order = (set_aside_proposal_clause().asc(),) if active_status == _SET_ASIDE_TAB else ()
                query = (
                    query.order_by(*order, RenameProposal.confidence.asc().nulls_first(), RenameProposal.id)
                    .offset((current_page - 1) * page_size)
                    .limit(page_size)
                )
                proposals = (await session.execute(query)).scalars().all()
                collision_ids = await self._get_review_collision_ids(session)
                notes = await _set_aside_notes(session, list(proposals))
                rows = [
                    _build_changes_review_row(
                        proposal, collision_ids, self._proposal_review_digest, threshold=threshold, set_aside=notes.get(proposal.id)
                    )
                    for proposal in proposals
                ]
                return ChangesReviewPage(
                    rows=rows,
                    pagination=Pagination(page=current_page, page_size=page_size, total=filtered_total),
                    stats=stats,
                )
        except Exception:
            logger.warning("changes_review_page_degraded", exc_info=True)
            return ChangesReviewPage(
                rows=[],
                pagination=Pagination(page=1, page_size=page_size, total=0),
                stats=ChangesReviewStats(all=0, needs_review=0, approved=0, blocked=0, rejected=0),
            )

    async def get_pending_proposal_rows(self, session: AsyncSession, *, confidence_threshold: float = 0.9) -> PendingProposalRows:
        try:
            async with session.begin_nested():
                proposals, pagination = await self._get_proposals_page(session, status="pending", page_size=200)
                high_confidence_pending = await self._count_pending_above_confidence(session, threshold=confidence_threshold)
                rows = [_pending_proposal_row(proposal) for proposal in proposals]
                return PendingProposalRows(rows=rows, total_pending=pagination.total, high_confidence_pending=high_confidence_pending)
        except Exception:
            logger.warning("pending_proposal_rows_degraded", exc_info=True)
            return PendingProposalRows(rows=[], total_pending=0, high_confidence_pending=0)

    async def get_proposal_workspace_page(
        self,
        session: AsyncSession,
        *,
        status: str,
        search: str,
        page: int,
        page_size: int,
        sort: object | None = None,
    ) -> ProposalWorkspacePage:
        try:
            async with session.begin_nested():
                proposals, pagination = await self._get_proposals_page(
                    session,
                    status=status,
                    search=search or None,
                    page=page,
                    page_size=page_size,
                    sort=sort,
                )
                stats = await self._get_proposal_stats(session)
                notes = await _set_aside_notes(session, list(proposals))
                rows = [{**_propose_workspace_row(proposal), "set_aside": proposal.id in notes} for proposal in proposals]
                return ProposalWorkspacePage(rows=rows, pagination=pagination, stats=stats)
        except Exception:
            logger.warning("proposal_workspace_page_degraded", exc_info=True)
            return ProposalWorkspacePage(
                rows=[],
                pagination=Pagination(page=1, page_size=page_size, total=0),
                stats=ProposalStats(total=0, pending=0, approved=0, executing=0, executed=0, rejected=0, failed=0, avg_confidence=None),
            )
