"""Wire contract for the agent -> control CUE-write result callback (phaze-bujj6).

``PATCH /api/internal/agent/cue-writes/{log_id}`` is how the owning agent reports what
``write_cue_sheet`` did, so the control plane's ``cue_write_log`` row leaves ``queued``. Same shape
as ``schemas.agent_tag_writes``: the agent never touches Postgres (D-25), and ``extra="forbid"``
per D-16.
"""

from __future__ import annotations

import uuid  # noqa: TC003 -- pydantic resolves annotations at runtime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from phaze.enums.cue_write import CueWriteStatus


# The column is unbounded Text; this is the DoS guard (parity with agent_tag_writes).
ERROR_MESSAGE_MAX = 2000
# Same bound as WriteCueSheetPayload/CueSourceCheck's audio_path: a CUE sits beside its audio.
_CUE_PATH_MAX = 16384


class CueWriteResultPayload(BaseModel):
    """Terminal outcome of one on-agent CUE write.

    ``written`` and ``noop`` name a file (the new one, or the identical newest one already there);
    ``failed`` names none. ``queued`` is refused: a callback that re-asserted it would strand the row.
    """

    model_config = ConfigDict(extra="forbid")

    status: CueWriteStatus
    cue_path: str | None = Field(default=None, min_length=1, max_length=_CUE_PATH_MAX)
    cue_version: int | None = Field(default=None, ge=1)
    error_message: str | None = Field(default=None, max_length=ERROR_MESSAGE_MAX)

    @model_validator(mode="after")
    def file_iff_written(self) -> CueWriteResultPayload:
        if self.status == CueWriteStatus.QUEUED:
            raise ValueError("a CUE write callback must report a terminal status, not 'queued'")
        names_file = self.cue_path is not None and self.cue_version is not None
        if names_file != (self.status in {CueWriteStatus.WRITTEN, CueWriteStatus.NOOP}):
            raise ValueError("written and noop name the CUE file and its version; failed names neither")
        return self


class CueWriteResultResponse(BaseModel):
    """Ack for a CUE-write result callback."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str
    log_id: uuid.UUID
    status: CueWriteStatus
    # False when the row had already left ``queued``: a duplicate or late report is a 200 no-op.
    applied: bool
