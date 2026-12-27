"""Plain-text changed segments for the shared review row; rendering owns escaping."""

from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import PurePosixPath
import re
from typing import NamedTuple


# A token is a run of letters and digits (a word) or ONE other character (a separator: space, underscore,
# dash, dot, slash...). Diffing by token marks whole words that changed, never a stray character inside a
# word that did not (phaze-5xnfk).
_TOKEN = re.compile(r"[^\W_]+|.", re.DOTALL)


class DiffSegment(NamedTuple):
    """A contiguous piece of one value, with no HTML or presentation state."""

    text: str
    changed: bool


class DiffSegments(NamedTuple):
    """Both values reconstructed independently from their ordered segments."""

    before: tuple[DiffSegment, ...]
    after: tuple[DiffSegment, ...]


def changed_segments(before: str, after: str) -> DiffSegments:
    """Mark changed words (or separators) without trusting either input as markup.

    The inputs are split into word and separator tokens, so ``Artist - Old Title.mp3`` against
    ``Artist - New Title.mp3`` marks ``Old`` / ``New`` and nothing inside ``Artist`` or ``Title``.
    """
    old_tokens = _TOKEN.findall(before)
    new_tokens = _TOKEN.findall(after)
    old: list[DiffSegment] = []
    new: list[DiffSegment] = []
    for operation, old_start, old_end, new_start, new_end in SequenceMatcher(None, old_tokens, new_tokens, autojunk=False).get_opcodes():
        changed = operation != "equal"
        if old_start != old_end:
            old.append(DiffSegment("".join(old_tokens[old_start:old_end]), changed))
        if new_start != new_end:
            new.append(DiffSegment("".join(new_tokens[new_start:new_end]), changed))
    return DiffSegments(tuple(old), tuple(new))


def extension_change(before_name: str, after_name: str) -> tuple[str, str] | None:
    """``(old suffix, new suffix)`` when the file extension differs (case-insensitively), else ``None``."""
    old_suffix = PurePosixPath(before_name).suffix
    new_suffix = PurePosixPath(after_name).suffix
    if old_suffix.lower() == new_suffix.lower():
        return None
    return old_suffix, new_suffix
