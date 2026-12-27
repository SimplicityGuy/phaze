"""Off-request review queue counts, sharing the stage pages' authoritative queries."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from phaze.services.dedup import count_duplicate_groups
from phaze.services.execution_dispatch import ReadyCandidates, count_ready, read_ready_candidates
from phaze.services.junk_review_page import count_open_groups
from phaze.services.proposal_queries import get_proposal_stats


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


_REVIEW_TTL_SECONDS = 4.0
# Three missed refresh intervals make a stalled/hung refresher observable, while retaining last-good values.
_REVIEW_MAX_AGE_SECONDS = 3 * _REVIEW_TTL_SECONDS
_review_cache: dict[str, int] = {"reviewPending": 0, "reviewDedupe": 0, "reviewJunk": 0, "executeReady": 0}
_review_cache_measured_at = 0.0
_review_cache_available = False


def get_cached_review_counts() -> dict[str, int]:
    """Copy last-good values; unknown before measurement, after failure, or after three missed intervals."""
    known = _review_cache_available and _review_cache_measured_at > 0 and time.monotonic() - _review_cache_measured_at <= _REVIEW_MAX_AGE_SECONDS
    return {**_review_cache, "reviewCountsKnown": int(known)}


async def _read_review_counts(session: AsyncSession) -> tuple[dict[str, int], ReadyCandidates]:
    """The session half: every database read, ending before any CPU work or hand-back to the event loop."""
    async with session.begin_nested():
        pending = (await get_proposal_stats(session)).pending
        dedupe = await count_duplicate_groups(session)
        junk = await count_open_groups(session)
        candidates = await read_ready_candidates(session)
    return {"reviewPending": int(pending), "reviewDedupe": int(dedupe), "reviewJunk": int(junk)}, candidates


async def refresh_review_counts() -> dict[str, int]:
    """Refresh atomically off-request, retaining last-good counts while marking failures unknown."""
    global _review_cache, _review_cache_measured_at, _review_cache_available
    from phaze.database import async_session  # noqa: PLC0415 -- call-time factory keeps the cache testable and independent of request sessions

    try:
        async with async_session() as session:
            counts, candidates = await _read_review_counts(session)
        # The connection is back in the pool before the rules loop hands the event loop back (phaze-ejxke).
        computed = {**counts, "executeReady": await count_ready(candidates)}
    except Exception:
        _review_cache_available = False
        raise
    _review_cache = computed
    _review_cache_measured_at = time.monotonic()
    _review_cache_available = True
    return dict(computed)


def note_review_pending(pending: int) -> None:
    """Fold a live pending-proposal count, read on request, into the rail's cache (phaze-3n885).

    The Changes Review counts refresh reads the same number this cache holds as ``reviewPending``
    (``ProposalStatus.PENDING`` rows) right after an approve, reject, undo or edit. Storing it here means the next
    5 s poll shows that number instead of the one measured before the decision, for up to one TTL.
    Only the value changes: a cache that is unknown (never measured, last refresh failed, or stale)
    stays unknown, because one count is not the measurement of all four.
    """
    _review_cache["reviewPending"] = int(pending)
