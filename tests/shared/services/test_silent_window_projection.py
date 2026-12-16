"""A silent coarse window is stored as MEASURED silence, never as an accidental energy 0.0.

The silent shape is built by the analysis path's own code (``_run_model_sets_over_windows`` on a
digitally silent buffer), then driven through the REAL ``annotate_window_rows``, ``build_profile``
and the record-page readers. Nothing here hand-writes ``None`` or ``{}`` for the features.
"""

from __future__ import annotations

from typing import Any
import uuid

import numpy as np
import pytest

from phaze.models.analysis import AnalysisWindow
from phaze.services import analysis
from phaze.services.analysis_timeline import (
    build_analysis_timeline_context,
    energy_area,
    energy_peak,
    inspection_windows,
    mood_river,
    mood_stack,
    silence_bands,
)
from phaze.services.set_projection import MOOD_ORDER, build_profile
from phaze.services.set_projection_writer import (
    SILENT_ENERGY,
    annotate_window_rows,
    compute_window_projection,
    is_silent_features,
)
from phaze.services.set_similarity import arc_distance
from phaze.services.track_segments import _mean_energy


_SR = 16000


def _sweep(buffers: list[tuple[int, Any]]) -> tuple[dict[int, dict[str, Any]], set[int]]:
    return analysis._run_model_sets_over_windows(buffers, "/nonexistent-models", lambda _i: None)


def _silent_features() -> dict[str, Any]:
    features, failed = _sweep([(0, np.zeros(_SR * 3, dtype=np.float32))])
    assert failed == set()
    return features[0]


def _audible_features() -> dict[str, Any]:
    return {
        "mood_happy": {"v1": [{"label": "happy", "prediction": 0.8}, {"label": "non_happy", "prediction": 0.2}]},
        "mood_party": {"v1": [{"label": "non_party", "prediction": 0.1}, {"label": "party", "prediction": 0.9}]},
        "genre": {"predictions": [{"label": "Electronic---House", "confidence": 0.9}]},
    }


def _rows(coarse_features: list[dict[str, Any] | None], *, fine_bpms: tuple[float | None, ...] = (), span: float = 180.0) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i, bpm in enumerate(fine_bpms):
        rows.append(
            {
                "tier": "fine",
                "window_index": i,
                "start_sec": i * span / len(fine_bpms),
                "end_sec": (i + 1) * span / len(fine_bpms),
                "bpm": bpm,
                "musical_key": None,
                "features": None,
            }
        )
    for i, features in enumerate(coarse_features):
        rows.append(
            {
                "tier": "coarse",
                "window_index": i,
                "start_sec": i * span,
                "end_sec": (i + 1) * span,
                "bpm": None,
                "musical_key": None,
                "features": features,
            }
        )
    return rows


def _windows(rows: list[dict[str, Any]]) -> list[AnalysisWindow]:
    file_id = uuid.uuid4()
    return [AnalysisWindow(file_id=file_id, **row) for row in rows]


# --- the determination: gate-only, never failure ---------------------------------------------------------------------


def test_the_analysis_gate_shape_is_recognised_as_silence() -> None:
    assert is_silent_features(_silent_features()) is True


@pytest.mark.parametrize("features", [None, {}, {"genre": {"predictions": []}, "mood_happy": {"v1": [{"label": "x", "prediction": 0.1}]}}])
def test_no_features_or_any_model_output_is_not_silence(features: Any) -> None:
    assert is_silent_features(features) is False


def test_an_audible_window_swept_by_the_real_function_is_not_silence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same real ``_run_model_sets_over_windows``, audible buffer, inference stubbed: never the silent shape."""
    monkeypatch.setattr(analysis, "_sweep_one_model", lambda _m, buffers, *_a, **_k: {k: ([0.7, 0.3], ["a", "b"]) for k, _ in buffers})
    monkeypatch.setattr(analysis, "_sweep_genre", lambda buffers, *_a, **_k: {k: ([0.9, 0.1], ["g1", "g2"]) for k, _ in buffers})
    loud = (np.ones(_SR * 3) * 0.5).astype(np.float32)
    features, failed = _sweep([(0, loud)])
    assert failed == set()
    assert is_silent_features(features[0]) is False


def test_a_window_whose_model_fails_is_never_persisted_so_it_cannot_read_as_silence(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failure kills the window (kill list) and ``_derive_coarse_window`` drops it: no row, so no silent row."""

    def failing(_model: Any, buffers: Any, _dir: Any, failed: set[int], on_failure: Any) -> dict[int, Any]:
        for key, _ in buffers:
            failed.add(key)
            on_failure(key)
        return {}

    monkeypatch.setattr(analysis, "_sweep_one_model", failing)
    monkeypatch.setattr(analysis, "_sweep_genre", lambda *_a, **_k: {})
    loud = (np.ones(_SR * 3) * 0.5).astype(np.float32)
    features, failed = _sweep([(0, loud)])
    assert failed == {0}
    skipped: list[int] = []
    derived = analysis._derive_coarse_window((0, 0.0, 3.0), features, failed, lambda idx, *_a: skipped.append(idx))
    assert derived is None


# --- the projection ---------------------------------------------------------------------------------------------------


def test_a_silent_window_gets_the_silence_energy_and_null_mood_through_the_real_writer() -> None:
    rows = _rows([_silent_features()])
    annotate_window_rows(rows)
    coarse = rows[0]
    assert coarse["energy"] == SILENT_ENERGY == 0.0
    assert coarse["mood_scores"] is None


def test_the_silence_value_does_not_depend_on_bpm_z_being_zero() -> None:
    """An overlapping fine bpm with a non-degenerate distribution gives a non-zero z for audible neighbours;
    the silent window still gets exactly the silence value, and mood_scores is NULL, never an all-null dict."""
    rows = _rows([_silent_features(), _audible_features()], fine_bpms=(100.0, 100.0, 100.0, 140.0, 140.0, 180.0), span=180.0)
    # make the fine windows overlap BOTH coarse windows' ranges: 6 fine windows over 360 s
    for i, row in enumerate(r for r in rows if r["tier"] == "fine"):
        row["start_sec"], row["end_sec"] = i * 60.0, (i + 1) * 60.0
    out = compute_window_projection(rows)
    silent = out[len(rows) - 2]
    assert silent == {"energy": SILENT_ENERGY, "mood_scores": None}


def test_the_writer_never_emits_an_all_null_mood_dict() -> None:
    rows = _rows([_silent_features(), _audible_features(), None, {}])
    for entry in compute_window_projection(rows):
        scores = entry["mood_scores"]
        assert scores is None or any(v is not None for v in scores.values())


def test_only_silence_yields_the_energy_zero_null_mood_pair() -> None:
    """The pair ``AnalysisWindow.is_silent`` reads: every writer branch other than silence misses it."""
    cases = {
        "fine": {"tier": "fine", "features": None},
        "coarse_no_features": {"tier": "coarse", "features": None},
        "coarse_empty_features": {"tier": "coarse", "features": {}},
        "coarse_audible": {"tier": "coarse", "features": _audible_features()},
        "coarse_audible_without_moods": {"tier": "coarse", "features": {"genre": {"predictions": [{"label": "g", "confidence": 0.5}]}}},
        "coarse_partial_failed_sweep_shape": {
            "tier": "coarse",
            "features": {"mood_happy": {}, "genre": {"predictions": [{"label": "g", "confidence": 0.5}]}},
        },
    }
    for name, case in cases.items():
        row = {
            "tier": case["tier"],
            "window_index": 0,
            "start_sec": 0.0,
            "end_sec": 180.0,
            "bpm": None,
            "musical_key": None,
            "features": case["features"],
        }
        (entry,) = compute_window_projection([row])
        window = AnalysisWindow(file_id=uuid.uuid4(), energy=entry["energy"], mood_scores=entry["mood_scores"], **row)
        assert window.is_silent is False, name
    silent_row = {
        "tier": "coarse",
        "window_index": 0,
        "start_sec": 0.0,
        "end_sec": 180.0,
        "bpm": None,
        "musical_key": None,
        "features": _silent_features(),
    }
    (entry,) = compute_window_projection([silent_row])
    assert AnalysisWindow(file_id=uuid.uuid4(), energy=entry["energy"], mood_scores=entry["mood_scores"], **silent_row).is_silent is True


# --- readers -----------------------------------------------------------------------------------------------------------


def _projected_set() -> list[AnalysisWindow]:
    """audible, SILENT, audible -- 540 s -- projected by the real writer and loaded as rows."""
    rows = _rows([_audible_features(), _silent_features(), _audible_features()])
    annotate_window_rows(rows)
    return _windows(rows)


def test_the_energy_lane_breaks_at_silence_and_draws_a_silence_band_of_the_windows_own_span() -> None:
    windows = _projected_set()
    coarse = [w for w in windows if w.tier == "coarse"]
    area = energy_area(coarse, 540.0, 540.0, 100.0)
    assert len(area) == 2  # broken at the silent window, never a dip through it
    assert all("single_x" in segment for segment in area)
    (band,) = silence_bands(coarse, 540.0, 540.0)
    assert (band["x"], band["width"], band["start_sec"], band["end_sec"]) == (180.0, 180.0, 180.0, 360.0)
    assert energy_peak([coarse[1]], 540.0, 540.0, 100.0) is None  # silence is never "the peak"


def test_the_mood_river_has_a_hole_and_the_same_band_where_the_window_is_silent() -> None:
    coarse = [w for w in _projected_set() if w.tier == "coarse"]
    assert mood_stack(coarse[1]) is None
    river = mood_river(coarse, 540.0, 540.0, 100.0)
    assert all(len(series["polygons"]) in (0, 2) for series in river)  # type: ignore[arg-type]
    assert silence_bands(coarse, 540.0, 540.0)[0]["label"].startswith("Silence")


def test_a_gap_is_not_silence_and_quiet_music_is_not_silence() -> None:
    quiet = AnalysisWindow(
        file_id=uuid.uuid4(), tier="coarse", window_index=0, start_sec=0.0, end_sec=180.0, energy=0.0, mood_scores=dict.fromkeys(MOOD_ORDER, 0.2)
    )
    gap = AnalysisWindow(file_id=uuid.uuid4(), tier="coarse", window_index=1, start_sec=180.0, end_sec=360.0, energy=None, mood_scores=None)
    assert silence_bands([quiet, gap], 360.0, 360.0) == []
    assert [w["silent"] for w in inspection_windows([quiet, gap])] == [False, False]


def test_the_inspection_payload_and_rendered_lanes_name_the_silent_window() -> None:
    windows = _projected_set()
    payload = inspection_windows(windows)
    coarse_payload = [w for w in payload if w["tier"] == "coarse"]
    assert [w["silent"] for w in coarse_payload] == [False, True, False]
    context = build_analysis_timeline_context(windows)
    assert len(context["silence_bands"]) == 1


def test_the_rendered_partial_draws_the_band_in_both_lanes_and_the_readout_script_says_silence() -> None:
    from pathlib import Path

    from jinja2 import Environment, FileSystemLoader

    templates = Path(__file__).resolve().parents[3] / "src" / "phaze" / "templates"
    env = Environment(loader=FileSystemLoader(str(templates)), autoescape=True)
    env.globals["url_for"] = lambda *_args, **_kwargs: "/"
    context = build_analysis_timeline_context(_projected_set())
    try:
        html = env.get_template("proposals/partials/analysis_timeline.html").render(**context)
    except Exception as exc:  # pragma: no cover - template needs app globals; rendering is covered by the browser suite
        pytest.skip(f"partial needs application globals: {exc}")
    assert html.count("data-silence-band") == 2  # one per lane
    assert 'data-silence-start="180.0"' in html
    script = (templates.parent / "static" / "js" / "analysis_timeline.js").read_text()
    assert 'coarse.silent) return "silence"' in script


def test_the_poster_arc_glyph_and_tracklist_mean_carry_the_silence_value_deliberately() -> None:
    windows = _projected_set()
    profile = build_profile(windows)
    assert min(profile.arc) < 0.01  # the resampled arc dips to the silent stretch's deliberate 0.0 and back up
    glyph_energies = [cell["energy"] for cell in profile.glyph]
    assert glyph_energies[1] == SILENT_ENERGY
    coarse = [w for w in windows if w.tier == "coarse"]
    assert _mean_energy(coarse[1:2]) == 0.0
    assert profile.mean_vector is not None  # silence adds no mood vote: the mean is of the audible windows


def test_the_similarity_arc_term_is_finite_and_reflects_a_set_that_contains_silence() -> None:
    with_silence = build_profile(_projected_set())
    rows = _rows([_audible_features(), _audible_features(), _audible_features()])
    annotate_window_rows(rows)
    without = build_profile(_windows(rows))
    assert arc_distance(with_silence.arc, with_silence.arc) == 0.0
    distance = arc_distance(with_silence.arc, without.arc)
    assert 0.0 < distance < float("inf")
