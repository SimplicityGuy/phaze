"""phaze-8zf3w: reconcile reads a completion only if it belongs to THIS cloud chain.

A re-analysis hold is written over a file whose analysis already completed. Reconcile's success guards
(``observe_analysis_completed``: the vanished-Job / no-callback terminal path and the wedged-pod guard)
used to read bare ``analysis_completed_at IS NOT NULL``, so the OLD result passed for the callback of the
current attempt: a vanished Job was recorded SUCCEEDED with nothing re-analysed, and a wedged pod was never
terminalized. A completion now counts only when it is not older than ``cloud_job.created_at``.

Each pair below runs the same path twice: with a completion older than the chain (a re-analysis, now
re-driven / terminalized) and with one newer than it (a first pass whose callback landed, unchanged: still
success). Real Postgres; the kube/S3 seams are the same fakes the recovery_cloud families use.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func

from phaze.models.analysis import AnalysisResult
from phaze.models.cloud_job import CloudJobStatus
from phaze.tasks.reconcile_cloud_jobs import reconcile_cloud_jobs
from tests._queue_fakes import DedupFakeQueue
from tests.analyze.recovery_cloud.redrive.test_reconcile import (
    GetJobSpy,
    _make_ctx,
    _patch_cap,
    _patch_seam,
    _read_cloud_job,
    _seed,
)
from tests.analyze.recovery_cloud.wedge.test_reconcile import (
    GetJobSpy as WedgeGetJobSpy,
    GetWorkloadSpy as WedgeGetWorkloadSpy,
    ListPodsSpy as WedgeListPodsSpy,
    _make_ctx as _wedge_ctx,
    _patch_cap as _wedge_cap,
    _patch_seam as _wedge_seam,
    _read_cloud_job as _wedge_read,
    _seed as _wedge_seed,
)
from tests.kube_fakes import ADMITTED, fake_job, fake_pod


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _old() -> datetime:
    """Before the chain: every ``cloud_job.created_at`` here is the test transaction's (frozen) start."""
    return datetime.now(UTC) - timedelta(days=1)


@pytest.mark.asyncio
async def test_vanished_job_with_an_old_completion_is_redriven_not_recorded_as_success(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-analysis whose Job vanished: the previous analysis is not this chain's result, so it re-drives."""
    _patch_cap(monkeypatch, cap=3)
    fid, name = await _seed(session, attempts=0)
    session.add(AnalysisResult(file_id=fid, analysis_completed_at=_old()))
    await session.commit()
    queue = DedupFakeQueue("controller")
    _, _, dj, _ = _patch_seam(monkeypatch, get_job=GetJobSpy(None))

    tally = await reconcile_cloud_jobs(_make_ctx(queue))

    cj = await _read_cloud_job(session, fid)
    assert (cj.status, cj.attempts) == (CloudJobStatus.SUBMITTED.value, 1)
    assert [t for t, _ in queue.captured] == ["submit_cloud_job"]
    assert dj.calls == [name]
    assert tally["redriven"] == 1
    assert tally.get("succeeded", 0) == 0


@pytest.mark.asyncio
async def test_vanished_job_with_a_completion_newer_than_the_chain_still_records_success(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first-pass case phaze-2o8p fixed is unchanged: the callback landed after the hold, so it is success."""
    _patch_cap(monkeypatch, cap=3)
    fid, _name = await _seed(session, attempts=0)
    session.add(
        AnalysisResult(file_id=fid, analysis_completed_at=func.now())
    )  # DB time, as put_analysis stamps it: host time can trail the DB clock and read as older than the hold (phaze-8zf3w)
    await session.commit()
    queue = DedupFakeQueue("controller")
    _patch_seam(monkeypatch, get_job=GetJobSpy(None))

    tally = await reconcile_cloud_jobs(_make_ctx(queue))

    cj = await _read_cloud_job(session, fid)
    assert (cj.status, cj.attempts) == (CloudJobStatus.SUCCEEDED.value, 0)
    assert queue.captured == []
    assert tally["succeeded"] == 1


@pytest.mark.parametrize("terminalized", [True, False], ids=["old-completion", "this-chain-completed"])
@pytest.mark.asyncio
async def test_a_wedged_pod_is_terminalized_unless_this_chain_completed(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, terminalized: bool
) -> None:
    """An old completion no longer stands the wedge verdict down; a completion of this chain still does."""
    _wedge_cap(monkeypatch, cap=3)
    fid, name = await _wedge_seed(session, status=CloudJobStatus.RUNNING.value)
    session.add(AnalysisResult(file_id=fid, analysis_completed_at=_old() if terminalized else func.now()))
    await session.commit()
    queue = DedupFakeQueue("controller")
    _, _, dj, _ = _wedge_seam(
        monkeypatch,
        # Non-terminal on the first read, gone on the confirm-gone read (the re-drive race guard).
        get_job=WedgeGetJobSpy(fake_job(name=name, active=1), None),
        get_workload=WedgeGetWorkloadSpy(ADMITTED),
        list_pods=WedgeListPodsSpy(fake_pod("Pending", waiting_reason="ImagePullBackOff")),
    )

    tally = await reconcile_cloud_jobs(_wedge_ctx(queue))

    cj = await _wedge_read(session, fid)
    if terminalized:
        assert cj.attempts == 1
        assert dj.calls == [name]
        assert [t for t, _ in queue.captured] == ["submit_cloud_job"]
    else:
        assert cj.attempts == 0
        assert dj.calls == []
        assert queue.captured == []
        assert tally["running"] == 1
