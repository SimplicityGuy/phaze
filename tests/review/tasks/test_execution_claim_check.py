"""The execute job asks the controller before it touches each file (phaze-hbfms, review R1 F1 agent half).

The finding: running the real ``execute_approved_batch`` against a scratch folder, a proposal the
controller would answer 409 for was moved anyway -- the 409 only arrived in reply to the post-move
report, the job raised ``ExecCommittedReportError`` on every attempt, and the file after it never ran.

ADR-0012 (verification fidelity and operator attribution) rule 3 decides the shape of the first two tests: the artifact under test is the claim
verdict, and its real consumer is the move. So the REAL dispatch claim
(``execution_dispatch.claim_approved_proposals``) builds the job, the REAL ``PhazeAgentClient``
talks over ASGI to the REAL controller routes (claim, execution log, proposal state, batch progress
on a real Valkey), and the REAL task moves real files under ``tmp_path``. The remaining tests pin
the task's branches with a mocked client.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
import uuid

from fastapi import APIRouter, FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import redis.asyncio as redis_async
from sqlalchemy import select, update

from phaze.database import get_session
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers import agent_exec_batches, agent_execution, agent_proposals
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload, ExecuteBatchProposalItem
from phaze.services.agent_client import AgentApiAuthError, AgentApiClientError, AgentApiServerError, PhazeAgentClient
from phaze.services.execution_dispatch import claim_approved_proposals, release_unsent_proposals
from phaze.tasks import execution
from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives
from tests._execute_capability import mark_execute_capable
from tests.review.tasks._execution_contract_scenarios import _make_api_client_mock, _make_job_mock, _patch_settings


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


# ---------------------------------------------------------------------------
# Real controller, real client, real files
# ---------------------------------------------------------------------------


async def _seed_three_approved(session: AsyncSession, agent_id: str, root: Path) -> list[RenameProposal]:
    await mark_execute_capable(session, agent_id)
    proposals = []
    for name in ("a", "b", "c"):
        source = root / "incoming" / f"messy_{name}.mp3"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(f"synthetic audio {name}".encode())
        file = FileRecord(
            id=uuid.uuid4(),
            agent_id=agent_id,
            original_path=str(source),
            current_path=str(source),
            original_filename=source.name,
            file_type="mp3",
            file_size=source.stat().st_size,
            sha256_hash=hashlib.sha256(source.read_bytes()).hexdigest(),
        )
        proposal = RenameProposal(
            id=uuid.uuid4(),
            file_id=file.id,
            proposed_filename=f"clean_{name}.mp3",
            proposed_path="Clean",
            status="approved",
            approved_sha256=file.sha256_hash,  # phaze-ys1oo: the content the approval was checked against
        )
        session.add(file)
        session.add(proposal)
        proposals.append(proposal)
    await session.commit()
    return proposals


def _controller(session: AsyncSession, redis: redis_async.Redis, *, with_claim_route: bool = True) -> FastAPI:
    app = FastAPI()
    proposals_router = agent_proposals.router
    if not with_claim_route:
        # A controller older than phaze-hbfms: the state PATCH exists, the claim route does not.
        proposals_router = APIRouter()
        proposals_router.routes.extend(route for route in agent_proposals.router.routes if not getattr(route, "path", "").endswith("/claim"))
    for router in (agent_execution.router, proposals_router, agent_exec_batches.router):
        app.include_router(router)
    app.dependency_overrides[get_session] = lambda: session
    app.state.redis = redis
    return app


@pytest.fixture
async def valkey() -> AsyncIterator[redis_async.Redis]:
    client = redis_async.Redis.from_url(os.environ["PHAZE_REDIS_URL"], decode_responses=True)
    yield client
    await client.aclose()


async def _start_counters(redis: redis_async.Redis, batch_id: uuid.UUID, agent_id: str, total: int) -> str:
    key = f"exec:{batch_id}"
    await redis.hset(
        key, mapping={"total": total, f"agent:{agent_id}:total": total, "subjobs_expected": 1, "subjobs_completed": 0, "status": "running"}
    )
    await redis.set(agent_exec_batches.ACTIVE_DISPATCH_KEY, str(batch_id))
    return key


async def _cleanup(redis: redis_async.Redis, key: str, job: Any) -> None:
    await redis.delete(key, agent_exec_batches.ACTIVE_DISPATCH_KEY)
    request_ids = [f"exec_progress_req:{value}" for name, value in job.meta.items() if name.startswith("req_id:")]
    if request_ids:
        await redis.delete(*request_ids)


async def _re_review(session: AsyncSession, batch_id: uuid.UUID, proposal_id: uuid.UUID, scenario: str) -> uuid.UUID | None:
    """Take ``proposal_id`` away from ``batch_id`` the ways the operator and dispatcher can; returns any new batch."""
    # The only path out of EXECUTING besides the agent's report (the o63kv recover/cancel path will be a second).
    assert await release_unsent_proposals(session, batch_id, [proposal_id]) == 1
    if scenario == "released":
        return None
    await session.execute(update(RenameProposal).where(RenameProposal.id == proposal_id).values(status=ProposalStatus.PENDING.value))
    if scenario == "rejected":
        await session.execute(update(RenameProposal).where(RenameProposal.id == proposal_id).values(status=ProposalStatus.REJECTED.value))
        await session.commit()
        return None
    # "redispatched": edited to a new name, approved again, claimed by a second Execute.
    await session.execute(
        update(RenameProposal)
        .where(RenameProposal.id == proposal_id)
        .values(proposed_filename="EDITED NAME.mp3", status=ProposalStatus.APPROVED.value)
    )
    await session.commit()
    second_batch = uuid.uuid4()
    claimed = await claim_approved_proposals(session, second_batch)
    await session.commit()
    assert [item.proposal_id for items in claimed.values() for item in items] == [proposal_id]
    return second_batch


@pytest.mark.parametrize("scenario", ["released", "rejected", "redispatched"])
async def test_a_proposal_taken_back_after_dispatch_is_not_moved_and_the_next_one_is(
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
    scenario: str,
) -> None:
    """The finding's own shape -- three files, the middle one no longer this batch's -- now ends with B in place and C moved."""
    agent, token = seed_test_agent
    _patch_settings(monkeypatch, [str(tmp_path)])
    seeded = {p.id: p for p in await _seed_three_approved(session, agent.id, tmp_path)}
    batch_id = uuid.uuid4()
    groups = await claim_approved_proposals(session, batch_id)
    await session.commit()
    items = groups[agent.id]
    # B is the MIDDLE item in the job's own order (dispatch orders by created_at, then id), so C runs after it.
    a, b, c = (seeded[item.proposal_id] for item in items)
    letter = {p.id: p.proposed_filename.removeprefix("clean_").removesuffix(".mp3") for p in (a, b, c)}
    second_batch = await _re_review(session, batch_id, b.id, scenario)

    payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent.id, proposals=items)
    key = await _start_counters(valkey, batch_id, agent.id, total=3)
    job = _make_job_mock()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=_controller(session, valkey)), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
        ) as http:
            api = PhazeAgentClient(base_url="http://test", token=token, _client=http)
            result = await execution.execute_approved_batch({"api_client": api, "job": job}, **payload.model_dump(mode="json"))

        assert result == {"batch_id": str(batch_id), "status": "completed_with_errors", "processed_count": 3, "error_count": 1}
        tree = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*.mp3"))
        assert tree == sorted([f"Clean/clean_{letter[a.id]}.mp3", f"Clean/clean_{letter[c.id]}.mp3", f"incoming/messy_{letter[b.id]}.mp3"])

        session.expire_all()
        rows = {row.id: row for row in (await session.execute(select(RenameProposal))).scalars()}
        assert rows[a.id].status == rows[c.id].status == ProposalStatus.EXECUTED.value
        # B's row is exactly what the operator / second dispatch left: the job reported no state for it.
        expected_b = {"released": ("approved", None), "rejected": ("rejected", None), "redispatched": ("executing", second_batch)}[scenario]
        assert (rows[b.id].status, rows[b.id].exec_batch_id) == expected_b

        logs = {log.proposal_id: log for log in (await session.execute(select(ExecutionLog))).scalars()}
        assert logs[a.id].status == logs[c.id].status == "completed"
        assert logs[b.id].status == "failed"
        expected_reason = {
            "released": "proposal is approved, not executing",
            "rejected": "proposal is rejected, not executing",
            "redispatched": "proposal is claimed by a different batch",
        }[scenario]
        assert logs[b.id].error_message == f"claim: refused by the controller, nothing was moved: {expected_reason}"

        counters = await valkey.hgetall(key)
        assert (counters["deleted"], counters["failed"], counters.get("copied")) == ("2", "1", "2")
        assert (counters["status"], counters["subjobs_completed"]) == ("complete_with_errors", "1")
        assert f"claim_refused:{b.id}" in job.meta
    finally:
        await _cleanup(valkey, key, job)


async def test_a_copy_set_aside_after_dispatch_is_not_moved_its_approval_is_kept_and_counted_once(
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
) -> None:
    """phaze-lolyg acceptance 2 at the move: B's copy is set aside while the job is queued, so B stays put and C still moves.

    The batch's own totals add up (three processed, B counted once, as a named refusal), the batch ends, and B's row
    is APPROVED again with no batch -- not left reading as Moving -- so Undo on the Duplicates page returns it to Execute.
    """
    from phaze.models.dedup_resolution import DedupResolution
    from phaze.services.execution_dispatch import get_approved_dispatch_selection

    agent, token = seed_test_agent
    _patch_settings(monkeypatch, [str(tmp_path)])
    seeded = {p.id: p for p in await _seed_three_approved(session, agent.id, tmp_path)}
    batch_id = uuid.uuid4()
    groups = await claim_approved_proposals(session, batch_id)
    await session.commit()
    items = groups[agent.id]
    a, b, c = (seeded[item.proposal_id] for item in items)
    letter = {p.id: p.proposed_filename.removeprefix("clean_").removesuffix(".mp3") for p in (a, b, c)}
    marker = DedupResolution(id=uuid.uuid4(), file_id=b.file_id, canonical_file_id=None)
    session.add(marker)
    await session.commit()

    payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent.id, proposals=items)
    key = await _start_counters(valkey, batch_id, agent.id, total=3)
    job = _make_job_mock()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=_controller(session, valkey)), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
        ) as http:
            api = PhazeAgentClient(base_url="http://test", token=token, _client=http)
            result = await execution.execute_approved_batch({"api_client": api, "job": job}, **payload.model_dump(mode="json"))

        assert result == {"batch_id": str(batch_id), "status": "completed_with_errors", "processed_count": 3, "error_count": 1}
        tree = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*.mp3"))
        assert tree == sorted([f"Clean/clean_{letter[a.id]}.mp3", f"Clean/clean_{letter[c.id]}.mp3", f"incoming/messy_{letter[b.id]}.mp3"])

        rows = {row.id: row for row in (await session.execute(select(RenameProposal).execution_options(populate_existing=True))).scalars()}
        assert rows[a.id].status == rows[c.id].status == ProposalStatus.EXECUTED.value
        assert (rows[b.id].status, rows[b.id].exec_batch_id, rows[b.id].exec_started_at) == (ProposalStatus.APPROVED.value, None, None)

        logs = {log.proposal_id: log for log in (await session.execute(select(ExecutionLog))).scalars()}
        assert logs[b.id].status == "failed"
        assert logs[b.id].error_message == f"claim: refused by the controller, nothing was moved: {agent_proposals.SET_ASIDE_REFUSAL}"
        counters = await valkey.hgetall(key)
        assert (counters["deleted"], counters["failed"], counters.get("copied")) == ("2", "1", "2")
        assert (counters["status"], counters["subjobs_completed"]) == ("complete_with_errors", "1")

        # Undo on the Duplicates page: the kept approval is claimable again, unchanged.
        await session.delete(marker)
        await session.commit()
        selection = await get_approved_dispatch_selection(session)
        assert [item.proposal_id for items in selection.groups.values() for item in items] == [b.id]
    finally:
        await _cleanup(valkey, key, job)


async def test_a_controller_without_the_claim_route_moves_nothing(
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
) -> None:
    """Agent deployed before its controller: the claim gets a real 404, and the job fails before any write."""
    agent, token = seed_test_agent
    _patch_settings(monkeypatch, [str(tmp_path)])
    proposals = await _seed_three_approved(session, agent.id, tmp_path)
    batch_id = uuid.uuid4()
    groups = await claim_approved_proposals(session, batch_id)
    await session.commit()
    payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent.id, proposals=groups[agent.id])
    key = await _start_counters(valkey, batch_id, agent.id, total=3)
    job = _make_job_mock()
    try:
        app = _controller(session, valkey, with_claim_route=False)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {token}"}) as http:
            api = PhazeAgentClient(base_url="http://test", token=token, _client=http)
            with pytest.raises(execution.ExecClaimUnavailableError, match="-> 404"):
                await execution.execute_approved_batch({"api_client": api, "job": job}, **payload.model_dump(mode="json"))

        assert sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*.mp3")) == [
            "incoming/messy_a.mp3",
            "incoming/messy_b.mp3",
            "incoming/messy_c.mp3",
        ]
        assert not [name for name in job.meta if name.split(":")[0] in {"move_intent_hash", "moved", "failed_step", "claim_refused"}]
        session.expire_all()
        assert (await session.execute(select(ExecutionLog))).scalars().all() == []
        statuses = {row.id: row.status for row in (await session.execute(select(RenameProposal))).scalars()}
        assert statuses == dict.fromkeys((p.id for p in proposals), ProposalStatus.EXECUTING.value)
        counters = await valkey.hgetall(key)
        assert (counters["status"], counters["subjobs_completed"], counters.get("failed")) == ("running", "0", None)
    finally:
        await _cleanup(valkey, key, job)


# ---------------------------------------------------------------------------
# Branches, with a mocked client
# ---------------------------------------------------------------------------


def _three_items(tmp_path: Path) -> list[ExecuteBatchProposalItem]:
    items = []
    for name in ("a", "b", "c"):
        source = tmp_path / f"messy_{name}.mp3"
        source.write_bytes(f"synthetic audio {name}".encode())
        items.append(
            ExecuteBatchProposalItem(
                proposal_id=uuid.uuid4(),
                file_id=uuid.uuid4(),
                source_path=str(source),
                proposed_path="Clean",
                proposed_filename=f"clean_{name}.mp3",
                sha256_hash=hashlib.sha256(source.read_bytes()).hexdigest(),
            )
        )
    return items


def _refusing(refused: uuid.UUID, detail: str | None = "proposal is approved, not executing") -> AsyncMock:
    async def _claim(proposal_id: uuid.UUID, _payload: Any) -> None:
        if proposal_id == refused:
            raise AgentApiClientError("POST ... -> 409", status_code=409, detail=detail)

    return AsyncMock(side_effect=_claim)


async def test_a_replayed_job_neither_re_asks_nor_re_moves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replay of a finished job: no proposal is asked twice, no file moves twice, B's refusal is re-reported as recorded."""
    _patch_settings(monkeypatch, [str(tmp_path)])
    items = _three_items(tmp_path)
    payload = ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="agent-a", proposals=items)
    api = _make_api_client_mock()
    api.claim_execution_proposal = _refusing(items[1].proposal_id)
    job = _make_job_mock()
    moves: list[Path] = []
    primitives = LocalFilesystemPrimitives()
    actual_move = primitives.atomic_same_fs_move

    def counted_move(source: Path, destination: Path) -> None:
        moves.append(source)
        actual_move(source, destination)

    monkeypatch.setattr(primitives, "atomic_same_fs_move", counted_move)
    ctx = {"api_client": api, "job": job, "filesystem_primitives": primitives}
    first = await execution.execute_approved_batch(ctx, **payload.model_dump(mode="json"))
    # The claim body is exactly what the job carries, under the job's batch.
    sent = [call.args[1] for call in api.claim_execution_proposal.await_args_list]
    assert [(s.batch_id, s.proposed_path, s.proposed_filename) for s in sent] == [(payload.batch_id, "Clean", i.proposed_filename) for i in items]
    replay = await execution.execute_approved_batch(ctx, **payload.model_dump(mode="json"))

    assert first == replay == {"batch_id": str(payload.batch_id), "status": "completed_with_errors", "processed_count": 3, "error_count": 1}
    assert [call.args[0] for call in api.claim_execution_proposal.await_args_list] == [i.proposal_id for i in items]
    assert moves == [Path(items[0].source_path), Path(items[2].source_path)]
    assert Path(items[1].source_path).is_file()
    assert not (tmp_path / "Clean" / "clean_b.mp3").exists()
    reason = "claim: refused by the controller, nothing was moved: proposal is approved, not executing"
    b_patches = [call.args[1] for call in api.patch_execution_log.await_args_list if call.args[1].error_message is not None]
    assert [(p.status, p.error_message) for p in b_patches] == [("failed", reason), ("failed", reason)]
    # B never gets a proposal-state report: a FAILED there would be terminal for a row the operator still owns.
    assert items[1].proposal_id not in [call.args[0] for call in api.patch_proposal_state.await_args_list]
    b_progress = [call.args[1] for call in api.post_exec_batch_progress.await_args_list if call.args[1].proposal_id == items[1].proposal_id]
    assert [(p.terminal_step, p.failed_at_step) for p in b_progress] == [("failed", "claim"), ("failed", "claim")]


@pytest.mark.parametrize(
    "verdict",
    [
        AgentApiClientError("POST ... -> 404: Not Found", status_code=404, detail="Not Found"),
        AgentApiClientError("POST ... -> 422", status_code=422),
        AgentApiAuthError("POST ... -> 403"),
        AgentApiServerError("POST ... -> 503 after retries"),
        RuntimeError("unexpected"),
    ],
    ids=["404", "422", "403", "5xx", "other"],
)
async def test_no_verdict_fails_the_job_before_the_first_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: Exception) -> None:
    _patch_settings(monkeypatch, [str(tmp_path)])
    items = _three_items(tmp_path)
    payload = ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="agent-a", proposals=items)
    api = _make_api_client_mock()
    api.claim_execution_proposal = AsyncMock(side_effect=verdict)
    job = _make_job_mock()
    with pytest.raises(execution.ExecClaimUnavailableError, match="gave no verdict") as caught:
        await execution.execute_approved_batch({"api_client": api, "job": job}, **payload.model_dump(mode="json"))
    assert caught.value.__cause__ is verdict
    assert all(Path(i.source_path).is_file() for i in items)
    assert not (tmp_path / "Clean").exists()
    for method in (api.post_execution_log, api.patch_execution_log, api.patch_proposal_state, api.post_exec_batch_progress):
        method.assert_not_awaited()


async def test_a_refusal_without_a_job_is_still_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy ctx (no SAQ job): nothing to persist, the refusal is reported and the job carries on."""
    _patch_settings(monkeypatch, [str(tmp_path)])
    items = _three_items(tmp_path)
    payload = ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="agent-a", proposals=items)
    api = _make_api_client_mock()
    api.claim_execution_proposal = _refusing(items[1].proposal_id, detail=None)
    result = await execution.execute_approved_batch({"api_client": api}, **payload.model_dump(mode="json"))
    assert result["error_count"] == 1
    assert sorted(p.name for p in (tmp_path / "Clean").iterdir()) == ["clean_a.mp3", "clean_c.mp3"]
    reasons = [call.args[1].error_message for call in api.patch_execution_log.await_args_list if call.args[1].error_message]
    assert reasons == ["claim: refused by the controller, nothing was moved: no longer claimed for this batch"]


async def test_an_unpersisted_refusal_fails_the_job_for_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A refusal the broker did not acknowledge is not reported: the replay asks again and records it then."""
    _patch_settings(monkeypatch, [str(tmp_path)])
    items = _three_items(tmp_path)
    payload = ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="agent-a", proposals=items)
    api = _make_api_client_mock()
    api.claim_execution_proposal = _refusing(items[0].proposal_id)
    job = _make_job_mock()
    seeded_update = job.update.side_effect

    async def failing_update(**kwargs: Any) -> None:
        if any(name.startswith("claim_refused:") for name in kwargs.get("meta", {})):
            raise RuntimeError("synthetic broker outage")
        await seeded_update(**kwargs)

    job.update.side_effect = failing_update
    with pytest.raises(execution.ExecOutcomePersistenceError, match="claim refusal metadata"):
        await execution.execute_approved_batch({"api_client": api, "job": job}, **payload.model_dump(mode="json"))
    api.post_execution_log.assert_not_awaited()
    api.post_exec_batch_progress.assert_not_awaited()
    assert all(Path(i.source_path).is_file() for i in items)
