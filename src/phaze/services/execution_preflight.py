"""Preflight manifest for the Execute workspace -- what a dispatch WOULD do, before it does it.

Execute is the product's final safety boundary: the one control that moves bytes on disk. Before
this module the workspace offered four aggregate proposal counters and a native ``hx-confirm``
prompt naming a single number, which is not enough to answer the question an operator actually has
at that boundary -- *which* operations run, against *what*, what is excluded and why, and what can
be undone afterwards.

D-10 DECISION RECORD -- the manifest reuses the dispatch path's own reads
=========================================================================

Every number here is produced by the SAME function ``POST /execution/start`` calls to do the work:

===========================================  ==========================================
manifest field                               dispatch-path source
===========================================  ==========================================
``operations`` / ``agents`` / ``total``      :func:`get_approved_proposals_grouped_by_agent`
``conflicts``                                :func:`detect_collisions`
``skipped_revoked``                          :func:`count_revoked_skipped_proposals`
``awaiting_upgrade``                         :func:`get_approved_dispatch_selection`
``skipped_set_aside``                        :func:`get_approved_dispatch_selection`
``back_files`` / ``skipped_back``            :func:`get_approved_dispatch_selection` (phaze-ys1oo)
===========================================  ==========================================

That is the whole point, and it is not incidental convenience. A manifest assembled from
independent queries is a *second* definition of "what will run", free to drift from the first one
silently -- and a preflight that disagrees with the dispatch it precedes is worse than no preflight,
because it is trusted. This mirrors the ``build_propose_list_context`` discipline already used where
two producers of one view would otherwise diverge. **If you add a step to ``start_execution``, add
its read here too.**

The reads are ordered to match ``start_execution`` exactly: collisions first (they short-circuit
dispatch there, so they must render as BLOCKING here), then the agent grouping, then the revoked
count. Read-only throughout -- no enqueue, no commit, no write, no Redis.

What actually participates (and what does not)
==============================================

``start_execution`` dispatches **approved RenameProposal rows only**. It does not dispatch tag
writes, duplicate resolution, or cue-sheet generation. Those are real operations with their own
queues and their own authorization records, and an operator who assumes EXECUTE APPROVED flushes
them is wrong in a way that costs a debugging session.

The workspace reports adjacent queues as linked contextual guidance with live counts. They do not
contribute to this approved batch's exclusions or its confirmation: only destination conflicts
and approved proposals owned by revoked agents are batch exceptions.

Per ADR-0008 (changes review approval boundary) one RenameProposal carries both the filename and destination decision, so the two
participating operation types are facets of one row, split on ``proposed_path``:

* ``""``   -> rename in place (keep the directory, apply the new filename)
* non-empty -> move to a new destination directory (and apply the new filename)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, select

from phaze.constants import AGENT_LIVENESS_ALIVE_SECONDS
from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.agent_capabilities import EXECUTE_CLAIM_CAPABILITY, agent_versions, execute_capable_agent_ids, execute_lane, lane_status
from phaze.services.agent_liveness import classify
from phaze.services.collision import detect_collisions
from phaze.services.destination_display import display_destination
from phaze.services.destination_validation import describe_violations
from phaze.services.execution_dispatch import (
    back_to_review_clause,
    count_revoked_skipped_proposals,
    get_approved_dispatch_selection,
)
from phaze.services.stage_status import dedup_resolved_clause
from phaze.utils.humanize import relative_time
from phaze.version import APP_VERSION


if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.schemas.agent_tasks import ExecuteBatchProposalItem
    from phaze.services.agent_liveness import AgentStatus
    from phaze.services.execution_dispatch import HeldReason, SentBackReason


# Copy-verify-delete is the executor's contract: the original is preserved on disk until the copy
# has been verified, and only then unlinked. That is what makes the reversibility text below a
# statement of fact rather than reassurance, and it is why the two participating operations carry
# DIFFERENT reversibility: an in-place rename has no second location to fall back to once renamed,
# while a move leaves the source intact until verification succeeds.
_RENAME_CONSEQUENCE = "Renames the file where it already sits. The directory is unchanged."
_MOVE_CONSEQUENCE = "Copies the file to its proposed directory, verifies the copy, then deletes the original."

_RENAME_REVERSIBILITY = "Reversible from the audit log: the previous filename is recorded before the rename."
_MOVE_REVERSIBILITY = "Reversible until the original is deleted; the delete happens only after the copy verifies."


@dataclass(frozen=True, slots=True)
class PreflightOperation:
    """One operation type that WILL run in this batch, with its real count and consequences."""

    key: str
    label: str
    count: int
    consequence: str
    reversibility: str


LISTING_CAP = 50
"""Rows the confirm dialog names before it says how many more there are (phaze-1o8sm)."""


@dataclass(frozen=True, slots=True)
class PreflightFile:
    """One approved row the dispatch will move: where the file is now, and where it is going.

    ``reason`` is empty for a row that will move, and the broken rule's sentence for an approved row the
    dispatch leaves unclaimed (phaze-vecbf).
    """

    agent_id: str
    source_path: str
    destination: str
    reason: str = ""


def _destination(proposed_path: str, proposed_filename: str) -> str:
    return f"{proposed_path}/{proposed_filename}" if proposed_path else proposed_filename


def _resolved_destination(item: ExecuteBatchProposalItem, scan_roots: Sequence[str]) -> str:
    """The destination with its owning scan root, so the operator sees where the file lands (phaze-9sftf.5)."""
    return display_destination(item.source_path, item.proposed_path, item.proposed_filename, scan_roots)


@dataclass(frozen=True, slots=True)
class PreflightAgent:
    """Per-agent affected-file count. Dispatch is grouped by agent, so this is the real unit of work."""

    agent_id: str
    name: str
    count: int


@dataclass(frozen=True, slots=True)
class PreflightUpgradeAgent:
    """An agent whose approved rows the dispatch leaves Approved until it reports the claim check (phaze-xxmru).

    ``versions`` is every version its lanes last reported, empty when none did.
    """

    agent_id: str
    name: str
    count: int
    versions: tuple[str, ...]
    # phaze-xqbwy: what ``agent_liveness.classify`` says about the agent, and when it was last heard from, so a stopped file
    # server is not reported as one that is too old. Defaults keep an agent built without them "alive but old", the pre-existing reading.
    status: AgentStatus = "alive"
    last_seen: str = "never"
    # phaze-yic78: for an agent that is alive, whether its EXECUTE lane reports without the claim check ("old": an image that predates it,
    # the only state an upgrade fixes) or has stopped reporting while its other lanes beat on ("silent": start it, never upgrade it).
    execute_lane: Literal["old", "silent"] = "old"
    # When the EXECUTE lane itself last reported (its capability receipt), ``None`` when it never did. Never ``last_seen``: other lanes
    # keep that fresh, so it would say "last seen 5s ago" about a worker that has been silent for hours.
    lane_seen: str | None = None

    @property
    def described(self) -> str:
        """The agent's name with what it last reported running, for the exception's sentence."""
        if not self.versions:
            return f"{self.name} (no version reported)"
        return f"{self.name} (running {' and '.join(self.versions)})"


@dataclass(frozen=True, slots=True)
class PreflightExclusion:
    """A work row with its reason and next action, used for batch exceptions and adjacent guidance.

    ``blocking`` distinguishes the two very different kinds. A blocking exclusion (a destination
    collision) stops the whole dispatch -- ``start_execution`` short-circuits on it before grouping.
    Revoked-agent exclusions concern approved proposals. Pending review, rejected proposals, tag
    writes and other adjacent queues are contextual guidance, separate from batch exceptions.
    """

    key: str
    label: str
    count: int
    reason: str
    next_action: str
    blocking: bool
    # phaze-tzy6s.17: True when ``count`` is a FLOOR, not a total -- the producing read is capped and
    # saturated, so the real number is "count or more". The template renders "N+" and says so.
    #
    # This exists for exactly one row today, ``tagwrite``, and cannot be designed away: tag-write
    # eligibility is a Python predicate (``compute_proposed_tags`` over metadata + tracklist +
    # accepted Discogs link per candidate), so unlike ``dedupe`` and ``cue`` it has no SQL COUNT to
    # fall back on. The dishonest alternative was reporting the cap as a total, which on this screen
    # is a wrong number on the last thing an operator reads before an irreversible batch.
    at_least: bool = False
    # phaze-jl62i: True when the read behind ``count`` FAILED. ``count`` is then 0 only because the field needs a number; the row still
    # renders, with a dash and "could not be read", so an unreadable count never reads as "nothing here".
    unknown: bool = False


@dataclass(frozen=True, slots=True)
class ExecutionPreflight:
    """The complete manifest rendered by the Execute workspace before an operator commits a batch."""

    total: int
    operations: list[PreflightOperation]
    agents: list[PreflightAgent]
    conflicts: list[tuple[str, int]]
    exclusions: list[PreflightExclusion]
    can_execute: bool
    blocked_reason: str | None
    blocked_next_action: str | None
    related_work: list[PreflightExclusion] = field(default_factory=list)
    # phaze-1o8sm: what the confirm dialog names. ``files`` is the first LISTING_CAP rows the dispatch
    # will claim, ``files_more`` how many it will claim beyond those; ``skipped_files`` the first
    # LISTING_CAP approved rows it will leave unclaimed because the destination breaks a rule.
    files: list[PreflightFile] = field(default_factory=list)
    files_more: int = 0
    skipped_files: list[PreflightFile] = field(default_factory=list)
    skipped_invalid: int = 0
    # phaze-xxmru: agents the dispatch sends nothing to until they report the pre-move claim check.
    awaiting_upgrade: list[PreflightUpgradeAgent] = field(default_factory=list)
    # phaze-lolyg: approved rows the dispatch leaves unclaimed because the copy was set aside on the
    # Duplicates page. Also an exception row (key "set_aside"), so it is in ``excluded_total``.
    skipped_set_aside: int = 0
    # phaze-ys1oo: approved rows Execute cannot confirm still have the approved content. Never moved; the click sends them back to
    # review. ``back_files`` is the first LISTING_CAP of them, each with its reason; ``skipped_back`` all of them. Also an exception
    # row (key "back_to_review").
    back_files: list[PreflightFile] = field(default_factory=list)
    skipped_back: int = 0
    # phaze-ys1oo: such rows that cannot go back yet, because their file has another proposal waiting (or a newer one going back
    # with this click). Never moved, never sent back, named in the dialog with the reason. Also an exception row (key "held").
    held_files: list[PreflightFile] = field(default_factory=list)
    skipped_held: int = 0
    # phaze-np6nr: the version of the selection ``files`` was built from. The confirm dialog posts it, and the claim refuses when the
    # selection no longer has it (services/execution_dispatch.claim_listed_selection).
    selection_version: str = ""

    @property
    def excluded_total(self) -> int:
        """Sum of exception row counts; an operation count only when conflicts are absent.

        Conflicts count destinations and block the entire batch, so that view presents per-row
        units instead of an aggregate. An actionable confirmation contains only revoked operations.
        """
        return sum(exclusion.count for exclusion in self.exclusions)

    @property
    def untouched_total(self) -> int:
        """The exceptions a click leaves exactly as they are: every one but the rows it sends back to review (phaze-ys1oo)."""
        return self.excluded_total - self.skipped_back

    @property
    def excluded_total_at_least(self) -> bool:
        """Whether batch exceptions contain a capped count; adjacent queue floors never contribute."""
        return any(exclusion.at_least for exclusion in self.exclusions)


async def get_execution_preflight(
    session: AsyncSession,
    *,
    pending: int,
    rejected: int,
    tagwrite_pending: int | None = 0,
    tagwrite_pending_at_least: bool = False,
    dedupe_pending: int = 0,
    cue_pending: int | None = 0,
) -> ExecutionPreflight:
    """Assemble the Execute preflight manifest. Read-only; no enqueue, no commit, no Redis.

    ``pending`` and ``rejected`` come from the caller's existing ``get_proposal_stats`` read rather
    than being re-queried here -- the Execute stage already loads it for the counter row, and one
    aggregate read serving both keeps the two counts on the page consistent by construction.

    The three ``*_pending`` counts describe adjacent work that this control does NOT dispatch. They
    default to 0 so a caller that cannot cheaply obtain them degrades to omitting the row rather
    than reporting a confident zero it did not measure.

    ``tagwrite_pending`` and ``cue_pending`` may be ``None`` (phaze-jl62i): the read failed, so the count is UNKNOWN, which is not 0. The
    row is kept, marked ``unknown``, and rendered as a dash with "could not be read". Neither count decides what moves (both are adjacent
    work this control does not dispatch), so Execute stays available; the page just never says "nothing excluded" over a failed read.

    The listing (``files``) is the set approved when this was built. ``selection_version`` is that set's version: the confirm dialog
    posts it, and a click after any approval, edit, undo or agent change that alters the set claims nothing and shows the new list
    (phaze-np6nr).

    ``tagwrite_pending_at_least`` extends that same honesty rule to the other end of the range
    (phaze-tzy6s.17). A caller whose count is a saturated cap rather than a total passes True, and the
    row renders "N+". A caller that reported a capped read's length as a total would satisfy the letter
    of the paragraph above -- it measured something -- while breaking its intent, which is that no
    number on this manifest asserts more precision than the read behind it actually has.
    """
    # Ordered to match start_execution: collisions gate everything, so they are read first.
    conflicts = await detect_collisions(session)
    selection = await get_approved_dispatch_selection(session)
    groups, invalid_rows, upgrade_counts, set_aside_rows = selection.groups, selection.invalid, selection.awaiting_upgrade, selection.set_aside
    back_rows = selection.back_to_review
    held_rows = selection.held
    skipped_revoked = await count_revoked_skipped_proposals(session)
    awaiting_upgrade = await _resolve_upgrade_agents(session, upgrade_counts)

    agent_names = await _resolve_agent_names(session, list(groups))
    agent_roots = await _resolve_agent_scan_roots(session, list(groups))

    rename_in_place = 0
    moves = 0
    agents: list[PreflightAgent] = []
    for agent_id, items in groups.items():
        for item in items:
            if item.proposed_path:
                moves += 1
            else:
                rename_in_place += 1
        agents.append(PreflightAgent(agent_id=agent_id, name=agent_names.get(agent_id, agent_id), count=len(items)))
    agents.sort(key=lambda agent: (-agent.count, agent.name))

    total = rename_in_place + moves
    listed = [
        PreflightFile(agent_id, item.source_path, _resolved_destination(item, agent_roots.get(agent_id, ())))
        for agent_id, items in groups.items()
        for item in items
    ]
    skipped_files = [
        PreflightFile("", item.source_path, _destination(item.proposed_path, item.proposed_filename), describe_violations(violations))
        for item, violations in invalid_rows[:LISTING_CAP]
    ]
    back_files = [
        PreflightFile("", item.source_path, _destination(item.proposed_path, item.proposed_filename), BACK_TO_REVIEW_REASONS[reason])
        for item, reason in back_rows[:LISTING_CAP]
    ]
    held_files = [
        PreflightFile("", item.source_path, _destination(item.proposed_path, item.proposed_filename), HELD_REASONS[reason])
        for item, reason in held_rows[:LISTING_CAP]
    ]

    operations: list[PreflightOperation] = []
    if moves:
        operations.append(
            PreflightOperation(
                key="move",
                label="Move to new destination",
                count=moves,
                consequence=_MOVE_CONSEQUENCE,
                reversibility=_MOVE_REVERSIBILITY,
            )
        )
    if rename_in_place:
        operations.append(
            PreflightOperation(
                key="rename",
                label="Rename in place",
                count=rename_in_place,
                consequence=_RENAME_CONSEQUENCE,
                reversibility=_RENAME_REVERSIBILITY,
            )
        )

    work_rows = _build_work_rows(
        conflicts=conflicts,
        skipped_revoked=skipped_revoked,
        skipped_invalid=len(invalid_rows),
        awaiting_upgrade=awaiting_upgrade,
        skipped_set_aside=len(set_aside_rows),
        skipped_back=len(back_rows),
        skipped_held=len(held_rows),
        pending=pending,
        rejected=rejected,
        tagwrite_pending=tagwrite_pending,
        tagwrite_pending_at_least=tagwrite_pending_at_least,
        dedupe_pending=dedupe_pending,
        cue_pending=cue_pending,
    )

    # Two distinct disabled states, and they need different words. A collision means "you must fix
    # something"; an empty approved set means "there is nothing to do yet". Collapsing them into one
    # greyed-out button with no explanation is the defect this bead exists to close.
    blocked_reason: str | None = None
    blocked_next_action: str | None = None
    if conflicts:
        blocked_reason = (
            f"{len(conflicts)} destination{'' if len(conflicts) == 1 else 's'} would receive more than one file. "
            "Execution is blocked for the whole batch, not just the conflicting rows."
        )
        blocked_next_action = "Resolve the conflicting destinations in Changes Review, then return here."
    elif total == 0 and back_rows:
        # phaze-ys1oo: nothing moves, but the click still has work: it sends those rows back to review. Not blocked.
        pass
    elif total == 0 and held_rows and not invalid_rows and not skipped_revoked and not awaiting_upgrade and not set_aside_rows:
        # phaze-ys1oo: nothing moves and nothing can go back yet, so there is no button to press: it would do nothing.
        blocked_reason = HELD_BLOCKED_REASON
        blocked_next_action = "Approve or reject those proposals in Changes Review (Needs Review), then return here."
    elif total == 0 and invalid_rows and not skipped_revoked and not awaiting_upgrade and not set_aside_rows and not held_rows:
        blocked_reason = "Every approved operation has a destination that breaks the name or folder rules."
        blocked_next_action = "Edit those destinations in Changes Review, then return here."
    elif total == 0 and skipped_revoked and not awaiting_upgrade and not set_aside_rows and not held_rows:
        blocked_reason = "All approved operations belong to revoked agents."
        blocked_next_action = "Re-register the owning agents in Operations before executing these approved changes."
    elif total == 0 and awaiting_upgrade and not skipped_revoked and not invalid_rows and not set_aside_rows and not held_rows:
        blocked_reason = f"Every approved operation belongs to an agent that {_upgrade_blocked_phrase(awaiting_upgrade)}: {_names(awaiting_upgrade)}."
        blocked_next_action = _upgrade_next_action(awaiting_upgrade)
    elif total == 0 and set_aside_rows and not skipped_revoked and not invalid_rows and not awaiting_upgrade and not held_rows:
        blocked_reason = "Every approved operation is for a copy that was set aside on the Duplicates page."
        blocked_next_action = _SET_ASIDE_NEXT_ACTION
    elif total == 0 and (awaiting_upgrade or set_aside_rows or held_rows):
        blocked_reason = "No approved operation can be sent yet. Each one is listed under the exceptions below with its reason."
        blocked_next_action = "Work through those exceptions, then return here."
    elif total == 0:
        blocked_reason = "No approved proposals are ready to execute."
        blocked_next_action = "Approve filename and destination changes in Changes Review first."

    return ExecutionPreflight(
        total=total,
        operations=operations,
        agents=agents,
        conflicts=conflicts,
        exclusions=[row for row in work_rows if row.key in _BATCH_EXCEPTION_KEYS],
        related_work=[row for row in work_rows if row.key not in _BATCH_EXCEPTION_KEYS],
        can_execute=(total > 0 or bool(back_rows)) and not conflicts,
        blocked_reason=blocked_reason,
        blocked_next_action=blocked_next_action,
        files=listed[:LISTING_CAP],
        files_more=max(len(listed) - LISTING_CAP, 0),
        skipped_files=skipped_files,
        skipped_invalid=len(invalid_rows),
        awaiting_upgrade=awaiting_upgrade,
        skipped_set_aside=len(set_aside_rows),
        back_files=back_files,
        skipped_back=len(back_rows),
        held_files=held_files,
        skipped_held=len(held_rows),
        selection_version=selection.version,
    )


_BATCH_EXCEPTION_KEYS = frozenset({"conflict", "revoked", "invalid", "upgrade", "set_aside", "back_to_review", "held"})
"""Rows that are this batch's own exceptions; every other work row is adjacent guidance."""

BACK_TO_REVIEW_REASONS: dict[SentBackReason, str] = {
    "content_changed": "Its content changed after it was approved.",
    "approval_unrecorded": "phaze has no record of which content of this file was approved, so Execute cannot check it.",
}
"""The one sentence per :data:`~phaze.services.execution_dispatch.SentBackReason`, for the dialog and the review row (phaze-ys1oo)."""

HELD_REASONS: dict[HeldReason, str] = {
    "pending_sibling": "Another proposal for this file is waiting in Needs review. Decide that one first.",
    "newer_sibling": "A newer approved proposal for this file goes back to review with this click. Decide that one first.",
}
"""The one sentence per :data:`~phaze.services.execution_dispatch.HeldReason`, for the dialog (phaze-ys1oo)."""

HELD_BLOCKED_REASON = (
    "No approved operation can be sent: Execute cannot confirm the approved content of these files, and each one has another"
    " proposal waiting for review, so it cannot go back to review yet."
)
"""Why Execute is off when only held rows remain (phaze-ys1oo): a button there would do nothing.

Only ``pending_sibling`` rows can be left alone: a ``newer_sibling`` row needs a newer row that itself goes back, and that row is
then ``back_to_review``, so the sentence "another proposal waiting for review" is true whenever it is shown.
"""


_SET_ASIDE_NEXT_ACTION = "Nothing to do. To move one, undo its group on the Duplicates page (Resolved); its approval is kept."


def _names(agents: Sequence[PreflightUpgradeAgent]) -> str:
    return ", ".join(agent.name for agent in agents)


def _is_old(agent: PreflightUpgradeAgent) -> bool:
    """A live agent whose execute lane reports without the claim check: the only state an upgrade fixes."""
    return agent.status == "alive" and agent.execute_lane == "old"


def execute_lane_state(last_status: Any, versions: Sequence[str]) -> Literal["old", "silent"]:
    """Why a LIVE agent has no current execute claim: its image is old, or its execute worker is not reporting (phaze-yic78).

    Every lane keeps the agent's ``last_seen_at`` fresh, so a live agent can still have a silent execute worker. Silent: the
    lane never reported, or reported the capability and then went quiet (its receipt is older than the liveness window), or
    the agent already runs this server's version, which has the check. Old: the lane's beat is there and carries no claim check.
    """
    if list(versions) == [APP_VERSION]:
        return "silent"
    status = lane_status(last_status, execute_lane())
    if status is None or status.get(EXECUTE_CLAIM_CAPABILITY) is True:
        return "silent"
    return "old"


def _upgrade_label(agents: Sequence[PreflightUpgradeAgent]) -> str:
    if all(_is_old(agent) for agent in agents):
        return "Agent must be upgraded"
    if not any(_is_old(agent) for agent in agents):
        return "Agent is not reporting"
    return "Agent is not ready"


def _upgrade_blocked_phrase(agents: Sequence[PreflightUpgradeAgent]) -> str:
    if all(_is_old(agent) for agent in agents):
        return "must be upgraded first"
    if not any(_is_old(agent) for agent in agents):
        return "is not reporting"
    return "is not ready"


def _agent_reason(agent: PreflightUpgradeAgent) -> str:
    if agent.status == "alive" and agent.execute_lane == "silent":
        return (
            f"{agent.name}'s {execute_lane()} worker is not reporting{f' (last reported {agent.lane_seen})' if agent.lane_seen else ''}, "
            f"although the agent's other workers are. Only that worker moves files."
        )
    if agent.status == "alive":
        return (
            f"{agent.described} has not reported, within the last {AGENT_LIVENESS_ALIVE_SECONDS} seconds, "
            f"that the {execute_lane()} worker re-checks each proposal before moving its file. Images older than that check never report it."
        )
    if agent.status == "revoked":
        return f"{agent.name}'s access was revoked, so no executor can reach its files."
    if agent.status == "never":
        return f"{agent.name} has never reported."
    return f"{agent.name} is not reporting (last seen {agent.last_seen})."


def _upgrade_reason(agents: Sequence[PreflightUpgradeAgent]) -> str:
    return " ".join(_agent_reason(agent) for agent in agents) + " These operations stay Approved and are not sent."


def _upgrade_next_action(agents: Sequence[PreflightUpgradeAgent]) -> str:
    old = [agent for agent in agents if _is_old(agent)]
    revoked = [agent for agent in agents if agent.status == "revoked"]
    silent = [agent for agent in agents if agent.status in {"never", "stale", "dead"} or (agent.status == "alive" and agent.execute_lane == "silent")]
    steps: list[str] = []
    if old:
        steps.append(f"Upgrade {_names(old)}: set PHAZE_IMAGE_TAG={APP_VERSION} in that host's .env, then run just up-agent there.")
    if silent:
        steps.append(f"Start {_names(silent)}: run just up-agent on its host, then come back.")
    if revoked:
        steps.append(f"Re-register {_names(revoked)} in Operations (a revoked agent cannot be started again), then come back.")
    return " ".join(steps) + " Once it reports in, those operations are sent with the next batch."


def _build_work_rows(
    *,
    conflicts: list[tuple[str, int]],
    skipped_revoked: int,
    pending: int,
    rejected: int,
    tagwrite_pending: int | None,
    dedupe_pending: int,
    cue_pending: int | None,
    tagwrite_pending_at_least: bool = False,
    skipped_invalid: int = 0,
    awaiting_upgrade: Sequence[PreflightUpgradeAgent] = (),
    skipped_set_aside: int = 0,
    skipped_back: int = 0,
    skipped_held: int = 0,
) -> list[PreflightExclusion]:
    """Batch exceptions and adjacent guidance, blocking first, then zero-count rows dropped.

    Zero-count rows are dropped rather than rendered as "0 excluded": a manifest's job is to make
    the exceptions visible, and a wall of zeroes buries the one row that is non-zero.
    """
    candidates = [
        PreflightExclusion(
            key="conflict",
            label="Destination conflicts",
            count=len(conflicts),
            reason="Two or more approved files target the same destination path.",
            next_action="Resolve in Changes Review — execution is blocked until none remain.",
            blocking=True,
        ),
        PreflightExclusion(
            key="revoked",
            label="Owned by a revoked agent",
            count=skipped_revoked,
            reason="The agent that owns these files has been revoked, so no executor can reach them.",
            next_action="Re-register the agent in Operations, then execute again.",
            blocking=False,
        ),
        PreflightExclusion(
            key="invalid",
            label="Destination breaks a name or folder rule",
            count=skipped_invalid,
            reason="These approved rows are left unclaimed at dispatch, so they will not move.",
            next_action="Edit the destination in Changes Review, then execute again.",
            blocking=False,
        ),
        PreflightExclusion(
            key="upgrade",
            label=_upgrade_label(awaiting_upgrade),
            count=sum(agent.count for agent in awaiting_upgrade),
            reason=_upgrade_reason(awaiting_upgrade) if awaiting_upgrade else "",
            next_action=_upgrade_next_action(awaiting_upgrade) if awaiting_upgrade else "",
            blocking=False,
        ),
        PreflightExclusion(
            key="set_aside",
            label="Copy set aside as a duplicate",
            count=skipped_set_aside,
            reason="These copies were set aside on the Duplicates page, so they stay Approved and are not moved.",
            next_action=_SET_ASIDE_NEXT_ACTION,
            blocking=False,
        ),
        PreflightExclusion(
            key="back_to_review",
            label="Goes back to review",
            count=skipped_back,
            reason="Execute cannot confirm these files still have the content that was approved, so they are not moved."
            " Pressing Execute sends them back to review. The list in the confirm dialog gives each file's reason.",
            next_action="Review them again in Changes Review (Needs Review) once Execute has sent them back.",
            blocking=False,
        ),
        PreflightExclusion(
            key="held",
            label="Waiting for another proposal",
            count=skipped_held,
            reason="Execute cannot confirm these files still have the content that was approved, but each one has another proposal"
            " of the same file to decide first: one waiting in Needs review, or a newer approved one that goes back to review with"
            " this click. A file waits in review with one proposal at a time, so these stay approved and are not moved.",
            next_action="Decide the other proposal of each file in Changes Review (Needs Review); a newer approved one is there once"
            " Execute has sent it back. Then return here and press Execute again.",
            blocking=False,
        ),
        PreflightExclusion(
            key="pending",
            label="Still needs review",
            count=pending,
            reason="Not yet approved. Only approved proposals are executed.",
            next_action="Review them in Changes Review.",
            blocking=False,
        ),
        PreflightExclusion(
            key="rejected",
            label="Rejected",
            count=rejected,
            reason="Explicitly rejected. These are never executed.",
            next_action="No action needed.",
            blocking=False,
        ),
        PreflightExclusion(
            key="tagwrite",
            label="Tag writes",
            count=tagwrite_pending or 0,
            reason=(
                "Tag writes are authorized and dispatched separately; this control does not run them."
                + (" At least this many — the queue scan is capped, so the real number may be higher." if tagwrite_pending_at_least else "")
            ),
            next_action="Dispatch them from the Tag Changes section of Changes Review.",
            blocking=False,
            at_least=tagwrite_pending_at_least and tagwrite_pending is not None,
            unknown=tagwrite_pending is None,
        ),
        PreflightExclusion(
            key="dedupe",
            label="Duplicate groups",
            count=dedupe_pending,
            reason="Duplicate resolution is its own decision and is not part of an execute batch.",
            next_action="Resolve them in Duplicates.",
            blocking=False,
        ),
        PreflightExclusion(
            key="cue",
            label="Cue sheets",
            count=cue_pending or 0,
            reason="Cue sheets are generated artifacts, not file operations, and are written on their own stage.",
            next_action="Generate them in Cue sheets.",
            blocking=False,
            unknown=cue_pending is None,
        ),
    ]
    return [exclusion for exclusion in candidates if exclusion.count > 0 or exclusion.unknown]


def _execute_lane_seen(last_status: Any, now: datetime) -> str | None:
    """How long ago the execute lane last reported, from its capability receipt; ``None`` when it has none (never, or unreadable)."""
    status = lane_status(last_status, execute_lane())
    receipt = status.get(f"{EXECUTE_CLAIM_CAPABILITY}_received_at") if status else None
    try:
        return relative_time(datetime.fromisoformat(receipt), now=now) if isinstance(receipt, str) else None
    except ValueError:
        return None


async def get_agents_holding_unsendable_work(session: AsyncSession) -> list[PreflightUpgradeAgent]:
    """The agents that hold approved rows the next dispatch would leave unsent because the agent is not ready (phaze-yic78).

    The same rule as the Execute preflight's ``awaiting_upgrade``: an approved row that is not a set-aside copy, on a
    non-revoked agent that has not reported the claim check (:func:`execute_capable_agent_ids`). Summary names these agents
    with :func:`describe_unsendable_agents`, the words Execute itself uses. One grouped count, no row read.
    """
    capable = await execute_capable_agent_ids(session)
    result = await session.execute(
        select(FileRecord.agent_id, func.count())
        .select_from(RenameProposal)
        .join(FileRecord, RenameProposal.file_id == FileRecord.id)
        .join(Agent, FileRecord.agent_id == Agent.id)
        # phaze-ys1oo: a row that goes back to review does so whatever its agent, so it is not this agent's unsendable work.
        .where(RenameProposal.status == ProposalStatus.APPROVED, Agent.revoked_at.is_(None), ~dedup_resolved_clause(), ~back_to_review_clause())
        .group_by(FileRecord.agent_id)
    )
    return await _resolve_upgrade_agents(session, {agent_id: int(count) for agent_id, count in result.all() if agent_id not in capable})


def describe_unsendable_agents(agents: Sequence[PreflightUpgradeAgent]) -> tuple[str, str]:
    """``(what is wrong, what to do)`` for ``agents``, in the exact sentences the Execute page shows for them."""
    return _upgrade_reason(agents), _upgrade_next_action(agents)


async def _resolve_agent_names(session: AsyncSession, agent_ids: list[str]) -> dict[str, str]:
    """Map agent id -> display name, mirroring ``start_execution``'s own name resolution."""
    if not agent_ids:
        return {}

    result = await session.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids)))
    return {row.id: row.name for row in result.all()}


async def _resolve_upgrade_agents(session: AsyncSession, counts: dict[str, int]) -> list[PreflightUpgradeAgent]:
    """The agents behind ``counts`` with their names and reported versions, most rows first."""
    if not counts:
        return []

    result = await session.execute(select(Agent).where(Agent.id.in_(list(counts))))
    now = datetime.now(UTC)
    agents = [
        PreflightUpgradeAgent(
            agent.id,
            agent.name,
            counts[agent.id],
            tuple(agent_versions(agent.last_status)),
            classify(agent, now),
            relative_time(agent.last_seen_at, now=now),
            execute_lane_state(agent.last_status, agent_versions(agent.last_status)),
            _execute_lane_seen(agent.last_status, now),
        )
        for agent in result.scalars().all()
    ]
    return sorted(agents, key=lambda agent: (-agent.count, agent.name))


async def _resolve_agent_scan_roots(session: AsyncSession, agent_ids: list[str]) -> dict[str, list[str]]:
    """Map agent id -> its scan roots, in the order the agent resolves a source against them."""
    if not agent_ids:
        return {}

    result = await session.execute(select(Agent.id, Agent.scan_roots).where(Agent.id.in_(agent_ids)))
    return {row.id: list(row.scan_roots or []) for row in result.all()}
