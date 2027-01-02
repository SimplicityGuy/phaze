"""phaze-hlvrl.5: where Changes Review (search, sort, pages, folder groups, the one-file view, the listed Execute claim) meets
the set-aside overlay (phaze-lolyg). Each test fails against a resolution that kept only one side.

* a set-aside copy is absent from the searched list, its folder groups and group counts, the tab counts, the bulk
  preview and the bulk approve, and the tabs still add up to All: ``test_a_set_aside_copy_*``, ``test_the_tab_counts_*``;
* only a pending or approved row is set aside, so every other status keeps its tab in the list, the counts and the
  one-file view: ``test_every_status_*``;
* the one-file view of a set-aside copy says what it is: ``test_the_one_file_view_*``;
* a copy set aside after the page loaded answers Approve, Edit, Undo and a repeated Approve truthfully, and lands in
  Blocked: ``test_a_row_action_*``;
* a folder split over two pages of the Blocked tab keeps one count and its "continued" headings: ``test_a_blocked_folder_*``;
* a keeper's row swap does not collide with its own set-aside copy, as the list does not: ``test_a_keepers_set_aside_copy_*``.

The Execute half (the listed claim with set-aside and awaiting-upgrade rows) is ``tests/review/routers/test_execute_set_aside_join.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
import uuid

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from phaze.models.dedup_resolution import DedupResolution
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services import collision, review
from phaze.services.proposal_queries import (
    ProposalReviewToken,
    bulk_approve_selected_with_tokens,
    count_pending_above_confidence,
    preview_bulk_approval_page,
    proposal_review_digest,
)
from phaze.services.review_changes import COLLISION_CONFLICT_MESSAGE, group_digest
from tests._approved_content import approved_content_of_row
from tests._review_tokens import reviewed_form


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


_SWAP = {"HX-Request": "true", "HX-Target": "changes-workspace-list"}
_SEARCH = "alpha"


async def _keeper(make_file: Callable[..., Awaitable[FileRecord]]) -> FileRecord:
    return await make_file(original_filename="keeper-alpha.mp3")


async def _set_aside(session: AsyncSession, proposal: RenameProposal, keeper: FileRecord) -> None:
    """Mark the proposal's file as a copy set aside on the Duplicates page, as ``resolve_group`` leaves it."""
    session.add(DedupResolution(id=uuid.uuid4(), file_id=proposal.file_id, canonical_file_id=keeper.id))
    await session.commit()


async def _list(client: AsyncClient, query: str) -> BeautifulSoup:
    response = await client.get(f"/s/rename?{query}", headers=_SWAP)
    assert response.status_code == 200, response.text
    return BeautifulSoup(response.text, "html.parser")


def _ids(soup: BeautifulSoup) -> list[str]:
    return [str(row["id"]).removeprefix("rename-row-") for row in soup.select("[data-review-row]")]


def _chip(soup: BeautifulSoup, tab: str) -> str:
    chip = soup.select_one(f"#changes-tab-count-{tab}")
    assert chip is not None
    return chip.get_text(strip=True)


def _group_counts(soup: BeautifulSoup) -> dict[str, str]:
    found = {}
    for heading in soup.select("h3[data-changes-group]"):
        label = heading.select_one("[data-group-label]")
        count = heading.select_one("[data-group-count]")
        assert label is not None and count is not None
        found[label.get_text(strip=True)] = count.get_text(strip=True)
    return found


async def _searched_folder(
    session: AsyncSession, seed: Callable[..., Awaitable[RenameProposal]], make_file: Callable[..., Awaitable[FileRecord]]
) -> dict[str, RenameProposal]:
    """One folder holding a pending row, a set-aside pending copy and a set-aside approved copy, all matching the search,
    one failed row, and one pending row that does not match the search."""
    made = {
        "pending": await seed(0.95, proposed_path="Alpha/Event", original_filename="alpha-pending.mp3", proposed_filename="Alpha Pending.mp3"),
        "aside_pending": await seed(0.97, proposed_path="Alpha/Event", original_filename="alpha-copy-1.mp3", proposed_filename="Alpha Copy 1.mp3"),
        "aside_approved": await seed(0.97, proposed_path="Alpha/Event", original_filename="alpha-copy-2.mp3", proposed_filename="Alpha Copy 2.mp3"),
        "failed": await seed(0.5, proposed_path="Alpha/Event", original_filename="alpha-failed.mp3", proposed_filename="Alpha Failed.mp3"),
        "other": await seed(0.95, proposed_path="Beta", original_filename="beta.mp3", proposed_filename="Beta.mp3"),
    }
    made["aside_approved"].status = ProposalStatus.APPROVED.value
    made["aside_approved"].approved_sha256 = approved_content_of_row()
    made["failed"].status = ProposalStatus.FAILED.value
    await session.commit()
    keeper = await _keeper(make_file)
    await _set_aside(session, made["aside_pending"], keeper)
    await _set_aside(session, made["aside_approved"], keeper)
    return made


# Search, groups, counts, bulk ----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_set_aside_copy_is_absent_from_the_searched_grouped_list_and_its_group_count(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    make_file: Callable[..., Awaitable[FileRecord]],
) -> None:
    made = await _searched_folder(session, seed_pending_proposal, make_file)

    needs = await _list(client, f"status=needs_review&q={_SEARCH}&group=folder")
    assert _ids(needs) == [str(made["pending"].id)], "the search matches the copy, but a set-aside copy is not under Needs Review"
    assert _group_counts(needs) == {"Alpha/Event": "1 decision"}, "the folder's count is the rows this tab lists"
    approved = await _list(client, f"status=approved&q={_SEARCH}&group=folder")
    assert _ids(approved) == [], "an approved set-aside copy is not under Approved either"

    blocked = await _list(client, f"status=blocked&q={_SEARCH}&group=folder")
    copies = sorted([made["aside_pending"].id, made["aside_approved"].id])  # same confidence, so by id
    assert _ids(blocked) == [str(made["failed"].id), *(str(i) for i in copies)], "failures first"
    assert _group_counts(blocked) == {"Alpha/Event": "3 decisions"}
    assert _chip(blocked, "blocked") == "1", "the Blocked chip counts the failure only"
    note = blocked.select_one("[data-changes-set-aside-count]")
    assert note is not None and " ".join(note.get_text().split()) == "· 2 set aside"
    assert _chip(blocked, "needs_review") == "1", "the searched Needs Review chip counts the matching pending row, not the copy"

    digest = group_digest("Alpha/Event")
    assert await review.get_changes_group_counts(session, status="needs_review", search=_SEARCH, digests=[digest]) == {digest: 1}
    assert await review.get_changes_group_counts(session, status="blocked", search=_SEARCH, digests=[digest]) == {digest: 3}


@pytest.mark.asyncio
async def test_the_tab_counts_add_up_to_all_with_and_without_a_search(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], make_file: Callable[..., Awaitable[FileRecord]]
) -> None:
    made = await _searched_folder(session, seed_pending_proposal, make_file)
    executed = await seed_pending_proposal(0.9, proposed_path="Alpha/Event", original_filename="alpha-done.mp3")
    executed.status = ProposalStatus.EXECUTED.value
    await session.commit()

    for search, expected in (("", (2, 0, 1, 1, 0, 2, 6)), (_SEARCH, (1, 0, 1, 1, 0, 2, 5))):
        stats = await review.get_changes_review_stats(session, search=search)
        assert stats is not None
        assert (stats.needs_review, stats.approved, stats.executed, stats.blocked, stats.rejected, stats.set_aside, stats.all) == expected, search
        assert stats.needs_review + stats.approved + stats.executed + stats.blocked + stats.rejected + stats.set_aside == stats.all, search
        page = await review.get_changes_review_page(session, status="blocked", page=1, page_size=50, search=search)
        assert page.pagination.total == stats.blocked + stats.set_aside == len(page.rows)
    assert made  # every row above is counted once


@pytest.mark.asyncio
async def test_a_set_aside_copy_is_absent_from_the_searched_bulk_preview_and_refused_by_the_searched_bulk_approve(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], make_file: Callable[..., Awaitable[FileRecord]]
) -> None:
    made = await _searched_folder(session, seed_pending_proposal, make_file)

    preview = await preview_bulk_approval_page(session, None, status="needs_review", threshold=0.9, search=_SEARCH)
    assert [proposal.id for proposal in preview.proposals] == [made["pending"].id]
    assert await count_pending_above_confidence(session, 0.9, search=_SEARCH) == 1

    tokens = [ProposalReviewToken(p.id, p.updated_at, proposal_review_digest(p)) for p in (made["pending"], made["aside_pending"])]
    selected = await preview_bulk_approval_page(session, tokens, threshold=0.9, search=_SEARCH)
    assert [proposal.id for proposal in selected.proposals] == [made["pending"].id], "a hand-built selection holding the copy"
    approved = await bulk_approve_selected_with_tokens(session, tokens, threshold=0.9, search=_SEARCH)
    assert [token.proposal_id for token in approved] == [made["pending"].id]
    status = (await session.execute(select(RenameProposal.status).where(RenameProposal.id == made["aside_pending"].id))).scalar_one()
    assert status == ProposalStatus.PENDING.value


# Every status ---------------------------------------------------------------------------------------------------------

_TAB_FOR = {
    ProposalStatus.PENDING: "blocked",
    ProposalStatus.APPROVED: "blocked",
    ProposalStatus.EXECUTING: "executed",
    ProposalStatus.EXECUTED: "executed",
    ProposalStatus.FAILED: "blocked",
    ProposalStatus.REJECTED: "rejected",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", list(ProposalStatus))
async def test_every_status_of_a_set_aside_copy_has_one_tab_in_the_list_the_counts_and_the_one_file_view(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    make_file: Callable[..., Awaitable[FileRecord]],
    status: ProposalStatus,
) -> None:
    """Only a pending or approved row is set aside. An executing, executed, failed or rejected one keeps its own tab."""
    assert set(_TAB_FOR) == set(ProposalStatus), "a new status needs its tab here"
    proposal = await seed_pending_proposal(0.95, proposed_path="Alpha", original_filename="copy.mp3")
    proposal.status = status.value
    await session.commit()
    await _set_aside(session, proposal, await _keeper(make_file))
    tab = _TAB_FOR[status]
    marked = status in (ProposalStatus.PENDING, ProposalStatus.APPROVED)

    stats = await review.get_changes_review_stats(session)
    assert stats is not None
    assert stats.set_aside == int(marked)
    assert getattr(stats, tab) == int(not marked)
    for other in ("needs_review", "approved", "executed", "blocked", "rejected"):
        page = await review.get_changes_review_page(session, status=other, page=1, page_size=50)
        assert [row["id"] for row in page.rows] == ([proposal.id] if other == tab else []), other
    listed = (await review.get_changes_review_page(session, status=tab, page=1, page_size=50)).rows[0]
    assert listed["status"] == tab
    assert (listed["set_aside"] is not None) is marked

    one = await review.get_changes_file_page(session, str(proposal.file_id))
    assert one.outcome == "found"
    assert one.tab == tab, "the one-file view names the tab the list shows the row in"
    assert (one.rows[0]["set_aside"] is not None) is marked
    soup = BeautifulSoup((await client.get(f"/s/rename?file={proposal.file_id}", headers=_SWAP)).text, "html.parser")
    assert (soup.select_one("[data-set-aside-notice]") is not None) is marked


@pytest.mark.asyncio
async def test_the_one_file_view_of_a_set_aside_copy_says_what_it_is(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    make_file: Callable[..., Awaitable[FileRecord]],
) -> None:
    proposal = await seed_pending_proposal(0.95, proposed_path="Alpha", original_filename="copy.mp3")
    proposal.status = ProposalStatus.APPROVED.value
    proposal.approved_sha256 = approved_content_of_row()
    await session.commit()
    await _set_aside(session, proposal, await _keeper(make_file))

    soup = BeautifulSoup((await client.get(f"/s/rename?file={proposal.file_id}", headers=_SWAP)).text, "html.parser")
    row = soup.select_one(f"#rename-row-{proposal.id}")
    assert row is not None
    notice = row.select_one("[data-set-aside-notice]")
    assert notice is not None
    assert "Not moved: this copy was set aside on the Duplicates page as a copy of keeper-alpha.mp3." in " ".join(notice.get_text().split())
    assert not row.select("[data-review-action]"), "no approve, edit, reject or undo on a set-aside copy"
    file_notice = soup.select_one("[data-changes-file-notice]")
    assert file_notice is not None and "Blocked" in file_notice.get_text(), file_notice


# A copy set aside after the page loaded ------------------------------------------------------------------------------


def _row_headers(proposal_id: uuid.UUID) -> dict[str, str]:
    return {"HX-Request": "true", "HX-Target": f"rename-row-{proposal_id}"}


def _answered_set_aside(body: str, proposal_id: uuid.UUID) -> None:
    soup = BeautifulSoup(body, "html.parser")
    row = soup.select_one(f"#rename-row-{proposal_id}")
    assert row is not None, body
    assert row.select_one("[data-set-aside-notice]") is not None, "the answer says the copy is set aside"
    assert not row.select("[data-review-action]"), "and offers no control, as the page render does"
    box = soup.select_one(f"#changes-select-{proposal_id}")
    assert box is not None and box.has_attr("disabled"), "its bulk checkbox is disabled out of band"


async def _stored(session: AsyncSession, proposal_id: uuid.UUID) -> tuple[str, str, str | None]:
    row = (
        await session.execute(
            select(RenameProposal.status, RenameProposal.proposed_filename, RenameProposal.proposed_path).where(RenameProposal.id == proposal_id)
        )
    ).one()
    return row[0], row[1], row[2]


async def _tab_of(session: AsyncSession, file_id: uuid.UUID) -> str:
    one = await review.get_changes_file_page(session, str(file_id))
    assert one.tab is not None
    return one.tab


@pytest.mark.asyncio
async def test_a_row_action_on_a_copy_set_aside_after_the_page_loaded_answers_truthfully(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    make_file: Callable[..., Awaitable[FileRecord]],
) -> None:
    keeper = await _keeper(make_file)
    pending = await seed_pending_proposal(0.95, proposed_path="Alpha", original_filename="pending-copy.mp3")
    approved = await seed_pending_proposal(0.95, proposed_path="Alpha", original_filename="approved-copy.mp3")
    approved.status = ProposalStatus.APPROVED.value
    approved.approved_sha256 = approved_content_of_row()
    await session.commit()
    await session.refresh(pending)
    await session.refresh(approved)
    pending_id, pending_file, pending_token = pending.id, pending.file_id, pending.updated_at.isoformat()
    pending_digest = (await reviewed_form(session, pending_id))["content_digest"]
    approved_id, approved_file, approved_token = approved.id, approved.file_id, approved.updated_at.isoformat()
    loaded = select(RenameProposal).options(selectinload(RenameProposal.file)).where(RenameProposal.id == approved_id)
    approved_digest = proposal_review_digest((await session.execute(loaded.execution_options(populate_existing=True))).scalar_one())
    page = await _list(client, "status=all")  # the page the operator has open
    assert str(pending_id) in _ids(page) and str(approved_id) in _ids(page)
    await _set_aside(session, pending, keeper)
    await _set_aside(session, approved, keeper)

    # Approve: refused, and the refusal names the Duplicates page.
    response = await client.patch(
        f"/proposals/{pending_id}/approve",
        data={"expected_updated_at": pending_token, "content_digest": pending_digest},
        headers=_row_headers(pending_id),
    )
    assert response.status_code == 409
    assert "set aside on the Duplicates page" in response.text
    assert (await _stored(session, pending_id))[0] == ProposalStatus.PENDING.value
    assert await _tab_of(session, pending_file) == "blocked"

    # A repeated Approve of the approved copy: no-op, and it answers as set aside, not as an approvable row.
    response = await client.patch(
        f"/proposals/{approved_id}/approve",
        data={"expected_updated_at": approved_token, "content_digest": approved_digest},
        headers=_row_headers(approved_id),
    )
    assert response.status_code == 200, response.text
    _answered_set_aside(response.text, approved_id)
    assert (await _stored(session, approved_id))[0] == ProposalStatus.APPROVED.value

    # Undo (the Z key posts the same route): the approval returns to pending, and the row is still set aside.
    response = await client.patch(f"/proposals/{approved_id}/undo", data={"expected_updated_at": approved_token}, headers=_row_headers(approved_id))
    assert response.status_code == 200, response.text
    _answered_set_aside(response.text, approved_id)
    assert (await _stored(session, approved_id))[0] == ProposalStatus.PENDING.value
    assert await _tab_of(session, approved_file) == "blocked"

    # Edit of the name and the folder: saved, and answered as set aside.
    response = await client.patch(
        f"/proposals/{pending_id}/edit",
        data={"expected_updated_at": pending_token, "proposed_filename": "Edited Copy.mp3", "proposed_path": "Alpha/Edited"},
        headers=_row_headers(pending_id),
    )
    assert response.status_code == 200, response.text
    _answered_set_aside(response.text, pending_id)
    assert await _stored(session, pending_id) == (ProposalStatus.PENDING.value, "Edited Copy.mp3", "Alpha/Edited")
    assert await _tab_of(session, pending_file) == "blocked"

    stats = await review.get_changes_review_stats(session)
    assert stats is not None and (stats.needs_review, stats.approved, stats.set_aside) == (0, 0, 2)


# A folder split over two pages ----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_blocked_folder_split_over_two_pages_keeps_one_count_and_its_continued_headings(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    make_file: Callable[..., Awaitable[FileRecord]],
) -> None:
    """25 rows a page (the smallest page size): 23 failures and 3 set-aside copies in Gamma, then one failure in Zeta."""
    keeper = await _keeper(make_file)
    failed = []
    for index in range(23):
        row = await seed_pending_proposal(0.5, proposed_path="Gamma", original_filename=f"gamma-failed-{index:02d}.mp3")
        row.status = ProposalStatus.FAILED.value
        failed.append(row.id)
    await session.commit()
    aside = []
    for index in range(3):
        row = await seed_pending_proposal(0.1 * (index + 1), proposed_path="Gamma", original_filename=f"gamma-copy-{index}.mp3")
        aside.append(row.id)
        await _set_aside(session, row, keeper)
    zeta = await seed_pending_proposal(0.5, proposed_path="Zeta", original_filename="zeta-failed.mp3")
    zeta.status = ProposalStatus.FAILED.value
    zeta_id = zeta.id
    await session.commit()

    first = await _list(client, "status=blocked&group=folder&page_size=25&page=1")
    second = await _list(client, "status=blocked&group=folder&page_size=25&page=2")
    # Inside the folder the failures come first (same confidence, so by id) and the set-aside copies after them, lowest confidence first.
    expected = [str(i) for i in sorted(failed)] + [str(i) for i in aside] + [str(zeta_id)]
    assert _ids(first) + _ids(second) == expected
    assert _ids(first) == expected[:25]
    assert _group_counts(first) == {"Gamma": "26 decisions"}, "one count for the whole folder, set-aside copies included"
    assert first.select_one("h3[data-changes-group] [data-group-split]") is not None, "the first page says the folder continues"
    headings = second.select("h3[data-changes-group]")
    assert [h.select_one("[data-group-label]").get_text(strip=True) for h in headings] == ["Gamma", "Zeta"]  # type: ignore[union-attr]
    assert _group_counts(second) == {"Gamma": "26 decisions", "Zeta": "1 decision"}
    assert headings[0].select_one("[data-group-split]") is not None, "the second page says Gamma continued from the page before"
    assert headings[1].select_one("[data-group-split]") is None


# A keeper and its set-aside copy share a destination -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_keepers_set_aside_copy_does_not_collide_with_it_in_a_row_swap_as_in_the_list(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    make_file: Callable[..., Awaitable[FileRecord]],
) -> None:
    """Byte-identical copies are proposed to the same place. Once the copy is set aside it reserves nothing (phaze-lolyg), so the
    keeper's undo and edit swaps (phaze-ijym2, ``review_collides``) answer as the list does (``get_review_collision_ids``)."""
    keeper = await seed_pending_proposal(0.95, proposed_path="Alpha", original_filename="keeper.mp3", proposed_filename="Same.mp3")
    copy = await seed_pending_proposal(0.95, proposed_path="Alpha", original_filename="copy.mp3", proposed_filename="Same.mp3")
    keeper.status = ProposalStatus.APPROVED.value
    keeper.approved_sha256 = approved_content_of_row()
    await session.commit()
    await session.refresh(keeper)
    keeper_id, keeper_token = keeper.id, keeper.updated_at.isoformat()
    keeper_file = await session.get(FileRecord, keeper.file_id)
    assert keeper_file is not None
    assert await collision.get_review_collision_ids(session) == {str(keeper_id), str(copy.id)}, "the two collide until one is set aside"
    await _set_aside(session, copy, keeper_file)

    assert await collision.get_review_collision_ids(session) == set()
    assert await collision.review_collides(session, keeper_id) is False
    assert await collision.review_collides(session, copy.id) is False

    response = await client.patch(f"/proposals/{keeper_id}/undo", data={"expected_updated_at": keeper_token}, headers=_row_headers(keeper_id))
    assert response.status_code == 200, response.text
    assert COLLISION_CONFLICT_MESSAGE not in response.text
    soup = BeautifulSoup(response.text, "html.parser")
    box = soup.select_one(f"#changes-select-{keeper_id}")
    assert box is not None and not box.has_attr("disabled"), "the keeper can be selected for bulk approval again"

    token = await _stored_token(session, keeper_id)
    response = await client.patch(
        f"/proposals/{keeper_id}/edit",
        data={"expected_updated_at": token, "proposed_filename": "Same.mp3", "proposed_path": "Alpha"},
        headers=_row_headers(keeper_id),
    )
    assert response.status_code == 200, response.text
    assert COLLISION_CONFLICT_MESSAGE not in response.text


async def _stored_token(session: AsyncSession, proposal_id: uuid.UUID) -> str:
    stamp = (await session.execute(select(RenameProposal.updated_at).where(RenameProposal.id == proposal_id))).scalar_one()
    return stamp.isoformat()
