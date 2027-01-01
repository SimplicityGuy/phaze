"""One validator for a proposed destination: the new file name and its relative folder (phaze-vecbf).

Review R1 F6, R5 F3: a proposal could change or drop the file's extension, carry a slash, name a
300-character or 270-byte file, start with a dot, use characters a Windows client cannot open over
SMB, or point into ``.phaze-quarantine``. The extension rule existed only in the LLM prompt
(``prompts/naming.md``), so a model that ignored it moved ``live_set.flac`` to ``... .mp3`` and the
batch reported success.

:func:`validate_proposed_destination` is the one statement of the rules. It is pure (stdlib only,
no database, no filesystem) so every boundary runs the same code:

* the LLM persistence path (``services/proposal_persistence.py``) records the violations on the row
  and stores the values unaltered -- the row is shown blocked, never silently fixed;
* the operator edit (``PATCH /proposals/{id}/edit``) refuses a value that breaks a rule;
* single and bulk approval refuse a row that breaks one (operator decision "Block at approve", 2026-12-14, epic phaze-9sftf:
  stored rows stay, but cannot be approved);
* dispatch (``services/execution_dispatch.py``) leaves such a row unclaimed, as a backstop;
* the agent re-checks in ``LocalFilesystemPrimitives.resolve_destination`` before touching a file.

The extension rule is operator decision "Match or alias" (epic phaze-9sftf, 2026-12-14): the new
name keeps the source's extension, compared case-insensitively, or uses a known alias of it
(:data:`EXTENSION_ALIASES`).

The byte budget is :data:`NAME_MAX_BYTES`, the per-name limit of the filesystems phaze writes to.
Since phaze-i2eqh the move's staging copy and commit marker use fixed-length names
(``tasks/execution_filesystem.SIDECAR_NAME_BYTES``) and add no suffix to the destination name, so
the whole limit is left for the name itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from phaze.constants import QUARANTINE_DIRNAME


if TYPE_CHECKING:
    from collections.abc import Iterable


NAME_MAX_BYTES: Final = 255
"""Most bytes one file or folder name may take in UTF-8: NAME_MAX of ext4, XFS, Btrfs, ZFS and APFS."""

EXTENSION_ALIASES: Final[tuple[frozenset[str], ...]] = (
    frozenset({".jpg", ".jpeg"}),
    frozenset({".mpg", ".mpeg"}),
    frozenset({".tif", ".tiff"}),
    frozenset({".aif", ".aiff"}),
)
"""Spellings of one format's extension. A rename may move between the members of one set."""

SMB_ILLEGAL_CHARS: Final = frozenset('<>:"|?*')
"""Characters a Windows client cannot use in a name over SMB."""

WINDOWS_DEVICE_NAMES: Final = frozenset({"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(1, 10)), *(f"LPT{n}" for n in range(1, 10))})
"""Names Windows reserves for devices, with or without an extension (``CON.mp3`` is reserved too)."""

BIDI_CONTROLS: Final = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
"""Characters that change the direction text is drawn in, so a name can look different from what it is (U+202E).

Only these are refused, not all of Unicode's format characters (category Cf): the joiners U+200C and U+200D are part of
real Arabic, Persian, Indic and emoji names and stay valid."""

RESERVED_FOLDER_PREFIX: Final = ".phaze-"
"""Folders phaze keeps for itself (``.phaze-quarantine`` and any future one). No move may target them."""


@dataclass(frozen=True)
class DestinationViolation:
    """One broken rule: a stable ``code`` for tests and logs, and a sentence for the operator."""

    code: str
    message: str


class InvalidDestinationError(ValueError):
    """A proposed destination breaks at least one rule; ``violations`` names each one."""

    def __init__(self, violations: Iterable[DestinationViolation]) -> None:
        self.violations = tuple(violations)
        super().__init__(f"invalid destination: {describe_violations(self.violations)}")


def describe_violations(violations: Iterable[DestinationViolation]) -> str:
    """Join the violations' sentences into one line for a 4xx detail, a log line or a failure report."""
    return " ".join(violation.message for violation in violations)


def file_extension(name: str) -> str:
    """Return ``name``'s extension, lower-cased with its dot (``".flac"``), or ``""`` when it has none.

    Leading dots are not an extension (``.hidden`` has none), and neither is a trailing dot alone.
    """
    head, dot, tail = name.lstrip(".").rpartition(".")
    if not dot or not head or not tail:
        return ""
    return f".{tail.casefold()}"


def extensions_match(source_extension: str, proposed_extension: str) -> bool:
    """Whether a rename from ``source_extension`` to ``proposed_extension`` keeps the format."""
    source, proposed = source_extension.casefold(), proposed_extension.casefold()
    if source == proposed:
        return True
    return any(source in aliases and proposed in aliases for aliases in EXTENSION_ALIASES)


def trim_path_parts(path: str) -> str:
    """``path`` with the edges of every ``/``-separated part trimmed, for a value typed or generated, never a stored one.

    The edit form and the AI proposal store this, so the operator approves the exact path shown. Approval and Execute
    never trim: they refuse (:func:`validate_proposed_path`) instead of changing a path the operator already approved.
    """
    return "/".join(part.strip() for part in path.split("/"))


def _shown(value: str) -> str:
    return value if len(value) <= 48 else f"{value[:48]}…"


def _component_violations(component: str, *, kind: str, label: str, name_bytes: bool) -> list[DestinationViolation]:
    """The rules a file name and every folder name share: characters, trailing dot, device names, bytes."""
    violations: list[DestinationViolation] = []
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in component):
        violations.append(DestinationViolation(f"{kind}.control_char", f"The {label} contains a control character."))
    bidi = sorted({ch for ch in component if ch in BIDI_CONTROLS})
    if bidi:
        shown_bidi = ", ".join(f"U+{ord(ch):04X}" for ch in bidi)
        violations.append(
            DestinationViolation(
                f"{kind}.bidi_control",
                f"The {label} contains a hidden text-direction character ({shown_bidi}), which can make it look like a different name.",
            )
        )
    if component.startswith(" "):
        violations.append(DestinationViolation(f"{kind}.leading_space", f"The {label} starts with a space."))
    if "\\" in component:
        violations.append(DestinationViolation(f"{kind}.separator", f"The {label} contains a backslash, a path separator on Windows."))
    illegal = sorted({ch for ch in component if ch in SMB_ILLEGAL_CHARS})
    if illegal:
        shown = " ".join(illegal)
        violations.append(DestinationViolation(f"{kind}.illegal_char", f"The {label} contains {shown}, which Windows clients cannot use over SMB."))
    if component.endswith((".", " ")):
        violations.append(DestinationViolation(f"{kind}.trailing_dot_or_space", f"The {label} ends with a dot or a space."))
    if component.split(".", 1)[0].rstrip(" ").upper() in WINDOWS_DEVICE_NAMES:
        violations.append(DestinationViolation(f"{kind}.device_name", f"The {label} {_shown(component)!r} is a name Windows reserves for a device."))
    size = len(component.encode("utf-8", "surrogatepass"))
    if name_bytes and size > NAME_MAX_BYTES:
        violations.append(DestinationViolation(f"{kind}.too_long", f"The {label} is {size} bytes; at most {NAME_MAX_BYTES} fit."))
    return violations


def validate_proposed_filename(filename: str, source_name: str | None, *, name_bytes: bool = True) -> list[DestinationViolation]:
    """Every rule the new file name breaks. ``source_name`` is the file being moved; None skips the extension rule.

    ``name_bytes=False`` leaves out the :data:`NAME_MAX_BYTES` budget, for a caller that measures the
    name against the destination filesystem's real NAME_MAX instead (the agent, see
    ``tasks/execution_filesystem.check_destination_name_fits``).
    """
    if not filename:
        return [DestinationViolation("filename.empty", "The file name is empty.")]
    violations: list[DestinationViolation] = []
    if "/" in filename:
        violations.append(DestinationViolation("filename.separator", "The file name contains '/'; put folders in the destination folder."))
    if filename.startswith("."):
        violations.append(DestinationViolation("filename.leading_dot", "The file name starts with a dot, which hides the file."))
    violations.extend(_component_violations(filename, kind="filename", label="file name", name_bytes=name_bytes))
    if source_name is not None:
        source_extension = file_extension(source_name)
        proposed_extension = file_extension(filename)
        if source_extension and not proposed_extension:
            violations.append(
                DestinationViolation("filename.extension_missing", f"The file name has no extension; it must end in {source_extension}.")
            )
        elif not extensions_match(source_extension, proposed_extension):
            expected = source_extension or "no extension"
            violations.append(
                DestinationViolation(
                    "filename.extension_changed", f"The file name changes the extension to {proposed_extension}; it must stay {expected}."
                )
            )
    return violations


def validate_proposed_path(path: str | None, *, name_bytes: bool = True) -> list[DestinationViolation]:
    """Every rule the destination folder breaks. ``None`` or ``""`` means rename in place, which breaks none."""
    if not path:
        return []
    if path.startswith(("/", "\\")):
        return [DestinationViolation("path.absolute", f"The destination folder {_shown(path)!r} is absolute; it must be relative to the scan root.")]
    violations: list[DestinationViolation] = []
    seen: set[str] = set()
    for segment in path.split("/"):
        found: list[DestinationViolation] = []
        if segment in {"", "."}:
            found.append(DestinationViolation("path.empty_component", "The destination folder has an empty or '.' part."))
        elif segment == "..":
            found.append(DestinationViolation("path.parent_component", "The destination folder contains '..'."))
        else:
            if segment == QUARANTINE_DIRNAME or segment.startswith(RESERVED_FOLDER_PREFIX):
                found.append(
                    DestinationViolation(
                        "path.reserved_folder", f"The destination folder enters {_shown(segment)!r}, which phaze reserves for itself."
                    )
                )
            found.extend(_component_violations(segment, kind="path", label=f"folder name {_shown(segment)!r}", name_bytes=name_bytes))
        for violation in found:
            # One sentence per rule and folder: ``a//b//c`` reports its empty part once.
            if violation.message not in seen:
                seen.add(violation.message)
                violations.append(violation)
    return violations


def validate_proposed_destination(
    filename: str, path: str | None, source_name: str | None, *, name_bytes: bool = True
) -> tuple[DestinationViolation, ...]:
    """Every rule a proposed destination breaks: the file name's, then the folder's. Empty when it is valid."""
    return (*validate_proposed_filename(filename, source_name, name_bytes=name_bytes), *validate_proposed_path(path, name_bytes=name_bytes))


def source_name_of(current_path: str) -> str:
    """The name of the file a move starts from, out of its stored ``current_path``."""
    return PurePosixPath(current_path).name


def require_valid_destination(filename: str, path: str | None, source_name: str | None, *, name_bytes: bool = True) -> None:
    """Raise :class:`InvalidDestinationError` naming every broken rule, or return when there is none."""
    violations = validate_proposed_destination(filename, path, source_name, name_bytes=name_bytes)
    if violations:
        raise InvalidDestinationError(violations)
