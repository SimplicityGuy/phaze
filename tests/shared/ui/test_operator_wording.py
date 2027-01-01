"""phaze-hkbaq: screens use the operator's words, the right plural, and links that can be seen without a mouse.

Each test names the screen it guards, so a wording that comes back fails on the screen it came back on.
"""

from __future__ import annotations

from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

from bs4 import BeautifulSoup
from fastapi.templating import Jinja2Templates
import pytest
from starlette.requests import Request

from phaze.models.proposal import ProposalStatus
from phaze.services import scan_deletion
from phaze.services.dedup import _group_member_dict, tag_completeness
from phaze.services.review_dedupe import build_dupe_group_card
from phaze.services.scan_deletion import (
    _BLOCKER_WORDS,
    _KEPT_AS_HISTORY,
    _PER_FILE_ONLY,
    _UNDO_IN_CHANGES_REVIEW,
    _UNDO_IN_DUPLICATES,
    _WAIT_FOR_IT,
    describe_blocker_next_steps,
    describe_blockers,
)
from phaze.web.template_globals import register_page_name_globals
from tests.shared.core.test_summary_overview import _derive, _progress


ROOT = Path(__file__).resolve().parents[3]
TEMPLATES = ROOT / "src" / "phaze" / "templates"
_templates = Jinja2Templates(directory=str(TEMPLATES))
register_page_name_globals(_templates.env)


def _render(name: str, **context: Any) -> str:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "server": ("t", 80),
        "client": ("t", 1),
        "app": None,
    }
    return _templates.TemplateResponse(request=Request(scope=scope), name=name, context=context).body.decode()  # type: ignore[attr-defined]


def _text(html: str) -> str:
    return BeautifulSoup(html, "html.parser").get_text(" ", strip=True)


# --- Summary: a count reads "1 file", "2 files", on first paint ----------------------------------------------------------------


@pytest.mark.parametrize(("total", "noun"), [(0, "0 files"), (1, "1 file"), (2, "2 files")])
def test_summary_discover_card_and_flow_text_use_the_right_plural(total: int, noun: str) -> None:
    summary = _derive(_progress(total=total))
    html = _render("shell/partials/summary_overview.html", summary=summary)
    soup = BeautifulSoup(html, "html.parser")

    card = soup.select_one('[data-flow-card="Discover"]')
    assert card is not None
    assert noun in card.get_text(" ", strip=True)
    # The live binding is the same wording: the count and its noun are ONE x-text, so a poll cannot bring "1 files" back.
    assert "countNoun(" in str(card)
    assert "1 files" not in _text(html)


def test_summary_tracklists_text_uses_the_right_plural_for_zero_one_and_two() -> None:
    for count, expected in ((0, "0 files with tracklists"), (1, "1 file with tracklists"), (2, "2 files with tracklists")):
        summary = _derive(_progress())
        flow = summary["flow"]
        flow[6]["done"] = count  # type: ignore[index]
        text = _text(_render("shell/partials/summary_overview.html", summary=summary))
        assert expected in text
        assert "1 files" not in text


# --- Cue sheets ---------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cards", "expected"),
    [(None, "— legacy tracklists"), ([], "0 legacy tracklists"), ([object()], "1 legacy tracklist,"), ([object(), object()], "2 legacy tracklists")],
)
def test_cue_sheets_header_count_uses_the_right_plural(cards: list[object] | None, expected: str) -> None:
    source = (TEMPLATES / "pipeline" / "partials" / "cue_workspace.html").read_text()
    assert "count_noun('legacy tracklist')" in source
    from phaze.utils.humanize import count_noun

    rendered = f"{count_noun(None if cards is None else len(cards), 'legacy tracklist')}, display only"
    assert expected in rendered


# --- Duplicates: tags and the tie-break -----------------------------------------------------------------------------------------


def _member(with_metadata: bool, **tags: object) -> dict[str, Any]:
    from phaze.models.file import FileRecord
    from phaze.models.metadata import FileMetadata

    file = FileRecord(id="00000000-0000-0000-0000-000000000001", original_path="/m/x.mp3", current_path="/m/x.mp3", file_size=1, file_type="mp3")
    metadata = FileMetadata(file_id=file.id, **tags) if with_metadata else None
    return _group_member_dict(file, metadata)


def test_duplicates_say_tags_not_read_yet_only_when_no_metadata_was_read() -> None:
    unread = _member(False)
    empty = _member(True)
    assert unread["tags_read"] is False
    assert empty["tags_read"] is True
    assert tag_completeness(unread)[0] == tag_completeness(empty)[0] == "None"

    def words(member: dict[str, Any]) -> str:
        group = {"sha256_hash": "h" * 64, "canonical_id": member["id"], "files": [member]}
        card = build_dupe_group_card(group)
        html = _render("pipeline/partials/_dupe_group.html", group=card)
        return BeautifulSoup(html, "html.parser").select_one("[data-tag-state]").get_text(strip=True)  # type: ignore[union-attr]

    assert words(unread) == "tags not read yet"
    assert words(empty) == "no tags"
    full = _member(True, artist="a", title="t", album="b", year=2000, genre="g", track_number=1)
    assert words(full) == "full tags"
    assert "None" not in words(full) + words(empty) + words(unread)


# --- Scan delete refusal --------------------------------------------------------------------------------------------------------


def _every_reason_the_code_can_produce() -> list[str]:
    reasons = ["relocated", "reviewed_again", "tag_write", "cue_write", "dedup_resolution", "cloud_job:busy", "tracklist", "companion_link"]
    reasons += [f"proposal:{status.value}" for status in ProposalStatus if status.value in scan_deletion._REVIEWED_PROPOSAL_STATUSES]
    return reasons


@pytest.mark.parametrize("reason", _every_reason_the_code_can_produce())
def test_scan_delete_refusal_has_a_plain_label_for_every_reason(reason: str) -> None:
    assert reason in _BLOCKER_WORDS
    for count, head in ((1, "1 file "), (2, "2 files ")):
        text = describe_blockers({reason: count})
        assert text.startswith(head)
        if ":" in reason or "_" in reason:
            assert reason not in text
        assert "_" not in text


def test_scan_delete_refusal_never_prints_a_raw_key_even_for_a_new_reason() -> None:
    text = describe_blockers({"brand_new:thing": 3})
    assert "brand_new" not in text and text.startswith("3 files ")


@pytest.mark.parametrize("reason", _every_reason_the_code_can_produce())
def test_every_scan_delete_reason_has_exactly_one_next_step_class(reason: str) -> None:
    classes = [reason in group for group in (_UNDO_IN_CHANGES_REVIEW, _UNDO_IN_DUPLICATES, _WAIT_FOR_IT, _KEPT_AS_HISTORY, _PER_FILE_ONLY)]
    assert sum(classes) == 1, f"{reason} must be classified once: undoable, wait, or kept as history"


def test_scan_delete_names_a_next_step_only_where_one_exists() -> None:
    assert "Changes Review" in describe_blocker_next_steps({"proposal:approved": 1})
    assert "Duplicates" in describe_blocker_next_steps({"dedup_resolution": 2})
    assert "finish" in describe_blocker_next_steps({"proposal:executing": 1})
    # An applied rename or a tag write can never be undone away: no "undo", no promise of a way out.
    for reason in ("proposal:executed", "proposal:failed", "relocated", "tag_write", "cue_write", "reviewed_again"):
        text = describe_blocker_next_steps({reason: 1})
        assert "undo" not in text.lower().replace("undone", "") and "try again" not in text
        assert "cannot be deleted" in text
    assert describe_blocker_next_steps({}) == ""


def test_a_dedupe_file_with_no_tags_key_is_never_claimed_read() -> None:
    card = build_dupe_group_card(
        {"sha256_hash": "h" * 64, "canonical_id": "a", "files": [{"id": "a", "original_path": "/m/x.mp3", "tag_label": "None"}]}
    )
    assert card["files"][0]["tags_read"] is False


def test_the_reason_scan_deletion_code_assigns_are_all_in_the_inventory() -> None:
    source = (ROOT / "src" / "phaze" / "services" / "scan_deletion.py").read_text()
    assigned = set(re.findall(r'blockers\["([a-z_:]+)"\]', source)) | set(re.findall(r'reasons\.append\("([a-z_:]+)"\)', source))
    assert assigned, "the scan of the source found no reasons"
    assert assigned <= set(_BLOCKER_WORDS), assigned - set(_BLOCKER_WORDS)


# --- Developer wording is gone from the screens that carried it ---------------------------------------------------------------


GONE = {
    "pipeline/partials/tracklist_workspace.html": ["A stored tracklist is pending only while", "removes it from pending"],
    "pipeline/partials/metadata_workspace.html": ["Successful extraction stage outcomes", "Terminal outcomes"],
    "execution/partials/progress.html": ["sub-job"],
    "execution/partials/dispatch_summary_inline.html": ["sub-job}", "sub-job{"],
    "record/_record_content.html": ["canonical queue"],
    "admin/agents.html": ["non-local scheduler lane"],
    "pipeline/partials/_local_source_sets.html": ["local-source observations", "Nothing has been found"],
}


@pytest.mark.parametrize(("template", "phrases"), list(GONE.items()))
def test_developer_wording_is_gone_from_the_screen(template: str, phrases: list[str]) -> None:
    source = (TEMPLATES / template).read_text()
    for phrase in phrases:
        assert phrase not in source, f"{template} still says {phrase!r}"


def test_the_execute_exception_note_no_longer_says_the_exception_clears() -> None:
    assert "this exception clears" not in (ROOT / "src" / "phaze" / "services" / "execution_preflight.py").read_text()


def test_execute_progress_reads_one_proposal_one_agent() -> None:
    env = _templates.env
    text = env.from_string("Dispatched {{ total | count_noun('proposal') }} across {{ agents|length | count_noun('agent') }}").render(
        total=1, agents=[1]
    )
    assert text == "Dispatched 1 proposal across 1 agent"


# --- Links --------------------------------------------------------------------------------------------------------------------------


def test_text_links_are_underlined_always_and_on_keyboard_focus_in_both_themes() -> None:
    css = (ROOT / "assets" / "src" / "app.css").read_text()
    rule = re.search(r"a\.text-link \{([^}]*)\}", css)
    assert rule and "text-decoration-line: underline" in rule.group(1)
    assert re.search(r"a\.text-link:focus-visible \{[^}]*outline: 2px solid var\(--phaze-text-link\)", css)
    # The colour is a theme variable, so the one rule serves light and dark.
    assert "--phaze-text-link: #4dcae3" in css and "--phaze-text-link: #006b87" in css


def test_no_link_is_underlined_only_on_hover() -> None:
    offenders = []
    for path in sorted(TEMPLATES.rglob("*.html")):
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            for tag in re.findall(r"<a\b[^>]*>", line):
                classes = re.search(r'class="([^"]*)"', tag)
                if not classes:
                    continue
                names = classes.group(1).split()
                if "hover:underline" in names and not ({"underline", "text-link"} & set(names)):
                    offenders.append(f"{path.relative_to(TEMPLATES)}:{number}")
    assert not offenders, offenders


_ = SimpleNamespace
