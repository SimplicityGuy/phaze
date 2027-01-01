"""The folder approval's manifest and its locked write (phaze-5wxqa), below the routes.

The second half runs two real sessions on separate connections: the approval holds the listed rows from its checks to
its commit, so a write to one of them waits, and a write committed before the approval reads is refused as a change.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
import uuid

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from phaze.models.dedup_resolution import DedupResolution
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services import folder_approval
from phaze.services.folder_approval import (
    EXPIRED,
    NOT_CHECKED,
    FolderApprovalRefused,
    FolderPreview,
    FolderRow,
    approve_folder,
    open_manifest,
    preview_folder,
    seal_manifest,
)
from phaze.services.review_changes import group_digest


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession


FOLDER = "Binding/Folder"


async def test_the_manifest_is_bound_to_its_purpose_session_time_and_folder(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await seed_pending_proposal(0.5, original_filename="one.mp3", proposed_path=FOLDER)
    preview = await preview_folder(session, FOLDER, "")
    sealed = seal_manifest(preview, login_session="session-a", now=1_000_000)
    digest = group_digest(FOLDER)
    assert open_manifest(sealed, folder_digest=digest, login_session="session-a", now=1_000_000 + 1799).folder == FOLDER
    refusals = [
        ({"login_session": "session-b", "now": 1_000_000}, NOT_CHECKED),  # another login session
        ({"login_session": None, "now": 1_000_000}, NOT_CHECKED),  # no session where there was one
        ({"login_session": "session-a", "now": 1_000_000 + 1801}, EXPIRED),
        ({"login_session": "session-a", "now": 1_000_000 - 5}, EXPIRED),  # issued in the future
    ]
    for kwargs, sentence in refusals:
        with pytest.raises(FolderApprovalRefused) as refused:
            open_manifest(sealed, folder_digest=digest, **kwargs)  # type: ignore[arg-type]
        assert refused.value.sentence == sentence
    # Another purpose signed with the same key is not a folder manifest.
    monkey = pytest.MonkeyPatch()
    monkey.setattr(folder_approval, "MANIFEST_PURPOSE", "phaze/other/v1")
    other = seal_manifest(preview, login_session="session-a", now=1_000_000)
    monkey.undo()
    with pytest.raises(FolderApprovalRefused):
        open_manifest(other, folder_digest=digest, login_session="session-a", now=1_000_000)


async def test_a_signed_list_holding_an_excluded_row_still_does_not_approve_it(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    """The write applies every exclusion again: a list that somehow carries a row the dialog left out approves it never."""
    ok = await seed_pending_proposal(0.5, original_filename="ok.mp3", proposed_path=FOLDER, proposed_filename="Ok.mp3")
    unscored = await seed_pending_proposal(None, original_filename="unscored.mp3", proposed_path=FOLDER, proposed_filename="Unscored.mp3")
    blocked = await seed_pending_proposal(0.5, original_filename="rule.ogg", proposed_path=FOLDER, proposed_filename="Rule.mp3")
    preview = await preview_folder(session, FOLDER, "")
    assert {row.proposal.id for row in preview.excluded} == {unscored.id, blocked.id}
    preview.listed = [*preview.listed, *(FolderRow(row.proposal, row.destination) for row in preview.excluded)]
    manifest = open_manifest(seal_manifest(preview, login_session=None), folder_digest=group_digest(FOLDER), login_session=None)
    result = await approve_folder(session, manifest)
    assert [token.proposal_id for token in result.approved] == [ok.id]
    assert sorted(result.changed) == ["rule.ogg", "unscored.mp3"]


async def test_more_than_the_cap_lists_the_first_and_never_approves_the_rest(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(folder_approval, "FOLDER_APPROVAL_CAP", 2)
    rows = [
        await seed_pending_proposal(0.5, original_filename=f"cap-{i}.mp3", proposed_path=FOLDER, proposed_filename=f"Cap {i}.mp3") for i in range(3)
    ]
    preview = await preview_folder(session, FOLDER, "")
    assert [row.proposal.id for row in preview.listed] == [rows[0].id, rows[1].id]
    assert preview.more == 1
    manifest = open_manifest(seal_manifest(preview, login_session=None), folder_digest=group_digest(FOLDER), login_session=None)
    result = await approve_folder(session, manifest)
    assert sorted(token.proposal_id for token in result.approved) == sorted([rows[0].id, rows[1].id])
    assert result.added == ["cap-2.mp3"]
    assert "Not approved, because they were not on the list you approved: cap-2.mp3." in folder_approval.folder_result_sentence(result, FOLDER)
    assert (await session.execute(select(RenameProposal.status).where(RenameProposal.id == rows[2].id))).scalar_one() == ProposalStatus.PENDING.value


def test_the_500_row_manifest_fits_its_wire_bound() -> None:
    """500 rows with the longest version a timestamp gives, and 500 shown as left out, stay under MANIFEST_MAX_LENGTH: never a 422."""
    from datetime import UTC, datetime

    from phaze.models.file import FileRecord as File

    rows = []
    for index in range(folder_approval.FOLDER_APPROVAL_CAP):
        proposal = RenameProposal(id=uuid.uuid4(), proposed_filename=f"n{index}.mp3", proposed_path=FOLDER, confidence=0.123456789)
        proposal.updated_at = datetime(2999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)
        proposal.file = File(original_filename="x" * 200, current_path="/" + "y" * 400)
        rows.append(FolderRow(proposal, "/" + "z" * 600))
    sealed = seal_manifest(FolderPreview(folder="f" * 300, search="q" * 200, listed=rows, excluded=rows), login_session="s")
    assert len(sealed) < folder_approval.MANIFEST_MAX_LENGTH


# Two sessions, real row locks (committed rows, separate connections)

_AGENT = "test-fileserver"


@pytest.fixture
async def committed(async_engine: AsyncEngine) -> AsyncGenerator[async_sessionmaker[AsyncSession]]:
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    made: list[uuid.UUID] = []
    try:
        yield factory
    finally:
        async with async_engine.begin() as cleanup:
            file_ids = select(FileRecord.id).where(FileRecord.original_path.like("/folder-binding/%"))
            await cleanup.execute(delete(DedupResolution).where(DedupResolution.file_id.in_(file_ids)))
            await cleanup.execute(delete(RenameProposal).where(RenameProposal.file_id.in_(file_ids)))
            await cleanup.execute(delete(FileRecord).where(FileRecord.original_path.like("/folder-binding/%")))
        del made


async def _seed(factory: async_sessionmaker[AsyncSession], count: int) -> list[uuid.UUID]:
    ids = []
    async with factory() as setup:
        for index in range(count):
            file = FileRecord(
                id=uuid.uuid4(),
                agent_id=_AGENT,
                sha256_hash=uuid.uuid4().hex * 2,
                original_path=f"/folder-binding/{uuid.uuid4().hex}/f{index}.mp3",
                original_filename=f"f{index}.mp3",
                current_path=f"/folder-binding/f{index}.mp3",
                file_type="mp3",
                file_size=1,
            )
            proposal = RenameProposal(
                id=uuid.uuid4(),
                file_id=file.id,
                proposed_filename=f"F{index}.mp3",
                proposed_path=FOLDER,
                confidence=0.4,
                status=ProposalStatus.PENDING.value,
            )
            setup.add_all([file, proposal])
            ids.append(proposal.id)
        await setup.commit()
    return ids


async def _manifest(factory: async_sessionmaker[AsyncSession]) -> folder_approval.Manifest:
    async with factory() as reader:
        preview = await preview_folder(reader, FOLDER, "")
    return open_manifest(seal_manifest(preview, login_session=None), folder_digest=group_digest(FOLDER), login_session=None)


async def _waits_on_a_lock(observer: AsyncSession, pid: int) -> None:
    async with asyncio.timeout(5):
        while not (
            await observer.execute(
                text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() AND pid = :pid AND wait_event_type = 'Lock')"),
                {"pid": pid},
            )
        ).scalar_one():
            await asyncio.sleep(0.01)


async def test_a_write_to_a_listed_row_waits_for_the_approval_and_then_finds_it_approved(
    committed: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A locks the rows, then checks; B's rename of one waits on A's lock, so what A checked is what A approved."""
    ids = await _seed(committed, 2)
    manifest = await _manifest(committed)
    checked = asyncio.Event()
    release = asyncio.Event()
    real = folder_approval.get_review_collision_ids

    async def hold_after_lock(session: AsyncSession) -> set[str]:
        found = await real(session)
        checked.set()
        await release.wait()
        return found

    monkeypatch.setattr(folder_approval, "get_review_collision_ids", hold_after_lock)
    async with committed() as approver, committed() as editor, committed() as observer:
        approval = asyncio.create_task(approve_folder(approver, manifest))
        edit: asyncio.Task[object] | None = None
        try:
            await asyncio.wait_for(checked.wait(), 5)
            editor_pid = (await editor.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            edit = asyncio.create_task(
                editor.execute(
                    update(RenameProposal)
                    .where(RenameProposal.id == ids[0], RenameProposal.status == ProposalStatus.PENDING.value)
                    .values(proposed_filename="Unseen.mp3")
                )
            )
            await _waits_on_a_lock(observer, editor_pid)
            assert not edit.done(), "the edit must wait on the approval's row lock"
            release.set()
            result = await asyncio.wait_for(approval, 5)
            assert sorted(token.proposal_id for token in result.approved) == sorted(ids)
            edited = await asyncio.wait_for(edit, 5)
            assert edited.rowcount == 0, "after the approval the row is no longer pending, so the edit matches nothing"  # type: ignore[attr-defined]
            await editor.commit()
        finally:
            release.set()
            for task in (approval, edit):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        observer.expire_all()
        rows = (await observer.execute(select(RenameProposal.status, RenameProposal.proposed_filename).where(RenameProposal.id.in_(ids)))).all()
    assert sorted(rows) == [(ProposalStatus.APPROVED.value, "F0.mp3"), (ProposalStatus.APPROVED.value, "F1.mp3")]


async def test_a_change_committed_by_another_session_before_the_lock_is_refused(committed: async_sessionmaker[AsyncSession]) -> None:
    ids = await _seed(committed, 2)
    manifest = await _manifest(committed)
    async with committed() as editor:
        await editor.execute(update(RenameProposal).where(RenameProposal.id == ids[1]).values(proposed_filename="Unseen.mp3"))
        await editor.commit()
    async with committed() as approver:
        result = await approve_folder(approver, manifest)
    assert [token.proposal_id for token in result.approved] == [ids[0]]
    assert result.changed == ["f1.mp3"]
    async with committed() as observer:
        status = (await observer.execute(select(RenameProposal.status).where(RenameProposal.id == ids[1]))).scalar_one()
    assert status == ProposalStatus.PENDING.value


def test_a_renewed_login_cookie_reads_as_open_the_folder_again_not_as_a_login_error() -> None:
    """A new session id (logged in again while the dialog was open) fails the MAC, and the sentence sends the operator back to the folder."""
    preview = FolderPreview(folder=FOLDER, search="")
    sealed = seal_manifest(preview, login_session="before", now=1_000_000)
    with pytest.raises(FolderApprovalRefused) as refused:
        open_manifest(sealed, folder_digest=group_digest(FOLDER), login_session="after-renewal", now=1_000_000)
    assert refused.value.status == 400
    assert refused.value.sentence.endswith("Open the folder again.")
    assert "log in" not in refused.value.sentence.lower()
    assert folder_approval.login_session_of({"phaze_logged_in": True}, {"phaze_session": "abc"}) == "abc"
    assert folder_approval.login_session_of({"phaze_login_off": True}, {"phaze_session": "abc"}) is None


@pytest.mark.parametrize(
    "payload",
    [
        {"p": "phaze/other/v1", "f": FOLDER, "q": "", "t": 1_000_000, "r": []},  # a correctly signed payload of another purpose
        {"p": folder_approval.MANIFEST_PURPOSE, "f": FOLDER, "q": "", "t": 1_000_000},  # no rows at all
        {"p": folder_approval.MANIFEST_PURPOSE, "f": FOLDER, "q": "", "t": 1_000_000, "r": [["not-hex", 1, "s"]]},
        [1, 2, 3],
    ],
)
def test_a_signed_payload_phaze_did_not_write_is_refused_like_a_forgery(payload: object) -> None:
    import json

    raw = json.dumps(payload).encode()
    value = f"{folder_approval._b64(raw)}.{folder_approval._b64(folder_approval._mac(raw, None))}"
    with pytest.raises(FolderApprovalRefused) as refused:
        open_manifest(value, folder_digest=group_digest(FOLDER), login_session=None, now=1_000_000)
    assert refused.value.sentence == NOT_CHECKED


async def test_a_listed_row_that_is_gone_is_counted_and_nothing_else_is_approved(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    gone = await seed_pending_proposal(0.5, original_filename="gone.mp3", proposed_path=FOLDER)
    manifest = open_manifest(
        seal_manifest(await preview_folder(session, FOLDER, ""), login_session=None), folder_digest=group_digest(FOLDER), login_session=None
    )
    await session.execute(delete(RenameProposal).where(RenameProposal.id == gone.id))
    await session.commit()
    result = await approve_folder(session, manifest)
    assert (result.approved, result.changed, result.gone, result.added) == ([], [], 1, [])
    assert folder_approval.folder_result_sentence(result, FOLDER) == f"Approved 0 files in {FOLDER}. 1 listed file is no longer waiting for review."


def _hold_after_lock(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Pause the FIRST approval right after it locked and read its rows; every later call goes straight through."""
    checked, release = asyncio.Event(), asyncio.Event()
    real = folder_approval.get_review_collision_ids

    async def hold(session: AsyncSession) -> set[str]:
        found = await real(session)
        if not checked.is_set():
            checked.set()
            await release.wait()
        return found

    monkeypatch.setattr(folder_approval, "get_review_collision_ids", hold)
    return checked, release


async def _cancel(*tasks: asyncio.Task[object] | None) -> None:
    for task in tasks:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_a_row_set_aside_between_the_lock_and_the_write_is_named_and_every_listed_row_is_accounted_for(
    committed: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Duplicates resolve writes dedup_resolution, which the row lock does not hold: the UPDATE skips the row, and the result says so."""
    ids = await _seed(committed, 3)
    manifest = await _manifest(committed)
    checked, release = _hold_after_lock(monkeypatch)
    async with committed() as approver, committed() as resolver:
        approval = asyncio.create_task(approve_folder(approver, manifest))
        try:
            await asyncio.wait_for(checked.wait(), 5)
            file_id = (await resolver.execute(select(RenameProposal.file_id).where(RenameProposal.id == ids[0]))).scalar_one()
            resolver.add(DedupResolution(file_id=file_id, canonical_file_id=None))
            await asyncio.wait_for(resolver.commit(), 5)  # another table: it does not wait for the approval
            release.set()
            result = await asyncio.wait_for(approval, 5)
        finally:
            release.set()
            await _cancel(approval)
    assert sorted(token.proposal_id for token in result.approved) == sorted(ids[1:])
    assert result.set_aside == ["f0.mp3"]
    assert result.changed == [] and result.collides == []
    assert result.accounted == result.listed == 3
    sentence = folder_approval.folder_result_sentence(result, FOLDER)
    assert "Not approved, because they were set aside on the Duplicates page since: f0.mp3." in sentence
    assert not result.complete
    async with committed() as observer:
        status = (await observer.execute(select(RenameProposal.status).where(RenameProposal.id == ids[0]))).scalar_one()
    assert status == ProposalStatus.PENDING.value


@pytest.mark.parametrize("status", [ProposalStatus.EXECUTING, ProposalStatus.EXECUTED])
async def test_a_listed_row_already_moving_or_moved_counts_as_already_approved_not_changed(
    committed: async_sessionmaker[AsyncSession], status: ProposalStatus
) -> None:
    """phaze-hkbaq: approved as listed, then picked up by Execute, is not "changed after you saw the list"."""
    ids = await _seed(committed, 2)
    manifest = await _manifest(committed)
    async with committed() as writer:
        await writer.execute(update(RenameProposal).where(RenameProposal.id == ids[0]).values(status=status.value))
        await writer.commit()
    async with committed() as session:
        result = await approve_folder(session, manifest)
    assert result.already == 1 and len(result.approved) == 1
    assert result.changed == [] and result.collides == [] and result.set_aside == []
    assert result.accounted == result.listed == 2
    sentence = folder_approval.folder_result_sentence(result, FOLDER)
    assert "changed after you saw the list" not in sentence
    assert "1 listed file was already approved." in sentence


async def test_the_left_out_count_names_a_row_with_no_confidence_score_among_its_reasons() -> None:
    result = folder_approval.FolderApprovalResult(approved=[], changed=[], gone=0, added=[], listed=1, added_left_out=2)
    sentence = folder_approval.folder_result_sentence(result, FOLDER)
    assert "no confidence score" in sentence


async def test_two_approvals_of_the_same_list_at_the_same_time_approve_each_row_once(
    committed: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both run at once: the second waits on the first's row locks, then finds every row approved (already), none changed."""
    ids = await _seed(committed, 3)
    manifest = await _manifest(committed)
    checked, release = _hold_after_lock(monkeypatch)
    async with committed() as first, committed() as second, committed() as observer:
        one = asyncio.create_task(approve_folder(first, manifest))
        two: asyncio.Task[folder_approval.FolderApprovalResult] | None = None
        try:
            await asyncio.wait_for(checked.wait(), 5)
            second_pid = (await second.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            two = asyncio.create_task(approve_folder(second, manifest))
            await _waits_on_a_lock(observer, second_pid)
            assert not two.done(), "the second approval waits on the first's row locks"
            release.set()
            results = [await asyncio.wait_for(one, 5), await asyncio.wait_for(two, 5)]
        finally:
            release.set()
            await _cancel(one, two)
    assert sorted(token.proposal_id for result in results for token in result.approved) == sorted(ids), "each row approved exactly once"
    assert [len(results[0].approved), results[1].already] == [3, 3]
    for result in results:
        assert result.accounted == result.listed == 3
        assert result.changed == result.collides == result.set_aside == []


async def test_a_deadlock_with_another_writer_approves_nothing_and_says_press_approve_again(committed: async_sessionmaker[AsyncSession]) -> None:
    """The 90% bulk approve and the batch undo update rows in no order, so Postgres can pick the folder approval to abort (40P01).

    The approval gets the shorter deadlock_timeout, so it is the side aborted, deterministically: a 409 sentence, never a 500, and no row written.
    """
    ids = await _seed(committed, 2)
    manifest = await _manifest(committed)
    order = sorted(ids)
    task: asyncio.Task[folder_approval.FolderApprovalResult] | None = None
    blocker_lock: asyncio.Task[object] | None = None
    async with committed() as approver, committed() as blocker, committed() as observer:
        try:
            # Postgres checks for a deadlock once, when a waiter's timeout runs out: long enough that the blocker's wait is queued by then.
            await approver.execute(text("SET deadlock_timeout = '1s'"))
            await blocker.execute(text("SET deadlock_timeout = '30s'"))
            # Like a bulk write that reached the second row first.
            await blocker.execute(update(RenameProposal).where(RenameProposal.id == order[1]).values(confidence=0.41))
            approver_pid = (await approver.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            task = asyncio.create_task(approve_folder(approver, manifest))
            await _waits_on_a_lock(observer, approver_pid)
            blocker_lock = asyncio.create_task(blocker.execute(update(RenameProposal).where(RenameProposal.id == order[0]).values(confidence=0.41)))
            with pytest.raises(FolderApprovalRefused) as refused:
                await asyncio.wait_for(task, 5)
            await asyncio.wait_for(blocker_lock, 5)
            await blocker.rollback()
        finally:
            await _cancel(task, blocker_lock)
        assert refused.value.status == 409
        assert refused.value.sentence == folder_approval.LOCK_CONFLICT
        assert "nothing was approved" in refused.value.sentence
        statuses = (await observer.execute(select(RenameProposal.status).where(RenameProposal.id.in_(ids)))).scalars().all()
    assert statuses == [ProposalStatus.PENDING.value] * 2


async def test_a_lock_error_that_is_not_a_conflict_is_not_dressed_up_as_one(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import DBAPIError

    await seed_pending_proposal(0.5, original_filename="one.mp3", proposed_path=FOLDER)
    manifest = open_manifest(
        seal_manifest(await preview_folder(session, FOLDER, ""), login_session=None), folder_digest=group_digest(FOLDER), login_session=None
    )

    class Orig(Exception):
        sqlstate = "23505"

    async def broken(session: AsyncSession) -> set[str]:
        raise DBAPIError("select", {}, Orig())

    monkeypatch.setattr(folder_approval, "get_review_collision_ids", broken)
    with pytest.raises(DBAPIError):
        await approve_folder(session, manifest)


async def test_rows_added_to_the_folder_that_are_themselves_left_out_are_counted_and_the_shown_ones_are_not(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    ok = await seed_pending_proposal(0.5, original_filename="ok.mp3", proposed_path=FOLDER, proposed_filename="Ok.mp3")
    await seed_pending_proposal(None, original_filename="shown.mp3", proposed_path=FOLDER, proposed_filename="Shown.mp3")
    preview = await preview_folder(session, FOLDER, "")
    assert [row.proposal.file.original_filename for row in preview.excluded] == ["shown.mp3"]
    manifest = open_manifest(seal_manifest(preview, login_session=None), folder_digest=group_digest(FOLDER), login_session=None)
    await seed_pending_proposal(0.5, original_filename="twin-a.mp3", proposed_path=FOLDER, proposed_filename="Twin.mp3")
    await seed_pending_proposal(0.5, original_filename="twin-b.mp3", proposed_path=FOLDER, proposed_filename="Twin.mp3")
    await session.commit()
    result = await approve_folder(session, manifest)
    assert [token.proposal_id for token in result.approved] == [ok.id]
    assert (result.added, result.added_left_out) == ([], 2), "the two added twins collide: counted; the row the dialog showed is not"
    assert folder_approval.folder_result_sentence(result, FOLDER) == (
        f"Approved 1 file in {FOLDER}. 2 files of this folder not on the list are left out (a colliding path, set aside, no confidence score, or a rule)"
        " and were not approved. Open the folder again to see them."
    )


async def test_the_dialog_shows_at_most_500_left_out_rows_and_counts_the_rest(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(folder_approval, "FOLDER_APPROVAL_CAP", 2)
    for index in range(3):
        await seed_pending_proposal(None, original_filename=f"unscored-{index}.mp3", proposed_path=FOLDER, proposed_filename=f"U{index}.mp3")
    preview = await preview_folder(session, FOLDER, "")
    assert (len(preview.excluded), preview.excluded_more) == (2, 1)
    manifest = open_manifest(seal_manifest(preview, login_session=None), folder_digest=group_digest(FOLDER), login_session=None)
    assert manifest.seen == {row.proposal.id for row in preview.excluded}
    result = await approve_folder(session, manifest)
    assert (result.approved, result.added_left_out) == ([], 1), "the one the dialog could not show is counted"
