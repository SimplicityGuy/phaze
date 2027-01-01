"""Read model and card formatting for the Dedupe operator workspace."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from phaze.services.bitrate import bps_to_kbps
from phaze.services.dedupe_wording import DEDUPE_WORDS
from phaze.utils.humanize import format_count


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession


logger = structlog.get_logger(__name__)


class DedupeReviewReader(Protocol):
    """Consumer-facing port for paginated duplicate-group review reads."""

    async def get_dedupe_groups(self, session: AsyncSession, *, limit: int, offset: int = 0) -> list[dict[str, Any]] | None: ...


def _format_size(num_bytes: int | None) -> str:
    if not num_bytes:
        return "unknown size"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024.0:
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} PB"


def _format_quality(file_dict: dict[str, Any]) -> str:
    size = _format_size(file_dict.get("file_size"))
    bitrate = file_dict.get("bitrate")
    if bitrate:
        return f"{bps_to_kbps(bitrate)} kbps · {size}"
    return size


def build_dupe_group_card(group: dict[str, Any]) -> dict[str, Any]:
    """Map a scored duplicate group to the keeper-select card's stable plain-dict shape."""
    canonical_id = group["canonical_id"]
    files = group["files"]
    return {
        "sha256_hash": group["sha256_hash"],
        "group_name": Path(files[0]["original_path"]).name if files else group["sha256_hash"][:12],
        "count": len(files),
        "truncated": group.get("truncated", False),
        "rationale": group.get("rationale", "highest-quality ranking"),
        # phaze-6ak0q: absent (an unscored group) reads as NOT strictly better -- never claim a quality win unproven.
        "strictly_better": bool(group.get("strictly_better", False)),
        "files": [
            {
                "id": file["id"],
                "name": Path(file["original_path"]).name,
                "path": file["original_path"],
                # phaze-8p487: the full path the file is at now; the confirm step lists every copy by it.
                "current_path": file.get("current_path") or file["original_path"],
                "quality": _format_quality(file),
                "duration": file.get("duration"),
                "tag_label": file.get("tag_label", "None"),
                "tags_read": bool(file.get("tags_read", False)),
                "keeper": file["id"] == canonical_id,
            }
            for file in files
        ],
    }


def dedupe_subcount_text(rendered: int | None, total: int) -> str:
    """Render the exact workspace subcount, including partial-page disclosure.

    ``rendered`` is ``None`` when the group read failed (phaze-c38fj): the count of what is on screen is
    then unknown, so it is a dash, never ``0``.
    """
    if rendered is None:
        return f"Showing {format_count(None)} of {format_count(total)} duplicate groups · the group list could not be read"
    if rendered >= total:
        noun = "group" if total == 1 else "groups"
        return f"{format_count(total)} duplicate {noun} · pick the keeper, others {DEDUPE_WORDS['past']}"
    return f"Showing {format_count(rendered)} of {format_count(total)} duplicate groups · pick the keeper, others {DEDUPE_WORDS['past']}"


class SqlDedupeReviewReader:
    """SQLAlchemy-backed implementation of :class:`DedupeReviewReader`."""

    def __init__(
        self,
        *,
        find_duplicate_groups_with_metadata: Callable[..., Awaitable[list[dict[str, Any]]]],
        score_group: Callable[[dict[str, Any]], Any],
    ) -> None:
        self._find_duplicate_groups_with_metadata = find_duplicate_groups_with_metadata
        self._score_group = score_group

    async def get_dedupe_groups(self, session: AsyncSession, *, limit: int, offset: int = 0) -> list[dict[str, Any]] | None:
        """One page of scored group cards, or ``None`` when the read failed.

        phaze-c38fj: ``None`` means unknown and renders as a dash. It used to be ``[]``, which the workspace
        showed as "No duplicates found" -- a claim the failed read never made.
        """
        try:
            async with session.begin_nested():
                groups = await self._find_duplicate_groups_with_metadata(session, limit=limit, offset=offset)
                cards: list[dict[str, Any]] = []
                for group in groups:
                    self._score_group(group)
                    cards.append(build_dupe_group_card(group))
                return cards
        except Exception:
            logger.warning("dedupe_groups_degraded", exc_info=True)
            return None
