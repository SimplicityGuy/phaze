"""phaze-9j0nf: provider Settings, the Tracklist lookup queue and the Cue workspace take the shared styling.

axe (WCAG 2 A and AA) in both themes on the FULL page that loads each screen, and no sideways page scroll at 390 and 1440 px.
The provider list is a lazy fragment of ``/s/runtime-config``, the queue a lazy fragment of ``/s/tracklist``; both are awaited
before scanning, since a scan of the "Loading..." placeholder proves nothing.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.browser.axe import WCAG_TAGS, describe, run_axe
from tests.browser.helpers import open_shell, settled
from tests.integration.test_selected_discogs_consumers import selected_inventory


pytestmark = pytest.mark.browser

_SCREENS = [
    ("/s/runtime-config", "#remote-provider-settings"),
    ("/s/tracklist", "#remote-lookup-queue"),
    # _local_source_sets.html, with a SELECTED source so its two action buttons (inside table cells) are on screen.
    ("/s/tracklist#sources", "#local-tracklist-sources button[hx-get^='/cue/files/']"),
    ("/s/cue", "#cue-link-review, #cue-conflicts, #local-cue-inventory table, #local-cue-inventory"),
]


async def _open(page: Any, path: str, ready: str) -> None:
    await open_shell(page, path)
    await page.wait_for_selector(ready, state="attached", timeout=15_000)
    await settled(page)


async def _seed_for(seed: Any, path: str) -> None:
    if path.endswith("#sources"):
        await seed.agent("test-fileserver")
        await selected_inventory(seed.session)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(("path", "ready"), _SCREENS)
async def test_screen_has_no_wcag_aa_violations(page_at: Any, seed: Any, path: str, ready: str, theme: str) -> None:
    await _seed_for(seed, path)
    async with page_at(viewport="desktop", theme=theme) as page:
        await _open(page, path, ready)
        violations = await run_axe(page, tags=WCAG_TAGS)
        assert not violations, f"{path} ({theme}): {describe(violations)}"


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
@pytest.mark.parametrize(("path", "ready"), _SCREENS)
async def test_screen_does_not_scroll_sideways(page_at: Any, seed: Any, path: str, ready: str, viewport: str) -> None:
    await _seed_for(seed, path)
    async with page_at(viewport=viewport) as page:
        await _open(page, path, ready)
        overflow = await page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 1, f"{path} at {viewport}: the document scrolls sideways by {overflow}px"


async def test_provider_policy_form_still_posts_the_same_fields(page_at: Any) -> None:
    async with page_at(viewport="desktop") as page:
        await _open(page, "/s/runtime-config", "#remote-provider-settings")
        forms = await page.evaluate(
            """() => [...document.querySelectorAll('#remote-provider-settings form[hx-post$="/policy"]')].map(
                f => [...new FormData(f).keys()].sort())"""
        )
        assert forms, "no provider policy form rendered"
        for keys in forms:
            assert {"min_interval_seconds", "max_requests_per_run"} <= set(keys)
            assert set(keys) <= {"enabled", "min_interval_seconds", "max_requests_per_run"}
