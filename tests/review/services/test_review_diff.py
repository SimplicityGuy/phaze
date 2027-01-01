"""Changed segments remain plain data; the real shared row owns safe HTML rendering."""

from __future__ import annotations

from bs4 import BeautifulSoup, Tag
import pytest

from phaze.routers.proposals import templates
from phaze.services.review_diff import changed_segments


@pytest.mark.parametrize(
    ("before", "after", "removed", "added"),
    [
        ("song.mp3", "new-song.mp3", "", "new"),
        ("new-song.mp3", "song.mp3", "new", ""),
        ("old.mp3", "new.mp3", "old", "new"),
        ("same.mp3", "same.mp3", "", ""),
        ("", "", "", ""),
        ("", "song.mp3", "", "song.mp3"),
        ("song.mp3", "", "song.mp3", ""),
        ("音楽.mp3", "音楽-live.mp3", "", "live"),
    ],
)
def test_segments_reconstruct_both_inputs_and_mark_only_the_changes(before: str, after: str, removed: str, added: str) -> None:
    result = changed_segments(before, after)
    assert "".join(segment.text for segment in result.before) == before
    assert "".join(segment.text for segment in result.after) == after
    assert "".join(segment.text for segment in result.before if segment.changed) == removed
    assert "".join(segment.text for segment in result.after if segment.changed) == added


def _render_row(**overrides: object) -> str:
    context: dict[str, object] = {
        "row_id_prefix": "rename-row",
        "pid": "synthetic-row",
        "file": "old.mp3",
        "before": "old.mp3",
        "after": "new.mp3",
        "current_folder": "/music/incoming",
        "destination": "/music/Artist/new.mp3",
        "approve_url": "/proposals/synthetic-row/approve",
        "reject_url": "/proposals/synthetic-row/reject",
        "edit_url": "/proposals/synthetic-row/edit",
        "edit_facet": "filename",
    }
    return templates.get_template("pipeline/partials/_diff_row.html").render(context | overrides)


def _select_all(soup: BeautifulSoup, selector: str) -> list[Tag]:
    """Match ``selector`` in the document AND inside every ``<template>``.

    soupsieve 4 treats a ``<template>``'s contents as outside the document, so ``soup.select`` no longer
    reaches the cell Alpine's ``x-if`` wraps. That cell is rendered markup this test must still check.
    """
    return [*soup.select(selector), *(match for template in soup.select("template") for match in template.select(selector))]


def test_hostile_filename_segments_are_plain_text_and_autoescaped_by_the_real_row() -> None:
    before = '<img src="x" onerror="alert(1)">.mp3'
    after = '<script>alert("changed")</script>.mp3'
    segments = changed_segments(before, after)
    assert "".join(segment.text for segment in segments.before) == before
    assert "".join(segment.text for segment in segments.after) == after
    body = _render_row(before=before, after=after, file=before)
    soup = BeautifulSoup(body, "html.parser")
    assert not soup.select("script, img, [onerror]")
    assert "&lt;" in body
    for side, value in (("before", before), ("after", after)):
        matches = _select_all(soup, f'code[data-diff-side="{side}"]')
        assert matches
        assert matches[0].get_text(types=None) == value


def test_removed_and_added_segments_have_non_colour_marks() -> None:
    soup = BeautifulSoup(_render_row(before="old song.mp3", after="new song.mp3"), "html.parser")
    before = _select_all(soup, 'code[data-diff-side="before"]')
    after = _select_all(soup, 'code[data-diff-side="after"]')
    assert len(before) == len(after) == 1
    for code in before:
        assert "text-danger" not in code["class"] and "line-through" not in code["class"], "the old name is plain, readable text"
        assert code.select_one("del") is None
        assert code.select_one("[data-diff-changed].font-semibold.underline") is not None
    for code in after:
        assert "text-ok" in code["class"]
        assert code.select_one("ins[data-diff-changed].underline.font-semibold") is not None


@pytest.mark.parametrize("confidence", [0.0, 0.88, 1.0])
def test_confidence_meter_and_text_report_the_same_number(confidence: float) -> None:
    soup = BeautifulSoup(_render_row(confidence=confidence), "html.parser")
    percent = round(confidence * 100)
    meter = soup.select_one('meter[aria-label="Confidence"]')
    assert meter is not None and meter["value"] == str(percent)
    assert meter["min"] == "0" and meter["max"] == "100"
    assert meter["aria-valuetext"] == f"{percent}% confidence"
    assert f"Confidence: {percent}%" in meter.parent.get_text(" ", strip=True)


@pytest.mark.parametrize("overrides", [{}, {"confidence": None}])
def test_missing_confidence_is_textually_unavailable_without_a_misleading_meter(overrides: dict[str, object]) -> None:
    soup = BeautifulSoup(_render_row(**overrides), "html.parser")
    assert "Confidence: Unavailable" in soup.get_text(" ", strip=True)
    assert soup.select_one("meter") is None


# phaze-jep00 (review R2 F2): a messy name against a clean one shared almost no word, so every word of both was marked.
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("track01_final_v2.mp3", "Lorem Ipsum - Amet Festival 2019.mp3"),
        ("IMG_0042 (copy).m4a", "Dolor Sit - Live at Amet 2021.m4a"),
    ],
)
def test_unrelated_names_are_not_marked_word_by_word(before: str, after: str) -> None:
    result = changed_segments(before, after)
    assert not any(segment.changed for segment in (*result.before, *result.after))
    assert "".join(segment.text for segment in result.before) == before
    assert "".join(segment.text for segment in result.after) == after
    soup = BeautifulSoup(_render_row(before=before, after=after, file=before), "html.parser")
    assert _select_all(soup, "[data-diff-changed]") == []


@pytest.mark.parametrize(
    ("before", "after", "removed", "added"),
    [
        # A small change still shows exactly what changed.
        ("Artist - Set 2019.mp3", "Artist - Set 2018.mp3", ["2019"], ["2018"]),
        # A cleaned-up name that keeps most words marks only what was dropped, not its new capitals or separators.
        (
            "consectetur_dolor_sunrise_2018_tent_two_FULL_SET_320kbps_[web]_final.mp3",
            "Consectetur - Dolor Sunrise 2018 - Tent Two.mp3",
            ["FULL_SET_320kbps_[web]_final"],
            [],
        ),
        # When only capitals changed, the capitals are the difference.
        ("my song.mp3", "My Song.mp3", ["my", "song"], ["My", "Song"]),
    ],
)
def test_related_names_mark_only_their_difference(before: str, after: str, removed: list[str], added: list[str]) -> None:
    result = changed_segments(before, after)
    assert [segment.text for segment in result.before if segment.changed] == removed
    assert [segment.text for segment in result.after if segment.changed] == added
    soup = BeautifulSoup(_render_row(before=before, after=after, file=before), "html.parser")
    assert [mark.get_text() for mark in _select_all(soup, "[data-diff-changed]")] == [*removed, *added]
