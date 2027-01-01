"""phaze-p0iy7: Changes Review search, sort and numbered pages in a real browser, at 390 px and 1440 px.

The URL is the state: a search, a sort, a page and a page size are all in it, so a reload and Back restore the same
view. The keys (j/k/a/s/z), focus and the one-step undo keep working on a searched, sorted page 2. The bulk panel says
which search it is limited to. The server half is ``tests/review/capabilities/changes/test_search_sort.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.browser.helpers import open_bulk_panel, open_shell, swap_settles


if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from playwright.async_api import Page

    from tests.browser.seed import Seeder


pytestmark = pytest.mark.browser


async def _rows(page: Any) -> list[str]:
    return await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.id)")


def _state(page: Any) -> dict[str, list[str]]:
    return parse_qs(urlsplit(page.url).query)


async def _seed_queue(seed: Seeder) -> None:
    for index in range(30):
        await seed.proposal(filename=f"coachella-{index:02}.mp3", confidence=0.5 + index / 100)
    for index in range(4):
        await seed.proposal(filename=f"other-{index}.mp3", confidence=0.5)


async def _no_page_scroll(page: Any) -> None:
    overflow = await page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0, f"the page scrolls sideways by {overflow}px"


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
async def test_search_sort_page_and_size_live_in_the_url_and_come_back_on_reload_and_back(
    page_at: Callable[..., AbstractAsyncContextManager[Page]], seed: Seeder, viewport: str
) -> None:
    await _seed_queue(seed)
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=needs_review")
        await _no_page_scroll(page)
        if viewport == "phone":  # phaze-5wxqa: on a phone the search sits behind one button, open once a search is active
            tools = page.get_by_role("button", name="Search, sort and bulk", exact=True)
            assert await tools.get_attribute("aria-expanded") == "false"
            await tools.click()

        await page.locator("#changes-search").fill("coachella")
        async with swap_settles(page):
            await page.locator("#changes-search").press("Enter")
        assert _state(page)["q"] == ["coachella"]
        assert len(await _rows(page)) == 25
        assert await page.locator("[data-review-row][data-review-file^=other]").count() == 0
        assert "matching" in (await page.locator("[data-changes-search-summary]").inner_text())

        async with swap_settles(page):
            await page.locator("#changes-sort").select_option("name")
        async with swap_settles(page):
            await page.locator("#changes-order").select_option("desc")
        state = _state(page)
        assert (state["sort"], state["order"], state["q"]) == (["name"], ["desc"], ["coachella"])
        first_page = await _rows(page)
        names = await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.dataset.reviewFile)")
        assert names == sorted(names, key=str.lower, reverse=True)

        async with swap_settles(page):
            await page.locator('nav[aria-label="Changes Review pages"] a[aria-label="Page 2"]').click()
        assert _state(page)["page"] == ["2"]
        second_page = await _rows(page)
        assert len(second_page) == 5 and not set(second_page) & set(first_page)
        await _no_page_scroll(page)

        async with swap_settles(page):
            await page.locator('a[aria-label="Show 50 per page"]').click()
        state = _state(page)
        assert (state["page_size"], state["page"]) == (["50"], ["1"])
        assert len(await _rows(page)) == 30

        await page.go_back()
        await page.wait_for_function("() => new URLSearchParams(location.search).get('page') === '2'")
        await page.locator("[data-review-row]").first.wait_for()
        assert await _rows(page) == second_page
        assert await page.locator("#changes-search").input_value() == "coachella"
        assert await page.locator("#changes-sort").input_value() == "name"

        await page.reload(wait_until="domcontentloaded")
        await page.locator("[data-review-row]").first.wait_for()
        assert await _rows(page) == second_page
        assert await page.locator("#changes-order").input_value() == "desc"

        async with swap_settles(page):
            await page.locator("[data-changes-search-summary] a", has_text="Clear search").click()
        assert _state(page).get("q", [""]) == [""]
        assert await page.locator("#changes-search").input_value() == ""


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
async def test_keys_focus_and_undo_work_on_a_searched_sorted_page_two(
    page_at: Callable[..., AbstractAsyncContextManager[Page]], seed: Seeder, viewport: str
) -> None:
    await _seed_queue(seed)
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=needs_review&q=coachella&sort=name&order=desc&page=2&page_size=25")
        rows = await _rows(page)
        assert len(rows) == 5
        await page.locator(f"#{rows[0]}").focus()
        await page.keyboard.press("j")
        await page.wait_for_function("id => document.activeElement.id === id", arg=rows[1])
        await page.keyboard.press("k")
        await page.wait_for_function("id => document.activeElement.id === id", arg=rows[0])
        name = await page.locator(f"#{rows[0]}").get_attribute("data-review-file")

        async with swap_settles(page):
            await page.keyboard.press("a")
        # The decision stays in place, and focus moves to the next row of this page.
        await page.wait_for_function("id => document.activeElement.id === id", arg=rows[1])
        assert await page.locator(f"#{rows[0]} [data-review-action=undo]").is_visible()
        assert await _rows(page) == rows

        async with swap_settles(page):
            await page.keyboard.press("z")
        await page.locator("[data-undo-status]").filter(has_text=f"Undid approval of {name}").wait_for(state="visible")
        assert await page.locator(f"#{rows[0]} [data-review-action=approve]").is_visible()

        async with swap_settles(page):
            await page.keyboard.press("s")
        assert await page.locator(f"#{rows[1]} [data-review-action=undo]").is_visible()
        state = _state(page)
        assert (state["q"], state["sort"], state["page"]) == (["coachella"], ["name"], ["2"])


async def test_the_bulk_panel_says_which_search_it_is_limited_to(page: Any, seed: Seeder) -> None:
    for index in range(3):
        await seed.proposal(filename=f"coachella-bulk-{index}.mp3", confidence=0.99)
    other = await seed.proposal(filename="other-bulk.mp3", confidence=0.99)
    await open_shell(page, "/s/rename?status=needs_review&q=coachella")

    await open_bulk_panel(page)
    heading = page.locator("#changes-approval-preview [data-preview-heading]")
    await heading.wait_for()
    assert (await heading.inner_text()).strip() == "3 eligible at 90% matching “coachella”"
    listed = await page.locator("#changes-approval-preview [data-preview-proposal]").evaluate_all("els => els.map(el => el.dataset.previewProposal)")
    assert len(listed) == 3 and str(other.id) not in listed
    question = page.locator("#changes-approval-preview [data-bulk-confirm-question]")
    assert (await question.text_content() or "").strip() == "Approve only these 3 listed proposals at 90% matching “coachella”?"
