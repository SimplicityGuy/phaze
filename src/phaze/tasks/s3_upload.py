"""SAQ task: ``upload_file_s3`` (registered under the SAQ function name ``s3_upload``) --
httpx multipart-PUT upload of a media file to presigned URLs.

The file-server agent (which owns the media mount) uploads a cloud-routed file by PUTting each
multipart part to a presigned URL the control plane minted (control initiates the multipart upload,
presigns the part URLs, and completes it -- KSTAGE-02 / D-01). The agent holds NO S3 client SDK
and NO bucket credentials: the byte transfer is httpx-only. It collects each part's ETag from the PUT
response header and reports the ordered ``(part_number, etag)`` list through a control-side callback
(D-04); there are NO S3-side per-part checksums -- the pod's end-to-end sha256 is the single
integrity gate.

This module MUST NOT import the app ORM/async DB engine NOR the S3 client SDK -- the import
boundary is enforced by tests/shared/core/test_task_split.py (D-25 + KSTAGE-02 boundary). It carries ONLY
stdlib (asyncio/pathlib), phaze.config (AgentSettings narrowing), phaze.schemas.agent_s3, httpx,
phaze.services.media_path_resolve (stdlib-only NFC/NFD fallback, phaze-9pg11), and
references PhazeAgentClient via ctx["api_client"] at runtime.

Transport invariants (mirrors push.py D-06/D-07 timeout layering):
- parts are streamed one at a time (read one ``part_size_bytes`` chunk, PUT it, release it) so peak
  memory is bounded to a single part regardless of file size.
- the outer ``asyncio.wait_for`` guard sits ABOVE the per-request httpx timeout so a SAQ job-net
  cancellation (CancelledError, NOT TimeoutError) and an outer wedge both reap the in-flight request
  before propagating -- the transfer is never swallowed (no silent partial-success callback).
- a non-2xx part PUT is a retryable RuntimeError (SAQ retry path).
- a missing/unreadable ``original_path`` is a clear TERMINAL error -- the task NEVER falls back to a
  local copy and NEVER reports completion (KSTAGE-02 invariant).
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from phaze.config import AgentSettings, get_settings
from phaze.runtime_config import effective_settings
from phaze.schemas.agent_s3 import UploadedPart, UploadFileS3Payload
from phaze.services.media_path_resolve import resolve_media_path


if TYPE_CHECKING:
    from phaze.services.agent_client import PhazeAgentClient


# Bound the error snippet that crosses into a RuntimeError / SAQ job error so a runaway response body
# cannot ship a multi-megabyte string into the logs (mirrors push._STDERR_SNIPPET_MAX).
_BODY_SNIPPET_MAX = 500

# The asyncio.wait_for guard is applied PER PART, above each PUT's httpx timeout, so the request's own
# read kill fires first and this only caps a request that wedges without honoring it. It must NOT wrap
# the whole multi-part loop: one fixed budget for the whole transfer times out every file larger than
# one part (phaze-g37f).
_OUTER_TIMEOUT_BUFFER_SEC = 30

# WR-03 (mirrored from push): the SAQ job-net timeout a producer MUST stamp on an upload_file_s3
# enqueue. It sits strictly ABOVE the summed per-part asyncio guards so SAQ never cancels the
# coroutine before those guards fire. The upload leg reuses the agent's transport timeout
# (AgentSettings.push_timeout_sec, default 600) -- the file-server agent's generic byte-transfer I/O
# bound -- so no new config knob is introduced for the same deployment concern.
_SAQ_JOB_TIMEOUT_MARGIN_SEC = 30

# Per-part transport budget default: the control plane cannot see the agent's
# AgentSettings.push_timeout_sec, so the producer derives the SAQ net from the documented default.
_DEFAULT_PER_PART_TIMEOUT_SEC = 600


def upload_file_saq_timeout_sec(part_count: int, *, per_part_timeout_sec: int = _DEFAULT_PER_PART_TIMEOUT_SEC) -> int:
    """SAQ job-net timeout a producer MUST stamp on an ``s3_upload`` enqueue, SCALED by part count.

    Each part gets its OWN ``per_part_timeout_sec + _OUTER_TIMEOUT_BUFFER_SEC`` asyncio guard inside the
    transfer loop, so a multi-part upload's total wall-clock budget is the SUM of the per-part budgets.
    The SAQ net sits strictly ABOVE that sum (plus a fixed margin) so SAQ never cancels the coroutine
    before the in-loop guards fire (WR-03). A single fixed cap would time out every multi-GB upload,
    because N parts would share one budget (phaze-g37f).
    """
    parts = max(1, part_count)
    return (per_part_timeout_sec + _OUTER_TIMEOUT_BUFFER_SEC) * parts + _SAQ_JOB_TIMEOUT_MARGIN_SEC


# Single-part baseline, retained for callers/tests that reference a nominal value. Multi-part producers
# MUST call ``upload_file_saq_timeout_sec(part_count)`` so the SAQ net scales with the transfer.
UPLOAD_FILE_SAQ_TIMEOUT_SEC = upload_file_saq_timeout_sec(1)

# phaze-oj7x: the EXPLICIT SAQ retries a producer MUST stamp on an ``s3_upload`` enqueue -- ZERO. The
# control plane owns the only re-drive (``/failed`` -> ``cloud_staging.redrive_upload`` aborts the prior
# multipart and re-stages a fresh one; the stranded-staging reaper is the backstop). The agent calls
# ``report_upload_failed`` BEFORE it re-raises, so a SAQ retry would replay presigned URLs of the
# now-ABORTED multipart: ``NoSuchUpload`` per part, burning the re-drive budget and orphaning a fresh
# multipart each cycle. With ``retries=0`` the job settles ``failed``, which releases its
# ``s3_upload:<file_id>`` key so the re-drive's enqueue can land (SAQ's ``_enqueue`` only overwrites a key
# in 'aborted'/'complete'/'failed'). It must be passed EXPLICITLY: ``apply_project_job_defaults`` raises an
# unset ``retries`` to ``worker_max_retries``, which re-arms the replay.
S3_UPLOAD_SAQ_RETRIES = 0


def _agent_settings() -> AgentSettings:
    """Return the AgentSettings for this worker process (mirrors push._agent_settings).

    ``upload_file_s3`` is registered ONLY on the agent worker (``PHAZE_ROLE=agent``), so
    ``effective_settings(get_settings())`` returns an :class:`AgentSettings`. The module-level ``settings`` singleton is
    ``ControlSettings``-typed and intentionally lacks the agent-only ``push_timeout_sec`` field, so we
    MUST resolve via ``effective_settings(get_settings())`` and narrow.
    """
    cfg = effective_settings(get_settings())
    if not isinstance(cfg, AgentSettings):  # pragma: no cover - defensive; worker always agent-role
        msg = f"upload_file_s3 requires PHAZE_ROLE=agent; effective_settings(get_settings()) returned {type(cfg).__name__}"
        raise RuntimeError(msg)
    return cfg


async def _transfer_parts(payload: UploadFileS3Payload, *, transport_timeout_sec: int) -> list[UploadedPart]:
    """PUT each part to its presigned URL and return the ordered (part_number, etag) list.

    Reads one ``part_size_bytes`` chunk at a time so peak memory stays bounded to a single part.
    A missing source is a TERMINAL RuntimeError; a non-2xx part PUT is a retryable RuntimeError.
    """
    # `original_path` is stored NFC-normalized (the identity/dedup key, phaze-9pg11); resolve it
    # against the real on-disk entry before opening -- an NFD-named file's stored path otherwise
    # never matches its own directory entry (permanent "missing source" TERMINAL error below).
    src = Path(await asyncio.to_thread(resolve_media_path, payload.original_path))
    try:
        # open() goes off-loop too (phaze-2yjf): on the media mount (typically NFS/SMB) it issues
        # lookup/open RPCs and can block as long as a read on a hung mount, wedging the agent's event
        # loop, every co-scheduled lane task and the liveness heartbeat with it.
        fh = await asyncio.to_thread(src.open, "rb")
    except OSError as exc:
        # Missing/unreadable source. TERMINAL -- NEVER fall back to a local copy (KSTAGE-02).
        msg = f"upload_file_s3: cannot read original_path {payload.original_path!r} for file_id={payload.file_id}: {exc}"
        raise RuntimeError(msg) from exc

    parts: list[UploadedPart] = []
    try:
        async with httpx.AsyncClient(timeout=transport_timeout_sec) as http:
            for part_number, url in enumerate(payload.part_urls, start=1):
                # Each part is read off-loop (phaze-1lvp): an on-loop read of the media mount blocks
                # the event loop, and a hard NFS stall blocks it indefinitely, starving the liveness
                # heartbeat (whose own wait_for cannot fire on a blocked loop) into a false DEAD.
                # Reads are sequential and the handle is not shared, so a thread per read is safe.
                chunk = await asyncio.to_thread(fh.read, payload.part_size_bytes)
                if not chunk:
                    # Source exhausted before all presigned URLs were used (e.g. a shorter file than
                    # the presign assumed). Stop -- the parts collected so far are the real upload.
                    break
                # Per-PART wait_for: see _OUTER_TIMEOUT_BUFFER_SEC.
                response = await asyncio.wait_for(
                    http.put(url, content=chunk),
                    timeout=transport_timeout_sec + _OUTER_TIMEOUT_BUFFER_SEC,
                )
                if response.status_code // 100 != 2:
                    snippet = response.text[:_BODY_SNIPPET_MAX]
                    msg = f"upload_file_s3: part {part_number} PUT returned {response.status_code} for file_id={payload.file_id}: {snippet}"
                    raise RuntimeError(msg)
                etag = response.headers.get("ETag", "").strip('"')
                parts.append(UploadedPart(part_number=part_number, etag=etag))
    finally:
        # close() on a read-only handle flushes nothing and is normally a local no-op, but
        # off-load it too for symmetry with open/read -- cheap insurance against an NFS client
        # that revalidates attributes on close.
        await asyncio.to_thread(fh.close)
    return parts


async def upload_file_s3(ctx: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Upload a cloud-routed file to presigned S3 part URLs over httpx, then report ETags via HTTP.

    Every part PUTs a ``part_size_bytes`` slice to ``part_urls[N-1]`` and collects the response
    ETag (D-04). On success -> ``api.report_upload_complete(file_id, parts)`` (control completes the
    multipart upload and flips the file forward) and returns a status dict. A terminal/transfer
    failure -- a non-2xx part PUT, a missing/unreadable source, or a wedged per-part wait_for
    (RuntimeError/TimeoutError) -- calls ``api.report_upload_failed(file_id, detail)`` before
    re-raising, so control runs its bounded re-drive / at-cap spill instead of stranding the
    cloud_job UPLOADING (phaze-lssv). A SAQ job-net cancellation (CancelledError) reaps the in-flight
    request and re-raises WITHOUT a callback (SAQ owns the re-drive; no premature terminal report).
    NO local fallback ever.

    phaze-jsrt: ``report_upload_complete`` itself is ALSO guarded. Every byte is already transferred
    by the time this callback fires,
    so a failure delivering it (a 5xx on ``CompleteMultipartUpload``, a 409 from an unresolved staging
    bucket, a DB error on the post-complete CAS/enqueue, or any other transport failure) must still
    call ``report_upload_failed`` before re-raising -- otherwise ``S3_UPLOAD_SAQ_RETRIES = 0`` makes
    the failure terminal with NO callback at all, stranding ``cloud_job`` UPLOADING until the 6h
    stranded-staging reaper aborts the multipart and discards the fully-uploaded object.
    """
    payload = UploadFileS3Payload.model_validate(kwargs)
    api: PhazeAgentClient = ctx["api_client"]
    cfg = _agent_settings()

    try:
        parts = await _transfer_parts(payload, transport_timeout_sec=cfg.push_timeout_sec)
    except asyncio.CancelledError:
        # A SAQ job-net cancellation (CancelledError, NOT TimeoutError -- WR-03). The httpx
        # AsyncClient is closed by its ``async with`` on the way out, so the in-flight request is
        # reaped before we re-raise. SAQ owns the re-drive; we do NOT report completion or failure on
        # a cancelled transfer (no partial-success callback, no premature terminal report).
        raise
    except (RuntimeError, TimeoutError, httpx.HTTPError, OSError) as exc:
        # phaze-lssv: the control plane's bounded re-drive / at-cap spill lives behind
        # report_upload_failed; without this callback the cloud_job stays UPLOADING (leaking a kueue
        # in-flight cap slot and a staged S3 object) until the 6h reaper. Notify, then re-raise so SAQ
        # still marks the job failed; the notify is best-effort and must not mask the original error.
        #
        # The tuple must include httpx.HTTPError and OSError (phaze-7lxp): a real transport failure
        # (connection reset, DNS, TLS, ReadTimeout) is an httpx.HTTPError, not TimeoutError/RuntimeError,
        # and a mid-loop fh.read() failure is an OSError; both are commoner than the two errors
        # _transfer_parts raises itself. CancelledError (a BaseException) is handled by the clause above.
        with contextlib.suppress(Exception):
            await api.report_upload_failed(payload.file_id, detail=str(exc)[:_BODY_SNIPPET_MAX])
        raise

    try:
        await api.report_upload_complete(payload.file_id, parts)
    except asyncio.CancelledError:
        # A SAQ job-net cancellation racing the completion callback: no premature report either way,
        # SAQ owns whatever comes next.
        raise
    except Exception as exc:
        # See the docstring (phaze-jsrt): a completion-callback failure is reported too, best-effort.
        with contextlib.suppress(Exception):
            await api.report_upload_failed(payload.file_id, detail=str(exc)[:_BODY_SNIPPET_MAX])
        raise
    return {"file_id": str(payload.file_id), "status": "uploaded"}
