"""phaze-ijym2: Edit on a Changes Review row changes the name AND the folder, saved together.

The server suite proves the route's write; this file holds what only a browser shows: both inputs
are prefilled (the folder RELATIVE, with the scan root as fixed text), Save sends both in one
request with the loaded version, a refused Save keeps what was typed and marks the field at fault,
and Discard puts both inputs back and returns focus to the row.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.browser.helpers import open_shell, swap_settles


pytestmark = pytest.mark.browser


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
async def test_save_sends_name_and_folder_in_one_request_and_the_row_shows_both(page_at: Any, seed: Any, viewport: str) -> None:
    proposal = await seed.proposal(filename="edit-both.mp3", proposed_filename="Old Name.mp3", proposed_path="organized/wrong")
    async with page_at(viewport=viewport) as page:
        await open_shell(page, "/s/rename?status=all")
        row = page.locator(f"#rename-row-{proposal.id}")
        await row.get_by_role("button", name="EDIT", exact=True).click()
        name = row.locator('input[name="proposed_filename"]')
        folder = row.locator('input[name="proposed_path"]')
        await folder.wait_for(state="visible")
        assert await name.input_value() == "Old Name.mp3"
        assert await folder.input_value() == "organized/wrong"
        root = (await row.locator("[data-edit-root]").inner_text()).strip()
        assert root.endswith("/incoming/"), root
        assert await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1

        await name.fill("New Name.mp3")
        await folder.fill("organized/right")
        writes: list[Any] = []
        page.on("request", lambda request: writes.append(request) if request.method == "PATCH" else None)
        async with swap_settles(page):
            await row.get_by_role("button", name="SAVE EDIT", exact=True).click()

        assert len(writes) == 1, "name and folder must be saved by ONE request"
        form = parse_qs(writes[0].post_data, keep_blank_values=True)
        assert form["proposed_filename"] == ["New Name.mp3"]
        assert form["proposed_path"] == ["organized/right"]
        assert form["expected_updated_at"][0]
        text = await row.inner_text()
        assert "New Name.mp3" in text
        assert "organized/right/New Name.mp3" in text
        assert await row.get_by_role("button", name="APPROVE", exact=True).is_visible()


async def test_a_refused_save_keeps_both_inputs_and_marks_the_folder_then_discard_resets_both(page: Any, seed: Any) -> None:
    proposal = await seed.proposal(filename="refused.mp3", proposed_filename="Kept Name.mp3", proposed_path="organized/kept")
    await open_shell(page, "/s/rename?status=all")
    row_id = f"rename-row-{proposal.id}"
    row = page.locator(f"#{row_id}")
    await row.get_by_role("button", name="EDIT", exact=True).click()
    name = row.locator('input[name="proposed_filename"]')
    folder = row.locator('input[name="proposed_path"]')
    await folder.wait_for(state="visible")
    await name.fill("Typed Name.mp3")
    await folder.fill("../outside")

    async with page.expect_response(lambda response: urlsplit(response.url).path == f"/proposals/{proposal.id}/edit") as result:
        await row.get_by_role("button", name="SAVE EDIT", exact=True).click()
    assert (await result.value).status == 400

    folder_error = row.locator(f"#edit-folder-error-{proposal.id}")
    await folder_error.wait_for(state="visible")
    assert "contains '..'" in await folder_error.inner_text()
    assert await folder.get_attribute("aria-invalid") == "true"
    assert await name.get_attribute("aria-invalid") == "false"
    assert not await row.locator(f"#edit-filename-error-{proposal.id}").is_visible()
    assert await name.input_value() == "Typed Name.mp3", "a refused save must keep what was typed"
    assert await folder.input_value() == "../outside"

    await row.get_by_role("button", name="DISCARD", exact=True).click()
    await folder.wait_for(state="detached")
    await page.wait_for_function("id => document.activeElement.id === id", arg=row_id)
    await row.get_by_role("button", name="EDIT", exact=True).click()
    await folder.wait_for(state="visible")
    assert await name.input_value() == "Kept Name.mp3"
    assert await folder.input_value() == "organized/kept"
    assert not await folder_error.is_visible()
    assert await folder.get_attribute("aria-invalid") == "false"


async def test_an_empty_folder_saves_a_rename_in_place(page: Any, seed: Any) -> None:
    proposal = await seed.proposal(filename="in-place.mp3", proposed_filename="In Place.mp3", proposed_path="organized/away")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    await row.get_by_role("button", name="EDIT", exact=True).click()
    folder = row.locator('input[name="proposed_path"]')
    await folder.wait_for(state="visible")
    await folder.fill("")
    async with swap_settles(page):
        await row.get_by_role("button", name="SAVE EDIT", exact=True).click()
    # phaze-jep00 (review R2 F10): a rename in place is said by the folder line, not by a warning.
    await row.locator("[data-row-folders]").get_by_text("(same folder)").wait_for(state="visible")


async def test_saving_one_row_while_another_is_open_sends_only_that_rows_inputs(page: Any, seed: Any) -> None:
    """Every row sits inside the bulk form, which htmx sends with a PATCH; the edit inputs must stay out of it."""
    first = await seed.proposal(filename="first-open.mp3", proposed_filename="First.mp3", proposed_path="organized/first")
    second = await seed.proposal(filename="second-open.mp3", proposed_filename="Second.mp3", proposed_path="organized/second")
    await open_shell(page, "/s/rename?status=all")
    rows = {proposal.id: page.locator(f"#rename-row-{proposal.id}") for proposal in (first, second)}
    for proposal_id, row in rows.items():
        await row.get_by_role("button", name="EDIT", exact=True).click()
        await row.locator('input[name="proposed_path"]').wait_for(state="visible")
        await row.locator('input[name="proposed_filename"]').fill(f"Typed {proposal_id}.mp3")
    writes: list[Any] = []
    page.on("request", lambda request: writes.append(request) if request.method == "PATCH" else None)
    async with swap_settles(page):
        await rows[first.id].get_by_role("button", name="SAVE EDIT", exact=True).click()

    form = parse_qs(writes[0].post_data, keep_blank_values=True)
    assert form["proposed_filename"] == [f"Typed {first.id}.mp3"]
    assert form["proposed_path"] == ["organized/first"]
    assert f"Typed {first.id}.mp3" in await rows[first.id].inner_text()
    assert await rows[second.id].locator('input[name="proposed_filename"]').input_value() == f"Typed {second.id}.mp3", (
        "the other row's edit is untouched"
    )


_LONG_ROOT = "/archive-volume-long-name/archive-volume-long-name/incoming-sets-2026"  # 69 characters


@pytest.mark.parametrize("width", [390, 768, 1440])
async def test_a_long_scan_root_leaves_the_folder_input_usable_at_every_width(page_at: Any, seed: Any, width: int) -> None:
    """A 69-character root once squeezed the folder box to 18 px, clipped past the row's edge, on a 390 px phone."""
    await seed.agent(scan_roots=[_LONG_ROOT])
    record = await seed.file(filename="wide-root.mp3")
    record.current_path = record.original_path = f"{_LONG_ROOT}/inbox/wide-root.mp3"
    await seed.session.commit()
    proposal = await seed.proposal(file=record, proposed_filename="Wide Root.mp3", proposed_path="organized/before")
    async with page_at(viewport="phone" if width == 390 else "desktop") as page:
        await page.set_viewport_size({"width": width, "height": 900})
        await open_shell(page, "/s/rename?status=all")
        row = page.locator(f"#rename-row-{proposal.id}")
        await row.get_by_role("button", name="EDIT", exact=True).click()
        folder = row.locator('input[name="proposed_path"]')
        await folder.wait_for(state="visible")
        assert (await row.locator("[data-edit-root]").inner_text()).strip() == f"{_LONG_ROOT}/"

        box = await folder.bounding_box()
        row_box = await row.bounding_box()
        assert box is not None and row_box is not None
        assert box["width"] >= 150, f"the folder input is {box['width']} px wide at {width} px"
        assert box["x"] >= row_box["x"] and box["x"] + box["width"] <= row_box["x"] + row_box["width"], "the folder input runs past the row"
        assert await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1

        await folder.fill("organized/after")
        async with swap_settles(page):
            await row.get_by_role("button", name="SAVE EDIT", exact=True).click()
        assert "organized/after/Wide Root.mp3" in await row.inner_text()
