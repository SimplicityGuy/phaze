"""One window, one tempo octave: a window whose two tracker calls read an exact octave apart is reconciled (phaze-fe20e).

``RhythmExtractor2013`` picks its metrical level per call. The fine pass calls it twice per window -- the window's own
samples give the bpm, the buffer pre-rolled by ``BEAT_PREROLL_SEC`` gives the ticks -- and the two can land an exact octave
apart. Such a window is re-measured with a tracker confined to a narrow band around the reading that is kept, so its bpm
and ticks agree. Nothing else is corrected (operator decision cited on phaze-fe20e, 2026-12-11: "Fix exact errors only, no
fold"): a window whose calls agree is kept at whatever octave it reads, and every window outside the file's octave class
is logged as a labelled octave inconsistency. Which octave a listener hears is phaze-rozgt.

Acceptance criteria and the tests that discharge them (the real-audio criteria are discharged on the bead, by label):

* a half/double-time window is not silently drawn at another density: corrected where the tracker contradicts itself,
  otherwise left as a recorded, labelled inconsistency
  -> ``test_a_window_split_across_its_two_calls_is_reconciled_on_real_essentia`` (real tracker, generated audio) with
  its control ``test_the_split_fixture_really_splits_without_the_fix``; and
  ``test_a_window_read_at_half_time_in_both_calls_is_kept_and_labelled_on_real_essentia``,
  ``test_a_window_whose_calls_agree_at_another_octave_is_kept_and_labelled``,
  ``test_no_window_is_folded_toward_its_neighbours``;
* a window's bpm and its ticks never disagree by an octave
  -> ``test_a_split_window_is_retracked_in_a_narrow_band_around_the_kept_reading`` and the real-essentia test above;
* only an EXACT octave is an error: a real tempo change and a 3:2 split are kept
  -> ``test_a_window_off_the_class_by_a_non_octave_ratio_is_kept_and_logged``, ``test_a_three_to_two_split_is_not_an_octave``,
  the ``exact_octave_offset`` tests, and on real essentia the pinned
  ``test_a_tempo_drop_of_more_than_2x_at_a_seam_records_no_fake_gaps`` (150 -> 70 BPM, test_beat_grid_real_essentia.py);
* a correction never loses data -> ``test_a_window_that_cannot_be_retracked_keeps_its_measurement_and_is_logged`` and
  ``test_a_retrack_under_the_beat_confidence_gate_never_trades_measured_beats_for_a_gap``;
* a low-confidence window (whose ticks phaze-0xijg keeps for its window selection) is reconciled like any other
  -> ``test_a_low_confidence_split_window_is_retracked_and_left_to_the_grids_window_selection``.
"""

from __future__ import annotations

from itertools import pairwise
import math
from statistics import median
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock
import wave

import numpy as np
import pytest

from phaze.services import analysis as analysis_mod
from phaze.services.analysis import _analyze_fine_windows, _beat_grid_payload
from phaze.services.analysis_windows import FineWindow, aggregate_bpm
from phaze.services.beat_grid import (
    BEAT_PREROLL_SEC,
    MIN_BEAT_CONFIDENCE,
    exact_octave_offset,
    octave_offset,
    octave_reference,
    retrack_band,
    tempo_resolution_octaves,
    tick_tempo,
    within_band,
)


if TYPE_CHECKING:
    from pathlib import Path


# Pure helpers


@pytest.mark.parametrize(
    ("tempo", "reference", "expected"),
    [
        (166.0, 166.0, 0),
        (83.0, 166.0, -1),
        (332.0, 166.0, 1),
        (118.0, 166.0, 0),
        (117.0, 166.0, -1),
        (234.0, 166.0, 0),
        (41.5, 166.0, -2),
        (100.0, 130.0, 0),
    ],
)
def test_octave_offset_counts_whole_octaves_with_the_class_boundary_at_sqrt2(tempo: float, reference: float, expected: int) -> None:
    assert octave_offset(tempo, reference) == expected


def test_tempo_resolution_is_half_a_tracker_frame_step() -> None:
    # The tempos the real samples read again and again are whole numbers of 512-sample frames at 44.1 kHz.
    assert [round(60 * 44100 / (512 * n), 1) for n in range(28, 33)] == [184.6, 178.2, 172.3, 166.7, 161.5]
    assert tempo_resolution_octaves(60 * 44100 / (512 * 30)) == pytest.approx(math.log2(30.5 / 29.5) / 2)
    assert tempo_resolution_octaves(180.0) > tempo_resolution_octaves(90.0)  # a frame is a larger step at a faster tempo


def _bound(tempo: float, reference: float) -> float:
    return tempo_resolution_octaves(tempo) + tempo_resolution_octaves(reference)


@pytest.mark.parametrize(
    ("tempo", "reference", "expected"),
    [
        (83.0, 166.0, -1),
        (332.0, 166.0, 1),
        (178.2, 90.3, 1),  # A-short-4's intro against its next window: 0.0195 octaves off 2:1, inside 0.0376
        (178.2, 92.0, 0),  # the same intro against the file's median: 0.0463 off, outside 0.0378
        (70.0, 150.0, 0),  # the pinned real 150 -> 70 change: 0.0995 off, outside 0.0307
        (161.5, 106.9, 0),  # 3:2 is not an octave
        (166.0, 166.0, 0),  # same class: no octave at all
    ],
)
def test_exact_octave_offset_is_an_octave_only_within_the_trackers_frame_resolution(tempo: float, reference: float, expected: int) -> None:
    assert exact_octave_offset(tempo, reference) == expected


def test_exact_octave_offset_boundary_is_the_two_tempos_frame_rounding() -> None:
    inside, outside = 100.0 * 2 ** (1 + 0.9 * _bound(200.0, 100.0)), 100.0 * 2 ** (1 + 1.1 * _bound(200.0, 100.0))
    assert math.log2(inside / 100.0) - 1 < _bound(inside, 100.0)  # the bound is the tempo's own, so check each side
    assert math.log2(outside / 100.0) - 1 > _bound(outside, 100.0)
    assert exact_octave_offset(inside, 100.0) == 1
    assert exact_octave_offset(outside, 100.0) == 0


def test_retrack_band_excludes_the_four_three_and_three_two_neighbours() -> None:
    low, high = retrack_band(80.75)  # B-opus: a 161.5 window aimed at 80.75
    assert (low, high) == (70, 93)
    assert not low <= 160 * 2 / 3 <= high  # the 107 triplet level the class-wide band let the tracker pick
    assert not low <= 80.75 * 3 / 4 <= high
    assert retrack_band(120.0) == (104, 138)


def test_every_band_the_fine_pass_can_aim_excludes_the_two_three_three_four_four_three_and_three_two_levels() -> None:
    """Rule B' (d), checked for the widened bands too. The fine pass aims at the FASTER of two readings an exact octave apart,
    both within the native tracker's 40-208 BPM, so every aim lies between about 80 and 216 BPM; the sweep covers 45.5-239.9.
    Outside it the tracker's legal limits (40 and 250) clamp the band onto one of those levels, which no aim reaches."""
    for tenths in range(455, 2400):
        tempo = tenths / 10
        low, high = retrack_band(tempo)
        for ratio in (2 / 3, 3 / 4, 4 / 3, 3 / 2):
            assert not low <= tempo * ratio <= high, (tempo, ratio, low, high)
    assert retrack_band(30.0) == (40, 60)  # the clamp the sweep stops short of: 40 is 4:3 of 30, unreachable by any aim


def test_within_band_allows_the_trackers_frame_rounding_at_each_edge_and_nothing_more() -> None:
    band = retrack_band(161.5)
    assert within_band(161.5, band)
    assert within_band(band[1] * 1.001, band)
    assert not within_band(161.5 * 2 / 3, band)
    assert not within_band(161.5 * 4 / 3, band)
    assert not within_band(80.75, band)


def test_a_slow_retrack_band_is_widened_to_the_span_the_tracker_accepts() -> None:
    """Measured on A-long-4: aimed at 47-71 BPM the 4:3-excluding band was 17-19 BPM wide, and essentia refuses one
    narrower than 20 -- a refusal that, unguarded, failed the whole file's analysis."""
    assert retrack_band(60.0) == (51, 71)
    assert retrack_band(70.0) == (61, 81)
    for tenths in range(200, 4000):
        low, high = retrack_band(tenths / 10)
        assert 40 <= low <= 180, tenths
        assert 60 <= high <= 250, tenths
        assert high - low >= 20, tenths


@pytest.mark.integration
def test_every_retrack_band_is_a_configuration_the_real_tracker_accepts() -> None:
    import essentia.standard as es

    for tempo in range(20, 401):
        low, high = retrack_band(float(tempo))
        es.RhythmExtractor2013(method="multifeature", minTempo=low, maxTempo=high)  # raises on a refused configuration


def test_retrack_band_is_clamped_to_the_trackers_legal_parameters() -> None:
    # essentia: minTempo in [40, 180], maxTempo in [60, 250]
    assert retrack_band(30.0) == (40, 60)
    assert retrack_band(300.0) == (180, 250)


def test_octave_reference_is_the_folded_mode_not_a_tempo_between_the_modes() -> None:
    # The plain median of two 166 and two 83 windows is 124.5, a tempo no window has.
    assert median([165.9, 83.0, 166.0, 83.0]) == pytest.approx(124.45)
    assert octave_reference([165.9, 83.0, 166.0, 83.0]) == pytest.approx(166.0)


def test_octave_reference_keeps_the_majority_octave() -> None:
    assert octave_reference([80.1, 80.0, 161.0, 79.9, 160.5]) == pytest.approx(80.1)
    assert octave_reference([]) is None


def test_tick_tempo_is_sixty_over_the_median_interval() -> None:
    assert tick_tempo([0.0, 0.5, 1.0, 1.5]) == pytest.approx(120.0)
    assert tick_tempo([3.0]) is None


# The fine pass, with a scripted tracker


def _scripted_fine_pass(
    monkeypatch: pytest.MonkeyPatch,
    unconfined: dict[int, tuple[float, float]],
    *,
    decode_drops: frozenset[int] = frozenset(),
    confined_confidence: float = 3.0,
    refuse_confined: bool = False,
    confined_lands_at: float | None = None,
    unconfined_confidence: dict[int, float] | None = None,
) -> tuple[list[FineWindow], list[dict[str, Any]], list[list[tuple[int, float, float]]]]:
    """30 s windows, one per key. ``unconfined[i] = (bpm, tick interval)`` is what the default tracker says about window ``i``.

    The buffer's last sample carries the window index, so the scripted tracker knows which window it is looking at. A
    confined tracker answers at the centre of its band, which is what the real one does when told the tempo to find.
    ``decode_drops`` are windows the SECOND decode (the re-track) delivers no audio for; ``refuse_confined`` makes building
    a confined tracker raise, as essentia does for a configuration it refuses; ``confined_lands_at`` makes a confined tracker
    answer at that tempo instead of its band's centre. ``unconfined_confidence[i]`` is the default tracker's confidence on
    window ``i`` (both calls), 3.0 when absent.
    """
    rate = analysis_mod._FINE_SAMPLE_RATE
    constructed: list[dict[str, Any]] = []
    decodes: list[list[tuple[int, float, float]]] = []

    def decode(_path: str, _rate: int, spans: list[tuple[int, float, float]], on_skip: Any, **_kwargs: object) -> dict[int, np.ndarray]:
        decodes.append(list(spans))
        out = {}
        for idx, start, end in spans:
            if len(decodes) > 1 and idx in decode_drops:
                on_skip(idx, start, end, False)
                continue
            buf = np.full(round((end - start) * rate), 0.1, dtype=np.float32)
            buf[0] = idx  # the window's identity, for the scripted tracker
            buf[-1] = idx
            out[idx] = buf
        return out

    def extractor(**kwargs: Any) -> Any:
        constructed.append(kwargs)
        if refuse_confined and "minTempo" in kwargs:
            raise RuntimeError("Error while configuring RhythmExtractor2013")
        centre = (confined_lands_at or math.sqrt(kwargs["minTempo"] * kwargs["maxTempo"])) if "minTempo" in kwargs else None

        def rhythm(buf: np.ndarray) -> tuple[float, np.ndarray, float, None, None]:
            bpm, interval = (centre, 60.0 / centre) if centre else unconfined[int(buf[-1])]
            return (
                bpm,
                np.arange(0.0, 30.0, interval, dtype=np.float32),
                confined_confidence if centre else (unconfined_confidence or {}).get(int(buf[-1]), 3.0),
                None,
                None,
            )

        return rhythm

    monkeypatch.setattr(analysis_mod, "_decode_windows", decode)
    monkeypatch.setattr(analysis_mod.es, "RhythmExtractor2013", extractor)
    monkeypatch.setattr(analysis_mod.es, "KeyExtractor", lambda **_kw: MagicMock(return_value=("A", "minor", 0.9)))
    windows, _total = analysis_mod._analyze_fine_windows("unused.wav", 30.0 * len(unconfined), 30, 15)
    return windows, constructed, decodes


def _octave_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "octave" in r.getMessage()]


def test_a_file_in_one_octave_constructs_no_second_tracker_and_decodes_nothing_more(monkeypatch: pytest.MonkeyPatch) -> None:
    windows, constructed, decodes = _scripted_fine_pass(monkeypatch, {0: (120.0, 0.5), 1: (121.0, 0.5), 2: (119.0, 0.5)})
    assert [w.bpm for w in windows] == [120.0, 121.0, 119.0]
    assert constructed == [{"method": "multifeature"}]
    assert len(decodes) == 1


def test_a_split_window_is_retracked_in_a_narrow_band_around_the_kept_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    """Window 1's bpm reads 120 and its ticks (the pre-rolled call) 240: the same audio, an exact octave apart."""
    windows, constructed, decodes = _scripted_fine_pass(monkeypatch, {0: (120.0, 0.5), 1: (120.0, 0.25), 2: (120.0, 0.5)})
    kept = analysis_mod._winning_tempo(120.0, 240.0)
    low, high = retrack_band(kept)
    assert constructed[1] == {"method": "multifeature", "minTempo": low, "maxTempo": high}
    # Only the split window is decoded again, pre-rolled, and gated at its own end (it is not the file's last).
    assert decodes[1] == [(1, 30.0 - BEAT_PREROLL_SEC, 60.0)]
    assert windows[1].bpm is not None
    assert octave_offset(windows[1].bpm, kept) == 0
    assert octave_offset(tick_tempo(windows[1].beats) or 0.0, windows[1].bpm) == 0
    assert windows[1].musical_key == "A minor"
    assert [w.bpm for w in (windows[0], windows[2])] == [120.0, 120.0]


def test_a_retracked_windows_lead_ticks_come_from_the_confined_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """``lead_beats`` is joined to ``beats``, so both must come from one tracker run (phaze-dxk8k on top of phaze-fe20e).

    Window 1's first run ticks at 0.5 s and its bpm reads an octave faster, so it is re-tracked at 0.25 s.
    """
    windows, constructed, _decodes = _scripted_fine_pass(monkeypatch, {0: (240.0, 0.25), 1: (240.0, 0.5), 2: (240.0, 0.25)})
    retracked = windows[1]
    confined = 60.0 / math.sqrt(constructed[1]["minTempo"] * constructed[1]["maxTempo"])  # the scripted tracker answers at the band centre
    assert confined < 0.3
    assert np.diff(retracked.beats) == pytest.approx(confined, abs=0.005)
    assert len(retracked.lead_beats) >= 5  # the first run's 0.5 s ticks would put at most three in the zone
    assert np.diff(retracked.lead_beats) == pytest.approx(confined, abs=0.005)
    assert retracked.lead_beats[-1] < retracked.beats[0]


def test_the_kept_reading_uses_nothing_but_the_window_itself() -> None:
    """The faster reading wins (operator decision 2026-12-11, cited on phaze-fe20e), and the choice is a function of the window's two
    readings alone: not the file's majority."""
    assert analysis_mod._winning_tempo(80.5, 161.5) == analysis_mod._winning_tempo(161.5, 80.5) == 161.5


def test_the_files_last_window_is_retracked_from_an_ungated_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    _windows, _constructed, decodes = _scripted_fine_pass(monkeypatch, {0: (120.0, 0.5), 1: (120.0, 0.5), 2: (120.0, 0.25)})
    assert decodes[1] == [(2, 60.0 - BEAT_PREROLL_SEC, 90.0)]


def test_a_window_whose_calls_agree_at_another_octave_is_kept_and_labelled(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """60 BPM in both calls of a 120 BPM file: nothing in the window contradicts itself, so nothing is folded."""
    with caplog.at_level("WARNING", logger=analysis_mod.log.name):
        windows, constructed, decodes = _scripted_fine_pass(monkeypatch, {0: (120.0, 0.5), 1: (60.0, 1.0), 2: (120.0, 0.5)})
    assert windows[1].bpm == 60.0
    assert tick_tempo(windows[1].beats) == pytest.approx(60.0)
    assert len(constructed) == 1
    assert len(decodes) == 1
    assert _octave_lines(caplog) == [
        "octave inconsistency: fine window 1 [30.0, 60.0) of unused.wav reads bpm 60.0, ticks 60.0 BPM, outside the file's "
        "120.0 BPM octave class: kept as measured",
    ]


def test_no_window_is_folded_toward_its_neighbours(monkeypatch: pytest.MonkeyPatch) -> None:
    """Window 3 reads 56 in both calls, exactly half its neighbour at 112: still kept, since the window agrees with itself."""
    windows, constructed, _decodes = _scripted_fine_pass(
        monkeypatch, {0: (128.0, 60 / 128), 1: (128.0, 60 / 128), 2: (128.0, 60 / 128), 3: (56.0, 60 / 56), 4: (112.0, 60 / 112)}
    )
    assert windows[3].bpm == 56.0
    assert len(constructed) == 1


def test_a_window_that_cannot_be_retracked_keeps_its_measurement_and_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING", logger=analysis_mod.log.name):
        windows, _constructed, _decodes = _scripted_fine_pass(
            monkeypatch, {0: (120.0, 0.5), 1: (120.0, 0.25), 2: (120.0, 0.5)}, decode_drops=frozenset({1})
        )
    assert windows[1].bpm == 120.0
    assert tick_tempo(windows[1].beats) == pytest.approx(240.0)
    assert _octave_lines(caplog) == [
        "fine window 1 [30.0, 60.0) of unused.wav: its two tracker calls stay an octave apart, it could not be re-tracked",
        "octave inconsistency: fine window 1 [30.0, 60.0) of unused.wav reads bpm 120.0, ticks 240.0 BPM, outside the file's "
        "120.0 BPM octave class: kept as measured",
    ]


def test_a_retrack_under_the_beat_confidence_gate_never_trades_measured_beats_for_a_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Measured on A-long-3: a re-tracked window fell under the gate and lost every tick, turning a grid into a 30 s recorded
    gap. The first measurement is kept (and labelled) instead."""
    windows, constructed, _decodes = _scripted_fine_pass(
        monkeypatch, {0: (120.0, 0.5), 1: (120.0, 0.25), 2: (120.0, 0.5)}, confined_confidence=MIN_BEAT_CONFIDENCE / 2
    )
    assert len(constructed) == 2  # it was re-tracked
    assert windows[1].bpm == 120.0
    assert tick_tempo(windows[1].beats) == pytest.approx(240.0)
    assert not any(end - start > 10.0 for start, end in _beat_grid_payload(windows)["gaps"])


@pytest.mark.parametrize("confined_confidence", [3.0, MIN_BEAT_CONFIDENCE / 2])
def test_a_low_confidence_split_window_is_retracked_and_left_to_the_grids_window_selection(
    monkeypatch: pytest.MonkeyPatch, confined_confidence: float
) -> None:
    """Since phaze-0xijg a window keeps its ticks whatever their confidence, and ``select_window_beats`` decides whether they
    enter the grid; its bpm is stored either way. So a low-confidence window whose two calls are an exact octave apart is
    the same tracker error as a confident one, and is re-tracked. Its first measurement was no anchor, so the re-track
    replaces it even when it is no anchor either, and the re-track's own confidence is what the selection sees."""
    windows, constructed, _decodes = _scripted_fine_pass(
        monkeypatch,
        {0: (120.0, 0.5), 1: (120.0, 0.25), 2: (120.0, 0.5)},
        unconfined_confidence={1: MIN_BEAT_CONFIDENCE / 2},
        confined_confidence=confined_confidence,
    )
    assert len(constructed) == 2  # it was re-tracked
    assert windows[1].bpm is not None
    assert octave_offset(windows[1].bpm, analysis_mod._winning_tempo(120.0, 240.0)) == 0
    assert exact_octave_offset(windows[1].bpm, tick_tempo(windows[1].beats) or 0.0) == 0
    assert windows[1].beat_confidence == confined_confidence


def test_windows_aimed_alike_share_one_confined_tracker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two split windows with the same kept reading get the same band, so one confined tracker serves both: the essentia
    configuration cost is paid once per band, not once per window."""
    windows, constructed, _decodes = _scripted_fine_pass(
        monkeypatch, {0: (120.0, 0.5), 1: (120.0, 0.25), 2: (120.0, 0.5), 3: (120.0, 0.25), 4: (120.0, 0.5)}
    )
    confined = [kw for kw in constructed if "minTempo" in kw]
    assert confined == [{"method": "multifeature", "minTempo": retrack_band(240.0)[0], "maxTempo": retrack_band(240.0)[1]}]
    for idx in (1, 3):
        assert windows[idx].bpm is not None
        assert exact_octave_offset(windows[idx].bpm, tick_tempo(windows[idx].beats) or 0.0) == 0


def test_a_tracker_the_build_refuses_costs_the_window_its_correction_never_the_file(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING", logger=analysis_mod.log.name):
        windows, _constructed, _decodes = _scripted_fine_pass(monkeypatch, {0: (120.0, 0.5), 1: (120.0, 0.25), 2: (120.0, 0.5)}, refuse_confined=True)
    assert [w.window_index for w in windows] == [0, 1, 2]
    assert tick_tempo(windows[1].beats) == pytest.approx(240.0)
    assert (
        _octave_lines(caplog)[0] == "fine window 1 [30.0, 60.0) of unused.wav: its two tracker calls stay an octave apart, it could not be re-tracked"
    )


def test_a_retrack_that_lands_outside_its_band_is_not_trusted_and_the_window_is_kept_and_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Rule B' (d)'s backstop: a band excludes the other levels, so a reading outside it is a tracker that went elsewhere."""
    with caplog.at_level("WARNING", logger=analysis_mod.log.name):
        windows, _constructed, _decodes = _scripted_fine_pass(
            monkeypatch, {0: (90.0, 2 / 3), 1: (90.0, 1 / 3), 2: (90.0, 2 / 3)}, confined_lands_at=120.0
        )  # window 1 reads 90 against ticks at 180, and its re-track aimed at 180 lands on the 2:3 level
    assert windows[1].bpm == pytest.approx(90.0)
    assert tick_tempo(windows[1].beats) == pytest.approx(180.0)
    assert [r.getMessage() for r in caplog.records] == [
        "fine window 1 [30.0, 60.0) of unused.wav: the re-track aimed at 180.0 BPM read bpm 120.0, ticks 120.0 BPM, outside its"
        " (156, 207) band; kept as first measured",
        "octave inconsistency: fine window 1 [30.0, 60.0) of unused.wav reads bpm 90.0, ticks 180.0 BPM, outside the file's"
        " 90.0 BPM octave class: kept as measured",
    ]


def test_a_window_off_the_class_by_a_non_octave_ratio_is_kept_and_logged(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """70 BPM in a 120 BPM file is 0.22 octaves off an exact 2:1: music at another tempo."""
    with caplog.at_level("WARNING", logger=analysis_mod.log.name):
        windows, constructed, decodes = _scripted_fine_pass(monkeypatch, {0: (120.0, 0.5), 1: (70.0, 60.0 / 70.0), 2: (120.0, 0.5)})
    assert windows[1].bpm == 70.0
    assert len(constructed) == 1
    assert len(decodes) == 1
    assert [line.split(" reads ")[0] for line in _octave_lines(caplog)] == ["octave inconsistency: fine window 1 [30.0, 60.0) of unused.wav"]


def test_a_three_to_two_split_is_not_an_octave(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Window 1's ticks read 180 against its 120 bpm: a triplet level, not an octave error, so it is logged and kept."""
    with caplog.at_level("WARNING", logger=analysis_mod.log.name):
        windows, constructed, _decodes = _scripted_fine_pass(monkeypatch, {0: (120.0, 0.5), 1: (120.0, 1 / 3), 2: (120.0, 0.5)})
    assert tick_tempo(windows[1].beats) == pytest.approx(180.0, rel=0.01)
    assert len(constructed) == 1
    assert [line.split(" reads ")[0] for line in _octave_lines(caplog)] == ["octave inconsistency: fine window 1 [30.0, 60.0) of unused.wav"]


def test_a_file_with_no_tempo_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    rate = analysis_mod._FINE_SAMPLE_RATE
    monkeypatch.setattr(
        analysis_mod,
        "_decode_windows",
        lambda _p, _r, spans, _s, **_k: {idx: np.zeros(round((end - start) * rate), dtype=np.float32) for idx, start, end in spans},
    )
    built = MagicMock()
    monkeypatch.setattr(analysis_mod.es, "RhythmExtractor2013", built)
    monkeypatch.setattr(analysis_mod.es, "KeyExtractor", MagicMock())
    windows, _total = analysis_mod._analyze_fine_windows("unused.wav", 90.0, 30, 15)
    assert [w.bpm for w in windows] == [None, None, None]  # digital silence: no tempo anywhere
    assert built.call_count == 1


# REAL RhythmExtractor2013 on generated audio (ADR-0012 (verification fidelity) rule 3: a claim about the tracker is discharged by the tracker)
#
# A click track at 166 BPM: a hi-hat on every beat and a kick on every beat. In the last 30 s window the hi-hat is quieter
# and every second kick is weaker (``_STYLES``). Measured (essentia 2.1-beta6-dev, macOS arm64), for the last window:
# - weak kick 0.0 (half-time): both calls read 83 -- the window agrees with itself;
# - weak kick 0.54: its own 30 s read 83, the buffer pre-rolled into the full-time window before it reads 166.7 -- a
#   split, the B-opus pattern in miniature (the split held for weak kicks 0.53-0.55 and flipped to 166 / 166 at 0.57).

_RATE = 44100
_SECONDS = 125  # four full 30 s fine windows and a 5 s remainder the fine pass drops
_BPM = 166.0
_LAST = 3
_FULL = (0.35, 1.0)  # (hi-hat amplitude, every second kick's amplitude)


def _burst(freq: float, seconds: float, amp: float) -> np.ndarray:
    t = np.arange(int(seconds * _RATE)) / _RATE
    return (amp * np.sin(2.0 * math.pi * freq * t) * np.exp(-t * 80.0)).astype(np.float32)


def _render(path: Path, last: tuple[float, float]) -> Path:
    signal = np.zeros(_SECONDS * _RATE, dtype=np.float32)
    kick = _burst(60.0, 0.12, 1.0)
    beat, elapsed = 0, 0.0
    while elapsed < _SECONDS - 0.2:
        hat_amp, weak = last if int(elapsed // 30) == _LAST else _FULL
        at = int(elapsed * _RATE)
        for sound in (_burst(5000.0, 0.02, hat_amp), kick if beat % 2 == 0 else kick * weak):
            signal[at : at + len(sound)] += sound[: len(signal) - at]
        beat += 1
        elapsed += 60.0 / _BPM
    signal += np.random.default_rng(0).normal(0.0, 0.003, len(signal)).astype(np.float32)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(_RATE)
        handle.writeframes((np.clip(signal, -1.0, 1.0) * 32767).astype("<i2").tobytes())
    return path


@pytest.fixture(scope="module")
def split_track(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _render(tmp_path_factory.mktemp("beat_grid_octaves") / "split.wav", (0.12, 0.54))


@pytest.fixture(scope="module")
def half_time_track(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _render(tmp_path_factory.mktemp("beat_grid_octaves") / "half_time.wav", (0.12, 0.0))


def _span_tempo(beats: list[float]) -> float:
    return 60.0 * (len(beats) - 1) / (beats[-1] - beats[0])


@pytest.mark.integration
def test_the_split_fixture_really_splits_without_the_fix(split_track: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The control: the last window's two calls really read an exact octave apart, so the test below has teeth."""
    monkeypatch.setattr(analysis_mod, "_retrack_off_octave_windows", lambda _path, windows, *_args: windows)
    windows, total = _analyze_fine_windows(str(split_track), float(_SECONDS), 30, 15)
    assert total == len(windows) == 4
    last = windows[_LAST]
    assert last.bpm == pytest.approx(_BPM / 2, abs=2.0)
    assert tick_tempo(last.beats) == pytest.approx(_BPM, rel=0.02)
    assert exact_octave_offset(tick_tempo(last.beats) or 0.0, last.bpm) == 1


@pytest.mark.integration
def test_a_window_split_across_its_two_calls_is_reconciled_on_real_essentia(split_track: Path) -> None:
    windows, total = _analyze_fine_windows(str(split_track), float(_SECONDS), 30, 15)
    assert total == len(windows) == 4
    for window in windows:
        assert window.bpm is not None
        assert octave_offset(tick_tempo(window.beats) or 0.0, window.bpm) == 0, window
    kept = analysis_mod._winning_tempo(_BPM / 2, _BPM)
    last = windows[_LAST]
    assert last.bpm is not None
    assert last.bpm == pytest.approx(kept, rel=0.03)
    payload = _beat_grid_payload(windows)
    assert payload["gaps"] == []
    if kept > _BPM * 0.75:  # kept at full time: one grid density for the whole file, every interval one beat
        assert _span_tempo(payload["beats"]) == pytest.approx(_BPM, rel=0.03)
        retracked = [b for b in payload["beats"] if 90.5 <= b < 119.5]
        assert all(0.6 * 60.0 / _BPM <= b - a <= 1.4 * 60.0 / _BPM for a, b in pairwise(retracked))


@pytest.mark.integration
def test_a_window_read_at_half_time_in_both_calls_is_kept_and_labelled_on_real_essentia(
    half_time_track: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """No fold: the window agrees with itself at 83, so it stays at 83 -- recorded and labelled, not redrawn."""
    with caplog.at_level("WARNING", logger=analysis_mod.log.name):
        windows, _total = _analyze_fine_windows(str(half_time_track), float(_SECONDS), 30, 15)
    last = windows[_LAST]
    assert last.bpm == pytest.approx(_BPM / 2, abs=2.0)
    assert tick_tempo(last.beats) == pytest.approx(_BPM / 2, rel=0.02)
    assert aggregate_bpm(windows) == pytest.approx(_BPM, abs=2.0)
    assert [line.split(" reads ")[0] for line in _octave_lines(caplog)] == [f"octave inconsistency: fine window 3 [90.0, 120.0) of {half_time_track}"]
