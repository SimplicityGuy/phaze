"""Review poll parity and failure semantics on the same data as the stage readers."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
import uuid

import pytest

from phaze.models.companion_junk_review import CompanionJunkReview
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.pipeline.dashboard_stats import _build_dag_context
from phaze.services.dedup import count_duplicate_groups
from phaze.services.execution_dispatch import count_ready, read_ready_candidates
from phaze.services.junk_review_page import count_open_groups
from phaze.services.pipeline import review_counts
from phaze.services.proposal_queries import get_proposal_stats
from phaze.services.review import count_cue_review_candidates
from tests.review.routers.test_cue import _create_approved_tracklist_with_file


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def reset_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_counts, "_review_cache", {"reviewPending": 0, "reviewDedupe": 0, "reviewJunk": 0, "executeReady": 0})
    monkeypatch.setattr(review_counts, "_review_cache_measured_at", 0.0)
    monkeypatch.setattr(review_counts, "_review_cache_available", False)


@pytest.mark.asyncio
async def test_cached_dag_review_counts_equal_stage_pages(session: AsyncSession) -> None:
    _, original = await _create_approved_tracklist_with_file(session, artist="Test Artist", event="Test Event")
    duplicate = FileRecord(
        id=uuid.uuid4(),
        agent_id=original.agent_id,
        sha256_hash=original.sha256_hash,
        original_path="/synthetic/duplicate.mp3",
        original_filename="duplicate.mp3",
        current_path="/synthetic/duplicate.mp3",
        file_type="mp3",
        file_size=original.file_size,
    )
    session.add(duplicate)
    await session.flush()
    session.add(RenameProposal(file_id=duplicate.id, proposed_filename="renamed.mp3", status=ProposalStatus.PENDING))
    session.add(
        CompanionJunkReview(
            agent_id=original.agent_id,
            original_path="/synthetic/info.nfo",
            sha256_hash="a" * 64,
            file_type="nfo",
            file_size=120,
            reason="known_stamp",
            content_group="a" * 64,
        )
    )
    await session.flush()
    await review_counts.refresh_review_counts()
    dag = (await _build_dag_context(SimpleNamespace(), session, {}))["dag"]
    assert dag["reviewCountsKnown"] == 1
    assert dag["reviewPending"] == (await get_proposal_stats(session)).pending == 1
    assert dag["reviewDedupe"] == await count_duplicate_groups(session) == 1
    assert dag["reviewJunk"] == await count_open_groups(session) == 1
    assert dag["executeReady"] == await count_ready(await read_ready_candidates(session))


@pytest.mark.asyncio
async def test_failed_refresh_retains_last_good_but_poll_marks_unknown(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    good = {"reviewPending": 11, "reviewDedupe": 7, "reviewJunk": 5, "executeReady": 3}
    ready = review_counts.ReadyCandidates([], frozenset())
    monkeypatch.setattr(review_counts, "_read_review_counts", AsyncMock(return_value=({k: v for k, v in good.items() if k != "executeReady"}, ready)))
    monkeypatch.setattr(review_counts, "count_ready", AsyncMock(return_value=good["executeReady"]))
    await review_counts.refresh_review_counts()
    assert review_counts.get_cached_review_counts()["reviewCountsKnown"] == 1
    monkeypatch.setattr(review_counts, "_read_review_counts", AsyncMock(side_effect=RuntimeError("read failed")))
    with pytest.raises(RuntimeError, match="read failed"):
        await review_counts.refresh_review_counts()
    assert review_counts.get_cached_review_counts() == {**good, "reviewCountsKnown": 0}
    response = await client.get("/pipeline/stats")
    assert response.status_code == 200
    assert "dag-seed-reviewCountsKnown" in response.text
    assert "$store.pipeline.reviewCountsKnown = 0" in response.text
    assert "$store.pipeline.reviewDedupe = 7" in response.text
    # phaze-ejxke: the Execute badge's "N ready" rides the same known flag, so a failed refresher leaves a dash, never the old number.
    assert "$store.pipeline.executeReady = 3" in response.text


@pytest.mark.asyncio
async def test_unmeasured_poll_emits_unknown(client: AsyncClient) -> None:
    assert review_counts.get_cached_review_counts()["reviewCountsKnown"] == 0
    response = await client.get("/pipeline/stats")
    assert response.status_code == 200
    assert "$store.pipeline.reviewCountsKnown = 0" in response.text


@pytest.mark.asyncio
async def test_cue_read_error_cannot_poison_cache(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, "execute", AsyncMock(side_effect=RuntimeError("cue unavailable")))
    assert await count_cue_review_candidates(session) == 0
    with pytest.raises(RuntimeError, match="cue unavailable"):
        await count_cue_review_candidates(session, strict=True)


def test_cache_reader_returns_independent_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_counts, "_review_cache", {"reviewPending": 4, "reviewDedupe": 3, "reviewJunk": 2, "executeReady": 1})
    copy = review_counts.get_cached_review_counts()
    copy["reviewPending"] = 900
    assert review_counts.get_cached_review_counts()["reviewPending"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_review_refresh_loop_survives_failures_and_cancels(monkeypatch: pytest.MonkeyPatch, failure: bool) -> None:
    import phaze.main as main

    refresh = AsyncMock(side_effect=RuntimeError("read failed") if failure else None)
    monkeypatch.setattr(main, "refresh_review_counts", refresh)
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await main._review_refresh_loop()
    refresh.assert_awaited_once()
    sleep.assert_awaited_once_with(review_counts._REVIEW_TTL_SECONDS)


@pytest.mark.asyncio
async def test_dag_attention_reuses_supplied_request_counts(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    import phaze.routers.pipeline.dashboard_stats as stats

    for reader in (
        "get_analysis_failed_count",
        "get_analysis_stalled_count",
        "get_inadmissible_count",
        "get_awaiting_cloud_count",
        "get_cloud_phase_counts",
    ):
        monkeypatch.setattr(stats, reader, AsyncMock(side_effect=AssertionError("duplicate attention read")))
    attention = {"analyzeFailed": 11, "analyzeStalled": 3, "inadmissible": 2, "awaitingCloud": 7, "queuedBehindQuota": 5}
    dag = (await _build_dag_context(SimpleNamespace(), session, {}, attention=attention))["dag"]
    assert {key: dag[key] for key in attention} == attention
    assert all(type(dag[key]) is int for key in attention)


@pytest.mark.asyncio
async def test_refresh_loop_propagates_cancellation_during_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import phaze.main as main

    monkeypatch.setattr(main, "refresh_review_counts", AsyncMock(side_effect=asyncio.CancelledError))
    sleep = AsyncMock()
    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await main._review_refresh_loop()
    sleep.assert_not_awaited()


def test_stalled_refresher_marks_last_good_counts_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_counts, "_review_cache", {"reviewPending": 11, "reviewDedupe": 7, "reviewJunk": 5, "executeReady": 3})
    monkeypatch.setattr(review_counts, "_review_cache_measured_at", 100.0)
    monkeypatch.setattr(review_counts, "_review_cache_available", True)
    monkeypatch.setattr(review_counts.time, "monotonic", lambda: 100.0 + review_counts._REVIEW_MAX_AGE_SECONDS)
    assert review_counts.get_cached_review_counts()["reviewCountsKnown"] == 1
    monkeypatch.setattr(review_counts.time, "monotonic", lambda: 100.0 + review_counts._REVIEW_MAX_AGE_SECONDS + 0.001)
    snapshot = review_counts.get_cached_review_counts()
    assert snapshot["reviewCountsKnown"] == 0
    assert snapshot["reviewDedupe"] == 7


@pytest.mark.asyncio
async def test_default_cue_facade_keeps_session_only_reader_contract(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    import phaze.services.review as review

    async def count(session_arg: AsyncSession) -> int:
        assert session_arg is session
        return 17

    monkeypatch.setattr(review, "_cue_reader", lambda: SimpleNamespace(count_cue_review_candidates=count))
    assert await review.count_cue_review_candidates(session) == 17


@pytest.mark.asyncio
async def test_the_ready_rules_loop_runs_after_the_session_is_released(monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-ejxke: the loop that hands the event loop back never runs while the refresher still holds a connection."""
    events: list[str] = []

    class _Session:
        async def __aenter__(self) -> _Session:
            events.append("open")
            return self

        async def __aexit__(self, *_exc: object) -> None:
            events.append("closed")

    candidates = review_counts.ReadyCandidates([("a", "x.mp3", None, "/m/x.mp3")], frozenset({"a"}))
    monkeypatch.setattr("phaze.database.async_session", lambda: _Session())
    monkeypatch.setattr(
        review_counts, "_read_review_counts", AsyncMock(return_value=({"reviewPending": 1, "reviewDedupe": 2, "reviewJunk": 3}, candidates))
    )

    async def count(_candidates: object) -> int:
        events.append("counted")
        return 1

    monkeypatch.setattr(review_counts, "count_ready", count)
    assert (await review_counts.refresh_review_counts())["executeReady"] == 1
    assert events == ["open", "closed", "counted"]


@pytest.mark.asyncio
async def test_the_live_ready_read_costs_two_queries_and_the_poll_path_costs_none(session: AsyncSession) -> None:
    """phaze-z4o10: the cache still saves what it was built for. Reading the cache runs no SQL; the decision-time live read runs two."""
    from sqlalchemy import event

    statements: list[str] = []
    bind = session.sync_session.get_bind()

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        if statement.lstrip().startswith("SELECT"):
            statements.append(statement)

    event.listen(bind, "before_cursor_execute", record)
    try:
        review_counts.get_cached_review_counts()
        assert statements == [], "the 5 s poll reads memory only"
        assert await review_counts.read_live_execute_ready(session) == 0
        assert len(statements) == 2, statements  # capable agents, then the approved candidates: the rule the refresher uses
        review_counts.note_execute_ready(6)
        assert review_counts.get_cached_review_counts()["executeReady"] == 6
    finally:
        event.remove(bind, "before_cursor_execute", record)


class _AsyncNull:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Session:
    def begin_nested(self) -> _AsyncNull:
        return _AsyncNull()


def _stub_reads(monkeypatch: pytest.MonkeyPatch, pendings: list[int]) -> list[str]:
    """Patch the four readers; ``get_proposal_stats`` answers ``pendings`` in order. Returns the call log."""
    log: list[str] = []
    answers = iter(pendings)

    async def stats(_session: object) -> Any:
        log.append("pending")
        return SimpleNamespace(pending=next(answers))

    async def candidates(_session: object) -> review_counts.ReadyCandidates:
        log.append("candidates")
        return review_counts.ReadyCandidates([], frozenset())

    monkeypatch.setattr(review_counts, "get_proposal_stats", stats)
    monkeypatch.setattr(review_counts, "count_duplicate_groups", AsyncMock(return_value=3))
    monkeypatch.setattr(review_counts, "count_open_groups", AsyncMock(return_value=4))
    monkeypatch.setattr(review_counts, "read_ready_candidates", candidates)
    return log


@pytest.mark.asyncio
async def test_the_refresher_reads_again_when_pending_moved_under_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-z4o10: a decision landing between the pending read and the candidates read is never published as one pair."""
    # First try: pending 2, candidates, then pending re-read 0 (a decision committed in between): start over. Second try is stable at 0.
    log = _stub_reads(monkeypatch, [2, 0, 0, 0])
    counts, _candidates = await review_counts._read_review_counts(_Session())
    assert counts["reviewPending"] == 0
    assert log == ["pending", "candidates", "pending", "pending", "candidates", "pending"]


@pytest.mark.asyncio
async def test_a_pending_count_that_never_settles_fails_the_refresh_and_keeps_the_last_good_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_reads(monkeypatch, [1, 2, 3, 4, 5, 6])
    with pytest.raises(review_counts.InconsistentReviewReadError):
        await review_counts._read_review_counts(_Session())


@pytest.mark.asyncio
async def test_a_refresh_that_started_before_a_decision_cannot_overwrite_what_the_decision_noted(monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-z4o10: the read is in flight, the decision notes pending 0 / ready 2, the stale read (pending 2 / ready 0) finishes after."""
    inside = asyncio.Event()
    release = asyncio.Event()

    async def slow_read(_session: object) -> tuple[dict[str, int], review_counts.ReadyCandidates]:
        inside.set()
        await release.wait()
        return {"reviewPending": 2, "reviewDedupe": 7, "reviewJunk": 5}, review_counts.ReadyCandidates([], frozenset())

    monkeypatch.setattr(review_counts, "_read_review_counts", slow_read)
    monkeypatch.setattr(review_counts, "count_ready", AsyncMock(return_value=0))
    refresh = asyncio.ensure_future(review_counts.refresh_review_counts())
    await inside.wait()
    review_counts.note_review_pending(0)
    review_counts.note_execute_ready(2)
    release.set()
    await refresh
    cached = review_counts.get_cached_review_counts()
    assert (cached["reviewPending"], cached["executeReady"]) == (0, 2), "the decision's counts are newer than the read that began before it"
    assert (cached["reviewDedupe"], cached["reviewJunk"]) == (7, 5), "the counts no decision moves still come from the read"
    assert cached["reviewCountsKnown"] == 1


@pytest.mark.asyncio
async def test_a_refresh_with_no_decision_in_flight_stores_what_it_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        review_counts,
        "_read_review_counts",
        AsyncMock(return_value=({"reviewPending": 2, "reviewDedupe": 7, "reviewJunk": 5}, review_counts.ReadyCandidates([], frozenset()))),
    )
    monkeypatch.setattr(review_counts, "count_ready", AsyncMock(return_value=1))
    await review_counts.refresh_review_counts()
    cached = review_counts.get_cached_review_counts()
    assert (cached["reviewPending"], cached["executeReady"]) == (2, 1)


@pytest.mark.asyncio
async def test_a_busy_refresh_keeps_the_last_good_counts_known_until_the_age_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-z4o10: pending that will not settle is busy, not broken. Known before, known after with the old numbers; unknown past the age limit."""
    good = {"reviewPending": 11, "reviewDedupe": 7, "reviewJunk": 5, "executeReady": 3}
    ready = review_counts.ReadyCandidates([], frozenset())
    monkeypatch.setattr(review_counts, "_read_review_counts", AsyncMock(return_value=({k: v for k, v in good.items() if k != "executeReady"}, ready)))
    monkeypatch.setattr(review_counts, "count_ready", AsyncMock(return_value=3))
    clock = [100.0]
    monkeypatch.setattr(review_counts.time, "monotonic", lambda: clock[0])
    await review_counts.refresh_review_counts()
    assert review_counts.get_cached_review_counts() == {**good, "reviewCountsKnown": 1}

    monkeypatch.setattr(review_counts, "_read_review_counts", AsyncMock(side_effect=review_counts.InconsistentReviewReadError("moving")))
    clock[0] = 104.0
    assert await review_counts.refresh_review_counts() == good
    assert review_counts.get_cached_review_counts() == {**good, "reviewCountsKnown": 1}, "still known, with the old numbers"
    clock[0] = 100.0 + review_counts._REVIEW_MAX_AGE_SECONDS + 0.001
    assert review_counts.get_cached_review_counts()["reviewCountsKnown"] == 0, "a streak that outlasts the age limit turns unknown"


@pytest.mark.asyncio
async def test_a_busy_refresh_on_a_never_measured_cache_stays_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_counts, "_read_review_counts", AsyncMock(side_effect=review_counts.InconsistentReviewReadError("moving")))
    await review_counts.refresh_review_counts()
    assert review_counts.get_cached_review_counts()["reviewCountsKnown"] == 0
