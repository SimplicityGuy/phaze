"""The real app, built with ``PHAZE_API_TLS_SANS`` set, answers only to its own names (phaze-ggg10).

Round 3 F7 of the 2026-12-26 re-judge: ``PATCH /proposals/<id>/approve`` with
``Host: evil.example:8765`` and ``Origin: http://evil.example:8765`` returned 200 and the row became
``approved``, and ``GET /`` answered 200 for any Host. This module replays that against
``phaze.main.create_app`` itself, so it proves the wiring in ``main.py`` as well as the middleware.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from phaze.database import get_session
from phaze.main import create_app
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from tests._queue_fakes import install_fake_queues
from tests._review_tokens import reviewed_form


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncSession


pytestmark = pytest.mark.integration


@pytest.fixture
async def named_client(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    """The real app with the setting the container entrypoint always supplies."""
    monkeypatch.setenv("PHAZE_API_TLS_SANS", "phaze.lan,192.168.1.50")
    monkeypatch.setenv("PHAZE_API_HOST", "phaze.lan")
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://phaze.lan") as ac:
        install_fake_queues(ac)
        yield ac


async def _pending_proposal(session: AsyncSession) -> RenameProposal:
    file_id = uuid.uuid4()
    session.add(
        FileRecord(
            agent_id="test-fileserver",
            id=file_id,
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/music/{uuid.uuid4().hex}/host-check.mp3",
            original_filename="host-check.mp3",
            current_path="/music/host-check.mp3",
            file_type="mp3",
            file_size=1_000,
        )
    )
    await session.flush()
    proposal = RenameProposal(id=uuid.uuid4(), file_id=file_id, proposed_filename="Renamed.mp3", confidence=0.95, status=ProposalStatus.PENDING)
    session.add(proposal)
    await session.commit()
    return proposal


async def _status(session: AsyncSession, proposal_id: uuid.UUID) -> str:
    session.expire_all()
    return (await session.execute(select(RenameProposal.status).where(RenameProposal.id == proposal_id))).scalar_one()


@pytest.mark.parametrize("host", ["evil.example", "192.168.1.51:8765", "phaze.attacker.test:8765"])
async def test_a_made_up_host_gets_400_on_get(named_client: AsyncClient, host: str) -> None:
    response = await named_client.get("/", headers={"Host": host})
    assert response.status_code == 400
    assert "PHAZE_API_TLS_SANS" in response.text


async def test_the_round_3_f7_approve_is_refused_and_nothing_is_written(named_client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _pending_proposal(session)
    response = await named_client.patch(
        f"/proposals/{proposal.id}/approve",
        headers={"Host": "evil.example:8765", "Origin": "http://evil.example:8765"},
        data=await reviewed_form(session, proposal),
    )
    assert response.status_code == 400
    assert await _status(session, proposal.id) == ProposalStatus.PENDING


@pytest.mark.parametrize("host", ["phaze.lan", "phaze.lan:8000", "192.168.1.50:8000", "localhost:8000", "127.0.0.1:8000", "[::1]:8000", "api:8000"])
async def test_every_configured_name_localhost_ipv6_loopback_and_api_reach_the_app(named_client: AsyncClient, host: str) -> None:
    response = await named_client.get("/", headers={"Host": host})
    assert response.status_code == 200, response.text


async def test_an_allowed_name_with_its_own_origin_still_approves(named_client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _pending_proposal(session)
    response = await named_client.patch(
        f"/proposals/{proposal.id}/approve",
        headers={"Host": "api:8000", "Origin": "http://api:8000"},
        data=await reviewed_form(session, proposal),
    )
    assert response.status_code == 200, response.text
    assert await _status(session, proposal.id) == ProposalStatus.APPROVED


@pytest.mark.parametrize("host", ["10.9.8.7:8000", "phaze.lan"])
async def test_health_works_for_its_probes(named_client: AsyncClient, host: str) -> None:
    response = await named_client.get("/health", headers={"Host": host})
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
