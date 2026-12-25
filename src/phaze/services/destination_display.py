"""Where a proposed move will actually land, for the operator to read before approving it.

``RenameProposal.proposed_path`` is a RELATIVE folder. The agent joins it onto the scan root that owns
the file (``LocalFilesystemPrimitives.resolve_destination``: ``owning_root / proposed_path / filename``),
so the folder alone does not say which of the agent's roots the file ends up under. The review preview
and the Execute confirm dialog therefore name the root too (phaze-9sftf.5).

The root is chosen by the agent's own function, :func:`phaze.services.containment.resolve_contained_twin`
(the one ``resolve_containment`` calls), so nested roots resolve exactly as they do on the agent: the first
entry of ``scan_roots`` that contains the source wins. The one difference is the filesystem it reads: the
controller resolves against its own disk, where an agent's mount is usually absent, so symlinks under a
root are not followed here. When the root cannot be determined the destination stays the relative form
the agent will join, never a guessed root.
"""

from collections.abc import Sequence
from pathlib import Path

from phaze.services.containment import resolve_contained_twin


def owning_scan_root(source_path: str, scan_roots: Sequence[str]) -> Path | None:
    """The scan root the agent will resolve ``source_path`` under, or ``None`` when no root contains it."""
    try:
        _, root = resolve_contained_twin(source_path, list(scan_roots))
    except (ValueError, OSError):
        return None
    return root


def display_destination(source_path: str, proposed_path: str | None, proposed_filename: str, scan_roots: Sequence[str]) -> str:
    """``<owning root>/<folder>/<name>``; an in-place rename (no folder) keeps the source's own directory.

    Falls back to the relative ``<folder>/<name>`` the agent would join when no root is known.
    """
    if not proposed_path:
        return str(Path(source_path).parent / proposed_filename)
    root = owning_scan_root(source_path, scan_roots)
    if root is None:
        return f"{proposed_path}/{proposed_filename}"
    return str(root / proposed_path / proposed_filename)
