"""phaze-lolyg: a copy set aside on the Duplicates page is not proposed, approved, claimed or moved.

Operator decision, 2026-12-26 (bead phaze-lolyg comment): "Should archived duplicate copies stay out of
Propose and Execute? I recommend yes." -> "4. yes". The keeper is never affected, an existing proposal
keeps its row and its decision and is shown set aside, and Undo on the Duplicates page makes it
eligible again exactly as it was.

Everything here runs against real PostgreSQL. Every refusal is proved at the WRITE: the copy is set
aside by a second session after the code under test has done its own read and before its guarded
UPDATE runs, so a check made only in that earlier read would let the copy through.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
import uuid

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import event, inspect, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import selectinload

from phaze.models.analysis import AnalysisResult
from phaze.models.dedup_resolution import DedupResolution
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services import execution_dispatch, proposal_queries
from phaze.services.collision import detect_collisions, get_collision_ids, get_review_collision_ids
from phaze.services.dedup import resolve_group, undo_resolve
from phaze.services.execution_dispatch import claim_approved_proposals, count_ready, get_approved_dispatch_selection, read_ready_candidates
from phaze.services.execution_preflight import get_execution_preflight
from phaze.services.pipeline import count_proposal_pending_files, get_proposal_pending_batches, get_stage_progress
from phaze.services.pipeline.review_counts import _read_review_counts
from phaze.services.proposal_queries import (
    ProposalReviewToken,
    bulk_approve_selected_with_tokens,
    count_pending_above_confidence,
    get_proposal_stats,
    get_proposals_page,
    preview_bulk_approval_page,
    proposal_review_digest,
)
from phaze.services.review import get_changes_review_page
from phaze.services.review_changes import _changes_review_stats
from phaze.services.stage_status import dedup_resolved_clause
from phaze.tasks.proposal import generate_proposals
from tests._approved_content import approved_content
from tests._execute_capability import mark_execute_capable


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


_AGENT = "test-fileserver"


async def _copies(
    session: AsyncSession, make_file: Callable[..., Awaitable[FileRecord]], count: int = 2, *, sha: str | None = None
) -> list[FileRecord]:
    """``count`` byte-identical copies whose tags were read and analysis completed: the usual order, before a set-aside."""
    sha = sha or uuid.uuid4().hex + uuid.uuid4().hex
    files = [await make_file(original_filename="set.mp3", sha256=sha) for _ in range(count)]
    for index, record in enumerate(files):
        record.current_path = f"/test/music/folder-{index}-{uuid.uuid4().hex[:6]}/set.mp3"
        session.add(FileMetadata(file_id=record.id, artist="Artist", title="Set"))
        session.add(AnalysisResult(file_id=record.id, bpm=124.0, analysis_completed_at=datetime.now(UTC)))
    await session.commit()
    return files


async def _set_aside(session: AsyncSession, keeper: FileRecord) -> list[dict[str, Any]]:
    """Resolve the keeper's group the way the Duplicates page does; returns the Undo payload."""
    keeper_id = inspect(keeper).identity[0]  # never a lazy load: ``keeper`` may belong to the other session
    group_hash = (await session.execute(select(FileRecord.sha256_hash).where(FileRecord.id == keeper_id))).scalar_one()
    count, states = await resolve_group(session, group_hash, keeper_id)
    assert count > 0, "precondition: the group had copies to set aside"
    await session.commit()
    return states


async def _undo(session: AsyncSession, states: list[dict[str, Any]]) -> None:
    assert await undo_resolve(session, states) == len(states)
    await session.commit()


async def _proposal(
    session: AsyncSession,
    file: FileRecord,
    status: ProposalStatus = ProposalStatus.PENDING,
    *,
    name: str | None = None,
    path: str | None = "performances/Artist",
    confidence: float = 0.95,
) -> uuid.UUID:
    proposal = RenameProposal(
        id=uuid.uuid4(),
        file_id=file.id,
        proposed_filename=name or f"Artist - Set {uuid.uuid4().hex[:6]}.mp3",
        proposed_path=path,
        confidence=confidence,
        status=status.value,
        approved_sha256=approved_content(file.id, status.value),
    )
    session.add(proposal)
    await session.commit()
    return proposal.id


async def _row(session: AsyncSession, proposal_id: uuid.UUID) -> RenameProposal:
    stmt = select(RenameProposal).where(RenameProposal.id == proposal_id).execution_options(populate_existing=True)
    return (await session.execute(stmt)).scalar_one()


async def _token(session: AsyncSession, proposal_id: uuid.UUID) -> ProposalReviewToken:
    stmt = select(RenameProposal).options(selectinload(RenameProposal.file)).where(RenameProposal.id == proposal_id)
    row = (await session.execute(stmt.execution_options(populate_existing=True))).scalar_one()
    return ProposalReviewToken(row.id, row.updated_at, proposal_review_digest(row))


async def _approve(client: AsyncClient, session: AsyncSession, proposal_id: uuid.UUID) -> Any:
    """PATCH approve with the reviewed version the row's Approve button round-trips."""
    token = await _token(session, proposal_id)
    return await client.patch(
        f"/proposals/{proposal_id}/approve", data={"expected_updated_at": token.updated_at.isoformat(), "content_digest": token.content_digest}
    )


def _proposable(batches: list[list[str]]) -> set[str]:
    return {file_id for batch in batches for file_id in batch}


# --- Propose ---------------------------------------------------------------------------------------


async def test_a_set_aside_copy_gets_no_proposal_the_keeper_does_and_undo_brings_it_back(session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """Acceptance 1, 3 and 4 on the Propose gate, its counter and the Propose stage's total."""
    keeper, copy = await _copies(session, make_file)
    count_before = await count_proposal_pending_files(session)
    assert {str(keeper.id), str(copy.id)} <= _proposable(await get_proposal_pending_batches(session, 50)), "precondition: both are proposable"

    states = await _set_aside(session, keeper)
    proposable = _proposable(await get_proposal_pending_batches(session, 50))
    assert str(copy.id) not in proposable
    assert str(keeper.id) in proposable
    assert await count_proposal_pending_files(session) == count_before - 1
    progress = await get_stage_progress(session)
    # The counter and the stage total agree on the new population (stages.py: total - done is the counter).
    assert progress["proposals"]["total"] - progress["proposals"]["done"] == await count_proposal_pending_files(session)

    await _undo(session, states)
    assert {str(keeper.id), str(copy.id)} <= _proposable(await get_proposal_pending_batches(session, 50))
    assert await count_proposal_pending_files(session) == count_before


@asynccontextmanager
async def _same_session(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    yield session


def _task_ctx(session: AsyncSession) -> dict[str, Any]:
    return {"redis": AsyncMock(), "queue": MagicMock(), "proposal_service": AsyncMock(), "async_session": lambda: _same_session(session)}


async def test_a_batch_enqueued_before_the_set_aside_drops_the_copy_and_an_empty_batch_calls_no_llm(
    session: AsyncSession, make_file, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """The dispatcher's Q4 answer: the task's read filter is enough; an emptied batch ends normally with no LLM call."""
    monkeypatch.setattr("phaze.tasks.proposal.check_rate_limit", AsyncMock())
    monkeypatch.setattr("phaze.tasks.proposal.load_companion_targets", AsyncMock(return_value={}))
    monkeypatch.setattr("phaze.tasks.proposal.fetch_companion_contents", AsyncMock(return_value=[]))
    monkeypatch.setattr("phaze.tasks.proposal.validate_selected_proposal_context", AsyncMock(return_value=True))
    store = AsyncMock(return_value=1)
    monkeypatch.setattr("phaze.tasks.proposal.store_proposals", store)
    keeper, copy = await _copies(session, make_file)
    await _set_aside(session, keeper)

    only_copy = _task_ctx(session)
    result = await generate_proposals(only_copy, file_ids=[str(copy.id)], batch_index=0)
    assert result == {"batch": 0, "count": 0, "status": "empty"}
    only_copy["proposal_service"].generate_batch.assert_not_awaited()
    store.assert_not_awaited()

    both = _task_ctx(session)
    result = await generate_proposals(both, file_ids=[str(keeper.id), str(copy.id)], batch_index=1)
    assert result["status"] == "ok"
    sent = both["proposal_service"].generate_batch.await_args.args[0]
    assert len(sent) == 1
    assert store.await_args.args[1] == [str(keeper.id)]


# --- Approve ---------------------------------------------------------------------------------------


async def test_single_approve_refuses_a_copy_set_aside_after_the_page_rendered(
    client: AsyncClient, session: AsyncSession, verify: AsyncSession, make_file
) -> None:  # type: ignore[no-untyped-def]
    """Acceptance 2 (single approve), 3 and 4. The page's token is read first, then another session sets the copy aside."""
    keeper, copy = await _copies(session, make_file)
    keeper_p, copy_p = await _proposal(session, keeper), await _proposal(session, copy)
    rendered_token = await _token(session, copy_p)  # what the Approve button round-trips
    shown = {"expected_updated_at": rendered_token.updated_at.isoformat(), "content_digest": rendered_token.content_digest}

    states = await _set_aside(verify, keeper)
    refused = await client.patch(f"/proposals/{copy_p}/approve", data=shown)
    assert refused.status_code == 409
    assert "set aside on the Duplicates page" in refused.text
    assert (await _row(session, copy_p)).status == ProposalStatus.PENDING.value  # kept, not rejected

    assert (await _approve(client, session, keeper_p)).status_code == 200
    assert (await _row(session, keeper_p)).status == ProposalStatus.APPROVED.value

    await _undo(verify, states)
    approved = await client.patch(f"/proposals/{copy_p}/approve", data=shown)
    assert approved.status_code == 200, approved.text
    assert (await _row(session, copy_p)).status == ProposalStatus.APPROVED.value


async def test_bulk_approve_refuses_a_copy_set_aside_between_its_classifier_read_and_its_write(
    session: AsyncSession, verify: AsyncSession, make_file, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """Acceptance 2 (bulk approve). The set-aside lands after the eligibility SELECT, so only the UPDATE's own WHERE can refuse it."""
    keeper, copy = await _copies(session, make_file)
    keeper_p, copy_p = await _proposal(session, keeper), await _proposal(session, copy)
    tokens = [await _token(session, keeper_p), await _token(session, copy_p)]
    real = proposal_queries.get_review_collision_ids

    async def _set_aside_mid_flight(s: AsyncSession) -> set[str]:
        collisions = await real(s)  # the eligibility reads are done; only the UPDATE is left
        await _set_aside(verify, keeper)
        return collisions

    monkeypatch.setattr(proposal_queries, "get_review_collision_ids", _set_aside_mid_flight)
    applied = await bulk_approve_selected_with_tokens(session, tokens)
    assert [token.proposal_id for token in applied] == [keeper_p]
    assert (await _row(session, copy_p)).status == ProposalStatus.PENDING.value
    assert (await _row(session, keeper_p)).status == ProposalStatus.APPROVED.value


async def test_the_bulk_preview_and_its_confirm_count_leave_a_set_aside_copy_out(session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    keeper, copy = await _copies(session, make_file)
    keeper_p, copy_p = await _proposal(session, keeper), await _proposal(session, copy)
    before = await count_pending_above_confidence(session)
    await _set_aside(session, keeper)
    preview = await preview_bulk_approval_page(session, None)
    assert keeper_p in {p.id for p in preview.proposals}
    assert copy_p not in {p.id for p in preview.proposals}
    selected = await preview_bulk_approval_page(session, [await _token(session, copy_p)])
    assert selected.proposals == []
    assert await count_pending_above_confidence(session) == before - 1


# --- Execute ---------------------------------------------------------------------------------------


async def test_the_execute_claim_refuses_a_copy_set_aside_after_its_reads_and_the_preflight_lists_it(
    session: AsyncSession, verify: AsyncSession, make_file, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """Acceptance 2 (Execute) and 5: the claim's own WHERE refuses the copy; preflight, rail and claim agree."""
    await mark_execute_capable(session, _AGENT)
    keeper, copy = await _copies(session, make_file)
    keeper_p = await _proposal(session, keeper, ProposalStatus.APPROVED, name="Keeper.mp3")
    copy_p = await _proposal(session, copy, ProposalStatus.APPROVED, name="Copy.mp3")
    real = execution_dispatch._invalid_approved_ids

    async def _set_aside_mid_flight(s: AsyncSession) -> Any:
        invalid = await real(s)  # the claim's own reads are done; only its UPDATE is left
        await _set_aside(verify, keeper)
        return invalid

    monkeypatch.setattr(execution_dispatch, "_invalid_approved_ids", _set_aside_mid_flight)
    claimed = await claim_approved_proposals(session, uuid.uuid4())
    await session.commit()
    assert [item.proposal_id for items in claimed.values() for item in items] == [keeper_p]
    copy_row = await _row(session, copy_p)
    assert (copy_row.status, copy_row.exec_batch_id) == (ProposalStatus.APPROVED.value, None)  # approval kept

    # The preflight's population is the claim's: approved again, the keeper's row is claimed, the copy is listed as set aside.
    await session.execute(update(RenameProposal).where(RenameProposal.id == keeper_p).values(status="approved", exec_batch_id=None))
    await session.commit()
    selection = await get_approved_dispatch_selection(session)
    assert [item.proposal_id for items in selection.groups.values() for item in items] == [keeper_p]
    assert [item.proposal_id for item in selection.set_aside] == [copy_p]
    assert await count_ready(await read_ready_candidates(session)) == 1
    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    assert preflight.total == 1
    assert {row.key: row.count for row in preflight.exclusions}["set_aside"] == 1
    assert preflight.excluded_total == 1
    progress = await get_stage_progress(session)
    assert progress["execute"]["total"] == 1


async def test_a_set_aside_copy_does_not_reserve_the_keepers_destination_and_undo_restores_the_conflict(session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """Acceptance 4 through collisions, and the dispatcher's point 5a. Byte-identical copies are proposed to one destination."""
    await mark_execute_capable(session, _AGENT)
    keeper, copy = await _copies(session, make_file)
    keeper_p = await _proposal(session, keeper, ProposalStatus.APPROVED, name="Artist - Set.mp3")
    copy_p = await _proposal(session, copy, ProposalStatus.APPROVED, name="Artist - Set.mp3")
    assert [count for _dest, count in await detect_collisions(session)] == [2], "precondition: the two approvals collide"

    states = await _set_aside(session, keeper)
    assert await detect_collisions(session) == []
    assert {str(keeper_p), str(copy_p)}.isdisjoint(await get_review_collision_ids(session))
    assert {str(keeper_p), str(copy_p)}.isdisjoint(await get_collision_ids(session))
    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    assert preflight.can_execute and preflight.total == 1  # the keeper is no longer blocked by its own copy

    # 5a: after Undo the copy's approval is back, the conflict is back, and Execute is blocked naming both rows.
    await _undo(session, states)
    assert [count for _dest, count in await detect_collisions(session)] == [2]
    assert {str(keeper_p), str(copy_p)} <= await get_collision_ids(session)
    blocked = await get_execution_preflight(session, pending=0, rejected=0)
    assert not blocked.can_execute and blocked.conflicts


async def test_after_undo_a_copy_approved_onto_a_keeper_already_moved_there_is_claimed_but_never_overwrites_it(
    session: AsyncSession, make_file
) -> None:  # type: ignore[no-untyped-def]
    """The dispatcher's point 5b, controller half. An EXECUTED row reserves no destination (it is history), so the copy is
    claimed; the agent's no-clobber publish (``tasks/execution_filesystem.py`` ``_reclaim_or_refuse_existing_destination``)
    is what refuses it, pinned on real files by ``test_a_copy_moved_onto_its_keeper_fails_and_leaves_the_keeper`` below.
    """
    await mark_execute_capable(session, _AGENT)
    keeper, copy = await _copies(session, make_file)
    await _proposal(session, keeper, ProposalStatus.EXECUTED, name="Artist - Set.mp3")
    copy_p = await _proposal(session, copy, ProposalStatus.APPROVED, name="Artist - Set.mp3")
    states = await _set_aside(session, keeper)
    await _undo(session, states)
    assert await detect_collisions(session) == []
    claimed = await claim_approved_proposals(session, uuid.uuid4())
    assert [item.proposal_id for items in claimed.values() for item in items] == [copy_p]


# --- The keeper / copy data model ------------------------------------------------------------------


async def test_a_keeper_later_set_aside_as_a_copy_is_excluded_and_its_new_keeper_is_not(session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """Dispatcher point 5. ``dedup_resolution.file_id`` is unique (one marker per file) and a group is one hash, so a file is
    in one group; but a keeper K can later become a copy when a new copy Z arrives and is kept instead. Only a file's OWN
    marker excludes it; being some copy's ``canonical_file_id`` never does.
    """
    keeper, first_copy = await _copies(session, make_file)
    await _set_aside(session, keeper)  # first_copy -> keeper
    (newcomer,) = await _copies(session, make_file, 1, sha=keeper.sha256_hash)
    await _set_aside(session, newcomer)  # keeper -> newcomer; first_copy keeps pointing at keeper
    markers = dict((await session.execute(select(DedupResolution.file_id, DedupResolution.canonical_file_id))).all())
    assert markers[first_copy.id] == keeper.id and markers[keeper.id] == newcomer.id and newcomer.id not in markers

    proposable = _proposable(await get_proposal_pending_batches(session, 50))
    assert str(newcomer.id) in proposable  # canonical for the keeper, and still proposable
    assert str(keeper.id) not in proposable  # canonical for first_copy, but now a copy itself
    assert str(first_copy.id) not in proposable


# --- Counts and lists ------------------------------------------------------------------------------


async def _mixed(session: AsyncSession, make_file) -> dict[str, uuid.UUID]:  # type: ignore[no-untyped-def]
    """One proposal in every state, set-aside copies for pending, approved, executing, executed and rejected."""
    keeper = await make_file()
    ids: dict[str, uuid.UUID] = {}
    for label, status, aside in (
        ("pending", ProposalStatus.PENDING, False),
        ("approved", ProposalStatus.APPROVED, False),
        ("aside_pending", ProposalStatus.PENDING, True),
        ("aside_approved", ProposalStatus.APPROVED, True),
        ("aside_executing", ProposalStatus.EXECUTING, True),
        ("aside_executed", ProposalStatus.EXECUTED, True),
        ("aside_rejected", ProposalStatus.REJECTED, True),
        ("failed", ProposalStatus.FAILED, False),
    ):
        file = await make_file(original_filename=f"{label}.mp3")
        ids[label] = await _proposal(session, file, status, name=f"{label}.mp3", confidence=0.95)
        if aside:
            session.add(DedupResolution(id=uuid.uuid4(), file_id=file.id, canonical_file_id=keeper.id))
    await session.commit()
    return ids


async def test_every_count_agrees_with_its_list_on_a_mixed_data_set(session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """Acceptance 5. The ProposalStats identity, the Propose tabs, the Changes Review tabs and the rail, on one data set."""
    ids = await _mixed(session, make_file)
    stats = await get_proposal_stats(session)
    assert (stats.pending, stats.approved, stats.set_aside, stats.executing, stats.executed, stats.rejected, stats.failed) == (1, 1, 2, 1, 1, 1, 1)
    assert stats.pending + stats.approved + stats.set_aside + stats.executing + stats.executed + stats.rejected + stats.failed == stats.total == 8

    for status, expected in (("pending", {"pending"}), ("approved", {"approved"}), ("set_aside", {"aside_pending", "aside_approved"})):
        rows, pagination = await get_proposals_page(session, status=status, page_size=50)
        assert {row.id for row in rows} == {ids[label] for label in expected}
        assert pagination.total == len(expected) == getattr(stats, status)

    changes = await _changes_review_stats(session)
    # The rail's "needs your attention" numbers never count a set-aside row.
    # phaze-mt925 (the other epic): executing and executed rows are their own tab, "Moving or moved"; a set-aside copy in
    # either status keeps that tab, because only a pending or approved row is set aside (phaze-hlvrl.5).
    assert (changes.needs_review, changes.approved, changes.executed, changes.blocked, changes.rejected, changes.set_aside, changes.all) == (
        1,
        1,
        2,
        1,
        1,
        2,
        8,
    )
    assert changes.needs_review + changes.approved + changes.executed + changes.blocked + changes.rejected + changes.set_aside == changes.all
    assert (await _read_review_counts(session))[0]["reviewPending"] == 1

    page = await get_changes_review_page(session, status="blocked", page=1, page_size=50)
    assert next(row["id"] for row in page.rows) == ids["failed"], "real failures come first"
    assert {row["id"] for row in page.rows} == {ids["failed"], ids["aside_pending"], ids["aside_approved"]}
    assert page.pagination.total == changes.blocked + changes.set_aside
    by_id = {row["id"]: row for row in page.rows}
    assert by_id[ids["aside_approved"]]["set_aside"].decision == "approved"
    assert by_id[ids["aside_pending"]]["set_aside"].decision == "pending"
    assert not any(row["bulk_eligible"] for row in page.rows)
    needs = await get_changes_review_page(session, status="needs_review", page=1, page_size=50)
    assert [row["id"] for row in needs.rows] == [ids["pending"]]
    approved = await get_changes_review_page(session, status="approved", page=1, page_size=50)
    assert {row["id"] for row in approved.rows} == {ids["approved"]}
    executed = await get_changes_review_page(session, status="executed", page=1, page_size=50)
    assert {row["id"] for row in executed.rows} == {ids["aside_executing"], ids["aside_executed"]}
    assert all(row["set_aside"] is None for row in executed.rows), "an executing or executed row is never shown as set aside"
    assert (await get_stage_progress(session))["execute"]["total"] == 2  # approved + the executing set-aside row


async def test_changes_review_shows_a_set_aside_row_with_its_reason_a_link_and_no_controls(
    client: AsyncClient, session: AsyncSession, make_file
) -> None:  # type: ignore[no-untyped-def]
    """Point 4 of the dispatcher's message: shown set aside with the reason and a way to the Duplicates page, not rejected."""
    keeper, copy = await _copies(session, make_file)
    keeper.original_filename = "keeper-name.mp3"
    await session.commit()
    copy_p = await _proposal(session, copy, ProposalStatus.APPROVED)
    await _set_aside(session, keeper)
    response = await client.get("/s/rename?status=blocked", headers={"HX-Request": "true"})
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    assert "· 1 set aside" in " ".join(soup.select_one("[data-changes-set-aside-count]").get_text().split())  # type: ignore[union-attr]
    row = soup.select_one(f"#rename-row-{copy_p}")
    assert row is not None
    notice = row.select_one("[data-set-aside-notice]")
    assert notice is not None
    text = " ".join(notice.get_text().split())
    assert "Not moved: this copy was set aside on the Duplicates page as a copy of keeper-name.mp3." in text
    assert "Your approval is kept" in text
    assert notice.select_one('a[href="/s/dedupe?view=resolved"]') is not None
    assert not row.select("[data-review-action]"), "a set-aside row offers no approve, edit, skip or undo"
    checkbox = soup.find("input", attrs={"aria-describedby": f"changes-eligibility-{copy_p}"})
    assert checkbox is not None and checkbox.has_attr("disabled")


async def test_the_record_page_says_set_aside_instead_of_needs_review(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    keeper, copy = await _copies(session, make_file)
    await _proposal(session, copy)
    await _set_aside(session, keeper)
    page = BeautifulSoup((await client.get(f"/files/{copy.id}")).text, "html.parser")
    banner = page.select_one("[data-review-banner]")
    assert banner is not None and banner["data-review-state"] == "clear"
    assert [li.select_one("span").get_text(strip=True) for li in page.select("[data-record-proposals] li")] == ["Set aside"]  # type: ignore[union-attr]


# --- The clause itself -----------------------------------------------------------------------------


def test_the_default_clause_compiles_to_the_same_sql_as_before() -> None:
    dialect = postgresql.dialect()
    assert str(select(FileRecord.id).where(dedup_resolved_clause()).compile(dialect=dialect)) == (
        str(select(FileRecord.id).where(dedup_resolved_clause(FileRecord.id)).compile(dialect=dialect))
    )
    compiled = str(select(FileRecord.id).where(dedup_resolved_clause()).compile(dialect=dialect))
    assert "dedup_resolution.file_id = files.id" in compiled


async def test_neither_guarded_update_adds_a_cross_join(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """The approve UPDATE names no ``files`` table; the claim's UPDATE names ``files, agents`` once, as before."""
    await mark_execute_capable(session, _AGENT)
    keeper, copy = await _copies(session, make_file)
    approve_p = await _proposal(session, keeper)
    await _proposal(session, copy, ProposalStatus.APPROVED)
    statements: list[str] = []
    sync_engine = (await session.connection()).sync_engine

    def _record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.startswith("UPDATE proposals"):
            statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", _record)
    try:
        assert (await _approve(client, session, approve_p)).status_code == 200
        await claim_approved_proposals(session, uuid.uuid4())
    finally:
        event.remove(sync_engine, "before_cursor_execute", _record)
    approve_sql = next(sql for sql in statements if "dedup_resolution.file_id = proposals.file_id" in sql)
    assert " FROM files" not in approve_sql.split("WHERE")[0]
    claim_sql = next(sql for sql in statements if "dedup_resolution.file_id = files.id" in sql)
    assert claim_sql.split("WHERE")[0].count("FROM files, agents") == 1
    assert claim_sql.split("WHERE")[0].count("files") == 1


async def test_the_propose_set_aside_tab_appears_with_its_count_and_lists_the_rows(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """The tab is shown while it counts something: a hidden term is zero, so the badges still add up to All."""
    keeper, copy = await _copies(session, make_file)
    await _proposal(session, keeper, name="Keeper Name.mp3")
    await _proposal(session, copy, ProposalStatus.APPROVED, name="Copy Name.mp3")
    assert "status=set_aside" not in (await client.get("/s/propose")).text, "no set-aside copy: no empty tab"

    await _set_aside(session, keeper)
    body = (await client.get("/s/propose")).text
    badges = [chunk.split(">", 1)[1].split("<")[0].strip() for chunk in body.split('data-not-status-pill="count chip"')[1:]]
    assert badges == ["2", "1", "0", "0", "0", "0", "0", "1"], badges  # all / pending / approved / ... / set aside
    listed = (await client.get("/s/propose?status=set_aside", headers={"HX-Request": "true", "HX-Target": "propose-workspace-list"})).text
    assert "Copy Name.mp3 (copy set aside)" in listed
    assert "Keeper Name.mp3" not in listed


async def test_execute_says_why_when_every_approved_row_is_a_set_aside_copy(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """The preflight names the set-aside reason on its own, and folds it into the general reason alongside another exception."""
    await mark_execute_capable(session, _AGENT)
    keeper, copy = await _copies(session, make_file)
    await _proposal(session, copy, ProposalStatus.APPROVED, name="Artist - Set.mp3")
    await _set_aside(session, keeper)
    only = await get_execution_preflight(session, pending=0, rejected=0)
    assert (only.total, only.can_execute) == (0, False)
    assert only.blocked_reason == "Every approved operation is for a copy that was set aside on the Duplicates page."
    assert only.blocked_next_action is not None and "undo its group on the Duplicates page" in only.blocked_next_action
    body = BeautifulSoup((await client.get("/s/apply", headers={"HX-Request": "true"})).text, "html.parser")
    assert body.select_one('a[href="/s/dedupe?view=resolved"]') is not None

    (other,) = await _copies(session, make_file, 1)
    await _proposal(session, other, ProposalStatus.APPROVED, name="Artist - Set.flac")  # breaks the keep-the-extension rule
    mixed = await get_execution_preflight(session, pending=0, rejected=0)
    assert {row.key: row.count for row in mixed.exclusions}["set_aside"] == 1
    assert mixed.blocked_reason == "No approved operation can be sent yet. Each one is listed under the exceptions below with its reason."


async def test_a_zero_row_approve_on_a_copy_not_set_aside_is_still_diagnosed_as_a_row_swap(session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """The set-aside diagnosis is one more check, not a short cut: a row that passes it falls through to the existing causes.

    With ``allowed_from`` the re-read that satisfies every check still refuses (a fresh row swap between the UPDATE and the
    re-read); without it the row is returned, as before this bead.
    """
    from phaze.services.proposal_queries import ProposalTransitionError, _diagnose_zero_rowcount_status_update

    (file,) = await _copies(session, make_file, 1)
    proposal_id = await _proposal(session, file)
    with pytest.raises(ProposalTransitionError):
        await _diagnose_zero_rowcount_status_update(session, proposal_id, ProposalStatus.APPROVED, (ProposalStatus.PENDING,), None)
    returned = await _diagnose_zero_rowcount_status_update(session, proposal_id, ProposalStatus.REJECTED, None, None)
    assert returned is not None and returned.id == proposal_id
