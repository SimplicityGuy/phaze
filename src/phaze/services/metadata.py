"""Effect and error-policy boundary for audio metadata extraction."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import struct
from typing import Any, NamedTuple
import uuid

import mutagen
from mutagen.asf import ASF
from mutagen.mp3 import MP3, MPEGInfo
import structlog

from phaze.schemas.agent_metadata import MAX_BITRATE_BPS
from phaze.services import mpeg_frames
from phaze.services.metadata_parsing import (
    _first_str,
    _parse_track,
    _parse_year,
    _raw_genre_value,
    _raw_track_text,
    normalize_track_number_text,
    normalize_year_text,
    parse_format_tags,
)
from phaze.services.pg_text import sanitize_pg_text
from phaze.services.raw_tag_filter import is_picture_tag_key


logger = structlog.get_logger(__name__)

__all__ = [
    "ExtractedTags",
    "TagReadError",
    "_first_str",
    "_parse_track",
    "_parse_year",
    "_raw_genre_value",
    "_raw_track_text",
    "extract_tags",
    "normalize_track_number_text",
    "normalize_year_text",
]


class TagReadError(Exception):
    """Raised by :func:`extract_tags` in ``strict`` mode when a file cannot be read/parsed.

    The default (non-strict) reader swallows PARSE failures into an all-``None``
    :class:`ExtractedTags` (I/O failures propagate as ``OSError`` -- phaze-todn), which is
    correct for best-effort ingestion but wrong for verify-after-write: there a swallowed
    re-read is indistinguishable from a file that genuinely has no tags (phaze-vq3g).
    ``strict=True`` raises this instead so the caller can tell "could not re-read" apart
    from "tags absent".
    """


def _io_cause(exc: BaseException) -> OSError | None:
    """Return the ``OSError`` in *exc*'s explicit cause chain, if any (phaze-todn).

    mutagen wraps open/read failures in ``MutagenError`` (raised ``from`` the original
    ``OSError``), so classifying an extraction failure as I/O-vs-parse requires walking
    ``__cause__``. Only the explicit chain is inspected -- ``__context__`` can carry an
    unrelated exception that happened to be in flight.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError):
            return current
        current = current.__cause__
    return None


def _read_failure_result(file_path: str, strict: bool, exc: Exception) -> ExtractedTags:
    """Apply strict-vs-ingest and I/O-vs-parse policy to one mutagen open failure."""
    if strict:
        msg = f"failed to read tags from {file_path}: {exc}"
        raise TagReadError(msg) from exc
    if isinstance(exc, OSError):
        # phaze-todn: a read failure is NOT 'no tags' -- let the caller's failure/retry
        # machinery run instead of recording an empty successful extraction. Bare `raise`
        # (not `raise exc from exc`): re-raising `exc` as its own cause makes
        # `exc.__cause__ is exc`, a self-referential chain that any `__cause__` walker
        # without a cycle guard loops on forever.
        raise
    io_error = _io_cause(exc)
    if io_error is not None:
        # mutagen wraps open/read OSErrors in MutagenError (which does NOT subclass
        # OSError), so unwrap and re-raise the underlying I/O failure -- same phaze-todn
        # rule as the direct-OSError branch above.
        raise io_error from exc
    # The file was readable but mutagen could not parse it (corrupt/exotic tag data):
    # a genuinely-unparseable-tags case, kept as an empty successful extraction.
    logger.debug("Failed to parse tags with mutagen: %s", file_path)
    return ExtractedTags()


@dataclass
class ExtractedTags:
    """Normalized tag data extracted from an audio/video file."""

    artist: str | None = None
    title: str | None = None
    album: str | None = None
    year: int | None = None
    genre: str | None = None
    track_number: int | None = None
    duration: float | None = None
    bitrate: int | None = None
    raw_tags: dict[str, Any] = field(default_factory=dict)
    # phaze-2zl7: RAW (un-normalized) text for the three fields whose normalization is lossy --
    # ``year``/``track_number``/``genre`` above discard information ``_parse_year``/``_parse_track``/
    # ``_first_str`` intentionally trim for search/matching (a full release date truncates to a
    # 4-digit year, "N/total" drops the total, a multi-value genre keeps only the first). A caller
    # that needs to faithfully RESTORE what was on disk (an undo snapshot) should prefer these over
    # the normalized fields above; see ``tag_writer._extract_before_tags``. ``None`` iff the
    # corresponding normalized field is also ``None`` (the tag is genuinely absent).
    raw_year: str | None = None
    raw_track_number: str | None = None
    # phaze-z2u08: a MULTI-value genre tag (e.g. two Vorbis ``genre`` comments) is a ``list[str]``
    # here -- every value kept separate, never joined into one string -- so a write path can put
    # them back on disk as distinct frames/comments/atoms. A single-value genre stays a plain
    # ``str``, unchanged from before. See ``_raw_genre_value``.
    raw_genre: str | list[str] | None = None
    # phaze-v03x9: True when ``duration`` was recomputed from the real MPEG frames because mutagen
    # parsed an MP3 behind a junk prefix wrongly (see ``_junk_prefix_corrected_stream``). The
    # duration is then NOT mutagen's tag/header-reported length, and a display must not say so.
    duration_corrected: bool = False


# Compatibility alias: callers/tests historically imported the sanitizer through this module.
_sanitize_pg_text = sanitize_pg_text


def _serialize_tag_value(value: Any) -> str | list[str] | None:
    """Serialize one tag value, filtering binary payloads without nested control flow."""
    if isinstance(value, bytes):
        return None
    if isinstance(value, list):
        serialized = [_sanitize_pg_text(str(item)) for item in value if not isinstance(item, bytes)]
        return serialized or None
    return _sanitize_pg_text(str(value))


def _serialize_tags(tags: Any) -> dict[str, Any]:
    """Best-effort JSON-safe raw tag dump, excluding artwork and binary values."""
    if tags is None:
        return {}
    try:
        items: list[tuple[str, Any]] = list(tags.items()) if hasattr(tags, "items") else []
    except Exception:
        return {}

    result: dict[str, Any] = {}
    for key, value in items:
        str_key = _sanitize_pg_text(str(key))
        if is_picture_tag_key(str_key):
            continue
        try:
            serialized = _serialize_tag_value(value)
            if serialized is not None:
                result[str_key] = serialized
        except Exception:
            logger.debug("Failed to serialize tag %s", str_key)
    return result


def _plausible_bitrate(file_path: str, value: Any) -> int | None:
    """Return the reader's container bitrate in bps, or ``None`` with a warning when implausible.

    mutagen's ASF reader takes the bitrate from WHICHEVER stream-properties object it parses
    last and always decodes it as WAVEFORMATEX, so on a .wmv whose video stream follows its
    audio stream the value is bytes of the video stream's BITMAPINFOHEADER prefix -- billions of
    bps, past the int4 column (phaze-3p82d). Dropping it here, rather than letting
    ``MetadataWriteRequest`` reject the whole body, keeps every other field of the extraction.
    ASF bitrates now come from :func:`_asf_audio_bitrate` (phaze-7e1xl); this stays the backstop.
    """
    if value is None:
        return None
    bitrate = int(value)
    if 0 <= bitrate <= MAX_BITRATE_BPS:
        return bitrate
    logger.warning("implausible container bitrate dropped", file_path=file_path, bitrate=bitrate, max_bitrate=MAX_BITRATE_BPS)
    return None


# ASF spec GUIDs, in the on-disk (little-endian) byte order mutagen keeps them in.
_ASF_STREAM_PROPERTIES = uuid.UUID("B7DC0791-A9B7-11CF-8EE6-00C00C205365").bytes_le
_ASF_AUDIO_MEDIA = uuid.UUID("F8699E40-5B4D-11CF-A8FD-00805F5C442B").bytes_le
# A Stream Properties payload opens with its 16-byte stream-type GUID; its type-specific data
# starts at byte 54, and for an audio stream that is a WAVEFORMATEX whose nAvgBytesPerSec
# (DWORD) sits 8 bytes in.
_ASF_AVG_BYTES_PER_SEC = slice(62, 66)


def _asf_audio_bitrate(audio: ASF) -> int | None:
    """Return the first AUDIO stream's bitrate in bps from an ASF header, or ``None`` if it has none.

    mutagen 1.48.1 decodes EVERY stream-properties object as WAVEFORMATEX and keeps the last one,
    without checking the stream type, so on a .wmv whose video stream follows its audio stream
    ``info.bitrate`` is bytes of the video stream's BITMAPINFOHEADER (phaze-3p82d). The header
    objects mutagen already parsed still carry each stream's raw payload, so the audio stream is
    re-read here by its stream-type GUID (phaze-7e1xl). Read-only: the tag WRITE path still goes
    through stock mutagen, untouched.
    """
    for obj in audio._header.objects:
        data = obj.data
        if obj.GUID == _ASF_STREAM_PROPERTIES and data[:16] == _ASF_AUDIO_MEDIA and len(data) >= _ASF_AVG_BYTES_PER_SEC.stop:
            (avg_bytes_per_sec,) = struct.unpack("<I", data[_ASF_AVG_BYTES_PER_SEC])
            return int(avg_bytes_per_sec) * 8
    return None


# mutagen layer -> the codec name :func:`mpeg_frames.detect_misdetection` expects for it.
_LAYER_CODEC = {1: "mp1", 2: "mp2", 3: "mp3"}


class _CorrectedStream(NamedTuple):
    """What the real MPEG stream behind a junk prefix reports: seconds and bits per second."""

    length: float
    bitrate: int | None


def _junk_prefix_corrected_stream(file_path: str, audio: Any) -> _CorrectedStream | None:
    """The real duration and bitrate of an MP3 whose frames sit behind a junk prefix, or ``None`` (phaze-v03x9).

    Epic ``phaze-pjkbu``: mutagen can resync into the junk as a different layer (the trigger file
    stored 15,567 s for a 50:27 recording). The analyze lane already finds the real stream with
    :mod:`phaze.services.mpeg_frames`; this asks the SAME detector so both stages agree on where it
    starts.

    **Gate (cheap, no ffprobe here).** The frame-chain parse reads up to 64 MiB, so it must not run
    for the ~94k MP3s that are fine. It runs only when mutagen read an MP3 with ``sketchy`` set or a
    layer other than 3. The measured misdetection that mutagen gets wrong (the trigger) satisfies
    both; the three raw-VVC files mutagen reads correctly (layer 3, not sketchy) never reach the
    parse and keep mutagen's length. A real Layer 2 file passes the gate but its chain layer equals
    mutagen's and its first frame IS the chain's start, so it is not flagged and its length is unchanged.

    **Layer-agnostic case (phaze-dn0km).** When the junk holds a short chain that parses as Layer 3
    and the real stream is Layer 3 too, the layer comparison cannot tell them apart. mutagen's
    ``info.frame_offset`` can: a flagged file is one whose first frame sits before the first
    8-frame chain. Blast radius: the corpus scan (``docs/spikes/phaze-di48m-mp3-junk-prefix-scan.md``)
    measured 0 files of this shape, so this closes a coverage gap and changes no stored value today.

    **Duration.** ``MPEGInfo(offset=splice_offset)`` is mutagen's own reader started on the real
    first frame: it reads an Xing/VBRI header when present (exact for VBR) and otherwise estimates
    from the bytes after that frame (exact for CBR), with the same bounded I/O as any mutagen open.
    The same ``MPEGInfo`` supplies the bitrate (the Xing average for VBR): mutagen's own read took
    both from the misparsed junk frame, so correcting only the length would leave a wrong bitrate
    beside a right duration. No separate source marker: ``duration_source`` already says the
    stream was re-read (the implementer's decision).
    """
    info = getattr(audio, "info", None)
    if not isinstance(audio, MP3) or info is None:
        return None
    layer = getattr(info, "layer", None)
    if not getattr(info, "sketchy", False) and layer == 3:
        return None
    try:
        window = mpeg_frames.read_scan_window(file_path)
        if window is None:
            return None
        verdict = mpeg_frames.detect_misdetection(window, _LAYER_CODEC.get(layer) if isinstance(layer, int) else None)
        if verdict.splice_offset is None:
            return None
        # A different layer is one proof that mutagen synced inside the junk. The other is that mutagen's first frame
        # starts BEFORE the real chain: a short junk chain that parses as Layer 3 beside a real Layer 3 stream.
        frame_offset = getattr(info, "frame_offset", None)
        started_in_junk = isinstance(frame_offset, int) and frame_offset < verdict.splice_offset
        if not (verdict.misdetected or started_in_junk):
            return None
        with Path(file_path).open("rb") as fh:
            real = MPEGInfo(fh, offset=verdict.splice_offset)
    except (OSError, mutagen.MutagenError):
        # Unreadable or unparseable head: keep what mutagen reported, as before this check existed.
        logger.warning("mpeg_duration_correction_failed", file=file_path)
        return None
    length = float(real.length)
    if length <= 0:
        return None
    return _CorrectedStream(length=length, bitrate=_plausible_bitrate(file_path, getattr(real, "bitrate", None)))


def extract_tags(file_path: str, *, strict: bool = False) -> ExtractedTags:
    """Extract audio tags from a file using mutagen.

    Returns an ExtractedTags dataclass with normalized fields and raw tag dump. A file that opens
    cleanly but is unrecognized or carries no/unparseable tags returns ExtractedTags with all
    None fields and an empty raw_tags dict.

    An I/O failure (``OSError``, incl. ``FileNotFoundError`` -- the file is missing, or the
    media mount hiccuped) PROPAGATES instead of degrading to an empty result (phaze-todn):
    swallowing it here made the metadata stage report a successful all-``None`` extraction for a
    file it never read, permanently masking the failure from the task's terminal-failure/retry
    machinery. Callers that want the degrade behavior must catch ``OSError`` explicitly.

    Args:
        file_path: Path to the audio file.
        strict: When ``True``, an open/parse failure (or an unrecognized-format file) raises
            :class:`TagReadError` instead of being swallowed into an all-``None`` result. Verify
            paths use this so a re-read failure is distinguishable from genuinely-absent tags
            (phaze-vq3g). A file that opens cleanly but carries no tags is NOT an error -- it
            returns an all-``None`` result in both modes.

    Raises:
        OSError: The file could not be READ (non-strict mode). Distinct from "the file has no
            tags", which stays a successful empty extraction.
        TagReadError: Any open/parse failure in ``strict`` mode (phaze-vq3g).
    """
    try:
        audio = mutagen.File(file_path)
    except Exception as exc:
        return _read_failure_result(file_path, strict, exc)

    if audio is None:
        if strict:
            msg = f"{file_path} is not a recognized audio file on re-read"
            raise TagReadError(msg)
        return ExtractedTags()

    info = getattr(audio, "info", None)
    length = getattr(info, "length", None)
    duration = float(length) if length is not None and length > 0 else None
    corrected = _junk_prefix_corrected_stream(file_path, audio)
    raw_bitrate = _asf_audio_bitrate(audio) if isinstance(audio, ASF) else getattr(info, "bitrate", None)
    bitrate = _plausible_bitrate(file_path, raw_bitrate)
    if corrected is not None:
        logger.info(
            "mpeg_stream_corrected",
            file=file_path,
            mutagen_length=duration,
            corrected_length=corrected.length,
            mutagen_bitrate=bitrate,
            corrected_bitrate=corrected.bitrate,
        )
        duration = corrected.length
        bitrate = corrected.bitrate

    tags = audio.tags
    raw_tags = _serialize_tags(tags)
    parsed = parse_format_tags(audio, tags)
    return ExtractedTags(
        artist=parsed.artist,
        title=parsed.title,
        album=parsed.album,
        year=parsed.year,
        genre=parsed.genre,
        track_number=parsed.track_number,
        duration=duration,
        duration_corrected=corrected is not None,
        bitrate=bitrate,
        raw_tags=raw_tags,
        raw_year=parsed.raw_year,
        raw_track_number=parsed.raw_track_number,
        raw_genre=parsed.raw_genre,
    )
