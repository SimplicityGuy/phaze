"""Approve this folder in a real browser (phaze-5wxqa): phaze's own dialog, one press, and a list that scrolls.

The dialog opens from the folder's heading, lists every file (the ones below 90% marked and counted), and asks once.
Cancel and Escape send nothing and give focus back to the button. On a phone the list scrolls between a heading and a
confirm button that both stay on screen, by touch or by keyboard.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from tests.browser.helpers import open_shell, swap_settles


if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from playwright.async_api import Page

    from tests.browser.seed import Seeder


pytestmark = pytest.mark.browser

FOLDER = "Festival/2023 Tent Two"
_DIALOG = "#changes-folder-dialog"


async def _in_viewport(page: Any, selector: str) -> bool:
    return bool(
        await page.evaluate(
            """(selector) => { const r = document.querySelector(selector).getBoundingClientRect();
                 return r.top >= 0 && r.left >= 0 && r.bottom <= window.innerHeight && r.right <= window.innerWidth; }""",
            selector,
        )
    )


async def test_the_folder_dialog_lists_every_file_asks_once_and_approves_them(page: Page, seed: Seeder) -> None:
    low = await seed.proposal(filename="<set-01>.mp3", confidence=0.42, proposed_path=FOLDER)
    high = await seed.proposal(filename="<set-02>.mp3", confidence=0.97, proposed_path=FOLDER)
    other = await seed.proposal(filename="<set-03>.mp3", confidence=0.5, proposed_path="Elsewhere")
    patches: list[str] = []
    page.on("request", lambda request: patches.append(request.url) if request.method == "PATCH" else None)
    await open_shell(page, "/s/rename?status=needs_review&group=folder")
    button = page.locator(f'[data-changes-group-bar]:has(h3:has-text("{FOLDER}")) [data-folder-approve]')
    await button.click()
    dialog = page.locator(_DIALOG)
    await dialog.wait_for(state="visible")
    assert (await dialog.locator("[data-folder-heading]").inner_text()).strip().lower() == "approve 2 files in this folder? 1 below 90%"
    assert sorted(await dialog.locator("[data-folder-row]").evaluate_all("els => els.map(el => el.dataset.folderRow)")) == sorted(
        [str(low.id), str(high.id)]
    )
    assert await page.evaluate("document.activeElement.textContent.trim()") == "Cancel"

    await page.keyboard.press("Escape")
    await dialog.wait_for(state="hidden")
    assert patches == []
    await page.wait_for_function("() => document.activeElement && document.activeElement.matches('[data-folder-approve]')")

    await button.click()
    await dialog.wait_for(state="visible")
    async with swap_settles(page):
        await dialog.get_by_role("button", name="Approve these 2 files", exact=True).click()
    assert len(patches) == 1 and "/proposals/folder/approve?" in patches[0]
    await page.get_by_text(f"Approved 2 files in {FOLDER}.", exact=False).wait_for()
    assert await page.get_by_role("button", name="Undo this approval batch", exact=True).is_visible()
    assert await page.locator(f"#rename-row-{low.id}").count() == 0
    assert await page.locator(f"#rename-row-{other.id}").count() == 1
    assert await page.locator(_DIALOG).count() == 0, "the list swap removed the dialog with the list"


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
async def test_a_long_folder_scrolls_inside_the_dialog_with_the_count_and_the_button_in_view(
    page_at: Callable[..., AbstractAsyncContextManager[Page]], seed: Seeder, viewport: str
) -> None:
    for index in range(60):
        await seed.proposal(filename=f"<set-{index:02d}>.mp3", confidence=0.5 + index / 200, proposed_path=FOLDER)
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=needs_review&group=folder")
        await page.locator("[data-folder-approve]").first.click()
        dialog = page.locator(_DIALOG)
        await dialog.wait_for(state="visible")
        confirm = f"{_DIALOG} [data-folder-approve-form] button"
        assert await _in_viewport(page, f"{_DIALOG} [data-folder-heading]")
        assert await _in_viewport(page, confirm)
        listing = page.locator(f"{_DIALOG} [data-folder-list]")
        assert await listing.evaluate("el => el.scrollHeight > el.clientHeight"), "60 files do not fit: the list must scroll"
        await listing.focus()
        await page.keyboard.press("End")
        await page.wait_for_function(
            f"() => {{ const el = document.querySelector('{_DIALOG} [data-folder-list]'); return el.scrollTop > 0 && el.scrollTop + el.clientHeight >= el.scrollHeight - 2; }}"
        )
        last = page.locator(f"{_DIALOG} [data-folder-row]").last
        assert await last.evaluate(
            "el => { const r = el.getBoundingClientRect(), box = el.closest('[data-folder-list]').getBoundingClientRect(); return r.bottom <= box.bottom + 1 && r.top >= box.top; }"
        ), "the last file is reached by keyboard, inside the list"
        assert await _in_viewport(page, f"{_DIALOG} [data-folder-heading]")
        assert await _in_viewport(page, confirm)
        assert (await page.locator(confirm).inner_text()).strip().lower() == "approve these 60 files"


_HOSTILE_FOLDER = "Live \"'><script>alert(1)</script> @click=alert(2) x-on:click=alert(3) {{ 7*7 }} \u202eowt"
_HOSTILE_FILE = "\"'><img src=x onerror=alert(4)> @click=alert(5) {{ 7*7 }} \u202e3pm.kcatta.mp3"


async def test_hostile_folder_and_file_names_are_only_text_in_the_dialog(page: Page, seed: Seeder) -> None:
    """Quotes, tags, Alpine and attribute characters and a right-to-left mark in a folder or a file name run nothing and read as stored."""
    blocked = await seed.proposal(filename="<set-01>.mp3", confidence=0.5, proposed_path=_HOSTILE_FOLDER)
    named = await seed.proposal(filename=_HOSTILE_FILE, confidence=0.5, proposed_path="Calm", proposed_filename="Calm.mp3")
    alerts: list[str] = []
    page.on("dialog", lambda dialog: (alerts.append(dialog.message), dialog.dismiss()))
    await open_shell(page, "/s/rename?status=needs_review&group=folder")

    await page.locator("[data-changes-group-bar] [data-folder-approve]").first.wait_for()
    bars = page.locator("[data-changes-group-bar]")
    hostile_bar = bars.filter(has=page.locator("h3", has_text="alert(1)"))
    await hostile_bar.locator("[data-folder-approve]").click()
    dialog = page.locator(_DIALOG)
    await dialog.wait_for(state="visible")
    assert await dialog.locator("[data-folder-name]").inner_text() == _HOSTILE_FOLDER
    assert (await dialog.locator("[data-folder-heading]").inner_text()).strip().lower() == "no file in this folder can be approved together"
    assert await dialog.locator(f'[data-folder-excluded="{blocked.id}"] [data-folder-reason]').inner_text() != ""
    assert await dialog.locator("script, img").count() == 0
    await page.keyboard.press("Escape")
    await dialog.wait_for(state="hidden")

    await bars.filter(has=page.locator("h3", has_text="Calm")).locator("[data-folder-approve]").click()
    await dialog.wait_for(state="visible")
    assert await dialog.locator(f'[data-folder-row="{named.id}"] bdi').first.inner_text() == _HOSTILE_FILE
    async with swap_settles(page):
        await dialog.get_by_role("button", name="Approve this 1 file", exact=True).click()
    await page.get_by_text("Approved 1 file in Calm.", exact=False).wait_for()
    assert alerts == [], "no name ran as code"
    assert await page.evaluate("document.querySelectorAll('img[src=x]').length") == 0


async def test_a_result_that_left_a_file_unapproved_stays_until_dismissed(page: Page, seed: Seeder) -> None:
    """The plain "Approved N files" goes after 5 s; a sentence naming files that were not approved stays until Dismiss."""
    from sqlalchemy import update

    from phaze.models.proposal import RenameProposal

    steady = await seed.proposal(filename="<set-01>.mp3", confidence=0.5, proposed_path=FOLDER, proposed_filename="Steady.mp3")
    moved = await seed.proposal(filename="<set-02>.mp3", confidence=0.5, proposed_path=FOLDER, proposed_filename="Seen.mp3")
    await open_shell(page, "/s/rename?status=needs_review&group=folder")
    await page.locator(f'[data-changes-group-bar]:has(h3:has-text("{FOLDER}")) [data-folder-approve]').click()
    dialog = page.locator(_DIALOG)
    await dialog.wait_for(state="visible")
    await seed.session.execute(update(RenameProposal).where(RenameProposal.id == moved.id).values(proposed_filename="Unseen.mp3"))
    await seed.session.commit()
    async with swap_settles(page):
        await dialog.get_by_role("button", name="Approve these 2 files", exact=True).click()
    notice = page.locator("[data-action-stays]")
    await notice.wait_for()
    assert "changed after you saw the list: <set-02>.mp3" in await notice.inner_text()
    await page.wait_for_timeout(6_000)
    assert await notice.is_visible(), "still there after the 5 seconds a plain result gets"
    await notice.get_by_role("button", name="Dismiss", exact=True).click()
    assert await page.locator("[data-action-stays]").count() == 0
    assert await page.locator(f"#rename-row-{steady.id}").count() == 0


async def test_a_second_failure_of_the_same_form_replaces_the_first_box_and_speaks_again(page: Page, seed: Seeder) -> None:
    """phaze-hkbaq: after a 409 ("Press Approve again") a second press that gets no answer must NOT keep the old sentence."""
    await seed.proposal(filename="<set-01>.mp3", confidence=0.97, proposed_path=FOLDER)
    answers: list[str] = []

    async def answer(route: Any) -> None:
        if not answers:
            answers.append("409")
            await route.fulfill(status=409, content_type="application/json", body='{"detail": "Nothing was approved. Press Approve again."}')
        else:
            answers.append("none")
            await route.abort("failed")

    await page.route("**/proposals/folder/approve?*", answer)
    await open_shell(page, "/s/rename?status=needs_review&group=folder")
    await page.locator(f'[data-changes-group-bar]:has(h3:has-text("{FOLDER}")) [data-folder-approve]').click()
    dialog = page.locator(_DIALOG)
    await dialog.wait_for(state="visible")
    confirm = dialog.get_by_role("button", name="Approve this 1 file", exact=True)
    await confirm.click()
    box = page.locator("[data-action-failure]")
    await box.get_by_text("Nothing was approved. Press Approve again.").wait_for()
    assert await box.count() == 1
    first = await box.element_handle()

    await confirm.click()
    await page.get_by_text("it is not known how many of these were saved", exact=False).wait_for()
    assert answers == ["409", "none"]
    assert await box.count() == 1, "one failure box, not two"
    assert "nothing was approved" not in (await box.inner_text()).lower(), "the old, possibly false sentence is gone"
    assert not await first.evaluate("el => el.isConnected"), "a NEW alert element replaced the old one, so it is read out again"
    assert await box.get_attribute("role") == "alert"
