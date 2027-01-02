"""RenameProposal model - AI-generated rename/move proposals."""

from __future__ import annotations

from datetime import datetime  # noqa: TC003  (SQLAlchemy resolves Mapped[] annotations at runtime)
import enum
from typing import TYPE_CHECKING
import uuid

from sqlalchemy import DateTime, Float, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from phaze.models.base import Base, TimestampMixin


if TYPE_CHECKING:
    from phaze.models.file import FileRecord


class ProposalStatus(enum.StrEnum):
    """Status of a rename proposal. :data:`TRANSITIONS` is the whole state machine.

    D-28 extended this enum with EXECUTED and FAILED, the terminal outcomes the agent reports
    through PATCH /api/internal/agent/proposals/{id}/state.

    phaze-jm3z5 adds EXECUTING: the row is claimed by an Execute batch (``exec_batch_id`` names it)
    and a job carrying its source, destination and filename may be queued or running on the agent.
    Undo, edit and reject cannot leave it -- the job was frozen at dispatch, so a change made after
    it would be ignored by the move and then contradicted by the agent's report (review R1 F1).
    """

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTING = "executing"
    EXECUTED = "executed"
    FAILED = "failed"


TERMINAL_STATUSES: frozenset[ProposalStatus] = frozenset({ProposalStatus.EXECUTED, ProposalStatus.FAILED})
"""Statuses no transition leaves: the authoritative record that a rename was (or was not) applied."""

TRANSITIONS: dict[ProposalStatus, frozenset[ProposalStatus]] = {
    ProposalStatus.PENDING: frozenset({ProposalStatus.APPROVED, ProposalStatus.REJECTED}),
    # Undo (operator), the dispatch claim (POST /execution/start), and the agent's report for a job
    # queued before EXECUTING existed (phaze-jm3z5 keeps those landing after the deploy).
    ProposalStatus.APPROVED: frozenset({ProposalStatus.PENDING, ProposalStatus.EXECUTING, ProposalStatus.EXECUTED, ProposalStatus.FAILED}),
    ProposalStatus.REJECTED: frozenset({ProposalStatus.PENDING}),
    # Only the agent's report leaves EXECUTING. The dispatcher withdrawing a claim whose job provably
    # never reached the broker (``execution_dispatch.release_unsent_proposals``) is deliberately NOT
    # an edge here: as an edge it would be reachable from an operator route, which could pull a row
    # out from under a LIVE job and let it be dispatched twice (the junk-review rule, enums/junk_review.py).
    # phaze-o63kv's two withdrawals are not edges either, for the same reason: cancelling a batch
    # releases only rows no job has started (``exec_started_at IS NULL``, and the agent's claim check
    # then refuses them), and the stranded-batch reconciler only rows whose jobs are no longer live.
    ProposalStatus.EXECUTING: frozenset({ProposalStatus.EXECUTED, ProposalStatus.FAILED}),
    ProposalStatus.EXECUTED: frozenset(),
    ProposalStatus.FAILED: frozenset(),
}
"""Allowed ``from -> {to}`` moves. Terminal statuses map to the empty set, so nothing leaves them."""


def allowed_from(target: ProposalStatus) -> frozenset[ProposalStatus]:
    """Every status a row may move to ``target`` from."""
    return frozenset(source for source, targets in TRANSITIONS.items() if target in targets)


# The review-UI state machine (phaze-uu17), stated ONCE next to the enum it constrains.

# It lived in routers/proposals.py until phaze-a6hm.11, which needed the SAME fact in two places:
# the router, which enforces it on the write, and the propose workspace render, which greys out the
# checkbox of a row that cannot legally transition. Those two must never disagree -- a UI that
# offers a checkbox the server will silently refuse is how "50 approved" gets reported for 12 real
# transitions -- and they cannot import each other (routers/proposals imports routers/shell for the
# propose list context, so the reverse edge would be a cycle). Hoisting it to the model, which both
# already import, is what makes ONE definition reachable from both.

# Terminal EXECUTED/FAILED rows are the authoritative record that a rename was applied and must
# never be flipped back by the UI, so PENDING is the only legal from-state for approve/reject.
# Both sets are DERIVED from TRANSITIONS (phaze-jm3z5), so a status added there is excluded here
# unless an edge says otherwise: EXECUTING reaches neither, which is what refuses undo, edit and
# reject on a claimed row. Undo also accepts PENDING itself (a no-op re-click, not an edge).
APPROVE_REJECT_FROM = allowed_from(ProposalStatus.APPROVED) & allowed_from(ProposalStatus.REJECTED)
UNDO_FROM = allowed_from(ProposalStatus.PENDING) | {ProposalStatus.PENDING}


class RenameProposal(TimestampMixin, Base):
    """AI-generated rename/move proposal for a file."""

    __tablename__ = "proposals"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    file_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("files.id"), nullable=False)
    proposed_filename: Mapped[str] = mapped_column(Text, nullable=False)
    proposed_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=ProposalStatus.PENDING)
    context_used: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # phaze-jm3z5 (migration 103): the Execute batch (the ``exec:{batch_id}`` id) that claimed this
    # row at dispatch. Stamped with the APPROVED -> EXECUTING claim, cleared when the dispatcher
    # releases a row whose job never reached the broker, and KEPT on the terminal row as the record of
    # which batch moved it. NULL on every row no dispatch has claimed.
    exec_batch_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # phaze-o63kv (migration 105): when the agent's claim check (POST .../claim) let this row's move
    # begin. Stamped once, by the job that owns ``exec_batch_id``; cleared whenever the claim is
    # withdrawn. Cancelling a batch releases only rows where it is NULL: a row whose move has begun
    # stays EXECUTING until the agent reports it, so the next Execute cannot claim it a second time.
    exec_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # phaze-ys1oo (migration 108): the file's ``sha256_hash`` the approval was checked against, written by the
    # approving UPDATE itself (single, bulk, folder) from the value the reviewed digest was compared with, never
    # re-read from ``files`` at write time. Execute moves a row only while it still equals ``files.sha256_hash``
    # (``execution_dispatch.back_to_review_clause``). Cleared on every way back to ``pending`` (undo, review again,
    # Execute's send-back) and on reject; kept while ``executing`` and on the terminal row, and by a release back to
    # ``approved``. Migration 108 filled it for the rows approved or executing at the upgrade.
    approved_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # phaze-ys1oo (migration 108): why Execute sent this proposal back to ``pending`` instead of moving it, one of
    # ``execution_dispatch.SentBackReason``: ``content_changed`` (the file's hash is not the approved one) or
    # ``approval_unrecorded`` (no approved hash was stored). The review row says so while it is set. Cleared by the next
    # approval, edit, rejection, undo or new proposal text.
    sent_back_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)

    file: Mapped[FileRecord] = relationship(lazy="raise")

    # ``uq_proposals_file_id_pending`` mirrors alembic revision 019: a partial
    # UNIQUE index enforcing one PENDING proposal per file (D-04). It is the
    # ON CONFLICT target for ``services.proposal.store_proposals``' upsert.
    # Kept here so autogenerate / the ORM stay in sync with the migration.
    __table_args__ = (
        Index("ix_proposals_status", "status"),
        Index("uq_proposals_file_id_pending", "file_id", unique=True, postgresql_where=text("status = 'pending'")),
        Index("ix_proposals_exec_batch_id", "exec_batch_id"),
    )
