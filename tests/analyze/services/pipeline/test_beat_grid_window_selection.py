"""The rule that picks which fine windows' ticks enter the beat grid (phaze-0xijg).

Pure Python on plain floats. What REAL ``RhythmExtractor2013`` output does under the rule is in
``test_beat_grid_low_confidence_real_essentia.py``; the real-audio measurement behind the constants is in
docs/design/0026-subwindow-mood-and-beat-grid.md section 8.
"""

from __future__ import annotations

import numpy as np
import pytest

from phaze.services.analysis import _FINE_SAMPLE_RATE, _audible_tick_share
from phaze.services.beat_grid import (
    AUDIBLE_FLOOR,
    AUDIBLE_RADIUS_SEC,
    COUNT_AGREEMENT,
    MIN_AUDIBLE_SHARE,
    MIN_BEAT_CONFIDENCE,
    TEMPO_AGREEMENT,
    WindowTicks,
    _tick_tempo,
    select_window_beats,
)


def _ticks(start: float, end: float, bpm: float, *, phase: float = 0.0) -> tuple[float, ...]:
    step = 60.0 / bpm
    out = []
    t = start + phase
    while t < end:
        out.append(round(t, 6))
        t += step
    return tuple(out)


def _window(index: int, bpm: float | None, confidence: float, *, audible: float = 1.0, beats: tuple[float, ...] | None = None) -> WindowTicks:
    start = 30.0 * index
    if beats is None:
        beats = _ticks(start, start + 30.0, bpm) if bpm else ()
    return WindowTicks(index, start, start + 30.0, beats, confidence, audible)


def test_a_confident_window_is_kept_as_it_is() -> None:
    windows = [_window(0, 143.9, 3.2)]
    assert select_window_beats(windows) == [windows[0].beats]


def test_a_low_confidence_window_at_its_neighbours_tempo_and_count_is_kept() -> None:
    # phaze-s7e0y, real audio: a window at confidence 0.38 ticking 71 beats at the 143.9 BPM of its confident neighbours.
    windows = [_window(0, 143.9, 3.1), _window(1, 142.8, 0.38), _window(2, 143.9, 2.9)]
    assert all(select_window_beats(windows))


def test_the_first_window_is_kept_by_its_one_neighbour() -> None:
    # The late-first-beat case: window 0 at 0.84 ticking the 92 BPM of window 1.
    windows = [_window(0, 92.5, 0.84), _window(1, 92.0, 2.5)]
    assert select_window_beats(windows)[0] == windows[0].beats


def test_a_run_of_low_confidence_windows_is_kept_from_either_end() -> None:
    windows = [_window(0, 120.0, 3.0), *(_window(i, 120.0, 0.3) for i in (1, 2, 3)), _window(4, 120.0, 3.0)]
    assert all(select_window_beats(windows))


def test_a_run_of_low_confidence_windows_is_kept_back_from_an_anchor_at_its_end() -> None:
    # The only anchor is the LAST window: each window is kept only once the one after it is.
    windows = [*(_window(i, 120.0, 0.3) for i in range(4)), _window(4, 120.0, 3.0)]
    assert all(select_window_beats(windows))


@pytest.mark.parametrize(
    ("erratic_bpm", "steady_bpm"),
    [
        (122.1, 80.0),  # an intro window against a steady 80 (phaze-s7e0y)
        (86.3, 130.0),  # an intro against a steady 130
        (161.0 * (1 - TEMPO_AGREEMENT) - 1.0, 161.0),  # an outro just past the tolerance
        (152.2, 79.8),  # measured (phaze-0xijg): an erratic outro 4.6 % off twice its neighbours' tempo
        (120.0, 80.0),  # 3:2 is not a tempo the neighbours' beats share
    ],
)
def test_a_low_confidence_window_at_another_tempo_is_dropped(erratic_bpm: float, steady_bpm: float) -> None:
    windows = [_window(0, erratic_bpm, 0.5), _window(1, steady_bpm, 3.0), _window(2, steady_bpm, 3.0)]
    selected = select_window_beats(windows)
    assert selected[0] == ()
    assert selected[1:] == [windows[1].beats, windows[2].beats]


@pytest.mark.parametrize("multiple", [0.5, 2.0])
def test_a_low_confidence_window_at_half_or_twice_its_neighbours_tempo_is_kept(multiple: float) -> None:
    # Measured (phaze-0xijg): a window at confidence 0.37 ticking 43 beats at 84.0 BPM between confident windows at
    # 169.3 and 173.0 -- every other beat, each on the beat. Half the tempo still ticks real beats.
    windows = [_window(0, 169.3, 1.6), _window(1, 169.3 * multiple, 0.37), _window(2, 169.3, 1.4)]
    assert all(select_window_beats(windows))


def test_tick_tempo_is_not_lowered_by_missing_beats() -> None:
    # Measured (phaze-0xijg): a low-confidence window with 79 of about 86 beats at 172 BPM, which the mean interval
    # read as 159.5 BPM. The grid fit numbers each tick across the hole.
    full = _ticks(1110.0, 1140.0, 172.0)
    holed = full[:20] + full[24:50] + full[53:]
    assert _tick_tempo(holed) == pytest.approx(172.0, abs=0.1)
    windows = [_window(36, 173.7, 3.2), _window(37, None, 0.75, beats=holed)]
    assert select_window_beats(windows)[1] == holed


def test_tick_tempo_needs_three_ticks_that_move_forward() -> None:
    assert _tick_tempo((10.0, 10.5)) is None
    assert _tick_tempo((10.0, 10.0, 10.0)) is None  # no interval to measure a tempo from


def test_a_window_with_too_few_ticks_for_a_tempo_never_agrees() -> None:
    windows = [_window(0, 120.0, 3.0), _window(1, None, 0.5, beats=(30.0, 30.5))]
    assert select_window_beats(windows)[1] == ()
    # and a too-short window cannot keep its neighbour either
    windows = [_window(0, None, 3.0, beats=(0.0, 0.5)), _window(1, 120.0, 0.5)]
    assert select_window_beats(windows) == [(0.0, 0.5), ()]


def test_dominant_ticks_leaves_a_window_too_short_to_judge_as_it_is() -> None:
    from phaze.services.beat_grid import _dominant_ticks

    assert _dominant_ticks((1.0, 1.5)) == (1.0, 1.5)


def test_tick_tempo_is_precise_on_hop_quantized_ticks() -> None:
    hop = 512 / 44100  # the tracker's 11.61 ms hop
    quantized = tuple(round(t / hop) * hop for t in _ticks(0.0, 30.0, 143.9))
    assert _tick_tempo(quantized) == pytest.approx(143.9, abs=0.2)
    assert _tick_tempo(quantized[:2]) is None


def test_a_window_kept_by_agreement_enters_without_a_stretch_where_the_tracker_wandered() -> None:
    # Measured (phaze-0xijg): a window at confidence 0.38 whose ticks ran at 0.70-0.86 of its dominant interval for about
    # 12 beats. The interior of that stretch stays out (a recorded gap); the ticks at its edges and the rest stay in.
    steady = _ticks(30.0, 60.0, 143.0)
    wander = tuple(round(steady[30] + 0.78 * (60.0 / 143.0) * k, 6) for k in range(1, 12))
    after = tuple(t + wander[-1] - steady[30] + 0.78 * 60.0 / 143.0 for t in steady[31:] if t + wander[-1] - steady[30] < 60.0)
    beats = (*steady[:31], *wander, *after)
    windows = [_window(0, 143.0, 3.0), _window(1, None, 0.38, beats=beats)]
    kept = select_window_beats(windows)[1]
    assert set(wander[:-1]).isdisjoint(kept)
    assert set(steady[:31]) <= set(kept)
    assert set(after) <= set(kept)


def test_an_anchor_enters_as_it_is_wandering_stretch_and_all() -> None:
    # Confident windows are not trimmed: their ticks enter exactly as they did before phaze-0xijg.
    beats = (*_ticks(0.0, 15.0, 120.0), *_ticks(15.0, 20.0, 160.0), *_ticks(20.0, 30.0, 120.0))
    assert select_window_beats([_window(0, None, 2.0, beats=beats)]) == [beats]


def test_a_low_confidence_window_with_a_hole_does_not_agree_on_count() -> None:
    # Right tempo, but ticks over only the first half of the window: the count is half what the tempo predicts.
    half = _ticks(30.0, 45.0, 120.0)
    windows = [_window(0, 120.0, 3.0), _window(1, None, 0.5, beats=half), _window(2, 120.0, 3.0)]
    assert select_window_beats(windows)[1] == ()
    assert len(half) < (1 - COUNT_AGREEMENT) * 60


def test_a_low_confidence_window_whose_ticks_fall_on_silence_is_dropped_whatever_its_tempo() -> None:
    # Measured (phaze-0xijg): a near-silent window after 4 s of 120 BPM clicks, its pre-rolled tick call carried on at
    # 119.2 BPM -- agreeing with both neighbours -- over audio audible at 0.00-0.02 of its ticks.
    windows = [_window(0, 120.0, 3.94), _window(1, 119.2, 0.26, audible=0.02), _window(2, 120.0, 3.94)]
    assert select_window_beats(windows)[1] == ()
    windows[1] = _window(1, 119.2, 0.26, audible=MIN_AUDIBLE_SHARE)
    assert select_window_beats(windows)[1] == windows[1].beats


def test_a_confident_window_is_an_anchor_whatever_its_audible_share() -> None:
    # The audibility check refuses only what agreement would otherwise rescue; it never removes an anchor.
    windows = [_window(0, 120.0, 3.0, audible=0.0)]
    assert select_window_beats(windows) == [windows[0].beats]


def test_a_file_with_no_confident_window_keeps_nothing_even_when_its_windows_agree() -> None:
    # Non-music: every window ticks something, often at one steady-looking tempo, none confidently.
    windows = [_window(i, 105.8, 0.6) for i in range(5)]
    assert select_window_beats(windows) == [()] * 5


def test_agreement_needs_an_adjacent_window_index() -> None:
    # Window 1 failed (absent): window 2 is not window 0's neighbour.
    windows = [_window(0, 120.0, 3.0), _window(2, 120.0, 0.4)]
    assert select_window_beats(windows) == [windows[0].beats, ()]


def test_a_window_with_no_ticks_stays_empty_and_cannot_anchor() -> None:
    windows = [_window(0, None, 4.6), _window(1, 120.0, 0.5)]
    assert select_window_beats(windows) == [(), ()]


def test_the_confidence_bar_is_inclusive() -> None:
    assert select_window_beats([_window(0, 120.0, MIN_BEAT_CONFIDENCE)])[0]


def _silence_with_bursts(origin: float, seconds: float, bursts: list[float], level: float) -> np.ndarray:
    audio = np.zeros(round(seconds * _FINE_SAMPLE_RATE), dtype=np.float32)
    for at in bursts:
        audio[round((at - origin) * _FINE_SAMPLE_RATE)] = level
    return audio


def test_audible_tick_share_counts_ticks_with_sound_within_the_radius() -> None:
    # Buffer starts at 26 s (a pre-rolled window at 30 s). Sound sits just inside the radius of 30.0 and 31.0, just
    # outside it for 32.0, and nowhere near 33.0.
    inside = AUDIBLE_RADIUS_SEC * 0.9
    audio = _silence_with_bursts(26.0, 8.0, [30.0 + inside, 31.0 - inside, 32.0 + AUDIBLE_RADIUS_SEC * 1.2], AUDIBLE_FLOOR * 2)
    assert _audible_tick_share(audio, 26.0, (30.0, 31.0, 32.0, 33.0)) == pytest.approx(0.5)


def test_audible_tick_share_needs_sound_above_the_floor() -> None:
    audio = _silence_with_bursts(0.0, 2.0, [1.0], AUDIBLE_FLOOR)
    assert _audible_tick_share(audio, 0.0, (1.0,)) == 0.0
    audio = _silence_with_bursts(0.0, 2.0, [1.0], AUDIBLE_FLOOR * 1.01)
    assert _audible_tick_share(audio, 0.0, (1.0,)) == 1.0


def test_audible_tick_share_clips_at_the_buffer_and_is_zero_with_no_ticks() -> None:
    # A tick owned from just before the window's start (the seam tolerance) on a window decoded with no pre-roll.
    audio = _silence_with_bursts(0.0, 1.0, [0.0], 0.5)
    assert _audible_tick_share(audio, 0.0, (-0.03,)) == 1.0
    assert _audible_tick_share(audio, 0.0, (5.0,)) == 0.0
    assert _audible_tick_share(audio, 0.0, ()) == 0.0
