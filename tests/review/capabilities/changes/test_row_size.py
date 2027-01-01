"""A Changes Review row costs at most half the HTML it did before phaze-jep00 (review R1 F11).

The seed is fixed and real-shaped: a long, messy source name against a clean set-style name, a folder, a reason, the
tags the model was shown, and one row of each caution (low confidence, no confidence, no folder, a broken rule). The
per-row figure is the UTF-8 length of the markup the page's loop writes for one proposal: the selection checkbox and
the row, the two things a row costs on the wire.

Measured on this seed with the same code path (``GET /s/rename`` as htmx asks for it):

* before phaze-jep00 (commit 427d5207): 13,732 bytes per row on average (``_BEFORE_BYTES_PER_ROW``);
* after phaze-jep00: 6,650 bytes per row. The guard holds the average at half of the before figure or less (6,866),
  which leaves about 215 bytes for what a later bead adds to a row.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from bs4 import BeautifulSoup
import pytest

from phaze.models.agent import Agent
from phaze.models.metadata import FileMetadata


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.proposal import RenameProposal


pytestmark = pytest.mark.asyncio

_AGENT_ID = "test-fileserver"
_ROOT = "/test/music"

_BEFORE_BYTES_PER_ROW = 13_732
"""Measured at commit 427d5207 on this seed; see the module docstring."""

# (source name, proposed name, proposed folder, confidence, reason)
_ROWS: tuple[tuple[str, str, str | None, float | None, str], ...] = (
    (
        "consectetur_dolor_sunrise_2018_tent_two_FULL_SET_320kbps_[web]_final.mp3",
        "Consectetur - Dolor Sunrise 2018 - Tent Two.mp3",
        "Consectetur/2018 Dolor Sunrise",
        0.97,
        "Tags give artist and album; the date was read from the file's modified time.",
    ),
    (
        "lorem-ipsum-live-at-amet-festival-day-2-(2019)-bootleg.mp3",
        "Lorem Ipsum - Amet Festival 2019 - Day 2.mp3",
        "Lorem Ipsum/2019 Amet Festival",
        0.62,
        "The file name names the artist, the festival and the day.",
    ),
    (
        "sed_do_eiusmod_b2b_tempor_mainstage_recording.m4a",
        "Sed Do b2b Tempor - Mainstage.m4a",
        None,
        None,
        "The name holds both artists; no date was found.",
    ),
    (
        "magna aliqua - incididunt set 2021.ogg",
        "Magna Aliqua - Incididunt Set 2021.mp3",
        "Magna Aliqua",
        0.95,
        "Capitalised the artist and the set.",
    ),
)


async def _seed(session: AsyncSession, make_file: Callable[..., Awaitable[object]]) -> list[RenameProposal]:
    from phaze.models.proposal import ProposalStatus, RenameProposal

    existing = await session.get(Agent, _AGENT_ID)
    if existing is None:
        session.add(Agent(id=_AGENT_ID, name=_AGENT_ID, token_hash=None, scan_roots=[_ROOT], revoked_at=None))
    else:
        existing.scan_roots = [_ROOT]
    await session.commit()
    proposals: list[RenameProposal] = []
    for source, proposed, folder, confidence, reason in _ROWS:
        file = await make_file(original_filename=source)
        session.add(FileMetadata(file_id=file.id, artist="Consectetur", title="Dolor Sunrise", year=2018, duration=7_384.0))  # type: ignore[attr-defined]
        proposal = RenameProposal(
            file_id=file.id,  # type: ignore[attr-defined]
            proposed_filename=proposed,
            proposed_path=folder,
            confidence=confidence,
            status=ProposalStatus.PENDING.value,
            reason=reason,
            context_used={
                "artist": "Consectetur",
                "date": "2018",
                "event_name": "Dolor Sunrise",
                "input_context": {
                    "original_filename": source,
                    "tags": {"artist": "Consectetur", "title": "Dolor Sunrise", "album": None, "year": 2018, "genre": None, "raw_tags": {}},
                },
            },
        )
        session.add(proposal)
        proposals.append(proposal)
    await session.commit()
    return proposals


async def _bytes_per_row(client: AsyncClient, proposals: list[RenameProposal]) -> float:
    response = await client.get("/s/rename", headers={"HX-Request": "true"})
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    sizes = []
    for proposal in proposals:
        row = soup.select_one(f"#rename-row-{proposal.id}")
        assert row is not None
        # The loop's wrapper: checkbox + row (``_changes_list.html``).
        wrapper = row.parent.parent if row.parent is not None else None
        assert wrapper is not None and wrapper.select_one(f"#changes-select-{proposal.id}") is not None
        sizes.append(len(str(wrapper).encode()))
    return sum(sizes) / len(sizes)


async def test_a_row_costs_at_most_half_the_html_it_did(
    client: AsyncClient, session: AsyncSession, make_file: Callable[..., Awaitable[object]]
) -> None:
    proposals = await _seed(session, make_file)
    per_row = await _bytes_per_row(client, proposals)
    print(f"bytes per row: {per_row:.0f}")
    assert per_row <= _BEFORE_BYTES_PER_ROW / 2, f"{per_row:.0f} bytes per row; before phaze-jep00 it was {_BEFORE_BYTES_PER_ROW}"
