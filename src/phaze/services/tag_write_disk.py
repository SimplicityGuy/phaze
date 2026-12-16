"""Format-aware tag writing + verify-after-write -- the pure ON-DISK half (phaze-6bkk).

Split out of ``phaze.services.tag_writer`` so the code that actually touches the archive can
run where the archive actually is. Under DIST-01 the api and controller containers hold NO media
mount, so every mutagen ``save()`` in this module executes on the FILE SERVER, inside the agent
worker's ``meta`` lane (``phaze.tasks.tag_write.write_file_tags``). ``phaze.services.tag_writer``
keeps the control-plane orchestration (audit row + enqueue) and re-exports these helpers so
existing imports are unchanged.

This module MUST NOT import ``phaze.database``, ``phaze.models.*``, or SQLAlchemy -- it is loaded
inside the agent worker process (D-25 import boundary, ``tests/shared/core/test_task_split.py``).
The statuses it returns come from the DB-free :mod:`phaze.enums.tag_write`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
import unicodedata

import mutagen
from mutagen.id3 import TALB, TCON, TDRC, TIT2, TPE1, TRCK
import structlog

from phaze.enums.tag_write import TagWriteStatus
from phaze.services.metadata import TagReadError, extract_tags, normalize_track_number_text, normalize_year_text
from phaze.services.tag_formats import TagFormat, resolve_tag_format


if TYPE_CHECKING:
    from collections.abc import Callable


logger = structlog.get_logger(__name__)

# Write maps: field name -> format-specific key/class
_WRITE_ID3_MAP: dict[str, type] = {
    "artist": TPE1,
    "title": TIT2,
    "album": TALB,
    "year": TDRC,
    "genre": TCON,
    "track_number": TRCK,
}

_WRITE_VORBIS_MAP: dict[str, str] = {
    "artist": "artist",
    "title": "title",
    "album": "album",
    "year": "date",
    "genre": "genre",
    "track_number": "tracknumber",
}

_WRITE_MP4_MAP: dict[str, str] = {
    "artist": "\xa9ART",
    "title": "\xa9nam",
    "album": "\xa9alb",
    "year": "\xa9day",
    "genre": "\xa9gen",
    "track_number": "trkn",
}

# phaze-wt9vw. ASF (.wma) attribute names, DERIVED BY MEASUREMENT against a real consumer rather
# than from the spec alone. Each candidate below was written to a real ffmpeg-produced .wma on its
# own and the file handed to ``es.MetadataReader``; only these six were honoured:
#
#   artist        Author           <- NOT "WM/AlbumArtist" (reads back as album_artist, not artist)
#   title         Title            <- NOT "WM/Title"       (not honoured at all)
#   album         WM/AlbumTitle    <- NOT "WM/Album"       (not honoured at all)
#   year          WM/Year          <- NOT "WM/OriginalReleaseYear"
#   genre         WM/Genre         <- NOT "WM/GenreID"
#   track_number  WM/TrackNumber   <- NOT "WM/Track"
#
# The same probe is why ``ffprobe`` is not the oracle for this map and must not be substituted for
# one: ffmpeg's ASF demuxer passes UNKNOWN extended-content attributes through verbatim, so it
# reported ``artist`` both for the correct ``Author`` and for the bogus lowercase ``artist`` the
# pre-fix code wrote. It cannot tell a correct ASF tag from the defect. ``es.MetadataReader``
# distinguishes them completely, and pins this table in
# ``tests/review/services/test_tag_write_real_containers.py``.
_WRITE_ASF_MAP: dict[str, str] = {
    "artist": "Author",
    "title": "Title",
    "album": "WM/AlbumTitle",
    "year": "WM/Year",
    "genre": "WM/Genre",
    "track_number": "WM/TrackNumber",
}

# phaze-52qd: the full set of core tag fields a write/undo snapshot must span. ``_extract_before_tags``
# records EVERY one of these -- ``None`` where the field is absent on disk -- so an undo can DELETE a
# frame the write added, not merely leave it.
_CORE_TAG_FIELDS: tuple[str, ...] = ("artist", "title", "album", "year", "genre", "track_number")


class TagSaveError(OSError):
    """A mutagen save was attempted; its on-disk result may be partial."""


def _save_kwargs_for(fmt: TagFormat, audio: Any) -> dict[str, Any]:
    """The ``audio.save()`` arguments that keep an ID3 tag at the version the file already has (phaze-fcxjq).

    Only the ID3 family has a version choice (MP3, and WAV/AIFF through their ID3 containers).
    A file whose ID3 tag is v2.3 is saved as v2.3, with ``v23_sep="/"`` so a multi-value genre is
    joined the way v2.3 expects. Every other case keeps mutagen's default (v2.4), including a
    file with no tag yet, which ``write_tags`` has just created with ``add_tags()``. Must be
    called before the writer runs.
    """
    if fmt is not TagFormat.ID3:
        return {}
    version = getattr(audio.tags, "version", None)
    if version is not None and version[:2] == (2, 3):
        return {"v2_version": 3, "v23_sep": _ID3_V23_SEPARATOR}
    return {}


def write_tags(file_path: str, tags: dict[str, str | int | list[str] | None]) -> None:
    """Write tags to an audio file using format-aware mutagen methods.

    Supports ID3 (MP3), Vorbis (OGG/FLAC/OPUS), and MP4 (M4A) formats.

    Args:
        file_path: Path to the audio file.
        tags: Dict of field names to values. A ``None`` value DELETES the corresponding
            frame/atom/comment (phaze-52qd: this is how an undo removes a tag a prior write
            added). A field that is simply absent from the dict is left untouched. A
            ``list[str]`` value (phaze-z2u08: currently only ``genre``, via an undo snapshot's
            raw multi-value capture) writes one frame/comment/atom PER entry, verbatim -- not
            joined into a single value.

    Raises:
        ValueError: If the file is not a recognized audio format.
        UnsupportedTagFormatError: If it opens but belongs to no tag family phaze can write
            (phaze-wt9vw). A ``ValueError`` subclass, so existing ``except ValueError`` callers
            are unaffected. This REPLACES the previous ``else: _write_vorbis(...)`` arm, which
            wrote Vorbis comment keys into whatever container it was handed -- for ASF (.wma)
            that produced a file no format-correct reader could see, which phaze's own
            verify-after-write then confirmed as COMPLETED. Refusing is the point: a write that
            cannot be done correctly must fail loudly rather than succeed wrongly.
    """
    audio = mutagen.File(file_path)
    if audio is None:
        msg = f"{file_path} is not a recognized audio file"
        raise ValueError(msg)

    # Ensure tags container exists. This MUST precede resolve_tag_format: for WAVE and AIFF,
    # ``add_tags()`` is what installs the ``_WaveID3`` / ``_IFFID3`` container the resolver
    # identifies as ID3. Reordering these two lines silently reroutes .wav and .aiff away from
    # the ID3 writer -- see resolve_tag_format's docstring and
    # tests/review/services/test_tag_write_real_containers.py::test_dispatch_branch_taken_per_container.
    if audio.tags is None:
        audio.add_tags()

    fmt = resolve_tag_format(audio, audio.tags)
    # phaze-fcxjq: read the ID3 version the file already carries BEFORE the write. mutagen's
    # default save is v2.4 for every container, so an unconditional save() silently converts a
    # v2.3 file, and older DJ hardware reads only v2.3.
    save_kwargs = _save_kwargs_for(fmt, audio)
    writer = _WRITERS[fmt]
    writer(audio, tags)

    try:
        audio.save(**save_kwargs)
    except Exception as exc:
        # ID3.save writes v2 bytes before its v1 tail operation. A save exception cannot
        # prove no mutation, unlike failures loading the file or preparing in-memory tags.
        raise TagSaveError(str(exc)) from exc


def _write_id3(audio: Any, tags: dict[str, str | int | list[str] | None]) -> None:
    """Write ID3 frames to an MP3 file. A ``None`` value DELETES the frame (phaze-52qd).

    phaze-z2u08: a ``list[str]`` value (a multi-value genre undo snapshot) writes ONE TCON frame
    with every entry as a separate ``text`` list item, instead of collapsing it to a single value.
    """
    for field, value in tags.items():
        frame_cls = _WRITE_ID3_MAP.get(field)
        if frame_cls is None:
            continue
        if value is None:
            audio.tags.delall(frame_cls.__name__)
        elif isinstance(value, list):
            audio.tags.add(frame_cls(encoding=3, text=[str(item) for item in value]))
        else:
            audio.tags.add(frame_cls(encoding=3, text=[str(value)]))


def _write_vorbis(audio: Any, tags: dict[str, str | int | list[str] | None]) -> None:
    """Write Vorbis comments to an OGG/FLAC/OPUS file. A ``None`` value DELETES the key (phaze-52qd).

    phaze-z2u08: a ``list[str]`` value (a multi-value genre undo snapshot) writes one Vorbis
    comment PER entry -- the same multi-comment shape the file originally carried -- instead of
    collapsing every value into a single joined comment.
    """
    for field, value in tags.items():
        vorbis_key = _WRITE_VORBIS_MAP.get(field)
        if vorbis_key is None:
            continue
        if value is None:
            if vorbis_key in audio:
                del audio[vorbis_key]
        elif isinstance(value, list):
            audio[vorbis_key] = [str(item) for item in value]
        else:
            audio[vorbis_key] = [str(value)]


def _write_asf(audio: Any, tags: dict[str, str | int | list[str] | None]) -> None:
    """Write ASF attributes to a .wma file. A ``None`` value DELETES the attribute (phaze-wt9vw).

    New in phaze-wt9vw. Before it, ASF files reached ``_write_vorbis`` through the dispatch's
    catch-all and received literal ``artist`` / ``date`` / ``tracknumber`` keys -- syntactically
    valid ASF extended-content attributes that no format-correct reader looks for. See
    :data:`_WRITE_ASF_MAP` for the correct names and how they were established.

    Structurally the same shape as :func:`_write_vorbis` (mutagen's ``ASFTags`` is also a
    dict-of-lists), and deliberately NOT merged with it: the two differ in their key tables, and
    sharing the function is how the formats got conflated in the first place.
    """
    for field, value in tags.items():
        asf_key = _WRITE_ASF_MAP.get(field)
        if asf_key is None:
            continue
        if value is None:
            if asf_key in audio:
                del audio[asf_key]
        elif isinstance(value, list):
            audio[asf_key] = [str(item) for item in value]
        else:
            audio[asf_key] = [str(value)]


def _mp4_track_tuple(value: str | int) -> tuple[int, int]:
    """Parse a track-number tag value into MP4's ``(track, total)`` atom form.

    phaze-2zl7: undo supplies the RAW on-disk ``"N/total"`` text (see ``_extract_before_tags``)
    instead of a bare int, so an unconditional ``int(value)`` would crash restoring an M4A file's
    track number. A plain int -- every FORWARD write, since ``compute_proposed_tags`` has no
    track-total source -- still writes ``(N, 0)`` exactly as before; only a ``"N/total"`` string
    (undo) additionally restores the total.
    """
    if isinstance(value, str) and "/" in value:
        num_text, _, total_text = value.partition("/")
        num = int(num_text.strip()) if num_text.strip().isdigit() else 0
        total = int(total_text.strip()) if total_text.strip().isdigit() else 0
        return (num, total)
    return (int(value), 0)


def _write_mp4(audio: Any, tags: dict[str, str | int | list[str] | None]) -> None:
    """Write MP4 atoms to an M4A file. A ``None`` value DELETES the atom (phaze-52qd).

    phaze-z2u08: a ``list[str]`` value (a multi-value genre undo snapshot) writes every entry as
    a separate ``\xa9gen`` atom value, instead of collapsing it to one. ``track_number`` never
    carries a list -- its own raw text stays a plain ``"N"``/``"N/total"`` string -- so that branch
    is checked after the list branch and keeps its original ``str | int`` typing.
    """
    for field, value in tags.items():
        mp4_key = _WRITE_MP4_MAP.get(field)
        if mp4_key is None:
            continue
        if value is None:
            if mp4_key in audio:
                del audio[mp4_key]
        elif isinstance(value, list):
            audio[mp4_key] = [str(item) for item in value]
        elif field == "track_number":
            audio[mp4_key] = [_mp4_track_tuple(value)]
        else:
            audio[mp4_key] = [str(value)]


# The separator ID3v2.3 uses between the values of one multi-value text frame (phaze-fcxjq). mutagen
# joins with it on save (``v23_sep``) and reads a v2.3 frame back as ONE string, so the verifier
# must compare against the joined form. Shared by both sides so they cannot drift apart.
_ID3_V23_SEPARATOR = "/"

# The one dispatch table ``write_tags`` uses (phaze-wt9vw). Keyed by TagFormat, which has no
# UNKNOWN member, so every entry is a real writer and a container that resolves to no format never
# reaches this map -- ``resolve_tag_format`` has already raised. Replacing the old if/elif/else
# chain with a total mapping is what removes the "guess vorbis" arm the ASF defect lived in.
_WRITERS: dict[TagFormat, Callable[[Any, dict[str, str | int | list[str] | None]], None]] = {
    TagFormat.ID3: _write_id3,
    TagFormat.MP4: _write_mp4,
    TagFormat.VORBIS: _write_vorbis,
    TagFormat.ASF: _write_asf,
}


# phaze-2zl7: fields whose normalized value is a LOSSY parse of richer raw text (a full release
# date truncates to a 4-digit year; "N/total" drops the total). An undo now writes the RAW text
# back (see _extract_before_tags), which legitimately differs from a byte-for-byte NFC comparison
# against the value our own reader can represent -- compare through the SAME normalization rule
# extract_tags applies instead, so a faithful raw write is not misreported as a discrepancy.
_SEMANTIC_COMPARE_FIELDS: dict[str, Callable[[Any], int | None]] = {
    "year": normalize_year_text,
    "track_number": normalize_track_number_text,
}


def _verify_deleted_field(actual_val: Any) -> dict[str, str | None] | None:
    """One field of :func:`verify_write`'s ``expected_val is None`` branch (phaze-52qd).

    The field was meant to be absent (a deletion). It is a discrepancy only if a value
    survives on disk.
    """
    if actual_val is None:
        return None
    return {"expected": None, "actual": unicodedata.normalize("NFC", str(actual_val))}


def _id3_is_v23(file_path: str) -> bool:
    """Whether the file's ID3 tag, as it now sits on disk, is v2.3 (phaze-fcxjq).

    Only consulted on a genre mismatch, so the extra open costs nothing on the common path.
    """
    audio = mutagen.File(file_path)
    version = getattr(getattr(audio, "tags", None), "version", None)
    return version is not None and version[:2] == (2, 3)


def _verify_genre_list_field(expected_val: list[str], actual_tags: Any, file_path: str) -> dict[str, str | None] | None:
    """One field of :func:`verify_write`'s multi-value ``genre`` branch (phaze-z2u08, phaze-fcxjq).

    Compared against the re-read file's OWN raw multi-value list (``ExtractedTags.raw_genre``),
    not the single-value normalized ``genre`` field -- the latter is always just the first entry,
    which would report every multi-value write as a false discrepancy.

    phaze-fcxjq: an ID3v2.3 frame holds its values as ONE ``/``-joined string, which mutagen reads
    back as a single value. A list written to a v2.3 file is therefore correct when that single
    string is the join of the list. This is accepted only when the file really is v2.3: on a v2.4
    file the same single string means the write failed to split the values, and must be reported.
    """
    actual_raw = actual_tags.raw_genre
    actual_list = actual_raw if isinstance(actual_raw, list) else ([actual_raw] if actual_raw is not None else [])
    expected_norm_list = [unicodedata.normalize("NFC", str(item)) for item in expected_val]
    actual_norm_list = [unicodedata.normalize("NFC", str(item)) for item in actual_list]
    if expected_norm_list == actual_norm_list:
        return None
    if (
        len(expected_norm_list) > 1
        and len(actual_norm_list) == 1
        and actual_norm_list[0] == _ID3_V23_SEPARATOR.join(expected_norm_list)
        and _id3_is_v23(file_path)
    ):
        return None
    return {
        "expected": "; ".join(expected_norm_list),
        "actual": "; ".join(actual_norm_list) if actual_norm_list else None,
    }


def _verify_semantic_field(normalizer: Callable[[Any], int | None], expected_val: Any, actual_val: Any) -> dict[str, str | None] | None:
    """One field of :func:`verify_write`'s ``year``/``track_number`` branch (phaze-2zl7).

    Compared through the extractor's OWN normalization rule (:data:`_SEMANTIC_COMPARE_FIELDS`),
    not raw NFC text -- see that mapping's docstring.
    """
    if normalizer(expected_val) == actual_val:
        return None
    return {
        "expected": unicodedata.normalize("NFC", str(expected_val)),
        "actual": unicodedata.normalize("NFC", str(actual_val)) if actual_val is not None else None,
    }


def _verify_nfc_field(expected_val: Any, actual_val: Any) -> dict[str, str | None] | None:
    """One field of :func:`verify_write`'s default branch: plain NFC-normalized comparison."""
    expected_norm = unicodedata.normalize("NFC", str(expected_val))
    actual_norm = unicodedata.normalize("NFC", str(actual_val)) if actual_val is not None else None
    if expected_norm == actual_norm:
        return None
    return {"expected": expected_norm, "actual": actual_norm}


def verify_write(file_path: str, expected: dict[str, str | int | list[str] | None]) -> dict[str, dict[str, str | None]]:
    """Verify written tags by re-reading and comparing with NFC normalization.

    Args:
        file_path: Path to the audio file to verify.
        expected: Dict of expected field values.

    Returns:
        Dict of discrepancies: {field: {"expected": exp, "actual": act}}.
        Empty dict means perfect write.

    Raises:
        TagReadError: If the just-written file cannot be re-read/parsed (phaze-vq3g). This is a
            VERIFY failure, NOT a discrepancy -- the re-read is done in ``strict`` mode so a
            transient I/O/parse error surfaces as an exception the caller records distinctly,
            instead of an all-field ``actual=None`` false discrepancy. A file that opens cleanly
            but has no tags still returns a normal (all-field) discrepancy dict.

    Per-field comparison dispatches to one of four helpers, in order -- see each for the decision
    it encodes: :func:`_verify_deleted_field` (phaze-52qd), :func:`_verify_genre_list_field`
    (phaze-z2u08), :func:`_verify_semantic_field` (phaze-2zl7), :func:`_verify_nfc_field` (default).
    """
    actual_tags = extract_tags(file_path, strict=True)
    discrepancies: dict[str, dict[str, str | None]] = {}

    for field, expected_val in expected.items():
        actual_val = getattr(actual_tags, field, None)
        normalizer = _SEMANTIC_COMPARE_FIELDS.get(field)

        entry: dict[str, str | None] | None
        if expected_val is None:
            entry = _verify_deleted_field(actual_val)
        elif field == "genre" and isinstance(expected_val, list):
            entry = _verify_genre_list_field(expected_val, actual_tags, file_path)
        elif normalizer is not None:
            entry = _verify_semantic_field(normalizer, expected_val, actual_val)
        else:
            entry = _verify_nfc_field(expected_val, actual_val)

        if entry is not None:
            discrepancies[field] = entry

    return discrepancies


def _extract_before_tags(file_path: str) -> dict[str, str | int | list[str] | None]:
    """Extract current tags as a COMPLETE before/undo snapshot.

    phaze-52qd: records EVERY core field, mapping an absent tag to an explicit ``None`` rather
    than omitting the key. Re-applying this snapshot through :func:`write_tags` therefore DELETES
    any frame the write added to a previously-untagged file (``None`` -> delete), instead of
    silently leaving it -- which is what made undo a no-op in the product's dominant "add tags to
    an untagged file" scenario.

    phaze-2zl7: ``year``/``track_number``/``genre`` prefer the RAW on-disk text
    (``ExtractedTags.raw_year``/``raw_track_number``/``raw_genre``) over the normalized fields --
    ``extract_tags``'s normalization is correct for search/matching but lossy for an undo snapshot
    (a full release date truncates to a 4-digit year, "N/total" drops the total, a multi-value
    genre keeps only the first). Falls back to the normalized value when no raw text exists (the
    field is genuinely absent on disk, or the format has no richer representation to lose).

    phaze-z2u08: a MULTI-value genre's raw text is now a real ``list[str]`` (``raw_genre``), not a
    ``"; "``-joined string -- so ``write_tags`` can write every value back verbatim on undo instead
    of collapsing them into one. A single-value genre is still a plain ``str``.
    """
    tags = extract_tags(file_path)
    before: dict[str, str | int | list[str] | None] = {field: getattr(tags, field, None) for field in _CORE_TAG_FIELDS}
    if tags.raw_year is not None:
        before["year"] = tags.raw_year
    if tags.raw_track_number is not None:
        before["track_number"] = tags.raw_track_number
    if tags.raw_genre is not None:
        before["genre"] = tags.raw_genre
    return before


def write_and_verify_sync(
    file_path: str,
    proposed_tags: dict[str, str | int | list[str] | None],
) -> tuple[TagWriteStatus, dict[str, dict[str, str | None]] | None, str | None, dict[str, str | int | list[str] | None]]:
    """Synchronous disk work for one tag write: read-before, write, verify (phaze-qfxv).

    Bundled into a single function so the ENTIRE blocking sequence -- ``_extract_before_tags``
    (full read), ``write_tags`` (mutagen ``audio.save()``, which rewrites the whole file when the
    tag area must grow), and ``verify_write`` (another full read) -- runs in exactly one
    ``asyncio.to_thread`` offload from its caller, instead of blocking the event loop directly.
    phaze-6bkk moved that caller from the api request handler to the agent worker's ``meta`` lane
    (``phaze.tasks.tag_write.write_file_tags``), where the media mount actually exists -- but the
    offload discipline still matters there: the agent's event loop also runs the agent liveness heartbeat, so an on-loop mutagen stall risks a false DEAD classification.

    Returns ``(status, discrepancies, error_message, before_tags)`` -- the four fields the
    control plane persists onto ``TagWriteLog``. ``before_tags`` is captured and returned on
    EVERY path (including a failure in ``write_tags``/``verify_write`` after a successful read)
    so the audit log's before/undo snapshot is preserved.
    """
    before_tags: dict[str, str | int | list[str] | None] = {}
    try:
        before_tags = _extract_before_tags(file_path)
        write_tags(file_path, proposed_tags)
        discrepancies = verify_write(file_path, proposed_tags)
        status: TagWriteStatus = TagWriteStatus.DISCREPANCY if discrepancies else TagWriteStatus.COMPLETED
        return status, discrepancies, None, before_tags
    except TagSaveError as exc:
        return TagWriteStatus.SAVE_FAILED, None, str(exc), before_tags
    except TagReadError as exc:
        # phaze-vq3g: the disk write LANDED but the verify re-read failed. Record a distinct
        # VERIFY_FAILED status with an explanatory message instead of synthesizing an all-field
        # ``actual=None`` DISCREPANCY that misrepresents a correctly-tagged file as written-wrong.
        # ``discrepancies`` stays None so no false per-field mismatch is persisted.
        return TagWriteStatus.VERIFY_FAILED, None, f"verify failed: {exc}", before_tags
    except Exception as exc:
        return TagWriteStatus.FAILED, None, str(exc), before_tags
