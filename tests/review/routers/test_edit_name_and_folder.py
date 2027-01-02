"""phaze-ijym2: Edit changes the file name AND its destination folder, saved together in one write.

Review R3 F10: a right name in a wrong folder could only be rejected. ``PATCH /proposals/{id}/edit``
took one value and one ``facet`` per request, and the row had one input, so the folder could not be
fixed from Changes Review at all. The route now takes ``proposed_filename`` and ``proposed_path``
together, checks both with the destination validator before writing either, and refuses a row that
changed since the page loaded (``expected_updated_at``, as Approve sends it).

Every test runs against real PostgreSQL.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from urllib.parse import urlencode
import uuid

from bs4 import BeautifulSoup
import pytest
import pytest_asyncio
from sqlalchemy import select, text

from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import APPROVE_REJECT_FROM, ProposalStatus, RenameProposal
from phaze.services.collision import get_review_collision_ids, review_collides
from phaze.services.proposal_queries import CLEAR_FIELD, ProposalStaleWriteError, proposal_review_digest, update_proposal_fields
from tests._approved_content import approved_content


if TYPE_CHECKING:
    from httpx import AsyncClient, Response
    from sqlalchemy.ext.asyncio import AsyncSession


@pytest_asyncio.fixture(autouse=True)
async def _agent(session: AsyncSession) -> None:
    session.add(Agent(id="agent-a", name="agent-a", scan_roots=["/music"]))
    await session.commit()


async def _proposal(
    session: AsyncSession,
    *,
    source: str = "live_set.flac",
    folder_of_source: str = "in",
    proposed_filename: str = "Artist - Live Set.flac",
    proposed_path: str | None = "performances/artists/Artist",
    status: ProposalStatus = ProposalStatus.PENDING,
) -> uuid.UUID:
    file_id = uuid.uuid4()
    path = f"/music/{folder_of_source}/{uuid.uuid4().hex[:6]}-{source}"
    session.add(
        FileRecord(
            id=file_id,
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=path,
            original_filename=path.rsplit("/", 1)[-1],
            current_path=path,
            file_type=source.rsplit(".", 1)[-1],
            file_size=1_000,
            agent_id="agent-a",
        )
    )
    await session.flush()
    proposal_id = uuid.uuid4()
    session.add(
        RenameProposal(
            id=proposal_id,
            file_id=file_id,
            proposed_filename=proposed_filename,
            proposed_path=proposed_path,
            confidence=0.95,
            status=status.value,
            approved_sha256=approved_content(file_id, status.value),
        )
    )
    await session.commit()
    return proposal_id


async def _row(session: AsyncSession, proposal_id: uuid.UUID) -> RenameProposal:
    session.expire_all()
    return (await session.execute(select(RenameProposal).where(RenameProposal.id == proposal_id))).scalar_one()


async def _changed_elsewhere(session: AsyncSession, proposal_id: uuid.UUID, filename: str, folder: str | None) -> None:
    """Another tab, or a re-proposal, rewrites the row after this one loaded it.

    The test session runs inside one outer transaction, where ``now()`` never moves, so the new
    version is written explicitly, as the approve stale-token tests do.
    """
    await session.execute(
        text("UPDATE proposals SET proposed_filename = :f, proposed_path = :p, updated_at = updated_at + interval '1 second' WHERE id = :id"),
        {"f": filename, "p": folder, "id": proposal_id},
    )
    await session.commit()


async def _edit(
    client: AsyncClient, session: AsyncSession, proposal_id: uuid.UUID, filename: str, folder: str, *, version: str | None = None
) -> Response:
    if version is None:
        version = (await _row(session, proposal_id)).updated_at.isoformat()
    return await client.patch(
        f"/proposals/{proposal_id}/edit",
        data={"proposed_filename": filename, "proposed_path": folder, "expected_updated_at": version},
        headers={"HX-Request": "true", "HX-Target": f"rename-row-{proposal_id}"},
    )


# --- one write, both fields ---------------------------------------------------------------------


async def test_saving_changes_the_name_and_the_folder_in_one_write(client: AsyncClient, session: AsyncSession) -> None:
    proposal_id = await _proposal(session)

    response = await _edit(client, session, proposal_id, "Artist - Fixed.flac", "performances/artists/Other")

    assert response.status_code == 200
    row = await _row(session, proposal_id)
    assert (row.proposed_filename, row.proposed_path, row.status) == ("Artist - Fixed.flac", "performances/artists/Other", ProposalStatus.PENDING)
    body = response.text
    assert "/music/performances/artists/Other/Artist - Fixed.flac" in body


@pytest.mark.parametrize(
    ("filename", "folder", "named", "not_named"),
    [
        pytest.param("Artist - Fixed.mp3", "performances/Other", "Filename:", "Folder:", id="bad-name-good-folder"),
        pytest.param("Artist - Fixed.flac", "../elsewhere", "Folder:", "Filename:", id="good-name-bad-folder"),
        pytest.param("", "performances/Other", "Filename:", "Folder:", id="empty-name"),
    ],
)
async def test_if_either_field_is_invalid_neither_is_written_and_the_error_names_the_field(
    client: AsyncClient, session: AsyncSession, filename: str, folder: str, named: str, not_named: str
) -> None:
    proposal_id = await _proposal(session)
    before = await _row(session, proposal_id)
    snapshot = (before.proposed_filename, before.proposed_path, before.updated_at)

    response = await _edit(client, session, proposal_id, filename, folder)

    assert response.status_code == 400
    payload = response.json()
    assert payload["detail"].startswith(named)
    assert not_named not in payload["detail"]
    assert set(payload["fields"]) == {"filename" if named == "Filename:" else "folder"}
    after = await _row(session, proposal_id)
    assert (after.proposed_filename, after.proposed_path, after.updated_at) == snapshot


async def test_both_fields_invalid_names_both(client: AsyncClient, session: AsyncSession) -> None:
    proposal_id = await _proposal(session)

    response = await _edit(client, session, proposal_id, ".hidden.flac", "/etc/cron.d")

    assert response.status_code == 400
    payload = response.json()
    assert payload["detail"].startswith("Filename: ")
    assert " Folder: " in payload["detail"]
    assert "starts with a dot" in payload["fields"]["filename"]
    assert "is absolute" in payload["fields"]["folder"]


@pytest.mark.parametrize(
    ("folder", "named"),
    [
        pytest.param("/etc/cron.d", "is absolute", id="absolute"),
        pytest.param("///", "is absolute", id="only-slashes"),
        pytest.param("music/../../elsewhere", "contains '..'", id="parent"),
        pytest.param(".phaze-quarantine/x", "which phaze reserves for itself", id="quarantine"),
        pytest.param("archive/.phaze-staging", "which phaze reserves for itself", id="phaze-prefixed"),
    ],
)
async def test_forbidden_folders_are_refused_through_the_destination_validator(
    client: AsyncClient, session: AsyncSession, folder: str, named: str
) -> None:
    proposal_id = await _proposal(session)
    before = await _row(session, proposal_id)

    response = await _edit(client, session, proposal_id, "Artist - Fixed.flac", folder)

    assert response.status_code == 400
    assert named in response.json()["fields"]["folder"]
    after = await _row(session, proposal_id)
    assert (after.proposed_filename, after.proposed_path) == (before.proposed_filename, before.proposed_path)


async def test_a_folder_loses_trailing_and_doubled_slashes(client: AsyncClient, session: AsyncSession) -> None:
    proposal_id = await _proposal(session)

    assert (await _edit(client, session, proposal_id, "Artist - Live Set.flac", " New Artist//New Event// ")).status_code == 200
    assert (await _row(session, proposal_id)).proposed_path == "New Artist/New Event"


# --- empty folder = rename in place ---------------------------------------------------------------


@pytest.mark.parametrize("folder", ["", "   "])
async def test_an_empty_folder_stores_null_and_the_row_shows_a_rename_in_place(client: AsyncClient, session: AsyncSession, folder: str) -> None:
    proposal_id = await _proposal(session, folder_of_source="in")

    response = await _edit(client, session, proposal_id, "Artist - Live Set.flac", folder)

    assert response.status_code == 200
    assert (await _row(session, proposal_id)).proposed_path is None
    text = BeautifulSoup(response.text, "html.parser").get_text()
    assert "(same folder)" in text
    assert "/music/in/Artist - Live Set.flac" in text


async def test_update_proposal_fields_leaves_the_folder_alone_unless_told_to_clear_it(session: AsyncSession) -> None:
    proposal_id = await _proposal(session, proposed_path="performances/Kept")

    await update_proposal_fields(session, proposal_id, proposed_filename="Renamed.flac", allowed_from=APPROVE_REJECT_FROM)
    assert (await _row(session, proposal_id)).proposed_path == "performances/Kept"

    await update_proposal_fields(session, proposal_id, proposed_path=CLEAR_FIELD, allowed_from=APPROVE_REJECT_FROM)
    assert (await _row(session, proposal_id)).proposed_path is None

    # With no state guard and no version (an internal caller), the write is unconditional.
    written = await update_proposal_fields(session, proposal_id, proposed_path="performances/Restored")
    assert written is not None
    assert written.proposed_path == "performances/Restored"


# --- the row changed since it was loaded ---------------------------------------------------------


async def test_an_edit_against_a_row_changed_since_it_was_loaded_is_refused(client: AsyncClient, session: AsyncSession) -> None:
    proposal_id = await _proposal(session)
    loaded = (await _row(session, proposal_id)).updated_at.isoformat()
    # Another tab saves first; this tab still holds the version it loaded.
    await _changed_elsewhere(session, proposal_id, "Other Tab.flac", "elsewhere")
    after_other_tab = await _row(session, proposal_id)

    response = await _edit(client, session, proposal_id, "Stale Tab.flac", "stale", version=loaded)

    assert response.status_code == 409
    assert "changed since you loaded it" in response.json()["detail"]
    row = await _row(session, proposal_id)
    assert (row.proposed_filename, row.proposed_path, row.updated_at) == (
        after_other_tab.proposed_filename,
        after_other_tab.proposed_path,
        after_other_tab.updated_at,
    )


async def test_an_edit_without_the_loaded_version_is_refused(client: AsyncClient, session: AsyncSession) -> None:
    proposal_id = await _proposal(session)

    response = await client.patch(f"/proposals/{proposal_id}/edit", data={"proposed_filename": "X.flac", "proposed_path": ""})

    assert response.status_code == 400
    assert (await _row(session, proposal_id)).proposed_filename == "Artist - Live Set.flac"


@pytest.mark.parametrize(("sent", "missing"), [({"proposed_filename": "X.flac"}, "folder"), ({"proposed_path": "elsewhere"}, "filename")])
async def test_a_field_left_out_is_refused_rather_than_cleared(
    client: AsyncClient, session: AsyncSession, sent: dict[str, str], missing: str
) -> None:
    """Only a folder sent EMPTY means rename in place; a client that leaves the field out does not clear it."""
    proposal_id = await _proposal(session)
    version = (await _row(session, proposal_id)).updated_at.isoformat()

    response = await client.patch(f"/proposals/{proposal_id}/edit", data={**sent, "expected_updated_at": version})

    assert response.status_code == 400
    assert set(response.json()["fields"]) == {missing}
    row = await _row(session, proposal_id)
    assert (row.proposed_filename, row.proposed_path) == ("Artist - Live Set.flac", "performances/artists/Artist")


async def test_a_second_value_for_a_field_is_refused_rather_than_picked(client: AsyncClient, session: AsyncSession) -> None:
    """A second ``proposed_filename`` would be another row's input; the route refuses instead of saving whichever came last."""
    proposal_id = await _proposal(session)
    version = (await _row(session, proposal_id)).updated_at.isoformat()
    body = urlencode(
        [("proposed_filename", "Mine.flac"), ("proposed_filename", "Other Row.flac"), ("proposed_path", ""), ("expected_updated_at", version)]
    )

    response = await client.patch(f"/proposals/{proposal_id}/edit", content=body, headers={"Content-Type": "application/x-www-form-urlencoded"})

    assert response.status_code == 400
    assert response.json()["fields"] == {"filename": "Filename was sent more than once."}
    assert (await _row(session, proposal_id)).proposed_filename == "Artist - Live Set.flac"


async def test_stale_not_editable_and_gone_are_three_different_answers(client: AsyncClient, session: AsyncSession) -> None:
    approved = await _proposal(session, status=ProposalStatus.APPROVED)

    not_editable = await _edit(client, session, approved, "X.flac", "")
    gone = await _edit(client, session, uuid.uuid4(), "X.flac", "", version="2026-01-01T00:00:00+00:00")

    assert not_editable.status_code == 409
    assert not_editable.json()["detail"] == "edit refused: proposal is approved, only PENDING rows are editable"
    assert gone.status_code == 404


async def test_the_stale_guard_is_part_of_the_update_itself(session: AsyncSession) -> None:
    """The token is checked by the UPDATE's WHERE clause, so a stale write changes nothing even without the route."""
    proposal_id = await _proposal(session)
    loaded = (await _row(session, proposal_id)).updated_at
    await _changed_elsewhere(session, proposal_id, "First.flac", None)

    with pytest.raises(ProposalStaleWriteError):
        await update_proposal_fields(
            session, proposal_id, proposed_filename="Second.flac", allowed_from=APPROVE_REJECT_FROM, expected_updated_at=loaded
        )
    assert (await _row(session, proposal_id)).proposed_filename == "First.flac"

    current = (await _row(session, proposal_id)).updated_at
    saved = await update_proposal_fields(
        session, proposal_id, proposed_filename="Third.flac", allowed_from=APPROVE_REJECT_FROM, expected_updated_at=current
    )
    assert saved is not None
    assert saved.proposed_filename == "Third.flac"


async def test_edit_then_edit_then_approve_uses_the_tokens_each_response_carries(client: AsyncClient, session: AsyncSession) -> None:
    """Each saved row carries its new version and digest, so the next Save and the Approve after it go through."""
    proposal_id = await _proposal(session)

    first = await _edit(client, session, proposal_id, "Artist - One.flac", "performances/One")
    first_soup = BeautifulSoup(first.text, "html.parser")
    # phaze-jep00: the row carries its version once (hx-vals on the row root), which SAVE EDIT and every other button inherit.
    save_vals = first_soup.select_one(f"#rename-row-{proposal_id}")["hx-vals"]

    second_token = json.loads(str(save_vals))["expected_updated_at"]
    second = await _edit(client, session, proposal_id, "Artist - Two.flac", "performances/Two", version=second_token)
    assert second.status_code == 200

    second_soup = BeautifulSoup(second.text, "html.parser")
    approve_vals = {
        **json.loads(str(second_soup.select_one(f"#rename-row-{proposal_id}")["hx-vals"])),
        **json.loads(str(second_soup.select_one("[data-review-action=approve]")["hx-vals"])),
    }
    row = await _row(session, proposal_id)
    assert approve_vals["expected_updated_at"] == row.updated_at.isoformat()
    approved = await client.patch(f"/proposals/{proposal_id}/approve", data=approve_vals)
    assert approved.status_code == 200
    row = await _row(session, proposal_id)
    assert (row.status, row.proposed_filename, row.proposed_path) == (ProposalStatus.APPROVED, "Artist - Two.flac", "performances/Two")


# --- collisions show on the row --------------------------------------------------------------------


async def test_an_edit_that_creates_a_collision_shows_the_conflict_on_the_row(client: AsyncClient, session: AsyncSession) -> None:
    await _proposal(session, proposed_filename="Taken.flac", proposed_path="performances/Taken")
    proposal_id = await _proposal(session)

    response = await _edit(client, session, proposal_id, "Taken.flac", "performances/Taken")

    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    assert "Conflict:" in soup.get_text()
    assert soup.select_one("[data-review-action=approve]") is None


async def test_an_edit_to_rename_in_place_that_collides_shows_the_conflict(client: AsyncClient, session: AsyncSession) -> None:
    """Two files in one folder, both renamed in place to the same name: the NULL-folder half of the collision key."""
    await _proposal(session, folder_of_source="in", proposed_filename="Same.flac", proposed_path=None)
    proposal_id = await _proposal(session, folder_of_source="in")

    response = await _edit(client, session, proposal_id, "Same.flac", "")

    assert "Conflict:" in BeautifulSoup(response.text, "html.parser").get_text()


async def test_an_edit_that_clears_a_collision_drops_the_conflict(client: AsyncClient, session: AsyncSession) -> None:
    await _proposal(session, proposed_filename="Taken.flac", proposed_path="performances/Taken")
    proposal_id = await _proposal(session, proposed_filename="Taken.flac", proposed_path="performances/Taken")
    assert str(proposal_id) in await get_review_collision_ids(session)

    response = await _edit(client, session, proposal_id, "Taken.flac", "performances/Free")

    soup = BeautifulSoup(response.text, "html.parser")
    assert "Conflict:" not in soup.get_text()
    assert soup.select_one("[data-review-action=approve]") is not None


async def test_the_row_scoped_collision_check_agrees_with_the_list(session: AsyncSession) -> None:
    """``review_collides`` is the list's rule asked about one row, not a second rule."""
    a = await _proposal(session, proposed_filename="Taken.flac", proposed_path="performances/Taken")
    b = await _proposal(session, proposed_filename="Taken.flac", proposed_path="performances/Taken")
    c = await _proposal(session, folder_of_source="in", proposed_filename="Same.flac", proposed_path=None)
    d = await _proposal(session, folder_of_source="in", proposed_filename="Same.flac", proposed_path=None)
    e = await _proposal(session, folder_of_source="other", proposed_filename="Same.flac", proposed_path=None)
    f = await _proposal(session, proposed_filename="Taken.flac", proposed_path="performances/Taken", status=ProposalStatus.REJECTED)
    g = await _proposal(session, proposed_filename="Alone.flac", proposed_path="performances/Alone")

    listed = await get_review_collision_ids(session)
    for proposal_id in (a, b, c, d, e, f, g):
        assert await review_collides(session, proposal_id) is (str(proposal_id) in listed), proposal_id
    assert await review_collides(session, uuid.uuid4()) is False


# --- the page render prefills both inputs --------------------------------------------------------------


async def test_the_page_prefills_the_name_and_the_relative_folder_with_the_scan_root_as_fixed_text(
    client: AsyncClient, session: AsyncSession
) -> None:
    proposal_id = await _proposal(session, proposed_filename="Artist - Live Set.flac", proposed_path="performances/artists/Artist")

    page = await client.get("/s/rename", headers={"HX-Request": "true"})

    soup = BeautifulSoup(page.text, "html.parser")
    row = soup.select_one(f"#rename-row-{proposal_id}")
    assert row is not None
    x_data = str(row["x-data"])
    # The attribute is single-quoted: a raw apostrophe anywhere in it cuts it short and Alpine never starts.
    assert x_data.startswith("reviewRow(") and x_data.rstrip().endswith("})"), "the row's x-data was cut short by a raw apostrophe"
    config = json.loads(x_data[len("reviewRow(") : -1])
    # phaze-jep00: Edit's controls are the list's one copy (<template id="review-row-edit">), cloned into the row; the
    # row's config says what they open with, and the scan root they show as fixed text.
    assert (config["name"], config["folder"], config["root"]) == ("Artist - Live Set.flac", "performances/artists/Artist", "/music")
    controls = soup.select_one("template#review-row-edit")
    assert controls is not None and "data-edit-root" in str(controls)
    assert "discardEdit()" in str(controls)
    digest = proposal_review_digest(await _row_with_file(session, proposal_id))
    assert digest in page.text


async def _row_with_file(session: AsyncSession, proposal_id: uuid.UUID) -> RenameProposal:
    from sqlalchemy.orm import selectinload

    session.expire_all()
    return (
        await session.execute(select(RenameProposal).options(selectinload(RenameProposal.file)).where(RenameProposal.id == proposal_id))
    ).scalar_one()
