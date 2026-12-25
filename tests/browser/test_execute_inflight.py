"""phaze-4hhli (review R1 F2): the Execute page tells the truth about an in-flight batch, in the real browser.

Two states the server-side tests (``tests/review/routers/test_execution_inflight.py``) pin as markup and
this file pins as what the operator sees: the batch is on the page when it LOADS, and a start the
server refuses says so instead of claiming a dispatch.
"""

from __future__ import annotations

from typing import Any

import pytest

from phaze.models.proposal import ProposalStatus
from tests.browser.helpers import open_shell


pytestmark = pytest.mark.browser

_REFUSAL = "A batch is already running; nothing new was dispatched"


async def _execute_through_the_dialog(page: Any) -> None:
    await page.locator('button[aria-label^="Review and execute"]').click()
    dialog = page.locator("#apply-confirm")
    await dialog.wait_for(state="visible")
    await dialog.locator("button:has-text('Execute')").click()


async def test_a_batch_in_flight_is_on_the_page_when_it_loads(page: Any, seed: Any) -> None:
    """Reloading /s/apply mid-batch shows the batch card and its proposals, not "nothing to execute"."""
    await seed.approved_proposals(2)
    await open_shell(page, "/s/apply")
    await _execute_through_the_dialog(page)
    await page.wait_for_selector("#apply-execute-response [sse-connect]", timeout=30_000)

    await open_shell(page, "/s/apply")

    response = page.locator("#apply-execute-response")
    await response.locator("[sse-connect]").wait_for(state="attached")
    text = await response.inner_text()
    assert "Batch in progress: 2 proposals" in text, text[:300]
    assert "<set-01>.mp3" in text, "the batch's claimed proposals are not named"
    assert "Dispatched" not in text
    assert await page.locator("[data-execute-empty]").count() == 0, "the page still says there is nothing to execute"


async def test_a_refused_start_says_nothing_was_dispatched(page: Any, seed: Any) -> None:
    """A second Execute while the first batch runs is refused, and the page says so above the running batch."""
    await seed.approved_proposals(1)
    await open_shell(page, "/s/apply")
    await _execute_through_the_dialog(page)
    await page.wait_for_selector("#apply-execute-response [sse-connect]", timeout=30_000)

    await seed.proposal(status=ProposalStatus.APPROVED, filename="<set-09>.mp3")
    await open_shell(page, "/s/apply")
    await _execute_through_the_dialog(page)
    await page.wait_for_selector("[data-batch-refused]", timeout=30_000)

    text = await page.locator("#apply-execute-response").inner_text()
    assert _REFUSAL in text
    assert "Dispatched" not in text
    assert text.index(_REFUSAL) < text.index("Batch in progress")
