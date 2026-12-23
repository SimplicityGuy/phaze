"""Read-only count of stored proposals whose destination breaks the name or folder rules (phaze-vecbf).

Operator decision "Block at approve" (epic phaze-9sftf, 2026-12-14): proposals stored before the
rules existed stay stored; approval and dispatch refuse the ones that break a rule, and each row
shows why. This audit says how many there are, so the operator knows the size of the backlog
before deciding what to do with it. It only reads: ``phaze proposals audit-destinations`` runs it
inside a READ ONLY transaction.

Terminal rows (EXECUTED, FAILED) are left out: they record a move that already happened or failed,
and no rule change can affect them.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import select

from phaze.models.file import FileRecord
from phaze.models.proposal import TERMINAL_STATUSES, ProposalStatus, RenameProposal
from phaze.services.destination_validation import source_name_of, validate_proposed_destination


if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession


AUDIT_PAGE_SIZE = 1_000
"""Proposals read per round trip; the whole table is walked by id, never loaded at once."""

LIVE_STATUSES: tuple[ProposalStatus, ...] = tuple(status for status in ProposalStatus if status not in TERMINAL_STATUSES)
"""The statuses the audit reads: every one a row can still leave."""


@dataclass
class DestinationAudit:
    """What one audit pass found: rows read, rows breaking a rule (by status), and how often each rule broke."""

    checked: Counter[str] = field(default_factory=Counter)
    violating: Counter[str] = field(default_factory=Counter)
    by_rule: Counter[str] = field(default_factory=Counter)

    @property
    def total_checked(self) -> int:
        return sum(self.checked.values())

    @property
    def total_violating(self) -> int:
        return sum(self.violating.values())

    def as_lines(self) -> list[str]:
        """The report ``phaze proposals audit-destinations`` prints, one count per line."""
        lines = [f"checked: {self.total_checked} live proposals ({', '.join(status.value for status in LIVE_STATUSES)})"]
        lines.append(f"violating: {self.total_violating}")
        lines.extend(f"  status {status.value}: {self.violating[status.value]} of {self.checked[status.value]}" for status in LIVE_STATUSES)
        lines.extend(f"  rule {code}: {count}" for code, count in sorted(self.by_rule.items()))
        return lines


async def audit_destinations(session: AsyncSession, *, page_size: int = AUDIT_PAGE_SIZE) -> DestinationAudit:
    """Count the live proposals whose stored destination breaks a rule. Reads only; never writes or commits."""
    audit = DestinationAudit()
    after: uuid.UUID | None = None
    while True:
        query = (
            select(RenameProposal.id, RenameProposal.status, RenameProposal.proposed_filename, RenameProposal.proposed_path, FileRecord.current_path)
            .join(FileRecord, RenameProposal.file_id == FileRecord.id)
            .where(RenameProposal.status.in_([status.value for status in LIVE_STATUSES]))
            .order_by(RenameProposal.id)
            .limit(page_size)
        )
        if after is not None:
            query = query.where(RenameProposal.id > after)
        rows = (await session.execute(query)).all()
        for proposal_id, status, proposed_filename, proposed_path, current_path in rows:
            after = proposal_id
            audit.checked[status] += 1
            violations = validate_proposed_destination(proposed_filename, proposed_path, source_name_of(current_path))
            if violations:
                audit.violating[status] += 1
                audit.by_rule.update({violation.code for violation in violations})
        if len(rows) < page_size:
            return audit
