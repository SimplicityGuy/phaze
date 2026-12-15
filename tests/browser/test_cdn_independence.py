"""The browser suite does not depend on a third-party CDN being up (phaze-irjg4).

Every CDN asset the shell loads is answered from a checked-in copy by ``tests/browser/cdn_assets.py``; every
other foreign request is aborted. These tests prove it from the browser's side: the shell reaches interactive
with the CDN hosts unreachable, the versions that ran are the pinned ones, and a host the module does not
know cannot be reached at all.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.browser.helpers import open_shell


pytestmark = pytest.mark.browser


async def test_the_shell_is_interactive_with_every_cdn_host_unreachable(page_at: Any) -> None:
    foreign: list[str] = []
    async with page_at() as page:
        page.on(
            "request", lambda request: foreign.append(request.url) if not request.url.startswith(("http://127.0.0.1", "http://localhost")) else None
        )
        await open_shell(page)
        versions = await page.evaluate("() => ({htmx: window.htmx.version, alpine: window.Alpine.version, sse: typeof htmx.ext !== 'undefined'})")

    assert versions["htmx"] == "2.0.10"
    assert versions["alpine"] == "3.15.12"
    # Each foreign request was either one of the pinned assets or the font stylesheet, all answered locally.
    assert all(
        url.startswith(
            ("https://unpkg.com/htmx.org@2.0.10/", "https://cdn.jsdelivr.net/npm/", "https://fonts.googleapis.com/", "https://fonts.gstatic.com/")
        )
        for url in foreign
    ), foreign


async def test_a_host_the_suite_does_not_know_is_unreachable(page_at: Any) -> None:
    async with page_at() as page:
        await open_shell(page)
        outcome = await page.evaluate(
            "() => fetch('https://example.invalid/x.js', {mode: 'no-cors'}).then(() => 'reached', () => 'blocked')",
        )
    assert outcome == "blocked"


async def test_the_real_inter_and_jura_faces_load_and_apply(page_at: Any) -> None:
    """The font stylesheet is answered verbatim and its woff2 files load, so layout is measured in the real fonts.

    A bare "the page rendered" would also be true in a fallback font, which is exactly how an earlier version of the font
    serving shipped green on macOS and red on Linux CI (the Details button measured wider than in Google's fonts).
    """
    async with page_at() as page:
        await open_shell(page)
        await page.evaluate("() => document.fonts.ready")
        loaded = await page.evaluate("() => [...document.fonts].filter(f => f.status === 'loaded').map(f => f.family.replace(/[\"']/g, ''))")
        unloaded = await page.evaluate("() => [...document.fonts].filter(f => f.status === 'error').map(f => f.family + ' ' + f.weight)")
    assert not unloaded, f"font faces that failed to load: {unloaded}"
    assert {"Inter", "Jura"} <= set(loaded), f"Inter and Jura must both load and be used by the shell; loaded faces: {sorted(set(loaded))}"
