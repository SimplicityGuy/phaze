"""phaze-mhys1: Z undoes the last decision made on the page, wherever focus is, and says what it undid."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.browser.helpers import open_shell, swap_settles


pytestmark = pytest.mark.browser

STATUS = "[data-undo-status]"


async def rows(page: Any) -> list[str]:
    return await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.id)")


async def says(page: Any, text: str) -> None:
    await page.locator(STATUS).filter(has_text=text).wait_for(state="visible")


async def blur(page: Any) -> None:
    await page.evaluate("document.activeElement && document.activeElement.blur()")


def track_patches(page: Any) -> list[str]:
    seen: list[str] = []
    page.on("request", lambda request: seen.append(urlsplit(request.url).path) if request.method == "PATCH" else None)
    return seen


@pytest.mark.parametrize(("action", "word"), [("approve", "approval"), ("reject", "rejection")])
async def test_z_reverses_a_mouse_decision_wherever_focus_is_and_names_it(page: Any, seed: Any, action: str, word: str) -> None:
    await seed.proposal(filename="first.mp3")
    await seed.proposal(filename="second.mp3")
    await open_shell(page, "/s/rename?status=all")
    first, second = await rows(page)
    name = await page.locator(f"#{first}").get_attribute("data-review-file")
    async with swap_settles(page):
        await page.locator(f"#{first} [data-review-action={action}]").click()
    await blur(page)
    async with swap_settles(page):
        await page.keyboard.press("z")
    await says(page, f"Undid {word} of {name}")
    assert await page.locator(f"#{first} [data-review-action=approve]").is_visible()
    assert await page.locator(f"#{second} [data-review-action=approve]").is_visible()
    live = page.locator(STATUS)
    assert await live.get_attribute("role") == "status"
    assert await live.get_attribute("aria-live") == "polite"


async def test_a_second_z_touches_no_other_row_and_says_so_on_screen(page: Any, seed: Any) -> None:
    for index in range(3):
        await seed.proposal(filename=f"song-{index}.mp3")
    await open_shell(page, "/s/rename?status=all")
    first, second, third = await rows(page)
    for row in (first, second):
        async with swap_settles(page):
            await page.locator(f"#{row} [data-review-action=approve]").click()
    patches = track_patches(page)
    async with swap_settles(page):
        await page.keyboard.press("z")
    await says(page, "Undid approval of")
    assert await page.locator(f"#{second} [data-review-action=approve]").is_visible()
    await page.keyboard.press("z")
    await says(page, "Nothing to undo")
    assert len(patches) == 1
    assert await page.locator(f"#{first} [data-review-action=undo]").is_visible()
    assert await page.locator(f"#{third} [data-review-action=approve]").is_visible()


async def test_the_same_message_twice_is_announced_twice(page: Any, seed: Any) -> None:
    await seed.proposal(filename="only.mp3")
    await open_shell(page, "/s/rename?status=all")
    await page.evaluate(
        """() => { window.__said = []; const el = document.querySelector('[data-undo-status]');
        new MutationObserver(() => window.__said.push(el.textContent)).observe(el, { childList: true, characterData: true, subtree: true }); }"""
    )
    await page.keyboard.press("z")
    await says(page, "Nothing to undo")
    await page.keyboard.press("z")
    await page.wait_for_function("window.__said.filter(text => text === 'Nothing to undo').length === 2")


async def test_z_while_a_decision_is_still_saving_does_not_undo_the_previous_one(page: Any, seed: Any) -> None:
    for index in range(2):
        await seed.proposal(filename=f"song-{index}.mp3")
    await open_shell(page, "/s/rename?status=all")
    first, second = await rows(page)
    async with swap_settles(page):
        await page.locator(f"#{first} [data-review-action=approve]").click()
    release = asyncio.Event()

    async def slow(route: Any) -> None:
        await release.wait()
        await route.continue_()

    await page.route(f"**/proposals/{second.removeprefix('rename-row-')}/approve*", slow)
    patches = track_patches(page)
    # Armed BEFORE the click: the held request is issued by it, so arming afterwards would wait for a settle that already counts as past.
    async with swap_settles(page):
        await page.locator(f"#{second} [data-review-action=approve]").click()
        await page.keyboard.press("z")
        await says(page, "Still saving, try again")
        assert not any(path.endswith("/undo") for path in patches)
        release.set()
    await page.keyboard.press("z")
    await says(page, "Undid approval of")
    assert await page.locator(f"#{second} [data-review-action=approve]").is_visible()
    assert await page.locator(f"#{first} [data-review-action=undo]").is_visible()


async def test_the_operators_own_undo_button_clears_the_last_decision(page: Any, seed: Any) -> None:
    await seed.proposal(filename="only.mp3")
    await open_shell(page, "/s/rename?status=all")
    (row,) = await rows(page)
    async with swap_settles(page):
        await page.locator(f"#{row} [data-review-action=approve]").click()
    async with swap_settles(page):
        await page.locator(f"#{row} [data-review-action=undo]").click()
    patches = track_patches(page)
    await page.keyboard.press("z")
    await says(page, "Nothing to undo")
    assert patches == []


async def test_a_failed_decision_leaves_the_last_one_and_the_message_names_what_was_undone(page: Any, seed: Any) -> None:
    await seed.proposal(filename="alpha.mp3")
    await seed.proposal(filename="beta.mp3")
    await open_shell(page, "/s/rename?status=all")
    first, second = await rows(page)
    first_name = await page.locator(f"#{first}").get_attribute("data-review-file")
    async with swap_settles(page):
        await page.locator(f"#{first} [data-review-action=approve]").click()
    await page.route(f"**/proposals/{second.removeprefix('rename-row-')}/approve*", lambda route: route.fulfill(status=500, body="{}"))
    async with page.expect_response(lambda response: response.status == 500):
        await page.locator(f"#{second} [data-review-action=approve]").click()
    async with swap_settles(page):
        await page.keyboard.press("z")
    await says(page, f"Undid approval of {first_name}")
    assert await page.locator(f"#{first} [data-review-action=approve]").is_visible()


async def test_the_file_name_is_escaped_in_the_announcement(page: Any, seed: Any) -> None:
    await seed.proposal(filename="x<img src=x>.mp3")
    await open_shell(page, "/s/rename?status=all")
    (row,) = await rows(page)
    async with swap_settles(page):
        await page.locator(f"#{row} [data-review-action=approve]").click()
    async with swap_settles(page):
        await page.keyboard.press("z")
    await says(page, "Undid approval of x<img src=x>.mp3")
    assert await page.locator(f"{STATUS} img").count() == 0


async def test_z_for_a_row_no_longer_on_the_page_is_refused_and_sends_nothing(page: Any, seed: Any) -> None:
    await seed.proposal(filename="gone.mp3")
    await open_shell(page, "/s/rename?status=all")
    (row,) = await rows(page)
    async with swap_settles(page):
        await page.locator(f"#{row} [data-review-action=approve]").click()
    await page.evaluate("id => document.getElementById(id).remove()", row)
    patches = track_patches(page)
    await page.keyboard.press("z")
    await says(page, "is no longer on this page")
    assert patches == []


async def test_z_keeps_focus_where_it_was(page: Any, seed: Any) -> None:
    await seed.proposal(filename="first.mp3")
    await seed.proposal(filename="second.mp3")
    await open_shell(page, "/s/rename?status=all")
    first, second = await rows(page)
    async with swap_settles(page):
        await page.locator(f"#{first} [data-review-action=approve]").click()
    await page.locator(f"#{second}").focus()
    async with swap_settles(page):
        await page.keyboard.press("z")
    await says(page, "Undid approval of")
    assert await page.evaluate("document.activeElement.id") == second


@pytest.mark.parametrize("viewport", ["desktop", "phone"])
async def test_the_message_is_on_screen_and_uncovered_wherever_the_list_is_scrolled(page_at: Any, seed: Any, viewport: str) -> None:
    for index in range(32):
        await seed.proposal(filename=f"song-{index:02d}.mp3")
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=all")
        ids = await rows(page)
        last = ids[-1]
        await page.locator(f"#{last}").scroll_into_view_if_needed()
        async with swap_settles(page):
            await page.locator(f"#{last} [data-review-action=approve]").click()
        await blur(page)
        before = await page.locator(f"#{last}").bounding_box()
        async with swap_settles(page):
            await page.keyboard.press("z")
        await says(page, "Undid approval of")
        box = await page.locator(STATUS).bounding_box()
        size = page.viewport_size
        assert box is not None and size is not None
        assert box["y"] >= 0 and box["y"] + box["height"] <= size["height"]
        assert box["x"] >= 0 and box["x"] + box["width"] <= size["width"]
        covered = await page.evaluate(
            """() => { const el = document.querySelector('[data-undo-status]'); const r = el.getBoundingClientRect();
            // The line takes no clicks (pointer-events-none); lift that only for the hit test, to ask what is stacked above it.
            el.style.pointerEvents = 'auto';
            const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
            el.style.pointerEvents = '';
            return !hit || !(hit === el || el.contains(hit)); }"""
        )
        assert covered is False
        after = await page.locator(f"#{last}").bounding_box()
        assert before is not None and after is not None
        assert abs(after["y"] - before["y"]) <= 1  # no layout jump


async def test_default_pending_view_mouse_decision_then_z(page: Any, seed: Any) -> None:
    await seed.proposal(filename="first.mp3")
    await seed.proposal(filename="second.mp3")
    await open_shell(page, "/s/rename")
    first, _second = await rows(page)
    name = await page.locator(f"#{first}").get_attribute("data-review-file")
    async with swap_settles(page):
        await page.locator(f"#{first} [data-review-action=approve]").click()
    await blur(page)
    async with swap_settles(page):
        await page.keyboard.press("z")
    await says(page, f"Undid approval of {name}")


async def test_default_pending_view_key_decision_then_z(page: Any, seed: Any) -> None:
    await seed.proposal(filename="first.mp3")
    await seed.proposal(filename="second.mp3")
    await open_shell(page, "/s/rename")
    first, second = await rows(page)
    name = await page.locator(f"#{first}").get_attribute("data-review-file")
    await page.locator(f"#{first}").focus()
    async with swap_settles(page):
        await page.keyboard.press("r")
    async with swap_settles(page):
        await page.keyboard.press("z")
    await says(page, f"Undid rejection of {name}")
    assert await page.evaluate("document.activeElement.id") in {first, second}


async def test_z_returns_focus_to_the_row_when_focus_was_inside_the_undone_row(page: Any, seed: Any) -> None:
    await seed.proposal(filename="only.mp3")
    await open_shell(page, "/s/rename?status=all")
    (row,) = await rows(page)
    async with swap_settles(page):
        await page.locator(f"#{row} [data-review-action=approve]").click()
    await page.locator(f"#{row}").focus()
    async with swap_settles(page):
        await page.keyboard.press("z")
    await says(page, "Undid approval of")
    assert await page.evaluate("document.activeElement.id") == row


async def test_an_undo_answered_with_a_2xx_that_swaps_nothing_does_not_leave_z_saving_for_ever(page: Any, seed: Any) -> None:
    await seed.proposal(filename="only.mp3")
    await open_shell(page, "/s/rename?status=all")
    (row,) = await rows(page)
    async with swap_settles(page):
        await page.locator(f"#{row} [data-review-action=approve]").click()
    await page.route("**/proposals/*/undo*", lambda route: route.fulfill(status=200, headers={"HX-Reswap": "none"}, body=""))
    async with page.expect_response(lambda response: response.url.split("?")[0].endswith("/undo")):
        await page.keyboard.press("z")
    await page.keyboard.press("z")
    await says(page, "Nothing to undo")


async def test_an_undo_cancelled_before_it_is_sent_does_not_leave_z_saving_for_ever(page: Any, seed: Any) -> None:
    await seed.proposal(filename="only.mp3")
    await open_shell(page, "/s/rename?status=all")
    (row,) = await rows(page)
    async with swap_settles(page):
        await page.locator(f"#{row} [data-review-action=approve]").click()
    await page.evaluate("() => document.body.addEventListener('htmx:beforeRequest', (event) => event.preventDefault(), { once: true })")
    patches = track_patches(page)
    await page.keyboard.press("z")
    await page.wait_for_timeout(300)
    await page.keyboard.press("z")
    await says(page, "Nothing to undo")
    assert patches == []


async def test_z_returns_focus_to_the_row_when_focus_was_on_a_button_inside_it(page: Any, seed: Any) -> None:
    await seed.proposal(filename="only.mp3")
    await open_shell(page, "/s/rename?status=all")
    (row,) = await rows(page)
    async with swap_settles(page):
        await page.locator(f"#{row} [data-review-action=approve]").click()
    await page.locator(f"#{row} [data-review-action=undo]").focus()
    async with swap_settles(page):
        await page.keyboard.press("z")
    await says(page, "Undid approval of")
    assert await page.evaluate("document.activeElement.id") == row
