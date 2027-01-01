"""Respx happy-path tests for Phase-26-new PhazeAgentClient methods (GAP-2).

One test per new endpoint method introduced in Phase 26:
- create_tracklist   -> POST /api/internal/agent/tracklists
- patch_proposal_state -> PATCH /api/internal/agent/proposals/{id}/state
- post_execution_log -> POST /api/internal/agent/execution-log
- patch_execution_log -> PATCH /api/internal/agent/execution-log/{id}
- heartbeat          -> POST /api/internal/agent/heartbeat (204 No Content)

Each test verifies URL construction, serialized request body, and response model type.
Follows the fixture pattern in tests/test_services/test_agent_client.py.
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
import respx

from phaze.services.agent_client import AgentApiClientError, PhazeAgentClient


_BASE_URL = "http://app.test"
_TOKEN = "phaze_agent_test-token-1234567890abcdef"


@pytest.fixture
async def client():  # type: ignore[no-untyped-def]
    """Fresh PhazeAgentClient; closes underlying AsyncClient on teardown."""
    c = PhazeAgentClient(base_url=_BASE_URL, token=_TOKEN, timeout=5.0)
    yield c
    await c.close()


@respx.mock
async def test_patch_proposal_state_uses_correct_url_and_exclude_unset(client):  # type: ignore[no-untyped-def]
    """patch_proposal_state -> PATCH /api/internal/agent/proposals/{id}/state, exclude_unset=True."""
    from phaze.schemas.agent_proposals import ProposalStatePatch, ProposalStateResponse

    proposal_id = uuid.uuid4()

    route = respx.patch(f"{_BASE_URL}/api/internal/agent/proposals/{proposal_id}/state").mock(
        return_value=httpx.Response(
            200,
            json={
                "proposal_id": str(proposal_id),
                "proposal_state": "executed",
                "file_state": "moved",
                "current_path": "/data/music/moved.mp3",
            },
        ),
    )

    # Use a partial patch (exclude_unset=True means only proposal_state + file_state + current_path sent)
    payload = ProposalStatePatch(
        proposal_state="executed",
        file_state="moved",
        current_path="/data/music/moved.mp3",
    )

    result = await client.patch_proposal_state(proposal_id, payload)

    assert route.called
    assert route.call_count == 1
    assert isinstance(result, ProposalStateResponse), f"Expected ProposalStateResponse, got {type(result)}"
    assert result.proposal_id == proposal_id
    assert result.proposal_state == "executed"

    sent_body = json.loads(route.calls.last.request.content)
    # exclude_unset=True -- error_message was not set, so it must not appear in the body
    assert "error_message" not in sent_body, "error_message should be excluded (exclude_unset=True)"


@respx.mock
async def test_post_execution_log_posts_to_correct_url_and_returns_response_model(client):  # type: ignore[no-untyped-def]
    """post_execution_log -> POST /api/internal/agent/execution-log, returns ExecutionLogCreateResponse."""
    from phaze.enums.execution import ExecutionStatus
    from phaze.schemas.agent_execution import ExecutionLogCreate, ExecutionLogCreateResponse

    log_id = uuid.uuid4()
    proposal_id = uuid.uuid4()
    execution_log_id = uuid.uuid4()

    route = respx.post(f"{_BASE_URL}/api/internal/agent/execution-log").mock(
        return_value=httpx.Response(
            200,
            json={
                "agent_id": "agent-01",
                "execution_log_id": str(execution_log_id),
            },
        ),
    )

    payload = ExecutionLogCreate(
        id=log_id,
        proposal_id=proposal_id,
        operation="move",
        source_path="/data/orig.mp3",
        destination_path="/data/new.mp3",
        sha256_verified=True,
        status=ExecutionStatus.PENDING,
    )

    result = await client.post_execution_log(payload)

    assert route.called
    assert route.call_count == 1
    assert isinstance(result, ExecutionLogCreateResponse), f"Expected ExecutionLogCreateResponse, got {type(result)}"
    assert result.execution_log_id == execution_log_id

    sent_body = json.loads(route.calls.last.request.content)
    assert sent_body["operation"] == "move"
    assert sent_body["sha256_verified"] is True


@respx.mock
async def test_patch_execution_log_uses_correct_url_and_returns_response_model(client):  # type: ignore[no-untyped-def]
    """patch_execution_log -> PATCH /api/internal/agent/execution-log/{id}, returns ExecutionLogPatchResponse."""
    from phaze.enums.execution import ExecutionStatus
    from phaze.schemas.agent_execution import ExecutionLogPatch, ExecutionLogPatchResponse

    execution_log_id = uuid.uuid4()

    route = respx.patch(f"{_BASE_URL}/api/internal/agent/execution-log/{execution_log_id}").mock(
        return_value=httpx.Response(
            200,
            json={
                "agent_id": "agent-01",
                "execution_log_id": str(execution_log_id),
                "status": "completed",
            },
        ),
    )

    payload = ExecutionLogPatch(status=ExecutionStatus.COMPLETED)

    result = await client.patch_execution_log(execution_log_id, payload)

    assert route.called
    assert route.call_count == 1
    assert isinstance(result, ExecutionLogPatchResponse), f"Expected ExecutionLogPatchResponse, got {type(result)}"
    assert result.execution_log_id == execution_log_id
    assert result.status == ExecutionStatus.COMPLETED

    sent_body = json.loads(route.calls.last.request.content)
    assert sent_body["status"] == "completed"
    # error_message not set -> excluded (exclude_unset=True used in patch_execution_log)
    assert "error_message" not in sent_body


@respx.mock
async def test_patch_scan_batch_uses_correct_url_and_exclude_unset(client):  # type: ignore[no-untyped-def]
    """patch_scan_batch -> PATCH /api/internal/agent/scan-batches/{id}, exclude_unset=True (Phase 27 D-10)."""
    from phaze.schemas.agent_scan_batches import ScanBatchPatch, ScanBatchPatchResponse

    batch_id = uuid.uuid4()

    route = respx.patch(f"{_BASE_URL}/api/internal/agent/scan-batches/{batch_id}").mock(
        return_value=httpx.Response(
            200,
            json={
                "batch_id": str(batch_id),
                "agent_id": "agent-01",
                "scan_path": "/data/music",
                "status": "completed",
                "total_files": 42,
                "processed_files": 42,
                "error_message": None,
            },
        ),
    )

    # Partial patch: only status + total_files set; processed_files + error_message
    # must NOT appear in the wire body (exclude_unset=True).
    payload = ScanBatchPatch(status="completed", total_files=42)

    result = await client.patch_scan_batch(batch_id, payload)

    assert route.called
    assert route.call_count == 1
    assert isinstance(result, ScanBatchPatchResponse), f"Expected ScanBatchPatchResponse, got {type(result)}"
    assert result.batch_id == batch_id
    assert result.status == "completed"
    assert result.total_files == 42

    sent_body = json.loads(route.calls.last.request.content)
    assert sent_body["status"] == "completed"
    assert sent_body["total_files"] == 42
    # exclude_unset=True -- processed_files + error_message were not set, so must not appear
    assert "processed_files" not in sent_body, "processed_files should be excluded (exclude_unset=True)"
    assert "error_message" not in sent_body, "error_message should be excluded (exclude_unset=True)"


@respx.mock
async def test_report_analysis_failed_posts_to_correct_url_and_returns_response_model(client):  # type: ignore[no-untyped-def]
    """report_analysis_failed -> POST /api/internal/agent/analysis/{file_id}/failed, returns AnalysisFailureResponse."""
    from phaze.schemas.agent_analysis import AnalysisFailurePayload, AnalysisFailureResponse

    file_id = uuid.uuid4()

    route = respx.post(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}/failed").mock(
        return_value=httpx.Response(
            200,
            json={"agent_id": "agent-01", "file_id": str(file_id)},
        ),
    )

    payload = AnalysisFailurePayload(reason="timeout", error="killed after 7200s")

    result = await client.report_analysis_failed(file_id, payload)

    assert route.called
    assert route.call_count == 1
    assert isinstance(result, AnalysisFailureResponse), f"Expected AnalysisFailureResponse, got {type(result)}"
    assert result.agent_id == "agent-01"
    assert result.file_id == file_id

    sent_body = json.loads(route.calls.last.request.content)
    assert sent_body["reason"] == "timeout"
    assert sent_body["error"] == "killed after 7200s"


@respx.mock
async def test_report_analysis_failed_does_not_retry_on_4xx(client):  # type: ignore[no-untyped-def]
    """A 422 from the failure endpoint surfaces immediately as AgentApiClientError (no retry, D-11/D-12)."""
    from phaze.schemas.agent_analysis import AnalysisFailurePayload

    file_id = uuid.uuid4()

    route = respx.post(f"{_BASE_URL}/api/internal/agent/analysis/{file_id}/failed").mock(
        return_value=httpx.Response(422, json={"detail": "bad body"}),
    )

    payload = AnalysisFailurePayload(reason="error")

    with pytest.raises(AgentApiClientError):
        await client.report_analysis_failed(file_id, payload)

    # 4xx must NOT be retried -- exactly one HTTP call.
    assert route.call_count == 1, "4xx must surface immediately without retry"


@respx.mock
async def test_heartbeat_posts_to_correct_url_and_returns_none(client):  # type: ignore[no-untyped-def]
    """heartbeat -> POST /api/internal/agent/heartbeat with 204, no exception raised, None returned."""
    from phaze.schemas.agent_heartbeat import HeartbeatRequest

    route = respx.post(f"{_BASE_URL}/api/internal/agent/heartbeat").mock(
        return_value=httpx.Response(204),
    )

    payload = HeartbeatRequest(agent_version="1.0.0", worker_pid=12345, queue_depth=3)

    result = await client.heartbeat(payload)

    assert route.called
    assert route.call_count == 1
    assert result is None, f"heartbeat() should return None, got {result!r}"

    sent_body = json.loads(route.calls.last.request.content)
    assert sent_body["agent_version"] == "1.0.0"
    assert sent_body["worker_pid"] == 12345
    assert sent_body["queue_depth"] == 3


# Terminal-ack / push endpoint wrappers (coverage for the thin POST adapters).


@respx.mock
async def test_report_pushed_posts_to_correct_url_and_returns_response_model(client):  # type: ignore[no-untyped-def]
    """report_pushed -> POST /push/{file_id}/pushed, parses PushedResponse."""
    from phaze.schemas.agent_push import PushedResponse

    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/push/{file_id}/pushed").mock(
        return_value=httpx.Response(200, json={"file_id": str(file_id), "status": "pushed"})
    )
    result = await client.report_pushed(file_id)
    assert route.called
    assert isinstance(result, PushedResponse)
    assert result.file_id == file_id


@respx.mock
async def test_report_push_mismatch_posts_to_correct_url_and_returns_response_model(client):  # type: ignore[no-untyped-def]
    """report_push_mismatch -> POST /push/{file_id}/mismatch, parses PushMismatchResponse."""
    from phaze.schemas.agent_push import PushMismatchResponse

    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/push/{file_id}/mismatch").mock(
        return_value=httpx.Response(200, json={"file_id": str(file_id), "status": "mismatch", "cleared": True})
    )
    result = await client.report_push_mismatch(file_id)
    assert route.called
    assert isinstance(result, PushMismatchResponse)
    assert result.cleared is True


@respx.mock
async def test_report_push_failed_posts_to_correct_url_and_returns_response_model(client):  # type: ignore[no-untyped-def]
    """phaze-c53x: report_push_failed -> POST /push/{file_id}/failed, parses PushFailedResponse."""
    from phaze.schemas.agent_push import PushFailedResponse

    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/push/{file_id}/failed").mock(
        return_value=httpx.Response(200, json={"file_id": str(file_id), "status": "failed", "cleared": True})
    )
    result = await client.report_push_failed(file_id, detail="rsync exit 30")
    assert route.called
    assert isinstance(result, PushFailedResponse)
    assert result.cleared is True

    sent_body = json.loads(route.calls.last.request.content)
    assert sent_body["detail"] == "rsync exit 30"


@respx.mock
async def test_report_metadata_failed_posts_to_correct_url_and_returns_response_model(client):  # type: ignore[no-untyped-def]
    """report_metadata_failed -> POST /metadata/{file_id}/failed, parses MetadataFailureResponse."""
    from phaze.schemas.agent_metadata import MetadataFailureResponse

    file_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/metadata/{file_id}/failed").mock(
        return_value=httpx.Response(200, json={"agent_id": "agent-1", "file_id": str(file_id), "cleared": True})
    )
    result = await client.report_metadata_failed(file_id)
    assert route.called
    assert isinstance(result, MetadataFailureResponse)
    assert result.file_id == file_id


@respx.mock
async def test_patch_tag_write_uses_correct_url_and_body(client):  # type: ignore[no-untyped-def]
    """phaze-6bkk: patch_tag_write -> PATCH /api/internal/agent/tag-writes/{log_id}.

    The wire contract for the ONLY way an on-disk tag write reaches the control plane's audit table
    (DIST-01 moved the mutagen write to the agent, which never touches Postgres). ``log_id`` rides
    the PATH, never the body -- the control plane pre-mints it so a SAQ retry PATCHes the same row.
    """
    from phaze.enums.tag_write import TagWriteStatus
    from phaze.schemas.agent_tag_writes import TagWriteResultPayload, TagWriteResultResponse

    log_id = uuid.uuid4()

    route = respx.patch(f"{_BASE_URL}/api/internal/agent/tag-writes/{log_id}").mock(
        return_value=httpx.Response(
            200,
            json={"agent_id": "fileserver-01", "log_id": str(log_id), "status": "completed", "applied": True},
        ),
    )

    payload = TagWriteResultPayload(
        status=TagWriteStatus.COMPLETED,
        before_tags={"artist": "Old Artist", "title": None},
    )
    result = await client.patch_tag_write(log_id, payload)

    assert route.called
    sent = json.loads(route.calls[0].request.content)
    assert sent["status"] == "completed"
    assert sent["before_tags"] == {"artist": "Old Artist", "title": None}
    assert "log_id" not in sent, "log_id rides the path only (AUTH-01 shape)"
    assert isinstance(result, TagWriteResultResponse)
    assert result.applied is True


@respx.mock
async def test_report_tag_write_before_snapshot_uses_correct_url_and_body(client):  # type: ignore[no-untyped-def]
    """phaze-anrw4: report_tag_write_before_snapshot -> PATCH .../tag-writes/{log_id}/before-snapshot.

    A separate, EARLIER call than ``patch_tag_write`` -- the pre-write undo anchor, reported before
    the mutating write. ``log_id`` rides the PATH only, same AUTH-01 shape as the result callback.
    """
    from phaze.schemas.agent_tag_writes import TagWriteBeforeSnapshotPayload, TagWriteBeforeSnapshotResponse

    log_id = uuid.uuid4()

    route = respx.patch(f"{_BASE_URL}/api/internal/agent/tag-writes/{log_id}/before-snapshot").mock(
        return_value=httpx.Response(
            200,
            json={"agent_id": "fileserver-01", "log_id": str(log_id), "applied": True},
        ),
    )

    payload = TagWriteBeforeSnapshotPayload(before_tags={"artist": "Original Artist"})
    result = await client.report_tag_write_before_snapshot(log_id, payload)

    assert route.called
    sent = json.loads(route.calls[0].request.content)
    assert sent["before_tags"] == {"artist": "Original Artist"}
    assert "log_id" not in sent, "log_id rides the path only (AUTH-01 shape)"
    assert isinstance(result, TagWriteBeforeSnapshotResponse)
    assert result.applied is True


@respx.mock
async def test_scratch_liveness_posts_correct_url_body_and_parses_response(client):  # type: ignore[no-untyped-def]
    """phaze-5cvbz: scratch_liveness -> POST /api/internal/agent/scratch/live."""
    from phaze.schemas.agent_scratch import ScratchLivenessResponse

    live_id = uuid.uuid4()
    dead_id = uuid.uuid4()

    route = respx.post(f"{_BASE_URL}/api/internal/agent/scratch/live").mock(
        return_value=httpx.Response(
            200,
            json={"live_file_ids": [str(live_id)], "push_file_active": True},
        ),
    )

    result = await client.scratch_liveness([live_id, dead_id])

    assert route.called
    sent = json.loads(route.calls[0].request.content)
    assert sent["file_ids"] == [str(live_id), str(dead_id)]
    assert isinstance(result, ScratchLivenessResponse)
    assert result.live_file_ids == [live_id]
    assert result.push_file_active is True


@respx.mock
async def test_scratch_liveness_accepts_empty_file_ids(client):  # type: ignore[no-untyped-def]
    """An empty candidate list still probes push_file_active (the .rsync-partial gate)."""
    route = respx.post(f"{_BASE_URL}/api/internal/agent/scratch/live").mock(
        return_value=httpx.Response(200, json={"live_file_ids": [], "push_file_active": False}),
    )

    result = await client.scratch_liveness([])

    assert route.called
    sent = json.loads(route.calls[0].request.content)
    assert sent["file_ids"] == []
    assert result.live_file_ids == []
    assert result.push_file_active is False


@respx.mock
async def test_claim_execution_proposal_posts_the_job_values_and_returns_on_204(client):  # type: ignore[no-untyped-def]
    """claim_execution_proposal -> POST /api/internal/agent/proposals/{id}/claim with the job's batch and destination (phaze-hbfms).

    A 204 is the empty answer: no earlier finished move (phaze-7c4gr).
    """
    from phaze.schemas.agent_proposals import ProposalClaimAnswer, ProposalExecutionClaim

    proposal_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/proposals/{proposal_id}/claim").mock(return_value=httpx.Response(204))
    claim = ProposalExecutionClaim(batch_id=batch_id, proposed_path="", proposed_filename="Artist - Set.mp3")

    assert await client.claim_execution_proposal(proposal_id, claim) == ProposalClaimAnswer()

    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content) == {"batch_id": str(batch_id), "proposed_path": "", "proposed_filename": "Artist - Set.mp3"}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {"prior_move": {"execution_log_id": "6f1f6c3e-6d2b-4a8e-9a57-7c4a1d3f0e21", "destination_path": "Clean/a.mp3", "recovered": True}},
            "Clean/a.mp3",
        ),
        ({"prior_move": None, "newer_field": 1}, None),
        ({"prior_move": {"destination_path": 5}}, None),
        ("not an object", None),
    ],
    ids=["prior-move", "none", "malformed", "not-an-object"],
)
@respx.mock
async def test_claim_execution_proposal_reads_a_200_answer_and_treats_an_unreadable_one_as_empty(client, body, expected):  # type: ignore[no-untyped-def]
    """phaze-7c4gr: a 200 names an earlier finished move; a body this agent cannot read is no evidence at all."""
    from phaze.schemas.agent_proposals import ProposalExecutionClaim

    proposal_id = uuid.uuid4()
    respx.post(f"{_BASE_URL}/api/internal/agent/proposals/{proposal_id}/claim").mock(return_value=httpx.Response(200, json=body))
    answer = await client.claim_execution_proposal(
        proposal_id, ProposalExecutionClaim(batch_id=uuid.uuid4(), proposed_path="", proposed_filename="a.mp3")
    )

    assert (answer.prior_move.destination_path if answer.prior_move else None) == expected


@pytest.mark.parametrize(
    ("response", "status_code", "detail"),
    [
        (httpx.Response(409, json={"detail": "proposal is approved, not executing"}), 409, "proposal is approved, not executing"),
        (httpx.Response(404, json={"detail": "Not Found"}), 404, "Not Found"),
        (httpx.Response(409, text="not json"), 409, None),
        (httpx.Response(422, json=[{"loc": ["body"]}]), 422, None),
        (httpx.Response(422, json={"detail": [{"loc": ["body", "batch_id"]}]}), 422, None),
    ],
    ids=["409-detail", "404-old-controller", "non-json", "non-dict", "non-str-detail"],
)
@respx.mock
async def test_a_client_error_carries_its_status_and_detail(client, response, status_code, detail):  # type: ignore[no-untyped-def]
    """The execute task tells 409 (one proposal's outcome) from 404 (fail closed) by these two attributes, never by parsing the message."""
    from phaze.schemas.agent_proposals import ProposalExecutionClaim

    proposal_id = uuid.uuid4()
    route = respx.post(f"{_BASE_URL}/api/internal/agent/proposals/{proposal_id}/claim").mock(return_value=response)
    with pytest.raises(AgentApiClientError) as caught:
        await client.claim_execution_proposal(
            proposal_id, ProposalExecutionClaim(batch_id=uuid.uuid4(), proposed_path="Clean", proposed_filename="clean.mp3")
        )
    assert (caught.value.status_code, caught.value.detail) == (status_code, detail)
    assert route.call_count == 1  # a 4xx is never retried (D-12)


@respx.mock
async def test_patch_cue_write_uses_correct_url_and_body(client):  # type: ignore[no-untyped-def]
    """phaze-bujj6: patch_cue_write -> PATCH /api/internal/agent/cue-writes/{log_id}; log_id rides the path only."""
    from phaze.enums.cue_write import CueWriteStatus
    from phaze.schemas.agent_cue_writes import CueWriteResultPayload, CueWriteResultResponse

    log_id = uuid.uuid4()
    route = respx.patch(f"{_BASE_URL}/api/internal/agent/cue-writes/{log_id}").mock(
        return_value=httpx.Response(200, json={"agent_id": "fileserver-01", "log_id": str(log_id), "status": "noop", "applied": True}),
    )

    result = await client.patch_cue_write(log_id, CueWriteResultPayload(status=CueWriteStatus.NOOP, cue_path="/synthetic/set.cue", cue_version=1))

    sent = json.loads(route.calls[0].request.content)
    assert sent == {"status": "noop", "cue_path": "/synthetic/set.cue", "cue_version": 1, "error_message": None}
    assert isinstance(result, CueWriteResultResponse) and result.status == CueWriteStatus.NOOP


@respx.mock
async def test_check_cue_source_omits_an_absent_log_id_for_an_older_controller(client):  # type: ignore[no-untyped-def]
    """phaze-bujj6: an older controller forbids the ``log_id`` key, so a job without one must not send ``null``."""
    from phaze.schemas.agent_tasks import CueSourceBinding, CueSourceCheck

    binding = CueSourceBinding(
        observation_id=uuid.uuid4(),
        selection_token=uuid.uuid4(),
        media_sha256="a" * 64,
        source_sha256="b" * 64,
        source_revision=None,
        parser_version="1",
        target_mapping_digest="c" * 64,
        content_sha256="d" * 64,
    )
    route = respx.post(f"{_BASE_URL}/api/internal/agent/cue-source-check").mock(return_value=httpx.Response(204))
    check = CueSourceCheck(file_id=uuid.uuid4(), audio_path="/synthetic/set.mp3", source_binding=binding)
    await client.check_cue_source(check)
    log_id = uuid.uuid4()
    await client.check_cue_source(check.model_copy(update={"log_id": log_id}))

    first, second = (json.loads(call.request.content) for call in route.calls)
    assert "log_id" not in first and first["source_binding"]["source_revision"] is None
    assert second["log_id"] == str(log_id)
