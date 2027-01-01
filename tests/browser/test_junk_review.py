"""phaze-l1j35: the junk review's core approve-then-run flow, and its 409 refusal, in a real browser.

The server-side tests (``tests/review/routers/test_junk_review.py``) prove the decisions and the
token. What they cannot prove is the half that lives in htmx: that the card's ``outerHTML`` swap
lands in place of the card, that the outcome reaches the polite live region OUT of band, that focus
follows the swap to the refreshed card, and that a 409 -- which htmx does NOT swap by default -- is
shown, because shell.html's ``htmx:beforeSwap`` opts ``data-conflict-swap`` targets in.
"""

from __future__ import annotations

from typing import Any

import pytest

from phaze.models.companion_junk_review import CompanionJunkReview
from tests.browser.helpers import click_swap, open_shell, settled
from tests.browser.seed import _sha256


pytestmark = pytest.mark.browser


@pytest.mark.parametrize("failure", ["server", "network"])
async def test_action_transport_error_persists_and_releases_control(page: Any, seed: Any, failure: str) -> None:
    rows = await seed.junk_group(count=2)
    sha = rows[0].sha256_hash
    await open_shell(page, "/s/junk")
    card = page.locator(f"#junk-group-{sha}")
    button = card.get_by_role("button", name="Approve", exact=False)

    async def refuse(route: Any) -> None:
        if failure == "server":
            await route.fulfill(status=503, body="Unexpected upstream failure " * 1000)
        else:
            await route.abort("failed")

    await page.route(f"**/junk-review/{sha}/approve", refuse)
    await button.click()
    error = card.locator("[data-action-failure]")
    await error.wait_for()
    await settled(page)
    assert await button.is_enabled()
    assert await button.get_attribute("aria-busy") != "true"
    assert await card.get_by_role("button", name="Undo", exact=False).count() == 0
    assert await page.locator("[data-action-status]").count() == 0
    assert len(await error.inner_text()) < 300
    await page.wait_for_timeout(10500)  # Exceeds the previous timed failure lifetime.
    assert await error.is_visible()
    await error.get_by_role("button", name="Dismiss action error").click()
    assert await error.count() == 0
    await page.unroute(f"**/junk-review/{sha}/approve", refuse)
    await button.click()
    await card.get_by_role("button", name="Undo", exact=False).wait_for()
    assert await card.locator("[data-action-failure]").count() == 0
    status = page.locator("#junk-review-status [data-action-status]")
    assert await status.get_attribute("role") == "status"
    await status.wait_for(state="detached", timeout=8000)
    assert await card.get_by_role("button", name="Undo", exact=False).is_enabled()


@pytest.mark.parametrize("workspace", ["dedupe", "junk"])
@pytest.mark.parametrize("dark", [False, True])
async def test_shared_workflow_help_is_accessible_above_a_long_narrow_list(page: Any, seed: Any, workspace: str, dark: bool) -> None:
    """One keyboard-accessible disclosure replaces repeated prose without hiding card decisions."""
    for _ in range(12):
        if workspace == "dedupe":
            await seed.duplicate_group(count=2)
        else:
            await seed.junk_group(count=2)
    await page.set_viewport_size({"width": 390, "height": 844})
    await open_shell(page, f"/s/{workspace}")
    await page.evaluate("dark => document.documentElement.classList.toggle('dark', dark)", dark)
    help_box = page.locator(f"#{workspace}-workflow-help")
    assert await help_box.count() == 1
    assert not await help_box.evaluate("element => element.open")
    summary = help_box.locator("summary")
    await summary.focus()
    await page.keyboard.press("Enter")
    assert await help_box.evaluate("element => element.open")
    list_id = "dedupe-group-list" if workspace == "dedupe" else "junk-group-list"
    cards = page.locator(f"#{list_id} > {'form' if workspace == 'dedupe' else 'article'}")
    assert await cards.count() == 12
    assert await page.evaluate(
        "([helpId, listId]) => Boolean(document.getElementById(helpId).compareDocumentPosition(document.getElementById(listId)) & Node.DOCUMENT_POSITION_FOLLOWING)",
        [f"{workspace}-workflow-help", list_id],
    )
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert await cards.last.evaluate("element => element.getBoundingClientRect().bottom > window.innerHeight")
    body = await page.locator("#stage-workspace").inner_text()
    if workspace == "dedupe":
        assert body.count("Ranking compares bitrate first") == 1
        assert await cards.last.locator("input[type=radio]:checked").count() == 1
        assert await cards.last.get_by_text("Review decision", exact=True).is_enabled()
        assert "Recommended keeper:" in await cards.last.inner_text()
        assert "Nothing is set aside until confirmation" in await cards.last.inner_text()
    else:
        assert body.count("Approve a group, then run the quarantine") == 1
        assert await cards.last.get_by_role("button", name="Approve 2 pending copies for quarantine:", exact=False).is_enabled()
        assert "known" in (await cards.last.inner_text()).lower() or "stamp" in (await cards.last.inner_text()).lower()
        assert "Reject keeps every identical copy, everywhere" in await cards.last.inner_text()


async def test_approve_then_run_swaps_the_card_and_announces_each_outcome(page: Any, seed: Any) -> None:
    """Approve marks the group (undoable); "Quarantine approved" is the separate run step.

    The two-step shape is the operator's 2026-10-07 amendment recorded on phaze-l1j35 ("Approve, then a
    separate Run step").
    """
    rows = await seed.junk_group(count=2)
    sha = rows[0].sha256_hash
    card = f"#junk-group-{sha}"

    await open_shell(page, "/s/junk")
    await page.evaluate("window.__documentAlive = true")

    await click_swap(page, f"{card} button:text-is('Approve')")

    status = await page.locator("#junk-review-status").inner_text()
    assert "Approved 2 copies" in status, f"the outcome never reached the live region: {status!r}"
    assert await page.locator(card).count() == 1, "the card swap duplicated or dropped the card"
    assert await page.locator(f"{card} button:text-is('Approve')").count() == 0, "the approved card still offers Approve"
    assert await page.locator(f"{card} button:text-is('Undo')").count() == 1, "an approval that has not run must be undoable"
    focused = await page.evaluate("document.activeElement && document.activeElement.id")
    assert focused == f"junk-group-{sha}-title", f"focus did not follow the swap to the refreshed card (on {focused!r})"

    native: list[str] = []
    page.on("dialog", lambda dialog: native.append(dialog.message))
    dialog = page.locator(f"{card}-quarantine-confirm")
    await page.click(f"{card} button:text-is('Quarantine approved')")
    await dialog.wait_for(state="visible")
    text = await dialog.text_content() or ""
    assert "Quarantine 2 approved copies" in text
    assert all(row.original_path in text for row in rows), "the confirmation must name the files it will move"
    assert await dialog.get_by_role("button", name="Cancel").evaluate("element => element === document.activeElement"), (
        "focus must go into the dialog, on Cancel"
    )
    await click_swap(page, f"{card}-quarantine-confirm button:text-is('Quarantine')")
    assert native == [], f"the browser's own prompt must not appear: {native!r}"

    status = await page.locator("#junk-review-status").inner_text()
    assert "Quarantine queued for 2 files." in status, f"the run's outcome never reached the live region: {status!r}"
    assert await page.evaluate("window.__documentAlive === true"), "a decision reloaded the document"


async def test_a_group_that_changed_after_render_is_refused_and_redrawn(page: Any, seed: Any) -> None:
    rows = await seed.junk_group(count=2)
    sha = rows[0].sha256_hash
    card = f"#junk-group-{sha}"

    await open_shell(page, "/s/junk")
    # A third identical copy is detected after the operator loaded the page.
    extra = await seed.file(filename="<set-03>-info.nfo", sha256=sha, file_type="nfo", file_size=96)
    seed.session.add(
        CompanionJunkReview(
            agent_id=extra.agent_id,
            original_path=extra.original_path,
            sha256_hash=sha,
            file_id=extra.id,
            file_type="nfo",
            file_size=96,
            reason="known_stamp",
            content_group=sha,
        )
    )
    await seed.session.commit()

    await click_swap(page, f"{card} button:text-is('Approve')")

    status = await page.locator("#junk-review-status").inner_text()
    assert "nothing was applied" in status, f"the 409 refusal was not shown: {status!r}"
    body = await page.locator(card).text_content() or ""
    assert "3 pending" in body, f"the refused card was not redrawn with what is really there: {body[:300]!r}"
    assert await page.locator(f"{card} button:text-is('Approve')").count() == 1, "the redrawn card lost its Approve control"


async def test_cancel_and_escape_on_the_group_quarantine_dialog_post_nothing_and_return_focus(page: Any, seed: Any) -> None:
    rows = await seed.junk_group(count=2)
    sha = rows[0].sha256_hash
    card = f"#junk-group-{sha}"
    await open_shell(page, "/s/junk")
    await click_swap(page, f"{card} button:text-is('Approve')")
    posts: list[str] = []
    page.on("request", lambda request: posts.append(request.url) if request.method == "POST" else None)
    opener = page.locator(f"{card} button:text-is('Quarantine approved')")
    dialog = page.locator(f"{card}-quarantine-confirm")

    await opener.click()
    await dialog.get_by_role("button", name="Cancel").click()
    await dialog.wait_for(state="hidden")
    assert await opener.evaluate("element => element === document.activeElement"), "focus must return to the button that opened the dialog"

    await opener.click()
    await dialog.wait_for(state="visible")
    await page.keyboard.press("Escape")
    await dialog.wait_for(state="hidden")
    assert await opener.evaluate("element => element === document.activeElement")
    await settled(page)
    assert not [url for url in posts if "/quarantine" in url], f"Cancel and Escape must post nothing: {posts!r}"
    assert await page.locator(f"{card} button:text-is('Undo')").count() == 1, "cancelling must leave the approval undoable"


async def _approved_groups(page: Any, seed: Any, sizes: list[int]) -> list[list[CompanionJunkReview]]:
    groups = [await seed.junk_group(count=size) for size in sizes]
    await open_shell(page, "/s/junk")
    for rows in groups:
        await click_swap(page, f"#junk-group-{rows[0].sha256_hash} button:text-is('Approve')")
    assert await page.locator("[data-junk-select]:checked").count() == 0, "the page must load with nothing checked"
    return groups


def _posted_tokens(request: Any) -> tuple[list[str], list[str]]:
    from urllib.parse import parse_qs

    body = parse_qs(request.post_data or "")
    return body.get("review_tokens", []), body.get("action", [])


async def test_the_bulk_quarantine_dialog_names_the_count_and_posts_exactly_the_ticked_groups(page: Any, seed: Any) -> None:
    """The question is built at the press, in phaze's own dialog; Confirm posts the boxes ticked at that moment and nothing else."""
    groups = await _approved_groups(page, seed, [2, 1, 1])
    cards = [f"#junk-group-{rows[0].sha256_hash}" for rows in groups]
    native: list[str] = []
    page.on("dialog", lambda dialog: native.append(dialog.message))
    bulk_posts: list[Any] = []
    page.on("request", lambda request: bulk_posts.append(request) if request.method == "POST" and request.url.endswith("/junk-review/bulk") else None)
    opener = page.locator("button:text-is('Quarantine approved in selected')")
    dialog = page.locator("#junk-bulk-quarantine-confirm")

    for card in cards[:2]:
        await page.check(f"{card} [data-junk-select]")
    await opener.click()
    await dialog.wait_for(state="visible")
    text = await dialog.inner_text()
    assert "Quarantine 3 approved copies in 2 selected groups?" in text
    assert all(row.original_path in text for row in (*groups[0], *groups[1]))
    assert groups[2][0].original_path not in text
    assert await dialog.get_by_role("button", name="Cancel").evaluate("element => element === document.activeElement")

    # Cancel posts nothing, leaves every approval undoable, and gives focus back to the button.
    await dialog.get_by_role("button", name="Cancel").click()
    await dialog.wait_for(state="hidden")
    await settled(page)
    assert bulk_posts == [], "Cancel must post nothing"
    assert await opener.evaluate("element => element === document.activeElement")
    for card in cards:
        assert await page.locator(f"{card} button:text-is('Undo')").count() == 1

    # The next press names the CURRENT selection, and Confirm posts exactly the boxes that were ticked then.
    await page.uncheck(f"{cards[1]} [data-junk-select]")
    ticked = await page.eval_on_selector_all("[data-junk-select]:checked", "boxes => boxes.map(box => box.value)")
    await opener.click()
    await dialog.wait_for(state="visible")
    text = await dialog.inner_text()
    assert "Quarantine 2 approved copies in 1 selected group?" in text
    assert groups[1][0].original_path not in text
    await dialog.get_by_role("button", name="Quarantine", exact=True).click()
    await dialog.wait_for(state="hidden")
    await settled(page)
    assert len(bulk_posts) == 1, f"Confirm must post once (posted {len(bulk_posts)} times)"
    tokens, action = _posted_tokens(bulk_posts[0])
    assert action == ["quarantine"]
    assert sorted(tokens) == sorted(ticked) and len(tokens) == 1, "the posted groups must equal the ticked ones"
    assert native == [], f"the browser's own prompt must not appear: {native!r}"
    status = await page.locator("#junk-bulk-result").inner_text()
    assert "Quarantine queued for 2 files." in status, status


async def test_the_bulk_quarantine_dialog_scrolls_its_list_and_keeps_both_buttons_on_a_phone(page: Any, seed: Any) -> None:
    await page.set_viewport_size({"width": 390, "height": 700})
    groups = await _approved_groups(page, seed, [1] * 24)
    await page.locator("[data-junk-select]").first.scroll_into_view_if_needed()
    for rows in groups:
        await page.check(f"#junk-group-{rows[0].sha256_hash} [data-junk-select]")
    await page.locator("button:text-is('Quarantine approved in selected')").click()
    dialog = page.locator("#junk-bulk-quarantine-confirm")
    await dialog.wait_for(state="visible")
    names = dialog.locator("[data-quarantine-list] li:visible")
    assert await names.count() == 24
    listing = dialog.locator("[data-quarantine-list]")
    assert await listing.evaluate("element => element.scrollHeight > element.clientHeight"), "a long list must scroll inside the dialog"
    for name in ("Cancel", "Quarantine"):
        box = await dialog.get_by_role("button", name=name, exact=True).bounding_box()
        assert box is not None and box["y"] >= 0 and box["y"] + box["height"] <= 700, f"{name} left the screen: {box}"
        assert box["height"] >= 44
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    await page.keyboard.press("Escape")
    await dialog.wait_for(state="hidden")


async def test_the_quarantine_button_is_not_beside_undo_at_390_px(page: Any, seed: Any) -> None:
    """Review R4 F1: the destructive control sat 8 px from Undo. Now it is a separate block, well apart at phone width."""
    rows = await seed.junk_group(count=2)
    sha = rows[0].sha256_hash
    card = f"#junk-group-{sha}"
    await page.set_viewport_size({"width": 390, "height": 844})
    await open_shell(page, "/s/junk")
    await click_swap(page, f"{card} button:text-is('Approve')")

    undo = await page.locator(f"{card} button:text-is('Undo')").bounding_box()
    quarantine = await page.locator(f"{card} button:text-is('Quarantine approved')").bounding_box()

    assert undo is not None and quarantine is not None
    vertical_gap = quarantine["y"] - (undo["y"] + undo["height"])
    assert vertical_gap >= 24, f"Quarantine approved sits {vertical_gap:.0f}px below Undo; it must not be adjacent to it"


@pytest.mark.parametrize("width", [390, 1440])
async def test_one_word_per_state_and_one_noun_per_count_at_both_widths(page: Any, seed: Any, width: int) -> None:
    """phaze-ubkuf: the badge and each copy line say the same word, and '1 group' reads as one group, at phone and desktop widths."""
    rows = await seed.junk_group(count=2)
    sha = rows[0].sha256_hash
    card = f"#junk-group-{sha}"
    await page.set_viewport_size({"width": width, "height": 900})
    await open_shell(page, "/s/junk")

    subcount = await page.locator("#stage-workspace-subcount").inner_text()
    assert "1 groups" not in subcount
    assert "awaiting a decision or a run" in subcount
    lines = await page.locator(f"{card} [aria-label='Copies of this content'] li").all_inner_texts()
    assert len(lines) == 2 and all(line.rstrip().endswith("pending") for line in lines), lines
    assert "2 pending" in await page.locator(card).inner_text()

    await click_swap(page, f"{card} button:text-is('Approve')")
    await settled(page)
    lines = await page.locator(f"{card} [aria-label='Copies of this content'] li").all_inner_texts()
    assert all(line.rstrip().endswith("approved") for line in lines), lines
    assert "2 approved" in await page.locator(card).inner_text()


@pytest.mark.parametrize(("groups", "label"), [(1, "1 junk group awaiting review"), (2, "2 junk groups awaiting review")])
async def test_the_rail_names_the_junk_count_with_its_noun(page: Any, seed: Any, groups: int, label: str) -> None:
    """phaze-ubkuf: the rail's junk count reads as one group or many, in its title and its accessible name."""
    for _ in range(groups):
        await seed.junk_group(count=2)
    await open_shell(page, "/s/junk")

    # The rail reads a process-wide count that refreshes every few seconds, so wait for the refresh to land.
    await page.wait_for_function(
        "label => [...document.querySelectorAll(\"span[aria-label*='junk group']\")].some(el => el.getAttribute('aria-label') === label)",
        arg=label,
        timeout=20_000,
    )
    count = page.locator("span[aria-label*='junk group']").first
    assert await count.get_attribute("title") == label


async def test_the_bulk_dialog_agrees_with_the_count_when_two_file_servers_hold_the_same_path(page: Any, seed: Any) -> None:
    """The list is keyed by position, not path: two groups with an equal path on two agents are two lines, as counted."""
    groups = []
    for agent_id in ("browser-fileserver", "second-fileserver"):
        sha = _sha256()
        record = await seed.file(
            filename="<set-01>-info.nfo", agent_id=agent_id, sha256=sha, file_type="nfo", file_size=96, subdirectory="shared-folder"
        )
        seed.session.add(
            CompanionJunkReview(
                agent_id=agent_id,
                original_path=record.original_path,
                sha256_hash=sha,
                file_id=record.id,
                file_type="nfo",
                file_size=96,
                reason="known_stamp",
                content_group=sha,
            )
        )
        await seed.session.commit()
        groups.append(sha)
    problems: list[str] = []
    page.on("console", lambda message: problems.append(message.text) if message.type in {"warning", "error"} else None)
    await open_shell(page, "/s/junk")
    for sha in groups:
        await click_swap(page, f"#junk-group-{sha} button:text-is('Approve')")
        await page.check(f"#junk-group-{sha} [data-junk-select]")
    await page.locator("button:text-is('Quarantine approved in selected')").click()
    dialog = page.locator("#junk-bulk-quarantine-confirm")
    await dialog.wait_for(state="visible")
    assert "Quarantine 2 approved copies in 2 selected groups?" in await dialog.inner_text()
    assert await dialog.locator("[data-quarantine-list] li:visible").count() == 2, "both copies must be listed, though their paths are equal"
    assert not [text for text in problems if "key" in text.lower() or "duplicate" in text.lower()], problems
