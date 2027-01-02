"""phaze-p0iy7: Changes Review search, sort and numbered pages, with bulk approval limited to what is shown.

Before this, the queue had Previous and Next only, and ``q``, ``sort`` and ``order`` in its links did nothing. Now the
search (a literal, case-insensitive "contains" over the old name, the new name and the destination folder) is ONE
predicate, ``proposal_queries.changes_search_clause``, used by the list, the tab counts, the bulk preview and the bulk
approve and reject writes' own WHERE. The browser half (the bar, reload and Back, keys on a searched page) is
``tests/browser/test_changes_search_sort.py``.
"""

from __future__ import annotations

import html
from typing import TYPE_CHECKING
import unicodedata
from urllib.parse import parse_qs, urlsplit
import uuid

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.shell.stage_context import combine_changes_counts
from phaze.services import proposal_queries, review
from phaze.services.proposal_queries import (
    CHANGES_SEARCH_MAX_LENGTH,
    ProposalReviewToken,
    bulk_approve_selected_with_tokens,
    changes_search_matches,
    normalize_changes_search,
    proposal_review_digest,
)
from phaze.services.review_tagwrite import TagwriteReviewPage
from tests._approved_content import approved_content_of_row


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession


_SWAP = {"HX-Request": "true", "HX-Target": "changes-workspace-list"}
_STATUSES = ("all", "needs_review", "approved", "executed", "blocked", "rejected")
_TOKEN_RE = r'<input(?=[^>]*name="review_tokens")(?=[^>]*value="([^"]+)")[^>]*>'


def _listed_ids(body: str) -> list[str]:
    """The proposal ids the list shows, in order (each row's selection checkbox)."""
    soup = BeautifulSoup(body, "html.parser")
    return [str(box["id"]).removeprefix("changes-select-") for box in soup.select("input[id^=changes-select-]")]


def _chips(body: str) -> dict[str, str]:
    soup = BeautifulSoup(body, "html.parser")
    found: dict[str, str] = {}
    for status in _STATUSES:
        chip = soup.select_one(f"#changes-tab-count-{status}")
        assert chip is not None
        found[status] = chip.get_text(strip=True)
    return found


def _token(proposal: RenameProposal) -> str:
    return f"{proposal.id}|{proposal.updated_at.isoformat()}|{proposal_review_digest(proposal)}"


async def _list(client: AsyncClient, query: str) -> str:
    response = await client.get(f"/s/rename?{query}", headers=_SWAP)
    assert response.status_code == 200
    return response.text


# The one rule ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, ""), ("", ""), ("   ", ""), ("  coachella  ", "coachella"), ("x" * 300, "x" * CHANGES_SEARCH_MAX_LENGTH), ("a\x00b", "ab")],
)
def test_the_search_is_trimmed_and_cut_at_200_characters(raw: str | None, expected: str) -> None:
    assert normalize_changes_search(raw) == expected


def test_no_search_has_no_clause_and_matches_everything_in_python() -> None:
    assert proposal_queries.changes_search_clause("  ") is None
    assert changes_search_matches("", "anything") is True
    assert changes_search_matches("x", None, "") is False


async def test_search_matches_old_name_new_name_and_folder_case_insensitively(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    old = await seed_pending_proposal(0.5, original_filename="KEYWORD old.mp3", proposed_filename="a.mp3")
    new = await seed_pending_proposal(0.5, original_filename="b.mp3", proposed_filename="new Keyword.mp3")
    folder = await seed_pending_proposal(0.5, original_filename="c.mp3", proposed_filename="c2.mp3", proposed_path="Artists/keyword/2024")
    await seed_pending_proposal(0.5, original_filename="nothing.mp3", proposed_filename="none.mp3", proposed_path="Other/Place")

    listed = _listed_ids(await _list(client, "status=needs_review&q=kEyWoRd"))

    assert sorted(listed) == sorted(str(one.id) for one in (old, new, folder))


@pytest.mark.parametrize("metachar", ["%", "_", "\\"])
async def test_like_metacharacters_are_literal(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], metachar: str
) -> None:
    holder = await seed_pending_proposal(0.5, original_filename=f"a{metachar}b.mp3", proposed_filename="plain.mp3")
    await seed_pending_proposal(0.5, original_filename="axb.mp3", proposed_filename="plain2.mp3")
    await seed_pending_proposal(0.5, original_filename="ab.mp3", proposed_filename="plain3.mp3")

    assert _listed_ids(await _list(client, "status=needs_review&" + "q=" + _quote(f"a{metachar}b"))) == [str(holder.id)]
    assert _listed_ids(await _list(client, "status=needs_review&" + "q=" + _quote(metachar))) == [str(holder.id)]


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


async def test_a_long_search_is_cut_not_refused(client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]) -> None:
    await seed_pending_proposal(0.5, original_filename="short.mp3")
    body = await _list(client, "status=needs_review&q=" + "y" * 5000)
    box = BeautifulSoup(body, "html.parser").select_one("#changes-search")
    assert box is not None
    assert box["value"] == "y" * CHANGES_SEARCH_MAX_LENGTH
    assert box["maxlength"] == str(CHANGES_SEARCH_MAX_LENGTH)
    assert _listed_ids(body) == []


# Unicode: a decomposed stored name is found by the composed letter ----------------------------------------------------


_COMPOSED = unicodedata.normalize("NFC", "Beyoncé")
_DECOMPOSED = unicodedata.normalize("NFD", "Beyoncé")


@pytest.mark.parametrize("column", ["original_filename", "proposed_filename", "proposed_path"])
async def test_a_decomposed_stored_name_is_found_in_the_list_counts_preview_and_write(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], column: str
) -> None:
    assert _COMPOSED != _DECOMPOSED
    values = {"original_filename": "plain.mp3", "proposed_filename": "Plain.mp3", "proposed_path": "Artists/Plain"}
    values[column] = {
        "original_filename": f"{_DECOMPOSED} live.mp3",
        "proposed_filename": f"{_DECOMPOSED} Live.mp3",
        "proposed_path": f"Artists/{_DECOMPOSED}",
    }[column]
    target = await seed_pending_proposal(0.99, **values)
    other = await seed_pending_proposal(0.99, original_filename="other.mp3", proposed_filename="Other.mp3", proposed_path="Artists/Other")
    query = "status=needs_review&q=" + _quote(_COMPOSED)

    body = await _list(client, query)
    assert _listed_ids(body) == [str(target.id)]
    assert _chips(body)["needs_review"] == "1"
    stats = await review.get_changes_review_stats(session, search=_COMPOSED)
    assert stats is not None and stats.needs_review == 1

    preview = (await client.post(f"/proposals/bulk/preview?{query}", data={"scope": "filtered", "threshold": 99})).json()
    assert preview["eligible_ids"] == [str(target.id)]
    forged = [*preview["review_tokens"], _token(other)]
    write = await client.patch(f"/proposals/bulk?{query}", data={"action": "approve_eligible", "threshold": 99, "review_tokens": forged})
    assert write.status_code == 200 and "1 approved" in write.text
    for one in (target, other):
        await session.refresh(one)
    assert (target.status, other.status) == (ProposalStatus.APPROVED.value, ProposalStatus.PENDING.value)


def test_the_tag_rows_python_match_uses_the_same_rule() -> None:
    assert changes_search_matches(_COMPOSED, f"{_DECOMPOSED} - Halo.mp3")
    assert changes_search_matches(_DECOMPOSED, f"{_COMPOSED} - Halo.mp3")
    assert changes_search_matches("BEYONCÉ", f"{_COMPOSED} - Halo.mp3")
    assert changes_search_matches("a_b", "x a_b y")
    assert not changes_search_matches("a_b", "x axb y")


# Sort -----------------------------------------------------------------------------------------------------------------


async def _seed_sortable(seed: Callable[..., Awaitable[RenameProposal]]) -> list[RenameProposal]:
    rows: list[RenameProposal] = []
    # 31 rows over two pages of 25: repeated confidences, names and folders, so the id tiebreaker is exercised.
    for index in range(31):
        confidence = None if index % 7 == 0 else round(0.5 + (index % 4) * 0.1, 2)
        folder = None if index % 5 == 0 else f"Folder {index % 3}"
        rows.append(await seed(confidence, original_filename=f"{'Name' if index % 2 else 'name'} {index % 6}.mp3", proposed_path=folder))
    return rows


@pytest.mark.parametrize(
    ("sort", "order"),
    [("confidence", "asc"), ("confidence", "desc"), ("name", "asc"), ("name", "desc"), ("folder", "asc"), ("folder", "desc")],
)
async def test_each_sort_is_stable_across_pages(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], sort: str, order: str
) -> None:
    rows = await _seed_sortable(seed_pending_proposal)

    def key(row: RenameProposal) -> object:
        if sort == "confidence":
            return -1.0 if row.confidence is None else row.confidence
        if sort == "name":
            return row.file.original_filename.lower()
        return row.proposed_path or ""

    expected = sorted(rows, key=lambda row: str(row.id))
    expected.sort(key=key, reverse=order == "desc")
    # Postgres' id order is the uuid's byte order, which for the textual form is the same order.
    first = _listed_ids(await _list(client, f"status=needs_review&sort={sort}&order={order}&page=1&page_size=25"))
    second = _listed_ids(await _list(client, f"status=needs_review&sort={sort}&order={order}&page=2&page_size=25"))

    assert len(first) == 25 and len(second) == 6
    assert [*first, *second] == [str(row.id) for row in _resort_ties(expected, key, order)]


def _resort_ties(rows: list[RenameProposal], key: Callable[[RenameProposal], object], order: str) -> list[RenameProposal]:
    """Within a run of equal keys the order is ascending id, whatever the direction (id is always the last key, ascending)."""
    result: list[RenameProposal] = []
    run: list[RenameProposal] = []
    for row in rows:
        if run and key(run[0]) != key(row):
            result.extend(sorted(run, key=lambda one: str(one.id)))
            run = []
        run.append(row)
    result.extend(sorted(run, key=lambda one: str(one.id)))
    return result


async def test_no_confidence_is_first_by_default_and_last_descending(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    unknown = await seed_pending_proposal(None, original_filename="unknown.mp3")
    low = await seed_pending_proposal(0.2, original_filename="low.mp3")
    high = await seed_pending_proposal(0.9, original_filename="high.mp3")

    assert _listed_ids(await _list(client, "status=needs_review")) == [str(unknown.id), str(low.id), str(high.id)]
    assert _listed_ids(await _list(client, "status=needs_review&sort=confidence&order=desc")) == [str(high.id), str(low.id), str(unknown.id)]


@pytest.mark.parametrize(
    "query",
    [
        "sort=filename&order=sideways",
        "sort=__class__&order=desc",
        "page=abc&page_size=7",
        "page=999999999999",
        "page=-3&page_size=100000",
        "status=nonsense",
        "q=%00%ff",
    ],
)
async def test_bad_view_values_take_the_default_and_never_fail(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], query: str
) -> None:
    await seed_pending_proposal(0.5, original_filename="only.mp3")
    response = await client.get(f"/s/rename?{query}", headers=_SWAP)
    assert response.status_code == 200
    sort = BeautifulSoup(response.text, "html.parser").select_one("#changes-sort option[selected]")
    assert sort is not None and sort["value"] in {"confidence", "name", "folder"}


async def test_a_page_past_the_end_is_the_last_page_and_its_links_say_so(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    for index in range(30):
        await seed_pending_proposal(0.5, original_filename=f"page-{index:02}.mp3")
    body = await _list(client, "status=needs_review&page=40&page_size=25")
    assert len(_listed_ids(body)) == 5
    current = BeautifulSoup(body, "html.parser").select_one('nav[aria-label="Changes Review pages"] [aria-current="page"]')
    assert current is not None and current.get_text(strip=True) == "2"


# Pager: numbered pages and a page-size choice; the URL is the state --------------------------------------------------


async def test_the_pager_has_numbered_pages_and_sizes_that_keep_the_whole_view(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    for index in range(60):
        await seed_pending_proposal(0.5, original_filename=f"keep-{index:02}.mp3")
    selected = (await seed_pending_proposal(0.95, original_filename="keep-selected.mp3")).id
    body = await _list(client, f"status=needs_review&q=keep&sort=name&order=desc&page=2&page_size=25&threshold=95&selected={selected}")
    pager = BeautifulSoup(body, "html.parser").select_one('nav[aria-label="Changes Review pages"]')
    assert pager is not None
    pages = [link.get_text(strip=True) for link in pager.select("a")]
    assert pages == ["« Prev", "1", "2", "3", "Next »"]
    for link in pager.select("a"):
        assert link.has_attr("data-changes-nav")
        assert link["hx-swap"] == "outerHTML" and link["hx-target"] == "#changes-workspace-list" and link["hx-push-url"] == "true"
        assert link["href"] == link["hx-get"]
        state = parse_qs(urlsplit(str(link["href"])).query)
        assert state["q"] == ["keep"] and state["sort"] == ["name"] and state["order"] == ["desc"]
        assert state["threshold"] == ["95"] and state["selected"] == [str(selected)] and state["status"] == ["needs_review"]
    sizes = BeautifulSoup(body, "html.parser").select('a[aria-label^="Show "]')
    assert [size.get_text(strip=True) for size in sizes] == ["25", "50", "100"]
    assert all(parse_qs(urlsplit(str(size["href"])).query)["page"] == ["1"] for size in sizes)


async def test_the_propose_pager_is_unchanged_buttons_swapping_inner_html(client: AsyncClient) -> None:
    from phaze.routers.shell.stage_maps import templates
    from phaze.routers.view_state import ListViewState
    from phaze.services.proposal_queries import Pagination

    markup = templates.get_template("pipeline/partials/_list_pager.html").render(
        view=ListViewState(status="pending"),
        pagination=Pagination(page=2, page_size=25, total=80),
        pager_url="/s/propose",
        pager_target="#propose-workspace-list",
        page_size_choices=(25, 50, 100),
    )
    soup = BeautifulSoup(markup, "html.parser")
    assert soup.select("a") == []
    buttons = soup.select("button[hx-get]")
    assert buttons and all(button["hx-swap"] == "innerHTML" and not button.has_attr("data-changes-nav") for button in buttons)
    assert soup.select_one('nav[aria-label="Pagination"]') is not None


# Tab counts, header, rail, tag rows -----------------------------------------------------------------------------------


async def _seed_tag_row(session: AsyncSession, filename: str) -> None:
    file_id = uuid.uuid4()
    session.add(
        FileRecord(
            agent_id="test-fileserver",
            id=file_id,
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/dest/{uuid.uuid4().hex}/{filename}",
            original_filename=filename,
            current_path=f"/dest/{filename}",
            file_type="mp3",
            file_size=5_000_000,
        )
    )
    await session.flush()
    session.add(FileMetadata(id=uuid.uuid4(), file_id=file_id, artist=filename.split(" - ", 1)[0], title=None))
    session.add(RenameProposal(id=uuid.uuid4(), file_id=file_id, proposed_filename=filename, status=ProposalStatus.EXECUTED.value))
    await session.commit()


async def test_tabs_count_matches_while_the_header_and_rail_stay_corpus_wide(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await seed_pending_proposal(0.5, original_filename="festival one.mp3")
    await seed_pending_proposal(0.5, original_filename="festival two.mp3")
    approved = await seed_pending_proposal(0.5, original_filename="festival three.mp3")
    approved.status = ProposalStatus.APPROVED.value
    approved.approved_sha256 = approved_content_of_row()
    await seed_pending_proposal(0.5, original_filename="unrelated.mp3")
    await session.commit()
    await _seed_tag_row(session, "Festival Artist - Song.mp3")
    await _seed_tag_row(session, "Other Artist - Song.mp3")

    plain = (await client.get("/s/rename?status=needs_review")).text
    searched = (await client.get("/s/rename?status=needs_review&q=festival")).text
    refresh = (await client.get("/proposals/review-counts?status=needs_review&q=festival")).text

    assert _chips(plain)["needs_review"] == "5"  # 3 pending proposals + 2 tag rows
    chips = _chips(searched)
    assert (chips["needs_review"], chips["approved"], chips["all"]) == (
        "3",
        "1",
        "5",
    )  # 2 + 1 tag row; 1; 3 + 1 tag row's own executed proposal + tag row
    assert _chips(refresh) == chips
    for body in (searched, refresh):
        assert "5 awaiting approval" in html.unescape(body)
    # The rail's pending count is never narrowed by the search.
    seed = BeautifulSoup(refresh, "html.parser").select_one("#dag-seed-reviewPending")
    assert seed is not None and str(seed["x-init"]).endswith("= 3")
    soup = BeautifulSoup(searched, "html.parser")
    tag_links = [link.get_text(strip=True) for link in soup.select('section[aria-labelledby="tag-changes-heading"] a[href$="#history"]')]
    assert tag_links == ["Festival Artist - Song.mp3 — History"]
    clear = soup.select_one("[data-changes-search-summary] a")
    assert clear is not None and clear.get_text(strip=True) == "Clear search"
    assert parse_qs(urlsplit(str(clear["href"])).query, keep_blank_values=True)["q"] == [""]


def test_combined_counts_with_a_search_keep_the_corpus_for_the_header() -> None:
    from phaze.services.review_changes import ChangesReviewStats

    matching = ChangesReviewStats(all=1, needs_review=1, approved=0, executed=0, blocked=0, rejected=0)
    corpus = ChangesReviewStats(all=9, needs_review=7, approved=2, executed=0, blocked=0, rejected=0)
    tags = TagwriteReviewPage(
        rows=[{"status": "needs_review", "filename": "match me.mp3"}, {"status": "needs_review", "filename": "no.mp3"}], partial=False
    )

    counts = combine_changes_counts(matching, tags, "needs_review", search="match", corpus_stats=corpus)

    assert counts.stats is not None and counts.stats.needs_review == 2
    assert counts.header is not None and counts.header.needs_review == 9
    assert counts.review_pending == 7
    assert counts.tag_decisions == 2
    unknown = combine_changes_counts(matching, tags, "needs_review", search="match", corpus_stats=None)
    assert unknown.header is None and unknown.review_pending is None


async def test_no_match_on_this_tab_names_the_tabs_that_have_matches(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    approved = await seed_pending_proposal(0.5, original_filename="elsewhere.mp3")
    approved.status = ProposalStatus.APPROVED.value
    approved.approved_sha256 = approved_content_of_row()
    rejected = await seed_pending_proposal(0.5, original_filename="elsewhere too.mp3")
    rejected.status = ProposalStatus.REJECTED.value
    await seed_pending_proposal(0.5, original_filename="pending.mp3")
    await session.commit()

    soup = BeautifulSoup(await _list(client, "status=needs_review&q=elsewhere"), "html.parser")
    links = soup.select("[data-changes-other-matches] a")
    assert [link.get_text(strip=True) for link in links] == ["Approved (1)", "Rejected (1)", "Clear search"]
    assert parse_qs(urlsplit(str(links[0]["href"])).query)["q"] == ["elsewhere"]
    assert "No decisions on this tab match" in soup.get_text()

    nothing = BeautifulSoup(await _list(client, "status=needs_review&q=nowhere-at-all"), "html.parser")
    assert [link.get_text(strip=True) for link in nothing.select("[data-changes-other-matches] a")] == ["Clear search"]
    assert "No other tab has a match either." in nothing.get_text()


# Bulk approval and reject are limited to what the search shows --------------------------------------------------------


async def test_with_a_search_bulk_approval_leaves_a_non_matching_eligible_row_pending(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    matching = await seed_pending_proposal(0.99, original_filename="coachella set.mp3")
    outside = await seed_pending_proposal(0.99, original_filename="glastonbury set.mp3")
    query = "status=needs_review&q=coachella"

    preview = await client.post(f"/proposals/bulk/preview?{query}", data={"scope": "filtered", "threshold": 90}, headers={"HX-Request": "true"})
    soup = BeautifulSoup(preview.text, "html.parser")
    assert [row["data-preview-proposal"] for row in soup.select("[data-preview-proposal]")] == [str(matching.id)]
    heading = soup.select_one("[data-preview-heading]")
    assert heading is not None and heading.get_text(strip=True) == "1 eligible at 90% matching “coachella”"
    # phaze-5wxqa: the question moved from the browser's prompt (hx-confirm) into phaze's own dialog, word for word.
    form = soup.select_one("dialog#changes-bulk-confirm form[hx-patch]")
    assert form is not None
    assert not form.has_attr("hx-confirm")
    question = soup.select_one("dialog#changes-bulk-confirm [data-bulk-confirm-question]")
    assert question is not None
    assert " ".join(question.get_text().split()) == "Approve only these 1 listed proposals at 90% matching “coachella”?"
    assert parse_qs(urlsplit(str(form["hx-patch"])).query)["q"] == ["coachella"]
    # The selected scope too: a selected non-matching row is not offered.
    selected = (
        await client.post(
            f"/proposals/bulk/preview?{query}", data={"scope": "selected", "threshold": 90, "review_tokens": [_token(matching), _token(outside)]}
        )
    ).json()
    assert selected["eligible_ids"] == [str(matching.id)]

    tokens = [str(field["value"]) for field in form.select('input[name="review_tokens"]')] + [_token(outside)]
    result = await client.patch(str(form["hx-patch"]), data={"action": "approve_eligible", "threshold": 90, "review_tokens": tokens})

    assert result.status_code == 200 and "1 approved" in result.text
    for one in (matching, outside):
        await session.refresh(one)
    assert matching.status == ProposalStatus.APPROVED.value
    assert outside.status == ProposalStatus.PENDING.value


@pytest.mark.parametrize("search", ["coachella", ""])
async def test_a_selected_preview_names_the_search_as_a_reason_for_exclusion(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], search: str
) -> None:
    """A selected row that does not match the search is counted as excluded, so the Excluded sentence must say why."""
    matching = await seed_pending_proposal(0.99, original_filename="coachella set.mp3")
    outside = await seed_pending_proposal(0.99, original_filename="glastonbury set.mp3")
    response = await client.post(
        f"/proposals/bulk/preview?status=needs_review&q={search}",
        data={"scope": "selected", "threshold": 90, "review_tokens": [_token(matching), _token(outside)]},
        headers={"HX-Request": "true"},
    )
    soup = BeautifulSoup(response.text, "html.parser")
    heading, excluded = soup.select_one("[data-preview-heading]"), soup.select_one("[data-preview-excluded]")
    assert heading is not None and excluded is not None
    text = " ".join(excluded.get_text().split())
    if search:
        assert heading.get_text(strip=True) == "1 eligible at 90% matching “coachella” · 1 excluded from selection"
        assert text.endswith("colliding destinations, and decisions that do not match the search “coachella”. Individual review remains available.")
    else:
        assert heading.get_text(strip=True) == "2 eligible at 90% · 0 excluded from selection"
        assert "match the search" not in text
        assert text.endswith("changed selected versions, and colliding destinations. Individual review remains available.")


async def test_with_a_search_bulk_reject_leaves_a_non_matching_row_pending(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    matching = await seed_pending_proposal(0.5, original_filename="coachella reject.mp3")
    outside = await seed_pending_proposal(0.5, original_filename="glastonbury reject.mp3")

    result = await client.patch(
        "/proposals/bulk?status=needs_review&q=coachella",
        data={"action": "reject", "proposal_ids": [str(matching.id), str(outside.id)]},
    )

    assert result.status_code == 200
    for one in (matching, outside):
        await session.refresh(one)
    assert (matching.status, outside.status) == (ProposalStatus.REJECTED.value, ProposalStatus.PENDING.value)


async def test_a_capped_searched_preview_says_how_many_match_in_all(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    for index in range(502):
        await seed_pending_proposal(0.99, original_filename=f"capped {index}.mp3", proposed_filename=f"Capped-{index}.mp3")
    await seed_pending_proposal(0.99, original_filename="not this one.mp3")

    preview = await client.post(
        "/proposals/bulk/preview?status=needs_review&q=capped", data={"scope": "filtered", "threshold": 99}, headers={"HX-Request": "true"}
    )

    soup = BeautifulSoup(preview.text, "html.parser")
    assert "More than 500 eligible proposals match “capped”" in soup.get_text()
    total = soup.select_one("[data-preview-matching-total]")
    assert total is not None and total.get_text(strip=True).startswith("502 pending proposals at or above 99% match “capped” in all")


async def test_undo_of_a_batch_restores_every_row_whatever_the_search_now_is(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    rows = [
        await seed_pending_proposal(0.99, original_filename=f"undo coachella {index}.mp3", proposed_filename=f"Undo {index}.mp3")
        for index in range(2)
    ]
    approved = await client.patch(
        "/proposals/bulk?status=needs_review&q=coachella",
        data={"action": "approve_eligible", "threshold": 90, "review_tokens": [_token(one) for one in rows]},
    )
    undo_form = BeautifulSoup(approved.text, "html.parser").select_one("form[data-bulk-undo-form]")
    assert undo_form is not None
    undo_tokens = [str(field["value"]) for field in undo_form.select('input[name="review_tokens"]')]
    assert len(undo_tokens) == 2

    # The operator has since searched for something else, which neither row matches.
    undone = await client.patch("/proposals/bulk/undo?status=needs_review&q=glastonbury", data={"threshold": 90, "review_tokens": undo_tokens})

    assert undone.status_code == 200 and "2 reverted, 0 skipped" in undone.text
    for one in rows:
        await session.refresh(one)
    assert [one.status for one in rows] == [ProposalStatus.PENDING.value] * 2


async def test_an_edited_row_that_no_longer_matches_stays_and_the_counts_drop_it(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    row = await seed_pending_proposal(0.5, original_filename="old.mp3", proposed_filename="Coachella Set.mp3")
    await seed_pending_proposal(0.5, original_filename="other coachella.mp3")
    query = "status=needs_review&q=coachella"
    assert _chips(await _list(client, query))["needs_review"] == "2"

    edited = await client.patch(
        f"/proposals/{row.id}/edit",
        data={"proposed_filename": "Glastonbury Set.mp3", "proposed_path": "", "expected_updated_at": row.updated_at.isoformat()},
        headers={"HX-Request": "true", "HX-Target": f"rename-row-{row.id}"},
    )

    # The edit answers with the row itself, in place: it does not leave the page under the operator's focus.
    assert edited.status_code == 200
    assert f'id="rename-row-{row.id}"' in edited.text and "Glastonbury Set.mp3" in edited.text
    counts = (await client.get(f"/proposals/review-counts?{query}")).text
    assert _chips(counts)["needs_review"] == "1"
    # The next list load leaves it out.
    listed = _listed_ids(await _list(client, query))
    assert len(listed) == 1 and str(row.id) not in listed


# The write's own WHERE refuses a row that stopped matching after the preview: two sessions ------------------------------


_AGENT = "p0iy7-search-agent"


@pytest.fixture
async def committed(async_engine: AsyncEngine) -> AsyncGenerator[async_sessionmaker[AsyncSession]]:
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        async with async_engine.begin() as cleanup:
            file_ids = select(FileRecord.id).where(FileRecord.agent_id == _AGENT)
            await cleanup.execute(delete(RenameProposal).where(RenameProposal.file_id.in_(file_ids)))
            await cleanup.execute(delete(FileRecord).where(FileRecord.agent_id == _AGENT))
            await cleanup.execute(delete(Agent).where(Agent.id == _AGENT))


async def _seed_committed(factory: async_sessionmaker[AsyncSession], name: str) -> uuid.UUID:
    async with factory() as setup:
        if await setup.get(Agent, _AGENT) is None:
            setup.add(Agent(id=_AGENT, name=_AGENT, scan_roots=["/test"]))
            await setup.flush()
        file = FileRecord(
            id=uuid.uuid4(),
            agent_id=_AGENT,
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/test/{uuid.uuid4().hex}/{name}",
            original_filename=name,
            current_path=f"/test/{name}",
            file_type="mp3",
            file_size=1024,
        )
        setup.add(file)
        await setup.flush()
        proposal = RenameProposal(
            id=uuid.uuid4(), file_id=file.id, proposed_filename=f"New {name}", confidence=0.99, status=ProposalStatus.PENDING.value
        )
        setup.add(proposal)
        await setup.commit()
        return proposal.id


@pytest.mark.parametrize("keep_updated_at", [False, True])
async def test_a_row_edited_by_another_session_after_the_read_is_refused_by_the_write(
    committed: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch, keep_updated_at: bool
) -> None:
    """The edit lands between the approve's eligibility read and its UPDATE, in another session.

    With ``keep_updated_at`` the edit writes back the row's own ``updated_at``, so the token's version still matches at
    the write and only the search predicate in the UPDATE's WHERE can refuse the row.
    """
    target = await _seed_committed(committed, "coachella edited.mp3")
    keeper = await _seed_committed(committed, "coachella kept.mp3")
    async with committed() as reader:
        rows = (await reader.execute(select(RenameProposal).where(RenameProposal.id.in_([target, keeper])))).scalars().all()
        for one in rows:
            await reader.refresh(one, ["file"])
        tokens = [ProposalReviewToken(one.id, one.updated_at, proposal_review_digest(one)) for one in rows]

    real_collisions = proposal_queries.get_review_collision_ids

    async def edit_then_collisions(session: AsyncSession) -> set[str]:
        async with committed() as other:
            current = (await other.execute(select(RenameProposal.updated_at).where(RenameProposal.id == target))).scalar_one()
            values: dict[str, object] = {"proposed_filename": "Glastonbury Renamed.mp3"}
            if keep_updated_at:
                values["updated_at"] = current
            await other.execute(update(RenameProposal).where(RenameProposal.id == target).values(**values))
            await other.execute(
                update(FileRecord)
                .where(FileRecord.id == select(RenameProposal.file_id).where(RenameProposal.id == target).scalar_subquery())
                .values(original_filename="glastonbury.mp3")
            )
            await other.commit()
        return await real_collisions(session)

    monkeypatch.setattr(proposal_queries, "get_review_collision_ids", edit_then_collisions)

    # phaze-qo9bp: the approval now locks its rows first, so another session's edit waits for it and this window cannot open (that
    # is what test_content_change_refusal pins). This test holds the LAST line of defence -- the UPDATE's own version and search
    # predicates -- so the lock is switched off here to reach a write that a concurrent edit got in front of.
    async def _no_lock(_session: AsyncSession, _proposal_ids: object) -> None:
        return None

    monkeypatch.setattr(proposal_queries, "lock_proposals", _no_lock)
    async with committed() as writer:
        applied = await bulk_approve_selected_with_tokens(writer, tokens, threshold=0.9, search="coachella")

    assert [token.proposal_id for token in applied] == [keeper]
    async with committed() as observer:
        statuses = dict(
            (await observer.execute(select(RenameProposal.id, RenameProposal.status).where(RenameProposal.id.in_([target, keeper])))).tuples().all()
        )
    assert statuses == {target: ProposalStatus.PENDING.value, keeper: ProposalStatus.APPROVED.value}
