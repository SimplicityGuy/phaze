# ruff: noqa: F811
"""The intent proves the source, and now also what was at the destination (phaze-yflu8.4, independent check, finding 2).

Before its first write a job stores the source's hash and the destination's state in one ``job.update``. A replay that
finds the source gone and a file at the destination counts the stored hash as proof of THIS job's move only when the
destination was absent, the source's own entry (a hard link), or this proposal's marked copy. Otherwise -- a file with
the same bytes that was already there, a destination that could not be read, an older agent's intent with no state --
the proposal ends FAILED naming the destination, and no ``moved:`` flag is written.

The real task moves real files under ``tmp_path`` against the real controller routes, as in
``test_execution_release_proofs`` (whose helpers these reuse).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any
import uuid

import pytest

from phaze.models.proposal import ProposalStatus
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload
from phaze.services import execution_cancel
from phaze.services.proposal_review_again import last_failure_text
from phaze.tasks import execution
from tests._saq_jobs_seed import seed_job
from tests.review.tasks._execution_contract_scenarios import _make_job_mock
from tests.review.tasks.test_execution_claim_check import _cleanup, _start_counters, valkey  # noqa: F401
from tests.review.tasks.test_execution_lost_report_recovery import (
    _claim,
    _lose_reports,
    _NoHash,
    _primitives,
    _proposals,
    _redispatch,
    _run,
    _WorkerKilled,
    _world,
)
from tests.review.tasks.test_execution_release_proofs import _age, _blob


if TYPE_CHECKING:
    from pathlib import Path

    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


pytestmark = pytest.mark.asyncio

_UNPROVEN = "the source is missing"
"""The words Review again (phaze-gj5rw) reads as "a move that may have happened: look there first"."""


def _paths(tmp_path: Path, letter: str) -> tuple[Path, Path]:
    return tmp_path / "incoming" / f"messy_{letter}.mp3", tmp_path / "Clean" / f"clean_{letter}.mp3"


def _losing_the_flag_write(job: Any, updates: list[dict[str, Any]]) -> None:
    """The broker drops the first try's ``moved:`` write (its rename committed); every other write lands and is recorded."""

    async def _update(**kwargs: Any) -> None:
        meta = kwargs.get("meta")
        updates.append(dict(meta or {}))
        if meta and any(k.startswith("moved:") for k in meta):
            raise RuntimeError("broker write lost")
        if meta is not None:
            job.meta = dict(meta)
        if "ttl" in kwargs:
            job.ttl = kwargs["ttl"]

    job.update = _update


# --- the destination held identical bytes before the intent: never this job's move (the checker's repro) -------


@pytest.mark.parametrize("report", ["delivered", "lost"])
async def test_identical_bytes_already_at_the_destination_are_never_counted_as_this_jobs_move(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis, report: str
) -> None:
    """Someone else's identical file is at the destination; the job is killed after its intent, before the copy; the
    source is deleted by hand. The retry must not take it as a finished move: FAILED naming the destination, no flag,
    and (report lost, released, re-dispatched) never EXECUTED either. The foreign file is left as it was."""
    agent, token = seed_test_agent
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    batch_id, items = await _claim(session, agent.id)
    first = items[0].proposal_id
    src, dst = _paths(tmp_path, seeded[first].letter)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
    foreign_inode = dst.stat().st_ino
    payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent.id, proposals=items)
    primitives = _primitives(monkeypatch, "same_fs")
    job = _make_job_mock()
    job.ttl = 3600
    real_update = job.update

    async def _killed_after_the_intent(**kwargs: Any) -> Any:
        result = await real_update(**kwargs)
        if any(k.startswith("move_intent_hash:") for k in kwargs.get("meta") or {}):
            raise KeyboardInterrupt
        return result

    job.update = _killed_after_the_intent
    key = await _start_counters(valkey, batch_id, agent.id, total=3)
    try:
        with pytest.raises(KeyboardInterrupt):
            await _run(session, valkey, token, payload, job, primitives)
        src.unlink()  # deleted by hand as a duplicate
        job.update = real_update
        if report == "lost":
            restore = _lose_reports(first, "report")
            try:
                with pytest.raises(_WorkerKilled):  # the worker dies as it reports the failure
                    await _run(session, valkey, token, payload, job, primitives)
            finally:
                restore()
        else:
            await _run(session, valkey, token, payload, job, primitives)
    finally:
        await _cleanup(valkey, key, job)

    assert f"moved:{first}" not in job.meta, "no proof of a move this job never made"
    assert job.meta.get(f"failed_error:{first}", "").startswith(f"verify: {_UNPROVEN}, and the destination already held a file")
    assert job.meta[f"failed_error:{first}"].endswith(str(dst)), "the operator sees the whole reason, the destination last"
    assert dst.stat().st_ino == foreign_inode
    assert job.meta[f"move_intent_dest:{first}"] == "occupied", "taken before the first write, kept by the retry"
    if report == "delivered":
        row = (await _proposals(session))[first]
        assert row.status == ProposalStatus.FAILED.value
        assert last_failure_text(row) == job.meta[f"failed_error:{first}"], "the whole reason reaches the row"
        assert row.reason != last_failure_text(row), "kept apart from the model's Why (phaze-gj5rw)"
        return
    await seed_job(session, f"phaze-agent-{agent.id}-meta", key=f"execute_approved_batch:{uuid.uuid4()}", status="failed", blob=_blob(payload, job))
    await session.commit()
    await _age(session, batch_id)
    await execution_cancel.reconcile_stranded_batches(session, _NoHash())  # type: ignore[arg-type]
    await _redispatch(session, valkey, token, agent.id, primitives)
    row = (await _proposals(session))[first]
    assert row.status == ProposalStatus.FAILED.value, "re-dispatched without a proof: FAILED naming the destination, never EXECUTED"
    assert str(dst) in (last_failure_text(row) or "")


# --- the states that let the intent prove the move: the real recoveries keep working --------------------------


@pytest.mark.parametrize("dest", ["absent", "hard-link", "marked-copy"])
async def test_a_retry_proves_the_move_when_the_destination_could_only_be_ours(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey: redis_async.Redis, dest: str
) -> None:
    """Try 1 commits and its flag write is lost; try 2 finds the source gone, proves the move from the stored intent,
    and writes the flag; the release records it and the next Execute ends EXECUTED.

    ``hard-link``: the destination is the source's own entry, so the commit is unlinking the source. ``marked-copy``:
    an earlier job's published copy with this proposal's marker, which this job reclaims across filesystems. Both
    exist at intent time; an "absent only" rule would fail them. The stored state is the one taken before the first
    write: try 2 sees the moved file at the destination and keeps "absent" (condition (a): written once, with the hash).
    """
    agent, token = seed_test_agent
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    batch_id, items = await _claim(session, agent.id)
    first = items[0].proposal_id
    src, dst = _paths(tmp_path, seeded[first].letter)
    primitives = _primitives(monkeypatch, "cross_fs" if dest == "marked-copy" else "same_fs")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dest == "hard-link":
        os.link(src, dst)
    elif dest == "marked-copy":
        dst.write_bytes(src.read_bytes())
        primitives.committed_copy_marker_path(dst, first).write_bytes(b"")
    payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent.id, proposals=items)
    job = _make_job_mock()
    job.ttl = 3600
    real_update = job.update
    updates: list[dict[str, Any]] = []
    _losing_the_flag_write(job, updates)
    key = await _start_counters(valkey, batch_id, agent.id, total=3)
    expected = {"absent": "absent", "hard-link": "same_file", "marked-copy": "ours"}[dest]
    try:
        with pytest.raises(execution.ExecCommittedReportError):
            await _run(session, valkey, token, payload, job, primitives)
        assert not src.exists() and dst.is_file(), "try 1's commit happened"
        intent_writes = [u for u in updates if f"move_intent_hash:{first}" in u]
        assert intent_writes, "the intent was written"
        assert intent_writes[0][f"move_intent_dest:{first}"] == expected, "in the same update as the hash"
        job.update = real_update  # the broker is back; the controller is not
        restore = _lose_reports(first, "outage")
        try:
            with pytest.raises(execution.ExecCommittedReportError):
                await _run(session, valkey, token, payload, job, primitives)
        finally:
            restore()
    finally:
        await _cleanup(valkey, key, job)

    assert job.meta[f"move_intent_dest:{first}"] == expected, "a retry keeps the stored state"
    assert job.meta[f"moved:{first}"] == "1"
    await seed_job(session, f"phaze-agent-{agent.id}-meta", key=f"execute_approved_batch:{uuid.uuid4()}", status="failed", blob=_blob(payload, job))
    await session.commit()
    await _age(session, batch_id)
    assert (await execution_cancel.reconcile_stranded_batches(session, _NoHash()))["released"] == 3  # type: ignore[arg-type]
    result, _ = await _redispatch(session, valkey, token, agent.id, primitives)
    assert result["status"] == "completed", result
    assert (await _proposals(session))[first].status == ProposalStatus.EXECUTED.value


# --- an intent that cannot vouch for the destination fails closed ------------------------------------------------


@pytest.mark.parametrize(
    ("state", "why"),
    [
        (None, "was not checked before this job's first write (an intent written by an older agent)"),
        ("unknown", "could not be read before this job's first write"),
        ("occupied", "already held a file before this job's first write"),
    ],
    ids=["legacy-intent", "unknown", "occupied"],
)
async def test_an_intent_that_cannot_vouch_for_the_destination_ends_failed_and_flags_nothing(
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
    state: str | None,
    why: str,
) -> None:
    """Try 1 moves the file and its flag write is lost; the stored state is then replaced as an older agent (no state),
    an unreadable destination, or an occupied one would have left it. Try 2 refuses: FAILED naming the destination.

    ``legacy-intent`` is the price of failing closed: this job really did move the file, and the operator is told to
    look at the destination (Review again's "look there first"). It needs a job killed in the milliseconds between
    its commit and its flag write, then replayed on the upgraded agent.
    """
    agent, token = seed_test_agent
    seeded = await _world(session, agent, tmp_path, monkeypatch)
    batch_id, items = await _claim(session, agent.id)
    first = items[0].proposal_id
    _src, dst = _paths(tmp_path, seeded[first].letter)
    primitives = _primitives(monkeypatch, "same_fs")
    payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent.id, proposals=items)
    job = _make_job_mock()
    job.ttl = 3600
    real_update = job.update
    _losing_the_flag_write(job, [])
    key = await _start_counters(valkey, batch_id, agent.id, total=3)
    try:
        with pytest.raises(execution.ExecCommittedReportError):
            await _run(session, valkey, token, payload, job, primitives)
        if state is None:
            job.meta.pop(f"move_intent_dest:{first}")
        else:
            job.meta[f"move_intent_dest:{first}"] = state
        job.update = real_update
        await _run(session, valkey, token, payload, job, primitives)
    finally:
        await _cleanup(valkey, key, job)

    assert f"moved:{first}" not in job.meta
    row = (await _proposals(session))[first]
    assert row.status == ProposalStatus.FAILED.value
    assert (
        last_failure_text(row)
        == f"verify: {_UNPROVEN}, and the destination {why}, so phaze cannot prove this file was moved there; nothing was adopted: {dst}"
    )


# --- the state itself -----------------------------------------------------------------------------------------------


def test_the_destination_state_names_each_case_and_an_unreadable_one_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    primitives = _primitives(monkeypatch, "same_fs")
    proposal_id = uuid.uuid4()
    source = tmp_path / "in" / "a.mp3"
    source.parent.mkdir()
    source.write_bytes(b"x")
    out = tmp_path / "out"
    out.mkdir()
    state = execution._destination_state_at_intent

    assert state(primitives, source, out / "absent.mp3", proposal_id) == "absent"
    os.link(source, out / "link.mp3")
    assert state(primitives, source, out / "link.mp3", proposal_id) == "same_file"
    (out / "copy.mp3").write_bytes(b"x")
    assert state(primitives, source, out / "copy.mp3", proposal_id) == "occupied", "the same bytes are not this file"
    primitives.committed_copy_marker_path(out / "copy.mp3", proposal_id).write_bytes(b"")
    assert state(primitives, source, out / "copy.mp3", proposal_id) == "ours"
    (out / "dangling.mp3").symlink_to(tmp_path / "nowhere")
    assert state(primitives, source, out / "dangling.mp3", proposal_id) == "occupied", "an entry is there, even if it points nowhere"

    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        if os.access(locked, os.X_OK):  # pragma: no cover - running as root
            pytest.skip("permissions are not enforced for this user")
        assert state(primitives, source, locked / "a.mp3", proposal_id) == "unknown", "never read as absent"
    finally:
        locked.chmod(0o755)
