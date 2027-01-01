"""phaze-tzy6s.14 (CR-14-2): the Files workspace and the record slide-in it opens.

``/s/files`` was reachable from the suite but never driven: the all-workspace console-error sweep
loaded it once and the responsive matrix measured it for overflow, and nothing clicked anything on
it. Everything below needs a browser, and two of them need a browser holding SEEDED rows -- an
empty Files table renders neither a Details button nor a row to filter away.

The record slide-in is the "files detail" half. It is chrome that lives OUTSIDE ``#stage-workspace``
(``shell/partials/record_host.html``), is opened by an Alpine ``record:open`` event dispatched from a
row, and is FILLED by a separate htmx GET. Server-side that is three unrelated fragments; only a
browser can say whether a click on a row in one of them ends with the right file's record on screen,
focused, and dismissible back to where the operator was.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, date, datetime
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from phaze.models.analysis import AnalysisResult
from phaze.models.metadata import FileMetadata
from tests.browser.helpers import click_swap, open_shell, settled, settled_focus, swap_settles


pytestmark = pytest.mark.browser


# phaze-1cbyn: the Files table renders each file ONCE (the phone card is the same row restyled), so
# this is simply the table. It used to scope past a second, card copy of every Details button.
_DESKTOP_TABLE = "#files-table-view table.files-matrix"

# An INVENTED filename in the product's naming shape (CLAUDE.md sanctions these explicitly), used by
# the ⌘K path only. It has to be word-shaped for the reason test_command_palette_search.py documents
# at length: ``/search/`` is Postgres full-text search, so a ``<track-01>.mp3`` placeholder is one
# opaque lexeme with no searchable word in it and no query would ever surface it as a palette row.
_PALETTE_FILENAME = "Example Artist - Norwood Festival - Opening Set (2024).mp3"


def _details_button(file_id: Any) -> str:
    return f'{_DESKTOP_TABLE} button[hx-get="/record/{file_id}"]'


async def _record_dialog_label(page: Any) -> str:
    """The record panel's live ``aria-label``.

    Read through ``#record-body``'s own ancestor rather than by selecting on
    ``[role=dialog][aria-modal=true]``: the command palette (``cmdk_modal.html``) is a second element
    matching that selector and is earlier in the document, so a selector-based read silently asserts
    against the palette instead -- it returned "Command palette" on the first draft of this file.
    """
    return str(await page.evaluate("document.getElementById('record-body').closest('[role=dialog]').getAttribute('aria-label')"))


async def _wait_for_record(page: Any) -> None:
    """Wait until the record body has swapped in AND been revealed.

    The after-swap handler refines the aria-label and flips ``loaded`` (which is what reveals
    ``#record-body`` through ``x-show``), so waiting on the heading alone can observe the panel one
    Alpine tick before either has happened. Visibility is the honest post-condition: it is the last
    of the three to land.
    """
    await page.wait_for_selector("#record-body h2, #record-dock-body h2")
    await page.wait_for_function(
        "() => [...document.querySelectorAll('#record-body, #record-dock-body')].some(host => host.checkVisibility() && host.querySelector('h2'))"
    )


async def _settled_focus_in_record(page: Any, *, timeout_ms: int = 5_000) -> str:
    """Wait, bounded, for focus to land inside ``#record-body``; describe where it ended up.

    A bounded wait rather than a bare read, for the reason ``helpers.settled_focus`` documents on the
    dismiss side: the focus move is queued in JavaScript, so it lands AFTER the post-condition a test
    can wait on. Here it is queued behind the x-show reveal specifically (phaze-f65nu), so it is one
    or more animation frames later than ``#record-body`` becoming visible -- reading
    ``document.activeElement`` the instant ``_wait_for_record`` returns is a race that passes on a
    fast machine and fails on a slow one.

    Returns a description of the focused element either way, so the caller's assertion can name what
    it got instead of raising a bare selector timeout.
    """
    describe = """() => {
        const el = document.activeElement;
        if (! el) return 'nothing';
        const inside = document.getElementById('record-body').contains(el);
        return (inside ? 'IN ' : 'OUT ') + el.tagName + '[' + (el.getAttribute('aria-label') || el.textContent.trim().slice(0, 40)) + ']';
    }"""
    for _ in range(max(1, timeout_ms // 100)):
        where = str(await page.evaluate(describe))
        if where.startswith("IN "):
            return where
        await page.wait_for_timeout(100)
    return str(await page.evaluate(describe))


@pytest.mark.parametrize("viewport_width", [768, 1440, 1920])
async def test_stage_pills_fit_after_restoring_narrow_columns(page: Any, seed: Any, viewport_width: int) -> None:
    """Old saved widths must not let pills cross cell borders at any table breakpoint."""
    record = await seed.file(filename="song.mp3")
    failed = await seed.file(filename="failed.mp3")
    seed.session.add(FileMetadata(file_id=failed.id, failed_at=datetime.now(UTC)))
    seed.session.add(AnalysisResult(file_id=failed.id, failed_at=datetime.now(UTC)))
    await seed.session.commit()
    await page.set_viewport_size({"width": viewport_width, "height": 1000})
    await page.add_init_script("""localStorage.setItem('phaze-pipeline-col-widths', JSON.stringify({
        File: 140, Metadata: 64, Analyze: 80, Tracklist: 90, Propose: 64, Review: 64, Execute: 64
    }));""")
    await open_shell(page, "/s/files")
    await page.wait_for_selector(f"#files-stage-pill-metadata-{record.id}", state="attached")
    geometry = await page.evaluate("""() => [...document.querySelectorAll('#files-table-view tbody tr[id] td')]
        .filter(cell => cell.checkVisibility()).flatMap(cell => [...cell.querySelectorAll('.rounded-full, button[hx-post]')].map(pill => {
            const c = cell.getBoundingClientRect(), p = pill.getBoundingClientRect(), r = cell.closest('tr').getBoundingClientRect();
            return {text: pill.innerText, left: p.left - c.left, right: c.right - p.right, row_right: r.right - p.right};
        }))""")
    assert geometry, "every width renders the stage status pills (phaze-1cbyn: the card shows them too)"
    if viewport_width >= 1440:
        # The table layout: saved widths below a column's floor are clamped to it, so pills stay inside.
        assert all(item["left"] >= 8 and item["right"] >= 8 for item in geometry), geometry
    else:
        # The card layout: each labeled pill sits inside its card, and the next-action text inside its cell.
        assert all(item["row_right"] >= 0 for item in geometry), geometry
        layout = await page.evaluate("""() => [...document.querySelectorAll('#files-table-view [id^=files-current-status-]')].map(summary => {
            const cell = summary.closest('td').getBoundingClientRect();
            const details = summary.closest('td').nextElementSibling.getBoundingClientRect();
            const range = document.createRange(); range.selectNodeContents(summary);
            return {right: Math.max(...[...range.getClientRects()].map(r => r.right)), cellRight: cell.right, cellBottom: cell.bottom,
                    detailsTop: details.top};
        })""")
        # On the card the summary takes a full line and Details sits on the line below it.
        assert layout and all(item["right"] <= item["cellRight"] and item["cellBottom"] <= item["detailsTop"] for item in layout), layout
    assert (
        await page.locator(f"#files-stage-pill-metadata-{record.id}").evaluate("el => el.closest('tr').querySelector('td span').textContent.trim()")
        == "song.mp3"
    )
    legend = page.locator("#files-table-view [data-stage-legend]")
    assert await legend.locator("[data-stage-bucket]").count() == 7
    assert await legend.get_attribute("aria-hidden") is None
    gap = await legend.evaluate("el => el.parentElement.getBoundingClientRect().bottom - el.getBoundingClientRect().bottom")
    assert gap >= 16


async def test_metadata_eligible_badge_shows_count_and_omits_placeholder_tags(page: Any, seed: Any) -> None:
    await seed.file(filename="pending.mp3")
    await open_shell(page, "/s/metadata")
    await page.wait_for_selector("#metadata-files-view table")
    badge = page.locator('[aria-label="Metadata: eligible files"]')
    assert "1" in await badge.inner_text()
    assert "EXISTING TAGS" not in (await page.locator("#metadata-files-view thead").inner_text()).upper()


async def test_analyze_lanes_heading_has_top_padding(page: Any) -> None:
    await open_shell(page, "/s/analyze")
    gap = await page.locator("#analyze-lanes-heading").evaluate("""el =>
        el.getBoundingClientRect().top - el.closest('section').getBoundingClientRect().top""")
    assert gap >= 16


@pytest.mark.usefixtures("modal_width")
async def test_opening_a_file_record_names_that_file(page: Any, seed: Any) -> None:
    """The open contract of the record slide-in, which no server-side assertion reaches.

    Three separate things have to happen for one click, across fragments the server renders
    independently and never together: the Alpine ``record:open`` dispatch has to flip the host
    visible, the htmx GET has to land in ``#record-body``, and ``hx-on::after-swap`` has to refine
    the dialog's ``aria-label`` from the generic "File record" to the loaded file's name.

    The aria-label refinement is the accessibility crux: the panel is ``role="dialog"``
    ``aria-modal="true"`` with the shell behind it inert, so its label is the ONLY thing announcing
    which file a screen-reader operator is now looking at. It is computed in JavaScript from the
    swapped heading's ``textContent`` -- there is no server-rendered form of it to assert on.

    Whether focus actually ENTERS the dialog is a separate claim, asserted on its own by
    ``test_opening_a_record_moves_focus_into_the_dialog`` below (phaze-f65nu).
    """
    target = await seed.file(filename="<track-01>.mp3")
    await seed.file(filename="<track-02>.m4a", file_type="m4a")

    await open_shell(page, "/s/files")
    await settled(page)

    assert await _record_dialog_label(page) == "File record", "the record panel is labelled for a file before any file has been opened"

    await page.click(_details_button(target.id))
    await _wait_for_record(page)

    assert await _record_dialog_label(page) == "File record: <track-01>.mp3", (
        "the record dialog's aria-label was not refined to the opened file — a screen-reader operator is told only 'File record'"
    )
    assert await page.locator("#record-body").is_visible(), "the record body never became visible"
    assert target.current_path in await page.locator("#record-body").inner_text(), "the record shows a different file than the row that opened it"


@pytest.mark.usefixtures("modal_width")
async def test_record_drawer_opens_the_same_file_as_a_full_page(page: Any, seed: Any) -> None:
    """The drawer's ordinary link reaches an addressable page with stable section anchors."""
    target = await seed.file(filename="<track-01>.mp3")

    await open_shell(page, "/s/files")
    await settled(page)
    await page.click(_details_button(target.id))
    await _wait_for_record(page)

    full_page_link = page.locator(f'#record-body a[href="/files/{target.id}"]')
    # ``inner_text`` applies the link's intentional uppercase text-transform; the DOM label is the
    # stable product copy this assertion owns.
    assert (await full_page_link.text_content() or "").strip() == "Open full page"
    await full_page_link.click()
    await page.wait_for_url(f"**/files/{target.id}")

    assert await page.locator(f'[data-file-id="{target.id}"]').is_visible()
    assert target.current_path in await page.locator("main").inner_text()
    for anchor in ("analysis", "tracklist", "history"):
        assert await page.locator(f"#{anchor}").count() == 1
        assert await page.locator(f'a[href="#{anchor}"]').count() == 1


@pytest.mark.usefixtures("modal_width")
async def test_record_drawer_and_full_page_show_the_same_complete_latest_tracklist(page: Any, seed: Any) -> None:
    """The shared record partial keeps stored track order identical in both views."""
    from phaze.models.tracklist import Tracklist, TracklistTrack, TracklistVersion

    target = await seed.file(filename="<set-01>.mp3")
    tracklist = Tracklist(
        external_id="synthetic-browser-set",
        source_url="https://example.test/tracklist",
        file_id=target.id,
        match_confidence=94,
        artist="Synthetic Artist",
        event="Synthetic Festival",
        date=date(2026, 8, 1),
    )
    seed.session.add(tracklist)
    await seed.session.flush()
    version = TracklistVersion(tracklist_id=tracklist.id, version_number=1)
    seed.session.add(version)
    await seed.session.flush()
    seed.session.add_all(
        [
            TracklistTrack(version_id=version.id, position=1, timestamp="00:00", artist="First Artist", title="Opening Track", label="First Label"),
            TracklistTrack(
                version_id=version.id,
                position=2,
                timestamp="04:32",
                artist="Second Artist",
                title="Closing Track",
                label="Second Label",
                is_mashup=True,
                remix_info="Synthetic Remix",
            ),
        ]
    )
    tracklist.latest_version_id = version.id
    await seed.session.commit()

    await open_shell(page, "/s/files")
    await settled(page)
    await page.click(_details_button(target.id))
    await _wait_for_record(page)

    drawer_text = await page.locator("#record-body #tracklist").inner_text()
    assert "Stored tracklist" in drawer_text
    assert "match confidence" not in drawer_text
    assert "2 tracks" in drawer_text
    assert drawer_text.index("Opening Track") < drawer_text.index("Closing Track")
    assert all(value in drawer_text for value in ("00:00", "04:32", "mashup", "Synthetic Remix", "Second Label"))

    await page.locator(f'#record-body a[href="/files/{target.id}"]').click()
    await page.wait_for_url(f"**/files/{target.id}")
    page_text = await page.locator("main #tracklist").inner_text()
    assert page_text == drawer_text


@pytest.mark.usefixtures("modal_widths")
async def test_opening_a_record_moves_focus_into_the_dialog(page: Any, seed: Any) -> None:
    """A modal dialog must take the keyboard with it when it opens.

    phaze-f65nu, FOUND BY THIS TEST and now fixed: opening a record used to leave focus on the
    Details button that opened it -- an element ``x-trap.inert`` has just marked inert -- so an
    ``aria-modal`` dialog opened with the keyboard operator outside it and the refined aria-label was
    never announced. ``record_host.html``'s after-swap handler flipped ``loaded = true`` and called
    ``h.focus()`` on the next statement, but ``loaded`` is what reveals ``#record-body`` through
    ``x-show``, and Alpine defers that reveal onto a later task -- so the focus ran against a
    ``display:none`` element and silently no-opped. The handler now waits for the reveal.

    Kept as a running assertion rather than a comment: the panel is ``aria-modal="true"`` and inert-s
    the shell behind it, so "did focus follow the dialog" is not a nicety here -- it decides whether
    the operator is inside the trap or stranded next to it. Only a browser can answer it, because
    both the reveal and the focus call happen in JavaScript after the swap.
    """
    target = await seed.file(filename="<track-01>.mp3")

    await open_shell(page, "/s/files")
    await settled(page)
    await page.click(_details_button(target.id))
    await _wait_for_record(page)

    where = await _settled_focus_in_record(page)
    assert where.startswith("IN "), f"focus is outside the open record dialog — landed on {where}"
    assert await page.evaluate("document.activeElement.tagName") == "H2", (
        f"focus entered the record but not on its heading ({where}) — the heading is the tabindex=-1 landing "
        "point that names the opened file to a screen reader"
    )


@pytest.mark.usefixtures("modal_widths")
async def test_opening_a_record_from_the_command_palette_also_moves_focus_into_it(page: Any, seed: Any) -> None:
    """The ⌘K Files row is the second opener of the SAME host, so it gets the same guarantee.

    A palette row and a Details button reach ``record_host.html`` by different routes -- different
    template, different fragment, and the palette additionally closes ITSELF on ``record:open`` -- but
    they share one after-swap handler, so covering only one of them leaves the other free to regress
    on its own. The palette path is also the harsher case: it dismisses the layer the operator was
    typing in, so a record that fails to take focus leaves it on a row inside a now-hidden palette
    rather than merely on a still-visible button.
    """
    await seed.file(filename=_PALETTE_FILENAME)

    await open_shell(page, "/s/files")
    await settled(page)

    await page.click("#cmdk-trigger")
    await page.locator("#cmdk-dialog").wait_for(state="visible")
    await page.fill("#cmdk-dialog input[name='q']", "Norwood")
    await page.wait_for_selector("#cmdk-file-1", timeout=15_000)
    await page.click("#cmdk-file-1")
    await _wait_for_record(page)

    assert await _record_dialog_label(page) == f"File record: {_PALETTE_FILENAME}", (
        "the palette opened a record that does not announce the row's file"
    )
    where = await _settled_focus_in_record(page)
    assert where.startswith("IN "), f"a record opened from the command palette left focus outside it — landed on {where}"


@pytest.mark.usefixtures("modal_widths")
async def test_dismissing_a_record_returns_focus_to_the_row_that_opened_it(page: Any, seed: Any) -> None:
    """Esc closes the slide-in and puts the keyboard back where it was.

    ``record_host.html`` records the opener element on ``show()`` and refocuses it from a
    ``$nextTick`` on ``hide()`` -- deferred precisely because a synchronous focus is undone when the
    browser resets focus to ``<body>`` as the hidden panel's focused child is removed on the same
    tick. That ordering bug is invisible everywhere except in a real browser: the code reads
    correctly either way, and the symptom is a keyboard operator dumped at the top of the document
    after every record they close.
    """
    target = await seed.file(filename="<track-01>.mp3")

    await open_shell(page, "/s/files")
    await settled(page)
    await page.click(_details_button(target.id))
    await _wait_for_record(page)

    await page.keyboard.press("Escape")
    await page.wait_for_function("() => !document.getElementById('record-body').checkVisibility()")

    focused_label = await settled_focus(page, "aria-label")
    assert focused_label == f"Open details for {target.original_filename}", (
        f"Esc left focus on {focused_label!r} instead of returning it to the Details button that opened the record"
    )


@pytest.mark.usefixtures("modal_widths")
async def test_opening_a_second_record_never_leaves_the_first_file_on_screen(page: Any, seed: Any) -> None:
    """phaze-7yet: the panel must not display the PREVIOUS file while the next one is in flight.

    ``show()`` flips the panel visible synchronously and always wins the race against the async
    ``GET /record/{id}``, so ``#record-body`` still holds the last open's content — including its live
    Approve / Skip controls, wired to the *previous* file's proposal ids — for the duration of the
    fetch. The guard is a ``loaded`` flag reset on every ``show()`` and flipped true only by the
    after-swap handler, which is a pure runtime state machine: the server renders one record fragment
    per request and cannot express "which file was on screen while this one loaded".

    Asserting on the dialog's ``aria-label`` rather than on the body text is deliberate. The label is
    reset to the generic "File record" only when a response carries no ``<h2>``; on a normal second
    open it goes straight from file A's name to file B's, so a stale label is the observable form of
    a stale panel.
    """
    first = await seed.file(filename="<track-01>.mp3")
    second = await seed.file(filename="<track-02>.m4a", file_type="m4a")

    await open_shell(page, "/s/files")
    await settled(page)

    await page.click(_details_button(first.id))
    await _wait_for_record(page)
    assert await _record_dialog_label(page) == "File record: <track-01>.mp3"

    await page.keyboard.press("Escape")
    await page.wait_for_function("() => !document.getElementById('record-body').checkVisibility()")

    await page.click(_details_button(second.id))
    await _wait_for_record(page)

    assert await _record_dialog_label(page) == "File record: <track-02>.m4a", "the second open still announces the first file"
    body = await page.locator("#record-body").inner_text()
    assert second.current_path in body, "the second file's record never landed"
    assert first.current_path not in body, "the previous file's record is still mounted underneath the second — the phaze-7yet stale-panel defect"


async def test_filtering_the_files_table_swaps_in_place_without_nesting_a_second_view(page: Any, seed: Any) -> None:
    """phaze-mrhq: the filter bar swaps CONTENT under ``#files-table-view``, never a second copy of it.

    The host/fragment split exists because ``files_table_view.html`` used to carry the same
    ``id="files-table-view"`` it was being swapped into, so every filter, sort and pager click nested
    another id-bearing div one level deeper. Duplicate ids are legal HTML: the server renders a valid
    fragment, every string assertion on it passes, and the damage is only visible once htmx has
    actually performed the swap into a live document. Counting the id after a real swap is the only
    way to see it.

    The filter is driven through ``select_option`` on the real ``<select>``s so the form's
    ``hx-trigger="change"`` fires the way an operator's does, rather than by navigating to the
    filtered URL (which would prove the route works and nothing about the swap). Both selects are
    set because ``_files_page_stmt`` narrows only when stage AND bucket are present -- a bucket on
    its own is accepted, echoed into the URL, and filters nothing.
    """
    await seed.file(filename="<track-01>.mp3")
    await seed.file(filename="<track-02>.m4a", file_type="m4a")

    await open_shell(page, "/s/files")
    await settled(page)
    assert await page.locator(f"{_DESKTOP_TABLE} tbody tr[id^='files-row-']").count() == 2, "the seeded files are not in the table"
    await page.evaluate("window.__documentAlive = true")

    # No seeded file has a metadata failure, so Metadata=failed is a filter that matches nothing --
    # which is also the branch that has to keep the filter bar reachable so it can be cleared.
    # Each select is its own swap into #files-table-view, so the second must not be driven while the
    # first is still settling -- see helpers.swap_settles for the race that shape produces.
    async with swap_settles(page):
        await page.select_option("#filter-stage", "metadata")
    async with swap_settles(page):
        await page.select_option("#filter-bucket", "failed")
    await page.wait_for_function("() => document.querySelector('#files-table-view').innerText.includes('No failed files in Metadata')")

    assert await page.evaluate("window.__documentAlive === true"), "the filter reloaded the document instead of swapping"
    assert await page.locator("#files-table-view").count() == 1, "the filter response nested a second #files-table-view inside the first (phaze-mrhq)"
    assert "bucket=failed" in page.url, "hx-push-url did not carry the filter into the address bar, so the filtered view is not bookmarkable"
    assert await page.locator("#status-filter-bar").count() == 1, "the filter bar did not survive its own empty result — the filter cannot be cleared"

    async with swap_settles(page):
        await page.select_option("#filter-bucket", "")
    await page.wait_for_function("() => document.querySelectorAll('#files-table-view tbody tr[id^=\"files-row-\"]').length === 2")
    assert await page.locator("#files-table-view").count() == 1, "clearing the filter nested a second #files-table-view"


async def test_sorting_a_column_re_renders_its_own_aria_sort(page: Any, seed: Any) -> None:
    """A sort click has to re-render the header that announces the sort, not just the rows.

    This is the phaze-xxp2 shape, on the Files table: a control that swaps a container must be
    rendered BY that swap, or it keeps announcing the state it had before the click. ``aria-sort``
    is the accessible signal for column order, and it lives on a ``<th>`` inside ``#files-table-view``
    -- the very element the sort click replaces. If the fragment ever stopped including the header
    row, sorting would still reorder the rows correctly while telling assistive technology the table
    is sorted by something else.
    """
    await seed.file(filename="<track-01>.mp3")
    await seed.file(filename="<track-02>.m4a", file_type="m4a")

    await open_shell(page, "/s/files")
    await settled(page)

    # phaze-1cbyn: Type is a line inside the File cell now (sorted from the Sort-by form), so the
    # second sortable header here is Metadata.
    file_header = f'{_DESKTOP_TABLE} th:has(button:text-is("File"))'
    metadata_header = f'{_DESKTOP_TABLE} th:has(button:text-is("Metadata"))'
    assert await page.get_attribute(file_header, "aria-sort") == "ascending", "the default Files order is not announced on the File column"
    assert await page.get_attribute(metadata_header, "aria-sort") == "none"

    await click_swap(page, f"{metadata_header} button")
    await page.wait_for_function(
        """() => {
            const headers = [...document.querySelectorAll('#files-table-view th')];
            return headers.some(th => th.innerText.trim().startsWith('METADATA') && th.getAttribute('aria-sort') === 'ascending');
        }"""
    )

    assert await page.get_attribute(file_header, "aria-sort") == "none", (
        "the previously-sorted column still announces itself as sorted — two columns now claim to order the table"
    )
    assert "sort=metadata" in page.url, "the chosen order was not pushed, so a reload would silently drop it"


async def _focus_state(page: Any) -> dict[str, Any]:
    """Describe where focus is relative to the record dialog, and what is inert / aria-hidden behind it."""
    return dict(
        await page.evaluate(
            """() => {
            const dialog = document.getElementById('record-body').closest('[role=dialog]');
            const el = document.activeElement;
            return {
                inside: !!el && dialog.contains(el),
                tag: el ? el.tagName : 'nothing',
                dialogTabindex: dialog.getAttribute('tabindex'),
                // Any ancestor of the dialog carrying aria-hidden would be Chrome's 'Blocked aria-hidden' trigger.
                ariaHiddenAncestor: !!dialog.parentElement.closest('[aria-hidden=true]'),
                inertSiblings: Array.from(document.body.children).filter((c) => c.hasAttribute('inert')).length,
                ariaHiddenSiblings: Array.from(document.querySelectorAll('[aria-hidden=true]')).filter((c) => c.hasAttribute('data-aria-hidden')).length,
            };
        }"""
        )
    )


@pytest.mark.usefixtures("modal_widths")
async def test_record_drawer_takes_focus_at_once_traps_tab_and_restores_focus(page: Any, seed: Any) -> None:
    """The drawer's whole focus contract, observed from the very first moment (phaze-x1cv5).

    The earlier tests only look AFTER ``#record-body`` has loaded. Between the click and the fetch
    landing, focus used to stay on the Details button while the background was hidden from assistive
    tech, which is what Chrome reports as ``Blocked aria-hidden on an element because its descendant
    retained focus``. So this test holds the response, reads focus while the skeleton is up, and then:

    * asserts focus is already inside the dialog (the panel itself, ``tabindex=-1``) with no console
      message mentioning ``aria-hidden`` and the background made ``inert`` rather than ``aria-hidden``;
    * lets the record load and presses Tab more times than there are controls, asserting focus never leaves;
    * presses Esc and asserts focus returns to the Details button that opened it.
    """
    target = await seed.file(filename="<track-01>.mp3")
    messages: list[str] = []
    page.on("console", lambda message: messages.append(f"{message.type}: {message.text}"))

    release = asyncio.Event()

    async def _slow_record(route: Any) -> None:
        await release.wait()
        await route.continue_()

    await open_shell(page, "/s/files")
    await settled(page)
    await page.route("**/record/*", _slow_record)
    await page.click(_details_button(target.id))
    await page.wait_for_function("() => document.querySelector('[x-ref=panel]').checkVisibility()")

    # Bounded wait, not a bare read: takeFocus() runs on the animation frame after the reveal, so
    # the instant the panel reads as visible is legitimately one frame before focus lands.
    with contextlib.suppress(Exception):  # a timeout falls through to the descriptive assertion below
        await page.wait_for_function(
            "() => document.getElementById('record-body').closest('[role=dialog]').contains(document.activeElement)", timeout=3_000
        )
    state = await _focus_state(page)
    assert state["inside"], f"focus stayed outside the open drawer while it loaded — on {state['tag']}"
    assert state["inertSiblings"] > 0, "the page behind the drawer is not inert"
    assert not state["ariaHiddenAncestor"], "an ancestor of the drawer is aria-hidden"

    release.set()
    await _wait_for_record(page)
    await _settled_focus_in_record(page)

    for _ in range(40):
        await page.keyboard.press("Tab")
        assert (await _focus_state(page))["inside"], "Tab moved focus out of the open drawer"
    for _ in range(5):
        await page.keyboard.press("Shift+Tab")
        assert (await _focus_state(page))["inside"], "Shift+Tab moved focus out of the open drawer"

    await page.keyboard.press("Escape")
    await page.wait_for_function("() => !document.getElementById('record-body').checkVisibility()")
    assert await settled_focus(page, "aria-label") == f"Open details for {target.original_filename}"
    assert await page.evaluate("document.querySelectorAll('[inert]').length") == 0, "the page stayed inert after the drawer closed"
    blocked = [m for m in messages if "aria-hidden" in m.lower()]
    assert not blocked, f"console reported an aria-hidden problem: {blocked}"


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("viewport_width", [390, 1440, 1920])
async def test_glyph_cells_legend_and_record_skip_refresh_keep_accessible_meaning(page: Any, seed: Any, theme: str, viewport_width: int) -> None:
    """Real keyboard skip preserves word record tokens; existing Files refresh restores glyph cells."""
    file = await seed.file(filename="glyph.mp3")
    await page.set_viewport_size({"width": viewport_width, "height": 1000})
    await page.add_init_script(f"localStorage.setItem('phaze-theme', '{theme}')")
    await open_shell(page, "/s/files")
    table = page.locator(f"#files-stage-pill-metadata-{file.id} [aria-label]")
    assert await table.inner_text() == "—"
    assert await table.get_attribute("aria-label") == "Metadata: not started"
    assert await table.get_attribute("title") == "Metadata: not started"
    assert await table.get_attribute("data-status-variant") == "glyph"

    # phaze-1cbyn: no phone-card copy -- the glyph cell above IS the card's, with a visible stage label.
    assert await page.locator("#files-mobile-stage-pill-metadata-" + str(file.id)).count() == 0
    legend = page.locator("[data-stage-legend]")
    assert await legend.locator("[data-stage-bucket]").count() == 7
    assert await legend.evaluate("el => !el.closest('[aria-hidden=true]')")
    assert not await page.evaluate("document.documentElement.scrollWidth > innerWidth")
    assert await table.is_visible()
    if viewport_width == 390:
        label = table.locator("xpath=ancestor::td[1]").locator(".fm-label")
        assert await label.text_content() == "Metadata" and await label.is_visible()
    details = page.get_by_role("button", name="Open details for glyph.mp3", exact=True)
    await details.focus()
    await page.keyboard.press("Enter")
    await _wait_for_record(page)
    record = page.locator(f"#stage-pill-metadata-{file.id} [aria-label]")
    assert "not started" in (await record.inner_text()).lower()
    assert await record.get_attribute("data-status-variant") is None
    skip = page.get_by_role("button", name="Skip metadata for this file", exact=True)
    await skip.focus()
    await page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name="Skip metadata for this file")
    await dialog.wait_for(state="visible")
    await dialog.locator("textarea[name=reason]").fill("synthetic unreadable tags")
    submit = dialog.get_by_role("button", name="Skip stage", exact=True)
    await submit.focus()
    await page.keyboard.press("Enter")
    await page.wait_for_function("id => document.getElementById('stage-pill-metadata-' + id).textContent.includes('skipped')", arg=str(file.id))
    assert await record.get_attribute("aria-label") == "Metadata: skipped (force-completed)"
    assert await record.get_attribute("data-status-variant") is None
    await page.goto("/s/files", wait_until="domcontentloaded")
    await settled(page)
    assert await table.inner_text() == "⊘"
    assert await table.get_attribute("aria-label") == "Metadata: skipped (force-completed)"
    assert await table.get_attribute("data-status-variant") == "glyph"


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("viewport_width", [390, 1440])
async def test_files_density_chips_keep_query_widths_and_history(page: Any, seed: Any, theme: str, viewport_width: int) -> None:
    """Actual padding, native chip requests and history consume the persisted stores across swaps."""
    failed = await seed.file(filename="density-failed.mp3")
    await seed.file(filename="density-plain.mp3")
    seed.session.add(FileMetadata(file_id=failed.id, failed_at=datetime.now(UTC)))
    await seed.session.commit()
    await page.set_viewport_size({"width": viewport_width, "height": 1000})
    await page.add_init_script(f"localStorage.setItem('phaze-theme', '{theme}')")
    await page.add_init_script("""if (!localStorage.getItem('c2-width-fixture-ready')) {
        localStorage.setItem('phaze-pipeline-col-widths', JSON.stringify({File: 260, Metadata: 188}));
        localStorage.setItem('c2-width-fixture-ready', 'true');
    }""")
    await open_shell(page, "/s/files?stage=metadata&page_size=20&scope=media&sort=type&order=desc")
    assert await page.evaluate("document.documentElement.classList.contains('dark')") == (theme == "dark")
    # phaze-1cbyn: one row per file; on the card layout (390) the density padding is the row's, on the
    # table layout (1440) each cell's.
    row_selector = f"{_DESKTOP_TABLE} tbody tr[id]"
    cell_selector = row_selector if viewport_width == 390 else f"{_DESKTOP_TABLE} tbody tr[id] td.fm-name"
    row = page.locator(row_selector).first
    cell = page.locator(cell_selector).first
    comfortable = await row.bounding_box()
    assert comfortable is not None
    assert await cell.evaluate("el => parseFloat(getComputedStyle(el).paddingTop)") == (12 if viewport_width == 390 else 8)
    compact_button = page.get_by_role("button", name="Compact row density", exact=True)
    await compact_button.focus()
    await page.keyboard.press("Enter")
    await page.wait_for_function("() => document.querySelector('[data-files-density]').dataset.filesDensity === 'compact'")
    compact = await row.bounding_box()
    assert compact is not None and compact["height"] < comfortable["height"] - 4
    assert await cell.evaluate("el => parseFloat(getComputedStyle(el).paddingTop)") == (8 if viewport_width == 390 else 4)
    assert await cell.evaluate("el => parseFloat(getComputedStyle(el).paddingLeft)") == (16 if viewport_width == 390 else 12)
    assert await compact_button.get_attribute("aria-pressed") == "true"
    assert await page.evaluate("localStorage.getItem('phaze-files-density')") == "compact"
    await page.evaluate("window.__c2DocumentAlive = true")
    for bucket in ("failed", "in_flight", "skipped"):
        async with swap_settles(page):
            await page.select_option("#filter-bucket", bucket)
        select_query = parse_qs(urlsplit(page.url).query, keep_blank_values=True)
        async with swap_settles(page):
            await page.select_option("#filter-bucket", "")
        chip = page.locator(f"#files-filter-{bucket}")
        async with swap_settles(page):
            await chip.focus()
            await page.keyboard.press("Enter")
        assert parse_qs(urlsplit(page.url).query, keep_blank_values=True) == select_query
        assert select_query == {
            "page_size": ["20"],
            "stage": ["metadata"],
            "bucket": [bucket],
            "scope": ["media"],
            "sort": ["type"],
            "order": ["desc"],
            # phaze-1yx8q: the name box is part of the filter form, so the form sends it (empty here) and the chip carries it too.
            "name": [""],
        }
        assert await page.locator("#files-table-view").count() == 1
        assert await page.evaluate("window.__c2DocumentAlive === true")
        assert await chip.get_attribute("aria-current") == "true"
        assert await chip.evaluate("el => el === document.activeElement")
        assert await chip.evaluate("el => getComputedStyle(el).boxShadow !== 'none'")
        assert await page.locator("[data-files-density]").get_attribute("data-files-density") == "compact"
        assert await page.evaluate("Alpine.store('colResize').width('Metadata')") == 188
        if bucket == "failed":
            assert await page.locator("col[data-col=Metadata]").evaluate("el => el.style.width") == "188px"
            if viewport_width == 1440:
                assert await page.locator("col[data-col=Metadata]").evaluate("el => el.getBoundingClientRect().width") == 188
        else:
            assert await page.get_by_text("No files match this filter", exact=True).is_visible()
        assert not await page.evaluate("document.documentElement.scrollWidth > innerWidth")
    await page.go_back()
    await settled(page)
    assert await page.locator("[data-files-density]").get_attribute("data-files-density") == "compact"
    assert await page.locator(row_selector).count() == 2
    assert await page.evaluate("Alpine.store('colResize').width('Metadata')") == 188
    assert await page.locator("col[data-col=Metadata]").evaluate("el => el.style.width") == "188px"
    if viewport_width == 1440:
        assert await page.locator("col[data-col=Metadata]").evaluate("el => el.getBoundingClientRect().width") == 188
    await page.reload(wait_until="domcontentloaded")
    await settled(page)
    assert await page.locator("[data-files-density]").get_attribute("data-files-density") == "compact"
    assert await cell.evaluate("el => parseFloat(getComputedStyle(el).paddingTop)") == (8 if viewport_width == 390 else 4)
    assert await page.get_by_role("button", name="Compact row density").get_attribute("aria-pressed") == "true"
    assert await page.evaluate("Alpine.store('colResize').width('Metadata')") == 188
    comfortable_button = page.get_by_role("button", name="Comfortable row density")
    await comfortable_button.focus()
    await page.keyboard.press("Space")
    assert await cell.evaluate("el => parseFloat(getComputedStyle(el).paddingTop)") == (12 if viewport_width == 390 else 8)


@pytest.mark.parametrize("stored", ["{broken", '"compact"', "unexpected"])
async def test_files_density_rejects_malformed_storage(page: Any, seed: Any, stored: str) -> None:
    await seed.file(filename="density.mp3")
    await page.add_init_script(f"localStorage.setItem('phaze-files-density', {json.dumps(stored)})")
    await open_shell(page, "/s/files")
    assert await page.locator("[data-files-density]").get_attribute("data-files-density") == "comfortable"
    assert await page.get_by_role("button", name="Comfortable row density").get_attribute("aria-pressed") == "true"


async def test_files_density_remains_usable_when_storage_is_denied(page: Any, seed: Any) -> None:
    await seed.file(filename="density.mp3")
    await page.add_init_script("""const getItem = Storage.prototype.getItem, setItem = Storage.prototype.setItem;
        Storage.prototype.getItem = function(key) {
            if (key === 'phaze-files-density') throw new DOMException('Denied', 'SecurityError');
            return getItem.call(this, key);
        };
        Storage.prototype.setItem = function(key, value) {
            if (key === 'phaze-files-density') throw new DOMException('Denied', 'SecurityError');
            return setItem.call(this, key, value);
        };""")
    await open_shell(page, "/s/files")
    assert await page.locator("[data-files-density]").get_attribute("data-files-density") == "comfortable"
    await page.get_by_role("button", name="Compact row density").click()
    assert await page.locator("[data-files-density]").get_attribute("data-files-density") == "compact"


@pytest.mark.parametrize("viewport_width", [390, 1440, 1920])
@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_stage_scope_and_failure_next_action_match_native_files_and_record(page: Any, seed: Any, viewport_width: int, theme: str) -> None:
    sidecar = await seed.file(filename="notes.nfo", file_type="nfo")
    media = await seed.file(filename="song.mp3")
    failed = await seed.file(filename="historical.txt", file_type="txt")
    seed.session.add(AnalysisResult(file_id=failed.id, failed_at=datetime.now(UTC), error_message="Synthetic decode failure"))
    await seed.session.commit()
    await page.set_viewport_size({"width": viewport_width, "height": 1000})
    await page.add_init_script(f"localStorage.setItem('phaze-theme', '{theme}')")
    await open_shell(page, "/s/files")
    prefix = "files"  # phaze-1cbyn: one id space at every width; the card shows every stage, no disclosure
    scoped = page.locator(f"#{prefix}-stage-pill-metadata-{sidecar.id} [aria-label]")
    await scoped.wait_for(state="visible")
    assert await scoped.get_attribute("aria-label") == "Metadata: not applicable"
    assert await scoped.get_attribute("data-status-variant") == "glyph"
    assert (
        await page.locator(f"#{prefix}-current-status-{sidecar.id}").inner_text()
        == "Not a music or video file, so phaze reads no tags from it and doesn't analyse it"
    )
    assert await page.locator(f"#{prefix}-current-status-{media.id}").inner_text() == "Awaiting Metadata processing"
    assert await page.locator(f"#{prefix}-current-status-{failed.id}").inner_text() == "Analyze failed: Synthetic decode failure"
    assert await page.locator("[data-stage-applicability=not_applicable]").inner_text() == "∅ not applicable"
    if viewport_width >= 1440:
        geometry = await page.evaluate("""() => [...document.querySelectorAll('#files-table-view [id^=files-current-status-]')].map(summary => {
            const cell = summary.closest('td').getBoundingClientRect();
            const details = summary.closest('td').nextElementSibling.getBoundingClientRect();
            const range = document.createRange(); range.selectNodeContents(summary);
            return {right: Math.max(...[...range.getClientRects()].map(r => r.right)), cellRight: cell.right, detailsLeft: details.left};
        })""")
        assert all(item["right"] <= item["cellRight"] and item["cellRight"] <= item["detailsLeft"] for item in geometry), geometry

    if evidence_dir := os.getenv("PHAZE_UI_EVIDENCE_DIR"):
        await page.screenshot(path=str(Path(evidence_dir) / f"files-scope-{viewport_width}-{theme}.png"), full_page=True)
    if viewport_width == 390:
        details = (
            page.locator(f"#{prefix}-current-status-{sidecar.id}")
            .locator("..")
            .locator("..")
            .get_by_role("button", name="Open details for notes.nfo")
        )
    else:
        details = page.locator(_details_button(sidecar.id))
    await details.click()
    await _wait_for_record(page)
    assert await page.locator(f"#stage-pill-metadata-{sidecar.id} [aria-label]").get_attribute("aria-label") == "Metadata: not applicable"
    assert await page.get_by_role("button", name="Skip metadata for this file").is_visible()
    assert await page.get_by_role("button", name="Skip analyze for this file").is_visible()
    assert await page.locator(f"#stage-pill-propose-{sidecar.id} [aria-label]").get_attribute("aria-label") == "Propose: not started"


@pytest.mark.parametrize("viewport_width", [390, 1440])
async def test_historical_nonmedia_retry_is_scoped_native_and_updates_matching_oob(page: Any, seed: Any, viewport_width: int) -> None:
    failed = await seed.file(filename="failed.txt", file_type="txt")
    failure = FileMetadata(file_id=failed.id, failed_at=datetime.now(UTC), error_message="Synthetic metadata failure")
    seed.session.add(failure)
    await seed.session.commit()
    await page.set_viewport_size({"width": viewport_width, "height": 1000})
    await open_shell(page, "/s/files")
    prefix = "files"  # phaze-1cbyn: one id space at every width; Retry is visible on the card too
    retry = page.locator(f"#{prefix}-stage-pill-metadata-{failed.id}").get_by_role("button", name="Retry Metadata for this file")
    await retry.wait_for(state="visible")
    await retry.focus()
    assert await retry.evaluate("el => el === document.activeElement")
    endpoint = f"/pipeline/files/{failed.id}/metadata-failed/retry"
    writes: list[str] = []
    page.on("request", lambda request: writes.append(request.url) if request.method == "POST" and request.url.endswith(endpoint) else None)
    async with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith(endpoint)) as submitted:
        await retry.press("Enter")
    response = await submitted.value
    assert response.status == 200
    body = await response.text()
    assert "re-queued 1 failed file" in body.lower(), body
    # phaze-itjat: the per-row ack is an OOB toast, not text in the row (an inline ack overlapped the neighbouring cells).
    toast = page.locator("#toast-container [role=status]", has_text="Re-queued 1 failed file")
    await toast.wait_for(state="visible")
    assert (await page.locator(f"#retry-result-{prefix}-{failed.id}-metadata").inner_text()).strip() == ""
    # A success is transient: main 7719069a's toast hides itself after 5 s. This is also the control for the failure
    # test below -- the same wait that sees this toast go is the one a failure toast must survive.
    await toast.wait_for(state="hidden", timeout=_SUCCESS_TOAST_GONE_MS)
    assert len(writes) == 1
    assert await page.locator("#record-body h2").count() == 0, "Retry must not activate the surrounding record row"
    from bs4 import BeautifulSoup

    pushed = BeautifulSoup(body, "html.parser")
    token_id = f"{prefix}-stage-pill-metadata-{failed.id}"
    summary_id = f"{prefix}-current-status-{failed.id}"
    expected_token = pushed.select_one(f"#{token_id} [aria-label]")["aria-label"]
    expected_summary = pushed.select_one(f"#{summary_id}").get_text(" ", strip=True)
    assert expected_token in ("Metadata: failed", "Metadata: in flight")
    assert await page.locator(f"#{token_id} [aria-label]").get_attribute("aria-label") == expected_token
    assert await page.locator(f"#{summary_id}").inner_text() == expected_summary
    await seed.session.refresh(failure)
    assert failure.failed_at is not None, "Metadata retry retains real failure history until successful output"
    fresh = await page.request.get("/pipeline/files", headers={"HX-Request": "true"})
    assert fresh.status == 200
    first = BeautifulSoup(await fresh.text(), "html.parser")
    assert first.select_one(f"#{token_id} [aria-label]")["aria-label"] == expected_token
    assert first.select_one(f"#{summary_id}").get_text(" ", strip=True) == expected_summary


# main 7719069a's success toast hides at 5 s; this budget is that timer plus slack for the x-transition leave.
_SUCCESS_TOAST_GONE_MS = 8_000


async def test_per_row_retry_failure_is_a_persistent_alert_toast_outside_the_row(page: Any, seed: Any) -> None:
    """phaze-wzfzo.19: a per-row retry FAILURE is announced and stays until dismissed, and never lands in the row.

    The owning agent is revoked, so the real route takes its ``NoActiveAgentError`` branch. Main 7719069a made this an
    auto-dismissing toast; phaze-wzfzo.10 says an action failure never disappears on a timer. The success test above
    proves ``_SUCCESS_TOAST_GONE_MS`` is long enough to watch an auto-dismissing toast go.
    """
    await seed.agent("offline-fileserver", revoked=True)
    failed = await seed.file(filename="failed.mp3", agent_id="offline-fileserver")
    seed.session.add(FileMetadata(file_id=failed.id, failed_at=datetime.now(UTC), error_message="Synthetic metadata failure"))
    await seed.session.commit()
    await page.set_viewport_size({"width": 1440, "height": 1000})
    await open_shell(page, "/s/files")
    retry = page.locator(f"#files-stage-pill-metadata-{failed.id}").get_by_role("button", name="Retry Metadata for this file")
    await retry.wait_for(state="visible")
    endpoint = f"/pipeline/files/{failed.id}/metadata-failed/retry"
    async with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith(endpoint)) as submitted:
        await retry.click()
    assert (await submitted.value).status == 200

    alert = page.locator("#toast-container [role=alert][data-action-failure]", has_text="No active agent")
    await alert.wait_for(state="visible")
    assert (await page.locator(f"#retry-result-files-{failed.id}-metadata").inner_text()).strip() == ""
    assert await page.locator("#files-table-view [role=alert]", has_text="No active agent").count() == 0

    await page.wait_for_timeout(_SUCCESS_TOAST_GONE_MS)
    assert await alert.is_visible(), "a per-row retry failure must not auto-dismiss (phaze-wzfzo.10)"

    await alert.get_by_role("button", name="Dismiss action error").click()
    await alert.wait_for(state="detached")


async def test_a_density_chip_keeps_a_real_search_text(page: Any, seed: Any) -> None:
    """phaze-hkbaq: chip == form. With text in the name box, the chip's request carries that text, as the form's does."""
    failed = await seed.file(filename="needle-failed.mp3")
    await seed.file(filename="needle-plain.mp3")
    seed.session.add(FileMetadata(file_id=failed.id, failed_at=datetime.now(UTC)))
    await seed.session.commit()
    await open_shell(page, "/s/files?stage=metadata&scope=media&name=needle")
    async with swap_settles(page):
        await page.select_option("#filter-bucket", "failed")
    from_form = parse_qs(urlsplit(page.url).query, keep_blank_values=True)
    async with swap_settles(page):
        await page.select_option("#filter-bucket", "")
    async with swap_settles(page):
        await page.locator("#files-filter-failed").click()
    from_chip = parse_qs(urlsplit(page.url).query, keep_blank_values=True)
    assert from_form["name"] == ["needle"]
    assert from_chip == from_form
