"""phaze-0dt94: Changes Review grouped by destination folder, and a file's proposal opened straight from its record.

Real-browser half of ``tests/review/capabilities/changes/test_group_and_file.py``: a heading is not a row for J/K,
the keys, focus and Z keep working between headings, the heading's count is live after a decision, grouping is in the URL
(reload, Back), and the file view hides bulk approval, names its tab, and Back from it returns to the record.
Run at 390 px and 1440 px.
"""

from __future__ import annotations

from typing import Any

import pytest

from phaze.models.proposal import ProposalStatus
from tests.browser.helpers import confirm_bulk_approval, open_shell, swap_settles


pytestmark = pytest.mark.browser


async def focused(page: Any, row_id: str) -> None:
    await page.wait_for_function("id => document.activeElement.id === id && document.getElementById(id).dataset.reviewFocused === 'true'", arg=row_id)


async def _seed_folders(seed: Any) -> None:
    for folder, count in (("Alpha", 3), ("Beta", 2)):
        for index in range(count):
            await seed.proposal(filename=f"{folder.lower()}-{index}.mp3", proposed_path=folder, confidence=0.5 + index / 100)


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
async def test_headings_are_real_headings_and_not_rows_for_the_keys(page_at: Any, seed: Any, viewport: str) -> None:
    await _seed_folders(seed)
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=needs_review&group=folder")
        headings = await page.locator("h3[data-changes-group]").evaluate_all("els => els.map(el => el.textContent.replace(/\\s+/g, ' ').trim())")
        assert len(headings) == 2 and headings[0].endswith("/Alpha 3 decisions") and headings[1].endswith("/Beta 2 decisions")
        assert await page.get_by_role("heading", name="Alpha", exact=False).count() >= 1
        rows = await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.id)")
        assert len(rows) == 5
        writes: list[Any] = []
        page.on("request", lambda request: writes.append(request) if request.method == "PATCH" else None)
        # j walks the rows only: from the last Alpha row it lands on the first Beta row, never on the heading between.
        await page.locator(f"#{rows[0]}").focus()
        for expected in rows[1:]:
            await page.keyboard.press("j")
            await focused(page, expected)
        for expected in reversed(rows[:-1]):
            await page.keyboard.press("k")
            await focused(page, expected)
        assert not writes
        assert await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
async def test_decisions_keep_working_between_headings_and_the_heading_count_follows(page_at: Any, seed: Any, viewport: str) -> None:
    await _seed_folders(seed)
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=needs_review&group=folder")
        rows = await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.id)")
        await page.locator(f"#{rows[2]}").focus()
        await focused(page, rows[2])
        # The last Alpha row, approved with A: focus moves to the next ROW (the first Beta row), across a heading.
        async with swap_settles(page):
            await page.keyboard.press("a")
        await focused(page, rows[3])
        # The refresh is debounced; the Alpha heading then reads the live whole-folder count under this tab: 2.
        await page.wait_for_function("() => document.querySelector('h3[data-changes-group] [data-group-count]').textContent.trim() === '2 decisions'")
        assert (await page.locator("h3[data-changes-group] [data-group-count]").nth(1).inner_text()).strip() == "2 decisions"
        async with swap_settles(page):
            await page.keyboard.press("z")
        await page.wait_for_function("() => document.querySelector('h3[data-changes-group] [data-group-count]').textContent.trim() === '3 decisions'")
        await focused(page, rows[3])


async def test_a_count_that_reaches_zero_reads_zero_while_its_rows_stay(page_at: Any, seed: Any) -> None:
    await seed.proposal(filename="solo.mp3", proposed_path="Alpha")
    async with page_at(viewport="desktop") as page:
        await open_shell(page, "/s/rename?status=needs_review&group=folder")
        row = await page.locator("[data-review-row]").first.get_attribute("id")
        async with swap_settles(page):
            await page.click(f"#{row} [data-review-action=approve]")
        await page.wait_for_function("() => document.querySelector('[data-group-count]').textContent.trim() === '0 decisions'")
        assert await page.locator(f"#{row}").count() == 1


async def test_grouping_is_in_the_url_and_survives_reload_back_the_pager_and_a_sort_change(page_at: Any, seed: Any) -> None:
    for index in range(30):
        await seed.proposal(filename=f"alpha-{index:02d}.mp3", proposed_path="Alpha", confidence=0.5 + index / 1000)
    async with page_at(viewport="desktop") as page:
        await open_shell(page, "/s/rename?status=needs_review&page_size=25")
        assert await page.locator("h3[data-changes-group]").count() == 0
        async with swap_settles(page):
            await page.check("#changes-group")
        assert "group=folder" in page.url
        assert await page.locator("h3[data-changes-group]").count() == 1
        async with swap_settles(page):
            await page.select_option("#changes-sort", "name")
        assert "group=folder" in page.url and await page.locator("h3[data-changes-group]").count() == 1
        async with swap_settles(page):
            await page.click("nav[aria-label='Changes Review pages'] a[href*='page=2']")
        assert "group=folder" in page.url and "page=2" in page.url
        assert "continued from the previous page" in await page.locator("[data-group-split]").inner_text()
        await page.reload()
        await page.wait_for_selector("h3[data-changes-group]")
        assert "continued from the previous page" in await page.locator("[data-group-split]").inner_text()
        await page.go_back()
        await page.wait_for_selector("h3[data-changes-group]")
        assert "group=folder" in page.url and "continues on the next page" in await page.locator("[data-group-split]").inner_text()


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
async def test_the_file_view_from_a_record_names_its_tab_hides_bulk_and_back_returns_to_the_record(page_at: Any, seed: Any, viewport: str) -> None:
    proposal = await seed.proposal(filename="rec.mp3", status=ProposalStatus.APPROVED)
    await seed.proposal(filename="other.mp3")
    async with page_at(viewport=viewport) as page:
        await open_shell(page, f"/files/{proposal.file_id}")
        link = page.locator("[data-record-proposal-link]")
        await link.wait_for()
        record_url = page.url
        await link.click()
        await page.wait_for_selector("[data-changes-file-notice]")
        assert f"file={proposal.file_id}" in page.url
        assert await page.locator("[data-review-row]").count() == 1
        assert "Approved" in await page.locator("[data-changes-file-tab]").inner_text()
        assert await page.locator("#changes-bulk-toggle, #changes-bulk-panel, input[id^=changes-select-], #tag-changes-heading").count() == 0
        # The row's own Undo (the proposal is approved) keeps working here, and the notice then names the new tab.
        async with swap_settles(page):
            await page.click(f"#rename-row-{proposal.id} [data-review-action=undo]")
        await page.wait_for_function("() => document.querySelector('[data-changes-file-tab]').textContent.includes('Needs Review')")
        await page.go_back()
        await page.wait_for_url(record_url)
        assert await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1


async def test_back_to_the_full_queue_leaves_the_file_view(page_at: Any, seed: Any) -> None:
    proposal = await seed.proposal(filename="rec.mp3")
    await seed.proposal(filename="other.mp3")
    async with page_at(viewport="phone") as page:
        await open_shell(page, f"/s/rename?file={proposal.file_id}")
        async with swap_settles(page):
            await page.click("[data-changes-back-to-queue]")
        assert "file=" not in page.url
        assert await page.locator("[data-review-row]").count() == 2


async def test_a_bulk_approval_and_its_batch_undo_keep_the_grouping(page_at: Any, seed: Any) -> None:
    for folder in ("Alpha", "Beta"):
        await seed.proposal(filename=f"{folder.lower()}.mp3", proposed_path=folder, confidence=0.99)
    async with page_at(viewport="desktop") as page:
        await open_shell(page, "/s/rename?status=all&group=folder&threshold=99")
        assert await page.locator("h3[data-changes-group]").count() == 2
        await page.get_by_role("button", name="Bulk approval", exact=True).click()
        approve = page.get_by_role("button", name="Approve these 2 previewed proposals", exact=True)
        await approve.wait_for()
        await approve.click()
        await confirm_bulk_approval(page)
        await page.get_by_text("2 approved, 0 skipped.", exact=True).wait_for()
        assert await page.locator("h3[data-changes-group]").count() == 2
        assert await page.locator("#changes-group").is_checked()
        page.once("dialog", lambda dialog: dialog.accept())
        await page.get_by_role("button", name="Undo this approval batch", exact=True).click()
        await page.get_by_text("2 reverted, 0 skipped.", exact=False).wait_for()
        assert await page.locator("h3[data-changes-group]").count() == 2
        assert await page.locator("#changes-group").is_checked()
        assert "group=folder" in page.url
