"""phaze-z0jyg: the file record shows a long name and a deep path in full, on a phone and on a desktop.

Names have no spaces, so only ``overflow-wrap`` can fit them: ``truncate`` cut them off and a plain
``break-words`` left the grid wider than the screen. Only a browser measures either. The same record
opens in three hosts (the Files dock at xl, the slide-in below it, and the full page), so all three are measured.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from phaze.models.proposal import ProposalStatus
from tests.browser.helpers import open_shell, settled


if TYPE_CHECKING:
    from tests.browser.seed import Seeder


pytestmark = pytest.mark.browser

_NAME = ("Long-Unbroken-Name_" * 6)[:100] + ".mp3"
_DEEP = "/".join(f"segment-number-{i:02d}-of-a-deep-folder-tree" for i in range(1, 7))
_NEW_NAME = ("Proposed_Name-" * 8)[:100] + ".mp3"
_NEW_FOLDER = "/".join(f"proposed-folder-{i:02d}-with-a-long-label" for i in range(1, 5))
_WIDTHS = [390, 768, 1440]

_MEASURE = """(root) => {
    const el = document.querySelector(root);
    const doc = document.documentElement;
    const overflowing = [...el.querySelectorAll('h1, h2, [data-review-banner] p, [data-review-banner] li, [data-review-banner] a, h2 + p, header p')].filter((n) => n.scrollWidth > n.clientWidth + 1 && n.getClientRects().length > 0);
    return {
        pageScroll: doc.scrollWidth - doc.clientWidth,
        rootScroll: el.scrollWidth - el.clientWidth,
        clipped: overflowing.map((n) => n.tagName + ':' + n.textContent.trim().slice(0, 30)),
    };
}"""


async def _seed(seed: Seeder) -> Any:
    file = await seed.file(filename=_NAME, subdirectory=_DEEP)
    await seed.proposal(file=file, status=ProposalStatus.PENDING, proposed_filename=_NEW_NAME, proposed_path=_NEW_FOLDER)
    return file


async def _assert_fits(page: Any, root: str, file: Any) -> None:
    measured = await page.evaluate(_MEASURE, root)
    assert measured["pageScroll"] <= 0, f"the page scrolls sideways by {measured['pageScroll']}px"
    assert measured["rootScroll"] <= 0, f"the record scrolls sideways by {measured['rootScroll']}px"
    assert measured["clipped"] == [], f"text is cut off: {measured['clipped']}"
    text = await page.inner_text(root)
    for needle in (_NAME, _NEW_NAME, _NEW_FOLDER, file.current_path):
        assert needle.replace("\n", "") in text.replace("\n", ""), f"{needle[:40]}... is not fully present"
    assert await page.evaluate(f"getComputedStyle(document.querySelector('{root} [data-review-banner]')).userSelect") != "none"
    assert await page.locator(f"{root} [data-review-banner] button, {root} [data-review-banner] form").count() == 0


@pytest.mark.parametrize("width", _WIDTHS)
async def test_full_page_shows_the_whole_name_path_and_proposal(page: Any, seed: Seeder, width: int) -> None:
    file = await _seed(seed)
    await page.set_viewport_size({"width": width, "height": 900})
    await open_shell(page, f"/files/{file.id}")
    await settled(page)
    await _assert_fits(page, "#record-main", file)


@pytest.mark.parametrize("width", _WIDTHS)
async def test_opened_record_shows_the_whole_name_path_and_proposal(page: Any, seed: Seeder, width: int) -> None:
    """At 1440 this is the docked record; at 390 and 768 it is the slide-in."""
    file = await _seed(seed)
    await page.set_viewport_size({"width": width, "height": 900})
    await open_shell(page, "/s/files")
    await settled(page)
    await page.locator(f'#files-table-view [hx-get="/record/{file.id}"]:visible').first.click()
    host = "#record-dock-body" if width >= 1280 else "#record-body"
    await page.wait_for_selector(f'{host} [data-file-id="{file.id}"] [data-review-banner]')
    await settled(page)
    await _assert_fits(page, host, file)
