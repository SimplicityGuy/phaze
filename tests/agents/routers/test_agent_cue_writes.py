"""Contract tests for the CUE-write result callback (phaze-bujj6).

``PATCH /api/internal/agent/cue-writes/{log_id}`` is how the owning agent moves a ``cue_write_log``
row out of ``queued``. Same smoke-app pattern as ``test_agent_tag_writes.py``: a real DB session,
the router on a bare FastAPI app, and the token auth dependency exercised through ``seed_test_agent``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from phaze.database import get_session
from phaze.models.agent import Agent
from phaze.models.cue_write_log import CueWriteLog
from phaze.models.file import FileRecord
from phaze.models.scheduling_ledger import SchedulingLedger
from phaze.routers.agent_cue_writes import router as agent_cue_writes_router
from phaze.services.scheduling_ledger import upsert_ledger_entry


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _make_client(session: AsyncSession, token: str | None = None) -> AsyncClient:
    app = FastAPI(title="smoke", version="test")
    app.include_router(agent_cue_writes_router)
    app.dependency_overrides[get_session] = lambda: session
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers)


async def _seed_queued(session: AsyncSession, agent_id: str) -> CueWriteLog:
    file_id = uuid.uuid4()
    session.add(
        FileRecord(
            id=file_id,
            agent_id=agent_id,
            sha256_hash="a" * 64,
            original_path=f"/synthetic/{file_id}.mp3",
            original_filename="<track-01>.mp3",
            current_path=f"/synthetic/{file_id}.mp3",
            file_type="mp3",
            file_size=1,
        )
    )
    await session.flush()
    log = CueWriteLog(id=uuid.uuid4(), file_id=file_id, content_sha256="b" * 64, status="queued")
    session.add(log)
    await session.commit()
    return log


_WRITTEN: dict[str, Any] = {"status": "written", "cue_path": "/synthetic/<track-01>.cue", "cue_version": 1}


async def test_written_report_records_path_version_and_time_and_clears_the_ledger(session: AsyncSession, seed_test_agent) -> None:  # type: ignore[no-untyped-def]
    agent, token = seed_test_agent
    log = await _seed_queued(session, agent.id)
    key = f"write_cue_sheet:{log.id}"
    await upsert_ledger_entry(session, key=key, function="write_cue_sheet", kwargs={"log_id": str(log.id)})
    await session.commit()

    async with _make_client(session, token) as client:
        response = await client.patch(f"/api/internal/agent/cue-writes/{log.id}", json=_WRITTEN)

    assert response.status_code == 200
    assert response.json() == {"agent_id": agent.id, "log_id": str(log.id), "status": "written", "applied": True}
    await session.refresh(log)
    assert (log.status, log.cue_path, log.cue_version, log.error_message) == ("written", _WRITTEN["cue_path"], 1, None)
    assert log.written_at is not None
    assert await session.get(SchedulingLedger, key) is None


async def test_a_replay_after_the_outcome_landed_is_a_200_no_op(session: AsyncSession, seed_test_agent) -> None:  # type: ignore[no-untyped-def]
    agent, token = seed_test_agent
    log = await _seed_queued(session, agent.id)
    async with _make_client(session, token) as client:
        assert (await client.patch(f"/api/internal/agent/cue-writes/{log.id}", json=_WRITTEN)).status_code == 200
        replay = await client.patch(f"/api/internal/agent/cue-writes/{log.id}", json={"status": "failed", "error_message": "late"})
    assert replay.status_code == 200 and replay.json()["applied"] is False and replay.json()["status"] == "written"
    await session.refresh(log)
    assert log.status == "written" and log.error_message is None


async def test_failed_report_sanitizes_and_bounds_the_error(session: AsyncSession, seed_test_agent) -> None:  # type: ignore[no-untyped-def]
    agent, token = seed_test_agent
    log = await _seed_queued(session, agent.id)
    async with _make_client(session, token) as client:
        response = await client.patch(f"/api/internal/agent/cue-writes/{log.id}", json={"status": "failed", "error_message": "disk\x00 gone"})
    assert response.status_code == 200
    await session.refresh(log)
    assert log.status == "failed" and log.error_message == "disk gone" and log.cue_path is None


@pytest.mark.parametrize(
    "body",
    [
        {"status": "queued"},
        {"status": "written"},
        {"status": "noop", "cue_path": "/synthetic/a.cue"},
        {"status": "failed", "cue_path": "/synthetic/a.cue", "cue_version": 1},
        {**_WRITTEN, "cue_version": 0},
        {**_WRITTEN, "extra": True},
    ],
)
async def test_malformed_reports_are_refused_and_leave_the_row_queued(session: AsyncSession, seed_test_agent, body) -> None:  # type: ignore[no-untyped-def]
    agent, token = seed_test_agent
    log = await _seed_queued(session, agent.id)
    async with _make_client(session, token) as client:
        response = await client.patch(f"/api/internal/agent/cue-writes/{log.id}", json=body)
    assert response.status_code == 422
    await session.refresh(log)
    assert log.status == "queued"


async def test_unknown_row_is_404_and_another_agents_row_is_403(session: AsyncSession, seed_test_agent) -> None:  # type: ignore[no-untyped-def]
    _agent, token = seed_test_agent
    session.add(Agent(id="some-other-agent", name="some-other-agent", token_hash="c" * 64, scan_roots=["/synthetic"]))
    await session.flush()
    foreign = await _seed_queued(session, "some-other-agent")
    async with _make_client(session, token) as client:
        assert (await client.patch(f"/api/internal/agent/cue-writes/{uuid.uuid4()}", json=_WRITTEN)).status_code == 404
        assert (await client.patch(f"/api/internal/agent/cue-writes/{foreign.id}", json=_WRITTEN)).status_code == 403
    async with _make_client(session) as anonymous:
        assert (await anonymous.patch(f"/api/internal/agent/cue-writes/{foreign.id}", json=_WRITTEN)).status_code == 401
    await session.refresh(foreign)
    assert foreign.status == "queued"
