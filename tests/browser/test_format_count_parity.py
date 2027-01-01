"""phaze-dwevc: the JS count formatter and the Jinja ``thousands`` filter agree, and live bindings stay formatted.

``static/js/format_count.js`` is executed in Chromium, because that is the artifact's real consumer -- this repo has no node
and no jsdom, and a Python port of a regex grouping would say nothing about the one the browser runs. The case table is
the SAME list ``tests/shared/ui/test_display_format.py`` runs through ``phaze.utils.humanize.format_count``, so a case added
there is checked against the JS automatically.

The second half proves the property the operator sees: write a bare integer into the Alpine store (what every poll does) and
the sidebar, the header status strip and the Summary tiles show it WITH separators, because their ``x-text`` bindings call
``formatCount``. A binding that rendered the raw store value would show ``145057`` here.
"""

from __future__ import annotations

import math
from typing import Any

import pytest

from tests.shared.ui.test_display_format import COUNT_CASES


pytestmark = pytest.mark.browser


async def _open(page: Any, path: str) -> None:
    await page.goto(path, wait_until="domcontentloaded")
    await page.wait_for_selector("#stage-workspace", state="attached")
    await page.wait_for_function("() => window.Alpine !== undefined && window.htmx !== undefined && typeof window.formatCount === 'function'")
    await page.wait_for_timeout(500)


def _label(value: object) -> str:
    return "nan" if isinstance(value, float) and math.isnan(value) else repr(value)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("value", "expected"), COUNT_CASES, ids=[_label(case[0]) for case in COUNT_CASES])
async def test_the_js_formatter_matches_the_python_filter_on_every_case(value: object, expected: str, page: Any) -> None:
    await _open(page, "/s/summary")

    assert await page.evaluate("(v) => window.formatCount(v)", value) == expected


# phaze-hkbaq: the noun twin. Every row is (value, singular, plural, verbs, expected); the expected text is what
# ``phaze.utils.humanize.count_noun`` returns, asserted below, so the two can only agree.
COUNT_NOUN_CASES: list[tuple[object, str, str | None, tuple[str, str] | None]] = [
    (0, "file", None, None),
    (1, "file", None, None),
    (2, "file", None, None),
    (1000, "file", None, None),
    ("1", "file", None, None),
    (None, "file", None, None),
    (1, "duplicate group", None, None),
    (2, "approved copy", "approved copies", None),
    (1, "approved copy", "approved copies", None),
    (1, "file", None, ("is", "are")),
    (1000, "file", None, ("is", "are")),
]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("value", "singular", "plural", "verbs"), COUNT_NOUN_CASES)
async def test_the_js_count_noun_matches_the_python_filter(
    value: object, singular: str, plural: str | None, verbs: tuple[str, str] | None, page: Any
) -> None:
    from phaze.utils.humanize import count_noun

    await _open(page, "/s/summary")

    got = await page.evaluate("([v, s, p, vb]) => window.countNoun(v, s, p, vb)", [value, singular, plural, list(verbs) if verbs else None])

    assert got == count_noun(value, singular, plural, verbs=verbs)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("done", "expected"), [(0, "0 files"), (1, "1 file"), (2, "2 files"), (1000, "1,000 files")])
async def test_a_live_summary_card_count_keeps_its_plural_after_a_poll(done: int, expected: str, page: Any) -> None:
    await _open(page, "/s/summary")

    await page.evaluate(
        """(n) => {
            const s = Alpine.store('pipeline');
            s.seedKnown = true;
            s.summaryFlow = Object.assign({}, s.summaryFlow, {discovered: n});
        }""",
        done,
    )
    await page.wait_for_timeout(200)

    card = await page.locator('[data-flow-card="Discover"]').first.text_content()
    assert expected in (card or ""), card


@pytest.mark.asyncio(loop_scope="session")
async def test_live_store_counts_keep_their_separators_after_every_update(page: Any) -> None:
    await _open(page, "/s/summary")

    for discovered in (145057, 145058, 1000000):
        await page.evaluate(
            """(n) => {
                const s = Alpine.store('pipeline');
                s.seedKnown = true;
                s.discovered = n;
                s.analyzeDone = 94772; s.analyzeTotal = 103338;
                s.tracklistDone = 12345;
                s.proposalsDone = 1000; s.proposalsTotal = 54321;
                s.metadataStatusKnown = true; s.metadataStatusDone = 104156; s.metadataStatusTotal = n;
                s.agentOnline = 99; s.visibleAgentCount = 1200; s.visibleAgentCountKnown = 1;
                s.laneCount = 3400; s.clusterCount = 3399; s.clusterCountKnown = 1;
            }""",
            discovered,
        )
        await page.wait_for_timeout(150)
        rail = await page.locator('[data-rail-stage="discover"]').text_content()
        expected = f"{discovered:,}"
        assert expected in (rail or ""), f"sidebar shows {rail!r}, expected {expected}"
        assert str(discovered) not in (rail or "").replace(expected, ""), "the raw, unformatted count is also on the page"

    analyze = await page.locator('[data-rail-stage="analyze"]').text_content()
    assert "94,772 of 103,338 done" in (analyze or "")
    proposals = await page.locator('[data-rail-stage="propose"]').text_content()
    assert "1,000 of 54,321 done" in (proposals or "")
    # The Agents secondary line formats visible inventory independently of activity.
    agents = await page.locator('[data-rail-stage="agents"]').text_content()
    assert "1,200 agents · 3,399 clusters" in (agents or "")
    assert "1200" not in (agents or "").replace("1,200", ""), "the raw, unformatted agent count is also on the page"


@pytest.mark.asyncio(loop_scope="session")
async def test_summary_recent_activity_tiles_stay_formatted(page: Any) -> None:
    await _open(page, "/s/summary")

    await page.evaluate(
        "() => { const s = Alpine.store('pipeline'); s.summaryRecentLive = 1234; s.summaryRecentToday = 56789; s.summaryRecentLifetime = 7654321; }"
    )
    await page.wait_for_timeout(150)
    body = await page.locator("#stage-workspace").text_content()

    for expected in ("1,234", "56,789", "7,654,321"):
        assert expected in (body or ""), expected


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_a_text_link_is_underlined_at_rest_and_on_keyboard_focus_in_both_themes(theme: str, page: Any) -> None:
    """phaze-hkbaq: a link is visible without a mouse (touch has no hover) and shows focus, in light and dark."""
    await _open(page, "/s/summary")
    await page.evaluate("(t) => document.documentElement.classList.toggle('dark', t === 'dark')", theme)
    await page.evaluate(
        """() => { const a = document.createElement('a'); a.id = 'probe-link'; a.href = '#'; a.className = 'text-link'; a.textContent = 'Files';
                  document.body.prepend(a); }"""
    )

    rest = await page.evaluate("() => getComputedStyle(document.getElementById('probe-link')).textDecorationLine")
    assert "underline" in rest

    await page.focus("#probe-link")
    await page.keyboard.press("Tab")
    await page.keyboard.press("Shift+Tab")
    focused = await page.evaluate(
        "() => { const s = getComputedStyle(document.getElementById('probe-link')); return [s.textDecorationLine, s.outlineStyle, s.outlineWidth]; }"
    )
    assert "underline" in focused[0]
    assert focused[1] == "solid" and focused[2] == "2px"
