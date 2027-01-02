"""phaze-kh2e6 (R2 F11): a failed action in Changes Review says what happened and what to do, beside the row.

Each failure has its own true sentence: offline, no answer in time, a 500, a 409 and an expired login. After a timeout,
no answer or a 500 the write may have committed, so the sentence never says that nothing was approved: it says the
result is not known and offers Reload this row, which asks the server for that one proposal (GET /proposals/{id}/state)
and shows what became of it, in any tab. Bulk approve and reject, Z's undo and Edit's save are covered too.

What each test pins, besides its sentence: the row's alert speaks once, focus stays on the button that was pressed, and a
second press after a lost answer writes nothing twice.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest
from sqlalchemy import select, update

from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from tests.browser.conftest import BROWSER_OPERATOR_PASSWORD
from tests.browser.helpers import confirm_bulk_approval, open_bulk_panel, open_shell, swap_settles


pytestmark = pytest.mark.browser


if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from playwright.async_api import Locator, Page

    from tests.browser.seed import Seeder

NOT_KNOWN = "so it is not known if this was saved"
RELOAD = "Reload this row"


def _approve_path(proposal: Any) -> Any:
    return lambda url: urlsplit(url).path == f"/proposals/{proposal.id}/approve"


async def _status(seed: Seeder, proposal_id: Any) -> str:
    seed.session.expire_all()
    return (await seed.session.execute(select(RenameProposal.status).where(RenameProposal.id == proposal_id))).scalar_one()


async def _press_approve(row: Locator) -> Locator:
    button = row.get_by_role("button", name="APPROVE", exact=True)
    await button.click()
    return row.locator("[data-row-action-error]")


async def _one_alert_with(page: Page, row: Locator, text: str) -> str:
    """The row's one alert says ``text``, nothing else on the page is an alert, and focus is still on the pressed button."""
    alert = row.locator("[data-row-action-error]")
    await alert.wait_for(state="visible")
    said = await alert.inner_text()
    assert text in said, said
    assert "nothing was approved" not in said.lower()
    assert await page.locator("[role=alert]:visible").count() == 1, "one failure must speak once"
    assert await page.locator("[data-action-failure]").count() == 0, "the generic box must not add a second message"
    assert await page.evaluate("document.activeElement.getAttribute('data-review-action')") == "approve", "focus must stay on the pressed button"
    return said


async def test_offline_says_phaze_could_not_be_reached_and_that_the_result_is_not_known(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="offline.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    await page.context.set_offline(True)
    try:
        await _press_approve(row)
        said = await _one_alert_with(page, row, "phaze could not be reached")
    finally:
        await page.context.set_offline(False)
    assert NOT_KNOWN in said and RELOAD in said
    await row.get_by_role("button", name=RELOAD, exact=True).wait_for(state="visible")
    await row.get_by_role("button", name=RELOAD, exact=True).click()
    await row.locator("[data-row-action-error]").wait_for(state="hidden")
    assert await row.get_by_role("button", name="APPROVE", exact=True).is_visible(), (
        "nothing landed, and the reloaded row says so by offering Approve"
    )


async def test_no_answer_in_time_says_so_and_never_that_nothing_was_approved(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="slow.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    assert "timeout" in (await row.get_attribute("hx-request") or ""), "a row action must not wait for ever"
    await row.evaluate("el => el.setAttribute('hx-request', '{\"timeout\":400}')")
    held: list[Any] = []
    await page.route(_approve_path(proposal), lambda route: held.append(route))
    await _press_approve(row)
    said = await _one_alert_with(page, row, "phaze did not answer in time")
    assert NOT_KNOWN in said
    assert await row.get_by_role("button", name=RELOAD, exact=True).is_visible()
    for route in held:
        await route.abort()


async def test_a_500_says_phaze_hit_an_error_and_that_the_result_is_not_known(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="boom.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    await page.route(_approve_path(proposal), lambda route: route.fulfill(status=500, content_type="text/plain", body="Internal Server Error"))
    await _press_approve(row)
    said = await _one_alert_with(page, row, "phaze hit an error (500)")
    assert NOT_KNOWN in said
    assert "Internal Server Error" not in said
    assert await row.get_by_role("button", name=RELOAD, exact=True).is_visible()


async def test_a_real_409_says_the_row_changed_and_offers_its_current_state(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="changed.mp3", proposed_filename="Before.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    # Someone else rewrote the proposal after this page was drawn: the page's version token is now stale.
    proposal.proposed_filename = "After.mp3"
    await seed.session.commit()
    await _press_approve(row)
    said = await _one_alert_with(page, row, "This proposal changed since you reviewed it")
    assert "saved" not in said.lower().replace("this proposal changed", "")
    await row.get_by_role("button", name=RELOAD, exact=True).click()
    await row.locator('[data-diff-side="after"]').filter(has_text="After.mp3").wait_for()
    assert await page.locator("[role=alert]:visible").count() == 0


async def test_a_content_change_after_the_page_refuses_the_approval_and_the_reloaded_row_approves(page: Page, seed: Seeder) -> None:
    """phaze-qo9bp: the file was rescanned with new content after the row was drawn; APPROVE is refused, Reload this row, APPROVE works."""
    proposal = await seed.proposal(filename="rescanned.mp3", proposed_filename="Proposed.mp3")
    proposal_id, file_id = proposal.id, proposal.file_id
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal_id}")
    # An in-place rescan rewrote the file's hash after this page was drawn; the proposal row itself was not written.
    await seed.session.execute(update(FileRecord).where(FileRecord.id == file_id).values(sha256_hash="e" * 64, file_size=2_000_000))
    await seed.session.commit()
    await _press_approve(row)
    said = await _one_alert_with(page, row, "content or name changed after this proposal was shown")
    assert "Reload this row" in said
    assert await _status(seed, proposal_id) == ProposalStatus.PENDING.value
    await row.get_by_role("button", name=RELOAD, exact=True).click()
    await row.locator("[data-row-action-error]").wait_for(state="hidden")  # the reload answered: the row was swapped for its current state
    assert await page.locator("[role=alert]:visible").count() == 0
    await _press_approve(row)
    await row.get_by_role("button", name="UNDO", exact=True).wait_for(state="visible")
    assert await _status(seed, proposal_id) == ProposalStatus.APPROVED.value


async def test_an_expired_login_goes_to_the_login_page_and_comes_back_to_the_same_list(
    page_at: Callable[..., AbstractAsyncContextManager[Page]], seed: Seeder
) -> None:
    proposal = await seed.proposal(filename="expired.mp3")
    async with page_at(viewport="desktop") as page:
        await open_shell(page, "/s/rename?status=all")
        row = page.locator(f"#rename-row-{proposal.id}")
        await page.context.clear_cookies()
        async with page.expect_response(lambda r: _approve_path(proposal)(r.url)) as answer:
            await row.get_by_role("button", name="APPROVE", exact=True).click()
        response = await answer.value
        # What the server really answers an htmx request whose session ended: 401 with HX-Redirect to the login page.
        assert response.status == 401
        assert "/login" in (response.headers.get("hx-redirect") or "")
        await page.wait_for_url(lambda url: urlsplit(url).path == "/login", timeout=15_000)
        assert "next=" in page.url
        assert await _status(seed, proposal.id) == ProposalStatus.PENDING.value, "an expired login must not approve anything"
        await page.wait_for_selector("#login-password")
        await page.keyboard.type(BROWSER_OPERATOR_PASSWORD)
        await page.keyboard.press("Enter")
        await page.wait_for_url(lambda url: urlsplit(url).path == "/s/rename", timeout=15_000)
        assert "status=all" in page.url, "the operator returns to the same list"


async def test_a_second_press_after_a_lost_answer_writes_nothing_twice_and_reload_shows_what_happened(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="lost-answer.mp3")
    await open_shell(page, "/s/rename")  # the Needs Review tab: an approved row no longer belongs to it
    row = page.locator(f"#rename-row-{proposal.id}")
    lost = {"count": 0}

    async def answer_lost(route: Any) -> None:
        lost["count"] += 1
        await route.fetch()  # the server handles it and commits; the browser never gets the answer
        await route.abort("connectionreset")

    is_approve = _approve_path(proposal)
    await page.route(is_approve, answer_lost)
    await _press_approve(row)
    await _one_alert_with(page, row, NOT_KNOWN)
    assert await _status(seed, proposal.id) == ProposalStatus.APPROVED.value, "the first request did land"
    await seed.session.refresh(proposal)
    landed = proposal.updated_at
    await page.unroute(is_approve)
    # The same press again: the version token makes it safe. The server answers with the row as approved; it writes nothing more.
    await row.get_by_role("button", name="APPROVE", exact=True).click()
    await row.get_by_role("button", name="UNDO", exact=True).wait_for()
    assert await page.locator("[role=alert]:visible").count() == 0
    await seed.session.refresh(proposal)
    assert proposal.status == ProposalStatus.APPROVED.value and proposal.updated_at == landed


async def test_reload_after_a_lost_answer_shows_the_real_state_even_in_a_tab_that_no_longer_lists_it(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="where-did-it-go.mp3")
    await open_shell(page, "/s/rename")
    row = page.locator(f"#rename-row-{proposal.id}")

    async def answer_lost(route: Any) -> None:
        await route.fetch()
        await route.abort("connectionreset")

    await page.route(_approve_path(proposal), answer_lost)
    await _press_approve(row)
    await _one_alert_with(page, row, NOT_KNOWN)
    await row.get_by_role("button", name=RELOAD, exact=True).click()
    note = row.locator("[data-row-state-note]")
    await note.wait_for(state="visible")
    assert (await note.inner_text()).strip() == "Approved. This row leaves this list when you reload it."
    assert await row.get_by_role("button", name="UNDO", exact=True).is_visible()
    assert await page.evaluate("document.activeElement.id") == f"rename-row-{proposal.id}", "the new row takes focus: the Reload button is gone"


async def test_a_failed_edit_save_keeps_what_was_typed(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="typed.mp3", proposed_filename="Original.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    await row.get_by_role("button", name="EDIT", exact=True).click()
    field = page.get_by_label("New file name for typed.mp3", exact=True)
    await field.fill("Typed By Hand.mp3")
    await page.route(lambda url: urlsplit(url).path == f"/proposals/{proposal.id}/edit", lambda route: route.fulfill(status=500, body="boom"))
    await row.locator("[data-review-action=save-edit]").click()
    await row.locator("[data-row-action-error]").wait_for(state="visible")
    assert "phaze hit an error (500)" in await row.locator("[data-row-action-error]").inner_text()
    assert await field.input_value() == "Typed By Hand.mp3"
    assert "drops what you typed" in await row.locator("[data-row-reload]").inner_text()


async def test_z_undo_with_no_answer_does_not_say_it_was_not_undone(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="undo-me.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    # Z counts the decision as saved only on htmx:afterSettle, not when the UNDO button appears; pressed earlier it answers "Still saving".
    async with swap_settles(page):
        await row.get_by_role("button", name="APPROVE", exact=True).click()
    await row.get_by_role("button", name="UNDO", exact=True).wait_for()
    await page.evaluate("document.activeElement && document.activeElement.blur()")
    await page.route(lambda url: urlsplit(url).path == f"/proposals/{proposal.id}/undo", lambda route: route.abort("connectionreset"))
    await page.keyboard.press("z")
    status = page.locator("[data-undo-status]")
    await status.filter(has_text="Undo not confirmed").wait_for(state="visible")
    text = await status.inner_text()
    assert "Not undone" not in text and "not known if it was saved" in text
    assert "not known if this was saved" in await row.locator("[data-row-action-error]").inner_text()


async def test_bulk_reject_with_no_answer_does_not_say_nothing_happened(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="bulk-reject.mp3")
    await open_shell(page, "/s/rename")
    await page.get_by_role("checkbox", name="Select bulk-reject.mp3", exact=True).check()
    is_bulk = lambda url: urlsplit(url).path == "/proposals/bulk"  # noqa: E731
    await page.route(is_bulk, lambda route: route.abort("connectionreset"))
    await page.get_by_role("button", name="Reject selected pending", exact=True).click()
    box = page.locator("[data-action-failure]")
    await box.wait_for(state="visible")
    text = await box.inner_text()
    assert "phaze could not be reached, so it is not known how many of these were saved" in text
    assert "nothing" not in text.lower().replace("no successful", "")
    assert await page.locator("[role=alert]:visible").count() == 1
    await page.unroute(is_bulk)
    # Still offline: Reload the list says so, and the sentence and its button stay.
    await page.context.set_offline(True)
    try:
        await box.get_by_role("button", name="Reload the list", exact=True).click()
        await box.get_by_text("The list could not be reloaded", exact=False).wait_for(state="visible")
    finally:
        await page.context.set_offline(False)
    assert await box.get_by_role("button", name="Reload the list", exact=True).is_visible()
    await box.get_by_role("button", name="Reload the list", exact=True).click()
    await box.wait_for(state="detached")
    await page.locator(f"#rename-row-{proposal.id}").wait_for(state="visible")
    assert await page.locator("#changes-workspace-list").count() == 1, "the list must be swapped in place, never nested"
    assert await page.locator("h1").count() == 1


async def test_bulk_approve_with_a_500_says_how_it_is_not_known(page: Page, seed: Seeder) -> None:
    await seed.proposal(filename="bulk-approve.mp3", confidence=0.99)
    await open_shell(page, "/s/rename?threshold=99")
    await page.get_by_role("checkbox", name="Select bulk-approve.mp3", exact=True).check()
    await open_bulk_panel(page)
    await page.get_by_role("button", name="Preview eligible selection", exact=True).click()
    preview = page.get_by_role("region", name="Bulk approval preview")
    await preview.get_by_text("1 eligible at 99%", exact=False).wait_for()
    await page.route(lambda url: urlsplit(url).path == "/proposals/bulk", lambda route: route.fulfill(status=500, body="boom"))
    await preview.get_by_role("button", name="Approve these 1 previewed proposals", exact=True).click()
    await confirm_bulk_approval(page)
    box = page.locator("[data-action-failure]")
    await box.wait_for(state="visible")
    text = await box.inner_text()
    assert "phaze hit an error (500) while handling this, so it is not known how many of these were saved" in text
    assert await box.get_by_role("button", name="Reload the list", exact=True).is_visible()


async def test_a_reload_that_fails_again_says_so_and_keeps_its_button_until_it_works(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="still-offline.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    reload = row.get_by_role("button", name=RELOAD, exact=True)
    await page.context.set_offline(True)
    try:
        await _press_approve(row)
        await _one_alert_with(page, row, "phaze could not be reached")
        await reload.click()
        # Still offline: the sentence is said again (a fresh failure) and a working Reload is still beside it.
        await page.wait_for_function("document.querySelectorAll('[data-row-reload]').length === 1")
        await row.locator("[data-row-action-error]").wait_for(state="visible")
        assert "phaze could not be reached" in await row.locator("[data-row-action-error]").inner_text()
        assert await reload.is_visible()
    finally:
        await page.context.set_offline(False)
    await reload.click()
    await row.locator("[data-row-action-error]").wait_for(state="hidden")
    assert await row.get_by_role("button", name="APPROVE", exact=True).is_visible(), "the real state: nothing landed"


async def test_a_reload_that_answers_500_says_so_and_offers_reload_again(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="reload-500.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    await page.route(_approve_path(proposal), lambda route: route.abort("connectionreset"))
    await _press_approve(row)
    await _one_alert_with(page, row, "phaze could not be reached")
    await page.route(lambda url: urlsplit(url).path == f"/proposals/{proposal.id}/state", lambda route: route.fulfill(status=500, body="boom"))
    await row.get_by_role("button", name=RELOAD, exact=True).click()
    await row.locator("[data-row-action-error]").filter(has_text="phaze hit an error (500)").wait_for(state="visible")
    assert await row.get_by_role("button", name=RELOAD, exact=True).count() == 1


async def test_a_reload_for_a_proposal_that_is_gone_says_not_found_and_offers_no_reload(page: Page, seed: Seeder) -> None:
    proposal = await seed.proposal(filename="gone.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    await page.context.set_offline(True)
    try:
        await _press_approve(row)
        await _one_alert_with(page, row, "phaze could not be reached")
    finally:
        await page.context.set_offline(False)
    await seed.session.delete(await seed.session.get(RenameProposal, proposal.id))
    await seed.session.commit()
    await row.get_by_role("button", name=RELOAD, exact=True).click()
    alert = row.locator("[data-row-action-error]")
    await alert.filter(has_text="This proposal was not found").wait_for(state="visible")
    assert await row.locator("[data-row-reload]").count() == 0, "a 404 must not loop the operator back to Reload"


async def test_a_bulk_request_has_a_long_time_limit_and_a_timeout_reads_as_not_known(page: Page, seed: Seeder) -> None:
    await seed.proposal(filename="bulk-slow.mp3")
    await open_shell(page, "/s/rename")
    await page.evaluate(
        "() => { window.__bulkTimeouts = []; document.body.addEventListener('htmx:beforeRequest', e => { if (e.detail.xhr) window.__bulkTimeouts.push(e.detail.xhr.timeout); }); }"
    )
    await page.get_by_role("checkbox", name="Select bulk-slow.mp3", exact=True).check()
    held: list[Any] = []
    arrived = asyncio.Event()
    is_bulk = lambda url: urlsplit(url).path == "/proposals/bulk"  # noqa: E731

    async def hold(route: Any) -> None:
        held.append(route)
        arrived.set()

    await page.route(is_bulk, hold)
    await page.get_by_role("button", name="Reject selected pending", exact=True).click()
    await page.wait_for_function("window.__bulkTimeouts.includes(120000)")
    # htmx:beforeRequest fires before the route handler runs: wait for the request to be HELD before aborting it.
    await asyncio.wait_for(arrived.wait(), timeout=15)
    box = page.locator("[data-action-failure]")
    for route in held:
        await route.abort()
    # The abort's own failure box arrives after the abort, not with it: wait for it, say what it is, and only then remove it,
    # so it cannot appear after the removal and be mistaken for the timeout box below.
    await box.wait_for(state="visible")
    assert "phaze could not be reached" in await box.inner_text()
    await page.evaluate("document.querySelectorAll('[data-action-failure]').forEach(el => el.remove())")
    await box.wait_for(state="hidden")
    await page.unroute(is_bulk)
    held.clear()
    await page.evaluate(
        "() => { const f = document.getElementById('changes-bulk-form'); f.addEventListener('htmx:beforeRequest', e => { e.detail.xhr.timeout = 400; }, true); }"
    )
    await page.route(is_bulk, lambda route: held.append(route))
    await page.get_by_role("button", name="Reject selected pending", exact=True).click()
    await box.wait_for(state="visible")
    assert "phaze did not answer in time, so it is not known how many of these were saved" in await box.inner_text()
