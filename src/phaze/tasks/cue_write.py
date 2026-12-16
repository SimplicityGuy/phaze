"""SAQ task: write_cue_sheet -- CUE file write on the agent's media mount (phaze-6bkk).

``POST /cue/{tracklist_id}/generate`` used to call ``write_cue_file`` inside the api process. Under
DIST-01 the api container has no media mount, so ``path.open("w", ...)`` raised
``FileNotFoundError`` on a parent directory that does not exist there -- for every CUE sheet,
always -- behind a toast that told the operator to check filesystem permissions. The api now
renders the CUE text (pure string work over rows it already holds) and enqueues the bytes here,
onto the OWNING agent's ``meta`` lane, where the archive really is.

phaze-bujj6 (review R5 F5): no longer fire-and-forget. It used to be, on the reasoning that a CUE
sheet's only durable artifact is the file on disk -- which left phaze's one archive write with no
record anywhere: not which ``.cue`` files phaze added, not whether a write failed, not how many
versions sat beside a recording. The control plane now inserts a ``cue_write_log`` row in
``queued`` before it enqueues this job (``services.cue_writer``), and the job reports what it did
through ``PATCH /api/internal/agent/cue-writes/{log_id}``: ``written`` with the new path and
version, ``noop`` when the newest CUE beside the audio already holds these exact bytes (nothing
is written, so repeated clicks no longer pile up ``.v2.cue``, ``.v3.cue``), or ``failed`` with the
reason. As in ``write_file_tags``, an outcome is never a job failure; only a callback that cannot
reach the control plane raises, so SAQ retries the report rather than losing it. A job queued by
an older controller carries no ``log_id`` and reports nothing.

Requires the media mount to be READ-WRITE on the meta lane (docker-compose.agent.yml) -- see
``phaze.tasks.tag_write`` for the phaze-mwvt / phaze-au0r cross-reference.

This module MUST NOT import phaze.database, phaze.models.*, or sqlalchemy.
Enforced by tests/shared/core/test_task_split.py (Plan 10 / D-25).
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from phaze.config import AgentSettings, get_settings
from phaze.enums.cue_write import CueWriteStatus
from phaze.schemas.agent_cue_writes import ERROR_MESSAGE_MAX, CueWriteResultPayload
from phaze.schemas.agent_tasks import CueSourceCheck, WriteCueSheetPayload
from phaze.services.agent_client import AgentApiAuthError, AgentApiClientError
from phaze.services.containment import resolve_contained_twin
from phaze.services.cue_generator import retarget_cue_file_line, write_cue_file_unless_identical


if TYPE_CHECKING:
    import uuid

    from phaze.services.agent_client import PhazeAgentClient


logger = structlog.get_logger(__name__)


def _write_sync(audio_path: Path, content: str, scan_roots: list[str]) -> tuple[Path, int, bool]:
    """Containment-check the audio path, then write the next CUE version beside it unless the newest is identical.

    Returns ``(path, version, written)``; ``written`` is False when the newest CUE already holds
    these bytes and nothing was created (phaze-bujj6).

    The containment check runs HERE, against the agent's own configured scan roots, rather than on
    the control plane: ``audio_path`` originates as agent-reported ``FileRecord.current_path`` and
    can be re-pointed by ``PATCH /agent/proposals``, and only the agent's filesystem can resolve
    symlinks honestly (``Path.resolve()`` against a path that does not exist in the api container
    normalizes lexically and proves nothing). Same symlink-safe resolve-then-compare the executor
    uses for its move destinations (T-26-11-S1).

    phaze-pqib3 (seam C5): that resolve is also what makes the RETARGET below necessary, which is
    why the two sit together. ``services/selected_cue.py`` (for ``routers/cue.py::generate_selected_cue``) renders ``FILE "<basename>"`` from
    the UNRESOLVED ``current_path`` -- the only name the api can know -- while the line above then
    writes the sheet beside the RESOLVED file. For a symlink into a differently-named target the
    sheet therefore landed in the target's directory naming the symlink, and ``FILE`` is a bare
    name that every consumer resolves relative to the ``.cue``'s OWN directory. This function is
    the first and only place that knows both halves, so it reconciles them: the sheet names the
    file it is actually placed beside. Nothing is retargeted for a path that is its own realpath,
    which is every non-symlinked file in the archive.
    """
    # phaze-9pg11: `audio_path` (FileRecord.current_path) is stored NFC-normalized (the identity/
    # dedup key); resolve it against the real on-disk entry so the CUE sheet's ``FILE`` directive
    # names the audio file's ACTUAL on-disk name -- an NFD-named file's stored path otherwise never
    # matches its own directory entry. phaze-2tei9: the twin is looked up FIRST and containment is
    # checked on IT, so the sheet is only ever written beside a path that was itself checked.
    resolved, _owning_root = resolve_contained_twin(str(audio_path), scan_roots)
    return write_cue_file_unless_identical(retarget_cue_file_line(content, resolved.name), resolved)


async def _report(ctx: dict[str, Any], log_id: uuid.UUID | None, result: CueWriteResultPayload) -> None:
    """Report the outcome when the job has a ``cue_write_log`` row. A failure here raises, so SAQ retries."""
    if log_id is not None:
        api: PhazeAgentClient = ctx["api_client"]
        await api.patch_cue_write(log_id, result)


async def _fail(ctx: dict[str, Any], payload: WriteCueSheetPayload, reason: str) -> dict[str, Any]:
    """Record a terminal ``failed`` outcome; with no row to record it on (an old job), raise as before."""
    if payload.log_id is None:
        raise ValueError(reason)
    logger.warning("cue write failed", file_id=str(payload.file_id), log_id=str(payload.log_id), error=reason)
    await _report(ctx, payload.log_id, CueWriteResultPayload(status=CueWriteStatus.FAILED, error_message=reason[:ERROR_MESSAGE_MAX]))
    return {"file_id": str(payload.file_id), "log_id": str(payload.log_id), "status": str(CueWriteStatus.FAILED)}


async def write_cue_sheet(ctx: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Write one pre-rendered CUE sheet next to its audio file on the agent, and report what happened."""
    payload = WriteCueSheetPayload.model_validate(kwargs)
    cfg = get_settings()
    scan_roots = list(cfg.scan_roots) if isinstance(cfg, AgentSettings) else []

    if payload.source_binding is not None:
        if hashlib.sha256(payload.content.encode()).hexdigest() != payload.source_binding.content_sha256:
            return await _fail(ctx, payload, "CUE content does not match the reviewed artifact")
        # No controller DB connection survives this HTTP round-trip. A selection/inventory
        # change while the job waited in the queue is refused before the first disk write; so is
        # a row that already left ``queued`` (a duplicate of a job that already reported).
        api: PhazeAgentClient = ctx["api_client"]
        try:
            await api.check_cue_source(
                CueSourceCheck(file_id=payload.file_id, audio_path=payload.audio_path, source_binding=payload.source_binding, log_id=payload.log_id)
            )
        except (AgentApiClientError, AgentApiAuthError) as exc:
            # A 4xx is the controller's answer and will not change on a retry. A 5xx or a network
            # error is not an answer, so it propagates and SAQ retries the whole job.
            if payload.log_id is None:
                raise
            return await _fail(ctx, payload, f"the controller refused this CUE write: {exc}")

    logger.info("cue write started", file_id=str(payload.file_id), tracklist_id=str(payload.tracklist_id), log_id=str(payload.log_id))

    # phaze-9dwb: the whole blocking sequence (exists() + iterdir() version scan, compare, create,
    # write) is ONE thread offload -- the same discipline the api used to lack. The agent's event
    # loop runs the Phase-46 liveness heartbeat, so a hung mount must not block it.
    try:
        cue_path, version, written = await asyncio.to_thread(_write_sync, Path(payload.audio_path), payload.content, scan_roots)
    except (OSError, ValueError, RuntimeError) as exc:
        # Containment refusals (ValueError), disk errors and a lost version race all end the same
        # way: nothing new was written. Without a row to record that on, keep the old raise.
        if payload.log_id is None:
            raise
        return await _fail(ctx, payload, f"{type(exc).__name__}: {exc}")

    status = CueWriteStatus.WRITTEN if written else CueWriteStatus.NOOP
    await _report(ctx, payload.log_id, CueWriteResultPayload(status=status, cue_path=str(cue_path), cue_version=version))
    logger.info(
        "cue write completed",
        file_id=str(payload.file_id),
        tracklist_id=str(payload.tracklist_id),
        log_id=str(payload.log_id),
        cue_version=version,
        status=str(status),
    )
    return {"file_id": str(payload.file_id), "cue_filename": cue_path.name, "cue_version": version, "status": str(status)}
