"""An execute job SAQ cannot read: what the /saq page can do with it, and the way out phaze gives (phaze-d3m3b).

Against a REAL ``PostgresQueue``, the real dashboard app phaze mounts at /saq (``web.saq_mount.build_saq_app``) with
its real routes, and a real SAQ ``Worker``. Dispatcher condition (e): advice the Execute page gives must work, so it
is proven here for the two kinds of row a UTF-8-only reader could not read:

* a blob SAQ's own loader reads (UTF-16; ``json.loads`` on bytes detects UTF-16 and UTF-32). phaze now reads it the
  same way (``execution_evidence.decode_job``), so it is judged like any job; and /saq's Abort works on it.
* a blob nothing can read. /saq's Abort answers 500 and changes nothing, so the page never advises it. Such a row can
  never run, and while queued it is a POISON row: every dequeue of its queue raises on it and rolls back, so the
  agent's later jobs never start. The reconciler takes it out of the queue (``aborted``, bytes kept, 30-day expiry):
  the job behind it then runs, and /saq still opens.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import TYPE_CHECKING, Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from saq import Worker
from saq.job import Status

from phaze.services.execution_cancel import QUARANTINE_TTL_SECONDS, reconcile_stranded_batches
from phaze.tasks._shared.queue_factory import build_pipeline_queue
from phaze.web.saq_mount import build_saq_app
from tests.integration.conftest import BROKER_DSN, CACHE_REDIS_URL
from tests.integration.test_exec_batch_orphan_broker import _NoBatchHash, _world


if TYPE_CHECKING:
    from saq.queue.postgres import PostgresQueue
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def execute_queue() -> Any:
    queue = build_pipeline_queue(f"phaze-agent-agent-{uuid.uuid4().hex[:8]}-meta", BROKER_DSN, cache_redis_url=CACHE_REDIS_URL)
    try:
        await queue.connect()
    except Exception as exc:  # pragma: no cover - harness down
        pytest.skip(f"Postgres broker unavailable: {exc}")
    try:
        yield queue
    finally:
        with contextlib.suppress(Exception):
            async with queue.pool.connection() as conn:
                await conn.execute("DELETE FROM saq_jobs WHERE queue = %s", (queue.name,))
        await queue.disconnect()


async def _queued_execute_job(queue: PostgresQueue, batch_id: uuid.UUID | None = None) -> str:
    job = await queue.enqueue("execute_approved_batch", batch_id=str(batch_id or uuid.uuid4()), agent_id="agent-x", proposals=[], sub_batch_index=0)
    assert job is not None
    return job.key


async def _rewrite(queue: PostgresQueue, key: str, make: Any) -> bytes:
    async with queue.pool.connection() as conn:
        stored = bytes((await (await conn.execute("SELECT job FROM saq_jobs WHERE key = %s", (key,))).fetchone())[0])
        data = make(stored)
        await conn.execute("UPDATE saq_jobs SET job = %s WHERE key = %s", (data, key))
    return data


async def _row(queue: PostgresQueue, key: str) -> tuple[str, bytes, int | None]:
    async with queue.pool.connection() as conn:
        status, job, expire_at = await (await conn.execute("SELECT status, job, expire_at FROM saq_jobs WHERE key = %s", (key,))).fetchone()
    return str(status), bytes(job), expire_at


async def _saq(queue: PostgresQueue, method: str, path: str) -> int:
    app = build_saq_app([queue])
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as http:
        response = await http.request(method, path)
    return response.status_code


def _utf16(stored: bytes) -> bytes:
    return json.dumps(json.loads(stored)).encode("utf-16")


def _unreadable(stored: bytes) -> bytes:
    return b"\x80" + stored  # a byte no encoding json.loads detects can start with; the batch id is still in it


async def test_abort_on_the_saq_page_works_for_a_utf16_job(execute_queue: PostgresQueue) -> None:
    key = await _queued_execute_job(execute_queue)
    await _rewrite(execute_queue, key, _utf16)
    assert (await execute_queue.job(key)) is not None, "SAQ's own loader reads it"

    assert await _saq(execute_queue, "POST", f"/api/queues/{execute_queue.name}/jobs/{key}/abort") == 200
    assert (await _row(execute_queue, key))[0] == Status.ABORTED.value


async def test_abort_on_the_saq_page_fails_for_a_job_nothing_can_read(execute_queue: PostgresQueue) -> None:
    """The finding: Abort answers 500 and changes nothing. So the Execute page never gives that advice."""
    key = await _queued_execute_job(execute_queue)
    await _rewrite(execute_queue, key, _unreadable)
    with pytest.raises(ValueError):
        await execute_queue.job(key)

    assert await _saq(execute_queue, "POST", f"/api/queues/{execute_queue.name}/jobs/{key}/abort") == 500
    assert (await _row(execute_queue, key))[0] == Status.QUEUED.value


async def _good(_ctx: dict[str, Any]) -> str:
    return "ran"


async def _run_worker_for(queue: PostgresQueue, seconds: float) -> None:
    worker = Worker(queue, functions=[("good", _good)], concurrency=1, dequeue_timeout=0.2)
    task = asyncio.create_task(worker.start())
    try:
        await asyncio.sleep(seconds)
    finally:
        await worker.stop()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_a_poison_row_blocks_the_queue_until_the_reconciler_takes_it_out_and_saq_still_opens(
    committed_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], execute_queue: PostgresQueue
) -> None:
    _, maker = committed_db
    batch_id, _ids = await _world(maker, last_seen_ago_s=0)
    poison = await _queued_execute_job(execute_queue, batch_id)
    data = await _rewrite(execute_queue, poison, _unreadable)
    good = await execute_queue.enqueue("good")
    assert good is not None
    async with execute_queue.pool.connection() as conn:  # the poison row first in SAQ's dequeue order, the good job due now
        await conn.execute("UPDATE saq_jobs SET scheduled = 0 WHERE key = %s", (poison,))
        await conn.execute("UPDATE saq_jobs SET scheduled = %s WHERE key = %s", (int(time.time()) - 1, good.key))

    await _run_worker_for(execute_queue, 2.0)
    assert (await _row(execute_queue, good.key))[0] == Status.QUEUED.value, "before: the good job never runs behind the poison row"
    assert (await _row(execute_queue, poison))[0] == Status.QUEUED.value

    async with maker() as session:
        assert (await reconcile_stranded_batches(session, _NoBatchHash(), grace_seconds=0))["released"] == 2  # type: ignore[arg-type]
    status, stored, expire_at = await _row(execute_queue, poison)
    assert (status, stored) == (Status.ABORTED.value, data), "out of the queue, its bytes kept"
    assert expire_at is not None
    assert abs(expire_at - (int(time.time()) + QUARANTINE_TTL_SECONDS)) < 60

    await _run_worker_for(execute_queue, 2.0)
    assert (await _row(execute_queue, good.key))[0] == Status.COMPLETE.value, "after: it runs"

    assert await _saq(execute_queue, "GET", "/api/queues") == 200
    assert await _saq(execute_queue, "GET", f"/api/queues/{execute_queue.name}") == 200, "/saq still opens with the aborted row in the table"
