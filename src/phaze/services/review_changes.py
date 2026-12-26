"""Read models for the Changes Review, Rename/Move, and Propose operator workspaces."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol
import uuid

from sqlalchemy import case, func, literal, select
from sqlalchemy.orm import selectinload
import structlog

from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import TERMINAL_STATUSES, ProposalStatus, RenameProposal
from phaze.services.destination_display import display_destination, owning_scan_root
from phaze.services.destination_validation import source_name_of, validate_proposed_destination
from phaze.services.proposal_queries import Pagination, ProposalStats, changes_search_clause
from phaze.services.review_diff import extension_change


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Sequence

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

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
    executed: int
    blocked: int
    rejected: int


class ChangesReviewPage(NamedTuple):
    """One bounded Changes Review page and its corpus-wide status counts.

    ``stats`` is ``None`` when the read failed (phaze-3n885): the counts are unknown and render as a dash, never as 0.
    Grouped by folder (phaze-0dt94), each row also carries ``group_key``, ``group_display`` and ``group_count`` (the whole
    folder under this tab and search), and the first and last rows say ``group_continued_from_previous`` and
    ``group_continues_on_next``. They ride on the rows so this tuple keeps the three fields every consumer unpacks.
    """

    rows: list[dict[str, Any]]
    pagination: Pagination
    stats: ChangesReviewStats | None


class ChangesFilePage(NamedTuple):
    """What ``/s/rename?file=<id>`` shows (phaze-0dt94): one file's proposal, or the plain reason there is none.

    ``outcome`` is ``found``, ``no_proposal`` (the file exists, nothing was proposed for it), ``unknown_file`` (a
    well-formed id no file has) or ``malformed`` (not an id at all), ``unreadable`` (the read failed). ``tab`` is the Changes Review tab the shown
    proposal belongs to; ``others`` is how many OTHER proposals the file has.
    """

    outcome: str
    rows: list[dict[str, Any]]
    tab: str | None = None
    others: int = 0


class ProposalWorkspacePage(NamedTuple):
    """One filtered Propose page and the tab counts from the same read boundary."""

    rows: list[dict[str, Any]]
    pagination: Pagination
    stats: ProposalStats


class SortOrder(Protocol):
    """A resolved sort, as the reader needs it: the ORDER BY of a whitelisted column (``column_sort.SortState``).

    Stated here as a port so this capability module never imports a router (``test_review_module_boundaries``).
    """

    def order_by(self) -> tuple[Any, ...]: ...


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
        search: str = "",
        sort: SortOrder | None = None,
        group_by_folder: bool = False,
    ) -> ChangesReviewPage: ...

    async def get_changes_review_stats(self, session: AsyncSession, *, search: str = "") -> ChangesReviewStats | None: ...

    async def get_changes_file_page(self, session: AsyncSession, raw_file_id: str, *, threshold: int = 90) -> ChangesFilePage: ...

    async def get_changes_group_counts(
        self, session: AsyncSession, *, status: str, search: str, digests: Collection[str]
    ) -> dict[str, int] | None: ...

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


# ADR-0008 (changes review approval boundary), as amended by phaze-mt925: *Approved* is only the rows still
# waiting to be moved, the count the Execute page shows. A row a running batch has claimed (EXECUTING,
# phaze-jm3z5) or that is done (EXECUTED) sits under its own tab, "executed", labelled "Moving or moved".
# Every ProposalStatus member is mapped here; _REVIEW_STATUS_FOR is total over the enum, so a status
# added later fails loudly at import rather than falling through to a default bucket.
_CHANGES_STATUS_MAP: dict[str, tuple[ProposalStatus, ...]] = {
    "needs_review": (ProposalStatus.PENDING,),
    "approved": (ProposalStatus.APPROVED,),
    "executed": (ProposalStatus.EXECUTING, ProposalStatus.EXECUTED),
    "blocked": (ProposalStatus.FAILED,),
    "rejected": (ProposalStatus.REJECTED,),
}
CHANGES_TABS: tuple[tuple[str, str], ...] = (
    ("all", "All"),
    ("needs_review", "Needs Review"),
    ("approved", "Approved"),
    ("executed", "Moving or moved"),
    ("blocked", "Blocked"),
    ("rejected", "Rejected"),
)
"""Every Changes Review tab, in order, as ``(status, label)``: the one list the page, the counts refresh and the bulk preview read."""
CHANGES_TAB_KEYS: tuple[str, ...] = tuple(key for key, _label in CHANGES_TABS)
_REVIEW_STATUS_FOR: dict[ProposalStatus, str] = {status: label for label, statuses in _CHANGES_STATUS_MAP.items() for status in statuses}
if set(_REVIEW_STATUS_FOR) != set(ProposalStatus):  # pragma: no cover - an import-time guard; the enum test proves it holds
    raise RuntimeError(f"_CHANGES_STATUS_MAP does not map {sorted(set(ProposalStatus) - set(_REVIEW_STATUS_FOR))}")


FOLDER_KEY = func.coalesce(RenameProposal.proposed_path, literal(""))
"""The destination folder a proposal groups under; a rename in place (no folder) is ``""``. The Folder sort orders by it too."""
GROUP_DIGEST_LENGTH = 12
_FOLDER_DIGEST = func.substr(func.md5(FOLDER_KEY), 1, GROUP_DIGEST_LENGTH)


def group_digest(folder_key: str) -> str:
    """A short, stable stand-in for a folder: the heading's id and what the live-count refresh sends instead of the name.

    The first 12 hex digits of the key's MD5 (``usedforsecurity=False``: an identifier, not a secret), computed in
    SQL as ``substr(md5(key), 1, 12)`` too, so the server matches a digest without a folder name ever being in a URL
    or an access log. Two stored keys that only LOOK alike (a composed and a decomposed accent) are two groups: stored
    data is not normalized here.
    """
    return hashlib.md5(folder_key.encode(), usedforsecurity=False).hexdigest()[:GROUP_DIGEST_LENGTH]


def changes_filter(status: str, search: str = "") -> tuple[ColumnElement[bool], ...]:
    """THE WHERE of one Changes Review view (phaze-p0iy7): the tab's statuses AND the search, each part optional.

    The list reads it; the tab counts take the same search part (:func:`_changes_review_stats`), and the bulk preview
    and the bulk approve and reject writes take it from the same :func:`changes_search_clause`. One more filter (a
    destination folder) is one more part here. Grouping by folder (phaze-0dt94) is an ORDER BY, not a filter: it never adds a part, so
    the bulk writes need nothing from it.
    """
    parts: list[ColumnElement[bool]] = []
    if status in _CHANGES_STATUS_MAP:
        parts.append(RenameProposal.status.in_(tuple(one.value for one in _CHANGES_STATUS_MAP[status])))
    search_part = changes_search_clause(search)
    if search_part is not None:
        parts.append(search_part)
    return tuple(parts)


async def _changes_review_stats(session: AsyncSession, search: str = "") -> ChangesReviewStats:
    """Each tab's count. With a search, the counts are of the MATCHING rows (phaze-p0iy7), from :func:`changes_filter`."""
    count_stmt = select(
        func.count().label("all"),
        func.count(case((RenameProposal.status == ProposalStatus.PENDING.value, 1))).label("needs_review"),
        func.count(case((RenameProposal.status.in_([status.value for status in _CHANGES_STATUS_MAP["approved"]]), 1))).label("approved"),
        func.count(case((RenameProposal.status.in_([status.value for status in _CHANGES_STATUS_MAP["executed"]]), 1))).label("executed"),
        func.count(case((RenameProposal.status == ProposalStatus.FAILED.value, 1))).label("blocked"),
        func.count(case((RenameProposal.status == ProposalStatus.REJECTED.value, 1))).label("rejected"),
    ).select_from(RenameProposal)
    count_stmt = count_stmt.where(*changes_filter("all", search))
    aggregate = (await session.execute(count_stmt)).one()
    return ChangesReviewStats(
        all=aggregate.all,
        needs_review=aggregate.needs_review,
        approved=aggregate.approved,
        executed=aggregate.executed,
        blocked=aggregate.blocked,
        rejected=aggregate.rejected,
    )


async def _group_counts(session: AsyncSession, status: str, search: str, digests: Collection[str]) -> dict[str, int]:
    """``{digest: rows}`` of the whole folder under this tab and search, for the given digests: ONE grouped query."""
    if not digests:
        return {}
    stmt = (
        select(_FOLDER_DIGEST.label("digest"), func.count().label("rows"))
        .where(*changes_filter(status, search), _FOLDER_DIGEST.in_(tuple(digests)))
        .group_by(_FOLDER_DIGEST)
    )
    return {row.digest: row.rows for row in (await session.execute(stmt)).all()}


def _changes_review_warnings(proposal: RenameProposal, *, threshold: int = 90, include_confidence: bool = True) -> list[str]:
    warnings: list[str] = []
    if include_confidence and proposal.confidence is None:
        warnings.append("Confidence unavailable; individual review required.")
    elif include_confidence and proposal.confidence is not None and proposal.confidence < threshold / 100:
        warnings.append(f"Below the {threshold}% bulk-approval threshold; individual review required.")
    if proposal.proposed_path is None:
        warnings.append("No destination change; the file will be renamed in its current directory.")
    return warnings


def proposal_reason(proposal: RenameProposal) -> str | None:
    """Why the proposer suggested this change: evidence for it, shown as "Why", never as a caution (phaze-5xnfk)."""
    return proposal.reason or None


async def agent_scan_roots(session: AsyncSession, agent_ids: set[str]) -> dict[str, list[str]]:
    """Each agent's configured scan roots, for naming the root a destination lands under."""
    if not agent_ids:
        return {}
    rows = (await session.execute(select(Agent.id, Agent.scan_roots).where(Agent.id.in_(agent_ids)))).all()
    return {row.id: list(row.scan_roots or []) for row in rows}


def destination_display_for(proposal: RenameProposal, scan_roots: Sequence[str]) -> str:
    """``<scan root>/<folder>/<name>`` for the row, via the one display rule the preview and Execute dialog share."""
    return display_destination(proposal.file.current_path, proposal.proposed_path, proposal.proposed_filename, scan_roots)


def scan_root_text(proposal: RenameProposal, scan_roots: Sequence[str]) -> str | None:
    """The scan root the row's folder is relative to, shown as fixed text before the Edit folder input (phaze-ijym2)."""
    root = owning_scan_root(proposal.file.current_path, scan_roots)
    return None if root is None else str(root)


def extension_change_for(proposal: RenameProposal) -> tuple[str, str] | None:
    """``(old, new)`` suffixes when this proposal changes the file's extension."""
    return extension_change(proposal.file.original_filename, proposal.proposed_filename)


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


COLLISION_CONFLICT_MESSAGE = "Destination collides with another pending or approved operation; approval is blocked."
"""What a row says when its destination is another reserving row's too: the page render and an edit's row swap (phaze-ijym2)."""


def _build_changes_review_row(
    proposal: RenameProposal,
    collision_ids: set[str],
    proposal_review_digest: Callable[[RenameProposal], str],
    *,
    threshold: int = 90,
    scan_roots: Sequence[str] = (),
) -> dict[str, Any]:
    raw_status = ProposalStatus(proposal.status)
    review_status = _REVIEW_STATUS_FOR[raw_status]
    conflicts = [COLLISION_CONFLICT_MESSAGE] if str(proposal.id) in collision_ids else []
    violations = destination_violation_messages(proposal)
    return {
        "id": proposal.id,
        "file_id": proposal.file_id,
        "filename": proposal.file.original_filename,
        "current_path": proposal.file.current_path,
        "proposed_filename": proposal.proposed_filename,
        "proposed_path": proposal.proposed_path,
        "destination_display": destination_display_for(proposal, scan_roots),
        "scan_root": scan_root_text(proposal, scan_roots),
        "extension_change": extension_change_for(proposal),
        "reason": proposal_reason(proposal),
        "confidence": proposal.confidence,
        "status": review_status,
        "raw_status": proposal.status,
        "warnings": _changes_review_warnings(proposal, threshold=threshold),
        "other_warnings": _changes_review_warnings(proposal, threshold=threshold, include_confidence=False),
        "conflicts": conflicts,
        "violations": violations,
        "bulk_eligible": (
            raw_status == ProposalStatus.PENDING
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
        search: str = "",
        sort: SortOrder | None = None,
        group_by_folder: bool = False,
    ) -> ChangesReviewPage:
        """One page of the view: tab, search (phaze-p0iy7) and sort, with the tab counts of the same search.

        ``sort`` is a RESOLVED ``CHANGES_SORT`` state (``routers/proposal_sort.py``); ``None`` is the default order,
        lowest confidence first with no confidence before any. The proposal id is always the last key, so a page
        boundary never splits or repeats rows that tie.

        ``group_by_folder`` (phaze-0dt94) makes the folder the FIRST key: folders always A to Z, then the chosen sort
        inside each folder, then the id. When the sort IS the folder, its direction applies to the folders. The page
        is read with one row either side, so each end can say whether its group continues across the page break, and
        the group counts (whole group under this tab and search, not this page's share) come from ONE grouped query.
        """
        active_status = status if status in {"all", *_CHANGES_STATUS_MAP} else "needs_review"
        try:
            async with session.begin_nested():
                stats = await _changes_review_stats(session, search)
                query = (
                    select(RenameProposal)
                    .options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile))
                    .where(*changes_filter(active_status, search))
                )
                filtered_total = getattr(stats, active_status) if active_status != "all" else stats.all
                total_pages = max(1, (filtered_total + page_size - 1) // page_size)
                current_page = min(max(page, 1), total_pages)
                if sort is None:
                    order: tuple[Any, ...] = (RenameProposal.confidence.asc().nulls_first(),)
                else:
                    # The old-name key orders by a files column; files.id is the NOT NULL foreign key, so the join keeps every row.
                    query = query.join(FileRecord, FileRecord.id == RenameProposal.file_id)
                    order = sort.order_by()
                if group_by_folder and not (sort is not None and getattr(sort, "key", None) == "folder"):
                    order = (FOLDER_KEY.asc(), *order)
                offset = (current_page - 1) * page_size
                lead = 1 if group_by_folder and offset > 0 else 0
                fetch = page_size + lead + (1 if group_by_folder else 0)
                query = query.order_by(*order, RenameProposal.id).offset(offset - lead).limit(fetch)
                fetched = list((await session.execute(query)).scalars().all())
                proposals = fetched[lead : lead + page_size]
                previous = fetched[0] if lead and proposals else None
                following = fetched[lead + page_size] if len(fetched) > lead + page_size else None
                collision_ids = await self._get_review_collision_ids(session)
                roots = await agent_scan_roots(session, {proposal.file.agent_id for proposal in proposals})
                rows = [
                    _build_changes_review_row(
                        proposal, collision_ids, self._proposal_review_digest, threshold=threshold, scan_roots=roots.get(proposal.file.agent_id, ())
                    )
                    for proposal in proposals
                ]
                if group_by_folder:
                    for row, proposal in zip(rows, proposals, strict=True):
                        row["group_key"] = proposal.proposed_path or ""
                        row["group_display"] = display_destination(
                            proposal.file.current_path, proposal.proposed_path, "", roots.get(proposal.file.agent_id, ())
                        ).rstrip("/")
                    counts = await _group_counts(session, active_status, search, {group_digest(row["group_key"]) for row in rows})
                    for row in rows:
                        row["group_count"] = counts.get(group_digest(row["group_key"]))
                    if rows:
                        rows[0]["group_continued_from_previous"] = previous is not None and (previous.proposed_path or "") == rows[0]["group_key"]
                        rows[-1]["group_continues_on_next"] = following is not None and (following.proposed_path or "") == rows[-1]["group_key"]
                return ChangesReviewPage(
                    rows=rows,
                    pagination=Pagination(page=current_page, page_size=page_size, total=filtered_total),
                    stats=stats,
                )
        except Exception:
            logger.warning("changes_review_page_degraded", exc_info=True)
            return ChangesReviewPage(rows=[], pagination=Pagination(page=1, page_size=page_size, total=0), stats=None)

    async def get_changes_review_stats(self, session: AsyncSession, *, search: str = "") -> ChangesReviewStats | None:
        """The page's status counts alone, read live, or ``None`` when the read failed.

        phaze-3n885: the counts refresh a row action asks for. One aggregate over the proposals (about 5 ms at 12,000).
        phaze-p0iy7: with ``search``, the counts of the matching rows, the numbers the searched tabs show.
        """
        try:
            async with session.begin_nested():
                return await _changes_review_stats(session, search)
        except Exception:
            logger.warning("changes_review_stats_degraded", exc_info=True)
            return None

    async def get_changes_group_counts(self, session: AsyncSession, *, status: str, search: str, digests: Collection[str]) -> dict[str, int] | None:
        """Live heading counts for the folders named by ``digests``; ``None`` when the read failed (the headings then keep what they show)."""
        try:
            async with session.begin_nested():
                return await _group_counts(session, status if status in {"all", *_CHANGES_STATUS_MAP} else "needs_review", search, digests)
        except Exception:
            logger.warning("changes_group_counts_degraded", exc_info=True)
            return None

    async def get_changes_file_page(self, session: AsyncSession, raw_file_id: str, *, threshold: int = 90) -> ChangesFilePage:
        """The proposal for one file, whatever its status (phaze-0dt94): the pending one if there is one, else the newest.

        A malformed id, a well-formed id no file has, and a file with no proposal are three plain outcomes, never an error.
        With several proposals the order is fixed (pending first, then ``created_at`` newest first, then id), and ``others``
        counts the others. A read that raised is a fourth outcome, ``unreadable``: said plainly, never a 500.
        """
        try:
            file_id = uuid.UUID(raw_file_id.strip())
        except ValueError:
            return ChangesFilePage(outcome="malformed", rows=[])
        try:
            return await self._file_page(session, file_id, threshold)
        except Exception:
            logger.warning("changes_file_page_degraded", exc_info=True)
            return ChangesFilePage(outcome="unreadable", rows=[])

    async def _file_page(self, session: AsyncSession, file_id: uuid.UUID, threshold: int) -> ChangesFilePage:
        async with session.begin_nested():
            if (await session.execute(select(FileRecord.id).where(FileRecord.id == file_id))).first() is None:
                return ChangesFilePage(outcome="unknown_file", rows=[])
            ordered = (
                select(RenameProposal)
                .options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile))
                .where(RenameProposal.file_id == file_id)
                .order_by(
                    case((RenameProposal.status == ProposalStatus.PENDING.value, 0), else_=1),
                    RenameProposal.created_at.desc(),
                    RenameProposal.id.desc(),
                )
            )
            found = list((await session.execute(ordered)).scalars().all())
            if not found:
                return ChangesFilePage(outcome="no_proposal", rows=[])
            shown = found[0]
            collision_ids = await self._get_review_collision_ids(session)
            roots = await agent_scan_roots(session, {shown.file.agent_id})
            row = _build_changes_review_row(
                shown, collision_ids, self._proposal_review_digest, threshold=threshold, scan_roots=roots.get(shown.file.agent_id, ())
            )
            return ChangesFilePage(outcome="found", rows=[row], tab=row["status"], others=len(found) - 1)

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
                rows = [_proposal_row_base(proposal) for proposal in proposals]
                return ProposalWorkspacePage(rows=rows, pagination=pagination, stats=stats)
        except Exception:
            logger.warning("proposal_workspace_page_degraded", exc_info=True)
            return ProposalWorkspacePage(
                rows=[],
                pagination=Pagination(page=1, page_size=page_size, total=0),
                stats=ProposalStats(total=0, pending=0, approved=0, executing=0, executed=0, rejected=0, failed=0, avg_confidence=None),
            )
