"""phaze-yic78: a live agent whose execute worker is silent is told to start it, not to upgrade it.

Every lane keeps the agent's ``last_seen_at`` fresh, so an agent can be ``alive`` while only its execute worker
has stopped reporting. "Upgrade" is kept for an execute lane that reports WITHOUT the claim check.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from phaze.constants import AGENT_LIVENESS_ALIVE_SECONDS
from phaze.services.agent_capabilities import execute_lane
from phaze.services.execution_preflight import get_execution_preflight
from phaze.version import APP_VERSION
from tests.review.routers.test_execute_agent_capability import _agent_with, _blocked
from tests.review.routers.test_execution_claim import _proposal, app_client, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _stale_receipt() -> str:
    return (datetime.now(UTC) - timedelta(seconds=max(AGENT_LIVENESS_ALIVE_SECONDS + 60, 360))).isoformat()


def _other_lane() -> dict[str, Any]:
    return {"agent_version": "2026.11.0", "worker_pid": 7, "queue_depth": 0}


async def test_an_agent_whose_only_execute_worker_is_missing_is_told_to_start_it_not_to_upgrade(session: AsyncSession) -> None:
    """The analyze lane beats, the execute lane never did: start it. The old image version of the lane that did report is irrelevant."""
    await _agent_with(session, "store-a", {"lanes": {"other": _other_lane()}}, seen_ago=5)

    preflight = await _blocked(session, "store-a")
    (row,) = preflight.exclusions

    assert preflight.blocked_reason == "Every approved operation belongs to an agent that is not reporting: store-a."
    assert row.label == "Agent is not reporting"
    assert f"store-a's {execute_lane()} worker is not reporting" in row.reason
    assert "other workers are" in row.reason
    assert "last seen" not in row.reason and "last reported" not in row.reason, "no beat of the execute lane, so no time is claimed"
    assert preflight.blocked_next_action is not None
    assert preflight.blocked_next_action.startswith("Start store-a: run just up-agent on its host")
    for words in (row.reason, row.label, preflight.blocked_next_action):
        assert "upgrade" not in words.lower() and "PHAZE_IMAGE_TAG" not in words


async def test_an_execute_worker_that_reported_the_check_and_went_quiet_is_silent_not_old(session: AsyncSession) -> None:
    beat = {"agent_version": "2026.12.3", "execute_claim_v1": True, "execute_claim_v1_received_at": _stale_receipt()}
    await _agent_with(session, "store-a", {"lanes": {execute_lane(): beat, "other": _other_lane()}}, seen_ago=5)

    preflight = await _blocked(session, "store-a")

    assert preflight.exclusions[0].label == "Agent is not reporting"
    assert preflight.blocked_next_action is not None and "just up-agent" in preflight.blocked_next_action
    # The time is the EXECUTE lane's own last beat (about 6 minutes ago), never the agent's last_seen (5 s ago, kept fresh by other lanes).
    assert "worker is not reporting (last reported 6m ago)" in preflight.exclusions[0].reason
    assert "last seen" not in preflight.exclusions[0].reason


async def test_an_execute_lane_that_reports_without_the_check_is_old_and_told_to_upgrade(session: AsyncSession) -> None:
    await _agent_with(session, "old-nas", {"lanes": {execute_lane(): _other_lane()}}, seen_ago=5)

    preflight = await _blocked(session, "old-nas")

    assert preflight.exclusions[0].label == "Agent must be upgraded"
    assert preflight.blocked_next_action is not None
    assert preflight.blocked_next_action.startswith(f"Upgrade old-nas: set PHAZE_IMAGE_TAG={APP_VERSION}")


async def test_an_agent_already_at_the_current_version_is_never_told_to_upgrade(session: AsyncSession) -> None:
    """It runs the version that has the check, so a missing claim means its worker is not reporting."""
    beat = {"agent_version": APP_VERSION, "worker_pid": 7, "queue_depth": 0}
    await _agent_with(session, "store-a", {"lanes": {execute_lane(): beat}}, seen_ago=5)

    preflight = await _blocked(session, "store-a")

    assert preflight.exclusions[0].label == "Agent is not reporting"
    assert "upgrade" not in (preflight.blocked_next_action or "").lower()


async def test_mixed_old_and_silent_worker_agents_each_get_their_own_words(session: AsyncSession) -> None:
    await _agent_with(session, "old-nas", {"agent_version": "2026.11.0"}, seen_ago=5)
    await _agent_with(session, "store-a", {"lanes": {"other": _other_lane()}}, seen_ago=5)
    for agent_id in ("old-nas", "store-a"):
        await _proposal(session, agent_id=agent_id)

    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    (row,) = preflight.exclusions

    assert row.label == "Agent is not ready"
    assert f"Upgrade old-nas: set PHAZE_IMAGE_TAG={APP_VERSION}" in row.next_action
    assert "Start store-a: run just up-agent on its host" in row.next_action


async def test_summary_reads_the_agents_holding_unsendable_work_with_execute_s_own_words(session: AsyncSession) -> None:
    """phaze-yic78: the Summary attention item and the Execute exclusion come from one rule and one set of sentences."""
    from phaze.services.execution_preflight import describe_unsendable_agents, get_agents_holding_unsendable_work

    await _agent_with(session, "store-a", {"lanes": {"other": _other_lane()}}, seen_ago=5)
    await _agent_with(session, "store-b", None, seen_ago=480)
    from tests._execute_capability import execute_capable_status

    await _agent_with(session, "fine", execute_capable_status(), seen_ago=1)
    for agent_id in ("store-a", "store-b", "fine"):
        await _proposal(session, agent_id=agent_id)

    agents = await get_agents_holding_unsendable_work(session)
    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    reason, action = describe_unsendable_agents(agents)

    assert sorted(agent.agent_id for agent in agents) == ["store-a", "store-b"]
    assert (reason.removesuffix(" These operations stay Approved and are not sent."), action) == (
        preflight.exclusions[0].reason.removesuffix(" These operations stay Approved and are not sent."),
        preflight.exclusions[0].next_action,
    )
    assert "store-b is not reporting (last seen 8m ago)" in reason
    assert await get_agents_holding_unsendable_work(session) == agents
