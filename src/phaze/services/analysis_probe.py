"""D-10 duration probe: read a file's audio duration via ``ffprobe``, never by decoding.

Extracted VERBATIM from ``services/analysis.py`` (phaze-bk9el.15) -- the probe, its JSON
reader and its fatal error type. No essentia import and no dependency on the analysis
pipeline; nothing here touches D-07, D-08 or D-09.

``services/analysis.py`` re-exports :class:`AnalysisProbeError` and
:func:`_probe_duration_sec`, so ``analyze_file`` still resolves the probe through that
module's globals and ``patch("phaze.services.analysis._probe_duration_sec", ...)`` -- the
patch target 20+ tests use -- keeps working unchanged. ``subprocess`` is patched at
``phaze.services.analysis_probe.subprocess.run``, i.e. here, where the call now lives.

phaze-evt9d adds the second thing that has to be known about a file BEFORE essentia opens it:
whether the installed essentia can decode its audio codec at all (:func:`decodable_codecs`,
below). That one does load essentia, but only inside the function, and the processes that make
the transcode decision never call it: they run this module as ``python -m
phaze.services.analysis_probe <codec_name> ...`` (:func:`main`), so importing this module stays
essentia-free.
"""

from __future__ import annotations

import ctypes
import json
import subprocess  # nosec B404  # ffprobe duration probe (D-10); fixed argv, no shell
import sys
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence


# Bound on the ffprobe stderr excerpt carried in an AnalysisProbeError message. The error text
# is stored (truncated again by the callers' own _ERROR_DETAIL_MAX) and read by an operator --
# enough for ffprobe's actual complaint, never an unbounded string.
_PROBE_STDERR_MAX = 500


class AnalysisProbeError(RuntimeError):
    """``ffprobe`` could not read a usable duration for the file (phaze-l832u, D-10).

    Raised by :func:`_probe_duration_sec` when ffprobe cannot be run, exits nonzero, emits
    unparseable output, or reports no positive duration for any audio stream or for the
    container. FATAL by design and NOT caught anywhere below :func:`analyze_file`: this probe is
    the reason a mis-suffixed or undecodable download fails loudly with a stored
    ``error_message`` instead of recording a NULL-everything "success". Distinct from
    :class:`AnalysisDecodeError` (headers readable, every WINDOW undecodable) so the stored
    failure text says which of the two happened without re-running anything.
    """


def _probe_duration_sec(file_path: str) -> float:
    """Return total audio duration in seconds WITHOUT materializing PCM, via ``ffprobe``.

    D-10 DECISION RECORD -- ffprobe, not ``es.MetadataReader`` (phaze-l832u)
    ----------------------------------------------------------------------
    This probe used to read ``es.MetadataReader`` output index 8, and **``es.MetadataReader``
    returns ``0`` for Matroska on the platform this ships on**. That was harmless
    while every file reaching :func:`analyze_file` was the archive's own mp3/m4a/ogg, and fatal
    the moment phaze-3ea41 put an unconditional pre-analysis remux to ``.mka`` in front of it --
    ``total_sec == 0`` makes :func:`_iter_windows` yield nothing, both ``*_total`` counts land on
    0, and the zero-window guard fails the file after "analyzing" it in ~4 s. Measured inside the
    deployed 2026.8.3 agent image, on one file, three ways::

        original .mp3   MetadataReader duration = 90
        remuxed  .mka   MetadataReader duration = 0
        remuxed  .mka   ffprobe        duration = 90.044000

    WHAT MAKES ``MetadataReader`` RETURN 0 HERE -- CORRECTED 2026-08-22 (phaze-gppj2)
    ..................................................................................
    This record used to say "MetadataReader is TagLib, and TagLib cannot read a duration out of
    Matroska". **The conclusion is correct and is confirmed by measurement; that mechanism was
    never verified and is not what the evidence shows.** It is recorded here because a decision
    record that explains an incident by an unverified mechanism is worse than one that says the
    mechanism is unknown -- it stops anyone looking further.

    Measured inside ``ghcr.io/simplicityguy/phaze:latest`` -- the deployed image, ffmpeg 7.1.5,
    real essentia-tensorflow -- and reproduced identically in ``ghcr.io/actions/actions-runner``::

        .mka   MetadataReader duration = 0   samplerate = 0
        .mp3   MetadataReader duration = 3   samplerate = 44100
        .m4a   MetadataReader duration = 2   samplerate = 44100

    Two candidate mechanisms were RULED OUT by measurement, not by argument:

    * **Not the ffmpeg version.** 7.1.5, 8.1.2 and 9.0.1 all mux a ``.mka`` that macOS reads
      fine. (This matters because the CI/production ffmpeg split in ADR-0013 (ffmpeg pin) section 7 was
      briefly suspected of causing this. It does not, and that decision needs no amendment on
      account of this finding.)
    * **Not codec support.** ``.mp3`` and ``.m4a`` read fine in the same container, same binary,
      same run -- only the Matroska metadata read fails.

    **The variable is the essentia WHEEL.** The linux x86_64 wheel cannot read Matroska metadata;
    the macOS arm64 wheel can. BOTH CI and production run the linux one, which is why a developer
    on macOS sees the opposite of what production does. WHICH COMPONENT INSIDE THAT WHEEL IS
    RESPONSIBLE WAS NOT ESTABLISHED -- TagLib is a plausible suspect and nothing more. Do not
    re-assert it without measuring it.

    ARE phaze-3ea41's GUARDS STILL LOAD-BEARING? **YES.** MetadataReader reads 0 from a ``.mka``
    on the deployed platform TODAY, so the zero-duration shape remains reachable for any path
    that trusts it. Nothing here weakens the ADR-0012 (verification fidelity and operator attribution) rule 3 lesson either; that lesson -- verify
    with the artifact's REAL consumer, not the tool that produced it -- is what surfaced this
    misattribution in the first place.

    The real consumer of the ``.mka`` is ``ffprobe``, and ``src/`` contains NO ``MetadataReader``
    call site at all: every remaining mention is a comment explaining why it is not used.

    Only the metadata probe was ever broken -- essentia DECODES the ``.mka`` correctly (the same
    measurement got 2/2 windows out of it). So the fix is the probe, not the container: ffprobe
    reads a duration out of every container the pipeline can produce, including the ``.mka``
    extraction intermediate a VIDEO container still legitimately goes through (which is why
    merely gating the remux would have left phaze-3ea41's actual feature broken in exactly the
    same way -- see the epic's design note).

    ffprobe is the sanctioned tool here (never the abandoned ``ffmpeg-python``) and is already
    how ``services/video_audio.py::probe_container_streams`` talks to the same binary; this is the
    established invocation shape, not a third style. Like MetadataReader it reads container and
    stream headers only -- it never decodes PCM.

    The longest AUDIO STREAM's own ``duration`` is preferred, with the container-level
    ``format.duration`` as the fallback -- see :func:`_duration_from_ffprobe_payload` for why
    that order and not the other. A failure here stays FATAL and propagates as
    :class:`AnalysisProbeError` -- this function is the reason a mis-suffixed or undecodable
    download fails loudly instead of recording a NULL-everything success.

    Deliberately UNBOUNDED (no ``timeout=``), matching the MetadataReader call it replaces and
    ``video_audio.py``'s own ffprobe: a header read is not a wall clock to bound (D-01 /
    phaze-1b39), and a genuinely wedged probe is already covered by the analysis child's
    progress-based stall watchdog (D-08) in the lane above.
    """
    argv = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_entries",
        "format=duration:stream=duration",
        "-select_streams",
        "a",
        file_path,
    ]
    try:
        # Fixed argv, never a shell, no interpolation (services/analysis_sizing.py convention).
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603  # nosec B603
    except OSError as exc:
        msg = f"ffprobe could not be run to probe the duration of {file_path!r}: {exc}"
        raise AnalysisProbeError(msg) from exc
    if proc.returncode != 0:
        msg = f"ffprobe failed (exit {proc.returncode}) probing the duration of {file_path!r}: {proc.stderr.strip()[:_PROBE_STDERR_MAX]}"
        raise AnalysisProbeError(msg)
    try:
        payload = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        msg = f"ffprobe produced non-JSON output probing the duration of {file_path!r}"
        raise AnalysisProbeError(msg) from exc
    duration = _duration_from_ffprobe_payload(payload)
    if duration is None:
        msg = f"ffprobe reported no readable audio duration for {file_path!r}"
        raise AnalysisProbeError(msg)
    return duration


def _duration_from_ffprobe_payload(payload: Any) -> float | None:
    """Pull a duration (seconds) out of ffprobe's JSON, or ``None`` when it carries none.

    The caller's argv selects AUDIO streams only, so ``streams[].duration`` is the length of
    the material :func:`analyze_file` will actually window -- preferred over the container-level
    ``format.duration``, which on a container carrying anything besides that audio (a video
    track running past the end of the audio, a trailing chapter/attachment) describes the
    CONTAINER's span rather than the audio's, and would hand ``_iter_windows`` windows that lie
    past the last sample. ``format.duration`` is the fallback because Matroska -- the very
    container the extraction step produces -- routinely records its duration at container level
    and reports ``N/A`` per stream, which is precisely the case that must not come back 0.

    ffprobe writes the literal ``"N/A"`` for an unknown duration: any entry that fails to parse,
    or is not strictly positive, is skipped rather than allowed to become a silent 0.0 (the
    exact shape this whole function exists to stop returning). ``None`` means every candidate
    was unusable, which the caller turns into a hard failure.
    """

    def _longest(values: list[Any]) -> float | None:
        best: float | None = None
        for raw in values:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if value > 0 and (best is None or value > best):
                best = value
        return best

    if not isinstance(payload, dict):
        return None
    streams = payload.get("streams")
    stream_durations = [s.get("duration") for s in streams if isinstance(s, dict)] if isinstance(streams, list) else []
    from_streams = _longest(stream_durations)
    if from_streams is not None:
        return from_streams
    fmt = payload.get("format")
    return _longest([fmt.get("duration")]) if isinstance(fmt, dict) else None


# phaze-evt9d: which audio codecs the INSTALLED essentia can decode, asked of essentia itself.
#
# WHY ASK THE LIBRARY, AND NOT A TABLE
# ------------------------------------
# The essentia wheels bundle their OWN FFmpeg, and what it can decode differs by platform. Measured
# 2026-11-29, synthetic audio only: the PyPI Linux x86_64 wheels ``essentia`` and
# ``essentia-tensorflow`` 2.1b6.dev1438 (the build CI and the amd64 images run) have no Opus decoder,
# while the macOS arm64 wheel decodes Opus. ``Dockerfile.agent-arm64`` builds essentia from source
# against Debian's system libavcodec, so its set is a third one again. The system ``ffmpeg`` binary
# says nothing about any of them. A pinned table would be right for at most one of the three; the
# library that is about to decode the file is right for all of them.
#
# WHY THE LOOKUP IS ``avcodec_descriptor_get_by_name`` + ``avcodec_find_decoder``
# -------------------------------------------------------------------------------
# That is the question essentia's ``AudioLoader`` itself asks when it opens a file: it resolves the
# stream's ``codec_id`` with ``avcodec_find_decoder`` and throws ``Unsupported codec`` on ``NULL``.
# ``ffprobe``'s ``codec_name`` is the codec DESCRIPTOR's name (``avcodec_get_name``), not a decoder's
# name: ``mp3`` is decoded by ``mp3float``, ``aac`` by ``aac`` or ``aac_fixed``. So the name is turned
# into its codec id through essentia's own descriptor table and the decoder looked up by id, exactly
# as the loader does. A name essentia's FFmpeg has no descriptor for is not decodable by it.
#
# The symbols are resolved through ``essentia._essentia``'s own handle. On the wheels FFmpeg is linked
# statically into that extension and exported from it; on a source build it lives in the system
# libavcodec the extension links, which the same handle reaches (``dlsym`` on a ``dlopen`` handle
# searches the object's dependencies too).
#
# **The crash this prevents.** When ``AudioLoader`` meets a codec it cannot decode, it throws before
# initialising its ``AVPacket``, and its destructor then frees that uninitialised packet: a native
# abort Python cannot catch (phaze-j4xxl; upstream MTG/essentia#1568). So the only safe way to learn
# "essentia cannot decode this" is to ask BEFORE essentia opens the file, which is what this does.

DECODER_PROTOCOL_PREFIX = "phaze-essentia-decoders:"


def decodable_codecs(codec_names: Iterable[str]) -> dict[str, bool]:
    """In THIS process, ask the loaded essentia's libavcodec whether it can decode each codec.

    Imports essentia, so it belongs only in a process that may load it: this module's own
    ``__main__``, or a test. Raises ``ImportError`` without essentia and ``AttributeError`` when
    the library does not expose the two lookups; the caller treats either as "unknown".
    """
    import essentia._essentia as native  # noqa: PLC0415 -- deferred: loading essentia is this function's job

    lib = ctypes.CDLL(native.__file__)
    get_descriptor = lib.avcodec_descriptor_get_by_name
    get_descriptor.restype = ctypes.c_void_p
    get_descriptor.argtypes = [ctypes.c_char_p]
    find_decoder = lib.avcodec_find_decoder
    find_decoder.restype = ctypes.c_void_p
    find_decoder.argtypes = [ctypes.c_int]

    verdicts: dict[str, bool] = {}
    for name in codec_names:
        descriptor = get_descriptor(name.encode())
        if not descriptor:
            verdicts[name] = False
            continue
        # AVCodecDescriptor's first member is ``enum AVCodecID id`` in every FFmpeg release.
        codec_id = ctypes.c_int.from_address(descriptor).value
        verdicts[name] = bool(find_decoder(codec_id))
    return verdicts


def main(argv: Sequence[str] | None = None) -> int:
    """Print :data:`DECODER_PROTOCOL_PREFIX` + the JSON verdicts for every codec name in ``argv``."""
    names = list(sys.argv[1:] if argv is None else argv)
    verdicts = decodable_codecs(names)
    # stdout carries this one line. essentia and TensorFlow log to stderr, but the prefix means
    # the parent never depends on that staying true.
    print(DECODER_PROTOCOL_PREFIX + json.dumps(verdicts), flush=True)  # noqa: T201 -- the protocol line
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through a real subprocess in tests
    raise SystemExit(main())
