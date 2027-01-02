"""Integration tests for execution endpoints -- execute trigger, SSE progress, audit log."""

from __future__ import annotations

from datetime import UTC, datetime
import json
import re
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from phaze.models.agent import Agent
from phaze.models.analysis import AnalysisResult
from phaze.models.execution import ExecutionLog, ExecutionStatus
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.response_shape import DUAL_SHAPE_RESPONSE_HEADERS
from phaze.services.execution_queries import AuditLogPage
from phaze.services.pagination import MIN_PAGE_SIZE
from tests._approved_content import approved_content
from tests._execute_capability import execute_capable_status
from tests._execute_start import post_execute_start


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


def _tabs(html: str) -> str:
    """The audit tab strip with each count chip folded back to the ``Label (N)`` text the assertions read (phaze-gmh3f)."""
    return re.sub(r"\s*<span[^>]*count chip[^>]*>([^<]*)</span>", r" (\1)", html)


async def create_test_execution_log(
    session: AsyncSession,
    *,
    operation: str = "copy",
    source_path: str = "/music/old.mp3",
    destination_path: str = "/music/new.mp3",
    sha256_verified: bool = True,
    status: str = ExecutionStatus.COMPLETED,
    error_message: str | None = None,
) -> ExecutionLog:
    """Create an ExecutionLog entry for testing."""
    # Create prerequisite file and proposal
    file_id = uuid.uuid4()
    file_record = FileRecord(
        agent_id="test-fileserver",
        id=file_id,
        sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        original_path=f"/music/{uuid.uuid4().hex}/test.mp3",
        original_filename="test.mp3",
        current_path=source_path,
        file_type="music",
        file_size=1_000_000,
    )
    session.add(file_record)
    await session.flush()

    proposal_id = uuid.uuid4()
    proposal = RenameProposal(
        id=proposal_id,
        file_id=file_id,
        proposed_filename="new.mp3",
        confidence=0.9,
        status=ProposalStatus.APPROVED,
        approved_sha256=approved_content(file_id, ProposalStatus.APPROVED),
        context_used={"artist": "Test"},
        reason="Test",
    )
    session.add(proposal)
    await session.flush()

    log_entry = ExecutionLog(
        id=uuid.uuid4(),
        proposal_id=proposal_id,
        operation=operation,
        source_path=source_path,
        destination_path=destination_path,
        sha256_verified=sha256_verified,
        status=status,
        error_message=error_message,
        executed_at=datetime.now(UTC).replace(tzinfo=None),
    )
    session.add(log_entry)
    await session.commit()
    return log_entry


async def create_approved_proposal_for_agent(session: AsyncSession, *, agent_id: str, agent_name: str, proposed_filename: str) -> None:
    """Seed one APPROVED proposal (with its Agent + FileRecord) for phaze-a6hm.8's sort tests.

    ``get_approved_proposals_grouped_by_agent`` INNER JOINs through ``Agent``, so a proposal whose
    agent_id has no matching row is silently dropped from dispatch -- the Agent row is not optional.
    """
    existing = await session.get(Agent, agent_id)
    if existing is None:
        session.add(Agent(id=agent_id, name=agent_name, last_status=execute_capable_status()))
        await session.flush()

    file_id = uuid.uuid4()
    file_record = FileRecord(
        agent_id=agent_id,
        id=file_id,
        sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        original_path=f"/music/{uuid.uuid4().hex}/test.mp3",
        original_filename="test.mp3",
        current_path=f"/music/{uuid.uuid4().hex}/test.mp3",
        file_type="music",
        file_size=1_000_000,
    )
    session.add(file_record)
    await session.flush()

    proposal = RenameProposal(
        id=uuid.uuid4(),
        file_id=file_id,
        proposed_filename=proposed_filename,
        confidence=0.9,
        status=ProposalStatus.APPROVED,
        approved_sha256=approved_content(file_id, ProposalStatus.APPROVED),
        context_used={"artist": "Test"},
        reason="Test",
    )
    session.add(proposal)
    await session.commit()


@pytest.mark.asyncio
async def test_audit_log_page_plain_request_redirects_to_shell(client: AsyncClient, session: AsyncSession) -> None:
    """Regression (phaze-uvmcr.3): a plain (non-htmx) GET /audit/ redirects to /s/audit.

    "audit" is a registered shell stage (``routers/shell.py`` ``UTILITY_PANES``), reachable with
    the rail intact at ``/s/audit`` -- which composes the SAME ``execution/audit_log.html`` content
    (now a content-only fragment) this route used to render standalone via its own ``base.html``
    fork (the same phaze-uvmcr.2 shape as ``pipeline.pipeline_files``). A plain request now
    redirects there instead of rendering a second, rail-less copy of the page.
    """
    await create_test_execution_log(session)
    response = await client.get("/audit/", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "/s/audit"


@pytest.mark.asyncio
async def test_audit_log_plain_request_redirect_preserves_a_non_empty_query(client: AsyncClient, session: AsyncSession) -> None:
    """Acceptance #3: the redirect carries the FULL query string across, verbatim, non-empty."""
    await create_test_execution_log(session, status=ExecutionStatus.COMPLETED, source_path="/music/completed.mp3")
    response = await client.get("/audit/?status=completed&page=2&page_size=25", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "/s/audit?status=completed&page=2&page_size=25"


@pytest.mark.asyncio
async def test_audit_log_plain_request_redirect_lands_on_full_shell_document(client: AsyncClient, session: AsyncSession) -> None:
    """The redirect target is a real, navigable page -- following it lands on the full shell."""
    await create_test_execution_log(session)
    response = await client.get("/audit/", follow_redirects=True)
    assert response.status_code == 200
    body = response.text
    assert "<html" in body.lower(), "the redirect target must be a full document, not a fragment"
    assert 'id="stage-workspace"' in body, "the shell swap target must be present on the redirected page"
    assert 'id="audit-content"' in body, "the audit pane's own content must be present on the redirected page"


@pytest.mark.asyncio
async def test_audit_log_page_htmx(client: AsyncClient, session: AsyncSession) -> None:
    """GET /audit/ with HX-Request header returns partial (audit_table only)."""
    await create_test_execution_log(session)
    response = await client.get("/audit/", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "<html" not in response.text.lower()
    assert "audit-table-container" in response.text


@pytest.mark.asyncio
async def test_audit_log_redirect_and_fragment_both_mark_the_response_uncacheable(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-r6e5m (response_shape.py contract rule 6) -- ``/audit/`` forks on request headers
    alone into a 301 redirect OR a fragment, so the browser's URL-only HTTP cache could otherwise
    replay one shape's cached bytes for a request that wanted the other. Both branches must carry
    DUAL_SHAPE_RESPONSE_HEADERS.
    """
    await create_test_execution_log(session)

    redirect = await client.get("/audit/", follow_redirects=False)
    assert redirect.status_code == 301
    for name, value in DUAL_SHAPE_RESPONSE_HEADERS.items():
        assert redirect.headers.get(name) == value, f"redirect branch missing/wrong {name!r}"

    fragment = await client.get("/audit/", headers={"HX-Request": "true"})
    assert fragment.status_code == 200
    for name, value in DUAL_SHAPE_RESPONSE_HEADERS.items():
        assert fragment.headers.get(name) == value, f"fragment branch missing/wrong {name!r}"


@pytest.mark.asyncio
async def test_audit_log_filter(client: AsyncClient, session: AsyncSession) -> None:
    """GET /audit/?status=completed returns filtered results."""
    await create_test_execution_log(session, status=ExecutionStatus.COMPLETED, source_path="/music/completed.mp3")
    await create_test_execution_log(session, status=ExecutionStatus.FAILED, source_path="/music/failed.mp3", error_message="Hash mismatch")
    response = await client.get("/audit/?status=completed", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "/music/completed.mp3" in response.text
    assert "/music/failed.mp3" not in response.text


#
# Scope per the repo owner's decision after the phaze-37i1.1 diagnosis: the audit read path is
# correct and stays untouched; what was wrong is that a never-run log and a filtered-to-nothing
# log rendered the SAME "No operations recorded" line, so an archive that had simply never
# reached the propose stage looked like a broken page. These tests pin the distinction, and the
# convergence-gate affordance that tells the operator where the archive actually is, so neither
# can silently collapse back into one generic sentence.


async def _seed_proposal_eligible_file(session: AsyncSession) -> uuid.UUID:
    """Seed ONE file that clears the D-02 convergence gate: metadata + COMPLETED analysis, no proposal.

    Mirrors ``get_proposal_pending_batches``'s clause set exactly -- an ``AnalysisResult`` with
    ``analysis_completed_at`` NULL is an in-flight analysis and must NOT count (Phase 57.1 D-03).
    """
    file_id = uuid.uuid4()
    session.add(
        FileRecord(
            agent_id="test-fileserver",
            id=file_id,
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/music/{uuid.uuid4().hex}/ready.mp3",
            original_filename="ready.mp3",
            current_path=f"/music/{uuid.uuid4().hex}/ready.mp3",
            file_type="music",
            file_size=1_000_000,
        )
    )
    await session.flush()
    session.add(FileMetadata(id=uuid.uuid4(), file_id=file_id, failed_at=None))
    session.add(AnalysisResult(id=uuid.uuid4(), file_id=file_id, analysis_completed_at=datetime.now(UTC).replace(tzinfo=None)))
    await session.commit()
    return file_id


@pytest.mark.asyncio
async def test_audit_log_never_run_empty_state_explains_nothing_proposed(client: AsyncClient) -> None:
    """An audit log that has NEVER recorded anything says so, and says WHY -- not a bare zero table.

    This is the state the whole of epic phaze-37i1 was filed against. ``execution_log`` is empty
    because ``generate_proposals`` has never been invoked, not because a query dropped rows, and
    the page must state that rather than leaving a zero table to be read as a defect.
    """
    response = await client.get("/audit/", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "No renames have been executed yet" in response.text
    assert "Nothing has been proposed for rename yet" in response.text
    # The honest framing: manual, operator-triggered, not an auto-advancing stage.
    assert "deliberate operator action" in response.text
    # The old generic line must NOT be what a never-run log renders.
    assert "No operations recorded" not in response.text


@pytest.mark.asyncio
async def test_audit_log_never_run_surfaces_convergence_gate_count_and_generate_link(client: AsyncClient, session: AsyncSession) -> None:
    """With files past the D-02 convergence gate, the empty state quotes the count and routes to Propose.

    The count comes from ``count_proposal_pending_files``, which shares its clause set with the
    batching helper the GENERATE ALL trigger uses -- so the number shown is the number the button
    would act on. The affordance is a LINK to the existing propose workspace; this page enqueues
    nothing itself.
    """
    await _seed_proposal_eligible_file(session)
    await _seed_proposal_eligible_file(session)

    response = await client.get("/audit/", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "2 files ready for proposal generation" in response.text
    assert 'href="/s/propose"' in response.text
    # phaze-9v49r: the CTA is a navigation link named for the page it opens, never a "Generate Proposals" verb.
    assert "Generate Proposals" not in response.text
    link = re.search(r'<a href="/s/propose"[^>]*>([^<]*)</a>', response.text)
    assert link is not None
    assert link.group(1) == "Open Propose changes"
    assert "hx-post" not in link.group(0)
    # No new trigger: the audit page must not post an enqueue of its own.
    assert "/pipeline/proposals" not in response.text


@pytest.mark.asyncio
async def test_audit_log_never_run_with_nothing_eligible_says_so(client: AsyncClient, session: AsyncSession) -> None:
    """A file whose analysis is still IN FLIGHT is not eligible, and the empty state must not claim it is."""
    file_id = uuid.uuid4()
    session.add(
        FileRecord(
            agent_id="test-fileserver",
            id=file_id,
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/music/{uuid.uuid4().hex}/inflight.mp3",
            original_filename="inflight.mp3",
            current_path=f"/music/{uuid.uuid4().hex}/inflight.mp3",
            file_type="music",
            file_size=1_000_000,
        )
    )
    await session.flush()
    session.add(FileMetadata(id=uuid.uuid4(), file_id=file_id, failed_at=None))
    # analysis_completed_at NULL == analysis started but not finished (D-03 partial row).
    session.add(AnalysisResult(id=uuid.uuid4(), file_id=file_id, analysis_completed_at=None))
    await session.commit()

    response = await client.get("/audit/", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "No files are ready for proposal generation yet" in response.text
    assert "file ready for proposal generation" not in response.text
    assert "files ready for proposal generation" not in response.text


@pytest.mark.asyncio
async def test_audit_log_filtered_empty_state_is_distinct_from_never_run(client: AsyncClient, session: AsyncSession) -> None:
    """A tab that matches none of the EXISTING rows says "no entries match this filter", not "never run".

    The regression this pins: rows exist, so telling the operator nothing has ever been executed
    would be a lie -- and telling them nothing matches when the table is genuinely empty hides the
    real reason. The two branches must not swap or merge.
    """
    await create_test_execution_log(session, status=ExecutionStatus.COMPLETED, source_path="/music/done.mp3")

    response = await client.get("/audit/?status=failed", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "No entries match this filter" in response.text
    assert "1 operation is recorded" in response.text
    assert "No renames have been executed yet" not in response.text
    # The way back to the unfiltered view.
    assert 'hx-get="/audit/?status=all' in response.text


@pytest.mark.asyncio
async def test_audit_log_empty_state_tab_counts_stay_truthful(client: AsyncClient, session: AsyncSession) -> None:
    """The empty-state copy never inflates the tab counts -- a filtered-empty tab still reads (0)."""
    await create_test_execution_log(session, status=ExecutionStatus.COMPLETED, source_path="/music/done.mp3")

    response = await client.get("/audit/?status=failed", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "All (1)" in _tabs(response.text)
    assert "Completed (1)" in _tabs(response.text)
    assert "Failed (0)" in _tabs(response.text)
    assert "Running (0)" in _tabs(response.text)
    assert "Queued (0)" in _tabs(response.text)


@pytest.mark.asyncio
async def test_audit_pending_filter_is_complete_and_invalid_status_normalizes_to_all(client: AsyncClient, session: AsyncSession) -> None:
    await create_test_execution_log(session, status=ExecutionStatus.PENDING, source_path="/music/pending.mp3")

    pending = await client.get("/audit/?status=pending", headers={"HX-Request": "true"})
    assert "Queued (1)" in _tabs(pending.text)
    assert 'aria-pressed="true"' in _tabs(pending.text)[_tabs(pending.text).index("Queued (1)") - 500 : _tabs(pending.text).index("Queued (1)") + 100]

    invalid = await client.get("/audit/?status=not-a-status", headers={"HX-Request": "true"})
    assert invalid.status_code == 200
    assert "Queued (1)" in _tabs(invalid.text)
    assert "No entries match this filter" not in invalid.text


@pytest.mark.asyncio
async def test_audit_degraded_read_renders_error_not_empty(client: AsyncClient) -> None:
    degraded_page = AuditLogPage(rows=[], page=1, page_size=50, has_next=False, degraded=True)
    healthy_stats = {"total": 0, "pending": 0, "completed": 0, "failed": 0, "in_progress": 0, "degraded": False}
    with (
        patch("phaze.routers.execution.get_execution_logs_page", new=AsyncMock(return_value=degraded_page)),
        patch("phaze.routers.execution.get_execution_stats", new=AsyncMock(return_value=healthy_stats)),
    ):
        response = await client.get("/audit/", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert "Audit history unavailable" in response.text
    assert 'role="alert"' in response.text
    assert "No renames have been executed yet" not in response.text


@pytest.mark.asyncio
async def test_audit_degraded_stats_do_not_render_fabricated_zero_tab_totals(client: AsyncClient) -> None:
    healthy_page = AuditLogPage(rows=[], page=1, page_size=50, has_next=False)
    degraded_stats = {"total": 0, "pending": 0, "completed": 0, "failed": 0, "in_progress": 0, "degraded": True}
    with (
        patch("phaze.routers.execution.get_execution_logs_page", new=AsyncMock(return_value=healthy_page)),
        patch("phaze.routers.execution.get_execution_stats", new=AsyncMock(return_value=degraded_stats)),
    ):
        response = await client.get("/audit/", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert "Audit history unavailable" in response.text
    for label in ("All", "Queued", "Completed", "Failed", "Running"):
        assert label in response.text
        assert f"{label} (0)" not in _tabs(response.text)


@pytest.mark.asyncio
async def test_execute_approved(client: AsyncClient, session: AsyncSession) -> None:
    """POST /execution/start with no approved proposals returns the empty-state card.

    Phase 28: dispatch now writes to ``app.state.redis`` and enqueues per-agent
    via ``app.state.task_router.enqueue_for_agent``. With no approved proposals
    seeded, ``groups`` is empty -- the controller renders the progress card
    with the empty-state copy, no Redis seed, no enqueues.

    phaze-5zyv: the empty-state card must NOT open an SSE stream -- no hash is
    seeded, so a stream would poll a nonexistent key forever ("Waiting for
    execution to start...") and never terminate.
    """
    mock_task_router = AsyncMock()
    mock_redis = AsyncMock()
    # phaze-jm3z5: an empty claim first tries to re-attach to a running batch; none is running here.
    mock_redis.get = AsyncMock(return_value=None)
    client._transport.app.state.task_router = mock_task_router  # type: ignore[union-attr]
    client._transport.app.state.redis = mock_redis  # type: ignore[union-attr]

    response = await post_execute_start(client, session)
    assert response.status_code == 200
    assert "No approved proposals to execute." in response.text
    assert "sse-connect" not in response.text
    # Empty fixture DB -> no enqueues.
    mock_task_router.enqueue_for_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_sse_progress(client: AsyncClient) -> None:
    """GET /execution/progress/{batch_id} returns text/event-stream content type.

    Phase 28: the SSE reader switched from ``queue.redis`` to ``app.state.redis``
    (decode_responses=True, returns str directly).
    """
    batch_id = str(uuid.uuid4())

    mock_redis = MagicMock()
    mock_redis.hgetall = AsyncMock(
        return_value={
            "total": "10",
            "completed": "5",
            "failed": "0",
            "status": "complete",
            "subjobs_expected": "1",
            "started_at": "2026-05-15T00:00:00+00:00",
            "dispatch_summary": "[]",
        },
    )
    client._transport.app.state.redis = mock_redis  # type: ignore[union-attr]

    response = await client.get(f"/execution/progress/{batch_id}")
    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]


@pytest.mark.asyncio
async def test_execute_button_disabled(client: AsyncClient) -> None:
    """Phase 57 (SHELL-05): a plain GET /proposals/ 302-redirects into the shell.

    The Execute Approved button is proposals stats-bar chrome that lives on the propose
    workspace node -- a documented Phase-57 placeholder (real content lands in 58-61). Its
    disabled render is unchanged and remains covered by the approve/reject OOB stats tests
    in test_proposals.py. Here we assert the route resolves into the shell (the bookmark
    still lands somewhere live).
    """
    response = await client.get("/proposals/", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/s/propose"


@pytest.mark.asyncio
async def test_audit_log_stats_in_filter_tabs(client: AsyncClient, session: AsyncSession) -> None:
    """GET /audit/ shows correct counts in filter tabs."""
    await create_test_execution_log(session, status=ExecutionStatus.COMPLETED, source_path="/a.mp3")
    await create_test_execution_log(session, status=ExecutionStatus.COMPLETED, source_path="/b.mp3")
    await create_test_execution_log(session, status=ExecutionStatus.FAILED, source_path="/c.mp3", error_message="err")
    response = await client.get("/audit/", headers={"HX-Request": "true"})
    assert response.status_code == 200
    # Should show total of 3 and 2 completed
    assert "All (3)" in _tabs(response.text)
    assert "Completed (2)" in _tabs(response.text)
    assert "Failed (1)" in _tabs(response.text)
    assert 'aria-pressed="true"' in response.text


@pytest.mark.asyncio
async def test_audit_workspace_explains_its_mutation_boundary_and_uses_shared_table_semantics(client: AsyncClient, session: AsyncSession) -> None:
    """The shell-hosted audit identifies what it records and links that scope to its data table."""
    await create_test_execution_log(session, status=ExecutionStatus.COMPLETED, source_path="/scope.mp3")
    response = await client.get("/s/audit")
    assert response.status_code == 200
    assert "Records approved file rename and move execution" in response.text
    assert "Tag writes and undo actions do not appear in this execution table" in response.text
    assert "completed tag-write links below" in response.text
    assert 'aria-label="File rename and move audit history"' in response.text
    assert 'aria-describedby="audit-scope-description"' in response.text


@pytest.mark.asyncio
async def test_collision_gate_blocks_execution(client: AsyncClient, session: AsyncSession) -> None:
    """POST /execution/start returns collision block HTML when collisions exist."""
    mock_task_router = AsyncMock()
    mock_redis = AsyncMock()
    client._transport.app.state.task_router = mock_task_router  # type: ignore[union-attr]
    client._transport.app.state.redis = mock_redis  # type: ignore[union-attr]

    with patch("phaze.routers.execution.detect_collisions", new_callable=AsyncMock) as mock_detect:
        mock_detect.return_value = [("performances/artists/Disclosure/file.mp3", 2)]
        response = await post_execute_start(client, session)

    assert response.status_code == 200
    assert "Path collisions detected" in response.text
    assert "performances/artists/Disclosure/file.mp3" in response.text
    mock_task_router.enqueue_for_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_collision_proceeds_normally(client: AsyncClient, session: AsyncSession) -> None:
    """POST /execution/start proceeds with the progress card when no collisions detected.

    Phase 28: with no approved proposals seeded, dispatch fans out to zero agents
    and returns the progress card with the empty-state copy. The pre-Phase-28
    expectation that a single ``queue.enqueue`` fired was Phase-25 behavior.
    """
    mock_task_router = AsyncMock()
    mock_redis = AsyncMock()
    # phaze-jm3z5: an empty claim first tries to re-attach to a running batch; none is running here.
    mock_redis.get = AsyncMock(return_value=None)
    client._transport.app.state.task_router = mock_task_router  # type: ignore[union-attr]
    client._transport.app.state.redis = mock_redis  # type: ignore[union-attr]

    with patch("phaze.routers.execution.detect_collisions", new_callable=AsyncMock) as mock_detect:
        mock_detect.return_value = []
        response = await post_execute_start(client, session)

    assert response.status_code == 200
    # phaze-5zyv: no approved proposals -> empty-state card, and (crucially) NO SSE stream that
    # would poll a never-seeded hash forever.
    assert "No approved proposals to execute." in response.text
    assert "sse-connect" not in response.text
    # No approved proposals in this empty fixture -> no enqueues.
    mock_task_router.enqueue_for_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_audit_log_history_restore_also_redirects_to_shell(client: AsyncClient, session: AsyncSession) -> None:
    """Regression (phaze-uvmcr.3), updated from phaze-qi9j: a history-restore GET also redirects.

    The filter tabs push ``/audit/?status=...`` via ``hx-push-url``. On a history-cache miss htmx
    re-fetches that URL with BOTH ``HX-Request`` and ``HX-History-Restore-Request`` set, ignores
    ``hx-target``, and swaps the response into ``<body>`` (response_shape.py rule 2) -- so it falls
    on the SAME non-fragment branch as a plain request, per ``wants_fragment``, and must redirect
    too rather than regressing to the header-only check phaze-64uy already fixed twice elsewhere.
    The redirect TARGET is proven to be a real full-shell document by
    ``tests/shared/core/test_shell_routes.py::test_stage_history_restore_returns_full_shell``
    (parametrized over ``stage="audit"``), so this test's job is narrower: prove THIS route still
    answers a restore with a redirect, not a fragment.
    """
    await create_test_execution_log(session, status=ExecutionStatus.FAILED, error_message="Hash mismatch")
    response = await client.get(
        "/audit/?status=failed",
        headers={"HX-Request": "true", "HX-History-Restore-Request": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 301
    assert response.headers["location"] == "/s/audit?status=failed"


@pytest.mark.asyncio
async def test_audit_log_plain_htmx_still_returns_fragment(client: AsyncClient, session: AsyncSession) -> None:
    """HX-Request WITHOUT the restore header still gets the chrome-less fragment (phaze-qi9j).

    Guards the other direction: the fix must not turn every htmx swap into a full page.
    """
    await create_test_execution_log(session, status=ExecutionStatus.FAILED, error_message="Hash mismatch")
    response = await client.get("/audit/?status=failed", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "<html" not in response.text.lower()
    assert "audit-table-container" in response.text


# phaze-a6hm.5: the audit table joins the shared sortable-column contract (column_sort.py). The
# structural rule-2 guarantee (an unwhitelisted key can never reach a column) already ships a
# generic regression in tests/shared/routers/test_column_sort.py -- these tests cover the wiring
# specific to THIS table: that sorting is server-side and reaches the whitelisted column, that a
# sort composes with the audit filter tabs in BOTH directions, and that a history restore of a
# SORTED url still returns a full document (response_shape.py rule 2).


def _compiled_audit_order_by(sort_value: str | None, order_value: str | None = None) -> str:
    """Compile AUDIT_SORT's resolved ORDER BY against a real SELECT; return just that clause.

    Mirrors ``test_column_sort.py``'s ``_compiled_order_by`` helper: the assertion that matters is
    over the emitted SQL, not merely a status code, so an implementation that quietly regressed to
    ``getattr()`` would still fail this even though it "worked".
    """
    from sqlalchemy import select

    from phaze.routers.execution import AUDIT_SORT

    state = AUDIT_SORT.resolve(sort=sort_value, order=order_value)
    stmt = select(ExecutionLog).order_by(*state.order_by())
    sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    return sql.split("ORDER BY", 1)[1]


class TestAuditSortReachesOnlyWhitelistedColumns:
    """Contract rule 2, specialised to AUDIT_SORT's actual wiring in routers/execution.py."""

    @pytest.mark.parametrize(
        "hostile",
        [
            "id",  # a real ExecutionLog column deliberately NOT offered
            "proposal_id",  # a real column, not offered
            "__class__",  # would resolve under getattr()
            "status; DROP TABLE execution_log",  # catastrophic under text() interpolation
        ],
    )
    def test_unwhitelisted_value_never_reaches_a_column(self, hostile: str) -> None:
        sql = _compiled_audit_order_by(hostile)
        assert hostile not in sql
        assert "execution_log.executed_at DESC" in sql  # AUDIT_SORT's default

    def test_every_whitelisted_key_reaches_its_own_column(self) -> None:
        assert "execution_log.operation ASC" in _compiled_audit_order_by("operation", "asc")
        assert "execution_log.status DESC" in _compiled_audit_order_by("status", "desc")
        assert "execution_log.source_path ASC" in _compiled_audit_order_by("source_path", "asc")


@pytest.mark.asyncio
async def test_audit_log_sorts_server_side_by_source_path(client: AsyncClient, session: AsyncSession) -> None:
    """A ``sort``/``order`` query pair reorders the rendered rows via SQL, not client-side JS."""
    await create_test_execution_log(session, source_path="/music/c-third.mp3")
    await create_test_execution_log(session, source_path="/music/a-first.mp3")
    await create_test_execution_log(session, source_path="/music/b-second.mp3")

    response = await client.get("/audit/?sort=source_path&order=asc", headers={"HX-Request": "true"})
    assert response.status_code == 200
    body = response.text
    first, second, third = (body.index(name) for name in ("a-first.mp3", "b-second.mp3", "c-third.mp3"))
    assert first < second < third


@pytest.mark.asyncio
async def test_audit_log_unwhitelisted_sort_degrades_to_default_instead_of_422(client: AsyncClient, session: AsyncSession) -> None:
    """Contract rule 3: an unrecognised sort key never 422s the render, it just uses the default."""
    await create_test_execution_log(session)
    response = await client.get("/audit/?sort=proposal_id&order=sideways", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "audit-table-container" in response.text


@pytest.mark.asyncio
async def test_audit_log_headers_announce_sort_state_via_aria_sort(client: AsyncClient, session: AsyncSession) -> None:
    """Contract rule 5: the active column's header carries the ARIA state, inactive ones say 'none'."""
    await create_test_execution_log(session)
    response = await client.get("/audit/?sort=status&order=asc", headers={"HX-Request": "true"})
    assert response.status_code == 200
    body = response.text
    assert 'aria-sort="ascending"' in body
    assert 'aria-sort="none"' in body
    # "Error" is deliberately NOT wired into AUDIT_SORT (sparse free-text column) and stays plain.
    assert '<th scope="col" class="table-th px-4 py-3">Error</th>' in body


@pytest.mark.asyncio
async def test_audit_log_sort_click_preserves_the_active_filter_tab(client: AsyncClient, session: AsyncSession) -> None:
    """A sort header's own hx-get carries the active ``status`` filter forward (contract rule 4)."""
    await create_test_execution_log(session, status=ExecutionStatus.FAILED, error_message="boom")
    response = await client.get("/audit/?status=failed", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "status=failed" in response.text
    assert 'hx-get="/audit/?status=failed&amp;page_size=50&amp;sort=status&amp;order=asc"' in response.text


@pytest.mark.asyncio
async def test_audit_log_filter_tab_click_preserves_the_active_sort(client: AsyncClient, session: AsyncSession) -> None:
    """The inverse (contract rule 4): switching filter tabs must not silently drop the active sort."""
    await create_test_execution_log(session, status=ExecutionStatus.FAILED, error_message="boom")
    response = await client.get("/audit/?status=failed&sort=operation&order=desc", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert 'hx-get="/audit/?status=all&amp;sort=operation&amp;order=desc"' in response.text


@pytest.mark.asyncio
async def test_audit_log_pager_preserves_the_active_sort(client: AsyncClient, session: AsyncSession) -> None:
    """The pager (contract rule 4, easy-to-forget direction): Prev/Next must carry the sort forward."""
    for i in range(MIN_PAGE_SIZE + 1):
        await create_test_execution_log(session, source_path=f"/music/{i}.mp3")

    response = await client.get(f"/audit/?page_size={MIN_PAGE_SIZE}&sort=operation&order=asc", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "sort=operation&amp;order=asc" in response.text


@pytest.mark.asyncio
async def test_audit_log_history_restore_of_a_sorted_url_also_redirects(client: AsyncClient, session: AsyncSession) -> None:
    """response_shape.py rule 2: a history restore redirects even when the URL is SORTED, and the
    sort/order pair rides the redirect's query string alongside the filter.

    Guards the exact composition this bead was assigned: sorting must not reopen the phaze-qi9j
    defect for a URL that also carries ``sort``/``order`` -- updated for phaze-uvmcr.3's redirect.
    """
    await create_test_execution_log(session, status=ExecutionStatus.FAILED, error_message="Hash mismatch")
    response = await client.get(
        "/audit/?status=failed&sort=status&order=desc",
        headers={"HX-Request": "true", "HX-History-Restore-Request": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 301
    assert response.headers["location"] == "/s/audit?status=failed&sort=status&order=desc"


# EXEC_AGENTS_SORT composes column_sort.py's whitelist/resolve/aria-sort machinery; the generic
# resolution mechanics (unwhitelisted -> default, equality-only matching, aria-sort tokens, url
# encoding) are already covered exhaustively by tests/shared/routers/test_column_sort.py against the
# shared SortContract/SortState classes themselves. These tests cover what is SPECIFIC to this
# table's composition: the actual server-side reorder (Python, not SQL -- there is no backing
# SELECT), the persist-for-future-SSE-ticks behavior, and that an unwhitelisted sort key never
# reaches anything but the default column.


@pytest.mark.asyncio
async def test_start_execution_agents_table_default_sort_is_name_ascending(client: AsyncClient, session: AsyncSession) -> None:
    """POST /execution/start's first render sorts by the contract's default (Agent, ascending)."""
    await create_approved_proposal_for_agent(session, agent_id="zeta-agent", agent_name="Zeta Agent", proposed_filename="z.mp3")
    await create_approved_proposal_for_agent(session, agent_id="alpha-agent", agent_name="Alpha Agent", proposed_filename="a.mp3")

    mock_task_router = AsyncMock()
    mock_redis = AsyncMock()
    # Non-empty `groups` (two approved proposals seeded above) drives start_execution into the
    # `redis.pipeline(transaction=True)` branch, which is used as an async context manager -- a
    # bare AsyncMock().pipeline(...) returns a coroutine, not a context manager, so it needs its
    # own mock: an async context manager whose queuing methods (hset/expire) are synchronous, as
    # the real redis-py pipeline API is -- only `.execute()` is awaited.
    mock_pipe = MagicMock()
    mock_pipe.hset = MagicMock()
    mock_pipe.expire = MagicMock()
    mock_pipe.execute = AsyncMock()
    mock_pipe.__aenter__ = AsyncMock(return_value=mock_pipe)
    mock_pipe.__aexit__ = AsyncMock(return_value=None)
    mock_redis.pipeline = MagicMock(return_value=mock_pipe)
    client._transport.app.state.task_router = mock_task_router  # type: ignore[union-attr]
    client._transport.app.state.redis = mock_redis  # type: ignore[union-attr]

    # phaze-j7u8: the sentinel claim runs a registered Lua script. Patch the ACCESSOR rather than
    # letting ``AsyncMock.register_script`` return a coroutine -- the accessor memoizes its result
    # in a module global, so a bogus script object registered here would be reused by every later
    # test in the session (including the ones driving a REAL Redis).
    claim = AsyncMock(return_value=1)
    with patch("phaze.routers.execution._get_claim_dispatch_script", MagicMock(return_value=claim)):
        response = await post_execute_start(client, session)
    assert response.status_code == 200
    body = response.text
    assert body.index("Alpha Agent") < body.index("Zeta Agent"), "default sort is name ascending"
    assert 'aria-sort="ascending"' in body, "the default-active Agent header announces its own state"


@pytest.mark.asyncio
async def test_start_execution_releases_read_txn_before_enqueue_loop(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-266lc: the reader session is committed before the per-(agent, chunk) enqueue loop.

    Nothing on the request session is read after the ``agent_names`` query, so the reads that
    autobegan a transaction (``detect_collisions`` / grouped-proposals / ``agent_names``) must be
    committed BEFORE ``task_router.enqueue_for_agent`` -- otherwise the connection sits idle-in-
    transaction across the whole enqueue loop, which "spans many suspension points and real wall
    time on a large approved set" (the code's own comment). Spy on both calls and assert a commit
    is recorded strictly before the first enqueue.
    """
    from sqlalchemy.ext.asyncio import AsyncSession as _AsyncSession

    await create_approved_proposal_for_agent(session, agent_id="alpha-agent", agent_name="Alpha Agent", proposed_filename="a.mp3")

    order: list[str] = []
    real_commit = _AsyncSession.commit

    async def _spy_commit(self: _AsyncSession) -> None:
        await real_commit(self)
        order.append("commit")

    async def _enqueue_recording(*_args: object, **_kwargs: object) -> None:
        order.append("enqueue")

    mock_task_router = AsyncMock()
    mock_task_router.enqueue_for_agent = AsyncMock(side_effect=_enqueue_recording)
    mock_redis = AsyncMock()
    mock_pipe = MagicMock()
    mock_pipe.hset = MagicMock()
    mock_pipe.expire = MagicMock()
    mock_pipe.execute = AsyncMock()
    mock_pipe.__aenter__ = AsyncMock(return_value=mock_pipe)
    mock_pipe.__aexit__ = AsyncMock(return_value=None)
    mock_redis.pipeline = MagicMock(return_value=mock_pipe)
    client._transport.app.state.task_router = mock_task_router  # type: ignore[union-attr]
    client._transport.app.state.redis = mock_redis  # type: ignore[union-attr]

    claim = AsyncMock(return_value=1)
    with (
        patch.object(_AsyncSession, "commit", _spy_commit),
        patch("phaze.routers.execution._get_claim_dispatch_script", MagicMock(return_value=claim)),
    ):
        response = await post_execute_start(client, session)
    assert response.status_code == 200, response.text
    assert "enqueue" in order
    assert "commit" in order
    enqueue_index = order.index("enqueue")
    assert "commit" in order[:enqueue_index], f"expected a commit before the first enqueue, got order={order}"


@pytest.mark.asyncio
async def test_agents_table_sort_reorders_by_completed_descending(client: AsyncClient) -> None:
    """GET /execution/agents-table?sort=completed&order=desc reorders the WHOLE rollup server-side."""
    batch_id = str(uuid.uuid4())
    dispatch_summary = [
        {"agent_id": "a1", "name": "Agent One", "total": 10},
        {"agent_id": "a2", "name": "Agent Two", "total": 20},
    ]
    mock_redis = MagicMock()
    mock_redis.hgetall = AsyncMock(
        return_value={
            "dispatch_summary": json.dumps(dispatch_summary),
            "agent:a1:completed": "3",
            "agent:a1:failed": "0",
            "agent:a1:total": "10",
            "agent:a2:completed": "15",
            "agent:a2:failed": "0",
            "agent:a2:total": "20",
        },
    )
    client._transport.app.state.redis = mock_redis  # type: ignore[union-attr]

    # phaze-pyv3: the sort persist now runs through an EXISTS-guarded Lua script (never a bare HSET
    # that could resurrect a reaped key TTL-less). Patch the script accessor so we can assert the
    # persist call carries the resolved sort + this batch key.
    persist_mock = AsyncMock()
    with patch("phaze.routers.execution._get_persist_sort_script", return_value=persist_mock):
        response = await client.get(f"/execution/agents-table?batch_id={batch_id}&sort=completed&order=desc")
    assert response.status_code == 200
    body = response.text
    assert body.index("Agent Two") < body.index("Agent One"), "Agent Two (completed=15) sorts before Agent One (completed=3)"
    assert 'aria-sort="descending"' in body

    # Persisted so the NEXT SSE tick (which re-resolves from this same hash) keeps honouring the
    # click instead of reverting to the default order within ~1s -- atomically, only if the key lives.
    persist_mock.assert_awaited_once_with(keys=[f"exec:{batch_id}"], args=["completed", "desc"], client=mock_redis)


@pytest.mark.asyncio
async def test_agents_table_sort_unwhitelisted_key_degrades_to_default_not_422(client: AsyncClient) -> None:
    """An unwhitelisted ``sort`` value can never reach a column -- it degrades, it does not 422 or 500.

    Regression per column_sort.py rule 7: asserting the STATUS alone would pass against an
    implementation that happily reached an arbitrary attribute via ``getattr``/``__class__``-style
    lookup. This asserts the actual row ORDER stayed at the contract's default too.
    """
    batch_id = str(uuid.uuid4())
    dispatch_summary = [
        {"agent_id": "a1", "name": "Agent One", "total": 10},
        {"agent_id": "a2", "name": "Agent Two", "total": 20},
    ]
    mock_redis = MagicMock()
    mock_redis.hgetall = AsyncMock(
        return_value={
            "dispatch_summary": json.dumps(dispatch_summary),
            "agent:a1:completed": "3",
            "agent:a1:failed": "0",
            "agent:a1:total": "10",
            "agent:a2:completed": "15",
            "agent:a2:failed": "0",
            "agent:a2:total": "20",
        },
    )
    client._transport.app.state.redis = mock_redis  # type: ignore[union-attr]

    persist_mock = AsyncMock()
    with patch("phaze.routers.execution._get_persist_sort_script", return_value=persist_mock):
        response = await client.get(f"/execution/agents-table?batch_id={batch_id}&sort=__class__.__mro__")
    assert response.status_code == 200
    body = response.text
    assert body.index("Agent One") < body.index("Agent Two"), "unwhitelisted sort degrades to the default (name asc)"
    # The RESOLVED (degraded-to-default) value is what is persisted, never the raw wire value.
    persist_mock.assert_awaited_once_with(keys=[f"exec:{batch_id}"], args=["name", "asc"], client=mock_redis)


@pytest.mark.asyncio
async def test_agents_table_sort_unknown_batch_renders_empty_state(client: AsyncClient) -> None:
    """A batch with no (or already-reaped) Redis hash renders the same empty state, not a 404/500."""
    mock_redis = MagicMock()
    mock_redis.hgetall = AsyncMock(return_value={})
    client._transport.app.state.redis = mock_redis  # type: ignore[union-attr]

    persist_mock = AsyncMock()
    with patch("phaze.routers.execution._get_persist_sort_script", return_value=persist_mock):
        response = await client.get(f"/execution/agents-table?batch_id={uuid.uuid4()}&sort=total")
    assert response.status_code == 200
    assert "No active sub-jobs." in response.text
    # phaze-pyv3: an already-reaped batch (empty hgetall) must NOT be written at all -- no
    # resurrection of a TTL-less key.
    persist_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_sse_progress_agents_table_honors_persisted_sort(client: AsyncClient) -> None:
    """The SSE ``agents_table`` event re-resolves sort from the SAME hash every tick.

    A header click (the previous test) persists ``agents_sort``/``agents_order`` onto the batch's
    hash; this asserts the long-lived SSE generator -- which never sees that HTTP request -- still
    honours it on its own next read, and that the header's aria-sort/caret state travels with it
    (not just the row order).
    """
    batch_id = str(uuid.uuid4())
    dispatch_summary = [
        {"agent_id": "a1", "name": "Agent One", "total": 10},
        {"agent_id": "a2", "name": "Agent Two", "total": 20},
    ]
    mock_redis = MagicMock()
    mock_redis.hgetall = AsyncMock(
        return_value={
            "total": "30",
            "completed": "18",
            "failed": "0",
            "status": "complete",
            "subjobs_expected": "1",
            "dispatch_summary": json.dumps(dispatch_summary),
            "agents_sort": "total",
            "agents_order": "desc",
            "agent:a1:completed": "3",
            "agent:a1:failed": "0",
            "agent:a1:total": "10",
            "agent:a2:completed": "15",
            "agent:a2:failed": "0",
            "agent:a2:total": "20",
        },
    )
    client._transport.app.state.redis = mock_redis  # type: ignore[union-attr]

    response = await client.get(f"/execution/progress/{batch_id}")
    assert response.status_code == 200
    body = response.text
    assert body.index("Agent Two") < body.index("Agent One"), "total=20 sorts before total=10, descending"
    assert 'aria-sort="descending"' in body


# phaze-0sv3: audit SHA256-Verified column renders for real ("move") rows.
#
# ``operation`` is only ever written as "move" (tasks/execution.py). The prior
# template gated the tick/cross on ``operation in {"verify", "copy"}``, so every
# production row fell to the grey "Not applicable" dash and the verification
# result the DB carries was never shown. These tests drive the real operation
# value + terminal status and assert the check / cross now render.


@pytest.mark.asyncio
async def test_audit_sha256_verified_check_shown_for_completed_move(client: AsyncClient, session: AsyncSession) -> None:
    """A completed 'move' row with sha256_verified=True renders the green check (phaze-0sv3)."""
    await create_test_execution_log(
        session,
        operation="move",
        status=ExecutionStatus.COMPLETED,
        sha256_verified=True,
        source_path="/music/verified.mp3",
    )
    response = await client.get("/audit/", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert 'aria-label="SHA256 verified"' in response.text
    assert 'aria-label="Not applicable"' not in response.text


@pytest.mark.asyncio
async def test_audit_sha256_cross_shown_for_completed_move_unverified(client: AsyncClient, session: AsyncSession) -> None:
    """A completed 'move' row with sha256_verified=False renders the red cross (phaze-0sv3)."""
    await create_test_execution_log(
        session,
        operation="move",
        status=ExecutionStatus.COMPLETED,
        sha256_verified=False,
        source_path="/music/unverified.mp3",
    )
    response = await client.get("/audit/", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert 'aria-label="SHA256 not verified"' in response.text
    assert 'aria-label="Not applicable"' not in response.text


@pytest.mark.asyncio
async def test_audit_sha256_not_applicable_for_in_progress_move(client: AsyncClient, session: AsyncSession) -> None:
    """A non-terminal 'move' row keeps the "—" placeholder -- verification has not run yet (phaze-0sv3)."""
    await create_test_execution_log(
        session,
        operation="move",
        status=ExecutionStatus.IN_PROGRESS,
        sha256_verified=False,
        source_path="/music/inflight.mp3",
    )
    response = await client.get("/audit/", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert 'aria-label="Not applicable"' in response.text
    assert 'aria-label="SHA256 verified"' not in response.text


# phaze-37i1.3: per-entry audit-log detail (the expanded-row drill-down).
#
# "An audit log that lists events you cannot inspect has not solved the operator's problem"
# (phaze-37i1 epic text) -- these tests pin that GET /audit/{id}/detail renders which file,
# which proposal it executed, when, outcome, and -- for a failure -- the ACTUAL error text,
# not a generic label. All fixture paths/hashes below are synthetic (test-fixture data only,
# per docs/spikes/phaze-37i1.1-audit-log-diagnosis.md -- the real execution_log table is
# empty until the propose stage runs).


@pytest.mark.asyncio
async def test_audit_row_renders_a_details_trigger(client: AsyncClient, session: AsyncSession) -> None:
    """Every audit row carries a keyboard-reachable Details trigger for its own entry."""
    log_entry = await create_test_execution_log(session, source_path="/music/old-name.mp3")
    response = await client.get("/audit/", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert f'id="audit-details-trigger-{log_entry.id}"' in response.text
    assert f'hx-get="/audit/{log_entry.id}/detail"' in response.text
    assert f'hx-target="#audit-detail-{log_entry.id}"' in response.text
    # A plain <button> is Tab + Enter/Space operable with no extra wiring.
    assert "<button" in response.text


@pytest.mark.asyncio
async def test_audit_detail_shows_file_proposal_and_operation(client: AsyncClient, session: AsyncSession) -> None:
    """GET /audit/{id}/detail shows which file, which proposal, and the move's from/to paths."""
    log_entry = await create_test_execution_log(
        session,
        operation="move",
        source_path="/music/old-name.mp3",
        destination_path="/music/Artist - Event - Title (2024).mp3",
        status=ExecutionStatus.COMPLETED,
    )
    response = await client.get(f"/audit/{log_entry.id}/detail")
    assert response.status_code == 200
    body = response.text
    assert "test.mp3" in body  # original_filename from create_test_execution_log
    assert "/music/old-name.mp3" in body
    assert "/music/Artist - Event - Title (2024).mp3" in body
    assert "new.mp3" in body  # proposed_filename from create_test_execution_log
    assert "Completed" in body


@pytest.mark.asyncio
async def test_audit_detail_failure_surfaces_actual_error_text(client: AsyncClient, session: AsyncSession) -> None:
    """A failed entry's detail shows its REAL error message, not a generic label (phaze-37i1 epic)."""
    log_entry = await create_test_execution_log(
        session,
        status=ExecutionStatus.FAILED,
        error_message="OSError: Errno 28 No space left on device: /music/dest.mp3",
    )
    response = await client.get(f"/audit/{log_entry.id}/detail")
    assert response.status_code == 200
    assert "OSError: Errno 28 No space left on device: /music/dest.mp3" in response.text
    assert 'role="alert"' in response.text


@pytest.mark.asyncio
async def test_audit_detail_success_entry_has_no_error_alert(client: AsyncClient, session: AsyncSession) -> None:
    """A completed entry's detail carries no error section at all -- not even an empty one."""
    log_entry = await create_test_execution_log(session, status=ExecutionStatus.COMPLETED)
    response = await client.get(f"/audit/{log_entry.id}/detail")
    assert response.status_code == 200
    assert 'role="alert"' not in response.text


@pytest.mark.asyncio
async def test_audit_detail_unknown_id_is_404(client: AsyncClient, session: AsyncSession) -> None:
    """A detail request for a nonexistent audit-log id 404s rather than 500ing."""
    response = await client.get(f"/audit/{uuid.uuid4()}/detail")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_audit_detail_reveals_hidden_row_and_flips_aria_expanded(client: AsyncClient, session: AsyncSession) -> None:
    """The detail fragment's reveal script un-hides the host row and marks the trigger expanded."""
    log_entry = await create_test_execution_log(session)
    response = await client.get(f"/audit/{log_entry.id}/detail")
    assert response.status_code == 200
    body = response.text
    assert f"document.getElementById('audit-detail-{log_entry.id}')" in body
    assert "classList.remove('hidden')" in body
    assert "setAttribute('aria-expanded', 'true')" in body


@pytest.mark.asyncio
async def test_audit_detail_confidence_and_reasoning_shown(client: AsyncClient, session: AsyncSession) -> None:
    """The executed proposal's confidence and AI reasoning render in the detail panel."""
    log_entry = await create_test_execution_log(session)
    response = await client.get(f"/audit/{log_entry.id}/detail")
    assert response.status_code == 200
    body = response.text
    assert "90%" in body  # confidence=0.9 from create_test_execution_log
    assert "Test" in body  # reason="Test" from create_test_execution_log


# --- phaze-sms59: ordered tabs, honest status labels, full paths and zone-labelled times -------------------------------


@pytest.mark.asyncio
async def test_audit_tabs_run_queued_running_completed_failed(client: AsyncClient, session: AsyncSession) -> None:
    """Acceptance 3: the strip reads All, then the lifecycle in order, with failed last."""
    await create_test_execution_log(session)
    html = _tabs((await client.get("/audit/", headers={"HX-Request": "true"})).text)
    order = [html.index(f"{label} (") for label in ("All", "Queued", "Running", "Completed", "Failed")]
    assert order == sorted(order)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "label"),
    [("pending", "Queued"), ("in_progress", "Running"), ("completed", "Completed"), ("failed", "Failed")],
)
async def test_audit_row_names_each_known_status(client: AsyncClient, session: AsyncSession, status: str, label: str) -> None:
    await create_test_execution_log(session, status=status)
    html = (await client.get("/audit/", headers={"HX-Request": "true"})).text
    assert f'aria-label="Status: {label}"' in html
    assert "in flight" not in html.lower()
    assert "Unknown (" not in html


@pytest.mark.asyncio
async def test_audit_unknown_status_is_labelled_unknown_and_escaped(client: AsyncClient, session: AsyncSession) -> None:
    """Acceptance 4: a status outside the set is never shown as running; its value is escaped, not interpreted."""
    await create_test_execution_log(session, status="<b>x</b>")
    html = (await client.get("/audit/", headers={"HX-Request": "true"})).text
    assert "Unknown (&lt;b&gt;x&lt;/b&gt;)" in html
    assert "<b>x</b>" not in html
    assert 'aria-label="Status: Running"' not in html


@pytest.mark.asyncio
async def test_audit_row_shows_both_paths_in_full_and_a_labelled_utc_time(client: AsyncClient, session: AsyncSession) -> None:
    """Acceptance 1 and 2 (server half): no truncation, and a no-script reader gets UTC, labelled, in a <time>."""
    long_name = "a" * 180 + ".mp3"
    await create_test_execution_log(session, source_path=f"/music/old/{long_name}", destination_path=f"/music/new/{long_name}")
    html = (await client.get("/audit/", headers={"HX-Request": "true"})).text
    assert f"/music/old/{long_name}" in html and f"/music/new/{long_name}" in html
    assert "truncate" not in html
    assert re.search(
        r'<time datetime="\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ" data-local-time data-utc-line>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC</time>', html
    )


def test_utc_filters_convert_aware_naive_and_missing_values() -> None:
    from datetime import timedelta, timezone

    from phaze.web.template_globals import utc_iso, utc_text

    aware = datetime(2026, 12, 26, 23, 30, 5, tzinfo=timezone(timedelta(hours=-5)))
    assert utc_text(aware) == "2026-12-27 04:30:05 UTC"
    assert utc_iso(aware) == "2026-12-27T04:30:05Z"
    assert utc_text(datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02 03:04:05 UTC"
    assert utc_text(None) == "—" and utc_iso(None) == ""
