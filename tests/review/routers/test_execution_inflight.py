# ruff: noqa: F811
"""phaze-4hhli: the Execute page tells the truth about an in-flight batch.

Review R1 F2 [blocker]: with a batch queued and the dispatch lock held, ``/s/apply`` said "No approved
operations ready to execute" and showed no batch until the button was pressed, and a second start
answered "Dispatched 1 proposal across 1 agent" while nothing had been dispatched.

Real PostgreSQL, the real Redis harness with the real claim/release/promote Lua, and the real
application (every router). Only the per-agent broker enqueue is a double.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from phaze.routers.agent_exec_batches import ACTIVE_DISPATCH_KEY
from tests._execute_start import post_execute_start
from tests.review.routers.test_execution_claim import _agent, _proposal, app_client, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    from unittest.mock import AsyncMock

    from httpx import AsyncClient
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession


pytestmark = pytest.mark.asyncio

_REFUSAL = "A batch is already running; nothing new was dispatched"


async def test_apply_page_on_load_shows_the_running_batch_and_its_claimed_proposals(
    app_client: tuple[AsyncClient, AsyncMock],
    session: AsyncSession,
    redis_client: redis_async.Redis,
) -> None:
    """Acceptance 1: GET /s/apply with an active batch renders the batch card and lists its claimed proposals."""
    client, _enqueue = app_client
    await _agent(session)
    claimed_a = await _proposal(session, name="alpha-take", proposed_filename="Alpha Renamed.mp3")
    await _proposal(session, name="bravo-take", proposed_filename="Bravo Renamed.mp3")
    assert (await post_execute_start(client, session)).status_code == 200
    batch_id = await redis_client.get(ACTIVE_DISPATCH_KEY)
    assert batch_id
    # An approved proposal that arrived after the dispatch is NOT in the batch and must not be listed as in it.
    await _proposal(session, name="later-take", proposed_filename="Later Renamed.mp3")

    page = await client.get("/s/apply", headers={"HX-Request": "true"})

    assert page.status_code == 200, page.text
    body = page.text
    assert f'sse-connect="/execution/progress/{batch_id}"' in body, "the in-flight batch's card is not on the page"
    assert "Batch in progress: 2 proposals across 1 agent" in body
    assert "In this batch" in body
    for name in ("alpha-take.mp3", "Alpha Renamed.mp3", "bravo-take.mp3", "Bravo Renamed.mp3"):
        assert name in body, f"{name} is claimed by the batch but not named on the page"
    batch_section = body.split("data-batch-proposals", 1)[1].split("</section>", 1)[0]
    assert "later-take" not in batch_section
    assert str(claimed_a.id) not in body  # names, never raw ids
    # A page-load card is not the answer to a click: no refusal banner, no dispatch claim, no false empty state.
    assert _REFUSAL not in body
    assert "Dispatched" not in body
    assert "No approved operations ready to execute" not in body
    assert 'sse-swap="dispatch_summary"' not in body, "the first SSE event would overwrite the heading with 'Dispatched ...'"


async def test_apply_page_with_no_batch_is_unchanged(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    client, _enqueue = app_client
    await _agent(session)

    body = (await client.get("/s/apply", headers={"HX-Request": "true"})).text

    assert "No approved operations ready to execute" in body
    assert "Batch in progress" not in body
    assert "data-batch-proposals" not in body


async def test_a_refused_start_never_says_dispatched_and_names_the_running_batch(
    app_client: tuple[AsyncClient, AsyncMock],
    session: AsyncSession,
    redis_client: redis_async.Redis,
) -> None:
    """Acceptance 2: a refused POST /execution/start never renders "Dispatched"; it names the running batch."""
    client, enqueue = app_client
    await _agent(session)
    await _proposal(session, name="alpha-take", proposed_filename="Alpha Renamed.mp3")
    first = await post_execute_start(client, session)
    assert "Dispatched 1 proposal" in first.text, "a FRESH dispatch still says so"
    batch_id = await redis_client.get(ACTIVE_DISPATCH_KEY)
    await _proposal(session, name="later-take", proposed_filename="Later Renamed.mp3")

    second = await post_execute_start(client, session)

    assert second.status_code == 200, second.text
    body = second.text
    assert _REFUSAL in body
    assert body.index(_REFUSAL) < body.index("Batch in progress"), "the refusal belongs ABOVE the old batch's card"
    assert "Dispatched" not in body
    assert f'sse-connect="/execution/progress/{batch_id}"' in body
    batch_section = body.split("data-batch-proposals", 1)[1].split("</section>", 1)[0]
    assert "alpha-take.mp3" in batch_section, "the proposals in the running batch are named"
    assert "later-take" not in batch_section
    assert enqueue.await_count == 1, "nothing new was dispatched"


async def test_a_repeat_start_with_nothing_newly_approved_is_also_a_refusal_not_a_dispatch(
    app_client: tuple[AsyncClient, AsyncMock],
    session: AsyncSession,
) -> None:
    """The EMPTY arm (the batch's own rows are EXECUTING, so a repeat click claims nothing) says the same."""
    client, enqueue = app_client
    await _agent(session)
    await _proposal(session)
    assert (await post_execute_start(client, session)).status_code == 200

    body = (await post_execute_start(client, session)).text

    assert _REFUSAL in body
    assert "Dispatched" not in body
    assert enqueue.await_count == 1


async def test_the_active_batch_context_without_a_session_names_the_batch_but_no_proposals(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """The session is optional (the pre-existing re-attach callers pass none): the card still renders, without a proposal listing."""
    from phaze.routers.execution import load_active_batch_context

    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)
    assert (await post_execute_start(client, session)).status_code == 200

    context = await load_active_batch_context(redis_client)

    assert context is not None
    assert context["batch_id"] == await redis_client.get(ACTIVE_DISPATCH_KEY)
    assert context["batch_proposals"] == []
    assert context["batch_proposals_total"] == 0
    assert await load_active_batch_context(redis_client, session) is not None
