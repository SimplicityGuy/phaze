"""The approved content a seeded proposal carries (phaze-ys1oo).

Every production path that approves a proposal stores ``approved_sha256``, the file hash the approval was checked against,
and Execute moves an approved row only while it still equals ``files.sha256_hash``; a row with none goes back to review as
``approval_unrecorded``. A test that seeds an ``approved`` or ``executing`` row directly stands in for such an approval, so it
stores the same thing: the file row's own ``sha256_hash``, read in the INSERT or UPDATE itself, so it is exactly the value the
file row holds at that moment. A test that wants the NULL case seeds ``approved_sha256=None`` and says so.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal


if TYPE_CHECKING:
    import uuid

    from sqlalchemy.sql.elements import ColumnElement


_CARRIES_APPROVAL = frozenset({ProposalStatus.APPROVED, ProposalStatus.EXECUTING})


def approved_content(file_id: uuid.UUID | ColumnElement[uuid.UUID], status: ProposalStatus | str) -> ColumnElement[str] | None:
    """``approved_sha256`` for a row seeded at ``status`` on ``file_id``: the file's hash if approved or executing, else None."""
    if ProposalStatus(status) not in _CARRIES_APPROVAL:
        return None
    return select(FileRecord.sha256_hash).where(FileRecord.id == file_id).scalar_subquery()


def approved_content_of_row() -> ColumnElement[str]:
    """``approved_sha256`` for an ``update(RenameProposal)`` that approves rows: each row's own file hash."""
    return select(FileRecord.sha256_hash).where(FileRecord.id == RenameProposal.file_id).scalar_subquery()
