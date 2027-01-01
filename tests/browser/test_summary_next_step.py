"""phaze-yic78: the Summary's one recommended step, as rendered at a phone and a desktop width.

An empty install says to register a file server (with the command, readable whole); an install with changes
waiting says to review them even while an unrelated incident stands; and the review link keeps the spaces the
``inline-flex`` link used to drop ("Review70changes"). Set ``PHAZE_SHOT_DIR`` to also write a screenshot per cell.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any

import pytest

from phaze.web.template_globals import ADD_FILE_SERVER_COMMAND
from tests.browser import conftest as browser_harness, seed as _seed
from tests.browser.test_shell_contract import _open


pytestmark = pytest.mark.browser


async def _shot(page: Any, name: str) -> None:
    folder = os.environ.get("PHAZE_SHOT_DIR")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(Path(folder) / f"{name}.png"), full_page=True)


async def _scrolls_sideways(page: Any) -> bool:
    return bool(await page.evaluate("() => document.documentElement.scrollWidth > document.documentElement.clientWidth"))


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
async def test_an_empty_install_recommends_registering_a_file_server(page_at: Any, live_server: str, viewport: str) -> None:
    await _seed.reset_dsn(browser_harness._browser_dsn())
    async with page_at(viewport=viewport) as page:
        await _open(page, "/s/summary")

        title = page.locator("#next-action-title")
        assert (await title.inner_text()).strip() == "Register a file server"
        block = page.locator("section[aria-labelledby=next-action-title] [data-add-file-server-command]")
        assert await block.is_visible()
        assert " ".join((await block.inner_text()).split()) == ADD_FILE_SERVER_COMMAND
        box = await block.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= page.viewport_size["width"], (
            "the command is readable whole, not clipped"
        )
        assert not await _scrolls_sideways(page)
        assert "psql" not in (await page.locator("main, #stage-workspace").first.inner_text())
        await _shot(page, f"summary-empty-{viewport}")


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
async def test_changes_waiting_are_reviewed_before_an_unrelated_incident(page_at: Any, live_server: str, viewport: str) -> None:
    await _seed.reset_dsn(browser_harness._browser_dsn())
    await _seed.seed_populated(browser_harness._browser_dsn(), with_failures=True)
    async with page_at(viewport=viewport) as page:
        await _open(page, "/s/summary")

        title = (await page.locator("#next-action-title").inner_text()).strip()
        assert re.fullmatch(r"Review [\d,]+ proposed changes", title), title
        link = page.locator("a[data-review-changes]").first
        assert re.fullmatch(r"Review [\d,]+ changes\s*→", " ".join((await link.inner_text()).split())), await link.inner_text()
        assert not await _scrolls_sideways(page)
        # The header's "Attention N" is a snapshot refreshed every few seconds; right after a reseed it can still hold the previous state's
        # count. Once it has refreshed it must equal the incidents listed here: one derivation feeds both.
        listed = await page.locator("[data-incident-id]").count()
        await page.wait_for_function("(n) => window.Alpine.store('pipeline').attentionCount === n", arg=listed, timeout=20000)
        await _shot(page, f"summary-with-work-{viewport}")
