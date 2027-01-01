"""Changes Review (phaze-0jm27): the rows come first, and bulk approval is one button that opens a panel.

The judge measured the first row starting 1131 px down at 1440x900 and 1451 px down at 390x844, below a banner, key
help and the whole bulk preview. These tests hold the row NAME (not the card's top edge) inside the first screen, and
hold the safeguards of the panel that moved: it lists what it will approve, reads nothing while closed, reads a fresh
list when opened, and its Escape key never fights a row's own edit.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from tests.browser.helpers import confirm_bulk_approval, open_shell, swap_settles


if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from playwright.async_api import Page

    from tests.browser.seed import Seeder


pytestmark = pytest.mark.browser

_VIEWPORT_HEIGHT = {"desktop": 900, "phone": 844}
# phaze-jep00: the file's name is the row's first line; it wraps rather than being cut, so it carries no title= now.
_FIRST_NAME = '[data-review-row] [data-diff-side="before"]'


async def _first_name_bottom(page: Any) -> float:
    box = await page.locator(_FIRST_NAME).first.bounding_box()
    assert box is not None
    return float(box["y"] + box["height"])


@pytest.mark.parametrize("viewport", ["desktop", "phone"])
async def test_the_first_row_name_is_visible_without_scrolling(
    page_at: Callable[..., AbstractAsyncContextManager[Page]], seed: Seeder, viewport: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for index in range(30):
        await seed.proposal(filename=f"long-list-{index:02d}.mp3", confidence=0.99)
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=all")
        await page.locator(_FIRST_NAME).first.wait_for()
        bottom = await _first_name_bottom(page)
        with capsys.disabled():
            print(f"\nFIRST-ROW-NAME-BOTTOM long-list {viewport}: {bottom:.0f}px of {_VIEWPORT_HEIGHT[viewport]}px")
        assert bottom <= _VIEWPORT_HEIGHT[viewport]


async def test_the_first_row_name_and_new_path_are_fully_visible_on_a_phone(
    page_at: Callable[..., AbstractAsyncContextManager[Page]], seed: Seeder, capsys: pytest.CaptureFixture[str]
) -> None:
    """phaze-5wxqa (review R2 F8): at 390x844 the first row's name AND its full new path are on the first screen, unscrolled."""
    for index in range(30):
        await seed.proposal(filename=f"long-list-{index:02d}.mp3", confidence=0.99, proposed_path=f"Festival/2023 Tent Two/Set {index:02d}")
    async with page_at(viewport="phone") as page:
        await open_shell(page, "/s/rename?status=all")
        await page.locator(_FIRST_NAME).first.wait_for()
        assert await page.evaluate("window.scrollY") == 0
        for selector in (_FIRST_NAME, "[data-review-row] [data-row-destination]"):
            box = await page.locator(selector).first.bounding_box()
            assert box is not None
            with capsys.disabled():
                print(f"\nFIRST-ROW phone {selector}: top {box['y']:.0f}px bottom {box['y'] + box['height']:.0f}px of 844px")
            assert box["y"] >= 0
            assert box["y"] + box["height"] <= _VIEWPORT_HEIGHT["phone"], selector


@pytest.mark.parametrize("viewport", ["desktop", "phone"])
async def test_the_first_row_name_is_visible_with_a_collision_warning(
    page_at: Callable[..., AbstractAsyncContextManager[Page]], seed: Seeder, viewport: str, capsys: pytest.CaptureFixture[str]
) -> None:
    await seed.proposal(filename="clash-a.mp3", confidence=0.99, proposed_filename="same.mp3", proposed_path="synthetic/collision")
    await seed.proposal(filename="clash-b.mp3", confidence=0.99, proposed_filename="same.mp3", proposed_path="synthetic/collision")
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=all")
        await page.locator(_FIRST_NAME).first.wait_for()
        assert await page.get_by_text("conflict", exact=False).count() >= 1
        bottom = await _first_name_bottom(page)
        with capsys.disabled():
            print(f"\nFIRST-ROW-NAME-BOTTOM collision {viewport}: {bottom:.0f}px of {_VIEWPORT_HEIGHT[viewport]}px")
        assert bottom <= _VIEWPORT_HEIGHT[viewport]


@pytest.mark.parametrize("viewport", ["desktop", "phone"])
async def test_the_empty_state_is_visible_without_scrolling(
    page_at: Callable[..., AbstractAsyncContextManager[Page]], seed: Seeder, viewport: str, capsys: pytest.CaptureFixture[str]
) -> None:
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=all")
        heading = page.get_by_text("No decisions match this filter", exact=True)
        await page.wait_for_selector("#changes-bulk-toggle", state="attached")
        assert await heading.count() == 1, (await page.locator("#stage-workspace").inner_text())[:1500]
        box = await heading.bounding_box()
        assert box is not None
        with capsys.disabled():
            print(f"\nFIRST-ROW-NAME-BOTTOM empty {viewport}: {box['y'] + box['height']:.0f}px of {_VIEWPORT_HEIGHT[viewport]}px")
        assert box["y"] + box["height"] <= _VIEWPORT_HEIGHT[viewport]


async def test_the_page_copy_is_one_sentence_and_a_disclosure(page: Page, seed: Seeder) -> None:
    await seed.proposal(filename="copy.mp3")
    await open_shell(page, "/s/rename?status=all")
    assert await page.get_by_text("Approving accepts the new name and folder. Files move only when you press Execute.", exact=True).is_visible()
    hotkeys = page.locator("[data-review-hotkeys]")
    assert not await hotkeys.is_visible()
    await page.get_by_text("How this works", exact=True).click()
    text = await hotkeys.inner_text()
    assert "J/K move" in text
    assert "Z undo" in text
    assert "Tags are a separate, reversible write" in await page.locator("[data-how-this-works]").inner_text()


async def test_the_status_line_takes_no_height_and_a_message_moves_no_row(page: Page, seed: Seeder) -> None:
    await seed.proposal(filename="steady.mp3")
    await open_shell(page, "/s/rename?status=all")
    status = page.locator("[data-undo-status]")
    assert (await status.evaluate("el => el.parentElement.getBoundingClientRect().height")) == 0
    before = await page.locator(_FIRST_NAME).first.bounding_box()
    await page.locator("[data-review-row]").first.focus()
    await page.keyboard.press("z")
    await status.get_by_text("Nothing to undo").wait_for()
    after = await page.locator(_FIRST_NAME).first.bounding_box()
    assert before is not None
    assert after is not None
    assert before["y"] == after["y"]


async def test_a_closed_panel_reads_nothing_and_an_open_one_lists_exactly_what_it_approves(page: Page, seed: Seeder) -> None:
    high = await seed.proposal(filename="panel-high.mp3", confidence=0.99)
    await seed.proposal(filename="panel-low.mp3", confidence=0.91)
    previews: list[str] = []
    page.on("request", lambda request: previews.append(request.url) if "/proposals/bulk/preview" in request.url else None)
    await open_shell(page, "/s/rename?status=all&threshold=99")
    toggle = page.get_by_role("button", name="Bulk approval", exact=True)
    assert await toggle.get_attribute("aria-expanded") == "false"
    assert not await page.locator("#changes-bulk-panel").is_visible()
    await page.wait_for_timeout(600)
    assert previews == []
    await toggle.click()
    assert await toggle.get_attribute("aria-expanded") == "true"
    await page.wait_for_function("() => document.activeElement.id === 'changes-confidence-threshold'")
    await page.locator(f'#changes-approval-preview [data-preview-proposal="{high.id}"]').wait_for()
    listed = await page.locator("#changes-approval-preview [data-preview-proposal]").evaluate_all("els => els.map(el => el.dataset.previewProposal)")
    assert listed == [str(high.id)]
    assert len(previews) == 1
    assert await page.locator("#changes-confidence-threshold").input_value() == "99"


async def test_escape_closes_the_panel_from_inside_it_and_returns_focus_to_the_button(page: Page, seed: Seeder) -> None:
    await seed.proposal(filename="esc.mp3", confidence=0.99)
    await open_shell(page, "/s/rename?status=all&threshold=99")
    toggle = page.get_by_role("button", name="Bulk approval", exact=True)
    await toggle.click()
    await page.wait_for_function("() => document.activeElement.id === 'changes-confidence-threshold'")
    await page.keyboard.press("Escape")
    await page.locator("#changes-bulk-panel").wait_for(state="hidden")
    assert await toggle.get_attribute("aria-expanded") == "false"
    await page.wait_for_function("() => document.activeElement.id === 'changes-bulk-toggle'")


async def test_the_button_comes_directly_before_the_panel_in_the_tab_order(page: Page, seed: Seeder) -> None:
    await seed.proposal(filename="order.mp3", confidence=0.99)
    await open_shell(page, "/s/rename?status=all&threshold=99")
    await page.get_by_role("button", name="Bulk approval", exact=True).click()
    await page.locator("#changes-approval-preview [data-preview-proposal]").first.wait_for()
    await page.wait_for_function("() => document.activeElement.id === 'changes-confidence-threshold'")
    await page.locator("#changes-bulk-toggle").focus()
    await page.keyboard.press("Tab")
    assert await page.evaluate("document.activeElement.id") == "changes-confidence-threshold"


async def test_escape_while_a_row_is_edited_discards_the_edit_and_leaves_the_panel_open(page: Page, seed: Seeder) -> None:
    await seed.proposal(filename="edit-esc.mp3", confidence=0.99)
    await open_shell(page, "/s/rename?status=all&threshold=99")
    await page.get_by_role("button", name="Bulk approval", exact=True).click()
    await page.wait_for_function("() => document.activeElement.id === 'changes-confidence-threshold'")
    await page.locator("[data-review-row]").first.focus()
    await page.keyboard.press("e")
    field = page.locator("[data-review-row] input[name=proposed_filename]")
    await field.wait_for()
    await field.focus()
    await page.keyboard.press("Escape")
    await page.wait_for_function("() => !document.querySelector('[data-review-row] input[name=proposed_filename]')")
    assert await page.locator("#changes-bulk-panel").is_visible()
    assert await page.get_by_role("button", name="Bulk approval", exact=True).get_attribute("aria-expanded") == "true"


@pytest.mark.parametrize("panel_open", [False, True])
async def test_row_keys_work_with_the_panel_closed_and_open(page: Page, seed: Seeder, panel_open: bool) -> None:
    for index in range(2):
        await seed.proposal(filename=f"keys-{index}.mp3", confidence=0.99)
    await open_shell(page, "/s/rename?status=all&threshold=99")
    if panel_open:
        await page.get_by_role("button", name="Bulk approval", exact=True).click()
        await page.wait_for_function("() => document.activeElement.id === 'changes-confidence-threshold'")
    rows = await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.id)")
    await page.locator(f"#{rows[0]}").focus()
    await page.keyboard.press("j")
    await page.wait_for_function("id => document.activeElement.id === id", arg=rows[1])
    async with swap_settles(page):
        await page.keyboard.press("a")
    await page.locator(f"#{rows[1]} [data-review-action=undo]").wait_for()


async def test_a_decision_made_while_the_panel_is_closed_is_not_in_the_list_when_it_opens(page: Page, seed: Seeder) -> None:
    keep = await seed.proposal(filename="stale-keep.mp3", confidence=0.99)
    gone = await seed.proposal(filename="stale-gone.mp3", confidence=0.99)
    await open_shell(page, "/s/rename?status=all&threshold=99")
    toggle = page.get_by_role("button", name="Bulk approval", exact=True)
    await toggle.click()
    await page.locator(f'#changes-approval-preview [data-preview-proposal="{gone.id}"]').wait_for()
    await page.get_by_role("button", name="Approve these 2 previewed proposals", exact=True).wait_for()
    await toggle.click()
    async with swap_settles(page):
        await page.locator(f"#rename-row-{gone.id} [data-review-action=approve]").click()
    await toggle.click()
    approve = page.get_by_role("button", name="Approve these 1 previewed proposals", exact=True)
    await approve.wait_for()
    assert await page.locator(f'#changes-approval-preview [data-preview-proposal="{gone.id}"]').count() == 0
    assert await page.locator(f'#changes-approval-preview [data-preview-proposal="{keep.id}"]').count() == 1


async def test_the_result_and_the_batch_undo_are_visible_with_the_panel_closed(page: Page, seed: Seeder) -> None:
    await seed.proposal(filename="batch-a.mp3", confidence=0.99)
    await open_shell(page, "/s/rename?status=all&threshold=99")
    await page.get_by_role("button", name="Bulk approval", exact=True).click()
    approve = page.get_by_role("button", name="Approve these 1 previewed proposals", exact=True)
    await _enabled(approve)
    await approve.click()
    await confirm_bulk_approval(page)
    result = page.get_by_text("1 approved, 0 skipped.", exact=True)
    await result.wait_for()
    assert not await page.locator("#changes-bulk-panel").is_visible()
    assert await result.is_visible()
    assert await page.get_by_role("button", name="Undo this approval batch", exact=True).is_visible()


async def _enabled(locator: Any) -> None:
    from playwright.async_api import expect

    await expect(locator).to_be_enabled()


@pytest.mark.parametrize("scrolled", [False, True])
@pytest.mark.parametrize("viewport", ["desktop", "phone"])
async def test_a_message_is_visible_and_covers_no_tab_or_button(
    page_at: Callable[..., AbstractAsyncContextManager[Page]], seed: Seeder, viewport: str, scrolled: bool
) -> None:
    for index in range(30):
        await seed.proposal(filename=f"message-{index:02d}.mp3", confidence=0.99)
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=all")
        await page.locator(_FIRST_NAME).first.wait_for()
        if scrolled:
            await page.evaluate(
                """() => { let el = document.querySelector('#changes-bulk-toggle');
                while (el && !(el.scrollHeight > el.clientHeight && /(auto|scroll)/.test(getComputedStyle(el).overflowY))) el = el.parentElement;
                (el || document.scrollingElement).scrollTop = 700; }"""
            )
            await page.wait_for_timeout(200)
        await page.keyboard.press("z")
        status = page.locator("[data-undo-status]")
        await status.get_by_text("Nothing to undo").wait_for()
        box = await status.bounding_box()
        assert box is not None
        size = page.viewport_size
        assert size is not None
        assert box["y"] >= 0 and box["y"] + box["height"] <= size["height"]
        assert box["x"] >= 0 and box["x"] + box["width"] <= size["width"]
        covered = await page.evaluate(
            """() => {
                const hits = [];
                const controls = [...document.querySelectorAll('[data-changes-nav], #changes-bulk-toggle')];
                for (const el of controls) {
                    const r = el.getBoundingClientRect();
                    const strip = el.closest('nav');
                    if (strip) { const n = strip.getBoundingClientRect(); if (r.left + r.width / 2 > n.right || r.left + r.width / 2 < n.left) continue; }
                    if (r.bottom <= 0 || r.top >= innerHeight || r.right <= 0 || r.left >= innerWidth) continue;
                    const x = Math.min(Math.max(r.x + r.width / 2, 0), innerWidth - 1), y = Math.min(Math.max(r.y + r.height / 2, 0), innerHeight - 1);
                    const hit = document.elementFromPoint(x, y);
                    if (!hit || !(hit === el || el.contains(hit))) hits.push(el.id || el.textContent.trim());
                }
                return { checked: controls.length, hits };
            }"""
        )
        assert covered["hits"] == []


async def test_the_live_region_is_never_display_none_and_is_the_same_node(page: Page, seed: Seeder) -> None:
    await seed.proposal(filename="region.mp3")
    await open_shell(page, "/s/rename?status=all")
    status = page.locator("[data-undo-status]")
    handle = await status.element_handle()
    assert handle is not None
    assert await handle.evaluate("el => getComputedStyle(el).display") != "none"
    assert await handle.evaluate("el => el.getAttribute('role')") == "status"
    assert await handle.evaluate("el => el.getBoundingClientRect().height") == 0
    await page.keyboard.press("z")
    await status.get_by_text("Nothing to undo").wait_for()
    assert await handle.evaluate("el => el.isConnected && getComputedStyle(el).display !== 'none'")
    assert await status.element_handle() is not None
    assert await page.evaluate("document.querySelectorAll('[data-undo-status]').length") == 1


async def test_swap_settles_waits_for_the_rows_own_swap_not_the_counts_refresh(page: Page, seed: Seeder) -> None:
    """The counts refresh a decision asks for 300 ms later must not release the barrier of the NEXT interaction.

    The undo answer is held for 900 ms, so the refresh (not held) settles first. Before the barrier ignored
    /proposals/review-counts, that settle released ``swap_settles`` while the row still showed its rejected state.
    """
    proposal = await seed.proposal(filename="barrier.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    async with swap_settles(page):
        await row.locator("[data-review-action=reject]").click()

    async def slow(route: Any) -> None:
        await page.wait_for_timeout(900)
        await route.continue_()

    await page.route("**/proposals/*/undo*", slow)
    async with swap_settles(page):
        await row.locator("[data-review-action=undo]").click()
    assert await row.locator("[data-review-action=reject]").is_visible()
