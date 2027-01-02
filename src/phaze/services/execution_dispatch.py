"""Dispatch grouping, revoked-agent filtering, and chunking helpers (D-09 steps 1-3).

The controller-side helpers that :func:`phaze.routers.execution.start_execution`
calls that convert ``ProposalStatus.APPROVED`` rows into the per-agent,
per-chunk ``ExecuteApprovedBatchPayload`` payloads that flow through
``AgentTaskRouter.enqueue_for_agent``.

Exports:

- :func:`get_approved_proposals_grouped_by_agent` -- SELECT + GROUP BY
  ``FileRecord.agent_id``, dropping any proposal whose Agent has
  ``revoked_at IS NOT NULL`` (D-09 step 2). Returns
  ``dict[str, list[ExecuteBatchProposalItem]]``. Read-only: the Execute preflight's
  view of what the next dispatch would claim.
- :func:`get_approved_dispatch_selection` -- that read, plus the approved rows the dispatch leaves
  unclaimed: a destination that breaks a rule (phaze-1o8sm), an agent that has not reported the
  pre-move claim check (phaze-xxmru, :mod:`phaze.services.agent_capabilities`), or a copy set aside
  on the Duplicates page (phaze-lolyg), or a row Execute cannot confirm still has the content that was approved
  (phaze-ys1oo, :func:`back_to_review_clause`); plus the selection's ``version`` (phaze-np6nr): a digest of
  every row and what the dispatch would do with it, which the Execute confirm dialog posts back.
- :func:`claim_approved_proposals` -- the SAME population, CLAIMED: one conditional
  ``UPDATE ... RETURNING`` moves it ``approved -> executing`` and stamps
  ``exec_batch_id`` (phaze-jm3z5), grouped exactly like the read above.
- :func:`claim_listed_selection` -- the claim Execute runs: only when the selection still has the
  version the operator's dialog listed, checked and claimed in one transaction (phaze-np6nr). In that
  same transaction it sends every listed row whose file changed after the approval back to review
  (phaze-ys1oo).
- :func:`release_unsent_proposals` -- the dispatcher withdrawing its own claim on
  rows whose job provably never reached the broker (``executing -> approved``).
- :func:`list_batch_proposals` -- the proposals a batch has claimed and not yet reported on,
  for the Execute page's in-flight card (phaze-4hhli).
- :func:`count_revoked_skipped_proposals` -- companion counter. Returns the number
  of APPROVED proposals whose Agent is revoked, so the controller can render the
  ``"Agent X revoked; N proposals skipped"`` banner copy.
- :func:`chunk_proposals` -- pure list-slicing helper that splits a per-agent
  group into sub-lists of length ``<= size`` (D-09 step 3). ``size`` defaults to
  ``_CHUNK_SIZE = 500``, matching the ``Field(max_length=500)`` cap on
  ``ExecuteApprovedBatchPayload.proposals``.

The grouping query uses an explicit JOIN (RenameProposal -> FileRecord -> Agent)
with ``Agent.revoked_at.is_(None)`` filter and ``ORDER BY file.agent_id,
proposal.created_at, proposal.id`` so re-runs produce deterministic chunk
boundaries (downstream callers depend on this for idempotent SAQ enqueues). The
trailing ``proposal.id`` is the mandatory unique tiebreaker -- ``created_at`` is
not unique, so without it a tied block orders arbitrarily (heap order).
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
import hashlib
import json
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, cast

from sqlalchemy import ARRAY, CursorResult, String, and_, bindparam, case, exists, func, literal, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.exc import DBAPIError
import structlog

from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal, allowed_from
from phaze.schemas.agent_tasks import ExecuteBatchProposalItem
from phaze.services.agent_capabilities import execute_capable_agent_ids
from phaze.services.destination_validation import DestinationViolation, source_name_of, validate_proposed_destination
from phaze.services.execution_evidence import save_proofs_before_unstarted_release
from phaze.services.stage_status import dedup_resolved_clause


if TYPE_CHECKING:
    from collections.abc import Collection, Iterable
    from datetime import datetime
    import uuid

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession


logger = structlog.get_logger(__name__)


SentBackReason = Literal["content_changed", "approval_unrecorded"]
"""Why Execute sends an approved row back to review instead of moving it (phaze-ys1oo), as ``proposals.sent_back_reason`` stores it.

``content_changed``: the file's ``sha256_hash`` is not the one the approval was checked against (a rescan found other bytes).
``approval_unrecorded``: the row has no ``approved_sha256`` at all, so what was approved is unknown. Migration 108 filled it for
every row approved or executing at the upgrade, so this is an approval written without it afterwards, e.g. by a controller still
running the old image during the upgrade. Sending such a row back is the implementer's and dispatcher's rule, not the operator's
(the operator decided only the rows approved before the upgrade: "Keep the approvals").
"""


def back_to_review_clause() -> ColumnElement[bool]:
    """An approved row Execute must not move and sends back to review (phaze-ys1oo). The one SQL rule, over ``proposals JOIN files``.

    Every reader that decides what Execute sends uses it: the selection (:func:`get_approved_dispatch_selection`), the claim's
    UPDATE, the send-back, the ready count and Summary's unsendable-agents count, so none of them can disagree.
    """
    return or_(RenameProposal.approved_sha256.is_(None), RenameProposal.approved_sha256 != FileRecord.sha256_hash)


def sent_back_reason_expr() -> ColumnElement[str | None]:
    """The :data:`SentBackReason` of a row :func:`back_to_review_clause` matches, else NULL. Same predicates, same order."""
    return case(
        (RenameProposal.approved_sha256.is_(None), literal("approval_unrecorded")),
        (RenameProposal.approved_sha256 != FileRecord.sha256_hash, literal("content_changed")),
        else_=None,
    )


HeldReason = Literal["pending_sibling", "newer_sibling"]
"""Why a row :func:`back_to_review_clause` matches cannot go back to review with this click, and stays approved (phaze-ys1oo).

A file holds at most one pending proposal (``uq_proposals_file_id_pending``). ``pending_sibling``: the file already has one.
``newer_sibling``: a newer approved proposal of the same file (``created_at``, then ``id``) goes back with this click. Neither
row moves; the operator decides the other proposal first. Sending it back would break the index, so the send-back never tries.
"""


def held_reason_expr() -> ColumnElement[str | None]:
    """The :data:`HeldReason` of a row :func:`back_to_review_clause` matches that cannot go back now, else NULL.

    The newer sibling counts only while it would go back itself (the same clause over its own approved hash and the file's hash,
    which both rows share). A sibling approved for the current content moves instead, and leaves this row free to go back.
    """
    pending = RenameProposal.__table__.alias("held_pending_sibling")
    newer = RenameProposal.__table__.alias("held_newer_sibling")
    has_pending = exists().where(pending.c.file_id == RenameProposal.file_id, pending.c.status == ProposalStatus.PENDING.value)
    has_newer_going_back = exists().where(
        newer.c.file_id == RenameProposal.file_id,
        newer.c.status == ProposalStatus.APPROVED.value,
        tuple_(newer.c.created_at, newer.c.id) > tuple_(RenameProposal.created_at, RenameProposal.id),
        or_(newer.c.approved_sha256.is_(None), newer.c.approved_sha256 != FileRecord.sha256_hash),
    )
    return case(
        (and_(back_to_review_clause(), has_pending), literal("pending_sibling")),
        (and_(back_to_review_clause(), has_newer_going_back), literal("newer_sibling")),
        else_=None,
    )


_CHUNK_SIZE = 500
"""Matches ``ExecuteApprovedBatchPayload.proposals`` ``Field(max_length=500)``.

Centralized constant so changing the wire cap requires editing one place.
"""


async def get_approved_proposals_grouped_by_agent(
    session: AsyncSession,
) -> dict[str, list[ExecuteBatchProposalItem]]:
    """Return APPROVED proposals grouped by ``FileRecord.agent_id``.

    Filters out any proposal whose Agent has ``revoked_at IS NOT NULL`` (D-09
    step 2). The companion :func:`count_revoked_skipped_proposals` returns the
    count of those excluded rows so the controller can surface a banner.

    The returned dict's values are ordered by ``RenameProposal.created_at`` ASC,
    then by the unique ``RenameProposal.id`` ASC, so re-runs produce deterministic
    chunk boundaries.

    The ``id`` suffix is load-bearing, not decoration. ``created_at`` is
    ``server_default=func.now()`` and carries no uniqueness constraint, so two
    proposals can share a value; with a partial ORDER BY Postgres may return the
    tied block in ANY order (typically heap order, which shifts with page layout,
    vacuum, and plan choice). Appending the primary key makes the order TOTAL,
    which is what this function's callers actually depend on: the per-agent list
    is the order approved renames are handed to an agent for EXECUTION, and it is
    sliced into batches by :func:`chunk_proposals`. Same rationale as the paging
    contract's mandatory unique tiebreaker (rule 4, see
    :mod:`phaze.services.pagination`) -- and note that contract's explicit
    warning that ``created_at`` is NOT itself a valid tiebreaker in phaze.

    Returns an empty dict when (a) no proposals are ``APPROVED`` OR (b) every
    approved proposal's Agent is revoked OR (c) none of their agents has reported the
    pre-move claim check (phaze-xxmru) -- the claim's own population, row for row.
    """
    return (await get_approved_dispatch_selection(session)).groups


class DispatchSelection(NamedTuple):
    """What the next Execute dispatch would do with every approved row on a non-revoked agent.

    ``groups`` is what it would claim, per agent. ``invalid`` is every row it would leave unclaimed
    because the destination breaks a name or folder rule, with the rules broken (phaze-1o8sm).
    ``awaiting_upgrade`` counts, per agent, the rows it would leave unclaimed because that agent has not
    reported the pre-move claim check (phaze-xxmru). ``set_aside`` is every row it would leave unclaimed
    because its copy was set aside on the Duplicates page (phaze-lolyg). ``back_to_review`` is every row Execute
    cannot confirm still has the approved content, with its :data:`SentBackReason` (phaze-ys1oo): never moved, and
    sent back to review by the click that runs this selection (:func:`claim_listed_selection`). ``held`` is every such row
    that cannot go back with this click, with its :data:`HeldReason`: never moved, never sent back, and named in the dialog.
    Each row is in exactly one of the six; :func:`_row_outcome` decides which.
    ``version`` is the digest of all of it (:func:`_selection_version`, phaze-np6nr): the Execute
    confirm dialog posts it back, and :func:`claim_listed_selection` claims only while it still holds.

    Every field but ``version`` is one outcome a row can have, and is named in :data:`OUTCOME_FIELDS`.
    """

    groups: dict[str, list[ExecuteBatchProposalItem]]
    invalid: list[tuple[ExecuteBatchProposalItem, tuple[DestinationViolation, ...]]]
    awaiting_upgrade: dict[str, int]
    set_aside: list[ExecuteBatchProposalItem]
    back_to_review: list[tuple[ExecuteBatchProposalItem, SentBackReason]]
    held: list[tuple[ExecuteBatchProposalItem, HeldReason]]
    version: str


RowOutcome = Literal["claim", "invalid", "awaiting_upgrade", "set_aside", "back_to_review", "held"]
"""What the next dispatch does with one approved row. :func:`_row_outcome` is the one place that decides it.

phaze-np6nr: the outcome is part of each row's entry in the selection ``version``, so a row that moves
from one outcome to another (fixed, or newly rule-breaking) changes what the operator was shown and
refuses the click. A NEW OUTCOME (a row the dispatch leaves unclaimed for a new reason) MUST add its tag
here, its branch in :func:`_row_outcome`, and its :class:`DispatchSelection` field in :data:`OUTCOME_FIELDS`.
``tests/review/services/test_execute_selection_version.py`` fails while a field has no tag.
"""

OUTCOME_FIELDS: dict[str, RowOutcome] = {
    "groups": "claim",
    "invalid": "invalid",
    "awaiting_upgrade": "awaiting_upgrade",
    "set_aside": "set_aside",
    "back_to_review": "back_to_review",
    "held": "held",
}
"""Each :class:`DispatchSelection` outcome field and the tag its rows carry in the version."""


class _RowOutcome(NamedTuple):
    tag: RowOutcome
    violations: tuple[DestinationViolation, ...]
    # phaze-ys1oo: the :data:`SentBackReason` of a ``back_to_review`` row or the :data:`HeldReason` of a ``held`` one, empty for
    # every other outcome. Part of the version.
    reason: str = ""


def _row_outcome(
    row: _DispatchRow,
    *,
    set_aside: bool = False,
    sent_back_reason: str | None = None,
    held_reason: str | None = None,
    capable: Collection[str] | None = None,
) -> _RowOutcome:
    """What the next dispatch does with ``row``: claim it, or leave it unclaimed and why. The single classifier.

    The claim's own predicates, in the order the preflight reports them: a set-aside copy (phaze-lolyg) first,
    then a row Execute cannot confirm still has the approved content (phaze-ys1oo, :func:`sent_back_reason_expr`), then an
    agent that has not reported the claim check (phaze-xxmru), then a destination that breaks a rule.
    That row comes before the agent and the rules because it goes back to review whatever they say: the approval it would
    move under is not known to be about this content. Such a row that cannot go back with this click (:func:`held_reason_expr`)
    is ``held`` instead. ``capable=None`` treats every agent as capable.
    """
    if set_aside:
        return _RowOutcome("set_aside", ())
    if sent_back_reason and held_reason:
        return _RowOutcome("held", (), held_reason)
    if sent_back_reason:
        return _RowOutcome("back_to_review", (), sent_back_reason)
    if capable is not None and row.agent_id not in capable:
        return _RowOutcome("awaiting_upgrade", ())
    violations = _row_violations(row)
    return _RowOutcome("invalid" if violations else "claim", violations)


_VERSION_SCHEME = b"phaze-ys1oo/2\n"
"""Prefix of every selection version, so a change to what a version covers can never equal an old one."""


def _selection_version(entries: Iterable[tuple[_RowOutcome, _DispatchRow, datetime, list[str]]]) -> str:
    """The digest of a selection: per row, in order, its outcome, its version, the wire item, and its agent's scan roots.

    One JSON array per row, one row per line. JSON escapes every quote, backslash and newline inside a
    string, so no file name can make two different selections encode to the same bytes, as a plain
    join on a separator would (``a|b`` + ``c`` against ``a`` + ``b|c``).

    ``updated_at`` is the row version every review write stamps (``TimestampMixin`` ``onupdate``, the
    same value the Approve and Undo tokens carry). Source, destination and hash go in by value as well,
    so the version does not rest on the timestamp alone. The scan roots are in because the dialog shows
    each destination under its root.
    """
    digest = hashlib.sha256(_VERSION_SCHEME)
    for outcome, row, updated_at, scan_roots in entries:
        entry = [
            outcome.tag,
            outcome.reason,
            str(row.proposal_id),
            updated_at.isoformat(),
            str(row.file_id),
            row.agent_id,
            row.current_path,
            row.proposed_path,
            row.proposed_filename,
            row.sha256_hash,
            list(scan_roots),
        ]
        digest.update(json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode())
        digest.update(b"\n")
    return digest.hexdigest()


async def get_approved_dispatch_selection(session: AsyncSession, *, lock: bool = False) -> DispatchSelection:
    """The approved rows the next dispatch would claim, plus the approved rows it would leave unclaimed (phaze-1o8sm).

    One read, one classifier (:func:`_row_outcome`, built on the claim's own predicates: the set-aside
    marker, :func:`~phaze.services.agent_capabilities.execute_capable_agent_ids` and :func:`_row_violations`),
    so the Execute confirm dialog's list and the dispatch cannot disagree about which rows move. ``invalid``
    is every approved row on a capable, non-revoked agent whose destination breaks a name or folder rule,
    with the rules it breaks, in the same order as ``groups``.

    ``lock=True`` (phaze-np6nr) reads the same rows ``FOR UPDATE OF proposals``, in the same order, so
    no approve, undo, edit or reject can change one of them before this transaction ends. Only
    :func:`claim_listed_selection` passes it; the Execute page's read stays lock-free.

    An approved row on a REVOKED agent is not in the selection and not in its version: it never moves
    and the dialog only counts it, so a change among those rows runs the listed batch as it was shown.
    Set-aside and awaiting-upgrade rows ARE in the version, each under its own tag: the dialog names
    both, so a copy set aside or undone, or an agent upgraded, after the page rendered refuses the click.
    """
    capable = await execute_capable_agent_ids(session)
    # Plain columns, never the whole proposal row: its stored ``context_used`` is most of a row's bytes and nothing here reads it.
    stmt = (
        select(
            RenameProposal.id,
            RenameProposal.proposed_path,
            RenameProposal.proposed_filename,
            RenameProposal.updated_at,
            FileRecord.id.label("file_id"),
            FileRecord.agent_id,
            FileRecord.current_path,
            FileRecord.sha256_hash,
            Agent.scan_roots,
            # phaze-lolyg: the claim's own predicate (``~dedup_resolved_clause()``), read for the preflight.
            dedup_resolved_clause().label("set_aside"),
            # phaze-ys1oo: the claim's own predicate too (``~back_to_review_clause()``), with its reason.
            sent_back_reason_expr().label("sent_back_reason"),
            held_reason_expr().label("held_reason"),
        )
        .select_from(RenameProposal)
        .join(FileRecord, RenameProposal.file_id == FileRecord.id)
        .join(Agent, FileRecord.agent_id == Agent.id)
        .where(
            RenameProposal.status == ProposalStatus.APPROVED,
            Agent.revoked_at.is_(None),
        )
        .order_by(FileRecord.agent_id, RenameProposal.created_at, RenameProposal.id)
    )
    if lock:
        stmt = stmt.with_for_update(of=RenameProposal)
    result = await session.execute(stmt)
    read = [
        (
            _DispatchRow(row.id, row.proposed_path, row.proposed_filename, row.file_id, row.agent_id, row.current_path, row.sha256_hash),
            row.updated_at,
            row.scan_roots or [],
            bool(row.set_aside),
            row.sent_back_reason,
            row.held_reason,
        )
        for row in result.all()
    ]
    classified = [
        (_row_outcome(row, set_aside=marked, sent_back_reason=reason, held_reason=held, capable=capable), row, updated_at, scan_roots)
        for row, updated_at, scan_roots, marked, reason, held in read
    ]
    awaiting_upgrade: dict[str, int] = defaultdict(int)
    for outcome, row, _at, _roots in classified:
        if outcome.tag == "awaiting_upgrade":
            awaiting_upgrade[row.agent_id] += 1
    return DispatchSelection(
        groups=_group_items(row for outcome, row, _at, _roots in classified if outcome.tag == "claim"),
        invalid=[(_wire_item(row), outcome.violations) for outcome, row, _at, _roots in classified if outcome.tag == "invalid"],
        awaiting_upgrade=dict(awaiting_upgrade),
        set_aside=[_wire_item(row) for outcome, row, _at, _roots in classified if outcome.tag == "set_aside"],
        back_to_review=[
            (_wire_item(row), cast("SentBackReason", outcome.reason)) for outcome, row, _at, _roots in classified if outcome.tag == "back_to_review"
        ],
        held=[(_wire_item(row), cast("HeldReason", outcome.reason)) for outcome, row, _at, _roots in classified if outcome.tag == "held"],
        version=_selection_version(classified),
    )


class _DispatchRow(NamedTuple):
    """The seven values one wire item is built from, whether they came from the read or from the claim's RETURNING."""

    proposal_id: uuid.UUID
    proposed_path: str | None
    proposed_filename: str
    file_id: uuid.UUID
    agent_id: str
    current_path: str
    sha256_hash: str


def _destination_violations(proposed_filename: str, proposed_path: str | None, current_path: str) -> tuple[DestinationViolation, ...]:
    """The name or folder rules one stored destination breaks. The single rule call every dispatch read shares."""
    return validate_proposed_destination(proposed_filename, proposed_path, source_name_of(current_path))


def _row_violations(row: _DispatchRow) -> tuple[DestinationViolation, ...]:
    """The name or folder rules one approved row breaks (phaze-vecbf). Such a row is never dispatched."""
    return _destination_violations(row.proposed_filename, row.proposed_path, row.current_path)


# Rows between two hand-backs of the event loop while counting (the rules are pure Python, about 80 ms per 10,000 rows).
_YIELD_EVERY = 500


class ReadyCandidates(NamedTuple):
    """What the rail's ready count needs from the database: the approved rows' four columns and the agents that may receive work."""

    rows: list[tuple[str, str, str | None, str]]
    capable: frozenset[str]


async def read_ready_candidates(session: AsyncSession) -> ReadyCandidates:
    """Read, as plain columns, every approved proposal on a non-revoked agent (phaze-ejxke). Reads only; ends with the fetch.

    Never the full proposal row with its stored ``context_used``: that is what made the Execute page's own read cost
    about four times as much with 10,000 approved rows.
    """
    capable = await execute_capable_agent_ids(session)
    stmt = (
        select(FileRecord.agent_id, RenameProposal.proposed_filename, RenameProposal.proposed_path, FileRecord.current_path)
        .select_from(RenameProposal)
        .join(FileRecord, RenameProposal.file_id == FileRecord.id)
        .join(Agent, FileRecord.agent_id == Agent.id)
        # phaze-ys1oo: a row Execute sends back to review is never sent to an agent, so it is not ready.
        .where(RenameProposal.status == ProposalStatus.APPROVED, Agent.revoked_at.is_(None), ~dedup_resolved_clause(), ~back_to_review_clause())
    )
    return ReadyCandidates([(a, f, p, c) for a, f, p, c in (await session.execute(stmt)).all()], capable)


async def count_ready(candidates: ReadyCandidates) -> int:
    """How many of ``candidates`` the next dispatch would send: capable agent, destination breaking no rule.

    Needs no session, so a caller can release its connection first. It hands the event loop back every
    ``_YIELD_EVERY`` rows, because the rules are pure Python.
    """
    ready = 0
    for index, (agent_id, proposed_filename, proposed_path, current_path) in enumerate(candidates.rows):
        if agent_id in candidates.capable and not _destination_violations(proposed_filename, proposed_path, current_path):
            ready += 1
        if index % _YIELD_EVERY == _YIELD_EVERY - 1:
            await asyncio.sleep(0)
    return ready


def _log_refused(batch_id: uuid.UUID, refused: dict[uuid.UUID, tuple[DestinationViolation, ...]]) -> None:
    for proposal_id, violations in refused.items():
        logger.warning(
            "dispatch: approved proposal left unclaimed, its destination breaks the name or folder rules",
            proposal_id=str(proposal_id),
            batch_id=str(batch_id),
            violations=[violation.code for violation in violations],
        )


async def _invalid_approved_ids(session: AsyncSession) -> dict[uuid.UUID, tuple[DestinationViolation, ...]]:
    """Every claimable row whose stored destination breaks a rule, with the rules it breaks.

    Read as plain columns before the claim so those rows are never claimed at all: claiming and then
    releasing one would rewrite its ``updated_at``, the token the operator's Undo carries.
    """
    stmt = (
        select(RenameProposal.id, RenameProposal.proposed_path, RenameProposal.proposed_filename, FileRecord.current_path)
        .join(FileRecord, RenameProposal.file_id == FileRecord.id)
        .join(Agent, FileRecord.agent_id == Agent.id)
        .where(
            RenameProposal.status.in_([status.value for status in allowed_from(ProposalStatus.EXECUTING)]),
            Agent.revoked_at.is_(None),
            # phaze-lolyg: a set-aside copy is refused by the claim itself, and reported once, as set aside.
            ~dedup_resolved_clause(),
        )
    )
    invalid: dict[uuid.UUID, tuple[DestinationViolation, ...]] = {}
    for proposal_id, proposed_path, proposed_filename, current_path in (await session.execute(stmt)).all():
        violations = validate_proposed_destination(proposed_filename, proposed_path, source_name_of(current_path))
        if violations:
            invalid[proposal_id] = violations
    return invalid


def _wire_item(row: _DispatchRow) -> ExecuteBatchProposalItem:
    """The one wire item a dispatch row becomes, for the claim, the read and the preflight alike."""
    return ExecuteBatchProposalItem(
        proposal_id=row.proposal_id,
        file_id=row.file_id,
        # phaze-shzdj: the move SOURCE is FileRecord.CURRENT_path -- where the file is
        # NOW -- and never FileRecord.original_path, which is written once at ingest and
        # never again, so shipping it made the SECOND execution of an already-renamed
        # file resolve a source that no longer exists (and derive owning_root + the
        # in-place-rename parent from that same stale value). Operator, 2026-08-24:
        # "original_path should never change. it's the ORIGINAL location of the file.
        # the current_path is where the file is now." current_path is NOT NULL
        # (models/file.py:42) and required at the ingest boundary
        # (``phaze.schemas.agent_files``), so there is no NULL case to fall back from.
        # phaze-xzjrr: the wire field is `source_path`, a ROLE name -- it was called
        # `original_path` while it carried that column, and kept the name for one bead
        # after phaze-xzjrr's parent switched the column, which is the misdescription
        # this rename removed. THIS ASSIGNMENT IS THE SEAM: the JSON key produced here
        # is what tasks/execution.py reads and what an agent implementor codes against.
        # It is pinned end to end by
        # test_the_wire_key_the_dispatcher_produces_is_the_one_the_executor_moves_from.
        source_path=row.current_path,
        # proposed_path is the RELATIVE destination directory; '' (null ->
        # '') tells the executor to rename in place. proposed_filename is
        # always present (non-nullable column) and is what the executor
        # appends under the owning scan_root to build the real destination.
        proposed_path=row.proposed_path or "",
        proposed_filename=row.proposed_filename,
        sha256_hash=row.sha256_hash,
    )


def _group_items(rows: Iterable[_DispatchRow]) -> dict[str, list[ExecuteBatchProposalItem]]:
    """Build the per-agent wire items, in ``rows`` order.

    Shared by :func:`get_approved_proposals_grouped_by_agent` and :func:`claim_approved_proposals`
    so the read and the claim can never build two different payloads for one proposal.
    """
    groups: dict[str, list[ExecuteBatchProposalItem]] = defaultdict(list)
    for row in rows:
        groups[row.agent_id].append(_wire_item(row))
    # Convert defaultdict -> plain dict so callers cannot accidentally mutate
    # by simply reading missing keys.
    return dict(groups)


async def claim_approved_proposals(session: AsyncSession, batch_id: uuid.UUID) -> dict[str, list[ExecuteBatchProposalItem]]:
    """Claim every dispatchable APPROVED proposal for ``batch_id``; returns the claimed rows grouped by agent. Does NOT commit.

    phaze-jm3z5 (review R1 F1): a dispatched proposal used to stay APPROVED until its agent reported,
    so undo, edit and reject all still succeeded while ``saq_jobs`` held a job carrying the OLD
    source, destination and filename -- and the agent then moved the file anyway. The claim gives a
    dispatched row its own status, ``executing``, which none of those operator transitions accept.

    ONE conditional ``UPDATE ... FROM files, agents ... RETURNING``: the status guard sits in the
    ``WHERE``, so a row an operator undid a moment earlier is simply not claimed, and two concurrent
    dispatches can never claim one row (READ COMMITTED re-checks the guard against the row a
    concurrent claim just committed). The population is exactly
    :func:`get_approved_proposals_grouped_by_agent`'s -- APPROVED, on a non-revoked agent -- and the
    returned groups are ordered the same way, ``(agent_id, created_at, id)``, so chunk boundaries do
    not depend on which of the two built them.

    The caller commits the claim BEFORE any Redis or broker I/O (the agent's report must find the
    row ``executing``), and owns releasing whatever never reaches the broker
    (:func:`release_unsent_proposals`).

    phaze-vecbf (operator decision "Block at approve", 2026-12-14, epic phaze-9sftf): a row whose stored destination breaks a name
    or folder rule (:mod:`phaze.services.destination_validation`) is left APPROVED and unclaimed, and
    each one is logged with the rules it breaks. Approval already refuses such a row; this is the
    backstop for rows approved before the rules existed. The claimed rows are validated again, and
    one that fails (rewritten between the read and the claim) is put back inside this transaction.

    phaze-lolyg: a row whose copy was set aside on the Duplicates page is left APPROVED and unclaimed;
    its approval returns if the operator undoes the group there.

    phaze-xxmru: a row whose agent has not reported the pre-move claim check
    (:func:`~phaze.services.agent_capabilities.execute_capable_agent_ids`) is left APPROVED and unclaimed
    too. Such an agent runs an image that would move a released or re-reviewed proposal's file, or its
    execute lane has stopped beating; the Execute preflight names it from the same predicate.

    phaze-ys1oo: a row Execute cannot confirm still has the approved content (:func:`back_to_review_clause`) is left
    unclaimed as well; :func:`claim_listed_selection` sends it back to review in the same transaction.
    """
    capable = await execute_capable_agent_ids(session)
    invalid = await _invalid_approved_ids(session)
    _log_refused(batch_id, invalid)
    stmt = (
        update(RenameProposal)
        .where(
            RenameProposal.file_id == FileRecord.id,
            FileRecord.agent_id == Agent.id,
            Agent.revoked_at.is_(None),
            Agent.id == func.any(bindparam("execute_capable_agent_ids", value=sorted(capable), type_=ARRAY(String))),
            RenameProposal.status.in_([status.value for status in allowed_from(ProposalStatus.EXECUTING)]),
            ~(RenameProposal.id == func.any(bindparam("invalid_proposal_ids", value=list(invalid), type_=ARRAY(PGUUID(as_uuid=True))))),
            # phaze-lolyg: a copy set aside on the Duplicates page is never claimed. It is a predicate of
            # this UPDATE, so a copy set aside after the reads above is still left APPROVED and unclaimed.
            ~dedup_resolved_clause(),
            # phaze-ys1oo: nor a row whose approved content is not the file's, judged against the files row this UPDATE
            # reads (a new snapshot), so a rescan committed after the reads above is still refused.
            ~back_to_review_clause(),
        )
        .values(status=ProposalStatus.EXECUTING.value, exec_batch_id=batch_id, exec_started_at=None, updated_at=func.now())
        .returning(
            RenameProposal.id,
            RenameProposal.created_at,
            RenameProposal.proposed_path,
            RenameProposal.proposed_filename,
            FileRecord.id.label("file_id"),
            FileRecord.agent_id,
            FileRecord.current_path,
            FileRecord.sha256_hash,
        )
    )
    claimed = sorted((await session.execute(stmt)).all(), key=lambda row: (row.agent_id, row.created_at, row.id))
    rows = [
        _DispatchRow(row.id, row.proposed_path, row.proposed_filename, row.file_id, row.agent_id, row.current_path, row.sha256_hash)
        for row in claimed
    ]
    late = {row.proposal_id: violations for row in rows if (violations := _row_violations(row))}
    if late:
        _log_refused(batch_id, late)
        # No release rule here (phaze-yflu8.4): these rows were claimed in this transaction under a batch id minted for it, so no job exists yet.
        await session.execute(
            update(RenameProposal)
            .where(RenameProposal.id.in_(list(late)), RenameProposal.exec_batch_id == batch_id)
            .values(status=ProposalStatus.APPROVED.value, exec_batch_id=None)
        )
    return _group_items(row for row in rows if row.proposal_id not in late)


_LOCK_CONFLICT_SQLSTATES = frozenset({"40P01", "40001"})
# phaze-ys1oo: a pending proposal committed after the send-back's sibling check breaks uq_proposals_file_id_pending. It is refused
# like a lost lock, but only from the send-back: from anywhere else in the claim it is a defect and still raises.
_SEND_BACK_REFUSAL_SQLSTATES = _LOCK_CONFLICT_SQLSTATES | {"23505"}
"""deadlock_detected and serialization_failure: Postgres aborted this side of a lock conflict, and nothing it did survives."""


class ListedClaim(NamedTuple):
    """What :func:`claim_listed_selection` did: the claimed groups, and how many listed rows it sent back to review."""

    groups: dict[str, list[ExecuteBatchProposalItem]]
    sent_back: int = 0


async def claim_listed_selection(session: AsyncSession, batch_id: uuid.UUID, listed_version: str | None) -> ListedClaim | None:
    """Claim the approved rows for ``batch_id`` only if they are exactly the ones the operator was shown. Does NOT commit.

    phaze-np6nr: the Execute confirm dialog lists the selection as it was when the page was rendered, and
    posts that selection's ``version`` (:class:`DispatchSelection`). The claim used to take whatever was
    approved at click time, so a row approved, edited or undone in another tab after the dialog loaded
    moved (or did not) without the dialog having said so. Returns the claimed groups, or ``None`` when
    the selection is no longer the listed one; on ``None`` the caller ROLLS BACK, and nothing was claimed.

    One transaction, READ COMMITTED, four steps:

    1. Read the selection ``FOR UPDATE OF proposals`` and compare its version with ``listed_version``.
       Every listed row is now locked by this transaction. A concurrent undo, edit or reject of one either
       committed first (then this read, or Postgres's re-check of the row it waited for, sees the new row
       and the version differs) or waits for this transaction and then finds the row ``executing``, which
       none of those transitions accept (phaze-jm3z5).
    2. :func:`claim_approved_proposals`, unchanged: the claim's own predicates, its own UPDATE.
    3. The claimed groups must equal the selection's, item for item. A row approved after step 1's
       snapshot is not locked by it, but the UPDATE's later snapshot claims it, so this differs and the
       click is refused; a row whose agent was revoked between the steps drops out of the claim, likewise.
       So does a row whose file a rescan changed between the steps: the claim's UPDATE reads the new hash,
       leaves the row, and the groups differ (phaze-ys1oo).
    4. phaze-ys1oo: every row the dialog listed as going back to review (``back_to_review``) goes back to
       review (:func:`_send_back_to_review`), and exactly those: if the send-back does fewer (a file's hash changed back after
       the read), nothing is claimed, so what the dialog said and what the click did always agree. ``held`` rows are never
       sent. Those rows are already locked by step 1, so it takes no new ROW lock; but setting a row pending inserts into
       ``uq_proposals_file_id_pending``, which waits for any uncommitted transaction that inserted a pending proposal for the
       same file (``store_proposals``) and then fails with 23505 if that one commits. It is written only after step 3 passed,
       and the caller commits it with the claim or rolls both back.

    So the claim takes the listed rows and nothing else, or nothing. Residual, by design: a row approved
    between steps 1 and 2 whose destination breaks a rule changes neither list's claimed rows and is not
    refused. Approval already refuses such a row, and it would not move anyway.

    Postgres may abort this transaction to break a deadlock with a concurrent bulk approve that locks
    rows in another order (``40P01``), on a serialization failure (``40001``), or when a pending proposal committed during
    the send-back breaks the one-pending-per-file index (``23505``, phaze-ys1oo); that answers ``None`` as well, so the operator is shown the current list instead of an error.
    """
    if not listed_version:
        return None
    step = "claim"
    try:
        selection = await get_approved_dispatch_selection(session, lock=True)
        if selection.version != listed_version:
            return None
        groups = await claim_approved_proposals(session, batch_id)
        if groups != selection.groups:
            logger.warning("dispatch: the approved rows changed between the listed check and the claim; nothing was claimed", batch_id=str(batch_id))
            return None
        step = "send-back"
        sent_back = await _send_back_to_review(session, batch_id, [item.proposal_id for item, _reason in selection.back_to_review])
        if sent_back != len(selection.back_to_review):
            logger.warning(
                "dispatch: fewer rows went back to review than were listed; nothing was claimed",
                batch_id=str(batch_id),
                listed=len(selection.back_to_review),
                sent_back=sent_back,
            )
            return None
    except DBAPIError as exc:
        sqlstate = getattr(exc.orig, "sqlstate", None)
        refusable = _SEND_BACK_REFUSAL_SQLSTATES if step == "send-back" else _LOCK_CONFLICT_SQLSTATES
        if sqlstate not in refusable:
            raise
        logger.warning("dispatch: the listed claim lost a race with another writer; nothing was claimed", batch_id=str(batch_id), sqlstate=sqlstate)
        return None
    return ListedClaim(groups, sent_back)


async def _send_back_to_review(session: AsyncSession, batch_id: uuid.UUID, proposal_ids: list[uuid.UUID]) -> int:
    """Send the listed approved rows Execute cannot confirm back to review (phaze-ys1oo). Does NOT commit.

    ``approved -> pending`` is the Undo edge of :data:`~phaze.models.proposal.TRANSITIONS`. ``sent_back_reason`` is written from
    :func:`sent_back_reason_expr` in this same statement (a SET reads the row as it was, so before ``approved_sha256`` is
    cleared), so the review row states the reason that held when it was sent back. ``approved_sha256`` is cleared, so the next
    approval stores the content it is for; ``updated_at`` moves (``clock_timestamp``, as review again does), so every token
    minted for the old row is refused. The WHERE repeats the status and :func:`back_to_review_clause` against the files row as
    this statement reads it. A file holds at most one pending proposal (``uq_proposals_file_id_pending``). The selection already
    lists a row that cannot go back as ``held`` (:func:`held_reason_expr`) and never passes it here; the same two guards stay
    in this WHERE for the race: a row whose file has a pending proposal, or whose newer approved sibling is listed too, is left
    approved, counted short, and the claim refused. A pending row committed after this statement's check raises 23505, which
    :func:`claim_listed_selection` turns into a refused click.
    """
    if not proposal_ids:
        return 0
    ids = bindparam("back_to_review_ids", value=proposal_ids, type_=ARRAY(PGUUID(as_uuid=True)))
    sibling = RenameProposal.__table__.alias("pending_sibling")
    no_pending_sibling = ~exists().where(sibling.c.file_id == RenameProposal.file_id, sibling.c.status == ProposalStatus.PENDING.value)
    newer = RenameProposal.__table__.alias("newer_listed")
    no_newer_listed = ~exists().where(
        newer.c.id == func.any(ids),
        newer.c.file_id == RenameProposal.file_id,
        newer.c.status == ProposalStatus.APPROVED.value,
        tuple_(newer.c.created_at, newer.c.id) > tuple_(RenameProposal.created_at, RenameProposal.id),
    )
    result = await session.execute(
        update(RenameProposal)
        .where(
            RenameProposal.id == func.any(ids),
            RenameProposal.file_id == FileRecord.id,
            RenameProposal.status == ProposalStatus.APPROVED.value,
            back_to_review_clause(),
            no_pending_sibling,
            no_newer_listed,
        )
        .values(
            status=ProposalStatus.PENDING.value, approved_sha256=None, sent_back_reason=sent_back_reason_expr(), updated_at=func.clock_timestamp()
        )
        .returning(RenameProposal.id)
    )
    sent = set(result.scalars().all())
    kept = [str(proposal_id) for proposal_id in proposal_ids if proposal_id not in sent]
    logger.info("dispatch: sent back to review, the approved content could not be confirmed", batch_id=str(batch_id), count=len(sent))
    if kept:
        logger.warning(
            "dispatch: a row could not go back to review; its file has a pending or a newer approved proposal",
            batch_id=str(batch_id),
            proposal_ids=kept,
        )
    return len(sent)


JUST_CLAIMED_SECONDS = 60
"""How recent, by the database clock, an ``executing`` claim must be to count as one another click made just now.

``start_execution`` commits its claim and then seeds the batch in Redis straight away; that gap is
milliseconds, and 60 s covers a slow seed on a loaded machine with room to spare. It stays far below the
time a batch left behind by a dead dispatch keeps its rows ``executing`` before the reconciler releases
them, so such rows never make a stale list read as "already started".
"""


async def has_just_claimed_proposals(session: AsyncSession) -> bool:
    """Whether a claim made in the last :data:`JUST_CLAIMED_SECONDS` still holds rows ``executing``.

    The claim stamps ``updated_at`` with the claiming transaction's ``now()``; it is compared with
    ``statement_timestamp()``, so both sides are the database's clock, never this process's.
    """
    recent = func.statement_timestamp() - func.make_interval(0, 0, 0, 0, 0, 0, JUST_CLAIMED_SECONDS)
    stmt = select(exists().where(RenameProposal.status == ProposalStatus.EXECUTING.value, RenameProposal.updated_at >= recent))
    return bool((await session.execute(stmt)).scalar_one())


_RELEASE_PAGE = 1_000
"""Proposal ids per ``IN`` list in :func:`release_unsent_proposals`: one bind each, far under asyncpg's 32,767 cap."""


async def release_unsent_proposals(session: AsyncSession, batch_id: uuid.UUID, proposal_ids: Collection[uuid.UUID]) -> int:
    """Withdraw ``batch_id``'s claim on rows whose job provably never reached the broker. COMMITS. Returns how many moved.

    ``executing -> approved``, ``exec_batch_id`` cleared, so the operator's approval stands and the
    next Execute dispatches the row again. This is the dispatcher withdrawing its own claim, NOT a
    review transition, which is why it is not an edge in :data:`~phaze.models.proposal.TRANSITIONS`
    (see the comment there). The guard is the caller's knowledge that no job for these rows exists
    -- a refused start, a chunk whose enqueue failed before the broker connection was live, or a
    chunk the loop never reached. An AMBIGUOUS enqueue is never passed here: its job may exist.

    ``WHERE status = 'executing' AND exec_batch_id = batch_id`` keeps a row the agent already
    reported on, or a row another batch has since claimed, untouched. The session is rolled back
    first: this runs on the dispatch's failure paths too, where the caller's transaction state is
    not known.
    """
    await session.rollback()
    ids = list(proposal_ids)
    if not ids:
        return 0
    # phaze-yflu8.4, the release rule: these rows never started (no job of theirs reached the broker), so it is the
    # unstarted-release form, which saves whatever the batch's job rows prove and never blocks the release. The UPDATE
    # itself says ``exec_started_at IS NULL``: a row a claim stamped after all (its job did land) is the job's to report.
    await save_proofs_before_unstarted_release(session, batch_id, set(ids))
    released = 0
    for start in range(0, len(ids), _RELEASE_PAGE):
        result = await session.execute(
            update(RenameProposal)
            .where(
                RenameProposal.id.in_(ids[start : start + _RELEASE_PAGE]),
                RenameProposal.status == ProposalStatus.EXECUTING.value,
                RenameProposal.exec_batch_id == batch_id,
                RenameProposal.exec_started_at.is_(None),
            )
            .values(status=ProposalStatus.APPROVED.value, exec_batch_id=None, updated_at=func.now())
        )
        # An UPDATE's rowcount is the rows it changed (asyncpg reports the command tag), so nothing is fetched.
        released += cast("CursorResult[Any]", result).rowcount
    await session.commit()
    return released


class BatchProposalRow(NamedTuple):
    """One proposal a batch has claimed, as the Execute page names it."""

    proposal_id: uuid.UUID
    original_filename: str
    proposed_filename: str


_BATCH_LISTING_CAP = 50
"""Proposals named on the in-flight batch card; the card says how many more there are."""


async def list_batch_proposals(session: AsyncSession, batch_id: uuid.UUID, *, limit: int = _BATCH_LISTING_CAP) -> tuple[list[BatchProposalRow], int]:
    """The proposals ``batch_id`` has claimed and the agent has not yet reported on, plus their full count.

    Read-only. ``WHERE status = 'executing' AND exec_batch_id = batch_id`` is exactly the claim
    :func:`claim_approved_proposals` made (phaze-jm3z5), so a row the agent has since reported on
    drops out of the listing -- the card names what is still in flight, not what ever was.
    """
    in_batch = (RenameProposal.exec_batch_id == batch_id, RenameProposal.status == ProposalStatus.EXECUTING.value)
    total = (await session.execute(select(func.count()).select_from(RenameProposal).where(*in_batch))).scalar_one()
    result = await session.execute(
        select(RenameProposal.id, FileRecord.original_filename, RenameProposal.proposed_filename)
        .join(FileRecord, RenameProposal.file_id == FileRecord.id)
        .where(*in_batch)
        .order_by(RenameProposal.created_at, RenameProposal.id)
        .limit(limit)
    )
    return [BatchProposalRow(r.id, r.original_filename, r.proposed_filename) for r in result.all()], int(total)


async def count_revoked_skipped_proposals(session: AsyncSession) -> int:
    """Count APPROVED proposals whose Agent has been revoked.

    Surfaces the N in the controller-rendered banner copy
    ``"Agent X revoked; N proposals skipped"`` (D-09 step 2).
    """
    stmt = (
        select(func.count())
        .select_from(RenameProposal)
        .join(FileRecord, RenameProposal.file_id == FileRecord.id)
        .join(Agent, FileRecord.agent_id == Agent.id)
        .where(
            RenameProposal.status == ProposalStatus.APPROVED,
            Agent.revoked_at.is_not(None),
        )
    )
    result = await session.execute(stmt)
    return int(result.scalar_one() or 0)


def chunk_proposals(
    items: list[ExecuteBatchProposalItem],
    size: int = _CHUNK_SIZE,
) -> list[list[ExecuteBatchProposalItem]]:
    """Split ``items`` into sub-lists of length ``<= size``.

    Pure / synchronous. ``chunk_proposals([], 500) == []``. For ``N`` items the
    return has ``ceil(N / size)`` chunks where every non-final chunk has length
    exactly ``size``.
    """
    return [items[i : i + size] for i in range(0, len(items), size)]
