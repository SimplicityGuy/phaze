"""phaze-evt9d: audio essentia cannot decode is analyzed by transcoding it to FLAC first.

**The bug.** The Linux x86_64 essentia wheels (2.1b6.dev1438, the build CI and the amd64 images
run) have no Opus decoder. Handed an Opus stream, essentia's ``AudioLoader`` throws ``Unsupported
codec`` before initialising its ``AVPacket`` and its destructor frees that uninitialised packet:
the streaming ``MonoLoader`` the analysis decode uses dies with SIGSEGV/SIGABRT, which Python
cannot catch (phaze-j4xxl, upstream MTG/essentia#1568). Both shapes the pipeline produced reached
it: a bare ``.opus`` took the skip branch as it lies, and an Opus track in a video was
stream-copied into ``.mka`` with its codec intact.

**Why these tests run essentia in a subprocess.** The decode that crashes is the REAL analysis
child (``python -m phaze.analysis_child``, through the real ``run_analysis_subprocess``), so a
native abort fails the test as an ``AnalysisSubprocessError`` instead of killing pytest.

**Where they discriminate.** Only where the installed essentia lacks the codec. The macOS arm64
wheel decodes Opus, so on a Mac the pre-fix code also analyzes these files and the
discriminating test SKIPS, saying so; it is discriminating on Linux x86_64 (CI). Measured there
(linux/amd64 container, the wheel above, Debian ffmpeg 7.1.5, 2026-11-29): with the pre-fix
``video_audio.py`` all four cases fail with the analysis child exiting -11 (SIGSEGV) or -6 (SIGABRT)
without a result; with the fix, all pass. The ``forced`` variant makes the transcode branch run on every platform by declaring
Opus undecodable, so the FLAC it produces is analyzed by real essentia everywhere; it proves the
new path works, not that the old one was broken.

Fixtures are synthetic sines made by real ffmpeg at test time; no committed audio.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import struct
import subprocess
from typing import Any
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from phaze.services.analysis_exec import run_analysis_subprocess
import phaze.services.video_audio as video_audio
from phaze.services.video_audio import extract_audio_track


_HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _encoders() -> str:
    if not _HAS_FFMPEG:
        return ""
    # Fixed argv, no shell (a test fixture).
    return subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-encoders"], capture_output=True, text=True, check=False).stdout  # noqa: S607


_ENCODERS = _encoders()
_HAS_LIBOPUS = " libopus " in _ENCODERS
_HAS_VP9 = " libvpx-vp9 " in _ENCODERS

pytestmark = pytest.mark.skipif(not (_HAS_FFMPEG and _HAS_LIBOPUS), reason="ffmpeg/ffprobe with the libopus encoder is not installed on this runner")

# Long enough for several 5 s fine windows, short enough to stay cheap through the real child.
_FIXTURE_SEC = 12
_FINE_WINDOW_SEC = 5


def _run_ffmpeg(*args: str) -> None:
    proc = subprocess.run(["ffmpeg", "-y", "-v", "error", *args], capture_output=True, text=True, check=False)  # noqa: S603, S607
    if proc.returncode != 0:  # pragma: no cover - a broken fixture, not a tested path
        msg = f"fixture ffmpeg failed (exit {proc.returncode}): {proc.stderr.strip()}"
        raise RuntimeError(msg)


def _sine(seconds: int = _FIXTURE_SEC) -> list[str]:
    return ["-f", "lavfi", "-i", f"sine=frequency=220:duration={seconds}"]


def _video(seconds: int = _FIXTURE_SEC) -> list[str]:
    return ["-f", "lavfi", "-i", f"testsrc=size=160x120:rate=10:duration={seconds}"]


def _make_opus_file(tmp_path: Path) -> str:
    """A bare Ogg Opus ``.opus``: the 587-file ``opus`` group in the corpus."""
    dest = tmp_path / "set.opus"
    _run_ffmpeg(*_sine(), "-c:a", "libopus", "-b:a", "48k", str(dest))
    return str(dest)


def _make_opus_in_mka(tmp_path: Path) -> str:
    """Audio-only Matroska carrying Opus: the exact intermediate the old stream copy produced."""
    dest = tmp_path / "set.mka"
    _run_ffmpeg(*_sine(), "-c:a", "libopus", "-b:a", "48k", str(dest))
    return str(dest)


def _make_opus_in_mp4(tmp_path: Path) -> str:
    """An MP4 with a real video track and an Opus audio track (extracted, not skipped)."""
    dest = tmp_path / "set.mp4"
    _run_ffmpeg(*_video(), *_sine(), "-c:v", "mpeg4", "-c:a", "libopus", "-b:a", "48k", "-shortest", str(dest))
    return str(dest)


def _make_opus_in_webm(tmp_path: Path) -> str:
    """VP9 + Opus WebM: the corpus's ``webm`` group, where 122 of 153 analyses died in the child."""
    dest = tmp_path / "set.webm"
    _run_ffmpeg(*_video(), *_sine(), "-c:v", "libvpx-vp9", "-deadline", "realtime", "-c:a", "libopus", "-b:a", "48k", "-shortest", str(dest))
    return str(dest)


_SHAPES = [
    pytest.param(_make_opus_file, True, id="opus_file"),
    pytest.param(_make_opus_in_mka, True, id="opus_in_mka"),
    pytest.param(_make_opus_in_mp4, False, id="opus_in_mp4"),
    pytest.param(_make_opus_in_webm, False, id="opus_in_webm", marks=pytest.mark.skipif(not _HAS_VP9, reason="no libvpx-vp9 encoder")),
]


def _installed_essentia_decodes_opus() -> bool:
    """Ask the installed essentia directly (in this process, which may load it)."""
    from phaze.services.analysis_probe import decodable_codecs

    return decodable_codecs(["opus"])["opus"]


@pytest.fixture
def opus_undecodable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Declare Opus undecodable to ``extract_audio_track``, whatever the installed essentia says."""

    async def _decodes(codec_name: str | None) -> bool | None:
        return None if codec_name is None else codec_name != "opus"

    monkeypatch.setattr(video_audio, "essentia_decodes", _decodes)


async def _analyze_like_a_lane(source: str, tmp_path: Path) -> tuple[dict[str, Any], str]:
    """Extraction then the REAL analysis child, exactly the two calls both lanes make.

    No models are shipped to the test suite, so the coarse tier's windows fail and are skipped
    (per-window isolation); the FINE windows are real essentia BPM/key over real decoded audio.
    """
    scratch = tmp_path / "scratch"
    audio = await extract_audio_track(source, scratch_dir=scratch)
    try:
        result = await run_analysis_subprocess(
            audio.analysis_path, str(tmp_path / "no-models"), fine_window_sec=_FINE_WINDOW_SEC, fine_min_sec=1, coarse_window_sec=_FIXTURE_SEC
        )
    finally:
        if audio.cleanup_path is not None:
            Path(audio.cleanup_path).unlink(missing_ok=True)
    return result, audio.analysis_path


def _assert_analyzed_every_fine_window(result: dict[str, Any]) -> None:
    from phaze.services.analysis import _iter_windows

    natural = _iter_windows(_FIXTURE_SEC, _FINE_WINDOW_SEC, 1, drop_short_trailing=True)
    assert len(natural) >= 2
    # The probed duration of a lossy transcode moves by milliseconds, never by a whole window.
    assert result["fine_windows_total"] == len(natural), "the transcode must keep the file's duration"
    assert result["fine_windows_analyzed"] == result["fine_windows_total"], "every natural fine window must be analyzed"
    fine = [w for w in result["windows"] if w["tier"] == "fine"]
    assert len(fine) == result["fine_windows_analyzed"], "the result must carry every analysed fine window"
    # The key is the measurement a 5 s synthetic window supports (RhythmExtractor reports zero beat
    # confidence on it, so bpm is legitimately None); an empty or silent buffer yields no key at all.
    # The fixture is a 220 Hz sine: A.
    assert {w["musical_key"].split()[0] for w in fine} == {"A"}, f"each fine window must carry a real key measurement: {fine}"


# Acceptance 1: Opus is ANALYZED, through the real child


@pytest.mark.parametrize(("builder", "_plain"), _SHAPES)
async def test_opus_audio_is_analyzed_through_the_real_child_where_essentia_lacks_opus(tmp_path: Path, builder: Any, _plain: bool) -> None:
    """THE discriminating test. Real probe, real extraction, real analysis child.

    Pre-fix on Linux x86_64 the child dies natively (exit -11 or -6) on every shape here, so
    ``run_analysis_subprocess`` raises and this fails. Post-fix the probe reports Opus
    undecodable, the track is transcoded to FLAC in scratch, and the FLAC is analyzed.
    """
    if _installed_essentia_decodes_opus():
        pytest.skip(
            "NOT DISCRIMINATING HERE: the installed essentia decodes Opus natively (e.g. the macOS arm64 wheel), so the "
            "pre-fix code analyzes this file too. This test discriminates where the wheel lacks Opus (Linux x86_64 CI); "
            "the forced variant below exercises the transcode path on this platform."
        )
    source = builder(tmp_path)

    result, analysis_path = await _analyze_like_a_lane(source, tmp_path)

    assert analysis_path.endswith(".flac"), "an Opus track must reach essentia as FLAC, never as Opus"
    _assert_analyzed_every_fine_window(result)


@pytest.mark.usefixtures("opus_undecodable")
@pytest.mark.parametrize(("builder", "_plain"), _SHAPES)
async def test_forced_transcode_of_opus_is_analyzed_by_real_essentia_on_every_platform(tmp_path: Path, builder: Any, _plain: bool) -> None:
    """The transcode branch's output, analyzed by real essentia, on every platform (incl. macOS)."""
    source = builder(tmp_path)

    result, analysis_path = await _analyze_like_a_lane(source, tmp_path)

    assert analysis_path.endswith(".flac")
    _assert_analyzed_every_fine_window(result)


@pytest.mark.usefixtures("opus_undecodable")
@pytest.mark.parametrize(("builder", "plain"), _SHAPES)
async def test_the_transcode_is_a_real_flac_file_in_scratch_and_the_input_survives(tmp_path: Path, builder: Any, plain: bool) -> None:
    """D-07: the transcode lands in a FILE in scratch (never memory), keeps the duration, and is owned by the caller."""
    source = builder(tmp_path)
    scratch = tmp_path / "scratch"

    audio = await extract_audio_track(source, scratch_dir=scratch)
    try:
        assert audio.cleanup_path == audio.analysis_path
        assert Path(audio.analysis_path).parent == scratch
        streams = await video_audio.probe_container_streams(audio.analysis_path)
        assert [(s["codec_type"], s["codec_name"]) for s in streams] == [("audio", "flac")]
        from phaze.services.analysis import _probe_duration_sec

        assert abs(_probe_duration_sec(audio.analysis_path) - _FIXTURE_SEC) < 1.0
    finally:
        Path(audio.analysis_path).unlink(missing_ok=True)
    assert Path(source).exists(), "the input must never be deleted -- on the local lane it is the archive original"
    assert plain or Path(source).suffix in {".mp4", ".webm"}


# The probe asks the INSTALLED essentia, and the subprocess answer matches the library's own


async def test_the_subprocess_probe_agrees_with_the_installed_essentia(monkeypatch: pytest.MonkeyPatch) -> None:
    from phaze.services.analysis_probe import decodable_codecs

    monkeypatch.setattr(video_audio, "_ESSENTIA_DECODER_VERDICTS", {})
    names = ["opus", "flac", "mp3", "aac", "vorbis", "pcm_s16le", "no_such_codec_phaze"]

    in_process = decodable_codecs(names)
    via_subprocess = {name: await video_audio.essentia_decodes(name) for name in names}

    assert via_subprocess == in_process
    # The codecs the corpus is overwhelmingly made of are decodable on every build phaze runs.
    assert {name: in_process[name] for name in ("flac", "mp3", "aac", "vorbis", "pcm_s16le")} == dict.fromkeys(
        ("flac", "mp3", "aac", "vorbis", "pcm_s16le"), True
    )
    assert in_process["no_such_codec_phaze"] is False


def test_the_probe_module_prints_one_protocol_line(capsys: pytest.CaptureFixture[str]) -> None:
    from phaze.services.analysis_probe import DECODER_PROTOCOL_PREFIX as PROTOCOL_PREFIX, main

    assert main(["flac", "no_such_codec_phaze"]) == 0

    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith(PROTOCOL_PREFIX)]
    assert lines == [PROTOCOL_PREFIX + '{"flac": true, "no_such_codec_phaze": false}']


# Acceptance 3: undecodable even after transcoding -> a typed failure naming the codec


def _ogg_crc(data: bytes) -> int:
    """The Ogg page checksum: CRC-32, polynomial 0x04C11DB7, no reflection, zero init and xor."""
    crc = 0
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else crc << 1
        crc &= 0xFFFFFFFF
    return crc


def _make_opus_with_garbage_packets(tmp_path: Path) -> str:
    """A real Ogg Opus whose headers are intact and whose every audio packet is invalid.

    ffprobe reads it as ``opus`` (mono, 48 kHz), so it reaches the codec decision like any Opus
    file; ffmpeg then cannot decode a single packet and exits non-zero (measured: exit 69,
    "Decode error rate 1 exceeds maximum", ffmpeg 7.1.5 and 9.1). Every audio byte becomes 0xFF,
    a TOC whose frame-count byte claims 63 frames; page checksums are recomputed so the
    container itself stays valid.
    """
    good = Path(_make_opus_file(tmp_path)).read_bytes()
    out = bytearray()
    pos = page = 0
    while pos < len(good):
        assert good[pos : pos + 4] == b"OggS"
        segments = good[pos + 27 : pos + 27 + good[pos + 26]]
        header_len, body_len = 27 + len(segments), sum(segments)
        chunk = bytearray(good[pos : pos + header_len + body_len])
        if page >= 2:  # pages 0 and 1 are OpusHead and OpusTags
            chunk[header_len:] = b"\xff" * body_len
        chunk[22:26] = b"\0\0\0\0"
        chunk[22:26] = struct.pack("<I", _ogg_crc(bytes(chunk)))
        out += chunk
        pos += header_len + body_len
        page += 1
    dest = tmp_path / "garbage.opus"
    dest.write_bytes(bytes(out))
    return str(dest)


@pytest.mark.usefixtures("opus_undecodable")
async def test_opus_that_ffmpeg_cannot_decode_either_fails_typed_naming_the_codec(tmp_path: Path) -> None:
    source = _make_opus_with_garbage_packets(tmp_path)
    scratch = tmp_path / "scratch"

    with pytest.raises(video_audio.UndecodableAudioError, match=r"audio codec 'opus' cannot be decoded by the installed essentia") as caught:
        await extract_audio_track(source, scratch_dir=scratch)

    assert caught.value.codec == "opus"
    assert list(scratch.iterdir()) == [], "the failed transcode's output must be deleted"


@pytest.mark.usefixtures("opus_undecodable")
async def test_the_local_lane_stores_the_typed_failure_and_never_starts_essentia(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, job_env: dict
) -> None:
    """Durable: ``process_file`` reports a terminal failure naming the codec; no analysis child runs."""
    import phaze.tasks.functions as functions

    source = _make_opus_with_garbage_packets(tmp_path)
    child = AsyncMock(side_effect=AssertionError("essentia must never be handed an undecodable codec"))
    monkeypatch.setattr(functions, "run_analysis_subprocess", child)
    api = AsyncMock()
    api.report_analysis_failed = AsyncMock(return_value=MagicMock())

    result = await functions.process_file(
        {"api_client": api},
        file_id=str(uuid.uuid4()),
        original_path=source,
        file_type="opus",
        agent_id="test-agent",
        models_path=job_env["models_dir"],
    )

    assert result["status"] == "analysis_failed"
    child.assert_not_called()
    failure = api.report_analysis_failed.await_args.args[1]
    assert failure.reason == "error"
    assert "audio codec 'opus' cannot be decoded by the installed essentia" in failure.error


# Acceptance 5: live PCM stays chunk-bounded on a MULTI-HOUR transcoded input
#
# The default-suite guard is ``test_analysis_streaming_decode.py::
# test_repeated_gated_chunk_decodes_do_not_grow_peak_rss[transcoded_long_audio]``: the D-09
# retention guard, run on this path's FLAC (it fails at 473.8 MiB of growth against its 150 MiB
# budget with the D-09 disconnect disabled, measured on macOS arm64). It decodes 130 s of audio.
# The test below is the literal multi-hour check. A single chunk decode streams up to the whole
# file through essentia's network (``MonoLoader`` cannot seek), measured at 92 s to 258 s per
# decode of a 2 h file on an M-series Mac, so it is opt-in rather than part of every gate:
# ``PHAZE_TEST_MULTI_HOUR_AUDIO=1 uv run pytest <this file> -k multi_hour``.

_MULTI_HOUR_ENV = "PHAZE_TEST_MULTI_HOUR_AUDIO"
_MULTI_HOUR_SEC = 2 * 3600
# The same unit and budget as the D-09 guard: what one decode may legitimately add over another.
_CHUNK_PEAK_BUDGET_BYTES = 150 * 1024 * 1024

# One chunk of the FINE tier, decoded exactly as analyze_file decodes it (same window geometry
# from its own defaults, same chunking, same stop gate), in a fresh interpreter whose own peak RSS
# is the measurement. A per-process peak is reproducible; an in-process high-water mark is not.
_CHUNK_PEAK_SCRIPT = """
import inspect, json, resource, sys
from phaze.services import analysis as a
path, position = sys.argv[1], int(sys.argv[2])
defaults = inspect.signature(a.analyze_file).parameters
windows = a._iter_windows(a._probe_duration_sec(path), defaults["fine_window_sec"].default, defaults["fine_min_sec"].default, drop_short_trailing=True)
chunks = a._chunked(windows, a._FINE_CHUNK_WINDOWS)
position %= len(chunks)
decoded = a._decode_windows(path, a._FINE_SAMPLE_RATE, chunks[position], lambda *_a: None, stop_at_sec=a._chunk_stop_sec(chunks, position))
raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
print(json.dumps({"chunks": len(chunks), "windows": len(chunks[position]), "decoded": len(decoded), "peak": raw if sys.platform == "darwin" else raw * 1024}))
"""


def _chunk_peak(path: str, position: int) -> dict[str, int]:
    import json
    import sys

    proc = subprocess.run([sys.executable, "-c", _CHUNK_PEAK_SCRIPT, path, str(position)], capture_output=True, text=True, check=False)  # noqa: S603
    assert proc.returncode == 0, f"chunk decode exited {proc.returncode}: {proc.stderr[-2000:]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not os.environ.get(_MULTI_HOUR_ENV), reason=f"multi-hour decode takes minutes; set {_MULTI_HOUR_ENV}=1 to run it")
@pytest.mark.usefixtures("opus_undecodable")
async def test_multi_hour_transcoded_opus_keeps_live_pcm_chunk_bounded(tmp_path: Path) -> None:
    """The LAST fine chunk of a 2 h transcoded Opus streams the whole file and must peak like the FIRST.

    If the transcoded path held more than a chunk of PCM (a whole-file decode, a transcode into
    memory), the last chunk would carry the other ~1.5 h with it: ~0.95 GB of float32 at 44.1 kHz.
    """
    source = tmp_path / "long.opus"
    _run_ffmpeg(*_sine(_MULTI_HOUR_SEC), "-c:a", "libopus", "-b:a", "16k", str(source))
    audio = await extract_audio_track(str(source), scratch_dir=tmp_path / "scratch")
    try:
        assert audio.analysis_path.endswith(".flac")
        first = _chunk_peak(audio.analysis_path, 0)
        last = _chunk_peak(audio.analysis_path, -1)
    finally:
        Path(audio.analysis_path).unlink(missing_ok=True)

    assert first["chunks"] >= 4, f"a {_MULTI_HOUR_SEC} s input must span several fine chunks: {first}"
    assert first["decoded"] == first["windows"] and last["decoded"] == last["windows"]
    grew = last["peak"] - first["peak"]
    assert grew < _CHUNK_PEAK_BUDGET_BYTES, (
        f"the last fine chunk peaked {grew / 2**20:.1f} MiB above the first (budget {_CHUNK_PEAK_BUDGET_BYTES / 2**20:.0f} MiB): "
        f"live PCM is not bounded by the chunk on the transcoded path. first={first} last={last}"
    )
