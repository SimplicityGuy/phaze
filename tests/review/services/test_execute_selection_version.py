"""phaze-np6nr: Execute claims the listed selection or nothing -- the selection version and the listed claim.

The Execute confirm dialog lists the approved selection as it was when the page rendered and posts that
selection's ``version``. ``claim_listed_selection`` reads the selection again ``FOR UPDATE``, compares the
version, claims with the unchanged ``claim_approved_proposals`` and checks the claim equals the selection,
all in one transaction.

The first half pins the version itself (what it covers, that it cannot be forged by a separator in a file
name, that every outcome a row can have carries a tag). The second half runs real concurrent sessions on
separate connections against committed rows, because a row lock cannot be observed inside the suite's
single shared test transaction.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, get_args
from unittest.mock import AsyncMock
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from phaze.database import get_session
from phaze.main import create_app
from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services import execution_dispatch
from phaze.services.execution_dispatch import (
    OUTCOME_FIELDS,
    DispatchSelection,
    RowOutcome,
    _DispatchRow,
    _RowOutcome,
    _selection_version,
    claim_listed_selection,
    get_approved_dispatch_selection,
)
from phaze.services.proposal_queries import bulk_approve_selected_with_tokens, bulk_undo_approved
from tests._approved_content import approved_content
from tests._execute_capability import execute_capable_status
from tests._queue_fakes import install_fake_queues
from tests._same_origin import SAME_ORIGIN_HEADERS
from tests.review.routers.test_execution_claim import redis_client  # noqa: F401  (fixture)
from tests.review.services.test_proposal_queries import _review_token_for


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession


_AGENT = "np6nr-agent"


async def _seed_agent(session: AsyncSession, agent_id: str = _AGENT, *, scan_roots: list[str] | None = None) -> None:
    # phaze-xxmru: the agent reports the pre-move claim check, so its approved rows are claimable.
    session.add(
        Agent(id=agent_id, name=agent_id, scan_roots=scan_roots if scan_roots is not None else ["/music"], last_status=execute_capable_status())
    )
    await session.flush()


async def _seed(
    session: AsyncSession,
    *,
    agent_id: str = _AGENT,
    status: ProposalStatus = ProposalStatus.APPROVED,
    proposed_filename: str | None = None,
    proposed_path: str | None = "Artist/Event",
) -> RenameProposal:
    name = uuid.uuid4().hex[:12]
    file_id = uuid.uuid4()
    session.add(
        FileRecord(
            id=file_id,
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/music/in/{name}.mp3",
            original_filename=f"{name}.mp3",
            current_path=f"/music/in/{name}.mp3",
            file_type="mp3",
            file_size=1_000,
            agent_id=agent_id,
        )
    )
    await session.flush()
    proposal = RenameProposal(
        id=uuid.uuid4(),
        file_id=file_id,
        proposed_filename=proposed_filename or f"Renamed {name}.mp3",
        proposed_path=proposed_path,
        confidence=0.95,
        status=status.value,
        approved_sha256=approved_content(file_id, status.value),
    )
    session.add(proposal)
    await session.flush()
    return proposal


async def _version(session: AsyncSession) -> str:
    return (await get_approved_dispatch_selection(session)).version


# What the version covers


def test_every_selection_field_but_the_version_is_an_outcome_with_a_tag() -> None:
    """A new DispatchSelection list (a new reason a row is left unclaimed) fails here until it names its tag."""
    assert set(DispatchSelection._fields) == {*OUTCOME_FIELDS, "version"}
    assert set(OUTCOME_FIELDS.values()) == set(get_args(RowOutcome))
    assert len(set(OUTCOME_FIELDS.values())) == len(OUTCOME_FIELDS), "two outcome fields may not share one tag"


async def test_every_approved_row_on_a_live_agent_is_in_exactly_one_outcome(session: AsyncSession) -> None:
    await _seed_agent(session)
    claimable = [await _seed(session) for _ in range(3)]
    broken = [await _seed(session, proposed_filename="no-extension") for _ in range(2)]
    await _seed(session, status=ProposalStatus.PENDING)

    selection = await get_approved_dispatch_selection(session)

    claimed = [item.proposal_id for items in selection.groups.values() for item in items]
    invalid = [item.proposal_id for item, _violations in selection.invalid]
    assert sorted(claimed) == sorted(p.id for p in claimable)
    assert sorted(invalid) == sorted(p.id for p in broken)
    assert not set(claimed) & set(invalid)


def _row(proposed_path: str | None, proposed_filename: str) -> tuple[_RowOutcome, _DispatchRow, datetime, list[str]]:
    row = _DispatchRow(uuid.UUID(int=1), proposed_path, proposed_filename, uuid.UUID(int=2), "agent", "/music/a.mp3", "f" * 64)
    return (_RowOutcome("claim", ()), row, datetime(2026, 12, 26, tzinfo=UTC), ["/music"])


def test_a_separator_inside_a_name_cannot_make_two_selections_equal() -> None:
    """``a|b`` + ``c`` and ``a`` + ``b|c`` join to the same string; the version must still tell them apart."""
    first, second = _row("a|b", "c.mp3"), _row("a", "b|c.mp3")
    assert "|".join([first[1].proposed_path or "", first[1].proposed_filename]) == "|".join(
        [second[1].proposed_path or "", second[1].proposed_filename]
    )
    assert _selection_version([first]) != _selection_version([second])
    # The same holds for the row separator: one row holding a newline is not two rows.
    joined = _row("x", 'y.mp3"]\n["claim')
    assert _selection_version([joined]) != _selection_version([_row("x", "y.mp3"), _row(None, "claim")])


async def test_the_version_moves_with_every_listed_value_and_only_with_them(session: AsyncSession) -> None:
    await _seed_agent(session)
    await _seed_agent(session, "np6nr-revoked")
    proposal = await _seed(session)
    broken = await _seed(session, proposed_filename="no-extension")
    file = await session.get(FileRecord, proposal.file_id)
    agent = await session.get(Agent, _AGENT)
    assert file is not None and agent is not None
    base = await _version(session)
    assert await _version(session) == base, "an unchanged selection keeps its version"

    seen = {base}

    async def changed(label: str) -> None:
        version = await _version(session)
        assert version not in seen, f"{label} did not change the version"
        seen.add(version)

    proposal.proposed_filename = "Edited.mp3"
    await session.flush()
    await changed("an edited filename")
    proposal.proposed_path = "Other/Folder"
    await session.flush()
    await changed("an edited folder")
    file.current_path = "/music/in/moved.mp3"
    await session.flush()
    await changed("a moved source")
    file.sha256_hash = "0" * 64
    await session.flush()
    await changed("a new file hash")
    # phaze-ys1oo: the row now goes back to review. A second new hash keeps its outcome and reason, so only the hash value moves.
    file.sha256_hash = "1" * 64
    await session.flush()
    await changed("another new hash of a row already going back")
    session.add(RenameProposal(id=uuid.uuid4(), file_id=file.id, proposed_filename="Waiting.mp3", confidence=0.9))
    await session.flush()
    await changed("a pending proposal that holds a row going back")
    # Approved again for its current content: the row moves, so the checks below run on a row that will move.
    proposal.approved_sha256 = "1" * 64
    await session.flush()
    await changed("a row approved again for its new content")
    agent.scan_roots = ["/archive"]
    await session.flush()
    await changed("a changed scan root")
    broken.proposed_filename = "still-broken"
    await session.flush()
    await changed("an edit to a row that will not move")
    broken.proposed_filename = "Fixed.mp3"
    await session.flush()
    await changed("a row that now moves")
    # Inside one transaction now() does not move, so the new row version is written explicitly.
    await session.execute(update(RenameProposal).where(RenameProposal.id == proposal.id).values(updated_at=datetime(2030, 1, 1, tzinfo=UTC)))
    await changed("a new row version (updated_at)")

    # Approved rows on a REVOKED agent never move and are only counted: by design, not in the version.
    revoked = await session.get(Agent, "np6nr-revoked")
    assert revoked is not None
    revoked.revoked_at = datetime.now(UTC)
    await session.flush()
    before = await _version(session)
    await _seed(session, agent_id="np6nr-revoked")
    assert await _version(session) == before
    # Revoking an agent whose rows were listed takes them out of the selection.
    agent.revoked_at = datetime.now(UTC)
    await session.flush()
    await changed("revoking the listed rows' agent")


async def test_a_listed_claim_without_a_version_reads_and_claims_nothing(session: AsyncSession) -> None:
    await _seed_agent(session)
    proposal = await _seed(session)
    for missing in (None, ""):
        assert await claim_listed_selection(session, uuid.uuid4(), missing) is None
    assert (await session.get(RenameProposal, proposal.id)).status == ProposalStatus.APPROVED.value  # type: ignore[union-attr]


async def test_a_listed_claim_with_the_current_version_claims_exactly_the_selection(session: AsyncSession) -> None:
    await _seed_agent(session)
    for _ in range(3):
        await _seed(session)
    await _seed(session, proposed_filename="no-extension")
    selection = await get_approved_dispatch_selection(session)

    batch_id = uuid.uuid4()
    claim = await claim_listed_selection(session, batch_id, selection.version)

    assert claim is not None
    assert claim.groups == selection.groups
    assert claim.sent_back == 0
    claimed = (await session.execute(select(RenameProposal.id).where(RenameProposal.exec_batch_id == batch_id))).scalars().all()
    assert sorted(claimed) == sorted(item.proposal_id for items in selection.groups.values() for item in items)


async def test_a_listed_claim_with_an_old_version_claims_nothing(session: AsyncSession) -> None:
    await _seed_agent(session)
    await _seed(session)
    old = await _version(session)
    await _seed(session)

    assert await claim_listed_selection(session, uuid.uuid4(), old) is None
    assert (await session.execute(select(RenameProposal.id).where(RenameProposal.status == ProposalStatus.EXECUTING.value))).first() is None


async def test_a_lock_conflict_answers_none_and_any_other_database_error_still_raises(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed_agent(session)
    await _seed(session)
    await session.commit()
    version = await _version(session)

    class _Orig(Exception):
        def __init__(self, sqlstate: str) -> None:
            super().__init__(sqlstate)
            self.sqlstate = sqlstate

    async def _raise(sqlstate: str) -> None:
        raise DBAPIError("UPDATE proposals", None, _Orig(sqlstate))

    for sqlstate in ("40P01", "40001"):
        monkeypatch.setattr(execution_dispatch, "claim_approved_proposals", lambda *_a, s=sqlstate: _raise(s))
        assert await claim_listed_selection(session, uuid.uuid4(), version) is None
        await session.rollback()
    monkeypatch.setattr(execution_dispatch, "claim_approved_proposals", lambda *_a: _raise("23505"))
    with pytest.raises(DBAPIError):
        await claim_listed_selection(session, uuid.uuid4(), version)


# Two sessions, real row locks (committed rows, separate connections)


@pytest.fixture
async def committed(async_engine: AsyncEngine) -> AsyncGenerator[async_sessionmaker[AsyncSession]]:
    """A session factory on fresh connections, and a clean-up of every committed row this test made."""
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        async with async_engine.begin() as cleanup:
            file_ids = select(FileRecord.id).where(FileRecord.agent_id == _AGENT)
            await cleanup.execute(delete(RenameProposal).where(RenameProposal.file_id.in_(file_ids)))
            await cleanup.execute(delete(FileRecord).where(FileRecord.agent_id == _AGENT))
            await cleanup.execute(delete(Agent).where(Agent.id == _AGENT))


async def _seed_committed(factory: async_sessionmaker[AsyncSession], approved: int, pending: int = 0) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    async with factory() as setup:
        await _seed_agent(setup)
        listed = [(await _seed(setup)).id for _ in range(approved)]
        waiting = [(await _seed(setup, status=ProposalStatus.PENDING)).id for _ in range(pending)]
        await setup.commit()
    return listed, waiting


async def _waits_on_a_lock(observer: AsyncSession, pid: int) -> None:
    async with asyncio.timeout(5):
        while not (
            await observer.execute(
                text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() AND pid = :pid AND wait_event_type = 'Lock')"),
                {"pid": pid},
            )
        ).scalar_one():
            await asyncio.sleep(0.01)


async def _statuses(observer: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[str, uuid.UUID | None]]:
    observer.expire_all()
    rows = (
        await observer.execute(select(RenameProposal.id, RenameProposal.status, RenameProposal.exec_batch_id).where(RenameProposal.id.in_(ids)))
    ).all()
    return {row.id: (row.status, row.exec_batch_id) for row in rows}


async def test_an_approval_committed_between_the_check_and_the_claim_refuses_the_whole_claim(
    committed: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Session B approves a row after A's locked check and before A's UPDATE: A claims nothing at all."""
    listed, (late,) = await _seed_committed(committed, approved=2, pending=1)
    async with committed() as reader:
        version = await _version(reader)

    real_claim = execution_dispatch.claim_approved_proposals

    async def approve_then_claim(session: AsyncSession, batch_id: uuid.UUID) -> object:
        async with committed() as other:
            token = await _review_token_for(other, (await other.get(RenameProposal, late)))  # type: ignore[arg-type]
            assert len(await bulk_approve_selected_with_tokens(other, [token])) == 1
        return await real_claim(session, batch_id)

    monkeypatch.setattr(execution_dispatch, "claim_approved_proposals", approve_then_claim)
    async with committed() as start:
        assert await claim_listed_selection(start, uuid.uuid4(), version) is None
        await start.rollback()

    async with committed() as observer:
        after = await _statuses(observer, [*listed, late])
    assert after == {**dict.fromkeys(listed, (ProposalStatus.APPROVED.value, None)), late: (ProposalStatus.APPROVED.value, None)}


async def test_an_undo_of_a_listed_row_waits_for_the_claim_and_then_finds_it_executing(committed: async_sessionmaker[AsyncSession]) -> None:
    """A holds the listed rows from its check until its commit; B's undo of one waits, then reverts nothing."""
    listed, _ = await _seed_committed(committed, approved=2)
    async with committed() as reader:
        version = await _version(reader)
        tokens = [await _review_token_for(reader, (await reader.get(RenameProposal, listed[0])))]  # type: ignore[arg-type]

    batch_id = uuid.uuid4()
    task = None
    async with committed() as start, committed() as undo, committed() as observer:
        try:
            assert await claim_listed_selection(start, batch_id, version) is not None
            undo_pid = (await undo.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            task = asyncio.create_task(bulk_undo_approved(undo, tokens))
            await _waits_on_a_lock(observer, undo_pid)
            assert not task.done(), "the undo must wait on the claimed row"
            await start.commit()
            assert await asyncio.wait_for(task, 5) == 0, "the undo found the row executing and reverted nothing"
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        after = await _statuses(observer, listed)
    assert after == dict.fromkeys(listed, (ProposalStatus.EXECUTING.value, batch_id))


async def test_an_undo_committed_before_the_locked_check_refuses_the_claim(committed: async_sessionmaker[AsyncSession]) -> None:
    listed, _ = await _seed_committed(committed, approved=2)
    async with committed() as reader:
        version = await _version(reader)
        token = await _review_token_for(reader, (await reader.get(RenameProposal, listed[0])))  # type: ignore[arg-type]
    async with committed() as undo:
        assert await bulk_undo_approved(undo, [token]) == 1
    async with committed() as start:
        assert await claim_listed_selection(start, uuid.uuid4(), version) is None
        await start.rollback()
    async with committed() as observer:
        assert (await _statuses(observer, listed))[listed[1]] == (ProposalStatus.APPROVED.value, None)


async def test_two_concurrent_starts_with_one_version_claim_once(committed: async_sessionmaker[AsyncSession]) -> None:
    """The second start waits on the first's row locks, then sees the rows executing and claims nothing."""
    listed, _ = await _seed_committed(committed, approved=3)
    async with committed() as reader:
        version = await _version(reader)

    first_batch, second_batch = uuid.uuid4(), uuid.uuid4()
    task = None
    async with committed() as first, committed() as second, committed() as observer:
        try:
            assert await claim_listed_selection(first, first_batch, version) is not None
            second_pid = (await second.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            task = asyncio.create_task(claim_listed_selection(second, second_batch, version))
            await _waits_on_a_lock(observer, second_pid)
            await first.commit()
            assert await asyncio.wait_for(task, 5) is None
            await second.rollback()
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        after = await _statuses(observer, listed)
    assert after == dict.fromkeys(listed, (ProposalStatus.EXECUTING.value, first_batch))


async def test_a_start_that_loses_a_deadlock_answers_none_and_claims_nothing(committed: async_sessionmaker[AsyncSession]) -> None:
    """A holds the first listed row and waits on the second, which B holds; B then asks for the first.

    Postgres aborts the side whose ``deadlock_timeout`` runs out first. The start gets the short one, so
    it is the side aborted, deterministically; it must answer like a refusal, never raise.
    """
    listed, _ = await _seed_committed(committed, approved=2)
    async with committed() as reader:
        selection = await get_approved_dispatch_selection(reader)
    order = [item.proposal_id for items in selection.groups.values() for item in items]
    assert sorted(order) == sorted(listed)

    task = None
    async with committed() as start, committed() as blocker, committed() as observer:
        try:
            await start.execute(text("SET deadlock_timeout = '100ms'"))
            await blocker.execute(text("SET deadlock_timeout = '10s'"))
            await blocker.execute(select(RenameProposal.id).where(RenameProposal.id == order[1]).with_for_update())
            start_pid = (await start.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            task = asyncio.create_task(claim_listed_selection(start, uuid.uuid4(), selection.version))
            await _waits_on_a_lock(observer, start_pid)
            blocker_lock = asyncio.create_task(blocker.execute(select(RenameProposal.id).where(RenameProposal.id == order[0]).with_for_update()))
            assert await asyncio.wait_for(task, 5) is None
            await start.rollback()
            await asyncio.wait_for(blocker_lock, 5)
            await blocker.rollback()
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert await _statuses(observer, listed) == dict.fromkeys(listed, (ProposalStatus.APPROVED.value, None))


# phaze-ys1oo: the send-back's races, each on real connections.


async def _file_of(session: AsyncSession, proposal_id: uuid.UUID) -> uuid.UUID:
    return (await session.execute(select(RenameProposal.file_id).where(RenameProposal.id == proposal_id))).scalar_one()


async def _rehash(factory: async_sessionmaker[AsyncSession], proposal_id: uuid.UUID, sha256: str) -> None:
    async with factory() as rescan:
        await rescan.execute(update(FileRecord).where(FileRecord.id == await _file_of(rescan, proposal_id)).values(sha256_hash=sha256))
        await rescan.commit()


async def test_a_rescan_committed_between_the_locked_read_and_the_claim_refuses_everything(
    committed: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Session B writes a new hash for a listed row's file after A's locked read (which locks proposals, not files) and before
    A's UPDATE. The UPDATE reads ``files`` in a new snapshot, leaves the row out, and A claims and sends back nothing."""
    (already, racing), _ = await _seed_committed(committed, approved=2)
    await _rehash(committed, already, "d" * 64)
    async with committed() as reader:
        selection = await get_approved_dispatch_selection(reader)
    assert [item.proposal_id for item, _reason in selection.back_to_review] == [already]
    assert [item.proposal_id for items in selection.groups.values() for item in items] == [racing]

    real_claim = execution_dispatch.claim_approved_proposals

    async def rescan_then_claim(session: AsyncSession, batch_id: uuid.UUID) -> object:
        await _rehash(committed, racing, "e" * 64)
        return await real_claim(session, batch_id)

    monkeypatch.setattr(execution_dispatch, "claim_approved_proposals", rescan_then_claim)
    async with committed() as start:
        assert await claim_listed_selection(start, uuid.uuid4(), selection.version) is None
        await start.rollback()

    async with committed() as observer:
        assert await _statuses(observer, [already, racing]) == dict.fromkeys([already, racing], (ProposalStatus.APPROVED.value, None))


async def test_a_pending_proposal_committed_during_the_send_back_refuses_the_click_and_changes_nothing(
    committed: async_sessionmaker[AsyncSession],
) -> None:
    """B inserts a pending proposal for the file of a row A sends back, and has not committed when A reads, so A lists the row as
    going back. A's send-back waits on B's entry in ``uq_proposals_file_id_pending``; B commits; A gets a REAL 23505 and the
    click is refused: nothing claimed, nothing sent back."""
    (changed, fine), _ = await _seed_committed(committed, approved=2)
    await _rehash(committed, changed, "d" * 64)
    task = None
    async with committed() as start, committed() as inserter, committed() as observer:
        try:
            sibling = RenameProposal(
                id=uuid.uuid4(), file_id=await _file_of(inserter, changed), proposed_filename="Other.mp3", proposed_path="Other", confidence=0.9
            )
            inserter.add(sibling)
            await inserter.flush()
            selection = await get_approved_dispatch_selection(observer)
            await observer.rollback()
            assert [item.proposal_id for item, _reason in selection.back_to_review] == [changed], "B's pending row is not visible yet"
            start_pid = (await start.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            task = asyncio.create_task(claim_listed_selection(start, uuid.uuid4(), selection.version))
            await _waits_on_a_lock(observer, start_pid)
            await inserter.commit()
            assert await asyncio.wait_for(task, 5) is None
            await start.rollback()
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert await _statuses(observer, [changed, fine]) == dict.fromkeys([changed, fine], (ProposalStatus.APPROVED.value, None))
        assert (await observer.get(RenameProposal, sibling.id)) is not None, "B's proposal stands"


async def test_a_pending_proposal_committed_before_the_send_back_reads_leaves_the_row_and_refuses_the_click(
    committed: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B commits a pending proposal for a listed row's file after A's locked read and before A's send-back. The send-back's guard
    sees it (a new snapshot) and leaves the row approved, so fewer rows go back than the dialog listed, and A claims nothing."""
    (changed, fine), _ = await _seed_committed(committed, approved=2)
    await _rehash(committed, changed, "d" * 64)
    async with committed() as reader:
        selection = await get_approved_dispatch_selection(reader)
    assert [item.proposal_id for item, _reason in selection.back_to_review] == [changed]

    real_claim = execution_dispatch.claim_approved_proposals

    async def propose_then_claim(session: AsyncSession, batch_id: uuid.UUID) -> object:
        async with committed() as other:
            other.add(RenameProposal(id=uuid.uuid4(), file_id=await _file_of(other, changed), proposed_filename="Other.mp3", confidence=0.9))
            await other.commit()
        return await real_claim(session, batch_id)

    monkeypatch.setattr(execution_dispatch, "claim_approved_proposals", propose_then_claim)
    async with committed() as start:
        assert await claim_listed_selection(start, uuid.uuid4(), selection.version) is None
        await start.rollback()

    async with committed() as observer:
        assert await _statuses(observer, [changed, fine]) == dict.fromkeys([changed, fine], (ProposalStatus.APPROVED.value, None))


async def test_a_partial_send_back_through_the_route_is_rolled_back_whole(
    committed: async_sessionmaker[AsyncSession],
    redis_client: redis_async.Redis,  # noqa: F811  (the imported fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two rows are listed to go back. After A's locked read, B commits a pending proposal for the second one's file, so the
    send-back returns one of two. The route refuses the click and rolls back: the first row is not left pending, nothing is
    claimed, both keep their approved hash and have no reason. One row would move, so a kept claim would read "started"."""
    (first, second, moving), _ = await _seed_committed(committed, approved=3)
    async with committed() as reader:
        approved = dict((await reader.execute(select(RenameProposal.id, RenameProposal.approved_sha256))).tuples().all())
    await _rehash(committed, first, "d" * 64)
    await _rehash(committed, second, "e" * 64)
    async with committed() as reader:
        selection = await get_approved_dispatch_selection(reader)
    assert sorted(item.proposal_id for item, _reason in selection.back_to_review) == sorted([first, second])

    real_claim = execution_dispatch.claim_approved_proposals

    async def propose_then_claim(session: AsyncSession, batch_id: uuid.UUID) -> object:
        async with committed() as other:
            other.add(RenameProposal(id=uuid.uuid4(), file_id=await _file_of(other, second), proposed_filename="Other.mp3", confidence=0.9))
            await other.commit()
        return await real_claim(session, batch_id)

    monkeypatch.setattr(execution_dispatch, "claim_approved_proposals", propose_then_claim)
    app = create_app()
    async with committed() as request_session:
        app.dependency_overrides[get_session] = lambda: request_session
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=SAME_ORIGIN_HEADERS) as client:
            install_fake_queues(client)
            enqueue = AsyncMock(return_value=None)
            app.state.task_router = SimpleNamespace(enqueue_for_agent=enqueue)
            app.state.redis = redis_client
            response = await client.post(
                "/execution/start", data={"selection_version": selection.version, "listed_total": "1"}, headers={"HX-Request": "true"}
            )

    assert response.status_code == 200, response.text
    assert json.loads(response.headers["HX-Location"])["values"]["execute_refused"] == "changed"
    assert enqueue.await_count == 0
    async with committed() as observer:
        rows = (
            await observer.execute(
                select(
                    RenameProposal.id,
                    RenameProposal.status,
                    RenameProposal.approved_sha256,
                    RenameProposal.sent_back_reason,
                    RenameProposal.exec_batch_id,
                ).where(RenameProposal.id.in_([first, second, moving]))
            )
        ).all()
    assert {row.id: (row.status, row.approved_sha256, row.sent_back_reason, row.exec_batch_id) for row in rows} == {
        proposal_id: (ProposalStatus.APPROVED.value, approved[proposal_id], None, None) for proposal_id in (first, second, moving)
    }
