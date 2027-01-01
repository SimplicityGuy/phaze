"""phaze-jep00: a Changes Review row is easy to read and shows its evidence, at 390, 768 and 1440 px.

The server suite (``tests/review/capabilities/changes/test_row_evidence.py``) proves what the row's HTML says. This file
holds what only a browser shows: the old name is on screen once, the full new path is laid out whole at every width
(also with right-to-left text beside Latin), the evidence and the File record button are visible and the button opens
the record, the model's own reading is never on screen, a field's error goes when the field is typed in, and Edit's
controls (cloned into a row from the list's one copy) work after a row swap and after the browser's Back.

Button heights are not asserted anywhere here: on a phone or a touch screen buttons grow to 44 px, and none of these
checks depends on how tall they are.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest

from tests.browser.conftest import VIEWPORTS
from tests.browser.helpers import open_shell, swap_settles


pytestmark = pytest.mark.browser


if TYPE_CHECKING:
    from playwright.async_api import Locator, Page

    from phaze.models.proposal import RenameProposal
    from tests.browser.seed import Seeder


_RTL_NAME = "فيروز - Live at Amet 2019 - שלום.mp3"
_LONG_FOLDER = "Dolor Sit Amet Consectetur Adipiscing Elit/2019 Amet Festival Mainstage Sunday Evening Recording/Sets and Encores"
_MODEL_ONLY = {"artist": "Model Only Artist", "date": "1999-12-31", "event_name": "Model Only Event"}
_INPUT = {"tags": {"artist": "Tag Artist", "title": "Sunrise", "album": None, "year": 2019, "genre": None, "raw_tags": {}}}


async def _with_evidence(seed: Seeder, proposal: RenameProposal, *, context: dict[str, Any] | None = None) -> RenameProposal:
    proposal.context_used = context if context is not None else {**_MODEL_ONLY, "input_context": _INPUT}
    proposal.reason = "The model says the tags agree."
    await seed.session.commit()
    await seed.session.refresh(proposal)
    return proposal


async def _overflows(locator: Locator) -> bool:
    return bool(await locator.evaluate("el => el.scrollWidth > el.clientWidth + 1"))


@pytest.mark.parametrize("viewport", ["phone", "tablet", "desktop"])
async def test_the_row_shows_the_old_name_once_the_whole_new_path_and_its_evidence(page_at: Any, seed: Seeder, viewport: str) -> None:
    proposal = await _with_evidence(
        seed, await seed.proposal(filename="tag-artist_sunrise_2019_FINAL.mp3", proposed_filename=_RTL_NAME, proposed_path=_LONG_FOLDER)
    )
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=all")
        row = page.locator(f"#rename-row-{proposal.id}")
        await row.wait_for(state="visible")
        text = await row.inner_text()
        assert text.count("tag-artist_sunrise_2019_FINAL.mp3") == 1, text

        destination = row.locator("[data-row-destination]")
        path = await destination.inner_text()
        assert path.endswith(f"/{_LONG_FOLDER}/{_RTL_NAME}"), path
        assert await destination.is_visible()
        assert await destination.evaluate("el => getComputedStyle(el).textOverflow") != "ellipsis"
        assert not await _overflows(destination), "the new path must wrap, never be cut"
        assert not await _overflows(row)
        box = await destination.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= VIEWPORTS[viewport]["width"] + 1
        # Each name and path is isolated from its neighbours' direction, so right-to-left text cannot reorder the arrow.
        assert await row.locator('[data-diff-side="after"]').get_attribute("dir") == "auto"
        assert await destination.evaluate("el => el.tagName") == "BDI"
        assert await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1

        evidence = row.locator("[data-row-evidence]")
        assert await evidence.is_visible()
        assert "what the file's own tags say, not checked" in await evidence.inner_text()
        record = row.get_by_role("button", name="File record for tag-artist_sunrise_2019_FINAL.mp3", exact=True)
        assert await record.is_visible()
        # The model's own reading is never on screen; its sentence is labelled as the model's, outside the evidence.
        page_text = await page.locator("#stage-workspace").inner_text()
        for model_value in _MODEL_ONLY.values():
            assert model_value not in page_text
        assert "The model says" not in await evidence.inner_text()
        assert (await row.locator("[data-row-reason]").inner_text()).startswith("The model's reason:")

        await record.click()
        await page.wait_for_function(
            "() => [...document.querySelectorAll('#record-body, #record-dock-body')].some(host => host.checkVisibility() && host.querySelector('h2'))"
        )


async def test_a_row_with_no_saved_inputs_says_so(page: Page, seed: Seeder) -> None:
    proposal = await _with_evidence(seed, await seed.proposal(filename="no-inputs.mp3"), context=_MODEL_ONLY)
    await open_shell(page, "/s/rename?status=all")
    evidence = page.locator(f"#rename-row-{proposal.id} [data-row-evidence]")
    assert "No evidence was saved with this proposal." in await evidence.inner_text()
    assert "Model Only Artist" not in await page.locator("#stage-workspace").inner_text()


async def test_typing_in_a_field_clears_its_error(page: Page, seed: Seeder) -> None:
    """Review R2 F12: the error used to stay until the next Save, beside a name that no longer had the fault."""
    proposal = await seed.proposal(filename="typed.mp3", proposed_filename="Typed.mp3", proposed_path="organized/typed")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    await row.get_by_role("button", name="EDIT", exact=True).click()
    name = row.get_by_label("New file name for typed.mp3", exact=True)
    folder = row.locator('input[name="proposed_path"]')
    for field, value, error_id in (
        (name, "a/b.mp3", f"edit-filename-error-{proposal.id}"),
        (folder, "../outside", f"edit-folder-error-{proposal.id}"),
    ):
        await field.fill(value)
        async with page.expect_response(lambda response: urlsplit(response.url).path == f"/proposals/{proposal.id}/edit") as result:
            await row.get_by_role("button", name="SAVE EDIT", exact=True).click()
        assert (await result.value).status == 400
        error = row.locator(f"#{error_id}")
        await error.wait_for(state="visible")
        assert await field.get_attribute("aria-invalid") == "true"
        # The caret to the end by script: "End" does not move it in a macOS text field.
        await field.evaluate("el => { el.focus(); el.setSelectionRange(el.value.length, el.value.length); }")
        await field.press("Backspace")
        await error.wait_for(state="hidden")
        assert await field.get_attribute("aria-invalid") == "false"
        await field.fill("Typed.mp3" if field is name else "organized/typed")


async def test_edit_works_in_two_rows_at_once_after_a_row_swap_and_after_back(page: Page, seed: Seeder) -> None:
    """Edit's controls are cloned into a row from the list's one copy; each clone must be the row's own."""
    first = await seed.proposal(filename="first.mp3", proposed_filename="First.mp3", proposed_path="organized/first")
    second = await seed.proposal(filename="second.mp3", proposed_filename="Second.mp3", proposed_path="organized/second")
    third = await seed.proposal(filename="third.mp3", proposed_filename="Third.mp3", proposed_path="organized/third")
    # With the threshold already in the URL: the list writes it there itself (history.replaceState, which htmx does not
    # see), and without it htmx files its copy under the older URL, so Back would fetch the page fresh instead.
    await open_shell(page, "/s/rename?status=all&threshold=90")
    rows = {proposal.id: page.locator(f"#rename-row-{proposal.id}") for proposal in (first, second, third)}

    for proposal in (first, second):
        await rows[proposal.id].get_by_role("button", name="EDIT", exact=True).click()
        await rows[proposal.id].locator('input[name="proposed_path"]').wait_for(state="visible")
    for name in ("first.mp3", "second.mp3"):
        assert await page.get_by_label(f"New file name for {name}", exact=True).count() == 1
        assert await page.get_by_label(f"Destination folder for {name}, relative to", exact=False).count() == 1
    ids = await page.locator("#stage-workspace [id]").evaluate_all("els => els.map(el => el.id)")
    assert len(ids) == len(set(ids)), "two open rows must not share an id"
    await page.get_by_label("New file name for first.mp3", exact=True).fill("Kept While Another Row Changes.mp3")

    # Another row refreshes (its own swap): the open row keeps what was typed.
    async with swap_settles(page):
        await rows[third.id].get_by_role("button", name="APPROVE", exact=True).click()
    await rows[third.id].get_by_role("button", name="UNDO", exact=True).wait_for()
    assert await page.get_by_label("New file name for first.mp3", exact=True).input_value() == "Kept While Another Row Changes.mp3"

    # A saved row is a swapped-in row; its Edit still works.
    async with swap_settles(page):
        await rows[second.id].get_by_role("button", name="SAVE EDIT", exact=True).click()
    await rows[second.id].get_by_role("button", name="EDIT", exact=True).click()
    assert await page.get_by_label("New file name for second.mp3", exact=True).input_value() == "Second.mp3"

    # Leave for another screen with the first row's Edit still open, and come back with the browser's Back. htmx restores
    # the page from its history, as HTML, so the row comes back holding the cloned controls while its new component starts
    # closed: the controls must not show beside APPROVE.
    await page.locator('a[href="/s/summary"]').first.click()
    await page.wait_for_url("**/s/summary**")
    restores: list[str] = []
    page.on("request", lambda request: restores.append(request.url) if request.headers.get("hx-history-restore-request") else None)
    await page.go_back()
    await rows[first.id].wait_for(state="visible")
    assert restores == [], "Back must restore the page from htmx's own copy, or this test proves nothing"
    edit = rows[first.id].get_by_role("button", name="EDIT", exact=True)
    await edit.wait_for(state="visible")
    assert await rows[first.id].get_by_role("button", name="APPROVE", exact=True).is_visible()
    assert await rows[first.id].locator('input[name="proposed_path"], [data-review-action="save-edit"]').count() == 0
    await edit.click()
    field = page.get_by_label("New file name for first.mp3", exact=True)
    await field.wait_for(state="visible")
    await field.fill("After Back.mp3")
    assert await page.evaluate("typeof window.phazeReviewRow") == "function"
    await rows[first.id].get_by_role("button", name="DISCARD", exact=True).click()
    await field.wait_for(state="detached")


@pytest.mark.parametrize("status", [404, 500])
async def test_a_failed_file_record_is_said_in_the_record_panel_and_never_as_a_refused_review(page: Page, seed: Seeder, status: int) -> None:
    """htmx events bubble: a failed GET /record reached the row's refusal handler and read as 'Review could not be confirmed'."""
    proposal = await seed.proposal(filename="record-fails.mp3", proposed_filename="Record Fails.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")

    async def answer(route: Any) -> None:
        if status == 404:
            # The real route's answer for a file that is gone (the real 404 fragment).
            parts = urlsplit(route.request.url)
            await route.continue_(url=f"{parts.scheme}://{parts.netloc}/record/00000000-0000-4000-8000-000000000000")
        else:
            await route.fulfill(status=500, body="Internal Server Error", content_type="text/plain")

    await page.route("**/record/*", answer)
    async with page.expect_response(lambda response: urlsplit(response.url).path.startswith("/record/")) as result:
        await row.get_by_role("button", name="File record for record-fails.mp3", exact=True).click()
    assert (await result.value).status == status
    panel = page.get_by_role("dialog")
    if status == 404:
        not_found = panel.locator("[data-record-not-found]")
        await not_found.wait_for(state="visible")
        assert "that file no longer exists." in (await not_found.inner_text()).lower()
    else:
        failure = panel.locator("[data-record-failure]")
        await failure.wait_for(state="visible")
        assert "could not be loaded: phaze answered with error 500" in await failure.inner_text()
        assert await failure.get_by_role("alert").count() == 1
    # The row decided nothing, so it says nothing: no refusal line, no generic action box.
    assert not await row.locator("[data-row-action-error]").is_visible()
    assert "Review could not be confirmed" not in await page.locator("body").inner_text()
    assert await page.locator("[data-action-failure]").count() == 0

    # A real refusal of the row's own action still shows on the row.
    await page.unroute("**/record/*")
    await page.keyboard.press("Escape")
    await page.route(f"**/proposals/{proposal.id}/approve*", lambda route: route.fulfill(status=409, json={"detail": "This proposal changed."}))
    await row.get_by_role("button", name="APPROVE", exact=True).click()
    await row.locator("[data-row-action-error]").wait_for(state="visible")
    assert await row.locator("[data-row-action-error]").inner_text() == "This proposal changed."
