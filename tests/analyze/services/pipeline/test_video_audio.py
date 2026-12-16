"""Tests for pre-analysis audio-track extraction (phaze-3ea41).

Every test mocks ``asyncio.create_subprocess_exec`` directly (the ``tests/analyze/core/
test_push_pipeline.py`` convention) rather than requiring a real ``ffmpeg``/``ffprobe`` binary,
so this module's control-flow (track selection, error mapping, heartbeat throttling, cleanup)
is exercised deterministically regardless of what is installed on the runner. A handful of
``skipif``-guarded tests at the bottom additionally exercise the REAL binaries end-to-end
(synthetic ``lavfi`` sources -- no fixture files, no local identifiers) for genuine black-box
confidence in the argv shape when ``ffmpeg``/``ffprobe`` are available.

Review correction (phaze-3ea41, round 2): the ten near-identical ``_fake_exec`` closures a
first draft repeated per-test are collapsed into the ``make_fake_exec`` factory fixture below.

phaze-l832u adds the already-plain-audio SKIP branch and, with it, the ownership invariant
this module's last section exists for: ``cleanup_path`` is NEVER the input path. Two things
follow for the fixtures. The probe now reads the WHOLE container, so a fixture's stream list
has to say what else is in there — ``make_fake_exec``'s ``other_streams`` defaults to a real
video track, which is what every pre-existing test here was always describing. And a test that
wants the SKIP branch says so explicitly with ``other_streams=[]``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import sys
from typing import Any

import pytest

import phaze.services.video_audio as video_audio
from phaze.services.video_audio import (
    AudioExtractionError,
    AudioSource,
    NoAudioTrackError,
    UndecodableAudioError,
    _is_already_plain_audio,
    _select_track,
    extract_audio_track,
    probe_container_streams,
)


# phaze-l832u: the probe now reads the WHOLE container, so a fixture's stream list has to say
# what else is in there. This is the "real video track" every fixture below carries by default
# -- the shape that must still be EXTRACTED, which is what every phaze-3ea41 test was written
# against (a video container) even though its fixture only listed the audio side of it.
_VIDEO_TRACK = {"index": 0, "codec_name": "h264", "codec_type": "video", "disposition": {"default": 1, "attached_pic": 0}}
# Embedded cover art: a "video" stream that is a single still frame in the tag payload. NOT a
# video track, and ubiquitous in the real corpus (see _is_already_plain_audio).
_COVER_ART = {"index": 1, "codec_name": "mjpeg", "codec_type": "video", "disposition": {"default": 0, "attached_pic": 1}}


# Fakes


class _FakeCommunicateProc:
    """Stand-in for the ffprobe call, which uses ``communicate()`` (push.py convention)."""

    def __init__(self, returncode: int, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        return (self._stdout, self._stderr)

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return self.returncode


class _FakeStream:
    """Minimal async-iterable stand-in for ``proc.stdout``/``proc.stderr``."""

    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    def __aiter__(self) -> _FakeStream:
        return self

    async def __anext__(self) -> bytes:
        if not self._lines:
            raise StopAsyncIteration
        return self._lines.pop(0)


class _FakeStreamProc:
    """Stand-in for the ffmpeg extraction call, which streams stdout/stderr line-by-line."""

    def __init__(self, returncode: int, stdout_lines: list[bytes] | None = None, stderr_lines: list[bytes] | None = None) -> None:
        self._final_returncode = returncode
        self.returncode: int | None = None
        self.stdout = _FakeStream(stdout_lines or [])
        self.stderr = _FakeStream(stderr_lines or [])
        self.killed = False

    def kill(self) -> None:
        self.killed = True
        self.returncode = self._final_returncode

    async def wait(self) -> int:
        self.returncode = self._final_returncode
        return self._final_returncode


def _probe_json(streams: list[dict[str, Any]]) -> bytes:
    return json.dumps({"streams": streams}).encode()


def _video_container_json(audio_streams: list[dict[str, Any]]) -> bytes:
    """ffprobe JSON for a VIDEO container carrying ``audio_streams`` (phaze-l832u).

    The probe reads the whole container now, so a fixture that lists only audio describes a
    file that would take the already-plain-audio SKIP branch. Tests about the extraction
    branch state the video track explicitly -- via ``make_fake_exec``'s ``other_streams``
    default, or via this helper where the test builds its own subprocess double.
    """
    return _probe_json([_VIDEO_TRACK, *({"codec_type": "audio", "sample_rate": "48000", "channels": 2, **s} for s in audio_streams)])


def _make_fake_exec(procs: list[Any]) -> Any:
    """Return an async ``create_subprocess_exec`` replacement that yields ``procs`` in order.

    Used only by the ffprobe-only tests below (``probe_container_streams``, the no-streams case),
    which never touch ffmpeg at all -- ``make_fake_exec`` (below) is for everything that does.
    """
    remaining = list(procs)

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> Any:
        return remaining.pop(0)

    return _fake_exec


@pytest.fixture
def make_fake_exec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Factory fixture for the ffprobe+ffmpeg subprocess double pair (review correction,
    phaze-3ea41: replaces ten near-identical per-test ``_fake_exec`` closures).

    Also patches ``tempfile.gettempdir`` to ``tmp_path`` so a caller that doesn't pass an
    explicit ``scratch_dir`` still lands extraction output somewhere real and cleanable.
    Returns a factory: ``make_fake_exec(streams, **ffmpeg_opts) -> extract_proc``. Every call
    the double receives (ffprobe AND ffmpeg alike, as ``(args, kwargs)`` tuples) is recorded on
    ``make_fake_exec.calls`` for argv-shape assertions.
    """

    def _factory(
        streams: list[dict[str, Any]],
        *,
        other_streams: list[dict[str, Any]] | None = None,
        ffmpeg_returncode: int = 0,
        ffmpeg_stdout_lines: list[bytes] | None = None,
        ffmpeg_stderr_lines: list[bytes] | None = None,
        ffmpeg_proc: Any = None,
        write_output: bool = True,
        missing_ffmpeg: bool = False,
    ) -> Any:
        # phaze-l832u: ``streams`` describes the AUDIO side (its historical meaning, and what
        # the old ``-select_streams a`` probe returned); ``other_streams`` is everything else in
        # the container, defaulting to one real video track so a fixture that says nothing about
        # it describes a VIDEO CONTAINER -- the shape these tests have always been about, and
        # the one that must still be extracted. Pass ``other_streams=[]`` for a bare audio file.
        others = [_VIDEO_TRACK] if other_streams is None else other_streams
        container = [*others, *({"codec_type": "audio", "sample_rate": "48000", "channels": 2, **s} for s in streams)]
        probe_proc = _FakeCommunicateProc(0, stdout=_probe_json(container))
        extract_proc = (
            ffmpeg_proc
            if ffmpeg_proc is not None
            else _FakeStreamProc(ffmpeg_returncode, stdout_lines=ffmpeg_stdout_lines, stderr_lines=ffmpeg_stderr_lines)
        )

        async def _fake_exec(*args: Any, **kwargs: Any) -> Any:
            _factory.calls.append((args, kwargs))  # type: ignore[attr-defined]
            if args[0] == "ffmpeg":
                if missing_ffmpeg:
                    raise FileNotFoundError(2, "No such file or directory", "ffmpeg")
                if write_output:
                    Path(args[-1]).write_bytes(b"fake-mka-bytes")
                return extract_proc
            return probe_proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        return extract_proc

    _factory.calls = []  # type: ignore[attr-defined]
    monkeypatch.setattr("phaze.services.video_audio.tempfile.gettempdir", lambda: str(tmp_path))
    return _factory


# Captured before the autouse fixture below replaces it, so the probe's own tests reach the real one.
_REAL_ESSENTIA_DECODES = video_audio.essentia_decodes


@pytest.fixture(autouse=True)
def undecodable_codecs(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """phaze-evt9d: which codecs the "installed essentia" cannot decode, for this module's tests.

    ``extract_audio_track`` now asks essentia, in a real subprocess, whether it can decode the
    selected codec. Every double in this module answers ``create_subprocess_exec`` with ffprobe or
    ffmpeg, so that question gets replaced here instead: empty by default (essentia decodes every
    codec, which is the world every pre-phaze-evt9d test describes), and a test that wants the
    transcode branch adds the codec. The real probe is tested on real essentia in
    ``test_undecodable_codec_transcode.py``.
    """
    undecodable: set[str] = set()

    async def _decodes(codec_name: str | None) -> bool | None:
        return None if codec_name is None else codec_name not in undecodable

    monkeypatch.setattr(video_audio, "essentia_decodes", _decodes)
    return undecodable


def _ffmpeg_argv(make_fake_exec: Any) -> tuple[Any, ...]:
    """Pull the (single) recorded ffmpeg call's argv out of ``make_fake_exec.calls``."""
    args, _kwargs = next(c for c in make_fake_exec.calls if c[0][0] == "ffmpeg")
    return args


def _ffmpeg_kwargs(make_fake_exec: Any) -> dict[str, Any]:
    _args, kwargs = next(c for c in make_fake_exec.calls if c[0][0] == "ffmpeg")
    return kwargs


# _select_track -- operator decision (phaze-3ea41), answered "Default/first track"
# 2026-08-12: prefer disposition.default, fall back to first. Question as put, and the
# label/description split it turns on, in services/video_audio.py's D-09 record 3.


def test_select_track_prefers_the_default_flagged_stream() -> None:
    streams = [
        {"index": 0, "codec_name": "aac", "disposition": {"default": 0}},
        {"index": 1, "codec_name": "ac3", "disposition": {"default": 1}},
        {"index": 2, "codec_name": "opus", "disposition": {"default": 0}},
    ]
    selected, others = _select_track(streams)
    assert selected["index"] == 1
    assert [s["index"] for s in others] == [0, 2]


def test_select_track_falls_back_to_first_when_nothing_is_default() -> None:
    streams = [
        {"index": 5, "codec_name": "aac", "disposition": {"default": 0}},
        {"index": 6, "codec_name": "ac3", "disposition": {"default": 0}},
    ]
    selected, others = _select_track(streams)
    assert selected["index"] == 5
    assert [s["index"] for s in others] == [6]


def test_select_track_falls_back_to_first_when_disposition_absent() -> None:
    """Older ffprobe/containers may omit disposition entirely -- must not raise."""
    streams = [{"index": 3, "codec_name": "mp3"}, {"index": 4, "codec_name": "flac"}]
    selected, others = _select_track(streams)
    assert selected["index"] == 3
    assert [s["index"] for s in others] == [4]


def test_select_track_single_stream_no_others() -> None:
    streams = [{"index": 0, "codec_name": "mp3", "disposition": {"default": 1}}]
    selected, others = _select_track(streams)
    assert selected["index"] == 0
    assert others == []


# probe_container_streams


async def test_probe_container_streams_returns_the_stream_list(monkeypatch: pytest.MonkeyPatch) -> None:
    streams = [{"index": 1, "codec_name": "aac", "codec_type": "audio"}]
    proc = _FakeCommunicateProc(0, stdout=_probe_json(streams))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([proc]))

    result = await probe_container_streams("/video/concert.mkv")

    assert result == streams


async def test_probe_container_streams_empty_when_no_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeCommunicateProc(0, stdout=_probe_json([]))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([proc]))

    assert await probe_container_streams("/video/silent.mkv") == []


async def test_probe_container_streams_nonzero_exit_raises_audio_extraction_error(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeCommunicateProc(1, stderr=b"Invalid data found when processing input")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([proc]))

    with pytest.raises(AudioExtractionError, match="ffprobe failed"):
        await probe_container_streams("/video/corrupt.mkv")


async def test_probe_container_streams_non_json_output_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeCommunicateProc(0, stdout=b"not json")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([proc]))

    with pytest.raises(AudioExtractionError, match="non-JSON"):
        await probe_container_streams("/video/weird.mkv")


async def test_probe_container_streams_missing_binary_raises_audio_extraction_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raise_fnf(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError(2, "No such file or directory", "ffprobe")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _raise_fnf)

    with pytest.raises(AudioExtractionError, match="ffprobe binary not found"):
        await probe_container_streams("/video/concert.mkv")


# extract_audio_track — track selection


async def test_extract_audio_track_no_streams_raises_no_audio_track_error(monkeypatch: pytest.MonkeyPatch) -> None:
    probe_proc = _FakeCommunicateProc(0, stdout=_probe_json([]))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([probe_proc]))

    with pytest.raises(NoAudioTrackError, match="no audio stream"):
        await extract_audio_track("/video/broll.mkv")


async def test_extract_audio_track_falls_back_to_first_stream_when_none_default(make_fake_exec: Any) -> None:
    """Multiple audio streams, none flagged default -> the FIRST/lowest-index one is mapped
    via ``-map 0:<index>``."""
    streams = [{"index": 2, "codec_name": "aac"}, {"index": 3, "codec_name": "ac3"}]
    make_fake_exec(streams)

    result = await extract_audio_track("/video/multi_angle.mkv")

    assert Path(result.analysis_path).exists()
    argv = _ffmpeg_argv(make_fake_exec)
    assert argv[argv.index("-map") + 1] == "0:2"
    assert argv[argv.index("-c:a") + 1] == "copy"


async def test_extract_audio_track_recovers_incomplete_audio_header(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    initial = [{"index": 0, "codec_type": "audio", "codec_name": "mp3", "channels": 0, "sample_rate": "0"}]
    recovered = [{"index": 0, "codec_type": "audio", "codec_name": "mp3", "channels": 2, "sample_rate": "44100"}]
    calls: list[tuple[Any, ...]] = []

    async def _fake_exec(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        if args[0] == "ffprobe":
            return _FakeCommunicateProc(0, stdout=_probe_json(recovered if "-probesize" in args else initial))
        Path(args[-1]).write_bytes(b"normalized audio")
        return _FakeStreamProc(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    source = tmp_path / "damaged_opening.mp3"
    source.write_bytes(b"archive bytes")

    result = await extract_audio_track(str(source), scratch_dir=tmp_path)

    assert len(calls) == 3
    assert "-probesize" not in calls[0]
    assert calls[1][calls[1].index("-probesize") + 1] == "10000000"
    assert calls[2][calls[2].index("-analyzeduration") + 1] == "60000000"
    assert calls[2][calls[2].index("-c:a") + 1] == "copy"
    assert result.cleanup_path == result.analysis_path
    assert result.analysis_path != str(source)
    assert source.read_bytes() == b"archive bytes"


async def test_extract_audio_track_unrecoverable_header_stays_terminal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    invalid = [{"index": 0, "codec_type": "audio", "codec_name": "mp3", "channels": 0, "sample_rate": "0"}]
    calls: list[tuple[Any, ...]] = []

    async def _fake_exec(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        return _FakeCommunicateProc(0, stdout=_probe_json(invalid))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    source = tmp_path / "unreadable.mp3"
    source.write_bytes(b"archive bytes")

    with pytest.raises(AudioExtractionError, match="parameters unavailable after deep probe"):
        await extract_audio_track(str(source), scratch_dir=tmp_path)

    assert len(calls) == 2
    assert list(tmp_path.iterdir()) == [source]


async def test_extract_audio_track_downmixes_selected_multichannel_stream(make_fake_exec: Any) -> None:
    streams = [
        {"index": 2, "codec_name": "aac", "channels": 2, "disposition": {"default": 0}},
        {"index": 3, "codec_name": "ac3", "channels": 6, "disposition": {"default": 1}},
    ]
    make_fake_exec(streams)

    result = await extract_audio_track("/video/concert.mkv")

    argv = _ffmpeg_argv(make_fake_exec)
    assert argv[argv.index("-map") + 1] == "0:3"
    assert argv[argv.index("-ac") + 1] == "2"
    assert argv[argv.index("-c:a") + 1] == "flac"
    assert result.cleanup_path == result.analysis_path
    assert result.analysis_path.endswith(".flac")


# phaze-evt9d: the decoder probe -- its protocol, its failure modes, its cache


@pytest.fixture
def fresh_verdicts(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool | None]:
    verdicts: dict[str, bool | None] = {}
    monkeypatch.setattr(video_audio, "_ESSENTIA_DECODER_VERDICTS", verdicts)
    return verdicts


def _probe_exec(monkeypatch: pytest.MonkeyPatch, proc: Any) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    async def _fake_exec(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        if isinstance(proc, BaseException):
            raise proc
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    return calls


def _verdict_line(payload: str) -> bytes:
    from phaze.services.analysis_probe import DECODER_PROTOCOL_PREFIX as PROTOCOL_PREFIX

    return f"2026 W tensorflow noise on stdout\n{PROTOCOL_PREFIX}{payload}\n".encode()


@pytest.mark.usefixtures("fresh_verdicts")
@pytest.mark.parametrize(("payload", "expected"), [('{"opus": false}', False), ('{"opus": true}', True)])
async def test_the_probe_reads_its_verdict_from_the_protocol_line(monkeypatch: pytest.MonkeyPatch, payload: str, expected: bool) -> None:
    calls = _probe_exec(monkeypatch, _FakeCommunicateProc(0, stdout=_verdict_line(payload)))

    assert await _REAL_ESSENTIA_DECODES("opus") is expected
    assert calls == [(sys.executable, "-m", "phaze.services.analysis_probe", "opus")], "it must ask the analysis child's own interpreter"


async def test_the_probe_runs_once_per_codec_per_process(monkeypatch: pytest.MonkeyPatch, fresh_verdicts: dict[str, bool | None]) -> None:
    calls = _probe_exec(monkeypatch, _FakeCommunicateProc(0, stdout=_verdict_line('{"opus": false}')))

    assert [await _REAL_ESSENTIA_DECODES("opus") for _ in range(3)] == [False, False, False]
    assert len(calls) == 1
    assert fresh_verdicts == {"opus": False}


@pytest.mark.usefixtures("fresh_verdicts")
@pytest.mark.parametrize(
    "proc",
    [
        _FakeCommunicateProc(1, stderr=b"ModuleNotFoundError: No module named 'essentia'"),
        _FakeCommunicateProc(0, stdout=b"no protocol line at all\n"),
        _FakeCommunicateProc(0, stdout=_verdict_line("not json")),
        _FakeCommunicateProc(0, stdout=_verdict_line('["opus"]')),
        _FakeCommunicateProc(0, stdout=_verdict_line('{"opus": "maybe"}')),
        _FakeCommunicateProc(0, stdout=_verdict_line('{"flac": true}')),
        FileNotFoundError(2, "No such file or directory"),
    ],
    ids=["nonzero_exit", "no_line", "bad_json", "not_a_dict", "not_a_bool", "other_codec", "spawn_fails"],
)
async def test_a_probe_that_cannot_answer_reports_unknown_and_logs(
    monkeypatch: pytest.MonkeyPatch, proc: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _probe_exec(monkeypatch, proc)

    assert await _REAL_ESSENTIA_DECODES("opus") is None
    assert "essentia_decoder_probe_failed" in caplog.text


async def test_no_codec_name_is_unknown_without_spawning_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _probe_exec(monkeypatch, AssertionError("must not spawn"))

    assert await _REAL_ESSENTIA_DECODES(None) is None
    assert await _REAL_ESSENTIA_DECODES("") is None
    assert calls == []


# phaze-evt9d: a codec the installed essentia cannot decode is transcoded to FLAC, never handed on


async def test_an_undecodable_plain_audio_file_is_transcoded_to_flac_not_skipped(make_fake_exec: Any, undecodable_codecs: set[str]) -> None:
    """A bare ``.opus`` used to take the skip branch and reach essentia as it lies (phaze-j4xxl)."""
    undecodable_codecs.add("opus")
    make_fake_exec([{"index": 0, "codec_name": "opus", "channels": 2}], other_streams=[])

    result = await extract_audio_track("/music/set.opus")

    argv = _ffmpeg_argv(make_fake_exec)
    assert argv[argv.index("-map") + 1] == "0:0"
    assert argv[argv.index("-c:a") + 1] == "flac"
    assert "-ac" not in argv, "a stereo track keeps its channels; only >2 channels is downmixed"
    assert result.cleanup_path == result.analysis_path != "/music/set.opus"
    assert result.analysis_path.endswith(".flac")


async def test_an_undecodable_track_in_a_video_container_is_transcoded_not_stream_copied(make_fake_exec: Any, undecodable_codecs: set[str]) -> None:
    """The video path stream-copied Opus into ``.mka``, which kept the codec and the crash."""
    undecodable_codecs.add("opus")
    make_fake_exec([{"index": 1, "codec_name": "opus", "channels": 1}])

    result = await extract_audio_track("/video/set.webm")

    argv = _ffmpeg_argv(make_fake_exec)
    assert argv[argv.index("-c:a") + 1] == "flac"
    assert "copy" not in argv
    assert result.analysis_path.endswith(".flac")


async def test_an_undecodable_multichannel_track_gets_the_downmix_argv(make_fake_exec: Any, undecodable_codecs: set[str]) -> None:
    undecodable_codecs.add("opus")
    make_fake_exec([{"index": 1, "codec_name": "opus", "channels": 6}])

    await extract_audio_track("/video/set.mkv")

    argv = list(_ffmpeg_argv(make_fake_exec))
    assert argv[argv.index("-map") + 2 :][:5] == ["-vn", "-sn", "-dn", "-ac", "2"]
    assert argv[argv.index("-c:a") + 1] == "flac"


@pytest.mark.parametrize("codec", ["mp3", "flac", "aac"])
async def test_a_decodable_plain_audio_file_keeps_the_skip_branch_with_no_transcode(make_fake_exec: Any, codec: str) -> None:
    """Acceptance 2: a codec essentia decodes takes the unchanged path -- no ffmpeg at all."""
    make_fake_exec([{"index": 0, "codec_name": codec}], other_streams=[])

    result = await extract_audio_track(f"/music/track.{codec}")

    assert result == AudioSource(analysis_path=f"/music/track.{codec}", cleanup_path=None)
    assert not [c for c in make_fake_exec.calls if c[0][0] == "ffmpeg"], f"a decodable {codec} file must not be transcoded"


@pytest.mark.parametrize("codec", ["mp3", "flac", "aac"])
async def test_a_decodable_track_in_a_video_container_is_still_stream_copied(make_fake_exec: Any, codec: str, tmp_path: Path) -> None:
    """Acceptance 2, extraction side: byte-for-byte the pre-phaze-evt9d argv (``-c:a copy`` into ``.mka``)."""
    make_fake_exec([{"index": 1, "codec_name": codec}])

    result = await extract_audio_track("/video/concert.mkv", scratch_dir=tmp_path)

    argv = list(_ffmpeg_argv(make_fake_exec))
    assert argv == [
        "ffmpeg",
        "-y",
        "-nostdin",
        "-loglevel",
        "error",
        "-nostats",
        "-i",
        "/video/concert.mkv",
        "-map",
        "0:1",
        "-vn",
        "-sn",
        "-dn",
        "-c:a",
        "copy",
        result.analysis_path,
    ]
    assert result.analysis_path.endswith(".mka")


async def test_an_unknown_decodability_is_transcoded_rather_than_risked(make_fake_exec: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A probe that could not answer (``None``) costs a transcode, never a native abort."""

    async def _unknown(_codec: str | None) -> bool | None:
        return None

    monkeypatch.setattr(video_audio, "essentia_decodes", _unknown)
    make_fake_exec([{"index": 0, "codec_name": "mp3"}], other_streams=[])

    result = await extract_audio_track("/music/track.mp3")

    assert result.analysis_path.endswith(".flac")


async def test_a_failed_transcode_of_an_undecodable_codec_is_a_typed_failure_naming_it(
    make_fake_exec: Any, undecodable_codecs: set[str], tmp_path: Path
) -> None:
    """Acceptance 3, control flow: the failure is ``UndecodableAudioError`` and names the codec.

    The real-input version (a real Opus stream ffmpeg itself cannot decode) is in
    ``test_undecodable_codec_transcode.py``.
    """
    undecodable_codecs.add("opus")
    make_fake_exec([{"index": 1, "codec_name": "opus"}], ffmpeg_returncode=69, ffmpeg_stderr_lines=[b"Decode error rate 1 exceeds maximum 0.666667"])

    with pytest.raises(UndecodableAudioError, match=r"audio codec 'opus' cannot be decoded by the installed essentia") as caught:
        await extract_audio_track("/video/set.webm", scratch_dir=tmp_path)

    assert caught.value.codec == "opus"
    assert isinstance(caught.value, AudioExtractionError), "both lanes' terminal handling keys on AudioExtractionError"
    assert "Decode error rate" in str(caught.value)
    assert list(tmp_path.iterdir()) == [], "the failed transcode's partial output must be deleted"


async def test_a_failed_downmix_of_a_decodable_codec_keeps_the_old_error(make_fake_exec: Any) -> None:
    make_fake_exec([{"index": 1, "codec_name": "ac3", "channels": 6}], ffmpeg_returncode=1)

    with pytest.raises(AudioExtractionError, match="ffmpeg audio extraction failed") as caught:
        await extract_audio_track("/video/concert.mkv")

    assert not isinstance(caught.value, UndecodableAudioError)


async def test_extract_audio_track_prefers_default_flagged_stream_over_first(make_fake_exec: Any) -> None:
    """The container's DEFAULT-flagged stream wins even when it is NOT the first-listed one.

    Operator decision (phaze-3ea41), answered "Default/first track" 2026-08-12 -- chosen by
    that LABEL. Question as put and the durable record: services/video_audio.py's D-09
    "operator decisions of record", record 3.
    """
    streams = [
        {"index": 2, "codec_name": "aac", "disposition": {"default": 0}},
        {"index": 3, "codec_name": "ac3", "disposition": {"default": 1}},
    ]
    make_fake_exec(streams)

    result = await extract_audio_track("/video/multi_angle.mkv")

    assert Path(result.analysis_path).exists()
    argv = _ffmpeg_argv(make_fake_exec)
    assert argv[argv.index("-map") + 1] == "0:3"


async def test_extract_audio_track_logs_multi_track_with_file_id(make_fake_exec: Any) -> None:
    """The 'log the others' existence in the analysis record' instruction.

    Carries the operator decision of 2026-08-12 (phaze-3ea41), in its weaker register: it is
    dispatcher-written ACCOMPANYING CONTEXT in the DESCRIPTION beside the option label the
    operator actually chose, "Default/first track", not a separately-asked question.
    services/video_audio.py's D-09 record 3 keeps the two apart. That it is a structured log
    line keyed by ``file_id`` rather than a row on the analysis record is the implementer's
    reading, and this test pins that reading.
    """
    from structlog.testing import capture_logs

    streams = [
        {"index": 0, "codec_name": "aac", "disposition": {"default": 1}},
        {"index": 1, "codec_name": "ac3", "disposition": {"default": 0}},
    ]
    make_fake_exec(streams)

    with capture_logs() as logs:
        await extract_audio_track("/video/multi_angle.mkv", file_id="11111111-1111-1111-1111-111111111111")

    [event] = [entry for entry in logs if entry.get("event") == "video_audio_extraction_multi_track"]
    assert event["file_id"] == "11111111-1111-1111-1111-111111111111"
    assert event["selected_index"] == 0
    assert event["selected_is_default"] is True
    assert event["other_track_count"] == 1


async def test_extract_audio_track_uses_scratch_dir_when_given(make_fake_exec: Any, tmp_path: Path) -> None:
    make_fake_exec([{"index": 1, "codec_name": "aac"}])
    scratch = tmp_path / "extract-scratch"

    result = await extract_audio_track("/video/concert.mkv", scratch_dir=scratch)

    assert Path(result.analysis_path).parent == scratch
    assert scratch.is_dir()


# extract_audio_track — failure and cleanup


async def test_extract_audio_track_ffmpeg_nonzero_exit_raises_and_cleans_up(make_fake_exec: Any, tmp_path: Path) -> None:
    make_fake_exec([{"index": 1, "codec_name": "aac"}], ffmpeg_returncode=1, ffmpeg_stderr_lines=[b"Conversion failed!\n"])

    with pytest.raises(AudioExtractionError, match="Conversion failed"):
        await extract_audio_track("/video/broken.mkv")

    # The partial scratch file this function itself created is cleaned up on its OWN
    # failure path (never left behind for the caller to discover).
    assert not list(tmp_path.glob("*.mka"))


async def test_extract_audio_track_stderr_tail_keeps_the_last_lines_not_the_first(make_fake_exec: Any) -> None:
    """Review correction (phaze-3ea41): the joined tail must NOT be re-truncated to 500
    chars after already being bounded to <=20 lines * 500 chars -- that discarded the LAST
    lines, where ffmpeg's real error actually is. 25 lines pushes past the 20-line deque cap
    too, so this also proves the oldest lines are dropped (deque semantics), not the newest."""
    lines = [f"stage {i}: still converting\n".encode() for i in range(24)] + [b"Conversion failed: codec not supported\n"]
    make_fake_exec([{"index": 1, "codec_name": "aac"}], ffmpeg_returncode=1, ffmpeg_stderr_lines=lines)

    with pytest.raises(AudioExtractionError) as exc_info:
        await extract_audio_track("/video/broken.mkv")

    message = str(exc_info.value)
    # The real error (the LAST line) survives.
    assert "Conversion failed: codec not supported" in message
    # The deque(maxlen=20) dropped the earliest lines -- "stage 0" through "stage 3" (25 total
    # lines, cap 20, so the first 5 -- stage 0..4 -- are gone).
    assert "stage 0:" not in message
    assert "stage 23:" in message


async def test_extract_audio_track_empty_output_raises(make_fake_exec: Any) -> None:
    """returncode 0 but a zero-byte (or missing) output is still a failure -- a silently
    empty extraction must not masquerade as success."""
    make_fake_exec([{"index": 1, "codec_name": "aac"}], write_output=False)

    with pytest.raises(AudioExtractionError):
        await extract_audio_track("/video/empty_result.mkv")


async def test_extract_audio_track_missing_ffmpeg_binary_raises(make_fake_exec: Any) -> None:
    make_fake_exec([{"index": 1, "codec_name": "aac"}], missing_ffmpeg=True)

    with pytest.raises(AudioExtractionError, match="ffmpeg binary not found"):
        await extract_audio_track("/video/concert.mkv")


async def test_extract_audio_track_cancellation_kills_and_cleans_up(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No-orphan discipline (analysis_exec.py convention): cancelling the caller's task kills
    the child and removes any partial scratch file rather than leaking either."""
    streams = [{"index": 1, "codec_name": "aac"}]
    probe_proc = _FakeCommunicateProc(0, stdout=_video_container_json(streams))

    class _NeverEndingStream:
        """Blocks forever (until cancelled) instead of ever yielding EOF -- models a wedged
        ffmpeg that has stopped emitting -progress lines but not exited."""

        def __aiter__(self) -> _NeverEndingStream:
            return self

        async def __anext__(self) -> bytes:
            await asyncio.sleep(3600)
            raise StopAsyncIteration  # pragma: no cover - unreachable, sleep is cancelled first

    class _HangingProc(_FakeStreamProc):
        def __init__(self) -> None:
            super().__init__(0)
            self.stdout = _NeverEndingStream()

    hanging = _HangingProc()

    async def _fake_exec(*args: Any, **_kwargs: Any) -> Any:
        if args[0] == "ffmpeg":
            Path(args[-1]).write_bytes(b"partial")
            return hanging
        return probe_proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr("phaze.services.video_audio.tempfile.gettempdir", lambda: str(tmp_path))

    task = asyncio.ensure_future(extract_audio_track("/video/concert.mkv", heartbeat_cb=_noop_heartbeat))
    await asyncio.sleep(0)  # let it reach the (now-hanging) pump
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert hanging.killed
    assert not list(tmp_path.glob("*.mka"))


async def test_extract_audio_track_cancellation_settles_a_pending_heartbeat_task(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A heartbeat_cb still in-flight when the caller cancels must itself be cancelled and
    awaited (``_settle_pending``), not left running orphaned against a job nobody is
    watching -- the same ``_settle`` discipline ``analysis_exec.py`` uses."""
    streams = [{"index": 1, "codec_name": "aac"}]
    probe_proc = _FakeCommunicateProc(0, stdout=_video_container_json(streams))

    class _OneLineThenHangStream:
        """Yields ONE progress line (enough to spawn a heartbeat), then hangs forever --
        keeps ``extract_audio_track`` itself genuinely mid-flight (suspended in the pump)
        at the moment of cancellation, with a heartbeat task already pending."""

        def __init__(self) -> None:
            self._yielded = False

        def __aiter__(self) -> _OneLineThenHangStream:
            return self

        async def __anext__(self) -> bytes:
            if not self._yielded:
                self._yielded = True
                return b"out_time_ms=1000\n"
            await asyncio.sleep(3600)
            raise StopAsyncIteration  # pragma: no cover - unreachable, cancelled first

    class _HangingProc(_FakeStreamProc):
        def __init__(self) -> None:
            super().__init__(0)
            self.stdout = _OneLineThenHangStream()

    hanging = _HangingProc()

    async def _fake_exec(*args: Any, **_kwargs: Any) -> Any:
        if args[0] == "ffmpeg":
            Path(args[-1]).write_bytes(b"partial")
            return hanging
        return probe_proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr("phaze.services.video_audio.tempfile.gettempdir", lambda: str(tmp_path))

    started = asyncio.Event()
    cancelled = False

    async def _slow_heartbeat() -> None:
        nonlocal cancelled
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled = True
            raise

    task = asyncio.ensure_future(extract_audio_track("/video/concert.mkv", heartbeat_cb=_slow_heartbeat, heartbeat_interval_sec=0.0))
    await asyncio.wait_for(started.wait(), timeout=5.0)  # the spawned heartbeat task has started
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cancelled, "the in-flight heartbeat task must be cancelled, not left orphaned"


async def _noop_heartbeat() -> None:
    return None


# extract_audio_track — no-progress-consumer optimization (review correction #8)


async def test_extract_audio_track_skips_progress_flag_and_stdout_pipe_without_heartbeat_cb(make_fake_exec: Any) -> None:
    """No ``heartbeat_cb`` -> no ``-progress pipe:1`` in argv AND stdout is NOT requested as a
    PIPE (review correction, phaze-3ea41: the flag/pipe/pump trio is pure overhead with no
    consumer)."""
    make_fake_exec([{"index": 1, "codec_name": "aac"}])

    await extract_audio_track("/video/concert.mkv")

    argv = _ffmpeg_argv(make_fake_exec)
    assert "-progress" not in argv
    assert "pipe:1" not in argv
    kwargs = _ffmpeg_kwargs(make_fake_exec)
    assert kwargs["stdout"] is asyncio.subprocess.DEVNULL


async def test_extract_audio_track_requests_progress_flag_and_pipe_with_heartbeat_cb(make_fake_exec: Any) -> None:
    """The inverse: a real ``heartbeat_cb`` DOES get ``-progress pipe:1`` + a real PIPE."""
    make_fake_exec([{"index": 1, "codec_name": "aac"}])

    await extract_audio_track("/video/concert.mkv", heartbeat_cb=_noop_heartbeat)

    argv = _ffmpeg_argv(make_fake_exec)
    assert "-progress" in argv
    assert argv[argv.index("-progress") + 1] == "pipe:1"
    kwargs = _ffmpeg_kwargs(make_fake_exec)
    assert kwargs["stdout"] is asyncio.subprocess.PIPE


# extract_audio_track — heartbeat throttling AND fire-and-forget (review correction #6)


async def test_extract_audio_track_invokes_heartbeat_cb_on_progress_lines(make_fake_exec: Any) -> None:
    make_fake_exec([{"index": 1, "codec_name": "aac"}], ffmpeg_stdout_lines=[b"out_time_ms=1000\n", b"out_time_ms=2000\n", b"progress=end\n"])

    calls = 0

    async def _heartbeat() -> None:
        nonlocal calls
        calls += 1

    await extract_audio_track("/video/concert.mkv", heartbeat_cb=_heartbeat, heartbeat_interval_sec=0.0)

    # heartbeat_interval_sec=0.0 means every progress line fires it (no throttling).
    assert calls == 3


async def test_extract_audio_track_heartbeat_throttled_to_one_call(make_fake_exec: Any) -> None:
    make_fake_exec([{"index": 1, "codec_name": "aac"}], ffmpeg_stdout_lines=[b"out_time_ms=1000\n", b"out_time_ms=2000\n", b"progress=end\n"])

    calls = 0

    async def _heartbeat() -> None:
        nonlocal calls
        calls += 1

    # A huge interval means only the FIRST line (last_touch initialized to "now") can pass the
    # throttle before the others land inside the same window.
    await extract_audio_track("/video/concert.mkv", heartbeat_cb=_heartbeat, heartbeat_interval_sec=3600.0)

    assert calls <= 1


async def test_extract_audio_track_heartbeat_error_is_swallowed(make_fake_exec: Any) -> None:
    """A raising heartbeat_cb must never fail the extraction (best-effort, phaze-w55w1 discipline)."""
    make_fake_exec([{"index": 1, "codec_name": "aac"}], ffmpeg_stdout_lines=[b"out_time_ms=1000\n"])

    async def _boom() -> None:
        raise RuntimeError("heartbeat sink is down")

    result = await extract_audio_track("/video/concert.mkv", heartbeat_cb=_boom, heartbeat_interval_sec=0.0)

    assert Path(result.analysis_path).exists()


async def test_extract_audio_track_no_heartbeat_cb_is_fine(make_fake_exec: Any) -> None:
    make_fake_exec([{"index": 1, "codec_name": "aac"}], ffmpeg_stdout_lines=[b"out_time_ms=1000\n"])

    result = await extract_audio_track("/video/concert.mkv")

    assert Path(result.analysis_path).exists()


async def test_extract_audio_track_hung_heartbeat_does_not_stall_the_pump(make_fake_exec: Any) -> None:
    """Review correction #6: a heartbeat_cb that never returns must NOT block the stdout pump
    from draining -progress lines -- fire-and-forget (spawned, not awaited inline) is what
    makes this possible. Bounded with wait_for: the OLD inline-await shape would have hung
    here (this test failing via TimeoutError is exactly the regression this guards)."""
    make_fake_exec(
        [{"index": 1, "codec_name": "aac"}],
        ffmpeg_stdout_lines=[b"out_time_ms=1000\n", b"out_time_ms=2000\n", b"out_time_ms=3000\n", b"progress=end\n"],
    )

    hang_forever = asyncio.Event()  # never set -> a heartbeat_cb awaiting it never returns

    async def _hung_heartbeat() -> None:
        await hang_forever.wait()

    result = await asyncio.wait_for(
        extract_audio_track("/video/concert.mkv", heartbeat_cb=_hung_heartbeat, heartbeat_interval_sec=0.0),
        timeout=5.0,
    )

    assert Path(result.analysis_path).exists()


# Real ffmpeg/ffprobe (skip-safe) — genuine argv/behavior confidence when available

_HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg/ffprobe not installed on this runner")
async def test_real_extract_audio_track_from_synthetic_video(tmp_path: Path) -> None:
    """End-to-end against REAL ffmpeg/ffprobe: a synthetic (lavfi) video WITH an audio stream
    extracts cleanly and the result is itself decodable by ffprobe as an audio-only file."""
    src = tmp_path / "synthetic_with_audio.mkv"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=1:size=64x64:rate=1",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        "-shortest",
        str(src),
    )
    await proc.wait()
    assert src.exists()

    result = await extract_audio_track(str(src), scratch_dir=tmp_path)

    assert Path(result.analysis_path).exists()
    assert Path(result.analysis_path).stat().st_size > 0
    extracted_streams = await probe_container_streams(result.analysis_path)
    assert len(extracted_streams) == 1


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg/ffprobe not installed on this runner")
async def test_real_multichannel_video_downmix_is_readable_by_essentia(tmp_path: Path) -> None:
    import essentia.standard as es

    src = tmp_path / "surround.mkv"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=black:size=64x64:rate=1:duration=2",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=channel_layout=5.1:sample_rate=48000",
        "-t",
        "2",
        "-c:v",
        "ffv1",
        "-c:a",
        "ac3",
        str(src),
    )
    assert await proc.wait() == 0
    before = src.read_bytes()

    result = await extract_audio_track(str(src), scratch_dir=tmp_path)

    assert result.analysis_path != str(src)
    assert result.cleanup_path == result.analysis_path
    streams = await probe_container_streams(result.analysis_path)
    assert len(streams) == 1
    assert streams[0]["channels"] == 2
    assert len(es.EasyLoader(filename=result.analysis_path, sampleRate=16000, startTime=0, endTime=1)()) == 16000
    assert src.read_bytes() == before
    Path(result.cleanup_path).unlink()
    assert not Path(result.analysis_path).exists()


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg/ffprobe not installed on this runner")
async def test_real_recovery_remux_is_readable_by_essentia(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import essentia.standard as es

    src = tmp_path / "synthetic.mp3"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "libmp3lame", str(src)
    )
    assert await proc.wait() == 0
    before = src.read_bytes()
    real_probe = video_audio._probe_container

    async def _initial_header_is_unusable(file_path: str, *, deep: bool = False) -> tuple[list[dict[str, Any]], str | None]:
        if not deep:
            return [{"index": 0, "codec_type": "audio", "codec_name": "mp3", "channels": 0, "sample_rate": "0"}], "mp3"
        return await real_probe(file_path, deep=True)

    monkeypatch.setattr(video_audio, "_probe_container", _initial_header_is_unusable)

    result = await extract_audio_track(str(src), scratch_dir=tmp_path)

    assert result.cleanup_path == result.analysis_path
    assert len(es.EasyLoader(filename=result.analysis_path, sampleRate=16000, startTime=0, endTime=1)()) == 16000
    assert src.read_bytes() == before
    Path(result.cleanup_path).unlink()
    assert not Path(result.analysis_path).exists()


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg/ffprobe not installed on this runner")
async def test_real_extract_audio_track_no_audio_stream_raises(tmp_path: Path) -> None:
    """A REAL video with no audio stream at all -- the acceptance-criteria case -- fails
    cleanly with NoAudioTrackError, never a hang."""
    src = tmp_path / "synthetic_silent.mkv"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=1:size=64x64:rate=1",
        "-c:v",
        "libx264",
        "-an",
        str(src),
    )
    await proc.wait()
    assert src.exists()

    with pytest.raises(NoAudioTrackError):
        await extract_audio_track(str(src), scratch_dir=tmp_path)


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg/ffprobe not installed on this runner")
async def test_real_extract_audio_track_prefers_default_flagged_stream(tmp_path: Path) -> None:
    """Real ffprobe/ffmpeg round-trip proving the disposition.default preference against
    genuine ffprobe JSON, not a hand-built fixture.

    Operator decision (phaze-3ea41), answered "Default/first track" 2026-08-12 -- the same
    proposition the two fixture-based tests above pin, here against the real consumer's own
    output. Question as put and the durable record: record 3 of the "operator decisions of
    record" block in services/video_audio.py's D-09.
    """
    src = tmp_path / "synthetic_multi_track.mkv"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=880:duration=1",
        "-map",
        "0:a",
        "-map",
        "1:a",
        "-c:a",
        "aac",
        "-disposition:a:0",
        "0",
        "-disposition:a:1",
        "default",
        str(src),
    )
    await proc.wait()
    assert src.exists()

    streams = await probe_container_streams(str(src))
    assert len(streams) == 2
    selected, _others = _select_track(streams)
    assert selected["index"] == 1  # the SECOND stream is the one flagged default above
    assert selected["disposition"]["default"] == 1


# phaze-l832u: the already-plain-audio SKIP branch, and who owns which path


@pytest.mark.parametrize(
    ("streams", "expected", "why"),
    [
        ([{"codec_type": "audio", "index": 0}], True, "a bare audio file"),
        (
            [_COVER_ART, {"codec_type": "audio", "index": 0}],
            False,
            "embedded cover art is leaked by essentia once per decode pass, so the file is extracted audio-only",
        ),
        ([_VIDEO_TRACK, {"codec_type": "audio", "index": 1}], False, "a real video track is phaze-3ea41's feature"),
        (
            [{"codec_type": "audio", "index": 0}, {"codec_type": "audio", "index": 1}],
            False,
            "two audio tracks: which one essentia would pick is the opacity this module removes",
        ),
        (
            [{"codec_type": "audio", "index": 0}, {"codec_type": "subtitle", "index": 1}],
            False,
            "subtitles mean it is not merely audio",
        ),
        ([{"codec_type": "audio", "index": 0}, {"codec_type": "data", "index": 1}], False, "a timed-data stream is not cover art"),
        (
            [{"codec_type": "audio", "index": 0}, {"codec_type": "video", "index": 1, "disposition": {"attached_pic": 0}}],
            False,
            "a video stream NOT flagged attached_pic is a video track",
        ),
        ([], False, "no audio at all is not plain audio (it raises NoAudioTrackError upstream)"),
    ],
)
def test_is_already_plain_audio(streams: list[dict[str, Any]], expected: bool, why: str) -> None:
    assert _is_already_plain_audio(streams) is expected, why


async def test_extract_audio_track_skips_the_remux_for_a_plain_audio_file(make_fake_exec: Any) -> None:
    """phaze-l832u decision 2: a single-audio-stream container is analyzed where it lies.

    ffmpeg is never spawned, ``analysis_path`` IS the input, and -- the part that matters --
    ``cleanup_path`` is None so the caller's unconditional unlink has nothing to reach.
    """
    make_fake_exec([{"index": 0, "codec_name": "mp3"}], other_streams=[])

    result = await extract_audio_track("/music/track.mp3")

    assert result == AudioSource(analysis_path="/music/track.mp3", cleanup_path=None)
    assert not [c for c in make_fake_exec.calls if c[0][0] == "ffmpeg"], "a plain audio file must not be remuxed"


async def test_extract_audio_track_strips_embedded_cover_art_with_an_audio_only_stream_copy(make_fake_exec: Any, tmp_path: Path) -> None:
    """Embedded artwork is leaked by essentia once per decode pass, so an art-bearing file is not
    handed over as it lies: ffmpeg copies the audio stream alone into scratch (``-vn``), and the
    scratch file -- never the archive original -- is what the caller deletes."""
    make_fake_exec([{"index": 0, "codec_name": "mp3"}], other_streams=[_COVER_ART])

    result = await extract_audio_track("/music/track_with_art.mp3", scratch_dir=tmp_path)

    assert result.analysis_path != "/music/track_with_art.mp3"
    assert result.cleanup_path == result.analysis_path
    argv = next(c[0] for c in make_fake_exec.calls if c[0][0] == "ffmpeg")
    assert "-vn" in argv
    assert argv[argv.index("-c:a") + 1] == "copy"
    assert argv[argv.index("-map") + 1] == "0:0", "only the audio stream is mapped, never the cover-art stream"


async def test_extract_audio_track_still_extracts_a_video_container(make_fake_exec: Any) -> None:
    """The complement: phaze-3ea41's actual feature is untouched by the skip branch."""
    make_fake_exec([{"index": 1, "codec_name": "aac"}])

    result = await extract_audio_track("/video/concert.mkv")

    assert result.cleanup_path == result.analysis_path
    assert result.analysis_path != "/video/concert.mkv"
    assert Path(result.analysis_path).suffix == ".mka"


async def test_extract_audio_track_never_reports_its_input_as_the_path_to_delete(make_fake_exec: Any, tmp_path: Path) -> None:
    """THE archive-safety invariant, stated directly: ``cleanup_path`` is never the input.

    Both lanes unlink ``cleanup_path`` in an outer ``finally``, and on the local lane the input
    is the operator's REAL ARCHIVE FILE. Asserted for BOTH branches over a real on-disk input,
    which must still exist afterwards either way.
    """
    for other_streams in ([], [_VIDEO_TRACK]):
        source = tmp_path / f"input_{len(other_streams)}.mkv"
        source.write_bytes(b"pretend-container-bytes")
        make_fake_exec([{"index": 1, "codec_name": "aac"}], other_streams=other_streams)

        result = await extract_audio_track(str(source), scratch_dir=tmp_path)

        assert result.cleanup_path != str(source)
        # Simulate exactly what both callers do with the result, on their success path.
        if result.cleanup_path is not None:
            Path(result.cleanup_path).unlink(missing_ok=True)
        assert source.exists(), "extraction deleted its own input -- on the local lane this is the archive original"


async def test_extract_audio_track_leaves_its_input_alone_when_ffmpeg_fails(make_fake_exec: Any, tmp_path: Path) -> None:
    """The failure path owns the same invariant: a failed extraction cleans up ITS OWN output
    and touches nothing of the caller's."""
    source = tmp_path / "input.mkv"
    source.write_bytes(b"pretend-container-bytes")
    make_fake_exec([{"index": 1, "codec_name": "aac"}], ffmpeg_returncode=1)

    with pytest.raises(AudioExtractionError):
        await extract_audio_track(str(source), scratch_dir=tmp_path)

    assert source.exists()


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg/ffprobe not installed on this runner")
async def test_real_plain_audio_file_is_not_remuxed_and_survives(tmp_path: Path) -> None:
    """The skip branch against REAL ffprobe on a REAL audio file: no remux, no deletion.

    A hand-built stream list can be wrong about what ffprobe reports for an ordinary track;
    this cannot be.
    """
    src = tmp_path / "track.mp3"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "libmp3lame", "-q:a", "9", str(src)
    )
    await proc.wait()
    assert src.exists()
    before = src.read_bytes()

    result = await extract_audio_track(str(src), scratch_dir=tmp_path)

    assert result == AudioSource(analysis_path=str(src), cleanup_path=None)
    assert src.read_bytes() == before, "the input was rewritten or replaced"
    assert list(tmp_path.iterdir()) == [src], "the skip branch left a scratch file behind"


# Real consumer verification (CLAUDE.md rule 3, phaze-bk9el.3's CCN cleanup)
#
# ``probe_container_streams``/ffprobe round-tripping the extracted artifact (the tests above)
# proves round-tripping, not compatibility -- phaze-3ea41's own postmortem: the container change
# was verified with the muxer's own tooling and broke ``es.MetadataReader``, the real downstream
# reader, for every one of 11,428 corpus files. This bead's refactor of extract_audio_track is
# behaviour-preserving (extract-method only), but the rule applies to any change here regardless,
# so both of this module's return shapes -- the extraction branch AND the skip branch -- are
# handed to the REAL essentia ``MetadataReader``, not merely re-probed with ffprobe.


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg/ffprobe not installed on this runner")
async def test_real_extraction_output_is_readable_by_the_real_consumer_es_metadatareader(tmp_path: Path) -> None:
    """The extraction (remux) branch's ``.mka`` output, handed to real ``es.MetadataReader`` --
    the actual downstream reader (see the module docstring's D-09/D-10 records) -- not to
    ffprobe a second time. Must not raise, and must read back the real source duration.
    """
    import essentia.standard as es

    src = tmp_path / "synthetic_with_audio.mkv"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=2:size=64x64:rate=2",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=2",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        "-shortest",
        str(src),
    )
    await proc.wait()
    assert src.exists()

    result = await extract_audio_track(str(src), scratch_dir=tmp_path)

    # THE REAL CONSUMER OF THIS ARTIFACT IS ffprobe, NOT es.MetadataReader (D-10, phaze-l832u).
    #
    # This test originally asserted that es.MetadataReader reads a real duration from the .mka.
    # That is the OPPOSITE of what D-10 records and of what production does, and it passed only
    # on macOS. Measured 2026-08-22 inside ghcr.io/simplicityguy/phaze:latest -- the deployed
    # image, ffmpeg 7.1.5, real essentia-tensorflow:
    #
    #     .mka  MetadataReader duration = 0   samplerate = 0
    #     .mp3  MetadataReader duration = 3   samplerate = 44100
    #     .m4a  MetadataReader duration = 2   samplerate = 44100
    #
    # Reproduced identically in ghcr.io/actions/actions-runner. The macOS arm64 wheel reads
    # Matroska metadata; the linux x86_64 wheel -- which is what BOTH CI and production run --
    # does not. It is not the ffmpeg version (7.1.5, 8.1.2 and 9.0.1 all mux a .mka macOS reads
    # fine) and not codec support (.mp3/.m4a read fine in the same container). Only the metadata
    # read is affected; essentia DECODES the .mka correctly, which is why D-10 fixed the probe
    # rather than the container.
    #
    # So assert the production contract: ffprobe reads the duration this pipeline relies on.
    from phaze.services.analysis import _probe_duration_sec

    duration_sec = _probe_duration_sec(str(result.analysis_path))
    assert duration_sec == pytest.approx(2.0, abs=0.5), (
        "ffprobe -- the D-10 probe the pipeline actually uses -- must read a real duration from the extracted .mka"
    )

    # And pin the asymmetry that made this confusing, so a future reader does not re-litigate it:
    # on the deployed platform MetadataReader yields 0 here. Asserted only where that holds, so
    # the test states a fact about the platform instead of failing on it.
    if sys.platform.startswith("linux"):
        assert es.MetadataReader(filename=str(result.analysis_path))()[8] == 0, (
            "D-10 says TagLib reads no duration from Matroska on the deployed platform; if this now "
            "returns a real duration the essentia wheel has changed and D-10 should be revisited"
        )


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg/ffprobe not installed on this runner")
async def test_real_skip_branch_output_is_readable_by_the_real_consumer_es_metadatareader(tmp_path: Path) -> None:
    """The complement: the SKIP branch (phaze-l832u) hands back the untouched input, and that
    input -- the overwhelmingly common case, an ordinary archive audio file -- must likewise be
    readable, duration and all, by the real ``es.MetadataReader``.
    """
    import essentia.standard as es

    src = tmp_path / "track.mp3"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-c:a", "libmp3lame", "-q:a", "9", str(src)
    )
    await proc.wait()
    assert src.exists()

    result = await extract_audio_track(str(src), scratch_dir=tmp_path)
    assert result.cleanup_path is None

    duration_sec = es.MetadataReader(filename=result.analysis_path)()[8]
    assert duration_sec == pytest.approx(3.0, abs=0.5), "es.MetadataReader must read a real duration for the untouched skip-branch file"


# phaze-oap6y: the splice branch's control flow. The real-audio side (real ffmpeg, ffprobe and
# essentia on synthetic junk-prefixed MP3s, both lanes) is test_mpeg_junk_prefix_splice.py.

# MPEG-1 Layer 3, 128 kbps, 44.1 kHz: 417-byte frames.
_L3_FRAME = b"\xff\xfb\x90\x00" + b"\x55" * 413


def _id3_tag(total: int) -> bytes:
    size = total - 10
    return b"ID3\x03\x00\x00" + bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F]) + b"\x00" * size


def _write_misdetected(path: Path) -> bytes:
    """A 100-byte ID3v2 tag, 300 junk bytes with no frame sync, then 12 real Layer 3 frames."""
    data = _id3_tag(100) + bytes(range(1, 151)) * 2 + _L3_FRAME * 12
    path.write_bytes(data)
    return data


def _probe_with_format(streams: list[dict[str, Any]], format_name: str | None) -> bytes:
    payload: dict[str, Any] = {"streams": streams}
    if format_name is not None:
        payload["format"] = {"format_name": format_name}
    return json.dumps(payload).encode()


_MP3_AUDIO = {"index": 0, "codec_type": "audio", "codec_name": "mp3", "sample_rate": "44100", "channels": 2}


@pytest.mark.parametrize(
    ("path", "codecs", "format_name", "expected"),
    [
        ("/m/a.mp3", [], None, (True, None)),
        ("/m/a.mp3", [], "vvc", (True, None)),
        ("/m/A.MP3", [], "vvc", (True, None)),
        ("/m/a.mkv", [], "matroska,webm", (False, None)),
        ("/m/a.ts", [], "mpegts", (False, None)),
        ("/m/a.mp3", ["mp3"], "mp3", (False, "mp3")),
        ("/m/a.mp3", ["mp1"], "mp3", (True, "mp1")),
        ("/m/a.mp3", ["mp2"], "mp3", (True, "mp2")),
        ("/m/a.m4a", ["aac"], "mov,mp4,m4a,3gp,3g2,mj2", (False, "aac")),
        ("/m/a.mkv", ["ac3", "mp2"], "matroska,webm", (False, "ac3")),
        ("/m/a.mp3", [None], "mp3", (True, None)),
    ],
)
def test_misdetection_prefilter_and_its_scope(
    path: str, codecs: list[str | None], format_name: str | None, expected: tuple[bool, str | None]
) -> None:
    """Codec not mp3, or no audio stream -- scoped to the mp3 demuxer, and to a ``.mp3`` path when
    there is no audio stream (implementer's decision under dispatcher direction, phaze-oap6y)."""
    streams = [{"codec_type": "audio", "codec_name": c} for c in codecs]

    assert video_audio._misdetection_candidate_codec(path, streams, format_name) == expected


async def test_an_audio_less_non_mp3_file_is_never_read_for_frame_chains(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _tripwire(_path: str) -> Any:
        raise AssertionError("scanned an audio-less file that is not a .mp3")

    monkeypatch.setattr(video_audio.mpeg_frames, "read_scan_window", _tripwire)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([_FakeCommunicateProc(0, stdout=_probe_with_format([], "mpegts"))]))
    src = tmp_path / "broadcast.ts"
    src.write_bytes(b"\x47" * 188)

    with pytest.raises(NoAudioTrackError):
        await extract_audio_track(str(src), scratch_dir=tmp_path / "scratch")


def test_the_splice_streams_the_tag_and_the_tail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both halves are copied in bounded chunks, never read whole."""
    monkeypatch.setattr(video_audio, "_SPLICE_COPY_CHUNK", 7)
    src = tmp_path / "in.mp3"
    src.write_bytes(bytes(range(100)))
    dest = tmp_path / "out.mp3"

    video_audio._write_splice(str(src), 20, 60, dest)

    assert dest.read_bytes() == bytes(range(20)) + bytes(range(60, 100))


async def test_probe_container_returns_the_demuxer_name(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeCommunicateProc(0, stdout=_probe_with_format([_MP3_AUDIO], "mp3"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([proc]))

    assert await video_audio._probe_container("/music/track.mp3") == ([_MP3_AUDIO], "mp3")


@pytest.mark.parametrize("stdout", [b"[]", b'{"streams": "x", "format": "y"}'])
async def test_probe_container_tolerates_unexpected_json_shapes(monkeypatch: pytest.MonkeyPatch, stdout: bytes) -> None:
    proc = _FakeCommunicateProc(0, stdout=stdout)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([proc]))

    assert await video_audio._probe_container("/music/track.mp3") == ([], None)


async def test_a_non_mpeg_container_is_never_read_for_frame_chains(make_fake_exec: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scope: an AAC video container keeps its normal extraction and is never parsed."""

    def _tripwire(_path: str) -> bytes:
        raise AssertionError("parsed a file outside the detector's scope")

    monkeypatch.setattr(video_audio.mpeg_frames, "read_scan_window", _tripwire)
    make_fake_exec([{"index": 1, "codec_name": "aac"}])

    result = await extract_audio_track("/video/concert.mkv")

    assert Path(result.analysis_path).suffix == ".mka"
    Path(result.analysis_path).unlink()


async def test_an_unreadable_head_keeps_the_no_audio_outcome(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No audio stream and a head that cannot be read: the file fails exactly as it did before."""
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([_FakeCommunicateProc(0, stdout=_probe_json([]))]))

    with pytest.raises(NoAudioTrackError):
        await extract_audio_track(str(tmp_path / "gone.mp3"), scratch_dir=tmp_path / "scratch")

    assert not (tmp_path / "scratch").exists()


async def test_a_flagged_file_with_no_chain_found_is_not_spliced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    src = tmp_path / "noise.mp3"
    src.write_bytes(_id3_tag(100) + bytes(range(1, 151)) * 20)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([_FakeCommunicateProc(0, stdout=_probe_with_format([], "vvc"))]))

    with pytest.raises(NoAudioTrackError):
        await extract_audio_track(str(src), scratch_dir=tmp_path / "scratch")


async def test_a_spliced_file_is_reprobed_and_handed_on(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    src = tmp_path / "junk_prefixed.mp3"
    data = _write_misdetected(src)
    calls: list[tuple[Any, ...]] = []
    procs = [_FakeCommunicateProc(0, stdout=_probe_with_format([], "vvc")), _FakeCommunicateProc(0, stdout=_probe_with_format([_MP3_AUDIO], "mp3"))]

    async def _fake_exec(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        return procs.pop(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    result = await extract_audio_track(str(src), scratch_dir=tmp_path / "scratch")

    assert result.cleanup_path == result.analysis_path
    assert calls[1][-1] == result.analysis_path, "the second probe must read the splice, not the original"
    assert Path(result.analysis_path).read_bytes() == data[:100] + data[400:]
    assert src.read_bytes() == data


async def test_a_splice_that_still_misprobes_is_refused_and_deleted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    src = tmp_path / "junk_prefixed.mp3"
    _write_misdetected(src)
    procs = [_FakeCommunicateProc(0, stdout=_probe_with_format([], "vvc")), _FakeCommunicateProc(0, stdout=_probe_with_format([], "vvc"))]
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec(procs))

    with pytest.raises(AudioExtractionError, match="still misprobes"):
        await extract_audio_track(str(src), scratch_dir=tmp_path / "scratch")

    assert list((tmp_path / "scratch").iterdir()) == []
    assert src.exists()


async def test_a_failed_splice_write_is_reported_and_leaves_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    src = tmp_path / "junk_prefixed.mp3"
    _write_misdetected(src)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([_FakeCommunicateProc(0, stdout=_probe_with_format([], "vvc"))]))

    def _disk_full(_file_path: str, _end: int, _offset: int, dest_path: Path) -> None:
        dest_path.write_bytes(b"partial")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(video_audio, "_write_splice", _disk_full)

    with pytest.raises(AudioExtractionError, match="could not write the spliced MPEG stream"):
        await extract_audio_track(str(src), scratch_dir=tmp_path / "scratch")

    assert list((tmp_path / "scratch").iterdir()) == []


async def test_cancellation_during_the_splice_reprobe_leaves_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    src = tmp_path / "junk_prefixed.mp3"
    _write_misdetected(src)
    first = _FakeCommunicateProc(0, stdout=_probe_with_format([], "vvc"))
    calls = 0

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return first
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    with pytest.raises(asyncio.CancelledError):
        await extract_audio_track(str(src), scratch_dir=tmp_path / "scratch")

    assert list((tmp_path / "scratch").iterdir()) == []


async def test_an_out_of_bounds_tag_region_keeps_the_no_audio_outcome(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A junk ID3v2 header claiming far past the file: not a candidate, nothing read or written."""
    src = tmp_path / "junk_header.mp3"
    src.write_bytes(b"ID3\x04\x00\x00\x7f\x7f\x7f\x7f" + _L3_FRAME * 12)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _make_fake_exec([_FakeCommunicateProc(0, stdout=_probe_with_format([], "vvc"))]))

    with pytest.raises(NoAudioTrackError):
        await extract_audio_track(str(src), scratch_dir=tmp_path / "scratch")

    assert not (tmp_path / "scratch").exists()
