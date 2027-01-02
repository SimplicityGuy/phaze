"""phaze-3n885: Changes Review counts stay true after every decision, and a failed read is a dash, never 0.

Before this, Approve, Reject, Undo and Edit answered with the row alone, so the header ("N awaiting approval"), the
tab chips, the rail and the bulk preview kept the numbers from page load, and a failed read showed "0 awaiting
approval". Now every decision answers with the ``changes-review-changed`` event, the page asks
``GET /proposals/review-counts`` for the live counts once, and a failed read renders dashes and says so.

The browser half (the swaps landing, focus, debounce, the preview) is ``tests/browser/test_changes_live_counts.py``.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING
import uuid

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.response_shape import CHANGES_REVIEW_CHANGED_EVENT
from phaze.services import review
from phaze.services.pipeline import review_counts
from phaze.services.proposal_queries import get_proposal_with_file, proposal_review_digest
from tests._approved_content import approved_content_of_row


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.services.review_changes import ChangesReviewStats


_ROW = {"HX-Request": "true"}
_STATUSES = ("all", "needs_review", "approved", "executed", "blocked", "rejected")


class _RaisingSession:
    """A session whose first nested transaction raises: every degrade-safe reader takes its failure branch."""

    def begin_nested(self) -> object:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))


def _counts(html: str) -> dict[str, str]:
    """The header line and the five tab chips, as the operator reads them."""
    soup = BeautifulSoup(html, "html.parser")
    header = soup.select_one("#stage-workspace-subcount")
    assert header is not None
    span = header.select_one("span[x-text]")
    # The page binds the line through Alpine (x-text of a JS string literal); the refresh sends the text itself.
    found = {"header": json.loads(str(span["x-text"])) if span is not None else header.get_text()}
    for status in _STATUSES:
        chip = soup.select_one(f"#changes-tab-count-{status}")
        assert chip is not None, f"no chip for {status}"
        found[status] = chip.get_text(strip=True)
    return found


def _rail_seed(html: str) -> str:
    seed = BeautifulSoup(html, "html.parser").select_one("#dag-seed-reviewPending")
    assert seed is not None
    match = re.fullmatch(r"\$store\.pipeline\.reviewPending = (\S+)", str(seed["x-init"]))
    assert match is not None
    return match.group(1)


async def _seed_tag_row(session: AsyncSession, filename: str) -> uuid.UUID:
    """An executed file whose tags differ from what its name implies: one Needs Review tag row."""
    file_id = uuid.uuid4()
    session.add(
        FileRecord(
            agent_id="test-fileserver",
            id=file_id,
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/dest/{uuid.uuid4().hex}/{filename}",
            original_filename=filename,
            current_path=f"/dest/{filename}",
            file_type="mp3",
            file_size=5_000_000,
        )
    )
    await session.flush()
    session.add(FileMetadata(id=uuid.uuid4(), file_id=file_id, artist=filename.split(" - ", 1)[0], title=None))
    session.add(RenameProposal(id=uuid.uuid4(), file_id=file_id, proposed_filename=filename, status=ProposalStatus.EXECUTED.value))
    await session.commit()
    return file_id


async def _current(session: AsyncSession, proposal: RenameProposal) -> RenameProposal:
    """The proposal as stored now, with its file: what a fresh render would put in its buttons and review token."""
    session.expunge(proposal)
    fresh = await get_proposal_with_file(session, proposal.id)
    assert fresh is not None
    return fresh


def _token(proposal: RenameProposal) -> str:
    return f"{proposal.id}|{proposal.updated_at.isoformat()}|{proposal_review_digest(proposal)}"


async def _tag_tokens(client: AsyncClient) -> list[str]:
    form = BeautifulSoup((await client.get("/s/rename?status=all")).text, "html.parser").select_one(
        'form[hx-post="/tags/bulk-write-no-discrepancies"]'
    )
    assert form is not None
    return [str(field["value"]) for field in form.select("input[name=review_tokens]")]


async def _approve(client: AsyncClient, proposal: RenameProposal) -> object:
    return await client.patch(
        f"/proposals/{proposal.id}/approve",
        data={"expected_updated_at": proposal.updated_at.isoformat(), "content_digest": proposal_review_digest(proposal)},
        headers={**_ROW, "HX-Target": f"rename-row-{proposal.id}"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["needs_review", "all", "approved"])
async def test_the_counts_refresh_matches_a_fresh_load_after_each_decision(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    status: str,
) -> None:
    """After Approve, Reject, Undo and Edit, GET /proposals/review-counts says what a reload of the same tab says."""
    first = await seed_pending_proposal(0.95, original_filename="first.mp3", proposed_filename="First.mp3")
    second = await seed_pending_proposal(0.95, original_filename="second.mp3", proposed_filename="Second.mp3")
    third = await seed_pending_proposal(0.5, original_filename="third.mp3", proposed_filename="Third.mp3")
    await _seed_tag_row(session, "Tag Artist - Tag Title.mp3")

    async def assert_refresh_matches_reload() -> None:
        fresh = _counts((await client.get(f"/s/rename?status={status}")).text)
        refreshed = (await client.get(f"/proposals/review-counts?status={status}", headers=_ROW)).text
        assert _counts(refreshed) == fresh
        pending = (await review.get_changes_review_stats(session)).needs_review  # type: ignore[union-attr]
        assert _rail_seed(refreshed) == str(pending)

    await assert_refresh_matches_reload()
    approved = await _approve(client, first)
    assert approved.status_code == 200  # type: ignore[attr-defined]
    await assert_refresh_matches_reload()
    rejected = await client.patch(
        f"/proposals/{second.id}/reject",
        data={"expected_updated_at": second.updated_at.isoformat()},
        headers={**_ROW, "HX-Target": f"rename-row-{second.id}"},
    )
    assert rejected.status_code == 200
    await assert_refresh_matches_reload()
    first = await _current(session, first)
    undone = await client.patch(
        f"/proposals/{first.id}/undo",
        data={"expected_updated_at": first.updated_at.isoformat()},
        headers={**_ROW, "HX-Target": f"rename-row-{first.id}"},
    )
    assert undone.status_code == 200
    await assert_refresh_matches_reload()
    edited = await client.patch(
        f"/proposals/{third.id}/edit",
        data={"proposed_filename": "Third Edited.mp3", "proposed_path": "", "expected_updated_at": third.updated_at.isoformat()},
        headers={**_ROW, "HX-Target": f"rename-row-{third.id}"},
    )
    assert edited.status_code == 200
    await assert_refresh_matches_reload()


@pytest.mark.asyncio
async def test_the_counts_after_an_approve_are_the_new_numbers_not_the_old(
    client: AsyncClient,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    """The defect itself: before, the header kept "2 awaiting approval" after one of the two was approved."""
    first = await seed_pending_proposal(0.95, original_filename="a.mp3", proposed_filename="A.mp3")
    await seed_pending_proposal(0.95, original_filename="b.mp3", proposed_filename="B.mp3")
    before = _counts((await client.get("/s/rename")).text)
    assert before["header"].startswith("2 awaiting approval")
    assert (before["needs_review"], before["approved"]) == ("2", "0")

    await _approve(client, first)
    after = _counts((await client.get("/proposals/review-counts", headers=_ROW)).text)

    assert after["header"].startswith("1 awaiting approval")
    assert (after["all"], after["needs_review"], after["approved"]) == ("2", "1", "1")


@pytest.mark.asyncio
async def test_every_decision_announces_the_change(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    """Approve, Reject, Undo, Edit, bulk approve/reject/undo and the tag actions all answer with the event."""
    first = await seed_pending_proposal(0.95, original_filename="e1.mp3", proposed_filename="E1.mp3")
    second = await seed_pending_proposal(0.95, original_filename="e2.mp3", proposed_filename="E2.mp3")
    third = await seed_pending_proposal(0.95, original_filename="e3.mp3", proposed_filename="E3.mp3")
    tag_file = await _seed_tag_row(session, "Event Artist - Event Title.mp3")

    tag_tokens = await _tag_tokens(client)
    responses = {"approve": await _approve(client, first)}
    first = await _current(session, first)
    responses["undo"] = await client.patch(
        f"/proposals/{first.id}/undo",
        data={"expected_updated_at": first.updated_at.isoformat()},
        headers={**_ROW, "HX-Target": f"rename-row-{first.id}"},
    )
    responses["reject"] = await client.patch(
        f"/proposals/{second.id}/reject",
        data={"expected_updated_at": second.updated_at.isoformat()},
        headers={**_ROW, "HX-Target": f"rename-row-{second.id}"},
    )
    responses["edit"] = await client.patch(
        f"/proposals/{third.id}/edit",
        data={"proposed_filename": "E3 Edited.mp3", "proposed_path": "", "expected_updated_at": third.updated_at.isoformat()},
        headers={**_ROW, "HX-Target": f"rename-row-{third.id}"},
    )
    third = await _current(session, third)
    responses["bulk"] = await client.patch("/proposals/bulk", data={"action": "approve_eligible", "review_tokens": [_token(third)]}, headers=_ROW)
    third = await _current(session, third)
    responses["bulk_undo"] = await client.patch("/proposals/bulk/undo", data={"review_tokens": [_token(third)]}, headers=_ROW)
    responses["tag_undo"] = await client.post(f"/tags/{tag_file}/undo", headers={**_ROW, "HX-Target": f"tagwrite-row-{tag_file}"})
    responses["tag_bulk"] = await client.post("/tags/bulk-write-no-discrepancies", data={"review_tokens": tag_tokens}, headers=_ROW)
    responses["tag_gone"] = await client.post(f"/tags/{uuid.uuid4()}/write", headers={**_ROW, "HX-Target": "tagwrite-row-x"})

    for action, response in responses.items():
        assert response.status_code == 200, f"{action}: {response.status_code} {response.text[:200]}"  # type: ignore[attr-defined]
        assert response.headers.get("HX-Trigger") == CHANGES_REVIEW_CHANGED_EVENT, action  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_the_bulk_tag_write_no_longer_rewrites_the_header_with_a_tags_only_sentence(client: AsyncClient, session: AsyncSession) -> None:
    """It used to OOB-replace the header with "N awaiting approval · the file server writes these tags"."""
    await _seed_tag_row(session, "Bulk Artist - Bulk Title.mp3")
    tokens = await _tag_tokens(client)
    assert tokens, "the seeded tag row is offered for bulk writing"
    response = await client.post("/tags/bulk-write-no-discrepancies", data={"review_tokens": tokens}, headers=_ROW)
    assert response.status_code == 200
    assert "stage-workspace-subcount" not in response.text


@pytest.mark.asyncio
async def test_a_decided_row_answers_with_its_checkbox_disabled_and_dropped_from_the_selection(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    """The checkbox sits outside the row's swap, so the row's answer carries it: disabled, and leaving `selected`."""
    proposal = await seed_pending_proposal(0.95, original_filename="sel.mp3", proposed_filename="Sel.mp3")

    approved = BeautifulSoup((await _approve(client, proposal)).text, "html.parser")  # type: ignore[attr-defined]
    box = approved.select_one(f"#changes-select-{proposal.id}")
    assert box is not None
    assert box.get("hx-swap-oob") == "true"
    assert box.has_attr("disabled")
    # phaze-jep00: the list's dropRow reads the row id back from the checkbox's own id (changes-select-<pid>).
    assert box["x-init"] == "dropRow($el)"
    assert box["id"] == f"changes-select-{proposal.id}"

    proposal = await _current(session, proposal)
    undone = BeautifulSoup(
        (
            await client.patch(
                f"/proposals/{proposal.id}/undo",
                data={"expected_updated_at": proposal.updated_at.isoformat()},
                headers={**_ROW, "HX-Target": f"rename-row-{proposal.id}"},
            )
        ).text,
        "html.parser",
    )
    proposal = await _current(session, proposal)
    box = undone.select_one(f"#changes-select-{proposal.id}")
    assert box is not None
    assert not box.has_attr("disabled"), "a row back in Needs Review can be selected again"
    # The new review token: a bulk approval of the undone row must be judged against its current version.
    assert box["value"] == _token(proposal)


@pytest.mark.asyncio
async def test_an_undone_row_that_now_collides_cannot_be_selected(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    """Undo puts the row back among the rows that reserve a destination, so its answer says whether that collides."""
    rival = await seed_pending_proposal(0.95, original_filename="one.mp3", proposed_filename="Same.mp3", proposed_path="shared")
    proposal = await seed_pending_proposal(0.95, original_filename="two.mp3", proposed_filename="Same.mp3", proposed_path="shared")
    await session.execute(update(RenameProposal).where(RenameProposal.id == proposal.id).values(status=ProposalStatus.REJECTED.value))
    await session.commit()
    await session.refresh(proposal)
    assert rival.status == ProposalStatus.PENDING.value

    undone = BeautifulSoup(
        (
            await client.patch(
                f"/proposals/{proposal.id}/undo",
                data={"expected_updated_at": proposal.updated_at.isoformat()},
                headers={**_ROW, "HX-Target": f"rename-row-{proposal.id}"},
            )
        ).text,
        "html.parser",
    )
    box = undone.select_one(f"#changes-select-{proposal.id}")
    assert box is not None
    assert box.has_attr("disabled"), "a colliding row is excluded from bulk selection, as the page render excludes it"


@pytest.mark.asyncio
async def test_the_counts_refresh_moves_the_rail_cache_so_the_poll_agrees(
    client: AsyncClient,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 5 s rail poll reads a cache; the refresh writes the two counts a decision moves (pending, Execute ready) into it."""
    monkeypatch.setattr(review_counts, "_review_cache", {"reviewPending": 99, "reviewDedupe": 3, "reviewJunk": 4, "executeReady": 5})
    await seed_pending_proposal(0.95, original_filename="rail.mp3", proposed_filename="Rail.mp3")

    await client.get("/proposals/review-counts", headers=_ROW)

    cached = review_counts.get_cached_review_counts()
    assert cached["reviewPending"] == 1
    assert (cached["reviewDedupe"], cached["reviewJunk"], cached["executeReady"]) == (3, 4, 0), (
        "the dedupe and junk counts stay; Execute ready is read live (none approved: 0), not kept at 5 (phaze-z4o10)"
    )


# --- unknown is not zero -----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_read_is_unknown_in_the_readers() -> None:
    """With a failing session the readers return None for the counts, not zeros."""
    page = await review.get_changes_review_page(_RaisingSession(), status="all", page=1, page_size=25)  # type: ignore[arg-type]
    assert page.stats is None
    assert page.rows == []
    assert await review.get_changes_review_stats(_RaisingSession()) is None  # type: ignore[arg-type]
    assert await review.get_tagwrite_review_page(_RaisingSession()) is None  # type: ignore[arg-type]


def _fail_proposal_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(_session: object) -> ChangesReviewStats:
        raise OperationalError("SELECT count(*)", {}, Exception("connection refused"))

    monkeypatch.setattr("phaze.services.review_changes._changes_review_stats", refuse)


@pytest.mark.asyncio
async def test_the_page_shows_dashes_and_says_the_counts_could_not_be_read(
    client: AsyncClient,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The defect: with the read failing, the page said "0 awaiting approval" and "No decisions match"."""
    await seed_pending_proposal(0.95, original_filename="down.mp3", proposed_filename="Down.mp3")
    _fail_proposal_counts(monkeypatch)

    body = (await client.get("/s/rename")).text
    counts = _counts(body)

    assert counts["header"].startswith("— awaiting approval")
    assert "could not be read from the database" in counts["header"]
    assert all(counts[status] == "—" for status in _STATUSES), counts
    assert "0 awaiting approval" not in body
    assert "Decisions could not be read" in body
    assert "No decisions match this filter" not in body


@pytest.mark.asyncio
async def test_the_counts_refresh_shows_dashes_when_its_read_fails(
    client: AsyncClient,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_pending_proposal(0.95, original_filename="down2.mp3", proposed_filename="Down2.mp3")
    _fail_proposal_counts(monkeypatch)

    response = await client.get("/proposals/review-counts", headers=_ROW)

    assert response.status_code == 200
    counts = _counts(response.text)
    assert counts["header"].startswith("— awaiting approval")
    assert all(counts[status] == "—" for status in _STATUSES), counts
    assert _rail_seed(response.text) == "null", "the rail shows a dash, not the last number it had"


@pytest.mark.asyncio
async def test_a_failed_tag_read_makes_the_combined_counts_unknown(
    client: AsyncClient,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All, Needs Review and Blocked include tag rows, so a total missing its tag part is unknown, not smaller."""
    await seed_pending_proposal(0.95, original_filename="tagdown.mp3", proposed_filename="TagDown.mp3")

    async def refuse(*_args: object, **_kwargs: object) -> list[FileRecord]:
        raise OperationalError("SELECT files", {}, Exception("connection refused"))

    monkeypatch.setattr("phaze.services.review_tagwrite.SqlTagwriteReviewReader._fetch_batch", refuse)

    body = (await client.get("/s/rename")).text
    counts = _counts(body)
    assert all(counts[status] == "—" for status in _STATUSES), counts
    assert "Tag decisions could not be read" in body
    refreshed = (await client.get("/proposals/review-counts", headers=_ROW)).text
    # The proposal count itself was read, so the rail keeps it: it counts proposals only.
    assert _rail_seed(refreshed) == "1"


@pytest.mark.asyncio
async def test_execute_keeps_rendering_when_the_tag_read_fails(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Execute page's explicit fallback for an unknown tag queue (its own dash is phaze-jl62i's)."""

    async def refuse(*_args: object, **_kwargs: object) -> list[FileRecord]:
        raise OperationalError("SELECT files", {}, Exception("connection refused"))

    monkeypatch.setattr("phaze.services.review_tagwrite.SqlTagwriteReviewReader._fetch_batch", refuse)
    response = await client.get("/s/apply")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_old_approved_links_work_and_the_moving_or_moved_tab_holds_the_rest(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    """phaze-mt925: status=approved still renders, now with approved rows only; "Moving or moved" lists executing and executed rows."""
    waiting = await seed_pending_proposal(0.95, original_filename="waiting.mp3", proposed_filename="Waiting.mp3")
    moving = await seed_pending_proposal(0.95, original_filename="moving.mp3", proposed_filename="Moving.mp3")
    moved = await seed_pending_proposal(0.95, original_filename="moved.mp3", proposed_filename="Moved.mp3")
    waiting.status, moving.status, moved.status = ProposalStatus.APPROVED.value, ProposalStatus.EXECUTING.value, ProposalStatus.EXECUTED.value
    waiting.approved_sha256 = moving.approved_sha256 = approved_content_of_row()
    await session.commit()

    approved_page = (await client.get("/s/rename?status=approved")).text
    assert f"rename-row-{waiting.id}" in approved_page
    assert f"rename-row-{moving.id}" not in approved_page
    assert f"rename-row-{moved.id}" not in approved_page

    moved_page = (await client.get("/s/rename?status=executed")).text
    assert f"rename-row-{waiting.id}" not in moved_page
    assert f"rename-row-{moving.id}" in moved_page
    assert f"rename-row-{moved.id}" in moved_page
    assert "Moving or moved" in moved_page
    counts = _counts(moved_page)
    assert (counts["approved"], counts["executed"]) == ("1", "2")


def _ready_seed(html: str) -> str:
    seed = BeautifulSoup(html, "html.parser").select_one("#dag-seed-executeReady")
    assert seed is not None, "the counts refresh must carry the rail's Execute count (phaze-z4o10)"
    match = re.fullmatch(r"\$store\.pipeline\.executeReady = (\S+)", str(seed["x-init"]))
    assert match is not None
    return match.group(1)


@pytest.mark.asyncio
async def test_the_rail_execute_count_moves_with_the_review_count_in_one_refresh(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    """phaze-z4o10: approve, undo, bulk approve and reject each leave BOTH rail counts right in the refresh the decision triggers.

    The 4 s cache used to be patched for ``reviewPending`` only, so the Execute count stayed one decision behind.
    The cache is warmed first, with a stale ready count, so a refresh that merely read it would fail here.
    """
    from phaze.models.agent import Agent
    from tests._execute_capability import execute_capable_status

    await session.merge(
        Agent(id="test-fileserver", name="test-fileserver", kind="fileserver", scan_roots=["/"], last_status=execute_capable_status())
    )
    await session.commit()
    first = await seed_pending_proposal(0.95, original_filename="r1.mp3", proposed_filename="R1.mp3")
    second = await seed_pending_proposal(0.95, original_filename="r2.mp3", proposed_filename="R2.mp3")
    third = await seed_pending_proposal(0.95, original_filename="r3.mp3", proposed_filename="R3.mp3")
    review_counts.note_execute_ready(99)  # a stale cache the refresh must not echo

    async def both() -> tuple[str, str]:
        html = (await client.get("/proposals/review-counts", headers=_ROW)).text
        return _rail_seed(html), _ready_seed(html)

    assert await both() == ("3", "0")
    assert (await _approve(client, first)).status_code == 200  # type: ignore[attr-defined]
    assert await both() == ("2", "1")
    first = await _current(session, first)
    undone = await client.patch(
        f"/proposals/{first.id}/undo",
        data={"expected_updated_at": first.updated_at.isoformat()},
        headers={**_ROW, "HX-Target": f"rename-row-{first.id}"},
    )
    assert undone.status_code == 200
    assert await both() == ("3", "0")
    bulk = await client.patch(
        "/proposals/bulk",
        data={"action": "approve_eligible", "review_tokens": [_token(await _current(session, p)) for p in (first, second)]},
        headers=_ROW,
    )
    assert bulk.status_code == 200
    assert await both() == ("1", "2")
    rejected = await client.patch(
        f"/proposals/{third.id}/reject",
        data={"expected_updated_at": third.updated_at.isoformat()},
        headers={**_ROW, "HX-Target": f"rename-row-{third.id}"},
    )
    assert rejected.status_code == 200
    assert await both() == ("0", "2")
    # The cache the 5 s poll reads holds the same two numbers, so the poll cannot move the rail back.
    cached = review_counts.get_cached_review_counts()
    assert (cached["reviewPending"], cached["executeReady"]) == (0, 2)


@pytest.mark.asyncio
async def test_a_failed_execute_ready_read_is_a_dash_not_a_stale_number(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ready read failing must not leave the old number on the rail: the seed writes null, the review count is unaffected."""

    async def boom(_session: object) -> int:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr("phaze.routers.shell.stage_context.read_live_execute_ready", boom)
    review_counts.note_execute_ready(7)
    html = (await client.get("/proposals/review-counts", headers=_ROW)).text
    assert _ready_seed(html) == "null"
    assert review_counts.get_cached_review_counts()["executeReady"] == 7  # unknown is not a measurement: the cache is left alone
