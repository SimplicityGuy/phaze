"""Every window-skip line says why, and a file the decoder yields nothing for is not reported once per window (phaze-9aife).

Production logged ``"fine window N [a, b) failed; skipping"`` 313 times and the coarse equivalent 52 times in one day, in
bursts where every window of a file failed, with no reason on the line. These tests pin the two halves of the fix:

* a skip caused by a raise carries ``<ExceptionType>: <message>`` on the line itself (and keeps its traceback)
  -> ``test_a_fine_measurement_failure_says_why``, ``test_a_coarse_model_failure_says_why``;
* the windows the decode delivered no audio for are reported ONCE PER FILE, both tiers in one line, as runs of
  consecutive windows. The production shape, measured by a read-only probe of the example files: an mp3 whose stream
  turns undecodable minutes in (ffmpeg stops at the same point) while ffprobe estimates the full length from the size
  -> ``test_a_file_whose_audio_stops_part_way_is_reported_once_and_keeps_what_decoded``; a file that decodes to
  nothing -> ``test_a_file_the_decoder_yields_nothing_for_is_reported_once_then_fails``.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from phaze.services import analysis as analysis_mod
from phaze.services.analysis_decoder import NO_DECODED_AUDIO, NoAudioRuns, live_exception_reason


def _skip_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if "skipping" in r.getMessage()]


def test_the_reason_is_the_live_exception_type_and_message() -> None:
    try:
        raise ValueError("bad frame header")
    except ValueError:
        reason = live_exception_reason()
    assert reason == "ValueError: bad frame header"


def test_a_reason_asked_for_outside_a_handler_says_so_instead_of_inventing_one() -> None:
    assert live_exception_reason() == "no exception was active when the skip was reported"


def test_no_audio_windows_are_one_line_of_consecutive_runs_per_tier(caplog: pytest.LogCaptureFixture) -> None:
    runs = NoAudioRuns("<track-01>", logging.getLogger("test.skips"))
    for idx in (5, 0, 1, 2, 7, 8):  # out of order on purpose: runs are by index
        runs.add("fine", idx, idx * 30.0, idx * 30.0 + 30.0)
    runs.add("coarse", 1, 180.0, 360.0)
    with caplog.at_level("WARNING", logger="test.skips"):
        runs.flush()
        runs.flush()  # a second flush has nothing left to say
    assert [r.getMessage() for r in caplog.records] == [
        f"{NO_DECODED_AUDIO} for 7 window(s) of <track-01>; skipping them: "
        "fine windows 0-2 [0.0, 90.0); fine window 5 [150.0, 180.0); fine windows 7-8 [210.0, 270.0); coarse window 1 [180.0, 360.0)"
    ]


def test_the_runs_are_logged_even_when_the_analysis_raises(caplog: pytest.LogCaptureFixture) -> None:
    runs = NoAudioRuns("<track-01>", logging.getLogger("test.skips"))
    with caplog.at_level("WARNING", logger="test.skips"), pytest.raises(RuntimeError), runs:
        runs.add("coarse", 0, 0.0, 180.0)
        raise RuntimeError("chunk decode died")
    assert [r.getMessage() for r in caplog.records] == [
        f"{NO_DECODED_AUDIO} for 1 window(s) of <track-01>; skipping them: coarse window 0 [0.0, 180.0)"
    ]


def _decoded_everything(_path: str, rate: int, spans: list[tuple[int, float, float]], _on_skip: Any, **_kwargs: Any) -> dict[int, Any]:
    return {idx: np.full(round((end - start) * rate), 0.1, dtype=np.float32) for idx, start, end in spans}


def test_a_fine_measurement_failure_says_why(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    fake_es = MagicMock()
    fake_es.RhythmExtractor2013.return_value.side_effect = RuntimeError("RhythmExtractor2013: input too short")
    monkeypatch.setattr(analysis_mod, "es", fake_es)
    monkeypatch.setattr(analysis_mod, "_decode_windows", _decoded_everything)
    with caplog.at_level("WARNING", logger=analysis_mod.log.name):
        windows, total = analysis_mod._analyze_fine_windows("unused.wav", 60.0, 30, 15, beats=False)
    assert (windows, total) == ([], 2)
    lines = _skip_lines(caplog)
    assert [r.getMessage() for r in lines] == [
        "fine window 0 [0.0, 30.0) failed (RuntimeError: RhythmExtractor2013: input too short); skipping",
        "fine window 1 [30.0, 60.0) failed (RuntimeError: RhythmExtractor2013: input too short); skipping",
    ]
    assert all(r.exc_info is not None for r in lines), "the traceback is still rendered under the line"


def test_a_coarse_model_failure_says_why(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def failing_predict(*_args: Any) -> Any:
        msg = "TensorflowPredictMusiCNN: graph failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(analysis_mod, "_decode_windows", _decoded_everything)
    with (
        patch.object(analysis_mod, "_predict_single", failing_predict),
        patch.object(analysis_mod, "_get_labels", return_value=["p", "q"]),
        patch.object(analysis_mod, "_release_classifier_timed"),
        caplog.at_level("WARNING", logger=analysis_mod.log.name),
    ):
        windows, total = analysis_mod._analyze_coarse_windows("unused.wav", 200.0, 180, "/m")
    assert (windows, total) == ([], 2)
    assert [r.getMessage() for r in _skip_lines(caplog)] == [
        "coarse window 0 [0.0, 180.0) failed (RuntimeError: TensorflowPredictMusiCNN: graph failed); skipping",
        "coarse window 1 [180.0, 200.0) failed (RuntimeError: TensorflowPredictMusiCNN: graph failed); skipping",
    ]


def _decoded_until(audio_ends_sec: float) -> Any:
    """A decode whose stream stops at ``audio_ends_sec``: windows past it get no audio, reported without an exception."""

    def decode(_path: str, rate: int, spans: list[tuple[int, float, float]], on_skip: Any, **_kwargs: Any) -> dict[int, Any]:
        out: dict[int, Any] = {}
        for idx, start, end in spans:
            if start >= audio_ends_sec:
                on_skip(idx, start, end, False)  # analysis_decoder._report_missing_windows
            else:
                out[idx] = np.full(round((min(end, audio_ends_sec) - start) * rate), 0.1, dtype=np.float32)
        return out

    return decode


def _analyze_with_audio_until(monkeypatch: pytest.MonkeyPatch, audio_ends_sec: float, probed_sec: float) -> dict[str, Any]:
    fake_es = MagicMock()
    fake_es.RhythmExtractor2013.return_value.return_value = (120.0, [0.5], 1.0, None, None)
    fake_es.KeyExtractor.return_value.return_value = ("A", "minor", 0.8)
    monkeypatch.setattr(analysis_mod, "es", fake_es)
    monkeypatch.setattr(analysis_mod, "_decode_windows", _decoded_until(audio_ends_sec))
    monkeypatch.setattr(analysis_mod, "_probe_duration_sec", lambda _path: probed_sec)
    with (
        patch.object(analysis_mod, "_predict_single", return_value=np.array([0.7, 0.3], dtype=np.float32)),
        patch.object(analysis_mod, "_get_labels", return_value=["p", "q"]),
        patch.object(analysis_mod, "_release_classifier_timed"),
    ):
        return analysis_mod.analyze_file("<track-01>.mp3", "/m")


def test_a_file_whose_audio_stops_part_way_is_reported_once_and_keeps_what_decoded(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The first production example's shape: decodable audio ends at 262 s of a 5336.9 s ffprobe estimate.
    with caplog.at_level("WARNING", logger=analysis_mod.log.name):
        result = _analyze_with_audio_until(monkeypatch, 262.0, 5336.9)
    # phaze-sx6xf: the windows are counted over the 262 s that decode, not the estimate (this read 9/178 and 2/30 before),
    # and the coarse tier is run over them too, so only the fine tier's dead tail is reported.
    assert result["decodable_duration_sec"] == pytest.approx(262.0)
    assert result["probed_duration_sec"] == pytest.approx(5336.9)
    assert (result["fine_windows_analyzed"], result["fine_windows_total"]) == (9, 9)
    assert (result["coarse_windows_analyzed"], result["coarse_windows_total"]) == (2, 2)
    assert [r.getMessage() for r in _skip_lines(caplog)] == [
        f"{NO_DECODED_AUDIO} for 169 window(s) of <track-01>.mp3; skipping them: fine windows 9-177 [270.0, 5336.9)"
    ]


def test_a_file_the_decoder_yields_nothing_for_is_reported_once_then_fails(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger=analysis_mod.log.name), pytest.raises(analysis_mod.AnalysisDecodeError, match="123 fine \\+ 21 coarse"):
        _analyze_with_audio_until(monkeypatch, 0.0, 3700.0)
    # 144 windows (the fine tier drops its 10 s tail), three fine chunks and one coarse: one line, not 144.
    assert [r.getMessage() for r in _skip_lines(caplog)] == [
        f"{NO_DECODED_AUDIO} for 144 window(s) of <track-01>.mp3; skipping them: fine windows 0-122 [0.0, 3690.0); coarse windows 0-20 [0.0, 3700.0)"
    ]
