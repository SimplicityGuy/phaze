"""phaze-6m9ke: ``raw_tags`` holds no picture data, for every container phaze reads, and keeps every other text tag.

Real files: ffmpeg writes a short silent stream, then mutagen (the library the extractor reads with)
embeds the picture the way each container does it. A mocked mutagen would not discriminate -- the
defect is in what mutagen hands back for a real Vorbis comment.
"""

from __future__ import annotations

import base64
from pathlib import Path
import shutil
import struct
import subprocess
from typing import Any

from mutagen.apev2 import BINARY, APEv2, APEValue
from mutagen.asf import ASF, ASFByteArrayAttribute
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, COMM, ID3, TIT2
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
import pytest

from phaze.services.metadata import _serialize_tags, extract_tags
from phaze.services.proposal_context import build_file_context
from phaze.services.raw_tag_filter import is_picture_tag_key, strip_picture_tags


pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is needed to write the real container files")

IMAGE = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 12
PICTURE = Picture()
PICTURE.type, PICTURE.mime, PICTURE.desc, PICTURE.data = 3, "image/jpeg", "cover", IMAGE
BLOCK_B64 = base64.b64encode(PICTURE.write()).decode()
IMAGE_B64 = base64.b64encode(IMAGE).decode()
COMMENT = "a comment"
# Tags the encoder itself adds; not part of what the test wrote.
ENCODER_KEYS = {"encoder", "©too", "WM/EncodingSettings", "TSSE"}


def _silence(path: Path, *codec: str) -> str:
    subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "1", *codec, str(path)],  # noqa: S607
        check=True,
    )
    return str(path)


def _written(raw_tags: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in raw_tags.items() if key not in ENCODER_KEYS}


def _mp3(tmp_path: Path) -> str:
    path = _silence(tmp_path / "a.mp3", "-c:a", "libmp3lame")
    tags = ID3()
    tags.add(TIT2(encoding=3, text="T"))
    tags.add(COMM(encoding=3, lang="eng", desc="d", text=COMMENT))
    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="c", data=IMAGE))
    tags.save(path, v2_version=3)
    return path


def _mp3_v22(tmp_path: Path) -> str:
    """mutagen cannot WRITE ID3v2.2, so the tag is assembled by hand: a ``PIC`` frame, 3-byte id and size."""
    path = _silence(tmp_path / "b.mp3", "-c:a", "libmp3lame", "-write_id3v2", "0")

    def frame(frame_id: bytes, data: bytes) -> bytes:
        return frame_id + struct.pack(">I", len(data))[1:] + data

    body = frame(b"TT2", b"\x00T") + frame(b"COM", b"\x00eng" + b"d\x00" + COMMENT.encode()) + frame(b"PIC", b"\x00JPG\x03c\x00" + IMAGE)
    size = bytes([(len(body) >> 21) & 127, (len(body) >> 14) & 127, (len(body) >> 7) & 127, len(body) & 127])
    audio = Path(path).read_bytes()
    Path(path).write_bytes(b"ID3\x02\x00\x00" + size + body + audio)
    return path


def _m4a(tmp_path: Path) -> str:
    path = _silence(tmp_path / "a.m4a", "-c:a", "aac")
    audio = MP4(path)
    audio["\xa9nam"] = ["T"]
    audio["\xa9cmt"] = [COMMENT]
    audio["covr"] = [MP4Cover(IMAGE, MP4Cover.FORMAT_JPEG)]
    audio.save()
    return path


def _flac_picture_block(tmp_path: Path) -> str:
    path = _silence(tmp_path / "a.flac", "-c:a", "flac")
    audio = FLAC(path)
    audio["title"] = ["T"]
    audio["comment"] = [COMMENT]
    audio.add_picture(PICTURE)
    audio.save()
    return path


def _vorbis_comment_pictures(audio: Any) -> None:
    audio["title"] = ["T"]
    audio["comment"] = [COMMENT]
    audio["METADATA_BLOCK_PICTURE"] = [BLOCK_B64]
    audio["COVERART"] = [IMAGE_B64]
    audio["COVERARTMIME"] = ["image/jpeg"]
    audio.save()


def _flac_comment(tmp_path: Path) -> str:
    path = _silence(tmp_path / "b.flac", "-c:a", "flac")
    _vorbis_comment_pictures(FLAC(path))
    return path


def _ogg(tmp_path: Path) -> str:
    path = _silence(tmp_path / "a.ogg", "-c:a", "vorbis", "-strict", "-2")
    _vorbis_comment_pictures(OggVorbis(path))
    return path


def _opus(tmp_path: Path) -> str:
    path = _silence(tmp_path / "a.opus", "-c:a", "libopus")
    _vorbis_comment_pictures(OggOpus(path))
    return path


def _wma(tmp_path: Path) -> str:
    path = _silence(tmp_path / "a.wma", "-c:a", "wmav2")
    audio = ASF(path)
    audio["Title"] = ["T"]
    audio["Description"] = [COMMENT]
    audio["WM/Picture"] = [ASFByteArrayAttribute(PICTURE.write())]
    audio.save()
    return path


CASES = {
    "mp3": (_mp3, {"TIT2": "T", "COMM:d:eng": COMMENT}),
    "mp3-id3v22-PIC": (_mp3_v22, {"TIT2": "T", "COMM:d:eng": COMMENT}),
    "m4a": (_m4a, {"©nam": ["T"], "©cmt": [COMMENT]}),
    "flac-picture-block": (_flac_picture_block, {"title": ["T"], "comment": [COMMENT]}),
    "flac-vorbis-comment": (_flac_comment, {"title": ["T"], "comment": [COMMENT]}),
    "ogg-vorbis": (_ogg, {"title": ["T"], "comment": [COMMENT]}),
    "opus": (_opus, {"title": ["T"], "comment": [COMMENT]}),
    "wma": (_wma, {"Title": ["T"], "Description": [COMMENT]}),
}


@pytest.mark.parametrize("name", CASES)
def test_real_file_raw_tags_hold_no_picture_and_every_text_tag(name: str, tmp_path: Path) -> None:
    make, expected = CASES[name]
    raw_tags = extract_tags(make(tmp_path)).raw_tags

    assert not [key for key in raw_tags if is_picture_tag_key(key)]
    assert not any(len(str(value)) > 500 for value in raw_tags.values()), "picture-sized text is still in raw_tags"
    assert _written(raw_tags) == expected


def test_the_vorbis_picture_is_in_the_file_so_the_cases_above_can_fail(tmp_path: Path) -> None:
    """The negative control: mutagen really does hand back the base64 text, so dropping it is the code's doing."""
    audio = OggVorbis(_ogg(tmp_path))
    assert audio["metadata_block_picture"] == [BLOCK_B64]
    assert audio["coverart"] == [IMAGE_B64]


def test_apev2_cover_art_is_dropped(tmp_path: Path) -> None:
    """APEv2 (WavPack, Monkey's Audio, Musepack ...) keeps its picture under ``Cover Art (Front)``.

    ``resolve_tag_format`` does not know APEv2, but ``extract_tags`` serialises ``raw_tags`` before it
    resolves the family, so a file mutagen sniffs as an APEv2 container (by content, not extension) reaches here.
    """
    path = tmp_path / "x.bin"
    path.write_bytes(b"\0" * 64)
    tags = APEv2()
    tags["Title"] = "T"
    tags["Cover Art (Front)"] = APEValue(b"cover.jpg\0" + IMAGE, BINARY)
    tags.save(str(path))

    assert _serialize_tags(APEv2(str(path))) == {"Title": "T"}


@pytest.mark.parametrize(
    "key",
    [
        "APIC",
        "APIC:cover",
        "apic:Front",
        "PIC",
        "PIC:x",
        "METADATA_BLOCK_PICTURE",
        "Metadata_Block_Picture",
        "coverart",
        "CoverArt",
        "COVERARTMIME",
        "covr",
        "WM/Picture",
        "wm/picture",
        "Cover Art (Front)",
    ],
)
def test_picture_keys_match_in_any_letter_case(key: str) -> None:
    assert is_picture_tag_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "picard_version",
        "picture_notes",
        "TXXX:picture notes",
        "TXXX:APIC",
        "coverartist",
        "coverartwork_credit",
        "PICARD",
        "title",
        "lyrics",
        "covers",
        "WM/PictureNotes",
    ],
)
def test_text_tags_that_merely_look_like_picture_keys_stay(key: str) -> None:
    assert not is_picture_tag_key(key)


def test_a_long_base64_shaped_lyrics_tag_is_kept() -> None:
    long_text = base64.b64encode(b"la la la " * 400).decode()
    stored = {"lyrics": long_text, "picard_version": "2.0", "metadata_block_picture": BLOCK_B64}

    assert strip_picture_tags(stored) == {"lyrics": long_text, "picard_version": "2.0"}
    assert strip_picture_tags(None) is None


def test_a_row_stored_before_the_fix_does_not_send_its_picture_in_the_prompt() -> None:
    """Acceptance 2, through ``build_file_context`` with the row exactly as the old extractor stored it."""
    from unittest.mock import MagicMock

    file_record = MagicMock(original_filename="song.ogg", original_path="/archive/song.ogg", file_type="ogg")
    metadata = MagicMock(artist="A", title="T", album=None, year=None, genre=None)
    metadata.raw_tags = {
        "title": ["T"],
        "comment": [COMMENT],
        "metadata_block_picture": BLOCK_B64,
        "coverart": IMAGE_B64,
        "coverartmime": ["image/jpeg"],
    }

    context = build_file_context(file_record, None, [], metadata)

    assert context["tags"]["raw_tags"] == {"title": ["T"], "comment": [COMMENT]}  # type: ignore[index]
    assert BLOCK_B64 not in str(context)
    assert IMAGE_B64 not in str(context)
    assert "metadata_block_picture" in metadata.raw_tags  # the stored row is not mutated
