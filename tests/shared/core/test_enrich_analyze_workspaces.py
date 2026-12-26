"""Behavioral tests for the v7.0 Enrich + Analyze workspaces (Phase 58, WORK-01..05 + R-5).

This is the single Phase-58 test file (Wave 0, task 58-01-00 / 58-VALIDATION.md). It defines
the full Phase-58 test surface up front:

* The two **foundation** tests are FILLED here:
    - ``test_stage_fragment_is_bare``   -> R-5    (fragment correctness; mirrors
      ``test_shell_routes.py::test_stage_fragment_is_bare``)
    - ``test_single_poll_discipline``   -> WORK-05 / R-2 / R-3 (one chrome poll +
      ``visibilitychange`` shed; no second loop in any workspace fragment). This test FAILS
      until Plan 58-01 Task 1 wires the chrome poll into ``shell/shell.html`` -- that is the
      expected RED state at task 58-01-00.

* The four **workspace** tests are ``xfail`` stubs that COLLECT cleanly now and are converted
  to real assertions by their owning task (see 58-VALIDATION.md Per-Task Verification Map):
    - ``test_discover_workspace``                 -> WORK-01 (Plan 58-02, task 58-02-03)
    - ``test_metadata_trigger_all_wired``         -> WORK-02 (Plan 58-03, task 58-03-02)
    - ``test_lane_cards_states``                  -> WORK-03 (Plan 58-04, task 58-04-02)
    - ``test_analyze_file_table_lane_and_windows``-> WORK-04 (Plan 58-04, task 58-04-03)

The module-level ``_seed_*`` helpers below are test fixtures (ORM inserts only -- never a
backend change). Plans 58-02..04 use them to seed the analyze-stage rows (incl. partial-window
in-flight rows for the WORK-04 mid-flight assertion) and the cloud_job lane/admission states.
"""

from __future__ import annotations

from datetime import UTC, datetime
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING
import uuid

import pytest

from phaze.models.analysis import AnalysisResult
from phaze.models.cloud_job import CloudJob, CloudJobStatus, CloudPhase
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.routers.shell.stage_maps import STAGE_PARTIALS, UTILITY_PANES
from tests.shared.routers.pipeline._shared import _publish_analysis_attention


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


# The four redesigned workspace stages whose HX fragments must ride the ONE chrome poll
# (no per-fragment ``hx-trigger="every"`` / ``setInterval``).
_WORKSPACE_STAGES = ["discover", "metadata", "analyze"]


# Module-level async seed helpers (test fixtures -- ORM inserts only, no backend change).
# Plans 58-02..04 build their workspace assertions on these. They live here (not conftest)
# because they are Phase-58-specific shapes; ``conftest.py`` already seeds the legacy agent
# so a bare FileRecord satisfies its NOT NULL + FK ``agent_id`` default.


async def _seed_file(
    session: AsyncSession,
    *,
    original_filename: str = "set.mp3",
    file_type: str = "mp3",
    file_size: int = 1024,
) -> FileRecord:
    """Insert one FileRecord (legacy-agent default) and return it.

    The parent row every ``_seed_analysis`` / ``_seed_cloud_job`` FK points at.
    """
    file_id = uuid.uuid4()
    record = FileRecord(
        agent_id="test-fileserver",
        id=file_id,
        sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,  # 64 hex chars
        original_path=f"/test/music/{original_filename}",
        original_filename=original_filename,
        current_path=f"/test/music/{original_filename}",
        file_type=file_type,
        file_size=file_size,
    )
    session.add(record)
    await session.commit()
    await session.refresh(record)
    return record


async def _seed_analysis(
    session: AsyncSession,
    file_id: uuid.UUID,
    fine_done: int | None,
    fine_total: int | None,
    *,
    completed: bool = False,
) -> AnalysisResult:
    """Insert the 1:1 ``analysis`` aggregate row for ``file_id``.

    ``fine_done < fine_total`` models an in-flight file (the 57.1 PR #184 mid-flight
    ``fine_windows_analyzed/total`` signal); ``fine_done == fine_total`` models a completed
    file's full window coverage (WORK-04). Phase 90 (PR-A): the workspace's ``completed`` flag now
    DERIVES from ``analysis_completed_at`` (``done_clause(ANALYZE)``), not ``files.state == ANALYZED`` --
    so pass ``completed=True`` to stamp the completion timestamp on a done row.
    """
    result = AnalysisResult(
        file_id=file_id,
        fine_windows_analyzed=fine_done,
        fine_windows_total=fine_total,
        analysis_completed_at=datetime.now(UTC) if completed else None,
    )
    session.add(result)
    await session.commit()
    await session.refresh(result)
    return result


async def _seed_cloud_job(
    session: AsyncSession,
    file_id: uuid.UUID,
    cloud_phase: str | None,
    *,
    status: str = CloudJobStatus.RUNNING,
    inadmissible: bool = False,
    backend_id: str | None = None,
) -> CloudJob:
    """Insert the per-file ``cloud_job`` sidecar for ``file_id``.

    ``cloud_phase`` drives the k8s admission-state surfaces (WORK-03). ``inadmissible`` flags the
    Kueue fault path (the ``role="alert"`` banner). ``backend_id`` (COMPUTE-03) is the registry
    cluster id stamped at dispatch; NULL models an unattributed cloud row (no cluster stamped yet).
    """
    job = CloudJob(
        file_id=file_id,
        s3_key=f"staging/{file_id}",
        status=status,
        cloud_phase=cloud_phase,
        inadmissible=inadmissible,
        backend_id=backend_id,
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


# Foundation tests (FILLED in task 58-01-00).


@pytest.mark.asyncio
async def test_stage_fragment_is_bare(client: AsyncClient) -> None:
    """R-5 -- an HX ``/s/<stage>`` response is a bare fragment (no document wrapper/head).

    Mirrors ``test_shell_routes.py::test_stage_fragment_is_bare``: a swapped workspace
    fragment NEVER carries ``<html>``/``<head>`` (no duplicate landmarks/skip-links). The
    chrome -- including the single poll element -- persists across swaps, so the dead-template
    AST guard stays green and the fragment never re-injects the poll.
    """
    hx = await client.get("/s/discover", headers={"HX-Request": "true"})
    assert hx.status_code == 200
    assert "<html" not in hx.text
    assert "<head" not in hx.text


@pytest.mark.asyncio
async def test_single_poll_discipline(client: AsyncClient) -> None:
    """WORK-05 / R-2 / R-3 -- exactly one chrome poll + ``visibilitychange`` shed; no 2nd loop.

    The full shell (``GET /``) fires the live refresh from persistent chrome: EXACTLY ONE
    ``hx-get="/pipeline/stats"`` element, and a ``visibilitychange`` listener that sheds
    polling while the tab is backgrounded. No swappable workspace fragment may carry its own
    ``hx-trigger="every"`` poll or a ``setInterval`` loop -- every workspace's live values ride
    the one chrome poll via ``hx-swap-oob`` against the existing ``stats_bar.html`` seeds.
    """
    shell = await client.get("/")
    assert shell.status_code == 200
    body = shell.text
    # Exactly one persistent poll element in chrome (R-2).
    assert body.count('hx-get="/pipeline/stats"') == 1, "shell must fire exactly one /pipeline/stats poll"
    # The foreground/background shed (R-3).
    assert "visibilitychange" in body, "shell must shed polling on visibilitychange"

    # No workspace fragment starts a second poll loop (R-2).
    for stage in _WORKSPACE_STAGES:
        frag = await client.get(f"/s/{stage}", headers={"HX-Request": "true"})
        assert frag.status_code == 200
        assert 'hx-trigger="every' not in frag.text, f"{stage} fragment must not start a second poll loop"
        assert "setInterval" not in frag.text, f"{stage} fragment must not use setInterval"


@pytest.mark.asyncio
async def test_shell_store_seeds_phase58_keys(client: AsyncClient) -> None:
    """WORK-01/03/05 -- the v7.0 shell's OWN Alpine store seeds the Phase-58 derived keys.

    The shell (``shell/shell.html``) carries a standalone ``Alpine.store('pipeline', {...})``
    independent of the legacy ``base.html`` store. Phase-58 x-text bindings (Discover
    ``notYetEnriched`` sub-count, A1 lane ``computeOnline`` capacity) must be seeded to int 0
    there too, or they render ``undefined`` on initial paint until the first ~5s poll. Guards
    the base.html/shell.html store-divergence defect (verification W-1).
    """
    shell = await client.get("/")
    assert shell.status_code == 200
    body = shell.text
    assert "notYetEnriched: 0" in body, "shell store must seed notYetEnriched to int 0 (no undefined flash)"
    assert "computeOnline: 0" in body, "shell store must seed computeOnline to int 0 (no undefined flash)"


@pytest.mark.asyncio
async def test_shell_sinks_legacy_oob_fragments(client: AsyncClient) -> None:
    """WORK-05 -- the shell carries a target for every OOB fragment the shared poll re-emits.

    ``stats_bar.html`` re-renders the Phase-44 ``#analysis-health-card`` out-of-band on every
    ``/pipeline/stats`` tick. The v7.0 shell has no Analysis Health surface (Phase 61 owns
    observability), but once 58-01 wired the shared poll the card arrives each tick; without a
    landing target htmx logs ``htmx:oobErrorNoTarget`` every 5s. The seed host provides a hidden
    sink so the single poll stays clean (found in 58-04 live UAT).
    """
    shell = await client.get("/")
    assert shell.status_code == 200
    assert 'id="analysis-health-card"' in shell.text, "shell must carry a sink for the legacy analysis-health-card OOB fragment"


@pytest.mark.asyncio
async def test_workspaces_sink_cloud_card_oob_fragments(client: AsyncClient) -> None:
    """WORK-05 -- every workspace has exactly one target for each cloud-state OOB card.

    The shared `/pipeline/stats` poll re-emits the six v6.0 cloud-state cards OOB every tick.
    Only the Analyze workspace renders their REAL targets; Discover/Metadata must
    carry a hidden sink for each or htmx logs `htmx:oobErrorNoTarget` 6x/poll (found in 58-04
    live UAT). Analyze must have EXACTLY ONE of each id (the real card) -- the sink is skipped
    there via `cloud_cards=true` so a duplicate id can't steal the live swap.
    """
    cloud_ids = [
        "admission-state-card",
        "inadmissible-card",
        "localqueue-card",
        "awaiting-cloud-card",
        "analyzing-cloud-card",
        "staged-pushing-card",
    ]
    for stage in ("discover", "metadata", "analyze"):
        frag = await client.get(f"/s/{stage}", headers={"HX-Request": "true"})
        assert frag.status_code == 200
        for cid in cloud_ids:
            count = frag.text.count(f'id="{cid}"')
            assert count == 1, f"{stage} fragment must have exactly one #{cid} target (found {count})"


@pytest.mark.asyncio
async def test_workspaces_sink_analyze_lanes_oob_grid(client: AsyncClient) -> None:
    """BEUI-01 -- every workspace has exactly one target for the #analyze-lanes N-lane grid OOB swap.

    The shared `/pipeline/stats` poll re-emits the BEUI-01 N-lane grid OOB every tick (stats_bar.html,
    `oob=True`). Its REAL host lives only in analyze_workspace.html; Discover/Metadata (and
    the first-run empty state) must carry a hidden sink or htmx logs `htmx:oobErrorNoTarget` every 5s
    (found in 71 live UAT -- the same class as the six cloud-state cards above). Analyze must have
    EXACTLY ONE (the real grid) -- the sink is skipped there via `cloud_cards=true` so a duplicate id
    can't steal the live swap. With no files seeded the analyze fragment is the empty-state guide, which
    still carries the sink; either way the count is exactly one.
    """
    for stage in ("discover", "metadata", "analyze"):
        frag = await client.get(f"/s/{stage}", headers={"HX-Request": "true"})
        assert frag.status_code == 200
        count = frag.text.count('id="analyze-lanes"')
        assert count == 1, f"{stage} fragment must have exactly one #analyze-lanes target (found {count})"


@pytest.mark.asyncio
async def test_workspaces_sink_scoped_analyze_active_oob_metric(client: AsyncClient) -> None:
    """Every workspace has one target for the live lane-working Active metric."""
    for stage in ("discover", "metadata", "analyze"):
        fragment = await client.get(f"/s/{stage}", headers={"HX-Request": "true"})
        assert fragment.status_code == 200
        assert fragment.text.count('id="analyze-active-total-card"') == 1


@pytest.mark.asyncio
async def test_analyze_workspace_hosts_the_real_analysis_health_card(client: AsyncClient, session: AsyncSession) -> None:
    """Regression (phaze-tyt3): the Analyze workspace mounts a VISIBLE #analysis-health-card host.

    Before the fix, EVERY stage (including Analyze) sank this OOB-emitted card into a `hidden
    aria-hidden` div, so the terminal analysis-failed count was invisible everywhere. With at
    least one file seeded (so Analyze renders the real workspace, not the empty-state guide),
    the card must render for real: not hidden, carrying its shared terminal-failure incident
    and watchdog subset detail exactly once, and the bulk Retry control gated on a
    non-zero failed count.
    """
    file = await _seed_file(session)
    await _seed_analysis(session, file.id, None, None, completed=False)
    failed = await _seed_file(session, original_filename="terminal.mp3")
    session.add(
        AnalysisResult(id=uuid.uuid4(), file_id=failed.id, failed_at=datetime.now(UTC), error_message="crashed: boom", analysis_completed_at=None)
    )
    await session.commit()
    await _publish_analysis_attention(session)

    frag = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert frag.status_code == 200
    body = frag.text

    assert body.count('id="analysis-health-card"') == 1, "exactly one Analysis Health card"
    card = body.split('id="analysis-health-card"')[1].split("</section>")[0]
    assert "Analysis Health" in body
    assert body.count('data-incident-id="analysis-failed"') == 1
    assert "1 file reached terminal failure" in card
    assert "stopped by the progress watchdog" not in card
    # The bulk retry control is gated on analysis_failed_count > 0 -- it must render for real here.
    assert 'hx-post="/pipeline/analysis-failed/retry"' in card
    assert "Retry failed" in card

    # And the card must NOT sit inside the hidden OOB-sink wrapper -- that wrapper is skipped
    # entirely on Analyze (cloud_cards=true), so nothing in the fragment carries this id hidden.
    hidden_wrapper_ids = []
    for chunk in body.split('<div class="hidden" aria-hidden="true">')[1:]:
        hidden_wrapper_ids.append(chunk.split("</div>")[0])
    assert not any("analysis-health-card" in chunk for chunk in hidden_wrapper_ids), (
        "the real card must not also be sunk into a hidden wrapper on Analyze"
    )


@pytest.mark.asyncio
async def test_analysis_health_card_hosts_the_backfill_to_cloud_trigger(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-7x0lf: 'Backfill to cloud' is re-homed onto the Analysis Health card.

    The Phase-62 cutover deleted dag_canvas.html, the ONLY host of POST /pipeline/backfill-cloud
    (trigger_backfill_cloud) -- and unlike every other dag_canvas trigger, it was never re-homed
    into any v7 workspace, leaving the timed-out-long-file cloud recovery path unreachable from
    any served page. This asserts the re-homed trigger exists beside the existing 'Retry failed'
    control (the fix hint's natural home), wired to the real endpoint with a confirming guard and
    its own sibling response sink -- never clobbering the Retry ack's sink.
    """
    file = await _seed_file(session)
    await _seed_analysis(session, file.id, None, None, completed=False)
    failed = await _seed_file(session, original_filename="terminal.mp3")
    session.add(AnalysisResult(id=uuid.uuid4(), file_id=failed.id, failed_at=datetime.now(UTC), error_message="boom", analysis_completed_at=None))
    await session.commit()

    frag = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert frag.status_code == 200
    body = frag.text
    card = body.split('id="analysis-health-card"')[1].split("</section>")[0]

    assert 'hx-post="/pipeline/backfill-cloud"' in card
    assert "Backfill to cloud" in card
    # A SIBLING sink, not the Retry control's own #retry-failed-result (so a click never clobbers
    # the other control's ack).
    assert 'id="backfill-response"' in card
    assert 'hx-target="#backfill-response"' in card
    assert "hx-confirm" in card


@pytest.mark.asyncio
async def test_other_workspaces_still_sink_the_analysis_health_card_hidden(client: AsyncClient) -> None:
    """Regression (phaze-tyt3): every OTHER stage still needs the hidden OOB sink.

    Only Analyze renders the real card; the other enrich-rail stages must still carry the
    hidden `#analysis-health-card` sink (gated the same way as the six cloud cards) or the
    shared 5s poll's OOB re-push logs `htmx:oobErrorNoTarget`.

    phaze-0jpe: `fingerprint` was dropped from this sweep with the stage itself -- `/s/fingerprint`
    now 404s, so asserting a sink on it would pin a route that no longer exists rather than the
    OOB-target invariant this test is guarding.
    """
    for stage in ("discover", "metadata"):
        frag = await client.get(f"/s/{stage}", headers={"HX-Request": "true"})
        assert frag.status_code == 200
        body = frag.text
        assert body.count('id="analysis-health-card"') == 1, f"{stage} fragment must have exactly one sink"
        # It must be the hidden sink, not a visible card: no "Analysis Health" heading text.
        assert "Analysis Health" not in body, f"{stage} must not render the real (visible) card"


# Workspace tests -- xfail stubs converted to real assertions by their owning plan/task.
# (names + reasons per 58-VALIDATION.md Per-Task Verification Map)


@pytest.mark.asyncio
async def test_discover_workspace(client: AsyncClient) -> None:
    """WORK-01 -- Discover workspace: recent-scans surface + not-yet-enriched sub-count + SCAN/RECOVER.

    The HX fragment composes the shared scaffold (one ``tabindex="-1"`` h1 focus target), the
    live sub-count bound to ``$store.pipeline`` (refreshed by the single chrome poll), the
    recent-scans surface (or the "No scans yet" empty state with no rows seeded), and the
    SCAN + RECOVER actions. It carries NO second poll loop (the reused recent-scans self-poll
    is stripped, A3/Pitfall 4) and pre-mounts the ``dag-seed-notYetEnriched`` OOB target so the
    derived sub-count seed has a landing spot.
    """
    resp = await client.get("/s/discover", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    body = resp.text

    # Scaffold focus target (exactly one h1 with tabindex=-1).
    assert body.count('tabindex="-1"') == 1
    # Recent-scans surface OR the locked empty-state copy (no scans seeded here -> empty state).
    assert "No scans yet" in body
    # Live sub-count present (the x-text frame binds discovered + notYetEnriched).
    assert "not yet enriched" in body
    # SCAN + RECOVER actions, wired to the existing endpoints (no new backend).
    assert "SCAN" in body
    assert "RECOVER" in body
    assert "/pipeline/scans" in body
    assert "/pipeline/recover" in body
    assert body.index("SCAN FILES") < body.index("EXCEPTIONAL RECOVERY") < body.index("Recent Scans")
    assert "scanOpen" not in body
    assert "Recovery is gated while agent jobs are active" in body
    assert 'role="status"' in body
    assert "Refreshing history" in body
    # R-4: RECOVER carries a confirm + a busy-disable gate.
    assert "hx-confirm" in body
    assert ":disabled" in body
    # WORK-05 / Pitfall 4: no second poll loop (the reused recent-scans self-poll is stripped).
    assert 'hx-trigger="every' not in body
    assert "setInterval" not in body
    # T-58-SEED: the derived sub-count seed has a pre-mounted OOB landing target.
    assert "dag-seed-notYetEnriched" in body


@pytest.mark.asyncio
async def test_metadata_trigger_all_wired(client: AsyncClient) -> None:
    """WORK-02 / D-01 / D-02 -- the Metadata ALL button posts to the EXISTING endpoint.

    The enrich workspace carries a single ALL-only bulk trigger wired VERBATIM to its existing
    endpoint (D-01: ``POST /pipeline/extract-metadata``) with the R-4 guard (hx-confirm + a
    ``:disabled`` busy-gate). D-02: there is NO ``EXTRACT SELECTED`` button and NO per-row
    checkbox/selection state anywhere. WORK-05: the fragment starts no second poll loop -- live
    values ride the single chrome poll. (phaze-0jpe: the sibling Fingerprint workspace this test
    also covered is gone with the feature.)
    """
    # --- Metadata workspace (D-01 verbatim endpoint + R-4 guard) ---
    md = await client.get("/s/metadata", headers={"HX-Request": "true"})
    assert md.status_code == 200
    md_body = md.text
    # Scaffold focus target (exactly one h1 with tabindex=-1).
    assert md_body.count('tabindex="-1"') == 1
    # EXTRACT ALL wired VERBATIM to the existing endpoint (D-01).
    assert 'hx-post="/pipeline/extract-metadata"' in md_body
    assert "EXTRACT ALL" in md_body
    # Trigger-response landing target present.
    assert 'id="metadata-trigger-response"' in md_body
    # R-4 bulk-enqueue guard: confirm + busy-disable on metadataBusy.
    assert "hx-confirm" in md_body
    assert "$store.pipeline.metadataBusy" in md_body
    # D-02: NO EXTRACT SELECTED, NO row-selection / checkbox state.
    assert "EXTRACT SELECTED" not in md_body
    assert 'type="checkbox"' not in md_body
    # WORK-05 / R-2: no second poll loop.
    assert 'hx-trigger="every' not in md_body
    assert "setInterval" not in md_body
    assert "automated extraction" in md_body
    assert "manual stage" not in md_body
    for state in ("Eligible", "Extraction queued", "Extraction active", "Extraction processed", "Failed", "idle"):
        assert state in md_body
    assert "Files updated · 24h" in md_body
    assert "Latest successful write" in md_body
    assert "Eligible files are the ones Extract All would pick up now" in md_body
    assert "it may not have started reading the file yet" in md_body


@pytest.mark.asyncio
async def test_metadata_idle_context_keeps_recent_throughput_visible(client: AsyncClient, session: AsyncSession) -> None:
    """A drained queue still communicates when work last completed and recent throughput."""
    record = await _seed_file(session, original_filename="recent.mp3")
    session.add(FileMetadata(file_id=record.id, failed_at=None, updated_at=datetime.now(UTC)))
    await session.commit()

    response = await client.get("/s/metadata", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert "Unique files with a successful metadata write" in response.text
    assert "retries count" not in response.text
    assert "When phaze last read and stored a file&#39;s tags" in response.text
    assert 'id="metadata-24h-value">1</span>' in response.text


@pytest.mark.asyncio
async def test_analyze_run_trigger_wired(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-pix6g -- RUN ANALYSIS is re-homed to the analyze workspace, wired to POST /pipeline/analyze.

    The Phase-62 cutover deleted dag_canvas.html, the ONLY host of POST /pipeline/analyze
    (trigger_analysis_ui) -- every other dag_canvas trigger was re-homed into its v7 workspace
    (EXTRACT ALL / GENERATE ALL / RECOVER / EXECUTE APPROVED) but analyze never was, leaving
    DISCOVERED files with no way into the pipeline. This asserts the re-homed trigger exists with
    the same R-4 bulk-enqueue guard shape (hx-confirm + hx-disabled-elt + a seeded busy-gate) and a
    sibling response sink, matching metadata/propose/apply -- and that it starts no second poll.

    A file must be seeded: with a zero-file corpus, shell._render_stage swaps `stage_partial` to
    the RECORD-04 first-run empty-state guide instead of analyze_workspace.html, which would make
    this test pass or fail on the WRONG template.
    """
    await _seed_file(session)
    az = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert az.status_code == 200
    az_body = az.text
    # RUN ANALYSIS wired VERBATIM to the existing endpoint (byte-for-byte the phaze-vvmh shape).
    assert 'hx-post="/pipeline/analyze"' in az_body
    assert "RUN ANALYSIS" in az_body
    # Trigger-response landing target present, a SIBLING of the trigger (phaze-thd6 shape).
    assert 'id="analyze-trigger-response"' in az_body
    # Orphan recovery is reachable on Analyze with its own sink and an explained global busy guard.
    assert 'hx-post="/pipeline/recover" hx-target="#analyze-recover-response"' in az_body
    assert 'id="analyze-recover-response"' in az_body
    assert 'aria-describedby="analyze-recover-gate-copy"' in az_body
    assert "Recovery is gated while agent jobs are active" in az_body
    # R-4 bulk-enqueue guard: confirm + hx-disabled-elt + busy-disable on the SEEDED analyzeBusy key.
    assert "hx-confirm" in az_body
    assert 'hx-disabled-elt="this"' in az_body
    assert "$store.pipeline.analyzeBusy" in az_body
    # WORK-05 / R-2: no second poll loop.
    assert 'hx-trigger="every' not in az_body
    assert "setInterval" not in az_body


@pytest.mark.asyncio
async def test_lane_cards_states(client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """BEUI-01 / D-04/D-05/D-06 (rebuilt phaze-5c6i2) -- N registry lane cards render rank-ascending; word-labelled states; global roll-up intact.

    The Analyze workspace loops ``_lane_card.html`` over the seeded ``get_backend_lane_snapshot`` list
    (D-04): one card per registry backend, rank-ascending (D-06), each showing ``RANK {n} · cap {n}``
    (phaze-5c6i2: cap is a caption, never a live-count denominator) + queued/working/processed + the
    per-lane Kueue quota-wait-vs-Inadmissible caption (D-03). A down lane (``available=False``) is
    NEVER hidden -- it greys with the explicit word ``offline`` (WCAG 1.4.1); the Phase-58
    ``not configured`` path is retired for the N-lane grid. The 6 global cloud-state cards stay
    VERBATIM as a cross-lane roll-up below the grid (D-07) with the load-bearing WORK-03 distinction: the
    Inadmissible FAULT card carries ``role="alert"`` while the healthy admission-state card does NOT.
    """
    # phaze-oau1o: `routers/pipeline.py` is now a package. `get_backend_lane_snapshot` is bound in the
    # `dashboard_stats` submodule's namespace, so the patch must name that module -- patching the
    # facade would set an attribute nothing reads and silently no-op this test.
    import phaze.routers.pipeline.dashboard_stats as pipeline_mod

    # phaze-xd8k precedent, phaze-5c6i2 successor: "nox" is offline yet still carries real queued/working
    # figures -- the card must render them, never a fabricated 0 that hides real work behind "offline".
    lanes = [
        {
            "id": "a1",
            "kind": "compute",
            "rank": 10,
            "cap": 4,
            "in_flight": 2,
            "available": True,
            "quota_wait": 0,
            "inadmissible": 0,
            "queued": 1,
            "working": 2,
            "active": None,
            "processed_24h": 12,
            "processed_lifetime": 340,
        },
        {
            "id": "k8s",
            "kind": "kueue",
            "rank": 20,
            "cap": 3,
            "in_flight": 1,
            "available": True,
            "quota_wait": 2,
            "inadmissible": 1,
            "queued": 2,
            "working": 1,
            "active": 0,
            "processed_24h": 5,
            "processed_lifetime": 42,
        },
        {
            "id": "nox",
            "kind": "local",
            "rank": 99,
            "cap": 8,
            "in_flight": 5,
            "available": False,
            "quota_wait": 0,
            "inadmissible": 0,
            "queued": 3,
            "working": 5,
            "active": 5,
            "processed_24h": 20,
            "processed_lifetime": 500,
        },
    ]

    async def _snapshot(_session: AsyncSession, _app_state: object = None) -> list[dict[str, object]]:
        return lanes

    monkeypatch.setattr(pipeline_mod, "get_backend_lane_snapshot", _snapshot)

    # Seed a k8s cloud_job flagged Inadmissible (status RUNNING so get_inadmissible_count counts it) so the
    # GLOBAL inadmissible fault card renders (role="alert"), AND its cloud_phase makes the admission card render.
    fault = await _seed_file(session, original_filename="fault.mp3")
    await _seed_cloud_job(
        session,
        fault.id,
        CloudPhase.QUEUED_BEHIND_QUOTA.value,
        status=CloudJobStatus.RUNNING,
        inadmissible=True,
    )

    resp = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    body = resp.text

    # Bare fragment + focus targets: the scaffold <h1 tabindex="-1"> PLUS the Phase-88 (88-01, DRILL-03
    # / D-09) shared #detail-pane header <h2 tabindex="-1">, which the pane focuses on drill-in open to
    # park focus off the poll-doomed lane trigger (Pitfall 1). Both are intentional focus targets.
    assert "<html" not in body
    assert "<head" not in body
    assert body.count('tabindex="-1"') == 2
    assert 'id="detail-pane-heading"' in body  # the pane's D-09 focus target is hosted in the fragment

    # D-05: the lane grid host id is stable; one card per seeded lane.
    assert 'id="analyze-lanes"' in body
    # Lane identities carry a word + glyph -- {KIND · id} (never hue-only).
    assert 'aria-label="Kind: compute lane, a1"' in body
    assert 'aria-label="Kind: kueue lane, k8s"' in body
    assert 'aria-label="Kind: local lane, nox"' in body
    # D-06: rank-ascending render order (a1 rank10 -> k8s rank20 -> nox rank99).
    assert (
        body.index('aria-label="Kind: compute lane, a1"')
        < body.index('aria-label="Kind: kueue lane, k8s"')
        < body.index('aria-label="Kind: local lane, nox"')
    )
    # RANK micro-labels, now paired with the cap CAPTION (phaze-5c6i2: never a live-count denominator).
    assert "Dispatch priority 10 (lower numbers first) · cap 4" in body
    assert "Dispatch priority 20 (lower numbers first) · cap 3" in body
    assert "Dispatch priority 99 (lower numbers first) · cap 8" in body
    # Scheduler capacity stays explicit on every CLOUD row: in-flight / configured cap.
    assert "2/4" in body
    assert "1/3" in body
    # phaze-lwz8n: the LOCAL lane's in-flight is queued + running and its cap comes from the control host,
    # so it renders no in-flight/cap pair at all -- it names waiting, running and claimed instead.
    assert "5/8" not in body
    local_card = body[body.index('aria-label="Kind: local lane, nox"') :]
    assert re.search(r">Waiting</dt><dd[^>]*>3</dd>", local_card)
    assert re.search(r">Running</dt><dd[^>]*>5</dd>", local_card)
    # queued/working/processed render per lane, 24h primary + lifetime caption (acceptance rule 1).
    assert "processed 12 (24h) / 340 all time" in body  # a1
    assert "processed 5 (24h) / 42 all time" in body  # k8s
    assert "processed 20 (24h) / 500 all time" in body  # nox
    active_metric = body[body.index('id="analyze-active-total-card"') :]
    assert re.search(r">\s*—\s*</dd>", active_metric), "compute execution is unavailable, so the mixed-lane Active roll-up must be unknown"
    assert "execution activity unavailable" in active_metric
    # D-03 per-lane Kueue admission caption: quota-wait vs Inadmissible, word-labelled.
    assert "2 waiting" in body
    assert "1 inadmissible" in body
    # local lane available=False -> explicit "offline" word (never hidden). "not configured" is retired.
    assert "offline" in body
    assert "not configured" not in body
    # Capacity is scheduler in-flight, not active execution. All three lanes remain within cap.
    assert "exceeds scheduler cap" not in body

    # D-07 / WORK-03 load-bearing distinction: the Inadmissible FAULT carries role="alert"; the HEALTHY
    # admission-state card does NOT (the fault can never be collapsed into healthy progression).
    assert 'role="alert"' in body
    assert "K8s Jobs not admitting" in body  # inadmissible_card copy
    assert 'id="admission-state-card"' in body
    admission = body[body.index('id="admission-state-card"') :]
    admission_section = admission[: admission.index("</section>")]
    assert 'role="alert"' not in admission_section

    # No leaked legacy routing key.
    assert "cloud_target" not in body

    # WORK-05 / R-2: no second poll loop in the workspace fragment.
    assert 'hx-trigger="every' not in body
    assert "setInterval" not in body


def test_kueue_lane_card_renders_four_running_and_no_quota_wait() -> None:
    """The reconciled four-slot state renders the exact Running, Capacity, and diagnostic values."""
    from phaze.routers.pipeline import templates

    body = templates.get_template("pipeline/partials/_lane_card.html").render(
        lane={
            "id": "k8s-test",
            "kind": "kueue",
            "rank": 10,
            "cap": 4,
            "in_flight": 4,
            "available": True,
            "quota_wait": 0,
            "inadmissible": 0,
            "queued": 0,
            "working": 4,
            "active": 4,
            "processed_24h": 49,
            "processed_lifetime": 487,
        },
        selected_lane=None,
    )

    assert re.search(r">Running</dt><dd[^>]*>\s*4\s*</dd>", body)
    assert re.search(r">Capacity</dt><dd[^>]*>\s*4/4\s*</dd>", body)
    assert "Post-submit window 4 · pod running 4" in body
    assert "Quota: 0 waiting · 0 inadmissible" in body


@pytest.mark.asyncio
async def test_analyze_workspace_leads_with_flow_then_alerts_and_lanes(client: AsyncClient, session: AsyncSession) -> None:
    """The default hierarchy is scoped flow, actionable health, lane comparison, then diagnostics."""
    await _seed_file(session)

    response = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert response.status_code == 200
    body = response.text

    metrics = body.index('aria-label="Analyze flow metrics"')
    health = body.index('id="analysis-health-card"')
    lanes = body.index('id="analyze-lanes"')
    diagnostics = body.index('id="analysis-diagnostics"')
    files = body.index('id="analyze-files-view"')
    assert metrics < health < lanes < diagnostics < files
    for label in ("Waiting", "Running", "Awaiting route", "Completed"):
        assert label in body[metrics:health]
    assert 'id="analyze-active-total-card"' in body[metrics:health]
    assert 'x-text="$store.pipeline.analyzeActive"' not in body[metrics:health]
    assert "execution activity unavailable" in body[metrics:health]
    assert "executing now" not in body[metrics:health]
    assert 'x-text="formatCount($store.pipeline.analyzeDone)"' in body[metrics:health]
    assert "Waiting" in body and "Running" in body and "Completed" in body
    assert "lane capacity" not in body.lower(), "phaze-lwz8n: the local lane has no capacity reading to compare against"
    assert "Technical diagnostics" in body
    assert 'hx-get="/pipeline/analyze-files"' in body
    assert 'hx-post="/pipeline/stages/analyze/pause"' in body
    assert 'hx-post="/pipeline/stages/analyze/resume"' in body


@pytest.mark.asyncio
async def test_poll_repushes_lane_attributed_active_metric(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 5s poll sums comparable execution facts and propagates unavailable/empty snapshots."""
    import phaze.routers.pipeline.dashboard_stats as pipeline_mod

    state: dict[str, object] = {"local": 2, "kueue": 3, "compute": False, "empty": False}

    async def _snapshot(_session: AsyncSession, _app_state: object = None) -> list[dict[str, object]]:
        if state["empty"]:
            return []
        lanes = [
            {
                "id": "local",
                "kind": "local",
                "rank": 10,
                "cap": 4,
                "in_flight": 4,
                "available": True,
                "quota_wait": 0,
                "inadmissible": 0,
                "queued": 1,
                "working": state["local"],
                "active": state["local"],
                "processed_24h": 1,
                "processed_lifetime": 1,
            },
            {
                "id": "kueue",
                "kind": "kueue",
                "rank": 20,
                "cap": 4,
                "in_flight": 4,
                "available": True,
                "quota_wait": 0,
                "inadmissible": 0,
                "queued": 1,
                "working": 4,
                "active": state["kueue"],
                "processed_24h": 1,
                "processed_lifetime": 1,
            },
        ]
        if state["compute"]:
            lanes.append(
                {
                    "id": "compute",
                    "kind": "compute",
                    "rank": 30,
                    "cap": 4,
                    "in_flight": 1,
                    "available": True,
                    "quota_wait": 0,
                    "inadmissible": 0,
                    "queued": 1,
                    "working": 0,
                    "active": None,
                    "processed_24h": 1,
                    "processed_lifetime": 1,
                }
            )
        return lanes

    monkeypatch.setattr(pipeline_mod, "get_backend_lane_snapshot", _snapshot)
    poll = await client.get("/pipeline/stats")
    card = poll.text[poll.text.index('id="analyze-active-total-card"') :]
    assert 'hx-swap-oob="true"' in card[:200]
    assert re.search(r">\s*5\s*</dd>", card)

    state["compute"] = True
    degraded = await client.get("/pipeline/stats")
    card = degraded.text[degraded.text.index('id="analyze-active-total-card"') :]
    assert re.search(r">\s*—\s*</dd>", card), "unobservable compute execution must make Active unknown"

    state["compute"] = False
    state["empty"] = True
    empty = await client.get("/pipeline/stats")
    card = empty.text[empty.text.index('id="analyze-active-total-card"') :]
    assert re.search(r">\s*—\s*</dd>", card), "an empty/degraded snapshot is unknown, not zero"


def _health_card(body: str) -> str:
    start = body.index('id="analysis-health-card"')
    return body[start : body.index("</section>", start)]


@pytest.mark.asyncio
async def test_local_lane_large_queue_renders_no_red(
    client: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """phaze-lwz8n acceptance 1 -- the operator's exact scenario is a queue, not an alarm.

    679 queued and 16 claimed-but-only-1-running on a local lane with cap 1 (the ledger in_flight read
    695). Before this bead that rendered "UNSAFE · LOCAL EXCEEDS CAPACITY", an OVER LIMIT badge and
    "695/1". None of that is a problem: nothing is stuck, the agent is working one file at a time.
    """
    import phaze.routers.pipeline.dashboard_stats as pipeline_mod

    lane = {
        "id": "local",
        "kind": "local",
        "rank": 99,
        "cap": 1,
        "in_flight": 695,
        "available": True,
        "quota_wait": 0,
        "inadmissible": 0,
        "queued": 679 + 15,
        "working": 1,
        "active": 1,
        "processed_24h": 8,
        "processed_lifetime": 80,
        "claimed_unrun": 15,
        "stranded": 0,
        "claimed_overdue": 0,
        "heartbeat_lost": 0,
        "stuck": 0,
    }

    async def _snapshot(_session: AsyncSession, _app_state: object = None) -> list[dict[str, object]]:
        return [lane]

    monkeypatch.setattr(pipeline_mod, "get_backend_lane_snapshot", _snapshot)
    await _seed_file(session)
    await _publish_analysis_attention(session, lanes=[lane])

    response = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert response.status_code == 200
    body = response.text
    health = _health_card(body)
    for alarm in ("UNSAFE", "OVER LIMIT", "AT CAPACITY", "CONGESTED", "STUCK", "exceeds scheduler cap", "exceeds capacity"):
        assert alarm not in body, alarm
    assert "bg-red-50" not in health and 'role="alert"' not in health
    assert "No actionable analysis exceptions" in health
    assert "695/1" not in body
    lanes_start = body.index('id="analyze-lanes"')
    lane_grid = body[lanes_start : body.index('id="detail-pane', lanes_start)]
    assert "bg-red-50" not in lane_grid and 'role="alert"' not in lane_grid
    assert re.search(r">Waiting</dt><dd[^>]*>694</dd>", body)
    assert re.search(r">Running</dt><dd[^>]*>1</dd>", body)
    assert re.search(r">Claimed</dt><dd[^>]*>15</dd>", body)

    # The poll carries the same verdict: the OOB health card and lane grid stay calm on every tick.
    poll = (await client.get("/pipeline/stats")).text
    for alarm in ("UNSAFE", "OVER LIMIT", "exceeds scheduler cap"):
        assert alarm not in poll, alarm


@pytest.mark.asyncio
async def test_local_lane_stuck_jobs_render_red(
    client: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """phaze-lwz8n acceptance 3 -- a stranded job, or a claim left unstarted past the threshold, is red."""
    import phaze.routers.pipeline.dashboard_stats as pipeline_mod

    base = {
        "id": "local",
        "kind": "local",
        "rank": 99,
        "cap": 1,
        "in_flight": 20,
        "available": True,
        "quota_wait": 0,
        "inadmissible": 0,
        "queued": 20,
        "working": 0,
        "active": 0,
        "processed_24h": 0,
        "processed_lifetime": 0,
        "claimed_unrun": 4,
        "heartbeat_lost": 0,
    }
    state: dict[str, dict[str, object]] = {"lane": {**base, "stranded": 0, "claimed_overdue": 4, "stuck": 4}}

    async def _snapshot(_session: AsyncSession, _app_state: object = None) -> list[dict[str, object]]:
        return [state["lane"]]

    monkeypatch.setattr(pipeline_mod, "get_backend_lane_snapshot", _snapshot)
    await _seed_file(session)

    for lane, _detail in (
        ({**base, "stranded": 0, "claimed_overdue": 4, "stuck": 4}, "4 claimed but not started past the stall bound"),
        ({**base, "stranded": 2, "claimed_overdue": 0, "stuck": 2}, "2 stranded"),
    ):
        state["lane"] = lane
        await _publish_analysis_attention(session, lanes=[lane])
        body = (await client.get("/s/analyze", headers={"HX-Request": "true"})).text
        health = _health_card(body)
        assert 'data-incident-id="lane:local:stuck"' in health and 'data-incident-tone="danger"' in health
        assert "Stuck analysis work: local · local" in health
        assert f"· {lane['stuck']}" in health
        card = body[body.index('aria-label="Kind: local lane, local"') :]
        assert "STUCK" in card and "are stuck" in card
        # Still no capacity verdict for the local lane.
        assert "UNSAFE" not in body and "OVER LIMIT" not in body


@pytest.mark.asyncio
async def test_cloud_lane_over_limit_is_still_unsafe(
    client: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CLOUD lane's in-flight is its admission-controlled cloud_job window: over cap is still red."""
    import phaze.routers.pipeline.dashboard_stats as pipeline_mod

    lane = {
        "id": "k8s",
        "kind": "kueue",
        "rank": 10,
        "cap": 2,
        "in_flight": 3,
        "available": True,
        "quota_wait": 0,
        "inadmissible": 0,
        "queued": 4,
        "working": 1,
        "active": 1,
        "processed_24h": 8,
        "processed_lifetime": 80,
    }

    async def _snapshot(_session: AsyncSession, _app_state: object = None) -> list[dict[str, object]]:
        return [lane]

    monkeypatch.setattr(pipeline_mod, "get_backend_lane_snapshot", _snapshot)
    await _seed_file(session)
    await _publish_analysis_attention(session, lanes=[lane])

    response = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert response.status_code == 200
    body = response.text
    health = _health_card(body)
    assert 'data-incident-id="lane:k8s:over-capacity"' in health
    assert 'data-incident-tone="danger"' in health
    assert "3 in-flight jobs exceed scheduler cap 2" in health
    assert "Stop new admission and inspect the lane" in health
    assert "OVER LIMIT" in body
    assert re.search(r">Running</dt><dd[^>]*>1</dd>", body)
    assert re.search(r">Capacity</dt><dd[^>]*>3/2</dd>", body)
    assert "New work can compound resource pressure" in body


@pytest.mark.asyncio
async def test_cloud_lane_exact_capacity_is_neutral_waiting(
    client: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exactly full CLOUD capacity queues new work but is not the unsafe red over-limit condition."""
    import phaze.routers.pipeline.dashboard_stats as pipeline_mod

    lane = {
        "id": "k8s",
        "kind": "kueue",
        "rank": 10,
        "cap": 2,
        "in_flight": 2,
        "available": True,
        "quota_wait": 0,
        "inadmissible": 0,
        "queued": 4,
        "working": 1,
        "active": 1,
        "processed_24h": 8,
        "processed_lifetime": 80,
    }

    async def _snapshot(_session: AsyncSession, _app_state: object = None) -> list[dict[str, object]]:
        return [lane]

    monkeypatch.setattr(pipeline_mod, "get_backend_lane_snapshot", _snapshot)
    await _seed_file(session)
    await _publish_analysis_attention(session, lanes=[lane])

    response = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert response.status_code == 200
    body = response.text
    health = _health_card(body)
    assert "No actionable analysis exceptions" in health
    assert "data-incident-id" not in health
    assert "AT CAPACITY" in body
    assert "Connected; all 2 slots are busy" in body
    assert "OVER LIMIT" not in body and "UNSAFE" not in health
    assert "bg-amber-50" not in body and "bg-red-50" not in health


@pytest.mark.asyncio
async def test_lane_grid_subcount_makes_no_across_lanes_claim(client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-xd8k -- the ANALYZE sub-count no longer claims to be a sum "across M lanes".

    The header's ``$store.pipeline.analyzeActive`` (scheduling-ledger-derived, ALL routes) and the lane
    cards' ``in_flight`` (cloud_job-derived, per-backend) are DIFFERENT populations from DIFFERENT
    tables -- "N files in flight across M lanes" falsely claimed the header was the sum of the lane
    numerators (2929 vs 2 in the confirmed bug scenario). The reworded copy drops the "across M lanes"
    summation claim entirely; this test locks that the old phrasing (with ANY lane count) can never
    return, regardless of how many backends are registered. Also proves a compute lane still renders
    configured off the snapshot (no ``not configured``, no ``cloud_target`` leak, no template exception).
    """
    # phaze-oau1o: `routers/pipeline.py` is now a package. `get_backend_lane_snapshot` is bound in the
    # `dashboard_stats` submodule's namespace, so the patch must name that module -- patching the
    # facade would set an attribute nothing reads and silently no-op this test.
    import phaze.routers.pipeline.dashboard_stats as pipeline_mod

    lanes = [
        {"id": "a1", "kind": "compute", "rank": 10, "cap": 2, "in_flight": 0, "available": True, "quota_wait": 0, "inadmissible": 0},
        {"id": "nox", "kind": "local", "rank": 99, "cap": 1, "in_flight": 0, "available": True, "quota_wait": 0, "inadmissible": 0},
    ]

    async def _snapshot(_session: AsyncSession, _app_state: object = None) -> list[dict[str, object]]:
        return lanes

    monkeypatch.setattr(pipeline_mod, "get_backend_lane_snapshot", _snapshot)
    # A file must exist or the analyze node swaps to the first-run empty-state (shell.py:176) instead of lanes.
    await _seed_file(session, original_filename="held.mp3")

    resp = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    body = resp.text

    assert 'id="analyze-lanes"' in body
    # phaze-xd8k: no "across N lanes" summation claim survives, for ANY N.
    assert "flight across" not in body
    assert "3 lanes" not in body
    assert "2 lanes" not in body
    # phaze-lwz8n: the header is running + waiting, labelled as such -- not the ledger in-flight count.
    assert "files in the analyze stage" not in body
    assert "$store.pipeline.analyzeRunning" in body and "running ·" in body
    assert "$store.pipeline.analyzeWaiting" in body and "waiting" in body
    assert "$store.pipeline.analyzeActive" not in body
    # The compute lane renders configured + available off the snapshot; "not configured" is retired.
    assert 'aria-label="Kind: compute lane, a1"' in body
    assert "not configured" not in body
    assert "cloud_target" not in body


@pytest.mark.asyncio
async def test_analyze_file_table_lane_and_windows(client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """WORK-04 / D-03 / D-04 / COMPUTE-03 -- per-file lane badge + mid-flight N/M (in-flight) / full coverage (completed).

    ONE table covers ALL in-stage files (D-03). Per-file lane is DERIVED from the stamped
    ``CloudJob.backend_id`` (COMPUTE-03), through the Phase-96 ``non_local_backend_kinds`` registry
    projection -- never the retired 'a1' heuristic: no cloud_job row -> local; a stamped
    ``backend_id`` -> the backend id itself, glyph/color from its registry kind (kueue -> ⎈); a
    cloud_job with NO ``backend_id`` yet -> the truthful neutral "cloud, unattributed" fallback.
    Windowed progress reads the analysis aggregate: a completed (ANALYZED) row shows full
    ``window {a}/{total}`` coverage; an in-flight row shows the merged 57.1 mid-flight ``N/M windows``
    signal ALONGSIDE ``running`` -- a render that emits only a bare ``running`` MUST fail this test
    (B2 / 57.1 PROG-03 read). Phase 61 (RECORD-01) supersedes the Phase-58 click-unbound invariant:
    each row now opens the full-record slide-in (``hx-get="/record/{file_id}"`` + a ``record:open``
    dispatch).
    """
    from phaze.services.pipeline import analyze as services_pipeline_mod

    monkeypatch.setattr(
        services_pipeline_mod,
        "get_settings",
        lambda: SimpleNamespace(backends=[SimpleNamespace(id="vox", kind="kueue")]),
    )

    # Completed LOCAL file (no cloud_job): full window coverage from the aggregate.
    done = await _seed_file(session, original_filename="done.mp3")
    done_id = done.id
    await _seed_analysis(session, done.id, fine_done=41, fine_total=41, completed=True)
    # IN-FLIGHT file: a partial 57.1 analysis row (fine_done < fine_total), NOT yet ANALYZED.
    inflight = await _seed_file(session, original_filename="inflight.mp3")
    inflight_id = inflight.id
    await _seed_analysis(session, inflight.id, fine_done=14, fine_total=41)
    # kueue-stamped lane: cloud_job with backend_id='vox' (registered kind=kueue) + cloud_phase set.
    kueue_file = await _seed_file(session, original_filename="kueued.mp3")
    await _seed_cloud_job(session, kueue_file.id, CloudPhase.RUNNING.value, backend_id="vox")
    # NULL-backend_id cloud row: a cloud_job exists but no cluster has been stamped yet -- the
    # truthful "cloud, unattributed" fallback, never the stale 'a1' heuristic label.
    unattributed = await _seed_file(session, original_filename="unattributed.mp3")
    await _seed_cloud_job(session, unattributed.id, None)

    # phaze-5462: /s/analyze no longer server-renders the file table -- it ships an empty host div
    # that lazy-loads the BOUNDED, paged fragment. Assert the shell carries no rows, then fetch the
    # fragment (which is where the per-row lane/window rendering now lives) and assert on that.
    shell = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert shell.status_code == 200
    assert 'id="analyze-files-view"' in shell.text, "the workspace must host the lazy-load target"
    assert 'id="analyze-file-table"' not in shell.text, "the workspace must NOT server-render the file table (phaze-5462)"
    assert "done.mp3" not in shell.text, "no file row may be rendered inline on the landing path"

    resp = await client.get("/pipeline/analyze-files")
    assert resp.status_code == 200
    body = resp.text

    # A1 regression (COMPUTE-03): the stale heuristic label must appear NOWHERE in the rendered page.
    assert "A1" not in body

    # Scope to the file table (below the lane-card grid, which carries its own lane glyphs).
    assert 'id="analyze-file-table"' in body
    tbl = body[body.index('id="analyze-file-table"') :]

    # D-03: one table listing ALL in-stage files.
    assert "done.mp3" in tbl
    assert "inflight.mp3" in tbl

    # Completed row: full window coverage from the aggregate.
    assert "41/41 windows" in tbl

    # In-flight row: the mid-flight N/M signal AND running -- NOT a bare "running" (B2 / D-04).
    assert "in flight" in tbl
    assert "14/41" in tbl

    # Per-file lane badge derivation (COMPUTE-03): no cloud_job -> local; backend_id='vox' (kueue) ->
    # its own glyph + id; NULL backend_id -> the neutral unattributed cloud fallback.
    assert "local" in tbl
    assert 'aria-label="Kind: kueue lane, vox"' in tbl
    assert 'aria-label="Kind: compute lane, vox"' not in tbl, "a kueue-kind backend must NOT render the compute glyph"
    assert 'aria-label="Kind: cloud lane, cloud"' in tbl, "an unattributed cloud_job (no backend_id) renders the neutral fallback badge"

    # Phase 61 (RECORD-01 / D-06 supersession): rows now open the full-record slide-in --
    # hx-get="/record/{file_id}" into #record-body + a record:open dispatch. (The Phase-58
    # click-unbound invariant is intentionally superseded; no selected-state is introduced.)
    assert 'hx-get="/record/' in tbl
    assert f'hx-get="/record/{done_id}"' in tbl
    assert f'hx-get="/record/{inflight_id}"' in tbl
    assert 'hx-target="#record-body"' in tbl
    assert "event.target.closest" in tbl, "nested controls must not bubble into a record open"
    assert "event.target===this" in tbl, "Enter on a nested control must not activate the row"
    assert "record:open" in tbl
    assert "aria-selected" not in tbl

    # CR-01 regression: the @click="$dispatch('record:open')" rows MUST sit inside an Alpine
    # x-data scope or the dispatch never fires (the shell root has no x-data). A bare string
    # match on "record:open" passes even when the click is inert, so assert the enclosing
    # x-data on the clickable table wrapper (the wrapper div precedes the table id, so check body).
    assert 'overflow-x-auto" x-data' in body

    # UAT focus/a11y: clickable record rows are keyboard-operable — tabindex="0" (so Esc can
    # return focus to the opening row) + Enter opens the record via both the Alpine dispatch
    # and the htmx load (keyup[key=='Enter']). Verified live in Phase 61 UAT.
    assert 'tabindex="0"' in tbl
    assert "@keydown.enter" in tbl
    assert "keyup[key==&#39;Enter&#39;&amp;&amp;event.target===this]" in tbl or "keyup[key=='Enter'&&event.target===this]" in tbl

    # WORK-05 / R-2: no second poll loop in the fragment.
    assert 'hx-trigger="every' not in body
    assert "setInterval" not in body


# Phase 95 (phaze-zqvh.2, CONSOLE-04): the BOUNDED analyze file grid + its status-filter/pager fragment.


@pytest.mark.asyncio
async def test_analyze_files_fragment_default_view(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-zqvh.2 -- GET /pipeline/analyze-files (no filter) renders the bounded working-set view + filter bar.

    The default (no ``status``) fragment shows the active-first working set PLUS the recent-completions
    window through the SAME row projection the workspace uses, carries the URL-carried status-filter bar
    (hx-get /pipeline/analyze-files into #analyze-files-view), and -- being the default view -- shows NO
    pager. It never starts a second poll loop (WORK-05 / R-2).
    """
    inflight = await _seed_file(session, original_filename="inflight.mp3")
    await _seed_analysis(session, inflight.id, fine_done=3, fine_total=10)
    done = await _seed_file(session, original_filename="done.mp3")
    await _seed_analysis(session, done.id, fine_done=10, fine_total=10, completed=True)

    resp = await client.get("/pipeline/analyze-files")
    assert resp.status_code == 200
    body = resp.text
    # The swap-target container + the status-filter lens (mirrors the _status_filter_bar idiom).
    # phaze-5462: the HOST owns id="analyze-files-view"; the fragment is pure content. When the
    # fragment also carried the id, each innerHTML swap nested a second one inside the first.
    assert 'id="analyze-files-view"' not in body, "the fragment must not duplicate the host id"
    assert 'id="analyze-filter-bar"' in body
    assert 'id="analyze-filter-bar"' in body
    assert 'hx-get="/pipeline/analyze-files"' in body
    assert 'hx-target="#analyze-files-view"' in body
    # Working set (in-flight) + completions window (completed) both render, per-row record slide-in intact.
    assert "inflight.mp3" in body
    assert "done.mp3" in body
    assert 'hx-get="/record/' in body
    # Default view carries NO pager (only the filtered/paged view does).
    assert "Analyze files pagination" not in body
    # WORK-05 / R-2: no second poll loop.
    assert 'hx-trigger="every' not in body
    assert "setInterval" not in body


@pytest.mark.asyncio
async def test_analyze_files_fragment_filtered_and_paged(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-zqvh.2 -- a status lens serves the full listing paged; the pager carries the lens, no whole-corpus COUNT.

    ``page_size`` is clamped to a 10-row floor (parity with ``/pipeline/files``), so 11 completed files under
    the ``completed`` lens at ``page_size=10`` yield page 1 bounded to 10 record rows with a Next control (the
    +1 sentinel ``has_next``); the pager links carry ``status=completed`` and the filter select reflects the lens.
    """
    for i in range(11):
        f = await _seed_file(session, original_filename=f"c{i}.mp3")
        await _seed_analysis(session, f.id, fine_done=1, fine_total=1, completed=True)

    resp = await client.get("/pipeline/analyze-files?status=completed&page_size=10")
    assert resp.status_code == 200
    body = resp.text
    # phaze-5462: the HOST owns id="analyze-files-view"; the fragment is pure content. When the
    # fragment also carried the id, each innerHTML swap nested a second one inside the first.
    assert 'id="analyze-files-view"' not in body, "the fragment must not duplicate the host id"
    assert 'id="analyze-filter-bar"' in body
    # Bounded page: exactly page_size record rows.
    assert body.count('hx-get="/record/') == 10
    # Pager present (11 > 10 => has_next) and carrying the status lens on its links.
    assert "Analyze files pagination" in body
    assert "page=2&amp;page_size=10&amp;status=completed" in body  # &-autoescaped in the href (XSS-safe)
    # The select reflects the active lens (Clear filter affordance appears too).
    assert 'value="completed" selected' in body
    assert "Clear filter" in body


@pytest.mark.asyncio
async def test_analyze_file_grid_stays_outside_poll_oob(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-zqvh.2 -- the 5s /pipeline/stats poll NEVER re-emits the analyze file grid.

    The file grid (its filter bar + pager) lives in #analyze-files-view, a SIBLING of the poll's OOB
    targets. If the poll re-emitted it, a tick would reset the operator's page position / filter selection.
    Assert the poll fragment carries none of the file-grid ids/endpoint -- so filter + page state survive
    every tick (the file grid stays outside the poll's OOB fan-out).
    """
    stats = await client.get("/pipeline/stats")
    assert stats.status_code == 200
    body = stats.text
    assert 'id="analyze-files-view"' not in body
    assert 'id="analyze-filter-bar"' not in body
    assert "/pipeline/analyze-files" not in body


@pytest.mark.asyncio
async def test_analyze_files_fragment_unknown_status_degrades(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-zqvh.2 / T-57-01 -- an unknown ``status`` degrades to the default view, never a 422 or a path splice."""
    inflight = await _seed_file(session, original_filename="inflight.mp3")
    await _seed_analysis(session, inflight.id, fine_done=2, fine_total=10)

    resp = await client.get("/pipeline/analyze-files?status=../../etc/passwd")
    assert resp.status_code == 200
    body = resp.text
    # phaze-5462: the HOST owns id="analyze-files-view"; the fragment is pure content. When the
    # fragment also carried the id, each innerHTML swap nested a second one inside the first.
    assert 'id="analyze-files-view"' not in body, "the fragment must not duplicate the host id"
    assert 'id="analyze-filter-bar"' in body
    assert "inflight.mp3" in body
    # Degraded to the default view: no pager, the default select option is active.
    assert "Analyze files pagination" not in body


# Phase 95 (phaze-zqvh.3): bound the 5s poll's per-tick #analyze-lanes swap churn (idempotent OOB swap).


def _analyze_lanes_hash(body: str) -> str | None:
    """Extract the #analyze-lanes grid's data-lanes-hash attribute value from a rendered body."""
    m = re.search(r'id="analyze-lanes"[^>]*data-lanes-hash="([0-9a-f]*)"', body)
    return m.group(1) if m else None


@pytest.mark.asyncio
async def test_analyze_lanes_grid_carries_content_hash(client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-zqvh.3 -- both the initial /s/analyze render and the 5s /pipeline/stats OOB grid carry data-lanes-hash.

    The client htmx:oobBeforeSwap skip hook compares the incoming grid hash to what is mounted, so BOTH
    render paths must emit a non-empty ``data-lanes-hash`` computed over the SAME inputs -- else the first
    tick can never be a no-op and the churn bound never engages.
    """
    # phaze-oau1o: `routers/pipeline.py` is now a package. `get_backend_lane_snapshot` is bound in the
    # `dashboard_stats` submodule's namespace, so the patch must name that module -- patching the
    # facade would set an attribute nothing reads and silently no-op this test.
    import phaze.routers.pipeline.dashboard_stats as pipeline_mod

    lanes = [{"id": "a1", "kind": "compute", "rank": 10, "cap": 4, "in_flight": 2, "available": True, "quota_wait": 0, "inadmissible": 0}]

    async def _snapshot(_session: AsyncSession, _app_state: object = None) -> list[dict[str, object]]:
        return lanes

    monkeypatch.setattr(pipeline_mod, "get_backend_lane_snapshot", _snapshot)
    await _seed_file(session, original_filename="held.mp3")  # a file must exist or the empty-state renders

    initial = await client.get("/s/analyze", headers={"HX-Request": "true"})
    assert initial.status_code == 200
    initial_hash = _analyze_lanes_hash(initial.text)
    assert initial_hash, "the initial #analyze-lanes render must carry a non-empty data-lanes-hash"

    poll = await client.get("/pipeline/stats")
    assert poll.status_code == 200
    poll_hash = _analyze_lanes_hash(poll.text)
    assert poll_hash, "the /pipeline/stats OOB grid must carry a non-empty data-lanes-hash"
    # Same lane state on both paths => same hash => the first poll tick is already a no-op swap.
    assert initial_hash == poll_hash


@pytest.mark.asyncio
async def test_analyze_lanes_poll_hash_stable_when_unchanged_changes_on_state(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-zqvh.3 -- the poll grid hash is byte-identical across unchanged ticks and changes on a real update.

    Two /pipeline/stats ticks with an UNCHANGED lane snapshot yield an identical data-lanes-hash (the
    client skips the destroy-and-recreate); a changed snapshot (an in_flight bump) yields a different
    hash (a real update still swaps). This is the server-verifiable core of the idempotent-swap churn bound.
    """
    # phaze-oau1o: `routers/pipeline.py` is now a package. `get_backend_lane_snapshot` is bound in the
    # `dashboard_stats` submodule's namespace, so the patch must name that module -- patching the
    # facade would set an attribute nothing reads and silently no-op this test.
    import phaze.routers.pipeline.dashboard_stats as pipeline_mod

    state = {"in_flight": 2}

    async def _snapshot(_session: AsyncSession, _app_state: object = None) -> list[dict[str, object]]:
        return [
            {
                "id": "a1",
                "kind": "compute",
                "rank": 10,
                "cap": 4,
                "in_flight": state["in_flight"],
                "available": True,
                "quota_wait": 0,
                "inadmissible": 0,
            }
        ]

    monkeypatch.setattr(pipeline_mod, "get_backend_lane_snapshot", _snapshot)

    tick1 = _analyze_lanes_hash((await client.get("/pipeline/stats")).text)
    tick2 = _analyze_lanes_hash((await client.get("/pipeline/stats")).text)
    assert tick1 and tick1 == tick2, "an unchanged lane state must produce a byte-identical grid hash across ticks"

    state["in_flight"] = 3
    tick3 = _analyze_lanes_hash((await client.get("/pipeline/stats")).text)
    assert tick3 and tick3 != tick1, "a real lane-state change must change the hash so the grid still swaps"


@pytest.mark.asyncio
async def test_shell_carries_analyze_lanes_idempotent_skip_hook(client: AsyncClient) -> None:
    """phaze-zqvh.3 / WORK-05 -- the shell wires the oobBeforeSwap skip hook WITHOUT adding a second poll loop.

    The churn bound is a client htmx:oobBeforeSwap handler that skips the #analyze-lanes OOB swap when the
    incoming data-lanes-hash matches what is mounted. Assert the hook is present (scoped to #analyze-lanes,
    setting shouldSwap=false) and that the single-poll discipline is intact (exactly one /pipeline/stats
    poll; no setInterval / hx-trigger="every" second loop was introduced).
    """
    shell = await client.get("/")
    assert shell.status_code == 200
    body = shell.text
    assert "htmx:oobBeforeSwap" in body
    assert "analyze-lanes" in body
    assert "shouldSwap = false" in body
    assert "transferPollState(current, incoming)" in body
    assert "data-poll-preserve-disclosure" in body
    assert "data-poll-preserve-response" in body
    assert "current.querySelector('.htmx-request')" in body
    assert "replacement.innerHTML = response.innerHTML" in body
    assert "htmx:oobAfterSwap" in body
    assert "pollRestoreFocus" in body
    assert "replacement.focus({ preventScroll: true })" in body
    # WORK-05 / R-2: still exactly one poll, no second loop.
    assert body.count('hx-get="/pipeline/stats"') == 1
    assert "setInterval" not in body


@pytest.mark.asyncio
async def test_poll_still_seeds_store_and_lands_analyze_lanes_oob(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-zqvh.3 preservation -- the churn bound changes NOTHING about the OOB fan-out or the store seeds.

    The idempotent-swap hook is purely client-side; the poll fragment must still carry the ~store-seed OOB
    writes ($store.pipeline keys update every tick) AND the #analyze-lanes OOB grid (hx-swap-oob) so all
    targets still land. Asserts the store writes + the OOB grid are still emitted on the tick.
    """
    # phaze-oau1o: `routers/pipeline.py` is now a package. `get_backend_lane_snapshot` is bound in the
    # `dashboard_stats` submodule's namespace, so the patch must name that module -- patching the
    # facade would set an attribute nothing reads and silently no-op this test.
    import phaze.routers.pipeline.dashboard_stats as pipeline_mod

    async def _snapshot(_session: AsyncSession, _app_state: object = None) -> list[dict[str, object]]:
        return [{"id": "a1", "kind": "compute", "rank": 10, "cap": 4, "in_flight": 1, "available": True, "quota_wait": 0, "inadmissible": 0}]

    monkeypatch.setattr(pipeline_mod, "get_backend_lane_snapshot", _snapshot)
    poll = await client.get("/pipeline/stats")
    assert poll.status_code == 200
    body = poll.text
    # Store seeds still fire every tick (unchanged OOB store-write contract).
    assert 'id="analyze-files-ready" hx-swap-oob="true"' in body
    assert "$store.pipeline.discovered =" in body
    assert "$store.pipeline.agentBusy =" in body
    # The #analyze-lanes grid still OOB-swaps (with its new content hash).
    assert 'id="analyze-lanes"' in body
    assert 'hx-swap-oob="true"' in body
    assert _analyze_lanes_hash(body), "the OOB grid must still carry its content hash"


@pytest.mark.asyncio
async def test_workspaces_sink_analyze_queue_total_oob_card(client: AsyncClient) -> None:
    """phaze-79fxz -- every workspace has exactly one #analyze-queue-total-card target.

    The shared `/pipeline/stats` poll (one response, page-agnostic: the poll cannot know which page hosts
    it) re-emits the global TOTAL QUEUED card OOB every tick. Its real host is only analyze_workspace.html;
    every other page must carry the hidden sink or htmx logs `htmx:oobErrorNoTarget` every 5s. Analyze keeps
    exactly one (the real, live-updating card).
    """
    for stage in ("discover", "metadata", "analyze", "files"):
        frag = await client.get(f"/s/{stage}", headers={"HX-Request": "true"})
        assert frag.status_code == 200
        count = frag.text.count('id="analyze-queue-total-card"')
        assert count == 1, f"{stage} fragment must have exactly one #analyze-queue-total-card target (found {count})"


@pytest.mark.asyncio
async def test_every_poll_oob_id_has_a_target_on_every_workspace(client: AsyncClient) -> None:
    """phaze-79fxz -- the general form: each id the shared poll pushes OOB lands somewhere on every shell page.

    Collects every element id carrying `hx-swap-oob` in the `/pipeline/stats` response and asserts each is
    present in the served page, so the next card added to stats_bar.html without a sink fails here rather
    than as a console error every 5s in production. The poll still emits the live card (Analyze updates).
    """
    stats = (await client.get("/pipeline/stats")).text
    oob_ids = set(re.findall(r'<[^>]*\bid="([^"]+)"[^>]*hx-swap-oob', stats)) | set(re.findall(r'<[^>]*hx-swap-oob[^>]*\bid="([^"]+)"', stats))
    assert "analyze-queue-total-card" in oob_ids, "the poll must still emit the queue-total card OOB (Analyze live update)"
    for stage in (*STAGE_PARTIALS, *UTILITY_PANES):
        response = await client.get(f"/s/{stage}")
        assert response.status_code == 200, stage
        page = response.text
        missing = sorted(i for i in oob_ids if f'id="{i}"' not in page)
        assert not missing, f"/s/{stage} lacks OOB targets for poll ids {missing} (htmx:oobErrorNoTarget every 5s)"
