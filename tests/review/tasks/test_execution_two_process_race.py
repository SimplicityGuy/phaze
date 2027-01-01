# ruff: noqa: F811
"""A released batch's job comes back late while a new Execute moves the same file (phaze-d3m3b, dispatcher condition b).

The case: an agent loses Postgres, so its execute job reads as stuck with no tries left, and the reconciler releases its
started row; but the job's process is still moving the file. The operator presses Execute again, and a second job
moves the same proposal. Whatever the interleaving, the file is moved once, nothing is overwritten, no source is
deleted without a verified copy, and the row ends EXECUTED with the real path. The one allowed exception: the late
job's report is lost too and nothing else proves its move, so the row ends FAILED naming the destination.

THE RULE these pin (dispatcher, 2026-12-31): the row outcome follows the evidence, not the order of the reports.
(1) a FAILED report from a batch that no longer holds the row is refused; (2) a late EXECUTED corrects a FAILED row
with the same proof the late-report path demands for a released row.

Real: the dispatch claim, the reconciler's release, the ``execute_approved_batch`` task of both jobs moving real files
under ``tmp_path`` (same- and cross-filesystem), and the real ``PhazeAgentClient`` against the real controller routes
over ASGI. The two jobs run in one event loop; each one's filesystem primitives and client park it at a named point
(``_Gates``), so the test chooses the interleaving and the order of the reports. One job runs at a time between
parks, so the one test session never sees two requests at once.

P1 is the late job of batch 1, P2 the new job of batch 2. Points: ``hashed`` (source hashed, nothing written yet),
``pre_publish`` (cross-fs: about to stage and publish), ``published`` (cross-fs: published, no marker yet),
``marked`` (cross-fs: marker written, source not yet unlinked), ``audit_end`` (the agent's audit row is about to get
its COMPLETED/FAILED end), ``state`` (the proposal report is about to be sent).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import threading
from typing import TYPE_CHECKING, Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select, text, update

from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_proposals import MISSING_SOURCE_PHRASE
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload
from phaze.services.agent_client import AgentApiServerError, PhazeAgentClient
from phaze.services.execution_cancel import _stop_in_redis, reconcile_stranded_batches
from phaze.services.execution_dispatch import claim_approved_proposals
from phaze.services.proposal_review_again import last_failure_text
from phaze.tasks import execution
from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives
from tests._saq_jobs_seed import create_saq_jobs
from tests.review.tasks._execution_contract_scenarios import _make_job_mock, _patch_settings
from tests.review.tasks.test_execution_claim_check import _cleanup, _seed_three_approved, _start_counters, valkey  # noqa: F401
from tests.review.tasks.test_execution_lost_report_recovery import _app, _dead_job_row, _NoHash


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


pytestmark = pytest.mark.asyncio

_PARK_TIMEOUT_S = 20


@dataclass
class _Gates:
    """Named points one job parks at, once each, until the test lets it go."""

    loop: asyncio.AbstractEventLoop
    armed: set[str]
    lose: set[str] = field(default_factory=set)
    reached: dict[str, asyncio.Event] = field(default_factory=dict)
    go: dict[str, threading.Event] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in self.armed:
            self.reached[name] = asyncio.Event()
            self.go[name] = threading.Event()

    def park_in_thread(self, name: str) -> None:
        if name not in self.armed:
            return
        self.armed.discard(name)
        self.loop.call_soon_threadsafe(self.reached[name].set)
        assert self.go[name].wait(_PARK_TIMEOUT_S), f"{name} was never let go"

    async def park(self, name: str) -> None:
        if name not in self.armed:
            return
        self.armed.discard(name)
        self.reached[name].set()
        for _ in range(_PARK_TIMEOUT_S * 100):
            if self.go[name].is_set():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"{name} was never let go")


class _ParkingPrimitives(LocalFilesystemPrimitives):
    """The real local primitives, parking the job at the named points."""

    def __init__(self, gates: _Gates, *, cross_fs: bool) -> None:
        super().__init__()
        self.gates = gates
        self.cross_fs = cross_fs

    def same_filesystem(self, src: Path, dst_dir: Path) -> bool:
        return False if self.cross_fs else super().same_filesystem(src, dst_dir)

    def hash_move_source(self, source: Path) -> str:
        digest = super().hash_move_source(source)
        self.gates.park_in_thread("hashed")
        return digest

    @property
    def cross_fs_copy_for_offload(self) -> Callable[[Path, Path], None]:
        def _copy(src: Path, dst: Path) -> None:
            self.gates.park_in_thread("pre_publish")
            self.atomic_cross_fs_copy(src, dst)

        return _copy

    async def verify_hash_or_raise(self, path: Path, expected_hash: str, *, label: str, suffix: str = "") -> None:
        if "post-publish" in suffix:
            await self.gates.park("published")
        await super().verify_hash_or_raise(path, expected_hash, label=label, suffix=suffix)

    def write_commit_marker(self, marker: Path, proposal_id: uuid.UUID) -> None:
        super().write_commit_marker(marker, proposal_id)
        self.gates.park_in_thread("marked")


class _ParkingClient(PhazeAgentClient):
    """The real agent client, parking before the audit end and the proposal report, or losing them."""

    gates: _Gates

    async def patch_execution_log(self, log_id: uuid.UUID, patch: Any) -> Any:
        if patch.status in ("completed", "failed"):
            await self.gates.park("audit_end")
            if "audit_end" in self.gates.lose:
                raise AgentApiServerError("PATCH /execution-log -> connection refused")
        return await super().patch_execution_log(log_id, patch)

    async def patch_proposal_state(self, proposal_id: uuid.UUID, patch: Any) -> Any:
        await self.gates.park("state")
        if "state" in self.gates.lose:
            raise AgentApiServerError("PATCH /proposals/state -> connection refused")
        return await super().patch_proposal_state(proposal_id, patch)


@dataclass
class _Job:
    """One job of the race: its task, its gates, its batch."""

    name: str
    gates: _Gates
    task: asyncio.Task[Any]
    batch_id: uuid.UUID
    counters_key: str
    saq_job: Any
    payload: ExecuteApprovedBatchPayload

    async def until(self, point: str) -> None:
        """Wait until this job parks at ``point``; fail if it ends first."""
        waiter = asyncio.ensure_future(self.gates.reached[point].wait())
        done, _ = await asyncio.wait({waiter, self.task}, timeout=_PARK_TIMEOUT_S, return_when=asyncio.FIRST_COMPLETED)
        if waiter not in done:
            waiter.cancel()
            ended = self.task.done() and (self.task.exception() if not self.task.cancelled() else "cancelled")
            raise AssertionError(f"{self.name} never reached {point}; ended={ended!r}")

    def go(self, point: str) -> None:
        self.gates.go[point].set()

    async def run_out(self) -> Any:
        """Let every point go and wait for the job to end. Returns its result, or the exception it ended with."""
        for event in self.gates.go.values():
            event.set()
        try:
            return await asyncio.wait_for(self.task, _PARK_TIMEOUT_S)
        except Exception as exc:
            return exc


@dataclass
class _World:
    session: AsyncSession
    redis: redis_async.Redis
    token: str
    agent_id: str
    root: Path
    proposal_id: uuid.UUID
    file_id: uuid.UUID
    clients: list[AsyncClient] = field(default_factory=list)

    @property
    def source(self) -> Path:
        return self.root / "incoming" / "messy_a.mp3"

    @property
    def destination(self) -> Path:
        return self.root / "Clean" / "clean_a.mp3"

    async def start(self, name: str, *, cross_fs: bool, park: set[str], lose: set[str] | None = None) -> _Job:
        """Claim the proposal for a new batch and start its job; it runs until its first park."""
        batch_id = uuid.uuid4()
        items = (await claim_approved_proposals(self.session, batch_id))[self.agent_id]
        await self.session.commit()
        assert [item.proposal_id for item in items] == [self.proposal_id]
        key = await _start_counters(self.redis, batch_id, self.agent_id, total=1)
        gates = _Gates(asyncio.get_running_loop(), set(park), lose=set(lose or ()))
        http = AsyncClient(
            transport=ASGITransport(app=_app(self.session, self.redis)), base_url="http://test", headers={"Authorization": f"Bearer {self.token}"}
        )
        self.clients.append(http)
        api = _ParkingClient(base_url="http://test", token=self.token, _client=http)
        api.gates = gates
        job = _make_job_mock()
        job.ttl = 3600
        payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=self.agent_id, proposals=items)
        ctx = {"api_client": api, "job": job, "filesystem_primitives": _ParkingPrimitives(gates, cross_fs=cross_fs)}
        task = asyncio.create_task(execution.execute_approved_batch(ctx, **payload.model_dump(mode="json")), name=name)
        return _Job(name, gates, task, batch_id, key, job, payload)

    async def release_dead(self, job: _Job, *, keep_hash: bool = False) -> None:
        """The reconciler releases the late job's batch: its job row reads as dead, its hash has expired.

        ``keep_hash``: the hash is instead marked stopped, as the reconciler leaves it since phaze-d3m3b.
        """
        await _dead_job_row(self.session, self.agent_id, job.payload, job.saq_job)
        if keep_hash:
            await _stop_in_redis(self.redis, job.batch_id, "The job on agent test failed.")
        else:
            await self.redis.delete(job.counters_key)
        await _release_one(self.session, job.batch_id)

    async def outcome(self) -> tuple[str, str, str | None]:
        self.session.expire_all()
        row = (await self.session.execute(select(RenameProposal).where(RenameProposal.id == self.proposal_id))).scalar_one()
        path = (await self.session.execute(select(FileRecord.current_path).where(FileRecord.id == self.file_id))).scalar_one()
        return row.status, path, last_failure_text(row)

    def files(self) -> list[str]:
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file())


async def _release_one(session: AsyncSession, batch_id: uuid.UUID) -> None:
    """The reconciler's release of a one-row batch claimed an hour ago."""
    await session.execute(
        update(RenameProposal).where(RenameProposal.exec_batch_id == batch_id).values(updated_at=func.now() - text("interval '1 hour'"))
    )
    await session.commit()
    totals = await reconcile_stranded_batches(session, _NoHash())  # type: ignore[arg-type]
    assert totals["released"] == 1, totals


@pytest.fixture
async def world(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis
) -> Any:
    agent, token = seed_test_agent
    _patch_settings(monkeypatch, [str(tmp_path)])
    await create_saq_jobs(session)
    seeded = await _seed_three_approved(session, agent.id, tmp_path)
    keep = seeded[0]
    await session.execute(
        update(RenameProposal).where(RenameProposal.id.in_([p.id for p in seeded[1:]])).values(status=ProposalStatus.REJECTED.value)
    )
    await session.commit()
    w = _World(session, valkey, token, agent.id, tmp_path, keep.id, keep.file_id)
    yield w
    for http in w.clients:
        await http.aclose()


_ORIGINAL = b"synthetic audio a"
_DONE = ["Clean/clean_a.mp3", "incoming/messy_b.mp3", "incoming/messy_c.mp3"]


def _moved_once(world: _World) -> None:
    """The file is at the destination, with its own bytes, once; the source is gone; nothing staged or marked is left."""
    assert world.files() == _DONE
    assert world.destination.read_bytes() == _ORIGINAL


async def _assert_executed(world: _World) -> None:
    _moved_once(world)
    status, path, _reason = await world.outcome()
    assert (status, path) == (ProposalStatus.EXECUTED.value, str(world.destination))


# --- the matrix --------------------------------------------------------------------------------------------------
# Each case: where P1 is parked when its batch is released, how far P2 runs before P1 goes on, and which proposal
# report reaches the controller first. ``winner`` is the job whose move commits; the other one's move fails.


@pytest.mark.parametrize("fs", ["same_fs", "cross_fs"])
@pytest.mark.parametrize("first_report", ["loser", "winner"])
@pytest.mark.parametrize("winner", ["late", "new"])
async def test_both_jobs_race_for_the_destination_and_the_row_follows_the_move(world: _World, fs: str, first_report: str, winner: str) -> None:
    """Both have hashed the source and are about to write. One commits; the other's publish (or link) is refused."""
    cross = fs == "cross_fs"
    point = "pre_publish" if cross else "hashed"
    p1 = await world.start("P1", cross_fs=cross, park={point, "state"})
    await p1.until(point)
    await world.release_dead(p1)
    p2 = await world.start("P2", cross_fs=cross, park={point, "state"})
    await p2.until(point)

    first, second = (p1, p2) if winner == "late" else (p2, p1)
    first.go(point)
    await first.until("state")  # moved, audit row COMPLETED, report not yet sent
    second.go(point)
    await second.until("state")  # its write was refused, audit row FAILED, report not yet sent
    reporter, other = (second, first) if first_report == "loser" else (first, second)
    reporter.go("state")
    await reporter.run_out()
    await other.run_out()

    await _assert_executed(world)
    await _cleanup(world.redis, p2.counters_key, p2.saq_job)


@pytest.mark.parametrize("late_hash", ["stopped", "expired"])
@pytest.mark.parametrize("log_report", ["sent", "lost"])
async def test_a_refused_late_failure_is_final_and_still_ends_its_audit_row_failed(world: _World, log_report: str, late_hash: str) -> None:
    """Rule (1), the dispatcher's conditions of 2026-12-31: the refused report is not silent, and it is final.

    The new job wins and the late job's FAILED arrives first. The late job's audit row ends FAILED with its error: by its
    own audit-log report (``sent``), or by the controller's refusal when that report was lost (``lost``). Its job ends
    normally (no retry, no failed SAQ job), and the two batches' counters add up. ``late_hash``: the released batch's hash
    as the reconciler leaves it (``stopped``, phaze-d3m3b) or after it expired, when its progress gets a 404.
    """
    p1 = await world.start("P1", cross_fs=False, park={"hashed", "state"}, lose={"audit_end"} if log_report == "lost" else set())
    await p1.until("hashed")
    await world.release_dead(p1, keep_hash=late_hash == "stopped")
    p2 = await world.start("P2", cross_fs=False, park={"hashed", "state"})
    await p2.until("hashed")
    p2.go("hashed")
    await p2.until("state")
    p1.go("hashed")
    await p1.until("state")
    p1.go("state")
    late = await p1.run_out()
    await p2.run_out()

    await _assert_executed(world)
    assert not isinstance(late, BaseException), f"the late job failed instead of taking the refusal as final: {late!r}"
    assert late["error_count"] == 1, late
    world.session.expire_all()
    rows = (
        await world.session.execute(select(ExecutionLog.status, ExecutionLog.error_message).where(ExecutionLog.proposal_id == world.proposal_id))
    ).all()
    statuses = sorted(row.status for row in rows)
    assert statuses == ["completed", "failed"], rows
    (failed,) = [row for row in rows if row.status == "failed"]
    assert failed.error_message is not None
    assert MISSING_SOURCE_PHRASE in failed.error_message, failed.error_message
    if late_hash == "expired":
        assert await world.redis.exists(p1.counters_key) == 0, "the released batch's progress revived its hash"
    else:
        stopped = await world.redis.hgetall(p1.counters_key)
        assert stopped["status"] == "stopped", stopped
        assert (int(stopped.get("completed", 0)), int(stopped.get("failed", 0)), int(stopped["total"])) == (0, 1, 1), stopped
    counters = await world.redis.hgetall(p2.counters_key)
    assert int(counters.get("completed", 0)) + int(counters.get("failed", 0)) == int(counters["total"]) == 1, counters
    assert int(counters.get("failed", 0)) == 0, counters
    await _cleanup(world.redis, p2.counters_key, p2.saq_job)


@pytest.mark.parametrize("first_report", ["late", "new"])
async def test_the_new_job_finds_the_late_jobs_copy_published_without_its_marker(world: _World, first_report: str) -> None:
    """Cross-fs: P1 has published but not yet written its marker. P2 refuses the destination as another file's."""
    p1 = await world.start("P1", cross_fs=True, park={"published", "state"})
    await p1.until("published")
    await world.release_dead(p1)
    p2 = await world.start("P2", cross_fs=True, park={"state"})
    await p2.until("state")  # refused: destination already exists
    p1.go("published")
    await p1.until("state")  # marker, source unlinked, audit COMPLETED
    reporter, other = (p1, p2) if first_report == "late" else (p2, p1)
    reporter.go("state")
    await reporter.run_out()
    await other.run_out()

    await _assert_executed(world)
    await _cleanup(world.redis, p2.counters_key, p2.saq_job)


@pytest.mark.parametrize("first_report", ["late", "new"])
async def test_the_new_job_reclaims_the_late_jobs_marked_copy_and_the_late_unlink_fails(world: _World, first_report: str) -> None:
    """Cross-fs: P1 has published and marked, not yet unlinked. P2 reclaims (verified copy + marker) and unlinks."""
    p1 = await world.start("P1", cross_fs=True, park={"marked", "state"})
    await p1.until("marked")
    await world.release_dead(p1)
    p2 = await world.start("P2", cross_fs=True, park={"state"})
    await p2.until("state")  # reclaimed: source unlinked, audit COMPLETED
    p1.go("marked")
    await p1.until("state")  # its unlink found no source: FAILED at delete
    reporter, other = (p1, p2) if first_report == "late" else (p2, p1)
    reporter.go("state")
    await reporter.run_out()
    await other.run_out()

    await _assert_executed(world)
    await _cleanup(world.redis, p2.counters_key, p2.saq_job)


@pytest.mark.parametrize("fs", ["same_fs", "cross_fs"])
@pytest.mark.parametrize("first_report", ["late", "new"])
async def test_the_late_job_finishes_before_its_audit_row_ends_and_the_new_job_finds_the_source_gone(
    world: _World, fs: str, first_report: str
) -> None:
    """P1's move has committed, its audit row is still IN_PROGRESS. P2 finds the source gone and no recorded move."""
    cross = fs == "cross_fs"
    p1 = await world.start("P1", cross_fs=cross, park={"audit_end", "state"})
    await p1.until("audit_end")
    await world.release_dead(p1)
    p2 = await world.start("P2", cross_fs=cross, park={"state"})
    await p2.until("state")  # source gone, nothing proves the move: FAILED naming the destination
    p1.go("audit_end")
    await p1.until("state")
    reporter, other = (p1, p2) if first_report == "late" else (p2, p1)
    reporter.go("state")
    await reporter.run_out()
    await other.run_out()

    await _assert_executed(world)
    await _cleanup(world.redis, p2.counters_key, p2.saq_job)


@pytest.mark.parametrize("fs", ["same_fs", "cross_fs"])
@pytest.mark.parametrize("how", ["report", "broker"])
async def test_the_late_jobs_report_is_lost_too_and_the_row_fails_closed_naming_the_destination(world: _World, fs: str, how: str) -> None:
    """The allowed exception: P1 wins the race and nothing it sends proves the move to the row.

    ``report``: its proposal report is lost (its audit row did say COMPLETED). ``broker``: the agent lost Postgres after
    it wrote its intent, the very case that made its job read as dead, so its ``moved:`` flag write fails and it sends
    no report at all. Either way the row ends FAILED with its reason naming the destination, and the file is moved once.
    """
    cross = fs == "cross_fs"
    point = "pre_publish" if cross else "hashed"
    p1 = await world.start("P1", cross_fs=cross, park={point}, lose={"state"} if how == "report" else set())
    if how == "broker":
        real_update = p1.saq_job.update.side_effect

        async def _broker_gone(**kwargs: Any) -> None:
            if any(key.startswith("moved:") for key in (kwargs.get("meta") or {})):
                raise ConnectionError("saq_jobs: server closed the connection")
            await real_update(**kwargs)

        p1.saq_job.update.side_effect = _broker_gone
    await p1.until(point)
    await world.release_dead(p1)
    p2 = await world.start("P2", cross_fs=cross, park={point})
    await p2.until(point)
    p1.go(point)
    await p1.run_out()
    await p2.run_out()

    _moved_once(world)
    status, path, reason = await world.outcome()
    assert status == ProposalStatus.FAILED.value
    assert path == str(world.source), "the row is not repointed without proof"
    assert reason is not None
    assert str(world.destination) in reason, reason
    assert MISSING_SOURCE_PHRASE in reason, "Review again reads these words as: the file may be there, look first"
    await _cleanup(world.redis, p2.counters_key, p2.saq_job)


@pytest.mark.parametrize("fs", ["same_fs", "cross_fs"])
async def test_a_stranger_puts_the_same_bytes_there_and_deletes_the_source_mid_move_and_the_row_fails(world: _World, fs: str) -> None:
    """Identical bytes at the destination are never proof of our move (dispatcher condition a).

    One job, nobody else of ours: while it is between its hash and its publish, somebody copies the same bytes to the
    destination and deletes the source. The job must not count that file as its move: the row ends FAILED, names the
    destination with the words Review again reads, is not repointed, and the stranger's file is left as it is.
    """
    cross = fs == "cross_fs"
    point = "pre_publish" if cross else "hashed"
    content = world.source.read_bytes()
    p1 = await world.start("P1", cross_fs=cross, park={point})
    await p1.until(point)
    world.destination.parent.mkdir(parents=True, exist_ok=True)
    world.destination.write_bytes(content)
    world.source.unlink()
    await p1.run_out()

    status, path, reason = await world.outcome()
    assert status == ProposalStatus.FAILED.value
    assert path == str(world.source), "the row is not repointed without proof"
    assert reason is not None
    assert str(world.destination) in reason, reason
    assert MISSING_SOURCE_PHRASE in reason, reason
    assert "no record" in reason, reason
    assert world.destination.read_bytes() == content
    assert [name for name in world.files() if ".phaze-" in name] == [], "no staging copy or marker of ours is left behind"
    assert not world.source.exists()
    await _cleanup(world.redis, p1.counters_key, p1.saq_job)
