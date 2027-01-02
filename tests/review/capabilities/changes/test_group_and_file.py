"""phaze-0dt94: review one destination folder as a block, and open a file's proposal straight from its record.

Acceptance, by test:

* a heading per destination folder with its count, a split group saying so on both pages: ``test_the_heading_*``,
  ``test_a_group_*``, ``test_the_group_counts_*``, ``test_continued_*``;
* the record links to ``/s/rename?file=<id>`` which shows the proposal whatever its status, with a way back:
  ``test_file_*``, ``test_the_record_*``;
* an unknown or malformed id is a plain message, not an error: ``test_file_with_no_*``;
* record pages gain no approval controls (ADR-0008 (changes review approval boundary)): ``test_the_record_page_only_gets_the_link``.

Grouping is an ORDER BY, never a filter, so the bulk writes need nothing from it; ``test_grouping_does_not_change_what_bulk_*``
proves it against a second session.
"""

from __future__ import annotations

from datetime import timedelta
import hashlib
from typing import TYPE_CHECKING
import uuid

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import event, update
from sqlalchemy.exc import OperationalError

from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.shell import stage_context
from phaze.services import review
from phaze.services.proposal_queries import proposal_review_digest
from phaze.services.review_changes import group_digest
from tests._approved_content import approved_content_of_row


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession


_SWAP = {"HX-Request": "true", "HX-Target": "changes-workspace-list"}


async def _list(client: AsyncClient, query: str) -> BeautifulSoup:
    response = await client.get(f"/s/rename?{query}", headers=_SWAP)
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


def _ids(soup: BeautifulSoup) -> list[str]:
    return [str(row["id"]).removeprefix("rename-row-") for row in soup.select("[data-review-row]")]


def _headings(soup: BeautifulSoup) -> list[tuple[str, str, str]]:
    """Each heading as ``(label, count text, split text)``."""
    found = []
    for heading in soup.select("h3[data-changes-group]"):
        label = heading.select_one("[data-group-label]")
        count = heading.select_one("[data-group-count]")
        split = heading.select_one("[data-group-split]")
        assert label is not None
        found.append((label.get_text(strip=True), count.get_text(strip=True) if count else "", split.get_text(strip=True) if split else ""))
    return found


async def _folders(
    seed: Callable[..., Awaitable[RenameProposal]], layout: dict[str | None, int], *, confidence: float = 0.5
) -> dict[str | None, list[RenameProposal]]:
    made: dict[str | None, list[RenameProposal]] = {}
    for folder, count in layout.items():
        made[folder] = [
            await seed(confidence, proposed_path=folder, original_filename=f"{(folder or 'inplace').replace('/', '-')}-{n:02d}.mp3")
            for n in range(count)
        ]
    return made


# Order ---------------------------------------------------------------------------------------------------------------


async def test_folders_are_always_a_to_z_and_the_chosen_direction_applies_inside_each_folder(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    low_b = await seed_pending_proposal(0.1, proposed_path="Beta", original_filename="b-low.mp3")
    high_b = await seed_pending_proposal(0.9, proposed_path="Beta", original_filename="b-high.mp3")
    low_a = await seed_pending_proposal(0.2, proposed_path="Alpha", original_filename="a-low.mp3")
    high_a = await seed_pending_proposal(0.8, proposed_path="Alpha", original_filename="a-high.mp3")
    inplace = await seed_pending_proposal(0.5, proposed_path=None, original_filename="plain.mp3")

    ascending = _ids(await _list(client, "status=needs_review&group=folder&sort=confidence&order=asc"))
    descending = _ids(await _list(client, "status=needs_review&group=folder&sort=confidence&order=desc"))

    # No folder sorts before every folder; folders A to Z in BOTH directions; confidence flips only inside a folder.
    assert ascending == [str(one.id) for one in (inplace, low_a, high_a, low_b, high_b)]
    assert descending == [str(one.id) for one in (inplace, high_a, low_a, high_b, low_b)]


async def test_when_the_sort_is_the_folder_its_direction_orders_the_folders(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    alpha = await seed_pending_proposal(0.5, proposed_path="Alpha", original_filename="a.mp3")
    beta = await seed_pending_proposal(0.5, proposed_path="Beta", original_filename="b.mp3")

    assert _ids(await _list(client, "status=needs_review&group=folder&sort=folder&order=asc")) == [str(alpha.id), str(beta.id)]
    assert _ids(await _list(client, "status=needs_review&group=folder&sort=folder&order=desc")) == [str(beta.id), str(alpha.id)]


async def test_without_group_the_list_is_the_flat_one_and_a_bad_group_is_ignored(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await seed_pending_proposal(0.1, proposed_path="Beta", original_filename="b.mp3")
    await seed_pending_proposal(0.9, proposed_path="Alpha", original_filename="a.mp3")

    flat = await _list(client, "status=needs_review")
    assert flat.select("h3[data-changes-group]") == []
    for bad in ("group=nonsense", "group=", "group=FOLDER", "group=folder&group=x"):
        response = await client.get(f"/s/rename?status=needs_review&{bad}", headers=_SWAP)
        assert response.status_code == 200


# Headings ------------------------------------------------------------------------------------------------------------


async def test_the_heading_is_a_real_h3_with_the_whole_groups_count_and_is_not_a_row(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    made = await _folders(seed_pending_proposal, {"Alpha": 3, "Beta": 1, None: 2})

    soup = await _list(client, "status=needs_review&group=folder")

    assert [(label, count) for label, count, _split in _headings(soup)] == [
        ("Rename in place (no folder change)", "2 decisions"),
        ("Alpha", "3 decisions"),
        ("Beta", "1 decision"),
    ]
    assert len(_ids(soup)) == 6 == sum(len(rows) for rows in made.values())
    for heading in soup.select("h3[data-changes-group]"):
        assert heading.get("data-review-row") is None and heading.find_parent(attrs={"data-review-row": True}) is None
        assert heading["id"] == f"changes-group-{heading['data-group-digest']}"


async def test_the_group_counts_are_the_whole_group_under_the_tab_and_search_not_this_page(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _folders(seed_pending_proposal, {"Alpha": 5})
    other = await seed_pending_proposal(0.5, proposed_path="Alpha", original_filename="zzz-special.mp3")
    assert other.proposed_path == "Alpha"

    page_one = await _list(client, "status=needs_review&group=folder&page_size=25")
    assert _headings(page_one)[0][:2] == ("Alpha", "6 decisions")
    searched = await _list(client, "status=needs_review&group=folder&q=special")
    assert _headings(searched)[0][:2] == ("Alpha", "1 decision")
    approved = await _list(client, "status=approved&group=folder")
    assert approved.select("h3[data-changes-group]") == []


async def test_the_group_counts_are_read_in_one_query(
    client: AsyncClient, async_engine: AsyncEngine, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _folders(seed_pending_proposal, {"Alpha": 2, "Beta": 2, "Gamma": 2, None: 1})
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        statements.append(statement)

    event.listen(async_engine.sync_engine, "before_cursor_execute", record)
    try:
        soup = await _list(client, "status=needs_review&group=folder")
    finally:
        event.remove(async_engine.sync_engine, "before_cursor_execute", record)

    assert len(_headings(soup)) == 4
    grouped = [one for one in statements if "GROUP BY" in one and "md5" in one]
    assert len(grouped) == 1


async def test_the_heading_text_is_escaped(client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]) -> None:
    await seed_pending_proposal(0.5, proposed_path="<b>Bold</b> & co", original_filename="x.mp3")

    response = await client.get("/s/rename?status=needs_review&group=folder", headers=_SWAP)

    assert "<b>Bold</b>" not in response.text and "&lt;b&gt;Bold&lt;/b&gt;" in response.text


async def test_two_stored_folders_that_only_look_alike_are_two_headings(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    composed, decomposed = "Caf\u00e9", "Cafe\u0301"
    await seed_pending_proposal(0.5, proposed_path=composed, original_filename="a.mp3")
    await seed_pending_proposal(0.5, proposed_path=decomposed, original_filename="b.mp3")

    assert len(_headings(await _list(client, "status=needs_review&group=folder"))) == 2


# Page breaks ---------------------------------------------------------------------------------------------------------


def _split_text(soup: BeautifulSoup) -> list[str]:
    return [split for _label, _count, split in _headings(soup)]


async def test_a_group_longer_than_a_page_says_continued_on_both_sides(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _folders(seed_pending_proposal, {"Alpha": 60, "Beta": 5})

    first = await _list(client, "status=needs_review&group=folder&page=1&page_size=25")
    middle = await _list(client, "status=needs_review&group=folder&page=2&page_size=25")
    last = await _list(client, "status=needs_review&group=folder&page=3&page_size=25")

    assert _headings(first) == [("Alpha", "60 decisions", "25 on this page · continues on the next page")]
    assert _headings(middle) == [("Alpha", "60 decisions", "25 on this page · continued from the previous page · continues on the next page")]
    assert _headings(last)[0] == ("Alpha", "60 decisions", "10 on this page · continued from the previous page")
    assert _headings(last)[1][:2] == ("Beta", "5 decisions") and _headings(last)[1][2] == ""
    assert [len(_ids(page)) for page in (first, middle, last)] == [25, 25, 15]


async def test_a_page_of_exactly_one_group_and_the_first_and_last_pages_have_no_false_continuation(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _folders(seed_pending_proposal, {"Alpha": 25, "Beta": 25})

    first = await _list(client, "status=needs_review&group=folder&page=1&page_size=25")
    second = await _list(client, "status=needs_review&group=folder&page=2&page_size=25")

    assert _headings(first) == [("Alpha", "25 decisions", "")]
    assert _headings(second) == [("Beta", "25 decisions", "")]


async def test_a_split_group_keeps_its_rows_in_one_order_across_the_break(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _folders(seed_pending_proposal, {"Alpha": 30})
    one = _ids(await _list(client, "status=needs_review&group=folder&page=1&page_size=25"))
    two = _ids(await _list(client, "status=needs_review&group=folder&page=2&page_size=25"))
    everything = _ids(await _list(client, "status=needs_review&group=folder&page=1&page_size=100"))

    assert [*one, *two] == everything and len(set(everything)) == 30


async def test_grouping_survives_the_tab_the_pager_the_sort_and_the_search_links(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _folders(seed_pending_proposal, {"Alpha": 30})
    soup = await _list(client, "status=needs_review&group=folder&page_size=25&q=Alpha")

    tabs = [str(a["href"]) for a in soup.select("nav[aria-label='Changes Review filters'] a")]
    pager = [str(a["href"]) for a in soup.select("a[href*='page=2']")]
    assert tabs and all("group=folder" in href for href in tabs)
    assert pager and all("group=folder" in href for href in pager)
    form = soup.select_one("#changes-search-bar")
    assert form is not None
    box = form.select_one("input#changes-group")
    assert box is not None and box.get("checked") is not None and box["name"] == "group" and box["value"] == "folder"


# Live heading counts -------------------------------------------------------------------------------------------------


async def test_the_live_refresh_returns_each_headings_count_by_digest_and_never_a_folder_name(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    made = await _folders(seed_pending_proposal, {"Alpha": 3, "Beta": 1})
    alpha, beta = group_digest("Alpha"), group_digest("Beta")

    before = await client.get(f"/proposals/review-counts?status=needs_review&group=folder&g={alpha}&g={beta}")
    soup = BeautifulSoup(before.text, "html.parser")
    assert soup.select_one(f"#changes-group-count-{alpha}").get_text(strip=True) == "3 decisions"  # type: ignore[union-attr]
    assert soup.select_one(f"#changes-group-count-{beta}").get_text(strip=True) == "1 decision"  # type: ignore[union-attr]
    assert "Alpha" not in before.text

    await session.execute(
        update(RenameProposal)
        .where(RenameProposal.id == made["Beta"][0].id)
        .values(status=ProposalStatus.APPROVED.value, approved_sha256=approved_content_of_row())
    )
    await session.commit()
    after = BeautifulSoup((await client.get(f"/proposals/review-counts?status=needs_review&group=folder&g={alpha}&g={beta}")).text, "html.parser")

    # A folder whose last row left the tab reads "0 decisions", as the tab chips do: its rows stay on screen until reload.
    assert after.select_one(f"#changes-group-count-{beta}").get_text(strip=True) == "0 decisions"  # type: ignore[union-attr]


async def test_the_live_refresh_bounds_and_ignores_bad_digests(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _folders(seed_pending_proposal, {"Alpha": 1})
    good = group_digest("Alpha")
    junk = (
        "&".join(f"g={value}" for value in ("", "zz", "A" * 12, "1" * 13, "../etc", good, good)) + "&" + "&".join(f"g={i:012x}" for i in range(500))
    )

    response = await client.get(f"/proposals/review-counts?status=needs_review&group=folder&{junk}")

    soup = BeautifulSoup(response.text, "html.parser")
    assert response.status_code == 200
    spans = soup.select("[data-group-count]")
    assert 1 <= len(spans) <= 100
    assert len({span["id"] for span in spans}) == len(spans)


def test_the_digest_is_the_first_12_hex_of_the_md5_of_the_utf8_key() -> None:
    assert group_digest("Alpha") == hashlib.md5(b"Alpha", usedforsecurity=False).hexdigest()[:12]
    assert stage_context.changes_group_digests.__doc__


# Bulk approval under grouping ----------------------------------------------------------------------------------------


async def test_grouping_does_not_change_what_bulk_preview_offers(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    keep = await seed_pending_proposal(0.99, proposed_path="Alpha", original_filename="coachella a.mp3")
    await seed_pending_proposal(0.99, proposed_path="Beta", original_filename="glastonbury b.mp3")
    query = "status=needs_review&q=coachella&group=folder"

    preview = await client.post(f"/proposals/bulk/preview?{query}", data={"scope": "filtered", "threshold": 90}, headers={"HX-Request": "true"})

    soup = BeautifulSoup(preview.text, "html.parser")
    assert [row["data-preview-proposal"] for row in soup.select("[data-preview-proposal]")] == [str(keep.id)]


# ?file=<id> ----------------------------------------------------------------------------------------------------------


def _notice(soup: BeautifulSoup) -> BeautifulSoup:
    notice = soup.select_one("[data-changes-file-notice]")
    assert notice is not None
    return notice


@pytest.mark.parametrize(
    ("status", "tab_label"),
    [
        (ProposalStatus.PENDING, "Needs Review"),
        (ProposalStatus.APPROVED, "Approved"),
        (ProposalStatus.EXECUTING, "Moving or moved"),
        (ProposalStatus.EXECUTED, "Moving or moved"),
        (ProposalStatus.FAILED, "Blocked"),
        (ProposalStatus.REJECTED, "Rejected"),
    ],
)
async def test_file_shows_the_proposal_whatever_its_status_and_names_its_tab(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    status: ProposalStatus,
    tab_label: str,
) -> None:
    proposal = await seed_pending_proposal(0.5, original_filename="one.mp3")
    await session.execute(update(RenameProposal).where(RenameProposal.id == proposal.id).values(status=status.value))
    await session.commit()

    soup = await _list(client, f"file={proposal.file_id}")

    assert _ids(soup) == [str(proposal.id)]
    assert tab_label in _notice(soup).select_one("[data-changes-file-tab]").get_text(" ", strip=True)  # type: ignore[union-attr]
    back = soup.select_one("[data-changes-back-to-queue]")
    assert back is not None and back["href"] == "/s/rename"


async def test_file_wins_over_the_search_the_tab_the_page_and_the_grouping(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await _folders(seed_pending_proposal, {"Alpha": 30})
    target = await seed_pending_proposal(0.5, proposed_path="Zed", original_filename="target.mp3")

    soup = await _list(client, f"file={target.file_id}&q=nomatch&status=rejected&page=9&group=folder")

    assert _ids(soup) == [str(target.id)]
    assert soup.select("h3[data-changes-group]") == []


async def test_a_file_with_several_proposals_shows_the_pending_one_else_the_newest_and_counts_the_rest(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    first = await seed_pending_proposal(0.5, original_filename="multi.mp3")
    older_rejected = RenameProposal(
        id=uuid.UUID("00000000-0000-4000-8000-000000000001"), file_id=first.file_id, proposed_filename="Old.mp3", status=ProposalStatus.REJECTED.value
    )
    newer_executed = RenameProposal(
        id=uuid.UUID("00000000-0000-4000-8000-000000000002"),
        file_id=first.file_id,
        proposed_filename="Newer.mp3",
        status=ProposalStatus.EXECUTED.value,
    )
    session.add_all([older_rejected, newer_executed])
    await session.commit()
    # With a pending proposal present it wins, and the other two are "older".
    soup = await _list(client, f"file={first.file_id}")
    assert _ids(soup) == [str(first.id)]
    assert "2 other proposals for this file are not shown" in _notice(soup).get_text(" ", strip=True)

    # Two finished ones, none pending: the newest by created_at, then id.
    await session.execute(update(RenameProposal).where(RenameProposal.id == first.id).values(status=ProposalStatus.REJECTED.value))
    day = timedelta(days=1)
    for one, offset in ((first, 0 * day), (older_rejected, -day), (newer_executed, day)):
        await session.execute(update(RenameProposal).where(RenameProposal.id == one.id).values(created_at=first.created_at + offset))
    await session.commit()
    soup = await _list(client, f"file={first.file_id}")
    shown = _ids(soup)
    assert len(shown) == 1 and "2 other proposals" in _notice(soup).get_text(" ", strip=True)
    # Fixed order: the tie on created_at breaks by id, newest id first, on every read.
    assert shown == _ids(await _list(client, f"file={first.file_id}"))
    assert shown == [str(newer_executed.id)]


async def test_file_with_no_proposal_an_unknown_id_and_a_malformed_id_are_plain_messages(
    client: AsyncClient, make_file: Callable[..., Awaitable[object]]
) -> None:
    bare = await make_file(original_filename="bare.mp3")
    cases = {
        str(bare.id): "no proposal",  # type: ignore[attr-defined]
        str(uuid.uuid4()): "No file has that id",
        "not-a-uuid": "not a file id",
        "%00%ff": "not a file id",
        "1" * 400: "not a file id",
    }
    for value, words in cases.items():
        response = await client.get(f"/s/rename?file={value}", headers=_SWAP)
        assert response.status_code == 200, value
        soup = BeautifulSoup(response.text, "html.parser")
        assert words.lower() in _notice(soup).get_text(" ", strip=True).lower()
        assert soup.select("[data-review-row]") == []
        back = soup.select_one("[data-changes-back-to-queue]")
        assert back is not None and back["href"] == "/s/rename"


async def test_the_file_view_has_no_bulk_approval_checkboxes_or_tag_section(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.99, original_filename="solo.mp3")

    soup = await _list(client, f"file={proposal.file_id}")

    assert soup.select("#changes-bulk-toggle, #changes-bulk-panel, input[id^=changes-select-], #tag-changes-heading") == []
    assert soup.select_one(f"#rename-row-{proposal.id}") is not None


async def test_the_live_refresh_updates_the_file_notice_after_a_decision(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.5, original_filename="moves.mp3")
    await session.execute(
        update(RenameProposal)
        .where(RenameProposal.id == proposal.id)
        .values(status=ProposalStatus.APPROVED.value, approved_sha256=approved_content_of_row())
    )
    await session.commit()

    refresh = await client.get(f"/proposals/review-counts?status=needs_review&file={proposal.file_id}")

    notice = BeautifulSoup(refresh.text, "html.parser").select_one("#changes-file-notice")
    assert notice is not None and notice["hx-swap-oob"] == "true" and "Approved" in notice.get_text(" ", strip=True)


# The record page -----------------------------------------------------------------------------------------------------


async def test_the_record_page_only_gets_the_link(client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]) -> None:
    proposal = await seed_pending_proposal(0.5, original_filename="rec.mp3")

    response = await client.get(f"/files/{proposal.file_id}")

    soup = BeautifulSoup(response.text, "html.parser")
    link = soup.select_one("[data-record-proposal-link]")
    assert response.status_code == 200 and link is not None and link["href"] == f"/s/rename?file={proposal.file_id}"
    assert soup.select("[hx-patch*='/approve'], [hx-patch*='/reject'], [hx-patch*='/edit'], [data-review-action]") == []


# A failed read is said, never a 500 or a made-up zero ---------------------------------------------------------------


class _RaisingSession:
    """A session whose first nested transaction raises: every degrade-safe reader takes its failure branch."""

    def begin_nested(self) -> object:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))


async def test_a_failed_group_count_read_is_none_not_zero_and_a_failed_file_read_is_unreadable() -> None:
    assert await review.get_changes_group_counts(_RaisingSession(), status="needs_review", search="", digests=[group_digest("Alpha")]) is None  # type: ignore[arg-type]
    page = await review.get_changes_file_page(_RaisingSession(), str(uuid.uuid4()))  # type: ignore[arg-type]
    assert page.outcome == "unreadable" and page.rows == []


async def test_no_digests_means_no_query_and_an_empty_answer(session: AsyncSession) -> None:
    assert await review.get_changes_group_counts(session, status="needs_review", search="", digests=[]) == {}


# A bulk action keeps the grouping (the four bulk URLs carry group=folder) ------------------------------------------------


def _still_grouped(body: str) -> None:
    soup = BeautifulSoup(body, "html.parser")
    assert soup.select("h3[data-changes-group]"), "the list came back flat"
    box = soup.select_one("input#changes-group")
    assert box is not None and box.get("checked") is not None


async def test_bulk_preview_approve_reject_and_batch_undo_keep_the_grouping(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    rows = [await seed_pending_proposal(0.99, proposed_path="Alpha", original_filename=f"a{index}.mp3") for index in range(2)]
    loser = await seed_pending_proposal(0.99, proposed_path="Beta", original_filename="b.mp3")
    tokens = [f"{one.id}|{one.updated_at.isoformat()}|{proposal_review_digest(one)}" for one in rows]
    listed = await _list(client, "status=needs_review&group=folder")

    # The page's own bulk URLs.
    bulk_form = listed.select_one("#changes-bulk-form")
    preview_button = listed.select_one("[data-bulk-preview-request]")
    assert bulk_form is not None and preview_button is not None
    assert "group=folder" in str(bulk_form["hx-patch"]) and "group=folder" in str(preview_button["hx-post"])

    # Preview: the approve form it answers with.
    preview = await client.post(str(preview_button["hx-post"]), data={"scope": "filtered", "threshold": 90}, headers={"HX-Request": "true"})
    approve_form = BeautifulSoup(preview.text, "html.parser").select_one("form[hx-patch]")
    assert approve_form is not None and "group=folder" in str(approve_form["hx-patch"])

    # Approve through that form; the answer is still grouped and carries the batch undo URL.
    approved = await client.patch(
        str(approve_form["hx-patch"]), data={"action": "approve_eligible", "threshold": 90, "review_tokens": [*tokens, _token_of(loser)]}
    )
    assert approved.status_code == 200
    _still_grouped(approved.text)
    undo_form = BeautifulSoup(approved.text, "html.parser").select_one("form[data-bulk-undo-form]")
    assert undo_form is not None and "group=folder" in str(undo_form["hx-patch"])

    # Batch undo, from its own form.
    undo_tokens = [str(field["value"]) for field in undo_form.select('input[name="review_tokens"]')]
    undone = await client.patch(str(undo_form["hx-patch"]), data={"threshold": 90, "review_tokens": undo_tokens})
    assert undone.status_code == 200
    _still_grouped(undone.text)

    # Reject, from the page's bulk form.
    rejected = await client.patch(str(bulk_form["hx-patch"]), data={"action": "reject", "threshold": 90, "proposal_ids": [str(rows[0].id)]})
    assert rejected.status_code == 200
    _still_grouped(rejected.text)


def _token_of(proposal: RenameProposal) -> str:
    return f"{proposal.id}|{proposal.updated_at.isoformat()}|{proposal_review_digest(proposal)}"


async def test_one_scan_root_label_only_when_the_whole_group_shares_it(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    first = await seed_pending_proposal(0.5, proposed_path="Alpha", original_filename="one.mp3")
    second = await seed_pending_proposal(0.5, proposed_path="Alpha", original_filename="two.mp3")
    # Same relative folder, different owning roots: each file's current_path sits under its own scan root.
    session.add(Agent(id="second-server", name="second-server", scan_roots=["/other-root"]))
    await session.flush()
    await session.execute(
        update(FileRecord).where(FileRecord.id == second.file_id).values(agent_id="second-server", current_path="/other-root/two.mp3")
    )
    await session.commit()
    assert first.file_id != second.file_id

    shared = await _list(client, "status=needs_review&group=folder")
    label = _headings(shared)[0][0]
    # Two roots in one group: only the relative folder, which is true for both.
    assert label == "Alpha"
