"""PATCH /proposals/{id}/review-again: a failed rename goes back to review as pending, never as approved (phaze-gj5rw, R1 F2).

Real routes, real Postgres (the ``client`` fixture's app). The agent half of a move phaze can prove is in
``tests/review/tasks/test_review_again_after_an_earlier_attempt.py``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
import uuid

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import selectinload

from phaze.enums.execution import ExecutionStatus
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.proposal import UNDO_FROM, ProposalStatus, RenameProposal
from phaze.services import proposal_review_again
from phaze.services.execution_cancel import BatchJobsUnreadableError
from phaze.services.proposal_queries import proposal_review_digest
from phaze.services.proposal_review_again import EXECUTION_FAILURE_KEY
from tests._approved_content import approved_content
from tests._saq_jobs_seed import create_saq_jobs, seed_job


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


ERROR = "copy: destination already exists, refusing to overwrite"
WHY = "Artist and event read from the folder name."


async def _seed(
    session: AsyncSession,
    *,
    status: ProposalStatus = ProposalStatus.FAILED,
    legacy: bool = False,
    batch_id: uuid.UUID | None = None,
    file: FileRecord | None = None,
    proposed_filename: str = "Artist - Set.mp3",
    proposed_path: str | None = "Artist/2024",
) -> Any:
    """A proposal, by default FAILED as the agent's report leaves it now (error under its own key) or, ``legacy``, as before (error in ``reason``)."""
    if file is None:
        file_id = uuid.uuid4()
        file = FileRecord(
            id=file_id,
            agent_id="test-fileserver",
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/music/incoming/track-{file_id}.mp3",
            original_filename="track.mp3",
            current_path=f"/music/incoming/track-{file_id}.mp3",
            file_type="mp3",
            file_size=1024,
        )
        session.add(file)
        await session.flush()
    failed = status == ProposalStatus.FAILED
    proposal = RenameProposal(
        id=uuid.uuid4(),
        file_id=file.id,
        proposed_filename=proposed_filename,
        proposed_path=proposed_path,
        confidence=0.95,
        status=status.value,
        approved_sha256=approved_content(file.id, status.value),
        reason=ERROR if failed and legacy else WHY,
        context_used={"artist": "Artist", **({EXECUTION_FAILURE_KEY: {"error": ERROR}} if failed and not legacy else {})},
        exec_batch_id=batch_id,
    )
    session.add(proposal)
    await session.commit()
    # Plain values: every test expires the session to read what a route wrote, and an expired entity cannot lazy-load here.
    return SimpleNamespace(id=proposal.id, file_id=file.id, updated_at=proposal.updated_at, file=file)  # type: ignore[return-value]


async def _row(session: AsyncSession, proposal_id: uuid.UUID) -> RenameProposal:
    session.expire_all()
    return (await session.execute(select(RenameProposal).where(RenameProposal.id == proposal_id))).scalar_one()


async def _press(client: AsyncClient, proposal: Any, token: str | None) -> Any:
    proposal_id = proposal if isinstance(proposal, uuid.UUID) else proposal.id
    data = {} if token is None else {"expected_updated_at": token}
    return await client.patch(f"/proposals/{proposal_id}/review-again", data=data, headers={"HX-Target": f"rename-row-{proposal_id}"})


async def _log(session: AsyncSession, proposal: Any, status: ExecutionStatus, *, destination: str, error: str | None = None) -> None:
    current_path = await session.scalar(select(FileRecord.current_path).where(FileRecord.id == proposal.file_id))
    session.add(
        ExecutionLog(
            id=uuid.uuid4(),
            proposal_id=proposal.id,
            operation="move",
            source_path=current_path,
            destination_path=destination,
            sha256_verified=status == ExecutionStatus.COMPLETED,
            status=status.value,
            error_message=error,
        )
    )
    await session.commit()


async def test_review_again_sends_a_failed_row_back_to_review_and_never_approves_it(client: AsyncClient, session: AsyncSession) -> None:
    """Acceptance 3: it never sets APPROVED and queues no job. The row is pending, its batch claim cleared, its version new."""
    batch_id = uuid.uuid4()
    await create_saq_jobs(session)
    proposal = await _seed(session, batch_id=batch_id)
    await session.execute(text("UPDATE proposals SET exec_started_at = now() WHERE id = :id"), {"id": proposal.id})
    await session.commit()
    before = (await _row(session, proposal.id)).updated_at

    response = await _press(client, proposal, before.isoformat())

    assert response.status_code == 200, response.text
    row = await _row(session, proposal.id)
    assert row.status == ProposalStatus.PENDING.value
    assert (row.exec_batch_id, row.exec_started_at) == (None, None)
    assert row.updated_at > before
    assert row.reason == WHY, "the model's Why is kept"
    assert (row.context_used or {})[EXECUTION_FAILURE_KEY] == {"error": ERROR}, "the error is kept for the row's own line"
    assert (await session.scalar(text("SELECT count(*) FROM saq_jobs"))) == 0, "nothing was queued"
    soup = BeautifulSoup(response.text, "html.parser")
    row_html = soup.find(id=f"rename-row-{proposal.id}")
    assert row_html is not None
    assert row_html.find(attrs={"data-review-action": "approve"}) is not None, "the row is back in review"
    assert row_html.find(attrs={"data-review-action": "edit"}) is not None
    assert row_html.find(attrs={"data-review-action": "review-again"}) is None
    assert "The last attempt failed:" in row_html.find(attrs={"data-row-last-failure": True}).get_text()
    assert ERROR not in row_html.find(attrs={"data-row-reason": True}).get_text(), "the error is never shown as Why"
    # phaze-jep00: the row's component (static/js/review_row.js) focuses it on init when its config says so.
    assert '"focus": true' in str(row_html["x-data"]), "the new row takes focus, the pressed button being gone"


async def test_old_approve_tokens_are_refused_and_a_second_press_changes_nothing(client: AsyncClient, session: AsyncSession) -> None:
    """Acceptance 2. The approve token minted while the row was pending, before it failed, no longer matches anything."""
    proposal = await _seed(session, status=ProposalStatus.PENDING)
    old_token = proposal.updated_at.isoformat()
    await session.execute(
        text("UPDATE proposals SET status = 'failed', context_used = :ctx, updated_at = now() + interval '1 second' WHERE id = :id"),
        {"id": proposal.id, "ctx": f'{{"{EXECUTION_FAILURE_KEY}": {{"error": "{ERROR}"}}}}'},
    )
    await session.commit()
    failed_token = (await _row(session, proposal.id)).updated_at.isoformat()

    first = await _press(client, proposal, failed_token)
    assert first.status_code == 200, first.text
    revived = await _with_file(session, proposal.id)
    digest = proposal_review_digest(revived)
    revived_at = revived.updated_at

    stale = await client.patch(f"/proposals/{proposal.id}/approve", data={"expected_updated_at": old_token, "content_digest": digest})
    assert stale.status_code == 409, stale.text
    stale_failed = await client.patch(f"/proposals/{proposal.id}/approve", data={"expected_updated_at": failed_token, "content_digest": digest})
    assert stale_failed.status_code == 409, stale_failed.text
    assert (await _row(session, proposal.id)).status == ProposalStatus.PENDING.value

    second = await _press(client, proposal, failed_token)
    assert second.status_code == 200, second.text
    again = await _row(session, proposal.id)
    assert (again.status, again.updated_at) == (ProposalStatus.PENDING.value, revived_at), "the second press changed nothing"

    fresh = await client.patch(f"/proposals/{proposal.id}/approve", data={"expected_updated_at": revived_at.isoformat(), "content_digest": digest})
    assert fresh.status_code == 200, fresh.text
    assert (await _row(session, proposal.id)).status == ProposalStatus.APPROVED.value


async def _with_file(session: AsyncSession, proposal_id: uuid.UUID) -> RenameProposal:
    session.expire_all()
    return (
        await session.execute(select(RenameProposal).options(selectinload(RenameProposal.file)).where(RenameProposal.id == proposal_id))
    ).scalar_one()


async def test_the_generic_undo_still_refuses_a_failed_row(client: AsyncClient, session: AsyncSession) -> None:
    """Review again is its own route, not an edge: FAILED stays out of UNDO_FROM, so Undo cannot reach it."""
    assert ProposalStatus.FAILED not in UNDO_FROM
    proposal = await _seed(session)
    response = await client.patch(f"/proposals/{proposal.id}/undo", data={"expected_updated_at": proposal.updated_at.isoformat()})
    assert response.status_code == 409
    assert (await _row(session, proposal.id)).status == ProposalStatus.FAILED.value


@pytest.mark.parametrize("status", [ProposalStatus.APPROVED, ProposalStatus.REJECTED, ProposalStatus.EXECUTING, ProposalStatus.EXECUTED])
async def test_a_row_that_is_not_failed_is_refused(client: AsyncClient, session: AsyncSession, status: ProposalStatus) -> None:
    proposal = await _seed(session, status=status)
    response = await _press(client, proposal, proposal.updated_at.isoformat())
    assert response.status_code == 409
    assert "not failed" in response.json()["detail"]
    assert (await _row(session, proposal.id)).status == status.value


async def test_a_stale_token_a_missing_token_and_an_unknown_row_are_refused(client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _seed(session)
    stale = await _press(client, proposal, (proposal.updated_at.replace(year=2000)).isoformat())
    assert stale.status_code == 409 and "changed since you loaded it" in stale.json()["detail"]
    assert (await _press(client, proposal, None)).status_code == 400
    assert (await _press(client, uuid.uuid4(), proposal.updated_at.isoformat())).status_code == 404
    assert (await _row(session, proposal.id)).status == ProposalStatus.FAILED.value


async def test_a_file_that_already_has_a_pending_proposal_keeps_this_one_failed(client: AsyncClient, session: AsyncSession) -> None:
    """The one-PENDING-per-file index: refused in plain words, nothing written."""
    proposal = await _seed(session)
    await _seed(session, status=ProposalStatus.PENDING, file=proposal.file, proposed_filename="Other - Name.mp3")
    response = await _press(client, proposal, proposal.updated_at.isoformat())
    assert response.status_code == 409
    assert "already has another proposal waiting for review" in response.json()["detail"]
    assert (await _row(session, proposal.id)).status == ProposalStatus.FAILED.value
    assert (await session.scalar(select(func.count()).select_from(ExecutionLog).where(ExecutionLog.proposal_id == proposal.id))) == 0


@pytest.mark.parametrize("job_status", ["queued", "active", "aborting", "new"])
async def test_a_row_whose_batch_still_has_an_unfinished_job_is_refused(client: AsyncClient, session: AsyncSession, job_status: str) -> None:
    """A job that has not finished may still replay this row's failure report, so the row waits for it."""
    batch_id = uuid.uuid4()
    await create_saq_jobs(session)
    blob = {"function": "execute_approved_batch", "kwargs": {"batch_id": str(batch_id), "agent_id": "test-fileserver", "proposals": []}}
    await seed_job(session, "phaze-agent-test-fileserver-meta", key=f"execute_approved_batch:{uuid.uuid4()}", status=job_status, blob=blob)
    proposal = await _seed(session, batch_id=batch_id)
    response = await _press(client, proposal, proposal.updated_at.isoformat())
    assert response.status_code == 409
    assert "still running" in response.json()["detail"]
    assert (await _row(session, proposal.id)).status == ProposalStatus.FAILED.value


@pytest.mark.parametrize("job_status", ["complete", "failed", "aborted", None])
async def test_a_row_whose_batch_jobs_have_finished_or_are_gone_is_sent_back(
    client: AsyncClient, session: AsyncSession, job_status: str | None
) -> None:
    """A finished job never runs again, and a job row deleted by SAQ (or phaze-d3m3b) cannot run at all."""
    batch_id = uuid.uuid4()
    await create_saq_jobs(session)
    if job_status is not None:
        blob = {"function": "execute_approved_batch", "kwargs": {"batch_id": str(batch_id), "agent_id": "test-fileserver", "proposals": []}}
        await seed_job(session, "phaze-agent-test-fileserver-meta", key=f"execute_approved_batch:{uuid.uuid4()}", status=job_status, blob=blob)
    proposal = await _seed(session, batch_id=batch_id)
    response = await _press(client, proposal, proposal.updated_at.isoformat())
    assert response.status_code == 200, response.text
    assert (await _row(session, proposal.id)).status == ProposalStatus.PENDING.value


async def test_an_unreadable_broker_table_refuses(client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unreadable(_session: AsyncSession, _batch_id: uuid.UUID) -> list[object]:
        raise BatchJobsUnreadableError("no saq_jobs")

    monkeypatch.setattr(proposal_review_again, "find_batch_jobs", _unreadable)
    proposal = await _seed(session, batch_id=uuid.uuid4())
    response = await _press(client, proposal, proposal.updated_at.isoformat())
    assert response.status_code == 409
    assert "could not check" in response.json()["detail"]
    assert (await _row(session, proposal.id)).status == ProposalStatus.FAILED.value


async def test_an_older_failed_row_moves_its_error_out_of_why_and_into_the_audit_trail(client: AsyncClient, session: AsyncSession) -> None:
    """A row that failed before the error had its own key holds the error in ``reason``. The model's words are gone."""
    proposal = await _seed(session, legacy=True)
    response = await _press(client, proposal, proposal.updated_at.isoformat())
    assert response.status_code == 200, response.text
    row = await _row(session, proposal.id)
    assert row.reason is None, "the error is not shown as the model's Why"
    assert (row.context_used or {})[EXECUTION_FAILURE_KEY] == {"error": ERROR}
    assert (row.context_used or {})["artist"] == "Artist", "the rest of the context is kept"
    logs = (await session.execute(select(ExecutionLog.status, ExecutionLog.error_message).where(ExecutionLog.proposal_id == proposal.id))).all()
    assert [(log.status, log.error_message) for log in logs] == [(ExecutionStatus.FAILED.value, ERROR)], "the error is in the audit trail"
    soup = BeautifulSoup(response.text, "html.parser")
    assert soup.find(attrs={"data-row-reason": True}) is None
    assert ERROR in soup.find(attrs={"data-row-last-failure": True}).get_text()


async def test_an_error_already_in_the_audit_trail_is_not_written_twice(client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _seed(session)
    await _log(session, proposal, ExecutionStatus.FAILED, destination="Artist/2024/Artist - Set.mp3", error=ERROR)
    assert (await _press(client, proposal, proposal.updated_at.isoformat())).status_code == 200
    count = await session.scalar(select(func.count()).select_from(ExecutionLog).where(ExecutionLog.proposal_id == proposal.id))
    assert count == 1


async def test_a_proven_move_keeps_its_name_and_says_where_the_file_went(client: AsyncClient, session: AsyncSession) -> None:
    """Acceptance 4, controller half: the 7c4gr evidence rule (a COMPLETED audit row of this proposal from the file's
    current path). The row must not offer the old path as if nothing happened: it names the destination, offers no
    Edit, and the edit route refuses a hand-made request."""
    proposal = await _seed(session)
    await _log(session, proposal, ExecutionStatus.COMPLETED, destination="Artist/2024/Artist - Set.mp3")

    response = await _press(client, proposal, proposal.updated_at.isoformat())

    assert response.status_code == 200, response.text
    soup = BeautifulSoup(response.text, "html.parser")
    notice = soup.find(attrs={"data-row-attempt-notice": True}).get_text()
    assert "already moved this file to Artist/2024/Artist - Set.mp3" in notice
    assert "Approve and execute it under this name" in notice
    assert soup.find(attrs={"data-review-action": "edit"}) is None
    assert soup.find(attrs={"data-review-action": "approve"}) is not None
    row = await _row(session, proposal.id)
    edit = await client.patch(
        f"/proposals/{proposal.id}/edit",
        data={"proposed_filename": "Other.mp3", "proposed_path": "Elsewhere", "expected_updated_at": row.updated_at.isoformat()},
    )
    assert edit.status_code == 409
    assert "Execute it under this name first" in edit.json()["detail"]
    row = await _row(session, proposal.id)
    assert (row.proposed_filename, row.proposed_path) == ("Artist - Set.mp3", "Artist/2024")


def _prefill(row: Any) -> tuple[str, str]:
    """The name and folder the row's Edit opens with (its component config, ``reviewRow({...})``, phaze-jep00)."""
    state = str(row["x-data"])
    assert state.startswith("reviewRow(") and state.endswith(")"), state[-300:]
    config = json.loads(state[len("reviewRow(") : -1])
    return config["name"], config["folder"]


@pytest.mark.parametrize("tab", ["blocked", None])
async def test_a_move_proven_to_another_destination_can_be_edited_to_that_destination_and_to_no_other(
    client: AsyncClient, session: AsyncSession, tab: str | None
) -> None:
    """A late COMPLETED report proves a move to D1 after the row was renamed to D2. The agent adopts a move only to the
    destination it is asked for, so the row says where the file went, offers Edit prefilled with D1, and Edit accepts D1
    alone. Once it points there, its name and folder are kept as for any proven move."""
    proposal = await _seed(session, proposed_filename="Second Name.mp3", proposed_path="Artist/2025")
    await _log(session, proposal, ExecutionStatus.COMPLETED, destination="Artist/2024/Artist - Set.mp3")

    if tab is not None:
        page = BeautifulSoup((await client.get(f"/s/rename?status={tab}")).text, "html.parser")
        failed_notice = page.find(id=f"rename-row-{proposal.id}").find(attrs={"data-row-attempt-notice": True}).get_text()
        assert "already moved this file to Artist/2024/Artist - Set.mp3, not to Artist/2025/Second Name.mp3" in failed_notice
        assert "Review it again, then edit it to Artist/2024/Artist - Set.mp3" in failed_notice
    response = await _press(client, proposal, proposal.updated_at.isoformat())
    assert response.status_code == 200, response.text
    soup = BeautifulSoup(response.text, "html.parser")
    notice = soup.find(attrs={"data-row-attempt-notice": True}).get_text()
    assert "Edit it to Artist/2024/Artist - Set.mp3 and approve and execute it" in notice
    assert soup.find(attrs={"data-review-action": "edit"}) is not None, "Edit is offered: it is the way out"
    assert _prefill(soup.find(id=f"rename-row-{proposal.id}")) == ("Artist - Set.mp3", "Artist/2024"), "Edit opens on the proven destination"
    if tab is None:
        listed = BeautifulSoup((await client.get("/s/rename?status=needs_review")).text, "html.parser").find(id=f"rename-row-{proposal.id}")
        assert _prefill(listed) == ("Artist - Set.mp3", "Artist/2024"), "the list prefills it too"

    for name, folder in (("Other.mp3", "Artist/2024"), ("Artist - Set.mp3", "Artist/2025"), ("Second Name.mp3", "Artist/2025")):
        row = await _row(session, proposal.id)
        refused = await client.patch(
            f"/proposals/{proposal.id}/edit",
            data={"proposed_filename": name, "proposed_path": folder, "expected_updated_at": row.updated_at.isoformat()},
        )
        assert refused.status_code == 409, (name, folder)
        assert "can only be changed to Artist/2024/Artist - Set.mp3" in refused.json()["detail"]
    row = await _row(session, proposal.id)
    assert (row.proposed_filename, row.proposed_path) == ("Second Name.mp3", "Artist/2025")

    edited = await client.patch(
        f"/proposals/{proposal.id}/edit",
        data={"proposed_filename": "Artist - Set.mp3", "proposed_path": "Artist/2024/", "expected_updated_at": row.updated_at.isoformat()},
    )
    assert edited.status_code == 200, edited.text
    soup = BeautifulSoup(edited.text, "html.parser")
    assert "Approve and execute it under this name" in soup.find(attrs={"data-row-attempt-notice": True}).get_text()
    assert soup.find(attrs={"data-review-action": "edit"}) is None, "now it points at the proven move, it keeps it"
    row = await _row(session, proposal.id)
    assert (row.status, row.proposed_filename, row.proposed_path) == (ProposalStatus.PENDING.value, "Artist - Set.mp3", "Artist/2024")


async def test_an_attempt_with_no_recorded_end_tells_the_operator_to_look_at_the_destination_first(
    client: AsyncClient, session: AsyncSession
) -> None:
    """(f): the attempt's audit row never got its end, so the file may be at the destination with no proof either way."""
    proposal = await _seed(session)
    await _log(session, proposal, ExecutionStatus.IN_PROGRESS, destination="Artist/2024/Artist - Set.mp3")

    failed_view = await client.get("/s/rename?status=blocked")
    assert "Look there first" in failed_view.text, "the failed row says so before the operator decides"

    response = await _press(client, proposal, proposal.updated_at.isoformat())
    assert response.status_code == 200, response.text
    soup = BeautifulSoup(response.text, "html.parser")
    notice = soup.find(attrs={"data-row-attempt-notice": True}).get_text()
    assert "to Artist/2024/Artist - Set.mp3 may have finished" in notice and "Look there first" in notice
    assert soup.find(attrs={"data-review-action": "edit"}) is not None, "nothing is proven, so the name can still be changed"


async def test_a_refused_claim_is_no_attempt(client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _seed(session)
    await _log(session, proposal, ExecutionStatus.FAILED, destination="Artist/2024/Artist - Set.mp3", error="claim: refused by the controller")
    response = await _press(client, proposal, proposal.updated_at.isoformat())
    assert BeautifulSoup(response.text, "html.parser").find(attrs={"data-row-attempt-notice": True}) is None


async def test_the_blocked_tab_offers_review_again_on_a_failed_row(client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _seed(session)
    response = await client.get("/s/rename?status=blocked")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    row = soup.find(id=f"rename-row-{proposal.id}")
    assert row is not None
    button = row.find(attrs={"data-review-action": "review-again"})
    assert button is not None and button.get_text(strip=True) == "REVIEW AGAIN"
    assert button["hx-patch"] == f"/proposals/{proposal.id}/review-again"
    assert proposal.updated_at.isoformat() in button["hx-vals"]
    assert row.find(attrs={"data-row-reason": True}).get_text(" ", strip=True) == f"The model's reason: {WHY}"
    assert ERROR in row.find(attrs={"data-row-last-failure": True}).get_text()
