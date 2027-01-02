"""phaze-qo9bp: an approval is refused when the file's content changed after the proposal was shown.

Operator decision 2027-01-01 (bead phaze-qo9bp, dispatcher relay): asked "Should phaze refuse an approval if the file's
content changed after the proposal was shown?", the operator answered "yes". It covers approval only (single, bulk and
folder). An in-place rescan rewrites ``files.sha256_hash`` and never touches the proposal, so neither the proposal's
``updated_at`` nor the review digest used to notice.

Each test names the acceptance criterion it holds. ``_rescan`` does what ``routers/agent_files`` does to an existing
row: new hash, new size, ``updated_at`` bumped, proposal untouched.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING
import uuid

from bs4 import BeautifulSoup
import pytest
import pytest_asyncio
from sqlalchemy import delete, inspect as sa_inspect, select, text, update

from phaze.config import get_settings
from phaze.database import get_session
from phaze.main import create_app
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.scan_batch import ScanBatch
from phaze.services import proposal_queries
from phaze.services.proposal_queries import ProposalReviewToken, bulk_approve_selected_with_tokens, proposal_review_digest
from phaze.services.review_changes import group_digest
from phaze.services.scan_deletion import RetentionBlockedError, delete_scan_cascade
from tests._approved_content import approved_content
from tests._same_origin import SAME_ORIGIN_HEADERS


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from httpx import ASGITransport, AsyncClient as HttpClient
from sqlalchemy.ext.asyncio import AsyncSession as _AsyncSession, async_sessionmaker


FOLDER = "Festival/2023 Tent Two"
VIEW = "status=needs_review&group=folder"
NEW_HASH = "f" * 64
CHANGED = "This file's content"


async def _rescan(session: AsyncSession, file_id: uuid.UUID, *, sha256_hash: str | None = None) -> None:
    values: dict[str, object] = {"updated_at": text("now()")}
    if sha256_hash is not None:
        values.update(sha256_hash=sha256_hash, file_size=2_000_000)
    await session.execute(update(FileRecord).where(FileRecord.id == file_id).values(**values))
    await session.commit()


async def _updated_at(session: AsyncSession, proposal_id: uuid.UUID) -> object:
    session.expire_all()
    return (await session.execute(select(RenameProposal.updated_at).where(RenameProposal.id == proposal_id))).scalar_one()


def _token(proposal: RenameProposal) -> ProposalReviewToken:
    return ProposalReviewToken(proposal.id, proposal.updated_at, proposal_review_digest(proposal))


async def _status(session: AsyncSession, proposal: RenameProposal | uuid.UUID) -> str:
    proposal_id = proposal if isinstance(proposal, uuid.UUID) else sa_inspect(proposal).identity[0]  # read before expiring
    session.expire_all()
    return str((await session.execute(select(RenameProposal.status).where(RenameProposal.id == proposal_id))).scalar_one())


def _single(proposal: RenameProposal, *, digest: str | None) -> dict[str, str]:
    data = {"expected_updated_at": proposal.updated_at.isoformat()}
    if digest is not None:
        data["content_digest"] = digest
    return data


# -- The gap itself: the tokens did not cover the hash -----------------------------------------------------------


async def test_the_review_digest_covers_the_files_hash_and_nothing_else_about_a_rescan(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.95)
    proposal_id = proposal.id
    version_before = proposal.updated_at
    shown = proposal_review_digest(proposal)
    await _rescan(session, proposal.file_id)  # same hash: updated_at only
    await session.refresh(proposal.file)
    assert proposal_review_digest(proposal) == shown, "a rescan that did not change the hash leaves the digest alone"
    await _rescan(session, proposal.file_id, sha256_hash=NEW_HASH)
    await session.refresh(proposal.file)
    assert proposal_review_digest(proposal) != shown, "a changed hash changes the digest"
    assert await _updated_at(session, proposal_id) == version_before, "the proposal row itself is never written by a rescan"


# -- Acceptance 2, single approval --------------------------------------------------------------------------------


async def test_single_approval_is_refused_after_a_content_change_and_the_row_stays_pending(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.95)
    shown = _single(proposal, digest=proposal_review_digest(proposal))
    await _rescan(session, proposal.file_id, sha256_hash=NEW_HASH)

    response = await client.patch(f"/proposals/{proposal.id}/approve", data=shown)

    assert response.status_code == 409
    assert CHANGED in response.json()["detail"]
    assert "Reload this row" in response.json()["detail"]
    assert await _status(session, proposal) == ProposalStatus.PENDING.value


async def test_a_second_deliberate_approval_of_the_refreshed_row_works(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.95)
    proposal_id = proposal.id
    stale = _single(proposal, digest=proposal_review_digest(proposal))
    await _rescan(session, proposal.file_id, sha256_hash=NEW_HASH)
    assert (await client.patch(f"/proposals/{proposal_id}/approve", data=stale)).status_code == 409

    # "Reload this row" is GET /proposals/{id}/state: it renders the row with the file as it is now, and the new digest.
    page = BeautifulSoup((await client.get(f"/proposals/{proposal_id}/state")).text, "html.parser")
    button = page.select_one('[data-review-action="approve"]')
    assert button is not None
    vals = json.loads(str(button["hx-vals"]))
    assert vals["content_digest"] != stale["content_digest"]
    session.expire_all()
    fresh = (await session.execute(select(RenameProposal).where(RenameProposal.id == proposal_id))).scalar_one()
    data = {"expected_updated_at": fresh.updated_at.isoformat(), "content_digest": vals["content_digest"]}
    assert (await client.patch(f"/proposals/{proposal_id}/approve", data=data)).status_code == 200
    assert await _status(session, proposal) == ProposalStatus.APPROVED.value


async def test_a_rescan_that_left_the_hash_alone_does_not_stop_the_approval(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.95)
    shown = _single(proposal, digest=proposal_review_digest(proposal))
    await _rescan(session, proposal.file_id)  # rescanned, same bytes

    assert (await client.patch(f"/proposals/{proposal.id}/approve", data=shown)).status_code == 200
    assert await _status(session, proposal) == ProposalStatus.APPROVED.value


async def test_a_new_approval_without_a_digest_is_refused_and_changes_nothing(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.95)
    for data in (_single(proposal, digest=None), _single(proposal, digest="")):
        response = await client.patch(f"/proposals/{proposal.id}/approve", data=data)
        assert response.status_code == 400
        assert "reviewed" in response.json()["detail"]
    assert await _status(session, proposal) == ProposalStatus.PENDING.value


# -- Acceptance 2, bulk approval ------------------------------------------------------------------------------------


async def test_bulk_approval_skips_the_changed_row_and_approves_the_rest(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    changed = await seed_pending_proposal(0.95, original_filename="changed.mp3")
    untouched = await seed_pending_proposal(0.95, original_filename="untouched.mp3")
    rescanned_same = await seed_pending_proposal(0.95, original_filename="same.mp3")
    tokens = [_token(changed), _token(untouched), _token(rescanned_same)]
    await _rescan(session, changed.file_id, sha256_hash=NEW_HASH)
    await _rescan(session, rescanned_same.file_id)

    applied = await bulk_approve_selected_with_tokens(session, tokens)

    assert {token.proposal_id for token in applied} == {untouched.id, rescanned_same.id}
    assert await _status(session, changed) == ProposalStatus.PENDING.value
    assert await _status(session, untouched) == ProposalStatus.APPROVED.value


# -- Acceptance 2, folder approval --------------------------------------------------------------------------------


def _folder_form(html: str) -> dict[str, str]:
    form = BeautifulSoup(html, "html.parser").select_one("form[data-folder-approve-form]")
    assert form is not None
    return {field["name"]: field["value"] for field in form.select("input[type=hidden]")}  # type: ignore[misc]


async def test_folder_approval_names_the_changed_file_and_approves_only_the_rest(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    changed = await seed_pending_proposal(0.5, original_filename="a-changed.mp3", proposed_path=FOLDER, proposed_filename="A.mp3")
    fine = await seed_pending_proposal(0.5, original_filename="b-fine.mp3", proposed_path=FOLDER, proposed_filename="B.mp3")
    dialog = await client.get(f"/proposals/folder/preview?{VIEW}&folder={group_digest(FOLDER)}", headers={"HX-Request": "true"})
    form = _folder_form(dialog.text)
    await _rescan(session, changed.file_id, sha256_hash=NEW_HASH)

    response = await client.patch(
        f"/proposals/folder/approve?{VIEW}", data=form, headers={"HX-Request": "true", "HX-Target": "changes-workspace-list"}
    )

    assert response.status_code == 200, response.text
    assert "a-changed.mp3" in response.text, "the changed file is named, as the existing changed-row result names it"
    assert await _status(session, changed) == ProposalStatus.PENDING.value
    assert await _status(session, fine) == ProposalStatus.APPROVED.value


# -- Atomicity: a rescan that commits while the approval waits on the proposal row ---------------------------------


@pytest_asyncio.fixture
async def committed(async_engine: AsyncEngine) -> AsyncIterator[tuple[HttpClient, async_sessionmaker[_AsyncSession], list[RenameProposal]]]:
    """Committed synthetic rows and a client whose route sessions are their own connections (real lock waits)."""
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    proposals: list[RenameProposal] = []
    async with factory() as seed:
        for index in range(2):
            file = FileRecord(
                id=uuid.uuid4(),
                agent_id="test-fileserver",
                sha256_hash=uuid.uuid4().hex * 2,
                original_path=f"/synthetic/{uuid.uuid4().hex}/{index}.mp3",
                original_filename=f"{index}.mp3",
                current_path=f"/synthetic/{index}.mp3",
                file_type="music",
                file_size=1000,
            )
            seed.add(file)
            await seed.flush()
            proposal = RenameProposal(
                id=uuid.uuid4(),
                file_id=file.id,
                proposed_filename=f"{index}.mp3",
                proposed_path=FOLDER,
                confidence=0.95,
                status=ProposalStatus.PENDING.value,
            )
            seed.add(proposal)
            await seed.flush()
            proposal.file = file
            proposals.append(proposal)
        await seed.commit()
        for proposal in proposals:
            file = proposal.file
            await seed.refresh(proposal)
            proposal.file = file

    async def route_session() -> AsyncIterator[_AsyncSession]:
        async with factory() as session:
            yield session

    get_settings.cache_clear()
    app = create_app()
    app.dependency_overrides[get_session] = route_session
    try:
        async with HttpClient(transport=ASGITransport(app=app), base_url="http://test", headers=SAME_ORIGIN_HEADERS) as client:
            yield client, factory, proposals
    finally:
        async with factory() as cleanup:
            await cleanup.execute(delete(RenameProposal).where(RenameProposal.id.in_([p.id for p in proposals])))
            await cleanup.execute(delete(FileRecord).where(FileRecord.id.in_([p.file_id for p in proposals])))
            await cleanup.commit()


async def _hold_proposals(factory: async_sessionmaker[_AsyncSession], proposals: list[RenameProposal]) -> _AsyncSession:
    holder = factory()
    await holder.execute(select(RenameProposal.id).where(RenameProposal.id.in_([p.id for p in proposals])).with_for_update())
    return holder


async def _wait_for_a_blocked_backend(factory: async_sessionmaker[_AsyncSession]) -> None:
    async with factory() as observer:
        for _ in range(300):
            waiting = await observer.scalar(
                text("SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING (pid) WHERE NOT l.granted AND a.datname = current_database()")
            )
            if waiting:
                return
            await asyncio.sleep(0.05)
    pytest.fail("the approval never waited on the held proposal row")


async def test_the_isolation_level_is_read_committed(async_engine: AsyncEngine) -> None:
    async with async_engine.connect() as conn:
        assert (await conn.execute(text("SHOW transaction_isolation"))).scalar_one() == "read committed"


async def test_single_approval_that_waited_on_the_row_refuses_a_rescan_that_committed_meanwhile(
    committed: tuple[HttpClient, async_sessionmaker[_AsyncSession], list[RenameProposal]],
) -> None:
    client, factory, proposals = committed
    proposal = proposals[0]
    shown = _single(proposal, digest=proposal_review_digest(proposal))
    holder = await _hold_proposals(factory, [proposal])
    try:
        approval = asyncio.create_task(client.patch(f"/proposals/{proposal.id}/approve", data=shown))
        await _wait_for_a_blocked_backend(factory)
        async with factory() as rescan:
            await _rescan(rescan, proposal.file_id, sha256_hash=NEW_HASH)
    finally:
        await holder.rollback()
        await holder.close()
    response = await approval

    assert response.status_code == 409, response.text
    assert CHANGED in response.json()["detail"]
    async with factory() as check:
        assert await _status(check, proposal) == ProposalStatus.PENDING.value


async def test_bulk_approval_that_waited_on_the_row_skips_a_rescan_that_committed_meanwhile(
    committed: tuple[HttpClient, async_sessionmaker[_AsyncSession], list[RenameProposal]],
) -> None:
    _client, factory, proposals = committed
    changed, fine = proposals
    tokens = [_token(changed), _token(fine)]
    holder = await _hold_proposals(factory, [changed])
    try:
        async with factory() as approving:
            task = asyncio.create_task(bulk_approve_selected_with_tokens(approving, tokens))
            await _wait_for_a_blocked_backend(factory)
            async with factory() as rescan:
                await _rescan(rescan, changed.file_id, sha256_hash=NEW_HASH)
            await holder.rollback()
            applied = await task
    finally:
        await holder.close()

    assert {token.proposal_id for token in applied} == {fine.id}
    async with factory() as check:
        assert await _status(check, changed) == ProposalStatus.PENDING.value


async def test_folder_approval_that_waited_on_the_row_skips_a_rescan_that_committed_meanwhile(
    committed: tuple[HttpClient, async_sessionmaker[_AsyncSession], list[RenameProposal]],
) -> None:
    client, factory, proposals = committed
    changed, fine = proposals
    headers = {"HX-Request": "true", "HX-Target": "changes-workspace-list"}
    dialog = await client.get(f"/proposals/folder/preview?{VIEW}&folder={group_digest(FOLDER)}", headers={"HX-Request": "true"})
    form = _folder_form(dialog.text)
    holder = await _hold_proposals(factory, [changed])
    try:
        approval = asyncio.create_task(client.patch(f"/proposals/folder/approve?{VIEW}", data=form, headers=headers))
        await _wait_for_a_blocked_backend(factory)
        async with factory() as rescan:
            await _rescan(rescan, changed.file_id, sha256_hash=NEW_HASH)
    finally:
        await holder.rollback()
        await holder.close()
    response = await approval

    assert response.status_code == 200, response.text
    async with factory() as check:
        assert await _status(check, changed) == ProposalStatus.PENDING.value
        assert await _status(check, fine) == ProposalStatus.APPROVED.value


async def test_approval_and_a_scan_deletion_cascade_at_the_same_time_never_deadlock(
    committed: tuple[HttpClient, async_sessionmaker[_AsyncSession], list[RenameProposal]],
) -> None:
    """The cascade locks files and then deletes proposals; the approval locks the proposal and only READS the file. No cycle."""
    _client, factory, proposals = committed
    proposal = proposals[0]
    async with factory() as setup:
        batch = ScanBatch(id=uuid.uuid4(), agent_id="test-fileserver", scan_path="/synthetic", status="completed")
        setup.add(batch)
        await setup.flush()
        await setup.execute(update(FileRecord).where(FileRecord.id == proposal.file_id).values(batch_id=batch.id))
        await setup.commit()
    token = _token(proposal)

    async def cascade() -> str:
        async with factory() as session:
            try:
                await delete_scan_cascade(session, batch.id)
                await session.commit()
            except RetentionBlockedError:
                await session.rollback()
                return "blocked"
            return "deleted"

    async def approve() -> int:
        async with factory() as session:
            return len(await bulk_approve_selected_with_tokens(session, [token]))

    try:
        outcome = await asyncio.wait_for(asyncio.gather(cascade(), approve()), timeout=20)
    finally:
        async with factory() as cleanup:
            await cleanup.execute(update(FileRecord).where(FileRecord.id == proposal.file_id).values(batch_id=None))
            await cleanup.execute(delete(ScanBatch).where(ScanBatch.id == batch.id))
            await cleanup.commit()
    assert tuple(outcome) in (("blocked", 1), ("deleted", 0))


# -- Review points: the rendered token, the repeat of an approval, the bulk message, the lock scope ------------------


def _rendered_form(html: str, proposal_id: uuid.UUID) -> dict[str, str]:
    """The form the row's own markup sends: the row's version (row hx-vals) and the APPROVE button's digest (button hx-vals)."""
    row = BeautifulSoup(html, "html.parser").select_one(f"#rename-row-{proposal_id}")
    assert row is not None
    button = row.select_one('[data-review-action="approve"]')
    assert button is not None
    return {**json.loads(str(row["hx-vals"])), **json.loads(str(button["hx-vals"]))}


async def test_an_approval_built_only_from_the_rendered_row_is_accepted_and_the_same_form_is_refused_after_a_rescan(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    """Pins that the button really carries a digest (the test helper reads the database and would hide a button without one)."""
    kept = await seed_pending_proposal(0.95, original_filename="kept.mp3")
    changed = await seed_pending_proposal(0.95, original_filename="changed.mp3")
    kept_id, changed_id, changed_file = kept.id, changed.id, changed.file_id
    page = (await client.get("/s/rename?status=all", headers={"HX-Request": "true"})).text
    kept_form, changed_form = _rendered_form(page, kept_id), _rendered_form(page, changed_id)
    assert kept_form["content_digest"] and kept_form["expected_updated_at"]

    await _rescan(session, changed_file, sha256_hash=NEW_HASH)

    assert (await client.patch(f"/proposals/{kept_id}/approve", data=kept_form)).status_code == 200
    refused = await client.patch(f"/proposals/{changed_id}/approve", data=changed_form)
    assert refused.status_code == 409
    assert CHANGED in refused.json()["detail"]


async def test_a_repeat_of_an_approval_after_a_rescan_says_it_is_already_approved_and_changes_nothing(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.95)
    proposal_id, file_id = proposal.id, proposal.file_id
    shown = await _rendered_form_of(client, proposal_id)
    assert (await client.patch(f"/proposals/{proposal_id}/approve", data=shown)).status_code == 200
    await _rescan(session, file_id, sha256_hash=NEW_HASH)

    repeat = await client.patch(f"/proposals/{proposal_id}/approve", data=shown)

    detail = repeat.json()["detail"]
    assert repeat.status_code == 409
    assert "already approved" in detail and "Nothing was changed" in detail and "content or name" in detail
    assert "not approved" not in detail.lower().replace("already approved", "")
    assert await _status(session, proposal_id) == ProposalStatus.APPROVED.value


async def _rendered_form_of(client: AsyncClient, proposal_id: uuid.UUID) -> dict[str, str]:
    return _rendered_form((await client.get("/s/rename?status=all", headers={"HX-Request": "true"})).text, proposal_id)


async def test_a_second_folder_press_after_a_rescan_says_the_file_is_already_approved_never_not_approved(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    changed = await seed_pending_proposal(0.5, original_filename="a-changed.mp3", proposed_path=FOLDER, proposed_filename="A.mp3")
    fine = await seed_pending_proposal(0.5, original_filename="b-fine.mp3", proposed_path=FOLDER, proposed_filename="B.mp3")
    changed_file, changed_id, fine_id = changed.file_id, changed.id, fine.id
    dialog = await client.get(f"/proposals/folder/preview?{VIEW}&folder={group_digest(FOLDER)}", headers={"HX-Request": "true"})
    form = _folder_form(dialog.text)
    headers = {"HX-Request": "true", "HX-Target": "changes-workspace-list"}
    assert (await client.patch(f"/proposals/folder/approve?{VIEW}", data=form, headers=headers)).status_code == 200
    await _rescan(session, changed_file, sha256_hash=NEW_HASH)

    again = await client.patch(f"/proposals/folder/approve?{VIEW}", data=form, headers=headers)

    assert again.status_code == 200, again.text
    text = BeautifulSoup(again.text, "html.parser").get_text(" ", strip=True)
    assert "Already approved, but the proposal or its file changed after you saw the list, and nothing was changed here." in text
    assert "Check it on the Approved tab (or Moving or moved): a-changed.mp3." in text
    assert "Not approved, because they changed" not in text
    assert "Open the folder again" not in text, "that dialog lists only pending and failed rows"
    assert await _status(session, changed_id) == ProposalStatus.APPROVED.value
    assert await _status(session, fine_id) == ProposalStatus.APPROVED.value


async def test_the_bulk_message_says_how_many_rows_were_skipped_because_the_content_changed(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    changed = await seed_pending_proposal(0.95, original_filename="changed.mp3")
    fine = await seed_pending_proposal(0.95, original_filename="fine.mp3")
    tokens = [_token_string(changed), _token_string(fine)]
    await _rescan(session, changed.file_id, sha256_hash=NEW_HASH)

    response = await client.patch("/proposals/bulk?status=needs_review", data={"action": "approve_eligible", "review_tokens": tokens})

    assert response.status_code == 200, response.text
    text = BeautifulSoup(response.text, "html.parser").get_text(" ", strip=True)
    assert "1 approved, 1 skipped." in text
    assert "1 approved, 1 skipped. In 1 of them the file's content or name changed after it was shown." in text


def _token_string(proposal: RenameProposal) -> str:
    return f"{proposal.id}|{proposal.updated_at.isoformat()}|{proposal_review_digest(proposal)}"


async def test_a_bulk_approval_never_waits_on_an_approved_row_an_execute_claim_holds_and_a_deadlock_answers_409(
    committed: tuple[HttpClient, async_sessionmaker[_AsyncSession], list[RenameProposal]], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, factory, proposals = committed
    pending_a, pending_b = proposals
    async with factory() as seed:  # a third row, APPROVED, that an Execute claim would hold
        claimed_file = FileRecord(
            id=uuid.uuid4(),
            agent_id="test-fileserver",
            sha256_hash=uuid.uuid4().hex * 2,
            original_path=f"/synthetic/{uuid.uuid4().hex}/claimed.mp3",
            original_filename="claimed.mp3",
            current_path="/synthetic/claimed.mp3",
            file_type="music",
            file_size=1000,
        )
        seed.add(claimed_file)
        await seed.flush()
        claimed = RenameProposal(
            id=uuid.uuid4(),
            file_id=claimed_file.id,
            proposed_filename="claimed.mp3",
            confidence=0.95,
            status=ProposalStatus.APPROVED.value,
            approved_sha256=approved_content(claimed_file.id, ProposalStatus.APPROVED.value),
        )
        seed.add(claimed)
        await seed.commit()
        await seed.refresh(claimed)
        claimed_id, claimed_updated = claimed.id, claimed.updated_at
    tokens = [
        ProposalReviewToken(claimed_id, claimed_updated, "0" * 64),  # the stale tab names the approved row first ...
        _token(pending_b),  # ... and the pending ones in reverse id order
        _token(pending_a),
    ]
    holder = factory()
    try:
        await holder.execute(select(RenameProposal.id).where(RenameProposal.id == claimed_id).with_for_update())  # the claim's lock
        async with factory() as approving:
            applied = await asyncio.wait_for(bulk_approve_selected_with_tokens(approving, tokens), timeout=20)
    finally:
        await holder.rollback()
        await holder.close()
        async with factory() as cleanup:
            await cleanup.execute(delete(RenameProposal).where(RenameProposal.id == claimed_id))
            await cleanup.execute(delete(FileRecord).where(FileRecord.id == claimed_file.id))
            await cleanup.commit()
    assert {token.proposal_id for token in applied} == {pending_a.id, pending_b.id}

    # A lock conflict Postgres breaks by aborting this side is the folder approval's answer: 409, nothing approved, press again.
    from sqlalchemy.exc import DBAPIError

    class _Deadlock(Exception):
        sqlstate = "40P01"

    async def _aborted(session: _AsyncSession, *_args: object, **_kwargs: object) -> list[ProposalReviewToken]:
        # The abort lands after the UPDATE already ran in this transaction: the route must roll ALL of it back.
        await session.execute(update(RenameProposal).where(RenameProposal.id.in_([pending_a.id, pending_b.id])).values(status="approved"))
        raise DBAPIError("UPDATE", {}, _Deadlock())

    monkeypatch.setattr("phaze.routers.proposals.bulk_approve_selected_with_tokens", _aborted)
    async with factory() as reset:  # the two were approved above by the claim-scope half of this test; put them back to pending
        await reset.execute(update(RenameProposal).where(RenameProposal.id.in_([pending_a.id, pending_b.id])).values(status="pending"))
        await reset.commit()
        pending_a.updated_at = (await reset.execute(select(RenameProposal.updated_at).where(RenameProposal.id == pending_a.id))).scalar_one()
    response = await client.patch(
        "/proposals/bulk?status=needs_review",
        data={"action": "approve_eligible", "review_tokens": [_token_string(pending_a)]},
    )
    assert response.status_code == 409
    assert "nothing was approved" in response.json()["detail"]
    async with factory() as check:  # nothing was approved: the whole transaction, including the UPDATE that ran, is rolled back
        assert await _status(check, pending_a.id) == ProposalStatus.PENDING.value
        assert await _status(check, pending_b.id) == ProposalStatus.PENDING.value


def test_the_bulk_message_reads_right_for_one_and_for_several() -> None:
    from phaze.routers.proposals import _bulk_toast

    assert _bulk_toast("approve", requested=2, applied=1, content_changed=1).startswith(
        "1 approved, 1 skipped. In 1 of them the file's content or name changed after it was shown."
    )
    assert _bulk_toast("approve", requested=10, applied=5, content_changed=3).startswith(
        "5 approved, 5 skipped. In 3 of them the file's content or name changed after they were shown."
    )
    assert "content or name" not in _bulk_toast("approve", requested=2, applied=1)


async def test_an_edit_that_starts_while_the_approval_holds_the_lock_waits_and_then_gets_the_refusal_for_a_row_no_longer_pending(
    committed: tuple[HttpClient, async_sessionmaker[_AsyncSession], list[RenameProposal]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The race test_search_sort can no longer open, with the lock ON: the edit waits (it does not hang) and is then refused, 409."""
    client, factory, proposals = committed
    target = proposals[0]
    tokens = [_token(target)]
    edit = {
        "proposed_filename": "Edited While Approving.mp3",
        "proposed_path": FOLDER,
        "expected_updated_at": target.updated_at.isoformat(),
    }
    holding, release = asyncio.Event(), asyncio.Event()
    real_collisions = proposal_queries.get_review_collision_ids

    async def hold_then_collisions(session: _AsyncSession) -> set[str]:
        holding.set()  # the lock is held: the approval has locked its rows and is about to read them
        await release.wait()
        return await real_collisions(session)

    monkeypatch.setattr(proposal_queries, "get_review_collision_ids", hold_then_collisions)

    async def approve() -> int:
        async with factory() as session:
            return len(await bulk_approve_selected_with_tokens(session, tokens))

    approving = asyncio.create_task(approve())
    editing = None
    try:
        await asyncio.wait_for(holding.wait(), timeout=20)
        editing = asyncio.create_task(client.patch(f"/proposals/{target.id}/edit", data=edit))
        await asyncio.wait_for(_wait_for_a_blocked_backend(factory), timeout=20)
        assert not editing.done(), "the edit must be waiting on the approval's lock"
        release.set()
        assert await asyncio.wait_for(approving, timeout=20) == 1
        response = await asyncio.wait_for(editing, timeout=20)
    finally:
        release.set()
        for task in (approving, editing):
            if task is not None and not task.done():
                task.cancel()
    assert response.status_code == 409, response.text
    assert "only PENDING rows are editable" in response.json()["detail"], "the edit route's answer for a row that is no longer pending"
    async with factory() as check:
        assert await _status(check, target.id) == ProposalStatus.APPROVED.value
        assert (await check.execute(select(RenameProposal.proposed_filename).where(RenameProposal.id == target.id))).scalar_one() == "0.mp3"


async def test_a_folder_row_edited_and_approved_in_another_tab_is_not_blamed_on_the_file(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    edited = await seed_pending_proposal(0.5, original_filename="a-edited.mp3", proposed_path=FOLDER, proposed_filename="A.mp3")
    await seed_pending_proposal(0.5, original_filename="b-other.mp3", proposed_path=FOLDER, proposed_filename="B.mp3")
    edited_id = edited.id
    dialog = await client.get(f"/proposals/folder/preview?{VIEW}&folder={group_digest(FOLDER)}", headers={"HX-Request": "true"})
    form = _folder_form(dialog.text)
    # Another tab edited this row's destination and approved it after this dialog was drawn (its file is untouched).
    await session.execute(
        update(RenameProposal)
        .where(RenameProposal.id == edited_id)
        .values(proposed_filename="Edited In Another Tab.mp3", status=ProposalStatus.APPROVED.value, updated_at=text("now() + interval '1 second'"))
    )
    await session.commit()

    response = await client.patch(
        f"/proposals/folder/approve?{VIEW}", data=form, headers={"HX-Request": "true", "HX-Target": "changes-workspace-list"}
    )

    said = BeautifulSoup(response.text, "html.parser").get_text(" ", strip=True)
    assert "Already approved, but the proposal or its file changed after you saw the list" in said
    assert "a-edited.mp3" in said
    assert "file's content" not in said
    assert "Open the folder again" not in said
    assert await _status(session, edited_id) == ProposalStatus.APPROVED.value


async def test_a_repeat_of_an_approval_without_a_digest_only_says_it_is_already_approved(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    proposal = await seed_pending_proposal(0.95)
    proposal_id = proposal.id
    shown = await _rendered_form_of(client, proposal_id)
    assert (await client.patch(f"/proposals/{proposal_id}/approve", data=shown)).status_code == 200

    repeat = await client.patch(f"/proposals/{proposal_id}/approve", data={"expected_updated_at": shown["expected_updated_at"]})

    assert repeat.status_code == 409
    assert repeat.json()["detail"] == "This proposal is already approved. Nothing was changed. Reload this row to see its current state."
    assert await _status(session, proposal_id) == ProposalStatus.APPROVED.value
