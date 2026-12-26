"""phaze-8p487: the Duplicates page's Resolved tab in a real browser.

The server tests (``tests/review/capabilities/dedupe/test_resolved_tab.py``) prove what each response
says. What only a browser shows: that the row's Undo really posts and the restored card lands where the
row was, that the swapped-in card is live (Alpine radios and the htmx review form both work, with no
console error), that a refused undo's reasons appear in place of the row, that long paths wrap at phone
width, and that the tab passes axe's WCAG 2 A/AA rules in both themes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import update

from phaze.models.file import FileRecord
from tests.browser.axe import WCAG_TAGS, describe, run_axe
from tests.browser.helpers import click_swap, open_shell
from tests.browser.seed import _sha256


if TYPE_CHECKING:
    from tests.browser.seed import Seeder


pytestmark = pytest.mark.browser

# A long, unbroken folder name: the shape that pushes a phone layout sideways if a path does not wrap.
_LONG_FOLDER = "a-very-long-folder-name-without-any-spaces-" + "x" * 90


def _collect_errors(page: Any, sink: list[str]) -> None:
    page.on("console", lambda message: sink.append(message.text) if message.type == "error" else None)
    page.on("pageerror", lambda exc: sink.append(str(exc)))


async def _group(seed: Seeder, count: int = 3) -> list[FileRecord]:
    """``count`` copies of one file, same name, long distinct folders; the first has the best bitrate."""
    shared = _sha256()
    files: list[FileRecord] = []
    for index in range(count):
        record = await seed.file(filename="<set-01>.mp3", sha256=shared, subdirectory=f"{_LONG_FOLDER}-{index}")
        await seed.metadata(record, bitrate=320_000 - index * 64_000, title="Example Title")
        files.append(record)
    return files


async def _resolve_in_ui(page: Any, group_hash: str) -> None:
    await open_shell(page, "/s/dedupe")
    await click_swap(page, f"#dupe-group-{group_hash} button[type=submit]")  # review
    await click_swap(page, f"#dupe-group-{group_hash} button[type=submit]")  # confirm
    await page.locator(f"#group-{group_hash}").wait_for()


async def test_resolve_reload_undo_on_the_resolved_tab_brings_a_live_group_back(page: Any, seed: Seeder) -> None:
    """(1) resolve, reload, open Resolved, press Undo: the group is back on Open, live, with no console error."""
    files = await _group(seed)
    group_hash = files[0].sha256_hash
    errors: list[str] = []
    _collect_errors(page, errors)

    await _resolve_in_ui(page, group_hash)
    await page.reload(wait_until="domcontentloaded")
    await open_shell(page, "/s/dedupe")
    await click_swap(page, 'nav[aria-label="Duplicate groups"] a:has-text("Resolved")')
    assert page.url.endswith("/s/dedupe?view=resolved"), page.url

    row = page.locator(f"#resolved-group-{files[0].id}")
    await row.wait_for()
    assert files[0].current_path in await row.inner_text()
    await page.get_by_role("button", name="Undo", exact=True).wait_for()
    await click_swap(page, f"#resolved-group-{files[0].id} [data-dedupe-undo] button")

    card = page.locator(f"#dupe-group-{group_hash}")
    await card.wait_for()
    assert "2 files restored" in await card.inner_text()
    assert await page.locator(f"#resolved-group-{files[0].id}").count() == 0, "the row was not replaced by the restored card"

    # The swapped-in card is live: Alpine moves "pending keeper" with the radio, and htmx posts its review.
    other = files[2]
    await card.locator(f'input[type=radio][value="{other.id}"]').check()
    other_label = card.locator("label").filter(has=page.locator(f'input[value="{other.id}"]'))
    await other_label.get_by_text("pending keeper").wait_for(state="visible")
    await click_swap(page, f"#dupe-group-{group_hash} button[type=submit]")
    confirm = page.locator(f"#dupe-group-{group_hash}")
    assert other.current_path in await confirm.locator("[data-dedupe-keeper-path]").inner_text()

    # And the group is back on the Open tab.
    await open_shell(page, "/s/dedupe")
    assert await page.locator(f"#dupe-group-{group_hash}").count() == 1
    assert errors == [], f"console errors: {errors}"


async def test_a_refused_undo_shows_its_reasons_where_the_row_was(page: Any, seed: Seeder) -> None:
    """(2) a copy's content changes after the tab rendered; Undo is refused and says why, in place."""
    files = await _group(seed, count=2)
    group_hash, keeper, copy = files[0].sha256_hash, files[0], files[1]
    await _resolve_in_ui(page, group_hash)
    await open_shell(page, "/s/dedupe?view=resolved")
    await page.locator(f"#resolved-group-{keeper.id} [data-dedupe-undo] button:not([disabled])").wait_for()

    await seed.session.execute(update(FileRecord).where(FileRecord.id == copy.id).values(sha256_hash=_sha256()))
    await seed.session.commit()

    await click_swap(page, f"#resolved-group-{keeper.id} [data-dedupe-undo] button")
    refusal = page.locator(f"#group-{group_hash} [role=alert]")
    await refusal.wait_for()
    text = await refusal.inner_text()
    assert "Undo refused" in text and copy.current_path in text, text
    assert await page.locator(f"#resolved-group-{keeper.id}").count() == 0, "the reasons did not replace the row"


@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_the_resolved_tab_wraps_long_paths_at_phone_width_and_passes_wcag_aa(open_page: Any, seed: Seeder, theme: str) -> None:
    """(3) at 390 wide nothing scrolls sideways, and axe's WCAG 2 A/AA tags find nothing on the tab."""
    files = await _group(seed)
    seeded_page = await open_page("desktop")
    await _resolve_in_ui(seeded_page, files[0].sha256_hash)

    page = await open_page("phone", theme=theme)
    await open_shell(page, "/s/dedupe?view=resolved")
    await page.wait_for_function("t => document.documentElement.classList.contains('dark') === (t === 'dark')", arg=theme)
    await page.locator(f"#resolved-group-{files[0].id}").wait_for()

    overflow = await page.evaluate(
        """() => {
            const doc = document.documentElement;
            window.scrollTo(9999, 0);
            const scrolled = window.scrollX;
            window.scrollTo(0, 0);
            // Both shapes: a box past the viewport edge, and text spilling out of its own box (which
            // a parent's width cap hides from getBoundingClientRect but not from the operator).
            const wide = [...document.querySelectorAll('#dedupe-resolved-list *')]
                .filter(el => el.getBoundingClientRect().right > doc.clientWidth + 1 || el.scrollWidth > el.clientWidth + 1)
                .map(el => el.tagName.toLowerCase() + '.' + (el.className || '').toString().slice(0, 60));
            return { area: doc.scrollWidth - doc.clientWidth, scrolled, wide: wide.slice(0, 5) };
        }"""
    )
    assert overflow["scrolled"] == 0 and overflow["wide"] == [], f"the Resolved tab scrolls sideways at 390px: {overflow}"

    violations = await run_axe(page, include="#stage-workspace", tags=WCAG_TAGS)
    assert violations == [], f"Resolved tab ({theme}) WCAG 2 A/AA violations:\n{describe(violations)}"
