"""Native keys activate existing guarded row controls and advance only after a successful swap."""

from __future__ import annotations

from datetime import timedelta
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.browser.helpers import open_shell, swap_settles


pytestmark = pytest.mark.browser


async def sent_values(page: Any, row_id: str, button: Any) -> dict[str, Any]:
    """What htmx sends with a row button: the row's hx-vals (its version, phaze-jep00) under the button's own."""
    row = await page.locator(f"#{row_id}").get_attribute("hx-vals")
    own = await button.get_attribute("hx-vals")
    return {**json.loads(row or "{}"), **json.loads(own or "{}")}


async def focused(page: Any, row_id: str) -> None:
    await page.wait_for_function("id => document.activeElement.id === id && document.getElementById(id).dataset.reviewFocused === 'true'", arg=row_id)


@pytest.mark.parametrize("viewport", ["phone", "desktop"])
@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_native_triage_keys_use_row_routes_tokens_and_advance(page_at: Any, seed: Any, viewport: str, theme: str) -> None:
    for index in range(3):
        await seed.proposal(filename=f"song-{index}.mp3")
    async with page_at(viewport=viewport, theme=theme) as page:
        await open_shell(page, "/s/rename?status=all")
        rows = await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.id)")
        first, second, third = rows
        writes: list[Any] = []
        page.on("request", lambda request: writes.append(request) if request.method == "PATCH" else None)
        await page.get_by_text("How this works", exact=True).click()
        assert await page.locator("[data-review-hotkeys]").is_visible()
        help_text = await page.locator("[data-review-hotkeys]").inner_text()
        assert "J/K move" in help_text
        assert "R reject" in help_text
        assert "skip" not in help_text.lower()
        await page.keyboard.press("j")
        await focused(page, second)
        await page.keyboard.press("k")
        await focused(page, first)
        assert not writes
        for key, row_id, action, next_row in [("a", first, "approve", second), ("r", second, "reject", third)]:
            button = page.locator(f"#{row_id} [data-review-action={action}]")
            values = await sent_values(page, row_id, button)
            url = await button.get_attribute("hx-patch")
            async with swap_settles(page):
                await page.keyboard.press(key)
            await focused(page, next_row)
            assert writes[-1].url.endswith(url)
            assert parse_qs(writes[-1].post_data)["expected_updated_at"] == [values["expected_updated_at"]]
        await page.keyboard.press("k")
        await page.keyboard.press("k")
        await focused(page, first)
        # phaze-mhys1: Z undoes the LAST decision (the rejection of the second row), not the focused row, and focus stays put.
        undo = page.locator(f"#{second} [data-review-action=undo]")
        values = await sent_values(page, second, undo)
        url = await undo.get_attribute("hx-patch")
        async with swap_settles(page):
            await page.keyboard.press("z")
        await focused(page, first)
        assert urlsplit(writes[-1].url).path == urlsplit(url).path
        assert parse_qs(writes[-1].post_data)["expected_updated_at"] == [values["expected_updated_at"]]
        assert len(writes) == 3
        assert await page.locator(f"#{second} [data-review-action=reject]").is_visible()
        assert await page.locator(f"#{first} [data-review-action=undo]").is_visible()
        assert await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") <= 1


async def test_typing_dialogs_and_modifiers_are_inert(page: Any, seed: Any) -> None:
    await seed.proposal(filename="typing.mp3")
    await seed.proposal(filename="sibling.mp3")
    await open_shell(page, "/s/rename?status=all")
    first, second = await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.id)")
    writes: list[Any] = []
    page.on("request", lambda request: writes.append(request) if request.method == "PATCH" else None)
    await page.locator(f"#{first}").focus()
    await page.keyboard.press("e")
    field = page.locator(f"#{first} input[name=proposed_filename]")
    await page.wait_for_function(
        "selector => document.querySelector(selector) === document.activeElement", arg=f"#{first} input[name=proposed_filename]"
    )
    await field.fill("")
    await page.keyboard.type("aes zjk")
    assert await field.input_value() == "aes zjk"
    assert not writes
    await page.locator(f"#{first}").get_by_role("button", name="DISCARD").click()
    # DISCARD hands focus back to the row on Alpine's next tick. Wait for that before focusing anything else, or the
    # late refocus lands on the row after the injected element below took focus, and the keys meant for it reach the row.
    await focused(page, first)
    for tag in ["textarea", "select", "contenteditable"]:
        await page.evaluate(
            """tag => {
                const el = document.createElement(tag === 'contenteditable' ? 'div' : tag);
                if (tag === 'contenteditable') el.contentEditable = 'true';
                el.id = 'typing-guard'; document.querySelector('[data-review-row]').appendChild(el); el.focus();
            }""",
            tag,
        )
        for key in "aeszjk":
            await page.keyboard.press(key)
        assert not writes
        await page.locator("#typing-guard").evaluate("el => el.remove()")
    await page.evaluate(
        "() => { const d = document.createElement('dialog'); d.id = 'keyboard-dialog'; document.body.appendChild(d); d.showModal(); }"
    )
    for key in "aeszjk":
        await page.keyboard.press(key)
    assert not writes
    await page.keyboard.press("Escape")
    await page.wait_for_function("() => !document.getElementById('keyboard-dialog').open")
    await page.locator(f"#{first}").focus()
    await page.keyboard.press("Control+a")
    assert not writes
    # Reject asks nothing first: no native prompt, so the keyboard model is never left waiting on one.
    assert await page.locator(f"#{first} [data-review-action=reject]").get_attribute("hx-confirm") is None
    await focused(page, first)
    await page.keyboard.press("j")
    await focused(page, second)


async def test_tag_shortcut_preserves_the_tag_review_token_and_post_route(page: Any, seed: Any) -> None:
    await seed.bulk_eligible_tag_change(filename="Example Artist - First Track.mp3")
    await seed.bulk_eligible_tag_change(filename="Example Artist - Second Track.mp3")
    await open_shell(page, "/s/rename?status=all")
    rows = await page.locator('[id^="tagwrite-row-"]').evaluate_all("els => els.map(el => el.id)")
    first, second = rows
    button = page.locator(f"#{first} [data-review-action=approve]")
    values = json.loads(await button.get_attribute("hx-vals"))
    url = await button.get_attribute("hx-post")
    await page.locator(f"#{first}").focus()
    async with page.expect_request(lambda request: request.url.endswith(url) and request.method == "POST") as request, swap_settles(page):
        await page.keyboard.press("a")
    await focused(page, second)
    assert parse_qs((await request.value).post_data)["review_token"] == [values["review_token"]]
    assert "QUEUED" in (await page.locator(f"#{first}").inner_text()).upper()


@pytest.mark.parametrize("action,key,status", [("approve", "a", "pending"), ("reject", "r", "pending"), ("undo", "z", "pending")])
async def test_real_stale_versions_keep_row_conflict_and_focus(page: Any, seed: Any, action: str, key: str, status: str) -> None:
    from phaze.models.proposal import ProposalStatus

    proposal = await seed.proposal(filename="stale.mp3", status=ProposalStatus(status))
    await seed.proposal(filename="other.mp3")
    await open_shell(page, "/s/rename?status=all")
    row_id = f"rename-row-{proposal.id}"
    row = page.locator(f"#{row_id}")
    await row.focus()
    if action == "undo":
        # phaze-mhys1: Z undoes the decision just made, so make one first (the row is then refused as changed since).
        async with swap_settles(page):
            await page.keyboard.press("a")
        await row.focus()
        await seed.session.refresh(proposal)
    await row.evaluate("el => window.__reviewedRow = el")
    proposal.updated_at += timedelta(seconds=1)
    proposal.proposed_filename = "changed-after-review.mp3"
    await seed.session.commit()
    async with page.expect_response(lambda response: urlsplit(response.url).path == f"/proposals/{proposal.id}/{action}") as result:
        await page.keyboard.press(key)
    assert (await result.value).status == 409
    # phaze-ggrx5: the row's own refusal is the ONLY alert; the generic "could not be confirmed" box is suppressed.
    conflict = row.get_by_role("alert").filter(has_text="changed")
    await conflict.wait_for(state="visible")
    assert await row.locator("[data-action-failure]").count() == 0
    assert "changed" in (await conflict.inner_text()).lower()
    await focused(page, row_id)
    assert await row.evaluate("el => el === window.__reviewedRow")
    assert await row.locator("code[data-diff-side=after]").first.inner_text() != "changed-after-review.mp3"


async def test_reject_is_named_everywhere_needs_no_prompt_and_undo_restores_the_row(page: Any, seed: Any) -> None:
    proposal = await seed.proposal(filename="reject-me.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    dialogs: list[str] = []
    page.on("dialog", lambda dialog: dialogs.append(dialog.message))
    button = row.locator("[data-review-action=reject]")
    assert (await button.inner_text()).strip().upper() == "REJECT"
    assert await row.get_by_role("button", name="SKIP").count() == 0
    assert "Rejected" in await page.locator("body").inner_text()  # the tab
    async with swap_settles(page):
        await button.click()
    state = (await row.inner_text()).lower()
    assert "rejected" in state and "skipped" not in state
    assert dialogs == []
    async with swap_settles(page):
        await row.locator("[data-review-action=undo]").click()
    assert await row.locator("[data-review-action=reject]").is_visible()
    assert await row.locator("[data-review-action=approve]").is_visible()


async def test_escape_in_edit_discards_the_text_and_returns_focus_to_the_row(page: Any, seed: Any) -> None:
    await seed.proposal(filename="first.mp3")
    await seed.proposal(filename="second.mp3")
    await open_shell(page, "/s/rename?status=all")
    # Edit the row that is FIRST ON THE PAGE. Rows of equal confidence are ordered by id, a random uuid, so the first-seeded
    # one is last half the time, and J on the last row stays put: J/K stop at the ends, they do not wrap.
    row_id = await page.locator("[data-review-row]").first.get_attribute("id")
    row = page.locator(f"#{row_id}")
    before = await row.locator("code[data-diff-side=after]").first.inner_text()
    await row.focus()
    await page.keyboard.press("e")
    field = row.locator("input[name=proposed_filename]")
    await field.wait_for(state="visible")
    await field.fill("typed-and-abandoned.mp3")
    await page.keyboard.press("Escape")
    await field.wait_for(state="detached")
    await focused_row(page, row_id)
    assert await row.locator("code[data-diff-side=after]").first.inner_text() == before
    ids = await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.id)")
    await page.keyboard.press("j")
    await page.wait_for_function("id => document.activeElement.id === id", arg=ids[ids.index(row_id) + 1])
    await page.keyboard.press("k")
    await page.wait_for_function("id => document.activeElement.id === id", arg=row_id)


async def focused_row(page: Any, row_id: str) -> None:
    await page.wait_for_function("id => document.activeElement.id === id", arg=row_id)


@pytest.mark.parametrize("text", ["", "   "])
async def test_an_empty_filename_shows_one_plain_message_and_nothing_else(page: Any, seed: Any, text: str) -> None:
    proposal = await seed.proposal(filename="blank.mp3")
    await open_shell(page, "/s/rename?status=all")
    row = page.locator(f"#rename-row-{proposal.id}")
    await row.locator("[data-review-action=edit]").click()
    field = row.locator("input[name=proposed_filename]")
    await field.fill(text)
    async with page.expect_response(lambda response: urlsplit(response.url).path == f"/proposals/{proposal.id}/edit") as result:
        await row.get_by_role("button", name="SAVE EDIT").click()
    assert (await result.value).status == 400
    alert = row.get_by_role("alert")
    await alert.first.wait_for(state="visible")
    assert await alert.count() == 1
    assert (await alert.first.inner_text()).strip() == "The file name is empty."
    assert "object Object" not in await row.inner_text()
    assert await row.locator("[data-action-failure]").count() == 0


async def test_phone_row_buttons_are_44px_and_reject_is_not_next_to_approve(page_at: Any, seed: Any) -> None:
    await seed.proposal(filename="phone.mp3")
    async with page_at(viewport="phone", theme="light") as page:
        await open_shell(page, "/s/rename?status=all")
        boxes = {}
        for name in ("approve", "edit", "reject"):
            box = await page.locator(f"[data-review-row] [data-review-action={name}]").first.bounding_box()
            assert box is not None and box["height"] >= 44, (name, box)
            boxes[name] = box
        # Edit sits between them: Reject starts well clear of where Approve ends.
        assert boxes["reject"]["x"] - (boxes["approve"]["x"] + boxes["approve"]["width"]) >= 44
        assert boxes["edit"]["x"] > boxes["approve"]["x"] and boxes["reject"]["x"] > boxes["edit"]["x"]
