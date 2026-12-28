# ruff: noqa: F811
"""POST /execution/batches/{batch_id}/cancel (phaze-o63kv, review R1 F3).

Review R1 F3: a batch whose agent never reported held ``execdispatch:active`` for 24 hours, blocking
every later Execute, and no route could cancel it. Real PostgreSQL, the real Redis harness with the
real claim / release / promote / cancel Lua, and the real application. The broker is a seeded
``saq_jobs`` table read through the real query; only the per-job SAQ abort and the enqueue are
doubles -- the abort's real behaviour against a real PostgresQueue is pinned in
``tests/integration/test_exec_batch_cancel_broker.py``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
import uuid

from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import update

from phaze.database import get_session
from phaze.main import create_app
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.agent_exec_batches import ACTIVE_DISPATCH_KEY, _get_apply_increments_script, _get_cancel_batch_script, _get_promote_status_script
from phaze.services import execution_cancel
from tests._execute_start import post_execute_start
from tests._saq_jobs_seed import create_saq_jobs, now_ms, seed_job
from tests.review.routers.test_execution_claim import _agent, _proposal, _row, app_client, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession


pytestmark = pytest.mark.asyncio

_QUEUE = "phaze-agent-agent-a-io"


async def _seed_batch_job(session: AsyncSession, batch_id: str, *, status: str, key: str | None = None, **blob: Any) -> str:
    key = key or f"saq:job:{uuid.uuid4()}"
    await seed_job(
        session,
        _QUEUE,
        key=key,
        status=status,
        blob={"function": "execute_approved_batch", "kwargs": {"batch_id": batch_id, "agent_id": "agent-a"}, **blob},
    )
    return key


@pytest.fixture
def aborted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the jobs cancel asks to abort; a queued one is aborted, anything else is left running."""
    calls: list[str] = []

    async def _abort(_task_router: object, job: execution_cancel.BatchJob, **_kwargs: object) -> bool:
        calls.append(job.key)
        return job.status == "queued"

    monkeypatch.setattr(execution_cancel, "abort_queued_job", _abort)
    return calls


async def _start(client: AsyncClient, session: AsyncSession, redis_client: redis_async.Redis) -> str:
    response = await post_execute_start(client, session)
    assert response.status_code == 200, response.text
    batch_id = await redis_client.get(ACTIVE_DISPATCH_KEY)
    assert batch_id
    return str(batch_id)


async def test_cancel_releases_the_lock_aborts_the_jobs_returns_unstarted_rows_and_a_new_start_dispatches(
    app_client: tuple[AsyncClient, AsyncMock],
    session: AsyncSession,
    redis_client: redis_async.Redis,
    aborted: list[str],
) -> None:
    """Acceptance 1, end to end through the Execute page."""
    client, enqueue = app_client
    await _agent(session)
    unstarted = [await _proposal(session, name="alpha-take"), await _proposal(session, name="bravo-take")]
    started = await _proposal(session, name="charlie-take")
    batch_id = await _start(client, session, redis_client)
    # The agent's claim check has let one file's move begin.
    await session.execute(update(RenameProposal).where(RenameProposal.id == started.id).values(exec_started_at=RenameProposal.created_at))
    await session.commit()
    await create_saq_jobs(session)
    queued_key = await _seed_batch_job(session, batch_id, status="queued")
    now = await now_ms(session)
    active_key = await _seed_batch_job(session, batch_id, status="active", started=now, touched=now, timeout=0, heartbeat=1800, attempts=1)
    await _seed_batch_job(session, str(uuid.uuid4()), status="queued", key="saq:job:another-batch")

    response = await client.post(f"/execution/batches/{batch_id}/cancel")

    assert response.status_code == 200, response.text
    assert "2 proposals returned to Approved" in response.text
    assert "1 file already moving will finish and be reported" in response.text
    assert "A new batch can be started now" in response.text
    # Lock released, hash terminal.
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) is None
    assert await redis_client.hget(f"exec:{batch_id}", "status") == "cancelled"
    # Only this batch's QUEUED job is aborted; the active one is left to drain, never cancelled mid-move.
    assert aborted == [queued_key]
    assert [job.key for job in await execution_cancel.find_batch_jobs(session, uuid.UUID(batch_id))] == sorted([queued_key, active_key])
    for proposal in unstarted:
        row = await _row(session, proposal.id)
        assert (row.status, row.exec_batch_id, row.exec_started_at) == (ProposalStatus.APPROVED, None, None)
    started_row = await _row(session, started.id)
    assert (started_row.status, str(started_row.exec_batch_id)) == (ProposalStatus.EXECUTING, batch_id)

    # Through the page: no running batch, the released proposals ready, and the button live.
    page = (await client.get("/s/apply", headers={"HX-Request": "true"})).text
    assert "sse-connect=" not in page
    assert "Batch in progress" not in page
    assert "2 ready to execute" in page
    assert "document.getElementById('apply-confirm').showModal()" in page

    # A new start dispatches the released proposals, and only those.
    again = await post_execute_start(client, session)
    assert "Dispatched 2 proposals" in again.text, again.text
    assert enqueue.await_count == 2
    new_batch = await redis_client.get(ACTIVE_DISPATCH_KEY)
    assert new_batch and new_batch != batch_id
    for proposal in unstarted:
        assert str((await _row(session, proposal.id)).exec_batch_id) == new_batch
    assert str((await _row(session, started.id)).exec_batch_id) == batch_id, "the file still moving was not dispatched again"


async def test_an_htmx_cancel_sends_the_operator_back_to_a_fresh_apply_workspace(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, aborted: list[str]
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)
    batch_id = await _start(client, session, redis_client)

    response = await client.post(f"/execution/batches/{batch_id}/cancel", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert json.loads(response.headers["HX-Location"]) == {
        "path": "/s/apply",
        "target": "#stage-workspace",
        "swap": "innerHTML",
        "push": "false",
        "values": {"cancel": "cancelled"},
    }


async def test_cancel_needs_same_origin_evidence(session: AsyncSession, redis_client: redis_async.Redis) -> None:
    """A browser POST without a same-origin Origin/Referer is refused before anything is cancelled (phaze-zfbb0)."""
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        app.state.redis = redis_client
        app.state.task_router = SimpleNamespace()
        await redis_client.set(ACTIVE_DISPATCH_KEY, "held")
        response = await client.post(f"/execution/batches/{uuid.uuid4()}/cancel", headers={"Origin": "http://evil.example"})
    assert response.status_code == 403
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) == "held"


async def test_a_row_the_agent_reported_before_the_release_keeps_its_status(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, aborted: list[str]
) -> None:
    """Acceptance (e): a report that wins the race with cancel is never flipped back to APPROVED."""
    client, _enqueue = app_client
    await _agent(session)
    done, broken, waiting = await _proposal(session), await _proposal(session), await _proposal(session)
    batch_id = await _start(client, session, redis_client)
    await session.execute(update(RenameProposal).where(RenameProposal.id == done.id).values(status=ProposalStatus.EXECUTED.value))
    await session.execute(update(RenameProposal).where(RenameProposal.id == broken.id).values(status=ProposalStatus.FAILED.value))
    await session.commit()

    response = await client.post(f"/execution/batches/{batch_id}/cancel")

    assert "1 proposal returned to Approved" in response.text
    assert (await _row(session, done.id)).status == ProposalStatus.EXECUTED
    assert (await _row(session, broken.id)).status == ProposalStatus.FAILED
    assert (await _row(session, waiting.id)).status == ProposalStatus.APPROVED


async def test_cancel_is_idempotent_and_never_releases_a_newer_batchs_lock(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, aborted: list[str]
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)
    batch_id = await _start(client, session, redis_client)
    assert (await client.post(f"/execution/batches/{batch_id}/cancel")).status_code == 200
    await _proposal(session)
    newer = await _start(client, session, redis_client)

    again = await client.post(f"/execution/batches/{batch_id}/cancel")

    assert again.status_code == 200
    # phaze-kpvij (review R1 F7): a batch that had already ended is not reported as cancelled.
    assert "This batch had already finished" in again.text
    assert "Nothing was cancelled." in again.text
    assert "Batch cancelled" not in again.text
    assert "A new batch can be started now" not in again.text
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) == newer, "the newer batch keeps its lock"
    assert await redis_client.hget(f"exec:{newer}", "status") == "running"
    unknown = await client.post(f"/execution/batches/{uuid.uuid4()}/cancel")
    assert unknown.status_code == 200
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) == newer


async def _cancel_location_values(client: AsyncClient, batch_id: str) -> dict[str, str]:
    response = await client.post(f"/execution/batches/{batch_id}/cancel", headers={"HX-Request": "true"})
    assert response.status_code == 200, response.text
    return dict(json.loads(response.headers["HX-Location"])["values"])


async def _cancel_notice(client: AsyncClient, values: dict[str, str]) -> str | None:
    """The Apply workspace's cancel notice, as the operator reads it, for the values a cancel sent."""
    soup = BeautifulSoup((await client.get("/s/apply", params=values, headers={"HX-Request": "true"})).text, "html.parser")
    notice = soup.select_one("#apply-cancel-result")
    return None if notice is None else " ".join(notice.get_text(" ").split())


async def test_cancel_on_a_finished_batch_says_it_had_already_finished_and_cancelled_nothing(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, aborted: list[str]
) -> None:
    """phaze-kpvij (review R1 F7): nothing marked, nothing released, nothing moving -- so nothing was cancelled, and the page says so."""
    client, _enqueue = app_client
    await _agent(session)
    proposal = await _proposal(session)
    batch_id = await _start(client, session, redis_client)
    await session.execute(update(RenameProposal).where(RenameProposal.id == proposal.id).values(status=ProposalStatus.EXECUTED.value))
    await session.commit()
    await redis_client.hset(f"exec:{batch_id}", mapping={"status": "complete", "completed": "1"})
    await redis_client.delete(ACTIVE_DISPATCH_KEY)

    plain = await client.post(f"/execution/batches/{batch_id}/cancel")
    values = await _cancel_location_values(client, batch_id)

    assert "This batch had already finished" in plain.text
    assert "Nothing was cancelled." in plain.text
    assert "Batch cancelled" not in plain.text
    assert values == {"cancel": "finished"}
    assert await _cancel_notice(client, values) == "ⓘ Already finished This batch had already finished. Nothing was cancelled."
    assert await redis_client.hget(f"exec:{batch_id}", "status") == "complete", "a finished batch is not relabelled"


async def test_cancel_after_the_batch_record_expired_reports_the_rows_it_released(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, aborted: list[str]
) -> None:
    """The hash and the lock are gone but the rows are still held: nothing is marked, yet something WAS done, and that is what is said."""
    client, _enqueue = app_client
    await _agent(session)
    proposal = await _proposal(session)
    batch_id = await _start(client, session, redis_client)
    await redis_client.delete(f"exec:{batch_id}", ACTIVE_DISPATCH_KEY)

    plain = await client.post(f"/execution/batches/{batch_id}/cancel")

    assert "The batch had already ended" in plain.text
    assert "1 proposal returned to Approved." in plain.text
    assert "already finished" not in plain.text
    assert (await _row(session, proposal.id)).status == ProposalStatus.APPROVED.value
    # The same state over htmx: re-hold the row so the second cancel has the same thing to release.
    await session.execute(
        update(RenameProposal)
        .where(RenameProposal.id == proposal.id)
        .values(status=ProposalStatus.EXECUTING.value, exec_batch_id=uuid.UUID(batch_id))
    )
    await session.commit()
    values = await _cancel_location_values(client, batch_id)
    assert values == {"cancel": "released"}
    notice = await _cancel_notice(client, values)
    assert notice is not None
    assert "Nothing was running to cancel, but the batch still held proposals." in notice
    assert "Nothing was cancelled" not in notice


@pytest.mark.parametrize("junk", ["", "Batch cancelled", "<script>alert(1)</script>", "FINISHED", "cancelled "])
async def test_the_workspace_shows_no_cancel_notice_for_anything_but_its_fixed_words(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, junk: str
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    body = (await client.get("/s/apply", params={"cancel": junk}, headers={"HX-Request": "true"})).text
    assert 'id="apply-cancel-result"' not in body
    assert "<script>alert(1)</script>" not in body


async def test_cancel_without_a_readable_broker_still_releases_and_says_so(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, aborted: list[str]
) -> None:
    """No ``saq_jobs`` table: no job is aborted, but the rows and the lock are still released (the claim check refuses them)."""
    client, _enqueue = app_client
    await _agent(session)
    proposal = await _proposal(session)
    batch_id = await _start(client, session, redis_client)

    response = await client.post(f"/execution/batches/{batch_id}/cancel")

    assert response.status_code == 200
    assert aborted == []
    assert (await _row(session, proposal.id)).status == ProposalStatus.APPROVED
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) is None


async def test_a_failing_abort_never_fails_the_cancel(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    proposal = await _proposal(session)
    batch_id = await _start(client, session, redis_client)
    await create_saq_jobs(session)
    await _seed_batch_job(session, batch_id, status="queued")
    monkeypatch.setattr(execution_cancel, "abort_queued_job", AsyncMock(side_effect=RuntimeError("broker down")))

    response = await client.post(f"/execution/batches/{batch_id}/cancel")

    assert response.status_code == 200
    assert (await _row(session, proposal.id)).status == ProposalStatus.APPROVED


async def test_a_queued_job_the_abort_declines_is_counted_running_and_never_reported_aborted(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``abort_queued_job`` declines a job that started or was retried after cancel read it (pinned against a real
    PostgresQueue in ``tests/integration/test_exec_batch_cancel_broker.py``). Cancel counts it as running, and still
    releases only the unstarted rows: the job's claim check refuses each of them."""
    client, _enqueue = app_client
    await _agent(session)
    unstarted = await _proposal(session, name="alpha-take")
    moving = await _proposal(session, name="bravo-take")
    batch_id = await _start(client, session, redis_client)
    await session.execute(update(RenameProposal).where(RenameProposal.id == moving.id).values(exec_started_at=RenameProposal.created_at))
    await session.commit()
    await create_saq_jobs(session)
    key = await _seed_batch_job(session, batch_id, status="queued")
    declined = AsyncMock(return_value=False)
    monkeypatch.setattr(execution_cancel, "abort_queued_job", declined)

    outcome = await execution_cancel.cancel_batch(
        session=session,
        redis_client=redis_client,
        task_router=SimpleNamespace(),
        batch_id=uuid.UUID(batch_id),  # type: ignore[arg-type]
    )

    assert [call.args[1].key for call in declined.await_args_list] == [key]
    assert (outcome.aborted_jobs, outcome.running_jobs, outcome.released, outcome.still_moving) == (0, 1, 1, 1)
    assert (await _row(session, unstarted.id)).status == ProposalStatus.APPROVED
    moving_row = await _row(session, moving.id)
    assert (moving_row.status, str(moving_row.exec_batch_id)) == (ProposalStatus.EXECUTING, batch_id)


async def test_a_queued_retry_is_left_to_report_the_file_its_first_attempt_moved(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, aborted: list[str]
) -> None:
    """A retry (``attempts > 0``) may hold a committed move whose report failed; only its replay reports that file.

    So it is never aborted: it counts as running, the started row stays EXECUTING for the replay to report,
    and every unstarted row is released (the replay's claim check refuses those).
    """
    client, _enqueue = app_client
    await _agent(session)
    moved = await _proposal(session, name="alpha-take")
    unstarted = await _proposal(session, name="bravo-take")
    batch_id = await _start(client, session, redis_client)
    await session.execute(update(RenameProposal).where(RenameProposal.id == moved.id).values(exec_started_at=RenameProposal.created_at))
    await session.commit()
    await create_saq_jobs(session)
    retry_key = await _seed_batch_job(session, batch_id, status="queued", attempts=1, retries=3, timeout=0, heartbeat=1800)
    fresh_key = await _seed_batch_job(session, batch_id, status="queued")

    outcome = await execution_cancel.cancel_batch(
        session=session,
        redis_client=redis_client,
        task_router=SimpleNamespace(),
        batch_id=uuid.UUID(batch_id),  # type: ignore[arg-type]
    )

    assert aborted == [fresh_key], "a job that has run before is never handed to abort"
    assert (outcome.aborted_jobs, outcome.running_jobs, outcome.released, outcome.still_moving) == (1, 1, 1, 1)
    jobs = {job.key: job for job in await execution_cancel.find_batch_jobs(session, uuid.UUID(batch_id))}
    assert jobs[retry_key].has_run
    assert not jobs[fresh_key].has_run
    moved_row = await _row(session, moved.id)
    assert (moved_row.status, str(moved_row.exec_batch_id)) == (ProposalStatus.EXECUTING, batch_id)
    assert (await _row(session, unstarted.id)).status == ProposalStatus.APPROVED


async def test_the_batch_card_offers_cancel_behind_a_confirm_dialog(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)
    fresh = await post_execute_start(client, session)
    batch_id = await redis_client.get(ACTIVE_DISPATCH_KEY)

    page = (await client.get("/s/apply", headers={"HX-Request": "true"})).text

    for body in (fresh.text, page):
        assert "document.getElementById('cancel-batch-confirm').showModal()" in body
        assert '<dialog id="cancel-batch-confirm"' in body
        assert f'hx-post="/execution/batches/{batch_id}/cancel"' in body
        assert 'hx-target="#apply-execute-response"' in body


# The Redis half, against the real Lua


async def test_promotion_never_overwrites_cancelled_and_counters_still_apply(redis_client: redis_async.Redis) -> None:
    """A running sub-job's reports after cancel still count, but the batch stays ``cancelled``."""
    batch_id = str(uuid.uuid4())
    key = f"exec:{batch_id}"
    await redis_client.hset(key, mapping={"total": 2, "subjobs_expected": 1, "subjobs_completed": 0, "status": "running", "failed": 0})
    await redis_client.set(ACTIVE_DISPATCH_KEY, batch_id)
    marked, released = await _get_cancel_batch_script(redis_client)(keys=[key, ACTIVE_DISPATCH_KEY], args=[batch_id, "now"], client=redis_client)
    assert (marked, released) == (1, 1)
    await redis_client.set(ACTIVE_DISPATCH_KEY, "a-newer-batch")

    apply = _get_apply_increments_script(redis_client)
    await apply(
        keys=[key, f"exec_progress_req:{uuid.uuid4()}", ACTIVE_DISPATCH_KEY],
        args=["60", "1", batch_id, "failed", "1", "subjobs_completed", "1"],
        client=redis_client,
    )
    await _get_promote_status_script(redis_client)(keys=[key, ACTIVE_DISPATCH_KEY], args=[batch_id], client=redis_client)

    assert await redis_client.hget(key, "status") == "cancelled"
    assert (await redis_client.hget(key, "failed"), await redis_client.hget(key, "subjobs_completed")) == ("1", "1")
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) == "a-newer-batch"


async def test_the_cancel_script_never_resurrects_a_reaped_hash_nor_relabels_a_finished_one(redis_client: redis_async.Redis) -> None:
    script = _get_cancel_batch_script(redis_client)
    gone = str(uuid.uuid4())
    assert await script(keys=[f"exec:{gone}", ACTIVE_DISPATCH_KEY], args=[gone, "now"], client=redis_client) == [0, 0]
    assert not await redis_client.exists(f"exec:{gone}")
    done = str(uuid.uuid4())
    await redis_client.hset(f"exec:{done}", mapping={"status": "complete"})
    await redis_client.set(ACTIVE_DISPATCH_KEY, done)
    assert await script(keys=[f"exec:{done}", ACTIVE_DISPATCH_KEY], args=[done, "now"], client=redis_client) == [0, 1]
    assert await redis_client.hget(f"exec:{done}", "status") == "complete"


async def test_the_claim_script_takes_over_a_lock_left_on_a_cancelled_batch(redis_client: redis_async.Redis) -> None:
    from phaze.routers.agent_exec_batches import BATCH_KEY_PREFIX, _get_claim_dispatch_script

    held = str(uuid.uuid4())
    await redis_client.hset(f"exec:{held}", mapping={"status": "cancelled", "subjobs_expected": 2, "subjobs_completed": 0})
    await redis_client.set(ACTIVE_DISPATCH_KEY, held)
    claimed = await _get_claim_dispatch_script(redis_client)(keys=[ACTIVE_DISPATCH_KEY], args=["next", "60", BATCH_KEY_PREFIX], client=redis_client)
    assert claimed == 2
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) == "next"


async def test_the_progress_stream_closes_on_a_cancelled_batch(app_client: tuple[AsyncClient, AsyncMock], redis_client: redis_async.Redis) -> None:
    client, _enqueue = app_client
    batch_id = uuid.uuid4()
    await redis_client.hset(f"exec:{batch_id}", mapping={"total": 3, "completed": 1, "failed": 0, "status": "cancelled", "dispatch_summary": "[]"})

    body = (await client.get(f"/execution/progress/{batch_id}")).text

    assert "event: cancelled" in body
    assert "Batch cancelled. 1 completed and 0 failed before it stopped." in body
    assert "event: close" in body
