"""POST /api/internal/agent/proposals/{id}/claim -- the agent's pre-move claim check (phaze-hbfms, review R1 F1).

Real routes, real Postgres, real auth dependency. The verdict is read by ``tasks/execution._claim_refusal``,
whose real consumer tests live in ``tests/review/tasks/test_execution_claim_check.py``; this module pins the
controller half: 204 only for a row still ``executing`` for this batch with this destination, 409 with a named
reason otherwise, 403 for another agent's proposal.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import TYPE_CHECKING
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from phaze.database import get_session
from phaze.models.agent import Agent
from phaze.models.dedup_resolution import DedupResolution
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers import agent_proposals
from phaze.schemas.agent_proposals import ALREADY_EXECUTED_BY_THIS_BATCH
from tests._approved_content import approved_content


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _client(session: AsyncSession, token: str) -> AsyncClient:
    app = FastAPI()
    app.include_router(agent_proposals.router)
    app.dependency_overrides[get_session] = lambda: session
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {token}"})


async def _seed(
    session: AsyncSession,
    agent_id: str,
    *,
    status: ProposalStatus = ProposalStatus.EXECUTING,
    batch_id: uuid.UUID | None = None,
    proposed_path: str | None = "Artist/2024",
    proposed_filename: str = "Artist - Set.mp3",
) -> RenameProposal:
    file_id = uuid.uuid4()
    session.add(
        FileRecord(
            id=file_id,
            sha256_hash="0" * 64,
            original_path=f"/music/track-{file_id}.mp3",
            original_filename="track.mp3",
            current_path=f"/music/track-{file_id}.mp3",
            file_type="mp3",
            file_size=1024,
            agent_id=agent_id,
        )
    )
    proposal = RenameProposal(
        id=uuid.uuid4(),
        file_id=file_id,
        proposed_filename=proposed_filename,
        proposed_path=proposed_path,
        status=status.value,
        approved_sha256=approved_content(file_id, status.value),
        exec_batch_id=batch_id,
    )
    session.add(proposal)
    await session.commit()
    return proposal


def _body(batch_id: uuid.UUID, *, proposed_path: str = "Artist/2024", proposed_filename: str = "Artist - Set.mp3") -> dict[str, str]:
    return {"batch_id": str(batch_id), "proposed_path": proposed_path, "proposed_filename": proposed_filename}


async def test_a_row_still_claimed_for_this_batch_and_destination_is_204(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    async with _client(session, token) as ac:
        first = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
        second = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert (first.status_code, second.status_code) == (204, 204), (first.text, second.text)
    # phaze-o63kv: a yes stamps the move's start and changes nothing else, so asking twice is harmless.
    proposal_id = proposal.id
    session.expire_all()
    row = (await session.execute(select(RenameProposal).where(RenameProposal.id == proposal_id))).scalar_one()
    assert (row.status, row.exec_batch_id) == (ProposalStatus.EXECUTING.value, batch_id)
    assert row.exec_started_at is not None


async def test_a_retried_claim_for_the_same_batch_is_204_and_keeps_the_first_stamp(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """phaze-o63kv: a claim retried after a lost response must not refuse a row this batch already started."""
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    proposal_id = proposal.id
    async with _client(session, token) as ac:
        first = await ac.post(f"/api/internal/agent/proposals/{proposal_id}/claim", json=_body(batch_id))
        session.expire_all()
        stamp = (await session.execute(select(RenameProposal.exec_started_at).where(RenameProposal.id == proposal_id))).scalar_one()
        retried = await ac.post(f"/api/internal/agent/proposals/{proposal_id}/claim", json=_body(batch_id))
    assert (first.status_code, retried.status_code) == (204, 204), retried.text
    assert retried.content == b""  # the wire shape agents already parse: an empty 204
    session.expire_all()
    assert (await session.execute(select(RenameProposal.exec_started_at).where(RenameProposal.id == proposal_id))).scalar_one() == stamp


async def test_a_refused_claim_stamps_nothing(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """The stamp sits in the UPDATE's WHERE: a 409 leaves the row exactly as it was, so a cancel can still release it."""
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    proposal_id = proposal.id
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal_id}/claim", json=_body(uuid.uuid4()))
    assert response.status_code == 409
    session.expire_all()
    row = (await session.execute(select(RenameProposal).where(RenameProposal.id == proposal_id))).scalar_one()
    assert (row.status, row.exec_batch_id, row.exec_started_at) == (ProposalStatus.EXECUTING.value, batch_id, None)


async def test_a_claim_that_lands_after_a_cancel_released_the_row_is_409(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """Cancel first, claim second: the released row is APPROVED, so the claim refuses and the file is not moved."""
    from phaze.services.execution_cancel import release_unstarted_proposals

    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    assert await release_unstarted_proposals(session, batch_id) == 1
    await session.commit()
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert response.status_code == 409
    assert response.json()["detail"] == "proposal is approved, not executing"


async def test_a_cancel_that_lands_after_the_claim_leaves_the_started_row_executing(
    session: AsyncSession, seed_test_agent: tuple[Agent, str]
) -> None:
    """Claim first, cancel second: the row's move has begun, so cancel leaves it EXECUTING for the agent to report."""
    from phaze.services.execution_cancel import count_started_proposals, release_unstarted_proposals

    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    proposal_id = proposal.id
    async with _client(session, token) as ac:
        assert (await ac.post(f"/api/internal/agent/proposals/{proposal_id}/claim", json=_body(batch_id))).status_code == 204
    assert await release_unstarted_proposals(session, batch_id) == 0
    assert await count_started_proposals(session, batch_id) == 1
    session.expire_all()
    row = (await session.execute(select(RenameProposal).where(RenameProposal.id == proposal_id))).scalar_one()
    assert (row.status, row.exec_batch_id) == (ProposalStatus.EXECUTING.value, batch_id)


def test_a_row_that_matched_on_reread_gets_a_named_reason() -> None:
    """The refusal reason is read back after the UPDATE matched nothing; a row that changed in between still gets a reason."""
    batch_id = uuid.uuid4()
    row = RenameProposal(status=ProposalStatus.EXECUTING.value, exec_batch_id=batch_id, proposed_filename="Artist - Set.mp3", proposed_path=None)
    reason = agent_proposals._claim_refusal_reason(row, agent_proposals.ProposalExecutionClaim(**_body(batch_id, proposed_path="")))
    assert reason == "proposal changed while it was being claimed"


async def test_a_null_proposed_path_matches_the_empty_string_dispatch_sends(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """Dispatch folds a NULL ``proposed_path`` to ``""`` (rename in place); the check folds the same way."""
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id, proposed_path=None)
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id, proposed_path=""))
    assert response.status_code == 204, response.text


@pytest.mark.parametrize(
    ("change", "detail"),
    [
        ("batch", "proposal is claimed by a different batch"),
        ("filename", "proposed filename changed since dispatch"),
        ("path", "proposed path changed since dispatch"),
    ],
)
async def test_a_mismatched_batch_filename_or_path_is_409_with_its_reason(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], change: str, detail: str
) -> None:
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    body = {
        "batch": _body(uuid.uuid4()),
        "filename": _body(batch_id, proposed_filename="Artist - Old Name.mp3"),
        "path": _body(batch_id, proposed_path="Old/Folder"),
    }[change]
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=body)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == detail


@pytest.mark.parametrize("status", [s for s in ProposalStatus if s is not ProposalStatus.EXECUTING])
async def test_a_row_not_executing_is_409_whatever_batch_it_names(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], status: ProposalStatus
) -> None:
    """Released (approved), re-reviewed (pending / rejected), or already terminal: never this job's to move."""
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    # Even a row still stamped with the job's batch id (a terminal row keeps it) is refused.
    proposal = await _seed(session, agent.id, status=status, batch_id=batch_id)
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert response.status_code == 409, response.text
    # phaze-7c4gr (review R1 F4): a row this same batch already executed has its own detail, which the agent skips.
    expected = ALREADY_EXECUTED_BY_THIS_BATCH if status is ProposalStatus.EXECUTED else f"proposal is {status.value}, not executing"
    assert response.json()["detail"] == expected


async def test_a_missing_proposal_is_409_not_404(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """404 is reserved for "this controller has no claim route", which the agent fails closed on."""
    _agent, token = seed_test_agent
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{uuid.uuid4()}/claim", json=_body(uuid.uuid4()))
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "proposal no longer exists"


async def test_another_agents_proposal_is_403_before_any_state_is_read(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """Even a body that would match exactly is 403 for a proposal whose file another agent owns."""
    _agent, token = seed_test_agent
    other_token = f"phaze_agent_{secrets.token_urlsafe(32)}"
    session.add(
        Agent(
            id="other-agent",
            name="other",
            kind="fileserver",
            token_hash=hashlib.sha256(other_token.encode("utf-8")).hexdigest(),
            scan_roots=["/music"],
        )
    )
    await session.commit()
    batch_id = uuid.uuid4()
    proposal = await _seed(session, "other-agent", batch_id=batch_id)
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert response.status_code == 403, response.text
    async with _client(session, other_token) as ac:
        owner = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert owner.status_code == 204, owner.text


async def test_an_unknown_field_is_refused(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json={**_body(batch_id), "status": "executing"})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# phaze-lolyg: a copy set aside on the Duplicates page while its batch was queued
# ---------------------------------------------------------------------------


async def _set_aside(session: AsyncSession, proposal: RenameProposal) -> None:
    session.add(DedupResolution(id=uuid.uuid4(), file_id=proposal.file_id, canonical_file_id=None))
    await session.commit()


async def _state(session: AsyncSession, proposal_id: uuid.UUID) -> tuple[str, uuid.UUID | None, object]:
    stmt = select(RenameProposal).where(RenameProposal.id == proposal_id).execution_options(populate_existing=True)
    row = (await session.execute(stmt)).scalar_one()
    return row.status, row.exec_batch_id, row.exec_started_at


async def test_a_copy_set_aside_before_its_claim_is_409_and_goes_back_to_approved(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """Set aside, then the agent asks: refused with the reason, and released in the same transaction so it never reads as Moving."""
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    await _set_aside(session, proposal)
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
        again = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert response.status_code == 409
    assert response.json()["detail"] == agent_proposals.SET_ASIDE_REFUSAL
    assert await _state(session, proposal.id) == (ProposalStatus.APPROVED.value, None, None)
    # A replayed ask finds the row already released: the ordinary write-free refusal.
    assert (again.status_code, again.json()["detail"]) == (409, "proposal is approved, not executing")


async def test_a_copy_set_aside_after_its_claim_is_answered_204_again_with_its_first_stamp(
    session: AsyncSession, seed_test_agent: tuple[Agent, str]
) -> None:
    """The dispatcher's change 1: stamped, then set aside, then asked again (a lost 204, an SAQ replay) = 204, stamp unchanged."""
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    async with _client(session, token) as ac:
        assert (await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))).status_code == 204
        stamped = await _state(session, proposal.id)
        await _set_aside(session, proposal)
        retried = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
    assert retried.status_code == 204, retried.text
    assert await _state(session, proposal.id) == stamped
    assert stamped[2] is not None


async def test_a_set_aside_copy_named_for_another_batch_is_refused_without_a_write(session: AsyncSession, seed_test_agent: tuple[Agent, str]) -> None:
    """The release is guarded on THIS batch: a stale job's ask leaves another batch's row exactly as it was."""
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    await _set_aside(session, proposal)
    async with _client(session, token) as ac:
        response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(uuid.uuid4()))
    assert (response.status_code, response.json()["detail"]) == (409, "proposal is claimed by a different batch")
    assert await _state(session, proposal.id) == (ProposalStatus.EXECUTING.value, batch_id, None)


@pytest.mark.parametrize("first", ["cancel", "refusal"])
async def test_cancel_and_the_set_aside_refusal_release_the_row_once_whichever_lands_first(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], first: str
) -> None:
    """Both releases carry the same guard (executing, this batch, not started), so the second matches nothing.

    The two cannot run truly at once on the test fixtures (one connection); under READ COMMITTED the second
    UPDATE waits on the first's row lock and re-checks its WHERE against the committed row, which is the
    ordering exercised here.
    """
    from phaze.services.execution_cancel import release_unstarted_proposals

    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    await _set_aside(session, proposal)
    async with _client(session, token) as ac:
        if first == "cancel":
            assert await release_unstarted_proposals(session, batch_id) == 1
            await session.commit()
            response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
            assert (response.status_code, response.json()["detail"]) == (409, "proposal is approved, not executing")
        else:
            response = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))
            assert (response.status_code, response.json()["detail"]) == (409, agent_proposals.SET_ASIDE_REFUSAL)
            assert await release_unstarted_proposals(session, batch_id) == 0
            await session.commit()
    assert await _state(session, proposal.id) == (ProposalStatus.APPROVED.value, None, None)


async def test_a_begun_move_is_never_released_even_when_a_stale_ask_names_another_destination(
    session: AsyncSession, seed_test_agent: tuple[Agent, str]
) -> None:
    """The release is guarded on ``exec_started_at IS NULL``: a row whose move began stays EXECUTING for the agent to report."""
    agent, token = seed_test_agent
    batch_id = uuid.uuid4()
    proposal = await _seed(session, agent.id, batch_id=batch_id)
    async with _client(session, token) as ac:
        assert (await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id))).status_code == 204
        stamped = await _state(session, proposal.id)
        await _set_aside(session, proposal)
        stale = await ac.post(f"/api/internal/agent/proposals/{proposal.id}/claim", json=_body(batch_id, proposed_filename="Other.mp3"))
    assert (stale.status_code, stale.json()["detail"]) == (409, "proposed filename changed since dispatch")
    assert await _state(session, proposal.id) == stamped
