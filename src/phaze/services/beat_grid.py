"""The stored precision of a file's beat grid (phaze-f6eeb; docs/design/0026-subwindow-mood-and-beat-grid.md).

``analysis_beat_grid.beats`` is a ``real[]`` (float4): file-relative seconds, strictly ascending. This
module is the one place the writer turns computed positions into that form, so the beat an agent
sends and the beat a read returns are the same float, bit for bit. No essentia, no numpy, no I/O --
the agent, the control plane and the tests all import it.

Why float32 is enough, measured rather than assumed (essentia 2.1-beta6-dev, macOS arm64):
``RhythmExtractor2013(method="multifeature")`` returns its ticks as float32, quantized to its
512-sample hop at 44.1 kHz (11.61 ms). The float32 spacing at the longest analyzed file (12.07 h) is
3.9 ms, so rounding a file-relative position to float32 moves it by at most 1.95 ms -- under a sixth
of the resolution the ticks carry in the first place.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass, field
from itertools import islice, pairwise
import math
import operator
from statistics import median
import struct
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence


_FLOAT32 = struct.Struct("<f")


def to_stored_precision(seconds: float) -> float:
    """Round ``seconds`` to the float32 value a ``real`` column stores, as a Python float."""
    return float(_FLOAT32.unpack(_FLOAT32.pack(seconds))[0])


def stored_beat_grid(beats: Iterable[float]) -> list[float]:
    """Round every beat to stored precision and refuse a grid that is not strictly ascending.

    A duplicate or a backwards step -- including two beats that only collapse onto one float32 value
    after rounding -- is a stitching defect upstream, and storing it would hand every reader a grid
    it has to re-validate.

    The whole grid is rounded in ONE C-level pass (``array("f")`` holds IEEE float32, the same rounding
    as :func:`to_stored_precision`) and checked in another: ``BeatGridPayload`` runs this synchronously in
    the request path on up to 600,000 beats, where a per-beat ``struct`` round trip cost about 0.1 s
    (measured, phaze-7hcgn.4). A value beyond float32 range becomes ``inf`` there, and is refused.
    """
    stored = array("f", beats).tolist()
    if not all(map(math.isfinite, stored)):
        msg = "beat grid holds a value beyond float32 range"
        raise ValueError(msg)
    if not all(map(operator.lt, stored, islice(stored, 1, None))):
        previous, current = next((a, b) for a, b in pairwise(stored) if b <= a)
        msg = f"beat grid must be strictly ascending at float32 precision: {previous!r} then {current!r}"
        raise ValueError(msg)
    return stored


# Which windows' ticks enter the grid (phaze-0xijg; docs/design/0026-subwindow-mood-and-beat-grid.md section 8)

# RhythmExtractor2013's own scale (essentia docs): confidence in [0, 5.32], below 1 is "low". A window at or above
# it is an ANCHOR: its ticks are taken as they are. Confidence below it is NOT, on its own, evidence that the ticks
# are wrong (measured on real audio, phaze-0xijg: windows at 0.26-0.87 ticked the tempo of their confident
# neighbours, on the beats a second tracker found), so a low-confidence window is judged by its ticks instead.
MIN_BEAT_CONFIDENCE = 1.0
# Two adjacent windows' tick tempos (_tick_tempo) agree when one is within this fraction of the other, or of twice or
# half the other (TEMPO_MULTIPLES): a window ticked at half its neighbours' tempo still ticks real beats, every other
# one. Calibrated on real audio (phaze-0xijg): the low-confidence windows that had to be kept differ from a kept
# neighbour by at most 2.9 %; the nearest window that had to stay out (an erratic outro) is 4.0 % off.
TEMPO_AGREEMENT = 0.035
TEMPO_MULTIPLES = (1.0, 0.5, 2.0)
# A window's tempo is that of its DOMINANT intervals: those within this fraction of the median interval. Wider than the
# tracker's hop jitter (one 11.61 ms hop is 3.3 % of a beat at 172 BPM), narrower than the tempos an unsure tracker
# wanders to inside a window (measured, phaze-0xijg: stretches at 0.70-0.86 and 1.27-1.43 of the median interval).
DOMINANT_BAND = 0.08
# A window's tick count agrees with a neighbour's tempo when it is within this fraction of the count that tempo
# predicts over the window's span: ticks that cover only part of the window (a hole inside it) do not agree.
COUNT_AGREEMENT = 0.1
# Agreement with a neighbour is not enough on its own: the tick call runs on a buffer pre-rolled with the PREVIOUS
# window's audio, and the tracker carries that window's tempo on through a stretch with no sound in it (measured,
# phaze-0xijg: a near-silent window after 4 s of 120 BPM clicks was ticked at 119.2 BPM, 45 invented beats). A beat
# is a sound, so a low-confidence window is kept only if the audio is audible (peak above AUDIBLE_FLOOR, -60 dBFS,
# within AUDIBLE_RADIUS_SEC) at no fewer than MIN_AUDIBLE_SHARE of its ticks: measured 0.00-0.02 on that silence and
# 0.98-1.00 on every real window the rule rescued (the lowest real window, a fade-out, 0.73). An onset check was
# measured and refused: OnsetRate found an onset at 0.02 of the ticks of a window whose ticks were 97 % on the beat
# under noise, the case of a live recording.
AUDIBLE_FLOOR = 1e-3
AUDIBLE_RADIUS_SEC = 0.05
MIN_AUDIBLE_SHARE = 0.9


@dataclass(frozen=True)
class WindowTicks:
    """One fine window's owned beat ticks (file-relative seconds), the confidence of the call that ticked them, and
    the share of them at which the window's audio is audible."""

    window_index: int
    start_sec: float
    end_sec: float
    beats: tuple[float, ...]
    confidence: float
    audible: float = 1.0


def _tick_tempo(beats: Sequence[float]) -> float | None:
    """BPM of the ticks' dominant intervals (:data:`DOMINANT_BAND` of the median), or ``None`` with fewer than three.

    The MEAN of the dominant intervals: the median alone is quantized to the tracker's 11.61 ms hop (about 2.8 % of a
    beat at 140 BPM, too coarse for :data:`TEMPO_AGREEMENT`), and the mean of ALL intervals is pulled off by every
    missing beat and every stretch where an unsure tracker wandered to another tempo.
    """
    intervals = [b - a for a, b in pairwise(beats)]
    if len(intervals) < 2:
        return None
    typical = median(intervals)
    if typical <= 0:
        return None
    dominant = [interval for interval in intervals if abs(interval - typical) <= DOMINANT_BAND * typical]
    return 60.0 * len(dominant) / sum(dominant)


def _dominant_ticks(beats: tuple[float, ...]) -> tuple[float, ...]:
    """``beats`` without the ticks inside a stretch where the tracker wandered off the dominant tempo.

    A tick stays when the interval before or after it is a dominant one (:data:`DOMINANT_BAND`), so a stretch of
    off-tempo ticks loses its interior and the stitcher records it as a gap, while the ticks at its edges stay.
    """
    if len(beats) < 3:
        return beats
    intervals = [b - a for a, b in pairwise(beats)]
    typical = median(intervals)
    dominant = [abs(interval - typical) <= DOMINANT_BAND * typical for interval in intervals]
    return tuple(tick for i, tick in enumerate(beats) if (i > 0 and dominant[i - 1]) or (i < len(intervals) and dominant[i]))


def _agrees(window: WindowTicks, neighbour: WindowTicks) -> bool:
    """Whether ``window``'s ticks continue ``neighbour``'s: the same tempo (or twice or half it), and as many ticks as
    that tempo predicts over the window."""
    own, theirs = _tick_tempo(window.beats), _tick_tempo(neighbour.beats)
    if own is None or theirs is None:
        return False
    for multiple in TEMPO_MULTIPLES:
        target = theirs * multiple
        if abs(own - target) <= TEMPO_AGREEMENT * target:
            expected = (window.end_sec - window.start_sec) * target / 60.0
            return abs(len(window.beats) - expected) <= COUNT_AGREEMENT * expected
    return False


def select_window_beats(windows: Sequence[WindowTicks]) -> list[tuple[float, ...]]:
    """Each window's beats as they enter the grid: its own ticks if the window is kept, ``()`` if not.

    ``windows`` is in window order. A window is KEPT when its confidence is at least :data:`MIN_BEAT_CONFIDENCE`
    (an anchor), or when its ticks agree (:func:`_agrees`) with an adjacent kept window -- adjacent meaning the next
    or previous window index, so a failed window between two breaks the chain -- and the audio is audible at no fewer
    than :data:`MIN_AUDIBLE_SHARE` of them. Agreement propagates: a window kept by agreement can keep its own
    neighbour, so a run of low-confidence windows in steady music is kept from either end. A file with no anchor
    keeps nothing, and a window whose tempo differs from every kept neighbour (an erratic intro) or whose ticks fall
    on silence stays out and leaves a recorded gap.

    An anchor's ticks enter as they are. A window kept by agreement enters without the interior of any stretch where
    the tracker wandered off its dominant tempo (:func:`_dominant_ticks`), which the stitcher records as a gap.
    """
    anchor = [w.confidence >= MIN_BEAT_CONFIDENCE and len(w.beats) > 0 for w in windows]
    kept = list(anchor)
    changed = True
    while changed:
        changed = False
        for i, window in enumerate(windows):
            if kept[i] or not window.beats or window.audible < MIN_AUDIBLE_SHARE:
                continue
            for j in (i - 1, i + 1):
                if 0 <= j < len(windows) and kept[j] and abs(windows[j].window_index - window.window_index) == 1 and _agrees(window, windows[j]):
                    kept[i] = changed = True
                    break
    return [(w.beats if is_anchor else _dominant_ticks(w.beats)) if keep else () for w, keep, is_anchor in zip(windows, kept, anchor, strict=True)]


# Stitching: one file-relative grid out of per-fine-window beat ticks (phaze-0296l)

# PRE-ROLL (operator decision 2026-11-11, bead phaze-0296l; the question as put and the answer as given are in
# docs/design/0026-subwindow-mood-and-beat-grid.md section 8). RhythmExtractor2013 never ticks a beat in its buffer's first
# samples, so a window decoded from exactly its own start loses the beat that sits on the seam. MEASURED
# (essentia 2.1-beta6-dev, macOS arm64, 120 BPM click track, windows starting at 30 s and 60 s, ticks kept
# in [start, start + 2)): with 0, 1 or 2 s of pre-roll the seam beat is absent from at least one window;
# with 3, 4, 6 and 8 s it is present in both, at 29.99x / 59.99x. The fine pass therefore decodes each window
# BEAT_PREROLL_SEC earlier, runs the tracker on that longer buffer for ticks only (bpm and key still come
# from the window's own samples, byte-identical to before), and keeps the ticks from the window's start on.
# 4 s is one second over the smallest length that worked, about 8 beats at 120 BPM and 4 at 60.
BEAT_PREROLL_SEC = 4.0
# The seam beat is ticked just BEFORE the seam (29.994 for a beat at 30.0: the tick quantum is 11.61 ms), so
# a window owns ticks from this far before its start. A beat seen from both sides is dropped by the
# duplicate rule below. 0.1 s is under half a beat up to 300 BPM.
SEAM_TOLERANCE_SEC = 0.1
# A beat closer than this fraction of the local median interval to the previous accepted beat is the
# SAME beat seen from two windows (or a spurious double tick), and is dropped.
DUPLICATE_FRACTION = 0.5
# A stretch between two accepted beats wider than this multiple of the local median interval is a gap:
# recorded, never filled.
GAP_FACTOR = 1.5
# How many trailing intervals define the "local" median at a seam.
_LOCAL_INTERVALS = 16


@dataclass(frozen=True)
class StitchedBeatGrid:
    """The stitched grid: strictly ascending file-relative ``beats``, and the ``gaps`` left unfilled."""

    beats: list[float] = field(default_factory=list)
    gaps: list[tuple[float, float]] = field(default_factory=list)


def _median_interval(beats: Sequence[float]) -> float | None:
    """Median of the strictly positive intervals of ``beats``, or ``None`` when there are none."""
    intervals = [b - a for a, b in pairwise(beats) if b > a]
    return float(median(intervals)) if intervals else None


def stitch_beat_grid(windows: Iterable[Sequence[float]]) -> StitchedBeatGrid:
    """Stitch per-window beat positions (ALREADY file-relative seconds) into one continuous grid.

    ``windows`` yields each analyzed fine window's beats in window order. A silent or failed window
    contributes an empty sequence, or is simply absent: either way it adds no beats, and the span it
    leaves between two accepted beats is what the gap rule below records.

    Each candidate beat is compared with the last ACCEPTED beat, against a reference interval:

    - closer than :data:`DUPLICATE_FRACTION` x reference (or not strictly later): a duplicate -- dropped;
    - wider than :data:`GAP_FACTOR` x reference: a gap -- ``(last, candidate)`` is RECORDED and the
      candidate is kept. Nothing is interpolated: a gap holds no invented beats.

    **The reference is the window's OWN spacing** (phaze-7hcgn.4). A window's ticks come from one tracker
    run, so their median interval is that run's tempo. When the tempo changes by more than 2x between
    windows -- a real change, or a ``RhythmExtractor2013`` octave error -- judging the new window against
    the beats already accepted would drop every other beat of a faster window (and keep dropping them,
    because the thinned grid then confirms its own median), or record each step of a slower window as a
    gap. Inside a window, the window's own median is therefore the reference, and a window with fewer
    than two beats falls back to the accepted tail's.

    **At a seam** (the last accepted beat came from an earlier window) both tempos are legitimate, so a
    step is a duplicate only if it is a duplicate under BOTH (``min``), and a gap only if it is a gap under
    BOTH (``max``). The tail is the last :data:`_LOCAL_INTERVALS` accepted intervals.

    Where no reference can be formed (fewer than two beats on either side) no gap can be judged, so none
    is recorded; the beats are simply concatenated. Silence before the first beat or after the last is
    not a gap between beats and is not recorded either.
    """
    beats: list[float] = []
    gaps: list[tuple[float, float]] = []
    for window_beats in windows:
        own = _median_interval(window_beats)
        tail = _median_interval(beats[-(_LOCAL_INTERVALS + 1) :])
        seam = True  # until this window's first beat is accepted, ``beats[-1]`` belongs to an earlier window
        for beat in window_beats:
            if not beats:
                beats.append(beat)
                seam = False
                continue
            last = beats[-1]
            if beat <= last:
                continue
            delta = beat - last
            references = [r for r in ((own, tail) if seam else (own if own is not None else tail,)) if r is not None]
            if references:
                if delta < DUPLICATE_FRACTION * min(references):
                    continue
                if delta > GAP_FACTOR * max(references):
                    gaps.append((last, beat))
            beats.append(beat)
            seam = False
    return StitchedBeatGrid(beats=beats, gaps=gaps)
