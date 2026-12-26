"""phaze-sms59: the Audit Log is readable -- full paths, zone-labelled times, honest status, no contrast failures.

Each of these is something only a browser shows: wrapping at 390 px, the viewer's own zone, the rewrite surviving an
htmx swap, and computed colour contrast on a highlighted row.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import update

from phaze.enums.execution import ExecutionStatus
from phaze.models.execution import ExecutionLog
from tests.browser.axe import WCAG_TAGS, describe, run_axe
from tests.browser.helpers import click_swap, open_shell, settled


pytestmark = pytest.mark.browser

# One unbroken name, far longer than any viewport: the case a truncating cell cuts and a wrapping cell must show.
_LONG_NAME = "x" * 160 + ".mp3"


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
async def test_old_and_new_path_are_shown_in_full_and_stacked(open_page: Any, seed: Any, viewport: str) -> None:
    """Acceptance 1: both paths complete, one above the other, with no side scrolling at 390 or 1440."""
    record = await seed.execution_log(filename=_LONG_NAME)
    page = await open_page(viewport)
    await open_shell(page, "/s/audit")
    await settled(page)
    old = page.locator("[data-audit-old-path]")
    new = page.locator("[data-audit-new-path]")
    assert (await old.inner_text()).endswith(_LONG_NAME) and (await new.inner_text()).strip() == record.destination_path
    old_box, new_box = await old.bounding_box(), await new.bounding_box()
    assert old_box is not None and new_box is not None
    assert new_box["y"] >= old_box["y"] + old_box["height"] - 1, "the new path is not stacked below the old one"
    viewport_width = await page.evaluate("window.innerWidth")
    assert old_box["x"] + old_box["width"] <= viewport_width + 1, "the old path runs off the screen"
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), "the page scrolls sideways"
    for locator in (old, new):  # nothing is clipped by an ellipsis or an overflow box
        assert await locator.evaluate("el => el.scrollWidth <= el.clientWidth + 1 || getComputedStyle(el).display === 'inline'")


async def _set_executed_at(seed: Any, record_id: Any, when: datetime) -> None:
    await seed.session.execute(update(ExecutionLog).where(ExecutionLog.id == record_id).values(executed_at=when))
    await seed.session.commit()


@pytest.mark.parametrize(
    ("zone", "local_text"),
    [("Pacific/Auckland", "2026-12-27 12:30:00"), ("America/Los_Angeles", "2026-12-26 15:30:00")],
)
async def test_times_show_the_viewers_zone_across_midnight_and_keep_utc(open_page: Any, seed: Any, zone: str, local_text: str) -> None:
    """Acceptance 2: 23:30 UTC is the NEXT day in Auckland and the same day in Los Angeles; UTC stays on screen."""
    record = await seed.execution_log()
    await _set_executed_at(seed, record.id, datetime(2026, 12, 26, 23, 30, 0, tzinfo=UTC))
    page = await open_page("desktop", timezone_id=zone, locale="en-US")
    await open_shell(page, "/s/audit")
    await settled(page)
    cell = page.locator("#audit-table-container time[data-local-time]").first
    text = await cell.inner_text()
    assert text.startswith(local_text), text
    assert await cell.get_attribute("datetime") == "2026-12-26T23:30:00Z"
    assert await page.locator("#audit-table-container [data-utc-text]").first.inner_text() == "2026-12-26 23:30:00 UTC"
    assert await page.locator("#audit-table-container [data-utc-text]").first.is_visible()


async def test_times_are_localised_again_after_an_htmx_swap(open_page: Any, seed: Any) -> None:
    """The rewrite must also run on rows that arrive by a tab swap, not only on the first paint."""
    record = await seed.execution_log()
    await _set_executed_at(seed, record.id, datetime(2026, 12, 26, 23, 30, 0, tzinfo=UTC))
    page = await open_page("desktop", timezone_id="Pacific/Auckland", locale="en-US")
    await open_shell(page, "/s/audit")
    await settled(page)
    await click_swap(page, '#audit-content nav button[hx-get^="/audit/?status=completed"]')
    text = await page.locator("#audit-table-container time[data-local-time]").first.inner_text()
    assert text.startswith("2026-12-27 12:30:00"), text


async def test_without_script_the_time_reads_as_labelled_utc(open_page: Any, seed: Any, live_server: str) -> None:
    """With JavaScript off the server's own text stands: UTC, named as such."""
    record = await seed.execution_log()
    await _set_executed_at(seed, record.id, datetime(2026, 12, 26, 23, 30, 0, tzinfo=UTC))
    page = await open_page("desktop", java_script_enabled=False)
    await page.goto(f"{live_server}/s/audit", wait_until="domcontentloaded")
    cell = page.locator("#audit-table-container time[data-local-time]").first
    assert (await cell.inner_text()).strip() == "2026-12-26 23:30:00 UTC"


@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_a_highlighted_audit_row_has_no_contrast_violation(open_page: Any, seed: Any, theme: str) -> None:
    """Acceptance 5: hover the row (the measured 2.01:1 state) and scan; every status and the failed row's error included."""
    for status in ExecutionStatus:
        await seed.execution_log(status=status, error_message="disk full" if status is ExecutionStatus.FAILED else None)
    page = await open_page("desktop", theme=theme)
    await open_shell(page, "/s/audit")
    await page.wait_for_function("t => document.documentElement.classList.contains('dark') === (t === 'dark')", arg=theme)
    await settled(page)
    await page.locator("#audit-table-container tbody tr").first.hover()
    violations = await run_axe(page, rules=("color-contrast",), include="#audit-content")
    assert violations == [], f"audit log ({theme}) has contrast violations:\n{describe(violations)}"


@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_audit_log_has_no_wcag_a_or_aa_violation(open_page: Any, seed: Any, theme: str) -> None:
    """Acceptance 5 with the full WCAG 2 A/AA tag set the review ran, scoped to the audit surface, every status present."""
    for status in ExecutionStatus:
        await seed.execution_log(status=status, error_message="disk full" if status is ExecutionStatus.FAILED else None)
    page = await open_page("desktop", theme=theme)
    await open_shell(page, "/s/audit")
    await page.wait_for_function("t => document.documentElement.classList.contains('dark') === (t === 'dark')", arg=theme)
    await settled(page)
    await page.locator("#audit-table-container tbody tr").first.hover()
    violations = await run_axe(page, tags=WCAG_TAGS, include="#audit-content")
    assert violations == [], f"audit log ({theme}) has WCAG A/AA violations:\n{describe(violations)}"


async def test_the_running_pill_never_fades_its_text_and_stops_for_reduced_motion(open_page: Any, seed: Any) -> None:
    """The measured 2.01:1 (#7cb2c0 on #d8f3f9, 7 nodes of /s/audit) was this pill at the pulse's faintest point.

    Whole-pill pulsing blended text and background toward the page at opacity ~0.52: the accent pill's #036b85 on
    #b3e8f3 (4.57:1) becomes exactly that pair (2.01:1). A contrast scan can only catch it if it samples that instant,
    so this asserts the cause instead: the pill and its label carry no animation and full opacity; only the indicator
    animates, and under prefers-reduced-motion nothing does.
    """
    await seed.execution_log(status=ExecutionStatus.IN_PROGRESS)
    probe = """() => {
        const pill = document.querySelector('#audit-table-container [aria-label="Status: Running"]');
        const parts = [pill, ...pill.querySelectorAll('span')];
        return {
            opacities: parts.map(el => getComputedStyle(el).opacity),
            animated: parts.filter(el => el.getAnimations().length > 0).map(el => el.getAttribute('aria-hidden') === 'true' && el !== pill),
            pillAnimations: pill.getAnimations().length,
        };
    }"""
    page = await open_page("desktop")
    await open_shell(page, "/s/audit")
    await settled(page)
    moving = await page.evaluate(probe)
    assert moving["pillAnimations"] == 0
    assert moving["animated"] == [True], "exactly one part (the aria-hidden indicator) should animate"
    # The pill and its label are at full opacity at the instant sampled; the indicator is the one allowed to fade.
    assert moving["opacities"][0] == "1" and moving["opacities"][-1] == "1"

    still = await open_page("desktop", reduced_motion="reduce")
    await open_shell(still, "/s/audit")
    await settled(still)
    assert (await still.evaluate(probe))["animated"] == []
