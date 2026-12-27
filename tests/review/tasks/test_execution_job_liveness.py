"""Execute jobs: no wall clock, a progress-touched heartbeat, and one read of each source (phaze-3me4j).

Review R1 F4: ``execute_approved_batch`` took the role default (``timeout=600``, ``retries=4``) for a
chunk of up to 500 moves, and read every source in full twice before a same-filesystem rename. The
judge counted ``{intent: 20, verify: 20}`` hash reads over 20 moves. These tests pin the fix:

* the job SAQ stores carries ``timeout=0`` and a heartbeat, from the real producer and from a
  ledger replay, read back out of the real Postgres broker;
* the job touches itself while bytes move, so its stored row never reads as stuck during a long
  file, and stops touching when the bytes stop, so a hung read is still swept;
* a same-filesystem move opens the source for reading once; a replay still re-verifies it;
* a hash that disagrees with ``item.sha256_hash`` still refuses the move.

The cross-filesystem read count runs on a genuinely different device in
``test_execution_cross_device.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock
import uuid

import pytest
from saq import Queue

from phaze.constants import EXECUTE_JOB_HEARTBEAT_SEC
from phaze.models.scheduling_ledger import SchedulingLedger
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload, ExecuteBatchProposalItem
from phaze.services.agent_task_router import AgentTaskRouter
from phaze.services.execution_dispatch_protocol import PendingChunk, _enqueue_one_chunk
from phaze.tasks import execution as execmod, execution_filesystem as fsmod
from phaze.tasks._shared.queue_defaults import apply_project_job_defaults
from phaze.tasks.recovery_replay import _replay_row
from phaze.tasks.reenqueue import _zero
from tests.db_guard import integration_dsns
from tests.review.tasks._execution_contract_scenarios import _make_api_client_mock, _make_job_mock, _patch_settings, _record_file_ops


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


_ROLE_DEFAULTS = MagicMock(worker_job_timeout=600, worker_max_retries=4, worker_keep_result=3600)


def _source(tmp_path: Path, payload: bytes, name: str = "set-01.mkv") -> Path:
    src = tmp_path / "incoming" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(payload)
    return src


def _item(src: Path, *, sha256_hash: str | None, filename: str = "Artist - Set.mkv") -> ExecuteBatchProposalItem:
    return ExecuteBatchProposalItem(
        proposal_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        source_path=str(src),
        proposed_path="sorted",
        proposed_filename=filename,
        sha256_hash=sha256_hash,
    )


def _payload(*items: ExecuteBatchProposalItem) -> ExecuteApprovedBatchPayload:
    return ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="agent-live", proposals=list(items))


# --- the stored job's policy ---------------------------------------------------------------------


async def test_the_hook_pins_timeout_zero_and_a_heartbeat_and_keeps_the_role_retry_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """The before_enqueue hook alone: 600 s / 4 retries in, ``timeout=0`` + heartbeat out, retries left at 4."""
    from saq import Job

    monkeypatch.setattr("phaze.config.get_settings", lambda: _ROLE_DEFAULTS)
    job = Job(function="execute_approved_batch", kwargs={})

    await apply_project_job_defaults(job)

    assert job.timeout == 0
    assert job.heartbeat == EXECUTE_JOB_HEARTBEAT_SEC
    assert job.retries == 4, "the execute policy pins the timeout only; the retry budget stays the role's"


@pytest.mark.integration
async def test_a_dispatched_execute_job_is_stored_with_timeout_zero_and_a_heartbeat() -> None:
    """The REAL producer through the REAL per-agent queue: the row the broker holds has no wall clock."""
    broker_dsn, _ = integration_dsns()
    router = AgentTaskRouter(queue_url=broker_dsn, cache_redis_url=os.environ.get("PHAZE_REDIS_URL", "redis://localhost:6380/0"))
    agent_id = f"agent-3me4j-{uuid.uuid4().hex[:8]}"
    item = ExecuteBatchProposalItem(
        proposal_id=uuid.uuid4(), file_id=uuid.uuid4(), source_path="/archive/a.mkv", proposed_path="", proposed_filename="b.mkv"
    )
    try:
        assert await _enqueue_one_chunk(router, uuid.uuid4(), PendingChunk(agent_id=agent_id, chunk_index=0, chunk=[item])) is True
        queue = router._queue_for(agent_id, "meta")
        stored = [job for job in await queue.jobs(await _keys(queue)) if job is not None]
    finally:
        await router.close()

    assert len(stored) == 1
    assert stored[0].function == "execute_approved_batch"
    assert stored[0].timeout == 0, f"an execute job must carry no wall-clock limit, got {stored[0].timeout}"
    assert stored[0].heartbeat == EXECUTE_JOB_HEARTBEAT_SEC


async def _keys(queue: Queue) -> list[str]:
    """Every job key the broker holds for ``queue`` (one test queue, so one job)."""
    info = await queue.info(jobs=True)
    return [job["key"] for job in info.get("jobs", [])]


@pytest.mark.integration
@pytest.mark.parametrize(("timeout", "retries"), [(600, 4), (None, None)], ids=["captured-role-default", "null-bounds"])
async def test_a_ledger_replayed_execute_job_is_stored_with_timeout_zero_and_a_heartbeat(timeout: int | None, retries: int | None) -> None:
    """A ledger row replays at the current policy: neither its captured 600 s nor NULL bounds survive.

    The ledger captures ``timeout``/``retries`` and never ``heartbeat``, so a replayed row arrives at
    the hook with whatever the pre-deploy producer stored and no heartbeat at all.
    """
    broker_dsn, _ = integration_dsns()
    queue = Queue.from_url(broker_dsn, name=f"replay-3me4j-{uuid.uuid4().hex}")
    queue.register_before_enqueue(apply_project_job_defaults)
    row = SchedulingLedger(
        key=f"execute_approved_batch:{uuid.uuid4()}",
        function="execute_approved_batch",
        routing="agent",
        payload={"batch_id": str(uuid.uuid4()), "agent_id": "agent-live", "proposals": []},
        timeout=timeout,
        retries=retries,
    )
    tally = _zero()
    try:
        await _replay_row(queue, row, tally)
        stored = await queue.job(row.key)
    finally:
        await queue.disconnect()

    assert tally["reenqueued"] == 1
    assert stored is not None
    assert stored.timeout == 0
    assert stored.heartbeat == EXECUTE_JOB_HEARTBEAT_SEC


# --- liveness ------------------------------------------------------------------------------------


async def _run_on_a_real_dequeued_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    heartbeat: int,
    hash_source: Callable[[Path], str] | None = None,
) -> tuple[list[bool], int, Path]:
    """Run one same-fs move as a REAL dequeued SAQ job, sampling the stored row's ``stuck`` throughout.

    Returns the samples, the most concurrent ``job.update`` calls seen, and the destination.
    """
    payload_bytes = os.urandom(64 * 1024)
    src = _source(tmp_path, payload_bytes)
    _patch_settings(monkeypatch, [str(tmp_path)])
    payload = _payload(_item(src, sha256_hash=hashlib.sha256(payload_bytes).hexdigest()))
    queue = Queue.from_url(integration_dsns()[0], name=f"live-3me4j-{uuid.uuid4().hex}")
    queue.register_before_enqueue(apply_project_job_defaults)
    await queue.connect()
    samples: list[bool] = []
    in_flight = 0
    most_in_flight = 0
    try:
        enqueued = await queue.enqueue("execute_approved_batch", **payload.model_dump(mode="json"))
        assert enqueued is not None
        job = await queue.dequeue(timeout=2.0)
        assert job is not None
        assert job.timeout == 0
        await job.update(heartbeat=heartbeat)  # a short deadline so the test runs in seconds
        real_update = job.update

        async def counting_update(**kwargs: Any) -> None:
            nonlocal in_flight, most_in_flight
            in_flight += 1
            most_in_flight = max(most_in_flight, in_flight)
            try:
                await real_update(**kwargs)
            finally:
                in_flight -= 1

        monkeypatch.setattr(job, "update", counting_update)
        primitives = fsmod.LocalFilesystemPrimitives()
        if hash_source is not None:
            monkeypatch.setattr(primitives, "hash_move_source", hash_source)

        async def sample() -> None:
            while True:
                stored = await queue.job(job.key)
                assert stored is not None
                samples.append(stored.stuck)
                await asyncio.sleep(0.1)

        sampler = asyncio.create_task(sample())
        try:
            ctx = {"api_client": _make_api_client_mock(), "job": job, "filesystem_primitives": primitives}
            result = await execmod.execute_approved_batch(ctx, **payload.model_dump(mode="json"))
        finally:
            sampler.cancel()
        assert result["error_count"] == 0
    finally:
        await queue.disconnect()
    return samples, most_in_flight, tmp_path / "sorted" / "Artist - Set.mkv"


@pytest.mark.integration
async def test_a_file_hashing_longer_than_the_heartbeat_keeps_the_stored_job_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hashing one file takes ~3x the heartbeat; the touches from inside the hash keep the row un-stuck.

    16 chunks of 4 KiB at 0.15 s each is ~2.4 s against a 1 s heartbeat: without the touches the
    stored row reads ``stuck`` after the first second, which is what SAQ's sweep acts on. Every
    touch comes from the task's own coroutine, so no touch ever overlaps a metadata write. The real
    ``hash_move_source`` runs end to end; only its chunk size and the cost of each chunk's progress
    report are changed, and nothing else in a same-filesystem move reads bytes.
    """
    real_report = fsmod.report_io_progress
    reports: list[int] = []

    def slow_report(units: int) -> None:
        import time

        time.sleep(0.15)
        reports.append(units)
        real_report(units)

    monkeypatch.setattr(fsmod, "COPY_CHUNK_BYTES", 4096)
    monkeypatch.setattr(fsmod, "report_io_progress", slow_report)

    samples, most_in_flight, destination = await _run_on_a_real_dequeued_job(tmp_path, monkeypatch, heartbeat=1)

    assert reports == [4096] * 16, "the real source hash read 64 KiB in 16 chunks, and nothing else read a byte"
    assert destination.exists()
    assert len(samples) >= 10, f"the sampler barely ran: {samples}"
    assert not any(samples), f"the stored job read as stuck while its file was being hashed: {samples}"
    assert most_in_flight == 1, "a heartbeat touch overlapped another job.update -- an older meta snapshot could land last"


@pytest.mark.integration
async def test_a_hash_that_stops_making_progress_stops_touching_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The negative control: a read that hangs (here, 2.5 s with no bytes) lets the stored row go stuck.

    The touches are gated on progress, not on a timer, so a hung mount is still swept and retried.
    """
    real_hash = fsmod.LocalFilesystemPrimitives().hash_move_source

    def hung_then_hash(source: Path) -> str:
        import time

        time.sleep(2.5)
        return real_hash(source)

    samples, _, destination = await _run_on_a_real_dequeued_job(tmp_path, monkeypatch, heartbeat=1, hash_source=hung_then_hash)

    assert destination.exists()
    assert any(samples), f"the stored job never read as stuck through 2.5 s of silence on a 1 s heartbeat: {samples}"


async def test_liveness_touches_only_after_progress_and_at_most_once_per_interval() -> None:
    touches = 0

    async def touch() -> None:
        nonlocal touches
        touches += 1

    liveness = fsmod.IoLiveness(touch, interval_sec=0.02)
    await asyncio.sleep(0.03)
    await liveness.maybe_touch()
    assert touches == 0, "no progress, no touch"
    liveness.advance(1)
    await liveness.maybe_touch()
    await liveness.maybe_touch()
    assert touches == 1, "one touch per progress step"
    liveness.advance(1)
    await liveness.maybe_touch()
    assert touches == 1, "a second touch inside the same interval is throttled"
    await asyncio.sleep(0.03)
    await liveness.maybe_touch()
    assert touches == 2


async def test_offload_touches_while_the_thread_progresses_and_returns_its_result() -> None:
    touches = 0

    async def touch() -> None:
        nonlocal touches
        touches += 1

    def work() -> str:
        import time

        for _ in range(10):
            time.sleep(0.02)
            fsmod.report_io_progress(1)
        return "done"

    liveness = fsmod.IoLiveness(touch, interval_sec=0.03)
    with fsmod.io_liveness(liveness):
        assert await fsmod.offload_io(work) == "done"
    assert touches >= 2
    assert liveness.progressed == 10


async def test_offload_propagates_the_thread_error_and_cancellation() -> None:
    async def touch() -> None:
        return None

    def boom() -> None:
        raise OSError(5, "Input/output error")

    with fsmod.io_liveness(fsmod.IoLiveness(touch, interval_sec=0.01)):
        with pytest.raises(OSError, match="Input/output"):
            await fsmod.offload_io(boom)

        def slow() -> None:
            import time

            time.sleep(0.2)

        task = asyncio.create_task(fsmod.offload_io(slow))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_offload_outside_an_execute_job_is_a_plain_thread() -> None:
    fsmod.report_io_progress(5)  # no liveness in this context: a no-op, never an error
    assert await fsmod.offload_io(lambda: 7) == 7


@pytest.mark.parametrize(
    ("heartbeat", "expected"),
    [(90, 30.0), (0, EXECUTE_JOB_HEARTBEAT_SEC / 3), (True, EXECUTE_JOB_HEARTBEAT_SEC / 3), (MagicMock(), EXECUTE_JOB_HEARTBEAT_SEC / 3)],
    ids=["own-deadline", "pre-deploy-job-without-one", "bool", "not-a-number"],
)
def test_touch_interval_is_a_third_of_the_jobs_own_heartbeat(heartbeat: object, expected: float) -> None:
    assert execmod._touch_interval_sec(SimpleNamespace(heartbeat=heartbeat)) == expected


async def test_a_dropped_touch_never_fails_the_job() -> None:
    job = MagicMock()

    async def broker_down(**_kwargs: object) -> None:
        raise ConnectionError("broker down")

    job.update = broker_down
    await execmod._job_toucher(job)()  # swallowed


# --- reads ---------------------------------------------------------------------------------------


async def test_a_same_filesystem_move_reads_the_source_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One read (the write-ahead intent hash) and the no-clobber link; before the fix, two reads."""
    payload_bytes = os.urandom(3 * 1024 * 1024 + 7)
    src = _source(tmp_path, payload_bytes)
    _patch_settings(monkeypatch, [str(tmp_path)])
    events = _record_file_ops(monkeypatch, {"set-01.mkv": "source", "Artist - Set.mkv": "destination"})
    payload = _payload(_item(src, sha256_hash=hashlib.sha256(payload_bytes).hexdigest()))

    result = await execmod.execute_approved_batch({"api_client": _make_api_client_mock(), "job": _make_job_mock()}, **payload.model_dump(mode="json"))

    assert result["error_count"] == 0
    assert events == [("read", "source"), ("link", "destination")]
    assert (tmp_path / "sorted" / "Artist - Set.mkv").read_bytes() == payload_bytes


async def test_a_same_filesystem_move_without_a_stored_hash_also_reads_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No ``item.sha256_hash``: the intent hash becomes the identity, and the engine does not re-read it."""
    src = _source(tmp_path, b"synthetic audio")
    _patch_settings(monkeypatch, [str(tmp_path)])
    events = _record_file_ops(monkeypatch, {"set-01.mkv": "source", "Artist - Set.mkv": "destination"})
    payload = _payload(_item(src, sha256_hash=None))

    result = await execmod.execute_approved_batch({"api_client": _make_api_client_mock(), "job": _make_job_mock()}, **payload.model_dump(mode="json"))

    assert result["error_count"] == 0
    assert events == [("read", "source"), ("link", "destination")]


async def test_a_replay_still_re_verifies_the_source_and_refuses_one_that_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The intent hash recorded by an EARLIER attempt is not this attempt's read: the engine re-hashes.

    The source changed between the attempts, so the move is refused and nothing is moved. Skipping
    the re-hash on a replay would have moved the changed file.
    """
    original = b"synthetic audio, as scanned"
    src = _source(tmp_path, original)
    digest = hashlib.sha256(original).hexdigest()
    item = _item(src, sha256_hash=digest)
    job = _make_job_mock({f"move_intent_hash:{item.proposal_id}": digest})
    src.write_bytes(b"synthetic audio, rewritten since the first attempt")
    _patch_settings(monkeypatch, [str(tmp_path)])
    events = _record_file_ops(monkeypatch, {"set-01.mkv": "source", "Artist - Set.mkv": "destination"})
    api = _make_api_client_mock()

    result = await execmod.execute_approved_batch({"api_client": api, "job": job}, **_payload(item).model_dump(mode="json"))

    assert result["error_count"] == 1
    assert events == [("read", "source")], "a replay reads the source once, to re-verify it, and moves nothing"
    assert src.exists()
    assert not (tmp_path / "sorted" / "Artist - Set.mkv").exists()
    progress = api.post_exec_batch_progress.await_args.args[1]
    assert progress.failed_at_step == "verify"


@pytest.mark.parametrize("with_job", [True, False], ids=["saq-job", "no-job-legacy-ctx"])
async def test_a_hash_that_mismatches_the_stored_hash_refuses_the_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_job: bool) -> None:
    """With a job the intent hash refuses it; without one the engine's own verify does. Nothing moves either way."""
    src = _source(tmp_path, b"synthetic audio")
    _patch_settings(monkeypatch, [str(tmp_path)])
    api = _make_api_client_mock()
    ctx: dict[str, Any] = {"api_client": api}
    if with_job:
        ctx["job"] = _make_job_mock()

    result = await execmod.execute_approved_batch(ctx, **_payload(_item(src, sha256_hash="0" * 64)).model_dump(mode="json"))

    assert result["error_count"] == 1
    assert src.read_bytes() == b"synthetic audio"
    assert not (tmp_path / "sorted").exists() or not any((tmp_path / "sorted").iterdir())
    patch = api.patch_proposal_state.await_args.args[1]
    assert patch.proposal_state == "failed"
    assert "sha256 mismatch" in (patch.error_message or "")
    assert api.post_exec_batch_progress.await_args.args[1].failed_at_step == "verify"
