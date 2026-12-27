# ruff: noqa: F811
"""phaze-hlvrl.5: the listed Execute claim (phaze-np6nr) with set-aside copies (phaze-lolyg) and agents awaiting upgrade (phaze-xxmru).

Execute runs only the list its confirm dialog showed. A set-aside or awaiting-upgrade row is never dispatched and is named
on the page; each is one outcome of the selection, with its own tag in the selection version, so a copy set aside or
restored, or an agent upgraded, after the dialog loaded refuses the click instead of running a list nobody saw.

Implementer's decision (phaze-hlvrl.5), within np6nr's rule that every new reason a row is left unclaimed gets a tag:
both outcomes are IN the version. A revoked agent's rows stay out of it, as np6nr decided.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
import uuid

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import delete, select, update

from phaze.models.agent import Agent
from phaze.models.dedup_resolution import DedupResolution
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.execution_dispatch import get_approved_dispatch_selection
from phaze.services.execution_preflight import get_execution_preflight
from tests._execute_capability import mark_execute_capable
from tests._execute_start import current_selection_version
from tests.review.routers.test_execute_listed_claim import _confirm, _nothing_claimed, _open_dialog, _refusal
from tests.review.routers.test_execution_claim import _agent, _proposal, app_client, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from httpx import AsyncClient
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession


_HTMX = {"HX-Request": "true"}


async def _keeper(session: AsyncSession) -> uuid.UUID:
    keeper = await _proposal(session, status=ProposalStatus.EXECUTED, name=f"keeper-{uuid.uuid4().hex[:6]}")
    return (await session.execute(select(RenameProposal.file_id).where(RenameProposal.id == keeper.id))).scalar_one()


async def _set_aside(session: AsyncSession, proposal: SimpleNamespace, keeper_file: uuid.UUID) -> None:
    file_id = (await session.execute(select(RenameProposal.file_id).where(RenameProposal.id == proposal.id))).scalar_one()
    session.add(DedupResolution(id=uuid.uuid4(), file_id=file_id, canonical_file_id=keeper_file))
    await session.commit()


async def _restore(session: AsyncSession, proposal: SimpleNamespace) -> None:
    file_id = (await session.execute(select(RenameProposal.file_id).where(RenameProposal.id == proposal.id))).scalar_one()
    await session.execute(delete(DedupResolution).where(DedupResolution.file_id == file_id))
    await session.commit()


async def _statuses(session: AsyncSession, *proposals: SimpleNamespace) -> list[str]:
    session.expire_all()
    rows = dict((await session.execute(select(RenameProposal.id, RenameProposal.status))).all())
    return [rows[p.id] for p in proposals]


async def _three_outcomes(session: AsyncSession) -> tuple[SimpleNamespace, SimpleNamespace, SimpleNamespace]:
    """A claimable row and a set-aside copy on a capable agent, and a row on an agent that has not reported the claim check."""
    await _agent(session)
    session.add(
        Agent(id="old-nas", name="old-nas", scan_roots=["/music"], last_status={"agent_version": "2026.11.0"}, last_seen_at=datetime.now(UTC))
    )
    await session.commit()
    keeper = await _keeper(session)
    moves = await _proposal(session, name="moves")
    aside = await _proposal(session, name="aside")
    await _set_aside(session, aside, keeper)
    waits = await _proposal(session, agent_id="old-nas", name="waits")
    return moves, aside, waits


@pytest.mark.asyncio
async def test_execute_sends_only_the_listed_row_and_names_the_set_aside_and_awaiting_upgrade_rows(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    client, enqueue = app_client
    moves, aside, waits = await _three_outcomes(session)

    selection = await get_approved_dispatch_selection(session)
    assert [item.proposal_id for items in selection.groups.values() for item in items] == [moves.id]
    assert [item.proposal_id for item in selection.set_aside] == [aside.id]
    assert selection.awaiting_upgrade == {"old-nas": 1}
    assert selection.invalid == []
    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    assert (preflight.total, preflight.skipped_set_aside, [(a.agent_id, a.count) for a in preflight.awaiting_upgrade]) == (1, 1, [("old-nas", 1)])
    assert preflight.can_execute

    page = BeautifulSoup((await client.get("/s/apply", headers=_HTMX)).text, "html.parser")
    text = " ".join(page.get_text(" ").split())
    assert page.select_one('a[href="/s/dedupe?view=resolved"]') is not None, "the set-aside exception links to the set-aside groups"
    assert "old-nas (running 2026.11.0)" in text, "the agent to upgrade is named"
    dialog = await _open_dialog(client)
    assert dialog.version == selection.version

    response = await _confirm(client, dialog)
    assert response.status_code == 200, response.text
    assert "execute_refused" not in response.headers["HX-Location"], "the listed version still holds, so the click runs"
    sent = [item.proposal_id for call in enqueue.await_args_list for item in call.kwargs["payload"].proposals]
    assert sent == [moves.id], "only the listed row is dispatched"
    assert [call.kwargs["agent_id"] for call in enqueue.await_args_list] == ["agent-a"]
    assert await _statuses(session, moves, aside, waits) == ["executing", "approved", "approved"]


async def _version_moves(session: AsyncSession, before: str, label: str) -> str:
    after = await current_selection_version(session)
    assert after != before, f"{label} did not change the selection version"
    return after


@pytest.mark.asyncio
async def test_each_outcome_is_in_the_version_under_its_own_tag(session: AsyncSession) -> None:
    moves, aside, waits = await _three_outcomes(session)
    keeper = await _keeper(session)
    version = await current_selection_version(session)
    assert await current_selection_version(session) == version

    # A row on the agent awaiting upgrade is listed by its agent: an edit to it changes what the dialog stood for.
    await session.execute(update(RenameProposal).where(RenameProposal.id == waits.id).values(proposed_filename="Waits Edited.mp3"))
    await session.commit()
    version = await _version_moves(session, version, "an edit to an awaiting-upgrade row")
    # An edit to a set-aside copy likewise.
    await session.execute(update(RenameProposal).where(RenameProposal.id == aside.id).values(proposed_filename="Aside Edited.mp3"))
    await session.commit()
    version = await _version_moves(session, version, "an edit to a set-aside row")
    # The copy restored on the Duplicates page becomes claimable: set_aside -> claim.
    await _restore(session, aside)
    version = await _version_moves(session, version, "undoing the set-aside group")
    # The claimable row set aside: claim -> set_aside.
    await _set_aside(session, moves, keeper)
    version = await _version_moves(session, version, "setting a listed row aside")
    # The agent upgraded: awaiting_upgrade -> claim.
    await mark_execute_capable(session, "old-nas")
    await session.commit()
    await _version_moves(session, version, "upgrading the agent")

    selection = await get_approved_dispatch_selection(session)
    assert sorted(item.proposal_id for items in selection.groups.values() for item in items) == sorted([aside.id, waits.id])
    assert [item.proposal_id for item in selection.set_aside] == [moves.id]
    assert selection.awaiting_upgrade == {}


@pytest.mark.asyncio
async def test_a_copy_set_aside_after_the_dialog_loaded_refuses_the_click_and_moves_nothing(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    moves, aside, waits = await _three_outcomes(session)
    second = await _proposal(session, name="second")
    dialog = await _open_dialog(client)
    await _set_aside(session, second, await _keeper(session))

    values = _refusal(await _confirm(client, dialog))
    assert values, "the refusal carries the notice for the fresh list"
    await _nothing_claimed(session, redis_client, enqueue)
    assert await _statuses(session, moves, aside, waits, second) == ["approved"] * 4


@pytest.mark.asyncio
async def test_a_copy_restored_after_the_dialog_loaded_refuses_the_click(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """The dialog said the copy would not move; it would now, so the listed run is refused rather than moving it unseen."""
    client, enqueue = app_client
    moves, aside, waits = await _three_outcomes(session)
    dialog = await _open_dialog(client)
    await _restore(session, aside)

    _refusal(await _confirm(client, dialog))
    await _nothing_claimed(session, redis_client, enqueue)
    assert await _statuses(session, moves, aside, waits) == ["approved"] * 3


@pytest.mark.asyncio
async def test_an_agent_upgraded_after_the_dialog_loaded_refuses_the_click(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    moves, aside, waits = await _three_outcomes(session)
    dialog = await _open_dialog(client)
    await mark_execute_capable(session, "old-nas")
    await session.commit()

    _refusal(await _confirm(client, dialog))
    await _nothing_claimed(session, redis_client, enqueue)
    assert await _statuses(session, moves, aside, waits) == ["approved"] * 3


@pytest.mark.asyncio
async def test_a_revoked_agents_rows_stay_out_of_the_version(session: AsyncSession) -> None:
    """np6nr's own rule, unchanged by the join: a revoked agent's rows are only counted, so they are not in the version."""
    await _three_outcomes(session)
    await _agent(session, "gone", revoked=True)
    version = await current_selection_version(session)
    await _proposal(session, agent_id="gone", name="gone-row")
    assert await current_selection_version(session) == version
    assert (await session.execute(select(FileRecord.id).where(FileRecord.agent_id == "gone"))).first() is not None
