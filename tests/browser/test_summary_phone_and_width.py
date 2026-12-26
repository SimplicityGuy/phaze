"""phaze-e5rr3: the Summary on a phone, the diagram's text size, and the workspace's width cap, as Chromium lays them out.

The 2026-12-14 review (R3 F12, F17) measured the next action two screens down at 390x844, the same pipeline shown twice at
desktop widths, diagram text at 9 px, and nothing limiting the workspace at 2560. Each is a layout fact, so each is measured
here, on the rendered page: the SVG scales, so its text size is read from the screen transform, never from a class.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.browser import seed as _seed
from tests.browser.helpers import open_shell


pytestmark = pytest.mark.browser

_MIN_TEXT_PX = 12
_CAP_PX = 1600
_VIEWBOX_WIDTH = 960


async def _size(page: Any, width: int, height: int = 900) -> None:
    await page.set_viewport_size({"width": width, "height": height})


_PIPELINE_PROBE = """
() => {
    const shown = el => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
    const board = document.querySelector('figure[data-flow-board]');
    const cards = document.querySelector('[data-flow-cards]');
    const text = document.querySelector('[data-flow-text]');
    const ids = [...document.querySelectorAll('[id]')].map(e => e.id);
    const svg = board.querySelector('svg');
    const scale = shown(svg) ? svg.getScreenCTM().a : null;
    return {
        board: shown(board), cards: shown(cards), text: shown(text),
        // display:none removes a subtree from the accessibility tree; nothing hidden may stay reachable another way.
        boardDisplay: getComputedStyle(board).display, cardsDisplay: getComputedStyle(cards).display,
        duplicateIds: ids.filter((id, i) => ids.indexOf(id) !== i),
        minTextPx: scale === null ? null : Math.min(...[...svg.querySelectorAll('text')].map(t => parseFloat(getComputedStyle(t).fontSize) * scale)),
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    };
}
"""


@pytest.mark.parametrize("width", [390, 768, 1023, 1279, 1280, 1440, 1920, 2560])
async def test_each_width_shows_the_pipeline_once_and_the_diagram_text_is_readable(width: int, page: Any, seed: Any) -> None:
    await _size(page, width)
    await open_shell(page, "/s/summary")
    probe = dict(await page.evaluate(_PIPELINE_PROBE))

    diagram = width >= 1280
    assert probe["board"] is diagram, f"{width}: board visible={probe['board']}"
    assert probe["cards"] is (not diagram), f"{width}: cards visible={probe['cards']}"
    assert probe["text"] is diagram, f"{width}: screen-reader list visible={probe['text']}"
    assert (probe["boardDisplay"], probe["cardsDisplay"]).count("none") == 1, f"{width}: {probe}"
    assert not probe["duplicateIds"], f"{width}: duplicate ids {probe['duplicateIds']}"
    assert probe["overflow"] <= 1, f"{width}: the document scrolls sideways by {probe['overflow']}px"
    if diagram:
        # Measured rendered size (font-size x the SVG's screen scale), at the first width that shows the diagram and above.
        assert probe["minTextPx"] >= _MIN_TEXT_PX, f"{width}: diagram text renders at {probe['minTextPx']:.2f}px"


async def test_the_next_action_is_visible_without_scrolling_on_a_phone(phone_page: Any, seed: Any) -> None:
    await seed.file(filename="<set-01>.mp3")
    await open_shell(phone_page, "/s/summary")
    box = await phone_page.evaluate(
        """() => {
            const card = document.querySelector('section[aria-labelledby="next-action-title"]');
            const r = card.getBoundingClientRect();
            const link = card.querySelector('a').getBoundingClientRect();
            const tiles = document.querySelector('section[aria-label="Collection progress"]');
            return {top: r.top, bottom: r.bottom, link_bottom: link.bottom, height: innerHeight,
                    before_tiles: !!(card.compareDocumentPosition(tiles) & Node.DOCUMENT_POSITION_FOLLOWING)};
        }"""
    )
    assert box["top"] >= 0
    assert box["link_bottom"] <= box["height"], f"the next action's button ends at {box['link_bottom']}px of {box['height']}px"
    assert box["before_tiles"], "DOM order must match what is seen: the next action comes before the metric tiles"


async def test_review_changes_sits_beside_an_incident_action_with_the_rails_count(page_at: Any, browser_dsn: str) -> None:
    await _seed.reset_dsn(browser_dsn)
    await _seed.seed_populated(browser_dsn, with_failures=True)
    async with page_at(viewport="desktop") as page:
        await open_shell(page, "/s/summary")
        link = page.locator("[data-incident-id] [data-review-changes]").first
        await link.wait_for(state="visible")
        # The rail's Changes Review count is the pending-proposal count; the link must agree with it, not with the header's
        # (which also adds tag decisions).
        await page.wait_for_function(
            "() => [...document.querySelectorAll('[aria-label$=\"changes awaiting review\"]')].some(e => !e.getAttribute('aria-label').startsWith('0 '))",
            timeout=20_000,
        )
        rail = await page.locator('[aria-label$="changes awaiting review"]').first.get_attribute("aria-label")
        rail_count = rail.split(" ")[0]
        assert rail_count != "0"
        assert " ".join((await link.inner_text()).split()) == f"Review {rail_count} changes →"
        assert await page.locator("[data-incident-id]").first.locator("a").count() >= 2, "the incident keeps its own action"


_CAP_PROBE = """
() => {
    const ws = document.getElementById('stage-workspace');
    const kids = [...ws.children].filter(e => e.getClientRects().length > 0);
    const widest = Math.max(...kids.map(e => e.getBoundingClientRect().width));
    const left = Math.min(...kids.map(e => e.getBoundingClientRect().left)), right = Math.max(...kids.map(e => e.getBoundingClientRect().right));
    const host = document.querySelector('[data-files-matrix-host]');
    const row = document.querySelector('tr[data-record-row]');
    return {
        widest, left, right, wsLeft: ws.getBoundingClientRect().left, wsRight: ws.getBoundingClientRect().right,
        scrollbar: ws.offsetWidth - ws.clientWidth,
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        filesRowDisplay: row ? getComputedStyle(row).display : null,
        filesHost: host ? host.getBoundingClientRect().width : null,
    };
}
"""


@pytest.mark.parametrize("path", ["/s/summary", "/s/files", "/s/rename", "/s/audit"])
@pytest.mark.parametrize("width", [1440, 1920, 2560])
async def test_every_shell_screen_is_capped_at_about_1600px_and_files_keeps_its_table(path: str, width: int, page: Any, seed: Any) -> None:
    await seed.file(filename="<set-01>.mp3")
    await _size(page, width, 1000)
    await open_shell(page, path)
    probe = dict(await page.evaluate(_CAP_PROBE))
    assert probe["widest"] <= _CAP_PX + 1, f"{path}@{width}: the workspace is {probe['widest']}px wide"
    assert probe["overflow"] <= 1
    if width >= 1920:
        assert probe["widest"] >= _CAP_PX - 20, f"{path}@{width}: capped far below 1600 ({probe['widest']}px)"
        # Centred in the workspace: equal margins either side, and the scroller itself still spans the window edge.
        assert abs((probe["left"] - probe["wsLeft"]) - (probe["wsRight"] - probe["scrollbar"] - probe["right"])) <= 2
    if path == "/s/files" and probe["filesRowDisplay"] is not None:
        # phaze-1cbyn: the cap must not push the table back to cards. Rows stay table rows at every width here.
        assert probe["filesRowDisplay"] == "table-row", f"{width}: the Files rows became {probe['filesRowDisplay']}"


_STAGE_ORDER = ["Discover", "Metadata", "Analyze", "Tracklists", "Propose", "Review", "Execute"]


async def test_every_board_node_is_a_link_reached_by_tab_in_reading_order(page_at: Any, browser_dsn: str) -> None:
    await _seed.reset_dsn(browser_dsn)
    await _seed.seed_populated(browser_dsn, with_failures=True)
    async with page_at(viewport="desktop") as page:
        await open_shell(page, "/s/summary")
        await page.locator('section[aria-labelledby="pipeline-flow-title"] a[href="/s/files"]').focus()
        reached = []
        for _ in range(len(_STAGE_ORDER)):
            await page.keyboard.press("Tab")
            reached.append(await page.evaluate("() => document.activeElement.dataset.flowNode || null"))
        assert reached == _STAGE_ORDER
        # A visible focus ring on the focused node: the ring rect is opaque only while its link has keyboard focus.
        opacity = await page.evaluate("() => getComputedStyle(document.activeElement.querySelectorAll('rect')[1]).opacity")
        assert opacity == "1"
        assert await page.evaluate("() => getComputedStyle(document.activeElement).cursor") == "pointer"
        # The name carries stage, value and status, so a screen reader hears all three.
        name = await page.evaluate(
            "() => document.activeElement.getAttribute('aria-labelledby').split(' ').map(i => document.getElementById(i).textContent).join(' ')"
        )
        assert name.startswith("Execute ") and "executed" in name


@pytest.mark.parametrize("how", ["click", "enter"])
async def test_a_board_node_opens_its_stage_once_without_a_page_load(how: str, page_at: Any, browser_dsn: str) -> None:
    await _seed.reset_dsn(browser_dsn)
    await _seed.seed_populated(browser_dsn, with_failures=True)
    async with page_at(viewport="desktop") as page:
        await open_shell(page, "/s/summary")
        requests: list[str] = []
        page.on("request", lambda request: requests.append(request.url) if request.url.endswith("/s/metadata") else None)
        await page.evaluate("() => { window.__shellMarker = 'same-document'; }")
        node = page.locator('svg a[data-flow-node="Metadata"]')
        if how == "click":
            await node.click()
        else:
            await node.focus()
            await page.keyboard.press("Enter")
        await page.wait_for_url("**/s/metadata")
        await page.wait_for_selector("[data-summary-overview]", state="detached")
        await page.wait_for_timeout(500)
        assert len(requests) == 1, f"{how}: the stage was requested {len(requests)} times: {requests}"
        assert await page.evaluate("() => window.__shellMarker") == "same-document", f"{how}: a full page load replaced the shell"


@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_the_board_with_links_passes_axe_at_1440_and_the_phone_cards_still_navigate(theme: str, page_at: Any, browser_dsn: str) -> None:
    from tests.browser.axe import WCAG_TAGS, describe, run_axe

    await _seed.reset_dsn(browser_dsn)
    await _seed.seed_populated(browser_dsn, with_failures=True)
    async with page_at(viewport="desktop", theme=theme) as page:
        await open_shell(page, "/s/summary")
        violations = await run_axe(page, include="#stage-workspace", tags=WCAG_TAGS)
        assert violations == [], f"/s/summary at 1440 ({theme}):\n{describe(violations)}"
    async with page_at(viewport="phone", theme=theme) as page:
        await open_shell(page, "/s/summary")
        await page.locator('[data-flow-cards] [data-flow-card="Analyze"]').click()
        await page.wait_for_url("**/s/analyze")
