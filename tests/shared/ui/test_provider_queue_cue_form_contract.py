"""phaze-9j0nf: the provider settings, lookup queue and Cue screens keep their wire contract while they take the shared styling.

The restyle is styling only. For every interactive element -- form, button, input, select, textarea, and any element that carries an
``hx-*`` attribute or a link -- the golden file records the tag, every attribute EXCEPT ``class`` (method, hx-* target, name, type,
value, checked, disabled, required, ids, aria-labels, data-* hooks, Alpine bindings) and the visible text. The golden was captured
from the templates BEFORE the restyle and must pass unchanged after it.

Regenerate only for an intended wire change: ``PHAZE_REGEN_GOLDEN=1 uv run pytest tests/shared/ui/test_provider_queue_cue_form_contract.py``.
"""

from __future__ import annotations

import itertools
import json
import os
from pathlib import Path
import re
from typing import Any

from bs4 import BeautifulSoup
import pytest

from phaze.routers.record import templates


GOLDEN = Path(__file__).parent / "golden" / "provider_queue_cue_form_contract.json"
TEMPLATES_DIR = Path(__file__).resolve().parents[3] / "src" / "phaze" / "templates"
_INTERACTIVE = re.compile(r"^(form|button|input|select|textarea|a)$")
_SECRET = "s3cr3t-token-value"


def _provider(provider_id: str, name: str, **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "provider_id": provider_id,
        "display_name": name,
        "enabled": True,
        "unavailable_reason": None,
        "stopped": False,
        "stop_code": None,
        "min_interval_seconds": 5.0,
        "max_requests_per_run": 8,
        "durable_budget": 100,
        "durable_window_seconds": 3600,
        "cleared_at": None,
        "cleared_by": None,
        "clear_reason": None,
    }
    base.update(over)
    return base


def _providers() -> list[dict[str, Any]]:
    return [
        _provider("alpha", "Alpha Source"),
        _provider("beta", "Beta Source", enabled=False, unavailable_reason="credential_missing"),
        _provider(
            "gamma",
            "Gamma Source",
            stopped=True,
            stop_code="auth_failed",
            cleared_at="2026-01-02 03:04",
            cleared_by="operator",
            clear_reason="rotated the key",
        ),
    ]


def _batch(expanded: bool = True) -> dict[str, Any]:
    work = [
        {
            "provider_id": "alpha",
            "status": "deferred",
            "code": "rate_limited",
            "not_before": "2026-01-02 03:04",
            "media_id": "11111111-1111-1111-1111-111111111111",
            "result": {"outcome": {"message": "Waiting"}, "scope": {"state": "partial", "reason": "one page"}, "warnings": [{"message": "Heads up"}]},
        },
        {
            "provider_id": "zzz",
            "status": "queued",
            "code": None,
            "not_before": None,
            "media_id": "22222222-2222-2222-2222-222222222222",
            "result": None,
        },
    ]
    return {
        "batch": {"created_at": "2026-01-02 03:04", "expanded": expanded, "selected": 3, "existing": 1, "excluded": 2, "providers": ["alpha"]},
        "counts": {"queued": 1, "deferred": 1},
        "work": work,
    }


def _source_page(kind: str, inventory: bool) -> dict[str, Any]:
    row = {
        "media_id": "11111111-1111-1111-1111-111111111111",
        "media_filename": "<set-01>.mp3",
        "source_file_id": "33333333-3333-3333-3333-333333333333",
        "source_filename": "<set-01>.cue",
        "channel": "companion",
        "parser_version": "p1",
        "revision": "r1",
        "revision_scope": "file",
        "observation_id": "obs-1",
        "availability": "current",
        "status": "ok",
        "completeness_state": "complete",
        "selected": True,
        "selected_actor": "operator",
        "selected_at": "2026-01-02",
        "completeness_reason": None,
        "candidate_status": "accepted",
        "candidate_id": "cand-1",
        "track_count": 4,
        "release_fact_count": 2,
        "conflict_with_id": None,
        "missing_at": None,
        "companion_ambiguous_at": None,
    }
    return {"rows": [row], "page": 2, "page_size": 25, "has_next": True}


def _render(name: str, **context: Any) -> str:
    return templates.env.get_template(name).render(**context)


def _snapshot(html: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict[str, Any]] = []
    for el in soup.find_all(True):
        interactive = bool(_INTERACTIVE.match(el.name)) or any(a.startswith(("hx-", "x-", "@", ":")) for a in el.attrs)
        if not interactive:
            continue
        attrs = {k: (sorted(v) if isinstance(v, list) else v) for k, v in el.attrs.items() if k != "class"}
        out.append({"tag": el.name, "attrs": dict(sorted(attrs.items())), "text": " ".join(el.get_text(" ", strip=True).split())[:120]})
    return out


def _cases() -> dict[str, str]:
    cases: dict[str, str] = {}
    cases["providers"] = _render("admin/partials/_remote_providers.html", providers=_providers(), message=None, failed=False)
    cases["providers_failed_message"] = _render("admin/partials/_remote_providers.html", providers=_providers(), message="Nope", failed=True)
    cases["providers_none"] = _render("admin/partials/_remote_providers.html", providers=[], message=None, failed=False)
    cases["queue"] = _render(
        "pipeline/partials/_remote_lookup_queue.html", providers=_providers(), batches=[_batch(), _batch(False)], message="Queued"
    )
    cases["queue_empty"] = _render("pipeline/partials/_remote_lookup_queue.html", providers=[], batches=[], message=None)
    cases["cue_workspace"] = _render("pipeline/partials/cue_workspace.html", cue_cards=[])
    cases["cue_workspace_unknown"] = _render("pipeline/partials/cue_workspace.html", cue_cards=None)
    for kind, inventory in (("cue", True), ("cue", False), ("tracklist", False)):
        cases[f"local_sources_{kind}_{'inv' if inventory else 'src'}"] = _render(
            "pipeline/partials/_local_source_sets.html", source_kind=kind, inventory_view=inventory, source_page=_source_page(kind, inventory)
        )
    return cases


def _current() -> dict[str, list[dict[str, Any]]]:
    return {name: _snapshot(html) for name, html in _cases().items()}


def test_interactive_surface_is_unchanged_by_the_restyle() -> None:
    current = _current()
    if os.environ.get("PHAZE_REGEN_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(current, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    assert current == json.loads(GOLDEN.read_text(encoding="utf-8"))


def test_policy_checkbox_has_no_hidden_companion_and_tracks_enabled() -> None:
    soup = BeautifulSoup(_cases()["providers"], "html.parser")
    for provider_id, enabled in (("alpha", True), ("beta", False)):
        form = soup.select_one(f'[data-provider="{provider_id}"] form[hx-post$="/policy"]')
        assert form is not None
        boxes = form.select('input[name="enabled"]')
        assert len(boxes) == 1
        assert boxes[0]["type"] == "checkbox"
        assert boxes[0].has_attr("checked") is enabled
        assert not form.select('input[type="hidden"]')


def test_clear_stop_form_exists_only_for_a_stopped_provider() -> None:
    soup = BeautifulSoup(_cases()["providers"], "html.parser")
    forms = soup.select("form[data-clear-stop-form]")
    assert [f["hx-post"] for f in forms] == ["/admin/remote-providers/gamma/clear-stop"]
    area = forms[0].select_one("textarea[name=reason]")
    assert area is not None
    assert area.has_attr("required")
    assert area["maxlength"] == "512"


def test_the_screens_carry_no_credential_field_and_never_echo_a_secret() -> None:
    providers = [_provider("alpha", "Alpha Source", api_key=_SECRET, token=_SECRET, secret=_SECRET)]
    html = _render("admin/partials/_remote_providers.html", providers=providers, message=None, failed=False)
    assert _SECRET not in html
    for html in _cases().values():
        assert not BeautifulSoup(html, "html.parser").select('input[type="password"]')


# The shared classes the three screens spell instead of macros: there is no input or card macro in ui/primitives.html, so the
# SHARED CLASS STRINGS the Propose, Files and Force-skip screens already use are the shared component.
_SHARED_INPUT = (
    "rounded-md border border-gray-300 bg-white px-2 py-1.5 text-sm text-gray-900 focus:border-blue-500 focus:outline-none focus:ring-2 "
    "focus:ring-blue-500 dark:border-phaze-border dark:bg-phaze-bg dark:text-gray-100"
)
_SHARED_INPUT_SOURCE = "record/companions/_observation.html"
_SHARED_CARD = "rounded-lg border border-gray-200 dark:border-phaze-border"
_SHARED_CARD_SOURCE = "admin/partials/_runtime_config_table.html"


def test_the_shared_class_strings_still_exist_where_they_were_copied_from() -> None:
    assert _SHARED_INPUT in (TEMPLATES_DIR / _SHARED_INPUT_SOURCE).read_text(encoding="utf-8")
    assert _SHARED_CARD in (TEMPLATES_DIR / _SHARED_CARD_SOURCE).read_text(encoding="utf-8")


def _classes(el: Any) -> list[str]:
    return list(el.get("class") or [])


@pytest.mark.parametrize("case", ["providers", "queue", "local_sources_cue_src"])
def test_buttons_use_the_shared_button_macro(case: str) -> None:
    soup = BeautifulSoup(_cases()[case], "html.parser")
    for button in soup.find_all("button"):
        cls = _classes(button)
        assert "font-jura" in cls
        assert "uppercase" in cls, f"<button> {button.get_text(strip=True)!r} is not a ui.btn"


def test_text_fields_use_the_shared_input_string_and_cards_the_shared_card_string() -> None:
    soup = BeautifulSoup(_cases()["providers"], "html.parser")
    fields = soup.select('input[type="number"], textarea')
    assert fields
    for field in fields:
        assert " ".join(_classes(field)).count(_SHARED_INPUT) == 1, f"{field.get('name')} drifted from the shared input string"
    cards = soup.select("[data-provider]")
    assert cards
    for card in cards:
        assert _SHARED_CARD in " ".join(_classes(card))
    queue = BeautifulSoup(_cases()["queue"], "html.parser")
    batch_cards = list(queue.select("#remote-lookup-queue > div"))
    assert batch_cards
    for card in batch_cards:
        assert _SHARED_CARD in " ".join(_classes(card))


@pytest.mark.parametrize(
    ("template", "levels"),
    [
        ("admin/partials/_remote_providers.html", ["h2", "h3"]),
        ("pipeline/partials/_remote_lookup_queue.html", ["h2"]),
    ],
)
def test_headings_do_not_skip_a_level(template: str, levels: list[str]) -> None:
    html = _render(template, providers=_providers(), message=None, failed=False, batches=[_batch()])
    seen = [h.name for h in BeautifulSoup(html, "html.parser").find_all(re.compile(r"^h[1-6]$"))]
    assert "h1" not in seen
    assert set(seen) <= set(levels)


def test_cue_workspace_has_one_h1_and_no_skipped_level() -> None:
    html = _render("pipeline/partials/cue_workspace.html", cue_cards=[])
    seen = [int(h.name[1]) for h in BeautifulSoup(html, "html.parser").find_all(re.compile(r"^h[1-6]$"))]
    assert seen.count(1) == 1
    for prev, nxt in itertools.pairwise(seen):
        assert nxt <= prev + 1
