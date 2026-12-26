"""Which embedded-tag keys carry a picture, shared by the writer and the readers of ``raw_tags``.

Stdlib-only by design: ``services/metadata.py`` imports ``mutagen`` and must stay out of the control
plane, but the prompt builder (``proposal_context``) needs the same answer as the extractor.

The test is on the KEY, never on the value. Vorbis comments (Ogg, Opus, FLAC) hold a picture as a
base64 text value, so a value check would have to guess at "looks like base64", and a long lyrics
or comment tag that happens to be base64-shaped would be dropped with it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Mapping


# Compared case-insensitively. ID3 keys read ``APIC:<description>``, so for those the frame id is the
# part before the first ``:`` and must EQUAL ``apic`` or ``pic`` (``PIC`` is the ID3v2.2 frame;
# mutagen upgrades it to ``APIC`` on load). Every other name must match the WHOLE key, so
# ``picard_version``, ``coverartist`` and ``TXXX:picture notes`` are text tags and stay.
ID3_PICTURE_FRAMES: frozenset[str] = frozenset({"apic", "pic"})
PICTURE_TAG_KEYS: frozenset[str] = frozenset(
    {
        "covr",  # MP4/M4A cover atom
        "metadata_block_picture",  # Vorbis comment: base64 FLAC picture block (Ogg, Opus, FLAC)
        "coverart",  # older Vorbis comment: base64 image
        "coverartmime",  # its MIME type: meaningless once the image is gone
        "wm/picture",  # ASF/WMA
    }
)
# APEv2 names its picture items ``Cover Art (Front)``, ``Cover Art (Back)`` ...
_APE_COVER_ART_PREFIX = "cover art ("


def is_picture_tag_key(key: str) -> bool:
    """Return True when ``key`` names embedded artwork, whatever its letter case or container."""
    folded = key.strip().casefold()
    return folded.partition(":")[0] in ID3_PICTURE_FRAMES or folded in PICTURE_TAG_KEYS or folded.startswith(_APE_COVER_ART_PREFIX)


def strip_picture_tags(raw_tags: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return ``raw_tags`` without picture keys (``None`` stays ``None``); every other tag is kept as is."""
    if raw_tags is None:
        return None
    return {key: value for key, value in raw_tags.items() if not is_picture_tag_key(str(key))}
