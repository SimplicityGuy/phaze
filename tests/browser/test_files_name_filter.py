"""phaze-1yx8q (R2 F18): find a file by part of its name, as the operator does it in Chromium.

Synthetic names only. What a browser adds over the server tests: the box keeps focus and its caret while the
table swaps, a slow older answer cannot replace a newer one, and the address bar and Back keep the text.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.browser.helpers import open_shell, settled


if TYPE_CHECKING:
    from tests.browser.seed import Seeder

pytestmark = pytest.mark.browser

_ROWS = "tr[data-record-row] .fm-name span.block:first-child"


async def _seed(seed: Seeder, needles: int = 14, hay: int = 6) -> None:
    for i in range(needles):
        await seed.file(filename=f"needle-{i:02d}.mp3")
    for i in range(hay):
        await seed.file(filename=f"haystack-{i:02d}.mp3")


async def _names(page: Any) -> list[str]:
    return [t.strip() for t in await page.locator(_ROWS).all_inner_texts()]


def _query(page: Any) -> dict[str, list[str]]:
    return parse_qs(urlsplit(page.url).query)


async def _wait_names(page: Any, predicate: Any, what: str) -> list[str]:
    for _ in range(100):
        names = await _names(page)
        if predicate(names):
            return names
        await asyncio.sleep(0.1)
    raise AssertionError(f"{what}: last rows were {await _names(page)}")


async def test_filter_by_part_of_a_name_with_paging_and_the_address_bar(page: Any, seed: Seeder) -> None:
    await _seed(seed)
    await open_shell(page, "/s/files?page_size=10")
    box = page.get_by_label("Search by file name")
    await box.press_sequentially("NEEDLE", delay=40)
    names = await _wait_names(page, lambda n: n and all(x.startswith("needle-") for x in n), "filtered rows")
    assert len(names) == 10
    await settled(page)
    assert _query(page)["name"] == ["NEEDLE"]
    assert "page" not in _query(page)
    assert await box.input_value() == "NEEDLE"

    await page.get_by_role("button", name="Next").click()
    await _wait_names(page, lambda n: len(n) == 4, "page 2")
    await settled(page)
    assert _query(page)["page"] == ["2"]
    assert _query(page)["name"] == ["NEEDLE"]

    # A different search goes back to page 1, never a page the new result may not have.
    await box.fill("needle-0")
    await _wait_names(page, lambda n: len(n) == 10 and n[0].startswith("needle-0"), "new search")
    await settled(page)
    assert "page" not in _query(page)
    assert _query(page)["name"] == ["needle-0"]

    # A refinement replaces the entry it was typed on (here page 2), so Back restores the text AND the
    # results of the address before it, then the list that was open before the search began.
    await page.go_back()
    await _wait_names(page, lambda n: len(n) == 10 and n[0].startswith("needle-"), "back to page 1")
    assert await page.get_by_label("Search by file name").input_value() == "NEEDLE"
    assert "page" not in _query(page)
    await page.go_back()
    await _wait_names(page, lambda n: any(x.startswith("haystack") for x in n), "back to everything")
    assert await page.get_by_label("Search by file name").input_value() == ""


async def test_percent_and_underscore_are_plain_text_in_the_box(page: Any, seed: Seeder) -> None:
    await seed.file(filename="100%_live.mp3")
    await seed.file(filename="100xAlive.mp3")
    await open_shell(page, "/s/files")
    await page.get_by_label("Search by file name").fill("%_")
    assert await _wait_names(page, lambda n: n == ["100%_live.mp3"], "literal percent and underscore") == ["100%_live.mp3"]


async def test_typing_keeps_focus_and_the_caret_through_the_swap(page: Any, seed: Seeder) -> None:
    await _seed(seed)
    await open_shell(page, "/s/files")
    box = page.get_by_label("Search by file name")
    await box.click()
    await box.press_sequentially("needl", delay=30)
    await _wait_names(page, lambda n: n and all(x.startswith("needle-") for x in n), "first answer")
    await settled(page)
    # Focus is still in the (new) box and the caret still at the end.
    state = await page.evaluate(
        "() => ({id: document.activeElement.id, start: document.activeElement.selectionStart, value: document.activeElement.value})"
    )
    assert state == {"id": "files-name-filter", "start": 5, "value": "needl"}
    # Move the caret into the middle, type there: the caret stays where the operator put it after the swap.
    await page.keyboard.press("Home")
    await page.keyboard.press("ArrowRight")
    await page.keyboard.press("ArrowRight")
    await page.keyboard.type("X", delay=10)
    await _wait_names(page, lambda n: n == [], "no match for neXedl")
    await settled(page)
    state = await page.evaluate(
        "() => ({id: document.activeElement.id, start: document.activeElement.selectionStart, value: document.activeElement.value})"
    )
    assert state == {"id": "files-name-filter", "start": 3, "value": "neXedl"}


async def test_a_slow_older_answer_never_replaces_a_newer_one(page: Any, seed: Seeder) -> None:
    await _seed(seed)
    await open_shell(page, "/s/files")
    first = asyncio.Event()

    async def handler(route: Any) -> None:
        if parse_qs(urlsplit(route.request.url).query).get("name") == ["hay"]:
            first.set()
            await asyncio.sleep(1.5)
        await route.continue_()

    await page.route("**/s/files?*", handler)
    box = page.get_by_label("Search by file name")
    await box.press_sequentially("hay", delay=20)
    await asyncio.wait_for(first.wait(), 5)
    await box.press_sequentially("x", delay=20)  # the operator keeps typing while "hay" is in flight
    await asyncio.sleep(2.5)
    await settled(page)
    assert await box.input_value() == "hayx"
    assert await _names(page) == []
    assert _query(page)["name"] == ["hayx"]


async def test_an_empty_result_says_what_was_searched_and_clear_brings_the_files_back(page: Any, seed: Seeder) -> None:
    await _seed(seed, needles=3, hay=0)
    await open_shell(page, "/s/files")
    await page.get_by_label("Search by file name").fill("zzz")
    await page.get_by_text("No files match").wait_for()
    assert "zzz" in await page.locator("#files-table-view").inner_text()
    await page.locator("#files-name-clear").click()
    await _wait_names(page, lambda n: len(n) == 3, "everything again")
    await settled(page)
    assert await page.get_by_label("Search by file name").input_value() == ""
    assert "name" not in _query(page)


async def test_the_old_name_is_shown_when_only_it_matches(page: Any, seed: Seeder) -> None:
    record = await seed.file(filename="old_demo_take.mp3")
    record.current_path = record.current_path.rsplit("/", 1)[0] + "/New Title.mp3"
    await seed.session.commit()
    await open_shell(page, "/s/files")
    await page.get_by_label("Search by file name").fill("demo")
    await page.locator("[data-matched-old-name]").wait_for()
    row = page.locator("tr[data-record-row]")
    assert "New Title.mp3" in await row.inner_text()
    assert "was old_demo_take.mp3" in await row.inner_text()


@pytest.mark.parametrize("width", [390, 1440])
async def test_the_search_box_is_reachable_and_the_first_rows_stay_in_view_on_a_phone(page: Any, seed: Seeder, width: int) -> None:
    await _seed(seed)
    await page.set_viewport_size({"width": width, "height": 800})
    await open_shell(page, "/s/files")
    box = page.get_by_label("Search by file name")
    assert await box.is_visible()
    top = await page.evaluate("() => document.querySelector('tr[data-record-row]').getBoundingClientRect().top")
    if width == 390:
        # Measured 628 px before phaze-1yx8q (the controls took the first screen), 515 px after.
        assert top < 560, f"the first file starts at {top}px of an 800px screen: the controls take the first screen"
    assert await page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth")


async def test_a_space_typed_before_a_pause_survives_the_answer(page: Any, seed: Seeder) -> None:
    """The answer must not replace the box with the trimmed text: 'foo ' then 'bar' is 'foo bar', not 'foobar'."""
    await seed.file(filename="foo bar.mp3")
    await seed.file(filename="foobar.mp3")
    await open_shell(page, "/s/files")
    box = page.get_by_label("Search by file name")
    await box.press_sequentially("foo ", delay=20)
    await _wait_names(page, lambda n: len(n) == 2, "both match 'foo'")
    await settled(page)
    assert await box.input_value() == "foo "  # the raw text, not the trimmed one
    await box.press_sequentially("bar", delay=20)
    assert await _wait_names(page, lambda n: n == ["foo bar.mp3"], "the phrase with its space") == ["foo bar.mp3"]
    await settled(page)
    assert await box.input_value() == "foo bar"


async def test_typing_with_pauses_leaves_one_history_entry_and_back_returns_to_the_list(page: Any, seed: Seeder) -> None:
    await _seed(seed, needles=4, hay=2)
    await open_shell(page, "/s/files")
    start = page.url
    box = page.get_by_label("Search by file name")
    for ch in "need":
        await box.press_sequentially(ch, delay=10)
        await asyncio.sleep(0.6)  # past the debounce: each pause sends a search
        await settled(page)
    assert _query(page)["name"] == ["need"]
    await _wait_names(page, lambda n: n and all(x.startswith("needle-") for x in n), "filtered")
    await page.go_back()
    await _wait_names(page, lambda n: any(x.startswith("haystack") for x in n), "the list before the search")
    assert page.url == start
    assert await page.get_by_label("Search by file name").input_value() == ""


async def test_an_input_method_sends_nothing_while_composing(page: Any, seed: Seeder) -> None:
    await seed.file(filename="\u306b\u307b\u3093.mp3")
    await seed.file(filename="other.mp3")
    await open_shell(page, "/s/files")
    sent: list[str] = []
    page.on("request", lambda r: sent.append(r.url) if "name=" in r.url else None)
    cdp = await page.context.new_cdp_session(page)
    box = page.get_by_label("Search by file name")
    await box.click()
    await cdp.send("Input.imeSetComposition", {"text": "\u306b", "selectionStart": 1, "selectionEnd": 1})
    await asyncio.sleep(0.7)
    await cdp.send("Input.imeSetComposition", {"text": "\u306b\u307b", "selectionStart": 2, "selectionEnd": 2})
    await asyncio.sleep(0.7)
    assert sent == [], f"sent while composing: {sent}"
    await cdp.send("Input.insertText", {"text": "\u306b\u307b\u3093"})  # commit
    await _wait_names(page, lambda n: n == ["\u306b\u307b\u3093.mp3"], "the committed text")
    assert len(sent) == 1
