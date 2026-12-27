"""phaze-1cbyn: the Files table, as Chromium lays it out.

The 2026-12-14 review measured the File column at 45 px at 768 wide and 140 px at 1440 (about 16
characters of a 60-100 character set name), a 1501 px table in a 1110 px box at 1440 with Details off
screen, and axe WCAG 2 A/AA violations at 390 (a heading inside a list) and 1440 (300 aria-labels on
role-less spans). These are layout facts only a browser can show, so they are measured here.
"""

from __future__ import annotations

from datetime import UTC, datetime
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from phaze.models.analysis import AnalysisResult
from phaze.models.metadata import FileMetadata
from tests.browser.axe import WCAG_TAGS, describe, run_axe
from tests.browser.helpers import open_shell


if TYPE_CHECKING:
    from tests.browser.seed import Seeder


pytestmark = pytest.mark.browser

# Exactly 100 characters, no archive identifiers.
LONG_NAME = "Synthetic Artist Collective - Live at the Example Festival Main Stage (Full Set) 2026-04-12 FINL.mp3"
assert len(LONG_NAME) == 100

_PROBE = """
name => {
    const row = [...document.querySelectorAll('tr[data-record-row]')].find(r => r.querySelector('.fm-name').textContent.includes(name));
    const cell = row.querySelector('.fm-name');
    const text = cell.querySelector('span');
    const details = row.querySelector('.fm-details button');
    const host = document.querySelector('[data-files-matrix-host]');
    const c = cell.getBoundingClientRect(), t = text.getBoundingClientRect(), d = details.getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(text);
    const lines = [...range.getClientRects()].filter(r => r.width > 0);
    return {
        layout: getComputedStyle(row).display,
        cell_width: c.width,
        text_width: t.width,
        text_overflow: getComputedStyle(text).textOverflow,
        clipped: text.scrollWidth > text.clientWidth + 1 || t.right > c.right + 1,
        line_count: new Set(lines.map(r => Math.round(r.top))).size,
        visible_text: text.innerText,
        details_right: d.right,
        details_left: d.left,
        details_visible: details.checkVisibility(),
        viewport: innerWidth,
        page_scrolls: document.documentElement.scrollWidth > innerWidth,
        host_scrolls: host.scrollWidth > host.clientWidth + 1,
        scrollers: [host, ...host.querySelectorAll('*')].filter(e => ['auto', 'scroll'].includes(getComputedStyle(e).overflowX) && e.scrollWidth > e.clientWidth + 1).length,
        table_left: row.closest('table').getBoundingClientRect().left,
        table_width: row.closest('table').getBoundingClientRect().width,
        host_left: host.getBoundingClientRect().left,
        host_width: host.getBoundingClientRect().width,
        cell_displays: [...new Set([...row.children].map(td => getComputedStyle(td).display))],
        cell_count: row.children.length,
        row_height: row.getBoundingClientRect().height,
        details_cell_right: row.querySelector('.fm-details').getBoundingClientRect().right,
        last_cell_right: row.lastElementChild.getBoundingClientRect().right,
        stage_tops: [...row.querySelectorAll('.fm-stage')].map(td => Math.round(td.getBoundingClientRect().top)),
        visible_labels: [...row.querySelectorAll('.fm-label')].filter(l => l.checkVisibility()).map(l => l.textContent),
    };
}
"""


async def _seed_files(seed: Seeder) -> Any:
    long = await seed.file(filename=LONG_NAME)
    failed = await seed.file(filename="failed-metadata.mp3")
    analyzed = await seed.file(filename="failed-analysis.mp3")
    for i in range(5):
        await seed.file(filename=f"plain-{i:02d}.mp3")
    now = datetime.now(UTC)
    seed.session.add(FileMetadata(file_id=failed.id, failed_at=now, error_message="Synthetic tag block unreadable\nTraceback"))
    seed.session.add(AnalysisResult(file_id=analyzed.id, failed_at=now, error_message="Synthetic decoder stall"))
    await seed.session.commit()
    return long


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 768, 1440, 1920])
async def test_a_100_character_name_reads_in_the_row_and_details_needs_no_sideways_scroll(page: Any, seed: Seeder, width: int, theme: str) -> None:
    await _seed_files(seed)
    await page.set_viewport_size({"width": width, "height": 1000})
    await page.add_init_script(f"localStorage.setItem('phaze-theme', '{theme}')")
    await open_shell(page, "/s/files")
    m = await page.evaluate(_PROBE, LONG_NAME)
    if evidence_dir := os.getenv("PHAZE_UI_EVIDENCE_DIR"):
        await page.screenshot(path=str(Path(evidence_dir) / f"files-one-layout-{width}-{theme}.png"))

    if width >= 768:
        assert m["cell_width"] >= 320, f"name column is {m['cell_width']}px at {width}"
    assert m["text_overflow"] != "ellipsis"
    assert not m["clipped"], f"the name is clipped at {width}: {m}"
    assert m["visible_text"] == LONG_NAME
    assert m["details_visible"]
    if m["layout"] == "table-row":
        # A real table row: every cell a table cell on one line, Details the last column at the right
        # edge of the table, and no card labels (the header row names the columns).
        assert m["cell_displays"] == ["table-cell"], m
        assert len(set(m["stage_tops"])) == 1, m
        assert m["last_cell_right"] == m["details_cell_right"] >= m["table_left"] + m["table_width"] - 1, m
        assert m["visible_labels"] == [], m
    else:
        assert m["visible_labels"] == ["Metadata", "Analyze", "Tracklist", "Propose", "Review", "Execute", "Current state"], m
    assert m["details_right"] <= m["viewport"], f"Details ends at {m['details_right']}px in a {m['viewport']}px viewport"
    assert not m["page_scrolls"], "the page scrolls sideways"
    assert not m["host_scrolls"] and m["scrollers"] == 0, f"something inside Files scrolls sideways: {m}"


async def test_the_one_row_is_a_table_row_on_a_wide_pane_and_a_card_on_a_narrow_one(page: Any, seed: Seeder) -> None:
    """Same element, restyled: a 1440 or wider viewport holds every column; a phone or tablet does not."""
    await _seed_files(seed)
    seen = {}
    for width in (390, 768, 1920):
        await page.set_viewport_size({"width": width, "height": 1000})
        await open_shell(page, "/s/files")
        seen[width] = await page.evaluate(_PROBE, LONG_NAME)
        assert await page.locator("[data-record-row]").count() == 8
    assert seen[390]["layout"] == "flex"
    assert seen[768]["layout"] == "flex"
    assert seen[1920]["layout"] == "table-row"
    # The review's 1440 box (1110 px after the rail and the card) holds the table too.
    await page.set_viewport_size({"width": 1440, "height": 900})
    await open_shell(page, "/s/files")
    assert (await page.evaluate(_PROBE, LONG_NAME))["layout"] == "table-row"


@pytest.mark.parametrize("width", [390, 1440, 1920])
async def test_a_failed_stage_shows_its_reason_in_the_row(page: Any, seed: Seeder, width: int) -> None:
    await _seed_files(seed)
    await page.set_viewport_size({"width": width, "height": 1000})
    await open_shell(page, "/s/files")
    reason = page.locator('[data-failure-reason="metadata"]')
    assert await reason.is_visible()
    assert await reason.inner_text() == "Metadata failed: Synthetic tag block unreadable"
    assert await page.locator('[data-failure-reason="analyze"]').inner_text() == "Analyze failed: Synthetic decoder stall"
    retry = page.get_by_role("button", name="Retry Metadata for this file", exact=True)
    assert await retry.is_visible()
    box = await retry.bounding_box()
    assert box is not None and box["width"] >= 24 and box["height"] >= 24


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1440])
async def test_files_has_no_axe_wcag_a_or_aa_violation(page: Any, seed: Seeder, width: int, theme: str) -> None:
    """The review's own scan: axe-core with the WCAG 2 A and AA tags, on the Files workspace."""
    await _seed_files(seed)
    await page.set_viewport_size({"width": width, "height": 1000})
    await page.add_init_script(f"localStorage.setItem('phaze-theme', '{theme}')")
    await open_shell(page, "/s/files")
    await page.wait_for_function("t => document.documentElement.classList.contains('dark') === (t === 'dark')", arg=theme)

    violations = await run_axe(page, include="#stage-workspace", tags=WCAG_TAGS)
    assert violations == [], f"/s/files at {width} ({theme}) has WCAG A/AA violations:\n{describe(violations)}"


async def test_the_card_layout_keeps_table_semantics_in_the_accessibility_tree(page: Any, seed: Seeder) -> None:
    """A CSS display change can strip table roles; the card layout must still be a table of rows and cells."""
    await _seed_files(seed)
    await page.set_viewport_size({"width": 390, "height": 1000})
    await open_shell(page, "/s/files")
    table = page.get_by_role("table", name="Files and pipeline stage status")
    assert await table.count() == 1
    rows = table.get_by_role("row")
    assert await rows.count() >= 9
    assert await table.get_by_role("columnheader", name="Metadata").count() == 1
    row = table.get_by_role("row", name=f"Open details for {LONG_NAME}")
    assert await row.get_by_role("cell").count() == 9
    assert await row.get_by_role("img", name="Metadata: not started").count() == 1
    snapshot = await page.locator("table.files-matrix").aria_snapshot()
    assert "- table" in snapshot and "- row" in snapshot and "- cell" in snapshot
