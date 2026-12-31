"""phaze-64ozp: the operator password in a real browser -- log in, approve, execute, log out.

The live app runs with the login ON (``tests/browser/conftest.py`` sets a test-only
``PHAZE_OPERATOR_PASSWORD``), and every other browser test is logged in by ``operator_session``.
These tests open their contexts with ``logged_in=False`` and log in through the page itself, with
their OWN session, so their logouts never end the shared one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.browser.conftest import BROWSER_OPERATOR_PASSWORD, _reset_dispatch_keys
from tests.browser.helpers import open_shell
from tests.browser.seed import reset


if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from tests.browser.seed import Seeder


pytestmark = pytest.mark.browser

GUESS_NOT_THE_PASSWORD = "not-the-password"


async def _log_in_through_the_page(page: Any, password: str = BROWSER_OPERATOR_PASSWORD) -> None:
    """Type the password and press Enter, as a keyboard user does: the field has focus on arrival."""
    await page.wait_for_selector("#login-password")
    assert await page.evaluate("document.activeElement && document.activeElement.id") == "login-password"
    await page.keyboard.type(password)
    await page.keyboard.press("Enter")


async def test_log_in_approve_execute_and_log_out(page_at: Callable[..., AbstractAsyncContextManager[Any]], seed: Seeder, redis_url: str) -> None:
    proposals = [await seed.proposal(filename=f"login-flow-{n}.mp3", confidence=0.99) for n in range(2)]
    try:
        await _approve_execute_and_log_out(page_at, proposals)
    finally:
        # The dispatched batch must not leak into a later test that reads Execute without seeding.
        await _reset_dispatch_keys(redis_url)
        await reset(seed.session)


async def _approve_execute_and_log_out(page_at: Callable[..., AbstractAsyncContextManager[Any]], proposals: list[Any]) -> None:
    async with page_at(viewport="desktop", logged_in=False) as page:
        await page.goto("/s/rename", wait_until="domcontentloaded")
        assert "/login?next=/s/rename" in page.url, page.url
        await _log_in_through_the_page(page)
        await page.wait_for_url(lambda url: urlsplit(url).path == "/s/rename", timeout=15_000)
        await open_shell(page, "/s/rename")

        for proposal in proposals:
            row = page.locator(f"#rename-row-{proposal.id}")
            await row.get_by_role("button", name="APPROVE", exact=True).click()
            await row.get_by_role("button", name="UNDO", exact=True).wait_for()

        await open_shell(page, "/s/apply")
        trigger = page.locator('button[aria-label^="Review and execute"]')
        assert not await trigger.is_disabled(), "Execute is disabled after approving through the logged-in page"
        await trigger.click()
        dialog = page.locator("#apply-confirm")
        await dialog.wait_for(state="visible")
        await dialog.locator("button:has-text('Execute')").click()
        await page.wait_for_selector("#apply-execute-response [sse-connect]", timeout=30_000)
        assert "Dispatched 2 proposals" in await page.locator("#apply-execute-response").inner_text()

        await page.locator("#logout-button").click()
        await page.wait_for_url(lambda url: urlsplit(url).path == "/login" and urlsplit(url).query == "reason=logged_out", timeout=15_000)
        assert await page.locator("#login-message").inner_text() == "You are logged out."

        await page.goto("/s/apply", wait_until="domcontentloaded")
        assert "/login?next=/s/apply" in page.url, "a logged-out browser still opened Execute"


async def test_the_wrong_password_says_so_and_keeps_the_page_usable_by_keyboard(page_at: Callable[..., AbstractAsyncContextManager[Any]]) -> None:
    async with page_at(viewport="desktop", logged_in=False) as page:
        await page.goto("/login", wait_until="domcontentloaded")
        await _log_in_through_the_page(page, password=GUESS_NOT_THE_PASSWORD)
        error = page.locator("#login-error")
        await error.wait_for()
        assert await error.get_attribute("role") == "alert"
        assert await error.inner_text() == "That password is not right."
        assert await page.locator("#login-password").get_attribute("aria-invalid") == "true"
        await page.keyboard.press("Tab")
        assert await page.evaluate("document.activeElement && document.activeElement.textContent.trim()") == "Log in"


@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_the_login_page_works_at_390px_in_both_themes_with_its_own_files(
    page_at: Callable[..., AbstractAsyncContextManager[Any]], theme: str
) -> None:
    async with page_at(viewport="phone", theme=theme, logged_in=False) as page:
        statuses: dict[str, int] = {}
        page.on("response", lambda response: statuses.__setitem__(response.url, response.status))
        await page.goto("/s/summary", wait_until="load")
        assert "/login?next=/s/summary" in page.url
        assert await page.evaluate("document.documentElement.classList.contains('dark')") is (theme == "dark")
        assert await page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"), (
            "the login page scrolls sideways at 390px"
        )
        static = {url: status for url, status in statuses.items() if "/static/" in url}
        assert any("css/app.css" in url for url in static), "the login page loaded no stylesheet"
        assert any("fonts.css" in url for url in static), "the login page loaded no fonts"
        assert all(status == 200 for status in static.values()), static
        await page.evaluate("document.fonts.ready")
        assert await page.evaluate("[...document.fonts].some(face => face.status === 'loaded')"), "no web font loaded on the login page"
        box = await page.locator("#login-password").bounding_box()
        assert box is not None and box["width"] > 250
        background = await page.evaluate("getComputedStyle(document.body).backgroundColor")
        assert (background != "rgb(255, 255, 255)") is (theme == "dark"), background
        assert await page.locator("#login-password").get_attribute("autocomplete") == "current-password"


async def test_a_poll_after_the_session_ends_goes_to_the_login_page_with_one_message(
    page_at: Callable[..., AbstractAsyncContextManager[Any]], live_server: str
) -> None:
    async with page_at(viewport="desktop", logged_in=False) as page:
        await page.goto("/login?next=/s/summary", wait_until="domcontentloaded")
        await _log_in_through_the_page(page)
        await page.wait_for_url(lambda url: urlsplit(url).path == "/s/summary", timeout=15_000)
        await open_shell(page, "/s/summary")
        # End this browser's session behind its back, as another tab's "log out" would.
        ended = await page.context.request.post("/logout", headers={"Origin": live_server}, form={"x": "1"}, max_redirects=0)
        assert ended.status == 303
        # The shell's 5 s stats poll is the next request; its 401 carries HX-Redirect.
        # A predicate, not a glob: next= holds a "/", which a glob's "*" does not cross.
        await page.wait_for_url(
            lambda url: urlsplit(url).path == "/login" and parse_qs(urlsplit(url).query).get("reason") == ["ended"], timeout=20_000
        )
        assert parse_qs(urlsplit(page.url).query)["next"][0].startswith("/s/summary")
        message = await page.locator("#login-message").inner_text()
        assert message.startswith("Your session ended, so phaze did not save or start anything.")
        assert await page.locator("#stage-workspace").count() == 0, "a login page was swapped into a panel instead of the page"
