"""Off-request review queue counts, sharing the stage pages' authoritative queries."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import structlog

from phaze.services.dedup import count_duplicate_groups
from phaze.services.execution_dispatch import ReadyCandidates, count_ready, read_ready_candidates
from phaze.services.junk_review_page import count_open_groups
from phaze.services.proposal_queries import get_proposal_stats


logger = structlog.get_logger(__name__)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


_REVIEW_TTL_SECONDS = 4.0
# Three missed refresh intervals make a stalled/hung refresher observable, while retaining last-good values.
_REVIEW_MAX_AGE_SECONDS = 3 * _REVIEW_TTL_SECONDS
_review_cache: dict[str, int] = {"reviewPending": 0, "reviewDedupe": 0, "reviewJunk": 0, "executeReady": 0}
_review_cache_measured_at = 0.0
_review_cache_available = False
# Raised by both note_ functions. A refresh that started before a decision must not overwrite what the decision noted (phaze-z4o10).
_noted_generation = 0
_CONSISTENT_READ_TRIES = 3


class InconsistentReviewReadError(RuntimeError):
    """The pending count kept moving while the refresher read the rest: no consistent pair could be measured."""


def get_cached_review_counts() -> dict[str, int]:
    """Copy last-good values; unknown before measurement, after failure, or after three missed intervals."""
    known = _review_cache_available and _review_cache_measured_at > 0 and time.monotonic() - _review_cache_measured_at <= _REVIEW_MAX_AGE_SECONDS
    return {**_review_cache, "reviewCountsKnown": int(known)}


async def _read_review_counts(session: AsyncSession) -> tuple[dict[str, int], ReadyCandidates]:
    """The session half: every database read, ending before any CPU work or hand-back to the event loop.

    The pending count and the ready candidates are read in separate statements, so a decision committing between them gave
    the rail a pair that never existed (pending from before, ready from after). Pending is read again after the candidates;
    when it moved, the reads start over, up to ``_CONSISTENT_READ_TRIES`` times, then the refresh fails and the cache keeps
    its last good values (phaze-z4o10).
    """
    for _ in range(_CONSISTENT_READ_TRIES):
        async with session.begin_nested():
            pending = (await get_proposal_stats(session)).pending
            dedupe = await count_duplicate_groups(session)
            junk = await count_open_groups(session)
            candidates = await read_ready_candidates(session)
            pending_after = (await get_proposal_stats(session)).pending
        if pending_after == pending:
            return {"reviewPending": int(pending), "reviewDedupe": int(dedupe), "reviewJunk": int(junk)}, candidates
    raise InconsistentReviewReadError(f"pending moved on each of {_CONSISTENT_READ_TRIES} reads")


async def refresh_review_counts() -> dict[str, int]:
    """Refresh atomically off-request, retaining last-good counts while marking failures unknown.

    A read that never settled (:class:`InconsistentReviewReadError`) is not a failure: the cache is left as it was.
    """
    global _review_cache, _review_cache_measured_at, _review_cache_available
    started_at_generation = _noted_generation
    from phaze.database import async_session  # noqa: PLC0415 -- call-time factory keeps the cache testable and independent of request sessions

    try:
        async with async_session() as session:
            counts, candidates = await _read_review_counts(session)
        # The connection is back in the pool before the rules loop hands the event loop back (phaze-ejxke).
        computed = {**counts, "executeReady": await count_ready(candidates)}
    except InconsistentReviewReadError:
        # Busy is not broken: pending moves often while proposals are generated. Keep the last good cache and its
        # measured_at, so a lasting streak turns unknown by the age limit; a cache never measured stays unknown.
        logger.debug("review counts: pending kept moving, keeping the last good counts")
        return dict(_review_cache)
    except Exception:
        _review_cache_available = False
        raise
    if _noted_generation != started_at_generation:
        # A decision noted its live counts while this read was in flight: they are newer than what was read, so they win.
        computed = {**computed, "reviewPending": _review_cache["reviewPending"], "executeReady": _review_cache["executeReady"]}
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
    global _noted_generation
    _noted_generation += 1
    _review_cache["reviewPending"] = int(pending)


async def read_live_execute_ready(session: AsyncSession) -> int:
    """Execute's ready count read now, by the rule the poll's cache uses: ``read_ready_candidates`` then ``count_ready``.

    Approving, undoing or bulk-approving a proposal moves it in or out of the ready set, so the decision's own counts
    refresh reads it live instead of waiting up to one TTL for the refresher (phaze-z4o10). The connection is released
    by the caller's session; the rules loop needs none.
    """
    async with session.begin_nested():
        candidates = await read_ready_candidates(session)
    return await count_ready(candidates)


def note_execute_ready(ready: int) -> None:
    """Fold a live ready count into the rail's cache, beside :func:`note_review_pending` (phaze-z4o10).

    Same rule as there: only the value changes, and a cache that is unknown stays unknown.
    """
    global _noted_generation
    _noted_generation += 1
    _review_cache["executeReady"] = int(ready)
