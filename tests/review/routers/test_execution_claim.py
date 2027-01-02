"""phaze-jm3z5: POST /execution/start claims the proposals it dispatches (APPROVED -> EXECUTING).

Review R1 F1 [blocker]: approve, POST /execution/start ("Dispatched 1 proposal"), then undo, edit and
reject all returned 200 while ``saq_jobs`` still held the job with the OLD source, destination and
filename -- and the agent then moved the file. A dispatched proposal had no state of its own: it
stayed APPROVED until the agent reported, and ``UNDO_FROM`` includes APPROVED.

Every test here runs against real PostgreSQL (the ``session`` fixture) and, where dispatch is
involved, the real Redis harness with the real claim/release/promote Lua, so the claim, the
sentinel and the release are exercised end to end. Only the per-agent broker enqueue is a double.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
import redis.asyncio as redis_async
from sqlalchemy import select, update

from phaze.database import get_session
from phaze.main import create_app
from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import APPROVE_REJECT_FROM, TERMINAL_STATUSES, TRANSITIONS, UNDO_FROM, ProposalStatus, RenameProposal, allowed_from
from phaze.routers import agent_proposals
from phaze.routers.agent_exec_batches import ACTIVE_DISPATCH_KEY
from phaze.routers.proposals import _ROW_STATE_FOR_STATUS
from phaze.services.agent_task_router import AmbiguousEnqueueError
from phaze.services.collision import detect_collisions, get_collision_ids, get_review_collision_ids
from phaze.services.execution_dispatch import claim_approved_proposals, release_unsent_proposals
from phaze.services.pipeline import get_stage_progress
from phaze.services.proposal_queries import get_proposal_stats
from phaze.services.review_changes import _REVIEW_STATUS_FOR, _build_changes_review_row, _changes_review_stats
from tests._execute_capability import execute_capable_status
from tests._execute_start import post_execute_start
from tests._queue_fakes import install_fake_queues
from tests._same_origin import SAME_ORIGIN_HEADERS


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from sqlalchemy.ext.asyncio import AsyncSession


_REDIS_URL = os.environ.get("PHAZE_REDIS_URL", "redis://localhost:6380/0")
_EXEC_KEY_PATTERNS = ("exec:*", "exec_progress_req:*", "execdispatch:*", "exec_unreadable_wait:*")


@pytest_asyncio.fixture
async def redis_client() -> AsyncGenerator[redis_async.Redis]:
    """The seat's real Redis, ``decode_responses=True`` like production, with the exec namespaces cleared around each test."""
    client: redis_async.Redis = redis_async.Redis.from_url(_REDIS_URL, decode_responses=True)

    async def _clear() -> None:
        for pattern in _EXEC_KEY_PATTERNS:
            keys = [key async for key in client.scan_iter(match=pattern, count=100)]
            if keys:
                await client.delete(*keys)

    await _clear()
    try:
        yield client
    finally:
        await _clear()
        await client.aclose()


@pytest_asyncio.fixture
async def app_client(session: AsyncSession, redis_client: redis_async.Redis) -> AsyncGenerator[tuple[AsyncClient, AsyncMock]]:
    """The REAL application (every router), on the test session and the seat's Redis; the broker enqueue is a double."""
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    # phaze-zfbb0: the real app refuses a state-changing browser request without same-origin evidence.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=SAME_ORIGIN_HEADERS) as client:
        install_fake_queues(client)
        enqueue = AsyncMock(return_value=None)
        app.state.task_router = SimpleNamespace(enqueue_for_agent=enqueue)
        app.state.redis = redis_client
        yield client, enqueue


async def _agent(session: AsyncSession, agent_id: str = "agent-a", *, revoked: bool = False) -> None:
    from datetime import UTC, datetime

    session.add(
        Agent(
            id=agent_id,
            name=agent_id,
            scan_roots=["/music"],
            revoked_at=datetime.now(UTC) if revoked else None,
            last_status=execute_capable_status(),
        )
    )
    await session.commit()


async def _proposal(
    session: AsyncSession,
    *,
    agent_id: str = "agent-a",
    status: ProposalStatus = ProposalStatus.APPROVED,
    name: str | None = None,
    proposed_path: str | None = "performances/Example",
    proposed_filename: str | None = None,
) -> SimpleNamespace:
    """Seed a file + proposal; returns a plain ``id`` handle, which (unlike the ORM row) never expires under ``_row``."""
    name = name or uuid.uuid4().hex[:12]
    file_id = uuid.uuid4()
    sha256 = uuid.uuid4().hex + uuid.uuid4().hex
    session.add(
        FileRecord(
            id=file_id,
            sha256_hash=sha256,
            original_path=f"/music/in/{name}.mp3",
            original_filename=f"{name}.mp3",
            current_path=f"/music/in/{name}.mp3",
            file_type="mp3",
            file_size=1_000,
            agent_id=agent_id,
        )
    )
    await session.flush()
    proposal = RenameProposal(
        id=uuid.uuid4(),
        file_id=file_id,
        proposed_filename=proposed_filename or f"Renamed {name}.mp3",
        proposed_path=proposed_path,
        confidence=0.95,
        status=status.value,
        # phaze-ys1oo: an approval stores the content it was checked against; a release back to approved keeps it.
        approved_sha256=sha256 if status in (ProposalStatus.APPROVED, ProposalStatus.EXECUTING) else None,
    )
    session.add(proposal)
    await session.commit()
    return SimpleNamespace(id=proposal.id)


async def _row(session: AsyncSession, proposal_id: uuid.UUID) -> RenameProposal:
    session.expire_all()
    return (await session.execute(select(RenameProposal).where(RenameProposal.id == proposal_id))).scalar_one()


def _snapshot(row: RenameProposal) -> tuple[Any, ...]:
    return (row.status, row.proposed_filename, row.proposed_path, row.exec_batch_id, row.updated_at)


# The state machine


def test_the_transition_table_covers_every_status_and_executing_is_left_only_by_the_agent() -> None:
    assert set(TRANSITIONS) == set(ProposalStatus)
    assert all(not TRANSITIONS[status] for status in TERMINAL_STATUSES)
    assert allowed_from(ProposalStatus.EXECUTING) == {ProposalStatus.APPROVED}, "only dispatch enters EXECUTING, and only from APPROVED"
    assert TRANSITIONS[ProposalStatus.EXECUTING] == {ProposalStatus.EXECUTED, ProposalStatus.FAILED}
    # The release (executing -> approved) is the dispatcher withdrawing its own claim, never an operator edge.
    assert ProposalStatus.APPROVED not in TRANSITIONS[ProposalStatus.EXECUTING]


def test_the_operator_from_sets_are_unchanged_and_exclude_executing() -> None:
    """Derived from TRANSITIONS now, but they must still be exactly the sets the review routes always used."""
    assert frozenset({ProposalStatus.PENDING}) == APPROVE_REJECT_FROM
    assert frozenset({ProposalStatus.PENDING, ProposalStatus.APPROVED, ProposalStatus.REJECTED}) == UNDO_FROM
    assert ProposalStatus.EXECUTING not in APPROVE_REJECT_FROM | UNDO_FROM


# Acceptance: after a dispatch, undo / edit / reject are refused and the row is unchanged


async def _dispatch(client: AsyncClient, session: AsyncSession) -> str:
    response = await post_execute_start(client, session)
    assert response.status_code == 200, response.text
    return response.text


async def test_undo_edit_and_reject_are_refused_on_a_dispatched_proposal_and_leave_the_row_unchanged(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    await _agent(session)
    proposal = await _proposal(session)

    body = await _dispatch(client, session)
    assert "Dispatched 1 proposal" in body
    assert enqueue.await_count == 1
    claimed = await _row(session, proposal.id)
    assert claimed.status == ProposalStatus.EXECUTING
    # The claim names the batch the sentinel names: the row is tied to the job that carries it.
    assert str(claimed.exec_batch_id) == await redis_client.get(ACTIVE_DISPATCH_KEY)
    before = _snapshot(claimed)
    # The row's CURRENT version token, so only the status guard can be what refuses each write.
    token = {"expected_updated_at": claimed.updated_at.isoformat()}

    undo = await client.patch(f"/proposals/{proposal.id}/undo", data=token)
    edit = await client.patch(
        f"/proposals/{proposal.id}/edit", data={"proposed_filename": "JUDGE EDITED NAME.mp3", "proposed_path": claimed.proposed_path or "", **token}
    )
    edit_path = await client.patch(
        f"/proposals/{proposal.id}/edit", data={"proposed_filename": claimed.proposed_filename, "proposed_path": "elsewhere/Unreviewed", **token}
    )
    reject = await client.patch(f"/proposals/{proposal.id}/reject", data=token)

    assert [undo.status_code, edit.status_code, edit_path.status_code, reject.status_code] == [409, 409, 409, 409]
    assert _snapshot(await _row(session, proposal.id)) == before


async def test_bulk_undo_skips_a_claimed_row_and_still_reverts_an_unclaimed_one(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    claimed = await _proposal(session)
    await _dispatch(client, session)
    # Approved AFTER the dispatch, so this one is not in the batch: the control that bulk undo still works.
    unclaimed = await _proposal(session)
    # Read each row's fields before the next _row() expires it.
    before = _snapshot(await _row(session, claimed.id))
    unclaimed_row = await _row(session, unclaimed.id)
    unclaimed_status, unclaimed_updated_at = unclaimed_row.status, unclaimed_row.updated_at
    assert (before[0], unclaimed_status) == (ProposalStatus.EXECUTING, ProposalStatus.APPROVED)
    # Each row's CURRENT version token, so only the status guard can keep the claimed row out.
    tokens = [f"{claimed.id}|{before[4].isoformat()}|digest", f"{unclaimed.id}|{unclaimed_updated_at.isoformat()}|digest"]

    response = await client.patch("/proposals/bulk/undo", data={"review_tokens": tokens})

    assert response.status_code == 200, response.text
    assert "1 reverted, 1 skipped" in response.text
    assert _snapshot(await _row(session, claimed.id)) == before
    assert (await _row(session, unclaimed.id)).status == ProposalStatus.PENDING


# Acceptance: a start that dispatches nothing leaves every row APPROVED with exec_batch_id NULL


async def test_a_refused_start_releases_every_row_it_claimed(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    client, enqueue = app_client
    await _agent(session)
    first = await _proposal(session)
    await _dispatch(client, session)  # holds the single-dispatch sentinel; its job never reports
    later = [await _proposal(session), await _proposal(session)]

    body = await _dispatch(client, session)

    assert enqueue.await_count == 1, "the refused start enqueued nothing"
    assert "/execution/progress/" in body, "the refusal re-attaches to the running batch (phaze-2tsw9)"
    for proposal in later:
        row = await _row(session, proposal.id)
        assert (row.status, row.exec_batch_id) == (ProposalStatus.APPROVED, None)
    assert (await _row(session, first.id)).status == ProposalStatus.EXECUTING, "the running batch keeps its claim"


async def test_a_start_whose_chunk_never_enqueues_releases_every_row(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    client, enqueue = app_client
    await _agent(session)
    await _agent(session, "agent-b")
    proposals = [await _proposal(session), await _proposal(session), await _proposal(session, agent_id="agent-b")]
    enqueue.side_effect = RuntimeError("broker refused before the connection was live")

    await _dispatch(client, session)

    assert enqueue.await_count == 2
    for proposal in proposals:
        row = await _row(session, proposal.id)
        assert (row.status, row.exec_batch_id) == (ProposalStatus.APPROVED, None)


async def test_a_partial_start_releases_only_the_chunk_that_never_enqueued(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    client, enqueue = app_client
    await _agent(session)
    await _agent(session, "agent-b")
    sent = await _proposal(session)
    unsent = await _proposal(session, agent_id="agent-b")

    async def _enqueue(**kwargs: Any) -> None:
        if kwargs["agent_id"] == "agent-b":
            raise RuntimeError("definitely never sent")

    enqueue.side_effect = _enqueue

    await _dispatch(client, session)

    assert (await _row(session, sent.id)).status == ProposalStatus.EXECUTING
    row = await _row(session, unsent.id)
    assert (row.status, row.exec_batch_id) == (ProposalStatus.APPROVED, None)


async def test_an_ambiguous_enqueue_leaves_its_rows_claimed(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    """The job may exist on the broker: releasing the row would let the next Execute move the file twice."""
    client, enqueue = app_client
    await _agent(session)
    proposal = await _proposal(session)
    enqueue.side_effect = AmbiguousEnqueueError("connection dropped after the INSERT was sent")

    await _dispatch(client, session)

    row = await _row(session, proposal.id)
    assert row.status == ProposalStatus.EXECUTING
    assert row.exec_batch_id is not None


async def test_the_claim_skips_revoked_agents_and_rows_in_other_states(session: AsyncSession) -> None:
    """Only APPROVED rows on live agents are claimed: the population the Execute preflight shows."""
    await _agent(session)
    await _agent(session, "agent-gone", revoked=True)
    claimable = await _proposal(session)
    others = [await _proposal(session, status=status) for status in ProposalStatus if status is not ProposalStatus.APPROVED]
    revoked = await _proposal(session, agent_id="agent-gone")
    batch_id = uuid.uuid4()

    groups = await claim_approved_proposals(session, batch_id)
    await session.commit()

    assert {item.proposal_id for items in groups.values() for item in items} == {claimable.id}
    assert (await _row(session, claimable.id)).exec_batch_id == batch_id
    assert (await _row(session, revoked.id)).status == ProposalStatus.APPROVED
    for proposal in others:
        assert (await _row(session, proposal.id)).exec_batch_id is None


async def test_release_touches_only_its_own_batch_and_rows_still_executing(session: AsyncSession) -> None:
    await _agent(session)
    mine, reported, other = await _proposal(session), await _proposal(session), await _proposal(session)
    batch_id, other_batch = uuid.uuid4(), uuid.uuid4()
    await claim_approved_proposals(session, batch_id)
    await session.execute(update(RenameProposal).where(RenameProposal.id == reported.id).values(status=ProposalStatus.EXECUTED.value))
    await session.execute(update(RenameProposal).where(RenameProposal.id == other.id).values(exec_batch_id=other_batch))
    await session.commit()

    released = await release_unsent_proposals(session, batch_id, [mine.id, reported.id, other.id])

    assert released == 1
    assert ((await _row(session, mine.id)).status, (await _row(session, mine.id)).exec_batch_id) == (ProposalStatus.APPROVED, None)
    assert (await _row(session, reported.id)).status == ProposalStatus.EXECUTED
    assert (await _row(session, other.id)).exec_batch_id == other_batch


# Acceptance: the agent callback


@pytest.mark.parametrize("current", list(ProposalStatus))
@pytest.mark.parametrize("reported", [ProposalStatus.EXECUTED, ProposalStatus.FAILED])
async def test_the_agent_callback_accepts_executing_and_approved_and_refuses_every_other_transition(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], current: ProposalStatus, reported: ProposalStatus
) -> None:
    """An APPROVED row's report needs evidence its move started (phaze-7c4gr, review R1 F5), which this row has.

    Without that evidence the same report is a 409: ``test_agent_proposal_late_report.py``.
    """
    from fastapi import FastAPI

    from phaze.models.execution import ExecutionLog

    agent, token = seed_test_agent
    proposal = await _proposal(session, agent_id=agent.id, status=current)
    source = (
        await session.execute(
            select(FileRecord.current_path).join(RenameProposal, RenameProposal.file_id == FileRecord.id).where(RenameProposal.id == proposal.id)
        )
    ).scalar_one()
    session.add(
        ExecutionLog(
            proposal_id=proposal.id,
            operation="move",
            source_path=source,
            destination_path="d",
            sha256_verified=True,
            status="completed" if reported == ProposalStatus.EXECUTED else "failed",
            error_message=None if reported == ProposalStatus.EXECUTED else "copy: no space left",
        )
    )
    await session.commit()
    app = FastAPI()
    app.include_router(agent_proposals.router)
    app.dependency_overrides[get_session] = lambda: session

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {token}"}) as client:
        response = await client.patch(f"/api/internal/agent/proposals/{proposal.id}/state", json={"proposal_state": reported.value})

    if current in (ProposalStatus.EXECUTING, ProposalStatus.APPROVED):
        assert response.status_code == 200, response.text
        assert (await _row(session, proposal.id)).status == reported
    elif current == reported:
        assert response.status_code == 200, "a replayed terminal report stays an idempotent no-op"
    else:
        assert response.status_code == 409, response.text
        assert (await _row(session, proposal.id)).status == current


# Acceptance: collision detection treats an executing row's destination as taken


async def test_an_executing_rows_destination_collides_with_an_approved_and_a_pending_row(session: AsyncSession) -> None:
    await _agent(session)
    executing = await _proposal(session, status=ProposalStatus.EXECUTING, proposed_path="performances/Same", proposed_filename="Same.mp3")
    approved = await _proposal(session, proposed_path="performances/Same", proposed_filename="Same.mp3")
    pending = await _proposal(session, status=ProposalStatus.PENDING, proposed_path="performances/Same", proposed_filename="Same.mp3")

    assert await detect_collisions(session) == [("performances/Same/Same.mp3", 2)]
    assert await get_collision_ids(session) == {str(executing.id), str(approved.id)}
    assert await get_review_collision_ids(session) == {str(executing.id), str(approved.id), str(pending.id)}

    # Control: once the move is reported, the destination is no longer reserved by an in-flight job.
    await session.execute(update(RenameProposal).where(RenameProposal.id == executing.id).values(status=ProposalStatus.EXECUTED.value))
    await session.commit()
    assert await detect_collisions(session) == []


# Acceptance: proposal stats still sum to total, and the Execute stage total counts executing rows


async def test_proposal_stats_sum_to_total_and_the_execute_total_counts_executing_rows(session: AsyncSession) -> None:
    await _agent(session)
    for status in ProposalStatus:
        await _proposal(session, status=status)
    await _proposal(session, status=ProposalStatus.EXECUTING)

    stats = await get_proposal_stats(session)
    progress = await get_stage_progress(session)
    review = await _changes_review_stats(session)

    assert stats.executing == 2
    assert stats.pending + stats.approved + stats.executing + stats.executed + stats.rejected + stats.failed == stats.total == 7
    assert stats.approved == 1, "approved stays 'still to dispatch': a claimed row has left it"
    assert progress["execute"]["total"] == 3, "one approved file + two executing files"
    assert review.needs_review + review.approved + review.executed + review.blocked + review.rejected == review.all == 7
    assert review.approved == stats.approved == 1, "Changes Review's Approved is the Execute page's approved count (phaze-mt925)"
    assert review.executed == stats.executing + stats.executed == 3, "executing and executed rows have their own tab"


# Acceptance: no status falls through to a default mapping


@pytest.mark.parametrize("status", list(ProposalStatus))
def test_every_status_has_its_own_review_bucket_and_row_state(status: ProposalStatus) -> None:
    assert status in _REVIEW_STATUS_FOR, "review_changes maps every status explicitly"
    assert status in _ROW_STATE_FOR_STATUS, "routers/proposals maps every status explicitly"
    expected_bucket = {
        ProposalStatus.PENDING: "needs_review",
        ProposalStatus.APPROVED: "approved",
        ProposalStatus.EXECUTING: "executed",
        ProposalStatus.EXECUTED: "executed",
        ProposalStatus.FAILED: "blocked",
        ProposalStatus.REJECTED: "rejected",
    }[status]
    proposal = SimpleNamespace(
        id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        file=SimpleNamespace(original_filename="a.mp3", current_path="/music/a.mp3", set_profile=None),
        proposed_filename="A.mp3",
        proposed_path=None,
        confidence=0.95,
        status=status.value,
        reason=None,
        context_used=None,
        sent_back_reason=None,  # phaze-ys1oo: a column of every proposal row
        updated_at=SimpleNamespace(isoformat=lambda: "2026-12-15T00:00:00+00:00"),
    )
    row = _build_changes_review_row(proposal, set(), lambda _p: "digest")  # type: ignore[arg-type]
    assert row["status"] == expected_bucket
    assert _ROW_STATE_FOR_STATUS[status] == {ProposalStatus.REJECTED: "rejected"}.get(status, status.value)


async def test_a_claimed_row_renders_as_executing_with_no_undo_in_changes_review(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    proposal = await _proposal(session)
    await _dispatch(client, session)

    response = await client.get("/s/rename?status=executed", headers={"HX-Request": "true"})

    assert response.status_code == 200, response.text
    start = response.text.index(f'id="rename-row-{proposal.id}"')
    following = response.text.find('id="rename-row-', start + 1)
    row_html = response.text[start : following if following != -1 else len(response.text)]
    assert "executing …" in row_html
    assert 'data-review-action="undo"' not in row_html


# phaze-mt925: Changes Review's Approved is the Execute page's Approved metric


def test_every_proposal_status_is_under_exactly_one_non_all_tab() -> None:
    """The enum, not a hand-typed list: a status added without a tab fails here (the import-time guard in review_changes fails first)."""
    from phaze.services.review_changes import _CHANGES_STATUS_MAP, CHANGES_TAB_KEYS

    homes = [tab for status in ProposalStatus for tab, statuses in _CHANGES_STATUS_MAP.items() if status in statuses]
    assert len(homes) == len(list(ProposalStatus)), "a status sits under no tab, or under more than one"
    assert {tab: [s.value for s in statuses] for tab, statuses in _CHANGES_STATUS_MAP.items()}["executed"] == ["executing", "executed"]
    assert ("all", *_CHANGES_STATUS_MAP) == CHANGES_TAB_KEYS, "the tab list the page, the counts refresh and the bulk preview share"


async def test_approved_equals_the_execute_pages_approved_metric_not_its_ready_count(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    """Execute shows Approved (every persisted ``approved`` row) and a smaller ready count (what a batch would run); Review's Approved is the former."""
    import re

    client, _enqueue = app_client
    await _agent(session)
    await _agent(session, "agent-revoked", revoked=True)
    await _proposal(session)  # ready
    await _proposal(session, proposed_filename="bad/name.mp3")  # approved, but breaks a filename rule: Execute will not run it
    await _proposal(session, agent_id="agent-revoked")  # approved, on a revoked agent: excluded from the batch
    await _proposal(session, status=ProposalStatus.EXECUTING)
    await _proposal(session, status=ProposalStatus.EXECUTED)

    apply_html = (await client.get("/s/apply", headers={"HX-Request": "true"})).text
    metric = re.search(r"<dt[^>]*>\s*Approved\s*</dt>\s*<dd[^>]*>\s*([\d,]+)\s*</dd>", apply_html)
    assert metric is not None, "Execute's Approved metric did not render"
    review = await _changes_review_stats(session)
    assert int(metric.group(1).replace(",", "")) == review.approved == 3
    assert review.executed == 2
    ready = re.search(r"Execute ([\d,]+) approved operation", apply_html)
    assert ready is not None and int(ready.group(1)) < review.approved, "the ready count is a different, smaller number"
