"""A Changes Review row reads as a decision: Why, plain old name, word-level marks, the destination's root (phaze-5xnfk).

Acceptance criteria -> tests:

* reason shown as plain "Why", "Warning:" only for real cautions -> ``test_reason_is_labelled_why_and_never_a_warning``
* old name plain, changed words marked by more than colour, no mark splits an unchanged word ->
  ``test_the_old_name_is_plain_text_with_a_non_colour_mark`` and ``test_marks_cover_whole_words_not_characters_inside_them``
* changed extension flagged -> ``test_a_changed_extension_is_flagged_on_the_row`` (+ ``test_extension_change``)
* destination names its scan root, page render and row swap ->
  ``test_the_destination_names_its_scan_root_in_the_page_render`` and ``test_the_destination_names_its_scan_root_after_a_row_swap``
* Operation and Bulk eligibility do not repeat on every row -> ``test_operation_and_routine_eligibility_are_not_repeated_on_each_row``
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from bs4 import BeautifulSoup
import pytest

from phaze.models.agent import Agent
from phaze.services.review_diff import changed_segments, extension_change


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.proposal import RenameProposal


pytestmark = pytest.mark.asyncio

_AGENT_ID = "test-fileserver"
_ROOT = "/test/music"


async def _agent_with_root(session: AsyncSession) -> None:
    existing = await session.get(Agent, _AGENT_ID)
    if existing is None:
        session.add(Agent(id=_AGENT_ID, name=_AGENT_ID, token_hash=None, scan_roots=[_ROOT], revoked_at=None))
    else:
        existing.scan_roots = [_ROOT]
    await session.commit()


async def _page(client: AsyncClient) -> BeautifulSoup:
    response = await client.get("/s/rename", headers={"HX-Request": "true"})
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


async def test_reason_is_labelled_why_and_never_a_warning(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.95, proposed_filename="Renamed Set.mp3", proposed_path=None)
    proposal.reason = "Matches the tracklist title."
    await session.commit()

    soup = await _page(client)
    row = soup.select_one(f"#rename-row-{proposal.id}")
    assert row is not None
    why = row.select_one("[data-row-reason]")
    assert why is not None
    assert why.get_text(" ", strip=True) == "Why: Matches the tracklist title."
    assert "Matches the tracklist title." not in " ".join(p.get_text() for p in row.find_all("p") if p.get_text().startswith("Warning:"))
    # A real caution keeps its label: the proposal stays in place (no destination folder).
    assert "Warning: No destination change; the file will be renamed in its current directory." in row.get_text(" ", strip=True)


async def test_a_row_without_a_reason_has_no_why(client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]) -> None:
    proposal = await seed_pending_proposal(0.95, proposed_path="Artist")
    soup = await _page(client)
    row = soup.select_one(f"#rename-row-{proposal.id}")
    assert row is not None
    assert row.select_one("[data-row-reason]") is None
    assert "Warning:" not in row.get_text()


async def test_reason_survives_a_row_swap_as_why(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.95, proposed_path="Artist")
    proposal.reason = "Same event as its neighbours."
    await session.commit()
    await session.refresh(proposal)
    response = await client.patch(
        f"/proposals/{proposal.id}/approve",
        data={"expected_updated_at": proposal.updated_at.isoformat()},
        headers={"HX-Target": f"rename-row-{proposal.id}"},
    )
    assert response.status_code == 200
    row = BeautifulSoup(response.text, "html.parser")
    why = row.select_one("[data-row-reason]")
    assert why is not None and why.get_text(" ", strip=True) == "Why: Same event as its neighbours."
    assert "Warning: Same event" not in row.get_text(" ", strip=True)


async def test_the_old_name_is_plain_text_with_a_non_colour_mark(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.95, proposed_filename="new song.mp3", proposed_path="Artist", original_filename="old song.mp3")
    soup = await _page(client)
    old = soup.select_one(f'#rename-row-{proposal.id} code[data-diff-side="before"]')
    assert old is not None
    assert "line-through" not in " ".join(old["class"]) and "rose" not in " ".join(old["class"])
    assert old.select_one("del") is None
    mark = old.select_one("[data-diff-changed]")
    assert mark is not None and mark.get_text() == "old"
    assert {"font-semibold", "underline"} <= set(mark["class"]), "a changed word needs a cue that is not colour"


@pytest.mark.parametrize(
    ("before", "after", "removed", "added"),
    [
        ("Artist - Old Title.mp3", "Artist - New Title.mp3", "Old", "New"),
        ("my_set_old-mix.mp3", "my_set_new-mix.mp3", "old", "new"),
        ("Festival 2019 Set.mp3", "Festival 2018 Set.mp3", "2019", "2018"),
        ("Festival Day One.mp3", "Festival Day Two.mp3", "One", "Two"),
    ],
)
async def test_marks_cover_whole_words_not_characters_inside_them(before: str, after: str, removed: str, added: str) -> None:
    result = changed_segments(before, after)
    assert [segment.text for segment in result.before if segment.changed] == [removed]
    assert [segment.text for segment in result.after if segment.changed] == [added]
    assert "".join(segment.text for segment in result.before) == before
    assert "".join(segment.text for segment in result.after) == after


async def test_separator_changes_are_marked_as_separators_only() -> None:
    result = changed_segments("My Song.mp3", "My_Song.mp3")
    assert [segment.text for segment in result.before if segment.changed] == [" "]
    assert [segment.text for segment in result.after if segment.changed] == ["_"]


async def test_extension_change() -> None:
    assert extension_change("a.mp3", "a.flac") == (".mp3", ".flac")
    assert extension_change("a.mp3", "b.MP3") is None
    assert extension_change("a", "a.mp3") == ("", ".mp3")


async def test_a_changed_extension_is_flagged_on_the_row(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    changed = await seed_pending_proposal(0.95, proposed_filename="Song.flac", proposed_path="Artist", original_filename="Song.mp3")
    same = await seed_pending_proposal(0.95, proposed_filename="Other.mp3", proposed_path="Artist", original_filename="Song2.mp3")
    soup = await _page(client)
    flag = soup.select_one(f"#rename-row-{changed.id} [data-extension-change]")
    assert flag is not None
    assert flag.get_text(" ", strip=True) == "Extension changes: .mp3 → .flac"
    assert soup.select_one(f"#rename-row-{same.id} [data-extension-change]") is None


async def test_the_destination_names_its_scan_root_in_the_page_render(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _agent_with_root(session)
    proposal = await seed_pending_proposal(0.95, proposed_filename="Renamed Set.mp3", proposed_path="Artist/Event")
    soup = await _page(client)
    after = soup.select_one(f'#rename-row-{proposal.id} code[data-diff-side="after"]:last-of-type')
    destinations = [code.get_text() for code in soup.select(f'#rename-row-{proposal.id} code[data-diff-side="after"]')]
    assert f"{_ROOT}/Artist/Event/Renamed Set.mp3" in destinations
    assert after is not None
    assert all(destination.count(_ROOT) <= 1 for destination in destinations)


async def test_the_destination_names_its_scan_root_after_a_row_swap(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _agent_with_root(session)
    proposal = await seed_pending_proposal(0.95, proposed_filename="Renamed Set.mp3", proposed_path="Artist/Event")
    await session.refresh(proposal)
    response = await client.patch(
        f"/proposals/{proposal.id}/approve",
        data={"expected_updated_at": proposal.updated_at.isoformat()},
        headers={"HX-Target": f"rename-row-{proposal.id}"},
    )
    assert response.status_code == 200
    destinations = [code.get_text() for code in BeautifulSoup(response.text, "html.parser").select('code[data-diff-side="after"]')]
    assert f"{_ROOT}/Artist/Event/Renamed Set.mp3" in destinations


async def test_operation_and_routine_eligibility_are_not_repeated_on_each_row(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    eligible = await seed_pending_proposal(0.97, proposed_filename="One.mp3", proposed_path="Artist", original_filename="a.mp3")
    low = await seed_pending_proposal(0.5, proposed_filename="Two.mp3", proposed_path="Artist", original_filename="b.mp3")
    soup = await _page(client)
    assert "Operation:" not in soup.get_text()

    def eligibility(row_id: object) -> object:
        row = soup.select_one(f"#rename-row-{row_id}")
        assert row is not None
        return next(p for p in row.find_all("p") if p.get_text().strip().startswith("Bulk eligibility:"))

    assert "display:none" in eligibility(eligible.id)["style"]
    assert "style" not in eligibility(low.id).attrs or "display:none" not in eligibility(low.id)["style"]
