"""The form a reviewed row's APPROVE button sends (phaze-qo9bp): the row's version and the digest of what the page showed."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from phaze.models.file import FileRecord
from phaze.models.proposal import RenameProposal
from phaze.services.proposal_queries import review_digest


if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession


async def reviewed_form(session: AsyncSession, proposal: RenameProposal | uuid.UUID, **extra: str) -> dict[str, str]:
    """``expected_updated_at`` and ``content_digest`` from the real digest function, read from the stored row and its file now.

    Plain columns, never an entity: a re-read entity would sit in the identity map and change what the route under test renders
    (a file loaded without its set profile loses the glyph), and it works for a proposal the test holds expired or without its file.
    """
    proposal_id = proposal if not isinstance(proposal, RenameProposal) else proposal.id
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
    ).one()
    digest = review_digest(
        proposal_id=proposal_id,
        before_filename=row.original_filename,
        before_destination=row.current_path,
        proposed_filename=row.proposed_filename,
        proposed_path=row.proposed_path,
        confidence=row.confidence,
        file_sha256=row.sha256_hash,
    )
    return {"expected_updated_at": row.updated_at.isoformat(), "content_digest": digest, **extra}
