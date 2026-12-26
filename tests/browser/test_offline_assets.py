"""The admin UI works with no internet, and says so when one of its scripts fails to load (phaze-efzqq; first form phaze-irjg4).

phaze serves htmx, its SSE extension, Alpine, Alpine Focus, Inter and Jura from ``/static/vendor/``. Before that the shell loaded
them from unpkg, jsdelivr and Google Fonts, and with those hosts unreachable every button was dead and no message appeared.

Every context in this suite aborts requests to any host but the app (``tests/browser/offline.py``), so the tests below run
exactly as an operator on a network without internet access would: Changes Review approves, Execute dispatches and the command
palette searches. Each also asserts the page did not even TRY another host, which "it worked" alone would not show.

The notice half: if a script does fail to load, a visible notice names it. It must never flash on a normal load, including a
slow one, so it is driven by the browser's load errors and by the page's ``load`` event, never by a timer.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from phaze.models.proposal import ProposalStatus
from tests.browser.helpers import open_shell, settled
from tests.browser.offline import is_foreign


pytestmark = pytest.mark.browser


if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from playwright.async_api import Page

    from tests.browser.seed import Seeder


_ASSET_TYPES = ("script", "stylesheet", "font")

# Vendored script -> the name the notice gives it.
_SCRIPTS = {
    "htmx-2.0.10.min.js": "htmx",
    "htmx-ext-sse-2.2.4.js": "htmx live-update extension",
    "alpinejs-focus-3.15.12.min.js": "Alpine.js Focus plugin",
    "alpinejs-3.15.12.min.js": "Alpine.js",
}


class _AssetLog:
    """Every foreign request a page tried, and every script, stylesheet or font that did not load."""

    def __init__(self, page: Any, base_url: str) -> None:
        self.foreign: list[str] = []
        self.failed: list[str] = []
        self.loaded: list[str] = []
        page.on("request", lambda request: self.foreign.append(request.url) if is_foreign(request.url, base_url) else None)
        page.on("requestfailed", lambda request: self.failed.append(request.url) if request.resource_type in _ASSET_TYPES else None)
        page.on("response", self._on_response)

    def _on_response(self, response: Any) -> None:
        if response.request.resource_type in _ASSET_TYPES:
            (self.loaded if response.ok else self.failed).append(response.url)

    def assert_self_contained(self) -> None:
        assert self.foreign == [], f"the page asked another host for something: {self.foreign}"
        assert self.failed == [], f"scripts, stylesheets or fonts that failed to load: {self.failed}"
        assert any("/static/vendor/htmx-2.0.10.min.js" in url for url in self.loaded), self.loaded


async def test_the_shell_loads_every_script_and_font_from_phaze(page: Page, live_server: str) -> None:
    log = _AssetLog(page, live_server)
    await open_shell(page)
    await page.evaluate("() => document.fonts.ready")
    versions = await page.evaluate("() => ({htmx: window.htmx.version, alpine: window.Alpine.version})")

    assert versions == {"htmx": "2.0.10", "alpine": "3.15.12"}
    log.assert_self_contained()
    vendor = sorted({url.split("/static/vendor/")[1].split("?")[0] for url in log.loaded if "/static/vendor/" in url})
    assert set(_SCRIPTS) | {"fonts/fonts.css"} <= set(vendor), vendor
    assert any(name.endswith(".woff2") for name in vendor), f"no font file was loaded from /static/vendor/fonts/: {vendor}"


async def test_changes_review_approves_with_every_other_host_blocked(page: Page, seed: Seeder, live_server: str) -> None:
    target = await seed.proposal(status=ProposalStatus.PENDING, filename="<set-01>.mp3")
    log = _AssetLog(page, live_server)

    await open_shell(page, "/s/rename")
    await page.click(f"#rename-row-{target.id} button:has-text('APPROVE')")
    await settled(page)
    await page.locator(f"#rename-row-{target.id}").get_by_text("APPROVED").wait_for()

    log.assert_self_contained()


async def test_execute_dispatches_with_every_other_host_blocked(page: Page, seed: Seeder, live_server: str) -> None:
    await seed.approved_proposals(2)
    log = _AssetLog(page, live_server)

    await open_shell(page, "/s/apply")
    await page.locator('button[aria-label^="Review and execute"]').click()
    confirm = page.locator("#apply-confirm")
    await confirm.wait_for(state="visible")
    await confirm.locator("button:has-text('Execute')").click()
    await page.wait_for_selector("#apply-execute-response [sse-connect]", timeout=30_000)

    assert "Dispatched 2 proposals" in await page.locator("#apply-execute-response").inner_text()
    log.assert_self_contained()


async def test_the_command_palette_searches_with_every_other_host_blocked(page: Page, seed: Seeder, live_server: str) -> None:
    wanted = "Example Artist - Norwood Festival - Opening Set (2024).mp3"
    await seed.file(filename=wanted)
    await seed.file(filename="Another Artist - Halcyon Festival - Closing Set (2024).mp3")
    log = _AssetLog(page, live_server)

    await open_shell(page)
    await page.click("#cmdk-trigger")
    await page.locator("#cmdk-dialog").wait_for(state="visible")
    await page.fill("#cmdk-dialog input[name='q']", "Norwood")
    await page.wait_for_function(
        "expected => (document.getElementById('cmdk-results')?.textContent || '').includes(expected)", arg=wanted, timeout=15_000
    )

    assert "Halcyon" not in await page.locator("#cmdk-results").inner_text()
    log.assert_self_contained()


async def test_a_host_the_app_does_not_serve_is_unreachable(page: Page) -> None:
    await open_shell(page)
    outcome = await page.evaluate("() => fetch('https://example.invalid/x.js', {mode: 'no-cors'}).then(() => 'reached', () => 'blocked')")
    assert outcome == "blocked"


async def test_the_real_inter_and_jura_faces_load_and_apply(page: Page) -> None:
    """The fonts load from phaze and apply, so layout tests measure text in the real faces.

    A bare "the page rendered" would also be true in a fallback font, which is exactly how an earlier font setup shipped green on
    macOS and red on Linux CI (the Details button measured wider than in Google's fonts).
    """
    await open_shell(page)
    await page.evaluate("() => document.fonts.ready")
    loaded = await page.evaluate("() => [...document.fonts].filter(f => f.status === 'loaded').map(f => f.family.replace(/[\"']/g, ''))")
    unloaded = await page.evaluate("() => [...document.fonts].filter(f => f.status === 'error').map(f => f.family + ' ' + f.weight)")
    assert not unloaded, f"font faces that failed to load: {unloaded}"
    assert {"Inter", "Jura"} <= set(loaded), f"Inter and Jura must both load and be used by the shell; loaded faces: {sorted(set(loaded))}"


# --- the load-failure notice -----------------------------------------------------------------------------------------------------

# Records whether the notice was EVER visible, from the first parsed node on, so a flash that a final check would miss still fails.
_WATCH_NOTICE = """
window.__assetNoticeShown = false;
new MutationObserver(() => {
    const notice = document.getElementById('asset-load-notice');
    if (notice && !notice.hidden) window.__assetNoticeShown = true;
}).observe(document, {subtree: true, childList: true, attributes: true, attributeFilter: ['hidden']});
"""


async def _settle_load(page: Any) -> None:
    """Past the page's load event, when every script has either run or failed and the notice has made its decision."""
    await page.wait_for_function("() => document.readyState === 'complete'", timeout=30_000)
    await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")


async def _chrome_alerts(page: Any) -> list[str]:
    """The text of every ``alert`` in Chromium's own accessibility tree -- the tree a screen reader reads, not Playwright's model.

    An element is announced as an alert when it appears in this tree with that role; a hidden element is absent from it.
    """
    cdp = await page.context.new_cdp_session(page)
    try:
        nodes = (await cdp.send("Accessibility.getFullAXTree"))["nodes"]
    finally:
        await cdp.detach()
    by_id = {node["nodeId"]: node for node in nodes}

    def text(node: dict[str, Any]) -> str:
        own = node.get("name", {}).get("value", "") if node.get("role", {}).get("value") in ("StaticText", "text") else ""
        return " ".join(part for part in [own, *(text(by_id[child]) for child in node.get("childIds", []) if child in by_id)] if part)

    return [" ".join(text(node).split()) for node in nodes if not node.get("ignored") and node.get("role", {}).get("value") == "alert"]


@pytest.mark.parametrize("slow", [False, True], ids=["normal", "slow-htmx"])
async def test_the_notice_never_shows_on_a_load_that_succeeds(page_at: Callable[..., AbstractAsyncContextManager[Page]], slow: bool) -> None:
    """Including a slow one: htmx held back for 1.5 s still loads, so the notice must stay hidden the whole time."""
    async with page_at() as page:
        await page.add_init_script(_WATCH_NOTICE)
        if slow:

            async def _late(route: Any) -> None:
                await asyncio.sleep(1.5)
                await route.continue_()

            await page.route(lambda url: "/static/vendor/htmx-2.0.10.min.js" in url, _late)
        await open_shell(page)
        await _settle_load(page)

        assert await page.locator("#asset-load-notice").count() == 1, "the notice element is missing, so this test would pass vacuously"
        assert await page.locator("#asset-load-notice").is_hidden()
        assert await page.evaluate("() => window.__assetNoticeShown") is False, "the load-failure notice flashed on a load that succeeded"
        assert not [alert for alert in await _chrome_alerts(page) if "could not load" in alert], "the hidden notice is exposed as an alert"


@pytest.mark.parametrize("script", list(_SCRIPTS))
async def test_a_script_that_fails_to_load_shows_a_notice_naming_it(page_at: Callable[..., AbstractAsyncContextManager[Page]], script: str) -> None:
    async with page_at() as page:
        await page.route(lambda url: f"/static/vendor/{script}" in url, lambda route: route.abort("connectionrefused"))
        await page.goto("/s/summary", wait_until="domcontentloaded")
        await _settle_load(page)

        notice = page.locator("#asset-load-notice")
        await notice.wait_for(state="visible", timeout=10_000)
        assert await notice.get_attribute("role") == "alert"
        text = " ".join((await notice.inner_text()).split())
        # Exactly the script that failed: one that loaded must not be blamed.
        assert await notice.locator("[data-asset-names]").inner_text() == _SCRIPTS[script], text
        assert "may not work" in text
        await notice.get_by_role("button", name="Reload").wait_for()
        # Announced: Chromium exposes it to assistive technology as an alert carrying the message, not just a red box.
        announced = [alert for alert in await _chrome_alerts(page) if "could not load" in alert]
        assert len(announced) == 1, f"the notice is not one alert in the accessibility tree: {await _chrome_alerts(page)}"
        assert _SCRIPTS[script] in announced[0] and "Reload the page" in announced[0], announced[0]
