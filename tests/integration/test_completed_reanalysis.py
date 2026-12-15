"""phaze-8zf3w: the re-analysis producer, against real Postgres, the real SAQ broker and the real PUT path.

Every test here runs on the seat's real database. ``stage_env`` is a real ``PostgresQueue`` built with the
production hooks (deterministic key, scheduling ledger, ``apply_stage_control``), so priorities, dedup and
the ledger are the real ones. The drain is the real ``get_cloud_staging_candidates`` and the count card
the real ``get_awaiting_cloud_count``; the PUT is the real router over HTTP.

Note on time: the whole test runs in ONE outer transaction, so Postgres ``now()`` (and every server-side
default, ``cloud_job.created_at`` included) is frozen at the test's start. "Older than the hold" is seeded
as a day in the past; "newer than the hold" as Python's ``now()``, which is later than that start.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
import uuid

import numpy as np
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from phaze.config import get_settings
from phaze.config_backends import ComputeBackend, LocalBackend
from phaze.models.analysis import AnalysisBeatGrid, AnalysisEmbedding, AnalysisResult, AnalysisSubwindow, AnalysisWindow
from phaze.models.cloud_job import CloudJob, CloudJobStatus
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.stage_skip import StageSkip
from phaze.runtime_config import current as current_runtime_config
from phaze.schemas.agent_tasks import ProcessFilePayload
from phaze.services.analysis_embedding_store import load_embeddings
from phaze.services.analysis_embeddings import EMBEDDING_DIM, EMBEDDING_MODEL, embeddings_payload, encode_embedding
from phaze.services.analysis_enqueue import enqueue_process_file
from phaze.services.backends import hold_awaiting_cloud
from phaze.services.beat_grid import to_stored_precision
from phaze.services.pipeline.cloud import get_awaiting_cloud_count, get_cloud_staging_candidates
from phaze.services.reanalysis_backfill import (
    ROUTE_CLOUD,
    ROUTE_LIVE_CLOUD,
    ROUTE_LIVE_JOB,
    ROUTE_LOCAL,
    ReanalysisOutcome,
    cancel_completed_reanalysis,
    enqueue_completed_reanalysis,
    enqueue_incomplete_reanalysis,
    plan_completed_reanalysis,
)
from phaze.services.set_projection import MOOD_ORDER
from phaze.services.stage_control import set_stage_priority
from phaze.tasks._shared.stage_control import REANALYSIS_META_KEY, REANALYSIS_PRIORITY_OFFSET
from phaze.tasks.reenqueue import recover_orphaned_work
from tests._queue_fakes import make_agent_live
from tests.agents.routers.test_agent_analysis import _make_client, _window


if TYPE_CHECKING:
    from saq.queue.postgres import PostgresQueue
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

    from phaze.config import ControlSettings
    from phaze.models.agent import Agent
    from phaze.models.file import FileRecord


pytestmark = pytest.mark.integration

_COMPUTE = ComputeBackend(kind="compute", id="a1", rank=10, cap=2, agent_ref="cloud-1", scratch_dir="/scratch", push_host="a1.push")
_LOCAL = LocalBackend(kind="local", id="local", rank=99, cap=1)
_CHILD_DIED = "error: analysis child exited with signal 9 (SIGKILL) without a result"
_STAGE_PRIORITY = 50  # what stage_env seeds into pipeline_stage_control


@pytest.fixture
def cloud_on(monkeypatch: pytest.MonkeyPatch) -> int:
    """A registry with a cloud backend (cloud routing enabled); returns the live threshold."""
    settings = cast("ControlSettings", get_settings())
    monkeypatch.setattr(settings, "backends", [_COMPUTE, _LOCAL])
    return current_runtime_config().cloud_route_threshold_sec


@pytest.fixture
def env(
    session: AsyncSession, _db_connection: AsyncConnection, stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]]
) -> tuple[PostgresQueue, Any]:
    """The real broker with its ledger writes joined to the test transaction, plus an app_state routing to it."""
    queue, _ = stage_env
    queue.ledger_sessionmaker = async_sessionmaker(_db_connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
    return queue, SimpleNamespace(task_router=SimpleNamespace(queue_for=lambda *_args: queue))


def _day_ago() -> datetime:
    return datetime.now(UTC) - timedelta(days=1)


async def _completed(
    session: AsyncSession, file: FileRecord, *, at: datetime | None = None, embedding: bool = False, duration: float | None = None
) -> None:
    session.add(AnalysisResult(file_id=file.id, analysis_completed_at=at or _day_ago(), bpm=120.0))
    if embedding:
        session.add(
            AnalysisEmbedding(file_id=file.id, model=EMBEDDING_MODEL, window_index=0, dim=EMBEDDING_DIM, vector=b"\x00" * (2 * EMBEDDING_DIM))
        )
    if duration is not None:
        session.add(FileMetadata(file_id=file.id, duration=duration))
    await session.commit()


async def _failed(
    session: AsyncSession, file: FileRecord, *, error: str = _CHILD_DIED, at: datetime | None = None, duration: float | None = None
) -> None:
    session.add(AnalysisResult(file_id=file.id, failed_at=at or _day_ago(), error_message=error))
    if duration is not None:
        session.add(FileMetadata(file_id=file.id, duration=duration))
    await session.commit()


async def _saq_priority(session: AsyncSession, file: FileRecord) -> int | None:
    return cast("int | None", await session.scalar(text("SELECT priority FROM saq_jobs WHERE key = :k"), {"k": f"process_file:{file.id}"}))


async def _saq_count(session: AsyncSession, file: FileRecord) -> int:
    return int(await session.scalar(text("SELECT count(*) FROM saq_jobs WHERE key = :k"), {"k": f"process_file:{file.id}"}) or 0)


async def _cloud_row(session: AsyncSession, file: FileRecord) -> CloudJob | None:
    stmt = select(CloudJob).where(CloudJob.file_id == file.id).execution_options(populate_existing=True)
    return (await session.execute(stmt)).scalar_one_or_none()


async def _drainable(session: AsyncSession) -> set[uuid.UUID]:
    ids: set[uuid.UUID] = set()
    for band in ("cue", "rest"):
        ids |= {f.id for f, _ in await get_cloud_staging_candidates(session, 500, band=band)}
    return ids


# --- AC1: selection + dry run ---------------------------------------------------------------------------


async def test_selection_is_bucket_a_plus_bucket_b_and_the_dry_run_writes_nothing(
    session: AsyncSession, make_file: Any, env: tuple[PostgresQueue, Any], cloud_on: int
) -> None:
    """Exactly the two buckets are selected, counted per bucket and per route, and planning writes nothing."""
    cutoff = datetime.now(UTC)
    a_short, a_long, a_nodur = await make_file(), await make_file(), await make_file()
    await _completed(session, a_short, duration=60.0)
    await _completed(session, a_long, duration=float(cloud_on))  # AT the threshold -> cloud
    await _completed(session, a_nodur)
    b_short, b_long = await make_file(), await make_file()
    await _failed(session, b_short, duration=30.0)
    await _failed(session, b_long, duration=cloud_on + 600.0)

    excluded = []
    for seed in (
        lambda f: _completed(session, f, embedding=True),  # already has embeddings
        lambda f: _completed(session, f, at=cutoff + timedelta(seconds=1)),  # completed after the cutoff
        lambda f: _failed(session, f, error="error: unsupported codec"),  # 'failed, other'
        lambda f: _failed(session, f, at=cutoff + timedelta(seconds=1)),  # child died after the cutoff
    ):
        f = await make_file()
        await seed(f)
        excluded.append(f)
    missing = await make_file()
    await _completed(session, missing)
    await session.execute(update(type(missing)).where(type(missing).id == missing.id).values(missing_at=datetime.now(UTC)))
    not_analyzable = await make_file(original_filename="cover.jpg", file_type="jpg")
    await _completed(session, not_analyzable)
    applied = await make_file()
    await _completed(session, applied)
    session.add(RenameProposal(file_id=applied.id, proposed_filename="x.mp3", confidence=0.9, status=ProposalStatus.EXECUTED))
    skipped = await make_file()
    await _completed(session, skipped)
    session.add(StageSkip(file_id=skipped.id, stage="analyze", reason="Proceed without analysis"))
    no_analysis = await make_file()
    await session.commit()

    plan = await plan_completed_reanalysis(session, cutoff=cutoff)

    routes = {c.file.id: (c.bucket, route) for c, route in plan.routed}
    assert routes == {
        a_short.id: ("A", ROUTE_LOCAL),
        a_long.id: ("A", ROUTE_CLOUD),
        a_nodur.id: ("A", ROUTE_LOCAL),
        b_short.id: ("B", ROUTE_LOCAL),
        b_long.id: ("B", ROUTE_CLOUD),
    }
    for f in [*excluded, missing, not_analyzable, applied, skipped, no_analysis]:
        assert f.id not in routes
    counts = plan.counts()
    assert counts["A"][ROUTE_LOCAL] == 2 and counts["A"][ROUTE_CLOUD] == 1
    assert counts["B"][ROUTE_LOCAL] == 1 and counts["B"][ROUTE_CLOUD] == 1
    lines = plan.lines()
    assert lines[0].startswith("bucket A") and "local=2 cloud=1 in_cloud_pipeline=0 live_job=0" in lines[0]
    assert lines[1].startswith("bucket B") and "local=1 cloud=1" in lines[1]
    assert "total: 5 file(s)" in lines[2]
    # The dry run enqueued and held nothing.
    assert await session.scalar(select(func.count()).select_from(CloudJob)) == 0
    for f in (a_short, a_long, a_nodur, b_short, b_long):
        assert await _saq_count(session, f) == 0


async def test_naive_cutoff_is_refused(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        await plan_completed_reanalysis(session, cutoff=datetime(2026, 12, 1))


# --- AC2: --limit / --file-id ---------------------------------------------------------------------------


async def test_limit_and_file_ids_restrict_the_selection(session: AsyncSession, make_file: Any, env: tuple[PostgresQueue, Any]) -> None:
    files = [await make_file() for _ in range(4)]
    for f in files:
        await _completed(session, f, duration=60.0)
    outsider = await make_file()  # not in either bucket
    by_id = sorted(files, key=lambda f: f.id)
    cutoff = datetime.now(UTC)

    limited = await plan_completed_reanalysis(session, cutoff=cutoff, limit=2)
    assert [c.file.id for c, _ in limited.routed] == [by_id[0].id, by_id[1].id]

    picked = await plan_completed_reanalysis(session, cutoff=cutoff, file_ids=[by_id[3].id, by_id[1].id, outsider.id])
    assert [c.file.id for c, _ in picked.routed] == [by_id[1].id, by_id[3].id]

    both = await plan_completed_reanalysis(session, cutoff=cutoff, file_ids=[by_id[3].id, by_id[2].id], limit=1)
    assert [c.file.id for c, _ in both.routed] == [by_id[2].id]

    _, app_state = env
    await make_agent_live(session)
    _, outcomes = await enqueue_completed_reanalysis(session, app_state, cutoff=cutoff, file_ids=[by_id[0].id])
    assert [(o.file_id, o.outcome) for o in outcomes] == [(by_id[0].id, "queued")]
    assert [await _saq_count(session, f) for f in by_id] == [1, 0, 0, 0]


# --- AC3: routing + low priority ------------------------------------------------------------------------


async def test_short_and_no_duration_files_enqueue_locally_below_first_passes_and_long_files_are_held(
    session: AsyncSession, make_file: Any, env: tuple[PostgresQueue, Any], cloud_on: int
) -> None:
    _, app_state = env
    await make_agent_live(session)
    short, nodur, long_ = await make_file(), await make_file(), await make_file()
    await _completed(session, short, duration=cloud_on - 1.0)
    await _completed(session, nodur)
    await _completed(session, long_, duration=cloud_on + 1.0)

    _, outcomes = await enqueue_completed_reanalysis(session, app_state, cutoff=datetime.now(UTC))

    assert {o.file_id: o.outcome for o in outcomes} == {short.id: "queued", nodur.id: "queued", long_.id: "awaiting_cloud"}
    assert await _saq_priority(session, short) == _STAGE_PRIORITY + REANALYSIS_PRIORITY_OFFSET
    assert await _saq_priority(session, nodur) == _STAGE_PRIORITY + REANALYSIS_PRIORITY_OFFSET
    assert await _saq_count(session, long_) == 0, "a long file is never enqueued locally"
    row = await _cloud_row(session, long_)
    assert row is not None and row.status == CloudJobStatus.AWAITING.value
    assert long_.id in await _drainable(session), "the held long file enters the CUE-first then FIFO walk"


async def test_a_first_pass_job_dequeues_before_a_reanalysis_job_on_the_same_lane_even_after_a_bulk_move(
    session: AsyncSession,
    make_file: Any,
    env: tuple[PostgresQueue, Any],
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
) -> None:
    """The re-analysis job is enqueued FIRST (older), yet a later first-pass job is dequeued before it."""
    queue, app_state = env
    await make_agent_live(session)
    old = await make_file()
    await _completed(session, old, duration=60.0)
    _, outcomes = await enqueue_completed_reanalysis(session, app_state, cutoff=datetime.now(UTC))
    assert [o.outcome for o in outcomes] == ["queued"]
    fresh = await make_file()
    assert await enqueue_process_file(queue, fresh, "test-fileserver", "/models") is not None
    assert await _saq_priority(session, fresh) == _STAGE_PRIORITY

    # A bulk move of the analyze stage (the up/down buttons) keeps the offset instead of flattening it. The
    # move commits for real through stage_env's own engine (as the endpoint does): run inside the test's
    # outer transaction, its saq_jobs row locks would outlive the test and block the fixture's teardown.
    _, broker_sessions = stage_env
    for moved_to in (20, 90):
        async with broker_sessions() as own:
            await set_stage_priority(own, "analyze", moved_to)
            await own.commit()
        assert await _saq_priority(session, fresh) == moved_to
        assert await _saq_priority(session, old) == moved_to + REANALYSIS_PRIORITY_OFFSET

    first = await queue.dequeue(timeout=2.0)
    second = await queue.dequeue(timeout=2.0)
    assert first is not None and second is not None
    assert first.key == f"process_file:{fresh.id}"
    assert second.key == f"process_file:{old.id}"
    # Job.meta is a SAQ Job field: it is not in the kwargs the agent's worker receives, and the payload the
    # agent validates (extra="forbid") is the unchanged ProcessFilePayload.
    assert second.meta.get(REANALYSIS_META_KEY) is True
    assert "meta" not in second.kwargs and REANALYSIS_META_KEY not in second.kwargs
    assert ProcessFilePayload.model_validate(second.kwargs).file_id == old.id
    assert REANALYSIS_META_KEY not in first.meta


# --- AC4: SUCCEEDED row replaced; live work skipped -----------------------------------------------------


async def test_a_hold_replaces_a_succeeded_cloud_job_and_live_work_is_skipped_and_counted(
    session: AsyncSession, make_file: Any, env: tuple[PostgresQueue, Any], cloud_on: int
) -> None:
    queue, app_state = env
    await make_agent_live(session)
    succeeded, uploading, awaiting, live_local, live_long = [await make_file() for _ in range(5)]
    for f in (succeeded, uploading, awaiting, live_long):
        await _completed(session, f, duration=cloud_on + 60.0)
    await _completed(session, live_local, duration=60.0)
    old_id = uuid.uuid4()
    session.add(CloudJob(id=old_id, file_id=succeeded.id, status=CloudJobStatus.SUCCEEDED.value, attempts=2, backend_id="kueue-x64"))
    session.add(CloudJob(file_id=uploading.id, status=CloudJobStatus.UPLOADING.value))
    session.add(CloudJob(file_id=awaiting.id, status=CloudJobStatus.AWAITING.value))
    await session.commit()
    for f in (live_local, live_long):  # a live process_file job already holds the key (e.g. a first pass)
        assert await enqueue_process_file(queue, f, "test-fileserver", "/models") is not None

    plan, outcomes = await enqueue_completed_reanalysis(session, app_state, cutoff=datetime.now(UTC))

    assert {o.file_id: o.outcome for o in outcomes} == {
        succeeded.id: "awaiting_cloud",
        uploading.id: ROUTE_LIVE_CLOUD,
        awaiting.id: ROUTE_LIVE_CLOUD,
        live_local.id: ROUTE_LIVE_JOB,
        live_long.id: ROUTE_LIVE_JOB,
    }
    assert plan.counts()["A"][ROUTE_LIVE_CLOUD] == 2 and plan.counts()["A"][ROUTE_LIVE_JOB] == 2
    row = await _cloud_row(session, succeeded)
    assert row is not None
    assert (row.id != old_id, row.status, row.attempts, row.backend_id) == (True, CloudJobStatus.AWAITING.value, 0, None)
    assert succeeded.id in await _drainable(session), "the replaced hold is picked up by staging"
    assert (await _cloud_row(session, uploading)).status == CloudJobStatus.UPLOADING.value  # type: ignore[union-attr]
    assert await _saq_priority(session, live_local) == _STAGE_PRIORITY, "the live job was not touched"
    assert await _cloud_row(session, live_long) is None, "a file with a live local job is never held"


# --- AC5: idempotent, re-runnable, lost jobs re-driven ---------------------------------------------------


async def test_rerunning_with_the_same_cutoff_is_idempotent_and_picks_up_a_lost_job(
    session: AsyncSession, _db_connection: AsyncConnection, make_file: Any, env: tuple[PostgresQueue, Any], cloud_on: int
) -> None:
    queue, app_state = env
    await make_agent_live(session)
    short, long_, done_after = await make_file(), await make_file(), await make_file()
    await _completed(session, short, duration=60.0)
    await _completed(session, long_, duration=cloud_on + 60.0)
    await _completed(session, done_after, duration=60.0)
    cutoff = datetime.now(UTC)

    _, first = await enqueue_completed_reanalysis(session, app_state, cutoff=cutoff)
    assert sorted(o.outcome for o in first) == ["awaiting_cloud", "queued", "queued"]

    # done_after is re-analysed after the cutoff (and stores no embedding, e.g. it has no coarse window).
    await session.execute(
        update(AnalysisResult).where(AnalysisResult.file_id == done_after.id).values(analysis_completed_at=cutoff + timedelta(minutes=5))
    )
    await session.commit()

    _, second = await enqueue_completed_reanalysis(session, app_state, cutoff=cutoff)
    assert {o.file_id: o.outcome for o in second} == {short.id: "live_job", long_.id: ROUTE_LIVE_CLOUD}
    assert await _saq_count(session, short) == 1
    assert await session.scalar(select(func.count()).select_from(CloudJob).where(CloudJob.file_id == long_.id)) == 1

    # The short file's job is lost (a broker restart): the next run with the same cutoff re-enqueues it.
    async with queue.pool.connection() as conn:
        await conn.execute("DELETE FROM saq_jobs WHERE key = %s", (f"process_file:{short.id}",))
    _, third = await enqueue_completed_reanalysis(session, app_state, cutoff=cutoff)
    assert {o.file_id: o.outcome for o in third} == {short.id: "queued", long_.id: ROUTE_LIVE_CLOUD}
    assert await _saq_priority(session, short) == _STAGE_PRIORITY + REANALYSIS_PRIORITY_OFFSET


async def test_a_lost_reanalysis_job_is_redriven_by_recover_orphaned_work(
    session: AsyncSession, _db_connection: AsyncConnection, make_file: Any, env: tuple[PostgresQueue, Any]
) -> None:
    """The old completion does not satisfy the newer, lost obligation, so startup recovery re-enqueues it."""
    queue, app_state = env
    await make_agent_live(session)
    f = await make_file()
    await _completed(session, f, duration=60.0)
    _, outcomes = await enqueue_completed_reanalysis(session, app_state, cutoff=datetime.now(UTC))
    assert [o.outcome for o in outcomes] == ["queued"]
    async with queue.pool.connection() as conn:
        await conn.execute("DELETE FROM saq_jobs WHERE key = %s", (f"process_file:{f.id}",))

    maker = async_sessionmaker(_db_connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
    result = await recover_orphaned_work({"async_session": maker, "queue": queue, "task_router": app_state.task_router}, force=True)

    assert result["stages"]["process_file"]["reenqueued"] == 1
    assert await _saq_count(session, f) == 1


# --- AC6: the real PUT path replaces everything; a failed re-run keeps the completed row ----------------


def _put_body(*, coarse: int, bpm: float, offset: float, salt: int, embeddings: bool) -> dict[str, Any]:
    body: dict[str, Any] = {
        "bpm": bpm,
        "windows": [_window("coarse", i, i * 60.0, (i + 1) * 60.0, bpm=bpm) for i in range(coarse)],
        "subwindows": [
            {
                "window_index": 0,
                "sub_index": i,
                "start_sec": i * 15.0,
                "end_sec": i * 15.0 + 15.0,
                "mood_scores": [round(0.01 * (k + 1) + salt / 100, 6) for k in range(len(MOOD_ORDER))],
            }
            for i in range(coarse + 1)
        ],
        "beat_grid": {"beats": [to_stored_precision(offset + 0.5 * i) for i in range(1, 21)], "gaps": []},
    }
    if embeddings:
        vectors = {
            i: encode_embedding(np.random.default_rng(100 * salt + i).standard_normal(EMBEDDING_DIM).astype(np.float16)) for i in range(coarse)
        }
        body["embeddings"] = {**embeddings_payload(vectors), "model": EMBEDDING_MODEL}
    return body


async def test_completing_a_reanalysis_through_the_real_put_replaces_every_output_and_a_failed_rerun_keeps_the_row(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], env: tuple[PostgresQueue, Any]
) -> None:
    agent, token = seed_test_agent
    _, app_state = env
    await make_agent_live(session, agent.id)
    f = await _seed_agent_file(session, agent.id)
    fid = f.id  # expire_all below would turn every later f.id into a lazy load

    async with _make_client(session, token) as ac:
        # The pre-2026.11.2 analysis: windows, sub-windows and a grid, but no embeddings -> bucket A.
        r = await ac.put(f"/api/internal/agent/analysis/{fid}", json=_put_body(coarse=2, bpm=120.0, offset=0.0, salt=1, embeddings=False))
        assert r.status_code == 200, r.text
        await session.execute(update(AnalysisResult).where(AnalysisResult.file_id == fid).values(analysis_completed_at=_day_ago()))
        await session.commit()
        cutoff = datetime.now(UTC)

        _, outcomes = await enqueue_completed_reanalysis(session, app_state, cutoff=cutoff)
        assert [(o.file_id, o.bucket, o.outcome) for o in outcomes] == [(fid, "A", "queued")]

        # The re-analysis result arrives through the same PUT.
        r = await ac.put(f"/api/internal/agent/analysis/{fid}", json=_put_body(coarse=4, bpm=99.0, offset=0.25, salt=2, embeddings=True))
        assert r.status_code == 200, r.text

        session.expire_all()
        windows = (
            (await session.execute(select(AnalysisWindow).where(AnalysisWindow.file_id == fid).order_by(AnalysisWindow.window_index))).scalars().all()
        )
        assert [(w.window_index, w.bpm) for w in windows] == [(0, 99.0), (1, 99.0), (2, 99.0), (3, 99.0)]
        subs = (await session.execute(select(AnalysisSubwindow).where(AnalysisSubwindow.file_id == fid))).scalars().all()
        assert len(subs) == 5
        grid = (await session.execute(select(AnalysisBeatGrid).where(AnalysisBeatGrid.file_id == fid))).scalar_one()
        assert grid.beats[0] == to_stored_precision(0.75)
        stored = await load_embeddings(session, fid, EMBEDDING_MODEL)
        assert sorted(stored) == [0, 1, 2, 3]
        row = (await session.execute(select(AnalysisResult).where(AnalysisResult.file_id == fid))).scalar_one()
        assert row.bpm == 99.0 and row.analysis_completed_at is not None and row.failed_at is None
        completed_at = row.analysis_completed_at

        # Re-running the producer with the same cutoff does not pick the file again.
        plan = await plan_completed_reanalysis(session, cutoff=cutoff)
        assert fid not in {c.file.id for c, _ in plan.routed}

        # A later re-run that fails leaves the completed row and its outputs intact (phaze-ts1d).
        r = await ac.post(f"/api/internal/agent/analysis/{fid}/failed", json={"reason": "error", "error": "analysis child exited 1 without a result"})
        assert r.status_code == 200, r.text
    session.expire_all()
    row = (await session.execute(select(AnalysisResult).where(AnalysisResult.file_id == fid))).scalar_one()
    assert (row.analysis_completed_at, row.failed_at, row.error_message, row.bpm) == (completed_at, None, None, 99.0)
    assert len(await load_embeddings(session, fid, EMBEDDING_MODEL)) == 4


async def _seed_agent_file(session: AsyncSession, agent_id: str) -> FileRecord:
    from phaze.models.file import FileRecord

    fid = uuid.uuid4()
    record = FileRecord(
        id=fid,
        agent_id=agent_id,
        sha256_hash=fid.hex + fid.hex,
        original_path=f"/test/music/{fid}.mp3",
        original_filename=f"{fid}.mp3",
        current_path=f"/test/music/{fid}.mp3",
        file_type="mp3",
        file_size=1024,
    )
    session.add(record)
    await session.commit()
    return record


# --- The candidacy clause (dispatcher conditions b and c) -----------------------------------------------


async def test_the_drain_offers_a_reanalysis_hold_and_a_newer_terminal_analysis_still_disqualifies(session: AsyncSession, make_file: Any) -> None:
    """Attempt-relative candidacy: an analysis OLDER than the hold does not disqualify it; one at or after it does.

    Also pins the first-pass population: a held file with no analysis, or with only a partial (in-progress)
    row, is drainable exactly as before; one that completed or failed after its hold, or is force-skipped,
    is not -- and the count card agrees with the drain on every row.
    """
    # "At the hold": Postgres now() is frozen at the test transaction's start, which is exactly the
    # created_at every hold below gets. DB time, as put_analysis stamps it -- host time can trail the
    # container's clock and read as OLDER than the hold.
    later = func.now()
    cases: dict[str, tuple[FileRecord, bool]] = {}

    async def held(name: str, drainable: bool, **analysis: Any) -> None:
        f = await make_file()
        if analysis:
            session.add(AnalysisResult(file_id=f.id, **analysis))
            await session.commit()
        await hold_awaiting_cloud(session, f)
        await session.commit()
        cases[name] = (f, drainable)

    await held("first pass, no analysis", True)
    await held("first pass, partial row", True, coarse_windows_analyzed=1, coarse_windows_total=4)
    await held("re-analysis of an old completion", True, analysis_completed_at=_day_ago())
    await held("re-analysis of an old child death", True, failed_at=_day_ago(), error_message=_CHILD_DIED)
    await held("completed at the hold", False, analysis_completed_at=later)
    await held("failed at the hold", False, failed_at=later, error_message="error: x")
    skipped = await make_file()
    session.add(AnalysisResult(file_id=skipped.id, analysis_completed_at=_day_ago()))
    session.add(StageSkip(file_id=skipped.id, stage="analyze", reason="Proceed without analysis"))
    await session.commit()
    await hold_awaiting_cloud(session, skipped)
    await session.commit()
    cases["force-skipped"] = (skipped, False)

    drainable = await _drainable(session)
    for name, (f, expected) in cases.items():
        assert (f.id in drainable) is expected, name
    assert await get_awaiting_cloud_count(session) == sum(1 for _, ok in cases.values() if ok), "the card counts exactly what the drain offers"


async def test_the_existing_incomplete_coverage_backfill_hold_over_a_completed_file_now_drains(
    session: AsyncSession, make_file: Any, env: tuple[PostgresQueue, Any], cloud_on: int
) -> None:
    """The latent defect: ``reenqueue-incomplete-analyses`` held completed long files the drain never offered."""
    _, app_state = env
    f = await make_file()
    session.add(
        AnalysisResult(
            file_id=f.id,
            analysis_completed_at=_day_ago(),
            fine_windows_analyzed=60,
            fine_windows_total=240,
            coarse_windows_analyzed=30,
            coarse_windows_total=30,
        )
    )
    session.add(FileMetadata(file_id=f.id, duration=cloud_on + 60.0))
    session.add(CloudJob(file_id=f.id, status=CloudJobStatus.FAILED.value, attempts=3))  # a surviving terminal row
    await session.commit()

    outcomes = await enqueue_incomplete_reanalysis(session, app_state)

    assert [o.outcome for o in outcomes] == ["awaiting_cloud"]
    row = await _cloud_row(session, f)
    assert row is not None and (row.status, row.attempts) == (CloudJobStatus.AWAITING.value, 0)
    assert f.id in await _drainable(session)


# --- edges: argument guards, broker-table absence, offline owner ----------------------------------------


async def test_a_limit_below_one_is_refused(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        await plan_completed_reanalysis(session, cutoff=datetime.now(UTC), limit=0)


async def test_an_offline_owner_is_reported_no_active_agent_through_on_outcome(
    session: AsyncSession, make_file: Any, env: tuple[PostgresQueue, Any]
) -> None:
    """The conftest-seeded owner is never seen, so nothing routes; each outcome still reaches the callback."""
    _, app_state = env
    f = await make_file()
    await _completed(session, f, duration=60.0)
    seen: list[ReanalysisOutcome] = []

    _, outcomes = await enqueue_completed_reanalysis(session, app_state, cutoff=datetime.now(UTC), on_outcome=seen.append)

    assert [(o.file_id, o.bucket, o.outcome) for o in outcomes] == [(f.id, "A", "no_active_agent")]
    assert seen == outcomes
    assert await _saq_count(session, f) == 0


# --- phaze-d164i: a file whose audio ends early routes by what decodes -------------------------------------


async def test_a_truncated_file_routes_by_its_decodable_length_and_an_intact_one_by_the_estimate(
    session: AsyncSession, make_file: Any, cloud_on: int
) -> None:
    short, long_ = cloud_on - 1.0, cloud_on + 1.0
    # (metadata.duration, decodable_duration_sec, route); "no row" = no metadata row at all.
    cases: list[tuple[float | str | None, float | None, str]] = [
        (long_, short, "local"),  # over-estimate
        (short, long_, "cloud"),  # under-estimate
        (None, long_, "cloud"),  # metadata row without a duration
        ("no row", long_, "cloud"),
        (long_, None, "cloud"),  # intact files: unchanged
        (short, None, "local"),
        (None, None, "local"),
    ]
    expected: dict[uuid.UUID, tuple[float | None, str]] = {}
    for estimate, decodable, route in cases:
        file = await make_file()
        session.add(AnalysisResult(file_id=file.id, analysis_completed_at=_day_ago(), decodable_duration_sec=decodable))
        stored = None if estimate == "no row" else cast("float | None", estimate)
        if estimate != "no row":
            session.add(FileMetadata(file_id=file.id, duration=stored))
        expected[file.id] = (decodable if decodable is not None else stored, route)
    await session.commit()

    plan = await plan_completed_reanalysis(session, cutoff=datetime.now(UTC))

    assert {c.file.id: (c.duration, route) for c, route in plan.routed} == expected


# --- phaze-zy3jk: --stale-beat-grid (bucket C), bounded below by --since ------------------------------------


_DEFAULT_SINCE = datetime(2026, 12, 2, tzinfo=UTC)


async def test_stale_beat_grid_selects_embedded_analyses_in_the_window_and_nothing_a_first_run_selects(
    session: AsyncSession, make_file: Any, env: tuple[PostgresQueue, Any], cloud_on: int
) -> None:
    """Bucket C is completed-in-[since, cutoff) WITH an embedding; it is disjoint from buckets A and B."""
    cutoff = datetime(2026, 12, 15, 2, 5, tzinfo=UTC)
    c_short, c_long = await make_file(), await make_file()
    await _completed(session, c_short, at=datetime(2026, 12, 9, tzinfo=UTC), embedding=True, duration=60.0)
    await _completed(session, c_long, at=_DEFAULT_SINCE, embedding=True, duration=float(cloud_on))  # lower bound is inclusive
    pre_release = await make_file()
    await _completed(session, pre_release, at=_DEFAULT_SINCE - timedelta(seconds=1), embedding=True)  # analysed before 2026.12.0
    at_cutoff = await make_file()
    await _completed(session, at_cutoff, at=cutoff, embedding=True)  # the 2026.12.3 deploy: already has the fixes
    re_analysed = await make_file()
    await _completed(session, re_analysed, at=cutoff + timedelta(hours=3), embedding=True)  # what phaze-dqwcv already redid
    no_embedding = await make_file()  # bucket A: phaze-dqwcv's, not this selector's
    await _completed(session, no_embedding, at=datetime(2026, 12, 9, tzinfo=UTC))
    failed = await make_file()
    await _failed(session, failed, at=datetime(2026, 12, 9, tzinfo=UTC))
    applied = await make_file()
    await _completed(session, applied, at=datetime(2026, 12, 9, tzinfo=UTC), embedding=True)
    session.add(RenameProposal(file_id=applied.id, proposed_filename="x.mp3", confidence=0.9, status=ProposalStatus.EXECUTED))
    skipped = await make_file()
    await _completed(session, skipped, at=datetime(2026, 12, 9, tzinfo=UTC), embedding=True)
    session.add(StageSkip(file_id=skipped.id, stage="analyze", reason="Proceed without analysis"))
    await session.commit()

    plan = await plan_completed_reanalysis(session, cutoff=cutoff, stale_beat_grid=True)
    first_run = await plan_completed_reanalysis(session, cutoff=cutoff)

    assert {c.file.id: (c.bucket, route) for c, route in plan.routed} == {c_short.id: ("C", ROUTE_LOCAL), c_long.id: ("C", ROUTE_CLOUD)}
    assert {c.file.id for c, _ in first_run.routed} == {no_embedding.id, failed.id}, "A and B never pick an embedded file"
    lines = plan.lines()
    assert lines[0].startswith("bucket C") and "local=1 cloud=1 in_cloud_pipeline=0 live_job=0" in lines[0]
    assert "total: 2 file(s)" in lines[1]
    assert await session.scalar(select(func.count()).select_from(CloudJob)) == 0, "the dry run wrote nothing"


async def test_since_widens_the_window_and_is_validated(session: AsyncSession, make_file: Any, env: tuple[PostgresQueue, Any]) -> None:
    cutoff = datetime(2026, 12, 15, 2, 5, tzinfo=UTC)
    older = await make_file()
    await _completed(session, older, at=datetime(2026, 11, 20, tzinfo=UTC), embedding=True)

    default = await plan_completed_reanalysis(session, cutoff=cutoff, stale_beat_grid=True)
    widened = await plan_completed_reanalysis(session, cutoff=cutoff, stale_beat_grid=True, since=datetime(2026, 11, 1, tzinfo=UTC))

    assert [c.file.id for c, _ in default.routed] == []
    assert [c.file.id for c, _ in widened.routed] == [older.id]
    with pytest.raises(ValueError, match="since must be timezone-aware"):
        await plan_completed_reanalysis(session, cutoff=cutoff, stale_beat_grid=True, since=datetime(2026, 11, 1))
    with pytest.raises(ValueError, match="since must be before cutoff"):
        await plan_completed_reanalysis(session, cutoff=cutoff, stale_beat_grid=True, since=cutoff)
    with pytest.raises(ValueError, match="only to the stale-beat-grid selector"):
        await plan_completed_reanalysis(session, cutoff=cutoff, since=datetime(2026, 11, 1, tzinfo=UTC))


async def test_stale_beat_grid_apply_queues_below_first_passes_and_a_rerun_requeues_nothing(
    session: AsyncSession, make_file: Any, env: tuple[PostgresQueue, Any], cloud_on: int
) -> None:
    _, app_state = env
    await make_agent_live(session)
    cutoff = datetime.now(UTC)
    local, long_ = await make_file(), await make_file()
    await _completed(session, local, embedding=True, duration=60.0)
    await _completed(session, long_, embedding=True, duration=cloud_on + 60.0)

    _, first = await enqueue_completed_reanalysis(session, app_state, cutoff=cutoff, stale_beat_grid=True, since=_DEFAULT_SINCE)
    _, second = await enqueue_completed_reanalysis(session, app_state, cutoff=cutoff, stale_beat_grid=True, since=_DEFAULT_SINCE)

    assert {o.file_id: (o.bucket, o.outcome) for o in first} == {local.id: ("C", "queued"), long_.id: ("C", "awaiting_cloud")}
    assert await _saq_priority(session, local) == _STAGE_PRIORITY + REANALYSIS_PRIORITY_OFFSET
    assert await _saq_count(session, local) == 1
    assert {o.file_id: o.outcome for o in second} == {local.id: ROUTE_LIVE_JOB, long_.id: ROUTE_LIVE_CLOUD}, "already-queued files are skipped"
    assert await _saq_count(session, local) == 1


async def test_cancel_removes_a_bucket_c_hold(session: AsyncSession, make_file: Any, env: tuple[PostgresQueue, Any], cloud_on: int) -> None:
    _, app_state = env
    await make_agent_live(session)
    held = await make_file()
    await _completed(session, held, embedding=True, duration=cloud_on + 60.0)
    await enqueue_completed_reanalysis(session, app_state, cutoff=datetime.now(UTC), stale_beat_grid=True, since=_DEFAULT_SINCE)
    assert (await _cloud_row(session, held)) is not None

    plan, result = await cancel_completed_reanalysis(session)

    assert held.id in plan.holds and result.holds_released == 1
    assert await _cloud_row(session, held) is None
