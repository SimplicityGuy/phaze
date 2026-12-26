"""phaze-3n885: after every Changes Review decision, the header, tabs, rail and preview match a fresh load.

A decision's answer swaps only what it changed and announces ``changes-review-changed``. The page then makes ONE
debounced ``GET /proposals/review-counts`` (header line, tab chips, rail) and re-requests its bulk preview in the
scope it was showing. These tests drive the real page: each compares the page after the decision with a second tab
that loads the same URL fresh, so "matches a fresh load" is measured, not restated.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

import pytest

from phaze.models.proposal import ProposalStatus
from tests.browser.helpers import open_bulk_panel, open_shell, swap_settles


pytestmark = pytest.mark.browser


if TYPE_CHECKING:
    from tests.browser.seed import Seeder


_STATUSES = ("all", "needs_review", "approved", "executed", "blocked", "rejected")

_READ = """() => {
    const text = (el) => el ? el.textContent.replace(/\\s+/g, ' ').trim() : null;
    const rail = Array.from(document.querySelectorAll('a[data-rail-stage="rename"] span[x-text]')).find((el) => el.getClientRects().length)
        || document.querySelector('a[data-rail-stage="rename"] span[x-text]');
    const chips = {};
    for (const status of __STATUSES__) chips[status] = text(document.querySelector(`#changes-tab-count-${status}`));
    return {
        header: text(document.getElementById('stage-workspace-subcount')),
        chips,
        rail: text(rail),
        preview: Array.from(document.querySelectorAll('#changes-approval-preview [data-preview-proposal]')).map((el) => el.dataset.previewProposal).sort(),
    };
}""".replace("__STATUSES__", json.dumps(_STATUSES))


async def _read(page: Any) -> dict[str, Any]:
    return await page.evaluate(_READ)


async def _fresh(page: Any) -> dict[str, Any]:
    """What a fresh load of the same URL shows, once its own preview has loaded."""
    fresh = await page.context.new_page()
    try:
        await open_shell(fresh, page.url)
        await open_bulk_panel(fresh)
        await fresh.wait_for_function(
            "() => !document.querySelector('#changes-approval-preview').closest('section').querySelector('[x-show=previewLoading]').checkVisibility()"
        )
        return await _read(fresh)
    finally:
        await fresh.close()


async def _matches_a_fresh_load(page: Any, *, timeout_s: float = 10.0) -> dict[str, Any]:
    """Wait for the page to equal a fresh load. The rail's fresh value comes from a 4 s cache, hence a wait, not one read."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        now, fresh = await _read(page), await _fresh(page)
        if now == fresh:
            return now
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"the page never matched a fresh load:\n  page:  {now}\n  fresh: {fresh}")
        await asyncio.sleep(0.4)


async def test_header_tabs_rail_and_preview_match_a_fresh_load_after_every_decision(page: Any, seed: Seeder) -> None:
    rows = [await seed.proposal(filename=f"<set-0{index}>.mp3") for index in range(4)]
    await seed.proposal(filename="<set-09>.mp3", confidence=0.5)
    await open_shell(page, "/s/rename?status=all")
    await open_bulk_panel(page)
    start = await _matches_a_fresh_load(page)
    assert start["chips"]["needs_review"] == "5"
    assert len(start["preview"]) == 4

    first, second, third, fourth = (f"#rename-row-{row.id}" for row in rows)
    # Approve: the preview must stop offering the row just approved.
    async with swap_settles(page):
        await page.click(f"{first} [data-review-action=approve]")
    after = await _matches_a_fresh_load(page)
    assert after["chips"]["approved"] == "1"
    assert str(rows[0].id) not in after["preview"]
    # Reject.
    async with swap_settles(page):
        await page.click(f"{second} [data-review-action=reject]")
    after = await _matches_a_fresh_load(page)
    assert after["chips"]["rejected"] == "1"
    # Undo the approval: the row is offered again.
    async with swap_settles(page):
        await page.click(f"{first} [data-review-action=undo]")
    after = await _matches_a_fresh_load(page)
    assert str(rows[0].id) in after["preview"]
    # Edit: still pending, counts unchanged, preview re-read.
    await page.click(f"{third} [data-review-action=edit]")
    await page.locator(f"{third} input[name=proposed_filename]").fill("Edited name.mp3")
    async with swap_settles(page):
        await page.click(f"{third} [data-review-action=save-edit]")
    await _matches_a_fresh_load(page)
    # A bulk approval of the previewed rows.
    page.once("dialog", lambda dialog: asyncio.ensure_future(dialog.accept()))
    async with swap_settles(page):
        await page.click("#changes-approval-preview button[type=submit]")
    after = await _matches_a_fresh_load(page)
    assert after["chips"]["needs_review"] == "1", after
    assert after["preview"] == []
    assert fourth  # every seeded row took part in one of the decisions above


async def test_triage_keeps_focus_and_row_positions_through_the_count_and_preview_swaps(page: Any, seed: Seeder) -> None:
    for index in range(3):
        await seed.proposal(filename=f"<set-1{index}>.mp3")
    await open_shell(page, "/s/rename?status=all")
    ids = await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.id)")
    # Hold the counts answer until the row swap has settled, so what is measured below is the count swaps alone.
    release = asyncio.Event()

    async def held(route: Any) -> None:
        await release.wait()
        await route.continue_()

    await page.route("**/proposals/review-counts*", held)
    await page.locator(f"#{ids[0]}").focus()
    async with swap_settles(page):
        await page.keyboard.press("a")
    await page.wait_for_function("() => document.querySelector('#changes-counts-refresh').classList.contains('htmx-request')")
    # Page positions: the stage workspace is the scroll container, so its scroll offset is added back.
    positions = "els => els.map(el => [el.id, Math.round(el.getBoundingClientRect().top + document.getElementById('stage-workspace').scrollTop)])"
    before = await page.locator("[data-review-row]").evaluate_all(positions)
    focus_before = await page.evaluate("() => document.activeElement.id")
    assert focus_before == ids[1], "triage advanced to the next row"
    release.set()
    await page.wait_for_function("() => document.querySelector('#changes-tab-count-approved').textContent.trim() === '1'")
    await page.wait_for_function("() => !document.querySelector('#changes-counts-refresh').classList.contains('htmx-request')")
    # The preview's re-read (it drops the approved row) has landed too.
    await page.wait_for_function(
        f"() => !document.querySelector('#changes-approval-preview [data-preview-proposal=\"{ids[0].removeprefix('rename-row-')}\"]')"
    )
    # The count swaps and the preview re-read moved neither focus nor any row.
    assert await page.evaluate("() => document.activeElement.id") == focus_before
    assert await page.locator("[data-review-row]").evaluate_all(positions) == before
    # Nothing the refresh wrote is in a live region, so it is not read aloud.
    assert await page.evaluate(
        "() => ['#stage-workspace-subcount', '#changes-tab-count-all'].every(s => !document.querySelector(s).closest('[aria-live], [role=status], [role=alert]'))"
    )


async def _step_until(page: Any, predicate: str, *, step_ms: int = 10, limit_ms: int = 200) -> None:
    """Advance the paused page clock in small steps until ``predicate`` holds, never more than ``limit_ms`` in all."""
    for _ in range(limit_ms // step_ms):
        if await page.evaluate(predicate):
            return
        await page.clock.run_for(step_ms)
    raise AssertionError(f"not reached within {limit_ms} ms of page time: {predicate}")


async def test_fast_triage_makes_one_counts_read(page: Any, seed: Seeder) -> None:
    """Three approvals inside one debounce window make one counts read.

    The window is the PAGE's 300 ms, so the test holds the page clock (phaze-p0iy7). On a busy machine one approve can
    take more than 300 ms of wall time to answer, and then the debounce correctly fires between presses; that measured
    the machine, not the page. With the clock paused, page time moves only when the test steps it, so the three events
    land inside one window by construction, however long the server takes, and the test checks that they did.
    """
    for index in range(4):
        await seed.proposal(filename=f"<set-2{index}>.mp3")
    await page.clock.install()
    await open_shell(page, "/s/rename?status=all")
    reads: list[Any] = []
    page.on("request", lambda request: reads.append(request) if "/proposals/review-counts" in request.url else None)
    rows = await page.locator("[data-review-row]").evaluate_all("els => els.map(el => el.id)")
    await page.locator(f"#{rows[0]}").focus()
    await page.clock.pause_at(await page.evaluate("Date.now()") + 1000)
    await page.evaluate(
        "() => { window.__events = []; document.body.addEventListener('changes-review-changed', () => window.__events.push(Date.now())); }"
    )
    for index, row in enumerate(rows[:3]):
        async with page.expect_response(
            lambda response, row=row: response.request.method == "PATCH" and row.removeprefix("rename-row-") in response.url
        ):
            await page.keyboard.press("a")
        await _step_until(page, f"() => window.__events.length === {index + 1}")
        # The decision has landed and focus has moved on before the next press, as at operator speed.
        await _step_until(page, f"() => document.activeElement && document.activeElement.id === {rows[index + 1]!r}")
    events = await page.evaluate("window.__events")
    assert len(events) == 3 and events[-1] - events[0] < 300, f"the three events are not inside one 300 ms window of page time: {events}"
    assert reads == [], "no counts read may start while the debounce window is still open"
    async with page.expect_response(lambda response: "/proposals/review-counts" in response.url):
        await page.clock.run_for(300)
    await _step_until(page, "() => document.querySelector('#changes-tab-count-approved').textContent.trim() === '3'")
    await page.clock.run_for(1000)
    assert len(reads) == 1, f"{len(reads)} counts reads for three quick approvals"
    assert parse_qs(reads[0].url.split("?", 1)[1])["status"] == ["all"]


async def test_an_older_counts_answer_never_overwrites_a_newer_one(page: Any, seed: Seeder) -> None:
    rows = [await seed.proposal(filename=f"<set-3{index}>.mp3") for index in range(2)]
    await open_shell(page, "/s/rename?status=all")
    held: list[Any] = []
    release = asyncio.Event()

    async def hold_the_first(route: Any) -> None:
        if not held:
            held.append(route)
            await release.wait()
            # The answer the first read would have given, made obviously wrong: it must never land. The browser has
            # usually aborted this request by now (hx-sync replace), and then fulfilling it fails, which is the point.
            with contextlib.suppress(Exception):
                await route.fulfill(
                    status=200,
                    content_type="text/html",
                    body='<span id="changes-tab-count-approved" data-changes-count hx-swap-oob="true"><span data-not-status-pill>999</span></span>',
                )
            return
        await route.continue_()

    await page.route("**/proposals/review-counts*", hold_the_first)
    async with swap_settles(page):
        await page.click(f"#rename-row-{rows[0].id} [data-review-action=approve]")
    await page.wait_for_function("() => document.querySelector('#changes-counts-refresh').classList.contains('htmx-request')")
    assert held, "the first counts read never started"
    async with swap_settles(page):
        await page.click(f"#rename-row-{rows[1].id} [data-review-action=approve]")
    await page.wait_for_function("() => document.querySelector('#changes-tab-count-approved').textContent.trim() === '2'")
    release.set()
    await page.wait_for_timeout(500)
    assert (await page.locator("#changes-tab-count-approved").inner_text()).strip() == "2"


async def test_a_failed_counts_read_shows_dashes_and_the_next_good_one_restores_them(page: Any, seed: Seeder) -> None:
    row = await seed.proposal(filename="<set-40>.mp3")
    other = await seed.proposal(filename="<set-41>.mp3")
    await seed.proposal(filename="<set-42>.mp3")
    await open_shell(page, "/s/rename?status=all")
    await open_bulk_panel(page)
    # Hold the 5 s stats poll, so the rail's dash is the refresh's doing and a poll tick cannot race the read below.
    await page.route("**/pipeline/stats*", lambda route: asyncio.ensure_future(route.abort()))
    await page.route("**/proposals/review-counts*", lambda route: asyncio.ensure_future(route.fulfill(status=500, body="boom")))
    async with swap_settles(page):
        await page.click(f"#rename-row-{row.id} [data-review-action=approve]")
    await page.wait_for_function("() => document.querySelector('#changes-tab-count-needs_review').textContent.trim() === '—'")
    now = await _read(page)
    assert set(now["chips"].values()) == {"—"}, now
    assert now["header"].startswith("— awaiting approval"), now
    assert "could not be refreshed" in now["header"]
    assert now["rail"] == "—"

    # The next good refresh brings the true numbers back.
    await page.unroute("**/proposals/review-counts*")
    await page.unroute("**/pipeline/stats*")
    async with swap_settles(page):
        await page.click(f"#rename-row-{other.id} [data-review-action=approve]")
    await page.wait_for_function("() => document.querySelector('#changes-tab-count-approved').textContent.trim() === '2'")
    restored = await _matches_a_fresh_load(page)
    assert "—" not in restored["header"], restored


async def test_a_just_approved_row_cannot_ride_along_in_a_later_bulk_submit(page: Any, seed: Seeder) -> None:
    rows = [await seed.proposal(filename=f"<set-5{index}>.mp3", status=ProposalStatus.PENDING) for index in range(3)]
    await open_shell(page, "/s/rename?status=all")
    for row in rows[:2]:
        await page.check(f"#changes-select-{row.id}")
    assert await page.locator("[x-text='selected.length']").inner_text() == "2"

    async with swap_settles(page):
        await page.click(f"#rename-row-{rows[0].id} [data-review-action=approve]")
    await page.wait_for_function(f"() => document.getElementById('changes-select-{rows[0].id}').disabled")
    assert await page.locator("[x-text='selected.length']").inner_text() == "1"
    assert not await page.is_checked(f"#changes-select-{rows[0].id}")

    async with page.expect_request(lambda request: request.method == "PATCH" and "/proposals/bulk" in request.url) as submitted, swap_settles(page):
        await page.click("#changes-bulk-form button[value=reject]")
    tokens = parse_qs((await submitted.value).post_data or "").get("review_tokens", [])
    assert [token.split("|", 1)[0] for token in tokens] == [str(rows[1].id)]


async def test_the_previewed_bulk_approval_is_disabled_at_once_after_a_decision(page: Any, seed: Seeder) -> None:
    """The preview may list the row just decided, so its Approve stops working at once, not after the debounce and re-read."""
    rows = [await seed.proposal(filename=f"<set-6{index}>.mp3") for index in range(3)]
    await open_shell(page, "/s/rename?status=all")
    await open_bulk_panel(page)
    approve = page.locator("#changes-approval-preview button[type=submit]")
    await page.wait_for_function(
        "() => { const b = document.querySelector('#changes-approval-preview button[type=submit]'); return b && !b.matches(':disabled'); }"
    )
    assert (await approve.text_content() or "").strip() == "Approve these 3 previewed proposals"

    # Hold the re-read, so "at once" is measured before the new list could possibly have arrived.
    release = asyncio.Event()

    async def held(route: Any) -> None:
        await release.wait()
        await route.continue_()

    await page.route("**/proposals/bulk/preview*", held)
    await page.click(f"#rename-row-{rows[0].id} [data-review-action=approve]")
    await page.wait_for_function(f"() => document.querySelector('#rename-row-{rows[0].id} [data-review-action=undo]')")
    assert await approve.evaluate("b => b.matches(':disabled')"), "the stale preview is still approvable"
    # The old list stays on screen meanwhile, with no 'changed' hint and no loading line pushing the rows about.
    assert await approve.is_visible()
    assert not await page.get_by_text("Selection or threshold changed").is_visible()

    release.set()
    await page.wait_for_function(
        "() => { const b = document.querySelector('#changes-approval-preview button[type=submit]'); return b && !b.matches(':disabled') && b.textContent.includes('2'); }"
    )
    listed = await page.locator("#changes-approval-preview [data-preview-proposal]").evaluate_all("els => els.map(el => el.dataset.previewProposal)")
    assert str(rows[0].id) not in listed
