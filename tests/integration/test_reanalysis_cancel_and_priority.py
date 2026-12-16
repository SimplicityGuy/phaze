"""phaze-3wvoz: aborting a re-analysis run, and keeping it behind first passes through re-drive and spill.

Real Postgres, the real SAQ broker with its production hooks, the real producer, the real
``recover_orphaned_work`` and the real ``LocalBackend.dispatch`` (what the drain calls to spill a file).
Every write here COMMITS (``committed_db``): cancel commits per chunk and takes advisory locks, and the
broker writes on its own connection, so one shared rolled-back transaction would not exercise either.
Postgres ``now()`` therefore advances between transactions, as in production. A terminal analysis seeded as
NEWER than a hold is stamped with ``func.now()``, as ``report_analysis_failed`` does: the database clock runs
ahead of the host's, so a host timestamp taken just after the hold can read as older than it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
import uuid

import pytest
from sqlalchemy import func, select, text

from phaze import cli
from phaze.config import get_settings
from phaze.config_backends import ComputeBackend, LocalBackend as LocalBackendConfig
from phaze.models.analysis import AnalysisEmbedding, AnalysisResult
from phaze.models.cloud_job import CloudJob, CloudJobStatus
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.scheduling_ledger import SchedulingLedger
from phaze.runtime_config import current as current_runtime_config
from phaze.schemas.agent_tasks import ProcessFilePayload
from phaze.services.analysis_attempt import try_lock_analysis_attempt
from phaze.services.analysis_embeddings import EMBEDDING_DIM, EMBEDDING_MODEL
from phaze.services.analysis_enqueue import enqueue_process_file
from phaze.services.backends import LocalBackend, hold_awaiting_cloud
from phaze.services.reanalysis_backfill import cancel_completed_reanalysis, enqueue_completed_reanalysis, plan_reanalysis_cancel
from phaze.tasks._shared.stage_control import REANALYSIS_META_KEY, REANALYSIS_PRIORITY_OFFSET
from phaze.tasks.recovery_backfill import backfill_ledger_from_saq_jobs
from phaze.tasks.reenqueue import recover_orphaned_work
from tests._queue_fakes import seed_active_agent


if TYPE_CHECKING:
    from saq.queue.postgres import PostgresQueue
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

    from phaze.config import ControlSettings


pytestmark = pytest.mark.integration

_STAGE_PRIORITY = 50  # what stage_env seeds into pipeline_stage_control
_REANALYSIS_PRIORITY = _STAGE_PRIORITY + REANALYSIS_PRIORITY_OFFSET
_CHILD_DIED = "error: analysis child exited with signal 9 (SIGKILL) without a result"
_AGENT = "nox"
_SHORT = 60.0


class _World:
    """A committed database, the real broker, and the file-server agent every file belongs to."""

    def __init__(self, queue: PostgresQueue, maker: async_sessionmaker[AsyncSession]) -> None:
        self.queue = queue
        self.maker = maker
        self.router = SimpleNamespace(queue_for=lambda *_args: queue)
        self.app_state = SimpleNamespace(task_router=self.router)
        self.long = current_runtime_config().cloud_route_threshold_sec + 60.0

    async def file(self, *, duration: float = _SHORT, completed: bool = False, failed: str | None = None, embedding: bool = False) -> FileRecord:
        fid = uuid.uuid4()
        record = FileRecord(
            id=fid,
            agent_id=_AGENT,
            sha256_hash=fid.hex + fid.hex,
            original_path=f"/test/music/{fid}.mp3",
            original_filename=f"{fid}.mp3",
            current_path=f"/test/music/{fid}.mp3",
            file_type="mp3",
            file_size=1024,
        )
        day_ago = datetime.now(UTC) - timedelta(days=1)
        async with self.maker() as session:
            session.add(record)
            await session.flush()
            session.add(FileMetadata(file_id=fid, duration=duration))
            if completed:
                session.add(AnalysisResult(file_id=fid, analysis_completed_at=day_ago, bpm=120.0))
            if failed is not None:
                session.add(AnalysisResult(file_id=fid, failed_at=day_ago, error_message=failed))
            if embedding:
                session.add(
                    AnalysisEmbedding(file_id=fid, model=EMBEDDING_MODEL, window_index=0, dim=EMBEDDING_DIM, vector=b"\x00" * (2 * EMBEDDING_DIM))
                )
            await session.commit()
        return record

    async def first_pass_job(self) -> FileRecord:
        record = await self.file()
        assert await enqueue_process_file(self.queue, record, _AGENT, "/models") is not None
        return record

    async def hold(self, record: FileRecord) -> None:
        """A cloud hold exactly as the first-pass writers take one (no delete of any older row)."""
        async with self.maker() as session:
            await hold_awaiting_cloud(session, record)
            await session.commit()

    async def reanalyze(self, *records: FileRecord) -> dict[uuid.UUID, str]:
        """The real producer, restricted to ``records``."""
        async with self.maker() as session:
            _, outcomes = await enqueue_completed_reanalysis(session, self.app_state, cutoff=datetime.now(UTC), file_ids=[r.id for r in records])
        return {o.file_id: o.outcome for o in outcomes}

    async def lose_job(self, record: FileRecord) -> None:
        """A broker loss: the row vanishes, no terminal callback runs, the ledger row stays."""
        async with self.queue.pool.connection() as conn:
            await conn.execute("DELETE FROM saq_jobs WHERE key = %s", (f"process_file:{record.id}",))

    async def set_status(self, record: FileRecord, status: str) -> None:
        async with self.queue.pool.connection() as conn:
            await conn.execute("UPDATE saq_jobs SET status = %s WHERE key = %s", (status, f"process_file:{record.id}"))

    async def jobs(self) -> dict[str, tuple[str, int]]:
        async with self.maker() as session:
            rows = await session.execute(text("SELECT key, status, priority FROM saq_jobs WHERE queue = :q"), {"q": self.queue.name})
            return {key: (status, priority) for key, status, priority in rows.all()}

    async def ledger(self) -> dict[str, dict[str, Any]]:
        async with self.maker() as session:
            return {row.key: row.payload for row in (await session.scalars(select(SchedulingLedger))).all()}

    async def cloud_rows(self) -> dict[uuid.UUID, str]:
        async with self.maker() as session:
            return {row.file_id: row.status for row in (await session.scalars(select(CloudJob))).all()}

    async def recover(self) -> dict[str, Any]:
        return await recover_orphaned_work({"async_session": self.maker, "queue": self.queue, "task_router": self.router}, force=True)

    async def assert_first_pass_dequeues_first(self, reanalysis: FileRecord, first_pass: FileRecord) -> None:
        """The re-analysis job is the OLDER row, and the real SAQ dequeue still takes the first pass first."""
        first = await self.queue.dequeue(timeout=2.0)
        second = await self.queue.dequeue(timeout=2.0)
        assert first is not None and second is not None
        assert (first.key, second.key) == (f"process_file:{first_pass.id}", f"process_file:{reanalysis.id}")
        assert second.meta.get(REANALYSIS_META_KEY) is True
        assert REANALYSIS_META_KEY not in first.meta
        # The agent validates kwargs with extra="forbid": the ledger's mark must never reach them.
        assert REANALYSIS_META_KEY not in second.kwargs
        assert ProcessFilePayload.model_validate(second.kwargs).file_id == reanalysis.id


@pytest.fixture
async def world(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    stage_env: tuple[PostgresQueue, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> _World:
    _, maker = committed_db
    queue, _ = stage_env
    queue.ledger_sessionmaker = maker
    settings = cast("ControlSettings", get_settings())
    compute = ComputeBackend(kind="compute", id="a1", rank=10, cap=2, agent_ref="cloud-1", scratch_dir="/scratch", push_host="a1.push")
    monkeypatch.setattr(settings, "backends", [compute, LocalBackendConfig(kind="local", id="local", rank=99, cap=1)])
    async with maker() as session:
        await seed_active_agent(session, _AGENT, kind="fileserver")
    return _World(queue, maker)


# --- AC1: cancel -----------------------------------------------------------------------------------------


async def _seed_mixed_run(w: _World) -> dict[str, FileRecord]:
    """Every kind of re-analysis work next to its first-pass (or not-ours) look-alike."""
    f: dict[str, FileRecord] = {}
    # Re-analysis, through the real producer.
    f["re_queued"] = await w.file(completed=True)
    f["re_lost"] = await w.file(completed=True)
    f["re_held_a"] = await w.file(duration=w.long, completed=True)
    f["re_held_b"] = await w.file(duration=w.long, failed=_CHILD_DIED)
    f["re_active"] = await w.file(completed=True)
    f["re_cloud_running"] = await w.file(duration=w.long, completed=True)
    outcomes = await w.reanalyze(*f.values())
    assert sorted(outcomes.values()) == ["awaiting_cloud"] * 3 + ["queued"] * 3
    await w.lose_job(f["re_lost"])
    await w.set_status(f["re_active"], "active")
    async with w.maker() as session:
        await session.execute(text("UPDATE cloud_job SET status = 'running' WHERE file_id = :f"), {"f": f["re_cloud_running"].id})
        await session.commit()
    # First-pass work, and holds that are not this producer's.
    f["fp_queued"] = await w.first_pass_job()
    f["fp_lost"] = await w.first_pass_job()
    await w.lose_job(f["fp_lost"])
    f["fp_held"] = await w.file(duration=w.long)
    await w.hold(f["fp_held"])
    # A first pass that failed AFTER its hold was taken: the terminal row is newer than the hold.
    f["fp_held_then_failed"] = await w.file(duration=w.long)
    await w.hold(f["fp_held_then_failed"])
    async with w.maker() as session:
        session.add(AnalysisResult(file_id=f["fp_held_then_failed"].id, failed_at=func.now(), error_message=_CHILD_DIED))
        await session.commit()
    # An older completion that already has an embedding is in neither bucket: not a hold this producer writes.
    f["other_hold_with_embedding"] = await w.file(duration=w.long, completed=True, embedding=True)
    await w.hold(f["other_hold_with_embedding"])
    return f


async def test_cancel_dry_run_counts_then_apply_removes_only_reanalysis_work(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Through the real CLI runner. Dry run: counts, nothing written. Apply: re-analysis work only."""
    w = world
    f = await _seed_mixed_run(w)
    key = {name: f"process_file:{record.id}" for name, record in f.items()}
    monkeypatch.setattr(cli, "async_session", w.maker)
    before = (await w.jobs(), await w.ledger(), await w.cloud_rows())

    assert await cli._run_cancel_reanalysis(apply=False) == 0

    out = capsys.readouterr().out
    assert "to remove: queued_jobs=1 lost_obligations=1 cloud_holds=2" in out
    assert "left running: active_jobs=1 holds_under_active_job=0 cloud_in_flight=1" in out
    assert "DRY RUN: nothing written" in out
    assert (await w.jobs(), await w.ledger(), await w.cloud_rows()) == before

    assert await cli._run_cancel_reanalysis(apply=True) == 0

    out = capsys.readouterr().out
    assert "removed: queued_jobs=1 ledger_rows=2 cloud_holds=2 busy_skipped=0" in out
    assert "re-run --cancel" in out
    jobs, ledger, cloud = await w.jobs(), await w.ledger(), await w.cloud_rows()
    assert set(jobs) == {key["re_active"], key["fp_queued"]}
    assert jobs[key["fp_queued"]] == ("queued", _STAGE_PRIORITY)
    assert set(ledger) == {key["re_active"], key["fp_queued"], key["fp_lost"]}
    assert cloud == {
        f["re_cloud_running"].id: CloudJobStatus.RUNNING.value,
        f["fp_held"].id: CloudJobStatus.AWAITING.value,
        f["fp_held_then_failed"].id: CloudJobStatus.AWAITING.value,
        f["other_hold_with_embedding"].id: CloudJobStatus.AWAITING.value,
    }
    # The abort holds: recovery re-drives the lost FIRST pass and nothing the cancel removed.
    await w.recover()
    assert set(await w.jobs()) == {key["re_active"], key["fp_queued"], key["fp_lost"]}
    # And a second cancel finds nothing.
    async with w.maker() as session:
        again = await plan_reanalysis_cancel(session)
    assert again.file_ids == []


async def test_cancel_skips_a_file_whose_analysis_lock_is_held_and_exits_nonzero(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    w = world
    locked, free = await w.file(completed=True), await w.file(completed=True)
    await w.reanalyze(locked, free)
    monkeypatch.setattr(cli, "async_session", w.maker)

    async with w.maker() as other:
        assert await try_lock_analysis_attempt(other, f"process_file:{locked.id}")
        assert await cli._run_cancel_reanalysis(apply=True) == 1
        await other.rollback()

    assert "busy_skipped=1" in capsys.readouterr().out
    assert set(await w.jobs()) == {f"process_file:{locked.id}"}
    assert set(await w.ledger()) == {f"process_file:{locked.id}"}


async def test_cancel_keeps_a_hold_whose_local_job_is_running_and_removes_a_spilled_queued_one(world: _World) -> None:
    """A spilled re-analysis keeps its (inert) awaiting row: queued, both go; running, both stay."""
    w = world
    queued, running = await w.file(duration=w.long, completed=True), await w.file(duration=w.long, completed=True)
    await w.reanalyze(queued, running)
    for record in (queued, running):
        async with w.maker() as session:
            assert await LocalBackend(id="local", rank=99, cap=2).dispatch(record, session, cast("Any", w.router))
            await session.commit()
    await w.set_status(running, "active")

    async with w.maker() as session:
        plan, result = await cancel_completed_reanalysis(session)

    assert (plan.holds_under_active_job, plan.active_jobs) == (1, 1)
    assert (result.jobs_removed, result.obligations_removed, result.holds_released, result.busy) == (1, 1, 1, 0)
    assert set(await w.jobs()) == {f"process_file:{running.id}"}
    assert await w.cloud_rows() == {running.id: CloudJobStatus.AWAITING.value}


async def test_cancel_releases_a_hold_without_touching_a_first_pass_job_queued_for_the_same_file(world: _World) -> None:
    """The file is in the cancel set (its hold), but the job on its key is not marked: job and obligation stay."""
    w = world
    both = await w.file(duration=w.long, completed=True)
    assert await w.reanalyze(both) == {both.id: "awaiting_cloud"}
    assert await enqueue_process_file(w.queue, both, _AGENT, "/models") is not None

    async with w.maker() as session:
        _, result = await cancel_completed_reanalysis(session)

    assert (result.jobs_removed, result.obligations_removed, result.holds_released) == (0, 0, 1)
    key = f"process_file:{both.id}"
    assert await w.jobs() == {key: ("queued", _STAGE_PRIORITY)}
    assert set(await w.ledger()) == {key}


# --- AC2: the priority band survives re-drive and spill ---------------------------------------------------


@pytest.mark.parametrize("losses", [1, 2])
async def test_a_redriven_reanalysis_job_keeps_its_band_and_a_first_pass_dequeues_first(world: _World, losses: int) -> None:
    """Lost once, or lost again after recovery: the mark lives on the ledger, so it survives each re-drive."""
    w = world
    old = await w.file(completed=True)
    assert await w.reanalyze(old) == {old.id: "queued"}
    key = f"process_file:{old.id}"
    assert (await w.ledger())[key][REANALYSIS_META_KEY] is True

    for _ in range(losses):
        await w.lose_job(old)
        assert (await w.recover())["stages"]["process_file"]["reenqueued"] == 1
        assert (await w.jobs())[key] == ("queued", _REANALYSIS_PRIORITY)

    fresh = await w.first_pass_job()
    assert REANALYSIS_META_KEY not in (await w.ledger())[f"process_file:{fresh.id}"]
    await w.assert_first_pass_dequeues_first(old, fresh)


async def test_a_redriven_first_pass_job_stays_at_first_pass_priority(world: _World) -> None:
    w = world
    fresh = await w.first_pass_job()
    await w.lose_job(fresh)

    assert (await w.recover())["stages"]["process_file"]["reenqueued"] == 1

    assert (await w.jobs())[f"process_file:{fresh.id}"] == ("queued", _STAGE_PRIORITY)


async def test_the_startup_ledger_backfill_carries_the_mark_from_the_live_job(world: _World) -> None:
    """A ledger row rebuilt from ``saq_jobs`` (the hook's write was missed) must keep the band too."""
    w = world
    old = await w.file(completed=True)
    await w.reanalyze(old)
    async with w.maker() as session:
        await session.execute(text("DELETE FROM scheduling_ledger"))
        await backfill_ledger_from_saq_jobs(session)
        await session.commit()
    await w.lose_job(old)

    await w.recover()

    assert (await w.jobs())[f"process_file:{old.id}"] == ("queued", _REANALYSIS_PRIORITY)


@pytest.mark.parametrize("terminal", ["completed", "failed"])
async def test_a_spent_budget_reanalysis_spilled_to_local_keeps_its_band_through_a_later_loss(world: _World, terminal: str) -> None:
    """``LocalBackend.dispatch`` is the drain's spill: a re-analysis hold with a spent cloud budget goes local."""
    w = world
    old = await w.file(duration=w.long, completed=terminal == "completed", failed=_CHILD_DIED if terminal == "failed" else None)
    assert await w.reanalyze(old) == {old.id: "awaiting_cloud"}
    async with w.maker() as session:
        await hold_awaiting_cloud(session, old, attempts=get_settings().cloud_submit_max_attempts)  # type: ignore[attr-defined]
        await session.commit()

    async with w.maker() as session:
        assert await LocalBackend(id="local", rank=99, cap=1).dispatch(old, session, cast("Any", w.router))
        await session.commit()

    key = f"process_file:{old.id}"
    assert (await w.jobs())[key] == ("queued", _REANALYSIS_PRIORITY)
    fresh = await w.first_pass_job()
    await w.assert_first_pass_dequeues_first(old, fresh)
    # The spilled job's obligation carries the mark as well.
    assert (await w.ledger())[key][REANALYSIS_META_KEY] is True


@pytest.mark.parametrize("failed_after_hold", [False, True])
async def test_a_first_pass_file_spilled_to_local_stays_at_first_pass_priority(world: _World, failed_after_hold: bool) -> None:
    w = world
    fresh = await w.file(duration=w.long)
    await w.hold(fresh)
    if failed_after_hold:
        async with w.maker() as session:
            session.add(AnalysisResult(file_id=fresh.id, failed_at=func.now(), error_message=_CHILD_DIED))
            await session.commit()

    async with w.maker() as session:
        assert await LocalBackend(id="local", rank=99, cap=1).dispatch(fresh, session, cast("Any", w.router))
        await session.commit()

    assert (await w.jobs())[f"process_file:{fresh.id}"] == ("queued", _STAGE_PRIORITY)
    assert REANALYSIS_META_KEY not in (await w.ledger())[f"process_file:{fresh.id}"]


# --- phaze-zy3jk: the hold-origin marker (migration 102) -------------------------------------------------


async def _reanalysis_mark(w: _World, record: FileRecord) -> bool | None:
    async with w.maker() as session:
        return await session.scalar(select(CloudJob.reanalysis).where(CloudJob.file_id == record.id))


async def test_cancel_releases_a_marked_bucket_c_hold_and_leaves_an_unmarked_hold_on_an_embedded_file(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both directions: the producer's own hold over an embedded analysis goes; another writer's hold over the same shape stays."""
    w = world
    ours = await w.file(duration=w.long, completed=True, embedding=True)
    theirs = await w.file(duration=w.long, completed=True, embedding=True)
    await w.hold(theirs)  # a plain hold writer: marker false
    async with w.maker() as session:
        _, outcomes = await enqueue_completed_reanalysis(
            session, w.app_state, cutoff=datetime.now(UTC), file_ids=[ours.id], stale_beat_grid=True, since=datetime(2026, 1, 1, tzinfo=UTC)
        )
    assert {o.file_id: (o.bucket, o.outcome) for o in outcomes} == {ours.id: ("C", "awaiting_cloud")}
    assert await _reanalysis_mark(w, ours) is True
    assert await _reanalysis_mark(w, theirs) is False
    monkeypatch.setattr(cli, "async_session", w.maker)

    assert await cli._run_cancel_reanalysis(apply=True) == 0

    assert await w.cloud_rows() == {theirs.id: CloudJobStatus.AWAITING.value}


async def test_a_plain_hold_over_a_marked_row_clears_the_marker_and_a_producer_hold_of_a_bucket_a_file_is_marked(world: _World) -> None:
    w = world
    a_file = await w.file(duration=w.long, completed=True)
    await w.reanalyze(a_file)
    assert await _reanalysis_mark(w, a_file) is True
    await w.hold(a_file)  # a first-pass writer re-stamps the same row
    assert await _reanalysis_mark(w, a_file) is False


async def test_a_spill_back_to_awaiting_keeps_the_marker(world: _World) -> None:
    """The spill path returns the SAME chain to ``awaiting``: it must not forget the chain was a re-analysis."""
    w = world
    f = await w.file(duration=w.long, completed=True, embedding=True)
    async with w.maker() as session:
        await enqueue_completed_reanalysis(
            session, w.app_state, cutoff=datetime.now(UTC), file_ids=[f.id], stale_beat_grid=True, since=datetime(2026, 1, 1, tzinfo=UTC)
        )
    async with w.maker() as session:
        await session.execute(text("UPDATE cloud_job SET status = 'uploading' WHERE file_id = :f"), {"f": f.id})
        await hold_awaiting_cloud(session, f, attempts=1, expect_status=[CloudJobStatus.UPLOADING.value])
        await session.commit()
    assert await _reanalysis_mark(w, f) is True
