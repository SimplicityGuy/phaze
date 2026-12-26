"""phaze-8p1uq: the ⌘K palette actually searching.

``test_shell_contract.py`` opens the palette and Escapes out of it, which covers the focus-trap and
focus-return contract and nothing else -- as the bead notes, it "never types a query". With an
empty corpus there was nothing to type: every query returns the same three static Navigate rows, so
a search box wired to the wrong endpoint, or a debounce that never fires, is indistinguishable from
one that works.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.browser.helpers import open_shell


pytestmark = pytest.mark.browser


# cmdk_modal.html debounces on `input changed delay:200ms`. The waits below are on the RESULT, not
# on this number -- it is here to document why a result is not expected synchronously.
_DEBOUNCE_MS = 200

# Invented filenames in the product's own naming shape (CLAUDE.md explicitly sanctions these:
# "invented example filenames that illustrate a naming format"). Nothing here comes from a real
# archive; the festival names are made up.
#
# WORD-SHAPED, and that is a requirement rather than flavour. ``/search/`` is Postgres full-text
# search, so the query is lexemes, not a substring match -- and Postgres's parser glues a trailing
# extension onto the word before it (``Live Set.mp3`` lexes as ``live`` + ``set.mp3``, which is why
# searching "set" finds nothing). A filename like ``<track-42>.mp3`` is therefore ONE opaque lexeme
# with no searchable word in it at all, and a palette test built on those names asserts the
# tokenizer's behaviour instead of the palette's. The distinguishing word is placed mid-name so it
# survives lexing intact.
NORWOOD = "Example Artist - Norwood Festival - Opening Set (2024).mp3"
HALCYON = "Another Artist - Halcyon Festival - Closing Set (2024).mp3"


async def _open_palette(page: Any) -> Any:
    await page.click("#cmdk-trigger")
    dialog = page.locator("#cmdk-dialog")
    await dialog.wait_for(state="visible")
    # The input carries `hx-trigger="load, ..."`, so the initial (empty-query) fetch lands first.
    await page.wait_for_function("() => document.querySelectorAll('#cmdk-results [role=\"option\"]').length > 0")
    return dialog


async def test_typing_a_query_returns_matching_files(page: Any, seed: Any) -> None:
    """A typed query reaches /search/ and the matching file comes back as a selectable row.

    Everything between the keystroke and the row is browser-only: the debounced ``hx-get``, the
    swap into ``#cmdk-results``, and ``onResults()`` rebuilding the roving-index list from the
    freshly-swapped DOM. The last of those is the subtle one -- ``@htmx:after-swap="onResults()"``
    is what keeps the keyboard nav pointed at rows that exist, and if it stops firing the palette
    still LOOKS right (rows render, hover works) while ↑/↓ and Enter operate on a stale list from
    the previous query, i.e. they open the wrong file.

    Two distinct files are seeded so the assertion is that the query FILTERED, not merely that
    something rendered. A palette that ignores ``q`` entirely passes a one-file version of this test.
    """
    await seed.file(filename=NORWOOD)
    await seed.file(filename=HALCYON)

    await open_shell(page)
    await _open_palette(page)

    await page.fill("#cmdk-dialog input[name='q']", "Norwood")
    await page.wait_for_function(
        """expected => {
            const results = document.getElementById('cmdk-results');
            return results && results.textContent.includes(expected);
        }""",
        arg=NORWOOD,
        timeout=15_000,
    )

    results = await page.locator("#cmdk-results").inner_text()
    assert HALCYON not in results, f"the query matched one set but the other came back too — the search term was ignored:\n{results}"

    # The roving list was rebuilt against the new rows (cmdk_modal.html's onResults()).
    active = await page.evaluate("document.querySelector('#cmdk-dialog input[name=\"q\"]').getAttribute('aria-activedescendant')")
    assert active, "aria-activedescendant is unset after a result swap — the roving index was not rebuilt"
    assert await page.locator(f"#{active}").count() == 1, f"aria-activedescendant points at {active!r}, which is not in the current results"


async def test_arrow_keys_move_the_active_row_within_the_typed_results(page: Any, seed: Any) -> None:
    """↓ advances the roving index over the rows the current query produced.

    ARIA listbox semantics implemented in JavaScript: the rows are static markup with
    ``role="option"`` and the ACTIVE one is tracked by ``aria-activedescendant`` on the input rather
    than by focus. That indirection is invisible to markup assertions and is the whole reason a
    screen-reader user can hear the palette's selection change at all.
    """
    await seed.file(filename=NORWOOD)
    await seed.file(filename=HALCYON)

    await open_shell(page)
    await _open_palette(page)

    await page.fill("#cmdk-dialog input[name='q']", "Festival")
    await page.wait_for_function(
        """() => document.querySelectorAll('#cmdk-results [role="option"]').length > 1""",
        timeout=15_000,
    )

    first = await page.evaluate("document.querySelector('#cmdk-dialog input[name=\"q\"]').getAttribute('aria-activedescendant')")
    await page.keyboard.press("ArrowDown")
    await page.wait_for_function(
        """previous => document.querySelector('#cmdk-dialog input[name="q"]').getAttribute('aria-activedescendant') !== previous""",
        arg=first,
    )

    second = await page.evaluate("document.querySelector('#cmdk-dialog input[name=\"q\"]').getAttribute('aria-activedescendant')")
    assert second != first, "ArrowDown did not move the active option"
    assert (
        await page.locator(f"#{second} [aria-selected], #{second}[aria-selected='true']").count() >= 1
        or (await page.locator(f"#{second}").get_attribute("aria-selected")) == "true"
    ), "the newly active row does not announce aria-selected=true"


async def test_a_query_that_matches_nothing_says_so_and_enter_does_nothing(page: Any, seed: Any) -> None:
    """phaze-ga13v (replaces the old "15 Navigate rows stay whatever is typed" pin, which was the defect).

    With a query, rows that do not match are hidden. A query matching nothing leaves one plain line, no
    options and nothing selected, and Enter must not navigate or fire anything.
    """
    await seed.file(filename=NORWOOD)

    await open_shell(page)
    await _open_palette(page)
    url_before = page.url

    await page.fill("#cmdk-dialog input[name='q']", "Nonexistent")
    await page.wait_for_function("() => document.getElementById('cmdk-results').textContent.includes('No matches for')", timeout=15_000)

    assert await page.locator("#cmdk-results [role='option']").count() == 0, "a query that matches nothing still offers rows"
    assert not await page.get_attribute("#cmdk-dialog input[name='q']", "aria-activedescendant")
    await page.keyboard.press("Enter")
    await page.wait_for_timeout(_DEBOUNCE_MS * 2)
    assert page.url == url_before, "Enter with nothing matching navigated somewhere"


async def test_exec_puts_execute_first_selected_and_enter_opens_it(page: Any, seed: Any) -> None:
    """phaze-ga13v: typing 'exec' leaves Execute as the first, selected row, and Enter opens it."""
    await open_shell(page)
    await _open_palette(page)

    await page.fill("#cmdk-dialog input[name='q']", "exec")
    await page.wait_for_function("() => document.querySelectorAll('#cmdk-results a[id^=cmdk-nav-]').length === 1", timeout=15_000)
    first = page.locator("#cmdk-results [role='option']").first
    assert await first.get_attribute("id") == "cmdk-nav-apply"
    assert await first.get_attribute("aria-selected") == "true"
    assert await page.get_attribute("#cmdk-dialog input[name='q']", "aria-activedescendant") == "cmdk-nav-apply"

    await page.keyboard.press("Enter")
    await page.wait_for_url("**/s/apply", timeout=15_000)


async def test_an_empty_query_selects_summary_a_safe_get(page: Any, seed: Any) -> None:
    """phaze-45uu kept: with an empty query every page is listed, and the selected default is the Summary link."""
    await open_shell(page)
    await _open_palette(page)
    assert await page.locator("#cmdk-results a[id^='cmdk-nav-']").count() == 15
    assert await page.get_attribute("#cmdk-dialog input[name='q']", "aria-activedescendant") == "cmdk-nav-summary"


async def test_file_matches_are_inside_the_visible_results_box(page: Any, seed: Any) -> None:
    """phaze-ga13v: a file query puts its match inside the scrollable box, not under 15 static rows."""
    await seed.file(filename=NORWOOD)
    await open_shell(page)
    await _open_palette(page)

    await page.fill("#cmdk-dialog input[name='q']", "Norwood")
    row = page.locator("#cmdk-results #cmdk-file-1")
    await row.wait_for(state="visible", timeout=15_000)
    box = await page.locator("#cmdk-results").bounding_box()
    rbox = await row.bounding_box()
    assert box is not None and rbox is not None
    assert box["y"] <= rbox["y"] and rbox["y"] + rbox["height"] <= box["y"] + box["height"] + 1, "the file match is outside the visible box"
    assert await page.get_attribute("#cmdk-dialog input[name='q']", "aria-activedescendant") == "cmdk-file-1"


async def test_a_command_only_match_is_never_selected_automatically(page: Any, seed: Any) -> None:
    """phaze-ga13v: a command that changes state (Run analysis) is not selected by default, so Enter cannot fire it."""
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    await open_shell(page)
    await _open_palette(page)

    await page.fill("#cmdk-dialog input[name='q']", "analysis")
    await page.wait_for_function("() => document.getElementById('cmdk-cmd-analyze') && !document.getElementById('cmdk-nav-summary')", timeout=15_000)
    assert not await page.get_attribute("#cmdk-dialog input[name='q']", "aria-activedescendant")
    assert await page.locator("#cmdk-cmd-analyze").get_attribute("aria-selected") == "false"
    await page.keyboard.press("Enter")
    await page.wait_for_timeout(_DEBOUNCE_MS * 2)
    assert not [u for u in posts if "/pipeline/" in u], f"Enter fired a state-changing command: {posts}"

    await page.keyboard.press("ArrowDown")
    assert await page.get_attribute("#cmdk-dialog input[name='q']", "aria-activedescendant") == "cmdk-cmd-analyze"


async def test_reopening_keeps_the_old_text_selected(page: Any, seed: Any) -> None:
    """phaze-ga13v: the old text is still there on reopen, fully selected, so typing replaces it."""
    await open_shell(page)
    await _open_palette(page)
    await page.fill("#cmdk-dialog input[name='q']", "exec")
    await page.keyboard.press("Escape")
    await page.locator("#cmdk-dialog").wait_for(state="hidden")
    await page.click("#cmdk-trigger")
    await page.locator("#cmdk-dialog").wait_for(state="visible")
    sel = await page.evaluate(
        "() => { const i = document.querySelector('#cmdk-dialog input[name=q]'); return [i.value, i.selectionStart, i.selectionEnd, document.activeElement === i]; }"
    )
    assert sel == ["exec", 0, 4, True], sel


_HOSTILE_Q = "\"'</script><img src=x onerror=window.__q_xss=1>&amp; {{7*7}}"


async def test_a_search_link_opens_the_palette_with_its_query_and_results(page: Any, seed: Any) -> None:
    """phaze-ga13v: /search/?q=X opens the palette holding X and its results; q is never interpreted."""
    from urllib.parse import quote

    await seed.file(filename=NORWOOD)
    await page.goto("/search/?q=Norwood", wait_until="domcontentloaded")
    await page.locator("#cmdk-dialog").wait_for(state="visible", timeout=15_000)
    assert await page.input_value("#cmdk-dialog input[name='q']") == "Norwood"
    await page.wait_for_function("e => document.getElementById('cmdk-results').textContent.includes(e)", arg=NORWOOD, timeout=15_000)

    await page.goto("/search/?q=" + quote(_HOSTILE_Q, safe=""), wait_until="domcontentloaded")
    await page.locator("#cmdk-dialog").wait_for(state="visible", timeout=15_000)
    assert await page.input_value("#cmdk-dialog input[name='q']") == _HOSTILE_Q
    await page.wait_for_function("() => document.getElementById('cmdk-results').textContent.includes('No matches for')", timeout=15_000)
    assert await page.evaluate("() => window.__q_xss === undefined"), "the query ran as script"
    assert await page.locator("#cmdk-results img, #cmdk-dialog img").count() == 0, "the query was parsed as markup"
    assert "{{7*7}}" in await page.locator("#cmdk-results").inner_text(), "the query was rendered through a template"


async def _slow_search(page: Any, slow_q: str, release: Any) -> None:
    """Hold the /search/ answer for ``slow_q`` until ``release`` is set; every other query goes straight through."""
    from urllib.parse import parse_qs, urlsplit

    async def handler(route: Any) -> None:
        if parse_qs(urlsplit(route.request.url).query).get("q") == [slow_q]:
            await release.wait()
        await route.continue_()

    await page.route("**/search/?q=*", handler)


async def test_a_slow_earlier_answer_never_replaces_a_newer_one(page: Any, seed: Any) -> None:
    """phaze-ga13v: the answer for 'Nor' is held back; 'Halcyon' lands first and must stay, selection included."""
    import asyncio

    await seed.file(filename=NORWOOD)
    await seed.file(filename=HALCYON)
    await open_shell(page)
    await _open_palette(page)

    release = asyncio.Event()
    await _slow_search(page, "Norwood", release)
    await page.fill("#cmdk-dialog input[name='q']", "Norwood")
    await page.wait_for_timeout(_DEBOUNCE_MS * 2)  # the slow request is now in flight
    await page.fill("#cmdk-dialog input[name='q']", "Halcyon")
    await page.wait_for_function("e => document.getElementById('cmdk-results').textContent.includes(e)", arg=HALCYON, timeout=15_000)
    selected = await page.get_attribute("#cmdk-dialog input[name='q']", "aria-activedescendant")

    release.set()
    await page.wait_for_timeout(_DEBOUNCE_MS * 4)
    text = await page.locator("#cmdk-results").inner_text()
    assert HALCYON in text and NORWOOD not in text, "a slow earlier answer replaced the newer one"
    assert await page.get_attribute("#cmdk-dialog input[name='q']", "aria-activedescendant") == selected


async def test_enter_while_a_search_is_pending_acts_once_on_the_settled_result(page: Any, seed: Any) -> None:
    """phaze-ga13v: Enter during a pending search waits, then opens the settled best match exactly once."""
    import asyncio

    await open_shell(page)
    await _open_palette(page)
    release = asyncio.Event()
    hits: list[str] = []
    page.on("request", lambda r: hits.append(r.url) if r.url.endswith("/s/apply") else None)

    async def handler(route: Any) -> None:
        await release.wait()
        await route.continue_()

    await page.route("**/search/?q=exec", handler)
    await page.fill("#cmdk-dialog input[name='q']", "exec")
    await page.keyboard.press("Enter")
    await page.keyboard.press("Enter")
    await page.wait_for_timeout(_DEBOUNCE_MS * 3)
    assert not page.url.endswith("/s/apply"), "Enter acted before the search settled"
    release.set()
    await page.wait_for_url("**/s/apply", timeout=15_000)
    assert len(hits) == 1, hits


async def test_closing_the_palette_cancels_a_pending_enter(page: Any, seed: Any) -> None:
    """phaze-ga13v: Enter waiting on a slow search is dropped when the palette closes, and when the text changes."""
    import asyncio

    await open_shell(page)
    await _open_palette(page)
    url_before = page.url
    release = asyncio.Event()

    async def handler(route: Any) -> None:
        await release.wait()
        await route.continue_()

    await page.route("**/search/?q=exec", handler)
    await page.fill("#cmdk-dialog input[name='q']", "exec")
    await page.keyboard.press("Enter")
    await page.keyboard.press("Escape")
    await page.locator("#cmdk-dialog").wait_for(state="hidden")
    release.set()
    await page.wait_for_timeout(_DEBOUNCE_MS * 4)
    assert page.url == url_before, "a cancelled Enter still navigated after the palette closed"


async def test_the_palette_survives_a_stage_swap(page: Any, seed: Any) -> None:
    """The palette is chrome: a rail swap must not destroy it.

    ``shell.html`` mounts the cmdk modal outside ``#stage-workspace`` precisely so a stage swap
    never re-renders or destroys it. Destroyed, ⌘K stops working after the first navigation --
    which is unreachable from a server test (there is only ever one render) and easy to reintroduce
    by moving the include inside the workspace for tidiness.
    """
    await seed.file(filename=NORWOOD)
    await open_shell(page)

    await page.click('a[data-rail-stage="files"]')
    await page.wait_for_function(
        """() => document.querySelector('#stage-workspace [data-document-title]')?.dataset.documentTitle === 'Files'""",
    )

    dialog = await _open_palette(page)
    assert await dialog.is_visible(), "the command palette stopped opening after a stage swap"

    await page.fill("#cmdk-dialog input[name='q']", "Norwood")
    await page.wait_for_function(
        """expected => document.getElementById('cmdk-results').textContent.includes(expected)""",
        arg=NORWOOD,
        timeout=15_000,
    )


async def test_a_command_outcome_is_not_destroyed_by_the_next_keystroke(page: Any, seed: Any) -> None:
    """phaze-jng72: the ⌘K outcome live region survives a search swap AS THE SAME NODE.

    The region used to be rendered by ``palette_results.html``, i.e. inside ``#cmdk-results`` — the
    debounced search's ``hx-swap="innerHTML"`` target. Two things were wrong with that, and only
    the first is visible to a markup assertion: the listbox owned a ``role="status"`` child (invalid
    ARIA, axe critical), and every command outcome swapped into it was DELETED by the next
    keystroke. A live region announces a mutation of a node the screen reader is already observing,
    so a region that is replaced wholesale announces nothing — the operator got no feedback at all
    from a ⌘K command.

    Existence is therefore not the property to assert: a fresh, empty ``#cmdk-command-result``
    re-rendered by the swap satisfies "it exists" while being exactly the bug. This holds a direct
    JS reference to the node and an expando written onto it, neither of which can survive
    re-rendering, and checks both after a swap the test proves actually happened.
    """
    await seed.file(filename=NORWOOD)
    await seed.file(filename=HALCYON)

    await open_shell(page)
    await _open_palette(page)

    await page.fill("#cmdk-dialog input[name='q']", "Norwood")
    await page.wait_for_function(
        """expected => document.getElementById('cmdk-results').textContent.includes(expected)""",
        arg=NORWOOD,
        timeout=15_000,
    )

    outside = await page.evaluate(
        """() => {
            const region = document.getElementById('cmdk-command-result');
            const results = document.getElementById('cmdk-results');
            return !!region && !!results && !results.contains(region);
        }"""
    )
    assert outside, "#cmdk-command-result is inside #cmdk-results — the swap target destroys it on every keystroke"

    # Stand in for a command's hx-swap into the region (the real command posts to /pipeline/* behind
    # an hx-confirm; what is under test is the region's survival, not the pipeline).
    await page.evaluate(
        """() => {
            const region = document.getElementById('cmdk-command-result');
            region.innerHTML = 'Queued for analysis.';
            region.dataset.jng72 = 'stamped';
            window.__cmdkOutcomeNode = region;
        }"""
    )

    # A keystroke that demonstrably re-swaps #cmdk-results.
    await page.fill("#cmdk-dialog input[name='q']", "Halcyon")
    await page.wait_for_function(
        """expected => document.getElementById('cmdk-results').textContent.includes(expected)""",
        arg=HALCYON,
        timeout=15_000,
    )
    await page.wait_for_function(
        """gone => !document.getElementById('cmdk-results').textContent.includes(gone)""",
        arg=NORWOOD,
        timeout=15_000,
    )

    after = await page.evaluate(
        """() => {
            const region = document.getElementById('cmdk-command-result');
            return {
                present: !!region,
                same_node: region === window.__cmdkOutcomeNode,
                stamped: region ? region.dataset.jng72 === 'stamped' : false,
                text: region ? region.textContent.trim() : null,
            };
        }"""
    )
    assert after["present"], "the ⌘K outcome live region vanished after a search swap"
    assert after["same_node"], (
        "the ⌘K outcome live region was REPLACED by the search swap — an announcement made into it is destroyed before it is read"
    )
    assert after["stamped"], "the ⌘K outcome live region lost its node identity across the swap"
    assert after["text"] == "Queued for analysis.", f"the announced command outcome was wiped by the next keystroke: {after['text']!r}"


async def test_retyping_the_same_text_then_enter_acts_once(page: Any, seed: Any) -> None:
    """phaze-ga13v: pasting the text that is already answered sends no request, so Enter must not wait for one.

    htmx's ``input changed`` trigger sends nothing when the value did not change. If the palette marked itself
    "waiting" on every input event, Enter after that paste would be queued for ever.
    """
    hits: list[str] = []
    page.on("request", lambda r: hits.append(r.url) if r.url.endswith("/s/apply") else None)
    await open_shell(page)
    await _open_palette(page)
    await page.fill("#cmdk-dialog input[name='q']", "exec")
    await page.wait_for_function("() => document.querySelectorAll('#cmdk-results a[id^=cmdk-nav-]').length === 1", timeout=15_000)
    await page.keyboard.press("Escape")
    await page.locator("#cmdk-dialog").wait_for(state="hidden")
    await page.click("#cmdk-trigger")
    await page.locator("#cmdk-dialog").wait_for(state="visible")

    await page.keyboard.insert_text("exec")  # replaces the selected old text with the identical text
    assert await page.input_value("#cmdk-dialog input[name='q']") == "exec"
    await page.keyboard.press("Enter")
    await page.wait_for_url("**/s/apply", timeout=5_000)
    assert len(hits) == 1, hits


async def test_a_search_link_whose_query_equals_the_box_does_not_wait_for_ever(page: Any, seed: Any) -> None:
    """phaze-ga13v: the seeded text is marked pending only when it differs from what was last answered."""
    await open_shell(page, "/?palette=1&q=exec")
    await page.locator("#cmdk-dialog").wait_for(state="visible", timeout=15_000)
    await page.wait_for_function("() => document.querySelectorAll('#cmdk-results a[id^=cmdk-nav-]').length === 1", timeout=15_000)
    await page.keyboard.press("Enter")
    await page.wait_for_url("**/s/apply", timeout=5_000)
