"""CueWriteLog model -- one row per CUE sheet generate click, and what the agent did with it (phaze-bujj6).

Before this table a CUE write was fire-and-forget: ``POST /cue/files/{media_id}/generate`` enqueued
``write_cue_sheet`` and nothing recorded that phaze had added a file to the archive, whether the
write failed, or how many versions sat beside a recording (review R5 F5). Modelled on
:class:`phaze.models.tag_write_log.TagWriteLog`: the control plane inserts a ``queued`` row and the
owning agent reports the outcome through ``PATCH /api/internal/agent/cue-writes/{log_id}``.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 -- SQLAlchemy resolves Mapped[] annotations at runtime
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from phaze.enums.cue_write import CueWriteStatus
from phaze.models.base import Base, TimestampMixin


__all__ = ["CueWriteLog", "CueWriteStatus"]

_STATUSES_SQL = ", ".join(f"'{status.value}'" for status in sorted(CueWriteStatus))


class CueWriteLog(TimestampMixin, Base):
    """One CUE write request and its outcome.

    ``content_sha256`` is the reviewed source binding's digest of the rendered CUE text
    (``CueSourceBinding.content_sha256``), so two rows with the same digest asked for the same bytes.
    ``written_at`` is when the agent's outcome was recorded; it is NULL while the row is ``queued``.
    ``created_at`` (from the mixin) is when the click queued it.
    """

    __tablename__ = "cue_write_log"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    file_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("files.id"), nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    cue_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    cue_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    written_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_cue_write_log_file_id", "file_id"),
        Index("ix_cue_write_log_created_at", "created_at"),
        # The DB half of the queued guard: services/cue_writer.py takes an advisory lock before it
        # checks for a queued row, and this index refuses a second one if anything ever skips that.
        Index("uq_cue_write_log_one_queued_per_file", "file_id", unique=True, postgresql_where=text("status = 'queued'")),
        # BARE constraint names: the ck naming convention adds the table prefix (phaze-x8tof).
        CheckConstraint(f"status IN ({_STATUSES_SQL})", name="known_status"),
        CheckConstraint("(status = 'queued') = (written_at IS NULL)", name="written_at_iff_reported"),
        CheckConstraint("(status IN ('noop', 'written')) = (cue_path IS NOT NULL AND cue_version IS NOT NULL)", name="path_iff_file"),
        CheckConstraint("cue_version IS NULL OR cue_version >= 1", name="cue_version_positive"),
        CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="content_sha256_hex"),
    )
