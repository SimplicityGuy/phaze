"""Plain-text changed segments for the shared review row; rendering owns escaping."""

from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import PurePosixPath
import re
from typing import NamedTuple


# A token is a run of letters and digits (a word) or a run of anything else (separators: spaces, underscores, dashes,
# dots, slashes, brackets...). Diffing by token marks whole words that changed, never a stray character inside a word
# that did not (phaze-5xnfk).
_TOKEN = re.compile(r"[^\W_]+|[\W_]+", re.DOTALL)
_SEPARATOR = "\0"
"""What every separator run compares as in the word pass: a new ``" - "`` for an old ``"_"`` is not a word change."""


class DiffSegment(NamedTuple):
    """A contiguous piece of one value, with no HTML or presentation state."""

    text: str
    changed: bool


class DiffSegments(NamedTuple):
    """Both values reconstructed independently from their ordered segments."""

    before: tuple[DiffSegment, ...]
    after: tuple[DiffSegment, ...]


def _is_word(token: str) -> bool:
    return token[0].isalnum()


def _word_key(token: str) -> str:
    return token.casefold() if _is_word(token) else _SEPARATOR


def _append(segments: list[DiffSegment], tokens: list[str], changed: bool, *, words_only: bool) -> None:
    """Add one opcode's tokens. In the word pass a mark starts and ends on a word: separators at its edges stay plain."""
    lead: list[str] = []
    trail: list[str] = []
    if changed and words_only:
        while tokens and not _is_word(tokens[0]):
            lead.append(tokens.pop(0))
        while tokens and not _is_word(tokens[-1]):
            trail.insert(0, tokens.pop())
    for text, flag in (("".join(lead), False), ("".join(tokens), changed), ("".join(trail), False)):
        if text:
            segments.append(DiffSegment(text, flag))


def _segments(old_tokens: list[str], new_tokens: list[str], old_keys: list[str], new_keys: list[str], *, words_only: bool) -> DiffSegments:
    old: list[DiffSegment] = []
    new: list[DiffSegment] = []
    for operation, old_start, old_end, new_start, new_end in SequenceMatcher(None, old_keys, new_keys, autojunk=False).get_opcodes():
        changed = operation != "equal"
        _append(old, old_tokens[old_start:old_end], changed, words_only=words_only)
        _append(new, new_tokens[new_start:new_end], changed, words_only=words_only)
    return DiffSegments(tuple(old), tuple(new))


def _unmarked(before: str, after: str) -> DiffSegments:
    return DiffSegments((DiffSegment(before, False),) if before else (), (DiffSegment(after, False),) if after else ())


def changed_segments(before: str, after: str) -> DiffSegments:
    """Mark what changed between two names, without trusting either input as markup (phaze-jep00, review R2 F2).

    Three cases, in order:

    * **Unrelated names** -- fewer than half the words of the longer name are kept (ignoring case) -- get no marks at
      all. Marking every word of a messy name against a clean one said nothing and hid the old name's underscores.
    * **Words changed** -- only the words added, removed or replaced are marked, and a mark starts and ends on a word.
      A changed separator or capital next to them is not marked, so ``Artist - Old Title.mp3`` against ``Artist - New Title.mp3`` marks ``Old`` / ``New`` only.
    * **Only separators or capitals changed** -- then those are the difference, and they are marked
      (``My Song.mp3`` against ``My_Song.mp3`` marks the space and the underscore).

    An empty side marks the whole other side: everything was added or removed.
    """
    old_tokens = _TOKEN.findall(before)
    new_tokens = _TOKEN.findall(after)
    old_keys = [_word_key(token) for token in old_tokens]
    new_keys = [_word_key(token) for token in new_tokens]
    old_words = sum(1 for token in old_tokens if _is_word(token))
    new_words = sum(1 for token in new_tokens if _is_word(token))
    if old_words and new_words:
        matcher = SequenceMatcher(None, old_keys, new_keys, autojunk=False)
        kept = sum(1 for block in matcher.get_matching_blocks() for key in old_keys[block.a : block.a + block.size] if key != _SEPARATOR)
        if kept * 2 < max(old_words, new_words):
            return _unmarked(before, after)
    words = _segments(old_tokens, new_tokens, old_keys, new_keys, words_only=True)
    if any(segment.changed for segment in (*words.before, *words.after)):
        return words
    return _segments(old_tokens, new_tokens, old_tokens, new_tokens, words_only=False)


def extension_change(before_name: str, after_name: str) -> tuple[str, str] | None:
    """``(old suffix, new suffix)`` when the file extension differs (case-insensitively), else ``None``."""
    old_suffix = PurePosixPath(before_name).suffix
    new_suffix = PurePosixPath(after_name).suffix
    if old_suffix.lower() == new_suffix.lower():
        return None
    return old_suffix, new_suffix
