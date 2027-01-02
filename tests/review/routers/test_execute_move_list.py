"""phaze-jl62i: the Execute page lists every approved move, and lists exactly the moves a dispatch would claim.

The page and the confirm dialog render ONE ``ExecutionPreflight`` in one request. The preflight reads the
approved rows through ``get_approved_dispatch_selection``, the same read and the same rule check the claim
uses, so what is listed and what is claimed cannot be two different sets.

The list is what was approved when the page loaded. The confirm dialog posts that list's version, and a
click after the approved set changed claims nothing and shows the new list (phaze-np6nr,
``test_execute_listed_claim.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
import uuid

from bs4 import BeautifulSoup
import pytest
import pytest_asyncio

from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus
from phaze.services.execution_dispatch import claim_approved_proposals
from phaze.services.execution_preflight import LISTING_CAP, _resolve_agent_scan_roots, _resolved_destination, get_execution_preflight
from tests._approved_content import approved_content_of_row
from tests._execute_capability import mark_execute_capable
from tests._execute_start import post_execute_start
from tests.review.routers.test_execution_claim import _agent, _proposal, app_client, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from unittest.mock import AsyncMock

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.proposal import RenameProposal


async def _approved(seed: Callable[..., Awaitable[RenameProposal]], session: AsyncSession, count: int) -> list[RenameProposal]:
    made = [
        await seed(0.95, original_filename=f"old-{index:03d}.mp3", proposed_filename=f"New {index:03d}.mp3", proposed_path="Artist/Event")
        for index in range(count)
    ]
    for proposal in made:
        proposal.status = ProposalStatus.APPROVED.value
        proposal.approved_sha256 = approved_content_of_row()
    await session.commit()
    return made


@pytest_asyncio.fixture(autouse=True)
async def _test_fileserver_runs_execute(session: AsyncSession) -> None:
    """``make_file``'s agent reports the pre-move claim check, so Execute would send it work (phaze-xxmru)."""
    await mark_execute_capable(session, "test-fileserver")


def _page(body: str) -> BeautifulSoup:
    return BeautifulSoup(body, "html.parser")


def _page_moves(soup: BeautifulSoup) -> list[tuple[str, str]]:
    return [
        (item.select("span")[0].get_text(strip=True), item.select("span")[1].get_text(strip=True).removeprefix("→").strip())
        for item in soup.select("[data-execute-moves] [data-execute-move]")
    ]


def _dialog_moves(soup: BeautifulSoup) -> list[tuple[str, str]]:
    return [
        (item.select("span")[0].get_text(strip=True), item.select("span")[1].get_text(strip=True).removeprefix("→").strip())
        for item in soup.select("#apply-confirm [data-execute-file]")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [20, 21])
async def test_the_page_lists_every_move_and_collapses_after_twenty(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], count: int
) -> None:
    await _approved(seed_pending_proposal, session, count)
    soup = _page((await client.get("/s/apply", headers={"HX-Request": "true"})).text)

    assert len(_page_moves(soup)) == count
    visible = soup.select("[data-execute-moves] > ul > [data-execute-move]")
    collapsed = soup.select("[data-execute-moves] details[data-execute-moves-more] [data-execute-move]")
    assert len(visible) == min(count, 20)
    assert len(collapsed) == max(count - 20, 0)
    assert bool(soup.select("[data-execute-moves] details[data-execute-moves-more]")) is (count > 20)
    link = soup.select_one("[data-execute-moves] a[data-execute-approved-link]")
    assert link is not None and link["href"] == "/s/rename?status=approved"
    assert f"{count} " in soup.select_one("[data-execute-moves-total]").get_text()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_capped_list_says_first_fifty_of_n_on_the_page_and_in_the_dialog(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _approved(seed_pending_proposal, session, LISTING_CAP + 1)
    soup = _page((await client.get("/s/apply", headers={"HX-Request": "true"})).text)

    assert len(_page_moves(soup)) == LISTING_CAP
    page_total = soup.select_one("[data-execute-moves-total]").get_text(" ", strip=True)  # type: ignore[union-attr]
    assert "first 50 of 51" in page_total
    dialog_head = soup.select_one("#apply-confirm [data-execute-file-list] p").get_text(" ", strip=True)  # type: ignore[union-attr]
    assert "first 50 of 51" in dialog_head
    assert soup.select_one("#apply-confirm a[data-execute-approved-link]") is not None
    assert soup.select_one("[data-execute-moves] a[data-execute-approved-link]") is not None


@pytest.mark.asyncio
async def test_an_uncapped_list_does_not_claim_to_be_partial(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _approved(seed_pending_proposal, session, 3)
    soup = _page((await client.get("/s/apply", headers={"HX-Request": "true"})).text)
    assert "first" not in soup.select_one("[data-execute-moves-total]").get_text()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_the_page_and_the_dialog_show_the_same_moves(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _approved(seed_pending_proposal, session, 7)
    soup = _page((await client.get("/s/apply", headers={"HX-Request": "true"})).text)
    assert _page_moves(soup) == _dialog_moves(soup) != []


@pytest.mark.asyncio
async def test_the_excluded_sentence_is_absent_when_nothing_is_excluded(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _approved(seed_pending_proposal, session, 2)
    body = (await client.get("/s/apply", headers={"HX-Request": "true"})).text
    assert "excluded and will not be touched" not in body
    assert "0 approved operations" not in body


@pytest.mark.asyncio
async def test_the_excluded_sentence_names_the_count_when_something_is_excluded(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    live, revoked = await _approved(seed_pending_proposal, session, 2)
    session.add(Agent(id="revoked-seat", name="Revoked seat", revoked_at=datetime.now(UTC)))
    await session.flush()
    file = await session.get(FileRecord, revoked.file_id)
    assert file is not None
    file.agent_id = "revoked-seat"
    await session.commit()
    body = (await client.get("/s/apply", headers={"HX-Request": "true"})).text
    assert "1 approved operation listed above is excluded and will not be touched." in body
    assert live.id != revoked.id


@pytest.mark.asyncio
async def test_the_listed_moves_are_exactly_the_moves_a_dispatch_claims(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    """Ids, old paths and new paths: a revoked agent's row and a rule-breaking destination are in neither set."""
    good = await _approved(seed_pending_proposal, session, 4)
    revoked = await _approved_one(seed_pending_proposal, session, "revoked", "Revoked.mp3", "Artist/Event")
    broken = await _approved_one(seed_pending_proposal, session, "broken", "Bad:Name.mp3", "Artist/../Escape")
    session.add(Agent(id="revoked-seat", name="Revoked seat", revoked_at=datetime.now(UTC)))
    await session.flush()
    revoked_file = await session.get(FileRecord, revoked.file_id)
    assert revoked_file is not None
    revoked_file.agent_id = "revoked-seat"
    await session.commit()

    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    listed = {(f.source_path, f.destination) for f in preflight.files}

    claimed = await claim_approved_proposals(session, uuid.uuid4())
    roots = await _resolve_agent_scan_roots(session, list(claimed))
    claimed_items = [(item, agent) for agent, items in claimed.items() for item in items]
    claimed_set = {(item.source_path, _resolved_destination(item, roots.get(agent, ()))) for item, agent in claimed_items}

    assert listed == claimed_set
    assert len(listed) == len(good) == len(preflight.files)
    claimed_ids = {item.proposal_id for item, _ in claimed_items}
    assert {p.id for p in good} == {uuid.UUID(str(i)) for i in claimed_ids}
    assert revoked.id not in {uuid.UUID(str(i)) for i in claimed_ids}
    assert broken.id not in {uuid.UUID(str(i)) for i in claimed_ids}
    revoked_file_path = revoked_file.current_path
    assert all(source != revoked_file_path for source, _ in listed)
    assert all("Escape" not in dest for _, dest in listed)


async def _approved_one(seed: Callable[..., Awaitable[RenameProposal]], session: AsyncSession, name: str, filename: str, path: str) -> RenameProposal:
    proposal = await seed(0.95, original_filename=f"{name}.mp3", proposed_filename=filename, proposed_path=path)
    proposal.status = ProposalStatus.APPROVED.value
    proposal.approved_sha256 = approved_content_of_row()
    await session.commit()
    return proposal


@pytest.mark.asyncio
async def test_the_heading_says_will_move_only_when_execute_can_run(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _approved(seed_pending_proposal, session, 2)
    soup = _page((await client.get("/s/apply", headers={"HX-Request": "true"})).text)
    assert soup.select_one("[data-execute-moves-total]").get_text().startswith("Will move — 2 files")  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_blocked_batch_does_not_say_will_move(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    first = await seed_pending_proposal(0.95, original_filename="one.mp3", proposed_filename="Same.mp3", proposed_path="Artist/Event")
    second = await seed_pending_proposal(0.95, original_filename="two.mp3", proposed_filename="Same.mp3", proposed_path="Artist/Event")
    for proposal in (first, second):
        proposal.status = ProposalStatus.APPROVED.value
        proposal.approved_sha256 = approved_content_of_row()
    await session.commit()

    soup = _page((await client.get("/s/apply", headers={"HX-Request": "true"})).text)
    heading = soup.select_one("[data-execute-moves-total]").get_text()  # type: ignore[union-attr]
    assert heading.startswith("Approved, blocked by destination conflicts — 2 files")
    assert "Will move" not in heading


@pytest.mark.asyncio
async def test_unknown_adjacent_counts_render_as_could_not_be_read_never_as_nothing(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _approved(seed_pending_proposal, session, 1)

    preflight = await get_execution_preflight(session, pending=0, rejected=0, tagwrite_pending=None, cue_pending=None)
    unknown = {row.key for row in preflight.related_work if row.unknown}
    assert unknown == {"tagwrite", "cue"}
    assert all(row.count == 0 for row in preflight.related_work if row.unknown)
    assert preflight.can_execute is True  # neither count decides what moves

    known = await get_execution_preflight(session, pending=0, rejected=0, tagwrite_pending=3, tagwrite_pending_at_least=True, cue_pending=0)
    assert [(row.key, row.count, row.at_least, row.unknown) for row in known.related_work] == [("tagwrite", 3, True, False)]
    assert (await get_execution_preflight(session, pending=0, rejected=0, tagwrite_pending=None, tagwrite_pending_at_least=True)).related_work[
        0
    ].at_least is False

    from phaze.routers.shell import stage_context

    async def _unreadable_page(*_a: object, **_k: object) -> None:
        return None

    async def _unreadable_cue(*_a: object, **_k: object) -> int:
        raise RuntimeError("cue count read failed")

    monkeypatch.setattr(stage_context, "get_tagwrite_review_page", _unreadable_page)
    monkeypatch.setattr(stage_context, "count_cue_review_candidates", _unreadable_cue)
    soup = _page((await client.get("/s/apply", headers={"HX-Request": "true"})).text)
    related = soup.select_one("[data-execute-related-work]")
    assert related is not None
    assert len(related.select("[data-execute-unknown]")) == 2
    text = related.get_text(" ", strip=True)
    assert "Tag writes · —" in text and "Cue sheets · —" in text
    assert "Tag writes · 0" not in text
    assert 'id="apply-confirm"' in soup.decode()  # unreadable adjacent counts do not decide what moves


@pytest.mark.asyncio
async def test_readable_counts_still_show_as_numbers_on_the_page(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _approved(seed_pending_proposal, session, 1)
    soup = _page((await client.get("/s/apply", headers={"HX-Request": "true"})).text)
    assert soup.select("[data-execute-unknown]") == []


@pytest.mark.asyncio
async def test_a_running_batch_does_not_say_will_move_over_newly_approved_rows(
    app_client: tuple[AsyncClient, AsyncMock],  # noqa: F811
    session: AsyncSession,
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session, name="alpha-take", proposed_filename="Alpha Renamed.mp3")
    assert (await post_execute_start(client, session)).status_code == 200
    await _proposal(session, name="later-take", proposed_filename="Later Renamed.mp3")

    soup = _page((await client.get("/s/apply", headers={"HX-Request": "true"})).text)
    heading = soup.select_one("[data-execute-moves-total]").get_text()  # type: ignore[union-attr]
    assert heading.startswith("Approved, waiting for the running batch")
    assert "Will move" not in heading
