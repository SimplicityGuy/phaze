"""Shared navigation/readiness helpers for the seeded browser tests (phaze-8p1uq).

``test_shell_contract.py`` grew private copies of ``_open`` / ``_wait_for_stage`` when it was the
only file in this suite. It is not any more, and the readiness rules those helpers encode are the
non-obvious ones -- the ``networkidle`` trap and the ``data-stage`` trap each cost a run to find --
so they belong somewhere a new test file can reach them instead of being rediscovered.

That file is deliberately left alone: it is ``phaze-tzy6s.14``'s deliverable, its copies are
correct, and rewriting it to import from here would be churn on a file this bead was told to
extend rather than replace.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


async def open_shell(page: Any, path: str = "/s/summary") -> None:
    """Navigate and wait until the shell is actually interactive.

    Deliberately NOT ``wait_until="networkidle"``. The shell holds a 5s stats poll and opens SSE
    streams, so the network is never idle and that wait blocks until the timeout.
    """
    from playwright.async_api import Error as PlaywrightError

    response = await page.goto(path, wait_until="domcontentloaded")
    try:
        await page.wait_for_selector("#stage-workspace", state="attached", timeout=15_000)
        await page.wait_for_function("() => window.Alpine !== undefined && window.htmx !== undefined", timeout=15_000)
    except PlaywrightError as exc:
        # A bare selector timeout says nothing about WHICH half of the shell never arrived. Name the
        # status, the script globals and the start of the document so a flake is diagnosable from CI.
        html = await page.content()
        globals_seen = await page.evaluate("() => ({alpine: typeof window.Alpine, htmx: typeof window.htmx, ready: document.readyState})")
        raise AssertionError(
            f"shell never became interactive at {path}: status={response.status if response else None} globals={globals_seen} "
            f"document_length={len(html)} head={html[:600]!r}"
        ) from exc


async def open_bulk_panel(page: Any) -> None:
    """Open the Changes Review bulk-approval panel (phaze-0jm27): its preview is read only once it is open."""
    toggle = page.locator("#changes-bulk-toggle")
    await toggle.wait_for(state="attached")
    tools = page.locator("#changes-tools-toggle")
    # phaze-5wxqa: on a phone the Bulk approval button sits behind "Search, sort and bulk".
    if await tools.is_visible() and await tools.get_attribute("aria-expanded") != "true":
        await tools.click()
    await toggle.wait_for()
    if await toggle.get_attribute("aria-expanded") != "true":
        await toggle.click()
    await page.locator("#changes-bulk-panel").wait_for(state="visible")


async def confirm_bulk_approval(page: Any) -> None:
    """Press Approve in the previewed bulk approval's own dialog (phaze-5wxqa: no longer the browser's prompt)."""
    dialog = page.locator("#changes-bulk-confirm")
    await dialog.wait_for(state="visible")
    await dialog.locator("[data-bulk-confirm]").click()


async def cancel_bulk_approval(page: Any) -> None:
    """Close the previewed bulk approval's dialog with Cancel: nothing is sent."""
    dialog = page.locator("#changes-bulk-confirm")
    await dialog.wait_for(state="visible")
    await dialog.get_by_role("button", name="Cancel", exact=True).click()
    await dialog.wait_for(state="hidden")


async def wait_for_stage(page: Any, document_title: str) -> None:
    """Wait for an htmx rail swap to land, via the fragment's own ``data-document-title`` marker.

    NOT ``#stage-workspace``'s ``data-stage``: the rail swaps with ``hx-swap="innerHTML"``, so the
    container's attributes survive frozen at whatever the initial full-page render set.
    """
    await page.wait_for_function(
        """expected => {
            const marker = document.querySelector('#stage-workspace [data-document-title]');
            return marker !== null && marker.dataset.documentTitle === expected;
        }""",
        arg=document_title,
    )


# Paths the app polls on its own schedule, which settle exactly like an interaction does and must
# NOT satisfy an interaction's barrier. The shell's 5s /pipeline/stats poll runs on EVERY page, so
# without this filter a poll tick landing between arming the counter and the interaction's own settle
# would release the barrier early and reintroduce the race it exists to close -- rarely, which is the
# worst rate. The others are the per-surface self-polls this suite drives (agents table, lane detail).
#
# ``/proposals/review-counts`` (phaze-3n885) is not a poll but is excluded for the same reason: every Changes Review decision
# answers with an event that asks for it 300 ms later, so it is ISSUED AFTER the next interaction armed the barrier and, with a
# higher sequence number, settling it released the barrier before the interaction's own swap had landed (measured on
# test_reject_is_named_everywhere...: the row's undo was still in flight, 2 runs in 6 under load).
_SELF_POLL_PATHS = ("/pipeline/stats", "/admin/agents/_table", "/pipeline/lanes/", "/proposals/review-counts")

_SWAP_COUNTER = """paths => {
    if (!window.__phazeSwapCounterArmed) {
        window.__phazeSwapCounterArmed = true;
        window.__phazeIssued = 0;
        window.__phazeSettled = 0;
        window.__phazeSelfPollPaths = paths;
        document.body.addEventListener('htmx:beforeRequest', event => {
            event.detail.xhr.__phazeSeq = ++window.__phazeIssued;
        });
        document.body.addEventListener('htmx:afterSettle', event => {
            const path = (event.detail && event.detail.requestConfig && event.detail.requestConfig.path) || '';
            const seq = (event.detail && event.detail.xhr && event.detail.xhr.__phazeSeq) || 0;
            if (!window.__phazeSelfPollPaths.some(prefix => path.startsWith(prefix))) {
                window.__phazeSettled = Math.max(window.__phazeSettled, seq);
            }
        });
    }
    return window.__phazeIssued;
}"""


@contextlib.asynccontextmanager
async def swap_settles(page: Any) -> AsyncGenerator[None]:
    """Wrap an interaction that triggers an htmx swap; exit once that swap has SETTLED.

    ``settled()`` is the wrong barrier immediately after an interaction: it polls for zero in-flight
    requests, and right after ``page.click()`` returns there are usually none yet -- the request has
    not started -- so it passes instantly and guarantees nothing. Waiting on a post-condition in the
    swapped content is better but still lands one phase early, because htmx renders and then runs a
    separate SETTLE phase in which it finishes the node's attribute transitions and does its
    ``hx-push-url`` history bookkeeping.

    Driving a SECOND interaction inside that window is what this exists to avoid. Measured on the
    Audit filter tabs, which swap the container the tabs themselves live in: clicking the next tab the
    instant the previous tab's ``aria-pressed`` flipped lost the second click entirely -- no request
    was ever issued, the URL stayed on the first filter, and the test timed out. It reproduced 4 times
    in 6 isolated runs, and every attempt to observe it made it disappear, because each extra
    round-trip an instrumenting call adds is enough delay to close the window. That is the signature
    of a settle-phase race in the TEST, not a product defect: driven at operator speed, or with any
    pause at all, the tabs work correctly every time. With this barrier the same file ran 8 for 8.

    ``htmx:afterSettle`` is the event that says the phase is over, so it is the barrier the
    mechanism actually provides. Only the settle of a request ISSUED after arming counts
    (phaze-0ix2l): a row is visible at swap, a settle delay before ``afterSettle``, so a test that
    waited on that row and then armed could be released by the PREVIOUS swap's settle and read the
    page before its own request had answered. A retry around the click would have hidden the same race behind a
    green run.
    """
    before = await page.evaluate(_SWAP_COUNTER, list(_SELF_POLL_PATHS))
    yield
    await page.wait_for_function("n => window.__phazeSettled > n", arg=before)


async def click_swap(page: Any, selector: str) -> None:
    """Click an htmx control and wait for its swap to settle -- :func:`swap_settles` for one click.

    Read that context manager's docstring for why a settle barrier is the right one; this is the
    common case, where the interaction is a single click.
    """
    async with swap_settles(page):
        await page.click(selector)


async def settled_focus(page: Any, describe: str = "id", *, timeout_ms: int = 5_000) -> str:
    """Wait until focus stops moving, then return how the focused element describes itself.

    Every dismiss path in this app restores focus from an Alpine ``$nextTick`` -- deliberately, and
    with a comment saying why: a synchronous ``focus()`` is undone when the browser resets focus to
    ``<body>`` as the hidden panel's focused child is removed on the same tick. The consequence for a
    test is that the *observable* post-condition of a dismiss (the panel is gone) lands one tick
    BEFORE the focus restore, so reading ``document.activeElement`` immediately after it is a race
    that passes on a fast machine and fails on a slow one.

    Waiting for stability rather than for a specific expected id keeps the failure message useful:
    the caller still asserts, and still gets to say what it wanted and what it got, instead of a bare
    selector timeout.

    ``describe`` names the property to read back -- ``"id"`` or an attribute like ``"aria-label"``.
    """
    read = "el.id" if describe == "id" else f"el.getAttribute({describe!r})"
    script = f"""() => {{
        const el = document.activeElement;
        return el ? ({read} || '') : '';
    }}"""

    # An empty read means focus is on <body> (or an element with no such attribute), which is the
    # FAILURE this helper exists to report rather than a state to settle on -- so it never counts
    # towards stability. A genuinely broken restore therefore spends the full timeout and returns "",
    # and the caller's assertion says so plainly.
    #
    # phaze-39eiy: that "or an element with no such attribute" clause is a real diagnostic hazard,
    # not a parenthetical. "" is returned both when focus never stabilised (a genuine failure) AND
    # when it stabilised successfully on an element that simply has no `describe` attribute --
    # e.g. the default describe="id" mode on an id-less heading with only tabindex="-1". Those are
    # opposite outcomes sharing one return value. When investigating a "" result, confirm which one
    # actually happened via a second, independent signal (read document.activeElement directly, or
    # call with a describe that the landing element DOES carry) before concluding focus was lost --
    # do not infer failure from "" alone.
    previous = await page.evaluate(script)
    stable = 0
    for _ in range(max(1, timeout_ms // 100)):
        await page.wait_for_timeout(100)
        current = await page.evaluate(script)
        stable = stable + 1 if current == previous and current else 0
        if stable >= 2:
            return str(current)
        previous = current
    return str(previous)


async def wait_for_focus_on(page: Any, selector: str, *, timeout_ms: int = 15_000) -> None:
    """Wait (bounded) until ``document.activeElement`` IS the element ``selector`` matches.

    The right tool for a focus restore whose target has no ``id``: ``settled_focus`` never counts an
    id-less element as stable, so it burns its whole timeout there and the caller's single read
    afterwards can lose to a starved machine with no product bug (phaze-o1v0p). This waits for the
    exact post-condition instead, and on timeout fails with what the page actually looked like --
    the actual active element, whether the selector still matches a CONNECTED element, how many
    siblings are still ``inert``, and whether the record drawer is still open -- gathered in-page.
    """
    try:
        await page.wait_for_function(
            "selector => document.activeElement === document.querySelector(selector)",
            arg=selector,
            timeout=timeout_ms,
        )
    except Exception as exc:
        diagnostics = await page.evaluate(
            """selector => {
                const active = document.activeElement;
                const match = document.querySelector(selector);
                const body = document.getElementById('record-body');
                return {
                    active: active ? {
                        tag: active.tagName.toLowerCase(),
                        id: active.id,
                        classes: active.className && active.className.baseVal === undefined ? String(active.className) : '',
                        text: (active.textContent || '').trim().slice(0, 60),
                        isBody: active === document.body,
                    } : null,
                    selectorMatchesConnectedElement: !!match && match.isConnected,
                    inertSiblings: document.querySelectorAll('[inert]').length,
                    drawerOpen: !!body && body.checkVisibility(),
                };
            }""",
            selector,
        )
        raise AssertionError(f"focus never returned to {selector!r} within {timeout_ms} ms; page state: {diagnostics}") from exc


async def settled(page: Any) -> None:
    """Wait until htmx has no request in flight.

    The honest alternative to sprinkling ``wait_for_timeout``. htmx increments
    ``document.body`` request counters around every swap; polling for zero waits exactly as long as
    the interaction takes instead of a guessed constant, which is the difference between a test that
    is slow and a test that is flaky. Callers still assert on a specific post-condition afterwards
    -- this only establishes that the network step finished.
    """
    await page.wait_for_function("() => document.querySelectorAll('.htmx-request').length === 0")


async def record_lookup_loaded(page: Any, scope: str = "") -> None:
    """Wait until every lazily-loaded remote look-up slot under ``scope`` has been replaced by its panel.

    ``record/_record_content.html`` renders a ``[data-remote-lookup-slot]`` placeholder ("Loading look-up…") that an
    ``hx-trigger="load"`` GET swaps for the stored panel. A test that snapshots the record's text must wait for that
    swap, or two opens of the same file differ only by which one the GET had reached (phaze-wzfzo.19).
    """
    await page.wait_for_function("(scope) => !document.querySelector(`${scope} [data-remote-lookup-slot]`.trim())", arg=scope)
