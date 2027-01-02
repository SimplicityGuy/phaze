"""A Changes Review row is easy to read and shows its evidence (phaze-jep00; review R2 F2, F3, F10, F12; R1 F11).

Acceptance criteria -> tests (the browser half is ``tests/browser/test_changes_row_reads.py``):

* old name once, full new path, evidence and a record link, model output never labelled as evidence ->
  ``test_the_row_names_the_old_file_once_and_shows_the_full_new_path``,
  ``test_evidence_is_what_phaze_read_with_its_source_never_the_models_values``,
  ``test_a_row_without_saved_inputs_says_so_and_never_falls_back_to_the_model``,
  ``test_the_row_links_to_the_file_record_through_record_open``, ``test_a_row_swap_keeps_the_evidence_and_the_record_link``
  (browser: widths 390 / 768 / 1440)
* unrelated names are not marked word by word, a small change still is -> ``tests/review/services/test_review_diff.py``
* HTML per row at most half of before -> ``test_row_size.py``
* each caution once, still reachable by a screen reader ->
  ``test_a_low_confidence_row_states_its_caution_once``, ``test_a_broken_extension_rule_is_said_once``,
  ``test_the_confidence_caution_stays_until_the_row_is_executed``
  (typing clears a field's error: browser ``test_typing_in_a_field_clears_its_error``)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from bs4 import BeautifulSoup, Tag
import pytest

from phaze.models.agent import Agent
from phaze.models.proposal import ProposalStatus
from phaze.services.review_changes import proposal_evidence
from tests._review_tokens import reviewed_form


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.proposal import RenameProposal


pytestmark = pytest.mark.asyncio

_AGENT_ID = "test-fileserver"
_ROOT = "/test/music"

_INPUT = {
    "original_filename": "tag artist - sunrise.mp3",
    "tags": {"artist": "Tag Artist", "title": "Sunrise", "album": None, "year": 2018, "genre": None, "raw_tags": {}},
    "reviewed_source_evidence": [{"kind": "tracklist", "observation_id": "obs-1"}],
    "reviewed_source_tags": {"artist": "Source Artist", "title": "Sunrise Set", "year": 2018},
    "reviewed_discogs_evidence": {"id": "link-1", "artist": "Discogs Artist", "title": "Sunrise", "year": 2019},
    "date_convention": {"date": "2018-06-01", "raw": "01-06-2018", "source": "filename", "origin": "filename"},
}
_MODEL_ONLY = {"artist": "Model Only Artist", "date": "1999-12-31", "event_name": "Model Only Event"}


async def _root(session: AsyncSession) -> None:
    existing = await session.get(Agent, _AGENT_ID)
    if existing is None:
        session.add(Agent(id=_AGENT_ID, name=_AGENT_ID, token_hash=None, scan_roots=[_ROOT], revoked_at=None))
    else:
        existing.scan_roots = [_ROOT]
    await session.commit()


async def _page(client: AsyncClient, query: str = "") -> BeautifulSoup:
    response = await client.get(f"/s/rename{query}", headers={"HX-Request": "true"})
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


def _row(soup: BeautifulSoup, proposal: RenameProposal) -> Tag:
    row = soup.select_one(f"#rename-row-{proposal.id}")
    assert row is not None
    return row


def _visible_text(row: Tag) -> str:
    """The row's text as shown: no ``<template>`` content, no screen-reader-only text, nothing hidden at render."""
    copy = BeautifulSoup(str(row), "html.parser")
    for hidden in copy.select('template, .sr-only, [style*="display:none"], meter'):
        hidden.decompose()
    return " ".join(copy.get_text(" ").split())


async def _proposal(
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    *,
    confidence: float | None = 0.97,
    context: dict[str, Any] | None = None,
    reason: str | None = "The model says the tags agree.",
    **kwargs: Any,
) -> RenameProposal:
    kwargs.setdefault("original_filename", "tag artist - sunrise.mp3")
    kwargs.setdefault("proposed_filename", "Tag Artist - Sunrise 2018.mp3")
    kwargs.setdefault("proposed_path", "Tag Artist/2018")
    proposal = await seed_pending_proposal(confidence, **kwargs)
    proposal.context_used = context
    proposal.reason = reason
    await session.commit()
    await session.refresh(proposal)
    return proposal


async def test_the_row_names_the_old_file_once_and_shows_the_full_new_path(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _root(session)
    proposal = await _proposal(session, seed_pending_proposal, context={**_MODEL_ONLY, "input_context": _INPUT})
    row = _row(await _page(client), proposal)
    text = _visible_text(row)
    assert text.count("tag artist - sunrise.mp3") == 1, text
    destination = row.select_one("[data-row-destination]")
    assert destination is not None
    assert destination.get_text() == f"{_ROOT}/Tag Artist/2018/Tag Artist - Sunrise 2018.mp3"
    folder = row.select_one("[data-row-folder]")
    assert folder is not None and folder.get_text() == _ROOT, "the folder the file is in now tells two same-named files apart"
    assert "Warning:" not in text and "Bulk eligibility" not in text


async def test_evidence_is_what_phaze_read_with_its_source_never_the_models_values(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await _proposal(session, seed_pending_proposal, context={**_MODEL_ONLY, "input_context": _INPUT})
    row = _row(await _page(client), proposal)
    evidence = row.select_one("[data-row-evidence]")
    assert evidence is not None
    facts = {dt.get_text(strip=True): dd.get_text(" ", strip=True) for dt, dd in zip(evidence.select("dt"), evidence.select("dd"), strict=True)}
    assert facts == {
        "File tags:": "artist Tag Artist · title Sunrise · year 2018 (what the file's own tags say, not checked)",
        "Tracklist:": "artist Source Artist · title Sunrise Set · year 2018 (the source you reviewed and selected)",
        "Discogs:": "Discogs Artist - Sunrise (2019) (the Discogs match you accepted)",
        "Date:": "2018-06-01 (read from the file name (01-06-2018))",
    }
    # The model's own reading is never shown, in the evidence or anywhere in the row.
    for model_value in _MODEL_ONLY.values():
        assert model_value not in row.get_text()
    reason = row.select_one("[data-row-reason]")
    assert reason is not None
    assert reason.get_text(" ", strip=True) == "The model's reason: The model says the tags agree."
    assert not evidence.find(string=lambda text: "The model says" in text), "the model's sentence is not evidence"


async def test_a_row_without_saved_inputs_says_so_and_never_falls_back_to_the_model(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await _proposal(session, seed_pending_proposal, context=_MODEL_ONLY)
    row = _row(await _page(client), proposal)
    evidence = row.select_one("[data-row-evidence]")
    assert evidence is not None
    assert evidence.select_one("[data-no-evidence]") is not None
    assert "No evidence was saved with this proposal." in evidence.get_text()
    assert evidence.select("dt") == []
    for model_value in _MODEL_ONLY.values():
        assert model_value not in row.get_text()


async def test_the_evidence_reader_labels_each_gap_and_the_learned_date(seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]) -> None:
    proposal = await seed_pending_proposal(0.9)
    assert proposal_evidence(proposal) is None
    proposal.context_used = {"input_context": {"tags": None}}
    assert [tuple(fact) for fact in proposal_evidence(proposal) or ()] == [
        ("File tags", "none", "no tags were read"),
        ("Tracklist", "none", "no reviewed tracklist was selected"),
    ]
    proposal.context_used = {
        "input_context": {
            "tags": {"artist": "", "title": None},
            "reviewed_source_evidence": [{"kind": "release_metadata"}, {"kind": "tracklist"}],
            "reviewed_source_tags": None,
            "reviewed_discogs_evidence": {"id": "x", "year": 2001},
            "date_convention": {
                "date": "2014-05-04",
                "raw": "04-05-2014",
                "source": "release_group_convention",
                "origin": "folder",
                "supporting_count": 1204,
                "contradicting_count": 3,
            },
        }
    }
    assert [tuple(fact) for fact in proposal_evidence(proposal) or ()] == [
        ("File tags", "none", "no tags were read"),
        ("Release notes and Tracklist", "selected", "the source you reviewed and selected"),
        ("Discogs", "2001", "the Discogs match you accepted"),
        ("Date", "2014-05-04", "read from the folder name (04-05-2014), its order learned from 1,204 agreeing and 3 contradicting names"),
    ]
    proposal.context_used = {"input_context": {"tags": {}, "reviewed_discogs_evidence": {"id": "x"}}}
    assert ("Discogs", "matched", "the Discogs match you accepted") in [tuple(fact) for fact in proposal_evidence(proposal) or ()]


async def test_the_row_links_to_the_file_record_through_record_open(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await _proposal(session, seed_pending_proposal, context={"input_context": _INPUT})
    record = _row(await _page(client), proposal).select_one("[data-row-record]")
    assert record is not None
    assert record["hx-get"] == f"/record/{proposal.file_id}"
    assert record["hx-target"] == "#record-body"
    assert "record:open" in record["@click"]
    assert record.get_text(strip=True) == "File record"
    assert record["aria-label"] == "File record for tag artist - sunrise.mp3"


async def test_a_row_swap_keeps_the_evidence_and_the_record_link(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _root(session)
    proposal = await _proposal(session, seed_pending_proposal, context={"input_context": _INPUT})
    response = await client.patch(
        f"/proposals/{proposal.id}/approve",
        data=await reviewed_form(session, proposal),
        headers={"HX-Target": f"rename-row-{proposal.id}"},
    )
    assert response.status_code == 200
    row = _row(BeautifulSoup(response.text, "html.parser"), proposal)
    assert row.select_one("[data-row-record]") is not None
    assert "what the file's own tags say, not checked" in row.get_text()
    destination = row.select_one("[data-row-destination]")
    assert destination is not None and destination.get_text() == f"{_ROOT}/Tag Artist/2018/Tag Artist - Sunrise 2018.mp3"


async def test_a_low_confidence_row_states_its_caution_once(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    low = await _proposal(session, seed_pending_proposal, confidence=0.5, original_filename="low.mp3", proposed_path=None)
    unknown = await _proposal(session, seed_pending_proposal, confidence=None, original_filename="none.mp3")
    soup = await _page(client)
    low_text = _visible_text(_row(soup, low))
    assert low_text.count("below the 90% bulk threshold") == 1, low_text
    assert "individual review required" not in low_text and "Warning:" not in low_text
    assert "(same folder)" in low_text, "a rename in place says so in the folder line, not as a warning"
    unknown_text = _visible_text(_row(soup, unknown))
    assert unknown_text.count("no score, so not in bulk approval") == 1, unknown_text
    # The full bulk cue is still read by a screen reader, through the selection checkbox.
    for proposal, words in ((low, "Excluded: confidence is below 90%."), (unknown, "Excluded: confidence unavailable; individual review required.")):
        checkbox = soup.select_one(f"#changes-select-{proposal.id}")
        assert checkbox is not None
        cue = soup.select_one(f"#{checkbox['aria-describedby']}")
        assert cue is not None and "sr-only" in cue["class"]
        assert cue.get_text() == words


async def test_a_broken_extension_rule_is_said_once(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    broken = await _proposal(session, seed_pending_proposal, original_filename="song.ogg", proposed_filename="Song.mp3")
    alias = await _proposal(session, seed_pending_proposal, original_filename="cover.jpeg", proposed_filename="Cover.jpg")
    soup = await _page(client)
    text = _visible_text(_row(soup, broken))
    assert text.count(".mp3; it must stay .ogg") == 1
    assert "Extension changes" not in text
    assert "Excluded" not in text, "the rule's box is the row's one reason; the bulk cue is for the screen reader"
    # An allowed spelling of the same format is not a broken rule, so the row notes the change.
    assert "Extension changes: .jpeg → .jpg" in _visible_text(_row(soup, alias))


@pytest.mark.parametrize(("status", "shown"), [(ProposalStatus.APPROVED, True), (ProposalStatus.EXECUTED, False)])
async def test_the_confidence_caution_stays_until_the_row_is_executed(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    status: ProposalStatus,
    shown: bool,
) -> None:
    proposal = await _proposal(session, seed_pending_proposal, confidence=0.5)
    proposal.status = status.value
    await session.commit()
    row = _row(await _page(client, "?status=all"), proposal)
    assert ("below the 90% bulk threshold" in _visible_text(row)) is shown
