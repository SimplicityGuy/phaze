"""The re-track pass's chunks: buffer lifetime and per-chunk peak RSS (phaze-twcf3).

``_retrack_off_octave_windows`` re-decodes its split windows in chunks of ``_FINE_CHUNK_WINDOWS``, the same
way the fine pass does. Two things about those chunks are pinned here. The decoder, the measurement and the
RSS recorder are replaced by recorders, because the claims are about the chunk loop's bookkeeping and not
about essentia:

* the previous chunk's PCM buffer is released (``clear``) before the next chunk's decode starts, so at most
  one chunk of PCM is held at a time;
* each re-track chunk records its peak RSS through ``_record_chunk_peak_rss``, after its buffer is released,
  under its own tier, "retrack" (the re-track re-measures fine windows at the same 44.1 kHz rate).
"""

from __future__ import annotations

from typing import Any

import pytest

import phaze.services.analysis as analysis_mod
from phaze.services.analysis_windows import FineWindow


#: Two chunks: one full chunk of ``_FINE_CHUNK_WINDOWS`` and one more window.
_WINDOWS = analysis_mod._FINE_CHUNK_WINDOWS + 1
_AIM_BPM = 80.0


class _Buffer:
    """Stands in for one chunk's ``{window_index: buffer}`` mapping. Logs its own release on the shared event list."""

    def __init__(self, events: list[tuple[str, ...]]) -> None:
        self._events = events
        self.cleared = False

    def clear(self) -> None:
        self.cleared = True
        self._events.append(("clear",))


class _Decoder:
    """Stands in for ``_decode_windows``: logs each decode start on the shared event list."""

    def __init__(self, events: list[tuple[str, ...]]) -> None:
        self._events = events
        self.buffers: list[_Buffer] = []

    def __call__(self, *_args: Any, **_kwargs: Any) -> _Buffer:
        self._events.append(("decode",))
        buffer = _Buffer(self._events)
        self.buffers.append(buffer)
        return buffer


@pytest.fixture
def run_retrack(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Run the re-track over ``_WINDOWS`` split windows, returning the ordered event log.

    Every window is aimed at a re-track (so every chunk decodes), and ``_measure_fine_window`` returns ``None``
    so no tracker output is needed. The function's own control flow, the chunking, and the decode/release
    order are all real. Events: ``("decode",)`` at each decode start, ``("clear",)`` at each buffer release,
    ``("record", tier)`` at each peak-RSS record.
    """
    events: list[tuple[str, ...]] = []
    decoder = _Decoder(events)

    monkeypatch.setattr(analysis_mod, "_split_octave_aim", lambda _window: _AIM_BPM)
    monkeypatch.setattr(analysis_mod, "_measure_fine_window", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(analysis_mod, "_malloc_trim", lambda: None)
    monkeypatch.setattr(analysis_mod, "_decode_windows", decoder)
    monkeypatch.setattr(analysis_mod, "_record_chunk_peak_rss", lambda tier: events.append(("record", tier)))

    windows = [FineWindow(window_index=i, start_sec=30.0 * i, end_sec=30.0 * (i + 1), bpm=_AIM_BPM, musical_key=None) for i in range(_WINDOWS)]
    natural = [(i, 30.0 * i, 30.0 * (i + 1)) for i in range(_WINDOWS)]
    result = analysis_mod._retrack_off_octave_windows("fixture.wav", windows, natural, None, analysis_mod.AnalysisSignals())
    assert [w.window_index for w in result] == list(range(_WINDOWS))
    return events


def test_the_previous_chunks_buffer_is_released_before_the_next_chunk_decodes(run_retrack: list[tuple[str, ...]]) -> None:
    """phaze-twcf3 claim check: the code as it stands already releases each chunk's PCM before the next decode.

    The bead's premise was that ``decoded = _decode_windows(...)`` rebinds while the previous chunk's buffers stay
    referenced. The event order shows each chunk's ``clear`` before the following ``decode``, so the premise is
    refuted and nothing in this function needed to change for it. This test guards that property.
    """
    first_release = run_retrack.index(("clear",))
    second_decode = run_retrack.index(("decode",), 1)
    assert first_release < second_decode, run_retrack


def test_each_retrack_chunk_records_its_peak_rss_once_after_its_buffer_is_released(run_retrack: list[tuple[str, ...]]) -> None:
    """phaze-twcf3 acceptance 1 and 2: one reading per re-track chunk, under the retrack tier, taken after the release."""
    assert [event for event in run_retrack if event[0] == "record"] == [("record", "retrack"), ("record", "retrack")]
    assert run_retrack == [
        ("decode",),
        ("clear",),
        ("record", "retrack"),
        ("decode",),
        ("clear",),
        ("record", "retrack"),
    ]
