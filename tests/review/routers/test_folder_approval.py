"""Approve this folder (phaze-5wxqa): the dialog lists every file, and the approval is exactly that list.

Operator decision 2026-12-27 (epic phaze-68agn): "Approve this folder" may include names below 90% confidence, because
phaze lists every file and asks once. These tests hold the binding: a signed list, a row that changed or was added after
it, a folder whose name only starts the same, a search that hides rows, a double press, and the 90% path left as it was.
"""

from __future__ import annotations

import base64
from datetime import timedelta
import json
from typing import TYPE_CHECKING
import unicodedata

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import inspect as sa_inspect, select, update

from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.folder_approval import EXPIRED, NOT_CHECKED, OTHER_FOLDER
from phaze.services.review_changes import group_digest
from tests._approved_content import approved_content_of_row
from tests._queue_fakes import install_fake_queues


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import AsyncClient, Response
    from sqlalchemy.ext.asyncio import AsyncSession


FOLDER = "Festival/2023 Tent Two"
VIEW = "status=needs_review&group=folder"


async def _dialog(client: AsyncClient, folder: str = FOLDER, *, query: str = VIEW) -> BeautifulSoup:
    response = await client.get(f"/proposals/folder/preview?{query}&folder={group_digest(folder)}", headers={"HX-Request": "true"})
    assert response.status_code == 200, response.text
    return BeautifulSoup(response.text, "html.parser")


def _form(dialog: BeautifulSoup) -> dict[str, str]:
    form = dialog.select_one("form[data-folder-approve-form]")
    assert form is not None, dialog.get_text(" ", strip=True)
    return {field["name"]: field["value"] for field in form.select("input[type=hidden]")}  # type: ignore[misc]


async def _approve(client: AsyncClient, data: dict[str, str], *, query: str = VIEW) -> Response:
    return await client.patch(f"/proposals/folder/approve?{query}", data=data, headers={"HX-Request": "true", "HX-Target": "changes-workspace-list"})


async def _statuses(session: AsyncSession, *proposals: RenameProposal) -> list[str]:
    ids = [sa_inspect(proposal).identity[0] for proposal in proposals]  # read without loading: the rows may be expired
    session.expire_all()
    rows = dict((await session.execute(select(RenameProposal.id, RenameProposal.status).where(RenameProposal.id.in_(ids)))).all())
    return [rows[proposal_id] for proposal_id in ids]


def _detail(response: Response) -> str:
    return str(response.json()["detail"])


async def test_a_folder_with_rows_below_90_is_approved_after_one_confirm_and_queues_nothing(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    low = await seed_pending_proposal(0.42, original_filename="b-low.mp3", proposed_path=FOLDER, proposed_filename="B.mp3")
    lower = await seed_pending_proposal(0.81, original_filename="c-lower.mp3", proposed_path=FOLDER, proposed_filename="C.mp3")
    high = await seed_pending_proposal(0.97, original_filename="a-high.mp3", proposed_path=FOLDER, proposed_filename="A.mp3")
    elsewhere = await seed_pending_proposal(0.2, original_filename="other.mp3", proposed_path="Elsewhere", proposed_filename="O.mp3")

    ids = sorted(str(p.id) for p in (low, lower, high))
    dialog = await _dialog(client)
    heading = dialog.select_one("[data-folder-heading]").get_text(" ", strip=True)  # type: ignore[union-attr]
    assert heading == "Approve 3 files in this folder? 2 below 90%"
    listed = [li["data-folder-row"] for li in dialog.select("[data-folder-row]")]
    assert listed == [str(high.id), str(low.id), str(lower.id)], "every file, by name"
    assert [li["data-folder-low"] for li in dialog.select("[data-folder-row]")] == ["false", "true", "true"]
    destinations = [el.get_text() for el in dialog.select("[data-folder-destination]")]
    assert destinations == [f"{FOLDER}/A.mp3", f"{FOLDER}/B.mp3", f"{FOLDER}/C.mp3"]
    assert dialog.select_one("form[data-folder-approve-form] button").get_text(strip=True) == "Approve these 3 files"  # type: ignore[union-attr]
    assert await _statuses(session, low, lower, high) == [ProposalStatus.PENDING.value] * 3, "the dialog approves nothing"

    controller, router = install_fake_queues(client)
    response = await _approve(client, _form(dialog))
    assert response.status_code == 200, response.text
    assert f"Approved 3 files in {FOLDER}." in response.text
    assert await _statuses(session, low, lower, high, elsewhere) == [ProposalStatus.APPROVED.value] * 3 + [ProposalStatus.PENDING.value]
    assert controller.captured == [] and router.captures == [], "approving queues no job: Execute moves files"

    # One batch undo for exactly these rows, as for the bulk approve.
    undo = BeautifulSoup(response.text, "html.parser").select_one('form[hx-patch^="/proposals/bulk/undo?"]')
    assert undo is not None
    tokens = [field["value"] for field in undo.select('input[name="review_tokens"]')]
    assert sorted(str(token).split("|")[0] for token in tokens) == ids
    undone = await client.patch("/proposals/bulk/undo?" + VIEW, data={"review_tokens": tokens})
    assert "3 reverted" in undone.text
    assert await _statuses(session, low, lower, high) == [ProposalStatus.PENDING.value] * 3


async def test_a_forged_or_tampered_list_is_refused_and_writes_nothing(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    listed = await seed_pending_proposal(0.5, original_filename="listed.mp3", proposed_path=FOLDER)
    outsider = await seed_pending_proposal(0.3, original_filename="outsider.mp3", proposed_path="Another Folder")
    data = _form(await _dialog(client))
    payload, signature = data["manifest"].split(".")
    decoded = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    decoded["r"].append([outsider.id.hex, 0, "0" * 32])
    forged_payload = base64.urlsafe_b64encode(json.dumps(decoded).encode()).rstrip(b"=").decode()

    for manifest in (f"{forged_payload}.{signature}", f"{payload}.{'A' * len(signature)}", "", "no-dot", f"{payload}.***"):
        response = await _approve(client, {"folder": data["folder"], "manifest": manifest})
        assert response.status_code == 400, manifest
        assert _detail(response) == NOT_CHECKED
    assert await _statuses(session, listed, outsider) == [ProposalStatus.PENDING.value] * 2


async def test_a_list_of_another_folder_or_no_folder_is_refused_with_a_sentence(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    mine = await seed_pending_proposal(0.5, original_filename="mine.mp3", proposed_path=FOLDER)
    theirs = await seed_pending_proposal(0.5, original_filename="theirs.mp3", proposed_path="Other")
    data = _form(await _dialog(client))
    response = await _approve(client, {"folder": group_digest("Other"), "manifest": data["manifest"]})
    assert response.status_code == 400
    assert _detail(response) == OTHER_FOLDER
    for digest in ("", "not-a-digest", "0" * 12):
        preview = await client.get(f"/proposals/folder/preview?{VIEW}&folder={digest}")
        assert preview.status_code in (400, 404)
        assert _detail(preview).endswith(".")
    # The rename-in-place group is not a folder.
    assert (await client.get(f"/proposals/folder/preview?{VIEW}&folder={group_digest('')}")).status_code == 404
    assert await _statuses(session, mine, theirs) == [ProposalStatus.PENDING.value] * 2


async def test_an_old_list_is_refused(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    row = await seed_pending_proposal(0.5, original_filename="old.mp3", proposed_path=FOLDER)
    data = _form(await _dialog(client))
    issued = time.time()
    monkeypatch.setattr("phaze.services.folder_approval.time.time", lambda: issued + 31 * 60)
    response = await _approve(client, data)
    assert response.status_code == 409
    assert _detail(response) == EXPIRED
    assert await _statuses(session, row) == [ProposalStatus.PENDING.value]


async def test_a_row_added_after_the_list_is_not_approved_and_the_result_names_it(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    listed = await seed_pending_proposal(0.6, original_filename="listed.mp3", proposed_path=FOLDER)
    data = _form(await _dialog(client))
    added = await seed_pending_proposal(0.99, original_filename="arrived-later.mp3", proposed_path=FOLDER, proposed_filename="Later.mp3")
    response = await _approve(client, data)
    assert response.status_code == 200
    assert await _statuses(session, listed, added) == [ProposalStatus.APPROVED.value, ProposalStatus.PENDING.value]
    assert "Approved 1 file in" in response.text
    assert "Not approved, because they were not on the list you approved: arrived-later.mp3." in response.text


@pytest.mark.parametrize("change", ["name", "folder", "confidence", "version", "rejected", "set_aside"])
async def test_a_row_that_changed_after_the_list_is_not_approved_and_the_result_names_it(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    change: str,
) -> None:
    from phaze.models.dedup_resolution import DedupResolution

    steady = await seed_pending_proposal(0.6, original_filename="steady.mp3", proposed_path=FOLDER, proposed_filename="Steady.mp3")
    moved = await seed_pending_proposal(0.6, original_filename="edited.mp3", proposed_path=FOLDER, proposed_filename="Seen.mp3")
    keeper = await seed_pending_proposal(0.6, original_filename="keeper.mp3", proposed_path="Keepers")
    data = _form(await _dialog(client))
    values: dict[str, object] = {
        "name": {"proposed_filename": "Unseen.mp3"},
        "folder": {"proposed_path": FOLDER + " (copy)"},
        "confidence": {"confidence": 0.61},
        "version": {"updated_at": moved.updated_at + timedelta(seconds=5)},
        "rejected": {"status": ProposalStatus.REJECTED.value},
        "set_aside": {},
    }
    if change == "set_aside":
        session.add(DedupResolution(file_id=moved.file_id, canonical_file_id=keeper.file_id))
    else:
        await session.execute(update(RenameProposal).where(RenameProposal.id == moved.id).values(**values[change]))  # type: ignore[arg-type]
    await session.commit()

    response = await _approve(client, data)
    assert response.status_code == 200
    statuses = await _statuses(session, steady, moved)
    assert statuses[0] == ProposalStatus.APPROVED.value
    assert statuses[1] != ProposalStatus.APPROVED.value
    if change == "set_aside":
        assert "Not approved, because they were set aside on the Duplicates page since: edited.mp3." in response.text
        assert "changed after you saw" not in response.text
    else:
        assert "Not approved, because they changed after you saw the list: edited.mp3." in response.text
    assert "data-action-stays" in response.text, "a sentence naming unapproved files stays until dismissed"


async def test_a_folder_whose_name_only_starts_the_same_or_looks_the_same_is_another_folder(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    base = "Sets/Café Live"
    mine = await seed_pending_proposal(0.5, original_filename="mine.mp3", proposed_path=base)
    twins = [
        await seed_pending_proposal(0.5, original_filename="longer.mp3", proposed_path=base + " 2"),
        await seed_pending_proposal(0.5, original_filename="child.mp3", proposed_path=base + "/Encore"),
        await seed_pending_proposal(0.5, original_filename="case.mp3", proposed_path=base.lower()),
        await seed_pending_proposal(0.5, original_filename="nfd.mp3", proposed_path=unicodedata.normalize("NFD", base)),
        await seed_pending_proposal(0.5, original_filename="shorter.mp3", proposed_path="Sets/Café"),
    ]
    dialog = await _dialog(client, base)
    assert [li["data-folder-row"] for li in dialog.select("[data-folder-row]")] == [str(mine.id)]
    response = await _approve(client, _form(dialog))
    assert response.status_code == 200
    assert await _statuses(session, mine, *twins) == [ProposalStatus.APPROVED.value] + [ProposalStatus.PENDING.value] * len(twins)


async def test_rows_hidden_by_the_search_are_said_not_listed_and_not_approved(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    shown = await seed_pending_proposal(0.5, original_filename="alpha-set.mp3", proposed_path=FOLDER, proposed_filename="Alpha.mp3")
    edited = await seed_pending_proposal(0.5, original_filename="alpha-two.mp3", proposed_path=FOLDER, proposed_filename="Alpha Two.mp3")
    hidden = await seed_pending_proposal(0.5, original_filename="beta-set.mp3", proposed_path=FOLDER, proposed_filename="Beta.mp3")
    query = VIEW + "&q=alpha"
    dialog = await _dialog(client, query=query)
    assert sorted(li["data-folder-row"] for li in dialog.select("[data-folder-row]")) == sorted([str(shown.id), str(edited.id)])
    assert "1 file of this folder does not match the search “alpha”" in dialog.get_text(" ", strip=True)
    # A row edited after the list so it no longer matches the search is not approved either.
    await session.execute(update(RenameProposal).where(RenameProposal.id == edited.id).values(proposed_filename="Gamma.mp3"))
    await session.commit()
    response = await _approve(client, _form(dialog), query=query)
    assert await _statuses(session, shown, edited, hidden) == [
        ProposalStatus.APPROVED.value,
        ProposalStatus.PENDING.value,
        ProposalStatus.PENDING.value,
    ]
    assert "alpha-two.mp3" in response.text


async def test_a_double_submit_approves_once_and_the_second_says_so(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    rows = [
        await seed_pending_proposal(0.5, original_filename=f"twice-{i}.mp3", proposed_path=FOLDER, proposed_filename=f"Twice {i}.mp3")
        for i in range(3)
    ]
    data = _form(await _dialog(client))
    first = await _approve(client, data)
    second = await _approve(client, data)
    assert first.status_code == second.status_code == 200
    assert "Approved 3 files" in first.text
    assert "Approved 0 files in" in second.text and "3 listed files were already approved." in second.text
    assert "changed after you saw" not in second.text
    assert BeautifulSoup(second.text, "html.parser").select_one('form[hx-patch^="/proposals/bulk/undo?"]') is None, "no second batch to undo"
    assert await _statuses(session, *rows) == [ProposalStatus.APPROVED.value] * 3


async def test_blocked_colliding_set_aside_and_unscored_rows_are_listed_apart_with_why(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    from phaze.models.agent import Agent
    from phaze.models.dedup_resolution import DedupResolution
    from phaze.models.file import FileRecord

    # A root, so a rename in place (no folder) and a folder row can land on the same file: the collision key is root-relative.
    await session.execute(update(Agent).where(Agent.id == "test-fileserver").values(scan_roots=["/test/music"]))
    ok = await seed_pending_proposal(0.5, original_filename="ok.mp3", proposed_path=FOLDER, proposed_filename="Ok.mp3")
    twin_a = await seed_pending_proposal(0.5, original_filename="twin-a.mp3", proposed_path=FOLDER, proposed_filename="Same.mp3")
    twin_b = await seed_pending_proposal(0.5, original_filename="twin-b.mp3", proposed_path=FOLDER, proposed_filename="Same.mp3")
    inside = await seed_pending_proposal(0.5, original_filename="clash-in.mp3", proposed_path=FOLDER, proposed_filename="Taken.mp3")
    outside = await seed_pending_proposal(0.99, original_filename="clash-out.mp3", proposed_path=None, proposed_filename="Taken.mp3")
    blocked = await seed_pending_proposal(0.5, original_filename="rule.ogg", proposed_path=FOLDER, proposed_filename="Rule.mp3")
    unscored = await seed_pending_proposal(None, original_filename="unscored.mp3", proposed_path=FOLDER, proposed_filename="Unscored.mp3")
    failed = await seed_pending_proposal(0.5, original_filename="failed.mp3", proposed_path=FOLDER, proposed_filename="Failed.mp3")
    copy = await seed_pending_proposal(0.5, original_filename="copy.mp3", proposed_path=FOLDER, proposed_filename="Copy.mp3")
    # The outside row is an APPROVED rename in place of a file that already sits in the folder: another group, same new path.
    await session.execute(update(FileRecord).where(FileRecord.id == outside.file_id).values(original_path=f"/test/music/{FOLDER}/clash-out.mp3"))
    await session.execute(
        update(RenameProposal)
        .where(RenameProposal.id == outside.id)
        .values(status=ProposalStatus.APPROVED.value, approved_sha256=approved_content_of_row())
    )
    await session.execute(update(RenameProposal).where(RenameProposal.id == failed.id).values(status=ProposalStatus.FAILED.value))
    session.add(DedupResolution(file_id=copy.file_id, canonical_file_id=ok.file_id))
    await session.commit()
    dialog = await _dialog(client)
    text = dialog.get_text(" ", strip=True)
    reasons = {
        li["data-folder-excluded"]: li.select_one("[data-folder-reason]").get_text(strip=True) for li in dialog.select("[data-folder-excluded]")
    }  # type: ignore[union-attr]
    collide = "Its new path is the same as another file's. Change one of them first."
    assert reasons[str(twin_a.id)] == reasons[str(twin_b.id)] == reasons[str(inside.id)] == collide
    assert reasons[str(blocked.id)].endswith("Edit it first.")
    assert reasons[str(unscored.id)] == "No confidence score. Approve it on its own."
    assert reasons[str(failed.id)] == "A move of this file failed. Review it on its own."
    assert reasons[str(copy.id)] == "Set aside on the Duplicates page as a copy of another file."
    assert "7 files of this folder are not included" in text
    assert [li["data-folder-row"] for li in dialog.select("[data-folder-row]")] == [str(ok.id)]
    assert [el.get_text() for el in dialog.select("[data-folder-row] [data-folder-destination]")] == [f"/test/music/{FOLDER}/Ok.mp3"], (
        "the root Execute will use"
    )
    left_out = {li["data-folder-excluded"]: li.select_one("[data-folder-destination]").get_text() for li in dialog.select("[data-folder-excluded]")}  # type: ignore[union-attr]
    assert left_out[str(twin_a.id)] == left_out[str(twin_b.id)] == f"/test/music/{FOLDER}/Same.mp3", "a colliding row shows the path it collides on"
    assert left_out[str(inside.id)] == f"/test/music/{FOLDER}/Taken.mp3"
    response = await _approve(client, _form(dialog))
    assert response.status_code == 200
    assert await _statuses(session, ok, twin_a, twin_b, inside, blocked, unscored, copy, failed) == (
        [ProposalStatus.APPROVED.value] + [ProposalStatus.PENDING.value] * 6 + [ProposalStatus.FAILED.value]
    )
    assert "data-action-stays" not in response.text, "everything listed was approved: the sentence goes by itself"


async def test_the_90_percent_bulk_path_still_refuses_rows_below_it_and_says_what_to_do(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    low = await seed_pending_proposal(0.5, original_filename="low.mp3", proposed_path=FOLDER)
    token = f"{low.id}|{low.updated_at.isoformat()}|"
    from phaze.services.proposal_queries import proposal_review_digest

    token += proposal_review_digest(low)
    preview = await client.post("/proposals/bulk/preview?" + VIEW, data={"review_tokens": token, "threshold": 90}, headers={"HX-Request": "true"})
    assert "Lower the threshold" not in preview.text
    assert "Approve this folder" in preview.text
    response = await client.patch("/proposals/bulk?" + VIEW, data={"action": "approve_eligible", "review_tokens": [token]})
    assert response.status_code == 200
    assert await _statuses(session, low) == [ProposalStatus.PENDING.value]


async def test_the_heading_offers_the_folder_action_only_for_a_real_folder_on_a_review_tab(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    await seed_pending_proposal(0.5, original_filename="in-folder.mp3", proposed_path=FOLDER)
    await seed_pending_proposal(0.5, original_filename="in-place.mp3", proposed_path=None)
    page = BeautifulSoup((await client.get("/s/rename?" + VIEW)).text, "html.parser")
    buttons = page.select("button[data-folder-approve]")
    assert len(buttons) == 1
    assert f"folder={group_digest(FOLDER)}" in buttons[0]["hx-get"]  # type: ignore[operator]
    assert FOLDER not in buttons[0]["hx-get"], "a folder name is never put in a URL"  # type: ignore[operator]
    approved_tab = BeautifulSoup((await client.get("/s/rename?status=approved&group=folder")).text, "html.parser")
    assert approved_tab.select("button[data-folder-approve]") == []


async def test_execute_refuses_when_a_row_outside_the_folder_starts_to_collide_after_the_approval(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    """The folder approval does not lock rows outside the folder (docs/design/0008-changes-review-approval-boundary.md). A row that starts to collide after it is caught by Execute."""
    from phaze.models.agent import Agent
    from phaze.models.file import FileRecord

    await session.execute(update(Agent).where(Agent.id == "test-fileserver").values(scan_roots=["/test/music"]))
    inside = await seed_pending_proposal(0.5, original_filename="inside.mp3", proposed_path=FOLDER, proposed_filename="Late Clash.mp3")
    outside = await seed_pending_proposal(0.99, original_filename="outside.mp3", proposed_path=None, proposed_filename="Other Name.mp3")
    await session.execute(update(FileRecord).where(FileRecord.id == outside.file_id).values(original_path=f"/test/music/{FOLDER}/outside.mp3"))
    await session.commit()
    outside_id = outside.id
    response = await _approve(client, _form(await _dialog(client)))
    assert response.status_code == 200
    assert await _statuses(session, inside) == [ProposalStatus.APPROVED.value]
    # After the approval, the outside row is renamed onto the same new path and approved (the write the folder lock does not cover).
    await session.execute(
        update(RenameProposal).where(RenameProposal.id == outside_id).values(proposed_filename="Late Clash.mp3", status=ProposalStatus.APPROVED.value)
    )
    await session.commit()
    controller, router = install_fake_queues(client)
    start = await client.post("/execution/start", data={"selection_version": "x", "listed_total": "2"}, headers={"HX-Request": "true"})
    assert start.status_code == 200
    assert "Path collisions detected" in start.text
    assert controller.captured == [] and router.captures == []
    assert await _statuses(session, inside, outside) == [ProposalStatus.APPROVED.value] * 2, "nothing was claimed or moved"


async def test_a_new_path_that_changed_because_the_scan_roots_changed_is_not_approved(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    """The seal holds the full new path the dialog showed (Execute's own resolution), not only the stored folder."""
    from phaze.models.agent import Agent

    await session.execute(update(Agent).where(Agent.id == "test-fileserver").values(scan_roots=["/test/music"]))
    row = await seed_pending_proposal(0.5, original_filename="rooted.mp3", proposed_path=FOLDER, proposed_filename="Rooted.mp3")
    await session.commit()
    dialog = await _dialog(client)
    assert [el.get_text() for el in dialog.select("[data-folder-destination]")] == [f"/test/music/{FOLDER}/Rooted.mp3"]
    await session.execute(update(Agent).where(Agent.id == "test-fileserver").values(scan_roots=["/test"]))
    await session.commit()
    response = await _approve(client, _form(dialog))
    assert "Not approved, because they changed after you saw the list: rooted.mp3." in response.text
    assert await _statuses(session, row) == [ProposalStatus.PENDING.value]


async def test_a_collision_that_appears_between_the_dialog_and_approve_is_named_as_one(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    from phaze.models.agent import Agent
    from phaze.models.file import FileRecord

    await session.execute(update(Agent).where(Agent.id == "test-fileserver").values(scan_roots=["/test/music"]))
    ok = await seed_pending_proposal(0.5, original_filename="ok.mp3", proposed_path=FOLDER, proposed_filename="Ok.mp3")
    soon = await seed_pending_proposal(0.5, original_filename="soon.mp3", proposed_path=FOLDER, proposed_filename="Taken.mp3")
    await session.commit()
    dialog = await _dialog(client)
    assert len(dialog.select("[data-folder-row]")) == 2
    # After the dialog, a file already in the folder is approved to be renamed in place onto the same new path.
    outside = await seed_pending_proposal(0.99, original_filename="clash-out.mp3", proposed_path=None, proposed_filename="Taken.mp3")
    await session.execute(update(FileRecord).where(FileRecord.id == outside.file_id).values(original_path=f"/test/music/{FOLDER}/clash-out.mp3"))
    await session.execute(
        update(RenameProposal)
        .where(RenameProposal.id == outside.id)
        .values(status=ProposalStatus.APPROVED.value, approved_sha256=approved_content_of_row())
    )
    await session.commit()
    response = await _approve(client, _form(dialog))
    assert response.status_code == 200
    assert await _statuses(session, ok, soon) == [ProposalStatus.APPROVED.value, ProposalStatus.PENDING.value]
    status = BeautifulSoup(response.text, "html.parser").select_one("[data-action-status]")
    assert status is not None
    assert "Not approved, because their new path is now the same as another file's: soon.mp3." in status.get_text(), status.get_text()
    assert "changed after you saw" not in response.text


@pytest.mark.parametrize("digest", ["é", "ééééééééééé1", "0123456789a\u00e9", "\u202e12345678901"])
async def test_a_folder_value_that_is_not_a_digest_is_refused_with_a_sentence_not_a_500(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], digest: str
) -> None:
    from phaze.services.folder_approval import NO_FOLDER

    mine = await seed_pending_proposal(0.5, original_filename="mine.mp3", proposed_path=FOLDER)
    data = _form(await _dialog(client))
    response = await _approve(client, {"folder": digest, "manifest": data["manifest"]})
    assert response.status_code == 400
    assert _detail(response) == NO_FOLDER
    preview = await client.get("/proposals/folder/preview", params={"status": "needs_review", "group": "folder", "folder": digest})
    assert preview.status_code == 400
    assert _detail(preview) == NO_FOLDER
    assert await _statuses(session, mine) == [ProposalStatus.PENDING.value]


@pytest.mark.parametrize(("confidence", "shown", "low"), [(0.896, "89%", True), (0.8999, "89%", True), (0.9, "90%", False), (0.57, "57%", True)])
async def test_the_confidence_shown_is_rounded_down_so_it_never_contradicts_the_mark(
    client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], confidence: float, shown: str, low: bool
) -> None:
    await seed_pending_proposal(confidence, original_filename="edge.mp3", proposed_path=FOLDER, proposed_filename="Edge.mp3")
    dialog = await _dialog(client)
    row = dialog.select_one("[data-folder-row]")
    assert row is not None
    text = row.get_text(" ", strip=True)
    assert f"Confidence {shown}" in text
    assert ("below 90%" in text) is low
    assert row["data-folder-low"] == ("true" if low else "false")


@pytest.mark.parametrize("name", ["Sets/Live/", " Sets/Live", "Sets/Live ", "Sets/Live\x07", "Sets/Live\t"])
async def test_a_trailing_slash_outer_spaces_or_a_control_character_make_another_folder(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]], name: str
) -> None:
    plain = await seed_pending_proposal(0.5, original_filename="plain.mp3", proposed_path="Sets/Live", proposed_filename="Plain.mp3")
    odd = await seed_pending_proposal(0.5, original_filename="odd.mp3", proposed_path=name, proposed_filename="Odd.mp3")
    dialog = await _dialog(client, name)
    assert dialog.select_one("[data-folder-name]").get_text() == name, "the folder is shown exactly as stored"  # type: ignore[union-attr]
    assert str(plain.id) not in dialog.decode()
    if dialog.select_one("form[data-folder-approve-form]") is not None:
        assert [li["data-folder-row"] for li in dialog.select("[data-folder-row]")] == [str(odd.id)]
        assert (await _approve(client, _form(dialog))).status_code == 200
    else:  # the name breaks a folder rule: left out, with why, and nothing to approve
        assert [li["data-folder-excluded"] for li in dialog.select("[data-folder-excluded]")] == [str(odd.id)]
    plain_dialog = await _dialog(client, "Sets/Live")
    assert [li["data-folder-row"] for li in plain_dialog.select("[data-folder-row]")] == [str(plain.id)]
    assert (await _statuses(session, plain))[0] == ProposalStatus.PENDING.value


_HOSTILE = "\"'><script>alert(1)</script> x-on:click=\"alert(2)\" @click='alert(3)' {{ 7*7 }} ${4} &amp; \u202ekcatta.mp3"


async def test_hostile_names_are_text_in_the_dialog_and_in_the_result_sentence(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    hostile = await seed_pending_proposal(0.5, original_filename=_HOSTILE, proposed_path=FOLDER, proposed_filename="Hostile.mp3")
    calm = await seed_pending_proposal(0.5, original_filename="calm.mp3", proposed_path=FOLDER, proposed_filename="Calm.mp3")
    response = await client.get(f"/proposals/folder/preview?{VIEW}&folder={group_digest(FOLDER)}", headers={"HX-Request": "true"})
    dialog = BeautifulSoup(response.text, "html.parser")
    assert "<script>alert(1)</script>" not in response.text
    assert not dialog.select("script"), "no element came from a name"
    assert not [tag for tag in dialog.find_all(True) if any(attr.startswith(("x-on", "@")) for attr in tag.attrs)]
    row = dialog.select_one(f'[data-folder-row="{hostile.id}"] bdi')
    assert row is not None and row.get_text() == _HOSTILE, "the name reads exactly as stored, right-to-left marks kept inside <bdi>"
    data = _form(dialog)
    await session.execute(update(RenameProposal).where(RenameProposal.id == hostile.id).values(proposed_filename="Changed.mp3"))
    await session.commit()
    result = await _approve(client, data)
    assert result.status_code == 200
    assert "<script>alert(1)</script>" not in result.text
    page = BeautifulSoup(result.text, "html.parser")
    assert not page.select("[data-action-stays] script")
    sentence = page.select_one("[data-action-stays] p")
    assert sentence is not None and f"changed after you saw the list: {_HOSTILE}." in sentence.get_text()
    assert await _statuses(session, hostile, calm) == [ProposalStatus.PENDING.value, ProposalStatus.APPROVED.value]


async def test_with_login_on_the_list_is_bound_to_the_login_session_through_the_routes(
    session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    """Login on: the dialog's list approves in the session that opened it; after a new login the same list is refused with the sentence."""
    import os
    from types import SimpleNamespace

    from httpx import ASGITransport, AsyncClient as Client
    from pydantic import SecretStr

    from phaze.database import get_session
    from phaze.main import create_app
    from phaze.web.login import SESSION_COOKIE, build_login_state

    password = "test-only-folder-password"
    mine = await seed_pending_proposal(0.5, original_filename="mine.mp3", proposed_path=FOLDER, proposed_filename="Mine.mp3")
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session
    app.state.login = build_login_state(
        SimpleNamespace(
            operator_password=SecretStr(password),
            control_env="dev",
            redis_url=os.environ.get("PHAZE_REDIS_URL", "redis://localhost:6380/0"),
            model_fields_set={"control_env"},
        )
    )
    try:
        async with Client(transport=ASGITransport(app=app), base_url="http://test", headers={"Origin": "http://test"}) as browser:
            install_fake_queues(browser)
            assert (await browser.get(f"/proposals/folder/preview?{VIEW}&folder={group_digest(FOLDER)}")).status_code == 401
            await browser.post("/login", data={"password": password})
            first = browser.cookies[SESSION_COOKIE]
            data = _form(await _dialog(browser))
            await browser.post("/login", data={"password": password})  # logged in again while the dialog was open
            assert browser.cookies[SESSION_COOKIE] != first
            renewed = await _approve(browser, data)
            assert renewed.status_code == 400
            assert _detail(renewed) == NOT_CHECKED
            assert await _statuses(session, mine) == [ProposalStatus.PENDING.value]
            fresh = await _approve(browser, _form(await _dialog(browser)))
            assert fresh.status_code == 200
            assert await _statuses(session, mine) == [ProposalStatus.APPROVED.value]
    finally:
        await app.state.login.aclose()
