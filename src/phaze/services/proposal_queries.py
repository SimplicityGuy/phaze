"""Query service for proposal list page -- pagination, filtering, stats."""

from __future__ import annotations

from dataclasses import dataclass
import enum
import hashlib
import json
import math
from typing import TYPE_CHECKING, Any, Final, Literal
import unicodedata

from sqlalchemy import ARRAY, DateTime, String, and_, bindparam, case, column, func, literal_column, or_, select, update, values
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from phaze.models.dedup_resolution import DedupResolution
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.destination_validation import source_name_of, validate_proposed_destination
from phaze.services.like_escape import LIKE_ESCAPE_CHAR, like_wildcard
from phaze.services.stage_status import (
    dedup_resolved_clause,
    is_file_set_aside,
    set_aside_marker_onclause,
    set_aside_proposal_clause,
    set_aside_proposal_flag,
)


if TYPE_CHECKING:
    from collections.abc import Collection, Iterable
    import datetime as datetime_mod
    import uuid as uuid_mod

    from sqlalchemy import ColumnElement, Executable
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.routers.column_sort import SortState

from phaze.services.collision import get_review_collision_ids


class ProposalTransitionError(Exception):
    """A proposal status write blocked by the documented state machine (phaze-uu17).

    Carries the current and attempted statuses so routers can translate it into a
    409 without re-querying. Terminal EXECUTED/FAILED rows (the authoritative record
    that a rename was applied) must never be flipped back to pending/approved/rejected.
    """

    def __init__(self, current_status: str, attempted_status: str) -> None:
        super().__init__(f"illegal transition {current_status} -> {attempted_status}")
        self.current_status = current_status
        self.attempted_status = attempted_status


class ProposalPendingConflictError(Exception):
    """Reverting a proposal to PENDING would violate the one-pending-per-file index (phaze-uu17)."""

    def __init__(self, proposal_id: str) -> None:
        super().__init__(f"file already has a pending proposal (proposal {proposal_id})")
        self.proposal_id = proposal_id


class ProposalStaleWriteError(Exception):
    """A single-proposal status write blocked because the row changed since it was rendered (phaze-exivg).

    ``update_proposal_status`` used to fold only the from-status into its conditional UPDATE's WHERE
    clause. ``store_proposals`` is an idempotent upsert that overwrites an existing PENDING row's
    content in place on a replayed ``generate_proposals`` (a SAQ retry, or ``recover_orphaned_work``'s
    verbatim ledger replay) -- same id, same status, new ``proposed_filename`` / ``proposed_path`` /
    ``confidence``. A row rewritten between the operator's page render and their Approve click still
    satisfied the status-only WHERE, so the write could commit content the operator never saw --
    exactly the TOCTOU class phaze-p35v closed for the confidence half of the bulk-approve predicate.

    Callers that pass ``expected_updated_at`` fold it into the SAME conditional UPDATE (one
    statement, no snapshot-then-write gap): the write only ever commits against the row's CURRENT
    ``updated_at`` at the moment it runs. This is raised when the row exists, is in an allowed
    from-state, but its live ``updated_at`` no longer matches the caller's token -- the router
    translates it into a 409 telling the operator to reload and re-review, instead of silently
    approving the swapped-in content.
    """

    def __init__(self, proposal_id: str) -> None:
        super().__init__(f"proposal {proposal_id} changed since it was loaded -- reload to re-review")
        self.proposal_id = proposal_id


class ProposalSetAsideError(Exception):
    """An approve refused because the proposal's file was set aside on the Duplicates page (phaze-lolyg).

    The check is a predicate of the approve's own conditional UPDATE, so a copy set aside after the page
    rendered is refused at the write. The proposal itself is untouched: undoing the group on the
    Duplicates page makes it approvable again exactly as it was.
    """

    def __init__(self, proposal_id: str) -> None:
        super().__init__(f"proposal {proposal_id} is for a copy that was set aside on the Duplicates page; undo the group there to review it again")
        self.proposal_id = proposal_id


class _ClearField(enum.Enum):
    """The one value of :data:`CLEAR_FIELD`."""

    CLEAR = "clear"


CLEAR_FIELD: Final = _ClearField.CLEAR
"""Pass as ``proposed_path`` to :func:`update_proposal_fields` to store NULL ("rename in place", phaze-ijym2).

``None`` there means "not supplied, leave the column alone" -- the meaning every caller already relied
on -- so clearing the folder needs a value of its own rather than a reinterpreted ``None``.
"""


class ProposalEditRefusedError(Exception):
    """A field-edit write blocked because the row is no longer editable (phaze-3mru).

    :func:`update_proposal_fields` has no "attempted status" -- an edit doesn't transition
    ``status`` at all -- so reusing :class:`ProposalTransitionError` there meant passing the row's
    CURRENT status as both the current and the attempted value, producing a self-contradictory 409
    detail like "illegal transition approved -> approved". This carries only the current status and
    names the refusal for what it is.
    """

    def __init__(self, current_status: str) -> None:
        super().__init__(f"edit refused: proposal is {current_status}, only PENDING rows are editable")
        self.current_status = current_status


@dataclass
class Pagination:
    """Pagination metadata for a page of results."""

    page: int
    page_size: int
    total: int

    @property
    def total_pages(self) -> int:
        """Total number of pages."""
        if self.total == 0:
            return 1
        return math.ceil(self.total / self.page_size)

    @property
    def has_prev(self) -> bool:
        """Whether a previous page exists."""
        return self.page > 1

    @property
    def has_next(self) -> bool:
        """Whether a next page exists."""
        return self.page < self.total_pages

    @property
    def start(self) -> int:
        """1-based index of the first item on this page."""
        if self.total == 0:
            return 0
        return (self.page - 1) * self.page_size + 1

    @property
    def end(self) -> int:
        """1-based index of the last item on this page."""
        return min(self.page * self.page_size, self.total)


@dataclass
class ProposalStats:
    """Aggregate statistics for proposals.

    ``executed`` is its OWN count, not folded into ``approved`` (phaze-te2g3, ADR-0008 (changes review approval boundary) amendment).

    ADR-0008 (changes review approval boundary) maps the operator state *Approved* onto persisted ``approved`` OR ``executed``, and
    the obvious reading of that table is that ``approved`` here should be the union. It is
    deliberately not, and the reason is that this dataclass feeds the Execute stage, where the
    number an operator wants is "still to dispatch" -- persisted ``approved`` alone. Folding
    ``executed`` in would make the Execute card count work it has already done as work it is about
    to do, on the one screen that moves bytes.

    The defect that opened the bead was not the split, it was that ``executed`` was counted by
    ``total`` and by nothing else, so the per-status counts silently did not account for every row
    in ``total``. Carrying ``executed`` as a separate field is the presentation-only fix: no
    consumer's existing number changes, and every surface can show a set of counts that adds up.

    ``failed`` (operator vocabulary: *Blocked*) rides the SAME aggregate as its siblings
    (phaze-5uh4u), closing the accounting identity this type exists to support:
    ``pending + approved + executed + rejected + failed == total``. It was the last missing term --
    a ``failed`` proposal used to inflate ``total`` while appearing under no visible status, the same
    shape of gap ``executed`` had before phaze-te2g3.

    This is a presentation contract only. ADR-0008 (changes review approval boundary)'s requirement that ``approved`` and ``executed``
    stay DISTINCT in the persisted data is untouched -- nothing here migrates or collapses a status.

    ``executing`` (phaze-jm3z5) is the row an Execute batch has claimed and not yet reported on. It
    is NOT folded into ``approved``, for the same reason ``executed`` is not: ``approved`` answers
    "still to dispatch", and a claimed row has already been dispatched. It is its own term so the
    identity becomes ``pending + approved + executing + executed + rejected + failed == total``.

    ``set_aside`` (phaze-lolyg) is the pending and approved rows whose copy was set aside on the Duplicates
    page (:func:`~phaze.services.stage_status.set_aside_proposal_clause`). They are taken OUT of
    ``pending`` and ``approved``, so every surface that reads those two as "needs review" and "will be
    moved" stays true, and the identity becomes
    ``pending + approved + set_aside + executing + executed + rejected + failed == total``.
    """

    total: int
    pending: int
    approved: int
    executed: int
    rejected: int
    failed: int
    avg_confidence: float | None
    # Last and defaulted, unlike its siblings: tests/review/services/test_review_workspace_boundary_parity.py
    # replays a FROZEN historical services/review.py against this class, and that copy builds its degrade
    # value without the field. Every current constructor passes it explicitly.
    executing: int = 0
    # phaze-lolyg: pending or approved rows for a copy set aside on the Duplicates page. They are NOT in
    # ``pending`` (nothing to review: approve refuses them) nor in ``approved`` (Execute will not move
    # them). Defaulted for the same reason as ``executing``; the degrade constructors leave it at 0.
    set_aside: int = 0


@dataclass(frozen=True, slots=True)
class ProposalReviewToken:
    """The exact proposal snapshot submitted for bulk authorization."""

    proposal_id: uuid_mod.UUID
    updated_at: datetime_mod.datetime
    content_digest: str


def review_digest(
    *,
    proposal_id: uuid_mod.UUID,
    before_filename: str,
    before_destination: str,
    proposed_filename: str,
    proposed_path: str | None,
    confidence: float | None,
    file_sha256: str,
) -> str:
    payload = {
        "id": str(proposal_id),
        "before_filename": before_filename,
        "before_destination": before_destination,
        "proposed_filename": proposed_filename,
        "proposed_path": proposed_path,
        "confidence": confidence,
        # phaze-qo9bp: the file's content as the page showed it. An in-place rescan rewrites this and never touches the proposal row,
        # so without it neither `updated_at` nor the digest noticed. The hash only, not the size: an unchanged hash stays approvable.
        "file_sha256": file_sha256,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def proposal_review_digest(proposal: RenameProposal) -> str:
    """Digest every displayed/authorized filename and destination value, and the content hash of the file they are for."""
    return review_digest(
        proposal_id=proposal.id,
        before_filename=proposal.file.original_filename,
        before_destination=proposal.file.current_path,
        proposed_filename=proposal.proposed_filename,
        proposed_path=proposal.proposed_path,
        confidence=proposal.confidence,
        file_sha256=proposal.file.sha256_hash,
    )


class ProposalContentChangedError(Exception):
    """The file behind a proposal changed after the proposal was shown (phaze-qo9bp); nothing was written."""


async def lock_proposals(session: AsyncSession, proposal_ids: Iterable[uuid_mod.UUID]) -> None:
    """Lock the still-PENDING proposal rows ``FOR UPDATE`` in id order, selecting no entity (phaze-qo9bp).

    Only pending rows: Execute's claim locks APPROVED rows in its own order (agent, created_at, id), so a bulk approval resubmitted
    from a stale tab that named approved rows and locked them in id order could deadlock with a claim. A row that is not pending
    cannot be approved here anyway, and the write re-checks its status.

    The lock is the first step of an approval; every read that decides it comes AFTER, as a NEW statement. Under READ COMMITTED a
    statement that waited on a row lock still reads the OTHER tables from the snapshot it took before it waited, so a rescan that
    committed during the wait is invisible to it; a statement started after the lock sees it. No ``files`` lock is taken: the
    scan-deletion cascade locks files and then deletes proposals, so a files lock taken after a proposal lock would close a cycle
    with it. (The PATCH that reports an execution takes the other order, a proposal and then, on a reported move, its file rows in
    ``file_path_locks.point_row_at_current_path``; phaze-ys1oo corrected the earlier "only reads its file".) A rescan that commits
    after the read below is ordered after the approval, as it is for any approval that commits first.
    """
    ids = sorted(set(proposal_ids), key=str)
    if ids:
        await session.execute(
            select(RenameProposal.id)
            .where(RenameProposal.id.in_(ids), RenameProposal.status == ProposalStatus.PENDING.value)
            .order_by(RenameProposal.id)
            .with_for_update()
        )


async def count_content_changed(
    session: AsyncSession, review_tokens: Iterable[ProposalReviewToken], *, exclude: Collection[uuid_mod.UUID] = ()
) -> int:
    """How many of the submitted tokens (minus ``exclude``, the rows that WERE approved) name a proposal that was not itself rewritten but whose file's content or name changed since.

    Read as plain columns (no entity), after the approval, to say WHY rows were skipped: a token whose ``updated_at`` still matches
    the row and whose digest no longer does can only have changed through the file (phaze-qo9bp).
    """
    token_by_id = {key: token for key, token in _dedupe_review_tokens(list(review_tokens)).items() if key not in exclude}
    if not token_by_id:
        return 0
    rows = await session.execute(
        select(
            RenameProposal.id,
            RenameProposal.updated_at,
            RenameProposal.proposed_filename,
            RenameProposal.proposed_path,
            RenameProposal.confidence,
            FileRecord.original_filename,
            FileRecord.current_path,
            FileRecord.sha256_hash,
        )
        .join(FileRecord, RenameProposal.file_id == FileRecord.id)
        .where(RenameProposal.id.in_(list(token_by_id)))
    )
    changed = 0
    for row in rows:
        token = token_by_id[row.id]
        if row.updated_at != token.updated_at:
            continue
        current = review_digest(
            proposal_id=row.id,
            before_filename=row.original_filename,
            before_destination=row.current_path,
            proposed_filename=row.proposed_filename,
            proposed_path=row.proposed_path,
            confidence=row.confidence,
            file_sha256=row.sha256_hash,
        )
        changed += current != token.content_digest
    return changed


async def require_content_as_shown(
    session: AsyncSession, proposal_id: uuid_mod.UUID, expected_updated_at: datetime_mod.datetime, content_digest: str
) -> str | None:
    """Refuse (:class:`ProposalContentChangedError`) an approval of a file whose content changed since the page showed it.

    Locks the row, then reads the proposal and its file as plain columns in a new statement (no entity, so nothing lands in the
    identity map to hand the route's later re-select a pre-write status). A missing row or a moved ``updated_at`` is left to the
    guarded UPDATE, which names those causes; this answers only for a row whose version is the one shown.

    Returns the file's hash as read here, the one the digest was checked against (phaze-ys1oo): the approving UPDATE stores
    exactly that as ``approved_sha256``, never a fresh read of ``files``, so a rescan committing after this read is seen by
    Execute instead of being approved. ``None`` only when the proposal is gone.
    """
    await lock_proposals(session, [proposal_id])
    row = (
        await session.execute(
            select(
                RenameProposal.updated_at,
                RenameProposal.proposed_filename,
                RenameProposal.proposed_path,
                RenameProposal.confidence,
                FileRecord.original_filename,
                FileRecord.current_path,
                FileRecord.sha256_hash,
            )
            .join(FileRecord, RenameProposal.file_id == FileRecord.id)
            .where(RenameProposal.id == proposal_id)
        )
    ).one_or_none()
    if row is None:
        return None
    if row.updated_at != expected_updated_at:
        return str(row.sha256_hash)
    current = review_digest(
        proposal_id=proposal_id,
        before_filename=row.original_filename,
        before_destination=row.current_path,
        proposed_filename=row.proposed_filename,
        proposed_path=row.proposed_path,
        confidence=row.confidence,
        file_sha256=row.sha256_hash,
    )
    if current != content_digest:
        raise ProposalContentChangedError
    return str(row.sha256_hash)


CHANGES_SEARCH_MAX_LENGTH: Final[int] = 200
"""The longest Changes Review search phaze reads (phaze-p0iy7). Longer input is cut to this, never refused."""

_NON_ASCII = "[^ -~]"
"""A value holding any character outside printable ASCII: the only values whose NFC form can differ from the raw text."""


def normalize_changes_search(raw: str | None) -> str:
    """The Changes Review search as the operator meant it: trimmed, at most 200 characters, ``""`` for none.

    A NUL is dropped: PostgreSQL text cannot hold one, so it could only turn the read into an error. Not
    NFC-normalized here, so the box shows back what was typed; :func:`changes_search_clause` and
    :func:`changes_search_matches` normalize the text they compare.
    """
    return (raw or "").replace("\x00", "").strip()[:CHANGES_SEARCH_MAX_LENGTH].strip()


def _search_folded(search: str) -> str:
    return unicodedata.normalize("NFC", search)


def _contains(expression: Any, pattern: str) -> ColumnElement[bool]:
    """``expression`` contains the escaped pattern, case-insensitively, compared raw or in NFC.

    A file name from a Mac can be stored decomposed (``e`` + combining accent) while the operator types the composed
    letter. Comparing ``normalize(value, NFC)`` finds it; doing so only for values holding a non-ASCII character keeps
    the cost near a plain ILIKE (measured at 11,000 rows: 18 ms plain, 64 ms normalizing every value, 25 ms this way).
    It can match a little more than strict NFC, never less, and it is the same everywhere it is used.
    """
    normalized = func.normalize(expression, literal_column("NFC"))
    return or_(
        expression.ilike(pattern, escape=LIKE_ESCAPE_CHAR),
        and_(expression.regexp_match(_NON_ASCII), normalized.ilike(pattern, escape=LIKE_ESCAPE_CHAR)),
    )


def changes_search_clause(search: str) -> ColumnElement[bool] | None:
    """THE Changes Review search predicate (phaze-p0iy7), or ``None`` when there is no search.

    A literal, case-insensitive "contains" over the old name (``files.original_filename``), the new name
    (``proposed_filename``) and the destination folder (``proposed_path``). ``%``, ``_`` and ``\\`` are literal
    (:func:`~phaze.services.like_escape.like_wildcard`). The old name is reached through a correlated ``EXISTS``, so the
    same clause fits the list's SELECT, the tab counts, the bulk preview AND the bulk approve and reject UPDATEs' own
    WHERE: a row edited after the preview so it no longer matches is refused by the write itself.

    Every reader and writer of a searched Changes Review view takes its WHERE from here; none restates it.
    """
    search = normalize_changes_search(search)
    if not search:
        return None
    pattern = like_wildcard(_search_folded(search))
    # correlate_except: the files row is always the subquery's own, also when the outer query joins files (the sort).
    old_name = (
        select(FileRecord.id)
        .where(FileRecord.id == RenameProposal.file_id, _contains(FileRecord.original_filename, pattern))
        .correlate_except(FileRecord)
        .exists()
    )
    return or_(_contains(RenameProposal.proposed_filename, pattern), _contains(RenameProposal.proposed_path, pattern), old_name)


def changes_search_matches(search: str, *texts: str | None) -> bool:
    """The Python twin of :func:`changes_search_clause`, for rows read in Python (the tag rows).

    The same rule: literal, NFC on both sides, case-folded, raw or normalized. No search matches everything.
    """
    search = normalize_changes_search(search)
    if not search:
        return True
    needle = _search_folded(search).casefold()
    return any(needle in text.casefold() or needle in unicodedata.normalize("NFC", text).casefold() for text in texts if text)


async def count_pending_above_confidence(session: AsyncSession, threshold: float = 0.9, *, search: str = "") -> int:
    """Count PENDING proposals with confidence >= threshold -- read-only (phaze-rw14).

    phaze-7tiqp: this used to mirror the predicate of ``approve_pending_above_confidence``, the
    server-evaluated bulk approve behind ``PATCH /proposals/bulk-approve-high-confidence``. That
    route lost its last UI caller at ADR-0008 (changes review approval boundary) and was retired with its service function, so the
    predicate below is now stated in its own right rather than as a mirror of a sibling's.

    The Rename/Move workspaces' bulk-approve confirm dialog used to quote the RENDERED row count
    (``rename_proposals | length``, capped at 200 and unfiltered by confidence) as the number of
    proposals the action was about to approve. That is wrong on two axes at once: it is the
    render cap, not the true match count, and the render is ordered confidence-ASC, so the visible
    200 can hold zero rows meeting the threshold while the server-side predicate approves
    thousands. This gives the confirm dialog the real number instead.

    phaze-p0iy7: ``search`` narrows it by :func:`changes_search_clause`, the Changes Review search, so a capped
    bulk preview can say how many pending proposals at the threshold match that search in all.
    """
    stmt = (
        select(func.count())
        .select_from(RenameProposal)
        .where(
            RenameProposal.status == ProposalStatus.PENDING.value,
            RenameProposal.confidence >= threshold,
            # phaze-lolyg: bulk approve refuses a set-aside copy, so the confirm dialog does not count it.
            ~dedup_resolved_clause(RenameProposal.file_id),
            *_search_where(search),
        )
    )
    result = await session.execute(stmt)
    return result.scalar_one()


def _search_where(search: str) -> tuple[ColumnElement[bool], ...]:
    """The search clause as a WHERE tuple: empty when there is no search."""
    clause = changes_search_clause(search)
    return () if clause is None else (clause,)


def _dedupe_review_tokens(tokens: list[ProposalReviewToken]) -> dict[uuid_mod.UUID, ProposalReviewToken]:
    """Collapse a submitted selection to ONE token per proposal id, last submitted wins.

    The browser posts one token per rendered checkbox, and Changes Review keeps selection in
    browser/history state, so a re-render or a back-button replay can legitimately put the same id
    on the wire twice -- with DIFFERENT snapshots. Keying by ``proposal_id`` makes the LAST
    occurrence the authoritative one, which is the snapshot the operator saw most recently. It also
    guarantees the ``(proposal_id, expected_updated_at)`` relation built below holds at most one row
    per id: two rows for one id would let a single proposal match the join twice and be counted
    twice in ``RETURNING``, inflating the applied count the operator is shown.
    """
    return {token.proposal_id: token for token in tokens}


def _is_still_bulk_approvable(proposal: RenameProposal, *, threshold: float) -> bool:
    """The row's own state still qualifies it for bulk approval: PENDING, and at/above ``threshold``.

    ``confidence`` is nullable, so the None check is not defensive noise -- a NULL confidence must
    fail the threshold rather than raise, and it must fail CLOSED (not approvable). Both halves are
    restated inside the UPDATE's WHERE clause; see :func:`_bulk_approve_statement`.
    """
    if proposal.status != ProposalStatus.PENDING.value:
        return False
    if proposal.confidence is None:
        return False
    return proposal.confidence >= threshold


def _matches_review_token(proposal: RenameProposal, token: ProposalReviewToken) -> bool:
    """The row still IS the snapshot the operator authorized (phaze-exivg).

    Two independent staleness axes and both are load-bearing. ``updated_at`` is the row's
    optimistic-concurrency token and catches ANY write to the row; the content digest catches the
    values the operator actually read and approved, so a rewrite that reproduced the same timestamp
    still fails. ``store_proposals`` is an idempotent upsert that overwrites a still-PENDING row's
    content in place on a replayed ``generate_proposals``, so this is a real, reachable case, not a
    theoretical one.

    This is the PYTHON half of the check. The ``updated_at`` axis is repeated INSIDE the UPDATE's
    WHERE clause, and that repetition is what actually closes the read-to-write window -- see
    :func:`_bulk_approve_statement`. Neither half is redundant with the other: the digest can only
    be computed in Python (it hashes the rendered file/proposal pair), and only the in-statement
    copy is evaluated atomically with the write.
    """
    if proposal.updated_at != token.updated_at:
        return False
    return proposal_review_digest(proposal) == token.content_digest


def _is_eligible_for_bulk_approval(
    proposal: RenameProposal,
    token: ProposalReviewToken,
    *,
    collision_ids: set[str],
    threshold: float,
) -> bool:
    """Whether ``proposal`` may be bulk-approved against the snapshot ``token`` describes.

    Stated as three sequential refusals rather than one chained ``and``: each clause names the
    reason a row is skipped, and none of them is a candidate for "simplification" into the SQL
    predicate. Collision exclusion needs the whole approved corpus (:func:`get_review_collision_ids`
    groups by resolved destination across agents and scan_roots) and the digest needs the RENDERED
    file/proposal pair, so both are Python-side by necessity -- which is exactly why the status,
    confidence and ``updated_at`` guards are ALSO restated in the write, where the database gets the
    final word.
    """
    if str(proposal.id) in collision_ids:
        return False
    if not _is_still_bulk_approvable(proposal, threshold=threshold):
        return False
    if not _matches_review_token(proposal, token):
        return False
    # phaze-vecbf: a destination breaking a name or folder rule is never bulk-approved. Checked on the
    # authorized snapshot (the token matched), and the write's updated_at predicate keeps it that one.
    return not validate_proposed_destination(proposal.proposed_filename, proposal.proposed_path, source_name_of(proposal.file.current_path))


def _bulk_approve_statement(
    reviewed: list[RenameProposal],
    token_by_id: dict[uuid_mod.UUID, ProposalReviewToken],
    *,
    threshold: float,
    search: str = "",
) -> Executable:
    """Build the ONE guarded ``UPDATE ... RETURNING id`` that transitions every reviewed row.

    ONE round trip regardless of selection size (phaze-r4am1). This used to be a
    ``for proposal in reviewed:`` loop issuing one UPDATE ... RETURNING per row, which cost up to
    ~50 sequential round trips inside a single web request (Changes Review paginates at 50).

    It could NOT be collapsed to ``WHERE id = ANY(:ids)``: ``updated_at`` is the row's OWN
    optimistic-concurrency token, so a shared-id predicate would silently drop the per-row check
    that is the entire point of this function. Joining a VALUES relation of
    ``(proposal_id, expected_updated_at)`` pairs keeps every predicate per-row -- each candidate id
    is matched against its own token -- so a stale token neither fails the batch nor rides along
    inside it; it simply matches no row and is reported through the returned transition count,
    exactly as when each row had its own statement.

    EVERY guard here is a WRITE predicate, evaluated by the database at the instant the row is
    locked, NOT a Python re-check of the earlier SELECT. The status, confidence and ``updated_at``
    clauses are deliberate duplicates of :func:`_is_eligible_for_bulk_approval`'s Python-side
    checks; removing them because "the pre-filter already did that" reintroduces the exact
    select/check/write TOCTOU this shape exists to close, and the failure is silent -- an approval
    of content the operator never saw. The Python pre-filter is a classifier; this is the arbiter.

    Parameter budget: the relation binds 2 parameters per row against PostgreSQL's 65535-parameter
    protocol ceiling, so a single statement covers ~32k rows. A selection is bounded by what the
    operator can render and tick (Changes Review paginates at 50), so the ceiling is roughly three
    orders of magnitude out of reach and the statement is deliberately NOT chunked. If a future
    caller ever feeds this an unbounded id list, chunk it there or here -- do not silently exceed
    the ceiling, which fails the whole batch rather than degrading.

    phaze-p0iy7: with a Changes Review search active, :func:`changes_search_clause` is one more WRITE predicate.
    Bulk approval approves only rows that match the search the operator was shown, also when a row was edited
    after the preview so that it no longer matches.
    """
    # phaze-ys1oo: the third column is the file's hash as the classifier read it (after the row lock) and checked against the
    # reviewed digest. The UPDATE stores it as ``approved_sha256``; it never re-reads ``files``.
    review_token_pairs = values(
        column("id", PGUUID(as_uuid=True)),
        column("updated_at", DateTime(timezone=True)),
        column("file_sha256", String(64)),
        name="review_token",
    ).data([(proposal.id, token_by_id[proposal.id].updated_at, proposal.file.sha256_hash) for proposal in reviewed])
    return (
        update(RenameProposal)
        .where(
            RenameProposal.id == review_token_pairs.c.id,
            RenameProposal.status == ProposalStatus.PENDING.value,
            RenameProposal.confidence >= threshold,
            RenameProposal.updated_at == review_token_pairs.c.updated_at,
            # phaze-lolyg: a copy set aside on the Duplicates page is never approved. In the WHERE, like
            # the guards above, so a copy set aside after the classifier read below is still refused.
            ~dedup_resolved_clause(RenameProposal.file_id),
            *_search_where(search),
        )
        .values(status=ProposalStatus.APPROVED.value, approved_sha256=review_token_pairs.c.file_sha256, sent_back_reason=None)
        .returning(RenameProposal.id, RenameProposal.updated_at)
    )


async def _reviewed_bulk_candidates(
    session: AsyncSession, tokens: list[ProposalReviewToken], *, threshold: float, search: str = ""
) -> tuple[list[RenameProposal], dict[uuid_mod.UUID, ProposalReviewToken]]:
    """Read the same collision-aware, version-bound eligible set for preview and approval."""
    token_by_id = _dedupe_review_tokens(tokens)
    if not token_by_id:
        return [], token_by_id
    proposals = (
        (
            await session.execute(
                select(RenameProposal)
                .options(selectinload(RenameProposal.file))
                .where(
                    RenameProposal.id == func.any(bindparam("reviewed_proposal_ids", value=list(token_by_id), type_=ARRAY(PGUUID(as_uuid=True)))),
                    # phaze-lolyg: the classifier never offers a set-aside copy; the write re-checks it.
                    ~dedup_resolved_clause(RenameProposal.file_id),
                    *_search_where(search),
                )
            )
        )
        .scalars()
        .all()
    )
    collision_ids = await get_review_collision_ids(session)
    return [
        proposal
        for proposal in proposals
        if _is_eligible_for_bulk_approval(proposal, token_by_id[proposal.id], collision_ids=collision_ids, threshold=threshold)
    ], token_by_id


async def preview_bulk_approval(
    session: AsyncSession, review_tokens: Iterable[ProposalReviewToken], *, threshold: float = 0.9, search: str = ""
) -> list[ProposalReviewToken]:
    """Read-only eligibility at this instant; the subsequent write still rechecks its guards."""
    reviewed, token_by_id = await _reviewed_bulk_candidates(session, list(review_tokens), threshold=threshold, search=search)
    return [token_by_id[proposal.id] for proposal in reviewed]


@dataclass
class BulkApprovalPreview:
    """Bounded displayed snapshots; a sentinel proves a cap without authorizing it."""

    proposals: list[RenameProposal]
    tokens: list[ProposalReviewToken]
    capped: bool = False


async def preview_bulk_approval_page(
    session: AsyncSession,
    review_tokens: Iterable[ProposalReviewToken] | None,
    *,
    status: str = "needs_review",
    threshold: float = 0.9,
    search: str = "",
) -> BulkApprovalPreview:
    """Preview selected snapshots, or the first 500 eligible rows in the active status scope.

    Population reads materialize at most 100 candidates per round trip. Colliding candidates do
    not consume the 501st-eligible sentinel budget. The write still receives only the 500 visible
    snapshots and rechecks the exact same eligibility classifier and atomic version predicates.
    Sort and page are URL state and do not change what is eligible. The SEARCH does (phaze-p0iy7): both scopes
    read only rows matching :func:`changes_search_clause`, the one predicate the list, the tab counts and the
    approve write use, so the preview never offers a row the searched list does not show.
    """
    if review_tokens is not None:
        proposals, token_by_id = await _reviewed_bulk_candidates(session, list(review_tokens), threshold=threshold, search=search)
        return BulkApprovalPreview(proposals, [token_by_id[proposal.id] for proposal in proposals])
    if status not in {"all", "needs_review"}:
        return BulkApprovalPreview([], [])
    collision_ids = await get_review_collision_ids(session)
    displayed: list[RenameProposal] = []
    tokens: list[ProposalReviewToken] = []
    after: uuid_mod.UUID | None = None
    while True:
        query = (
            select(RenameProposal)
            .options(selectinload(RenameProposal.file))
            .where(
                RenameProposal.status == ProposalStatus.PENDING.value,
                RenameProposal.confidence >= threshold,
                ~dedup_resolved_clause(RenameProposal.file_id),
                *_search_where(search),
            )
            .order_by(RenameProposal.id)
            .limit(100)
        )
        if after is not None:
            query = query.where(RenameProposal.id > after)
        candidates = (await session.execute(query)).scalars().all()
        if not candidates:
            return BulkApprovalPreview(displayed, tokens)
        for proposal in candidates:
            token = ProposalReviewToken(proposal.id, proposal.updated_at, proposal_review_digest(proposal))
            if not _is_eligible_for_bulk_approval(proposal, token, collision_ids=collision_ids, threshold=threshold):
                continue
            if len(tokens) == 500:
                return BulkApprovalPreview(displayed, tokens, capped=True)
            displayed.append(proposal)
            tokens.append(token)
        after = candidates[-1].id
        if len(candidates) < 100:
            return BulkApprovalPreview(displayed, tokens)


async def bulk_approve_selected_with_tokens(
    session: AsyncSession,
    review_tokens: Iterable[ProposalReviewToken],
    *,
    threshold: float = 0.9,
    search: str = "",
) -> list[ProposalReviewToken]:
    """Approve selected rows only when they are still pending and still meet ``threshold``.

    Changes Review keeps selection in browser/history state, so every submitted id is stale by
    definition. The status and confidence predicates therefore live in the UPDATE itself. A replay,
    concurrent action, confidence rewrite, malformed selection, or forged low-confidence id simply
    does not match. Return only actual transitioned rows with their stored post-approve timestamps,
    so undo carries the approved version rather than the pre-approval review timestamp.

    Shape (phaze-1i0h6.4): classify in Python, transition in ONE set-based statement. Eligibility
    stays here because it needs values SQL cannot see -- the rendered content digest and the
    cross-corpus collision set -- while the guarded transition is a single
    ``UPDATE ... FROM (VALUES ...) RETURNING id, updated_at``. The database remains the final arbiter of every
    race: see :func:`_bulk_approve_statement` for why its predicates duplicate the Python ones on
    purpose. This function owns the transaction and commits exactly ONCE on every path that touched
    the session -- after the single UPDATE, or after the reads when nothing turned out to be
    eligible. (The empty-selection return above is the one path that commits nothing, because it
    has issued no statement to commit.) One commit is what makes the batch all-or-nothing: a
    failing statement leaves the transaction uncommitted, so no row transitions rather than a
    prefix of them.

    It deliberately does NOT reuse :func:`update_proposal_status`'s conditional-update path. That
    function's contract is a diagnostic one: on a zero-rowcount write it re-reads the row to tell
    "gone" from "wrong state" from "stale token" and raises the matching error, and it returns the
    hydrated row. Bulk approval has no per-row error to raise -- a non-matching row is REPORTED
    through the count, which is what makes the action idempotent under replay -- so folding the two
    together would mean either N diagnostic re-reads (the round trips this bead removed) or a
    weakened single-row contract. They stay separate.
    """
    tokens = list(review_tokens)
    if not tokens:
        return []
    # phaze-qo9bp: lock first, classify after (a new statement), so a rescan that committed while this waited is seen.
    await lock_proposals(session, {token.proposal_id for token in tokens})
    reviewed, token_by_id = await _reviewed_bulk_candidates(session, tokens, threshold=threshold, search=search)
    if not reviewed:
        await session.commit()
        return []
    result = await session.execute(_bulk_approve_statement(reviewed, token_by_id, threshold=threshold, search=search))
    # The len-all-count rule has misread this. It rewrites `len(QUERY.all())` into
    # `QUERY.count()` to keep the count server-side, which assumes a SELECT. This is an
    # UPDATE ... RETURNING: the rows are the proposals this statement actually transitioned
    # under the optimistic-concurrency predicate, so there is no query object to call .count()
    # on and no second round trip to save -- RETURNING is already how the affected-row set
    # comes back. Rewriting it to satisfy the rule would mean dropping RETURNING for
    # `result.rowcount`, which is a behavioural change, not a cleanup.
    #
    # The marker below must stay on the line IMMEDIATELY above the statement: semgrep reads
    # nosemgrep from the preceding line only, so folding it into the paragraph above silently
    # stops suppressing.
    # nosemgrep: python.sqlalchemy.performance.performance-improvements.len-all-count
    applied = [ProposalReviewToken(proposal_id, updated_at, token_by_id[proposal_id].content_digest) for proposal_id, updated_at in result.all()]
    await session.commit()
    return applied


async def bulk_approve_selected_above_confidence(
    session: AsyncSession, review_tokens: Iterable[ProposalReviewToken], *, threshold: float = 0.9
) -> int:
    """Compatibility count over the actual guarded transition set."""
    return len(await bulk_approve_selected_with_tokens(session, review_tokens, threshold=threshold))


async def bulk_undo_approved(session: AsyncSession, review_tokens: Iterable[ProposalReviewToken]) -> int:
    """Revert only unchanged APPROVED versions in one atomic UPDATE ... RETURNING and one commit.

    Pending siblings and ambiguous same-file undo selections are excluded to preserve the unique
    pending-proposal invariant. A concurrent new sibling can still hit that database constraint;
    the transaction then fails atomically, never leaving a partially reverted batch.
    """
    token_by_id = _dedupe_review_tokens(list(review_tokens))
    if not token_by_id:
        return 0
    pairs = values(column("id", PGUUID(as_uuid=True)), column("updated_at", DateTime(timezone=True)), name="undo_token").data(
        [(token.proposal_id, token.updated_at) for token in token_by_id.values()]
    )
    unique_files = (
        select(RenameProposal.file_id)
        .join(pairs, RenameProposal.id == pairs.c.id)
        .where(RenameProposal.status == ProposalStatus.APPROVED.value, RenameProposal.updated_at == pairs.c.updated_at)
        .group_by(RenameProposal.file_id)
        .having(func.count() == 1)
        .correlate(None)
    )
    sibling = RenameProposal.__table__.alias("pending_sibling")
    no_pending_sibling = (
        ~select(sibling.c.id).where(sibling.c.file_id == RenameProposal.file_id, sibling.c.status == ProposalStatus.PENDING.value).exists()
    )
    statement = (
        update(RenameProposal)
        .where(
            RenameProposal.id == pairs.c.id,
            RenameProposal.status == ProposalStatus.APPROVED.value,
            RenameProposal.updated_at == pairs.c.updated_at,
            RenameProposal.file_id.in_(unique_files),
            no_pending_sibling,
        )
        .values(status=ProposalStatus.PENDING.value, approved_sha256=None, sent_back_reason=None)
        .returning(RenameProposal.id)
    )
    result = await session.execute(statement)
    # nosemgrep: python.sqlalchemy.performance.performance-improvements.len-all-count
    applied = len(result.scalars().all())
    await session.commit()
    return applied


async def get_proposal_stats(session: AsyncSession) -> ProposalStats:
    """Get aggregate proposal statistics in a single query.

    ``executed`` and ``failed`` ride the SAME aggregate as their siblings (phaze-te2g3,
    phaze-5uh4u). Each is one more ``count(case(...))`` term over the scan this function already
    performs, so the new numbers cost no extra round trip and -- more importantly -- cannot
    disagree with ``total``. Reading either separately would reintroduce, between two reads, exactly
    the arithmetic the fields exist to fix.

    Every existing term is unchanged, deliberately: ``approved`` still counts persisted ``approved``
    ONLY. See :class:`ProposalStats` for why the ADR-0008 (changes review approval boundary) union is a presentation choice made per
    surface rather than baked in here.
    """
    # phaze-lolyg: one outer join to the set-aside marker, tested per row (see set_aside_marker_onclause).
    set_aside = set_aside_proposal_flag()
    stmt = select(
        func.count().label("total"),
        func.count(case((and_(RenameProposal.status == ProposalStatus.PENDING, ~set_aside), 1))).label("pending"),
        func.count(case((and_(RenameProposal.status == ProposalStatus.APPROVED, ~set_aside), 1))).label("approved"),
        func.count(case((set_aside, 1))).label("set_aside"),
        func.count(case((RenameProposal.status == ProposalStatus.EXECUTING, 1))).label("executing"),
        func.count(case((RenameProposal.status == ProposalStatus.EXECUTED, 1))).label("executed"),
        func.count(case((RenameProposal.status == ProposalStatus.REJECTED, 1))).label("rejected"),
        func.count(case((RenameProposal.status == ProposalStatus.FAILED, 1))).label("failed"),
        func.avg(RenameProposal.confidence).label("avg_confidence"),
    ).select_from(RenameProposal.__table__.outerjoin(DedupResolution.__table__, set_aside_marker_onclause()))

    result = await session.execute(stmt)
    row = result.one()
    return ProposalStats(
        total=row.total,
        pending=row.pending,
        approved=row.approved,
        executing=row.executing,
        executed=row.executed,
        rejected=row.rejected,
        failed=row.failed,
        avg_confidence=float(row.avg_confidence) if row.avg_confidence is not None else None,
        set_aside=row.set_aside,
    )


# phaze-bk9el.26: the health index reports FOUR primitive_obsession findings on this module and
# nothing else structural (max CCN 7, max nesting 2, measured at a3fd169a) -- `get_proposals_page`
# (6 params), `_diagnose_zero_rowcount_status_update` (5), `update_proposal_status` (5) and
# `update_proposal_fields` (5). ALL FOUR ARE LEFT AS THEY ARE, each for its own reason, and this
# comment is that record. The module's dominant deductions are history-derived -- churn in the
# 97.8th percentile, change_entropy in the 98.7th -- and no refactor can reach either, so bundling
# parameters here would add churn to the single highest-churn file in its epic while moving a
# metric it cannot move. That is the trade each reason below is weighed against.
#
#   `get_proposals_page` -- (session, *, status, search, page, page_size, sort) is not this
#   module's invention, it is the codebase's paged-query idiom: 14 non-router functions take
#   `page` + `page_size`, and `get_files_page` carries the same 6. Decisively, this function's
#   ONLY production caller, `services/review.py::get_proposal_workspace_page`, has the byte-
#   identical parameter list and forwards all five keyword arguments through (normalizing only
#   `search or None`). So a params object either leaves the two halves of one call chain
#   disagreeing, or propagates into review.py -- which phaze-bk9el.4 modified, and which is this
#   module's strongest co-change partner (weight 7.33).
#   The genuinely obsessed pair here, the old `sort_by`/`sort_dir` strings, was ALREADY bundled
#   into the `SortState` object by phaze-a6hm.10; what remains is three unrelated concepts
#   (filter, page, order) that no single object honestly names.
#
#   `_diagnose_zero_rowcount_status_update` -- a private helper split out of
#   `update_proposal_status`'s `rowcount == 0` branch (see its docstring). Its parameters mirror
#   its one caller's locals BY CONSTRUCTION; that is what makes the extraction verifiable as
#   behavior-preserving. Bundling them would put an object between a function and the branch it
#   was lifted out of, and buy nothing.
#
#   `update_proposal_status` / `update_proposal_fields` -- (session, proposal_id, new_status |
#   fields, allowed_from, expected_updated_at) is the `allowed_from` compare-and-set idiom
#   (phaze-uu17/phaze-3tj4), named and deliberately copied elsewhere in the tree --
#   `routers/agent_scan_batches.py:90` says so in as many words. The parameters are four distinct
#   concepts, not one: row identity, target state, a precondition on current state, and a
#   precondition on version. Folding the two preconditions into a "guard" object would hide the
#   thing the CAS contract exists to make explicit at every call site.
def _status_filter(status: str) -> ColumnElement[bool]:
    """The WHERE for one Propose status tab; set-aside rows count under ``set_aside`` only (phaze-lolyg)."""
    if status == SET_ASIDE_FILTER:
        return set_aside_proposal_clause()
    if status in (ProposalStatus.PENDING.value, ProposalStatus.APPROVED.value):
        return and_(RenameProposal.status == status, ~set_aside_proposal_clause())
    return RenameProposal.status == status


SET_ASIDE_FILTER = "set_aside"
"""The Propose status filter for proposals whose copy was set aside on the Duplicates page (phaze-lolyg)."""


async def get_proposals_page(
    session: AsyncSession,
    *,
    status: str | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 50,
    sort: SortState | None = None,
) -> tuple[list[RenameProposal], Pagination]:
    """Get a paginated, filtered, sorted page of proposals with eager-loaded file data.

    ``sort`` is a RESOLVED :class:`~phaze.routers.column_sort.SortState`, never a raw wire string
    (phaze-a6hm.10). This function therefore holds NO whitelist of its own: it used to map a
    ``sort_by`` string to a column through an ``if``/``elif`` ladder, which was a second, drifting
    implementation of the shared sortable-column contract and the exact defect that contract's rule
    2 exists to close. Resolution -- and with it the guarantee that an untrusted string never
    reaches a column -- now happens once, in the caller, against
    :data:`~phaze.routers.proposal_sort.PROPOSAL_SORT_COLUMNS`.

    ``None`` means "no operator preference", answered with the default confidence ordering rather
    than an unordered read: an OFFSET page over an unordered query is not a stable page.
    """
    base = select(RenameProposal).options(selectinload(RenameProposal.file))
    count_base = select(func.count()).select_from(RenameProposal)

    # Status filter. phaze-lolyg: "pending" and "approved" leave out rows for a copy set aside on the
    # Duplicates page, and "set_aside" lists exactly those rows, so each tab's list matches its count in
    # ``get_proposal_stats``.
    if status is not None and status != "all":
        status_filter = _status_filter(status)
        base = base.where(status_filter)
        count_base = count_base.where(status_filter)

    # Search filter. `like_wildcard` escapes LIKE metacharacters (`%`, `_`, `\`) in the operator's
    # raw text before wrapping it in `%...%`, so `_`-dense filenames (e.g. `set_live_2024.mp3`)
    # match literally instead of treating each `_` as a single-char wildcard, and a literal `\` in
    # `original_filename` round-trips instead of being silently consumed as an escape character
    # (phaze-0dd2).
    if search and search.strip():
        search_term = like_wildcard(search.strip())
        search_filter = or_(
            RenameProposal.proposed_filename.ilike(search_term, escape=LIKE_ESCAPE_CHAR),
            RenameProposal.file_id.in_(select(FileRecord.id).where(FileRecord.original_filename.ilike(search_term, escape=LIKE_ESCAPE_CHAR))),
        )
        base = base.where(search_filter)
        count_base = count_base.where(search_filter)

    # Sorting. The join is UNCONDITIONAL now that the ORDER BY is opaque: the whitelist may hand
    # back a FileRecord column (`original_filename`) and this function no longer knows which key it
    # resolved, so it can no longer decide per-key whether the join is needed. Joining always is
    # safe rather than merely convenient -- `RenameProposal.file_id` is a NOT NULL foreign key to
    # `files.id`, so this INNER join is row-preserving by schema constraint and cannot silently
    # drop proposals the old conditional join kept.
    base = base.join(RenameProposal.file)

    # `sort.order_by()` is the ONLY place a direction becomes SQL, and it can only ever yield an
    # expression some developer enumerated at import time. The trailing `RenameProposal.id` is a
    # TIEBREAKER, not display order (paging contract rule 4): the operator-chosen key ties often --
    # `confidence` is nullable and coarse, `proposed_path` repeats across a whole album -- and
    # OFFSET paging over a non-total order lets a row appear on two pages or none.
    order_by = sort.order_by() if sort is not None else (RenameProposal.confidence.asc(),)
    base = base.order_by(*order_by, RenameProposal.id.asc())

    count_result = await session.execute(count_base)
    total = count_result.scalar_one()

    # Clamp the requested page to [1, total_pages] BEFORE it reaches OFFSET (phaze-33sx). An
    # out-of-range page (e.g. a stale bookmark after a bulk approve/reject shrank the pending
    # set) must render the last real page instead of an empty one with an inverted
    # `Pagination.start > Pagination.end` range -- mirrors the `total_pages` math `Pagination`
    # itself uses so the clamp and the property agree.
    total_pages = math.ceil(total / page_size) if total > 0 else 1
    page = min(max(page, 1), total_pages)

    # Paginate
    base = base.offset((page - 1) * page_size).limit(page_size)

    result = await session.execute(base)
    proposals = list(result.scalars().all())

    pagination = Pagination(page=page, page_size=page_size, total=total)
    return proposals, pagination


async def _diagnose_zero_rowcount_status_update(
    session: AsyncSession,
    proposal_id: uuid_mod.UUID,
    new_status: ProposalStatus,
    allowed_from: Iterable[ProposalStatus] | None,
    expected_updated_at: datetime_mod.datetime | None,
) -> RenameProposal | None:
    """Re-read and classify why the guarded UPDATE in `update_proposal_status` matched nothing.

    Split out of `update_proposal_status`'s ``rowcount == 0`` branch so the "which cause" dispatch
    is legible on its own; same re-read, same precedence, same exceptions -- no behavior change.
    """
    # The conditional UPDATE matched nothing: either the proposal does not exist, its current
    # status is outside the allowed set (when allowed_from is set), or its updated_at no longer
    # matches the caller's token (when expected_updated_at is set). Re-read to distinguish which.
    # phaze-5x8za: nested selectinload alongside the file -- ONE extra statement for this single
    # row, never a per-row query -- so the row this diagnostic path returns can render its glyph.
    current = await session.execute(
        select(RenameProposal).options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile)).where(RenameProposal.id == proposal_id)
    )
    proposal = current.scalar_one_or_none()
    if proposal is None:
        return None
    if allowed_from is not None and proposal.status not in {s.value for s in allowed_from}:
        raise ProposalTransitionError(proposal.status, new_status.value)
    if expected_updated_at is not None and proposal.updated_at != expected_updated_at:
        raise ProposalStaleWriteError(str(proposal_id))
    if new_status == ProposalStatus.APPROVED and await is_file_set_aside(session, proposal.file_id):
        raise ProposalSetAsideError(str(proposal_id))
    if allowed_from is not None:
        # allowed_from was satisfied and (if checked) the token matched, yet the guarded
        # UPDATE still matched nothing -- a fresh row swap between the UPDATE and this
        # re-SELECT. Keep refusing rather than silently reporting success on a re-read that
        # is already stale itself.
        raise ProposalTransitionError(proposal.status, new_status.value)
    return proposal


async def update_proposal_status(
    session: AsyncSession,
    proposal_id: uuid_mod.UUID,
    new_status: ProposalStatus,
    allowed_from: Iterable[ProposalStatus] | None = None,
    expected_updated_at: datetime_mod.datetime | None = None,
    *,
    approved_sha256: str | None = None,
) -> RenameProposal | None:
    """Update a single proposal's status and return it with eagerly loaded file.

    ``allowed_from`` gates the write to the documented state machine (phaze-uu17):
    when provided, a proposal whose current status is not in the set raises
    :class:`ProposalTransitionError` (routers translate it to 409) instead of
    silently overwriting a terminal EXECUTED/FAILED row. ``None`` preserves the
    legacy unconditional write for internal callers that already pre-filter.

    phaze-upnj: the guard is evaluated INSIDE the UPDATE's WHERE clause, in one
    statement (mirroring :func:`bulk_update_status`), NOT as a Python check on a
    prior unlocked SELECT. The former select-check-then-blind-write shape was a
    TOCTOU: under READ COMMITTED an operator Undo and a concurrent agent
    EXECUTED report both read APPROVED, both passed the Python guard, and the
    last committer silently reverted the terminal record. Folding ``allowed_from``
    into the UPDATE predicate makes the write itself conditional, so a row that
    left the allowed set between any read and this write matches zero rows and
    the transition is refused rather than clobbered.

    ``expected_updated_at`` (phaze-exivg) closes the SIBLING TOCTOU the status-only guard above
    leaves open: ``store_proposals`` can overwrite a still-PENDING row's content in place (same id,
    same status, new ``proposed_filename`` / ``proposed_path`` / ``confidence``) between the
    operator's page render and their Approve click, and the status-only WHERE still matches that
    swapped-in row. When provided, this is folded into the SAME conditional UPDATE, so the write
    only ever commits against the row's CURRENT ``updated_at``; a mismatch (row exists, is in an
    allowed from-state, but was touched since the caller's token was minted) raises
    :class:`ProposalStaleWriteError` instead of approving content the operator never reviewed.
    ``None`` (the default) skips the check entirely, preserving the pre-phaze-exivg behavior for
    every caller that does not carry a render-time token.

    phaze-ys1oo: an approval must name ``approved_sha256``, the file hash its content check read (see
    :func:`require_content_as_shown`); it is stored by this same UPDATE and Execute moves the file only while it still
    matches. Any other target clears it, so no later approval inherits it, and clears Execute's sent-back reason.
    """
    if new_status == ProposalStatus.APPROVED and approved_sha256 is None:
        msg = "an approval must store the file hash it was checked against (approved_sha256)"
        raise ValueError(msg)
    stmt = update(RenameProposal).where(RenameProposal.id == proposal_id)
    if allowed_from is not None:
        stmt = stmt.where(RenameProposal.status.in_([s.value for s in allowed_from]))
    if expected_updated_at is not None:
        stmt = stmt.where(RenameProposal.updated_at == expected_updated_at)
    if new_status == ProposalStatus.APPROVED:
        # phaze-lolyg: a copy set aside on the Duplicates page is never approved. Reject and undo stay
        # allowed: neither makes the row approvable or movable.
        stmt = stmt.where(~dedup_resolved_clause(RenameProposal.file_id))
    stmt = stmt.values(status=new_status.value, approved_sha256=approved_sha256, sent_back_reason=None)
    try:
        cursor_result: Any = await session.execute(stmt)
        await session.commit()
    except IntegrityError as exc:
        # Reverting to PENDING can collide with the one-pending-per-file partial unique
        # index (uq_proposals_file_id_pending) if the file already has a pending proposal.
        await session.rollback()
        raise ProposalPendingConflictError(str(proposal_id)) from exc

    if int(cursor_result.rowcount) == 0:
        return await _diagnose_zero_rowcount_status_update(session, proposal_id, new_status, allowed_from, expected_updated_at)

    # Re-fetch with selectinload to ensure file relationship is available
    # (session.refresh does not honor selectinload on lazy='raise' relationships)
    # phaze-5x8za: nested selectinload(FileRecord.set_profile) rides alongside -- ONE extra
    # statement for this single row (never a per-row query) -- so the row this endpoint's swap
    # response renders back carries the same cached glyph the page render shows.
    stmt2 = (
        select(RenameProposal).options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile)).where(RenameProposal.id == proposal_id)
    )
    result2 = await session.execute(stmt2)
    return result2.scalar_one_or_none()


async def bulk_update_status(
    session: AsyncSession,
    proposal_ids: list[uuid_mod.UUID],
    new_status: ProposalStatus,
    allowed_from: Iterable[ProposalStatus] | None = None,
    *,
    search: str = "",
) -> int:
    """Bulk-update status for multiple proposals. Returns number of rows updated.

    ``allowed_from`` constrains the UPDATE to rows in one of those from-states
    (phaze-uu17): terminal EXECUTED/FAILED rows selected by an "All"-tab bulk
    action are skipped rather than rewritten, and the returned count reflects only
    the rows that actually transitioned.

    phaze-p0iy7: ``search`` (the Changes Review search) is a predicate of this UPDATE's own WHERE, so a bulk
    reject under a search changes only rows that match it at the moment of the write.

    phaze-ys1oo: never an approval. An approval stores the file hash its reviewed digest was checked against
    (:func:`bulk_approve_selected_with_tokens`), which a bare id list does not carry. Every other target clears that hash
    and Execute's sent-back reason.
    """
    if new_status == ProposalStatus.APPROVED:
        msg = "bulk_update_status does not approve: use bulk_approve_selected_with_tokens, which stores the approved content"
        raise ValueError(msg)
    stmt = update(RenameProposal).where(RenameProposal.id.in_(proposal_ids), *_search_where(search))
    if allowed_from is not None:
        stmt = stmt.where(RenameProposal.status.in_([s.value for s in allowed_from]))
    stmt = stmt.values(status=new_status.value, approved_sha256=None, sent_back_reason=None)
    cursor_result: Any = await session.execute(stmt)
    await session.commit()
    return int(cursor_result.rowcount)


async def update_proposal_fields(
    session: AsyncSession,
    proposal_id: uuid_mod.UUID,
    *,
    proposed_filename: str | None = None,
    proposed_path: str | Literal[_ClearField.CLEAR] | None = None,
    allowed_from: Iterable[ProposalStatus] | None = None,
    expected_updated_at: datetime_mod.datetime | None = None,
) -> RenameProposal | None:
    """Persist an operator edit to a proposal's ``proposed_filename`` / ``proposed_path`` (D-05).

    Mirrors :func:`update_proposal_status` -- an atomic conditional UPDATE -- but mutates the
    provided Text field(s) instead of ``.status``. The row keeps its status (edit is pre-approve --
    no status change) and the LLM is NOT re-run. Keeps the re-select-with-``selectinload(file)``
    tail so the returned row can render its diff. Returns ``None`` if the proposal does not exist.

    A field left ``None`` is not written. ``proposed_path=CLEAR_FIELD`` writes NULL, which means
    "rename in place" (phaze-ijym2); an empty string is never stored.

    phaze-3tj4: ``allowed_from`` gates the edit to the given from-states, evaluated INSIDE the
    UPDATE's WHERE clause. The docstring's long-claimed "the row stays PENDING (edit is pre-approve)"
    invariant used to be prose-only: the write was unconditional, so an edit that landed after a
    concurrent approval silently rewrote the ``proposed_path`` an APPROVED row feeds straight into
    ``execution_dispatch`` -- redirecting a reviewed move to an unreviewed destination -- and edits
    to terminal EXECUTED/FAILED rows corrupted the historical record. With ``allowed_from`` the
    edit refuses (:class:`ProposalEditRefusedError` -> 409) rather than mutating a non-editable row.

    phaze-3mru: the refusal raises :class:`ProposalEditRefusedError`, not
    :class:`ProposalTransitionError`. An edit has no "attempted status" to name -- reusing the
    status-transition error meant passing the row's current status as both arguments, producing a
    409 detail like "illegal transition approved -> approved".

    phaze-ijym2: ``expected_updated_at`` is folded into the SAME WHERE clause, as
    :func:`update_proposal_status` does for Approve, so an edit typed against a version of the row
    that has since changed (another tab's save, a re-proposal) matches nothing and raises
    :class:`ProposalStaleWriteError` instead of overwriting what the operator never saw. The status
    refusal is checked first: a row that is no longer editable says so, whatever its version.
    """
    values: dict[str, Any] = {}
    if proposed_filename is not None:
        values["proposed_filename"] = proposed_filename
    if proposed_path is CLEAR_FIELD:
        values["proposed_path"] = None
    elif proposed_path is not None:
        values["proposed_path"] = proposed_path

    # phaze-ys1oo: an edit is a new decision to review, so the note of why Execute sent it back goes.
    values["sent_back_reason"] = None
    stmt = update(RenameProposal).where(RenameProposal.id == proposal_id)
    if allowed_from is not None:
        stmt = stmt.where(RenameProposal.status.in_([s.value for s in allowed_from]))
    if expected_updated_at is not None:
        stmt = stmt.where(RenameProposal.updated_at == expected_updated_at)
    stmt = stmt.values(**values)
    cursor_result: Any = await session.execute(stmt)
    await session.commit()

    if int(cursor_result.rowcount) == 0:
        # No row matched: 404 (proposal gone), 409 (status outside allowed_from), or 409 (changed
        # since the caller's token was minted).
        # phaze-5x8za: nested selectinload alongside the file -- ONE extra statement for this
        # single row, never a per-row query -- so a 409 refusal can still render its glyph.
        current = await session.execute(
            select(RenameProposal)
            .options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile))
            .where(RenameProposal.id == proposal_id)
        )
        proposal = current.scalar_one_or_none()
        if proposal is None:
            return None
        if allowed_from is not None and proposal.status not in {s.value for s in allowed_from}:
            raise ProposalEditRefusedError(proposal.status)
        # The row exists and may be edited, yet nothing was written: its version no longer matches the
        # caller's token, or it changed between the UPDATE and this read. Either way it changed since
        # it was loaded, and reporting the unwritten row as a success would hide that.
        raise ProposalStaleWriteError(str(proposal_id))

    # Re-fetch with selectinload to ensure the file relationship is available for the row render
    # (session.refresh does not honor selectinload on lazy='raise' relationships).
    # phaze-5x8za: nested selectinload(FileRecord.set_profile) rides alongside -- ONE extra
    # statement for this single row (never a per-row query) -- so the edited row's swap response
    # carries the same cached glyph the page render shows.
    stmt2 = (
        select(RenameProposal).options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile)).where(RenameProposal.id == proposal_id)
    )
    result2 = await session.execute(stmt2)
    return result2.scalar_one_or_none()


async def get_proposal_with_file(
    session: AsyncSession,
    proposal_id: uuid_mod.UUID,
) -> RenameProposal | None:
    """Get a single proposal with its associated file record."""
    stmt = select(RenameProposal).options(selectinload(RenameProposal.file)).where(RenameProposal.id == proposal_id)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()
