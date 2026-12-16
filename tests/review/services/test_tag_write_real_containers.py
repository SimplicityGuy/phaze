"""phaze-wt9vw: tag writes against REAL containers, read back by a NON-mutagen consumer.

Every "the tag was written correctly" assertion in the tag-write cluster was, until this module,
mutagen validating mutagen. ``TestWriteVorbisFormat``'s own class docstring says *"via mock"*, and
every test in it (and in ``TestWriteMP4Format``) is ``MagicMock`` + ``assert_any_call``: they
assert the CALL SHAPE and never that a byte lands on disk that a real reader can see. That is the
``ffprobe``-checking-``ffmpeg`` shape [ADR-0012](../../../docs/design/0012-verification-fidelity-and-operator-attribution.md)
rule 3 forbids, and it is exactly how ``phaze-3ea41`` shipped: real tooling, real container, and
the one consumer that could not read the artifact was never handed it.

This module closes four rows of the ``phaze-d2hgv.6`` producer→consumer seam inventory at once:

* **B5** — the filed bug, now fixed. ``.wma`` used to take ``_write_vorbis``'s catch-all and write
  literal Vorbis key names into an ASF file, and ``verify_write`` read them back through the same
  ``_VORBIS_MAP`` and reported success. See :func:`test_written_tags_are_visible_to_essentia`.
* **B2** — the whole ``tests/`` tree contained ZERO invocations of a non-mutagen tag reader.
  Every test here reads back through ``es.MetadataReader``, which is a genuine second
  implementation and is already a test dependency via
  ``tests/analyze/services/pipeline/test_extraction_analysis_handoff.py``.
* **B3** — ``_write_vorbis`` had never run against a real FLAC/Ogg/Opus container, and its
  ``del audio[key]`` branch — *undo's entire mechanism*, a destructive operation — had never
  executed against one at all. See :func:`test_vorbis_delete_branch_removes_tags_from_real_container`.
* **B4** — ``_write_mp4`` likewise, including the MP4 dispatch arm that no test took. See
  :func:`test_mp4_dispatch_branch_writes_real_atoms`.

**Why ``ffprobe`` is NOT the reader used here.** It is a weak discriminator for the ASF bug and
would have passed the pre-fix code: ffmpeg's ASF demuxer passes unknown extended-content-description
attributes through verbatim, so it reports ``TAG:artist=...`` for the WRONG write too, differing
only in a detail (``TAG:tracknumber`` for the wrong write vs the mapped ``TAG:track`` for a correct
one). Reaching for the producer's neighbouring tool because it is convenient is the mistake, not
the tool. ``es.MetadataReader`` distinguishes the two totally — measured, against the pre-fix code:

    phaze-written .wma  ->  ('', '', '', '', '', '', '')          # every field EMPTY
    spec-correct .wma   ->  ('Real Title', 'Real Artist', ...)    # all fields readable

**What fails without the fix, and how to reproduce it — read this before trying.** The container
tests were committed BEFORE the fix (commit ``a943872b``, against source ``7db055e5``) precisely so
the red run would be real rather than reconstructed. That recorded run is::

    FAILED test_written_tags_are_visible_to_essentia[wma]
    FAILED test_verify_write_agrees_with_the_independent_reader[wma]
    2 failed, 34 passed

Exactly two, both ``wma``. **The other 34 passed against pre-fix code too**, and that is not a
weakness — they are regression pins for behaviour that was already correct but untested, some of it
correct only by coincidence (see :func:`test_dispatch_branch_taken_per_container`). Do not read a
green run of this module as evidence that the ASF fix is present; only those two parameters carry
that.

**Reverting only ``src/`` today will NOT reproduce those two failures** — it produces a collection
error for the entire module, because the AC-4 tests added after the fix import
``phaze.services.tag_formats``, ``_ASF_MAP`` and ``_WRITERS``, none of which exist pre-fix. That is
measured, not assumed. To see the red run, take *this file* at ``a943872b`` against ``src/`` at
``7db055e5``; the two must move together.

The AC-4 tests at the bottom are a third category: they assert the *shape* of the read/write split
rather than any one format's behaviour, and they are what stops the next unmapped container from
reproducing the bug.

**No fixture audio is committed.** Every container is produced by real ``ffmpeg`` at test time,
one second of generated sine — the same discipline (and the same encoder-availability gating) as
``test_extraction_analysis_handoff.py``, whose header explains why a committed fixture would be
the wrong shape here.
"""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING
from unittest.mock import patch

import mutagen
from mutagen.id3 import ID3, TCON, TIT2
from mutagen.mp4 import MP4
import pytest

from phaze.enums.tag_write import TagWriteStatus
from phaze.services import tag_write_disk
from phaze.services.metadata import extract_tags
from phaze.services.metadata_parsing import _ASF_MAP, _ID3_MAP, _MP4_MAP, _READERS, _VORBIS_MAP
from phaze.services.tag_formats import TagFormat, UnsupportedTagFormatError, resolve_tag_format
from phaze.services.tag_write_disk import (
    _WRITE_ASF_MAP,
    _WRITE_ID3_MAP,
    _WRITE_MP4_MAP,
    _WRITE_VORBIS_MAP,
    _WRITERS,
    verify_write,
    write_and_verify_sync,
    write_tags,
)


if TYPE_CHECKING:
    from pathlib import Path


_HAS_FFMPEG = shutil.which("ffmpeg") is not None

pytestmark = pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg not installed on this runner")

# The tag values every test writes. Deliberately plain ASCII: this module is about WHICH KEY the
# value lands under and whether a second implementation can find it, not about encoding edge
# cases (``TestVerifyWrite`` in test_tag_writer.py owns NFC normalization).
_TAGS: dict[str, str | int | list[str] | None] = {
    "artist": "Test Artist",
    "title": "Test Title",
    "album": "Test Album",
    "year": "2024",
    "genre": "Rock",
    "track_number": 3,
}

# ``es.MetadataReader`` returns a fixed-position tuple. Only the positions this module asserts on
# are named; the reader yields several more (comment, date, and the audio properties after them).
_ES_TITLE, _ES_ARTIST, _ES_ALBUM = 0, 1, 2
_ES_GENRE, _ES_TRACK, _ES_YEAR = 4, 5, 6


def _encoder_present(name: str) -> bool:
    """Whether this ffmpeg build can encode ``name``.

    Codec availability is a compile-time option, not a property of the ffmpeg version — the
    reason ``test_extraction_analysis_handoff.py`` gates on encoders rather than on the binary.
    ``libopus`` and ``vorbis`` are the two that genuinely vary across distro packages and the
    static CI build; ``flac``, ``wmav2``, ``aac`` and the ``pcm_*`` family are always present.
    """
    # Fixed argv, no shell, no interpolation (a test fixture).
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-encoders"], capture_output=True, text=True, check=False)  # noqa: S607
    return f" {name} " in proc.stdout


def _run_ffmpeg(*args: str) -> None:
    """Run a fixed ffmpeg argv, raising with its stderr when it fails."""
    proc = subprocess.run(["ffmpeg", "-y", "-v", "error", *args], capture_output=True, text=True, check=False)  # noqa: S603, S607
    if proc.returncode != 0:  # pragma: no cover - a broken fixture, not a tested path
        msg = f"fixture ffmpeg failed (exit {proc.returncode}): {proc.stderr.strip()}"
        raise RuntimeError(msg)


# Container recipes: extension -> (encoder, extra ffmpeg args). The extension drives both the
# muxer ffmpeg picks and the mutagen class that opens it, which is the whole point.
_RECIPES: dict[str, tuple[str, list[str]]] = {
    "mp3": ("libmp3lame", []),
    "flac": ("flac", []),
    "ogg": ("vorbis", ["-strict", "-2"]),
    "opus": ("libopus", ["-ar", "48000"]),
    "m4a": ("aac", ["-f", "ipod"]),
    "wma": ("wmav2", []),
    "wav": ("pcm_s16le", []),
    "aiff": ("pcm_s16be", []),
    "aac": ("aac", []),
}


def _make_container(tmp_path: Path, ext: str) -> Path:
    """Generate one real, playable container of the requested type: 1 s of sine, no tags."""
    encoder, extra = _RECIPES[ext]
    if not _encoder_present(encoder):  # pragma: no cover - depends on the runner's ffmpeg build
        pytest.skip(f"this ffmpeg build cannot encode {encoder!r}")
    dest = tmp_path / f"sample.{ext}"
    _run_ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-ac", "2", "-ar", "44100", *extra, "-c:a", encoder, str(dest))
    return dest


def _essentia_read(path: Path) -> tuple[str, ...]:
    """Read tags with the REAL ``es.MetadataReader`` -- a second implementation, not mutagen.

    Imported inside the function, matching
    ``test_video_audio.py::test_real_extraction_output_is_readable_by_the_real_consumer_es_metadatareader``:
    essentia is a hard dependency on every platform whose wheel exists, so an import failure here
    should surface loudly rather than be silently skipped past.
    """
    import essentia.standard as es

    return tuple(str(v) for v in es.MetadataReader(filename=str(path))()[:7])


# Formats whose tags a correct write must leave READABLE by a second implementation. ``.aac`` is
# absent deliberately -- it supports no tags at all, which is its own test below.
_TAGGABLE = ("mp3", "flac", "ogg", "opus", "m4a", "wma", "wav", "aiff")


@pytest.mark.parametrize("ext", _TAGGABLE)
def test_written_tags_are_visible_to_essentia(tmp_path: Path, ext: str) -> None:
    """B2/B5, and the acceptance criterion of phaze-wt9vw: phaze writes, a NON-mutagen reader reads.

    This is the test that fails against pre-phaze-wt9vw code on ``ext="wma"``. The pre-fix writer
    puts literal ``artist``/``date``/``tracknumber`` keys into the ASF extended content description;
    ``es.MetadataReader`` -- which looks for the ASF names ``Author``/``WM/Year``/``WM/TrackNumber``
    -- finds nothing and returns ``('', '', '', '', '', '', '')``. Every other parameter passes both
    before and after: they are pins on behaviour nothing else covers.

    Mutagen deliberately appears NOWHERE in the assertions. A mutagen read-back would be satisfied
    by the broken write, which is the entire defect.
    """
    path = _make_container(tmp_path, ext)
    write_tags(str(path), dict(_TAGS))

    got = _essentia_read(path)

    assert got[_ES_TITLE] == "Test Title", f".{ext}: title invisible to es.MetadataReader (got {got!r})"
    assert got[_ES_ARTIST] == "Test Artist", f".{ext}: artist invisible to es.MetadataReader (got {got!r})"
    assert got[_ES_ALBUM] == "Test Album", f".{ext}: album invisible to es.MetadataReader (got {got!r})"
    assert got[_ES_GENRE] == "Rock", f".{ext}: genre invisible to es.MetadataReader (got {got!r})"
    assert got[_ES_TRACK] == "3", f".{ext}: track number invisible to es.MetadataReader (got {got!r})"
    assert got[_ES_YEAR] == "2024", f".{ext}: year invisible to es.MetadataReader (got {got!r})"


@pytest.mark.parametrize("ext", _TAGGABLE)
def test_verify_write_agrees_with_the_independent_reader(tmp_path: Path, ext: str) -> None:
    """``verify_write`` reporting a clean write must MEAN the write is readable elsewhere.

    The masking property this bead exists to remove is precisely a disagreement between these two:
    pre-fix, ``verify_write`` returned ``{}`` for a ``.wma`` that ``es.MetadataReader`` could not
    read one field of. Asserting them together is what makes the verifier's success claim mean
    something -- a green ``verify_write`` alone is the thing that cannot be trusted.
    """
    path = _make_container(tmp_path, ext)
    write_tags(str(path), dict(_TAGS))

    discrepancies = verify_write(str(path), dict(_TAGS))
    independent = _essentia_read(path)

    assert discrepancies == {}, f".{ext}: verify_write reported {discrepancies!r}"
    assert independent[_ES_ARTIST] == "Test Artist", (
        f".{ext}: verify_write reported a clean write but the independent reader sees {independent!r} -- "
        "this is the self-consistent masking phaze-wt9vw exists to remove"
    )


@pytest.mark.parametrize(
    ("ext", "expected_branch"),
    [
        ("mp3", "id3"),
        ("wav", "id3"),
        ("aiff", "id3"),
        ("m4a", "mp4"),
        ("flac", "vorbis"),
        ("ogg", "vorbis"),
        ("opus", "vorbis"),
    ],
)
def test_dispatch_branch_taken_per_container(tmp_path: Path, ext: str, expected_branch: str) -> None:
    """Which arm of ``write_tags``'s dispatch each real container takes. Pins a SUBTLE correctness.

    **Read this before "fixing" the dispatch.** ``.wav`` and ``.aiff`` reach the ID3 arm, and it
    looks like they should not: ``mutagen.File()`` returns ``WAVE``/``AIFF`` with ``tags is None``,
    so an ``isinstance(audio.tags, ID3)`` check against a freshly-opened file is ``False`` for both.
    They work because of ORDERING -- ``write_tags`` calls ``audio.add_tags()`` (line 93) BEFORE the
    isinstance test (line 95), and ``add_tags()`` installs ``_WaveID3`` / ``_IFFID3``, both of which
    are ID3 SUBCLASSES:

        _WaveID3 MRO: _WaveID3 -> ID3 -> ID3Tags -> DictProxy -> DictMixin
        _IFFID3  MRO: _IFFID3 -> IffID3 -> ID3 -> ID3Tags -> DictProxy

    So the dispatch is correct by subtype, and both formats get real ID3 frames. Anyone who reads
    line 95 while picturing a not-yet-tagged file will conclude ``.wav``/``.aiff`` fall through to
    the Vorbis catch-all -- the phaze-wt9vw bead was filed on exactly that reading, and measurement
    corrected it. Reordering the ``add_tags()`` call, or narrowing the isinstance test to exactly
    ``ID3``, silently breaks both formats and NOTHING ELSE in the suite would notice.
    """
    path = _make_container(tmp_path, ext)
    write_tags(str(path), dict(_TAGS))

    audio = mutagen.File(str(path))
    branch = "id3" if isinstance(audio.tags, ID3) else ("mp4" if isinstance(audio, MP4) else "vorbis")

    assert branch == expected_branch, f".{ext} took the {branch!r} arm of write_tags's dispatch, expected {expected_branch!r}"


def test_wav_and_aiff_receive_genuine_id3_frames(tmp_path: Path) -> None:
    """The other half of the pin above: the ID3 arm must land real FRAME IDs, not Vorbis keys.

    Separate from the branch assertion because taking the right arm and writing the right keys are
    two different claims, and a future refactor could break the second while preserving the first.
    """
    for ext in ("wav", "aiff"):
        path = _make_container(tmp_path, ext)
        write_tags(str(path), dict(_TAGS))

        keys = set(mutagen.File(str(path)).tags.keys())

        assert {"TIT2", "TPE1", "TALB", "TDRC", "TCON", "TRCK"} <= keys, f".{ext} is missing ID3 frames; on-disk keys were {sorted(keys)}"
        assert not {"artist", "title", "album", "date", "genre", "tracknumber"} & keys, (
            f".{ext} received literal Vorbis comment keys -- the catch-all branch ran. On-disk keys: {sorted(keys)}"
        )


def test_aac_write_refuses_loudly_rather_than_writing_wrong_keys(tmp_path: Path) -> None:
    """``.aac`` is admitted as MUSIC by EXTENSION_MAP but supports no tags. It must FAIL, not lie.

    ``mutagen.aac.AAC`` has no tag container: ``add_tags()`` raises ``AACError("doesn't support
    tags")``, which ``write_and_verify_sync`` records as ``FAILED`` with that message. That is
    already the right OUTCOME, but it is reached by exception coincidence rather than by an
    explicit decision, and nothing pinned it. Pinned here so that a future dispatch change cannot
    quietly turn a loud refusal into a silent wrong write -- which is the whole defect class of
    this bead.
    """
    path = _make_container(tmp_path, "aac")

    status, discrepancies, error_message, _before = write_and_verify_sync(str(path), dict(_TAGS))

    assert status.value == "failed", f"expected a loud refusal for .aac, got status={status!r}"
    assert discrepancies is None
    assert error_message is not None and "support tags" in error_message, f"the refusal must say why; got {error_message!r}"


def test_vorbis_delete_branch_removes_tags_from_real_container(tmp_path: Path) -> None:
    """B3: ``_write_vorbis``'s ``del audio[key]`` arm, against real FLAC/Ogg/Opus. UNDO'S MECHANISM.

    An undo re-applies a before-snapshot in which an absent field is an explicit ``None``
    (``_extract_before_tags``, phaze-52qd), and ``None`` means DELETE. That delete branch --
    ``tag_write_disk.py:136`` -- had never executed against a real Vorbis container in any test;
    every existing exercise of it is a ``MagicMock`` whose ``__contains__`` and ``__delitem__``
    are themselves mocks, so it could not have caught a container that refuses a delete, or one
    where the key survives the ``save()``.

    Asserted through the independent reader as well as mutagen: a tag that is gone from mutagen's
    view but still legible to another implementation is an undo that did not happen.
    """
    for ext in ("flac", "ogg", "opus"):
        path = _make_container(tmp_path, ext)
        write_tags(str(path), dict(_TAGS))
        assert _essentia_read(path)[_ES_ARTIST] == "Test Artist", f".{ext}: setup write did not land"

        write_tags(str(path), dict.fromkeys(_TAGS))

        remaining = set(mutagen.File(str(path)).tags.keys())
        assert not {"artist", "title", "album", "date", "genre", "tracknumber"} & remaining, (
            f".{ext}: undo left Vorbis comments on disk: {sorted(remaining)}"
        )

        after = _essentia_read(path)
        assert after[_ES_ARTIST] == "", f".{ext}: artist still readable after delete: {after!r}"
        assert after[_ES_TITLE] == "", f".{ext}: title still readable after delete: {after!r}"


def test_mp4_dispatch_branch_writes_real_atoms(tmp_path: Path) -> None:
    """B4: the ``elif isinstance(audio, MP4)`` arm at ``tag_write_disk.py:97``, on a real .m4a.

    No test took this branch -- ``TestWriteMP4Format`` passes a ``MagicMock`` straight to
    ``_write_mp4``, bypassing ``write_tags``'s dispatch entirely, so the isinstance test itself was
    never evaluated against a real ``MP4`` object. 253 files in the archive are ``.m4a``, the
    second-largest population after mp3.

    Also covers the ``trkn`` atom's tuple form, which is unique to MP4 among the three writers.
    """
    path = _make_container(tmp_path, "m4a")
    write_tags(str(path), dict(_TAGS))

    audio = mutagen.File(str(path))
    assert isinstance(audio, MP4), "fixture is not an MP4 -- the dispatch branch under test cannot be reached"

    assert audio["\xa9ART"] == ["Test Artist"]
    assert audio["\xa9nam"] == ["Test Title"]
    assert audio["\xa9alb"] == ["Test Album"]
    assert audio["\xa9day"] == ["2024"]
    assert audio["\xa9gen"] == ["Rock"]
    assert audio["trkn"] == [(3, 0)], "track number must be MP4's (track, total) tuple form"


def test_mp4_delete_branch_removes_atoms_from_real_container(tmp_path: Path) -> None:
    """B4's other never-executed arm: ``del audio[mp4_key]`` at ``tag_write_disk.py:174``.

    Same reasoning as the Vorbis delete test -- this is how an undo removes an atom a prior write
    added, and it had only ever run against a mock.
    """
    path = _make_container(tmp_path, "m4a")
    write_tags(str(path), dict(_TAGS))
    assert _essentia_read(path)[_ES_ARTIST] == "Test Artist", "setup write did not land"

    write_tags(str(path), dict.fromkeys(_TAGS))

    remaining = set(mutagen.File(str(path)).tags.keys())
    assert not {"\xa9ART", "\xa9nam", "\xa9alb", "\xa9day", "\xa9gen", "trkn"} & remaining, f"undo left MP4 atoms on disk: {sorted(remaining)}"
    assert _essentia_read(path)[_ES_ARTIST] == "", "artist still readable after delete"


def test_asf_delete_branch_removes_attributes_from_real_container(tmp_path: Path) -> None:
    """Undo's mechanism for the format this bead ADDED -- ``_write_asf``'s ``del audio[asf_key]``.

    Caught by ``just check-branch-coverage`` rather than by inspection: the first draft of this module gave
    the delete branch its own test for Vorbis and for MP4 and left ASF -- the one newly-written
    writer -- with only the scalar-write path exercised. A new format's destructive path is
    precisely where the absence of a test costs most, and precisely where "it's the same shape as
    the others" is least convincing, since the whole reason ``_write_asf`` is a separate function
    is that ASF is NOT the same as Vorbis.
    """
    path = _make_container(tmp_path, "wma")
    write_tags(str(path), dict(_TAGS))
    assert _essentia_read(path)[_ES_ARTIST] == "Test Artist", "setup write did not land"

    write_tags(str(path), dict.fromkeys(_TAGS))

    remaining = set(mutagen.File(str(path)).tags.keys())
    assert not set(_WRITE_ASF_MAP.values()) & remaining, f"undo left ASF attributes on disk: {sorted(remaining)}"

    after = _essentia_read(path)
    assert after[_ES_ARTIST] == "", f"artist still readable after delete: {after!r}"
    assert after[_ES_TITLE] == "", f"title still readable after delete: {after!r}"


def test_asf_delete_of_an_absent_attribute_is_a_no_op(tmp_path: Path) -> None:
    """Deleting a field the file never carried must not raise -- the ``asf_key in audio`` guard.

    This is the undo-of-an-untagged-file case (phaze-52qd): ``_extract_before_tags`` records every
    core field, mapping an absent tag to an explicit ``None``, so re-applying that snapshot asks
    ``_write_asf`` to delete attributes that were never written. Without the containment guard
    mutagen raises ``KeyError`` and the undo fails partway, having already deleted the fields it
    reached.
    """
    path = _make_container(tmp_path, "wma")

    write_tags(str(path), dict.fromkeys(_TAGS))

    assert _essentia_read(path)[_ES_ARTIST] == "", "a delete-only write on an untagged file should leave it untagged"


def test_asf_multi_value_genre_writes_one_attribute_per_entry(tmp_path: Path) -> None:
    """``_write_asf``'s ``list`` branch -- the multi-value undo snapshot shape (phaze-z2u08).

    A genre captured from a file carrying two genre values comes back as a real ``list[str]``, and
    every writer must put each entry back verbatim instead of collapsing them into one joined
    value. Pinned for ASF for the same reason the delete branch is: it is a new writer, and this
    branch had no test.
    """
    path = _make_container(tmp_path, "wma")

    write_tags(str(path), {"genre": ["Rock", "Alternative"]})

    values = [str(v) for v in mutagen.File(str(path))["WM/Genre"]]
    assert values == ["Rock", "Alternative"], f"multi-value genre was not written verbatim: {values!r}"


def test_asf_ignores_a_field_it_has_no_key_for(tmp_path: Path) -> None:
    """A field absent from ``_WRITE_ASF_MAP`` is skipped, not written under a guessed name.

    The ``asf_key is None: continue`` arm. Guessing a key for an unmapped field would be the same
    class of defect as this whole bead -- inventing an attribute name a real reader does not look
    for -- so the writer must decline the field and leave the rest of the write intact.
    """
    path = _make_container(tmp_path, "wma")

    write_tags(str(path), {"artist": "Test Artist", "comment": "not a mapped field"})

    keys = set(mutagen.File(str(path)).tags.keys())
    assert "Author" in keys, "the mapped field must still be written"
    assert "comment" not in keys, f"an unmapped field was written anyway: {sorted(keys)}"


@pytest.mark.parametrize("ext", _TAGGABLE)
def test_phaze_can_read_back_what_phaze_wrote(tmp_path: Path, ext: str) -> None:
    """The write path and the READ path must agree on a real container, for every taggable format.

    Distinct from ``verify_write``: this calls ``extract_tags`` the way INGEST does. A format phaze
    can write but not read back is a file whose catalog metadata silently goes empty at the next
    scan -- the read-side half of the ASF defect, where ``metadata_parsing.py``'s ``_VORBIS_MAP``
    fallback served ASF too and returned ``None`` for all six fields on a correctly-tagged ``.wma``.

    **The ``wma`` parameter's coupling is deliberate and load-bearing. Do not decouple it.** This
    test PASSED against pre-fix code, because the writer wrote Vorbis keys and the reader read
    Vorbis keys -- self-consistently wrong, which is the defect in one sentence. It therefore goes
    RED against a half-fix that corrects the writer alone and leaves ``_VORBIS_MAP`` serving ASF.

    That is the guard working, not a broken test. It mechanically forces the read-map fix to
    accompany the write-map fix, instead of relying on someone remembering that the defect had two
    halves. If you are mid-change and see this red on ``wma``, land the other half rather than
    adjusting the assertion.
    """
    path = _make_container(tmp_path, ext)
    write_tags(str(path), dict(_TAGS))

    tags = extract_tags(str(path))

    assert tags.artist == "Test Artist", f".{ext}: ingest read-back lost artist (got {tags.artist!r})"
    assert tags.title == "Test Title", f".{ext}: ingest read-back lost title (got {tags.title!r})"
    assert tags.album == "Test Album", f".{ext}: ingest read-back lost album (got {tags.album!r})"
    assert tags.genre == "Rock", f".{ext}: ingest read-back lost genre (got {tags.genre!r})"
    assert tags.year == 2024, f".{ext}: ingest read-back lost year (got {tags.year!r})"
    assert tags.track_number == 3, f".{ext}: ingest read-back lost track number (got {tags.track_number!r})"


# AC 4 -- the verifier must not be re-maskable. These are structural assertions
# about the SHAPE of the read/write split, not about any one format's behaviour:
# they are what stops the next unmapped container from reproducing the ASF bug.


def test_write_and_read_maps_are_mutual_inverses() -> None:
    """Each format's write table and read table must invert each other, key for key.

    The two tables are authored separately and deliberately NOT shared (see ``_ASF_MAP``'s comment
    for why: a single shared table hides a typo from every test that does not consult an external
    reader, whereas two tables make the same typo a round-trip failure). Separateness only buys
    that if something checks they agree -- this is that check.

    It is intentionally a pure data assertion with no file I/O: it runs on every platform, needs no
    ffmpeg, and fails the instant someone adds a field to one side only.
    """
    pairs = [
        ("ID3", {field: cls.__name__ for field, cls in _WRITE_ID3_MAP.items()}, _ID3_MAP),
        ("MP4", _WRITE_MP4_MAP, _MP4_MAP),
        ("Vorbis", _WRITE_VORBIS_MAP, _VORBIS_MAP),
        ("ASF", _WRITE_ASF_MAP, _ASF_MAP),
    ]
    for name, write_map, read_map in pairs:
        assert {v: k for k, v in write_map.items()} == read_map, (
            f"{name}: the write map and the read map disagree. Write {write_map!r} inverts to "
            f"{ {v: k for k, v in write_map.items()}!r}, but the read map is {read_map!r}"
        )


def test_every_tag_format_has_a_writer_and_a_reader() -> None:
    """No ``TagFormat`` member may exist without both halves. Fails the moment one is added alone.

    ``resolve_tag_format`` can only return a member of this enum, and both ``_WRITERS``
    (``tag_write_disk``) and ``_READERS`` (``metadata_parsing``, phaze-prla2) are indexed by it
    with no ``.get`` and no default -- so a member without a writer OR without a reader is a
    ``KeyError`` at write/read time rather than a silent fallback. This test moves that failure to
    CI.

    Asserts against ``_READERS`` itself, NOT a dict re-declared here (phaze-prla2): a copy of the
    mapping can drift from the mapping ``parse_format_tags`` actually consults and still pass this
    test while the real dispatch is broken -- which is exactly what the pre-fix version of this
    test did. See :func:`test_every_tag_format_has_a_writer_and_a_reader_actually_discriminates`
    for proof this assertion catches that shape of defect.
    """
    for fmt in TagFormat:
        assert fmt in _WRITERS, f"TagFormat.{fmt.name} has no writer -- write_tags would KeyError on it"

    for fmt in TagFormat:
        assert fmt in _READERS, f"TagFormat.{fmt.name} has no reader -- parse_format_tags would KeyError on it"


def test_every_tag_format_has_a_writer_and_a_reader_actually_discriminates() -> None:
    """The guard above must actually FAIL when the property it protects is violated.

    phaze-prla2's own lesson, applied reflexively: a guard nobody has seen fail is not yet a
    guard. This reproduces the exact failure mode the bead is about -- a ``TagFormat`` member with
    a writer but no reader -- by patching ``_READERS`` down to a subset missing one real member
    (``_WRITERS`` and the ``TagFormat`` enum itself are untouched, so the writer half stays wired),
    then CALLS THE REAL GUARD, :func:`test_every_tag_format_has_a_writer_and_a_reader`, rather than
    re-implementing its loop here.

    That distinction is the whole point. An earlier draft of this test re-declared the guard's
    ``for fmt in TagFormat: assert fmt in _READERS`` loop inline -- which asserts that a for-loop
    and an assert statement THIS TEST wrote behave the way this test wrote them, a tautology that
    would pass identically if the real guard were deleted or its assertion changed to something
    else entirely. That is precisely the defect this bead exists to fix, reintroduced one level up:
    a check against a copy of the thing it is meant to verify, which can drift from the real thing
    and still pass. Calling the guard function directly means deleting or weakening it fails THIS
    test too.

    ``patch.dict`` mutates the ``_READERS`` dict object IN PLACE (clear + update) rather than
    rebinding the module attribute to a new object, so the guard -- which reads the same dict via
    its own ``from phaze.services.metadata_parsing import ... _READERS`` import at module scope --
    observes the mutation through its own name binding, not just through this test's. Confirmed by
    running this test standalone: it fails with ``AssertionError: assert True`` (``pytest.raises``
    finding nothing to catch) if the guard is reading a stale/copied ``_READERS`` instead of the
    live one, and passes when it observes the patched dict -- which is what actually happens here.
    """
    incomplete_readers = dict(_READERS)
    del incomplete_readers[TagFormat.ASF]

    with (
        patch.dict("phaze.services.metadata_parsing._READERS", incomplete_readers, clear=True),
        pytest.raises(AssertionError, match="ASF has no reader"),
    ):
        test_every_tag_format_has_a_writer_and_a_reader()


def test_resolver_refuses_an_unmapped_container_instead_of_guessing() -> None:
    """The absence of a catch-all, asserted directly. THIS is the AC 4 property.

    The ASF defect needed two things: a writer that guessed a format, and a verifier that guessed
    the SAME format. Both guesses came from an unguarded ``else`` arm. With the guess removed there
    is nothing for a future unmapped container to fall into -- it raises on the way in, so it can
    never be written wrongly and therefore never confirmed wrongly.

    A plain object stands in for "a container mutagen supports that phaze has not mapped". Using a
    real one would mean shipping a format we deliberately do not handle; the resolver's contract is
    about what it does with an unrecognised type, which this exercises exactly.
    """

    class _UnmappedAudio:
        pass

    class _UnmappedTags:
        pass

    with pytest.raises(UnsupportedTagFormatError) as excinfo:
        resolve_tag_format(_UnmappedAudio(), _UnmappedTags())

    assert "_UnmappedAudio" in str(excinfo.value), "the refusal must name the container it could not handle"


def test_write_tags_refuses_an_unmapped_container_rather_than_writing_vorbis_keys(tmp_path: Path) -> None:
    """End-to-end form of the above, through the real ``write_and_verify_sync`` status machinery.

    Guards the property that matters operationally: an unwritable file is recorded FAILED, not
    COMPLETED. Pre-fix, an unmapped container took the Vorbis arm, wrote keys the format does not
    use, verified them against those same keys, and was stamped COMPLETED -- the exact sequence
    that produced this bead.
    """
    path = _make_container(tmp_path, "flac")

    def _reject_everything(audio: object, tags: object) -> TagFormat:
        msg = "unsupported tag format: simulated unmapped container"
        raise UnsupportedTagFormatError(msg)

    with patch("phaze.services.tag_write_disk.resolve_tag_format", _reject_everything):
        status, discrepancies, error_message, _before = write_and_verify_sync(str(path), dict(_TAGS))

    assert tag_write_disk.resolve_tag_format is resolve_tag_format, "the patch must not leak out of the context manager"
    assert status.value == "failed", f"an unmapped container must FAIL the write, got {status!r}"
    assert discrepancies is None, "a refused write has no per-field discrepancies to report"
    assert error_message is not None and "unsupported tag format" in error_message


def test_verifier_does_not_reach_for_the_writers_key_table(tmp_path: Path) -> None:
    """``verify_write`` must not consult the WRITE-side maps -- AC 4, asserted mechanically.

    Reading back through the writer's own table is what made the ASF write self-confirming, and it
    is the kind of coupling a later refactor could reintroduce "to avoid duplication" without any
    test noticing. Here every write-side table is replaced with garbage AFTER the write has landed:
    a verifier that reads through them cannot survive it, and one that reads the format's real keys
    is unaffected.
    """
    path = _make_container(tmp_path, "wma")
    write_tags(str(path), dict(_TAGS))

    poison = dict.fromkeys(_TAGS, "GARBAGE_KEY_THAT_IS_NOT_ON_DISK")
    with (
        patch.dict("phaze.services.tag_write_disk._WRITE_ASF_MAP", poison, clear=True),
        patch.dict("phaze.services.tag_write_disk._WRITE_VORBIS_MAP", poison, clear=True),
        patch.dict("phaze.services.tag_write_disk._WRITE_MP4_MAP", poison, clear=True),
    ):
        discrepancies = verify_write(str(path), dict(_TAGS))

    assert discrepancies == {}, f"verify_write consulted a write-side map -- it must read the format's own keys. Got {discrepancies!r}"


def test_a_wrong_write_is_now_caught_by_the_verifier(tmp_path: Path) -> None:
    """The end of the masking, stated as behaviour: write ASF the OLD (wrong) way, and verify FAILS.

    This is the regression test for the defect itself rather than for the fix's structure. It
    reproduces the pre-fix write exactly -- literal Vorbis keys into an ASF container -- and
    asserts phaze's own verifier now reports discrepancies where it previously returned ``{}``.

    If this test ever goes green-by-returning-``{}`` again, the read path has re-acquired a Vorbis
    fallback for ASF and the bug is back, whatever the writer is doing.
    """
    path = _make_container(tmp_path, "wma")

    audio = mutagen.File(str(path))
    for field, key in (("artist", "artist"), ("title", "title"), ("album", "album"), ("genre", "genre")):
        audio[key] = [str(_TAGS[field])]
    audio["date"] = ["2024"]
    audio["tracknumber"] = ["3"]
    audio.save()

    discrepancies = verify_write(str(path), dict(_TAGS))

    assert discrepancies, "the pre-fix ASF write must now be REPORTED, not confirmed -- this is the masking property, restored"
    assert set(discrepancies) == set(_TAGS), (
        f"every field was written to the wrong key, so every field should be flagged; got {sorted(discrepancies)}"
    )
    assert all(entry["actual"] is None for entry in discrepancies.values()), (
        f"a format-correct reader sees nothing at those keys, so every 'actual' should be None; got {discrepancies!r}"
    )


# phaze-fcxjq -- an ID3v2.3 tag stays v2.3. mutagen saves v2.4 unless told otherwise, and older DJ
# hardware reads only v2.3. Every file below is a REAL container made by ffmpeg or, for the WAV and
# AIFF ID3 containers that ffmpeg cannot tag at v2.3, by mutagen's own writer at v2.3. Nothing here
# is mocked, and the version is read back from the file with mutagen after each step.

_SEED_TITLE = "Seed Title"


def _id3_version(path: Path) -> tuple[int, int, int]:
    """The ID3 version the file carries on disk right now, read back with mutagen."""
    audio = mutagen.File(str(path))
    assert audio is not None
    assert audio.tags is not None, "fixture has no ID3 tag"
    return tuple(audio.tags.version)  # type: ignore[return-value]


def _make_id3_fixture(tmp_path: Path, ext: str, id3_version: int) -> Path:
    """A real, one-second container with ONE ID3 tag at ``id3_version`` and a known title."""
    if ext == "mp3":
        if not _encoder_present("libmp3lame"):  # pragma: no cover - depends on the runner's ffmpeg build
            pytest.skip("this ffmpeg build cannot encode 'libmp3lame'")
        dest = tmp_path / f"seed-v{id3_version}.mp3"
        _run_ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-ac",
            "2",
            "-ar",
            "44100",
            "-c:a",
            "libmp3lame",
            "-id3v2_version",
            str(id3_version),
            "-metadata",
            f"title={_SEED_TITLE}",
            str(dest),
        )
        return dest
    # WAV and AIFF: ffmpeg does not expose the ID3 version for these containers, so mutagen writes
    # the tag at the requested version. The WAVE/AIFF classes are the ones phaze reads and writes.
    path = _make_container(tmp_path, ext)
    audio = mutagen.File(str(path))
    assert audio is not None
    audio.add_tags()
    audio.tags.add(TIT2(encoding=3, text=[_SEED_TITLE]))
    audio.save(v2_version=id3_version)
    return path


@pytest.mark.parametrize("ext", ["mp3", "wav", "aiff"])
def test_a_v23_tag_stays_v23_through_write_and_undo(tmp_path: Path, ext: str) -> None:
    """Acceptance 1 (phaze-fcxjq): write AND undo both leave a real v2.3 file at (2, 3, 0).

    The undo is the exact path a user takes: the snapshot captured by the write is re-applied by
    ``write_and_verify_sync``. The title is checked after undo too, so the test fails if the file
    came back at v2.3 but with the wrong content.
    """
    path = _make_id3_fixture(tmp_path, ext, id3_version=3)
    assert _id3_version(path) == (2, 3, 0), f".{ext} fixture is not v2.3 before the write"

    status, discrepancies, error, before = tag_write_disk.write_and_verify_sync(str(path), dict(_TAGS))

    assert status is TagWriteStatus.COMPLETED, f".{ext} write: {status} {discrepancies} {error}"
    assert _id3_version(path) == (2, 3, 0), f".{ext} write converted the tag to {_id3_version(path)}"
    assert before["title"] == _SEED_TITLE, f".{ext} the undo snapshot lost the seed title: {before!r}"

    undo_status, undo_discrepancies, undo_error, _ = tag_write_disk.write_and_verify_sync(str(path), before)

    assert undo_status is TagWriteStatus.COMPLETED, f".{ext} undo: {undo_status} {undo_discrepancies} {undo_error}"
    assert _id3_version(path) == (2, 3, 0), f".{ext} undo left the tag at {_id3_version(path)}"
    assert extract_tags(str(path)).title == _SEED_TITLE, f".{ext} undo did not restore the title"


@pytest.mark.parametrize("ext", ["mp3", "wav", "aiff"])
def test_a_multi_value_genre_on_a_v23_file_passes_verify_write(tmp_path: Path, ext: str) -> None:
    """Acceptance 2 (phaze-fcxjq): a two-value genre written to a v2.3 file verifies clean.

    v2.3 holds the two values as one ``/``-joined frame, which mutagen reads back as ONE string.
    The discrepancy this guards against is a false one, reported on every multi-genre write to a
    v2.3 file. The write-side assertion pins the stored form, so the verifier is not just
    accepting whatever it reads.
    """
    path = _make_id3_fixture(tmp_path, ext, id3_version=3)
    tags = {**_TAGS, "genre": ["Rock", "Jazz"]}

    write_tags(str(path), tags)

    assert _id3_version(path) == (2, 3, 0), f".{ext} write converted the tag to {_id3_version(path)}"
    audio = mutagen.File(str(path))
    assert list(audio.tags.getall("TCON")[0].text) == ["Rock/Jazz"], f".{ext} v2.3 should store the joined form"
    assert verify_write(str(path), tags) == {}, f".{ext} a correct v2.3 multi-genre write was reported as a discrepancy"


def test_a_v24_file_stays_v24_through_write_and_undo(tmp_path: Path) -> None:
    """Acceptance 3 (phaze-fcxjq): a v2.4 file is not changed to v2.3 by the fix.

    Also checks that a two-value genre on v2.4 is still stored as two frames, the shape the
    verifier has always compared, so the v2.3 accommodation cannot leak into the v2.4 path.
    """
    path = _make_id3_fixture(tmp_path, "mp3", id3_version=4)
    assert _id3_version(path) == (2, 4, 0)
    tags = {**_TAGS, "genre": ["Rock", "Jazz"]}

    status, discrepancies, error, before = tag_write_disk.write_and_verify_sync(str(path), tags)

    assert status is TagWriteStatus.COMPLETED, f"write: {status} {discrepancies} {error}"
    assert _id3_version(path) == (2, 4, 0), f"a v2.4 file was written as {_id3_version(path)}"
    assert list(mutagen.File(str(path)).tags.getall("TCON")[0].text) == ["Rock", "Jazz"]

    undo_status, undo_discrepancies, undo_error, _ = tag_write_disk.write_and_verify_sync(str(path), before)

    assert undo_status is TagWriteStatus.COMPLETED, f"undo: {undo_status} {undo_discrepancies} {undo_error}"
    assert _id3_version(path) == (2, 4, 0), f"undo left a v2.4 file at {_id3_version(path)}"


@pytest.mark.parametrize(
    ("id3_version", "on_disk", "expected"),
    [
        # The same single frame, "Rock/Jazz", is the right answer on v2.3 and a failed split on v2.4.
        (4, ["Rock/Jazz"], ["Rock", "Jazz"]),
        # A v2.3 file whose joined value is a DIFFERENT genre must still be reported.
        (3, ["Rock/Pop"], ["Rock", "Jazz"]),
    ],
)
def test_the_v23_join_is_accepted_only_where_it_is_the_format(tmp_path: Path, id3_version: int, on_disk: list[str], expected: list[str]) -> None:
    """Negative controls for the phaze-fcxjq accommodation in ``_verify_genre_list_field``.

    The v2.3 join rule must not turn the verifier into one that passes anything. A joined string
    on a v2.4 file is a write that did not split the values, and a v2.3 file holding the wrong
    values is a real discrepancy. Both must still be reported.
    """
    path = _make_id3_fixture(tmp_path, "mp3", id3_version=id3_version)
    audio = mutagen.File(str(path))
    audio.tags.delall("TCON")
    audio.tags.add(TCON(encoding=3, text=on_disk))
    audio.save(v2_version=id3_version)
    assert _id3_version(path) == (2, id3_version, 0)

    discrepancies = verify_write(str(path), {"genre": expected})

    assert set(discrepancies) == {"genre"}, f"v2.{id3_version} with genre {on_disk!r} should be reported; got {discrepancies!r}"
