"""An mp3 whose audio ends before its estimated duration is measured over the audio that decodes (phaze-sx6xf).

Production (phaze-9aife's read-only probe): mp3s whose stream turns undecodable minutes in, while ``ffprobe`` reports
"Estimating duration from bitrate" and so returns the length the file SIZE implies. One measured file: estimated
5,336.9 s, audio ends at about 262 s, analysis built 178 fine and 30 coarse windows over the estimate and decoded 9 and
2, so the stored coverage read 9/178 -- a file that is complete over its real audio read as mostly failed.

The fixture reproduces that shape with nothing from the archive: a REAL ffmpeg-encoded CBR mp3 with no Xing header (so
every reader estimates its length from bitrate x size), whose bytes past the first quarter are zeroed. The file keeps its
size, so the estimate keeps the full length; the decoder stops where the zeros begin with "Invalid data found when
processing input", exactly as on the production files.

The consumers are the real ones (CLAUDE.md, "Acceptance criteria ..." rule 3), never ffprobe alone:

* the analysis probe :func:`_probe_duration_sec` (real ffprobe) and the metadata stage's :func:`extract_tags` (real
  mutagen) -- the two places a stored duration comes from -- both read the ESTIMATE;
* real essentia decodes only the first quarter;
* real :func:`analyze_file` (real essentia decode and fine-tier measurement; the TensorFlow models are not shipped to
  this suite, so no coarse window yields a result) must count its windows over the audio that decodes.

The intact file of the same encoding is the control: its duration is ALSO a bitrate estimate (ffprobe prints the same
warning for every Xing-less CBR mp3), and it decodes to its end, so its analysis must be exactly what it was before --
the estimate flag is not the signal, the decode end is.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from phaze.services import analysis as analysis_mod
from phaze.services.analysis import _iter_windows, _probe_duration_sec, analyze_file
from phaze.services.metadata import extract_tags
from tests._mpeg_junk_fixtures import requires_libmp3lame


if TYPE_CHECKING:
    from pathlib import Path


pytestmark = requires_libmp3lame

_SOURCE_SEC = 20
_RATE = 44100
# Window geometry scaled down from 30 s / 180 s / 15 s so a 20 s fixture has the production shape: many fine windows past
# the decodable end, and a coarse window that straddles it.
_FINE_SEC = 2
_COARSE_SEC = 4
_FINE_MIN_SEC = 1
# How far a measured length may sit from the expected one: mp3 framing (1152 samples, ~26 ms) and encoder delay.
_TOLERANCE_SEC = 0.1


def _encode(dest: Path) -> None:
    argv = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={_SOURCE_SEC}:sample_rate={_RATE}",
        "-ac",
        "1",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "128k",
        "-write_xing",
        "0",
        str(dest),
    ]
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603 -- fixed argv, a test fixture
    if proc.returncode != 0:  # pragma: no cover - a broken fixture, not a tested path
        msg = f"fixture ffmpeg failed (exit {proc.returncode}): {proc.stderr.strip()}"
        raise RuntimeError(msg)


@pytest.fixture
def intact_mp3(tmp_path: Path) -> Path:
    dest = tmp_path / "intact.mp3"
    _encode(dest)
    return dest


@pytest.fixture
def truncated_mp3(intact_mp3: Path, tmp_path: Path) -> Path:
    """The intact file with every byte past the first quarter zeroed: same size, so the same estimate."""
    data = intact_mp3.read_bytes()
    cut = len(data) // 4
    dest = tmp_path / "truncated.mp3"
    dest.write_bytes(data[:cut] + bytes(len(data) - cut))
    return dest


def _decoded_sec(path: Path) -> float:
    import essentia.standard as es

    return len(es.MonoLoader(filename=str(path), sampleRate=_RATE)()) / _RATE


def _analyze(path: Path, tmp_path: Path) -> dict[str, Any]:
    return analyze_file(str(path), str(tmp_path / "no-models"), fine_window_sec=_FINE_SEC, coarse_window_sec=_COARSE_SEC, fine_min_sec=_FINE_MIN_SEC)


def test_the_fixture_is_estimated_at_its_full_length_and_decodes_a_quarter_of_it(truncated_mp3: Path) -> None:
    """The fixture has the production shape, read by the two real duration sources and the real decoder."""
    probed = _probe_duration_sec(str(truncated_mp3))
    tagged = extract_tags(str(truncated_mp3)).duration
    decoded = _decoded_sec(truncated_mp3)

    assert probed == pytest.approx(_SOURCE_SEC, abs=_TOLERANCE_SEC), "ffprobe estimates the full length from the size"
    assert tagged == pytest.approx(_SOURCE_SEC, abs=_TOLERANCE_SEC), "mutagen (metadata.duration) estimates it too"
    assert decoded < probed / 2, f"real essentia decodes {decoded:.2f} s of a file probed at {probed:.2f} s"


def test_analysis_counts_its_windows_over_the_audio_that_decodes(truncated_mp3: Path, tmp_path: Path) -> None:
    decoded = _decoded_sec(truncated_mp3)
    probed = _probe_duration_sec(str(truncated_mp3))

    result = _analyze(truncated_mp3, tmp_path)

    assert result["decodable_duration_sec"] == pytest.approx(decoded, abs=_TOLERANCE_SEC)
    assert result["probed_duration_sec"] == pytest.approx(probed, abs=1e-6), "the estimate is kept beside it, not replaced"
    expected_fine = len(_iter_windows(result["decodable_duration_sec"], _FINE_SEC, _FINE_MIN_SEC, drop_short_trailing=True))
    expected_coarse = len(_iter_windows(result["decodable_duration_sec"], _COARSE_SEC, 0, drop_short_trailing=False))
    assert result["fine_windows_total"] == expected_fine
    assert result["fine_windows_analyzed"] == expected_fine, "every fine window over the real audio is analyzed: none counted failed"
    assert result["coarse_windows_total"] == expected_coarse
    assert all(w["end_sec"] <= result["decodable_duration_sec"] + _TOLERANCE_SEC for w in result["windows"])


def test_the_coarse_tier_never_asks_for_audio_past_the_decodable_end(truncated_mp3: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The dead tail is found by the fine tier; the coarse tier does not decode it a second time."""
    real_decode = analysis_mod._decode_windows
    asked: list[tuple[int, float]] = []

    def spy(path: str, rate: int, spans: list[tuple[int, float, float]], on_skip: Any, **kwargs: Any) -> dict[int, Any]:
        asked.extend((rate, end) for _idx, _start, end in spans)
        return real_decode(path, rate, spans, on_skip, **kwargs)

    monkeypatch.setattr(analysis_mod, "_decode_windows", spy)
    result = _analyze(truncated_mp3, tmp_path)

    coarse_ends = [end for rate, end in asked if rate != _RATE]
    assert coarse_ends, "the coarse tier ran"
    assert max(coarse_ends) <= result["decodable_duration_sec"] + 1e-6


def test_a_file_that_decodes_to_its_end_is_analyzed_exactly_as_before(intact_mp3: Path, tmp_path: Path) -> None:
    """Control: the same encoding intact. Its duration is a bitrate estimate as well, and nothing about it changes."""
    probed = _probe_duration_sec(str(intact_mp3))

    result = _analyze(intact_mp3, tmp_path)

    assert "decodable_duration_sec" not in result
    assert "probed_duration_sec" not in result
    assert result["fine_windows_total"] == len(_iter_windows(probed, _FINE_SEC, _FINE_MIN_SEC, drop_short_trailing=True))
    assert result["fine_windows_analyzed"] == result["fine_windows_total"]
    assert result["coarse_windows_total"] == len(_iter_windows(probed, _COARSE_SEC, 0, drop_short_trailing=False))
