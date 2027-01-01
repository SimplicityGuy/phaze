"""phaze-gj5rw (review R1 F2): a failed rename can be reviewed again, then edited, approved and executed.

The server suite proves the route's guards (old tokens refused, a second press changes nothing, never
APPROVED, no job queued, the audit trail kept). This file holds what only a browser shows: the Blocked
tab offers REVIEW AGAIN on a failed row, the swap returns the row pending with focus on it, Edit and
Approve work on it, Execute claims it, and the control is reachable by keyboard and fits at 390 px.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select, update

from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.proposal_review_again import EXECUTION_FAILURE_KEY
from tests.browser.helpers import open_shell, swap_settles
from tests.browser.test_execute_dispatch import _dispatch


pytestmark = pytest.mark.browser

_ERROR = "copy: destination already exists, refusing to overwrite"
_WHY = "The tags name the artist and the event."


async def _failed(seed: Any, filename: str) -> RenameProposal:
    proposal = await seed.proposal(status=ProposalStatus.FAILED, filename=filename, proposed_filename="Clean Name.mp3")
    await seed.session.execute(
        update(RenameProposal).where(RenameProposal.id == proposal.id).values(reason=_WHY, context_used={EXECUTION_FAILURE_KEY: {"error": _ERROR}})
    )
    await seed.session.commit()
    return proposal


async def _status(seed: Any, proposal_id: Any) -> tuple[str, Any]:
    seed.session.expire_all()
    row = (await seed.session.execute(select(RenameProposal.status, RenameProposal.exec_batch_id).where(RenameProposal.id == proposal_id))).one()
    return row.status, row.exec_batch_id


async def _tab_to(page: Any, selector: str, *, limit: int = 40) -> None:
    for _ in range(limit):
        await page.keyboard.press("Tab")
        if await page.evaluate("sel => document.activeElement?.matches(sel) ?? false", selector):
            return
    raise AssertionError(f"Tab never reached {selector}")


async def test_a_failed_row_is_reviewed_again_by_keyboard_then_edited_approved_and_executed(page: Any, seed: Any) -> None:
    proposal = await _failed(seed, "failed-once.mp3")
    proposal_id = proposal.id
    await open_shell(page, "/s/rename?status=blocked")
    row_id = f"rename-row-{proposal_id}"
    row = page.locator(f"#{row_id}")
    button = row.locator("[data-review-action=review-again]")
    await button.wait_for(state="visible")
    assert (await button.inner_text()).strip() == "REVIEW AGAIN"
    assert _ERROR in await row.locator("[data-row-last-failure]").inner_text()
    assert _ERROR not in await row.locator("[data-row-reason]").inner_text(), "the error is not the model's Why"
    assert not await row.get_by_role("button", name="APPROVE", exact=True).count()

    await row.focus()
    await _tab_to(page, f"#{row_id} [data-review-action=review-again]")
    async with swap_settles(page):
        await page.keyboard.press("Enter")

    row = page.locator(f"#{row_id}")
    await page.wait_for_function("id => document.activeElement?.id === id", arg=row_id)
    assert await _status(seed, proposal_id) == (ProposalStatus.PENDING.value, None)
    assert not await row.locator("[data-review-action=review-again]").count()
    assert "The last attempt failed:" in await row.locator("[data-row-last-failure]").inner_text()
    assert _WHY in await row.locator("[data-row-reason]").inner_text()

    await row.get_by_role("button", name="EDIT", exact=True).click()
    name = row.locator('input[name="proposed_filename"]')
    await name.wait_for(state="visible")
    await name.fill("Second Try.mp3")
    async with swap_settles(page):
        await row.get_by_role("button", name="SAVE EDIT", exact=True).click()
    assert "Second Try.mp3" in await row.inner_text()
    async with swap_settles(page):
        await row.get_by_role("button", name="APPROVE", exact=True).click()
    assert (await _status(seed, proposal_id))[0] == ProposalStatus.APPROVED.value

    await open_shell(page, "/s/apply")
    await _dispatch(page)
    status, batch_id = await _status(seed, proposal_id)
    assert (status, batch_id is not None) == (ProposalStatus.EXECUTING.value, True), "Execute claimed the reviewed-again row"


async def test_review_again_fits_a_phone_and_a_click_works(page_at: Any, seed: Any) -> None:
    proposal = await _failed(seed, "failed-phone.mp3")
    proposal_id = proposal.id
    async with page_at(viewport="phone") as page:
        await open_shell(page, "/s/rename?status=blocked")
        row = page.locator(f"#rename-row-{proposal_id}")
        button = row.locator("[data-review-action=review-again]")
        await button.wait_for(state="visible")
        await button.scroll_into_view_if_needed()
        box = await button.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390, box
        assert await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
        async with swap_settles(page):
            await button.click()
        assert await page.locator(f"#rename-row-{proposal_id}").get_by_role("button", name="APPROVE", exact=True).is_visible()
        assert await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1
    assert (await _status(seed, proposal_id))[0] == ProposalStatus.PENDING.value
