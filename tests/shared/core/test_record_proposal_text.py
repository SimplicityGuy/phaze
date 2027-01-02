"""The file record shows a file's proposed name and folder as text, and never an approval control.

phaze-z0jyg. ADR docs/design/0008-changes-review-approval-boundary.md: Changes Review is the only place a change is
approved, so every state below must render the text and none of the controls.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit
import uuid

from bs4 import BeautifulSoup
import pytest

from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers import record as record_router
from tests._approved_content import approved_content


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

_AWKWARD = "A&B 100% #1 \"live\" 'set'.mp3"
_STATE_WORDS = {
    ProposalStatus.PENDING: "Needs review",
    ProposalStatus.APPROVED: "Approved",
    ProposalStatus.EXECUTING: "Moving",
    ProposalStatus.EXECUTED: "Moved",
    ProposalStatus.FAILED: "Failed",
    ProposalStatus.REJECTED: "Rejected",
}


async def _propose(session: AsyncSession, file_id: uuid.UUID, status: ProposalStatus, *, name: str, folder: str | None) -> RenameProposal:
    row = RenameProposal(
        id=uuid.uuid4(),
        file_id=file_id,
        proposed_filename=name,
        proposed_path=folder,
        confidence=0.9,
        status=status.value,
        approved_sha256=approved_content(file_id, status.value),
    )
    session.add(row)
    await session.commit()
    return row


def _assert_no_controls(body: str, proposal: RenameProposal | None = None) -> None:
    soup = BeautifulSoup(body, "html.parser")
    review = soup.select_one("[data-review-banner]")
    assert review is not None
    assert review.select("button, form, input, textarea, select") == [], "the review box carries no control"
    for verb in ("approve", "reject", "undo", "edit"):
        assert not review.select(f'[hx-post*="/{verb}"], [hx-patch*="/{verb}"], [hx-put*="/{verb}"], [action*="/{verb}"]')
    if proposal is not None:
        assert f"/proposals/{proposal.id}" not in body
    assert "record-row" not in str(soup.select_one("[data-record-content]")), "_diff_row must not appear"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", list(ProposalStatus))
@pytest.mark.parametrize("route", ["/record/{id}", "/files/{id}"])
async def test_every_state_shows_new_name_and_folder_and_no_control(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_file, status: ProposalStatus, route: str
) -> None:
    file = await make_file(original_filename="old.mp3")
    proposal = await _propose(session, file.id, status, name="<b>New</b>.mp3", folder="Artist/Set <1>")
    r = await client.get(route.format(id=file.id), headers={"HX-Request": "true"})
    assert r.status_code == 200
    soup = BeautifulSoup(r.text, "html.parser")
    item = soup.select_one(f'[data-proposal-status="{status.value}"]')
    assert item is not None
    text = item.get_text(" ", strip=True)
    assert _STATE_WORDS[status] in text
    assert "<b>New</b>.mp3" in text and "Artist/Set <1>" in text
    assert "<b>New</b>" not in r.text, "the new name is escaped"
    _assert_no_controls(r.text, proposal)


@pytest.mark.asyncio
async def test_no_folder_says_the_rename_stays_in_place(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    file = await make_file(original_filename="old.mp3")
    await _propose(session, file.id, ProposalStatus.PENDING, name="new.mp3", folder=None)
    r = await client.get(f"/record/{file.id}", headers={"HX-Request": "true"})
    assert "Stays in its current folder" in r.text


@pytest.mark.asyncio
async def test_no_proposal_says_none_and_offers_no_queue_link(client: AsyncClient, make_file) -> None:  # type: ignore[no-untyped-def]
    file = await make_file(original_filename="old.mp3")
    r = await client.get(f"/record/{file.id}", headers={"HX-Request": "true"})
    soup = BeautifulSoup(r.text, "html.parser")
    assert soup.select_one('[data-proposals-state="none"]') is not None
    assert soup.select_one('a[href^="/s/rename"]') is None
    _assert_no_controls(r.text)


@pytest.mark.asyncio
async def test_a_failed_read_is_unknown_not_none(client: AsyncClient, make_file, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    file = await make_file(original_filename="old.mp3")

    async def broken(*_a: object, **_k: object) -> tuple[str, list[dict[str, str | None]], bool]:
        return "unknown", [], False

    monkeypatch.setattr(record_router, "_load_file_proposals", broken)
    r = await client.get(f"/record/{file.id}", headers={"HX-Request": "true"})
    soup = BeautifulSoup(r.text, "html.parser")
    assert soup.select_one('[data-proposals-state="unknown"]') is not None
    assert soup.select_one('[data-proposals-state="none"]') is None
    assert "No proposal has been made" not in r.text
    link = soup.select_one('a[href^="/s/rename"]')
    assert link is not None, "changes may be waiting, so the way to Changes Review stays"
    assert parse_qs(urlsplit(str(link["href"])).query)["status"] == ["all"]
    _assert_no_controls(r.text)


@pytest.mark.asyncio
async def test_the_loader_reports_unknown_when_the_read_raises(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(session, "execute", boom)
    assert await record_router._load_file_proposals(session, uuid.uuid4()) == ("unknown", [], False)


@pytest.mark.asyncio
async def test_the_loader_puts_pending_first_and_caps_the_list(session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    file = await make_file(original_filename="old.mp3")
    for i in range(7):
        await _propose(session, file.id, ProposalStatus.REJECTED, name=f"r{i}.mp3", folder=None)
    await _propose(session, file.id, ProposalStatus.PENDING, name="p.mp3", folder="x")
    state, rows, more = await record_router._load_file_proposals(session, file.id)
    assert state == "ok"
    assert len(rows) == record_router._RECORD_PROPOSAL_LIMIT
    assert rows[0]["status"] == "pending"
    assert more is True


@pytest.mark.asyncio
async def test_the_cap_is_announced_only_when_something_was_left_out(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    limit = record_router._RECORD_PROPOSAL_LIMIT
    file = await make_file(original_filename="old.mp3")
    for i in range(limit):
        await _propose(session, file.id, ProposalStatus.REJECTED, name=f"r{i}.mp3", folder=None)
    exact = (await client.get(f"/record/{file.id}", headers={"HX-Request": "true"})).text
    assert "Older proposals are not shown." not in exact, "exactly the limit leaves nothing out"
    await _propose(session, file.id, ProposalStatus.REJECTED, name="one-more.mp3", folder=None)
    over = (await client.get(f"/record/{file.id}", headers={"HX-Request": "true"})).text
    assert "Older proposals are not shown." in over


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ProposalStatus.PENDING, ProposalStatus.APPROVED])
async def test_the_queue_link_carries_the_original_name_in_q(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_file, status: ProposalStatus
) -> None:
    file = await make_file(original_filename=_AWKWARD)
    await _propose(session, file.id, status, name="new.mp3", folder=None)
    r = await client.get(f"/record/{file.id}", headers={"HX-Request": "true"})
    link = BeautifulSoup(r.text, "html.parser").select_one('a[href^="/s/rename"]')
    assert link is not None
    for attr in ("href", "hx-get"):
        query = parse_qs(urlsplit(str(link[attr])).query)
        assert query["q"] == [_AWKWARD], "& % # and quotes survive the round trip"
        assert query["status"] == ["needs_review" if status is ProposalStatus.PENDING else "all"]
