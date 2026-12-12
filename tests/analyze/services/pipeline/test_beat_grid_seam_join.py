"""The join between two windows' beat ticks (phaze-dxk8k; docs/design/0026-subwindow-mood-and-beat-grid.md section 8).

Two parts. The pure part pins ``join_seam``'s arithmetic on the tick patterns measured on real music (the
tracker never ticks the last beat of its buffer, and the next window's ticks carry their own phase). The real
part feeds REAL ``RhythmExtractor2013`` ticks, through the real fine pass, on GENERATED drum audio -- kick, snare
and hi-hat with noise, not a click -- at a tempo where the old fixed ownership cut loses the seam beat; the
control runs the same audio with the join switched off.

CLAUDE.md rule 1 (docs/design/0012-verification-fidelity-and-operator-attribution.md): the acceptance criterion says "a real-music test". The operator accepted, on
2026-12-12 (bead phaze-dxk8k), generated audio in the committed test plus before/after measurements on the real
samples recorded by label in docs/design/0026-subwindow-mood-and-beat-grid.md section 8. No archive audio is in this repository.
"""

from __future__ import annotations

from itertools import pairwise
from typing import TYPE_CHECKING
import wave

import numpy as np
import pytest

from phaze.services.analysis import _analyze_fine_windows, _beat_grid_payload
from phaze.services.beat_grid import SEAM_ZONE_SEC, join_seam, stitch_beat_grid


if TYPE_CHECKING:
    from pathlib import Path


# -- the pure join --------------------------------------------------------------------------------------------------


def _train(first: float, last: float, interval: float) -> list[float]:
    count = round((last - first) / interval)
    return [round(first + i * interval, 4) for i in range(count + 1)]


def test_a_seam_beat_neither_window_owns_is_chosen_from_the_pre_roll() -> None:
    """The measured shape: the previous window's last tick is 0.47 s before the seam, and the next window ticks
    the seam beat just BELOW its ownership floor (119.87 < 119.9), its first own tick being 0.38 s later."""
    seam, interval = 120.0, 0.383
    prev = _train(100.0, 119.47, interval)
    lead = [119.1, 119.48, 119.87]
    following = _train(120.25, 140.0, interval)
    assert max(b - a for a, b in pairwise([*prev, *following])) > 1.5 * interval, "premise: the old cut leaves a gap"

    joined_prev, joined_next = join_seam(prev, lead, following, seam)

    grid = [*joined_prev, *joined_next]
    assert 119.87 in grid
    assert max(b - a for a, b in pairwise(grid)) < 1.3 * interval
    assert stitch_beat_grid([joined_prev, joined_next]).gaps == []


def test_nothing_is_invented_and_nothing_outside_the_seam_zone_moves() -> None:
    seam, interval = 60.0, 0.5
    prev = _train(30.0, 59.5, interval)
    lead = [58.9, 59.4, 59.9]
    following = _train(60.2, 90.0, interval)

    joined_prev, joined_next = join_seam(prev, lead, following, seam)

    assert set(joined_prev) <= set(prev)
    assert set(joined_next) <= {*lead, *following}
    assert [b for b in joined_prev if b < seam - SEAM_ZONE_SEC] == [b for b in prev if b < seam - SEAM_ZONE_SEC]
    assert [b for b in joined_next if b > seam + SEAM_ZONE_SEC] == [b for b in following if b > seam + SEAM_ZONE_SEC]


@pytest.mark.parametrize(("prev", "following"), [([], [60.2, 60.7, 61.2]), ([58.5, 59.0, 59.5], []), ([59.5], [60.2, 60.7]), ([58.5, 59.0], [60.2])])
def test_a_silent_gated_or_sparse_neighbour_keeps_the_hard_cut(prev: list[float], following: list[float]) -> None:
    """No ticks of a window may be extended into the gap an empty neighbour leaves, and no interval can be judged."""
    joined_prev, joined_next = join_seam(prev, [59.6, 59.9], following, 60.0)
    assert (joined_prev, joined_next) == (prev, following)


def test_a_seam_that_leaves_no_gap_is_not_touched_even_when_the_tempo_changes() -> None:
    """Measured on a 150 -> 70 BPM click track: a join chosen by interval fit dropped two real beats for one tick."""
    prev = [28.4, 28.79, 29.2, 29.61]  # 0.4 s beats
    following = [30.28, 31.21, 32.1]  # 0.86 s beats; the step 29.61 -> 30.28 is under 1.5 x the wider interval
    assert join_seam(prev, [29.37], following, 30.0) == (prev, following)


def test_no_pair_in_the_zone_keeps_the_hard_cut() -> None:
    prev = _train(10.0, 20.0, 0.5)  # ends 40 s before the seam: outside the zone
    following = _train(60.0, 70.0, 0.5)
    assert join_seam(prev, [], following, 60.0) == (prev, following)


def test_a_pair_that_fits_upstream_of_the_hole_does_not_swap_ticks() -> None:
    """Measured on real audio: the pre-roll ticks matched ``prev`` but stopped short of the window's first tick."""
    prev = [58.23, 58.66, 59.1, 59.56]
    following = [60.48, 60.91, 61.35]  # its first tick was dropped, leaving the hole beyond the pre-roll
    assert join_seam(prev, [58.66, 59.1, 59.55], following, 60.0) == (prev, following)


# -- real essentia on generated drums -------------------------------------------------------------------------------

_RATE = 44100
_BPM = 120.0
_SECONDS = 190  # six full 30 s fine windows plus a 10 s remainder the fine pass drops
_FINE_WINDOW = 30
_FINE_MIN = 15
_SEED = 2  # chosen by search: the old hard cut loses a seam beat on this audio (the control test checks it still does)
_GAIN = 2.0


def _write_drums(path: Path) -> None:
    """A kick on even beats, a snare on odd ones, an off-beat hi-hat, all with noise; seeded, so identical everywhere."""
    rng = np.random.default_rng(_SEED)
    interval = 60.0 / _BPM
    audio = np.zeros(_SECONDS * _RATE, dtype=np.float32)
    for k in range(int(_SECONDS / interval)):
        t = k * interval
        i = int(t * _RATE)
        m = min(int(0.15 * _RATE), len(audio) - i)
        tt = np.arange(m) / _RATE
        if k % 2 == 0:
            audio[i : i + m] += (np.sin(2 * np.pi * (120 * np.exp(-tt * 25)) * tt) * np.exp(-tt * 18)).astype(np.float32)
        else:
            audio[i : i + m] += (rng.standard_normal(m) * np.exp(-tt * 30) * 0.6).astype(np.float32)
        h = int((t + interval / 2) * _RATE)
        mh = min(int(0.03 * _RATE), len(audio) - h)
        if mh > 0:
            audio[h : h + mh] += (rng.standard_normal(mh) * np.exp(-np.arange(mh) / _RATE * 200) * 0.2).astype(np.float32)
    pcm = (np.clip(audio * _GAIN, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(_RATE)
        handle.writeframes(pcm.tobytes())


@pytest.fixture(scope="module")
def drums(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("beat_grid_seam_join") / "drums_120bpm.wav"
    _write_drums(path)
    return path


def _seam_gaps(path: Path) -> tuple[list[tuple[float, float]], int]:
    windows, total = _analyze_fine_windows(str(path), float(_SECONDS), _FINE_WINDOW, _FINE_MIN)
    assert total == len(windows) == 6, "the fixture must span six fine windows"
    payload = _beat_grid_payload(windows)
    short = [(a, b) for a, b in payload["gaps"] if b - a < 2.0]
    return short, len(payload["beats"])


@pytest.mark.integration
def test_real_ticks_on_drums_leave_no_short_gap_at_any_seam(drums: Path) -> None:
    short, beats = _seam_gaps(drums)
    assert short == [], f"a beat is missing at a seam: {short}"
    assert beats >= 0.98 * (_SECONDS - 10) * _BPM / 60.0, "the grid holds fewer beats than the drums play"


@pytest.mark.integration
def test_without_the_join_the_same_drums_lose_a_seam_beat(drums: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The control: the SAME audio and code with the join replaced by the old hard cut leaves a short gap at a seam."""
    import phaze.services.analysis as analysis_mod

    monkeypatch.setattr(analysis_mod, "join_seam", lambda prev, _lead, following, _seam: (list(prev), list(following)))
    short, _ = _seam_gaps(drums)
    assert short, "the generated drums no longer reproduce the seam loss: the test has lost its teeth"
    assert all(abs(round(b / _FINE_WINDOW) * _FINE_WINDOW - b) < 1.0 for _, b in short), "the short gaps are at the seams"
