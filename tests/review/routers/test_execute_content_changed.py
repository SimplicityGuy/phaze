# ruff: noqa: F811
"""phaze-ys1oo: Execute does not move a file whose content changed after it was approved; it sends it back to review.

Operator decision, 2027-01-01 (dispatch session, chat). Question as put: "should Execute also refuse a file whose content
changed after you approved it, and send it back to review? I recommend yes, as a separate bead. It doesn't affect this
deploy." Answer as given, verbatim: "yes". Durable record: the description of bead phaze-ys1oo.

Operator decisions, 2027-01-01 (AskUserQuestion, dispatch session; durable record: the comments of phaze-ys1oo; only the
selected option labels are the operator's words):

* "phaze's own tag writes also change a file's content. If a file has an approved move and phaze then writes its tags, what
  should Execute do? ..." -- "Back to review (Recommended)".
* Rows approved before the upgrade -- "Keep the approvals (Recommended)" (migration 108; its own test module).

Dispatcher's decision, not the operator's: the send-back happens at the Execute click, inside the claim transaction, and the
confirm dialog names the files first. The implementer's and dispatcher's rule, not the operator's: an approved row with no
stored hash (written by an old controller during the upgrade) goes back to review too, with a reason that does not say its
content changed.

Each test names the acceptance criterion it holds. A rescan here is a real ``POST /api/internal/agent/files`` from the file's
own agent, the route that rewrites ``files.sha256_hash`` in place and never writes the proposal.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import TYPE_CHECKING, Any
import uuid

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError

from phaze.enums.tag_write import TagWriteStatus
from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.scan_batch import ScanBatch, ScanStatus
from phaze.models.tag_write_log import TagWriteLog
from phaze.routers import proposals as proposals_router
from phaze.services import execution_dispatch
from phaze.services.execution_cancel import release_unstarted_proposals
from phaze.services.execution_dispatch import (
    ListedClaim,
    claim_listed_selection,
    count_ready,
    get_approved_dispatch_selection,
    read_ready_candidates,
    release_unsent_proposals,
)
from phaze.services.execution_preflight import (
    BACK_TO_REVIEW_REASONS,
    HELD_BLOCKED_REASON,
    HELD_REASONS,
    get_agents_holding_unsendable_work,
    get_execution_preflight,
)
from phaze.services.proposal_queries import (
    ProposalReviewToken,
    bulk_approve_selected_with_tokens,
    bulk_undo_approved,
    proposal_review_digest,
    update_proposal_status,
)
from phaze.services.proposal_review_again import review_again
from phaze.services.review_changes import SENT_BACK_NOTES, group_digest
from tests._execute_capability import execute_capable_status
from tests.review.routers.test_execute_listed_claim import _confirm, _nothing_claimed, _open_dialog, _refusal
from tests.review.routers.test_execution_claim import app_client, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    from unittest.mock import AsyncMock

    from httpx import AsyncClient, Response
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession


_HTMX = {"HX-Request": "true"}
_AGENT = "agent-a"
_FOLDER = "performances/Example"
_NEW_HASH = "f" * 64


class _Seeded:
    """A file and its proposal, by id (ORM rows expire under the route's commits)."""

    def __init__(self, proposal_id: uuid.UUID, file_id: uuid.UUID, path: str, sha256: str) -> None:
        self.id = proposal_id
        self.file_id = file_id
        self.path = path
        self.sha256 = sha256


async def _agent(session: AsyncSession) -> str:
    """The file server, execute-capable, with a token for its own posts and the LIVE batch the upsert needs."""
    token = "phaze_agent_" + secrets.token_urlsafe(32)
    session.add(
        Agent(
            id=_AGENT, name=_AGENT, scan_roots=["/music"], token_hash=hashlib.sha256(token.encode()).hexdigest(), last_status=execute_capable_status()
        )
    )
    await session.flush()
    session.add(ScanBatch(agent_id=_AGENT, scan_path="<watcher>", status=ScanStatus.LIVE.value, total_files=0, processed_files=0))
    await session.commit()
    return token


async def _pending(session: AsyncSession, name: str, *, status: ProposalStatus = ProposalStatus.PENDING) -> _Seeded:
    path = f"/music/in/{name}.mp3"
    sha256 = hashlib.sha256(name.encode()).hexdigest()
    file = FileRecord(
        id=uuid.uuid4(),
        sha256_hash=sha256,
        original_path=path,
        original_filename=f"{name}.mp3",
        current_path=path,
        file_type="mp3",
        file_size=1_000,
        agent_id=_AGENT,
    )
    session.add(file)
    await session.flush()
    proposal = RenameProposal(
        id=uuid.uuid4(),
        file_id=file.id,
        proposed_filename=f"Renamed {name}.mp3",
        proposed_path=_FOLDER,
        confidence=0.95,
        status=status.value,
    )
    session.add(proposal)
    await session.commit()
    return _Seeded(proposal.id, file.id, path, sha256)


async def _loaded(session: AsyncSession, seeded: _Seeded) -> RenameProposal:
    session.expire_all()
    proposal = (await session.execute(select(RenameProposal).where(RenameProposal.id == seeded.id))).scalar_one()
    proposal.file = (await session.execute(select(FileRecord).where(FileRecord.id == seeded.file_id))).scalar_one()
    return proposal


async def _approve(client: AsyncClient, session: AsyncSession, seeded: _Seeded) -> None:
    """Approve the row as its rendered button does: its version and its review digest."""
    proposal = await _loaded(session, seeded)
    data = {"expected_updated_at": proposal.updated_at.isoformat(), "content_digest": proposal_review_digest(proposal)}
    response = await client.patch(f"/proposals/{seeded.id}/approve", data=data)
    assert response.status_code == 200, response.text


async def _rescan(client: AsyncClient, token: str, seeded: _Seeded, *, sha256: str) -> None:
    """The file's agent posts it again at the same path: the in-place rescan."""
    record = {
        "sha256_hash": sha256,
        "original_path": seeded.path,
        "original_filename": seeded.path.rsplit("/", 1)[1],
        "current_path": seeded.path,
        "file_type": "mp3",
        "file_size": 2_000,
    }
    response = await client.post("/api/internal/agent/files", json={"files": [record]}, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    assert response.json()["inserted"] == 0, "a rescan updates the known row"


async def _row(session: AsyncSession, seeded: _Seeded) -> RenameProposal:
    session.expire_all()
    return (await session.execute(select(RenameProposal).where(RenameProposal.id == seeded.id))).scalar_one()


def _sent(enqueue: AsyncMock) -> list[uuid.UUID]:
    return [item.proposal_id for call in enqueue.await_args_list for item in call.kwargs["payload"].proposals]


def _text(html: str, selector: str = "#apply-confirm") -> str:
    node = BeautifulSoup(html, "html.parser").select_one(selector)
    assert node is not None, f"{selector} is not rendered"
    return " ".join(node.get_text(" ").split())


async def _location_page(client: AsyncClient, response: Response) -> str:
    assert response.status_code == 200, response.text
    location = json.loads(response.headers["HX-Location"])
    assert (location["path"], location["target"], location["push"]) == ("/s/apply", "#stage-workspace", "false")
    page = await client.get("/s/apply", params=location["values"], headers=_HTMX)
    return " ".join(BeautifulSoup(page.text, "html.parser").get_text(" ").split())


async def _note(client: AsyncClient, seeded: _Seeded) -> str | None:
    state = BeautifulSoup((await client.get(f"/proposals/{seeded.id}/state")).text, "html.parser")
    note = state.select_one("[data-row-sent-back]")
    return None if note is None else note.get_text(strip=True)


# -- Acceptance 6: every path that sets approved stores the approved content ------------------------------------------


@pytest.mark.asyncio
async def test_a_single_approval_stores_the_hash_it_was_checked_against(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    client, _ = app_client
    await _agent(session)
    seeded = await _pending(session, "single")
    assert (await _row(session, seeded)).approved_sha256 is None, "a pending row carries no approved content"

    await _approve(client, session, seeded)

    row = await _row(session, seeded)
    assert (row.status, row.approved_sha256) == (ProposalStatus.APPROVED.value, seeded.sha256)


@pytest.mark.asyncio
async def test_a_bulk_approval_stores_each_rows_own_hash(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    await _agent(session)
    first, second = await _pending(session, "bulk-1"), await _pending(session, "bulk-2")
    tokens = []
    for seeded in (first, second):
        proposal = await _loaded(session, seeded)
        tokens.append(ProposalReviewToken(proposal.id, proposal.updated_at, proposal_review_digest(proposal)))

    assert len(await bulk_approve_selected_with_tokens(session, tokens)) == 2

    assert [(await _row(session, seeded)).approved_sha256 for seeded in (first, second)] == [first.sha256, second.sha256]


@pytest.mark.asyncio
async def test_a_folder_approval_stores_each_rows_own_hash(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    client, _ = app_client
    await _agent(session)
    first, second = await _pending(session, "folder-1"), await _pending(session, "folder-2")
    view = "status=needs_review&group=folder"
    dialog = await client.get(f"/proposals/folder/preview?{view}&folder={group_digest(_FOLDER)}", headers=_HTMX)
    form = BeautifulSoup(dialog.text, "html.parser").select_one("form[data-folder-approve-form]")
    assert form is not None
    data = {field["name"]: field["value"] for field in form.select("input[type=hidden]")}

    response = await client.patch(f"/proposals/folder/approve?{view}", data=data, headers={**_HTMX, "HX-Target": "changes-workspace-list"})

    assert response.status_code == 200, response.text
    assert [(await _row(session, seeded)).approved_sha256 for seeded in (first, second)] == [first.sha256, second.sha256]


@pytest.mark.asyncio
async def test_a_single_approval_of_a_row_deleted_before_its_locked_read_answers_not_found_and_approves_nothing(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route reads the destination unlocked, then locks and checks the content. A row deleted in between (a scan deletion)
    has no hash to store, so the approval answers 404 and writes nothing."""
    client, _enqueue = app_client
    await _agent(session)
    seeded = await _pending(session, "deleted-between")
    proposal = await _loaded(session, seeded)
    data = {"expected_updated_at": proposal.updated_at.isoformat(), "content_digest": proposal_review_digest(proposal)}
    real_stored = proposals_router._stored_destination

    async def read_then_delete(route_session: AsyncSession, proposal_id: uuid.UUID) -> object:
        stored = await real_stored(route_session, proposal_id)
        await route_session.execute(delete(RenameProposal).where(RenameProposal.id == proposal_id))
        return stored

    monkeypatch.setattr(proposals_router, "_stored_destination", read_then_delete)
    response = await client.patch(f"/proposals/{seeded.id}/approve", data=data)

    assert response.status_code == 404, response.text
    session.expire_all()
    assert (await session.execute(select(RenameProposal.id).where(RenameProposal.file_id == seeded.file_id))).all() == []


@pytest.mark.asyncio
async def test_undo_single_and_bulk_clears_the_approved_content(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    client, _ = app_client
    await _agent(session)
    single, bulk = await _pending(session, "undo-1"), await _pending(session, "undo-2")
    for seeded in (single, bulk):
        await _approve(client, session, seeded)

    row = await _row(session, single)
    assert (await client.patch(f"/proposals/{single.id}/undo", data={"expected_updated_at": row.updated_at.isoformat()})).status_code == 200
    row = await _row(session, bulk)
    assert await bulk_undo_approved(session, [ProposalReviewToken(bulk.id, row.updated_at, "")]) == 1

    for seeded in (single, bulk):
        row = await _row(session, seeded)
        assert (row.status, row.approved_sha256, row.sent_back_reason) == (ProposalStatus.PENDING.value, None, None)


@pytest.mark.asyncio
async def test_every_release_back_to_approved_keeps_the_approved_content(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    """A release is the dispatcher withdrawing its own claim: the same approval of the same content stands."""
    client, _ = app_client
    await _agent(session)
    unsent, cancelled = await _pending(session, "release-unsent"), await _pending(session, "release-cancel")
    for seeded in (unsent, cancelled):
        await _approve(client, session, seeded)
    batch = uuid.uuid4()
    await session.execute(
        update(RenameProposal)
        .where(RenameProposal.id.in_([unsent.id, cancelled.id]))
        .values(status=ProposalStatus.EXECUTING.value, exec_batch_id=batch)
    )
    await session.commit()

    assert await release_unsent_proposals(session, batch, [unsent.id]) == 1
    assert await release_unstarted_proposals(session, batch) == 1
    await session.commit()

    for seeded in (unsent, cancelled):
        row = await _row(session, seeded)
        assert (row.status, row.approved_sha256) == (ProposalStatus.APPROVED.value, seeded.sha256)


@pytest.mark.asyncio
async def test_no_pending_or_rejected_row_keeps_an_approved_hash_after_every_way_out_of_approved(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """The invariant (dispatcher's point 1). FAILED and EXECUTED rows keep theirs on purpose: it records which content the move was
    approved for, and the one way out of FAILED (review again) clears it. Reject, edit, set-aside and dedup never leave APPROVED:
    reject and edit accept only PENDING rows (``APPROVE_REJECT_FROM``), and a set-aside copy stays APPROVED with its approval kept."""
    client, _ = app_client
    token = await _agent(session)
    undone, sent_back, rejected, failed = [await _pending(session, name) for name in ("inv-undo", "inv-back", "inv-reject", "inv-failed")]
    for seeded in (undone, sent_back, failed):
        await _approve(client, session, seeded)
    row = await _row(session, undone)
    await client.patch(f"/proposals/{undone.id}/undo", data={"expected_updated_at": row.updated_at.isoformat()})
    row = await _row(session, rejected)
    await client.patch(f"/proposals/{rejected.id}/reject", data={"expected_updated_at": row.updated_at.isoformat()})
    await session.execute(update(RenameProposal).where(RenameProposal.id == failed.id).values(status=ProposalStatus.FAILED.value))
    await session.commit()
    assert (await _row(session, failed)).approved_sha256 == failed.sha256, "a failed row keeps the content it was approved for"
    await review_again(session, failed.id, (await _row(session, failed)).updated_at)
    await _rescan(client, token, sent_back, sha256=_NEW_HASH)
    await _confirm(client, await _open_dialog(client))

    leftover = await session.scalar(
        select(func.count())
        .select_from(RenameProposal)
        .where(RenameProposal.status.in_([ProposalStatus.PENDING.value, ProposalStatus.REJECTED.value]), RenameProposal.approved_sha256.is_not(None))
    )
    assert leftover == 0
    assert {(await _row(session, seeded)).status for seeded in (undone, sent_back, failed)} == {ProposalStatus.PENDING.value}


# -- Acceptance 1 and 2, with the rest of the batch (dispatcher's point 4) ----------------------------------------------


@pytest.mark.asyncio
async def test_a_file_rescanned_with_new_content_after_approval_is_named_not_moved_and_goes_back_to_review_while_the_rest_moves(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    token = await _agent(session)
    changed, same, plain = await _pending(session, "changed"), await _pending(session, "same"), await _pending(session, "plain")
    for seeded in (changed, same, plain):
        await _approve(client, session, seeded)
    await _rescan(client, token, changed, sha256=_NEW_HASH)
    await _rescan(client, token, same, sha256=same.sha256)  # Acceptance 3: a rescan that found the same bytes

    selection = await get_approved_dispatch_selection(session)
    assert [(item.proposal_id, reason) for item, reason in selection.back_to_review] == [(changed.id, "content_changed")]
    assert sorted(item.proposal_id for items in selection.groups.values() for item in items) == sorted([same.id, plain.id])

    # Acceptance 2: before the click, the dialog names the file, its reason, and that it goes back to review.
    text = _text((await client.get("/s/apply", headers=_HTMX)).text)
    assert "Will not move, goes back to review: 1 approved file." in text
    assert f"{changed.path} {BACK_TO_REVIEW_REASONS['content_changed']}" in text
    assert "1 approved file will go back to review instead of moving; the list below says why." in text
    assert "Execute 2" in text

    response = await _confirm(client, await _open_dialog(client))

    assert sorted(_sent(enqueue)) == sorted([same.id, plain.id]), "the changed file is not moved; the others are"
    row = await _row(session, changed)
    assert (row.status, row.approved_sha256, row.sent_back_reason, row.exec_batch_id) == (ProposalStatus.PENDING.value, None, "content_changed", None)
    landed = await _location_page(client, response)
    assert "Sent back to review" in landed
    assert "1 file went back to review instead of moving: Execute could not confirm it still has the content that was approved." in landed
    # Acceptance 1: the operator can read why, on the row in Needs Review.
    assert await _note(client, changed) == SENT_BACK_NOTES["content_changed"]


@pytest.mark.asyncio
async def test_a_rescan_that_commits_between_the_dialog_and_the_click_refuses_the_click_and_the_new_dialog_names_the_file(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    token = await _agent(session)
    changed, other = await _pending(session, "late"), await _pending(session, "other")
    for seeded in (changed, other):
        await _approve(client, session, seeded)
    dialog = await _open_dialog(client)
    assert dialog.button == "Execute 2"

    await _rescan(client, token, changed, sha256=_NEW_HASH)
    response = await _confirm(client, dialog)

    assert _refusal(response)["execute_refused"] == "changed"
    await _nothing_claimed(session, redis_client, enqueue)
    row = await _row(session, changed)
    assert (row.status, row.approved_sha256, row.sent_back_reason) == (ProposalStatus.APPROVED.value, changed.sha256, None), "nothing sent back"
    assert changed.path in _text((await client.get("/s/apply", headers=_HTMX)).text)


# A rescan committed between the locked read and the claim, on two real connections:
# tests/review/services/test_execute_selection_version.py::test_a_rescan_committed_between_the_locked_read_and_the_claim_refuses_everything


# -- Acceptance 3 ---------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rescan_with_the_same_hash_does_not_block_the_move(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    token = await _agent(session)
    seeded = await _pending(session, "unchanged")
    await _approve(client, session, seeded)
    await _rescan(client, token, seeded, sha256=seeded.sha256)

    dialog = await _open_dialog(client)
    assert dialog.button == "Execute 1"
    await _confirm(client, dialog)

    assert _sent(enqueue) == [seeded.id]
    assert (await _row(session, seeded)).status == ProposalStatus.EXECUTING.value


# -- Acceptance 4: phaze's own tag write (operator: "Back to review (Recommended)") -----------------------------------------


@pytest.mark.asyncio
async def test_an_approved_rename_whose_file_phaze_then_wrote_tags_into_goes_back_to_review(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """A tag write needs an executed proposal on the file, so the approved one is a second proposal of the same file (legacy data)."""
    client, enqueue = app_client
    token = await _agent(session)
    moved = await _pending(session, "tagged", status=ProposalStatus.EXECUTED)
    second = RenameProposal(id=uuid.uuid4(), file_id=moved.file_id, proposed_filename="Second.mp3", proposed_path=_FOLDER, confidence=0.95)
    session.add(second)
    await session.commit()
    approved = _Seeded(second.id, moved.file_id, moved.path, moved.sha256)
    await _approve(client, session, approved)
    log = TagWriteLog(id=uuid.uuid4(), file_id=moved.file_id, before_tags={}, after_tags={"artist": "A"}, source="manual_edit", status="queued")
    session.add(log)
    await session.commit()

    written = await client.patch(
        f"/api/internal/agent/tag-writes/{log.id}",
        json={"status": TagWriteStatus.COMPLETED.value, "before_tags": {"artist": None}, "sha256_hash": _NEW_HASH},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert written.status_code == 200, written.text
    assert written.json()["applied"] is True

    selection = await get_approved_dispatch_selection(session)
    assert [(item.proposal_id, reason) for item, reason in selection.back_to_review] == [(approved.id, "content_changed")]
    await _confirm(client, await _open_dialog(client))
    assert enqueue.await_count == 0
    row = await _row(session, approved)
    assert (row.status, row.sent_back_reason) == (ProposalStatus.PENDING.value, "content_changed")


# -- An approval with no stored hash (implementer's and dispatcher's rule) -------------------------------------------------


@pytest.mark.asyncio
async def test_an_approval_with_no_recorded_content_goes_back_to_review_without_claiming_the_content_changed(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """What an old controller's approval during the upgrade leaves behind: APPROVED, ``approved_sha256`` NULL."""
    client, enqueue = app_client
    await _agent(session)
    unrecorded = await _pending(session, "unrecorded", status=ProposalStatus.APPROVED)
    fine = await _pending(session, "recorded")
    await _approve(client, session, fine)

    text = _text((await client.get("/s/apply", headers=_HTMX)).text)
    assert f"{unrecorded.path} {BACK_TO_REVIEW_REASONS['approval_unrecorded']}" in text
    assert "changed" not in BACK_TO_REVIEW_REASONS["approval_unrecorded"]
    await _confirm(client, await _open_dialog(client))

    assert _sent(enqueue) == [fine.id]
    row = await _row(session, unrecorded)
    assert (row.status, row.sent_back_reason) == (ProposalStatus.PENDING.value, "approval_unrecorded")
    note = await _note(client, unrecorded)
    assert note == SENT_BACK_NOTES["approval_unrecorded"]
    assert "changed" not in note


@pytest.mark.asyncio
async def test_dispatch_claims_no_approved_row_without_recorded_content_and_names_its_reason(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    """Entry point: the dispatch itself (selection and claim), NULL seeded on purpose."""
    await _agent(session)
    unrecorded = await _pending(session, "dispatch-unrecorded", status=ProposalStatus.APPROVED)
    assert (await _row(session, unrecorded)).approved_sha256 is None

    selection = await get_approved_dispatch_selection(session)
    assert [(item.proposal_id, reason) for item, reason in selection.back_to_review] == [(unrecorded.id, "approval_unrecorded")]
    assert selection.groups == {}
    assert await execution_dispatch.claim_approved_proposals(session, uuid.uuid4()) == {}
    await session.commit()
    assert (await _row(session, unrecorded)).status == ProposalStatus.APPROVED.value, "the plain claim leaves it; the click sends it back"


@pytest.mark.asyncio
async def test_a_cancel_put_back_of_a_row_claimed_without_recorded_content_goes_back_to_review_next(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """Entry point: the cancel put-back. An old controller's claim during the upgrade leaves an executing row with no hash."""
    client, enqueue = app_client
    await _agent(session)
    claimed = await _pending(session, "cancel-unrecorded", status=ProposalStatus.EXECUTING)
    batch = uuid.uuid4()
    await session.execute(update(RenameProposal).where(RenameProposal.id == claimed.id).values(exec_batch_id=batch))
    await session.commit()

    assert await release_unstarted_proposals(session, batch) == 1
    await session.commit()
    row = await _row(session, claimed)
    assert (row.status, row.approved_sha256) == (ProposalStatus.APPROVED.value, None)
    await _confirm(client, await _open_dialog(client))

    assert enqueue.await_count == 0
    row = await _row(session, claimed)
    assert (row.status, row.sent_back_reason) == (ProposalStatus.PENDING.value, "approval_unrecorded")


@pytest.mark.asyncio
async def test_two_approved_proposals_of_one_changed_file_send_one_back_and_the_click_still_works(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """A file holds at most one pending proposal (``uq_proposals_file_id_pending``), so only one of two can go back. The newest goes
    back, the other stays approved and unclaimed (listed again next time), and the rest of the batch still moves."""
    client, enqueue = app_client
    token = await _agent(session)
    first = await _pending(session, "two-approved")
    plain = await _pending(session, "two-plain")
    for seeded in (first, plain):
        await _approve(client, session, seeded)
    # Proposed later. Inside the test's one transaction now() does not move, so the later created_at is written explicitly.
    newer = RenameProposal(
        id=uuid.uuid4(),
        file_id=first.file_id,
        proposed_filename="Newer.mp3",
        proposed_path=_FOLDER,
        confidence=0.95,
        created_at=func.now() + text("interval '1 second'"),
    )
    session.add(newer)
    await session.commit()
    second = _Seeded(newer.id, first.file_id, first.path, first.sha256)
    await _approve(client, session, second)
    await _rescan(client, token, first, sha256=_NEW_HASH)

    shown = _text((await client.get("/s/apply", headers=_HTMX)).text)
    assert "Will not move, goes back to review: 1 approved file." in shown
    assert "Will not move, stays approved: 1 approved file" in shown
    assert f"{first.path} {HELD_REASONS['newer_sibling']}" in shown
    response = await _confirm(client, await _open_dialog(client))

    assert response.status_code == 200, response.text
    assert _sent(enqueue) == [plain.id]
    older, newest = await _row(session, first), await _row(session, second)
    assert (newest.status, newest.sent_back_reason) == (ProposalStatus.PENDING.value, "content_changed")
    older = await _row(session, first)
    assert (older.status, older.exec_batch_id, older.sent_back_reason) == (ProposalStatus.APPROVED.value, None, None)
    selection = await get_approved_dispatch_selection(session)
    assert selection.back_to_review == []
    assert [(item.proposal_id, reason) for item, reason in selection.held] == [(first.id, "pending_sibling")], "named, and kept, next time"
    assert "1 file went back to review instead of moving" in await _location_page(client, response), "the notice counts what the dialog listed"


async def _with_pending_sibling(session: AsyncSession, seeded: _Seeded) -> uuid.UUID:
    """A second proposal of the same file, waiting for review (e.g. a new Propose run after the approval)."""
    sibling = RenameProposal(id=uuid.uuid4(), file_id=seeded.file_id, proposed_filename="Other.mp3", proposed_path=_FOLDER, confidence=0.95)
    session.add(sibling)
    await session.commit()
    return sibling.id


@pytest.mark.asyncio
async def test_the_next_page_after_sending_one_of_two_back_offers_no_button_that_does_nothing(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """The second load of the two-approved case: the older row cannot go back while the newer one waits, so the page says so."""
    client, enqueue = app_client
    token = await _agent(session)
    older = await _pending(session, "second-load")
    await _approve(client, session, older)
    newer = RenameProposal(
        id=uuid.uuid4(),
        file_id=older.file_id,
        proposed_filename="Newer.mp3",
        proposed_path=_FOLDER,
        confidence=0.95,
        created_at=func.now() + text("interval '1 second'"),
    )
    session.add(newer)
    await session.commit()
    await _approve(client, session, _Seeded(newer.id, older.file_id, older.path, older.sha256))
    await _rescan(client, token, older, sha256=_NEW_HASH)
    await _confirm(client, await _open_dialog(client))

    preflight = await get_execution_preflight(session, pending=1, rejected=0)
    assert (preflight.total, preflight.skipped_back, preflight.skipped_held, preflight.can_execute) == (0, 0, 1, False)
    assert preflight.blocked_reason == HELD_BLOCKED_REASON
    page = " ".join(BeautifulSoup((await client.get("/s/apply", headers=_HTMX)).text, "html.parser").get_text(" ").split())
    assert HELD_BLOCKED_REASON in page
    assert "Send 1 back to review" not in page and "SEND 1 BACK TO REVIEW" not in page
    assert (await _row(session, older)).status == ProposalStatus.APPROVED.value
    assert enqueue.await_count == 0


@pytest.mark.asyncio
async def test_a_changed_approved_row_whose_file_has_a_pending_proposal_is_named_kept_and_blocks_alone(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    token = await _agent(session)
    held = await _pending(session, "held-alone")
    await _approve(client, session, held)
    await _with_pending_sibling(session, held)
    await _rescan(client, token, held, sha256=_NEW_HASH)

    selection = await get_approved_dispatch_selection(session)
    assert [(item.proposal_id, reason) for item, reason in selection.held] == [(held.id, "pending_sibling")]
    assert (selection.back_to_review, selection.groups) == ([], {})
    preflight = await get_execution_preflight(session, pending=1, rejected=0)
    assert (preflight.can_execute, preflight.blocked_reason, preflight.skipped_held) == (False, HELD_BLOCKED_REASON, 1)
    assert [row.key for row in preflight.exclusions] == ["held"]
    # A stale form for this very list still sends nothing back and moves nothing.
    assert await claim_listed_selection(session, uuid.uuid4(), selection.version) == ListedClaim({}, 0)
    await session.rollback()
    assert (await _row(session, held)).status == ProposalStatus.APPROVED.value
    assert enqueue.await_count == 0


@pytest.mark.asyncio
async def test_in_a_mixed_batch_a_held_row_is_named_the_rest_moves_or_goes_back_and_the_counts_agree(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    token = await _agent(session)
    held, back, plain = await _pending(session, "mixed-held"), await _pending(session, "mixed-back"), await _pending(session, "mixed-plain")
    for seeded in (held, back, plain):
        await _approve(client, session, seeded)
    await _with_pending_sibling(session, held)
    for seeded in (held, back):
        await _rescan(client, token, seeded, sha256=hashlib.sha256(seeded.path.encode()).hexdigest())

    text = _text((await client.get("/s/apply", headers=_HTMX)).text)
    assert "Will not move, goes back to review: 1 approved file." in text
    assert f"{held.path} {HELD_REASONS['pending_sibling']}" in text
    assert "1 approved file will go back to review instead of moving" in text
    dialog = await _open_dialog(client)
    assert dialog.button == "Execute 1"

    landed = await _location_page(client, await _confirm(client, dialog))

    assert _sent(enqueue) == [plain.id]
    assert (await _row(session, back)).status == ProposalStatus.PENDING.value
    assert (await _row(session, held)).status == ProposalStatus.APPROVED.value
    assert "1 file went back to review instead of moving" in landed


@pytest.mark.asyncio
async def test_once_the_pending_sibling_is_rejected_the_held_row_goes_back_to_review(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    token = await _agent(session)
    held = await _pending(session, "held-then-free")
    await _approve(client, session, held)
    sibling = await _with_pending_sibling(session, held)
    await _rescan(client, token, held, sha256=_NEW_HASH)
    sibling_row = await _row(session, _Seeded(sibling, held.file_id, held.path, held.sha256))
    rejected = await client.patch(f"/proposals/{sibling}/reject", data={"expected_updated_at": sibling_row.updated_at.isoformat()})
    assert rejected.status_code == 200, rejected.text

    selection = await get_approved_dispatch_selection(session)
    assert selection.held == []
    assert [item.proposal_id for item, _reason in selection.back_to_review] == [held.id]
    await _confirm(client, await _open_dialog(client))
    row = await _row(session, held)
    assert (row.status, row.sent_back_reason) == (ProposalStatus.PENDING.value, "content_changed")
    assert enqueue.await_count == 0


# A pending proposal committed during the send-back (a real uq_proposals_file_id_pending violation):
# tests/review/services/test_execute_selection_version.py::test_a_pending_proposal_committed_during_the_send_back_refuses_the_click_and_changes_nothing


# -- Only rows to send back: the click sends them back and moves nothing ----------------------------------------------------


@pytest.mark.asyncio
async def test_with_only_rows_to_send_back_the_button_sends_them_back_and_moves_nothing(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    token = await _agent(session)
    seeded = await _pending(session, "alone")
    await _approve(client, session, seeded)
    await _rescan(client, token, seeded, sha256=_NEW_HASH)

    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    assert (preflight.total, preflight.skipped_back, preflight.can_execute, preflight.blocked_reason, preflight.untouched_total) == (
        0,
        1,
        True,
        None,
        0,
    )
    dialog = await _open_dialog(client)
    assert dialog.button == "Send 1 back to review"
    text = _text((await client.get("/s/apply", headers=_HTMX)).text)
    assert "Send 1 approved file back to review?" in text
    assert "Nothing is moved." in text
    assert "Will move" not in text
    assert "Back up first" not in text and "After the move" not in text, "nothing moves, so there is nothing to back up for"
    page = BeautifulSoup((await client.get("/s/apply", headers=_HTMX)).text, "html.parser")
    button = page.select_one('button[onclick*="apply-confirm"]')
    assert button is not None
    visible = " ".join(button.get_text(" ").split())
    assert visible == "SEND 1 BACK TO REVIEW"
    assert str(button["aria-label"]).lower().startswith(visible.lower()), "the accessible name starts with the visible text"

    landed = await _location_page(client, await _confirm(client, dialog))

    assert enqueue.await_count == 0
    assert [key async for key in redis_client.scan_iter(match="exec:*")] == [], "no batch is seeded for a send-back alone"
    assert (await _row(session, seeded)).status == ProposalStatus.PENDING.value
    assert "Sent back to review" in landed
    assert "No approved operations ready to execute" in landed


@pytest.mark.asyncio
async def test_a_plain_form_post_that_only_sends_rows_back_says_so_in_text(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """Without htmx there is no page to redirect into: the answer names the count and that nothing moved."""
    client, enqueue = app_client
    token = await _agent(session)
    seeded = await _pending(session, "plain-post")
    await _approve(client, session, seeded)
    await _rescan(client, token, seeded, sha256=_NEW_HASH)

    response = await _confirm(client, await _open_dialog(client), htmx=False)

    assert response.status_code == 200, response.text
    assert response.text == "Nothing was moved. Sent back to review: 1 (the approved content could not be confirmed)."
    assert enqueue.await_count == 0
    assert (await _row(session, seeded)).status == ProposalStatus.PENDING.value


@pytest.mark.asyncio
async def test_an_approval_that_names_no_approved_content_is_refused_before_it_writes(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    """Acceptance 6, the guard: ``update_proposal_status`` cannot approve without the hash, so no path can forget it."""
    await _agent(session)
    seeded = await _pending(session, "no-hash")

    with pytest.raises(ValueError, match="approved_sha256"):
        await update_proposal_status(session, seeded.id, ProposalStatus.APPROVED)

    row = await _row(session, seeded)
    assert (row.status, row.approved_sha256) == (ProposalStatus.PENDING.value, None)


@pytest.mark.asyncio
async def test_a_send_back_only_list_that_changed_is_refused_without_comparing_move_counts(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    token = await _agent(session)
    seeded = await _pending(session, "changed-twice")
    await _approve(client, session, seeded)
    await _rescan(client, token, seeded, sha256=_NEW_HASH)
    dialog = await _open_dialog(client)
    await _rescan(client, token, seeded, sha256="e" * 64)

    response = await _confirm(client, dialog)

    page = await _location_page(client, response)
    assert "Nothing was moved and nothing was sent back to review." in page
    assert "The number is the same" not in page
    assert (await _row(session, seeded)).status == ProposalStatus.APPROVED.value
    assert enqueue.await_count == 0


@pytest.mark.asyncio
async def test_a_plain_form_post_with_a_mixed_batch_says_how_many_went_back(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    token = await _agent(session)
    changed, plain = await _pending(session, "plain-mixed-changed"), await _pending(session, "plain-mixed-plain")
    for seeded in (changed, plain):
        await _approve(client, session, seeded)
    await _rescan(client, token, changed, sha256=_NEW_HASH)

    response = await _confirm(client, await _open_dialog(client), htmx=False)

    assert response.status_code == 200, response.text
    assert _sent(enqueue) == [plain.id]
    note = BeautifulSoup(response.text, "html.parser").select("[data-sent-back-note]")
    assert [" ".join(n.get_text(" ").split()) for n in note] == [
        "1 file went back to review instead of moving: Execute could not confirm it still has the content that was approved."
        " It is waiting in Needs review."
    ]


@pytest.mark.asyncio
async def test_a_start_refused_by_a_running_batch_still_says_how_many_went_back(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """The send-back is committed with the claim, before the running batch refuses the start; the answer says so once."""
    client, enqueue = app_client
    token = await _agent(session)
    first = await _pending(session, "running-first")
    await _approve(client, session, first)
    await _confirm(client, await _open_dialog(client))
    assert enqueue.await_count == 1
    changed, later = await _pending(session, "running-changed"), await _pending(session, "running-later")
    for seeded in (changed, later):
        await _approve(client, session, seeded)
    await _rescan(client, token, changed, sha256=_NEW_HASH)
    selection = await get_approved_dispatch_selection(session)
    await session.commit()

    refused = await client.post("/execution/start", data={"selection_version": selection.version, "listed_total": 1}, headers=_HTMX)

    assert refused.status_code == 200, refused.text
    assert enqueue.await_count == 1, "the running batch refused the start"
    notes = BeautifulSoup(refused.text, "html.parser").select("[data-sent-back-note]")
    assert len(notes) == 1
    assert "1 file went back to review instead of moving" in notes[0].get_text(" ")
    assert (await _row(session, changed)).status == ProposalStatus.PENDING.value
    assert (await _row(session, later)).status == ProposalStatus.APPROVED.value, "released: its job never reached the broker"


@pytest.mark.asyncio
async def test_the_landing_page_of_a_started_mixed_batch_says_how_many_went_back_once(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """The page's own alert says it; the running batch's card on that page must not say it a second time."""
    client, enqueue = app_client
    token = await _agent(session)
    changed, plain = await _pending(session, "once-changed"), await _pending(session, "once-plain")
    for seeded in (changed, plain):
        await _approve(client, session, seeded)
    await _rescan(client, token, changed, sha256=_NEW_HASH)

    response = await _confirm(client, await _open_dialog(client))
    location = json.loads(response.headers["HX-Location"])
    page = await client.get("/s/apply", params=location["values"], headers=_HTMX)

    assert _sent(enqueue) == [plain.id]
    assert "sse-connect" in page.text, "the running batch's card is on the landing page"
    landed = " ".join(BeautifulSoup(page.text, "html.parser").get_text(" ").split())
    assert landed.count("went back to review instead of moving") == 1, landed


@pytest.mark.asyncio
async def test_the_held_exception_row_is_true_for_a_newer_sibling_going_back(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """Before the click nothing waits in Needs review for a newer_sibling row: the newer proposal is still approved."""
    client, _enqueue = app_client
    token = await _agent(session)
    older = await _pending(session, "held-newer")
    await _approve(client, session, older)
    newer = RenameProposal(
        id=uuid.uuid4(),
        file_id=older.file_id,
        proposed_filename="Newer.mp3",
        proposed_path=_FOLDER,
        confidence=0.95,
        created_at=func.now() + text("interval '1 second'"),
    )
    session.add(newer)
    await session.commit()
    await _approve(client, session, _Seeded(newer.id, older.file_id, older.path, older.sha256))
    await _rescan(client, token, older, sha256=_NEW_HASH)

    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    (held,) = [row for row in preflight.exclusions if row.key == "held"]
    assert [f.reason for f in preflight.held_files] == [HELD_REASONS["newer_sibling"]]
    assert "another proposal waiting for review" not in held.reason, "the newer proposal is still approved, not waiting"
    assert "or a newer approved one that goes back to review with this click" in held.reason, held.reason
    assert "a newer approved one is there once Execute has sent it back" in held.next_action, held.next_action


@pytest.mark.asyncio
async def test_a_refused_send_back_only_list_asks_for_the_button_only_while_there_is_one_to_press(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """The list changes from "send one back" to "only a held row": the refusal must not ask for a press of a button that is off."""
    client, enqueue = app_client
    token = await _agent(session)
    seeded = await _pending(session, "refused-held")
    await _approve(client, session, seeded)
    await _rescan(client, token, seeded, sha256=_NEW_HASH)
    dialog = await _open_dialog(client)
    session.add(RenameProposal(id=uuid.uuid4(), file_id=seeded.file_id, proposed_filename="Other.mp3", proposed_path=_FOLDER, confidence=0.95))
    await session.commit()

    page = await _location_page(client, await _confirm(client, dialog))

    assert "Nothing was moved and nothing was sent back to review." in page
    assert "press the button again" not in page, page
    assert HELD_BLOCKED_REASON in page
    assert enqueue.await_count == 0


# -- The counts outside the dialog agree with it ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_ready_count_and_the_unsendable_agent_count_leave_a_row_to_send_back_out(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    client, _ = app_client
    token = await _agent(session)
    changed, fine = await _pending(session, "count-changed"), await _pending(session, "count-fine")
    for seeded in (changed, fine):
        await _approve(client, session, seeded)
    await _rescan(client, token, changed, sha256=_NEW_HASH)

    assert await count_ready(await read_ready_candidates(session)) == 1
    # Made unable to run Execute: the changed file goes back to review whatever the agent says, so only the other counts.
    await session.execute(update(Agent).where(Agent.id == _AGENT).values(last_status={"agent_version": "2026.11.0"}))
    await session.commit()
    assert [(held.agent_id, held.count) for held in await get_agents_holding_unsendable_work(session)] == [(_AGENT, 1)]


# -- Dispatcher's point 4: a failure after the send-back UPDATE leaves nothing behind -------------------------------------------


@pytest.mark.asyncio
async def test_a_crash_after_the_send_back_rolls_back_the_send_back_and_the_claim(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    client, _ = app_client
    token = await _agent(session)
    changed, fine = await _pending(session, "crash-changed"), await _pending(session, "crash-fine")
    for seeded in (changed, fine):
        await _approve(client, session, seeded)
    await _rescan(client, token, changed, sha256=_NEW_HASH)
    selection = await get_approved_dispatch_selection(session)

    claim = await claim_listed_selection(session, uuid.uuid4(), selection.version)
    assert claim is not None
    assert claim.sent_back == 1
    await session.rollback()  # what any exception before start_execution's commit leaves

    changed_row = await _row(session, changed)
    assert (changed_row.status, changed_row.approved_sha256, changed_row.sent_back_reason) == (ProposalStatus.APPROVED.value, changed.sha256, None)
    fine_row = await _row(session, fine)
    assert (fine_row.status, fine_row.exec_batch_id) == (ProposalStatus.APPROVED.value, None)


@pytest.mark.asyncio
async def test_a_lock_conflict_in_the_send_back_refuses_the_click_and_changes_nothing(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, enqueue = app_client
    token = await _agent(session)
    changed, fine = await _pending(session, "conflict-changed"), await _pending(session, "conflict-fine")
    for seeded in (changed, fine):
        await _approve(client, session, seeded)
    await _rescan(client, token, changed, sha256=_NEW_HASH)
    dialog = await _open_dialog(client)
    real_send_back = execution_dispatch._send_back_to_review

    class _Deadlock(Exception):
        sqlstate = "40P01"

    async def _send_back_then_deadlock(*args: Any) -> int:
        await real_send_back(*args)
        raise DBAPIError("UPDATE proposals", {}, _Deadlock())

    monkeypatch.setattr(execution_dispatch, "_send_back_to_review", _send_back_then_deadlock)
    response = await _confirm(client, dialog)

    assert _refusal(response)["execute_refused"] == "changed"
    await _nothing_claimed(session, redis_client, enqueue)
    assert (await _row(session, changed)).status == ProposalStatus.APPROVED.value


# -- The note goes with the next decision (dispatcher's point 2) ------------------------------------------------------------


async def _sent_back(client: AsyncClient, session: AsyncSession, name: str) -> _Seeded:
    token = await _agent(session)
    seeded = await _pending(session, name)
    await _approve(client, session, seeded)
    await _rescan(client, token, seeded, sha256=_NEW_HASH)
    await _confirm(client, await _open_dialog(client))
    row = await _row(session, seeded)
    assert (row.status, row.sent_back_reason) == (ProposalStatus.PENDING.value, "content_changed")
    seeded.sha256 = _NEW_HASH
    return seeded


@pytest.mark.asyncio
async def test_the_note_goes_away_when_the_row_is_approved_again_and_the_new_content_is_stored(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, _ = app_client
    seeded = await _sent_back(client, session, "again")
    await _approve(client, session, seeded)
    row = await _row(session, seeded)
    assert (row.status, row.approved_sha256, row.sent_back_reason) == (ProposalStatus.APPROVED.value, _NEW_HASH, None)
    assert await _note(client, seeded) is None


@pytest.mark.asyncio
async def test_the_note_goes_away_when_the_row_is_edited(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, _ = app_client
    seeded = await _sent_back(client, session, "edited")
    row = await _row(session, seeded)
    response = await client.patch(
        f"/proposals/{seeded.id}/edit",
        data={"proposed_filename": "Edited.mp3", "proposed_path": _FOLDER, "expected_updated_at": row.updated_at.isoformat()},
    )
    assert response.status_code == 200, response.text
    row = await _row(session, seeded)
    assert (row.proposed_filename, row.sent_back_reason) == ("Edited.mp3", None)


@pytest.mark.asyncio
async def test_the_note_goes_away_when_the_row_is_rejected(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, _ = app_client
    seeded = await _sent_back(client, session, "rejected")
    row = await _row(session, seeded)
    response = await client.patch(f"/proposals/{seeded.id}/reject", data={"expected_updated_at": row.updated_at.isoformat()})
    assert response.status_code == 200, response.text
    row = await _row(session, seeded)
    assert (row.status, row.approved_sha256, row.sent_back_reason) == (ProposalStatus.REJECTED.value, None, None)


@pytest.mark.asyncio
async def test_the_note_goes_away_when_the_row_is_rejected_then_undone(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """Undo from a sent-back row's next state: the row is pending again with no note and no approved content."""
    client, _ = app_client
    seeded = await _sent_back(client, session, "undone")
    row = await _row(session, seeded)
    await client.patch(f"/proposals/{seeded.id}/reject", data={"expected_updated_at": row.updated_at.isoformat()})
    row = await _row(session, seeded)
    assert (await client.patch(f"/proposals/{seeded.id}/undo", data={"expected_updated_at": row.updated_at.isoformat()})).status_code == 200
    row = await _row(session, seeded)
    assert (row.status, row.approved_sha256, row.sent_back_reason) == (ProposalStatus.PENDING.value, None, None)
