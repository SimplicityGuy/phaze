"""A heartbeat status that lets the controller send Execute work to an agent (phaze-xxmru).

The claim and the Execute preflight send ``execute_approved_batch`` only to an agent whose execute lane
reported ``execute_claim_v1`` within the liveness window (``phaze.services.agent_capabilities``). A test
agent that should receive Execute work is seeded with this ``last_status``; one that should not is not.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import update

from phaze.models.agent import Agent
from phaze.services.agent_capabilities import EXECUTE_CLAIM_CAPABILITY


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def execute_capable_status(*, agent_version: str = "test", received_at: datetime | None = None) -> dict[str, Any]:
    """An unlaned (all-mode) agent's stored beat, carrying a fresh execute-claim capability."""
    return {
        "agent_version": agent_version,
        EXECUTE_CLAIM_CAPABILITY: True,
        f"{EXECUTE_CLAIM_CAPABILITY}_received_at": (received_at or datetime.now(UTC)).isoformat(),
    }


async def mark_execute_capable(session: AsyncSession, *agent_ids: str) -> None:
    """Give already-seeded agents a fresh execute-claim capability, inside the test's own transaction."""
    await session.execute(update(Agent).where(Agent.id.in_(agent_ids)).values(last_status=execute_capable_status()))
    await session.flush()
