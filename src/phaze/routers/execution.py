"""Execution UI router -- execute button, SSE progress, and audit log.

Phase 28 D-09 + D-11 rewrite: ``start_execution`` now fans out approved
proposals by ``FileRecord.agent_id``, chunks each group at 500, seeds the
``exec:{batch_id}`` Redis hash (D-04), and enqueues one sub-job per
(agent, chunk) via ``AgentTaskRouter.enqueue_for_agent``. ``execution_progress``
emits three SSE event types every tick (``progress``, ``agents_table``,
plus a one-shot ``dispatch_summary`` on first connect), yields a status
event on either ``complete`` or ``complete_with_errors``, and then (phaze-047gd)
a final canonical ``close`` event that the ``sse-close`` listener on the
template's ``sse-connect`` element uses to actually stop the browser's
EventSource -- htmx-ext-sse never reads ``sse-close`` from a descendant, so a
status-named close event alone (the pre-phaze-047gd markup) registers no
listener and the client auto-reconnects forever.

The application server is the sole writer of the ``exec:{batch_id}`` hash via
HSET at dispatch; HINCRBY mutations come exclusively from the Plan 28-02 POST
endpoint (``routers/agent_exec_batches.py``). Both writers use
``app.state.redis`` (decode_responses=True) so the SSE reader gets ``str``,
not ``bytes``.

phaze-a6hm.8: the per-agent rollup table (``agents_table.html``) composes
``phaze.routers.column_sort`` for its header whitelist/resolve/aria-sort
machinery, with ONE necessary adaptation documented on ``EXEC_AGENTS_SORT``
below -- this table has no backing SQL SELECT, so the actual reorder happens
in Python against the (small, whole, never-paginated) per-batch agent list
rather than via ``SortState.order_by()`` + ``paged_stmt``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
import uuid  # used at runtime: uuid.uuid4() mints the batch id, and FastAPI resolves ``batch_id: uuid.UUID`` path params

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import select
from sse_starlette.sse import EventSourceResponse
import structlog

from phaze.database import get_session
from phaze.models.agent import Agent
from phaze.models.execution import ExecutionLog
from phaze.routers.agent_exec_batches import (
    ACTIVE_DISPATCH_KEY,
    BATCH_KEY_PREFIX,
    _get_claim_dispatch_script,
    _get_promote_status_script,
    _get_release_dispatch_script,
)
from phaze.routers.column_sort import DESCENDING, SortableColumn, SortContract
from phaze.routers.response_shape import DUAL_SHAPE_RESPONSE_HEADERS, wants_fragment
from phaze.services.collision import detect_collisions
from phaze.services.cue_writer import get_recent_cue_writes
from phaze.services.execution_cancel import TERMINAL_BATCH_STATUSES, CancelOutcome, batch_job_notes, cancel_batch
from phaze.services.execution_dispatch import (
    claim_listed_selection,
    count_revoked_skipped_proposals,
    has_just_claimed_proposals,
    list_batch_proposals,
    release_unsent_proposals,
)
from phaze.services.execution_dispatch_protocol import (
    DispatchOutcome,
    DispatchOutcomeKind,
    DispatchScripts,
    dispatch_approved_batch,
)
from phaze.services.execution_queries import get_execution_log_detail, get_execution_logs_page, get_execution_stats
from phaze.services.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, MIN_PAGE_SIZE
from phaze.services.pipeline import count_proposal_pending_files
from phaze.services.review_tagwrite import get_recent_completed_tagwrite_links
from phaze.web.static import static_asset_url
from phaze.web.template_globals import register_page_name_globals, register_set_glyph_globals


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from redis.asyncio import Redis
    from redis.commands.core import AsyncScript
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.routers.column_sort import SortState
    from phaze.schemas.agent_tasks import ExecuteBatchProposalItem


logger = structlog.get_logger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
register_set_glyph_globals(templates.env)
register_page_name_globals(templates.env)
# phaze-315t: fingerprinted, cache-forever static asset URLs, registered as a Jinja global for
# every template this router renders. `execution/audit_log.html` no longer needs it directly
# (phaze-uvmcr.3 made it a content-only fragment, hosted directly by the asset links in shell.html), but the
# global stays -- harmless if unused by the current template set, and cheap insurance against a
# future template rendered through this same `templates` instance needing it.
templates.env.globals["static_url"] = static_asset_url
router = APIRouter(tags=["execution"])

# phaze-5zyv: how many consecutive empty (no exec:{batch_id} hash) SSE poll ticks to tolerate
# before the ``execution_progress`` generator gives up and emits a terminal close event. Bounds the
# otherwise-unbounded "Waiting for execution to start..." loop for empty dispatches, reaped/expired
# batches, and unknown batch ids. One tick ~= 1s, so this is roughly the grace window for a hash to
# appear before the stream self-terminates.
_MAX_EMPTY_POLLS = 5

# phaze-a6hm.5: ONE contract, declared at import time next to the handler it serves
# (column_sort.py contract rule 6). ``target`` is "#audit-content" -- the SAME host div the filter
# tabs and pager already swap into (execution/audit_log.html), so a sort click introduces no new
# swap target and no OOB fragment. "Error" stays a plain header: it is a sparsely-populated free-text
# column (most rows carry no error), so ordering by it is not a meaningful operator question the way
# ordering by status, operation, or timestamp is.
AUDIT_SORT = SortContract(
    endpoint="/audit/",
    target="#audit-content",
    columns=(
        SortableColumn(key="operation", label="Operation", expression=ExecutionLog.operation),
        SortableColumn(key="source_path", label="Old / New Path", expression=ExecutionLog.source_path),
        SortableColumn(key="sha256_verified", label="SHA256 Verified", expression=ExecutionLog.sha256_verified),
        SortableColumn(key="status", label="Status", expression=ExecutionLog.status),
        SortableColumn(key="executed_at", label="Timestamp", expression=ExecutionLog.executed_at),
    ),
    default_key="executed_at",
    default_order=DESCENDING,
)
_AUDIT_STATUSES = frozenset({"all", "pending", "in_progress", "completed", "failed"})

# phaze-a6hm.8: the per-agent rollup table's sort whitelist, declared at import time (column_sort
# rule 6) next to the handlers that serve it. UNLIKE every other table wired to this contract so
# far, ``agents_table.html`` has no backing SQL SELECT -- its rows are a Redis hash projection
# (``_agents_view_from_hash`` / ``_build_agents_view``), rebuilt whole on every SSE tick. So each
# ``expression`` here is an ``itemgetter`` over that row dict, not a SQLAlchemy column: the whitelist
# -> concrete-accessor structural guarantee (rule 2's crux -- equality lookup only, never getattr,
# never a name later turned into a column) still holds, it just resolves to a dict accessor instead
# of a column object. ``SortState.order_by()`` assumes SQL and is deliberately UNUSED for this table
# -- reordering happens via ``_sort_agents_view`` below, sorting the Python list directly. That is
# NOT the rule-1 defect (sorting rows already fetched, reordering a PAGE and presenting it as the
# whole corpus): this table is never paginated, so every render already holds the WHOLE per-batch
# agent list, and sorting it in Python sorts the true full set, not a slice of it.
#
# ``endpoint`` carries no ``batch_id`` (unlike a normal path-scoped table endpoint) because a
# SortContract is one frozen object built once at import time (rule 6) and this table's identity
# varies per execution batch. ``batch_id`` instead rides ``view_state`` like any other view
# parameter a header click must preserve (rule 4) -- which is exactly the role it plays here: the
# operator's "which batch am I sorting" is itself part of the view state, no different in kind from
# a stage lens or a page size elsewhere in this contract's other tables.
EXEC_AGENTS_SORT = SortContract(
    endpoint="/execution/agents-table",
    target="#execution-agents-table",
    columns=(
        SortableColumn(key="name", label="Agent", expression=itemgetter("name")),
        SortableColumn(key="completed", label="Completed", expression=itemgetter("completed")),
        SortableColumn(key="failed", label="Failed", expression=itemgetter("failed")),
        SortableColumn(key="total", label="Total", expression=itemgetter("total")),
    ),
    default_key="name",
)
# "Status" is deliberately NOT a sortable column: it is a derived pill (PENDING/RUNNING/COMPLETE/
# ERRORS computed from completed+failed+total in the template), not a raw stored value -- the same
# reason the pipeline.py contracts never offer their derived stage-pill columns for sorting either.


# phaze-pyv3: persist the operator's sort choice onto the batch hash ONLY if the key still exists,
# atomically. ``execution_agents_table_sort`` reads the hash (hgetall) and then writes the sort
# fields; the batch's 24h TTL can fire in the gap between those two round trips, and a plain HSET
# would then RECREATE ``exec:{batch_id}`` with just ``agents_sort``/``agents_order`` and, per Redis
# semantics, NO expiry -- leaking the key forever (the TTL is the only reaper) and feeding any
# attached SSE stream a status-less 2-field hash it renders as a phantom "running 0/0" batch that
# never terminates. The EXISTS check + HSET run in one Redis round trip so the TTL cannot interleave:
# a reaped key is left reaped (returns 0), never resurrected. Returns 1 if persisted, 0 if the key
# was already gone.
_PERSIST_SORT_IF_EXISTS_LUA = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('HSET', KEYS[1], 'agents_sort', ARGV[1], 'agents_order', ARGV[2])
return 1
"""

# Registered lazily on first use (no Redis handle at import time), cached so subsequent sort clicks
# reuse the EVALSHA fast-path. Mirrors ``agent_exec_batches._get_promote_status_script``.
_persist_sort_script: AsyncScript | None = None


def _get_persist_sort_script(redis_client: Redis) -> AsyncScript:
    """Return the cached EXISTS-guarded sort-persist script, registering it on first call."""
    global _persist_sort_script
    if _persist_sort_script is None:
        _persist_sort_script = redis_client.register_script(_PERSIST_SORT_IF_EXISTS_LUA)
    return _persist_sort_script


def _sort_agents_view(agents_view: list[dict[str, object]], sort_state: SortState) -> list[dict[str, object]]:
    """Reorder the FULL per-agent rollup by the resolved, whitelisted sort (phaze-a6hm.8).

    ``sort_state.key`` is guaranteed to name one of ``EXEC_AGENTS_SORT``'s columns (column_sort
    rule 2/3 -- :meth:`SortContract.resolve` never hands back anything else), so the lookup below can
    only ever reach an ``itemgetter`` some developer wrote down on purpose, never a name derived from
    the request. A stable sort is required so agents that tie on the chosen key keep their
    ``dispatch_summary`` order across ticks instead of visibly shuffling once a second.
    """
    column = next(column for column in sort_state.contract.columns if column.key == sort_state.key)
    return sorted(agents_view, key=column.expression, reverse=sort_state.order == DESCENDING)


def _build_agents_view(
    groups: dict[str, list[ExecuteBatchProposalItem]],
    *,
    agent_names: dict[str, str] | None = None,
) -> list[dict[str, object]]:
    """Build the per-agent rollup row list consumed by agents_table.html.

    At dispatch time (first render), every agent is at completed=0/failed=0.
    The SSE generator re-renders this view each tick from the Redis hash state.
    """
    agent_names = agent_names or {}
    return [
        {
            "agent_id": agent_id,
            "name": agent_names.get(agent_id, agent_id),
            "completed": 0,
            "failed": 0,
            "total": len(items),
        }
        for agent_id, items in groups.items()
    ]


def _dispatch_scripts() -> DispatchScripts:
    """Bundle the three Lua registration helpers for :func:`dispatch_approved_batch`.

    Resolved HERE, per call, rather than imported by the service: this module stays the single
    place that names the ``agent_exec_batches`` script helpers, and the protocol underneath stays
    drivable (and mutation-checkable) without a Redis server or an HTTP client.
    """
    return DispatchScripts(
        claim=_get_claim_dispatch_script,
        release=_get_release_dispatch_script,
        promote=_get_promote_status_script,
    )


def _render_dispatch_refused(request: Request, *, sent_back: int = 0) -> HTMLResponse:
    """The static "already in progress" alert -- the FALLBACK refusal shape, not the first choice.

    phaze-2tsw9: a refused dispatch used to render this straight into ``#apply-execute-response``
    -- the same ``hx-swap="innerHTML"`` sink the LIVE progress card already occupies -- evicting
    the running batch's only ``sse-connect`` mount, with its ``batch_id`` unrecoverable from the UI
    afterwards. The caller therefore tries ``_reattach_active_progress`` FIRST and only falls back
    here when there is no live batch to re-attach to, in which case this card is still correct.
    """
    return templates.TemplateResponse(
        request=request,
        name="execution/partials/dispatch_in_progress.html",
        context={"request": request, "sent_back": sent_back},
    )


def _render_dispatch_progress(
    request: Request,
    outcome: DispatchOutcome,
    *,
    groups: dict[str, list[ExecuteBatchProposalItem]],
    agent_names: dict[str, str],
    skipped_revoked: int,
    sent_back: int = 0,
) -> HTMLResponse:
    """First-render context for progress.html, projected from the dispatch outcome.

    phaze-a6hm.8: a fresh dispatch has no operator sort choice yet, so resolve() with
    sort=None/order=None -- degrades to the contract's default (rule 3), exactly like every other
    table's unvisited state.
    """
    sort_state = EXEC_AGENTS_SORT.resolve(view_state={"batch_id": str(outcome.batch_id)})
    return templates.TemplateResponse(
        request=request,
        name="execution/partials/progress.html",
        context={
            "request": request,
            "batch_id": str(outcome.batch_id),
            "skipped_revoked": skipped_revoked,
            # phaze-ys1oo: rows this start sent back to review, said on the card a plain form post also gets.
            "sent_back": sent_back,
            "total": outcome.total,
            "completed": 0,
            # phaze-kxsb: undispatched proposals (chunks that failed to enqueue) are surfaced as
            # failed at first render, and the status is already terminal when NOTHING landed.
            "failed": outcome.undispatched,
            "subjobs_expected": outcome.subjobs_expected,
            "agents": _sort_agents_view(_build_agents_view(groups, agent_names=agent_names), sort_state),
            "sort": sort_state,
            "status": outcome.status,
        },
    )


# phaze-np6nr: where a refused Execute lands the operator -- the Apply workspace, re-rendered from a fresh preflight, with the reason.
# ``push`` is off so a reload of the page does not show the notice again.
_REFUSED_LOCATION = {"path": "/s/apply", "target": "#stage-workspace", "swap": "innerHTML", "push": "false"}
_REFUSED_TEXT = {
    "changed": "The approved moves changed after this list was shown. Nothing was moved. Open Execute, check the list and press Execute again.",
    "started": "These moves have already been started by another Execute. This request started nothing new.",
}
_LISTED_TOTAL_DIGITS = 9
# phaze-kpvij: where a start that sent work lands the operator. ``push`` is off for the same reason as above: the
# one-shot values (which batch this press started, how many it skipped) must not come back on a reload.
_STARTED_LOCATION = {"path": "/s/apply", "target": "#stage-workspace", "swap": "innerHTML", "push": "false"}


def _listed_total(raw: str | None) -> int | None:
    """The count the confirm button showed, for display only. Anything but a plain number of at most nine digits is dropped."""
    if raw is None or not raw.isascii() or not raw.isdigit() or len(raw) > _LISTED_TOTAL_DIGITS:
        return None
    return int(raw)


async def _refuse_unlisted_claim(request: Request, session: AsyncSession, listed_total: str | None) -> HTMLResponse:
    """Answer an Execute whose selection is no longer the listed one (phaze-np6nr). The claim is already rolled back.

    A batch already running comes first: a repeat click, or a second tab, puts the operator back on its
    card (phaze-2tsw9), never on a "nothing was moved" message over moves that are under way. With no
    batch in Redis but a claim made just now (``has_just_claimed_proposals``), another click has claimed
    the rows and not seeded its batch yet, so the answer says they have started. Otherwise the list
    changed: the Apply workspace is re-rendered from a fresh preflight with the old and new counts, and
    the operator confirms again. A caller that is not htmx gets 409 and the same sentence for its kind.
    """
    reattached = await _reattach_active_progress(request, request.app.state.redis, session=session, refused=True)
    if reattached is not None:
        return reattached
    kind = "started" if await has_just_claimed_proposals(session) else "changed"
    if not wants_fragment(request):
        return HTMLResponse(_REFUSED_TEXT[kind], status_code=409)
    values = {"execute_refused": kind}
    was = _listed_total(listed_total)
    if was is not None:
        values["was"] = str(was)
    return HTMLResponse("", headers={"HX-Location": json.dumps({**_REFUSED_LOCATION, "values": values})})


@router.post("/execution/start", response_class=HTMLResponse, description="Dispatch approved proposals as per-agent SAQ sub-jobs.")
async def start_execution(
    request: Request,
    session: AsyncSession = Depends(get_session),
    selection_version: Annotated[str | None, Form()] = None,
    listed_total: Annotated[str | None, Form()] = None,
) -> HTMLResponse:
    """Dispatch approved proposals as per-agent SAQ sub-jobs (Phase 28 D-09).

    This handler owns the DATABASE and TRANSPORT halves only: the collision pre-check, the
    claim + revoked-agent read, the per-agent display-name query, the explicit pre-dispatch
    commit, the release of claimed rows that never reached the broker, and the response selection. The stateful Redis/enqueue protocol that follows the
    commit lives in :mod:`phaze.services.execution_dispatch_protocol` (phaze-1i0h6.5) -- seed,
    claim, enqueue, reconcile, in that order, for the incident reasons documented there.

    Sequence:
      1. Pre-check collisions -- fires before any grouping, but (phaze-p46n4) the
         collision key is already agent-scoped (``FileRecord.agent_id`` is the
         first component of ``_dest_key_columns``) and ``detect_collisions``
         excludes revoked-agent proposals, matching step 2's population exactly.
      2. CLAIM (phaze-jm3z5): one conditional UPDATE moves every APPROVED proposal on a
         non-revoked agent to EXECUTING and stamps ``exec_batch_id`` with this dispatch's batch id,
         returning the claimed rows grouped by ``FileRecord.agent_id``
         (services/execution_dispatch.py). Undo, edit and reject refuse an EXECUTING row, so the
         payload frozen into the queued job can no longer diverge from the row (review R1 F1).
         phaze-np6nr: only while the selection still has the ``selection_version`` the confirm
         dialog posted (``claim_listed_selection``), checked and claimed in one transaction. Any
         other version, or none, rolls back with nothing claimed and before any Redis I/O, and
         the operator is shown the current list (``_refuse_unlisted_claim``).
      3. Resolve per-agent display names (so the table + dispatch_summary render the
         human-readable name, not just the slug). We re-query Agent rows because the
         grouping service returns wire-format items only.
      4. Commit the claim, before any Redis/broker I/O: the agent's report must find the row
         EXECUTING, and no transaction may sit open across the enqueue loop.
      5. Run the dispatch protocol (which emits the D-11 dispatch log); render from its
         typed outcome. The protocol hands back, through ``release_unsent``, every claimed row
         whose job provably never reached the broker -- a refused start, a failed or never-reached
         chunk -- and those go back to APPROVED with ``exec_batch_id`` cleared. A chunk whose
         enqueue was ambiguous stays EXECUTING: its job may exist.
      6. phaze-kpvij (review R2 F1): an htmx start that sent work answers with ``HX-Location`` to a fresh
         Apply workspace naming the batch (``started``), so the page reads the selection again and stops
         offering what was just sent. Any other caller, and every refusal, still gets a body.
    """
    # 1. Pre-check collision -- collision_block short-circuits dispatch. Revoked-agent proposals
    # are excluded here too (phaze-p46n4), so this gate's population matches step 2's exactly.
    collisions = await detect_collisions(session)
    if collisions:
        return templates.TemplateResponse(
            request=request,
            name="execution/partials/collision_block.html",
            context={"request": request, "collisions": collisions},
        )

    # 2. Claim + group (revoked agents are not claimed), and count what the revoked filter left behind.
    batch_id = uuid.uuid4()
    claim = await claim_listed_selection(session, batch_id, selection_version)
    if claim is None:
        await session.rollback()
        return await _refuse_unlisted_claim(request, session, listed_total)
    # phaze-ys1oo: the claim also sent every listed row it could not confirm still has the approved content back to review; that is committed
    # with the claim below.
    groups, sent_back = claim.groups, claim.sent_back
    skipped_revoked = await count_revoked_skipped_proposals(session)

    # 3. Per-agent display names.
    agent_names: dict[str, str] = {}
    if groups:
        result = await session.execute(select(Agent.id, Agent.name).where(Agent.id.in_(groups.keys())))
        agent_names = {row.id: row.name for row in result.all()}

    # 4. phaze-266lc: commit BEFORE the Redis (seed/claim) work and the per-(agent, chunk) SAQ
    # enqueue loop, which spans many suspension points and real wall time on a large approved set,
    # rather than sitting idle-in-transaction across it -- the same phaze-1v37 pool-drain class fixed
    # at the other request-scoped-session sites (agent_analysis.py phaze-7jfgi, tags.py phaze-7bjjj).
    # phaze-jm3z5: this commit is now also what makes the claim durable before any job exists. The
    # dispatch protocol takes no session at all; the only database write after this point is the
    # release callback, which runs in its own short transaction.
    await session.commit()
    if not groups and sent_back:
        # phaze-ys1oo: nothing to move, only files sent back to review. The Apply workspace is read again and says how many.
        if not wants_fragment(request):
            return HTMLResponse(f"Nothing was moved. Sent back to review: {sent_back} (the approved content could not be confirmed).")
        return HTMLResponse("", headers={"HX-Location": json.dumps({**_STARTED_LOCATION, "values": {"sent_back": str(sent_back)}})})

    async def _release(proposal_ids: frozenset[uuid.UUID]) -> None:
        released = await release_unsent_proposals(session, batch_id, proposal_ids)
        logger.warning(
            "dispatch: released %d of %d claimed proposals whose job never reached the broker batch_id=%s", released, len(proposal_ids), batch_id
        )

    # 5. Seed -> claim -> enqueue -> reconcile, then pick the response shape from the outcome.
    redis_client = request.app.state.redis
    outcome = await dispatch_approved_batch(
        redis_client=redis_client,
        task_router=request.app.state.task_router,
        groups=groups,
        agent_names=agent_names,
        scripts=_dispatch_scripts(),
        batch_id=batch_id,
        release_unsent=_release,
    )
    if outcome.kind is DispatchOutcomeKind.REFUSED:
        # phaze-ys1oo: the send-back was committed with the claim, so a refused start still says how many went back.
        reattached = await _reattach_active_progress(request, redis_client, session=session, refused=True, sent_back=sent_back)
        return reattached if reattached is not None else _render_dispatch_refused(request, sent_back=sent_back)
    if outcome.kind is DispatchOutcomeKind.EMPTY:
        # phaze-jm3z5: a repeat click while a batch runs used to re-select that batch's still-APPROVED
        # rows and be REFUSED by the sentinel, which re-attached to the live card (phaze-2tsw9). Those
        # rows are now EXECUTING, so the repeat claims nothing and lands here instead -- and the empty
        # card would evict the running batch's only sse-connect mount, the exact incident phaze-2tsw9
        # fixed. Re-attach first; the empty card is right only when no batch is running.
        reattached = await _reattach_active_progress(request, redis_client, session=session, refused=True, sent_back=sent_back)
        if reattached is not None:
            return reattached

    # phaze-kpvij (review R2 F1): a start that sent work lands the operator on a fresh Apply workspace, the way cancel
    # does, so the header, the Execute button and the move list are read again and show the batch, not the list just sent.
    if wants_fragment(request) and outcome.kind in (DispatchOutcomeKind.STARTED, DispatchOutcomeKind.PARTIAL):
        values = {"started": str(outcome.batch_id)}
        if skipped_revoked:
            values["skipped_revoked"] = str(skipped_revoked)
        if sent_back:
            values["sent_back"] = str(sent_back)
        return HTMLResponse("", headers={"HX-Location": json.dumps({**_STARTED_LOCATION, "values": values})})

    # The D-11 dispatch INFO line is NOT emitted here: dispatch logging moved with the protocol
    # (phaze-1i0h6.5), so it comes from ``phaze.services.execution_dispatch_protocol`` and fires
    # for every non-HTTP caller too. See ``_dispatched`` there before reaching for it in this file.
    return _render_dispatch_progress(
        request,
        outcome,
        groups=groups,
        agent_names=agent_names,
        skipped_revoked=skipped_revoked,
        sent_back=sent_back,
    )


# phaze-o63kv: where a cancel lands the operator -- the Apply workspace, re-rendered fresh, so it shows no
# running batch, the released proposals back under Approved, and a live EXECUTE APPROVED button.
# phaze-kpvij (review R1 F7): it carries one fixed word saying what the cancel did, read back by the workspace
# (``routers/shell/stage_context``), and ``push`` is off so a reload does not repeat it.
_CANCEL_LOCATION = {"path": "/s/apply", "target": "#stage-workspace", "swap": "innerHTML", "push": "false"}


def cancel_result(outcome: CancelOutcome) -> str:
    """What a cancel did, as one of the fixed words the Apply workspace knows (``CANCEL_RESULTS``).

    ``cancelled``: the batch was running and is now cancelled. ``finished``: nothing was marked, nothing
    returned to Approved and nothing is still moving -- the batch had already ended, so nothing was
    cancelled. ``released``: nothing was marked (the batch had ended, or its record had expired) but
    proposals it still held were returned to Approved or are still moving, so something did happen.
    ``waiting`` (phaze-d3m3b): a running job of the batch cannot be read, so the files it holds go back only once it
    has not changed for 30 minutes; the operator is told so, whatever else the cancel did.
    """
    if outcome.unreadable_running:
        return "waiting"
    if outcome.marked:
        return "cancelled"
    if outcome.released or outcome.still_moving:
        return "released"
    return "finished"


@router.post(
    "/execution/batches/{batch_id}/cancel",
    response_class=HTMLResponse,
    description="Cancel an Execute batch: start no new file, release the lock, return unstarted proposals to Approved.",
)
async def cancel_execution_batch(request: Request, batch_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    """Cancel ``batch_id`` (review R1 F3): no route used to cancel a batch, and a dead one held the lock for 24 hours.

    Semantics are "start no new file": queued jobs are aborted, every proposal no job has started goes
    back to Approved, and the lock is released so the next Execute dispatches. A file whose move has
    already begun finishes and is reported as usual; the job's later proposals are refused by the
    agent's claim check. :mod:`phaze.services.execution_cancel` holds the protocol and its reasons.

    Idempotent: cancelling a finished or already-cancelled batch changes nothing, and says so
    (:func:`cancel_result`). An htmx request is sent back to the Apply workspace (``HX-Location``, with
    that one fixed word); the body is the outcome, for anything else.
    The confirm dialog that posts here lives on the batch card (``execution/partials/progress.html``).
    """
    outcome = await cancel_batch(session=session, redis_client=request.app.state.redis, task_router=request.app.state.task_router, batch_id=batch_id)
    result = cancel_result(outcome)
    headers = {"HX-Location": json.dumps({**_CANCEL_LOCATION, "values": {"cancel": result}})} if wants_fragment(request) else None
    return templates.TemplateResponse(
        request=request,
        name="execution/partials/batch_cancelled.html",
        context={"request": request, "outcome": outcome, "result": result},
        headers=headers,
    )


def _coerce_int(value: object, default: int = 0) -> int:
    """Best-effort int() coercion for object-typed values (dispatch_summary / Redis hash)."""
    if value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def _agents_view_from_hash(
    data: dict[str, str],
    dispatch_summary: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Project the Redis hash + dispatch_summary into per-agent rollup rows.

    Iterates the agents in dispatch_summary order so re-renders stay stable.
    """
    rows: list[dict[str, object]] = []
    for item in dispatch_summary:
        agent_id = str(item.get("agent_id", ""))
        fallback_total = _coerce_int(item.get("total"), 0)
        rows.append(
            {
                "agent_id": agent_id,
                "name": item.get("name", agent_id),
                "completed": _coerce_int(data.get(f"agent:{agent_id}:completed"), 0),
                "failed": _coerce_int(data.get(f"agent:{agent_id}:failed"), 0),
                "total": _coerce_int(data.get(f"agent:{agent_id}:total"), fallback_total),
            }
        )
    return rows


async def _hgetall_or_empty(redis_client: Redis, key: str) -> dict[str, str]:
    """HGETALL ``key``, degrading a wrong-key-type reply to the empty state (phaze-c3j0).

    Belt to the ``uuid.UUID`` parameter typing's braces. With the namespace split and the typed
    parameter there is no longer a spelling of ``batch_id`` that can name a non-hash key, but this
    is a read on the operator's live progress view: if some future key ever collides again, the
    right failure is the empty-state render / terminal SSE close both call sites already handle for
    a reaped batch -- not a 500 for one caller and a silently dead stream for the other.
    """
    try:
        # The shared client is wired with decode_responses=True (main.lifespan, Phase 26 D-27), so
        # this really is str->str; redis-py's own type is the undecoded union.
        data: dict[str, str] = await redis_client.hgetall(key)  # type: ignore[assignment]
    except ResponseError:
        logger.warning("execution progress: %s is not a hash -- rendering the empty state", key)
        return {}
    return data


def _started_at(raw: str | None) -> datetime | None:
    """The batch hash's ``started_at`` (ISO 8601, written by the dispatch seed) as a datetime, or ``None`` if absent or unreadable."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


async def load_active_batch_context(
    redis_client: Redis, session: AsyncSession | None = None, *, batch_id: uuid.UUID | None = None
) -> dict[str, object] | None:
    """The template context for the CURRENTLY RUNNING batch's card, or ``None`` if there isn't one.

    Shared by every surface that shows an in-flight batch: a refused ``POST /execution/start``
    (:func:`_reattach_active_progress`) and the Apply workspace on page load (phaze-4hhli), so the
    two cannot disagree about whether a batch is running. Never raises on a Redis fault or a
    reaped hash: both read as "no batch".

    phaze-kpvij: ``batch_id`` asks for one batch by id, for the Apply workspace right after a start or
    right after the batch ended. A batch that has ENDED (its hash exists and is terminal) is returned
    even though it no longer holds the lock, so its final counts stay on the page. Any other id, a
    reaped one or one that is running but is not the lock holder, is ignored and the running batch,
    if any, is returned as usual. The id is only ever a key to look up, so an id naming nothing
    shows nothing.

    With a ``session`` the context also names the proposals the batch has claimed
    (``batch_proposals``, capped, with ``batch_proposals_total``).
    """
    try:
        # The shared client is wired with decode_responses=True (main.lifespan, Phase 26 D-27), so this
        # really is str | None; redis-py's own stub types GET as the undecoded union.
        active_batch_id: str | None = await redis_client.get(ACTIVE_DISPATCH_KEY)  # type: ignore[assignment]
    except RedisError:
        logger.warning("execution: could not read %s -- rendering as no active batch", ACTIVE_DISPATCH_KEY)
        return None
    if batch_id is not None and str(batch_id) != active_batch_id:
        ended = await _hgetall_or_empty(redis_client, f"{BATCH_KEY_PREFIX}{batch_id}")
        if ended.get("status") in TERMINAL_BATCH_STATUSES:
            return await _batch_card_context(str(batch_id), ended, session)
    if not active_batch_id:
        return None
    data = await _hgetall_or_empty(redis_client, f"{BATCH_KEY_PREFIX}{active_batch_id}")
    if not data:
        return None
    return await _batch_card_context(active_batch_id, data, session)


async def _batch_card_context(active_batch_id: str, data: dict[str, str], session: AsyncSession | None) -> dict[str, object]:
    """Project one batch hash into the context ``active_batch.html`` / ``progress.html`` render from."""
    try:
        dispatch_summary: list[dict[str, object]] = json.loads(data.get("dispatch_summary", "[]"))
    except json.JSONDecodeError:
        dispatch_summary = []

    sort_state = EXEC_AGENTS_SORT.resolve(
        sort=data.get("agents_sort"),
        order=data.get("agents_order"),
        view_state={"batch_id": str(active_batch_id)},
    )
    context: dict[str, object] = {
        "batch_id": str(active_batch_id),
        # skipped_revoked is a first-render-only figure (never persisted to the hash) --
        # omitted here, same as every SSE re-render already does.
        "total": int(data.get("total", 0)),
        "completed": int(data.get("completed", 0)),
        "failed": int(data.get("failed", 0)),
        "subjobs_expected": int(data.get("subjobs_expected", 0)),
        "agents": _sort_agents_view(_agents_view_from_hash(data, dispatch_summary), sort_state),
        "sort": sort_state,
        # phaze-d3m3b: a hash without a status is not running: unknown never reads as running.
        "status": data.get("status") or "unknown",
        "stopped_reason": data.get("stopped_reason", ""),
        "job_notes": [],
        # phaze-kpvij (review R2 F13): when the batch began, so one that never finishes does not look like one begun a second ago.
        "started_at": _started_at(data.get("started_at")),
        # The card is describing a batch that already exists: its heading must not claim a dispatch
        # happened now, and must not be overwritten by the SSE ``dispatch_summary`` event.
        "reattached": True,
        "batch_proposals": [],
        "batch_proposals_total": 0,
    }
    try:
        batch_uuid: uuid.UUID | None = uuid.UUID(str(active_batch_id))
    except ValueError:
        batch_uuid = None
    if session is not None and batch_uuid is not None:
        rows, total = await list_batch_proposals(session, batch_uuid)
        context["batch_proposals"] = rows
        context["batch_proposals_total"] = total
        if context["status"] == "running":
            context["job_notes"] = await batch_job_notes(session, batch_uuid)
    return context


async def _reattach_active_progress(
    request: Request, redis_client: Redis, *, session: AsyncSession | None = None, refused: bool = False, sent_back: int = 0
) -> HTMLResponse | None:
    """Re-render ``progress.html`` for the CURRENTLY RUNNING batch, or ``None`` if there isn't one.

    phaze-2tsw9: a refused dispatch (the ``exec:active`` sentinel already held) used to render the
    static ``dispatch_in_progress.html`` alert straight into ``#apply-execute-response`` -- the same
    ``hx-swap="innerHTML"`` sink the LIVE progress card already occupies (the button's only trigger,
    ``pipeline/partials/apply_workspace.html``, targets that one node for all three response shapes).
    That swap evicted the running batch's progress card and, with it, its only ``sse-connect``
    mount -- the batch's ``batch_id`` is not surfaced anywhere else in the UI, so there was no way to
    reattach and the operator's only remaining visibility was the audit log.

    ``ACTIVE_DISPATCH_KEY``'s VALUE *is* the running batch_id (the promote script only releases the
    sentinel ``if GET(active_key) == batch_id``), so it can be read back here and used to rebuild the
    SAME context ``start_execution``'s first render and the SSE ``agents_table`` re-sort endpoint
    already build from the ``exec:{batch_id}`` hash. Returns ``None`` (never raises) when there is no
    active batch, or the batch's hash has already reaped out from under a very tight race -- either
    way the caller falls back to the static refusal card, which is still correct in that case.

    phaze-4hhli (review R1 F2): a start that is REFUSED (``refused=True``) put "Dispatched N
    proposals" over the old batch's card, which read as though the click had dispatched something. It
    now says plainly that nothing new was dispatched, above the card, and the card's own heading
    names the batch instead of claiming a dispatch. ``session`` adds the claimed proposals' names.
    """
    context = await load_active_batch_context(redis_client, session)
    if context is None:
        return None
    return templates.TemplateResponse(
        request=request,
        name="execution/partials/active_batch.html",
        context={"request": request, "refused": refused, "sent_back": sent_back, **context},
    )


def _render_partial(request: Request, name: str, context: dict[str, object]) -> str:
    """Render a Jinja partial through FastAPI's ``Jinja2Templates`` wrapper.

    Returns the decoded HTML body. Routes the rendering through
    ``templates.TemplateResponse`` so autoescape + the project's standard
    template chain stay consistent with the rest of the app -- avoids reaching
    into ``templates.env`` directly.
    """
    response = templates.TemplateResponse(request=request, name=name, context={"request": request, **context})
    body = response.body
    if isinstance(body, memoryview):
        body = bytes(body)
    return body.decode()


@router.get("/execution/progress/{batch_id}", description="Stream SSE events with real-time execution progress from Redis.")
async def execution_progress(request: Request, batch_id: uuid.UUID) -> EventSourceResponse:
    """Stream SSE events with real-time execution progress from Redis (D-04 + D-11).

    Event sequence per poll tick (1s cadence):
      - ``dispatch_summary`` (ONCE, on first connect with non-empty hash) --
        rendered HTML of the heading line.
      - ``progress`` (every tick) -- rendered HTML of the aggregate counter row.
      - ``agents_table`` (every tick) -- rendered HTML of the per-agent table.

    On terminal status (``complete`` or ``complete_with_errors``) the generator
    yields the final ``progress`` + ``agents_table`` events for that state,
    the matching status event, then a canonical ``close`` event (phaze-047gd)
    before returning -- the ``close`` event is what the template's
    ``sse-close="close"`` listener actually reacts to; the status-named event
    alone does not close the browser's EventSource (htmx-ext-sse only reads
    ``sse-close`` from the ``sse-connect`` element, and only one listener can
    live there).

    phaze-5zyv: the ``not data`` (empty-hash) branch is bounded by
    ``_MAX_EMPTY_POLLS``. A batch that never seeds a hash (empty dispatch), one
    whose 24h TTL has elapsed, or a mistyped/stale ``batch_id`` would otherwise
    loop "Waiting for execution to start..." forever, holding the connection and
    polling Redis every second until the client disconnects. After the cap the
    generator emits a terminal ``complete`` close event and returns so the stream
    always terminates on its own.

    phaze-c3j0: ``batch_id`` is typed ``uuid.UUID``, matching the ``uuid.uuid4()`` the dispatcher
    actually mints, so FastAPI 422s a malformed id before any Redis call. That is what closes the
    key-aliasing defect: the parameter used to be a free-form ``str`` interpolated straight into
    ``exec:{batch_id}``, so the literal value ``active`` reconstructed the ``exec:active`` STRING
    sentinel and HGETALL against it raised WRONGTYPE from inside this generator -- before the first
    yield, so the stream emitted nothing at all, never the terminal close event it documents.
    """
    redis_client = request.app.state.redis
    batch_key = f"{BATCH_KEY_PREFIX}{batch_id}"

    async def event_generator() -> AsyncGenerator[dict[str, str]]:
        first_connect = True
        empty_polls = 0
        while True:
            data = await _hgetall_or_empty(redis_client, batch_key)
            if not data:
                empty_polls += 1
                if empty_polls >= _MAX_EMPTY_POLLS:
                    # No hash ever appeared (empty dispatch, reaped/expired batch, or an unknown
                    # batch_id). Close the stream with a terminal event rather than polling forever.
                    yield {
                        "event": "complete",
                        "data": 'This execution is no longer available. <a href="/s/audit" class="text-link hover:underline ml-2">View Audit Log</a>',
                    }
                    # phaze-047gd: the browser's EventSource only stops reconnecting on an
                    # sse-close-registered event; htmx-ext-sse reads sse-close exclusively from the
                    # element carrying sse-connect (progress.html), never from a descendant, so both
                    # terminal paths emit this same canonical close event for that listener to catch.
                    yield {"event": "close", "data": ""}
                    return
                yield {"event": "progress", "data": "Waiting for execution to start..."}
                await asyncio.sleep(1)
                continue

            total = int(data.get("total", 0))
            completed = int(data.get("completed", 0))
            failed = int(data.get("failed", 0))
            status = data.get("status") or "unknown"  # phaze-d3m3b: unknown never reads as running
            try:
                dispatch_summary: list[dict[str, object]] = json.loads(data.get("dispatch_summary", "[]"))
            except json.JSONDecodeError:
                dispatch_summary = []

            agents_view = _agents_view_from_hash(data, dispatch_summary)

            # phaze-a6hm.8: re-resolve the operator's sort choice every tick from the SAME hash the
            # rest of this loop already reads. ``/execution/agents-table`` (below) is the only writer
            # of ``agents_sort``/``agents_order``, and it writes ONLY whitelisted values -- but
            # resolve() re-validates them anyway (never trust a stored value either), so a hand-edited
            # or stale hash degrades to the default order rather than erroring the whole poll.
            sort_state = EXEC_AGENTS_SORT.resolve(
                sort=data.get("agents_sort"),
                order=data.get("agents_order"),
                view_state={"batch_id": str(batch_id)},
            )

            # First-connect dispatch_summary event (D-11 / UI-SPEC C1 step 2).
            if first_connect:
                first_connect = False
                summary_html = _render_partial(
                    request,
                    "execution/partials/dispatch_summary_inline.html",
                    {
                        "total": total,
                        "agents": agents_view,
                        "subjobs_expected": int(data.get("subjobs_expected", 0)),
                    },
                )
                yield {"event": "dispatch_summary", "data": summary_html}

            # Every-tick aggregate progress event (preserves Phase 25 event name).
            progress_html = _render_partial(
                request,
                "execution/partials/progress_row_inline.html",
                {"total": total, "completed": completed, "failed": failed},
            )
            yield {"event": "progress", "data": progress_html}

            # Every-tick agents_table event (UI-SPEC C2). phaze-a6hm.8: sorted by the resolved state
            # so the header's active caret/aria-sort stays correct across every re-render, not just
            # the one that followed the click.
            agents_html = _render_partial(
                request,
                "execution/partials/agents_table.html",
                {"agents": _sort_agents_view(agents_view, sort_state), "sort": sort_state, "batch_id": str(batch_id)},
            )
            yield {"event": "agents_table", "data": agents_html}

            # Terminal status: close on either complete OR complete_with_errors
            # (CONTEXT specifics line 264 widens the existing single-status check).
            if status in TERMINAL_BATCH_STATUSES:
                # phaze-kpvij: the sentence lives in one partial, which a card for an already-ended batch renders too.
                msg = _render_partial(
                    request,
                    "execution/partials/batch_terminal_message.html",
                    {"status": status, "total": total, "completed": completed, "failed": failed, "stopped_reason": data.get("stopped_reason", "")},
                )
                yield {"event": status, "data": msg}
                # phaze-047gd: see the empty-hash terminal path above for why this second yield is
                # required -- the sse-close listener lives on the sse-connect element and only ever
                # fires on this canonical "close" event name.
                yield {"event": "close", "data": ""}
                return

            await asyncio.sleep(1)

    return EventSourceResponse(event_generator())


@router.get("/execution/agents-table", response_class=HTMLResponse, description="Re-render the per-agent table under a new header-chosen sort.")
async def execution_agents_table_sort(
    request: Request,
    batch_id: uuid.UUID = Query(...),
    sort: str | None = Query(None),
    order: str | None = Query(None),
) -> HTMLResponse:
    """Re-render the per-agent table under a new header-chosen sort (phaze-a6hm.8, EXEC_AGENTS_SORT).

    This table is SSE-pushed (``execution_progress`` re-renders it every tick from the same
    ``exec:{batch_id}`` hash), so a header click cannot simply swap a re-sorted fragment into place
    the way a plain GET-rendered table does -- the next poll tick would silently overwrite it with
    the default order within ~1s (dropping the "sorting preserves view state" guarantee, contract
    rule 4, on its own timer). So this handler does two things, both gated through the SAME
    ``resolve()`` call:

      1. Persists the RESOLVED (whitelisted, never the raw wire value) sort onto the batch's hash, so
         every subsequent SSE tick's ``EXEC_AGENTS_SORT.resolve()`` picks it up and keeps honouring it.
      2. Returns the freshly-sorted fragment immediately, so the click has the SAME instant feedback
         as every other sortable table instead of waiting on the next tick.

    A batch that has already reaped (empty hash -- 24h TTL, or a stale/garbage-collected id) renders
    the same empty state ``agents_table.html`` already shows for zero agents, matching the SSE
    reader's own empty-hash handling; it does not 404 a poll for a batch that simply finished.

    phaze-c3j0: ``batch_id`` is typed ``uuid.UUID`` for the same reason as the SSE route above --
    a free-form ``str`` let ``?batch_id=active`` rebuild the ``exec:active`` STRING sentinel, and
    the resulting WRONGTYPE escaped as an unhandled 500, contradicting the empty-state promise this
    docstring makes. The write below is already gated behind ``if data:``, so the read failing shut
    is enough; there was never a corruption path, only a wrong status code.
    """
    redis_client = request.app.state.redis
    key = f"{BATCH_KEY_PREFIX}{batch_id}"
    data = await _hgetall_or_empty(redis_client, key)
    sort_state = EXEC_AGENTS_SORT.resolve(sort=sort, order=order, view_state={"batch_id": str(batch_id)})

    agents_view: list[dict[str, object]] = []
    if data:
        # phaze-pyv3: persist the sort atomically behind an EXISTS guard. The hgetall above and this
        # write are separate round trips; if the batch's 24h TTL fired between them a plain HSET
        # would resurrect exec:{batch_id} as a TTL-less 2-field key (leaked forever, and rendered as
        # a phantom "running 0/0" batch by any attached SSE stream). The Lua EXISTS+HSET is one
        # round trip, so a reaped key stays reaped instead of being recreated without an expiry.
        persist_sort = _get_persist_sort_script(redis_client)
        await persist_sort(keys=[key], args=[sort_state.key, sort_state.order], client=redis_client)
        try:
            dispatch_summary: list[dict[str, object]] = json.loads(data.get("dispatch_summary", "[]"))
        except json.JSONDecodeError:
            dispatch_summary = []
        agents_view = _sort_agents_view(_agents_view_from_hash(data, dispatch_summary), sort_state)

    return templates.TemplateResponse(
        request=request,
        name="execution/partials/agents_table.html",
        context={"agents": agents_view, "sort": sort_state, "batch_id": str(batch_id)},
    )


async def build_audit_log_context(
    session: AsyncSession,
    *,
    status: str | None,
    page: int,
    page_size: int,
    sort: str | None,
    order: str | None,
) -> dict[str, Any]:
    """Build every context key the audit log content needs, from the resolved view inputs alone.

    Extracted (phaze-uvmcr.3) so BOTH producers of "what the audit log pane looks like" derive it
    identically: the ``GET /audit/`` fragment endpoint below (the filter tab / pager / column-sort
    swap target -- unchanged in path and behavior) and ``shell._render_stage``'s ``"audit"``
    branch (the ``/s/audit`` direct-nav + rail-swap host, where ``GET /audit/`` now redirects a
    full-page request). Two independently-drifting descriptions of this content is exactly the
    phaze-7j50 class of defect ``build_propose_list_context`` (``routers/shell.py``) already paid
    to avoid for the propose workspace; this follows the same discipline.

    Does NOT include ``request`` -- callers merge that (and any stage-shell keys) into the base
    context themselves, the same split ``build_propose_list_context`` uses.
    """
    # phaze-a6hm.5: resolve BEFORE the read, same as every other sortable table (column_sort.py
    # USING IT). ``status`` rides view_state so a header click keeps the operator on their active
    # filter tab (contract rule 4); ``page`` deliberately does not -- a re-sort returns to page 1.
    current_status = status if status in _AUDIT_STATUSES else "all"
    sort_state = AUDIT_SORT.resolve(sort=sort, order=order, view_state={"status": current_status, "page_size": page_size})
    audit_page = await get_execution_logs_page(session, status=current_status, page=page, page_size=page_size, sort=sort_state)
    stats = await get_execution_stats(session)
    audit_degraded = audit_page.degraded or bool(stats["degraded"])

    # phaze-37i1.2 (scope per owner decision after the phaze-37i1.1 diagnosis): an audit log that
    # has NEVER recorded anything is not the same page as one filtered down to nothing, and the
    # old shared "No operations recorded" copy read as a bug in both cases. ``execution_log`` is
    # written only for an EXECUTED proposal, and proposal generation is a deliberate,
    # LLM-costing, operator-triggered step -- so a zero here usually means "the archive has not
    # reached the propose stage yet", not "the query is broken". The never-run branch says so and
    # points at the convergence-gate backlog; ``count_proposal_pending_files`` is awaited ONLY on
    # that branch so the normal, populated page pays no extra query.
    proposal_ready_count = await count_proposal_pending_files(session) if not audit_degraded and stats["total"] == 0 else 0

    return {
        "logs": audit_page.rows,
        "pagination": audit_page,
        "stats": stats,
        "current_status": current_status,
        "audit_degraded": audit_degraded,
        "current_page": "audit",
        "sort": sort_state,
        "proposal_ready_count": proposal_ready_count,
        "tagwrite_history_links": await get_recent_completed_tagwrite_links(session),
        # phaze-bujj6 (review R5 F5): CUE sheets phaze wrote, skipped as identical, or failed to write.
        "cue_write_audit": await get_recent_cue_writes(session),
    }


@router.get(
    "/audit/",
    response_class=HTMLResponse,
    description="Render the audit-content fragment for a live htmx swap; redirect everything else to /s/audit.",
)
async def audit_log(
    request: Request,
    status: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=MIN_PAGE_SIZE, le=MAX_PAGE_SIZE),
    sort: str | None = Query(None),
    order: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Render the audit-content fragment for a live htmx swap; redirect everything else to /s/audit.

    phaze-uvmcr.3: "audit" is now a registered ``UTILITY_PANES`` shell stage
    (``routers/shell.py``), reachable with the rail intact at ``/s/audit`` -- which composes the
    SAME ``execution/audit_log.html`` content (now a content-only fragment, no ``{% extends %}``)
    this route used to render standalone via its own ``base.html`` fork. That full-page branch was
    therefore redundant, same shape as ``pipeline.pipeline_files``'s phaze-uvmcr.2 fix: a plain
    request, a bookmark/reload, or a history restore (``response_shape.wants_fragment`` is False
    for all three, per contract rule 2 -- a restore ignores ``hx-target`` and swaps into ``<body>``,
    so it is a full-document request too) now 301-redirects to ``/s/audit``, carrying the request's
    WHOLE query string across so a bookmarked/filtered ``/audit/`` URL still reads the same on the
    other side.

    The live htmx swap branch -- the filter tabs, the pager, and the column-sort headers, which all
    target ``#audit-content`` and hit THIS route unchanged -- is untouched: it still returns the
    chrome-less ``execution/partials/audit_content.html`` fragment, now sourced from the shared
    :func:`build_audit_log_context` so it cannot drift from ``/s/audit``'s own render of the same
    view. ``GET /audit/{log_id}/detail`` is a separate route entirely and is unaffected by any of
    this -- it is a fragment endpoint, not a bookmarkable page, and stays exactly where it is.
    """
    if not wants_fragment(request):
        # phaze-r6e5m (response_shape.py contract rule 6): this same URL also answers with the
        # fragment below depending on request headers alone, so the redirect must be as
        # browser-uncacheable as the fragment is -- otherwise a cached 301 (redirects are
        # heuristically cacheable by default) could be replayed for a live htmx swap that wanted
        # the fragment, or vice versa.
        query = request.url.query
        return RedirectResponse(url=f"/s/audit?{query}" if query else "/s/audit", status_code=301, headers=DUAL_SHAPE_RESPONSE_HEADERS)

    context: dict[str, Any] = {
        "request": request,
        **(await build_audit_log_context(session, status=status, page=page, page_size=page_size, sort=sort, order=order)),
    }
    return templates.TemplateResponse(
        request=request, name="execution/partials/audit_content.html", context=context, headers=DUAL_SHAPE_RESPONSE_HEADERS
    )


@router.get("/audit/{log_id}/detail", response_class=HTMLResponse, description="Return the expanded per-entry detail row for one audit-log entry.")
async def audit_log_detail(
    request: Request,
    log_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Return the expanded per-entry detail row for one audit-log entry (phaze-37i1.3).

    "An audit log that lists events you cannot inspect has not solved the operator's problem"
    (phaze-37i1 epic) -- this is the drill-down: which file, which proposal it executed, and
    for a failed entry, its actual error text rather than the bare "Failed" badge the table row
    already shows.
    """
    log_entry = await get_execution_log_detail(session, log_id)
    if log_entry is None:
        raise HTTPException(status_code=404, detail="Audit log entry not found")
    return templates.TemplateResponse(
        request=request,
        name="execution/partials/audit_detail_row.html",
        context={"request": request, "log": log_entry},
    )
