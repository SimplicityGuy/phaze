"""Which windows' REAL ``RhythmExtractor2013`` ticks enter the beat grid (phaze-0xijg).

CLAUDE.md rule 3: the claim is about what the deployed extractor returns, so the ticks come from it, through the real
fine pass (``_analyze_fine_windows``: real decode, real chunking, real extractor) and the real ``_beat_grid_payload``.
The rule's own arithmetic is pinned in ``test_beat_grid_window_selection.py``.

The INDEPENDENT reference here is the audio itself: every fixture is synthesized with known click times, so a kept tick
is checked against where the beat really is, never against the tracker that produced it.

Fixtures: 100 s, mono 16-bit, 44.1 kHz (the fine pass's own rate, so the noise reaches the tracker unresampled): a
220 Hz tone with a click every 0.5 s (120 BPM), three 30 s fine windows plus a 10 s remainder the fine pass drops. The
middle window [30, 60) is degraded. Noise is ``numpy.random.RandomState`` (the legacy generator, whose stream NumPy
keeps frozen), seeded, so the bytes are the same on every machine. Each test asserts its premise (the tracker's
confidence really is low, the ticks really are on or off the beat), so a drift in essentia fails loudly instead of
passing for the wrong reason.

Measured on these fixtures (essentia 2.1-beta6-dev, macOS arm64), middle window, tick call:

* clicks at 0.19 under noise 0.3, seed 1: confidence 0.55, 60 ticks at 120.0 BPM, 97 % within 50 ms of a click --
  KEPT (the old gate dropped it);
* the same, seed 5: confidence 0.22, 71 ticks at 145.1 BPM, 30 % within 50 ms -- refused;
* noise with no clicks, seed 1: confidence 0.24, 47 ticks at 93.3 BPM -- refused.

Every middle window here is audible at all of its ticks (noise is sound), so these cases are decided by agreement
alone; ticks over silence are ``test_beat_grid_real_essentia.py``'s silent-middle case. Seeds 3, 4 and 8 tick 79-80 %
on the beat with a dominant tempo of 119.9-120.1 BPM and are kept, minus the stretches where the tracker wandered: the
same quality as the real windows the rule exists to keep (docs/design/0026-subwindow-mood-and-beat-grid.md section 8).
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING
import wave

import numpy as np
import pytest

from phaze.services.analysis import _analyze_fine_windows, _beat_grid_payload
from phaze.services.beat_grid import MIN_AUDIBLE_SHARE, MIN_BEAT_CONFIDENCE, TEMPO_AGREEMENT, _tick_tempo


if TYPE_CHECKING:
    from pathlib import Path


_RATE = 44100
_SECONDS = 100
_BEAT = 0.5
_CLICKS = [k * _BEAT for k in range(int(_SECONDS / _BEAT))]
_ON_BEAT_SEC = 0.05  # four tracker hops; a ninth of a beat at 140 BPM
_MIDDLE = (30.0, 60.0)


def _write(path: Path, *, middle_click: float, noise_seed: int | None, noise_everywhere: bool = False, clicks: bool = True) -> None:
    n = _SECONDS * _RATE
    signal = 0.1 * np.sin(2.0 * math.pi * 220.0 * np.arange(n) / _RATE)
    if noise_seed is not None:
        start, stop = (0, n) if noise_everywhere else (int(_MIDDLE[0] * _RATE), int(_MIDDLE[1] * _RATE))
        signal[start:stop] += 0.3 * np.random.RandomState(noise_seed).uniform(-1.0, 1.0, stop - start)
    if clicks:
        decay = np.exp(-np.arange(384) / 66.0)
        for click in _CLICKS:
            amplitude = middle_click if _MIDDLE[0] <= click < _MIDDLE[1] else 0.6
            first = round(click * _RATE)
            length = min(len(decay), n - first)
            signal[first : first + length] += amplitude * decay[:length]
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(_RATE)
        handle.writeframes((np.clip(signal, -1.0, 1.0) * 32767).astype("<i2").tobytes())


def _on_beat(ticks: list[float]) -> float:
    """Share of ``ticks`` within ``_ON_BEAT_SEC`` of a real click."""
    return sum(min(abs(t - c) for c in _CLICKS) <= _ON_BEAT_SEC for t in ticks) / len(ticks)


def _measure(path: Path) -> tuple[dict, list]:
    windows, total = _analyze_fine_windows(str(path), float(_SECONDS), 30, 15)
    assert total == len(windows) == 3, "the fixture must span three fine windows"
    return _beat_grid_payload(windows), windows


@pytest.mark.integration
def test_a_low_confidence_window_whose_ticks_are_on_the_beat_is_kept_with_no_gap(tmp_path: Path) -> None:
    """Steady music under noise: the tracker is unsure, its ticks are right, and the grid keeps them (phaze-0xijg AC1)."""
    path = tmp_path / "noisy_on_beat.wav"
    _write(path, middle_click=0.19, noise_seed=1)
    payload, windows = _measure(path)
    middle = windows[1]
    assert middle.beat_confidence < MIN_BEAT_CONFIDENCE, "premise: the old confidence gate would drop this window"
    assert _on_beat([t for t in middle.beats if t >= _MIDDLE[0]]) >= 0.95, "premise: the tracker's ticks are on the clicks"

    kept = [b for b in payload["beats"] if _MIDDLE[0] <= b < _MIDDLE[1]]
    assert payload["gaps"] == []
    assert len(kept) >= 58  # 60 clicks in the window
    assert _on_beat(kept) >= 0.95, "a kept tick is off the real beat"
    assert _tick_tempo(kept) == pytest.approx(120.0, abs=1.0)


@pytest.mark.integration
def test_a_low_confidence_window_ticked_at_another_tempo_is_a_gap(tmp_path: Path) -> None:
    """The same music under different noise: the tracker locks onto another tempo, its ticks fall off the beat, and
    the window stays a recorded gap."""
    path = tmp_path / "noisy_off_tempo.wav"
    _write(path, middle_click=0.19, noise_seed=5)
    payload, windows = _measure(path)
    middle = windows[1]
    assert middle.beat_confidence < MIN_BEAT_CONFIDENCE
    tempo = _tick_tempo(middle.beats)
    assert tempo is not None
    assert abs(tempo - 120.0) > TEMPO_AGREEMENT * 120.0, "premise: the ticks run at another tempo"
    assert _on_beat([t for t in middle.beats if t >= _MIDDLE[0]]) < 0.9, "premise: a real share of the ticks are off the beat"
    assert middle.beat_audible >= MIN_AUDIBLE_SHARE, "premise: the window is not refused for silence"

    assert len(payload["gaps"]) == 1
    assert not [b for b in payload["beats"] if 31.0 <= b < 59.0]


@pytest.mark.integration
def test_a_noise_window_between_music_is_a_gap(tmp_path: Path) -> None:
    path = tmp_path / "noise_middle.wav"
    _write(path, middle_click=0.0, noise_seed=1)
    payload, windows = _measure(path)
    assert windows[1].beat_confidence < MIN_BEAT_CONFIDENCE
    assert windows[1].beats, "premise: the tracker ticks the noise"
    assert len(payload["gaps"]) == 1
    assert not [b for b in payload["beats"] if 31.0 <= b < 59.0]
    assert any(b < _MIDDLE[0] for b in payload["beats"])
    assert any(b >= _MIDDLE[1] for b in payload["beats"])


@pytest.mark.integration
def test_a_file_with_no_confident_window_has_an_empty_grid(tmp_path: Path) -> None:
    """Non-music: the tracker ticks every window, none confidently, and nothing anchors a grid (phaze-0xijg AC3)."""
    path = tmp_path / "noise_only.wav"
    _write(path, middle_click=0.0, noise_seed=2, noise_everywhere=True, clicks=False)
    payload, windows = _measure(path)
    assert all(w.beats for w in windows), "premise: the tracker ticks every window"
    assert all(w.beat_confidence < MIN_BEAT_CONFIDENCE for w in windows)
    assert payload == {"beats": [], "gaps": []}
