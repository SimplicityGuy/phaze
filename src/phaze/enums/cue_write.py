"""Cue-write-status enum (DB-free).

Lives outside :mod:`phaze.models` for the same reason as :mod:`phaze.enums.tag_write`: the agent-side
``write_cue_sheet`` task and the ``phaze.schemas.agent_cue_writes`` wire contract name these statuses
inside the agent worker, which must not import SQLAlchemy (D-25).
"""

from __future__ import annotations

import enum


class CueWriteStatus(enum.StrEnum):
    """Outcome of one ``POST /cue/files/{media_id}/generate`` click.

    ``queued`` is the only state the control plane writes. The owning agent moves the row to one
    of the three terminal states through ``PATCH /api/internal/agent/cue-writes/{log_id}``.
    """

    # The row exists and ``write_cue_sheet`` was handed to the owning agent. At most one per file
    # (``uq_cue_write_log_one_queued_per_file``), so two jobs never write beside the same audio.
    QUEUED = "queued"
    # A new ``.cue`` / ``.vN.cue`` was created; ``cue_path`` and ``cue_version`` name it.
    WRITTEN = "written"
    # The job ended without writing: a stale source, a path outside the scan roots, a disk error.
    FAILED = "failed"
    # The newest CUE beside the audio already holds these exact bytes, so nothing was written.
    # ``cue_path`` and ``cue_version`` name that existing file.
    NOOP = "noop"


TERMINAL_CUE_WRITE_STATUSES: frozenset[CueWriteStatus] = frozenset({CueWriteStatus.WRITTEN, CueWriteStatus.FAILED, CueWriteStatus.NOOP})
