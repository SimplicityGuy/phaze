"""Which agents may be sent a task whose safety depends on agent-side code (phaze-xxmru).

An agent reports optional capabilities in its heartbeat (:data:`phaze.schemas.agent_heartbeat.OPTIONAL_CAPABILITIES`),
and the heartbeat route stores each one with a ``<name>_received_at`` receipt time. A capability counts only
while that receipt is younger than the liveness window, and only from the LANE that runs the task: every lane
keeps the agent's ``last_seen_at`` fresh, so an agent-wide reading would let a live analyze lane vouch for a
dead or downgraded meta lane (phaze-0mz55).

Execute dispatch (phaze-xxmru). An agent image older than the pre-move claim check (phaze-hbfms, PR #860)
moves whatever its queued job names. The claim (:func:`phaze.services.execution_dispatch.claim_approved_proposals`)
and the Execute preflight (:func:`phaze.services.execution_dispatch.get_approved_dispatch_selection`) both ask
:func:`execute_capable_agent_ids`, so the page and the dispatch cannot disagree about which agents get work.
A capability flag, not a version comparison: the server is upgraded before agents (docs/deployment.md), so
a version-equality rule would block dispatch during every rollout, and an agent with the check stays
eligible whatever its version string says.

No database import beyond the model: the agent worker imports the capability names from here as well.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from phaze.constants import AGENT_LIVENESS_ALIVE_SECONDS
from phaze.models.agent import Agent
from phaze.services.enqueue_router import lane_for_task


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


EXECUTE_TASK = "execute_approved_batch"
EXECUTE_CLAIM_CAPABILITY = "execute_claim_v1"


def execute_lane() -> str:
    """The lane whose worker runs execute jobs, and so the lane whose heartbeat must carry the capability."""
    return lane_for_task(EXECUTE_TASK)


def lane_status(last_status: Any, lane: str) -> dict[str, Any] | None:
    """The stored beat of ``lane``, or the whole status for an unlaned (all-mode) agent; ``None`` when unreadable.

    ``last_status`` is agent-written JSON, so anything but an object grants nothing.
    """
    if not isinstance(last_status, dict):
        return None
    lanes = last_status.get("lanes")
    status = lanes.get(lane) if isinstance(lanes, dict) else last_status
    return status if isinstance(status, dict) else None


def capability_is_current(status: dict[str, Any], capability: str, *, now: datetime | None = None) -> bool:
    """``capability`` is ``True`` in ``status`` and was received within the liveness window."""
    if status.get(capability) is not True:
        return False
    try:
        received = datetime.fromisoformat(status[f"{capability}_received_at"])
        age = ((now or datetime.now(UTC)) - received).total_seconds()
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= age < AGENT_LIVENESS_ALIVE_SECONDS


def has_execute_claim(last_status: Any, *, now: datetime | None = None) -> bool:
    """The agent's execute lane reported, within the liveness window, that it re-checks each claim before a move."""
    status = lane_status(last_status, execute_lane())
    return status is not None and capability_is_current(status, EXECUTE_CLAIM_CAPABILITY, now=now)


def agent_versions(last_status: Any) -> list[str]:
    """Every distinct ``agent_version`` the agent's lanes last reported, sorted; empty when none did.

    Lanes are separate containers, so during a rollout one agent can run two images at once. The top-level
    value is only the most recent beat's, so it is read only for an unlaned agent.
    """
    if not isinstance(last_status, dict):
        return []
    lanes = last_status.get("lanes")
    beats = [beat for beat in lanes.values() if isinstance(beat, dict)] if isinstance(lanes, dict) else [last_status]
    return sorted({version for beat in beats if isinstance(version := beat.get("agent_version"), str) and version})


async def execute_capable_agent_ids(session: AsyncSession) -> frozenset[str]:
    """Ids of the non-revoked agents an execute job may be sent to right now."""
    now = datetime.now(UTC)
    rows = await session.execute(select(Agent.id, Agent.last_status).where(Agent.revoked_at.is_(None)))
    return frozenset(row.id for row in rows.all() if has_execute_claim(row.last_status, now=now))
