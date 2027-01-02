"""phaze-vecbf: the destination validator at every boundary a proposal crosses.

Review R1 F6: a real task moved ``live_set.flac`` to "Artist - Live Set.mp3" and ``other.ogg`` to
"sub/dir/Artist - Other" and reported success; the extension rule lived only in the LLM prompt.
Review R5 F3: ``PATCH /proposals/{id}/edit`` accepted a 300-character name, a 270-byte CJK name,
``.exe``, no extension, a leading dot, SMB-illegal characters and folder ``.phaze-quarantine/x``.

Operator decisions (epic phaze-9sftf, 2026-12-14): "Match or alias" for the extension, and "Block
at approve" for rows already stored -- they stay, show their violation, and cannot be approved or
dispatched. Every test here runs against real PostgreSQL; the agent test runs on a real directory.
"""

from __future__ import annotations

import html
from pathlib import Path
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
import uuid

from bs4 import BeautifulSoup
import pytest
import pytest_asyncio
from sqlalchemy import select, text

from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.agent_tasks import ExecuteBatchProposalItem
from phaze.services import execution_dispatch
from phaze.services.destination_audit import audit_destinations
from phaze.services.destination_validation import InvalidDestinationError
from phaze.services.execution_dispatch import claim_approved_proposals, get_approved_proposals_grouped_by_agent
from phaze.services.proposal import store_proposals
from phaze.services.proposal_parsing import BatchProposalResponse, FileProposalResponse
from phaze.services.proposal_persistence import DESTINATION_VIOLATIONS_KEY, store_proposals as store_proposals_with
from phaze.services.proposal_queries import ProposalReviewToken, bulk_approve_selected_with_tokens, preview_bulk_approval_page, proposal_review_digest
from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives
from tests._approved_content import approved_content
from tests._execute_capability import execute_capable_status
from tests._review_tokens import reviewed_form


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


@pytest_asyncio.fixture(autouse=True)
async def _agent(session: AsyncSession) -> None:
    """The live agent every seeded file belongs to (``files.agent_id`` is a foreign key)."""
    session.add(Agent(id="agent-a", name="agent-a", scan_roots=["/music"], last_status=execute_capable_status()))
    await session.commit()


async def _file(session: AsyncSession, name: str, *, agent_id: str = "agent-a") -> uuid.UUID:
    file_id = uuid.uuid4()
    session.add(
        FileRecord(
            id=file_id,
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/music/in/{name}",
            original_filename=name,
            current_path=f"/music/in/{name}",
            file_type=name.rsplit(".", 1)[-1],
            file_size=1_000,
            agent_id=agent_id,
        )
    )
    await session.flush()
    return file_id


async def _proposal(
    session: AsyncSession,
    *,
    source: str = "live_set.flac",
    proposed_filename: str = "Artist - Live Set.flac",
    proposed_path: str | None = "performances/artists/Artist",
    status: ProposalStatus = ProposalStatus.PENDING,
    confidence: float = 0.95,
    agent_id: str = "agent-a",
) -> SimpleNamespace:
    """Seed a file + proposal straight into the table, the way a row stored before the rules existed looks."""
    file_id = await _file(session, f"{uuid.uuid4().hex[:6]}-{source}", agent_id=agent_id)
    proposal = RenameProposal(
        id=uuid.uuid4(),
        file_id=file_id,
        proposed_filename=proposed_filename,
        proposed_path=proposed_path,
        confidence=confidence,
        status=status.value,
        approved_sha256=approved_content(file_id, status.value),
    )
    session.add(proposal)
    await session.commit()
    return SimpleNamespace(id=proposal.id, file_id=file_id)


async def _row(session: AsyncSession, proposal_id: uuid.UUID) -> RenameProposal:
    session.expire_all()
    return (await session.execute(select(RenameProposal).where(RenameProposal.id == proposal_id))).scalar_one()


async def _edit_form(session: AsyncSession, proposal_id: uuid.UUID, *, filename: str | None = None, folder: str | None = None) -> dict[str, str]:
    """The Save form (phaze-ijym2): both fields, the unedited one as stored, and the version the row was loaded at."""
    row = await _row(session, proposal_id)
    return {
        "proposed_filename": row.proposed_filename if filename is None else filename,
        "proposed_path": (row.proposed_path or "") if folder is None else folder,
        "expected_updated_at": row.updated_at.isoformat(),
    }


async def _token(session: AsyncSession, proposal_id: uuid.UUID) -> ProposalReviewToken:
    from sqlalchemy.orm import selectinload

    session.expire_all()
    row = (
        await session.execute(select(RenameProposal).options(selectinload(RenameProposal.file)).where(RenameProposal.id == proposal_id))
    ).scalar_one()
    return ProposalReviewToken(row.id, row.updated_at, proposal_review_digest(row))


# --- store: the LLM persistence path ----------------------------------------------------------


async def test_the_llm_path_stores_an_invalid_proposal_unaltered_and_flagged_and_it_is_not_approvable(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Review R1 F6's two proposals, through ``store_proposals``: stored as written, flagged, blocked."""
    flac = await _file(session, "live_set.flac")
    ogg = await _file(session, "other.ogg")
    good = await _file(session, "good.mp3")
    await session.commit()
    batch = BatchProposalResponse(
        proposals=[
            FileProposalResponse(file_index=0, proposed_filename="Artist - Live Set.mp3", confidence=0.99, reasoning="r"),
            FileProposalResponse(file_index=1, proposed_filename="sub/dir/Artist - Other", confidence=0.99, reasoning="r"),
            FileProposalResponse(file_index=2, proposed_filename="Artist - Good.mp3", confidence=0.99, reasoning="r", proposed_path="music/Artist"),
        ]
    )

    stored = await store_proposals(session, [str(flac), str(ogg), str(good)], batch, [{}, {}, {}])
    await session.commit()

    assert stored == 3
    rows = {row.file_id: row for row in (await session.execute(select(RenameProposal))).scalars()}
    # Unaltered: the model's own values, never silently "fixed".
    assert rows[flac].proposed_filename == "Artist - Live Set.mp3"
    assert rows[ogg].proposed_filename == "sub/dir/Artist - Other"
    assert rows[flac].status == ProposalStatus.PENDING
    # Flagged with the rules each one broke.
    assert rows[flac].context_used[DESTINATION_VIOLATIONS_KEY] == ["filename.extension_changed"]
    assert rows[ogg].context_used[DESTINATION_VIOLATIONS_KEY] == ["filename.separator", "filename.extension_missing"]
    assert DESTINATION_VIOLATIONS_KEY not in rows[good].context_used

    flac_id, good_id = rows[flac].id, rows[good].id

    # Not approvable: the single approve refuses it, naming the rule.
    flac_row = await _row(session, flac_id)
    response = await client.patch(f"/proposals/{flac_row.id}/approve", data=await reviewed_form(session, flac_row))
    assert response.status_code == 409
    assert "changes the extension to .mp3; it must stay .flac" in response.json()["detail"]
    assert (await _row(session, flac_row.id)).status == ProposalStatus.PENDING
    # ...and bulk approval excludes it while the valid row still goes through.
    applied = await bulk_approve_selected_with_tokens(session, [await _token(session, flac_id), await _token(session, good_id)])
    assert [token.proposal_id for token in applied] == [good_id]


async def test_a_rerun_that_fixes_the_proposal_clears_the_flag(session: AsyncSession) -> None:
    flac = await _file(session, "live_set.flac")
    await session.commit()
    bad = BatchProposalResponse(proposals=[FileProposalResponse(file_index=0, proposed_filename="Live Set.mp3", confidence=0.9, reasoning="r")])
    fixed = BatchProposalResponse(proposals=[FileProposalResponse(file_index=0, proposed_filename="Live Set.flac", confidence=0.9, reasoning="r")])

    await store_proposals(session, [str(flac)], bad, [{}])
    await store_proposals(session, [str(flac)], fixed, [{}])
    await session.commit()

    row = (await session.execute(select(RenameProposal).where(RenameProposal.file_id == flac))).scalar_one()
    assert row.proposed_filename == "Live Set.flac"
    assert DESTINATION_VIOLATIONS_KEY not in row.context_used


# --- edit ---------------------------------------------------------------------------------------


_REVIEW_R5_F3 = [
    pytest.param("filename", "a" * 295 + ".flac", "is 300 bytes", id="300-char-name"),
    pytest.param("filename", "音" * 88 + ".flac", "is 269 bytes", id="cjk-over-budget"),
    pytest.param("filename", "Artist - Set.exe", "changes the extension to .exe", id="exe"),
    pytest.param("filename", "Artist - Set", "has no extension", id="no-extension"),
    pytest.param("filename", ".Artist - Set.flac", "starts with a dot", id="leading-dot"),
    pytest.param("filename", 'Artist: Set? "Live" <1>|*.flac', "Windows clients cannot use over SMB", id="smb-illegal"),
    pytest.param("filename", "sub/dir/Artist.flac", "contains '/'", id="slash"),
    pytest.param("path", ".phaze-quarantine/x", "which phaze reserves for itself", id="quarantine-folder"),
    pytest.param("path", "/etc/cron.d", "is absolute", id="absolute-folder"),
    pytest.param("path", "music/../../elsewhere", "contains '..'", id="parent-folder"),
]


@pytest.mark.parametrize(("facet", "value", "named"), _REVIEW_R5_F3)
async def test_edit_refuses_each_invalid_value_with_the_named_violation(
    client: AsyncClient, session: AsyncSession, facet: str, value: str, named: str
) -> None:
    proposal = await _proposal(session)
    before = await _row(session, proposal.id)
    snapshot = (before.proposed_filename, before.proposed_path, before.updated_at)

    form = await _edit_form(session, proposal.id, **({"filename": value} if facet == "filename" else {"folder": value}))
    response = await client.patch(f"/proposals/{proposal.id}/edit", data=form)

    assert response.status_code == 400
    assert named in response.json()["fields"]["filename" if facet == "filename" else "folder"]
    after = await _row(session, proposal.id)
    assert (after.proposed_filename, after.proposed_path, after.updated_at) == snapshot


async def test_edit_accepts_a_case_only_extension_change_and_an_alias(client: AsyncClient, session: AsyncSession) -> None:
    flac = await _proposal(session)
    jpeg = await _proposal(session, source="cover.jpeg", proposed_filename="Cover.jpeg")

    flac_form = await _edit_form(session, flac.id, filename="Artist - Live Set.FLAC")
    jpeg_form = await _edit_form(session, jpeg.id, filename="Cover.jpg")
    assert (await client.patch(f"/proposals/{flac.id}/edit", data=flac_form)).status_code == 200
    assert (await client.patch(f"/proposals/{jpeg.id}/edit", data=jpeg_form)).status_code == 200
    assert (await _row(session, flac.id)).proposed_filename == "Artist - Live Set.FLAC"
    assert (await _row(session, jpeg.id)).proposed_filename == "Cover.jpg"


async def test_edit_repairs_an_invalid_stored_row_in_one_save(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-ijym2: Save checks the name AND the folder, so a stored row breaking both is repaired in one save.

    Fixing only the name while the stored folder still breaks a rule is refused, naming the folder: an edit is
    written whole or not at all.
    """
    proposal = await _proposal(session, proposed_filename="Live.mp3", proposed_path=".phaze-quarantine/x")

    name_only = await client.patch(f"/proposals/{proposal.id}/edit", data=await _edit_form(session, proposal.id, filename="Live.flac"))
    assert name_only.status_code == 400
    assert set(name_only.json()["fields"]) == {"folder"}
    assert (await _row(session, proposal.id)).proposed_filename == "Live.mp3"
    form = await _edit_form(session, proposal.id, filename="Live.flac", folder="performances/artists/Artist")
    fixed = await client.patch(f"/proposals/{proposal.id}/edit", data=form)
    assert fixed.status_code == 200
    assert "Blocked:" not in fixed.text

    row = await _row(session, proposal.id)
    response = await client.patch(f"/proposals/{proposal.id}/approve", data=await reviewed_form(session, row))
    assert response.status_code == 200
    assert (await _row(session, proposal.id)).status == ProposalStatus.APPROVED


async def test_edit_of_a_missing_proposal_is_404(client: AsyncClient) -> None:
    form = {"proposed_filename": "x.flac", "proposed_path": "", "expected_updated_at": "2026-01-01T00:00:00+00:00"}
    response = await client.patch(f"/proposals/{uuid.uuid4()}/edit", data=form)
    assert response.status_code == 404


# --- approve ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("proposed_filename", "proposed_path", "named"),
    [
        ("Artist - Live Set.mp3", "music/Artist", "it must stay .flac"),
        ("Artist - Live Set.flac", ".phaze-quarantine/x", "which phaze reserves for itself"),
        ("Artist - Live Set.flac", "/etc/cron.d", "is absolute"),
    ],
    ids=["extension", "quarantine", "absolute"],
)
async def test_approve_refuses_an_invalid_stored_row_with_the_named_violation(
    client: AsyncClient, session: AsyncSession, proposed_filename: str, proposed_path: str, named: str
) -> None:
    proposal = await _proposal(session, proposed_filename=proposed_filename, proposed_path=proposed_path)
    row = await _row(session, proposal.id)

    response = await client.patch(f"/proposals/{proposal.id}/approve", data=await reviewed_form(session, row))

    assert response.status_code == 409
    assert named in response.json()["detail"]
    assert "Edit the proposal first" in response.json()["detail"]
    assert (await _row(session, proposal.id)).status == ProposalStatus.PENDING


async def test_approve_of_a_missing_proposal_is_404(client: AsyncClient) -> None:
    response = await client.patch(
        f"/proposals/{uuid.uuid4()}/approve", data={"expected_updated_at": "2026-01-01T00:00:00+00:00", "content_digest": "0" * 64}
    )
    assert response.status_code == 404


async def test_bulk_approval_preview_and_write_exclude_an_invalid_row(client: AsyncClient, session: AsyncSession) -> None:
    valid = await _proposal(session)
    invalid = await _proposal(session, proposed_filename="Artist - Live Set.mp3")

    preview = await preview_bulk_approval_page(session, None)
    assert [proposal.id for proposal in preview.proposals] == [valid.id]

    body = (await client.get("/s/rename")).text
    tokens = [html.unescape(token) for token in re.findall(r'<input(?=[^>]*name="review_tokens")(?=[^>]*value="([^"]+)")[^>]*>', body)]
    response = await client.patch("/proposals/bulk", data={"action": "approve_eligible", "review_tokens": tokens})
    assert response.status_code == 200
    assert (await _row(session, valid.id)).status == ProposalStatus.APPROVED
    assert (await _row(session, invalid.id)).status == ProposalStatus.PENDING


async def test_an_invalid_row_renders_its_violation_and_is_excluded_from_bulk_approval(client: AsyncClient, session: AsyncSession) -> None:
    invalid = await _proposal(session, proposed_filename="Artist - Live Set.mp3")

    body = (await client.get("/s/rename")).text

    row_start = body.index(f'id="rename-row-{invalid.id}"')
    checkbox = body[body.rindex("<input", 0, row_start) : row_start]
    assert "disabled" in checkbox, "the row's bulk checkbox must be disabled"
    row = body[row_start : row_start + 20_000]
    assert "data-destination-violations" in row
    assert "Blocked: The file name changes the extension to .mp3; it must stay .flac." in html.unescape(row)
    assert "Excluded: the proposed name or folder breaks a rule; edit it before approving." in row
    assert f'hx-patch="/proposals/{invalid.id}/approve' not in row


async def test_an_approved_row_stored_before_the_rules_shows_its_violation(client: AsyncClient, session: AsyncSession) -> None:
    """ "Block at approve": an existing APPROVED row stays approved, but the Approved tab says why it will not dispatch."""
    invalid = await _proposal(session, proposed_filename="Artist - Live Set.mp3", status=ProposalStatus.APPROVED)

    body = html.unescape((await client.get("/s/rename?status=approved")).text)

    assert f'id="rename-row-{invalid.id}"' in body
    assert "Blocked: The file name changes the extension to .mp3; it must stay .flac." in body


async def test_a_terminal_row_is_not_judged(session: AsyncSession) -> None:
    from sqlalchemy.orm import selectinload

    from phaze.services.review_changes import destination_violation_messages

    executed = await _proposal(session, proposed_filename="Artist - Live Set.mp3", status=ProposalStatus.EXECUTED)
    row = (
        await session.execute(select(RenameProposal).options(selectinload(RenameProposal.file)).where(RenameProposal.id == executed.id))
    ).scalar_one()
    assert destination_violation_messages(row) == []


async def test_the_row_swap_after_approve_has_no_approve_button_for_an_invalid_row(client: AsyncClient, session: AsyncSession) -> None:
    """An undo of a row stored before the rules re-renders it with its violation and without Approve."""
    invalid = await _proposal(session, proposed_filename="Artist - Live Set.mp3", status=ProposalStatus.APPROVED)
    row = await _row(session, invalid.id)

    response = await client.patch(
        f"/proposals/{invalid.id}/undo",
        data=await reviewed_form(session, row),
        headers={"HX-Target": f"rename-row-{invalid.id}"},
    )

    assert response.status_code == 200
    assert "Blocked: The file name changes the extension" in html.unescape(response.text)
    assert f'hx-patch="/proposals/{invalid.id}/approve' not in response.text
    assert "Excluded: the proposed name or folder breaks a rule" in response.text


# --- dispatch -----------------------------------------------------------------------------------


async def test_dispatch_leaves_an_invalid_approved_row_unclaimed_and_logs_the_rule(session: AsyncSession, caplog: pytest.LogCaptureFixture) -> None:
    valid = await _proposal(session, status=ProposalStatus.APPROVED)
    invalid = await _proposal(session, proposed_filename="Artist - Live Set.mp3", proposed_path="/etc/cron.d", status=ProposalStatus.APPROVED)
    before = await _row(session, invalid.id)
    invalid_snapshot = (before.status, before.exec_batch_id, before.updated_at)

    preflight = await get_approved_proposals_grouped_by_agent(session)
    batch_id = uuid.uuid4()
    with caplog.at_level("WARNING"):
        groups = await claim_approved_proposals(session, batch_id)
    await session.commit()

    assert {item.proposal_id for items in preflight.values() for item in items} == {valid.id}
    assert {item.proposal_id for items in groups.values() for item in items} == {valid.id}
    assert (await _row(session, valid.id)).status == ProposalStatus.EXECUTING
    after = await _row(session, invalid.id)
    assert (after.status, after.exec_batch_id, after.updated_at) == invalid_snapshot
    logged = caplog.text
    assert str(invalid.id) in logged
    assert "filename.extension_changed" in logged
    assert "path.absolute" in logged


async def test_dispatch_puts_back_a_row_that_broke_a_rule_between_the_read_and_the_claim(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim validates what it returned too: a row rewritten after the pre-read never ships."""
    valid = await _proposal(session, status=ProposalStatus.APPROVED)
    late = await _proposal(session, proposed_filename="Artist - Live Set.mp3", status=ProposalStatus.APPROVED)

    async def _nothing_invalid_yet(_session: AsyncSession) -> dict[uuid.UUID, Any]:
        return {}

    monkeypatch.setattr(execution_dispatch, "_invalid_approved_ids", _nothing_invalid_yet)
    batch_id = uuid.uuid4()
    groups = await claim_approved_proposals(session, batch_id)
    await session.commit()

    assert {item.proposal_id for items in groups.values() for item in items} == {valid.id}
    row = await _row(session, late.id)
    assert row.status == ProposalStatus.APPROVED
    assert row.exec_batch_id is None


# --- agent --------------------------------------------------------------------------------------


def _item(proposed_path: str, proposed_filename: str = "Artist - Set.flac") -> ExecuteBatchProposalItem:
    return ExecuteBatchProposalItem(
        proposal_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        source_path="unused",
        proposed_path=proposed_path,
        proposed_filename=proposed_filename,
        sha256_hash=None,
    )


@pytest.mark.parametrize(
    ("proposed_path", "code"),
    [
        pytest.param("ABSOLUTE", "path.absolute", id="absolute"),
        pytest.param("../root-b/stolen", "path.parent_component", id="escapes-into-another-scan-root"),
        pytest.param("music/../..", "path.parent_component", id="escapes-above-the-root"),
        pytest.param(".phaze-quarantine/x", "path.reserved_folder", id="quarantine"),
    ],
)
def test_resolve_destination_on_the_agent_refuses_an_absolute_or_escaping_folder(tmp_path: Path, proposed_path: str, code: str) -> None:
    root_a, root_b = tmp_path / "root-a", tmp_path / "root-b"
    (root_a / "in").mkdir(parents=True)
    root_b.mkdir()
    original = root_a / "in" / "set.flac"
    original.write_bytes(b"set")
    folder = str(root_b / "stolen") if proposed_path == "ABSOLUTE" else proposed_path

    with pytest.raises(InvalidDestinationError) as caught:
        LocalFilesystemPrimitives().resolve_destination(_item(folder), original, root_a, [str(root_a), str(root_b)])

    assert [violation.code for violation in caught.value.violations] == [code]
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == ["root-a", "root-a/in", "root-a/in/set.flac", "root-b"]


def test_resolve_destination_on_the_agent_refuses_a_changed_extension(tmp_path: Path) -> None:
    """Review R1 F6 at the last boundary: live_set.flac is never moved to a .mp3 name."""
    original = tmp_path / "in" / "live_set.flac"
    original.parent.mkdir()
    original.write_bytes(b"set")

    with pytest.raises(InvalidDestinationError, match=r"it must stay \.flac"):
        LocalFilesystemPrimitives().resolve_destination(_item("Clean", "Artist - Live Set.mp3"), original, tmp_path, [str(tmp_path)])


def test_resolve_destination_on_the_agent_accepts_a_valid_destination(tmp_path: Path) -> None:
    original = tmp_path / "in" / "live_set.flac"
    original.parent.mkdir()
    original.write_bytes(b"set")

    resolved = LocalFilesystemPrimitives().resolve_destination(_item("performances/Artist"), original, tmp_path, [str(tmp_path)])

    assert resolved == (tmp_path / "performances" / "Artist" / "Artist - Set.flac").resolve()


# --- hidden direction characters and stray spaces (phaze-0l2m7, review R1 F9) ---------------------

RLO = "\u202e"


async def test_an_ai_proposal_with_a_bidi_control_is_stored_blocked_and_the_operator_corrects_it_in_the_edit(
    client: AsyncClient, session: AsyncSession
) -> None:
    """What the operator sees: the row says "Blocked" and names U+202E; it cannot be approved; a clean edit unblocks it."""
    file_id = await _file(session, "live_set.flac")
    await session.commit()
    name = f"Artist - Live Set{RLO}cala.flac"
    batch = BatchProposalResponse(proposals=[FileProposalResponse(file_index=0, proposed_filename=name, confidence=0.99, reasoning="r")])

    await store_proposals(session, [str(file_id)], batch, [{}])
    await session.commit()

    row = (await session.execute(select(RenameProposal).where(RenameProposal.file_id == file_id))).scalar_one()
    assert row.proposed_filename == name  # stored as the model wrote it, never silently fixed
    assert row.context_used[DESTINATION_VIOLATIONS_KEY] == ["filename.bidi_control"]
    body = html.unescape((await client.get("/s/rename")).text)
    assert f'id="rename-row-{row.id}"' in body
    assert "Blocked: The file name contains a hidden text-direction character (U+202E)" in body
    approve = await client.patch(f"/proposals/{row.id}/approve", data=await reviewed_form(session, row))
    assert approve.status_code == 409
    assert "U+202E" in approve.json()["detail"]
    same_name = await client.patch(f"/proposals/{row.id}/edit", data=await _edit_form(session, row.id))
    assert same_name.status_code == 400
    assert "U+202E" in same_name.json()["fields"]["filename"]

    fixed = await client.patch(f"/proposals/{row.id}/edit", data=await _edit_form(session, row.id, filename="Artist - Live Set.flac"))

    assert fixed.status_code == 200
    assert "Blocked:" not in fixed.text
    approved = await client.patch(f"/proposals/{row.id}/approve", data=await reviewed_form(session, row.id))
    assert approved.status_code == 200


async def test_an_ai_proposal_is_trimmed_around_the_name_and_every_folder_part_before_it_is_stored(session: AsyncSession) -> None:
    file_id = await _file(session, "live_set.flac")
    await session.commit()
    batch = BatchProposalResponse(
        proposals=[
            FileProposalResponse(
                file_index=0, proposed_filename=" Artist - Live Set.flac ", confidence=0.99, reasoning="r", proposed_path=" music / The Artist /Live "
            )
        ]
    )

    await store_proposals(session, [str(file_id)], batch, [{}])
    await session.commit()

    row = (await session.execute(select(RenameProposal).where(RenameProposal.file_id == file_id))).scalar_one()
    assert (row.proposed_filename, row.proposed_path) == ("Artist - Live Set.flac", "music/The Artist/Live")
    assert DESTINATION_VIOLATIONS_KEY not in row.context_used


async def test_an_edit_is_trimmed_in_every_folder_part_and_the_name_before_it_is_stored(client: AsyncClient, session: AsyncSession) -> None:
    proposal = await _proposal(session)
    form = await _edit_form(session, proposal.id, filename="  Artist - Set.flac ", folder=" music/ The Artist /Live Sets/ ")

    response = await client.patch(f"/proposals/{proposal.id}/edit", data=form)

    assert response.status_code == 200
    row = await _row(session, proposal.id)
    assert (row.proposed_filename, row.proposed_path) == ("Artist - Set.flac", "music/The Artist/Live Sets")


async def test_approval_refuses_a_stored_leading_space_and_never_trims_it(client: AsyncClient, session: AsyncSession) -> None:
    """The operator approves the exact path shown: approve refuses, it does not rewrite the stored value."""
    proposal = await _proposal(session, proposed_path="music/ Artist")
    row = await _row(session, proposal.id)

    response = await client.patch(f"/proposals/{proposal.id}/approve", data=await reviewed_form(session, row))

    assert response.status_code == 409
    assert "starts with a space" in response.json()["detail"]
    after = await _row(session, proposal.id)
    assert (after.status, after.proposed_path) == (ProposalStatus.PENDING, "music/ Artist")


async def test_a_row_approved_before_the_rule_is_blocked_in_the_approved_tab_and_not_dispatched(client: AsyncClient, session: AsyncSession) -> None:
    """A row approved with U+202E in its name stays approved and untouched; the Approved tab and Execute say why."""
    old = await _proposal(session, proposed_filename=f"Artist{RLO}cala.flac", status=ProposalStatus.APPROVED)
    before = await _row(session, old.id)

    body = html.unescape((await client.get("/s/rename?status=approved")).text)
    groups = await claim_approved_proposals(session, uuid.uuid4())
    await session.commit()

    assert "Blocked: The file name contains a hidden text-direction character (U+202E)" in body
    assert groups == {}
    after = await _row(session, old.id)
    assert (after.status, after.exec_batch_id, after.updated_at) == (before.status, before.exec_batch_id, before.updated_at)


async def test_a_row_the_agent_refused_fails_with_the_reason_and_review_again_makes_it_fixable(client: AsyncClient, session: AsyncSession) -> None:
    """Older controller, newer agent: the agent refuses with the rule's sentence, the row is FAILED, and Review again -> edit -> approve works."""
    failed = await _proposal(session, proposed_filename=f"Artist{RLO}cala.flac", status=ProposalStatus.FAILED)
    with pytest.raises(InvalidDestinationError) as caught:
        LocalFilesystemPrimitives().resolve_destination(
            _item("music", f"Artist{RLO}cala.flac"), Path("/nonexistent/in/live_set.flac"), Path("/nonexistent"), ["/nonexistent"]
        )
    assert "U+202E" in str(caught.value)
    row = await _row(session, failed.id)

    again = await client.patch(f"/proposals/{failed.id}/review-again", data={"expected_updated_at": row.updated_at.isoformat()})

    assert again.status_code == 200
    assert (await _row(session, failed.id)).status == ProposalStatus.PENDING
    fixed = await client.patch(f"/proposals/{failed.id}/edit", data=await _edit_form(session, failed.id, filename="Artist - Live Set.flac"))
    assert fixed.status_code == 200
    assert (await _row(session, failed.id)).proposed_filename == "Artist - Live Set.flac"


async def test_a_file_whose_current_name_has_a_bidi_control_is_still_movable_to_a_clean_name(tmp_path: Path, session: AsyncSession) -> None:
    """The check is for the NEW path only: the source name is read for its extension and never refused."""
    name = f"Live{RLO}cala.flac"
    original = tmp_path / "in" / name
    original.parent.mkdir()
    original.write_bytes(b"set")
    resolved = LocalFilesystemPrimitives().resolve_destination(_item("music", "Artist - Live Set.flac"), original, tmp_path, [str(tmp_path)])
    assert resolved == (tmp_path / "music" / "Artist - Live Set.flac").resolve()
    # A source keeping the hidden character in the NEW name is still refused.
    with pytest.raises(InvalidDestinationError):
        LocalFilesystemPrimitives().resolve_destination(_item("music", name), original, tmp_path, [str(tmp_path)])

    proposal = await _proposal(session, source=name, status=ProposalStatus.APPROVED)
    groups = await claim_approved_proposals(session, uuid.uuid4())
    await session.commit()

    assert {item.proposal_id for items in groups.values() for item in items} == {proposal.id}
    assert (await _row(session, proposal.id)).status == ProposalStatus.EXECUTING


# --- audit --------------------------------------------------------------------------------------


async def test_the_audit_counts_violating_live_proposals_in_a_read_only_transaction(session: AsyncSession) -> None:
    await _proposal(session)
    await _proposal(session, proposed_filename="Artist - Live Set.mp3")
    await _proposal(session, proposed_filename="x.mp3", proposed_path=".phaze-quarantine/x", status=ProposalStatus.APPROVED)
    await _proposal(session, proposed_filename="Artist - Live Set.mp3", status=ProposalStatus.EXECUTED)  # terminal: not counted
    before = (await session.execute(text("SELECT count(*), max(updated_at) FROM proposals"))).one()
    await session.commit()

    async with session.begin():
        await session.execute(text("SET TRANSACTION READ ONLY"))
        audit = await audit_destinations(session, page_size=2)
        await session.rollback()

    assert audit.total_checked == 3
    assert audit.total_violating == 2
    assert audit.violating == {"pending": 1, "approved": 1}
    assert audit.by_rule == {"filename.extension_changed": 2, "path.reserved_folder": 1}
    lines = audit.as_lines()
    assert "violating: 2" in lines
    assert "  status approved: 1 of 1" in lines
    assert "  rule filename.extension_changed: 2" in lines
    assert (await session.execute(text("SELECT count(*), max(updated_at) FROM proposals"))).one() == before


async def test_the_llm_path_judges_a_proposal_for_an_unknown_file_on_everything_but_the_extension(session: AsyncSession) -> None:
    """A file id with no row (deleted while the model ran) still stores, flagged for every rule it can be judged on."""
    missing = uuid.uuid4()
    batch = BatchProposalResponse(proposals=[FileProposalResponse(file_index=0, proposed_filename=".x.exe", confidence=0.9, reasoning="r")])
    captured: list[dict[str, Any]] = []

    class _Insert:
        def __init__(self, _model: object) -> None:
            self.excluded = SimpleNamespace(proposed_filename=None, proposed_path=None, confidence=None, context_used=None, reason=None)

        def values(self, **row: Any) -> _Insert:
            captured.append(row)
            return self

        def on_conflict_do_update(self, **_kwargs: Any) -> object:
            return select(text("1"))

    await store_proposals_with(session, [str(missing)], batch, [{}], insert_factory=_Insert, clamp_confidence=lambda value: value)

    assert captured[0]["context_used"][DESTINATION_VIOLATIONS_KEY] == ["filename.leading_dot"]


# --- a row deleted between the check and the write ----------------------------------------------


async def test_approve_of_a_row_deleted_after_the_destination_check_is_404(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The destination check reads the row first; the guarded UPDATE can still find it gone, and says 404."""
    from phaze.routers import proposals as proposals_router

    proposal = await _proposal(session)
    row = await _row(session, proposal.id)

    async def _gone(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(proposals_router, "update_proposal_status", _gone)
    response = await client.patch(f"/proposals/{proposal.id}/approve", data=await reviewed_form(session, row))

    assert response.status_code == 404


async def test_edit_of_a_row_deleted_after_the_destination_check_is_404(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from phaze.routers import proposals as proposals_router

    proposal = await _proposal(session)

    async def _gone(*_args: Any, **_kwargs: Any) -> None:
        return None

    form = await _edit_form(session, proposal.id, filename="Artist - Fixed.flac")
    monkeypatch.setattr(proposals_router, "update_proposal_fields", _gone)
    response = await client.patch(f"/proposals/{proposal.id}/edit", data=form)

    assert response.status_code == 404


async def test_an_empty_batch_reads_no_file_paths(session: AsyncSession) -> None:
    """``store_proposals`` with no file ids stores nothing and issues no path lookup."""
    stored = await store_proposals(session, [], BatchProposalResponse(proposals=[]), [])
    assert stored == 0


# --- phaze-1o8sm: the Execute confirm dialog lists what dispatch will actually move ---------------


async def test_the_execute_confirm_dialog_lists_the_files_dispatch_will_claim_and_names_the_skipped_row(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The dialog's list is the claim's selection: the valid rows are named, the invalid one is counted as skipped with its rule."""
    first = await _proposal(
        session, proposed_filename="Artist - First.flac", proposed_path="performances/artists/First", status=ProposalStatus.APPROVED
    )
    second = await _proposal(session, proposed_filename="Artist - Second.flac", proposed_path=None, status=ProposalStatus.APPROVED)
    invalid = await _proposal(session, proposed_filename="Artist - Wrong.mp3", status=ProposalStatus.APPROVED)

    body = (await client.get("/s/apply", headers={"HX-Request": "true"})).text
    soup = BeautifulSoup(body, "html.parser")
    dialog = soup.select_one("dialog#apply-confirm")
    assert dialog is not None
    listed = [li.get_text(" ", strip=True) for li in dialog.select("[data-execute-file]")]
    skipped = [li.get_text(" ", strip=True) for li in dialog.select("[data-execute-skipped-file]")]

    # Each listed row names where the file is now and where it is going.
    assert len(listed) == 2
    assert any("/music/in/" in row and "-live_set.flac → /music/performances/artists/First/Artist - First.flac" in row for row in listed)
    # The destination names its owning scan root (phaze-9sftf.5); an in-place rename stays in the source's own directory.
    assert any("→ /music/in/Artist - Second.flac" in row for row in listed)
    # The invalid row is not listed as moving; it is counted as skipped, with the rule's own sentence.
    assert "Artist - Wrong.mp3" not in " ".join(listed)
    assert "Will not move: 1 approved operation" in dialog.get_text(" ", strip=True)
    assert len(skipped) == 1
    assert "must stay .flac" in skipped[0]
    assert "Execute 2 approved operations?" in dialog.get_text(" ", strip=True)

    # ...and that list is what the claim then takes: the same two ids, never the invalid one.
    groups = await get_approved_proposals_grouped_by_agent(session)
    assert sorted(item.proposed_filename for items in groups.values() for item in items) == ["Artist - First.flac", "Artist - Second.flac"]
    claimed = await claim_approved_proposals(session, uuid.uuid4())
    await session.commit()
    assert sorted(item.proposed_filename for items in claimed.values() for item in items) == sorted(
        item.proposed_filename for items in groups.values() for item in items
    )
    assert {item.proposal_id for items in claimed.values() for item in items} == {first.id, second.id}
    assert (await _row(session, invalid.id)).status == ProposalStatus.APPROVED


async def test_the_execute_confirm_dialog_lists_the_first_rows_and_counts_the_rest(client: AsyncClient, session: AsyncSession) -> None:
    from phaze.services.execution_preflight import LISTING_CAP

    for index in range(LISTING_CAP + 3):
        await _proposal(session, proposed_filename=f"Artist - Track {index:03d}.flac", status=ProposalStatus.APPROVED)

    body = (await client.get("/s/apply", headers={"HX-Request": "true"})).text
    dialog = BeautifulSoup(body, "html.parser").select_one("dialog#apply-confirm")

    assert dialog is not None
    assert len(dialog.select("[data-execute-file]")) == LISTING_CAP
    assert "and 3 more not listed." in dialog.get_text(" ", strip=True)
    assert f"Execute {LISTING_CAP + 3} approved operations?" in dialog.get_text(" ", strip=True)


async def test_when_every_approved_row_is_invalid_execute_is_blocked_and_says_why(client: AsyncClient, session: AsyncSession) -> None:
    await _proposal(session, proposed_filename="Artist - Wrong.mp3", status=ProposalStatus.APPROVED)

    body = (await client.get("/s/apply", headers={"HX-Request": "true"})).text

    assert "Every approved operation has a destination that breaks the name or folder rules." in body
    assert 'id="apply-confirm"' not in body
