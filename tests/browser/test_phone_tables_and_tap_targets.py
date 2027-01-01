"""phaze-j5tcp (review R2 F15, F17): tables are readable on a phone and the main controls are finger-sized.

Two properties a markup test cannot see, because they are computed layout:

* at 390 px the Agents, Settings (runtime config) and file tables show every column's value, one block per row, with no
  sideways page scroll -- and the roles that ``display:block`` would strip are written into the markup, so a screen reader
  still gets rows, cells and the column names;
* every ``.phaze-tap`` control (every ``ui.btn`` and the header's own controls) is at least 44 px high wherever a finger is the
  pointer -- a narrow window or a coarse pointer -- while a mouse on a wide window keeps the density it always had.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.browser.helpers import click_swap, open_shell, settled


pytestmark = pytest.mark.browser

_STACKED_SCREENS = ("/s/agents", "/s/runtime-config", "/s/metadata")


async def _seed_rows(seed: Any) -> None:
    await seed.agent(name="Example file server")
    for index in range(3):
        await seed.file(filename=f"<set-0{index + 1}>-a-rather-long-file-name-that-would-never-fit-in-one-phone-column.mp3")


@pytest.mark.parametrize("path", _STACKED_SCREENS)
async def test_every_column_value_shows_at_390_px_without_a_sideways_scroll(open_page: Any, seed: Any, path: str) -> None:
    await _seed_rows(seed)
    page = await open_page("phone")
    await open_shell(page, path)
    await settled(page)
    table = page.locator("#stage-workspace table.table-stack").first
    await table.wait_for(state="visible")

    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), f"{path} scrolls sideways"
    headers = [text.replace("▼", "").replace("▲", "").strip() for text in await table.locator("thead th").all_inner_texts() if text.strip()]
    assert headers, f"{path} has no column headers to name the cells"
    cells = await table.evaluate(
        """table => [...table.querySelectorAll('tbody td[data-label], tbody th[data-label]')].map(cell => {
            const box = cell.getBoundingClientRect();
            return {label: cell.dataset.label, left: box.left, right: box.right, visible: box.width > 0 && box.height > 0,
                    overflows: cell.scrollWidth > cell.clientWidth + 1, text: cell.innerText.trim(), role: cell.getAttribute('role')};
        })"""
    )
    assert cells, f"{path} rendered no labelled cells"
    for cell in cells:
        assert cell["visible"], f"{path}: the {cell['label']!r} cell is not shown"
        assert cell["left"] >= 0 and cell["right"] <= 390 + 0.5, f"{path}: the {cell['label']!r} cell is cut off ({cell})"
        assert not cell["overflows"], f"{path}: the {cell['label']!r} value is clipped inside its cell"
    seen = {cell["label"].lower() for cell in cells}
    for header in headers:
        assert header.lower().replace("\n", " ") in seen or header.lower() in {"actions", "clear", "set"}, (
            f"{path}: column {header!r} has no value shown"
        )


@pytest.mark.parametrize("path", _STACKED_SCREENS)
async def test_the_stacked_table_keeps_its_table_semantics_and_column_names(open_page: Any, seed: Any, path: str) -> None:
    """display:block drops a table's roles in some browsers; the markup restates them, and the accessibility tree must still hold them."""
    await _seed_rows(seed)
    page = await open_page("phone")
    await open_shell(page, path)
    await settled(page)
    table = page.locator("#stage-workspace table.table-stack").first
    await table.wait_for(state="visible")
    snapshot = await table.aria_snapshot()
    for role in ("table", "rowgroup", "row", "columnheader", "cell"):
        assert role in snapshot or (role == "cell" and "rowheader" in snapshot), (
            f"{path}: the {role!r} role is missing from the accessibility tree:\n{snapshot[:800]}"
        )
    # The visible label is decoration: generated content with an empty alternative, so it is not announced on top of the column header.
    content = await table.locator("tbody td[data-label]").first.evaluate("cell => getComputedStyle(cell, '::before').content")
    assert content.strip('"') != "", "the stacked cell shows no visible column name"


@pytest.mark.parametrize("path", _STACKED_SCREENS)
async def test_a_wide_window_keeps_the_table_it_always_was(open_page: Any, seed: Any, path: str) -> None:
    await _seed_rows(seed)
    page = await open_page("desktop")
    await open_shell(page, path)
    await settled(page)
    table = page.locator("#stage-workspace table.table-stack").first
    await table.wait_for(state="visible")
    assert await table.evaluate("table => getComputedStyle(table).display") == "table"
    assert await table.evaluate("table => getComputedStyle(table.querySelector('thead')).display") == "table-header-group"
    assert await table.evaluate("table => getComputedStyle(table.querySelector('tbody td')).display") == "table-cell"
    assert await table.evaluate("table => getComputedStyle(table.querySelector('tbody td'), '::before').content") in {"none", "normal"}


async def _tap_heights(page: Any) -> list[tuple[str, float]]:
    return await page.evaluate(
        """() => [...document.querySelectorAll('.phaze-tap')].filter(el => el.offsetParent !== null && el.getBoundingClientRect().height > 0 && !el.closest('dialog:not([open])'))
            .map(el => [(el.getAttribute('aria-label') || el.innerText || el.tagName).trim().slice(0, 40), el.getBoundingClientRect().height])"""
    )


@pytest.mark.parametrize("viewport", ["phone", "tablet"])
@pytest.mark.parametrize("path", ["/s/junk", "/s/agents", "/s/runtime-config", "/s/metadata"])
async def test_main_controls_are_at_least_44_px_high_where_a_finger_is_the_pointer(open_page: Any, seed: Any, viewport: str, path: str) -> None:
    await _seed_rows(seed)
    if path == "/s/junk":
        rows = await seed.junk_group(count=2)
        page = await open_page(viewport)
        await open_shell(page, path)
        await click_swap(page, f"#junk-group-{rows[0].sha256_hash} button:text-is('Approve')")
    else:
        page = await open_page(viewport)
        await open_shell(page, path)
    await settled(page)
    assert await page.evaluate("matchMedia('(pointer: coarse)').matches"), f"the {viewport} context must report a coarse pointer"
    heights = await _tap_heights(page)
    assert heights, f"{path} shows no .phaze-tap controls to measure"
    short = [(name, height) for name, height in heights if height < 43.99]
    assert not short, f"{path} at {viewport}: controls under 44 px: {short}"


async def test_a_mouse_on_a_wide_window_keeps_its_density(open_page: Any, seed: Any) -> None:
    await _seed_rows(seed)
    page = await open_page("desktop")
    await open_shell(page, "/s/agents")
    await settled(page)
    assert not await page.evaluate("matchMedia('(pointer: coarse)').matches")
    heights = dict(await _tap_heights(page))
    assert any(abs(height - 28) < 0.5 for height in heights.values()), f"the small buttons lost their 28 px height: {heights}"
    assert all(height < 40 for height in heights.values()), f"a wide mouse window grew a control past its desktop size: {heights}"


@pytest.mark.parametrize("viewport", ["phone", "tablet"])
async def test_header_icons_share_one_vertical_center(open_page: Any, seed: Any, viewport: str) -> None:
    """A 44 px link whose icon sits at the top (the Config gear did) reads as misaligned next to its neighbours."""
    page = await open_page(viewport)
    await open_shell(page, "/s/summary")
    await settled(page)
    centers = await page.evaluate(
        """() => ['#cmdk-trigger', '#attention-pill', '#config-trigger', '[aria-label="Toggle theme"]', '#logout-button'].map(selector => {
            const el = document.querySelector(selector);
            const box = el.getBoundingClientRect();
            const icon = el.querySelector('svg:not([style*="display: none"])') || el;
            const iconBox = icon.getBoundingClientRect();
            return [selector, box.top + box.height / 2, iconBox.top + iconBox.height / 2, box.height];
        })"""
    )
    for selector, control_center, icon_center, height in centers:
        assert height >= 43.99, f"{selector} is {height}px high"
        assert abs(icon_center - control_center) <= 1.5, f"{selector}: its content is not centred in the control ({icon_center} vs {control_center})"
    control_centers = [center[1] for center in centers]
    assert max(control_centers) - min(control_centers) <= 1.5, f"header controls do not share a vertical centre: {centers}"
