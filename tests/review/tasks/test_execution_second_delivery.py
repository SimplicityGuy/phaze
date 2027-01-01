# ruff: noqa: F811
"""A second delivery of a finished job moves nothing, counts nothing and leaves the batch complete (phaze-7c4gr, review R1 F4).

The finding: a batch of 3 completed cleanly; the same job payload delivered again with fresh job metadata moved no
file, but its refused claims were counted as failures and written as FAILED audit rows, so the batch read
"complete with errors", failed 3 of total 3. The claim check now refuses such a proposal with
``ALREADY_EXECUTED_BY_THIS_BATCH``, which the agent skips; the sub-batch's last item still carries
``sub_batch_terminal`` (terminal step ``skipped``, which counts nothing), so a batch can still end on it.

The real dispatch claim, real client over ASGI, real controller routes on a real Valkey, and real files.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select

from phaze.models.execution import ExecutionLog
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.agent_exec_batches import _compute_increments
from phaze.schemas.agent_exec_batches import ExecBatchProgressPayload
from phaze.schemas.agent_proposals import ALREADY_EXECUTED_BY_THIS_BATCH
from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload, ExecuteBatchProposalItem
from phaze.services.agent_client import AgentApiClientError, PhazeAgentClient
from phaze.services.execution_dispatch import claim_approved_proposals
from phaze.tasks import execution
from tests.review.tasks._execution_contract_scenarios import _make_api_client_mock, _make_job_mock, _patch_settings
from tests.review.tasks.test_execution_claim_check import _cleanup, _controller, _seed_three_approved, _start_counters, valkey  # noqa: F401


if TYPE_CHECKING:
    from pathlib import Path

    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


async def _deliver(session: AsyncSession, redis: redis_async.Redis, token: str, payload: ExecuteApprovedBatchPayload, job: Any) -> dict[str, Any]:
    async with AsyncClient(
        transport=ASGITransport(app=_controller(session, redis)), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
    ) as http:
        api = PhazeAgentClient(base_url="http://test", token=token, _client=http)
        return await execution.execute_approved_batch({"api_client": api, "job": job}, **payload.model_dump(mode="json"))


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


@pytest.mark.parametrize("first_terminal", ["delivered", "lost"])
async def test_a_second_delivery_of_a_finished_job_leaves_the_batch_complete_and_moves_nothing(
    session: AsyncSession,
    seed_test_agent: tuple[Agent, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    valkey: redis_async.Redis,
    first_terminal: str,
) -> None:
    """Acceptance 4, and dispatcher point 3: every item skipped keeps the earlier counts; the skipped last item ends the batch.

    ``lost``: the first delivery's terminal event never landed (the hash still reads running, ``subjobs_completed`` 0),
    so only the second delivery's skipped last item can end the batch -- and it does, as ``complete``.
    """
    agent, token = seed_test_agent
    agent_id = agent.id
    _patch_settings(monkeypatch, [str(tmp_path)])
    await _seed_three_approved(session, agent_id, tmp_path)
    batch_id = uuid.uuid4()
    items = (await claim_approved_proposals(session, batch_id))[agent_id]
    await session.commit()
    payload = ExecuteApprovedBatchPayload(batch_id=batch_id, agent_id=agent_id, proposals=items)
    key = await _start_counters(valkey, batch_id, agent_id, total=3)
    jobs = [_make_job_mock(), _make_job_mock()]
    try:
        assert (await _deliver(session, valkey, token, payload, jobs[0]))["status"] == "completed"
        if first_terminal == "lost":
            await valkey.hset(key, mapping={"status": "running", "subjobs_completed": 0})
        before = await valkey.hgetall(key)
        tree_before = _tree(tmp_path)
        logs_before = (await session.execute(select(func.count()).select_from(ExecutionLog))).scalar_one()
        sent: list[ExecBatchProgressPayload] = []
        real_progress = PhazeAgentClient.post_exec_batch_progress

        async def _spy(self: PhazeAgentClient, batch: uuid.UUID, body: ExecBatchProgressPayload) -> Any:
            sent.append(body)
            return await real_progress(self, batch, body)

        monkeypatch.setattr(PhazeAgentClient, "post_exec_batch_progress", _spy)

        result = await _deliver(session, valkey, token, payload, jobs[1])

        assert result == {"batch_id": str(batch_id), "status": "completed", "processed_count": 3, "error_count": 0}
        after = await valkey.hgetall(key)
        assert after["status"] == "complete"
        for counter in ("completed", "copied", "verified", "deleted", f"agent:{agent_id}:completed"):
            assert after[counter] == before[counter] == "3", counter
        assert after.get("failed", "0") == "0"
        assert int(after["subjobs_completed"]) == int(before["subjobs_completed"]) + 1, "the skipped last item carried the terminal flag"
        assert [(body.proposal_id, body.terminal_step, body.sub_batch_terminal) for body in sent] == [(items[-1].proposal_id, "skipped", True)]
        assert _tree(tmp_path) == tree_before == ["Clean/clean_a.mp3", "Clean/clean_b.mp3", "Clean/clean_c.mp3"], "nothing moved"
        assert (await session.execute(select(func.count()).select_from(ExecutionLog))).scalar_one() == logs_before == 3, "no audit row"
        session.expire_all()
        assert {row.status for row in (await session.execute(select(RenameProposal))).scalars()} == {ProposalStatus.EXECUTED.value}
        assert not [name for name in jobs[1].meta if name.startswith("claim_refused:")], "a skip is not persisted as a refusal"
    finally:
        for job in jobs:
            await _cleanup(valkey, key, job)


def test_a_skipped_event_counts_nothing() -> None:
    """``_compute_increments`` for terminal step ``skipped``: no counter moves; only the terminal flag adds ``subjobs_completed``."""
    body = ExecBatchProgressPayload(
        request_id=uuid.uuid4(), batch_id=uuid.uuid4(), agent_id="a", sub_batch_index=0, proposal_id=uuid.uuid4(), terminal_step="skipped"
    )
    assert _compute_increments(body) == {}


def _item() -> ExecuteBatchProposalItem:
    return ExecuteBatchProposalItem(
        proposal_id=uuid.uuid4(), file_id=uuid.uuid4(), source_path="/music/a.mp3", proposed_path="", proposed_filename="b.mp3", sha256_hash="0" * 64
    )


async def test_a_skipped_last_item_sent_to_a_controller_without_the_step_raises_for_replay_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Dispatcher check 2: an older controller 422s ``skipped``. The terminal event is then lost, so the job raises for replay.

    Nothing else is written: no audit row, no proposal report, no counted failure. The batch keeps its counts and is
    never marked failed by this; the controller is deployed first (docs/deployment.md), so this is the rollout-order
    mistake's cost, as for every other lost terminal event.
    """
    _patch_settings(monkeypatch, [str(tmp_path)])
    api = _make_api_client_mock()
    api.claim_execution_proposal = AsyncMock(side_effect=AgentApiClientError("409", status_code=409, detail=ALREADY_EXECUTED_BY_THIS_BATCH))
    api.post_exec_batch_progress = AsyncMock(side_effect=AgentApiClientError("422", status_code=422, detail=None))
    payload = ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="a", proposals=[_item()])

    with pytest.raises(execution.ExecBatchTerminalReportError):
        await execution.execute_approved_batch({"api_client": api, "job": _make_job_mock()}, **payload.model_dump(mode="json"))

    api.post_execution_log.assert_not_called()
    api.patch_execution_log.assert_not_called()
    api.patch_proposal_state.assert_not_called()
    (call,) = api.post_exec_batch_progress.await_args_list
    assert (call.args[1].terminal_step, call.args[1].sub_batch_terminal) == ("skipped", True)


async def test_a_skipped_item_that_is_not_last_posts_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Only the last item reports a skip; any other skip is silent, so the batch counters see the earlier delivery's events only."""
    _patch_settings(monkeypatch, [str(tmp_path)])
    api = _make_api_client_mock()
    api.claim_execution_proposal = AsyncMock(side_effect=AgentApiClientError("409", status_code=409, detail=ALREADY_EXECUTED_BY_THIS_BATCH))
    payload = ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="a", proposals=[_item(), _item()])

    result = await execution.execute_approved_batch({"api_client": api, "job": _make_job_mock()}, **payload.model_dump(mode="json"))

    assert (result["status"], result["error_count"]) == ("completed", 0)
    (call,) = api.post_exec_batch_progress.await_args_list
    assert call.args[1].proposal_id == payload.proposals[-1].proposal_id
