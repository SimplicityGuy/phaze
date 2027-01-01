"""phaze-4hhli (review R1 F2): the Execute page tells the truth about an in-flight batch, in the real browser.

Two states the server-side tests (``tests/review/routers/test_execution_inflight.py``) pin as markup and
this file pins as what the operator sees: the batch is on the page when it LOADS, and a start the
server refuses says so instead of claiming a dispatch.
"""

from __future__ import annotations

from typing import Any

import pytest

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


async def test_a_refused_start_says_nothing_was_dispatched(open_page: Any, seed: Any) -> None:
    """An Execute confirmed in a second tab after the first tab's batch started is refused, and says so above the running batch.

    phaze-kpvij: Execute is off on a page that already shows a running batch, so the refusal is reached the way an
    operator reaches it: a dialog opened before the batch started, in another tab, confirmed after.
    """
    await seed.approved_proposals(1)
    first = await open_page("desktop")
    second = await open_page("desktop")
    await open_shell(second, "/s/apply")
    await second.locator('button[aria-label^="Review and execute"]').click()
    await second.locator("#apply-confirm").wait_for(state="visible")

    await open_shell(first, "/s/apply")
    await _execute_through_the_dialog(first)
    await first.wait_for_selector("#apply-execute-response [sse-connect]", timeout=30_000)

    await second.locator("#apply-confirm button:has-text('Execute')").click()
    await second.wait_for_selector("[data-batch-refused]", timeout=30_000)

    text = await second.locator("#apply-execute-response").inner_text()
    assert _REFUSAL in text
    assert "Dispatched" not in text
    assert text.index(_REFUSAL) < text.index("Batch in progress")
