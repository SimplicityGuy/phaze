"""The transport-neutral half of Execute Approved: seed -> claim -> enqueue -> reconcile.

phaze-1i0h6.5 extracted this from :func:`phaze.routers.execution.start_execution`, which had
grown to CCN 19 / 165 NLOC / 4 levels of nesting around ONE cohesive stateful protocol wrapped in
HTTP concerns. The split runs exactly where the handler stops touching the database: everything
BEFORE the explicit pre-dispatch ``session.commit()`` (collision pre-check, the grouping /
revoked-agent reads, the per-agent display-name query, ``Request``/template handling and the
response selection) stays in the route; everything AFTER it -- which is Redis and broker I/O and
nothing else -- lives here.

That seam is not cosmetic. The commit exists (phaze-266lc) so the read-only transaction the route
autobegan is released BEFORE the enqueue loop, which spans many suspension points and real wall
time on a large approved set; a service that begins after it is structurally incapable of
re-opening a transaction and holding it across that loop. Nothing in this module takes an
``AsyncSession``, and it must stay that way.

The protocol itself is unchanged, and the ORDER of its steps is the contract. Read the inline
bead references before reordering anything -- every one of them is a shipped incident:

1. **Seed, then claim** (phaze-0t2c). The ``exec:{batch_id}`` hash is written before the
   ``execdispatch:active`` sentinel is taken, never the other way round, so a Redis fault on the
   seed cannot leave a claim outstanding against a batch whose hash never existed -- an
   unreleasable sentinel that refused every Execute Approved for the next 24h.
2. **A lost claim reply drops the seeded hash** (phaze-tnp06) before re-raising, shielded.
3. **The enqueue loop settles on ANY exit**, including cancellation (phaze-0t2c), and the chunk
   that was in flight when it was interrupted is counted as *landed*, not failed (phaze-19u7g) --
   as is an :class:`AmbiguousEnqueueError`, for the same reason: lowering ``subjobs_expected``
   past a chunk that may really have committed on the broker lets the batch promote terminal and
   release the sentinel while a phantom sub-job is still moving files.
4. **Undispatched proposals are rolled into per-agent counters** (phaze-1h6j) as well as the
   batch-level one, so each affected agent's row can reach a terminal pill.
5. **Claimed rows whose job provably never left are released** (phaze-jm3z5). The caller claims
   the rows (``approved -> executing``) and commits BEFORE entering here; this module tracks which
   claimed proposal ids reached the broker -- or MAY have (an ambiguous or interrupted chunk) -- and
   on EVERY exit hands the rest to the caller's ``release_unsent`` callback: a refused claim, a
   seed or claim fault, a chunk whose enqueue failed, the chunks a crash never reached. The
   callback is how the database write stays out of this module.

What this module deliberately does NOT own: the ``running`` / ``waiting`` semantics (untouched
here -- this seam does not repoint either field), the audit routes, and ``execution_progress``.
Dispatch logging DOES live here, D-11 INFO line included -- see :func:`_dispatched`.

The three Lua entry points arrive as :class:`DispatchScripts` rather than being imported here, so
the protocol can be driven -- and mutation-checked -- without a Redis server or an HTTP client,
and so the route stays the single place that names them.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
import json
from typing import TYPE_CHECKING, cast
import uuid

import structlog

from phaze.routers.agent_exec_batches import ACTIVE_DISPATCH_KEY, BATCH_KEY_PREFIX, DISPATCH_CLAIM_TTL_SECONDS
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload
from phaze.services.agent_task_router import AmbiguousEnqueueError
from phaze.services.execution_dispatch import chunk_proposals


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from redis.asyncio import Redis
    from redis.commands.core import AsyncScript

    from phaze.schemas.agent_tasks import ExecuteBatchProposalItem
    from phaze.services.agent_task_router import AgentTaskRouter

    ScriptFactory = Callable[[Redis], AsyncScript]
    RedisValue = bytes | bytearray | memoryview[int] | str | int | float
    RedisFieldMapping = Mapping[RedisValue, RedisValue]
    ChunkPlan = dict[str, list[list[ExecuteBatchProposalItem]]]
    ReleaseUnsent = Callable[[frozenset[uuid.UUID]], Awaitable[object]]


logger = structlog.get_logger(__name__)


class DispatchOutcomeKind(StrEnum):
    """Which of the four terminal shapes a dispatch attempt reached."""

    STARTED = "started"
    """The sentinel was claimed and every planned chunk is inside ``subjobs_expected``."""

    PARTIAL = "partial"
    """Claimed, but at least one chunk definitively never landed -- the reconcile ran.

    Covers the ambiguous case too: an ambiguous chunk is kept inside ``subjobs_expected``, so a
    dispatch whose ONLY failures were ambiguous reports :attr:`STARTED` (nothing to reconcile),
    while a mixed dispatch reports this.
    """

    REFUSED = "refused"
    """Another dispatch holds ``execdispatch:active``; nothing was seeded, claimed, or enqueued."""

    EMPTY = "empty"
    """No approved work: no hash, no claim, no enqueue. The batch id exists only for the render."""


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """What the protocol did, in the terms the caller renders from.

    Deliberately carries no ``Response``, template name, or ``Request`` -- the route selects those.
    ``undispatched`` is the proposal count the first render surfaces as ``failed``; ``status`` is
    the render status ("running", or "complete_with_errors" when nothing landed at all).
    """

    kind: DispatchOutcomeKind
    batch_id: uuid.UUID
    total: int
    subjobs_expected: int
    undispatched: int = 0
    status: str = "running"


@dataclass(frozen=True, slots=True)
class DispatchScripts:
    """The three Lua entry points this protocol drives, resolved by the caller.

    Injected rather than imported so the protocol is drivable in isolation, and so
    ``routers/execution`` remains the one module that names the registration helpers.
    """

    claim: ScriptFactory
    """``_get_claim_dispatch_script`` -- claim-or-reconcile the single-dispatch sentinel (phaze-j7u8)."""

    release: ScriptFactory
    """``_get_release_dispatch_script`` -- CAS release, used only when nothing landed (phaze-0t2c)."""

    promote: ScriptFactory
    """``_get_promote_status_script`` -- re-run the terminal-status promotion after a reconcile."""


@dataclass(frozen=True, slots=True)
class DispatchDeps:
    """The Redis client, task router, and Lua scripts this dispatch talks to the outside world through.

    phaze-bk9el.14: these three primitives travelled together, unbundled, through every helper past
    the seed step -- a `primitive_obsession` finding on this file. Grouping them means a call site
    can no longer pass one without the others, and a helper that only needs part of the trio (e.g.
    :func:`_reconcile_undispatched`, which never enqueues) still names the whole bundle rather than
    re-deriving its own subset of the same three names.
    """

    redis_client: Redis
    task_router: AgentTaskRouter
    scripts: DispatchScripts


@dataclass(frozen=True, slots=True)
class DispatchTally:
    """The batch id and the size figures that travel together from planning through to the outcome.

    ``total`` (proposals) and ``subjobs_expected`` (chunks) are two plain ints whose call-site
    meanings are easy to transpose; ``n_agents`` is the third figure the D-11 dispatch line reports
    alongside them. All three are fixed once the plan is built, except ``subjobs_expected`` on the
    PARTIAL path, which :func:`dispatch_approved_batch` re-derives via :func:`dataclasses.replace`
    rather than constructing a fresh, easy-to-miswire tally by hand.
    """

    batch_id: uuid.UUID
    total: int
    subjobs_expected: int
    n_agents: int


@dataclass(frozen=True, slots=True)
class PendingChunk:
    """One (agent, chunk) enqueue unit -- the concept the raw ``(str, int, list[...])`` tuple modeled.

    :func:`_pending_chunks` materializes the whole plan into a list of these BEFORE the first await
    (phaze-0t2c), so a crash part-way through the enqueue loop can still name, by attribute rather
    than by easy-to-miscount tuple position, the chunk that was in flight or never started.
    """

    agent_id: str
    chunk_index: int
    chunk: list[ExecuteBatchProposalItem]


@dataclass(frozen=True, slots=True)
class EnqueueResult:
    """What the enqueue loop actually landed -- the ``(enqueued_ok, undispatched_by_agent)`` pair.

    Both counts are produced together by :func:`_enqueue_all_chunks` and consumed together by
    :func:`_reconcile_undispatched`; a bare ``tuple[int, dict[str, int]]`` return type gave neither
    half a name at the call site. ``total_undispatched`` is the batch-wide scalar
    :func:`_reconcile_undispatched` writes into the ``failed`` counter and the outcome reports.
    """

    enqueued_ok: int
    undispatched_by_agent: dict[str, int]

    @property
    def total_undispatched(self) -> int:
        return sum(self.undispatched_by_agent.values())


def _dispatched(
    kind: DispatchOutcomeKind,
    tally: DispatchTally,
    *,
    undispatched: int = 0,
    status: str = "running",
) -> DispatchOutcome:
    """Build a dispatched outcome AND emit the D-11 dispatch INFO line -- deliberately one step.

    Every non-refused exit builds its outcome through here, so the D-11 line cannot be forgotten at
    a return site added later, and it can only ever report the figures the caller is about to
    render. A REFUSED dispatch is the one shape that does NOT come through here: nothing was
    dispatched, so there is nothing for a dispatch line to describe.

    The logger moved with the code (phaze-1i0h6.5); this line is emitted by
    ``phaze.services.execution_dispatch_protocol``, NOT by ``phaze.routers.execution``, and any
    operator filter or log capture has to name this module. It keeps emitting because
    ``logging_config.configure_logging`` sets the ROOT level (default INFO, ``PHAZE_LOG_LEVEL``
    overrides) and every entry point calls it -- so do not "restore" this to the route's logger on
    the theory that a service-named logger is filtered. Under pytest, which never calls
    ``configure_logging``, an INFO record does need its logger named explicitly; that is a test
    artifact, not the production path.
    """
    logger.info(
        "dispatch batch_id=%s total=%d n_agents=%d subjobs_expected=%d undispatched=%d",
        tally.batch_id,
        tally.total,
        tally.n_agents,
        tally.subjobs_expected,
        undispatched,
    )
    return DispatchOutcome(
        kind=kind,
        batch_id=tally.batch_id,
        total=tally.total,
        subjobs_expected=tally.subjobs_expected,
        undispatched=undispatched,
        status=status,
    )


def _build_chunk_plan(groups: dict[str, list[ExecuteBatchProposalItem]]) -> ChunkPlan:
    """Materialize the whole (agent, chunk) plan once, in ``groups`` order.

    ONE source for ``subjobs_expected``, the dispatch summary's per-agent ``chunks``, and the
    enqueue loop's pending list, so those three can never disagree about the <=500-item chunking.
    """
    return {agent_id: chunk_proposals(items) for agent_id, items in groups.items()}


def _pending_chunks(plan: ChunkPlan) -> list[PendingChunk]:
    """Flatten the plan into the :class:`PendingChunk` list the enqueue loop walks.

    phaze-0t2c: materialized in full BEFORE the first await so a crash part-way through the loop
    can still name the chunks that never landed.
    """
    return [PendingChunk(agent_id, chunk_index, chunk) for agent_id, chunks in plan.items() for chunk_index, chunk in enumerate(chunks)]


def _init_fields(
    *,
    groups: dict[str, list[ExecuteBatchProposalItem]],
    agent_names: dict[str, str],
    plan: ChunkPlan,
    tally: DispatchTally,
) -> dict[str, str]:
    """Build the full ``exec:{batch_id}`` seed mapping, including the per-agent rollup fields.

    ``dispatch_summary`` is the JSON the SSE reader and the reattach path both project their
    per-agent table from, so its key set and ordering are a wire contract, not an internal detail.
    """
    dispatch_summary = [
        {
            "agent_id": agent_id,
            "name": agent_names.get(agent_id, agent_id),
            "chunks": len(plan[agent_id]),
            "total": len(items),
        }
        for agent_id, items in groups.items()
    ]
    fields: dict[str, str] = {
        "total": str(tally.total),
        "completed": "0",
        "failed": "0",
        "copied": "0",
        "verified": "0",
        "deleted": "0",
        "subjobs_completed": "0",
        "subjobs_expected": str(tally.subjobs_expected),
        "status": "running",
        "started_at": datetime.now(UTC).isoformat(),
        "dispatch_summary": json.dumps(dispatch_summary),
    }
    for agent_id, items in groups.items():
        fields[f"agent:{agent_id}:total"] = str(len(items))
        fields[f"agent:{agent_id}:completed"] = "0"
        fields[f"agent:{agent_id}:failed"] = "0"
    return fields


async def _seed_batch_hash(redis_client: Redis, key: str, fields: dict[str, str]) -> None:
    """HSET + EXPIRE the batch hash in one transaction (D-04 + RESEARCH Pitfall 4).

    Runs BEFORE the claim (phaze-0t2c): a failure here raises with no sentinel outstanding, and
    the orphaned hash is harmless -- its batch_id was never handed to anyone and it carries the
    same 24h TTL that reaps every other batch.
    """
    async with redis_client.pipeline(transaction=True) as pipe:
        # redis-py types ``mapping``'s key with an invariant union, so a plain ``dict[str, str]``
        # -- which is exactly what this hash holds, every value already stringified -- is not
        # assignable to it. The cast asserts what the dict literally is; it widens nothing.
        pipe.hset(key, mapping=cast("RedisFieldMapping", fields))
        pipe.expire(key, DISPATCH_CLAIM_TTL_SECONDS)
        await pipe.execute()


async def _claim_active_sentinel(
    redis_client: Redis,
    key: str,
    batch_id: uuid.UUID,
    scripts: DispatchScripts,
) -> int:
    """Claim ``execdispatch:active`` for ``batch_id``. Returns 0 (refused), 1 (claimed), 2 (reconciled).

    phaze-fa2p: approved proposals used to stay APPROVED throughout dispatch -- the SAQ worker only
    flipped them to 'executed' much later -- so a second concurrent or repeated POST re-selected the
    SAME rows and enqueued a duplicate move job for every one of them. Since phaze-jm3z5 the caller
    claims its rows (APPROVED -> EXECUTING) before this runs, so a second POST claims none of them;
    the sentinel stays as the one-batch-at-a-time guard and as what a repeat click re-attaches to.

    phaze-j7u8: the claim goes through the claim-or-reconcile Lua rather than a bare SET NX, so
    the same call that claims also reconciles a sentinel left behind by a dispatch that can no
    longer release it (hash reaped, already terminal, or fully reported but never promoted). That
    is the shared net under all three exec:active wedges.

    phaze-tnp06: this await is inside the settled span. A client TimeoutError after the EVALSHA
    already landed server-side, or Starlette cancelling the handler while suspended here, would
    otherwise leave the sentinel durably claimed with NO way to release it -- no chunk was ever
    enqueued, so no sub-job will ever POST a terminal event, and the just-seeded hash makes the
    NEXT dispatch's claim-reconcile see a live-looking batch and refuse for the full 24h TTL.
    Delete our own hash before re-raising: if the claim landed, the sentinel now names a hash-less
    batch and the next click's reconcile (shape 1, ``EXISTS(held_key) == 0``) takes it over
    outright; if it never landed, deleting a hash nobody was handed is a no-op. Shielded so a
    cancellation already in flight cannot abort the cleanup half-done.
    """
    claim_dispatch = scripts.claim(redis_client)
    try:
        return int(
            await claim_dispatch(
                keys=[ACTIVE_DISPATCH_KEY],
                args=[str(batch_id), str(DISPATCH_CLAIM_TTL_SECONDS), BATCH_KEY_PREFIX],
                client=redis_client,
            ),
        )
    except BaseException:
        await asyncio.shield(redis_client.delete(key))
        raise


async def _reconcile_undispatched(
    deps: DispatchDeps,
    batch_id: uuid.UUID,
    result: EnqueueResult,
) -> str:
    """Reconcile ``subjobs_expected`` with what ACTUALLY landed, and settle the sentinel. Returns the render status.

    phaze-kxsb: the hash is seeded with the PLANNED ``subjobs_expected`` before the enqueue loop.
    A chunk that never landed will never POST its terminal event, so the promotion could never
    fire and the batch would spin at 'running' until the 24h TTL reaped it. Lower
    ``subjobs_expected`` to the count that landed and count the undispatched proposals as failed so
    the operator sees them, then either promote to terminal directly (nothing landed -> no sub-job
    will ever POST) or re-run the promote check (a landed sub-job may already have reported
    terminal against the stale, higher expected count -- close that race here).

    phaze-0t2c: shared by the success and FAILURE paths so both settle identically. A crash
    mid-enqueue is the same situation as an enqueue exception -- some chunks landed, some never
    will -- and it previously left the batch and the sentinel wedged precisely because only the
    exception path knew how to reconcile.

    phaze-bk9el.14: takes ``deps`` (only ``.redis_client``/``.scripts`` are used -- ``.task_router``
    never enqueues from here) rather than the two primitives separately, for the same reason every
    other helper in this module now takes the bundle: one name for the trio at every seam.
    """
    key = f"{BATCH_KEY_PREFIX}{batch_id}"
    async with deps.redis_client.pipeline(transaction=True) as pipe:
        pipe.hset(key, "subjobs_expected", str(result.enqueued_ok))
        # phaze-1h6j: roll each affected agent's undispatched proposals into that agent's
        # per-agent failed counter (seeded at dispatch, still 0) so completed+failed reaches the
        # agent's total and the row renders a terminal ERRORS/COMPLETE pill instead of freezing
        # on RUNNING. Applied BEFORE the batch-level "failed" hincrby so the batch counter stays
        # the last hincrby for callers that read it positionally.
        for affected_agent_id, agent_undispatched in result.undispatched_by_agent.items():
            pipe.hincrby(key, f"agent:{affected_agent_id}:failed", agent_undispatched)
        pipe.hincrby(key, "failed", result.total_undispatched)
        if result.enqueued_ok == 0:
            pipe.hset(key, "status", "complete_with_errors")
        await pipe.execute()

    if result.enqueued_ok == 0:
        # phaze-fa2p: nothing landed -> this batch is terminal right here and no sub-job will ever
        # POST to release the sentinel via the promote script, so release the claim now.
        # phaze-0t2c: via the CAS release, NOT an unconditional DEL. On the crash path this can run
        # long after the claim was taken, and an unconditional delete would happily drop a LATER
        # dispatch's claim -- re-opening the double-move hazard the sentinel exists to close.
        release = deps.scripts.release(deps.redis_client)
        await release(keys=[ACTIVE_DISPATCH_KEY], args=[str(batch_id)], client=deps.redis_client)
        return "complete_with_errors"

    promote_status = deps.scripts.promote(deps.redis_client)
    # phaze-fa2p: pass the sentinel key + batch_id so, if a landed sub-job already reported
    # terminal, the promotion also releases the single-dispatch claim atomically.
    await promote_status(keys=[key, ACTIVE_DISPATCH_KEY], args=[str(batch_id)], client=deps.redis_client)
    return "running"


async def _enqueue_one_chunk(
    task_router: AgentTaskRouter,
    batch_id: uuid.UUID,
    pending: PendingChunk,
) -> bool:
    """Enqueue ONE (agent, chunk) sub-job. Returns True if it counts inside ``subjobs_expected``.

    Log-and-continue on individual failures (PATTERNS S5) so a single bad enqueue does not kill
    the whole dispatch -- a definite failure returns False and is reconciled by the caller.

    phaze-19u7g: an :class:`AmbiguousEnqueueError` returns **True**, not False. It means
    ``enqueue_for_agent`` raised AFTER the broker connection was already live, so the ``saq_jobs``
    INSERT may already be durably committed even though this call never got its ack. Counting it
    as undispatched would roll it into the batch's ``failed`` counters AND lower
    ``subjobs_expected`` past what actually landed, so ``sc >= se`` could promote the batch
    terminal and release the ``execdispatch:active`` sentinel WHILE the phantom sub-job is still
    executing -- an operator retry then double-dispatches the same proposals. Keeping it inside
    ``subjobs_expected`` instead means a genuinely-lost enqueue just leaves the batch running until
    the 24h TTL reaps it, the same non-terminal fate a dispatched-but-never-reported sub-job
    already has (the same trade-off phaze-9f82r made for tag-write enqueues).

    A ``BaseException`` -- a cancellation landing between the broker commit and this coroutine's
    resume -- is NOT caught here: it propagates so the caller's settle can treat that chunk as
    ambiguous in exactly the same sense.
    """
    try:
        await task_router.enqueue_for_agent(
            agent_id=pending.agent_id,
            task_name="execute_approved_batch",
            payload=ExecuteApprovedBatchPayload(
                batch_id=batch_id,
                agent_id=pending.agent_id,
                proposals=pending.chunk,
                sub_batch_index=pending.chunk_index,
            ),
        )
    except AmbiguousEnqueueError:
        logger.error(
            "dispatch: enqueue ambiguous for agent=%s chunk=%s batch_id=%s -- broker "
            "connection was live, chunk may have landed; keeping it inside "
            "subjobs_expected rather than risking a duplicate dispatch",
            pending.agent_id,
            pending.chunk_index,
            batch_id,
            exc_info=True,
        )
    except Exception:
        logger.exception(
            "dispatch: enqueue failed for agent=%s chunk=%s batch_id=%s",
            pending.agent_id,
            pending.chunk_index,
            batch_id,
        )
        return False
    return True


def _mark_sent(unsent: set[uuid.UUID], pending: PendingChunk) -> None:
    """Drop a chunk's proposals from ``unsent``: its job reached the broker, or may have (phaze-jm3z5)."""
    unsent.difference_update(item.proposal_id for item in pending.chunk)


async def _enqueue_all_chunks(
    *,
    deps: DispatchDeps,
    batch_id: uuid.UUID,
    pending: list[PendingChunk],
    unsent: set[uuid.UUID],
) -> EnqueueResult:
    """Drive the whole per-(agent, chunk) enqueue plan. Returns the landed/undispatched counts.

    phaze-1h6j: undispatched proposals are tracked PER AGENT, not as a batch-wide scalar, so the
    reconcile can roll them into each affected agent's per-agent failed counter -- otherwise that
    agent's row never reaches completed+failed == total and stays stuck on a RUNNING pill in the
    final render even though the batch is terminal.

    phaze-0t2c: ``pending`` is materialized by the caller BEFORE the first await so a crash
    part-way through can still name the chunks that never landed. Without it the handler below
    could not tell "9 chunks planned, 3 landed" from "3 chunks planned, 3 landed", and would leave
    ``subjobs_expected`` at the planned figure -- a target the survivors can never reach. The loop
    spans many suspension points and real wall time on a large approved set, so a hard failure (or
    a cancellation) can land mid-way with the hash seeded for the PLANNED count and only some
    chunks enqueued; settle it on the way out. ``BaseException`` (not ``Exception``) so a
    ``CancelledError`` settles too, and the settle itself is shielded so a cancellation already in
    flight cannot abort it half-done.

    phaze-jm3z5: ``unsent`` starts as every claimed proposal id and loses a chunk's ids the moment
    that chunk counts as landed -- the SAME moment ``enqueued_ok`` counts it, ambiguous and
    interrupted chunks included -- so what is left is exactly what the caller may release.
    """
    enqueued_ok = 0
    undispatched_by_agent: dict[str, int] = {}
    attempted = 0
    try:
        for item in pending:
            if await _enqueue_one_chunk(deps.task_router, batch_id, item):
                enqueued_ok += 1
                _mark_sent(unsent, item)
            else:
                undispatched_by_agent[item.agent_id] = undispatched_by_agent.get(item.agent_id, 0) + len(item.chunk)
            attempted += 1
    except BaseException:
        # phaze-19u7g: ``attempted`` is only incremented AFTER a chunk's attempt returns, so a
        # BaseException escaping the ``await enqueue_for_agent(...)`` itself -- a CancelledError
        # landing between the broker commit and this coroutine's resume, e.g. a client disconnect
        # cancelling the handler mid-await -- lands here with ``pending[attempted]`` naming THAT
        # in-flight chunk, not one that was never started. Its enqueue may have already committed
        # on the Postgres broker, so it is ambiguous in exactly the same sense as
        # ``AmbiguousEnqueueError``: count it as landed (kept inside ``subjobs_expected``) rather
        # than rolling it into ``undispatched_by_agent``, which would let the batch promote
        # terminal and release the sentinel while that phantom sub-job is still executing. Only
        # the chunks strictly AFTER it were genuinely never attempted at all.
        if attempted < len(pending):
            in_flight = pending[attempted]
            logger.error(
                "dispatch: enqueue ambiguous (interrupted mid-await) for agent=%s chunk=%s "
                "batch_id=%s -- keeping it inside subjobs_expected rather than risking a "
                "duplicate dispatch",
                in_flight.agent_id,
                in_flight.chunk_index,
                batch_id,
            )
            enqueued_ok += 1
            _mark_sent(unsent, in_flight)
            attempted += 1
        for item in pending[attempted:]:
            undispatched_by_agent[item.agent_id] = undispatched_by_agent.get(item.agent_id, 0) + len(item.chunk)
        await asyncio.shield(_reconcile_undispatched(deps, batch_id, EnqueueResult(enqueued_ok, undispatched_by_agent)))
        raise
    return EnqueueResult(enqueued_ok, undispatched_by_agent)


async def dispatch_approved_batch(
    *,
    redis_client: Redis,
    task_router: AgentTaskRouter,
    groups: dict[str, list[ExecuteBatchProposalItem]],
    agent_names: dict[str, str],
    scripts: DispatchScripts,
    batch_id: uuid.UUID | None = None,
    release_unsent: ReleaseUnsent | None = None,
) -> DispatchOutcome:
    """Seed, claim, enqueue and reconcile one Execute Approved dispatch. No database, by design.

    ``groups`` is the already-filtered per-agent APPROVED set and ``agent_names`` its display-name
    map; both are produced by the caller's database reads, which are finished and committed before
    this is entered (see the module docstring).

    Step order is the contract -- seed (phaze-0t2c) -> claim (phaze-fa2p / phaze-j7u8) -> enqueue
    -> reconcile (phaze-kxsb). An empty ``groups`` short-circuits before any of it: seeding a
    status="running" hash with a TTL and no sub-jobs would mislead the SSE reader, and there is
    nothing to double-dispatch, so there is nothing to guard.

    phaze-bk9el.14: this function keeps its five keyword parameters as the module's stable
    external call boundary -- ``routers/execution.py`` and the protocol-level tests in
    ``tests/review/services/test_execution_dispatch_protocol.py`` all call it this way. The first
    thing it does is fold ``redis_client``/``task_router``/``scripts`` into :class:`DispatchDeps`;
    every helper below this point takes that bundle (plus :class:`DispatchTally`,
    :class:`PendingChunk` and :class:`EnqueueResult`) instead of the loose primitives that used to
    fan out through the whole module -- that internal fan-out is where this file's
    `primitive_obsession` findings actually lived.

    phaze-jm3z5: ``batch_id`` is the id the caller already stamped on the rows it claimed for this
    dispatch (``exec_batch_id``); omitted, a fresh one is minted, as before. ``release_unsent``
    receives, exactly once and shielded, the claimed proposal ids whose job provably never reached
    the broker, on EVERY exit from this function -- returned or raised. It is not called when there
    is nothing to release. An ambiguous or interrupted chunk is never in that set: its job may exist.
    """
    deps = DispatchDeps(redis_client=redis_client, task_router=task_router, scripts=scripts)
    batch_id = batch_id or uuid.uuid4()
    unsent = {item.proposal_id for items in groups.values() for item in items}
    try:
        return await _seed_claim_enqueue(deps, batch_id=batch_id, groups=groups, agent_names=agent_names, unsent=unsent)
    finally:
        if unsent and release_unsent is not None:
            await asyncio.shield(release_unsent(frozenset(unsent)))


async def _seed_claim_enqueue(
    deps: DispatchDeps,
    *,
    batch_id: uuid.UUID,
    groups: dict[str, list[ExecuteBatchProposalItem]],
    agent_names: dict[str, str],
    unsent: set[uuid.UUID],
) -> DispatchOutcome:
    """The protocol body of :func:`dispatch_approved_batch`: seed -> claim -> enqueue -> reconcile.

    Split out so the release of ``unsent`` (phaze-jm3z5) wraps every exit in one ``finally``. Every
    proposal id stays in ``unsent`` until the enqueue loop counts its chunk as landed.
    """
    total = sum(len(items) for items in groups.values())
    if not groups:
        empty_tally = DispatchTally(batch_id=batch_id, total=total, subjobs_expected=0, n_agents=0)
        return _dispatched(DispatchOutcomeKind.EMPTY, empty_tally)

    plan = _build_chunk_plan(groups)
    subjobs_expected = sum(len(chunks) for chunks in plan.values())
    tally = DispatchTally(batch_id=batch_id, total=total, subjobs_expected=subjobs_expected, n_agents=len(groups))
    key = f"{BATCH_KEY_PREFIX}{batch_id}"

    await _seed_batch_hash(
        deps.redis_client,
        key,
        _init_fields(groups=groups, agent_names=agent_names, plan=plan, tally=tally),
    )

    claim_result = await _claim_active_sentinel(deps.redis_client, key, batch_id, deps.scripts)
    if claim_result == 0:
        # Refused. Drop the hash seeded above -- this batch_id is never returned to anyone, so
        # the hash would otherwise sit unread for 24h and, worse, look like a live 'running'
        # batch to anything that enumerates the namespace.
        await deps.redis_client.delete(key)
        # Built directly, NOT through _dispatched: no D-11 line, because nothing was dispatched.
        return DispatchOutcome(kind=DispatchOutcomeKind.REFUSED, batch_id=batch_id, total=total, subjobs_expected=subjobs_expected)
    if claim_result == 2:
        # Not routine. A previous dispatch leaked its claim, so surface it: the reconcile keeps
        # the operator working, but the leak itself is a defect worth seeing in the logs.
        logger.warning(
            "dispatch: reconciled a stale exec:active sentinel before claiming batch_id=%s",
            batch_id,
        )

    result = await _enqueue_all_chunks(deps=deps, batch_id=batch_id, pending=_pending_chunks(plan), unsent=unsent)

    if not result.total_undispatched:
        return _dispatched(DispatchOutcomeKind.STARTED, tally)

    status = await _reconcile_undispatched(deps, batch_id, result)
    partial_tally = replace(tally, subjobs_expected=result.enqueued_ok)
    return _dispatched(
        DispatchOutcomeKind.PARTIAL,
        partial_tally,
        undispatched=result.total_undispatched,
        status=status,
    )
