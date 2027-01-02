"""GET /proposals/{id}/state: one proposal's current state as its row (phaze-kh2e6, R2 F11).

After a timeout or a 500 the write may have committed, so "Reload this row" asks this route what became of the row,
wherever the open tab is. Real routes, real Postgres (the ``client`` fixture's app).

* every status reads back as its own row, built the way an action's answer is (``test_every_status_*``);
* a tab that no longer lists the row says what became of it, and the tab that lists it says nothing extra (``test_a_tab_*``);
* the row's selection checkbox comes along with its new token, and the counts refresh once (``test_the_answer_*``);
* it writes nothing, and a wrong id is a plain 404 (``test_reading_*``, ``test_a_wrong_id_*``);
* the same Approve pressed twice after the first landed answers with the approved row and writes nothing more, and a repeat for a
  row that changed is a clear 409 (``test_a_repeat_*``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
import uuid

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import select

from phaze.models.dedup_resolution import DedupResolution
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.proposal_queries import proposal_review_digest
from tests._approved_content import approved_content


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


async def _seed(session: AsyncSession, status: ProposalStatus) -> RenameProposal:
    file_id = uuid.uuid4()
    session.add(
        FileRecord(
            id=file_id,
            agent_id="test-fileserver",
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/music/incoming/track-{file_id}.mp3",
            original_filename="track.mp3",
            current_path=f"/music/incoming/track-{file_id}.mp3",
            file_type="mp3",
            file_size=1024,
        )
    )
    await session.flush()
    proposal = RenameProposal(
        id=uuid.uuid4(),
        file_id=file_id,
        proposed_filename="Artist - Set.mp3",
        proposed_path="Artist/2024",
        confidence=0.95,
        status=status.value,
        approved_sha256=approved_content(file_id, status.value),
    )
    session.add(proposal)
    await session.commit()
    await session.refresh(proposal, ["file"])
    return proposal


def _headers(proposal: RenameProposal) -> dict[str, str]:
    return {"HX-Request": "true", "HX-Target": f"rename-row-{proposal.id}"}


_WORD = {
    ProposalStatus.PENDING: "Waiting for review",
    ProposalStatus.APPROVED: "Approved",
    ProposalStatus.REJECTED: "Rejected",
    ProposalStatus.EXECUTING: "Moving",
    ProposalStatus.EXECUTED: "Moved",
    ProposalStatus.FAILED: "Failed",
}
_TAB = {
    ProposalStatus.PENDING: "needs_review",
    ProposalStatus.APPROVED: "approved",
    ProposalStatus.REJECTED: "rejected",
    ProposalStatus.EXECUTING: "executed",
    ProposalStatus.EXECUTED: "executed",
    ProposalStatus.FAILED: "blocked",
}


@pytest.mark.parametrize("status", list(ProposalStatus))
async def test_every_status_reads_back_as_its_own_row_and_a_tab_that_lists_it_adds_no_note(
    client: AsyncClient, session: AsyncSession, status: ProposalStatus
) -> None:
    proposal = await _seed(session, status)
    response = await client.get(f"/proposals/{proposal.id}/state?tab={_TAB[status]}", headers=_headers(proposal))
    assert response.status_code == 200, response.text
    soup = BeautifulSoup(response.text, "html.parser")
    row = soup.select_one(f"#rename-row-{proposal.id}")
    assert row is not None
    assert soup.select_one("[data-row-state-note]") is None


@pytest.mark.parametrize("status", list(ProposalStatus))
async def test_a_tab_that_no_longer_lists_the_row_says_what_became_of_it(client: AsyncClient, session: AsyncSession, status: ProposalStatus) -> None:
    proposal = await _seed(session, status)
    other = "rejected" if _TAB[status] != "rejected" else "approved"
    response = await client.get(f"/proposals/{proposal.id}/state?tab={other}", headers=_headers(proposal))
    note = BeautifulSoup(response.text, "html.parser").select_one("[data-row-state-note]")
    assert note is not None
    assert note.get_text(strip=True) == f"{_WORD[status]}. This row leaves this list when you reload it."
    assert note["role"] == "status"


async def test_the_all_tab_lists_every_row_so_it_adds_no_note(client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _seed(session, ProposalStatus.APPROVED)
    response = await client.get(f"/proposals/{proposal.id}/state?tab=all", headers=_headers(proposal))
    assert "data-row-state-note" not in response.text


async def test_a_set_aside_copy_says_it_is_set_aside(client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _seed(session, ProposalStatus.PENDING)
    keeper = await _seed(session, ProposalStatus.PENDING)
    session.add(DedupResolution(id=uuid.uuid4(), file_id=proposal.file_id, canonical_file_id=keeper.file_id))
    await session.commit()
    response = await client.get(f"/proposals/{proposal.id}/state?tab=needs_review", headers=_headers(proposal))
    note = BeautifulSoup(response.text, "html.parser").select_one("[data-row-state-note]")
    assert note is not None and note.get_text(strip=True).startswith("Set aside.")


async def test_the_answer_carries_the_selection_checkbox_with_its_token_and_asks_for_the_counts_once(
    client: AsyncClient, session: AsyncSession
) -> None:
    proposal = await _seed(session, ProposalStatus.PENDING)
    response = await client.get(f"/proposals/{proposal.id}/state?tab=needs_review", headers=_headers(proposal))
    soup = BeautifulSoup(response.text, "html.parser")
    checkbox = soup.select_one(f"#changes-select-{proposal.id}")
    assert checkbox is not None and checkbox.get("hx-swap-oob")
    assert proposal_review_digest(proposal) in str(checkbox)
    assert response.headers.get("HX-Trigger") or response.headers.get("hx-trigger")


async def test_reading_a_proposal_writes_nothing(client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _seed(session, ProposalStatus.APPROVED)
    before, pid = proposal.updated_at, proposal.id
    await client.get(f"/proposals/{proposal.id}/state?tab=needs_review", headers=_headers(proposal))
    session.expire_all()
    row = (await session.execute(select(RenameProposal).where(RenameProposal.id == pid))).scalar_one()
    assert row.updated_at == before and row.status == ProposalStatus.APPROVED.value


async def test_a_wrong_id_is_a_plain_404(client: AsyncClient) -> None:
    response = await client.get(f"/proposals/{uuid.uuid4()}/state")
    assert response.status_code == 404
    assert response.json()["detail"] == "This proposal was not found. It may have been removed."


async def test_a_repeat_of_an_approve_that_landed_is_answered_with_the_approved_row_and_never_approves_twice(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The operator never saw the first answer (a timeout, a 500) and presses again with the row as they last saw it."""
    proposal = await _seed(session, ProposalStatus.PENDING)
    pid, token, digest = proposal.id, proposal.updated_at.isoformat(), proposal_review_digest(proposal)
    form = {"expected_updated_at": token, "content_digest": digest}
    assert (await client.patch(f"/proposals/{pid}/approve", data=form, headers=_headers(proposal))).status_code == 200
    session.expire_all()
    landed = (await session.execute(select(RenameProposal).where(RenameProposal.id == pid))).scalar_one().updated_at
    again = await client.patch(f"/proposals/{pid}/approve", data=form, headers=_headers(proposal))
    assert again.status_code == 200
    assert "APPROVED" in again.text.upper()
    session.expire_all()
    row = (await session.execute(select(RenameProposal).where(RenameProposal.id == pid))).scalar_one()
    assert row.status == ProposalStatus.APPROVED.value and row.updated_at == landed, "the repeat must not write a second approval"


async def test_a_repeat_of_an_approve_after_the_row_changed_is_a_clear_409(client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _seed(session, ProposalStatus.PENDING)
    pid, token = proposal.id, proposal.updated_at.isoformat()
    first = {"expected_updated_at": token, "content_digest": proposal_review_digest(proposal)}
    assert (await client.patch(f"/proposals/{pid}/approve", data=first, headers=_headers(proposal))).status_code == 200
    again = await client.patch(
        f"/proposals/{pid}/approve", data={"expected_updated_at": token, "content_digest": "another-version"}, headers=_headers(proposal)
    )
    assert again.status_code == 409
    assert "changed since you reviewed it" in again.json()["detail"]


async def test_a_409_says_what_is_true_and_what_to_do_without_an_id_or_a_state_machine_arrow(client: AsyncClient, session: AsyncSession) -> None:
    """A stale version and a row that moved on each get a plain sentence that ends in the next step (Reload this row)."""
    stale = await _seed(session, ProposalStatus.PENDING)
    pid, digest = stale.id, proposal_review_digest(stale)
    old_token = "2020-01-01T00:00:00+00:00"
    response = await client.patch(
        f"/proposals/{pid}/approve", data={"expected_updated_at": old_token, "content_digest": digest}, headers=_headers(stale)
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "This proposal changed since you reviewed it. Reload this row to see its current name before deciding."

    executed = await _seed(session, ProposalStatus.EXECUTED)
    response = await client.patch(
        f"/proposals/{executed.id}/reject", data={"expected_updated_at": executed.updated_at.isoformat()}, headers=_headers(executed)
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail == "This proposal is now executed, so this cannot be done. Reload this row to see its current state."
    assert "->" not in detail and str(executed.id) not in detail
