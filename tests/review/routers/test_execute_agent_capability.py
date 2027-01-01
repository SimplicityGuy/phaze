# ruff: noqa: F811
"""phaze-xxmru: Execute sends file moves only to agents whose execute lane reports the pre-move claim check.

An agent image older than the claim check (phaze-hbfms, PR #860) moves whatever its queued job names, even a
proposal the operator released or re-reviewed after dispatch. The controller now claims, and the Execute
preflight lists as runnable, only rows on an agent whose execute lane reported ``execute_claim_v1`` within the
liveness window (``phaze.services.agent_capabilities``). Every other row stays APPROVED, and the Execute page
names the agent to upgrade. A capability, not a version: an agent with the check gets work whatever its
version string says.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
import pytest

from phaze.constants import AGENT_LIVENESS_ALIVE_SECONDS
from phaze.database import get_session
from phaze.main import create_app
from phaze.models.agent import Agent
from phaze.models.proposal import ProposalStatus
from phaze.services.agent_capabilities import agent_versions, capability_is_current, execute_lane, has_execute_claim, lane_status
from phaze.services.execution_dispatch import ReadyCandidates, count_ready, get_approved_dispatch_selection, read_ready_candidates
from phaze.services.execution_preflight import PreflightUpgradeAgent, _upgrade_next_action, _upgrade_reason, get_execution_preflight
from phaze.version import APP_VERSION
from tests._execute_capability import execute_capable_status
from tests._execute_start import post_execute_start
from tests._same_origin import SAME_ORIGIN_HEADERS
from tests.review.routers.test_execution_claim import _proposal, _row, app_client, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    from collections.abc import Callable
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession


def _iso(delta_seconds: float = 0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=delta_seconds)).isoformat()


def _laned(**lanes: dict[str, Any]) -> dict[str, Any]:
    return {"agent_version": "top-level-is-the-latest-beat-only", "lanes": lanes}


_FRESH_CLAIM = {"agent_version": "2026.12.3", "execute_claim_v1": True}

# Every shape a stored status can take that must NOT let an agent receive an execute job. Each is BUILT when the
# test runs, never at import: a receipt stamped at collection is minutes old by the time a long suite reaches it.
_NOT_CAPABLE: dict[str, Callable[[], Any]] = {
    "older image, no flag": lambda: {"agent_version": "2026.11.0", "worker_pid": 7, "queue_depth": 0},
    "never beat": lambda: None,
    "flag false": lambda: {"agent_version": "2026.12.3", "execute_claim_v1": False, "execute_claim_v1_received_at": _iso()},
    "flag without receipt": lambda: {"agent_version": "2026.12.3", "execute_claim_v1": True},
    "stale receipt": lambda: {**_FRESH_CLAIM, "execute_claim_v1_received_at": _iso(-AGENT_LIVENESS_ALIVE_SECONDS - 1)},
    "receipt from the future": lambda: {**_FRESH_CLAIM, "execute_claim_v1_received_at": _iso(3600)},
    "unparseable receipt": lambda: {**_FRESH_CLAIM, "execute_claim_v1_received_at": "yesterday"},
    # A live analyze lane must not vouch for the lane that runs execute jobs (phaze-0mz55).
    "only another lane has it": lambda: _laned(
        analyze={**_FRESH_CLAIM, "execute_claim_v1_received_at": _iso()}, meta={"agent_version": "2026.11.0", "queue_depth": 0}
    ),
    "execute lane not an object": lambda: _laned(meta="garbage"),
    "status not an object": lambda: ["garbage"],
}

# Every shape that MUST still get work, built the same way.
_CAPABLE: dict[str, Callable[[], dict[str, Any]]] = {
    "newer version": lambda: execute_capable_status(agent_version="2027.1.0"),
    "older version": lambda: execute_capable_status(agent_version="2026.1.0"),
    "dev build": lambda: execute_capable_status(agent_version="0.0.0+dev"),
    "laned, analyze still on an old image": lambda: _laned(
        meta={"agent_version": "2026.12.3", "execute_claim_v1": True, "execute_claim_v1_received_at": _iso()},
        analyze={"agent_version": "2026.11.0", "queue_depth": 3},
    ),
    "older receipt inside the window": lambda: execute_capable_status(
        received_at=datetime.now(UTC) - timedelta(seconds=AGENT_LIVENESS_ALIVE_SECONDS // 2)
    ),
}


async def _agent_with(session: AsyncSession, agent_id: str, last_status: Any, *, seen_ago: float | None = 0, revoked: bool = False) -> None:
    """``seen_ago`` is seconds since the last heartbeat; ``None`` is an agent that never reported."""
    last_seen = None if seen_ago is None else datetime.now(UTC) - timedelta(seconds=seen_ago)
    session.add(
        Agent(
            id=agent_id,
            name=agent_id,
            scan_roots=["/music"],
            last_status=last_status,
            last_seen_at=last_seen,
            revoked_at=datetime.now(UTC) if revoked else None,
        )
    )
    await session.commit()


async def _start(client: AsyncClient, session: AsyncSession) -> str:
    """POST /execution/start with the listed selection's version, as the confirm dialog does (phaze-np6nr)."""
    response = await post_execute_start(client, session)
    assert response.status_code == 200, response.text
    return response.text


@pytest.mark.parametrize("shape", list(_NOT_CAPABLE))
async def test_an_agent_without_a_fresh_claim_capability_gets_no_execute_job(
    app_client: tuple[AsyncClient, AsyncMock],
    session: AsyncSession,
    shape: str,
) -> None:
    """The incapable agent's row stays APPROVED and unclaimed; the capable agent's row in the same batch is sent."""
    client, enqueue = app_client
    await _agent_with(session, "old-nas", _NOT_CAPABLE[shape]())
    await _agent_with(session, "agent-a", execute_capable_status())
    stuck = await _proposal(session, agent_id="old-nas")
    sent = await _proposal(session, agent_id="agent-a")

    await _start(client, session)

    assert [call.kwargs["agent_id"] for call in enqueue.await_args_list] == ["agent-a"]
    row = await _row(session, stuck.id)
    assert (row.status, row.exec_batch_id) == (ProposalStatus.APPROVED, None)
    assert (await _row(session, sent.id)).status == ProposalStatus.EXECUTING


@pytest.mark.parametrize("shape", list(_CAPABLE))
async def test_an_agent_with_the_capability_gets_work_whatever_its_version(
    app_client: tuple[AsyncClient, AsyncMock],
    session: AsyncSession,
    shape: str,
) -> None:
    """A capability gate, not a version gate: the server is upgraded first, so agents run other versions for a while."""
    client, enqueue = app_client
    await _agent_with(session, "agent-a", _CAPABLE[shape]())
    proposal = await _proposal(session, agent_id="agent-a")

    body = await _start(client, session)

    assert "Dispatched 1 proposal" in body
    assert [call.kwargs["agent_id"] for call in enqueue.await_args_list] == ["agent-a"]
    assert (await _row(session, proposal.id)).status == ProposalStatus.EXECUTING


async def test_the_preflight_and_the_dispatch_agree_on_which_agents_get_work(
    app_client: tuple[AsyncClient, AsyncMock],
    session: AsyncSession,
) -> None:
    """What the Execute page says will run is exactly what the claim sends, agent for agent and row for row."""
    client, enqueue = app_client
    await _agent_with(session, "agent-a", execute_capable_status())
    await _agent_with(session, "agent-b", execute_capable_status())
    await _agent_with(session, "old-nas", {"agent_version": "2026.11.0"})
    for agent_id in ("agent-a", "agent-a", "agent-b", "old-nas", "old-nas"):
        await _proposal(session, agent_id=agent_id)

    selection = await get_approved_dispatch_selection(session)
    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    await _start(client, session)

    sent = {call.kwargs["agent_id"]: [item.proposal_id for item in call.kwargs["payload"].proposals] for call in enqueue.await_args_list}
    assert sent == {agent_id: [item.proposal_id for item in items] for agent_id, items in selection.groups.items()}
    assert {agent.agent_id: agent.count for agent in preflight.agents} == {"agent-a": 2, "agent-b": 1}
    assert preflight.total == 3
    assert selection.awaiting_upgrade == {"old-nas": 2}
    assert [(agent.agent_id, agent.count) for agent in preflight.awaiting_upgrade] == [("old-nas", 2)]


async def test_the_execute_page_names_the_agent_to_upgrade(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    """The page says WHICH agent, what it last reported running, and what to do -- and that the rows wait as Approved."""
    client, _enqueue = app_client
    await _agent_with(session, "agent-a", execute_capable_status())
    await _agent_with(session, "old-nas", _laned(meta={"agent_version": "2026.11.0"}, io={"agent_version": "2026.10.1"}))
    await _proposal(session, agent_id="agent-a")
    await _proposal(session, agent_id="old-nas")

    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    assert preflight.can_execute is True
    assert [(row.key, row.count) for row in preflight.exclusions] == [("upgrade", 1)]

    body = (await client.get("/s/apply")).text
    assert "Agent must be upgraded" in body
    assert "old-nas (running 2026.10.1 and 2026.11.0)" in body
    assert f"the {execute_lane()} worker re-checks each proposal before moving its file" in body
    assert "These operations stay Approved and are not sent." in body
    assert f"Upgrade old-nas: set PHAZE_IMAGE_TAG={APP_VERSION} in that host" in body
    assert ".env, then run just up-agent there." in body
    assert "image tag this server runs" not in body
    assert "Will run — 1 operation" in body


async def test_every_approved_row_on_agents_to_upgrade_is_a_named_block(session: AsyncSession) -> None:
    """Zero runnable rows because of the gate is a block that names the agents, never "nothing approved"."""
    await _agent_with(session, "old-nas", {"agent_version": "2026.11.0"})
    await _agent_with(session, "silent-nas", None, seen_ago=None)
    await _proposal(session, agent_id="old-nas")
    await _proposal(session, agent_id="old-nas")
    await _proposal(session, agent_id="silent-nas")

    preflight = await get_execution_preflight(session, pending=0, rejected=0)

    assert (preflight.total, preflight.can_execute) == (0, False)
    assert preflight.blocked_reason == "Every approved operation belongs to an agent that is not ready: old-nas, silent-nas."
    assert preflight.blocked_next_action is not None and preflight.blocked_next_action.startswith("Upgrade old-nas:")
    assert [agent.described for agent in preflight.awaiting_upgrade] == ["old-nas (running 2026.11.0)", "silent-nas (no version reported)"]


async def test_mixed_exceptions_with_nothing_runnable_point_at_the_exception_list(session: AsyncSession) -> None:
    """Revoked AND upgrade-blocked rows: neither single-cause sentence would be true, so the block says to read the list."""
    await _agent_with(session, "old-nas", {"agent_version": "2026.11.0"})
    session.add(Agent(id="gone", name="gone", scan_roots=["/music"], revoked_at=datetime.now(UTC), last_status=execute_capable_status()))
    await session.commit()
    await _proposal(session, agent_id="old-nas")
    await _proposal(session, agent_id="gone")

    preflight = await get_execution_preflight(session, pending=0, rejected=0)

    assert preflight.total == 0
    assert preflight.blocked_reason == "No approved operation can be sent yet. Each one is listed under the exceptions below with its reason."
    assert {row.key for row in preflight.exclusions} == {"revoked", "upgrade"}


async def test_a_revoked_agent_is_never_sent_work_even_with_the_capability(
    app_client: tuple[AsyncClient, AsyncMock],
    session: AsyncSession,
) -> None:
    client, enqueue = app_client
    session.add(Agent(id="gone", name="gone", scan_roots=["/music"], revoked_at=datetime.now(UTC), last_status=execute_capable_status()))
    await session.commit()
    proposal = await _proposal(session, agent_id="gone")

    await _start(client, session)

    assert enqueue.await_count == 0
    assert (await _row(session, proposal.id)).status == ProposalStatus.APPROVED
    assert (await get_approved_dispatch_selection(session)).awaiting_upgrade == {}


async def test_the_rail_ready_count_is_exactly_what_the_execute_page_will_run(session: AsyncSession) -> None:
    """phaze-ejxke: the rail's "N ready" and the Execute page's ``preflight.total`` are one number, however the rows fall out.

    Runnable: two rows on a capable agent. Not runnable, so not counted by either: a row whose destination breaks a rule, a
    revoked agent's row, an agent that has not reported the claim check, and rows that are not approved.
    """
    await _agent_with(session, "nas-ok", execute_capable_status())
    await _agent_with(session, "nas-old", {"agent_version": "2026.11.0"})
    session.add(Agent(id="gone", name="gone", scan_roots=["/music"], revoked_at=datetime.now(UTC), last_status=execute_capable_status()))
    await session.commit()
    assert await count_ready(await read_ready_candidates(session)) == 0
    await _proposal(session, agent_id="nas-ok")
    await _proposal(session, agent_id="nas-ok", proposed_path=None)
    await _proposal(session, agent_id="nas-ok", proposed_filename="../escape.mp3")
    await _proposal(session, agent_id="nas-old")
    await _proposal(session, agent_id="gone")
    await _proposal(session, agent_id="nas-ok", status=ProposalStatus.PENDING)
    await _proposal(session, agent_id="nas-ok", status=ProposalStatus.EXECUTING)

    preflight = await get_execution_preflight(session, pending=0, rejected=0)

    assert preflight.total == 2
    assert await count_ready(await read_ready_candidates(session)) == preflight.total


async def test_counting_a_long_queue_hands_the_event_loop_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-ejxke: the destination rules are pure Python, so a long queue yields every few hundred rows instead of stalling the loop."""
    from unittest.mock import AsyncMock as _AsyncMock

    sleep = _AsyncMock()
    monkeypatch.setattr("phaze.services.execution_dispatch.asyncio.sleep", sleep)
    rows = [("nas-ok", f"Renamed {n}.mp3", "performances/Example", f"/music/in/{n}.mp3") for n in range(1200)]

    assert await count_ready(ReadyCandidates(rows, frozenset({"nas-ok"}))) == 1200
    assert sleep.await_count == 2


# --- the stored beat: what the heartbeat route keeps, and how it is read ------------------------------------------


async def _beat(session: AsyncSession, token: str, payload: dict[str, Any]) -> None:
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    headers = {"Authorization": f"Bearer {token}", **SAME_ORIGIN_HEADERS}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        response = await client.post("/api/internal/agent/heartbeat", json=payload)
    assert response.status_code == 204, response.text


async def test_the_execute_lane_beat_grants_the_capability_and_a_downgrade_withdraws_it(
    seed_test_agent: tuple[Agent, str], session: AsyncSession
) -> None:
    """The route stamps a receipt time on the lane's own entry; a later beat from an older image replaces that entry."""
    agent, token = seed_test_agent
    core = {"worker_pid": 11, "queue_depth": 0}
    await _beat(session, token, {**core, "agent_version": "2026.12.3", "lane": "analyze"})
    await session.refresh(agent)
    assert has_execute_claim(agent.last_status) is False

    await _beat(session, token, {**core, "agent_version": "2026.12.3", "lane": "meta", "execute_claim_v1": True})
    await session.refresh(agent)
    meta = agent.last_status["lanes"]["meta"]
    assert meta["execute_claim_v1"] is True
    assert capability_is_current(meta, "execute_claim_v1")
    assert "execute_claim_v1" not in agent.last_status["lanes"]["analyze"]
    assert has_execute_claim(agent.last_status) is True

    # The meta container is rolled back to an image without the check: its next beat carries no flag.
    await _beat(session, token, {**core, "agent_version": "2026.11.0", "lane": "meta"})
    await session.refresh(agent)
    assert has_execute_claim(agent.last_status) is False
    assert agent_versions(agent.last_status) == ["2026.11.0", "2026.12.3"]


async def test_an_all_mode_beat_grants_the_capability_from_its_top_level(seed_test_agent: tuple[Agent, str], session: AsyncSession) -> None:
    agent, token = seed_test_agent
    await _beat(session, token, {"agent_version": "2026.12.3", "worker_pid": 11, "queue_depth": 0, "execute_claim_v1": True})
    await session.refresh(agent)

    assert lane_status(agent.last_status, execute_lane()) == agent.last_status
    assert has_execute_claim(agent.last_status) is True
    assert agent_versions(agent.last_status) == ["2026.12.3"]


@pytest.mark.parametrize(
    ("last_status", "expected"),
    [
        (None, []),
        ("garbage", []),
        ({"agent_version": ""}, []),
        ({"agent_version": 7}, []),
        ({"lanes": {"meta": {"agent_version": "b"}, "io": {"agent_version": "a"}, "analyze": "garbage"}}, ["a", "b"]),
        ({"lanes": "garbage", "agent_version": "c"}, ["c"]),
    ],
)
def test_agent_versions_reads_every_lane_and_ignores_what_is_not_a_version(last_status: Any, expected: list[str]) -> None:
    assert agent_versions(last_status) == expected


# --- the Agents page ------------------------------------------------------------------------------------------------


async def test_the_agents_page_shows_each_agents_package_version(client: AsyncClient, session: AsyncSession) -> None:
    """Every agent row carries what its lanes last reported; two values show a half-finished rollout."""
    now = datetime.now(UTC)
    session.add_all(
        [
            Agent(id="nas-a", name="nas-a", scan_roots=["/music"], last_seen_at=now, last_status=execute_capable_status(agent_version="2026.12.3")),
            Agent(
                id="nas-b",
                name="nas-b",
                scan_roots=["/music"],
                last_seen_at=now,
                last_status=_laned(meta={"agent_version": "2026.12.3"}, analyze={"agent_version": "2026.11.0"}),
            ),
            Agent(id="nas-c", name="nas-c", scan_roots=["/music"], last_seen_at=now, last_status=None),
        ]
    )
    await session.commit()

    page = BeautifulSoup((await client.get("/admin/agents/_table")).text, "html.parser")

    headers = [th.get_text(strip=True) for th in page.select("#agents-table-section thead th")]
    assert "Package version" in headers
    column = headers.index("Package version")

    def _cell(agent_id: str) -> str:
        row = page.select_one(f"#agent-trigger-{agent_id}")
        assert row is not None, agent_id
        return row.find_all("td", recursive=False)[column].get_text(" ", strip=True)

    assert _cell("nas-a") == "2026.12.3"
    assert _cell("nas-b") == "2026.11.0 2026.12.3"
    assert _cell("nas-c") == "—"


async def _blocked(session: AsyncSession, agent_id: str) -> Any:
    await _proposal(session, agent_id=agent_id)
    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    assert (preflight.total, preflight.can_execute) == (0, False)
    return preflight


@pytest.mark.parametrize("seen_ago", [AGENT_LIVENESS_ALIVE_SECONDS + 30, 8 * 60])
async def test_a_silent_agent_is_reported_as_stopped_with_its_last_seen_time_and_the_start_command(session: AsyncSession, seen_ago: int) -> None:
    """A silent agent loses its capability with its heartbeat; the page says it is not reporting, never that it is too old."""
    await _agent_with(session, "store-a", {"agent_version": "2026.11.0"}, seen_ago=seen_ago)

    preflight = await _blocked(session, "store-a")
    (row,) = preflight.exclusions

    assert preflight.blocked_reason == "Every approved operation belongs to an agent that is not reporting: store-a."
    assert row.label == "Agent is not reporting"
    assert f"store-a is not reporting (last seen {seen_ago // 60}m ago)." in row.reason
    assert preflight.blocked_next_action is not None
    assert preflight.blocked_next_action.startswith("Start store-a: run just up-agent on its host, then come back.")
    assert "upgrade" not in (row.reason + preflight.blocked_next_action).lower()
    assert "PHAZE_IMAGE_TAG" not in preflight.blocked_next_action


async def test_a_never_seen_agent_is_told_how_to_start_not_to_upgrade(session: AsyncSession) -> None:
    await _agent_with(session, "new-nas", None, seen_ago=None)

    preflight = await _blocked(session, "new-nas")

    assert preflight.exclusions[0].reason.startswith("new-nas has never reported.")
    assert preflight.blocked_next_action is not None and preflight.blocked_next_action.startswith("Start new-nas: run just up-agent")
    assert "PHAZE_IMAGE_TAG" not in preflight.blocked_next_action


async def test_a_live_old_agent_is_told_the_version_to_install(session: AsyncSession) -> None:
    await _agent_with(session, "old-nas", {"agent_version": "2026.11.0"}, seen_ago=5)

    preflight = await _blocked(session, "old-nas")

    assert preflight.blocked_reason == "Every approved operation belongs to an agent that must be upgraded first: old-nas."
    assert preflight.exclusions[0].label == "Agent must be upgraded"
    assert preflight.blocked_next_action is not None
    assert preflight.blocked_next_action.startswith(
        f"Upgrade old-nas: set PHAZE_IMAGE_TAG={APP_VERSION} in that host's .env, then run just up-agent there."
    )


async def test_a_silent_agent_does_not_receive_work_and_the_gate_is_unchanged(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    """The wording changed, the dispatch gate did not: a silent agent is still sent nothing and its row stays Approved."""
    client, enqueue = app_client
    await _agent_with(session, "store-a", execute_capable_status(received_at=datetime.now(UTC) - timedelta(seconds=600)), seen_ago=600)
    stuck = await _proposal(session, agent_id="store-a")

    await _start(client, session)

    assert enqueue.await_args_list == []
    assert (await _row(session, stuck.id)).status == ProposalStatus.APPROVED


async def test_two_agents_in_different_states_each_get_their_own_words(session: AsyncSession) -> None:
    await _agent_with(session, "old-nas", {"agent_version": "2026.11.0"}, seen_ago=5)
    await _agent_with(session, "store-a", None, seen_ago=480)
    await _agent_with(session, "new-nas", None, seen_ago=None)
    for agent_id in ("old-nas", "store-a", "new-nas"):
        await _proposal(session, agent_id=agent_id)

    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    (row,) = preflight.exclusions

    assert row.key == "upgrade" and row.count == 3
    assert row.label == "Agent is not ready"
    assert "old-nas (running 2026.11.0) has not reported" in row.reason
    assert "store-a is not reporting (last seen 8m ago)." in row.reason
    assert "new-nas has never reported." in row.reason
    assert f"Upgrade old-nas: set PHAZE_IMAGE_TAG={APP_VERSION}" in row.next_action
    assert "Start new-nas, store-a: run just up-agent on its host, then come back." in row.next_action


async def test_a_revoked_agent_is_told_it_was_revoked_not_to_start_or_upgrade(session: AsyncSession) -> None:
    """Revoked is not stopped: starting it would not help. The row names the revocation and Operations, never an image tag."""
    await _agent_with(session, "gone", execute_capable_status(), seen_ago=600, revoked=True)

    preflight = await _blocked(session, "gone")
    (row,) = preflight.exclusions

    assert row.key == "revoked"
    assert "revoked" in row.reason
    assert row.next_action.startswith("Re-register the agent in Operations")
    for words in (row.reason, row.next_action, preflight.blocked_reason or "", preflight.blocked_next_action or ""):
        assert "up-agent" not in words and "PHAZE_IMAGE_TAG" not in words and "upgrade" not in words.lower()


async def test_a_revoked_agent_in_the_upgrade_list_is_never_told_to_start_it() -> None:
    """The dispatch never puts a revoked agent there, but the wording is total over every liveness state."""
    agent = PreflightUpgradeAgent("gone", "gone", 1, (), "revoked", "8m ago")

    assert "access was revoked" in _upgrade_reason([agent])
    assert _upgrade_next_action([agent]).startswith("Re-register gone in Operations")
    assert "up-agent" not in _upgrade_next_action([agent])
