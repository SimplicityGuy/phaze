"""phaze-z4o10: the rail's two Changes counts (review and Execute ready) move together after a decision.

The decision's own answer does not carry counts (phaze-3n885 keeps the tag read out of the request); it announces
``changes-review-changed`` and the page then makes one debounced ``GET /proposals/review-counts``. That one response now
carries BOTH rail counts. These tests drive the real page through Approve, Reject, Undo and a bulk approval, and sample every
painted frame: no frame may show one count updated and the other not, and the last frame must show the true pair. The delay
from the press to the second count being right is measured and bounded.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from tests.browser.helpers import open_bulk_panel, open_shell, swap_settles


pytestmark = pytest.mark.browser


if TYPE_CHECKING:
    from tests.browser.seed import Seeder


# One requestAnimationFrame sampler: every painted frame's pair of rail counts, with the time of the press that started it.
_INSTALL = """() => {
    window.__frames = [];
    window.__press = null;
    document.addEventListener('click', () => { window.__press = performance.now(); }, true);
    const pair = () => { const s = Alpine.store('pipeline'); return [s.reviewPending, s.executeReady]; };
    let last = null;
    const tick = () => {
        const now = pair();
        if (last === null || now[0] !== last[0] || now[1] !== last[1]) { window.__frames.push({ t: performance.now(), pair: now }); last = now; }
        requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
}"""


async def _pair(page: Any) -> list[Any]:
    return await page.evaluate("() => { const s = Alpine.store('pipeline'); return [s.reviewPending, s.executeReady]; }")


async def _settle_to(page: Any, expected: list[int]) -> None:
    """Wait for the rail pair to be ``expected``; a timeout reports the pair it ended on."""
    try:
        await page.wait_for_function(
            "(want) => { const s = Alpine.store('pipeline'); return s.reviewPending === want[0] && s.executeReady === want[1]; }",
            arg=expected,
            timeout=8000,
        )
    except Exception as exc:
        raise AssertionError(f"the rail never showed {expected}; it shows {await _pair(page)}") from exc


async def _act(page: Any, before: list[int], after: list[int], do: Any) -> float:
    """Run one action; return ms from the press to the rail showing ``after``. No painted frame may mix ``before`` and ``after``."""
    await page.evaluate("() => { window.__frames = []; window.__press = null; }")
    await do()
    await _settle_to(page, after)
    await asyncio.sleep(0.5)  # frames painted after the settle (a late poll or a second write) must still agree
    frames = await page.evaluate("() => ({ frames: window.__frames, press: window.__press })")
    seen = [f["pair"] for f in frames["frames"]]
    assert all(pair in (before, after) for pair in seen), f"a frame showed one count moved and not the other: {seen} (before {before}, after {after})"
    assert seen[-1] == after, seen
    arrived = next(f["t"] for f in frames["frames"] if f["pair"] == after)
    assert frames["press"] is not None
    return float(arrived - frames["press"])


async def test_both_rail_counts_follow_approve_reject_undo_and_bulk_approve_together(page: Any, seed: Seeder) -> None:
    rows = [await seed.proposal(filename=f"<set-0{index}>.mp3") for index in range(3)]
    await open_shell(page, "/s/rename?status=all")
    await open_bulk_panel(page)
    first, second, _third = (f"#rename-row-{row.id}" for row in rows)
    await page.evaluate(_INSTALL)
    # Let the page's own first read settle: three pending, none approved.
    await page.evaluate("() => document.body.dispatchEvent(new CustomEvent('changes-review-changed'))")
    await _settle_to(page, [3, 0])

    async def approve() -> None:
        async with swap_settles(page):
            await page.click(f"{first} [data-review-action=approve]")

    async def reject() -> None:
        async with swap_settles(page):
            await page.click(f"{second} [data-review-action=reject]")

    async def undo() -> None:
        async with swap_settles(page):
            await page.click(f"{first} [data-review-action=undo]")

    async def bulk() -> None:
        page.once("dialog", lambda dialog: asyncio.ensure_future(dialog.accept()))
        async with swap_settles(page):
            await page.click("#changes-approval-preview button[type=submit]")

    delays = {
        "approve": await _act(page, [3, 0], [2, 1], approve),
        "reject": await _act(page, [2, 1], [1, 1], reject),
        "undo": await _act(page, [1, 1], [2, 0], undo),
        "bulk approve": await _act(page, [2, 0], [0, 2], bulk),
    }
    print(f"press-to-both-counts-right (ms): {delays}")
    # The debounce is 300 ms; the read and the swap ride on top of it.
    assert all(ms < 2000 for ms in delays.values()), delays
