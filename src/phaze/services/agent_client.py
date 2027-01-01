"""PhazeAgentClient -- internal-agent HTTP wrapper (D-09..D-13).

Single httpx.AsyncClient wrapper every file-bound SAQ task on the agent uses
to POST/PUT/PATCH state changes back to the application server.

The client funnels every call through a tenacity retry loop that retries 5xx
and transient network errors three times with exponential-jitter backoff but
**never retries 4xx** (auth or validation errors must surface immediately).

Decisions:
- D-09: mirrors DiscogsographyClient pattern (one httpx.AsyncClient per instance).
- D-10: one method per endpoint, Pydantic models in/out.
- D-11: tenacity funnel, ``stop_after_attempt(3)``, ``wait_exponential_jitter``,
  4xx never retried, 5xx + ConnectError/Timeout retried.
- D-12: 4-class exception hierarchy -- ``AgentApiError`` base + ``AgentApiAuthError``
  (401/403, no retry) + ``AgentApiClientError`` (other 4xx, no retry) +
  ``AgentApiServerError`` (5xx + network, after retry exhaustion).
- D-13: DEBUG on success, WARNING on failure; bearer token NEVER logged.

Schemas referenced in the ``TYPE_CHECKING`` block live in ``phaze.schemas.agent_*``.
Endpoint methods import response schemas lazily so runtime loading does not depend on
type-only imports.
"""

from __future__ import annotations

from pathlib import Path
import ssl
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential_jitter


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    import uuid

    from phaze.schemas.agent_analysis import (
        AnalysisFailurePayload,
        AnalysisFailureResponse,
        AnalysisProgressPayload,
        AnalysisWritePayload,
        AnalysisWriteResponse,
        PresignDownloadMetadata,
    )
    from phaze.schemas.agent_companion_capture import CaptureReport, CaptureResponse
    from phaze.schemas.agent_companion_features import CompanionFeaturesChunk, CompanionFeaturesResponse
    from phaze.schemas.agent_config import AgentConfigResponse

    # phaze-bujj6 CUE-write result callback.
    from phaze.schemas.agent_cue_writes import CueWriteResultPayload, CueWriteResultResponse

    # D-06 execution-batch schema.
    from phaze.schemas.agent_exec_batches import ExecBatchProgressPayload
    from phaze.schemas.agent_execution import (
        ExecutionLogCreate,
        ExecutionLogCreateResponse,
        ExecutionLogPatch,
        ExecutionLogPatchResponse,
    )
    from phaze.schemas.agent_files import FileMoveRequest, FileMoveResponse, FileUpsertChunk, FileUpsertResponse
    from phaze.schemas.agent_heartbeat import HeartbeatRequest
    from phaze.schemas.agent_identity import AgentIdentity
    from phaze.schemas.agent_junk_quarantine import JunkQuarantineResultPayload, JunkQuarantineResultResponse
    from phaze.schemas.agent_metadata import MetadataFailurePayload, MetadataFailureResponse, MetadataWriteRequest, MetadataWriteResponse
    from phaze.schemas.agent_proposals import (
        ProposalClaimAnswer,
        ProposalExecutionClaim,
        ProposalStatePatch,
        ProposalStateResponse,
    )
    from phaze.schemas.agent_push import PushedResponse, PushFailedResponse, PushMismatchResponse
    from phaze.schemas.agent_s3 import UploadedPart, UploadedResponse, UploadFailedResponse
    from phaze.schemas.agent_scan_batches import ScanBatchPatch, ScanBatchPatchResponse

    # phaze-5cvbz scratch-janitor liveness probe schema.
    from phaze.schemas.agent_scratch import ScratchLivenessResponse

    # phaze-6bkk tag-write result callback; phaze-anrw4 pre-write snapshot callback.
    from phaze.schemas.agent_tag_writes import (
        TagWriteBeforeSnapshotPayload,
        TagWriteBeforeSnapshotResponse,
        TagWriteResultPayload,
        TagWriteResultResponse,
    )
    from phaze.schemas.agent_tasks import CueSourceCheck


logger = structlog.get_logger(__name__)

# Short, hardcoded per-request timeout for the best-effort analysis
# progress POST. 2s connect (the phase that stalls under event-loop/GIL starvation),
# 5s read/write/pool. Deliberately NOT an AgentSettings knob -- the client is
# settings-free by design; mirrors the hardcoded _DOWNLOAD_CONNECT_TIMEOUT_S /
# _DOWNLOAD_READ_TIMEOUT_S precedent in job_runner.py. If a knob is ever needed,
# follow the push_connect_timeout_sec pattern in phaze.config instead.
_PROGRESS_TIMEOUT = httpx.Timeout(5.0, connect=2.0)

# The runtime-config poll's per-request timeout (phaze-mvq8z.20) -- same shape as the progress
# POST's, for the same reason: best-effort, and fired on every heartbeat tick.
_CONFIG_POLL_TIMEOUT = httpx.Timeout(5.0, connect=2.0)


class AgentApiError(Exception):
    """Base for all PhazeAgentClient errors."""


class AgentApiAuthError(AgentApiError):
    """401 / 403 from the server. NEVER retried (D-12)."""


class AgentApiClientError(AgentApiError):
    """Any 4xx that is not auth. NEVER retried (D-12).

    ``status_code`` and ``detail`` (the FastAPI ``{"detail": ...}`` string, when the body carries one)
    let a caller tell one 4xx from another -- the execute task needs a 409 ("this proposal is no
    longer claimed for the batch", one proposal's outcome) apart from a 404 ("this controller has no
    such route", fail the whole job closed), phaze-hbfms. Both default to ``None`` so the existing
    one-argument construction everywhere keeps working.
    """

    def __init__(self, message: str, *, status_code: int | None = None, detail: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


def _response_detail(response: httpx.Response) -> str | None:
    """The ``detail`` string of a FastAPI error body, or ``None`` when the body has none."""
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail if isinstance(detail, str) else None


class AgentApiServerError(AgentApiError):
    """5xx after retries exhausted, or persistent ConnectError/Timeout (D-12)."""


def _should_retry(exc: BaseException) -> bool:
    """Retry only on transient network errors and 5xx HTTP responses.

    NEVER retry on 4xx -- auth/validation errors must surface immediately
    (D-11, D-32). Tested in ``tests/agents/services/test_agent_client.py`` via
    ``route.call_count`` assertions.
    """
    # httpx.TransportError is the base of EVERY transport-level failure: connect/read/write/pool
    # timeouts (TimeoutException) AND connect/read/write/network errors (NetworkError). The prior
    # narrow tuple (ConnectError, ReadTimeout, WriteTimeout) silently EXCLUDED ConnectTimeout and
    # PoolTimeout -- both TimeoutException subclasses -- so a "host up but not accepting in time"
    # boot-ordering failure escaped unwrapped and crashed the agent watcher (2026-06-21, 316
    # restarts). 4xx/5xx arrive as HTTPStatusError (handled below), so widening here cannot swallow
    # an auth/client error.
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return 500 <= exc.response.status_code < 600
    return False


def _resolve_verify(verify: ssl.SSLContext | str | bool) -> ssl.SSLContext | bool:
    """Turn a CA-bundle PATH into an :class:`ssl.SSLContext`, passing anything else through.

    httpx 0.28's ``create_ssl_context`` deprecated ``verify=<str>``: it still accepts a path,
    warns, and then does exactly the two-branch mapping below. This function is that mapping,
    lifted from the implementation being deprecated (``httpx/_config.py``), so today's behaviour
    is byte-for-byte what httpx already does and tomorrow's is pinned here instead of removed
    upstream.

    Doing it here rather than at each call site is deliberate. ``verify`` is phaze's ONLY TLS
    trust anchor for agent callbacks (D-03/D-04 / AUTH-02) and every production caller
    reaches it through this class -- ``construct_agent_client`` passes ``cfg.agent_ca_file``, a
    path string, and the analysis job pod inherits that. The failure mode of letting the
    deprecation run to removal is not a warning going away: it is a client that stops verifying
    against the internal CA while still reporting that it verifies.

    A DIRECTORY resolves through ``capath`` and a file through ``cafile``, matching httpx.
    ``cfg.agent_ca_file`` is always a file (``agent_bootstrap`` stats it and refuses a zero-byte
    one), so the directory branch is for parity with what callers were previously allowed to
    pass, not for a caller that exists today.
    """
    if not isinstance(verify, str):
        return verify
    if Path(verify).is_dir():
        return ssl.create_default_context(capath=verify)
    return ssl.create_default_context(cafile=verify)


class PhazeAgentClient:
    """HTTP client adapter for the internal agent API on the application server.

    Mirrors the ``DiscogsographyClient`` pattern (``services/discogs_matcher.py``):
    construct with ``base_url`` + ``token``, call async methods, ``close()`` when
    done. The bearer token is injected as a default ``Authorization`` header on
    the underlying ``httpx.AsyncClient`` so every request inherits it; the token
    is **never** stored as an instance attribute (D-13 hardening; see threat
    model T-26-02-I).

    The ``_client`` constructor parameter exists for respx test injection only
    (leading underscore = private). Production code never passes it. ``_retry_sleep``
    is the same convention, for skipping real backoff waits in tests (see ``__init__``).
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 30.0,
        verify: ssl.SSLContext | str | bool = True,
        _client: httpx.AsyncClient | None = None,
        _retry_sleep: Callable[[int | float], Awaitable[None] | None] | None = None,
    ) -> None:
        """Construct the client.

        D-03/D-04: ``verify`` is threaded through to
        ``httpx.AsyncClient(verify=...)``. Accepts an ``ssl.SSLContext``,
        a file path string pointing at a CA bundle, or a bool. Default
        ``True`` preserves backwards compatibility with all existing
        respx-based tests (RESEARCH Pitfall 10) -- respx mocks below
        the TLS layer so cert validation is bypassed there.

        A path string is resolved to an ``ssl.SSLContext`` by
        :func:`_resolve_verify` before it reaches httpx, which deprecated
        ``verify=<str>`` in 0.28 -- see that function for why the mapping
        lives here rather than at each call site.

        Production callers (``construct_agent_client`` in
        ``phaze.tasks._shared.agent_bootstrap``) pass
        ``verify=cfg.agent_ca_file`` so the agent's httpx client trusts
        the operator-distributed internal CA and rejects any other.

        The ``_retry_sleep`` constructor parameter exists for test injection only
        (leading underscore = private, same convention as ``_client``). Production
        code never passes it, so ``AsyncRetrying`` keeps its own default sleep
        (tenacity's real ``asyncio.sleep``-backed wait) and the D-11 backoff timing
        is unchanged. A test that would otherwise burn real wall time on
        ``wait_exponential_jitter`` (phaze-vh38w) passes a fast/instrumented
        callable here -- the wait DELAY is still computed and handed to it, so a
        test can assert on the requested delays rather than merely skipping them.
        """
        self.base_url = base_url
        self._client = _client or httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            verify=_resolve_verify(verify),
        )
        self._retry_sleep = _retry_sleep

    async def close(self) -> None:
        """Close the underlying httpx.AsyncClient (releases connection pool)."""
        await self._client.aclose()

    # Retry funnel -- every endpoint method routes through here (D-11).

    async def _request(
        self,
        method: str,
        path: str,
        *,
        max_attempts: int = 3,
        quiet_transport_errors: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        """Execute one HTTP call with tenacity retry policy.

        Retry policy (D-11):
        - ``max_attempts`` total (default 3); ``wait_exponential_jitter(initial=0.5, max=4.0)``.
        - Retry on any ``httpx.TransportError`` (connect/read/write/pool timeout +
          connect/network error) and 5xx.
        - 4xx surfaces immediately (no retry) via ``_should_retry``.

        Exception mapping (D-12):
        - 401 / 403 -> ``AgentApiAuthError``.
        - Other 4xx -> ``AgentApiClientError``.
        - 5xx after retries / persistent network -> ``AgentApiServerError``.

        ``max_attempts`` and ``quiet_transport_errors`` are keyword-only, consumed
        here, and never forwarded to httpx. Defaults preserve the standard D-11
        behavior for every endpoint; the analysis progress path (OBS-01)
        opts out with ``max_attempts=1`` + ``quiet_transport_errors=True`` to stay
        cheap-to-fail and quiet under sustained transport failure. When
        ``quiet_transport_errors`` is set, the transport-error log line drops from
        WARNING to DEBUG; the HTTPStatusError branch is unaffected.
        """
        retrying_kwargs: dict[str, Any] = {
            "stop": stop_after_attempt(max_attempts),
            "wait": wait_exponential_jitter(initial=0.5, max=4.0),
            "retry": retry_if_exception(_should_retry),
            "reraise": True,
        }
        # Only override tenacity's own default `sleep` (real asyncio.sleep) when a test has
        # injected one via `_retry_sleep` -- production callers never set it, so this branch
        # never executes outside tests and AsyncRetrying's real-time backoff is untouched.
        if self._retry_sleep is not None:
            retrying_kwargs["sleep"] = self._retry_sleep
        try:
            async for attempt in AsyncRetrying(**retrying_kwargs):
                with attempt:
                    response = await self._client.request(method, path, **kwargs)
                    response.raise_for_status()
                    logger.debug("agent_api method=%s path=%s status=%d", method, path, response.status_code)
                    return response
        except httpx.HTTPStatusError as e:
            status_code = e.response.status_code
            logger.warning(
                "agent_api method=%s path=%s status=%d error=HTTPStatusError",
                method,
                path,
                status_code,
            )
            if status_code in (401, 403):
                raise AgentApiAuthError(f"{method} {path} -> {status_code}") from e
            if 400 <= status_code < 500:
                raise AgentApiClientError(
                    f"{method} {path} -> {status_code}: {e.response.text}",
                    status_code=status_code,
                    detail=_response_detail(e.response),
                ) from e
            raise AgentApiServerError(f"{method} {path} -> {status_code} after retries") from e
        except httpx.TransportError as e:
            # Every transport-level failure (connect/read/write/pool timeout + connect/network
            # error) maps to a retryable AgentApiServerError. Matches _should_retry's predicate so
            # the class that is retried is exactly the class that is wrapped -- no transport error
            # can escape this funnel unwrapped (the 2026-06-21 ConnectTimeout crash-loop class).
            log = logger.debug if quiet_transport_errors else logger.warning
            log("agent_api method=%s path=%s error=%s", method, path, type(e).__name__)
            raise AgentApiServerError(f"{method} {path} network failure after retries") from e
        # Defensive: tenacity AsyncRetrying with reraise=True always either returns
        # via ``return response`` above or re-raises. This line should be
        # unreachable; keep it as a tripwire if tenacity behavior changes.
        raise AssertionError("AsyncRetrying loop exited without returning or raising")

    # Endpoint methods (D-10 -- one per /api/internal/agent/* resource).

    async def whoami(self) -> AgentIdentity:
        """GET /api/internal/agent/whoami -- resolve token -> agent identity."""
        from phaze.schemas.agent_identity import AgentIdentity  # noqa: PLC0415

        response = await self._request("GET", "/api/internal/agent/whoami")
        return AgentIdentity.model_validate(response.json())

    async def upsert_files(self, payload: FileUpsertChunk) -> FileUpsertResponse:
        """POST /api/internal/agent/files -- chunked file-record upsert."""
        from phaze.schemas.agent_files import FileUpsertResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            "/api/internal/agent/files",
            json=payload.model_dump(mode="json"),
        )
        result = FileUpsertResponse.model_validate(response.json())
        if result.content_held:
            # phaze-g6is1: the controller kept these rows' recorded hash because they carry reviewed
            # state; the files on disk no longer match it. Logged here so both the scan and the watcher say so.
            logger.warning(
                "agent_api upsert: controller kept the recorded content of moved files whose bytes changed on disk",
                content_held=result.content_held,
                chunk_size=len(payload.files),
                see="the controller log names each file and the reasons",
            )
        return result

    async def move_file(self, payload: FileMoveRequest) -> FileMoveResponse:
        """POST /api/internal/agent/files/move -- a settled file that arrived by an in-tree move (phaze-oxn2m).

        A control plane older than this route answers 404, raised as ``AgentApiClientError``.
        """
        from phaze.schemas.agent_files import FileMoveResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            "/api/internal/agent/files/move",
            json=payload.model_dump(mode="json"),
        )
        return FileMoveResponse.model_validate(response.json())

    async def put_metadata(self, file_id: uuid.UUID, payload: MetadataWriteRequest) -> MetadataWriteResponse:
        """PUT /api/internal/agent/metadata/{file_id} -- partial metadata upsert (CR-01)."""
        from phaze.schemas.agent_metadata import MetadataWriteResponse  # noqa: PLC0415

        response = await self._request(
            "PUT",
            f"/api/internal/agent/metadata/{file_id}",
            json=payload.model_dump(mode="json", exclude_unset=True),
        )
        return MetadataWriteResponse.model_validate(response.json())

    async def put_analysis(self, file_id: uuid.UUID, payload: AnalysisWritePayload) -> AnalysisWriteResponse:
        """PUT /api/internal/agent/analysis/{file_id} -- essentia analysis upsert (D-26).

        **Grids go only to a server that advertises them (phaze-7hcgn.5 finding D).** A control plane that predates
        ``subwindows``/``beat_grid`` forbids unknown fields, so sending them is a 422, and ``FAILURE_IS_TERMINAL``
        turns that into a discarded analysis -- on any rollout that upgrades an agent before its server. So when the
        payload carries a grid, whoami is asked first, on every such PUT (a later server upgrade or rollback is
        followed, never cached past), and the grids are left out unless it lists ``analysis_grids``. This is a
        capability check rather than a retry-without-grids on 422: a 422 cannot say WHICH field the server refused,
        and retrying on it would also mask a genuine validation defect in the core fields.

        **Not knowing is not the same as "the server lacks them" (phaze-t04h6.4).** A server that ANSWERS whoami
        without a capability gets the PUT without that field, as above. A whoami that FAILS raises instead, before any
        PUT is sent: the server deletes a file's stored grids and embeddings whenever a windows-replacing PUT omits
        them, so a PUT stripped because of a transient whoami failure would discard what this run computed AND the
        rows the last run stored. The raise is the class the PUT itself raises on the same failure
        (:class:`AgentApiServerError` for a transport error or a 5xx), so both lanes retry the completion exactly as
        they retry a failed PUT: the SAQ ``process_file`` job by its SAQ retry, the burst pod by exiting
        ``EXIT_CALLBACK`` for reconcile to re-drive.
        """
        from phaze.schemas.agent_analysis import AnalysisWriteResponse  # noqa: PLC0415

        grids = sorted(payload.model_fields_set & {"subwindows", "beat_grid"})
        has_embeddings = "embeddings" in payload.model_fields_set
        exclude: set[str] = set()
        if grids or has_embeddings:
            capabilities = await self._server_capabilities()
            from phaze.schemas.agent_identity import ANALYSIS_EMBEDDINGS_CAPABILITY, ANALYSIS_GRIDS_CAPABILITY  # noqa: PLC0415

            if grids and ANALYSIS_GRIDS_CAPABILITY not in capabilities:
                from phaze.services.grid_drops import record_grid_drop  # noqa: PLC0415

                exclude |= set(grids)
                record_grid_drop(
                    "server_capability", f"{', '.join(grids)} of file {file_id}: the control plane does not accept grids", count=len(grids)
                )
            if has_embeddings and ANALYSIS_EMBEDDINGS_CAPABILITY not in capabilities:
                from phaze.services.analysis_embeddings import record_embedding_drop  # noqa: PLC0415

                exclude.add("embeddings")
                record_embedding_drop("server_capability", f"embeddings of file {file_id}: the control plane does not accept embeddings")
        response = await self._request(
            "PUT",
            f"/api/internal/agent/analysis/{file_id}",
            json=payload.model_dump(mode="json", exclude_unset=True, exclude=exclude),
        )
        return AnalysisWriteResponse.model_validate(response.json())

    async def _server_capabilities(self) -> list[str]:
        """The control plane's whoami capabilities, or a raise when they cannot be learned (see :meth:`put_analysis`).

        An :class:`AgentApiError` from whoami propagates as it is: it is what the PUT would raise for the same failure.
        Anything else (a body that does not parse as an identity) is wrapped in :class:`AgentApiServerError`, the
        retryable class, because the server answered but said nothing usable about what it accepts.
        """
        try:
            identity = await self.whoami()
        except AgentApiError as exc:
            logger.warning("agent_api capabilities unknown, completion PUT not sent error=%s", type(exc).__name__)
            raise
        except Exception as exc:
            logger.warning("agent_api capabilities unreadable, completion PUT not sent error=%s", type(exc).__name__)
            msg = "GET /api/internal/agent/whoami -> capabilities unreadable"
            raise AgentApiServerError(msg) from exc
        return list(identity.capabilities)

    async def request_download_url(self, file_id: uuid.UUID) -> tuple[str, str, str | None, PresignDownloadMetadata | None]:
        """POST /api/internal/agent/files/{file_id}/presign-download -- mint a fresh presigned GET URL (KJOB-02).

        Returns ``(download_url, expected_sha256, audio_ext, metadata)``: the short-TTL presigned
        URL the DB-less one-shot pod downloads the file bytes from, the
        ``expected_sha256`` (server-sourced from ``FileRecord.sha256_hash``) it
        integrity-verifies those bytes against -- the only hash a Postgres-free pod
        can check (Pitfall 3) -- ``audio_ext``, the file's real dotless audio
        extension (server-sourced from ``FileRecord.file_type``) the pod uses to name
        the downloaded temp file so essentia's extension-based format detection can
        decode it (cloud-analyze-empty-no-ext), and ``metadata``, the optional
        display-identity block (phaze-sfbx.1) the pod's console banner
        (phaze-sfbx.3) uses for a human-readable frame. ``audio_ext`` is ``None`` against an
        older control plane that omits it; the pod then falls back to the URL suffix.
        ``metadata`` is likewise ``None`` (never an error) against a control plane that omits
        the block -- the pod degrades to a UUID-only banner. A FRESH presign is requested per
        call at pod start, so replay-after-expiry defense is the server's short-TTL minting
        concern (T-52-05).

        Inherits the tenacity retry policy (D-11) + exception hierarchy (D-12) via the
        ``_request`` funnel -- 5xx retries up to the cap, 4xx surfaces immediately; no
        bespoke retry loop (D-02). The bearer token rides the default Authorization
        header only and is never logged (D-13; T-52-04). ``file_id`` rides the path only
        (AUTH-01); no body.

        The server endpoint is the KSTAGE-03 counterpart to this client method.
        """
        from phaze.schemas.agent_analysis import PresignDownloadResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            f"/api/internal/agent/files/{file_id}/presign-download",
        )
        resp = PresignDownloadResponse.model_validate(response.json())
        return resp.download_url, resp.expected_sha256, resp.audio_ext, resp.metadata

    async def report_analysis_failed(self, file_id: uuid.UUID, payload: AnalysisFailurePayload) -> AnalysisFailureResponse:
        """POST /api/internal/agent/analysis/{file_id}/failed -- terminal-failure report.

        Marks the file ``ANALYSIS_FAILED`` on the control plane. Inherits the
        tenacity retry policy (D-11) + exception hierarchy (D-12) via the
        ``_request`` funnel -- 5xx retries, 4xx (e.g. a 422 on a bad body) surface
        immediately. ``file_id`` rides the path only (AUTH-01); the body carries
        ``reason``/``error``."""
        from phaze.schemas.agent_analysis import AnalysisFailureResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            f"/api/internal/agent/analysis/{file_id}/failed",
            json=payload.model_dump(mode="json", exclude_none=True),
        )
        return AnalysisFailureResponse.model_validate(response.json())

    async def report_pushed(self, file_id: uuid.UUID) -> PushedResponse:
        """POST /api/internal/agent/push/{file_id}/pushed -- rsync push success.

        The fileserver agent calls this when ``push_file`` completes with rsync exit 0, so the
        control plane flips the file to ``FileState.PUSHED`` and enqueues ``process_file`` against
        the compute scratch copy (the push -> process_file two-stage handoff; RESEARCH §Critical
        Finding 1). Inherits the tenacity retry policy (D-11) + exception hierarchy (D-12) via the
        ``_request`` funnel -- 5xx retries, 4xx surface immediately. ``file_id`` rides the path only
        (AUTH-01); no body. httpx-only -- NO database import, keeping the agent worker Postgres-free
        (tests/shared/core/test_task_split.py)."""
        from phaze.schemas.agent_push import PushedResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            f"/api/internal/agent/push/{file_id}/pushed",
        )
        return PushedResponse.model_validate(response.json())

    async def report_push_failed(self, file_id: uuid.UUID, detail: str | None = None) -> PushFailedResponse:
        """POST /api/internal/agent/push/{file_id}/failed -- push_file TERMINAL failure (phaze-c53x).

        The fileserver agent calls this on the non-retryable ``push_file`` attempt (SAQ retries
        exhausted, or a non-retryable config/binary error), so control spills the ``cloud_job`` back to
        ``awaiting`` with its cloud budget marked spent -- ``select_backend`` then routes the file to
        local instead of leaving it silently and permanently stranded ``SUBMITTED``. Inherits the
        tenacity retry policy (D-11) + exception hierarchy (D-12) via the ``_request`` funnel --
        5xx retries, 4xx surface immediately. ``file_id`` rides the path only (AUTH-01); the body carries
        only an optional bounded ``detail``. httpx-only -- NO database import, keeping the agent worker
        Postgres-free (tests/shared/core/test_task_split.py)."""
        from phaze.schemas.agent_push import PushFailedRequest, PushFailedResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            f"/api/internal/agent/push/{file_id}/failed",
            json=PushFailedRequest(detail=detail).model_dump(mode="json"),
        )
        return PushFailedResponse.model_validate(response.json())

    async def report_push_mismatch(self, file_id: uuid.UUID) -> PushMismatchResponse:
        """POST /api/internal/agent/push/{file_id}/mismatch -- post-transfer sha256 mismatch.

        The compute agent calls this when the rsync'd scratch copy fails sha256 verification before
        analysis. Control either re-drives the push (keeps the PUSHING slot, D-12) or caps it to a
        terminal failure once ``push_max_attempts`` is reached. Inherits the tenacity retry policy
        (D-11) + exception hierarchy (D-12) via the ``_request`` funnel. ``file_id`` rides the path
        only (AUTH-01); no body. httpx-only -- NO database import, keeping the agent worker
        Postgres-free (tests/shared/core/test_task_split.py)."""
        from phaze.schemas.agent_push import PushMismatchResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            f"/api/internal/agent/push/{file_id}/mismatch",
        )
        return PushMismatchResponse.model_validate(response.json())

    async def scratch_liveness(self, file_ids: list[uuid.UUID]) -> ScratchLivenessResponse:
        """POST /api/internal/agent/scratch/live -- compute-scratch janitor liveness probe (phaze-5cvbz).

        The compute agent's startup janitor (``phaze.tasks.agent_worker._maybe_sweep_scratch``)
        calls this BEFORE deleting an age-eligible scratch entry, asking whether a durable
        ``process_file`` job still claims it -- a fixed ``min_age_sec`` ceiling alone cannot tell
        a job merely waiting behind a concurrency-1 clamp, or parked at the pause ``SENTINEL``,
        from a genuinely orphaned entry (phaze-5cvbz). Also returns ``push_file_active`` (ignores
        ``file_ids``) to gate the shared ``.rsync-partial`` staging directory. Inherits the
        tenacity retry policy (D-11) + exception hierarchy (D-12) via the ``_request`` funnel --
        5xx retries, 4xx surface immediately; the caller treats ANY exception as "unknown,
        defer this sweep pass" rather than falling back to age-only deletion. httpx-only -- NO
        database import, keeping the agent worker Postgres-free (tests/shared/core/test_task_split.py)."""
        from phaze.schemas.agent_scratch import ScratchLivenessRequest, ScratchLivenessResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            "/api/internal/agent/scratch/live",
            json=ScratchLivenessRequest(file_ids=file_ids).model_dump(mode="json"),
        )
        return ScratchLivenessResponse.model_validate(response.json())

    async def report_upload_complete(self, file_id: uuid.UUID, parts: list[UploadedPart]) -> UploadedResponse:
        """POST /api/internal/agent/s3/{file_id}/uploaded -- multipart upload success.

        The file-server agent calls this when ``upload_file_s3`` finishes PUTting every part to its
        presigned URL, passing the ordered ``(part_number, etag)`` list it collected (D-04). Control
        completes the multipart upload and flips the file forward. Inherits the tenacity retry policy
        (D-11) + exception hierarchy (D-12) via the ``_request`` funnel -- 5xx retries, 4xx surface
        immediately. ``file_id`` rides the path only (AUTH-01); the body carries only the parts list.
        httpx-only -- NO database/S3-SDK import, keeping the agent worker Postgres-free *and* SDK-free
        (tests/shared/core/test_task_split.py)."""
        from phaze.schemas.agent_s3 import UploadedRequest, UploadedResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            f"/api/internal/agent/s3/{file_id}/uploaded",
            json=UploadedRequest(parts=parts).model_dump(mode="json"),
        )
        return UploadedResponse.model_validate(response.json())

    async def report_upload_failed(self, file_id: uuid.UUID, detail: str | None = None) -> UploadFailedResponse:
        """POST /api/internal/agent/s3/{file_id}/failed -- multipart upload failure.

        The file-server agent calls this on a terminal/transfer upload failure so control records the
        failure and tears down (or re-drives) the staging upload. Inherits the tenacity retry policy
        (D-11) + exception hierarchy (D-12) via the ``_request`` funnel. ``file_id`` rides the path
        only (AUTH-01); the body carries only an optional bounded ``detail``. httpx-only -- NO
        database/S3-SDK import (tests/shared/core/test_task_split.py)."""
        from phaze.schemas.agent_s3 import UploadFailedRequest, UploadFailedResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            f"/api/internal/agent/s3/{file_id}/failed",
            json=UploadFailedRequest(detail=detail).model_dump(mode="json"),
        )
        return UploadFailedResponse.model_validate(response.json())

    async def report_metadata_failed(self, file_id: uuid.UUID, payload: MetadataFailurePayload | None = None) -> MetadataFailureResponse:
        """POST /api/internal/agent/metadata/{file_id}/failed -- metadata terminal acknowledgement (L-02 / CR-02 / FAIL-02).

        The agent calls this on a retries-exhausted ``extract_file_metadata`` terminal
        failure so the control side (a) persists a durable metadata failure marker and
        (b) clears the ``extract_file_metadata:<file_id>`` scheduling-ledger row (the
        success path clears via ``put_metadata``). ``file_id`` rides the path only
        (AUTH-01). ``payload`` is OPTIONAL: when present its triage ``reason``/``error``
        rides the JSON body so control can populate ``error_message``; when ``None`` the
        POST is bodyless (an old agent image), which the endpoint still accepts (200) --
        the version-skew guard (D-10). httpx-only -- NO database import, keeping the agent
        worker Postgres-free (tests/shared/core/test_task_split.py)."""
        from phaze.schemas.agent_metadata import MetadataFailureResponse  # noqa: PLC0415

        kwargs: dict[str, Any] = {"json": payload.model_dump(mode="json")} if payload is not None else {}
        response = await self._request(
            "POST",
            f"/api/internal/agent/metadata/{file_id}/failed",
            **kwargs,
        )
        return MetadataFailureResponse.model_validate(response.json())

    async def patch_tag_write(self, log_id: uuid.UUID, payload: TagWriteResultPayload) -> TagWriteResultResponse:
        """PATCH /api/internal/agent/tag-writes/{log_id} -- terminal outcome of an on-agent tag write (phaze-6bkk).

        The agent owns the mutagen write (DIST-01: the api container has no media mount) but never
        the ``tag_write_log`` table, so this is how the audit row leaves its ``queued`` state. The
        endpoint is idempotent on ``log_id``, so a SAQ retry that already landed its callback gets a
        200 with ``applied=false`` rather than a duplicate row. ``log_id`` rides the path only
        (AUTH-01). httpx-only -- NO database import, keeping the agent worker Postgres-free
        (tests/shared/core/test_task_split.py)."""
        from phaze.schemas.agent_tag_writes import TagWriteResultResponse  # noqa: PLC0415

        response = await self._request(
            "PATCH",
            f"/api/internal/agent/tag-writes/{log_id}",
            json=payload.model_dump(mode="json"),
        )
        return TagWriteResultResponse.model_validate(response.json())

    async def report_tag_write_before_snapshot(self, log_id: uuid.UUID, payload: TagWriteBeforeSnapshotPayload) -> TagWriteBeforeSnapshotResponse:
        """PATCH /api/internal/agent/tag-writes/{log_id}/before-snapshot -- pre-write undo anchor (phaze-anrw4).

        Called BEFORE the mutating mutagen write in ``write_file_tags``, separate from (and prior
        to) :meth:`patch_tag_write`'s terminal report -- the control plane records it first-write
        -wins, so a SAQ retry's re-extraction of an ALREADY-WRITTEN disk can never overwrite the
        true original captured by an earlier attempt. Updated tasks require this acknowledgment
        before mutation; include_status opts into the locked row's status without changing the
        response shape for older agents. ``log_id`` rides the path only (AUTH-01).
        httpx-only -- NO database import, keeping the agent worker Postgres-free
        (tests/shared/core/test_task_split.py)."""
        from phaze.schemas.agent_tag_writes import TagWriteBeforeSnapshotResponse  # noqa: PLC0415

        response = await self._request(
            "PATCH",
            f"/api/internal/agent/tag-writes/{log_id}/before-snapshot",
            json=payload.model_dump(mode="json", exclude_unset=True),
        )
        return TagWriteBeforeSnapshotResponse.model_validate(response.json())

    async def post_execution_log(self, payload: ExecutionLogCreate) -> ExecutionLogCreateResponse:
        """POST /api/internal/agent/execution-log -- INSERT-on-conflict-do-nothing."""
        from phaze.schemas.agent_execution import ExecutionLogCreateResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            "/api/internal/agent/execution-log",
            json=payload.model_dump(mode="json"),
        )
        return ExecutionLogCreateResponse.model_validate(response.json())

    async def patch_execution_log(
        self,
        execution_log_id: uuid.UUID,
        payload: ExecutionLogPatch,
    ) -> ExecutionLogPatchResponse:
        """PATCH /api/internal/agent/execution-log/{id} -- monotonic status update."""
        from phaze.schemas.agent_execution import ExecutionLogPatchResponse  # noqa: PLC0415

        response = await self._request(
            "PATCH",
            f"/api/internal/agent/execution-log/{execution_log_id}",
            json=payload.model_dump(mode="json", exclude_unset=True),
        )
        return ExecutionLogPatchResponse.model_validate(response.json())

    async def patch_proposal_state(
        self,
        proposal_id: uuid.UUID,
        payload: ProposalStatePatch,
    ) -> ProposalStateResponse:
        """PATCH /api/internal/agent/proposals/{id}/state -- joint Proposal + FileRecord (D-28)."""
        from phaze.schemas.agent_proposals import ProposalStateResponse  # noqa: PLC0415

        response = await self._request(
            "PATCH",
            f"/api/internal/agent/proposals/{proposal_id}/state",
            json=payload.model_dump(mode="json", exclude_unset=True),
        )
        result = ProposalStateResponse.model_validate(response.json())
        if result.duplicates_kept:
            # phaze-g6is1: a scan admitted this move's destination as a second row the controller could not retire.
            logger.warning(
                "agent_api proposal state: the moved file's destination is also held by another row; both were kept",
                proposal_id=str(proposal_id),
                duplicates_kept=result.duplicates_kept,
                see="the controller log names the rows and the reasons",
            )
        return result

    async def claim_execution_proposal(self, proposal_id: uuid.UUID, payload: ProposalExecutionClaim) -> ProposalClaimAnswer:
        """POST /api/internal/agent/proposals/{id}/claim -- is this proposal still claimed for this batch? (phaze-hbfms).

        Asked by ``tasks/execution._execute_one`` immediately before it touches the proposal's file.
        Returns ``None`` on 204. Every refusal raises through the ``_request`` funnel, and the caller
        reads :attr:`AgentApiClientError.status_code` to decide: 409 is that one proposal's outcome
        (released, re-reviewed, or claimed by another batch), anything else -- a 404 from a
        controller older than this route above all -- fails the job closed with nothing moved.

        phaze-7c4gr: a 200 carries a :class:`ProposalClaimAnswer` naming an earlier finished move of this
        proposal. A 204, or a body this agent cannot read, is the empty answer: no evidence, so a missing
        source can only end FAILED, never adopted.
        """
        from phaze.schemas.agent_proposals import ProposalClaimAnswer  # noqa: PLC0415

        response = await self._request(
            "POST",
            f"/api/internal/agent/proposals/{proposal_id}/claim",
            json=payload.model_dump(mode="json"),
        )
        if response.status_code == 204 or not response.content:
            return ProposalClaimAnswer()
        try:
            return ProposalClaimAnswer.model_validate(response.json())
        except ValueError:
            logger.warning("agent_api claim answer for %s was unreadable; treated as no earlier move", proposal_id)
            return ProposalClaimAnswer()

    async def patch_scan_batch(
        self,
        batch_id: uuid.UUID,
        payload: ScanBatchPatch,
    ) -> ScanBatchPatchResponse:
        """PATCH /api/internal/agent/scan-batches/{batch_id} -- update batch status/counts (D-10).

        Inherits the tenacity retry policy (D-11) + exception hierarchy (D-12)
        via the `_request` funnel -- 5xx retries, 4xx surface immediately.
        """
        from phaze.schemas.agent_scan_batches import ScanBatchPatchResponse  # noqa: PLC0415

        response = await self._request(
            "PATCH",
            f"/api/internal/agent/scan-batches/{batch_id}",
            json=payload.model_dump(mode="json", exclude_unset=True),
        )
        return ScanBatchPatchResponse.model_validate(response.json())

    async def post_companion_capture(self, payload: CaptureReport) -> CaptureResponse:
        """POST /api/internal/agent/companion-captures -- immutable raw source observation."""
        from phaze.schemas.agent_companion_capture import CaptureResponse  # noqa: PLC0415

        response = await self._request("POST", "/api/internal/agent/companion-captures", json=payload.model_dump(mode="json"))
        return CaptureResponse.model_validate(response.json())

    async def post_companion_features(self, payload: CompanionFeaturesChunk) -> CompanionFeaturesResponse:
        """POST /api/internal/agent/companion-features -- one chunk of companion content features (phaze-osy6j)."""
        from phaze.schemas.agent_companion_features import CompanionFeaturesResponse  # noqa: PLC0415

        response = await self._request(
            "POST",
            "/api/internal/agent/companion-features",
            json=payload.model_dump(mode="json"),
        )
        return CompanionFeaturesResponse.model_validate(response.json())

    async def report_junk_quarantine(self, review_id: uuid.UUID, payload: JunkQuarantineResultPayload) -> JunkQuarantineResultResponse:
        """PATCH /api/internal/agent/junk-quarantine/{review_id} -- the outcome of one quarantine move (phaze-lwuf6).

        Idempotent on ``review_id``: a retry whose report already landed gets 200 with ``applied=false``.
        """
        from phaze.schemas.agent_junk_quarantine import JunkQuarantineResultResponse  # noqa: PLC0415

        response = await self._request(
            "PATCH",
            f"/api/internal/agent/junk-quarantine/{review_id}",
            json=payload.model_dump(mode="json"),
        )
        return JunkQuarantineResultResponse.model_validate(response.json())

    async def post_exec_batch_progress(
        self,
        batch_id: uuid.UUID,
        payload: ExecBatchProgressPayload,
    ) -> None:
        """POST /api/internal/agent/exec-batches/{batch_id}/progress -- per-proposal terminal progress (D-05).

        Inherits the tenacity retry policy (D-11) + exception hierarchy (D-12)
        via the ``_request`` funnel -- 5xx retries, 4xx surface immediately.
        The caller in ``tasks/execution._execute_one`` should swallow
        ``AgentApiError`` after retries (D-16); the underlying file ops are
        already committed and the per-proposal PATCH has already landed via
        ``patch_proposal_state``. Returns ``None`` (no response body -- the
        endpoint returns 200 with empty Response per D-05).
        """
        await self._request(
            "POST",
            f"/api/internal/agent/exec-batches/{batch_id}/progress",
            json=payload.model_dump(mode="json"),
        )
        return None

    async def post_analysis_progress(self, file_id: uuid.UUID, payload: AnalysisProgressPayload) -> None:
        """POST /api/internal/agent/analysis/{file_id}/progress -- counter-only mid-flight bump (PROG-03).

        Best-effort: the CALLER swallows ``AgentApiError`` (D-16) -- a dropped progress
        POST must NEVER fail the analysis job; the completion ``put_analysis`` writes
        the final count regardless, so the in-flight bar reaches 100% from completion
        even if this POST is lost. Unlike every other endpoint, this
        call makes a single attempt (``max_attempts=1``, no tenacity retry) against a
        short, hardcoded ``_PROGRESS_TIMEOUT`` (5s, 2s connect) instead of the client's
        30s default, and demotes its transport-error log to DEBUG
        (``quiet_transport_errors=True``) -- this path fires far more often than any
        other endpoint, so a GIL-starved pod's sustained ConnectTimeouts must not
        spam WARNING. Exception mapping (D-12) is unchanged: transport failure still
        raises ``AgentApiServerError``, 4xx still raises ``AgentApiClientError``, so
        the caller's catch stays valid. ``file_id`` rides the path only (AUTH-01); the
        body carries only the counts. Returns ``None`` (the endpoint echoes
        ``{agent_id, file_id}`` but the bump is fire-and-forget). httpx-only -- NO
        database import (agent worker stays Postgres-free; tests/shared/core/test_task_split.py).
        """
        await self._request(
            "POST",
            f"/api/internal/agent/analysis/{file_id}/progress",
            json=payload.model_dump(mode="json"),
            max_attempts=1,
            quiet_transport_errors=True,
            timeout=_PROGRESS_TIMEOUT,
        )
        return None

    async def check_cue_source(self, payload: CueSourceCheck) -> None:
        """Validate one pinned selected authority; stale/unauthorized responses refuse the write."""
        await self._request("POST", "/api/internal/agent/cue-source-check", json=payload.model_dump(mode="json"))

    async def patch_cue_write(self, log_id: uuid.UUID, payload: CueWriteResultPayload) -> CueWriteResultResponse:
        """PATCH /api/internal/agent/cue-writes/{log_id} -- what ``write_cue_sheet`` did (phaze-bujj6).

        Moves the control plane's ``cue_write_log`` row out of ``queued``. Idempotent on ``log_id``:
        a replay after the first report landed gets 200 with ``applied=false``. ``log_id`` rides the
        path only (AUTH-01). httpx-only, no database import (tests/shared/core/test_task_split.py).
        """
        from phaze.schemas.agent_cue_writes import CueWriteResultResponse  # noqa: PLC0415

        response = await self._request("PATCH", f"/api/internal/agent/cue-writes/{log_id}", json=payload.model_dump(mode="json"))
        return CueWriteResultResponse.model_validate(response.json())

    async def heartbeat(self, payload: HeartbeatRequest) -> None:
        """POST /api/internal/agent/heartbeat -- agent liveness ping (204 No Content).

        An absent ``effective_config`` is OMITTED from the body, never sent as ``null``: a control
        plane older than that field forbids extra keys and 422s ``"effective_config": null`` exactly
        as it would a populated one, so the core beat ``send_heartbeat`` falls back to must not
        carry the key at all (phaze-mvq8z.20). An absent optional capability is omitted the same way.
        """
        from phaze.schemas.agent_heartbeat import OPTIONAL_CAPABILITIES  # noqa: PLC0415

        await self._request(
            "POST",
            "/api/internal/agent/heartbeat",
            json=payload.model_dump(
                mode="json",
                exclude=({"effective_config"} if payload.effective_config is None else set())
                | {capability for capability in OPTIONAL_CAPABILITIES if getattr(payload, capability) is None},
            ),
        )
        return None

    async def get_config(self) -> AgentConfigResponse:
        """GET /api/internal/agent/config -- the DB-override layer for reloadable keys (phaze-mvq8z.9).

        A single attempt against the short ``_CONFIG_POLL_TIMEOUT`` rather than the default 30s x 3
        (phaze-mvq8z.20): the heartbeat polls this every tick inside the beat's own deadline, before
        the POST that keeps the agent alive, and a missed poll is simply retried on the next tick.
        """
        from phaze.schemas.agent_config import CONFIG_VERSION_HEADER, AgentConfigResponse  # noqa: PLC0415

        response = await self._request(
            "GET", "/api/internal/agent/config", max_attempts=1, timeout=_CONFIG_POLL_TIMEOUT, headers={CONFIG_VERSION_HEADER: "2"}
        )
        return AgentConfigResponse.model_validate(response.json())
