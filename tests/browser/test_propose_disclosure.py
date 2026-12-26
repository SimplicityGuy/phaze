"""phaze-qe6dp: the "sent to an outside service" notice on Propose is visible without a click and wraps on a phone."""

from __future__ import annotations

from typing import Any

import pytest

from phaze.models.proposal import ProposalStatus
from tests.browser.helpers import open_shell, settled


pytestmark = pytest.mark.browser


async def test_the_notice_is_visible_and_wraps_at_390_px(page: Any, seed: Any) -> None:
    await seed.proposal(status=ProposalStatus.PENDING, filename="<set-01>.mp3", proposed_filename="Example Artist - Set One (2024).mp3")
    await page.set_viewport_size({"width": 390, "height": 844})
    await open_shell(page, "/s/propose")
    await settled(page)

    notice = page.locator("#propose-llm-disclosure")
    assert await notice.is_visible()
    text = await notice.inner_text()
    assert "full file paths" in text and "every tag embedded in the file" in text, "stated without opening anything"
    box = await notice.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390, f"the notice runs outside a 390 px screen: {box}"
    assert await page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"), "the page scrolls sideways"

    details = notice.locator("details")
    assert await details.get_attribute("open") is None, "the field list stays collapsed until asked for"
    await details.locator("summary").click()
    assert await notice.locator("li").first.is_visible()
