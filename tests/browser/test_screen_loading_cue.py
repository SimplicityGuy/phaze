"""phaze-1yx8q (R2 F19): moving between screens shows that a screen is loading.

The cue is a bar at the top plus one status message for screen readers. It appears only for a load the
operator started (a rail move, a sort, a pager, a filter) that takes longer than a moment, says the
screen's name once, and is gone again when the load ends: answered, failed, aborted by a second click, or
timed out. The 5 s polls never show it.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from tests.browser.helpers import open_shell, settled


if TYPE_CHECKING:
    from tests.browser.seed import Seeder

pytestmark = pytest.mark.browser

_CUE = "#screen-loading"
_STATUS = "#screen-loading-status"

_RECORD_STATUS_TEXT = """() => {
    window.__cueTexts = [];
    new MutationObserver(() => {
        const t = document.getElementById('screen-loading-status').textContent;
        if (t) window.__cueTexts.push(t);
    }).observe(document.getElementById('screen-loading-status'), {childList: true, characterData: true, subtree: true});
}"""


async def _delay(page: Any, pattern: str, seconds: float, *, status: int | None = None) -> None:
    async def handler(route: Any) -> None:
        await asyncio.sleep(seconds)
        if status is None:
            await route.continue_()
        else:
            await route.fulfill(status=status, body="Synthetic failure")

    await page.route(pattern, handler)


async def _visible(page: Any) -> bool:
    return await page.locator(_CUE).is_visible()


async def test_a_slow_screen_shows_a_cue_read_out_once_and_it_goes_away_on_success(page: Any, seed: Seeder) -> None:
    await seed.file(filename="one.mp3")
    await open_shell(page, "/s/summary")
    await page.evaluate(_RECORD_STATUS_TEXT)
    await _delay(page, "**/s/files", 1.2)
    await page.locator("[data-rail-stage='files']").click()
    await page.locator(_CUE).wait_for(state="visible", timeout=3_000)
    assert await page.locator(_CUE).get_attribute("aria-hidden") == "true"  # the bar is decoration; the status speaks
    assert (await page.locator(_STATUS).inner_text()) == "Loading Files\u2026"
    assert await page.locator(_STATUS).get_attribute("role") == "status"
    await page.locator("[data-document-title]").first.wait_for(state="attached")
    await page.locator(_CUE).wait_for(state="hidden", timeout=5_000)
    await settled(page)
    assert (await page.locator(_STATUS).inner_text()) == ""
    assert await page.evaluate("() => window.__cueTexts") == ["Loading Files\u2026"]  # said once


async def test_a_fast_screen_shows_and_says_nothing(page: Any, seed: Seeder) -> None:
    await seed.file(filename="one.mp3")
    await open_shell(page, "/s/summary")
    await page.evaluate(_RECORD_STATUS_TEXT)
    await page.evaluate(
        "() => { window.__cueSeen = false; new MutationObserver(() => { if (!document.getElementById('screen-loading').hidden) window.__cueSeen = true; }).observe(document.getElementById('screen-loading'), {attributes: true}); }"
    )
    await page.locator("[data-rail-stage='files']").click()
    await page.wait_for_selector("#files-table-view")
    await settled(page)
    assert await page.evaluate("() => window.__cueTexts") == []
    assert await page.evaluate("() => window.__cueSeen") is False


async def test_the_cue_goes_away_when_the_load_fails(page: Any) -> None:
    await open_shell(page, "/s/summary")
    await _delay(page, "**/s/files", 0.6, status=500)
    await page.locator("[data-rail-stage='files']").click()
    await page.locator(_CUE).wait_for(state="visible", timeout=3_000)
    await page.locator(_CUE).wait_for(state="hidden", timeout=5_000)
    assert (await page.locator(_STATUS).inner_text()) == ""


async def test_the_cue_goes_away_when_the_network_fails(page: Any) -> None:
    await open_shell(page, "/s/summary")

    async def handler(route: Any) -> None:
        await asyncio.sleep(0.6)
        await route.abort()

    await page.route("**/s/files", handler)
    await page.locator("[data-rail-stage='files']").click()
    await page.locator(_CUE).wait_for(state="visible", timeout=3_000)
    await page.locator(_CUE).wait_for(state="hidden", timeout=5_000)


async def test_a_newer_request_aborts_the_older_one_and_the_cue_ends_with_the_last_load(page: Any, seed: Seeder) -> None:
    """The name box replaces its own in-flight request (hx-sync): the aborted one must not leave the cue up."""
    await seed.file(filename="abc.mp3")
    await open_shell(page, "/s/files")
    await _delay(page, "**/s/files?*name=*", 1.0)
    box = page.get_by_label("Search by file name")
    await box.press_sequentially("a", delay=10)
    await page.locator(_CUE).wait_for(state="visible", timeout=3_000)
    await box.press_sequentially("b", delay=10)  # after the debounce: a second request replaces the first, which is aborted
    await asyncio.sleep(0.2)
    await page.locator(_CUE).wait_for(state="hidden", timeout=8_000)
    await settled(page)
    assert (await page.locator(_STATUS).inner_text()) == ""
    assert await box.input_value() == "ab"


async def test_the_cue_goes_away_after_a_timeout(page: Any) -> None:
    await open_shell(page, "/s/summary")
    await page.evaluate("() => { htmx.config.timeout = 700; }")
    await _delay(page, "**/s/files", 2.0)
    await page.locator("[data-rail-stage='files']").click()
    await page.locator(_CUE).wait_for(state="visible", timeout=3_000)
    await page.locator(_CUE).wait_for(state="hidden", timeout=5_000)
    assert (await page.locator(_STATUS).inner_text()) == ""


async def test_a_poll_or_a_script_request_never_shows_the_cue(page: Any) -> None:
    await open_shell(page, "/s/summary")
    await _delay(page, "**/pipeline/stats*", 1.2)
    await page.evaluate("() => htmx.ajax('GET', '/pipeline/stats', {target: '#stage-workspace', swap: 'none'})")
    await asyncio.sleep(0.9)
    assert not await _visible(page)
    assert (await page.locator(_STATUS).inner_text()) == ""


async def test_a_sort_or_pager_names_the_screen_it_is_on(page: Any, seed: Seeder) -> None:
    for i in range(12):
        await seed.file(filename=f"many-{i:02d}.mp3")
    await open_shell(page, "/s/files?page_size=10")
    await _delay(page, "**/s/files?*", 1.0)
    await page.get_by_role("button", name="Next").click()
    await page.locator(_CUE).wait_for(state="visible", timeout=3_000)
    assert (await page.locator(_STATUS).inner_text()) == "Loading Files\u2026"
    await page.locator(_CUE).wait_for(state="hidden", timeout=5_000)


async def test_reduced_motion_stops_the_animation(page: Any) -> None:
    await page.emulate_media(reduced_motion="reduce")
    await open_shell(page, "/s/summary")
    name = await page.evaluate("() => getComputedStyle(document.querySelector('.screen-loading-bar')).animationName")
    assert name == "none"
    await page.emulate_media(reduced_motion="no-preference")
    name = await page.evaluate("() => getComputedStyle(document.querySelector('.screen-loading-bar')).animationName")
    assert name == "screen-loading-slide"


async def test_the_cue_ends_when_the_network_fails_after_the_sending_element_left_the_page(page: Any, seed: Seeder) -> None:
    """htmx fires its end events on the sender. A sender swapped out mid-request never reaches the body, so the xhr's loadend ends the cue."""
    await seed.file(filename="one.mp3")
    await open_shell(page, "/s/summary")

    async def fail_late(route: Any) -> None:
        await asyncio.sleep(1.2)
        await route.abort("connectionreset")

    await page.route("**/s/files", fail_late)
    await page.locator("[data-rail-stage='files']").click()
    await page.locator(_CUE).wait_for(state="visible", timeout=3_000)
    # The sender leaves the page while the request is out (as a swap of the rail or the workspace would do).
    await page.evaluate("document.querySelector(\"[data-rail-stage='files']\").remove()")
    await page.locator(_CUE).wait_for(state="hidden", timeout=5_000)
    assert (await page.locator(_STATUS).inner_text()) == ""
