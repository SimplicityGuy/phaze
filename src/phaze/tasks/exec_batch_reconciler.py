"""Control-side SAQ cron: release proposals a dead Execute batch left in EXECUTING (phaze-o63kv, review R1 F3).

CONTROL-ONLY (Phase 26 D-03 / control-vs-agent DB boundary): needs ``ctx["async_session"]`` and
``ctx["redis"]``, both wired in ``phaze.tasks.controller.startup``. Never imported or registered by
``phaze.tasks.agent_worker`` or anything under ``phaze.tasks._shared``.

The rule itself lives in :func:`phaze.services.execution_cancel.reconcile_stranded_batches`: a batch is
over when its ``exec:`` hash is gone (or terminal) AND none of its ``execute_approved_batch`` jobs is
live by SAQ's own liveness (queued; or active and heartbeating; or stuck but still retryable). A queued
or stuck-but-retryable job whose owning agent is gone (silent 1800 s, revoked, never seen, or no row) is not
live: only a worker of its own queue would ever run it again, so it is deleted as the rows are released
(phaze-9sftf.6). It enqueues nothing: released rows wait, APPROVED, for the operator's next Execute.

A cron hiccup must never abort the tick, so the whole pass is wrapped (the reapers' rule, ``_saq_reap``).
"""

from __future__ import annotations

from typing import Any

import structlog

from phaze.services.execution_cancel import reconcile_stranded_batches


logger = structlog.get_logger(__name__)


async def reconcile_stranded_exec_batches(ctx: dict[str, Any]) -> dict[str, int]:
    """Release the EXECUTING rows of every Execute batch that is provably over. Returns the service's totals."""
    try:
        async with ctx["async_session"]() as session:
            return await reconcile_stranded_batches(session, ctx["redis"])
    except Exception:  # never raise out of a cron tick
        logger.warning("exec reconcile: pass failed; nothing released this tick", exc_info=True)
        return {"batches": 0, "released": 0, "started": 0}
