"""phaze-jl62i: the Execute confirm dialog is safe to use with a thumb, at 390 px.

On a phone Execute sat 8 px above Cancel at 36 px high. Both shared-dialog callers (Execute and Cancel batch)
use ``ui.confirmation``, so the geometry is pinned on the real rendered dialog, not on the class names.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.browser.helpers import open_shell


pytestmark = pytest.mark.browser


async def test_the_confirm_dialog_buttons_are_big_apart_cancel_first_and_focus_starts_on_cancel(open_page: Any, seed: Any) -> None:
    await seed.approved_proposals(2)
    page = await open_page("phone")
    assert page.viewport_size["width"] == 390
    await open_shell(page, "/s/apply")

    await page.locator('button[aria-label^="Review and execute"]').click()
    dialog = page.locator("#apply-confirm")
    await dialog.wait_for(state="visible")

    buttons = dialog.locator("button")
    assert await buttons.count() == 2
    cancel_box = await buttons.nth(0).bounding_box()
    execute_box = await buttons.nth(1).bounding_box()
    assert (await buttons.nth(0).inner_text()).strip().lower() == "cancel"
    assert (await buttons.nth(1).inner_text()).strip().lower().startswith("execute")

    assert cancel_box["height"] >= 44 and execute_box["height"] >= 44, (cancel_box, execute_box)
    assert cancel_box["y"] < execute_box["y"], "Cancel must come first, above Execute"
    assert execute_box["y"] - (cancel_box["y"] + cancel_box["height"]) >= 16, (cancel_box, execute_box)
    focused = await page.evaluate("document.activeElement && document.activeElement.textContent.trim().toLowerCase()")
    assert focused == "cancel"

    await page.keyboard.press("Enter")
    await dialog.wait_for(state="hidden")
    assert await page.locator("#apply-execute-response [sse-connect]").count() == 0, "Enter on the initial focus must cancel, not execute"


async def test_the_page_move_list_links_to_the_approved_tab_and_its_links_are_underlined(open_page: Any, seed: Any) -> None:
    await seed.approved_proposals(2)
    page = await open_page("desktop")
    await open_shell(page, "/s/apply")
    link = page.locator("[data-execute-moves] a[data-execute-approved-link]")
    await link.wait_for(state="visible")
    assert "underline" in await link.evaluate("el => getComputedStyle(el).textDecorationLine")


async def test_the_approved_link_inside_the_open_dialog_leaves_the_page_usable(open_page: Any, seed: Any) -> None:
    """The link swaps ``#stage-workspace`` while the modal is open: the modal and backdrop must go with it.

    A modal ``<dialog>`` that outlived its swap would leave the rest of the page inert behind a backdrop.
    """
    await seed.approved_proposals(51)
    page = await open_page("desktop")
    await open_shell(page, "/s/apply")

    await page.locator('button[aria-label^="Review and execute"]').click()
    await page.locator("#apply-confirm").wait_for(state="visible")
    await page.locator("#apply-confirm a[data-execute-approved-link]").click()
    await page.wait_for_function("() => !document.querySelector('#apply-confirm')", timeout=15_000)

    assert await page.evaluate("document.querySelectorAll('dialog[open]').length") == 0
    assert await page.evaluate("document.querySelector(':modal') === null")
    assert await page.evaluate("document.querySelectorAll('[inert]').length") == 0
    # The shell's own convention (htmx:afterSwap on #stage-workspace) moves focus to the stage heading.
    await page.wait_for_function("() => document.activeElement && document.activeElement.tagName === 'H1'", timeout=5_000)
    # The page behind the dialog takes clicks again.
    await page.locator("#stage-workspace").click(position={"x": 5, "y": 5}, timeout=5_000)
