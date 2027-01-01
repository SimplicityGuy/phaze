"""phaze-kpvij: Execute tells the truth after you press it, in the real browser.

Review R2 F1 [major]: after confirming, the page still said "3 ready to execute" above a live EXECUTE
APPROVED button and listed the same files. Review R3 F8: the confirm button stayed live, so a double
press sent two POSTs and answered the operator's own start with an amber "A batch is already
running" warning. Review R2 F16: the dialog was 450 px wide and showed two files at a time.

The server half (the values, their checks, the ended-batch card) is
``tests/review/routers/test_execute_after_start.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.browser.helpers import open_shell, settled


pytestmark = pytest.mark.browser

_TRIGGER = 'button[aria-label^="Review and execute"]'
_REFUSAL = "A batch is already running"


def _count_start_posts(page: Any) -> list[str]:
    posts: list[str] = []
    page.on("request", lambda request: posts.append(request.url) if request.method == "POST" and request.url.endswith("/execution/start") else None)
    return posts


async def _open_dialog(page: Any) -> Any:
    await page.locator(_TRIGGER).click()
    dialog = page.locator("#apply-confirm")
    await dialog.wait_for(state="visible")
    return dialog


async def _wait_for_started_workspace(page: Any) -> None:
    """The start's HX-Location has landed: the workspace was rendered again with the batch this press started."""
    await page.wait_for_selector("#apply-execute-response [data-batch-card][data-batch-status='running']", timeout=30_000)
    await page.wait_for_function("() => !document.querySelector('#apply-confirm')", timeout=15_000)
    await settled(page)


async def _workspace_state(page: Any) -> dict[str, Any]:
    return await page.evaluate(
        """() => ({
            subcount: document.querySelector('#stage-workspace-subcount')?.textContent.trim() ?? '',
            disabled: document.querySelector('button[aria-label^="Review and execute"]')?.disabled ?? null,
            reason: document.querySelector('#apply-batch-running-reason')?.textContent.trim() ?? '',
            moves: document.querySelector('[data-execute-moves]')?.textContent ?? '',
            card: document.querySelector('#apply-execute-response')?.textContent.replace(/\\s+/g, ' ').trim() ?? '',
            workspace: document.querySelector('#stage-workspace')?.textContent.replace(/\\s+/g, ' ') ?? '',
            dialog: !!document.querySelector('#apply-confirm'),
            refused: !!document.querySelector('[data-batch-refused]'),
        })"""
    )


async def test_after_start_the_header_the_button_and_the_list_show_the_running_batch(page: Any, seed: Any) -> None:
    """Acceptance 1: nothing already dispatched is offered again, and the header names the batch."""
    await seed.approved_proposals(3)
    await open_shell(page, "/s/apply")
    before = await _workspace_state(page)
    assert before["subcount"].startswith("3 ready to execute"), before["subcount"]
    assert "<set-01>.mp3" in before["moves"]

    dialog = await _open_dialog(page)
    await dialog.locator("button:has-text('Execute')").click()
    await _wait_for_started_workspace(page)

    after = await _workspace_state(page)
    assert after["subcount"].startswith("Batch running: 3 proposals · 0 approved, waiting"), after["subcount"]
    assert "ready to execute" not in after["subcount"]
    assert after["disabled"] is True, "EXECUTE APPROVED is live over the batch it just started"
    assert "Execute is off while this batch runs" in after["reason"]
    assert after["moves"] == "", f"the files just dispatched are offered again: {after['moves'][:200]!r}"
    assert after["dialog"] is False, "the dialog that would send them again is still on the page"
    assert "Dispatched 3 proposals" in after["card"], after["card"][:300]
    assert "Started" in after["card"], "the batch shows no start time"
    assert "Execution unavailable" not in after["workspace"]
    assert after["refused"] is False
    # Pressing the (disabled) button opens nothing.
    await page.locator(_TRIGGER).click(force=True)
    assert await page.locator("#apply-confirm").count() == 0


@pytest.mark.parametrize("press", ["dblclick", "two_clicks_in_one_task"])
async def test_a_double_press_on_confirm_sends_one_post_and_shows_no_warning(page: Any, seed: Any, press: str) -> None:
    """Acceptance 2 (review R3 F8). ``two_clicks_in_one_task`` is the tightest race: both clicks before htmx runs anything else."""
    await seed.approved_proposals(1)
    await open_shell(page, "/s/apply")
    posts = _count_start_posts(page)
    dialog = await _open_dialog(page)
    confirm = dialog.locator("form[hx-post='/execution/start'] button")

    if press == "dblclick":
        await confirm.dblclick()
    else:
        await confirm.evaluate("button => { button.click(); button.click(); }")
    await _wait_for_started_workspace(page)
    await page.wait_for_timeout(1_000)  # a second POST, had one been sent, has had time to leave and to land

    assert len(posts) == 1, f"{len(posts)} POSTs to /execution/start for one double press"
    state = await _workspace_state(page)
    assert state["refused"] is False, "the operator's own start was answered with a warning"
    assert _REFUSAL not in state["card"]
    assert "Dispatched 1 proposal" in state["card"], state["card"][:300]


async def test_execute_comes_back_by_itself_when_the_batch_ends(page: Any, seed: Any, redis_url: str) -> None:
    """Execute is off while a batch runs, and on again when it ends, without a reload. The card keeps its final counts."""
    from redis.asyncio import Redis

    await seed.approved_proposals(2)
    await open_shell(page, "/s/apply")
    dialog = await _open_dialog(page)
    await dialog.locator("button:has-text('Execute')").click()
    await _wait_for_started_workspace(page)
    assert (await _workspace_state(page))["disabled"] is True
    connect = await page.evaluate("document.querySelector('#apply-execute-response [sse-connect]')?.getAttribute('sse-connect')")
    assert connect, "the running card opened no stream"
    batch_id = str(connect).rsplit("/", 1)[-1]
    await seed.approved_proposals(1)
    navigations: list[str] = []
    page.on("framenavigated", lambda frame: navigations.append(frame.url) if frame == page.main_frame else None)

    redis_client = Redis.from_url(redis_url, decode_responses=True)
    try:
        await redis_client.hset(f"exec:{batch_id}", mapping={"completed": "2", "status": "complete"})
        await redis_client.delete("execdispatch:active")
    finally:
        await redis_client.aclose()

    await page.wait_for_function(
        """() => { const b = document.querySelector('button[aria-label^="Review and execute"]'); return b && !b.disabled; }""", timeout=15_000
    )
    await settled(page)
    state = await _workspace_state(page)
    assert navigations == [], f"the page reloaded instead of updating itself: {navigations}"
    assert "Execution complete. All 2 files renamed successfully." in state["card"], state["card"][:300]
    assert state["subcount"].startswith("1 ready to execute"), state["subcount"]
    assert state["reason"] == ""
    assert await page.locator("#apply-execute-response [sse-connect]").count() == 0, "the ended card reopened a stream"
    dialog = await _open_dialog(page)
    assert "execute 1 approved operation?" in (await dialog.inner_text()).casefold()


async def test_a_batch_the_reconciler_stopped_says_why_in_the_open_card_and_execute_comes_back(page: Any, seed: Any, redis_url: str) -> None:
    """phaze-d3m3b acceptance 3, in the browser: the open card ends on the stream's ``stopped`` event, without a reload.

    The reconciler's own two steps, in its order: the rows go back to Approved (committed first), then the real stop
    script marks the hash stopped with its reason and frees the Execute lock.
    """
    import uuid

    from redis.asyncio import Redis
    from sqlalchemy import update

    from phaze.models.proposal import ProposalStatus, RenameProposal
    from phaze.services.execution_cancel import _stop_in_redis

    await seed.approved_proposals(2)
    await open_shell(page, "/s/apply")
    dialog = await _open_dialog(page)
    await dialog.locator("button:has-text('Execute')").click()
    await _wait_for_started_workspace(page)
    connect = await page.evaluate("document.querySelector('#apply-execute-response [sse-connect]')?.getAttribute('sse-connect')")
    assert connect, "the running card opened no stream"
    batch_id = uuid.UUID(str(connect).rsplit("/", 1)[-1])
    navigations: list[str] = []
    page.on("framenavigated", lambda frame: navigations.append(frame.url) if frame == page.main_frame else None)

    await seed.session.execute(
        update(RenameProposal)
        .where(RenameProposal.exec_batch_id == batch_id)
        .values(status=ProposalStatus.APPROVED.value, exec_batch_id=None, exec_started_at=None)
    )
    await seed.session.commit()
    redis_client = Redis.from_url(redis_url, decode_responses=True)
    try:
        await _stop_in_redis(redis_client, batch_id, "Its job failed: the agent lost its database.")
        assert await redis_client.hget(f"exec:{batch_id}", "status") == "stopped"
    finally:
        await redis_client.aclose()

    await page.wait_for_selector("#apply-execute-response [data-batch-stopped]", timeout=15_000)
    await page.wait_for_function(
        """() => { const b = document.querySelector('button[aria-label^="Review and execute"]'); return b && !b.disabled; }""", timeout=15_000
    )
    await settled(page)
    state = await _workspace_state(page)
    assert navigations == [], f"the page reloaded instead of updating itself: {navigations}"
    assert "Batch stopped. Its job failed: the agent lost its database." in state["card"], state["card"][:400]
    assert "press Execute to try them again" in state["card"], state["card"][:400]
    assert state["subcount"].startswith("2 ready to execute"), state["subcount"]
    assert await page.locator("#apply-execute-response [sse-connect]").count() == 0, "the stopped card reopened a stream"


@pytest.mark.parametrize("viewport", ["phone", "tablet", "desktop"])
async def test_the_files_in_the_dialog_fit_and_scroll(open_page: Any, seed: Any, viewport: str) -> None:
    """Acceptance 6 (review R2 F16), at 390, 768 and 1440 px: no path runs off the side, the list scrolls, both buttons are on screen."""
    await seed.approved_proposals(40)
    page = await open_page(viewport)
    await open_shell(page, "/s/apply")
    dialog = await _open_dialog(page)
    assert "just backup-db" in await dialog.locator("[data-execute-backup]").inner_text()

    geometry = await page.evaluate(
        """() => {
            const d = document.querySelector('#apply-confirm');
            const list = d.querySelector('[data-execute-file-scroll]');
            const rect = d.getBoundingClientRect();
            const buttons = [...d.querySelectorAll('button')].map(b => b.getBoundingClientRect());
            const before = list.scrollTop;
            list.scrollTop = list.scrollHeight;
            const scrolled = list.scrollTop > before;
            const items = [...list.querySelectorAll('[data-execute-file]')];
            return {
                vw: document.documentElement.clientWidth, vh: window.innerHeight,
                left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom, width: rect.width,
                listScrollWidth: list.scrollWidth, listClientWidth: list.clientWidth,
                listScrollHeight: list.scrollHeight, listClientHeight: list.clientHeight, scrolled,
                dialogScrollWidth: d.scrollWidth, dialogClientWidth: d.clientWidth,
                itemOverflow: items.filter(i => i.scrollWidth > i.clientWidth).length,
                buttonsInView: buttons.every(b => b.top >= 0 && b.bottom <= window.innerHeight && b.left >= 0 && b.right <= document.documentElement.clientWidth),
                files: items.length,
            };
        }"""
    )
    assert geometry["files"] == 40, geometry
    assert geometry["left"] >= 0 and geometry["right"] <= geometry["vw"], f"the dialog runs off the side: {geometry}"
    assert geometry["top"] >= 0 and geometry["bottom"] <= geometry["vh"], f"the dialog is taller than the screen: {geometry}"
    assert geometry["dialogScrollWidth"] <= geometry["dialogClientWidth"], f"the dialog scrolls sideways: {geometry}"
    assert geometry["listScrollWidth"] <= geometry["listClientWidth"], f"a path runs off the side of the list: {geometry}"
    assert geometry["itemOverflow"] == 0, geometry
    assert geometry["listScrollHeight"] > geometry["listClientHeight"] and geometry["scrolled"], f"the list does not scroll: {geometry}"
    assert geometry["buttonsInView"], f"a dialog button is off screen: {geometry}"
    if viewport == "desktop":
        assert geometry["width"] >= 850, f"the desktop dialog is still narrow: {geometry['width']}px"
        assert geometry["listClientHeight"] >= 300, f"the desktop list is a small window: {geometry['listClientHeight']}px"
