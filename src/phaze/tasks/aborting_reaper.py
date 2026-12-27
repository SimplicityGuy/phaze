"""Control-side SAQ cron: reap job rows stuck forever in ``status='aborting'`` (phaze-e57w).

CONTROL-ONLY (D-03, the control-vs-agent DB boundary). Like :mod:`phaze.tasks.scan_reaper`
this needs PostgreSQL via ``ctx["async_session"]`` and MUST NEVER be imported or registered by
``phaze.tasks.agent_worker`` or anything under ``phaze.tasks._shared`` (the agent path is
deliberately Postgres-free -- ``tests/shared/core/test_task_split.py`` enforces this).

WHY THIS EXISTS
---------------
SAQ's sweeper aborts a stuck job by moving it to ``status='aborting'`` and then waiting for the
worker that owns it to finalize the abort (``finish(ABORTED)``). When that worker is gone -- or
never actually ran the job (a claimed-but-buffered row, spike phaze-qmc2.1) -- NOTHING ever
completes the ``aborting -> aborted`` transition and the row sticks in ``aborting`` forever.

That zombie is not merely cosmetic. ``apply_deterministic_key`` stamps every file-keyed job
``key = '<function>:<file_id>'`` (e.g. ``process_file:<file_id>``), and SAQ's ``_enqueue`` upsert only overwrites a conflicting
key whose status is in ``('aborted','complete','failed')`` (saq/queue/postgres.py). ``'aborting'``
is NOT in that allowlist, so while the zombie holds the key EVERY re-enqueue of that file collapses
to a ``None`` return -- the file is silently un-requeueable by any path, including the recovery CLI
(phaze-e57w observation, confirmed at the SQL level in spike phaze-qmc2.1).

WHAT IT DOES
------------
Deletes rows in ``status='aborting'`` whose frozen ``started`` timestamp is older than that ROW's
OWN job timeout plus ``aborting_reap_slack_seconds`` (default 300s). DELETE (rather than a move to
``aborted``) is the cleanest release: it removes the key entirely, so the next enqueue INSERTs
fresh. This mirrors the manual remediation Robert approved on 2026-07-19 (DELETE scoped by exact
key AND ``status='aborting'`` in a transaction).

The statement and its four load-bearing guards (age on the frozen ``started``, a per-row bound
from the row's own ``timeout``, ``timeout: 0`` rows excluded, and a status CAS in the DELETE) live
ONCE in :mod:`phaze.tasks._saq_reap`, shared with the sibling ``'active'`` reaper
(:mod:`phaze.tasks.active_reaper`, phaze-o0n6), so a fix to one reaper can never silently miss the
other; this module supplies only the status and the slack. The CAS matters most here: a job that is
genuinely mid-abort (a live worker about to call ``finish(ABORTED)``) must not be stolen, so the slack
must stay well above the ~5s SAQ's sweeper waits for a live worker's ``finish(ABORTED)`` to land
(phaze-lqkz).

Degrade-safe: the whole statement runs in a SAVEPOINT; a missing/unreadable ``saq_jobs`` table (or
a malformed blob) rolls the nested scope back alone and returns ``reaped=0``.
A reaper hiccup must never abort a controller cron tick. That handler is deliberately broad;
see :mod:`phaze.tasks._saq_reap` for why narrowing it would break the contract it implements.
"""

from __future__ import annotations

from typing import Any

import structlog

from phaze.config import get_settings
from phaze.runtime_config import effective_settings
from phaze.tasks._saq_reap import REAP_STRANDED_SQL, SAQ_DEFAULT_TIMEOUT_SECONDS


logger = structlog.get_logger(__name__)


# The shared stranded-row DELETE (see :mod:`phaze.tasks._saq_reap`). Aliased under a module-local
# name so this module's degrade test can monkeypatch it without touching the sibling's.
_REAP_ABORTING_SQL = REAP_STRANDED_SQL


async def reap_stuck_aborting_jobs(ctx: dict[str, Any]) -> dict[str, int]:
    """Delete ``saq_jobs`` rows stuck in ``status='aborting'`` past their OWN job timeout + slack.

    Releases each reaped row's deterministic key so the underlying file becomes re-queueable
    through the normal recovery path. Returns ``{"reaped": N}`` (0 when nothing is stuck). Never
    raises: a degraded read/parse rolls back the SAVEPOINT alone and returns ``reaped=0``.
    """
    slack = effective_settings(get_settings()).aborting_reap_slack_seconds

    async with ctx["async_session"]() as session:
        try:
            async with session.begin_nested():
                result = await session.execute(
                    _REAP_ABORTING_SQL,
                    {"status": "aborting", "slack_seconds": slack, "default_timeout_seconds": SAQ_DEFAULT_TIMEOUT_SECONDS},
                )
                reaped_keys = [row[0] for row in result.fetchall()]
        except Exception:
            logger.warning("aborting_reap_degraded: saq_jobs delete failed (pre-migration env?)", exc_info=True)
            return {"reaped": 0}
        await session.commit()

    if reaped_keys:
        # Loud + explicit: name every freed key so an operator can see exactly which files were
        # un-blocked (the epic's "say so rather than going quiet" rule). These files are now
        # eligible for the normal recovery path again.
        logger.warning(
            "aborting zombies reaped: deterministic keys released",
            reaped=len(reaped_keys),
            slack_seconds=slack,
            keys=reaped_keys,
        )

    return {"reaped": len(reaped_keys)}
