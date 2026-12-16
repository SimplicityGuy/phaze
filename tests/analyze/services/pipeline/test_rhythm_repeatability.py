"""A fine window's tempo, ticks and confidence do not depend on what the process analysed before it.

REAL ``RhythmExtractor2013`` and ``KeyExtractor`` on GENERATED audio; no mock stands in for either. The tracker draws
from the C library's process-global ``rand()`` stream, which every call advances. Over music the draw changes nothing;
over a window with next to nothing in it -- digital silence whose edges leaked a few hundred samples, the shape the
decode leaves around a silent stretch -- it decides the answer.

MEASURED (macOS arm64, essentia 2.1-beta6-dev, ``method="multifeature"``, 44.1 kHz, one 30 s window of zeros with 400
leaked samples at its head and 300 at its tail): 12 calls in ONE process gave bpm 101.1 to 144.3 (12 distinct values) and 53 to
70 ticks, a fresh extractor per call gave the identical 12-value sequence, ``reset()`` did not change it, and seeding the C
library's ``rand`` before each call gave one answer 8 times of 8. A fresh process repeats its own first answer.
"""

from __future__ import annotations

from dataclasses import astuple, replace
from typing import Any

import essentia.standard as es
import numpy as np
import pytest

import phaze.services.analysis as analysis_mod
from phaze.services.analysis import _measure_fine_window
from phaze.services.beat_grid import BEAT_PREROLL_SEC


_RATE = 44100
_WINDOW_SEC = 30.0
_START = 60.0


def _music(seconds: float, bpm: float = 120.0) -> np.ndarray:
    n = round(seconds * _RATE)
    t = np.arange(n) / _RATE
    signal = 0.25 * np.sin(2.0 * np.pi * 220.0 * t)
    period = round(_RATE * 60.0 / bpm)
    for start in range(0, n, period):
        stop = min(start + 400, n)
        signal[start:stop] += 0.6 * np.exp(-np.arange(stop - start) / 60.0)
    return signal.astype(np.float32)


def _leaky_silence(seconds: float) -> np.ndarray:
    """Zeros with a few hundred samples of music at each edge: what the decode leaves across a silent window."""
    n = round(seconds * _RATE)
    edge = _music(seconds)
    signal = np.zeros(n, dtype=np.float32)
    signal[:400] = edge[:400]
    signal[-300:] = edge[-300:]
    return signal


def _silent_window_buffer() -> np.ndarray:
    """The pre-rolled buffer of a silent window that follows music: the tail of the previous window, then the silence."""
    return np.concatenate([_music(BEAT_PREROLL_SEC), _leaky_silence(_WINDOW_SEC)])


def _measure(rhythm: Any, key: Any, buffer: np.ndarray, *, window: int = 2, start: float = _START) -> tuple[Any, ...]:
    skipped: list[tuple[Any, ...]] = []
    measured = _measure_fine_window(
        rhythm,
        key,
        (window, start, start + _WINDOW_SEC),
        {window: buffer.copy()},
        lambda *args: skipped.append(args),
        BEAT_PREROLL_SEC,
    )
    assert measured is not None, f"the window was skipped: {skipped}"
    return astuple(replace(measured, window_index=0))


def _extractors() -> tuple[Any, Any]:
    return es.RhythmExtractor2013(method="multifeature"), es.KeyExtractor(profileType="edma")


@pytest.mark.parametrize("fresh_extractor_each_call", [False, True])
def test_a_silent_window_measures_the_same_on_every_call_in_one_process(fresh_extractor_each_call: bool) -> None:
    rhythm, key = _extractors()
    buffer = _silent_window_buffer()
    results = []
    for _ in range(15):
        if fresh_extractor_each_call:
            rhythm, key = _extractors()
        results.append(_measure(rhythm, key, buffer))
    assert len(set(results)) == 1, f"{len(set(results))} different measurements of one window: {sorted({r[3] for r in results})} BPM"
    assert results[0][3] is not None, "premise: the tracker reports a bpm for the leaky window, so there is a value to repeat"
    assert results[0][5], "premise: the leaky window carries ticks"


def test_a_silent_window_measures_the_same_after_other_material() -> None:
    rhythm, key = _extractors()
    buffer = _silent_window_buffer()
    alone = _measure(rhythm, key, buffer)
    for bpm in (90.0, 128.0, 174.0):
        _measure(rhythm, key, np.concatenate([_music(BEAT_PREROLL_SEC, bpm), _music(_WINDOW_SEC, bpm)]), window=3, start=90.0)
        _measure(rhythm, key, _silent_window_buffer())
        assert _measure(rhythm, key, buffer) == alone, f"changed after analysing {bpm} BPM material"
    # A different process-wide random stream position, set by something else that draws from it, makes no difference either.
    for _ in range(7):
        es.RhythmExtractor2013(method="multifeature")(_leaky_silence(5.0))
    assert _measure(rhythm, key, buffer) == alone


def test_the_extractors_answer_for_music_is_the_one_it_gave_before_the_seed_existed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The seed must not move a measurement the tracker was already sure of: seeded and unseeded music are identical."""
    rhythm, key = _extractors()
    music = np.concatenate([_music(BEAT_PREROLL_SEC), _music(_WINDOW_SEC)])
    seeded = _measure(rhythm, key, music)
    monkeypatch.setattr(analysis_mod, "_SRAND", None)
    assert _measure(rhythm, key, music) == seeded


def test_without_the_seed_the_same_silent_window_measures_differently(monkeypatch: pytest.MonkeyPatch) -> None:
    """The control that gives the tests above teeth: the SAME code with the seed disabled does not repeat."""
    monkeypatch.setattr(analysis_mod, "_SRAND", None)
    rhythm, key = _extractors()
    buffer = _silent_window_buffer()
    bpms = {_measure(rhythm, key, buffer)[3] for _ in range(15)}
    assert len(bpms) > 1, f"premise: the unseeded tracker varies on this window, got {bpms}"
