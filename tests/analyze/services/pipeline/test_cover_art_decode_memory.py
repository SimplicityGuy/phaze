"""A file with embedded cover art must not grow the process with every decode pass.

essentia's ``AudioLoader`` skips the packets of every stream it did not select without releasing them, so a
decode of a file that still carries an ``attached_pic`` stream leaks about the art's size. Analysis re-opens the
file for every fine, coarse and re-track chunk (``MonoLoader`` cannot seek), so the leak is art size x passes:
duration-linear. These tests run REAL essentia (never a mock: a mocked loader has no packets to leak) over the
path ``extract_audio_track`` hands analysis, and assert the whole-process peak stays flat across passes.

Synthetic audio only. Measured without the fix on macOS (essentia 2.1b6.dev1438, phys_footprint) and in the deployed Linux image:
about +8 MB per pass for an 8.5 MB art file, against about +0.02 for the same audio without art.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from phaze.services.video_audio import extract_audio_track


if TYPE_CHECKING:
    from pathlib import Path


pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg/ffprobe not installed on this runner"
)

_ART_MB = 8
_AUDIO_SEC = 10
_WARMUP_PASSES = 2
_MEASURED_PASSES = 8
# The leak is ~_ART_MB per pass, so _MEASURED_PASSES passes without the fix grow ~64 MB; allocator noise is a few MB.
_TOLERANCE_MB = 16.0


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True, capture_output=True)  # noqa: S603, S607


def _make_mp3_with_art(tmp_path: Path, ext: str = "mp3", codec: str = "libmp3lame") -> str:
    """An mp3 carrying an incompressible ``_ART_MB`` attached_pic (a raw BMP of random bytes)."""
    side = int((_ART_MB * 1024 * 1024 / 3) ** 0.5)
    pixels = side * side * 3
    header = b"BM" + (54 + pixels).to_bytes(4, "little") + bytes(4) + (54).to_bytes(4, "little")
    dib = (40).to_bytes(4, "little") + side.to_bytes(4, "little") * 2 + (1).to_bytes(2, "little") + (24).to_bytes(2, "little") + bytes(24)
    cover = tmp_path / "cover.bmp"
    cover.write_bytes(header + dib + os.urandom(pixels))
    dest = tmp_path / f"with_art.{ext}"
    _ffmpeg(
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={_AUDIO_SEC}", "-i", str(cover),
        "-map", "0:a", "-map", "1:v", "-c:a", codec, "-c:v", "mjpeg" if ext != "mp3" else "copy", "-id3v2_version", "3", "-disposition:v:0", "attached_pic",
        str(dest),
    )  # fmt: skip
    cover.unlink()
    return str(dest)


# Run in a FRESH interpreter, and measure the process's CURRENT footprint, never a lifetime peak. ``ru_maxrss`` is a high-water mark and is NOT
# reliable: on the Linux CI runner it read a constant ~995 MB on every pass, and on macOS it pinned at ~243 MB (set by import-time/first-pass transients)
# for the first ~9 passes, hiding +8 MB/pass of real growth. The leaked packets are live memory, so the current figure is the right quantity:
# Linux reads /proc/self/statm; macOS reads ``ri_phys_footprint`` from ``proc_pid_rusage`` (what Activity Monitor calls "Memory"; measured +8.1 MB/pass
# on the unstripped file and +0.1 flat on the stripped one). macOS ``ri_resident_size`` is NOT used: it swings by tens of MB as the VM compresses/swaps.
_CHILD = """
import json, os, resource, sys
import essentia.standard as es
path, warmup, measured = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
def peak_mb():
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024
def darwin_footprint_mb():
    import ctypes, ctypes.util
    class RU(ctypes.Structure):
        _fields_ = [("ri_uuid", ctypes.c_ubyte * 16)] + [(n, ctypes.c_uint64) for n in (
            "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups", "ri_pageins", "ri_wired_size",
            "ri_resident_size", "ri_phys_footprint", "ri_proc_start_abstime", "ri_proc_exit_abstime")]
    info = RU()
    if ctypes.CDLL(ctypes.util.find_library("proc")).proc_pid_rusage(os.getpid(), 0, ctypes.byref(info)) != 0:
        raise OSError("proc_pid_rusage failed")
    return info.ri_phys_footprint / 1048576
def current_mb():
    if sys.platform == "darwin":
        return darwin_footprint_mb()
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * resource.getpagesize() / 1048576
series = []
for i in range(warmup + measured):
    es.MonoLoader(filename=path, sampleRate=16000)()
    series.append([round(peak_mb(), 1), round(current_mb(), 1)])
print(json.dumps({"growth": series[-1][1] - series[warmup - 1][1], "series": series, "essentia": es.__file__}))
"""


def _describe(path: str) -> str:
    """What the fixture really is, for a failure message: ffprobe's streams and the ffmpeg that built it."""
    probe = subprocess.run(  # noqa: S603
        ["ffprobe", "-v", "error", "-show_entries", "stream=index,codec_name,codec_type:stream_disposition=attached_pic", "-of", "compact", path],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    version = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, check=False).stdout.splitlines()[:1]  # noqa: S607
    return f"{os.stat(path).st_size} bytes; streams {probe}; {version}"  # noqa: PTH116


def _growth_over_passes_mb(path: str) -> float:
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _CHILD, path, str(_WARMUP_PASSES), str(_MEASURED_PASSES)], check=True, capture_output=True, text=True
    )
    result = json.loads(out.stdout.strip().splitlines()[-1])
    _LAST_RUN[path] = f"[peak, current] MB per pass {result['series']}; {_describe(path)}"
    return float(result["growth"])


_LAST_RUN: dict[str, str] = {}


async def test_the_path_analysis_decodes_does_not_grow_with_decode_passes(tmp_path: Path) -> None:
    """Decode the file ``extract_audio_track`` hands analysis, N times, with real essentia: flat within tolerance."""
    src = _make_mp3_with_art(tmp_path)

    source = await extract_audio_track(src, scratch_dir=tmp_path)

    growth = _growth_over_passes_mb(source.analysis_path)
    assert growth < _TOLERANCE_MB, (
        f"RSS grew {growth:.1f} MB over {_MEASURED_PASSES} passes: the cover art is still reaching essentia: {_LAST_RUN[source.analysis_path]}"
    )


async def test_the_harness_detects_the_leak_when_art_reaches_essentia(tmp_path: Path) -> None:
    """The control: the SAME measurement over the unstripped file does grow, so the test above can fail."""
    src = _make_mp3_with_art(tmp_path)

    growth = _growth_over_passes_mb(src)

    assert growth > _TOLERANCE_MB, f"the unstripped file grew only {growth:.1f} MB: this environment no longer reproduces the leak: {_LAST_RUN[src]}"


@pytest.mark.parametrize(("ext", "codec"), [("mp3", "libmp3lame"), ("m4a", "aac"), ("flac", "flac")])
async def test_stripping_the_art_leaves_the_decoded_audio_identical(tmp_path: Path, ext: str, codec: str) -> None:
    """Window results come from the decoded samples, so the stripped file must decode to the SAME samples as the original.

    A Matroska copy would not: it drops the gapless trim of an mp3 (~25 ms longer) and the priming of an m4a, so the strip keeps the container.
    """
    import essentia.standard as es
    import numpy as np

    src = _make_mp3_with_art(tmp_path, ext, codec)
    source = await extract_audio_track(src, scratch_dir=tmp_path)

    assert source.analysis_path.endswith(f".{ext}")
    original = es.MonoLoader(filename=src, sampleRate=16000)()
    stripped = es.MonoLoader(filename=source.analysis_path, sampleRate=16000)()

    assert len(stripped) == len(original)
    assert np.array_equal(stripped, original)
