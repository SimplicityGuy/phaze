"""phaze-np6nr: a confirm dialog whose list went stale claims nothing, and the browser shows the new list.

The server answers a stale Execute with ``HX-Location`` (``push: "false"``, one-shot ``values``). What
that does is htmx's business, so it is asserted here, in a real browser: the dialog closes, the Apply
workspace re-renders with the notice and the new row, focus lands on the stage heading, the address
stays ``/s/apply`` without the notice values, a reload shows no notice, and Execute then runs.
"""

from __future__ import annotations

from typing import Any

import pytest

from phaze.models.proposal import ProposalStatus
from tests.browser.helpers import open_shell, settled


pytestmark = pytest.mark.browser


async def _open_confirm(page: Any) -> Any:
    await page.locator('button[aria-label^="Review and execute"]').click()
    dialog = page.locator("#apply-confirm")
    await dialog.wait_for(state="visible")
    return dialog


async def test_a_stale_dialog_claims_nothing_and_the_page_shows_the_new_list(page: Any, seed: Any) -> None:
    await seed.approved_proposals(2)
    await open_shell(page, "/s/apply")
    dialog = await _open_confirm(page)
    assert await dialog.locator("form[hx-post] button").text_content() == "Execute 2"

    # Approved in "another tab" after this dialog rendered.
    await seed.proposal(status=ProposalStatus.APPROVED, filename="<late-01>.mp3")

    await dialog.locator("button:has-text('Execute')").click()
    notice = page.locator("#apply-execute-refused")
    await notice.wait_for(state="visible", timeout=15_000)
    await settled(page)

    text = await notice.inner_text()
    assert "Nothing was moved." in text
    assert "Was 2, now 3." in text, text
    assert not await page.locator("#apply-confirm").is_visible(), "the stale dialog is still open"
    assert await page.locator("#apply-execute-response [sse-connect]").count() == 0, "a stale dialog dispatched"
    assert "late-01" in await page.locator("[data-execute-moves]").inner_text(), "the new row is not in the re-rendered list"
    focused = await page.evaluate(
        "(() => { const el = document.activeElement; return el ? [el.tagName, !!el.closest('#stage-workspace')] : null; })()"
    )
    assert focused == ["H1", True], f"focus after the refusal is {focused}, not the stage heading"
    assert await page.evaluate("location.pathname + location.search") == "/s/apply", "the notice values leaked into the address"

    await page.reload()
    await page.locator('button[aria-label^="Review and execute"]').wait_for(state="visible")
    assert await page.locator("#apply-execute-refused").count() == 0, "a reload shows the one-shot notice again"

    dialog = await _open_confirm(page)
    assert await dialog.locator("form[hx-post] button").text_content() == "Execute 3"
    await dialog.locator("button:has-text('Execute')").click()
    await page.wait_for_selector("#apply-execute-response [sse-connect]", timeout=30_000)
    assert "Dispatched 3 proposals" in await page.locator("#apply-execute-response").inner_text()


async def test_a_double_click_on_confirm_starts_one_batch_and_never_says_the_list_changed(page: Any, seed: Any, redis_url: str) -> None:
    await seed.approved_proposals(2)
    await open_shell(page, "/s/apply")
    starts: list[str] = []
    page.on("request", lambda request: starts.append(request.url) if request.url.endswith("/execution/start") else None)
    dialog = await _open_confirm(page)

    await dialog.locator("button:has-text('Execute')").dblclick()
    await page.wait_for_selector("#apply-execute-response [sse-connect]", timeout=30_000)
    await settled(page)

    connects = await page.evaluate("[...document.querySelectorAll('[sse-connect]')].map(el => el.getAttribute('sse-connect'))")
    assert len(set(connects)) == 1, f"more than one batch is shown: {connects}"
    assert await page.locator("#apply-execute-refused").count() == 0, "a double click was told the list changed"
    body = await page.locator("#stage-workspace").inner_text()
    assert "changed after this list was shown" not in body
    assert 1 <= len(starts) <= 2
    from redis.asyncio import Redis

    client = Redis.from_url(redis_url, decode_responses=True)
    try:
        batches = [key async for key in client.scan_iter(match="exec:*") if key.count(":") == 1 and len(key) == len("exec:") + 36]
    finally:
        await client.aclose()
    assert len(batches) == 1, f"a double click seeded {len(batches)} batches"
