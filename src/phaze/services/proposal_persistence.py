"""Sequential, transaction-neutral persistence for filename proposals."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import func, select
import structlog

from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.date_convention import CONTEXT_KEY as DATE_CONVENTION_CONTEXT_KEY
from phaze.services.destination_validation import source_name_of, trim_path_parts, validate_proposed_destination
from phaze.services.pg_text import sanitize_pg_text


if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.services.proposal_parsing import BatchProposalResponse


# Preserve the facade's historical logger name so warning attribution is unchanged.
logger = structlog.get_logger("phaze.services.proposal")

DESTINATION_VIOLATIONS_KEY = "destination_violations"
"""``context_used`` key holding the rules the model's proposal broke when it was stored (phaze-vecbf).

The row itself keeps the model's values unaltered; approval re-runs the validator on the stored
values, so this list is the record of what the model proposed, not the gate.
"""

LLM_MODEL_CONTEXT_KEY = "llm_model"
"""``context_used`` key holding the model that produced this proposal (phaze-qe6dp). Rows written before it lack the key."""


def _sanitize_json(value: Any) -> Any:
    """Recursively strip PostgreSQL-unstorable characters from JSON-compatible values."""
    if isinstance(value, str):
        return sanitize_pg_text(value)
    if isinstance(value, dict):
        return {k: _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json(v) for v in value]
    return value


async def store_proposals(
    session: AsyncSession,
    file_ids: list[str],
    batch_response: BatchProposalResponse,
    files_context: list[dict[str, Any]],
    *,
    model: str | None = None,
    insert_factory: Callable[[type[RenameProposal]], Any],
    clamp_confidence: Callable[[float], float],
) -> int:
    """Upsert the one active pending proposal per file without owning the transaction.

    The statements intentionally execute sequentially on the caller's single ``AsyncSession``.
    Apart from respecting SQLAlchemy's non-concurrent session contract, this preserves the
    established last-write-wins behavior when a malformed model response repeats a file index.
    This function never commits, flushes, or rolls back; the task adapter retains transaction
    ownership.
    """
    count = 0
    current_paths = await _current_paths(session, file_ids)
    for proposal in batch_response.proposals:
        idx = proposal.file_index
        if not (0 <= idx < len(file_ids)):
            logger.warning("proposal file_index out of range — skipping", file_index=idx, batch_size=len(file_ids))
            continue
        fid = file_ids[idx]
        confidence = clamp_confidence(proposal.confidence)
        context_used = {
            "artist": proposal.artist,
            "event_name": proposal.event_name,
            "venue": proposal.venue,
            "date": proposal.date,
            "source_type": proposal.source_type,
            "stage": proposal.stage,
            "day_number": proposal.day_number,
            "b2b_partners": proposal.b2b_partners,
            "episode_number": proposal.episode_number,
            "part": proposal.part,
            "input_context": files_context[idx],
        }
        date_provenance = files_context[idx].get(DATE_CONVENTION_CONTEXT_KEY)
        if date_provenance is not None:
            context_used[DATE_CONVENTION_CONTEXT_KEY] = date_provenance
        if model is not None:
            context_used[LLM_MODEL_CONTEXT_KEY] = model
        context_used = _sanitize_json(context_used)

        # phaze-0l2m7: the model's spaces around the name and around every folder part are dropped before the row is
        # stored and shown, so the operator approves the text they see. Approval and Execute never trim, they refuse.
        filename = proposal.proposed_filename.strip()
        path_raw = proposal.proposed_path
        if path_raw:
            path_raw = trim_path_parts(path_raw).strip("/")
            while "//" in path_raw:
                path_raw = path_raw.replace("//", "/")

        # phaze-vecbf: a proposal that breaks a name or folder rule is stored as the model wrote it and
        # flagged here; approval refuses it until the operator edits it (review R1 F6).
        current_path = current_paths.get(fid)
        violations = validate_proposed_destination(filename, path_raw or None, source_name_of(current_path) if current_path is not None else None)
        if violations:
            context_used[DESTINATION_VIOLATIONS_KEY] = [violation.code for violation in violations]
            logger.warning("proposal breaks the destination rules; stored blocked", file_id=fid, violations=[v.code for v in violations])

        row = {
            "id": uuid.uuid4(),
            "file_id": uuid.UUID(fid),
            "proposed_filename": sanitize_pg_text(filename),
            "proposed_path": sanitize_pg_text(path_raw) if path_raw else path_raw,
            "confidence": confidence,
            "status": ProposalStatus.PENDING,
            "context_used": context_used,
            "reason": sanitize_pg_text(proposal.reasoning),
        }
        stmt = insert_factory(RenameProposal).values(**row)
        stmt = stmt.on_conflict_do_update(
            index_elements=["file_id"],
            index_where=(RenameProposal.status == "pending"),
            set_={
                "proposed_filename": stmt.excluded.proposed_filename,
                "proposed_path": stmt.excluded.proposed_path,
                "confidence": stmt.excluded.confidence,
                "context_used": stmt.excluded.context_used,
                "reason": stmt.excluded.reason,
                # phaze-ys1oo: new proposal text is a new decision; Execute's "sent back" note was about the old one.
                "sent_back_reason": None,
                "updated_at": func.now(),
            },
        )
        await session.execute(stmt)
        count += 1
    return count


async def _current_paths(session: AsyncSession, file_ids: list[str]) -> dict[str, str]:
    """Map each file id to its ``current_path``: the file a move starts from, whose extension the name must keep."""
    ids = [uuid.UUID(fid) for fid in file_ids]
    if not ids:
        return {}
    rows = (await session.execute(select(FileRecord.id, FileRecord.current_path).where(FileRecord.id.in_(ids)))).all()
    return {str(file_id): current_path for file_id, current_path in rows}
