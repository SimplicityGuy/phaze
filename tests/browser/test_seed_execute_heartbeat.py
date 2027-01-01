"""phaze-6ink8: a seeded agent stays Execute-capable, and the seed writes only values the app writes.

The seeded agent's capability receipt is one timestamp, and the controller trusts it for
``AGENT_LIVENESS_ALIVE_SECONDS`` (90 s, phaze-xxmru). Without a heartbeat, a demo or test that runs
past that window finds Execute disabled. The fix is a keeper that re-stamps the receipt the way a real
agent's beat does; the window and the app's clock are untouched.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from phaze.constants import AGENT_LIVENESS_ALIVE_SECONDS
from phaze.enums.execution import ExecutionStatus
from phaze.models.agent import Agent
from phaze.models.execution import ExecutionLog
from phaze.services.agent_capabilities import has_execute_claim
from tests._execute_capability import execute_capable_status
from tests.browser import seed as seed_module
from tests.browser.helpers import open_shell


pytestmark = pytest.mark.browser

_TRIGGER = 'button[aria-label^="Review and execute"]'


async def _status(seed: Any, agent_id: str) -> Any:
    await seed.session.rollback()
    return (await seed.session.execute(select(Agent.last_status).where(Agent.id == agent_id))).scalar_one()


async def test_execute_is_still_available_after_the_heartbeat_window_lapses(page: Any, seed: Any) -> None:
    """Acceptance 1: seed, wait past the real window, and the Execute button is still live."""
    await seed.approved_proposals(2)
    seeded_at = datetime.now(UTC)

    await asyncio.sleep(AGENT_LIVENESS_ALIVE_SECONDS + 5)

    status = await _status(seed, seed_module.DEFAULT_AGENT_ID)
    assert datetime.now(UTC) - seeded_at > timedelta(seconds=AGENT_LIVENESS_ALIVE_SECONDS), "the wait did not pass the window"
    assert has_execute_claim(status), f"the seeded beat lapsed after {AGENT_LIVENESS_ALIVE_SECONDS}s: {status}"
    await open_shell(page, "/s/apply")
    assert not await page.locator(_TRIGGER).is_disabled(), "Execute is disabled after the heartbeat window"


async def test_a_seeded_beat_without_the_keeper_does_lapse(seed: Any) -> None:
    """The real check is not weakened: an old receipt grants nothing, and one tick restores a kept agent."""
    agent = await seed.agent()
    agent_id = agent.id
    old = execute_capable_status(received_at=datetime.now(UTC) - timedelta(seconds=AGENT_LIVENESS_ALIVE_SECONDS + 10))
    agent.last_status = old
    await seed.session.commit()
    assert not has_execute_claim(old)

    beat = seed_module.ExecuteHeartbeat("unused")
    beat.keep(agent_id, old)
    await beat.tick(seed.session)

    assert has_execute_claim(await _status(seed, agent_id))


async def test_the_keeper_leaves_an_agent_a_test_changed_alone(seed: Any) -> None:
    """A test that sets an agent stale or stopped on purpose is not revived, and is dropped for good."""
    kept = await seed.agent("browser-kept")
    stale = await seed.agent("browser-stale")
    unkept = await seed.agent("browser-unkept")
    beat = seed_module.ExecuteHeartbeat("unused")
    beat.keep("browser-kept", dict(kept.last_status))
    beat.keep("browser-stale", dict(stale.last_status))

    changed = execute_capable_status(received_at=datetime.now(UTC) - timedelta(seconds=AGENT_LIVENESS_ALIVE_SECONDS + 10))
    stale.last_status = changed
    unkept.last_status = dict(changed)
    await seed.session.commit()
    await beat.tick(seed.session)

    assert has_execute_claim(await _status(seed, "browser-kept"))
    assert await _status(seed, "browser-stale") == changed
    assert await _status(seed, "browser-unkept") == changed
    assert beat.kept == {"browser-kept"}


async def test_a_change_made_while_a_stamp_is_in_flight_is_not_overwritten(seed: Any, browser_dsn: str) -> None:
    """The keeper reads the row FOR UPDATE: a test's concurrent change is waited for, then respected."""
    agent = await seed.agent("browser-racing")
    beat = seed_module.ExecuteHeartbeat("unused")
    beat.keep("browser-racing", dict(agent.last_status))
    stopped = execute_capable_status(received_at=datetime.now(UTC) - timedelta(seconds=AGENT_LIVENESS_ALIVE_SECONDS + 10))

    engine, make_session = seed_module.sessionmaker_for(browser_dsn)
    try:
        async with make_session() as other, make_session() as keeper:
            # The "test" takes the row and changes it, uncommitted; the keeper's read must queue behind it.
            row = await other.get(Agent, "browser-racing", with_for_update=True)
            assert row is not None
            row.last_status = stopped
            await other.flush()
            tick = asyncio.create_task(beat.tick(keeper))
            await asyncio.sleep(0.5)
            assert not tick.done(), "the keeper read the row without waiting for the writer: it is not FOR UPDATE"
            await other.commit()
            await tick
    finally:
        await engine.dispose()

    assert await _status(seed, "browser-racing") == stopped
    assert beat.kept == frozenset()


async def test_a_failed_stamp_is_seen_by_the_test(seed: Any, browser_dsn: str) -> None:
    """A stamp that raises is not hidden: stop() re-raises it."""

    class _Boom(seed_module.ExecuteHeartbeat):
        async def tick(self, session: Any) -> None:  # noqa: ARG002
            raise RuntimeError("stamp failed")

    beat = _Boom(browser_dsn, interval_sec=0.01)
    beat.start()
    await asyncio.sleep(0.2)
    with pytest.raises(RuntimeError, match="stamp failed"):
        await beat.stop()


async def test_the_seeds_audit_rows_use_only_execution_statuses(seed: Any, browser_dsn: str) -> None:
    """Acceptance 2: every audit status the seed writes is a value of ExecutionStatus, scan roots are absolute."""
    await seed_module.seed_populated(browser_dsn)

    statuses = set((await seed.session.execute(select(ExecutionLog.status))).scalars())
    assert statuses
    assert statuses <= {s.value for s in ExecutionStatus}, statuses
    roots = (await seed.session.execute(select(Agent.scan_roots))).scalars().all()
    assert roots
    assert all(root.startswith("/") for agent_roots in roots for root in agent_roots), roots
    populated = (await seed.session.execute(select(Agent.last_status).where(Agent.id == seed_module.DEFAULT_AGENT_ID))).scalar_one()
    assert has_execute_claim(populated)
