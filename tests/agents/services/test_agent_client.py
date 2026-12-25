"""Contract tests for PhazeAgentClient (Phase 26 D-09..D-13, D-31, D-32).

Asserts the four critical invariants:
1. 4xx NEVER retried -- call_count == 1 on 401/403/404/422 (D-32).
2. 5xx retried exactly 3 times -- call_count == 3 on persistent 500.
3. Auth header injected: `Authorization: Bearer <token>` on every request (D-09).
4. Exception classes match status code class: 401/403 -> AgentApiAuthError;
   other 4xx -> AgentApiClientError; 5xx after retries -> AgentApiServerError (D-12).
"""

from __future__ import annotations

from datetime import UTC
import uuid

import httpx
import pytest
import respx

from phaze.services.agent_client import (
    AgentApiAuthError,
    AgentApiClientError,
    AgentApiServerError,
    PhazeAgentClient,
)


_BASE_URL = "http://app.test"
_TOKEN = "phaze_agent_test-token-1234567890abcdef"


@pytest.fixture
def retry_delays() -> list[float]:
    """The delays tenacity's ``wait_exponential_jitter`` requests on ``client``'s retries.

    ``wait_exponential_jitter`` still runs and still computes a real delay for every
    retried attempt (phaze-vh38w) -- only the actual sleeping is skipped, via the
    ``_retry_sleep`` callable below, so a retry-exhaustion test can assert backoff was
    genuinely requested instead of merely not waiting for it.
    """
    return []


@pytest.fixture
async def client(retry_delays: list[float]):  # type: ignore[no-untyped-def]
    """Fresh PhazeAgentClient; closes underlying AsyncClient on teardown.

    ``_retry_sleep`` is test-only injection (phaze-vh38w): it records the requested
    backoff delay and returns immediately instead of really sleeping, so the ~19s this
    module used to spend in real ``wait_exponential_jitter(initial=0.5, max=4.0)`` waits
    across its retry-exhaustion tests no longer costs real wall time. Production never
    passes this, so its own backoff timing is untouched.
    """

    async def _no_wait(delay: float) -> None:
        retry_delays.append(delay)

    c = PhazeAgentClient(base_url=_BASE_URL, token=_TOKEN, timeout=5.0, _retry_sleep=_no_wait)
    yield c
    await c.close()


@respx.mock
async def test_put_analysis_happy_path_injects_auth_header(client):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        return_value=httpx.Response(200, json={"agent_id": "test-agent-01", "file_id": str(file_id)}),
    )
    await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert route.called
    assert route.call_count == 1
    sent = route.calls.last.request
    assert sent.headers["Authorization"] == f"Bearer {_TOKEN}"


@respx.mock
async def test_401_raises_auth_error_without_retry(client):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        return_value=httpx.Response(401, json={"detail": "Forbidden"}),
    )
    with pytest.raises(AgentApiAuthError):
        await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert route.call_count == 1


@respx.mock
async def test_403_raises_auth_error_without_retry(client):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        return_value=httpx.Response(403, json={"detail": "Forbidden"}),
    )
    with pytest.raises(AgentApiAuthError):
        await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert route.call_count == 1


@respx.mock
async def test_404_raises_client_error_without_retry(client):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        return_value=httpx.Response(404, json={"detail": "not found"}),
    )
    with pytest.raises(AgentApiClientError):
        await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert route.call_count == 1


@respx.mock
async def test_422_raises_client_error_without_retry(client):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        return_value=httpx.Response(422, json={"detail": [{"msg": "extra forbidden"}]}),
    )
    with pytest.raises(AgentApiClientError):
        await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert route.call_count == 1


@respx.mock
async def test_500_retries_three_times_then_raises_server_error(client, retry_delays):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        return_value=httpx.Response(500),
    )
    with pytest.raises(AgentApiServerError):
        await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert route.call_count == 3
    # 3 attempts -> 2 backoff waits actually requested from wait_exponential_jitter, not skipped.
    assert len(retry_delays) == 2
    assert all(d >= 0 for d in retry_delays)


@respx.mock
async def test_500_then_200_succeeds_on_retry(client, retry_delays):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        side_effect=[
            httpx.Response(500),
            httpx.Response(200, json={"agent_id": "test-agent-01", "file_id": str(file_id)}),
        ],
    )
    await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert route.call_count == 2
    # One backoff wait between the two attempts, genuinely requested (not skipped).
    assert len(retry_delays) == 1
    assert retry_delays[0] >= 0


@respx.mock
async def test_connect_error_retries_then_raises_server_error(client, retry_delays):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        side_effect=httpx.ConnectError("simulated connection refused"),
    )
    with pytest.raises(AgentApiServerError):
        await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert route.call_count == 3
    assert len(retry_delays) == 2
    assert all(d >= 0 for d in retry_delays)


@respx.mock
async def test_connect_timeout_retries_then_raises_server_error(client, retry_delays):  # type: ignore[no-untyped-def]
    """A ``httpx.ConnectTimeout`` (the API host is up but not accepting the TCP connection in
    time -- the cross-host boot-ordering case) must be retried like any other transient transport
    error and surface as ``AgentApiServerError``, NOT escape raw.

    Regression for the 2026-06-21 agent-watcher crash-loop (316 restarts): ``ConnectTimeout`` is a
    ``httpx.TimeoutException`` subclass, NOT a ``httpx.ConnectError``, so the narrow except tuple
    let it propagate unwrapped past ``whoami_with_retry`` and crash the process on every restart.
    """
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        side_effect=httpx.ConnectTimeout("simulated connect timeout"),
    )
    with pytest.raises(AgentApiServerError):
        await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert route.call_count == 3
    assert len(retry_delays) == 2
    assert all(d >= 0 for d in retry_delays)


@respx.mock
async def test_pool_timeout_retries_then_raises_server_error(client, retry_delays):  # type: ignore[no-untyped-def]
    """A ``httpx.PoolTimeout`` (no free connection in the pool) is likewise a transient transport
    error: retried three times then wrapped as ``AgentApiServerError`` rather than escaping raw."""
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        side_effect=httpx.PoolTimeout("simulated pool timeout"),
    )
    with pytest.raises(AgentApiServerError):
        await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert route.call_count == 3
    assert len(retry_delays) == 2
    assert all(d >= 0 for d in retry_delays)


@respx.mock
async def test_bearer_token_absent_from_warning_logs_on_500(client, caplog):  # type: ignore[no-untyped-def]
    """D-13: bearer token must never appear in WARNING logs emitted by _request() on HTTP failure.

    A 500 triggers the WARNING path in _request(). Capture caplog at WARNING level and assert
    the token string does NOT appear in any log record message.
    """
    import logging

    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(
        return_value=httpx.Response(500),
    )

    with caplog.at_level(logging.WARNING, logger="phaze.services.agent_client"), pytest.raises(AgentApiServerError):
        await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))

    warning_text = "\n".join(rec.getMessage() for rec in caplog.records if rec.levelno >= logging.WARNING)
    assert _TOKEN not in warning_text, f"D-13 violation: bearer token appeared in WARNING log output: {warning_text!r}"


@respx.mock
async def test_whoami_returns_agent_identity_model(client):  # type: ignore[no-untyped-def]
    from datetime import datetime

    from phaze.schemas.agent_identity import AgentIdentity

    expected_created = datetime(2026, 5, 12, 10, 0, 0, tzinfo=UTC)
    route = respx.get(f"{_BASE_URL}/api/internal/agent/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "agent_id": "fileserver-01",
                "name": "File Server 01",
                "scan_roots": ["/data/music"],
                "created_at": expected_created.isoformat(),
            },
        ),
    )
    identity = await client.whoami()
    assert isinstance(identity, AgentIdentity)
    assert identity.agent_id == "fileserver-01"
    assert identity.name == "File Server 01"
    assert identity.scan_roots == ["/data/music"]
    assert route.call_count == 1


@respx.mock
async def test_upsert_files_posts_chunk_and_parses_response(client):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_files import FileUpsertChunk, FileUpsertRecord, FileUpsertResponse

    record = FileUpsertRecord(
        sha256_hash="0" * 64,
        original_path="/m/a.mp3",
        original_filename="a.mp3",
        current_path="/m/a.mp3",
        file_type="mp3",
        file_size=1000,
    )
    chunk = FileUpsertChunk(files=[record])
    route = respx.post(f"{_BASE_URL}/api/internal/agent/files").mock(
        return_value=httpx.Response(200, json={"agent_id": "a1", "upserted": 1, "inserted": 1, "enqueued": 1}),
    )
    resp = await client.upsert_files(chunk)
    assert isinstance(resp, FileUpsertResponse)
    assert resp.agent_id == "a1"
    assert resp.upserted == 1
    assert resp.inserted == 1
    assert resp.enqueued == 1
    assert route.call_count == 1


@respx.mock
@pytest.mark.parametrize("content_held", [0, 2])
async def test_upsert_files_warns_when_the_controller_held_changed_content(client, content_held):  # type: ignore[no-untyped-def]
    """phaze-g6is1: rows kept with their recorded hash are logged on the agent, for both the scan and the watcher."""
    import structlog

    from phaze.schemas.agent_files import FileUpsertChunk, FileUpsertRecord

    record = FileUpsertRecord(
        sha256_hash="0" * 64, original_path="/m/a.mp3", original_filename="a.mp3", current_path="/m/a.mp3", file_type="mp3", file_size=1000
    )
    respx.post(f"{_BASE_URL}/api/internal/agent/files").mock(
        return_value=httpx.Response(200, json={"agent_id": "a1", "upserted": 1, "inserted": 0, "enqueued": 0, "content_held": content_held}),
    )
    with structlog.testing.capture_logs() as logs:
        resp = await client.upsert_files(FileUpsertChunk(files=[record]))
    assert resp.content_held == content_held
    held = [entry for entry in logs if entry.get("content_held")]
    assert [(entry["log_level"], entry["content_held"], entry["chunk_size"]) for entry in held] == ([("warning", 2, 1)] if content_held else [])


@respx.mock
async def test_upsert_files_reads_an_older_controllers_reply_without_content_held(client):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_files import FileUpsertChunk, FileUpsertRecord

    record = FileUpsertRecord(
        sha256_hash="0" * 64, original_path="/m/a.mp3", original_filename="a.mp3", current_path="/m/a.mp3", file_type="mp3", file_size=1000
    )
    respx.post(f"{_BASE_URL}/api/internal/agent/files").mock(
        return_value=httpx.Response(200, json={"agent_id": "a1", "upserted": 1, "inserted": 1, "enqueued": 0}),
    )
    assert (await client.upsert_files(FileUpsertChunk(files=[record]))).content_held == 0


@respx.mock
@pytest.mark.parametrize("kept", [0, 1])
async def test_patch_proposal_state_warns_when_the_destination_row_was_kept(client, kept):  # type: ignore[no-untyped-def]
    """phaze-g6is1: a second row the controller could not retire at a move's destination is logged on the agent."""
    import structlog

    from phaze.schemas.agent_proposals import ProposalStatePatch

    proposal_id = uuid.uuid4()
    respx.patch(f"{_BASE_URL}/api/internal/agent/proposals/{proposal_id}/state").mock(
        return_value=httpx.Response(
            200,
            json={
                "proposal_id": str(proposal_id),
                "proposal_state": "executed",
                "file_state": "moved",
                "current_path": "/m/b.mp3",
                "duplicates_kept": kept,
            },
        ),
    )
    with structlog.testing.capture_logs() as logs:
        resp = await client.patch_proposal_state(
            proposal_id, ProposalStatePatch(proposal_state="executed", file_state="moved", current_path="/m/b.mp3")
        )
    assert (resp.duplicates_retired, resp.duplicates_kept) == (0, kept)
    assert [entry["duplicates_kept"] for entry in logs if "duplicates_kept" in entry] == ([1] if kept else [])


@respx.mock
async def test_put_metadata_uses_path_id_and_parses_response(client):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_metadata import MetadataWriteRequest, MetadataWriteResponse

    file_id = uuid.uuid4()
    route = respx.put(f"{_BASE_URL}/api/internal/agent/metadata/{file_id}").mock(
        return_value=httpx.Response(200, json={"agent_id": "a1", "file_id": str(file_id)}),
    )
    resp = await client.put_metadata(file_id, MetadataWriteRequest(artist="X", title="Y"))
    assert isinstance(resp, MetadataWriteResponse)
    assert resp.agent_id == "a1"
    assert resp.file_id == file_id
    assert route.call_count == 1


# request_download_url -- presign-download client method (Phase 52, KJOB-02).
# The SERVER side (POST /api/internal/agent/files/{file_id}/presign-download)
# ships in Phase 53; here we test the CLIENT contract against a respx mock.

_PRESIGN_SHA = "a" * 64


@respx.mock
async def test_request_download_url_returns_tuple_and_injects_auth_header(client):  # type: ignore[no-untyped-def]
    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/files/{file_id}/presign-download").mock(
        return_value=httpx.Response(
            200,
            json={"download_url": "https://s3.example/obj?sig=xyz", "expected_sha256": _PRESIGN_SHA, "audio_ext": "mp3"},
        ),
    )
    url, sha, audio_ext, metadata = await client.request_download_url(file_id)
    assert url == "https://s3.example/obj?sig=xyz"
    assert sha == _PRESIGN_SHA
    # cloud-analyze-empty-no-ext: the file's real audio extension is threaded to the pod.
    assert audio_ext == "mp3"
    # Phase 100 (phaze-sfbx.1): no metadata key in this response body -> None, no error.
    assert metadata is None
    assert route.call_count == 1
    sent = route.calls.last.request
    assert sent.headers["Authorization"] == f"Bearer {_TOKEN}"
    assert sent.url.path == f"/api/internal/agent/files/{file_id}/presign-download"


@respx.mock
async def test_request_download_url_absent_audio_ext_is_none(client):  # type: ignore[no-untyped-def]
    """An older control plane that omits ``audio_ext`` yields ``None`` (URL-suffix fallback on the pod)."""
    file_id = uuid.uuid4()
    respx.post(f"{_BASE_URL}/api/internal/agent/files/{file_id}/presign-download").mock(
        return_value=httpx.Response(
            200,
            json={"download_url": "https://s3.example/obj?sig=xyz", "expected_sha256": _PRESIGN_SHA},
        ),
    )
    _url, _sha, audio_ext, metadata = await client.request_download_url(file_id)
    assert audio_ext is None
    assert metadata is None


@respx.mock
async def test_request_download_url_returns_populated_metadata(client):  # type: ignore[no-untyped-def]
    """Phase 100 (phaze-sfbx.1): a control plane that ships the display-metadata block surfaces it."""
    file_id = uuid.uuid4()
    respx.post(f"{_BASE_URL}/api/internal/agent/files/{file_id}/presign-download").mock(
        return_value=httpx.Response(
            200,
            json={
                "download_url": "https://s3.example/obj?sig=xyz",
                "expected_sha256": _PRESIGN_SHA,
                "audio_ext": "mp3",
                "metadata": {
                    "original_filename": "song.mp3",
                    "current_path": "/music/song.mp3",
                    "source_agent_id": "fileserver-01",
                    "duration_sec": 245.5,
                    "file_size": 4096,
                    "staging_bucket": "staging",
                    "backend_id": "cluster-01",
                },
            },
        ),
    )
    _url, _sha, _audio_ext, metadata = await client.request_download_url(file_id)
    assert metadata is not None
    assert metadata.original_filename == "song.mp3"
    assert metadata.current_path == "/music/song.mp3"
    assert metadata.source_agent_id == "fileserver-01"
    assert metadata.duration_sec == 245.5
    assert metadata.file_size == 4096
    assert metadata.staging_bucket == "staging"
    assert metadata.backend_id == "cluster-01"


@respx.mock
async def test_request_download_url_4xx_surfaces_without_retry(client):  # type: ignore[no-untyped-def]
    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/files/{file_id}/presign-download").mock(
        return_value=httpx.Response(404, json={"detail": "no such file"}),
    )
    with pytest.raises(AgentApiClientError):
        await client.request_download_url(file_id)
    assert route.call_count == 1


@respx.mock
async def test_request_download_url_401_surfaces_as_auth_error_without_retry(client):  # type: ignore[no-untyped-def]
    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/files/{file_id}/presign-download").mock(
        return_value=httpx.Response(401, json={"detail": "Forbidden"}),
    )
    with pytest.raises(AgentApiAuthError):
        await client.request_download_url(file_id)
    assert route.call_count == 1


@respx.mock
async def test_request_download_url_5xx_retries_then_raises_server_error(client, retry_delays):  # type: ignore[no-untyped-def]
    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/files/{file_id}/presign-download").mock(
        return_value=httpx.Response(500),
    )
    with pytest.raises(AgentApiServerError):
        await client.request_download_url(file_id)
    assert route.call_count == 3
    assert len(retry_delays) == 2
    assert all(d >= 0 for d in retry_delays)


@respx.mock
async def test_request_download_url_token_absent_from_warning_logs_on_500(client, caplog):  # type: ignore[no-untyped-def]
    """D-13: the bearer token must never appear in WARNING logs emitted by the presign call."""
    import logging

    file_id = uuid.uuid4()
    respx.post(f"{_BASE_URL}/api/internal/agent/files/{file_id}/presign-download").mock(
        return_value=httpx.Response(500),
    )

    with caplog.at_level(logging.WARNING, logger="phaze.services.agent_client"), pytest.raises(AgentApiServerError):
        await client.request_download_url(file_id)

    warning_text = "\n".join(rec.getMessage() for rec in caplog.records if rec.levelno >= logging.WARNING)
    assert _TOKEN not in warning_text, f"D-13 violation: bearer token appeared in WARNING log output: {warning_text!r}"


# post_analysis_progress -- counter-only mid-flight progress POST (Phase 57.1, 03).
# Best-effort: routes through self._request (inherits retry + AgentApiError);
# returns None; file_id rides the path only, body carries the counts.


@respx.mock
async def test_post_analysis_progress_posts_path_verb_and_counts_body(client):  # type: ignore[no-untyped-def]
    """post_analysis_progress POSTs the counts to /analysis/{file_id}/progress and returns None (path-only file_id)."""
    import json

    from phaze.schemas.agent_analysis import AnalysisProgressPayload

    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}/progress").mock(
        return_value=httpx.Response(200, json={"agent_id": "a1", "file_id": str(file_id)}),
    )

    result = await client.post_analysis_progress(file_id, AnalysisProgressPayload(fine_windows_analyzed=7, fine_windows_total=40))

    assert result is None, "best-effort method must return None"
    assert route.call_count == 1
    sent = route.calls.last.request
    assert sent.method == "POST"
    assert sent.url.path == f"/api/internal/agent/analysis/{file_id}/progress"
    assert sent.headers["Authorization"] == f"Bearer {_TOKEN}"
    body = json.loads(sent.content)
    # coarse_windows_analyzed/total and coarse_work_percent default to None when unset, and
    # model_dump(mode="json") serializes an unset optional as an explicit null, not an
    # omitted key -- the schema's own test coverage (test_agent_analysis.py) covers the
    # "coarse fields present" shape; this test is about the counts-only, no-agent_id/file_id
    # body contract, which still holds.
    assert body == {
        "fine_windows_analyzed": 7,
        "fine_windows_total": 40,
        "coarse_windows_analyzed": None,
        "coarse_windows_total": None,
        "coarse_work_percent": None,
        "coarse_work_done": None,
        "coarse_work_total": None,
    }, "body carries only the counts (no agent_id/file_id)"


@respx.mock
async def test_post_analysis_progress_4xx_surfaces_as_client_error(client):  # type: ignore[no-untyped-def]
    """A 422 (bad body) surfaces immediately via the _request funnel (no bespoke retry); the CALLER swallows it (D-16)."""
    from phaze.schemas.agent_analysis import AnalysisProgressPayload

    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}/progress").mock(
        return_value=httpx.Response(422, json={"detail": [{"msg": "bad"}]}),
    )
    with pytest.raises(AgentApiClientError):
        await client.post_analysis_progress(file_id, AnalysisProgressPayload(fine_windows_analyzed=0, fine_windows_total=40))
    assert route.call_count == 1, "4xx must NOT be retried"


@respx.mock
async def test_post_analysis_progress_connect_timeout_single_attempt(client):  # type: ignore[no-untyped-def]
    """Phase 99 OBS-01 criterion 1: the progress path makes a SINGLE attempt on a persistent
    ConnectTimeout -- unlike every other endpoint (see ``test_connect_timeout_retries_then_raises_server_error``,
    which asserts ``call_count == 3`` for ``put_analysis`` and is the mirror guard proving the
    default 3-attempt policy is untouched), ``post_analysis_progress`` opts out via
    ``max_attempts=1`` so a GIL-starved pod cannot burn the 30s x 3 retry budget per progress bump.
    """
    from phaze.schemas.agent_analysis import AnalysisProgressPayload

    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}/progress").mock(
        side_effect=httpx.ConnectTimeout("simulated"),
    )
    with pytest.raises(AgentApiServerError):
        await client.post_analysis_progress(file_id, AnalysisProgressPayload(fine_windows_analyzed=0, fine_windows_total=40))
    assert route.call_count == 1, "the progress path must NOT retry on transport error (Phase 99 OBS-01 criterion 1)"


@respx.mock
async def test_post_analysis_progress_transport_error_logs_debug_not_warning(client, caplog):  # type: ignore[no-untyped-def]
    """Phase 99 OBS-01 criterion 2: a transport error on the progress path is logged at DEBUG, not
    WARNING -- ``quiet_transport_errors=True`` demotes the ``_request`` funnel's transport-error log
    line so a sustained ConnectTimeout under event-loop starvation cannot spam WARNING."""
    import logging

    from phaze.schemas.agent_analysis import AnalysisProgressPayload

    file_id = uuid.uuid4()
    respx.post(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}/progress").mock(
        side_effect=httpx.ConnectTimeout("simulated"),
    )

    caplog.set_level(logging.DEBUG, logger="phaze.services.agent_client")
    with pytest.raises(AgentApiServerError):
        await client.post_analysis_progress(file_id, AnalysisProgressPayload(fine_windows_analyzed=0, fine_windows_total=40))

    agent_api_records = [rec for rec in caplog.records if rec.name == "phaze.services.agent_client" and "agent_api" in rec.getMessage()]
    assert not any(rec.levelno >= logging.WARNING for rec in agent_api_records), "transport error must NOT log at WARNING or above"
    assert any(rec.levelno == logging.DEBUG for rec in agent_api_records), "transport error must log at DEBUG (quiet_transport_errors=True)"


@respx.mock
async def test_post_analysis_progress_uses_short_connect_timeout(client):  # type: ignore[no-untyped-def]
    """Phase 99 OBS-01 criterion 3 (regression guard): the progress path must use the short,
    hardcoded 2s connect-timeout (``_PROGRESS_TIMEOUT``), not the client's 30s default -- httpx
    merges the per-request ``Timeout`` into ``request.extensions["timeout"]`` as a dict, which
    respx preserves, so this asserts the actual outbound request rather than the constant."""
    from phaze.schemas.agent_analysis import AnalysisProgressPayload

    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}/progress").mock(
        return_value=httpx.Response(200, json={"agent_id": "a1", "file_id": str(file_id)}),
    )

    await client.post_analysis_progress(file_id, AnalysisProgressPayload(fine_windows_analyzed=0, fine_windows_total=40))

    assert route.call_count == 1
    assert route.calls.last.request.extensions["timeout"]["connect"] == 2.0, "progress path must use the short 2s connect-timeout"


@respx.mock
async def test_get_config_is_a_single_attempt(client):  # type: ignore[no-untyped-def]
    """phaze-mvq8z.20 finding 4: the heartbeat polls get_config every tick INSIDE the beat's own
    deadline, before the POST -- so, unlike the default 3-attempt policy, it never retries: a missed
    poll is simply retried on the next tick rather than spending the beat's budget."""
    route = respx.get(f"{_BASE_URL}/api/internal/agent/config").mock(side_effect=httpx.ReadTimeout("simulated"))
    with pytest.raises(AgentApiServerError):
        await client.get_config()
    assert route.call_count == 1
    assert route.calls.last.request.extensions["timeout"]["read"] == 5.0, "the poll must use its own short timeout, not the client's 30s default"


# phaze-7hcgn.5 finding D: grids go only to a control plane whose whoami advertises them. The old-server stub below
# behaves like a server that predates the grid fields: its analysis body forbids unknown keys, so a grid is a 422.

_GRID_KEYS = {"subwindows", "beat_grid"}
_OPTIONAL_KEYS = _GRID_KEYS | {"embeddings"}  # what a server that predates them would 422 (phaze-qijoh added embeddings)


def _whoami_body(*capabilities: str) -> dict[str, object]:
    body: dict[str, object] = {"agent_id": "test-agent-01", "name": "n", "scan_roots": [], "created_at": "2026-01-01T00:00:00"}
    if capabilities:
        body["capabilities"] = list(capabilities)
    return body


def _analysis_put(file_id: uuid.UUID, *, accepts_grids: bool) -> respx.Route:
    import json

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not accepts_grids and _OPTIONAL_KEYS & set(body):
            return httpx.Response(422, json={"detail": [{"type": "extra_forbidden", "loc": ["body", sorted(_OPTIONAL_KEYS & set(body))[0]]}]})
        return httpx.Response(200, json={"agent_id": "test-agent-01", "file_id": str(file_id)})

    return respx.put(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}").mock(side_effect=handler)


def _payload_with_grids():  # type: ignore[no-untyped-def]
    from phaze.job_runner import _build_payload
    from phaze.services.set_projection import MOOD_ORDER

    result = {
        "bpm": 124.0,
        "musical_key": "A minor",
        "windows": [{"tier": "fine", "window_index": 0, "start_sec": 0.0, "end_sec": 30.0, "bpm": 124.0, "musical_key": "A minor"}],
        "subwindows": [{"window_index": 0, "sub_index": 0, "start_sec": 0.0, "end_sec": 15.0, "mood_scores": [0.1] * len(MOOD_ORDER)}],
        "beat_grid": {"beats": [0.5, 1.0], "gaps": []},
    }
    return _build_payload(result)


@respx.mock
@pytest.mark.parametrize("whoami", [_whoami_body(), _whoami_body("some_other_feature")], ids=["no_key", "without_grids"])
async def test_a_newer_agent_against_an_older_server_completes_its_analysis_without_grids(client, whoami):  # type: ignore[no-untyped-def]
    import json

    file_id = uuid.uuid4()
    probe = respx.get(f"{_BASE_URL}/api/internal/agent/whoami").mock(return_value=httpx.Response(200, json=whoami))
    put = _analysis_put(file_id, accepts_grids=False)
    await client.put_analysis(file_id, _payload_with_grids())
    assert probe.call_count == 1
    assert put.call_count == 1  # one PUT, accepted: no 422 and no retry
    body = json.loads(put.calls.last.request.content)
    assert not _OPTIONAL_KEYS & set(body)
    assert body["bpm"] == 124.0
    assert body["musical_key"] == "A minor"
    assert len(body["windows"]) == 1


@respx.mock
async def test_a_newer_agent_against_a_server_with_the_capability_sends_its_grids(client):  # type: ignore[no-untyped-def]
    import json

    from phaze.schemas.agent_identity import ANALYSIS_GRIDS_CAPABILITY

    file_id = uuid.uuid4()
    respx.get(f"{_BASE_URL}/api/internal/agent/whoami").mock(return_value=httpx.Response(200, json=_whoami_body(ANALYSIS_GRIDS_CAPABILITY)))
    put = _analysis_put(file_id, accepts_grids=True)
    await client.put_analysis(file_id, _payload_with_grids())
    body = json.loads(put.calls.last.request.content)
    assert body["beat_grid"]["beats"] == [0.5, 1.0]
    assert len(body["subwindows"]) == 1


@respx.mock
async def test_the_capability_is_asked_fresh_on_every_put_so_a_server_upgrade_is_followed(client):  # type: ignore[no-untyped-def]
    import json

    from phaze.schemas.agent_identity import ANALYSIS_GRIDS_CAPABILITY

    file_id = uuid.uuid4()
    respx.get(f"{_BASE_URL}/api/internal/agent/whoami").mock(
        side_effect=[httpx.Response(200, json=_whoami_body()), httpx.Response(200, json=_whoami_body(ANALYSIS_GRIDS_CAPABILITY))]
    )
    put = _analysis_put(file_id, accepts_grids=True)
    await client.put_analysis(file_id, _payload_with_grids())
    await client.put_analysis(file_id, _payload_with_grids())
    assert [bool(_GRID_KEYS & set(json.loads(call.request.content))) for call in put.calls] == [False, True]


_WHOAMI_FAILURES = {
    "5xx": (httpx.Response(503), AgentApiServerError),
    "connect_error": (httpx.ConnectError("connection refused"), AgentApiServerError),
    "unparseable_identity": (httpx.Response(200, json={"capabilities": "not a list"}), AgentApiServerError),
    "404": (httpx.Response(404), AgentApiClientError),
    "auth": (httpx.Response(403), AgentApiAuthError),
}


@respx.mock
@pytest.mark.parametrize("failure", sorted(_WHOAMI_FAILURES))
@pytest.mark.parametrize("payload", ["grids", "embeddings"])
async def test_a_whoami_failure_sends_no_put_and_raises_what_a_failed_put_raises(client, failure, payload):  # type: ignore[no-untyped-def]
    """phaze-t04h6.4 finding 1: not knowing the capabilities is not "the server lacks them".

    A PUT stripped of its grids/embeddings would make the server delete the stored rows and keep none of this run's, so no
    PUT is sent at all; the raise is the class a failed PUT raises, which both lanes retry (the SAQ retry, the burst pod's
    EXIT_CALLBACK re-drive). The end-to-end half is ``test_a_whoami_failure_before_the_completion_keeps_the_stored_rows_and_
    the_retry_stores_the_runs_grids_and_embeddings`` in ``tests/agents/routers/test_agent_analysis_embeddings.py``.
    """
    response_or_error, raised = _WHOAMI_FAILURES[failure]
    file_id = uuid.uuid4()
    route = respx.get(f"{_BASE_URL}/api/internal/agent/whoami")
    if isinstance(response_or_error, Exception):
        route.mock(side_effect=response_or_error)
    else:
        route.mock(return_value=response_or_error)
    put = _analysis_put(file_id, accepts_grids=True)
    with pytest.raises(raised):
        await client.put_analysis(file_id, _payload_with_grids() if payload == "grids" else _payload_with_embeddings(grids=True))
    assert put.call_count == 0, "a stripped windows-replacing PUT would delete the stored rows"


@respx.mock
async def test_a_put_without_grids_asks_nothing_first(client):  # type: ignore[no-untyped-def]
    from phaze.schemas.agent_analysis import AnalysisWritePayload

    file_id = uuid.uuid4()
    probe = respx.get(f"{_BASE_URL}/api/internal/agent/whoami").mock(return_value=httpx.Response(200, json=_whoami_body()))
    _analysis_put(file_id, accepts_grids=False)
    await client.put_analysis(file_id, AnalysisWritePayload(bpm=120.0))
    assert probe.call_count == 0


def _payload_with_embeddings(*, grids: bool = False):  # type: ignore[no-untyped-def]
    import numpy as np

    from phaze.job_runner import _build_payload
    from phaze.services.analysis_embeddings import embeddings_payload, encode_embedding

    result: dict[str, object] = {
        "bpm": 124.0,
        "windows": [{"tier": "coarse", "window_index": 0, "start_sec": 0.0, "end_sec": 60.0, "bpm": 124.0}],
        "embeddings": embeddings_payload({0: encode_embedding(np.ones(1280, dtype=np.float16))}),
    }
    if grids:
        result["beat_grid"] = {"beats": [0.5, 1.0], "gaps": []}
    return _build_payload(result)


@respx.mock
@pytest.mark.parametrize("whoami", [_whoami_body(), _whoami_body("analysis_grids")], ids=["no_capabilities", "grids_but_not_embeddings"])
async def test_a_newer_agent_against_a_server_without_the_embeddings_capability_completes_without_them(client, whoami):  # type: ignore[no-untyped-def]
    import json

    file_id = uuid.uuid4()
    respx.get(f"{_BASE_URL}/api/internal/agent/whoami").mock(return_value=httpx.Response(200, json=whoami))
    put = _analysis_put(file_id, accepts_grids=False)
    await client.put_analysis(file_id, _payload_with_embeddings())
    assert put.call_count == 1  # one PUT, accepted: no 422 and no retry
    body = json.loads(put.calls.last.request.content)
    assert "embeddings" not in body
    assert body["bpm"] == 124.0
    assert len(body["windows"]) == 1


@respx.mock
async def test_a_newer_agent_against_a_server_with_the_capability_sends_its_embeddings_and_grids_on_one_whoami(client):  # type: ignore[no-untyped-def]
    import json

    from phaze.schemas.agent_identity import ANALYSIS_EMBEDDINGS_CAPABILITY, ANALYSIS_GRIDS_CAPABILITY

    file_id = uuid.uuid4()
    probe = respx.get(f"{_BASE_URL}/api/internal/agent/whoami").mock(
        return_value=httpx.Response(200, json=_whoami_body(ANALYSIS_GRIDS_CAPABILITY, ANALYSIS_EMBEDDINGS_CAPABILITY))
    )
    put = _analysis_put(file_id, accepts_grids=True)
    await client.put_analysis(file_id, _payload_with_embeddings(grids=True))
    assert probe.call_count == 1
    body = json.loads(put.calls.last.request.content)
    assert body["embeddings"]["model"] == "discogs-effnet-bs64-1"
    assert len(body["embeddings"]["windows"]) == 1
    assert body["beat_grid"]["beats"] == [0.5, 1.0]


@respx.mock
async def test_embeddings_are_dropped_and_counted_when_the_capability_is_missing(client):  # type: ignore[no-untyped-def]
    from unittest.mock import patch

    file_id = uuid.uuid4()
    respx.get(f"{_BASE_URL}/api/internal/agent/whoami").mock(return_value=httpx.Response(200, json=_whoami_body()))
    _analysis_put(file_id, accepts_grids=False)
    with patch("phaze.services.analysis_embeddings.record_embedding_drop") as drop:
        await client.put_analysis(file_id, _payload_with_embeddings())
    drop.assert_called_once()
    assert drop.call_args.args[0] == "server_capability", "phaze-t04h6.4 finding 3: counted where grids count the same drop"


@respx.mock
async def test_the_capability_drop_is_counted_under_server_capability(client):  # type: ignore[no-untyped-def]
    """phaze-t04h6.4 finding 3, on the real counter: ``embedding_stage="server_capability"``, not ``assembly``."""
    from unittest.mock import patch

    from phaze.services import analysis_embeddings

    file_id = uuid.uuid4()
    respx.get(f"{_BASE_URL}/api/internal/agent/whoami").mock(return_value=httpx.Response(200, json=_whoami_body("analysis_grids")))
    _analysis_put(file_id, accepts_grids=True)
    with patch.object(analysis_embeddings.telemetry, "add") as add:
        await client.put_analysis(file_id, _payload_with_embeddings())
    add.assert_called_once_with("phaze.analysis.embeddings.dropped", 1, embedding_stage="server_capability")
