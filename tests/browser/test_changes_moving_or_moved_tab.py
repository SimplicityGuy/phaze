"""phaze-mt925: the "Moving or moved" tab, in a real browser.

Executing and executed rows are a record, not a decision: no Undo, no checkbox, no Edit, no Approve or Reject.
Six tabs must be reachable at 390 px, in the strip's own scroller, without the page scrolling sideways, and the bulk-approval preview on a
tab that holds no pending rows must say so rather than offer anything.
"""

from __future__ import annotations

from typing import Any

import pytest

from phaze.models.proposal import ProposalStatus
from tests.browser.helpers import open_bulk_panel, open_shell


pytestmark = pytest.mark.browser


async def test_executing_and_executed_rows_offer_no_decision_controls(open_page: Any, seed: Any) -> None:
    await seed.proposal(status=ProposalStatus.APPROVED, filename="<set-01>.mp3")
    moving = await seed.proposal(status=ProposalStatus.EXECUTING, filename="<set-02>.mp3")
    moved = await seed.proposal(status=ProposalStatus.EXECUTED, filename="<set-03>.mp3")
    page = await open_page("desktop")
    await open_shell(page, "/s/rename?status=executed")

    rows = page.locator("[id^='rename-row-']")
    assert await rows.count() == 2, "the Approved row must not appear under Moving or moved"
    for proposal in (moving, moved):
        row = page.locator(f"#rename-row-{proposal.id}")
        await row.wait_for()
        assert await row.locator("button").filter(has_text="UNDO").count() == 0
        assert await row.locator("button").filter(has_text="APPROVE").count() == 0
        assert await row.locator("button").filter(has_text="REJECT").count() == 0
        assert await row.locator("button").filter(has_text="EDIT").count() == 0
        assert await row.locator("input[type=checkbox]").count() == 0
    assert await page.locator("#changes-tab-count-executed").inner_text() == "2"
    assert await page.locator("#changes-tab-count-approved").inner_text() == "1"

    # Z undoes a decision made on this page; nothing here is one, so it must do nothing.
    await page.keyboard.press("z")
    assert await rows.count() == 2


async def test_six_tabs_are_reachable_on_a_phone_without_the_page_scrolling_sideways(open_page: Any, seed: Any) -> None:
    await seed.proposal(status=ProposalStatus.EXECUTED, filename="<set-01>.mp3")
    page = await open_page("phone")
    await open_shell(page, "/s/rename?status=executed")

    nav = page.locator("nav[aria-label='Changes Review filters']")
    await nav.wait_for()
    assert await nav.locator("a[data-changes-nav]").count() == 6
    # The strip is its own horizontal scroller (ui.tab_nav_class); every tab must be reachable inside it.
    for tab in await nav.locator("a[data-changes-nav]").all():
        await tab.scroll_into_view_if_needed()
        box = await tab.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390, box
    overflow = await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0, f"the page scrolls sideways by {overflow}px"


async def test_bulk_approval_on_the_moving_or_moved_tab_offers_nothing_to_approve(open_page: Any, seed: Any) -> None:
    await seed.proposal(status=ProposalStatus.EXECUTED, filename="<set-01>.mp3")
    page = await open_page("desktop")
    await open_shell(page, "/s/rename?status=executed")
    await open_bulk_panel(page)

    preview = page.locator("#changes-approval-preview")
    await preview.wait_for()
    await page.wait_for_function("() => document.querySelector('#changes-approval-preview').innerText.trim().length > 0")
    text = (await preview.inner_text()).lower()
    assert "approve" not in await preview.locator("button:not([disabled])").all_inner_texts(), text
    assert await preview.locator("button:not([disabled])").count() == 0, text
