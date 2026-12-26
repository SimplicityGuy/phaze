"""phaze-x1qr3.8: the full page's two-column layout, its sidebar, and drawer parity.

The bead's acceptance is discharged here, criterion by criterion, against the REAL endpoints
rather than against the templates' source: the full page renders a sidebar carrying the eight
facts and the harmonic-journey wheel, the drawer renders the set panel and the tracklist index
and NO sidebar, and every control the record already had -- the five stage trace triggers, the
force-skip dialogs on the ENRICH stages only (and, since phaze-iyqhg, only on an unfinished one), the Changes Review link carrying
``status=needs_review``, and the history list -- survives the re-layout in both presentations.

That last clause is the blast-radius statement's proof obligation. The re-layout moved every
section of a working production path (the record is the only per-file view in the product) and
folded three of them into ``<details>``; a fold is markup, not a removal, so the controls are
still in the response body and are still asserted here by the same routes and ids the pipeline
router swaps against.

Consumes the DB fixtures, so ``conftest.py`` auto-marks this module ``integration``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
import uuid

from bs4 import BeautifulSoup
import pytest

from phaze.models.analysis import AnalysisWindow
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.set_profile import SetProfile
from phaze.services.analysis_timeline import format_elapsed_time
from phaze.services.record_facts import ABSENT
from phaze.services.set_glyph_colors import camelot_hue
from phaze.services.set_projection import flicker_filtered_key_runs, key_name_for_camelot


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.file import FileRecord


# The synthetic journey every wheel assertion below reads, one fine window per entry.
#
# It is built to exercise all three behaviours at once: "3A" is a ONE-window blip between two
# runs of "9A" and must be filtered out entirely (it is neither a node nor two transitions);
# "8A" -> "9A" is wheel-adjacent (same letter, one semitone step); "9A" -> "5A" and "5A" ->
# "10B" are jumps. The final pair is deliberately the "10B"/"5A" shape the acceptance names,
# read backwards, so the caption contains a literal "10B → 5A".
_JOURNEY_KEYS = ("8A", "8A", "9A", "9A", "3A", "9A", "9A", "5A", "5A", "10B", "10B", "5A", "5A")
_WINDOW_SEC = 30.0

# The nine sidebar rows, in the order build_record_facts emits them.
_EXPECTED_FACT_LABELS = ["Format", "Duration", "sha256", "Lane", "Windows", "Median BPM", "Modal key", "Mood", "Style"]

# The three ENRICH stages carry a force-skip control; the three downstream stages must not
# (approval-bypass hazard, D-10).
_ENRICH_STAGES = ("metadata", "analyze")
_DOWNSTREAM_STAGES = ("propose", "review", "apply")
_ALL_STAGES = (*_ENRICH_STAGES, *_DOWNSTREAM_STAGES)


async def _seed_keyed_windows(session: AsyncSession, file: FileRecord) -> list[AnalysisWindow]:
    """Seed the synthetic key journey as fine windows whose ``musical_key`` maps to the intended
    ``camelot`` code -- ``camelot`` is a read-time property since migration 066 (phaze-6r3eh), not
    a column this fixture can set directly.
    """
    windows = [
        AnalysisWindow(
            id=uuid.uuid4(),
            file_id=file.id,
            tier="fine",
            window_index=index,
            start_sec=index * _WINDOW_SEC,
            end_sec=(index + 1) * _WINDOW_SEC,
            bpm=128.0,
            musical_key=key_name_for_camelot(code),
        )
        for index, code in enumerate(_JOURNEY_KEYS)
    ]
    session.add_all(windows)
    await session.commit()
    return windows


def _soup(body: str) -> BeautifulSoup:
    return BeautifulSoup(body, "html.parser")


@pytest.mark.asyncio
async def test_the_full_page_renders_the_sidebar_with_the_nine_facts_and_the_wheel(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """Acceptance 1a: the page's right sidebar carries the nine facts and the harmonic wheel."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    await _seed_keyed_windows(session, file)

    page = _soup((await client.get(f"/files/{file.id}")).text)

    sidebar = page.select_one("[data-record-sidebar]")
    assert sidebar is not None, "the full page must render the right sidebar"
    assert [row.get_text(" ", strip=True) for row in sidebar.select("[data-record-fact] dt")] == _EXPECTED_FACT_LABELS
    assert sidebar.select_one("[data-harmonic-journey]") is not None
    assert sidebar.select_one("[data-more-like-this]") is not None, "the 'more like this set' slot is part of the layout"

    # The facts are real readings, not placeholders: the seeded file is an mp3 analyzed locally
    # with three fine windows at 128/129/130 BPM, and the digest row abbreviates the real hash.
    values = {
        row.select_one("dt").get_text(strip=True): row.select_one("dd").get_text(" ", strip=True)  # type: ignore[union-attr]
        for row in sidebar.select("[data-record-fact]")
    }
    assert values["Format"] == "mp3"
    assert values["Lane"] == "local"
    assert sidebar.select_one('[data-record-fact] svg[data-icon="server"]') is not None
    assert values["Duration"] == "6:30", "the analyzed extent of the seeded windows, as h:mm:ss"
    assert values["sha256"].startswith(file.sha256_hash[:12])
    assert values["Style"] == "techno", "dominant_style is still read verbatim off AnalysisResult"
    # `seed_file_with_windows` seeds no `SetProfile` and no coarse `mood_scores` -- only the
    # legacy `AnalysisWindow.mood` free-text column -- so the Mood row has nothing to chip from
    # and shows the honest absent state rather than the old (now-unread) `AnalysisResult.mood`.
    assert values["Mood"] == ABSENT
    assert values["Median BPM"] != ABSENT


@pytest.mark.asyncio
async def test_the_mood_row_renders_coloured_chips_from_the_set_profiles_mean_vector(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """Acceptance: a file with a set_profile shows 3 mood chips with labels, colours and
    percentages, no ellipsis truncation, and the full ranked list on hover."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    # MOOD_ORDER-positional: mood_acoustic, mood_electronic, mood_aggressive, mood_relaxed,
    # mood_happy, mood_sad, mood_party, danceability, gender, tonality, voice_instrumental --
    # the operator report's own numbers (electronic=0.88, party=0.72, aggressive=0.40) plus a
    # realistic reading for the rest, never a placeholder string.
    mean_vector = [0.12, 0.88, 0.40, 0.15, 0.30, 0.05, 0.72, 0.65, 0.50, 0.60, 0.20]
    session.add(SetProfile(file_id=file.id, mean_vector=mean_vector, camelot_modal="8A"))
    await session.commit()

    page = _soup((await client.get(f"/files/{file.id}")).text)
    mood_row = next(row for row in page.select("[data-record-sidebar] [data-record-fact]") if row.select_one("dt").get_text(strip=True) == "Mood")  # type: ignore[union-attr]

    chips = mood_row.select("[data-mood-chip]")
    assert [chip.get_text(" ", strip=True) for chip in chips] == ["Electronic 34%", "Party 27%", "Aggressive 15%"]
    assert "…" not in mood_row.get_text(), "no ellipsis truncation of the mood chips"

    # The chip row renders no CSS `truncate` -- unlike every plain-text fact row -- so a chip's
    # text can never be clipped the way the old single-string value was.
    dd = mood_row.select_one("dd")
    assert dd is not None
    assert "truncate" not in dd.get("class", [])

    # Each chip carries its own hue swatch, from the one shared mood-colour table.
    swatches = [chip.select_one("span") for chip in chips]
    assert all(swatch is not None and "background-color: hsl(" in swatch.get("style", "") for swatch in swatches)  # type: ignore[union-attr]

    # The full 7-mood ranked list is available on hover, not just the top 3 chips shown.
    title = dd.get("title", "")
    assert title.count("%") == 7
    assert title.startswith("Electronic 34% · Party 27% · Aggressive 15%")


@pytest.mark.asyncio
async def test_the_mood_row_falls_back_to_coarse_window_mood_scores_without_a_set_profile(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """A file with no `set_profile` row but coarse windows carrying real `mood_scores` still
    gets chips, averaged from the windows rather than shown as absent."""
    file, _result, windows = await seed_file_with_windows(original_filename="<set-01>.mp3", coarse_count=1)
    coarse_window = next(window for window in windows if window.tier == "coarse")
    coarse_window.mood_scores = {
        "mood_acoustic": 0.1,
        "mood_electronic": 0.9,
        "mood_aggressive": 0.2,
        "mood_relaxed": 0.05,
        "mood_happy": 0.05,
        "mood_sad": 0.02,
        "mood_party": 0.3,
    }
    session.add(coarse_window)
    await session.commit()

    page = _soup((await client.get(f"/files/{file.id}")).text)
    mood_row = next(row for row in page.select("[data-record-sidebar] [data-record-fact]") if row.select_one("dt").get_text(strip=True) == "Mood")  # type: ignore[union-attr]

    chips = mood_row.select("[data-mood-chip]")
    assert next(chip.get_text(" ", strip=True) for chip in chips) == "Electronic 56%"


@pytest.mark.asyncio
async def test_the_drawer_renders_the_set_panel_and_index_and_no_sidebar(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """Acceptance 1b: the drawer keeps the shared content and grows no sidebar of its own."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    await _seed_keyed_windows(session, file)

    drawer = _soup((await client.get(f"/record/{file.id}", headers={"HX-Request": "true"})).text)

    assert drawer.select_one("[data-set-panel]") is not None
    assert drawer.select_one("[data-tracklist-index]") is not None
    assert drawer.select_one("[data-record-sidebar]") is None, "the drawer has no room for a sidebar and renders none"
    assert drawer.select_one("[data-harmonic-journey]") is None, "the wheel is a sidebar component, page-only"
    assert drawer.select_one("[data-more-like-this]") is None
    # The facts themselves are NOT lost with the sidebar -- they move into the drawer's own
    # header block, which is what keeps the lane badge (phaze-lljfx) on this route.
    assert drawer.select_one("[data-record-facts]") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("presentation", ["page", "drawer"])
async def test_both_presentations_keep_every_control_the_relayout_moved(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
    presentation: str,
) -> None:
    """Acceptance 1c / the blast-radius statement: nothing the record already did was dropped.

    Stage trace triggers, enrich-only force-skip, the Changes Review link with
    ``status=needs_review``, and the history list -- asserted on BOTH routes, because the
    re-layout touched the shared partial that feeds them both.
    """
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    session.add(
        RenameProposal(
            id=uuid.uuid4(),
            file_id=file.id,
            proposed_filename="Artist - Event - Title (2024).mp3",
            proposed_path="/organized/Artist/Event/Artist - Event - Title (2024).mp3",
            confidence=0.94,
            status=ProposalStatus.PENDING.value,
        )
    )
    await session.commit()

    url = f"/files/{file.id}" if presentation == "page" else f"/record/{file.id}"
    response = await client.get(url, headers={"HX-Request": "true"} if presentation == "drawer" else None)
    assert response.status_code == 200
    body = response.text
    soup = _soup(body)

    # Five stage trace triggers, each still a real <button> hx-getting its own trace endpoint
    # into its own reveal target.
    for stage in _ALL_STAGES:
        trigger = soup.select_one(f'button[hx-get="/pipeline/files/{file.id}/trace/{stage}"]')
        assert trigger is not None, f"the {stage} trace trigger is missing"
        assert trigger.get("hx-target") == f"#trace-{stage}-{file.id}"
        assert soup.select_one(f"#trace-{stage}-{file.id}") is not None

    # Force-skip on the ENRICH stages only. The dialog names its stage in its own POST url, so
    # the presence of that url is what distinguishes "has a skip control" from "does not".
    # phaze-iyqhg: and only where a skip can change anything. This seed's analysis is COMPLETED
    # (done) and its metadata never ran (not started), so exactly one enrich stage offers it.
    assert "/skip/metadata" in body, "the not-started metadata stage lost its Skip stage… control"
    assert "/skip/analyze" not in body, "a DONE analyze stage must offer no skip (a no-op marker)"
    for stage in _DOWNSTREAM_STAGES:
        assert f"/skip/{stage}" not in body, f"{stage} must carry no skip affordance (D-10)"

    # The Changes Review link, still carrying the canonical queue's status filter.
    review_link = soup.select_one('a[href^="/s/rename?status=needs_review"]')
    assert review_link is not None
    assert soup.select_one("[data-review-banner]") is not None

    # The history list. Nothing has executed for this file, so the empty branch is what renders
    # -- inside the fold, and still in the response body, which is the point of asserting it.
    history = soup.select_one("#history")
    assert history is not None
    assert history.name == "details", "history folds"
    assert "No recorded events yet." in history.get_text(" ", strip=True)


@pytest.mark.asyncio
async def test_the_wheel_plots_the_flicker_filtered_runs_with_dashed_amber_jumps(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """Acceptance 2: node count = filtered key runs; jump edges dashed and amber; the runs table
    names every run's time, key, duration and move.

    The node count is asserted against ``flicker_filtered_key_runs`` rather than against a
    hand-counted literal on purpose: that function is also what
    ``set_projection.harmonic_discipline`` counts, so this pins the wheel to the SAME filtered
    sequence the summary above the table is computed from.
    """
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    windows = await _seed_keyed_windows(session, file)
    expected_runs = flicker_filtered_key_runs(windows)

    page = _soup((await client.get(f"/files/{file.id}")).text)
    wheel = page.select_one("[data-harmonic-journey]")
    assert wheel is not None

    nodes = wheel.select("[data-journey-node]")
    assert len(nodes) == len(expected_runs)
    assert [node["data-camelot-code"] for node in nodes] == [run.code for run in expected_runs]
    assert "3A" not in [node["data-camelot-code"] for node in nodes], "a one-window blip is not a key run"

    # Dwell sizes the nodes: the run the set held longest draws the largest circle, and the
    # shortest run draws the smallest, so the radii are not a constant.
    radii = [float(node["r"]) for node in nodes]
    dwells = [run.dwell_sec for run in expected_runs]
    assert radii[dwells.index(max(dwells))] == max(radii)
    assert radii[dwells.index(min(dwells))] == min(radii)

    # Twelve tinted sectors, and every tint is the SAME Camelot hue the set glyph renders.
    sectors = wheel.select("[data-wheel-sector]")
    assert len(sectors) == 12
    for sector in sectors:
        number = int(str(sector["data-camelot-number"]))
        assert f"hsl({camelot_hue(number)}," in str(sector["fill"])

    # Adjacent moves in the accent, jumps dashed and in the review amber -- the same amber rung
    # the Changes Review banner is drawn in, so "a jump" and "needs your attention" read alike.
    edges = wheel.select("[data-journey-edge]")
    assert len(edges) == len(expected_runs) - 1
    jumps = [edge for edge in edges if edge["data-edge-kind"] == "jump"]
    adjacent = [edge for edge in edges if edge["data-edge-kind"] == "adjacent"]
    assert jumps and adjacent, "the synthetic journey has both kinds of move"
    for edge in jumps:
        assert edge.get("stroke-dasharray"), "a jump is dashed, so it is distinguishable without colour"
        assert "stroke-amber-500" in edge.get("class", [])
    for edge in adjacent:
        assert edge.get("stroke-dasharray") is None
        assert "stroke-cyan-700" in edge.get("class", [])
    # phaze-6ak0q: the banner is amber only while decisions are PENDING (neutral when nothing needs review),
    # and this journey file has none -- so the shared amber is pinned on the banner's pending branch in source.
    banner = page.select_one("[data-review-banner]")
    assert banner is not None
    banner_source = (Path(__file__).resolve().parents[3] / "src" / "phaze" / "templates" / "record" / "_record_content.html").read_text()
    assert "border-amber-500/25" in banner_source, "the jump stroke names the banner's own amber"

    # The one-line summary states the run count and how many of the wheel's own edges were
    # adjacent -- the SAME two numbers, never a re-derivation -- and doubles as the SVG's own
    # accessible label (acceptance: "keep a meaningful aria-label").
    summary = wheel.select_one("[data-harmonic-summary]")
    assert summary is not None
    summary_text = summary.get_text(" ", strip=True)
    assert summary_text == f"{len(expected_runs)} runs · {len(adjacent)} of {len(edges)} moves wheel-adjacent"
    svg = wheel.select_one("[data-harmonic-wheel]")
    assert svg is not None
    assert summary_text in str(svg["aria-label"])

    # The table has one row per surviving key run, in the SAME order and numbering the wheel's
    # own nodes carry: a row's `data-node-index` must always name the node it draws beside, so
    # hovering it can never ring the wrong dot.
    rows = wheel.select("[data-journey-row]")
    assert len(rows) == len(expected_runs)
    assert [row["data-node-index"] for row in rows] == [node["data-node-index"] for node in nodes]

    # Time range and duration, read straight off the filtered runs -- never a re-derivation from
    # the raw windows, which would get the blip-merged "9A" run's span wrong.
    assert [row.select("td")[0].get_text(strip=True) for row in rows] == [
        f"{format_elapsed_time(run.start_sec)}\u2013{format_elapsed_time(run.end_sec)}" for run in expected_runs
    ]
    assert [row.select("td")[2].get_text(strip=True) for row in rows] == [format_elapsed_time(run.dwell_sec) for run in expected_runs]

    # The key column names the run by Camelot code and canonical key name, with a colour dot in
    # the SAME hue as the node it sits beside -- never a re-derived colour.
    assert [row.select("td")[1].get_text(" ", strip=True) for row in rows] == [
        f"{run.code} · {key_name_for_camelot(run.code)}" for run in expected_runs
    ]
    dots = [row.select_one(".harmonic-run-dot") for row in rows]
    assert all(dot is not None for dot in dots)
    assert [dot["style"] for dot in dots] == [f"background-color: {node['fill']};" for node in nodes]

    # The move column reads "—" for the first run, else the same "adjacent"/"jump" word the
    # wheel's own edges are classified with -- the first run's first-of-set, the rest walking
    # the four edges asserted above in order.
    move_cells = [row.select_one("[data-move-kind]") for row in rows]
    assert [str(cell["data-move-kind"]) for cell in move_cells] == ["", "adjacent", "jump", "jump", "jump"]
    assert [cell.get_text(strip=True) for cell in move_cells] == ["—", "adjacent", "jump", "jump", "jump"]


@pytest.mark.asyncio
async def test_the_summarys_two_numbers_stay_consistent_when_the_stored_share_differs_from_the_live_edges(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """Acceptance: the summary's "N of M" agrees with ITSELF even when the STORED
    ``SetProfile.harmonic_discipline`` disagrees with a fresh recount of the wheel's own edges.

    The synthetic journey's live share is 25% (1 of its 4 edges classified adjacent -- see the
    previous test); seeding a stored discipline of 90% instead makes the two figures disagree on
    purpose. The requirement (``harmonic_journey.py:build_harmonic_journey``'s own docstring, and
    the bead's own acceptance) is that the total move count ("M") still comes from the wheel's
    own LIVE edges -- it is what is drawn -- while the adjacent count ("N") is derived from that
    SAME stored share, never from a naive recount of those edges that would print an "N" the
    share does not agree with.
    """
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    windows = await _seed_keyed_windows(session, file)
    expected_runs = flicker_filtered_key_runs(windows)
    session.add(SetProfile(file_id=file.id, harmonic_discipline=0.9))
    await session.commit()

    page = _soup((await client.get(f"/files/{file.id}")).text)
    wheel = page.select_one("[data-harmonic-journey]")
    assert wheel is not None

    edges = wheel.select("[data-journey-edge]")
    live_adjacent = [edge for edge in edges if edge["data-edge-kind"] == "adjacent"]
    assert len(edges) == len(expected_runs) - 1
    assert len(live_adjacent) == 1, "the live edges still classify only one move as adjacent"

    summary = wheel.select_one("[data-harmonic-summary]")
    assert summary is not None
    summary_text = summary.get_text(" ", strip=True)
    # round(0.9 * 4) == 4 -- the STORED share, not the live recount of 1, is what "N" agrees
    # with; "M" is still the wheel's own 4 live edges either way.
    assert summary_text == f"{len(expected_runs)} runs · 4 of {len(edges)} moves wheel-adjacent"
    svg = wheel.select_one("[data-harmonic-wheel]")
    assert svg is not None
    assert summary_text in str(svg["aria-label"]), "the aria-label carries the SAME summary, never a second figure"


@pytest.mark.asyncio
async def test_runs_past_the_visible_cap_ship_hidden_behind_a_show_all_control(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """A long set's rows all ship in the response body -- nothing is a second fetch -- with the
    rows past the cap starting hidden and a "Show all" control naming the true total."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    # 20 fine windows as 10 runs of 2 windows each, alternating between two adjacent codes so
    # consecutive blocks never merge into one run: 10 key runs, comfortably past any cap of 8.
    codes = [code for index in range(10) for code in (("8A", "8A") if index % 2 == 0 else ("9A", "9A"))]
    windows = [
        AnalysisWindow(
            id=uuid.uuid4(),
            file_id=file.id,
            tier="fine",
            window_index=index,
            start_sec=index * _WINDOW_SEC,
            end_sec=(index + 1) * _WINDOW_SEC,
            musical_key=key_name_for_camelot(code),
        )
        for index, code in enumerate(codes)
    ]
    session.add_all(windows)
    await session.commit()
    expected_runs = flicker_filtered_key_runs(windows)
    assert len(expected_runs) == 10, "the fixture must actually exceed the cap for this test to mean anything"

    page = _soup((await client.get(f"/files/{file.id}")).text)
    wheel = page.select_one("[data-harmonic-journey]")
    assert wheel is not None

    rows = wheel.select("[data-journey-row]")
    assert len(rows) == len(expected_runs), "every row ships in the response body -- nothing is a second fetch"
    visible = [row for row in rows if "display:none" not in row.get("style", "").replace(" ", "")]
    hidden = [row for row in rows if row not in visible]
    assert 0 < len(visible) < len(rows), "some rows start visible and some start hidden behind the cap"
    assert len(hidden) == len(rows) - len(visible)

    control = wheel.select_one("[data-harmonic-show-all]")
    assert control is not None
    assert str(len(expected_runs)) in control.get_text(" ", strip=True), "the control names the TRUE total, not just the hidden count"


@pytest.mark.asyncio
async def test_a_file_with_no_key_data_renders_an_empty_wheel_with_a_text_alternative(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    seed_file_with_windows,
) -> None:
    """Acceptance 2 (the empty half): no key data is a real answer, not a missing component."""
    # seed_file_with_windows stores no `camelot` on any window, which is exactly the shape of a
    # file analyzed before the projection existed.
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-02>.mp3")

    page = _soup((await client.get(f"/files/{file.id}")).text)
    wheel = page.select_one("[data-harmonic-journey]")
    assert wheel is not None

    assert wheel.select("[data-journey-node]") == []
    assert wheel.select("[data-journey-edge]") == []
    assert len(wheel.select("[data-wheel-sector]")) == 12, "the wheel is the frame of reference and is still drawn"

    alternative = wheel.select_one("[data-harmonic-journey-empty]")
    assert alternative is not None
    assert "no harmonic journey" in alternative.get_text(" ", strip=True).lower()
    svg = wheel.select_one("[data-harmonic-wheel]")
    assert svg is not None and "no analyzed key data" in str(svg["aria-label"]).lower()

    # The Modal key fact degrades the same way rather than inventing one.
    values = {
        row.select_one("dt").get_text(strip=True): row.select_one("dd").get_text(" ", strip=True)  # type: ignore[union-attr]
        for row in page.select("[data-record-sidebar] [data-record-fact]")
    }
    assert values["Modal key"] == ABSENT


@pytest.mark.asyncio
async def test_the_sidebar_stacks_under_the_main_column_below_the_large_breakpoint(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    seed_file_with_windows,
) -> None:
    """Acceptance 4: below 1024px the two columns become one, in source order.

    Asserted on the rendered grid rather than in a browser: the layout is a CSS grid whose
    column track is declared only inside the ``lg:`` variant (Tailwind's 1024px breakpoint), so
    every narrower viewport falls back to the base ``grid-cols-1`` and the sidebar -- which
    follows the main column in source order -- stacks beneath it. ``tests/shared/core/
    test_cross_workspace_responsive_a11y.py`` holds the rest of the responsive baseline
    (docs/design/0009-responsive-accessibility-baseline.md) over this template with everything
    else in the product.
    """
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")

    page = _soup((await client.get(f"/files/{file.id}")).text)
    sidebar = page.select_one("[data-record-sidebar]")
    assert sidebar is not None
    grid = sidebar.parent
    assert grid is not None

    classes = grid.get("class", [])
    assert "grid" in classes
    assert "grid-cols-1" in classes, "one column is the base, so every viewport under lg stacks"
    assert any(name.startswith("lg:grid-cols-") for name in classes), "two columns exist only at and above lg"
    assert not any(name.startswith("grid-cols-") and name != "grid-cols-1" for name in classes)

    # Source order is reading order: the main column precedes the sidebar, so the stacked layout
    # needs no visual re-ordering and the tab order is already correct.
    children = grid.find_all(recursive=False)
    assert children[0].name == "article"
    assert children[1] is sidebar


# phaze-x1qr3.11: the "more like this set" slot's real content (its `[data-more-like-this]`
# presence is already covered above; these two tests cover what fills it).


@pytest.mark.asyncio
async def test_more_like_this_says_no_similar_sets_yet_with_nothing_to_compare(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    seed_file_with_windows,
) -> None:
    """`seed_file_with_windows` seeds no `SetProfile` row, so there is nothing to rank against --
    the honest empty state, never a silently empty list."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")

    page = _soup((await client.get(f"/files/{file.id}")).text)
    slot = page.select_one("[data-more-like-this]")
    assert slot is not None
    assert slot.select_one("[data-similar-sets]") is None
    assert slot.get_text(" ", strip=True).endswith("No similar sets yet.")


@pytest.mark.asyncio
async def test_more_like_this_renders_real_neighbours_with_glyphs_links_and_scoring_lines(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """A file with a usable profile and at least one comparable candidate gets a real list: each
    row carries the candidate's own glyph (the shared `ui.set_glyph` macro), a link to its own
    record, and the deterministic scoring line."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    neighbour, _neighbour_result, _neighbour_windows = await seed_file_with_windows(original_filename="<set-02>.mp3")

    mean_vector = [0.5] * 11
    arc = [0.4] * 64
    glyph_cells = [{"camelot_number": 8, "energy": 0.5}, {"camelot_number": 9, "energy": 0.6}]
    # `seed_file_with_windows` already gives both files an `AnalysisResult` with `bpm=128.0` --
    # equal BPM (and everything else below) is deliberate, the same duplicate-rip shape
    # `test_set_similarity.py` scores at the service level.
    session.add(SetProfile(file_id=file.id, mean_vector=mean_vector, arc=arc, camelot_modal="8A", glyph=glyph_cells))
    session.add(SetProfile(file_id=neighbour.id, mean_vector=list(mean_vector), arc=list(arc), camelot_modal="8A", glyph=glyph_cells))
    await session.commit()

    page = _soup((await client.get(f"/files/{file.id}")).text)
    slot = page.select_one("[data-more-like-this]")
    assert slot is not None
    rows = slot.select("[data-similar-set]")
    assert len(rows) == 1, "the only OTHER file with a usable profile"

    row = rows[0]
    link = row.select_one("a")
    assert link is not None
    assert link["href"] == f"/files/{neighbour.id}"
    assert row.select_one("[data-set-glyph]") is not None, "the candidate's own glyph, via the shared macro"
    assert row.select_one("[data-similar-set-title]").get_text(strip=True) == "<set-02>.mp3"  # type: ignore[union-attr]
    scoring_line = row.select_one("[data-similar-set-line]").get_text(strip=True)  # type: ignore[union-attr]
    assert scoring_line.startswith("arc 0.00"), "identical arcs and mean_vector: the duplicate-rip shape"
    assert scoring_line.endswith("8A")


# phaze-tuy9m: the extracted-metadata card. `_record_content.html` is the shared partial both
# routes render, so a field-presence test against ONE route and a drawer/page parity test (already
# held by `tests/shared/test_record_full_page.py`'s text-equality assertion) together cover both
# presentations without duplicating every assertion twice.


def _metadata_field_values(soup: BeautifulSoup) -> dict[str, str]:
    card = soup.select_one("[data-metadata-card]")
    assert card is not None, "the extracted-metadata card is missing"
    return {
        row.select_one("dt").get_text(strip=True): row.select_one("dd").get_text(" ", strip=True)  # type: ignore[union-attr]
        for row in card.select("[data-metadata-field]")
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("presentation", ["page", "drawer"])
async def test_the_metadata_card_renders_every_non_null_tag_field_on_both_presentations(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
    presentation: str,
) -> None:
    """Acceptance 1: a populated ``FileMetadata`` row renders every non-null field, on both routes."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    session.add(
        FileMetadata(
            id=uuid.uuid4(),
            file_id=file.id,
            artist="Artist",
            title="Title",
            album="Album",
            year=2024,
            genre="Techno",
            track_number=3,
            bitrate=320_000,
            duration=125.0,
        )
    )
    await session.commit()

    url = f"/files/{file.id}" if presentation == "page" else f"/record/{file.id}"
    response = await client.get(url, headers={"HX-Request": "true"} if presentation == "drawer" else None)
    assert response.status_code == 200
    soup = _soup(response.text)

    assert _metadata_field_values(soup) == {
        "Artist": "Artist",
        "Title": "Title",
        "Album": "Album",
        "Year": "2024",
        "Genre": "Techno",
        "Track #": "3",
        "Bitrate": "320 kbps",
        "Duration": "2:05",
    }

    # phaze-tuy9m follow-up (operator report 2026-09-27, verbatim: "where can i see the metadata?
    # it should be presented in this view"): the tag values must be in the VISIBLE markup, not
    # hidden behind a closed <details> a click is needed to open.
    card = soup.select_one("[data-metadata-card]")
    assert card is not None
    assert card.name != "details", "the card itself must not be a collapsible fold"
    assert card.find_parent("details") is None, "no ancestor fold hides the card from initial render"


@pytest.mark.asyncio
async def test_the_metadata_card_is_not_folded_even_with_no_tag_data(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    seed_file_with_windows,
) -> None:
    """The visibility requirement holds regardless of state -- missing/failed/empty all render open."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")

    page = _soup((await client.get(f"/files/{file.id}")).text)
    card = page.select_one("[data-metadata-card]")

    assert card is not None
    assert card.name == "section"
    assert card.find_parent("details") is None
    assert "No metadata extracted yet." in card.get_text(" ", strip=True)


@pytest.mark.asyncio
async def test_raw_tags_render_in_a_collapsed_details_section(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """Acceptance: raw tags are folded, not dumped open beside the formatted fields -- even though
    the card AROUND them (phaze-tuy9m follow-up) renders open, this inner blob stays a fold."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    session.add(FileMetadata(id=uuid.uuid4(), file_id=file.id, artist="Artist", raw_tags={"TPE1": "Artist"}))
    await session.commit()

    page = _soup((await client.get(f"/files/{file.id}")).text)
    raw = page.select_one("[data-metadata-raw-tags]")

    assert raw is not None
    assert raw.name == "details", "raw tags fold on their own, unlike the card around them"
    assert raw.get("open") is None, "collapsed by default"
    pre = raw.select_one("pre")
    assert pre is not None
    assert '"TPE1": "Artist"' in pre.text


@pytest.mark.asyncio
async def test_missing_metadata_shows_an_explicit_state(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    seed_file_with_windows,
) -> None:
    """Acceptance: no ``FileMetadata`` row at all is a named state, not a blank card."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")

    page = _soup((await client.get(f"/files/{file.id}")).text)
    card = page.select_one("[data-metadata-card]")

    assert card is not None
    assert card.select("[data-metadata-field]") == []
    assert "No metadata extracted yet." in card.get_text(" ", strip=True)


@pytest.mark.asyncio
async def test_failed_metadata_shows_the_stored_error_message(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """Acceptance: a failed extraction shows WHY, the same stored reason the stage pill reads."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    session.add(FileMetadata(id=uuid.uuid4(), file_id=file.id, failed_at=datetime.now(UTC), error_message="no ID3 frames found"))
    await session.commit()

    page = _soup((await client.get(f"/files/{file.id}")).text)
    card = page.select_one("[data-metadata-card]")

    assert card is not None
    assert card.select("[data-metadata-field]") == []
    card_text = card.get_text(" ", strip=True)
    assert "no ID3 frames found" in card_text
    assert "failed" in card_text.lower()


@pytest.mark.asyncio
async def test_duration_falls_back_to_metadata_duration_when_there_are_no_analysis_windows(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    make_file,
) -> None:
    """Acceptance: a file with tag metadata but no analysis windows shows THAT duration in Facts,
    visibly marked as read from tags rather than analyzed."""
    file = await make_file(original_filename="<set-03>.mp3")
    session.add(FileMetadata(id=uuid.uuid4(), file_id=file.id, duration=125.0))
    await session.commit()

    page = _soup((await client.get(f"/files/{file.id}")).text)
    values = {
        row.select_one("dt").get_text(strip=True): row.select_one("dd").get_text(" ", strip=True)  # type: ignore[union-attr]
        for row in page.select("[data-record-sidebar] [data-record-fact]")
    }

    assert values["Duration"] == "2:05 (from tags)"


@pytest.mark.asyncio
async def test_a_frame_derived_metadata_duration_renders_without_the_from_tags_claim(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    make_file,
) -> None:
    """phaze-v03x9, on the rendered fact: a corrected duration shows its real source and a title that says so."""
    file = await make_file(original_filename="<set-04>.mp3")
    session.add(FileMetadata(id=uuid.uuid4(), file_id=file.id, duration=3027.0, duration_source="audio_frames"))
    await session.commit()

    page = _soup((await client.get(f"/files/{file.id}")).text)
    rows = {
        row.select_one("dt").get_text(strip=True): row.select_one("dd")  # type: ignore[union-attr]
        for row in page.select("[data-record-sidebar] [data-record-fact]")
    }
    duration = rows["Duration"]

    assert duration.get_text(" ", strip=True) == "50:27 (from audio frames)"
    assert "from tags" not in duration.get_text(" ", strip=True)
    assert "tag-reported" not in str(duration)


@pytest.mark.asyncio
async def test_duration_still_shows_the_analyzed_extent_when_windows_exist_even_with_metadata(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    seed_file_with_windows,
) -> None:
    """Acceptance: windows win. The Facts duration must never fall back to the tag value once
    there is a real analyzed extent to show, even when the two disagree."""
    file, _result, _windows = await seed_file_with_windows(original_filename="<set-01>.mp3")
    session.add(FileMetadata(id=uuid.uuid4(), file_id=file.id, duration=99999.0))
    await session.commit()

    page = _soup((await client.get(f"/files/{file.id}")).text)
    values = {
        row.select_one("dt").get_text(strip=True): row.select_one("dd").get_text(" ", strip=True)  # type: ignore[union-attr]
        for row in page.select("[data-record-sidebar] [data-record-fact]")
    }

    assert values["Duration"] == "2:00", "the analyzed extent of the seeded windows, not the tag duration"
    assert "from tags" not in values["Duration"]
