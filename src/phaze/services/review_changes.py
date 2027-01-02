"""Read models for the Changes Review, Rename/Move, and Propose operator workspaces."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol
import uuid

from sqlalchemy import and_, case, func, literal, or_, select
from sqlalchemy.orm import selectinload
import structlog

from phaze.models.agent import Agent
from phaze.models.dedup_resolution import DedupResolution
from phaze.models.file import FileRecord
from phaze.models.proposal import TERMINAL_STATUSES, ProposalStatus, RenameProposal
from phaze.schemas.agent_proposals import destination_display
from phaze.services.date_convention import CONTEXT_KEY as DATE_CONVENTION_CONTEXT_KEY
from phaze.services.destination_display import display_destination, owning_scan_root
from phaze.services.destination_validation import source_name_of, validate_proposed_destination
from phaze.services.proposal_persistence import LLM_MODEL_CONTEXT_KEY
from phaze.services.proposal_queries import Pagination, ProposalStats, changes_search_clause
from phaze.services.proposal_review_again import (
    AttemptEvidence,
    attempt_evidence,
    last_failure_text,
    maybe_moved_notice,
    model_reason,
    moved_elsewhere_notice,
    moved_notice,
)
from phaze.services.review_diff import extension_change
from phaze.services.stage_status import set_aside_marker_onclause, set_aside_proposal_clause, set_aside_proposal_flag


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Sequence

    from sqlalchemy import ColumnElement, Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.services.destination_validation import DestinationViolation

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
    # phaze-lolyg: rows for a copy set aside on the Duplicates page. Listed in the Blocked tab after the
    # failures, but counted apart, so they never raise a number that asks for the operator's attention.
    set_aside: int = 0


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


# phaze-lolyg: the SET-ASIDE OVERLAY. A pending or approved row for a copy set aside on the Duplicates page
# (``set_aside_proposal_clause``) is taken out of whatever tab the status map above gives it and shown in
# the Blocked tab, after the real failures. It is applied on top of the map, never written into it, so it
# holds whatever statuses each tab maps. A row in any other status keeps its own tab.
_SET_ASIDE_TAB = "blocked"


def _tab_members(label: str, set_aside: ColumnElement[bool] | None = None) -> ColumnElement[bool]:
    """The rows a tab COUNTS: its mapped statuses, less the set-aside rows (counted apart as ``set_aside``).

    ``set_aside`` defaults to the correlated :func:`set_aside_proposal_clause`; a statement outer-joined with
    :func:`set_aside_marker_onclause` passes the joined :func:`set_aside_proposal_flag` instead, so it tests one
    join per row rather than a subquery per row.
    """
    marked = set_aside_proposal_clause() if set_aside is None else set_aside
    return and_(RenameProposal.status.in_([status.value for status in _CHANGES_STATUS_MAP[label]]), ~marked)


def _tab_rows(label: str, set_aside: ColumnElement[bool] | None = None) -> ColumnElement[bool]:
    """The rows a tab LISTS: its counted rows, plus the set-aside rows in the Blocked tab. ``set_aside`` as for :func:`_tab_members`."""
    marked = set_aside_proposal_clause() if set_aside is None else set_aside
    if label == _SET_ASIDE_TAB:
        return or_(_tab_members(label, marked), marked)
    return _tab_members(label, marked)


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
    """THE WHERE of one Changes Review view (phaze-p0iy7): the tab's rows AND the search, each part optional.

    The tab's rows are :func:`_tab_rows`, so the set-aside overlay (phaze-lolyg) applies wherever this does. The
    statement must be outer-joined with :func:`set_aside_marker_onclause` (:func:`_with_set_aside_marker`): the
    overlay is tested on the joined marker, one join per row, never a subquery per row.

    The list reads it; the tab counts take the same search part (:func:`_changes_review_stats`), and the bulk preview
    and the bulk approve and reject writes take it from the same :func:`changes_search_clause`. One more filter (a
    destination folder) is one more part here. Grouping by folder (phaze-0dt94) is an ORDER BY, not a filter: it never adds a part, so
    the bulk writes need nothing from it.
    """
    parts: list[ColumnElement[bool]] = []
    if status in _CHANGES_STATUS_MAP:
        parts.append(_tab_rows(status, set_aside_proposal_flag()))
    search_part = changes_search_clause(search)
    if search_part is not None:
        parts.append(search_part)
    return tuple(parts)


def _with_set_aside_marker[S: Select[*tuple[Any, ...]]](stmt: S) -> S:
    """``stmt`` outer-joined to the set-aside marker. ``dedup_resolution.file_id`` is unique, so no row is added."""
    return stmt.outerjoin(DedupResolution, set_aside_marker_onclause())


async def _changes_review_stats(session: AsyncSession, search: str = "") -> ChangesReviewStats:
    """Each tab's count. With a search, the counts are of the MATCHING rows (phaze-p0iy7), from :func:`changes_filter`."""
    set_aside = set_aside_proposal_flag()
    count_stmt = select(
        func.count().label("all"),
        *(func.count(case((_tab_members(label, set_aside), 1))).label(label) for label in _CHANGES_STATUS_MAP),
        func.count(case((set_aside, 1))).label("set_aside"),
    ).select_from(RenameProposal.__table__.outerjoin(DedupResolution.__table__, set_aside_marker_onclause()))
    count_stmt = count_stmt.where(*changes_filter("all", search))
    aggregate = (await session.execute(count_stmt)).one()
    return ChangesReviewStats(all=aggregate.all, **{label: getattr(aggregate, label) for label in _CHANGES_STATUS_MAP}, set_aside=aggregate.set_aside)


async def proposal_belongs_to_tab(session: AsyncSession, proposal_id: uuid.UUID, tab: str) -> bool:
    """Whether ``tab`` lists this proposal now (phaze-kh2e6): the same :func:`changes_filter` the list reads, for one row.

    A tab that is not one of the tabs (or ``all``) lists every row, as the list itself does.
    """
    stmt = _with_set_aside_marker(select(RenameProposal.id)).where(RenameProposal.id == proposal_id, *changes_filter(tab))
    return (await session.execute(stmt)).first() is not None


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


async def set_aside_note(session: AsyncSession, proposal: RenameProposal) -> SetAsideNote | None:
    """The set-aside note for one proposal, or None when its copy is not set aside or it is not pending or approved.

    phaze-hlvrl.5: a row's answer to Approve, Undo or Edit uses this, so a copy set aside after the page loaded comes back
    shown as set aside (Blocked, no controls), the way the next page render lists it.
    """
    return (await _set_aside_notes(session, [proposal])).get(proposal.id)


async def _group_counts(session: AsyncSession, status: str, search: str, digests: Collection[str]) -> dict[str, int]:
    """``{digest: rows}`` of the whole folder under this tab and search, for the given digests: ONE grouped query."""
    if not digests:
        return {}
    stmt = (
        _with_set_aside_marker(select(_FOLDER_DIGEST.label("digest"), func.count().label("rows")).select_from(RenameProposal))
        .where(*changes_filter(status, search), _FOLDER_DIGEST.in_(tuple(digests)))
        .group_by(_FOLDER_DIGEST)
    )
    return {row.digest: row.rows for row in (await session.execute(stmt)).all()}


def proposal_reason(proposal: RenameProposal) -> str | None:
    """Why the proposer suggested this change: evidence for it, shown as "Why", never as a caution (phaze-5xnfk).

    phaze-gj5rw: never the error of a failed attempt, which an older FAILED row holds in ``reason``.
    """
    return model_reason(proposal)


def attempt_context(proposal: RenameProposal, evidence: AttemptEvidence | None) -> dict[str, Any]:
    """What a row says about earlier Execute attempts (phaze-gj5rw): the last error and where the file may already be.

    ``last_failure``: the error, shown apart from "Why". ``sent_back_note``: why Execute sent the row back instead of moving
    it (phaze-ys1oo). ``attempt_notice``: the sentence about a move phaze can prove,
    or one that may have happened with no proof. ``moved_to``: the proven destination of a PENDING row when it is the
    row's own, whose name and folder are then kept (edit refuses them, and the row offers no Edit). ``move_edit``: when
    the proven destination is NOT the row's own, the name and folder Edit is prefilled with on a PENDING row -- the one
    destination edit accepts (``{"filename": ..., "folder": ...}``).
    """
    status = ProposalStatus(proposal.status)
    moved_to = evidence.moved_to if evidence is not None else None
    elsewhere = evidence is not None and evidence.moved_elsewhere
    maybe_moved_to = evidence.maybe_moved_to if evidence is not None else None
    failed = status == ProposalStatus.FAILED
    own = destination_display(proposal.proposed_path or "", proposal.proposed_filename)
    notice = None
    if moved_to is not None:
        notice = moved_elsewhere_notice(moved_to, own, failed=failed) if elsewhere else moved_notice(moved_to, failed=failed)
    elif maybe_moved_to is not None:
        notice = maybe_moved_notice(maybe_moved_to, proposal.file.current_path)
    pending = status == ProposalStatus.PENDING
    move_edit = None
    if pending and moved_to is not None and elsewhere:
        folder, _, filename = moved_to.rpartition("/")
        move_edit = {"filename": filename, "folder": folder}
    return {
        "last_failure": last_failure_text(proposal),
        "moved_to": moved_to if pending and not elsewhere else None,
        "move_edit": move_edit,
        "attempt_notice": notice,
        "sent_back_note": sent_back_note(proposal),
    }


SENT_BACK_NOTES: dict[str, str] = {
    "content_changed": "Not moved: Execute found that this file's content changed after it was approved, so it came back for review.",
    "approval_unrecorded": "Not moved: phaze has no record of which content of this file was approved, so Execute could not check it"
    " and sent it back for review.",
}
"""What a row Execute sent back says, per ``proposals.sent_back_reason`` (phaze-ys1oo). Approving it again approves the file as it is now."""


def sent_back_note(proposal: RenameProposal) -> str | None:
    """The note of a PENDING row Execute sent back instead of moving it (phaze-ys1oo), else ``None``.

    ``sent_back_reason`` is cleared by the next approval, edit, rejection, undo or new proposal text, so the note goes with it. An
    unknown reason (a later phaze's, read by this one) still says the row was sent back, without claiming why.
    """
    if ProposalStatus(proposal.status) != ProposalStatus.PENDING or proposal.sent_back_reason is None:
        return None
    return SENT_BACK_NOTES.get(proposal.sent_back_reason, "Not moved: Execute sent this file back for review.")


class EvidenceFact(NamedTuple):
    """One input phaze read or measured for a proposal, with where it came from (phaze-jep00, review R2 F3)."""

    label: str
    value: str
    source: str


INPUT_CONTEXT_KEY = "input_context"
"""``context_used`` key holding exactly what phaze sent the model for this file.

``store_proposals`` writes it from the per-file context ``tasks/proposal.py`` builds BEFORE the model is called
(``build_file_context``: the file's tags and analysis; then the reviewed tracklist or release source, the Discogs match
the operator accepted, the date read from the name, and companion text). Nothing the model returns is written into it;
the model's own reading (``artist``, ``date``, ``event_name`` ... at the top level of ``context_used``) sits beside it
and is never shown as evidence. It has been written with every proposal since the first proposal code (Phase 6).
"""

_SOURCE_KINDS = {"tracklist": "Tracklist", "release_metadata": "Release notes"}
_TAG_FIELDS = ("artist", "title", "album", "year")


def _joined(values: dict[str, Any], fields: Sequence[str]) -> str:
    return " · ".join(f"{field} {values[field]}" for field in fields if values.get(field) not in (None, ""))


def proposal_evidence(proposal: RenameProposal) -> tuple[EvidenceFact, ...] | None:
    """What phaze read or measured for this proposal, each fact labelled with its source. ``None``: nothing was saved.

    Read from ``context_used["input_context"]`` only (see :data:`INPUT_CONTEXT_KEY`). A row without it says no evidence
    was saved; it never falls back to the model's values, which would present the model's output as evidence. File
    tags are what the file says about itself, not proof, and are labelled so.
    """
    context = (proposal.context_used or {}).get(INPUT_CONTEXT_KEY)
    if not isinstance(context, dict):
        return None
    facts: list[EvidenceFact] = []
    tags = context.get("tags")
    tag_text = _joined(tags, _TAG_FIELDS) if isinstance(tags, dict) else ""
    facts.append(EvidenceFact("File tags", tag_text or "none", "what the file's own tags say, not checked" if tag_text else "no tags were read"))
    sources = context.get("reviewed_source_evidence")
    source_tags = context.get("reviewed_source_tags")
    if isinstance(sources, list | tuple) and sources:
        kinds = [_SOURCE_KINDS.get(str(item.get("kind")), "Source") for item in sources if isinstance(item, dict)] or ["Source"]
        values = _joined(source_tags, ("artist", "title", "year")) if isinstance(source_tags, dict) else ""
        facts.append(EvidenceFact(" and ".join(dict.fromkeys(kinds)), values or "selected", "the source you reviewed and selected"))
    else:
        facts.append(EvidenceFact("Tracklist", "none", "no reviewed tracklist was selected"))
    discogs = context.get("reviewed_discogs_evidence")
    if isinstance(discogs, dict) and discogs.get("id"):
        text = " - ".join(str(discogs[field]) for field in ("artist", "title") if discogs.get(field))
        if discogs.get("year"):
            text = f"{text} ({discogs['year']})" if text else str(discogs["year"])
        facts.append(EvidenceFact("Discogs", text or "matched", "the Discogs match you accepted"))
    date = context.get(DATE_CONVENTION_CONTEXT_KEY)
    if isinstance(date, dict) and date.get("date"):
        where = "folder" if date.get("origin") == "folder" else "file"
        if date.get("source") == "release_group_convention":
            supporting, contradicting = date.get("supporting_count") or 0, date.get("contradicting_count") or 0
            source = f"read from the {where} name ({date.get('raw')}), its order learned from {supporting:,} agreeing and {contradicting:,} contradicting names"
        else:
            source = f"read from the {where} name ({date.get('raw')})"
        facts.append(EvidenceFact("Date", str(date["date"]), source))
    return tuple(facts)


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
    """``(old, new)`` suffixes when this proposal changes the file's extension to an allowed spelling of it.

    phaze-jep00 (review R2 F10): a change the extension rule refuses is said once, by the row's "Blocked" line, so it
    is not also reported here.
    """
    change = extension_change(proposal.file.original_filename, proposal.proposed_filename)
    if change is None or any(violation.code.startswith("filename.extension") for violation in _live_violations(proposal)):
        return None
    return change


def current_folder(proposal: RenameProposal) -> str:
    """The folder the file is in now, shown beside its new path so two files with one name stay distinguishable."""
    return proposal.file.current_path.rpartition("/")[0] or "/"


def destination_violation_messages(proposal: RenameProposal) -> list[str]:
    """Each name or folder rule a live proposal breaks, as the sentence its row shows (phaze-vecbf).

    Operator decision "Block at approve" (2026-12-14, epic phaze-9sftf): a stored row that breaks a rule stays, shows why, and
    cannot be approved, singly or in bulk, until it is edited. A terminal row is a record of what
    happened and is not judged. Needs ``proposal.file`` loaded.
    """
    return [violation.message for violation in _live_violations(proposal)]


def _live_violations(proposal: RenameProposal) -> Sequence[DestinationViolation]:
    if ProposalStatus(proposal.status) in TERMINAL_STATUSES:
        return ()
    return validate_proposed_destination(proposal.proposed_filename, proposal.proposed_path, source_name_of(proposal.file.current_path))


COLLISION_CONFLICT_MESSAGE = "Destination collides with another pending or approved operation; approval is blocked."
"""What a row says when its destination is another reserving row's too: the page render and an edit's row swap (phaze-ijym2)."""


def _build_changes_review_row(
    proposal: RenameProposal,
    collision_ids: set[str],
    proposal_review_digest: Callable[[RenameProposal], str],
    *,
    threshold: int = 90,
    set_aside: SetAsideNote | None = None,
    scan_roots: Sequence[str] = (),
    evidence: AttemptEvidence | None = None,
) -> dict[str, Any]:
    raw_status = ProposalStatus(proposal.status)
    review_status = _SET_ASIDE_TAB if set_aside is not None else _REVIEW_STATUS_FOR[raw_status]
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
        "current_folder": current_folder(proposal),
        "evidence": proposal_evidence(proposal),
        "scan_root": scan_root_text(proposal, scan_roots),
        "extension_change": extension_change_for(proposal),
        "reason": proposal_reason(proposal),
        "confidence": proposal.confidence,
        "status": review_status,
        "raw_status": proposal.status,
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
        **attempt_context(proposal, evidence),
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
                query = _with_set_aside_marker(
                    select(RenameProposal).options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile))
                ).where(*changes_filter(active_status, search))
                filtered_total = getattr(stats, active_status) if active_status != "all" else stats.all
                if active_status == _SET_ASIDE_TAB:
                    filtered_total += stats.set_aside
                total_pages = max(1, (filtered_total + page_size - 1) // page_size)
                current_page = min(max(page, 1), total_pages)
                if sort is None:
                    order: tuple[Any, ...] = (RenameProposal.confidence.asc().nulls_first(),)
                else:
                    # The old-name key orders by a files column; files.id is the NOT NULL foreign key, so the join keeps every row.
                    query = query.join(FileRecord, FileRecord.id == RenameProposal.file_id)
                    order = sort.order_by()
                folder_sorted = sort is not None and getattr(sort, "key", None) == "folder"
                if group_by_folder and not folder_sorted:
                    order = (FOLDER_KEY.asc(), *order)
                if active_status == _SET_ASIDE_TAB:
                    # phaze-lolyg: in the Blocked tab, set-aside rows sort after the real failures. The key goes after the
                    # folder key when there is one, so a folder stays one run of rows (its heading and count stay whole).
                    folder_keys = 1 if group_by_folder or folder_sorted else 0
                    order = (*order[:folder_keys], set_aside_proposal_flag().asc(), *order[folder_keys:])
                offset = (current_page - 1) * page_size
                lead = 1 if group_by_folder and offset > 0 else 0
                fetch = page_size + lead + (1 if group_by_folder else 0)
                query = query.order_by(*order, RenameProposal.id).offset(offset - lead).limit(fetch)
                fetched = list((await session.execute(query)).scalars().all())
                proposals = fetched[lead : lead + page_size]
                previous = fetched[0] if lead and proposals else None
                following = fetched[lead + page_size] if len(fetched) > lead + page_size else None
                collision_ids = await self._get_review_collision_ids(session)
                notes = await _set_aside_notes(session, list(proposals))
                evidence = await attempt_evidence(session, proposals)
                roots = await agent_scan_roots(session, {proposal.file.agent_id for proposal in proposals})
                rows = [
                    _build_changes_review_row(
                        proposal,
                        collision_ids,
                        self._proposal_review_digest,
                        threshold=threshold,
                        set_aside=notes.get(proposal.id),
                        scan_roots=roots.get(proposal.file.agent_id, ()),
                        evidence=evidence.get(proposal.id),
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
            # phaze-lolyg: a set-aside copy's proposal says so here too, under the tab the list shows it in (Blocked).
            notes = await _set_aside_notes(session, [shown])
            evidence = await attempt_evidence(session, [shown])
            row = _build_changes_review_row(
                shown,
                collision_ids,
                self._proposal_review_digest,
                threshold=threshold,
                set_aside=notes.get(shown.id),
                scan_roots=roots.get(shown.file.agent_id, ()),
                evidence=evidence.get(shown.id),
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
