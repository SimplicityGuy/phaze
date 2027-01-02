# ruff: noqa: F811
"""phaze-np6nr: POST /execution/start runs the list the confirm dialog showed, or nothing, and says why.

The dialog posts ``selection_version`` (the version of the selection it lists) and ``listed_total`` (the
count on its button). A changed selection claims nothing, leaves no batch and no Redis state, and sends
the operator back to a freshly rendered Apply workspace that says the list changed, with the old and new
counts. A batch already running is shown instead of that message; rows already claimed by another click
are said to have started.

Real application, real PostgreSQL session and the seat's real Redis; only the broker enqueue is a double
(``app_client`` from ``test_execution_claim``).
"""

from __future__ import annotations

from datetime import timedelta
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING
import uuid

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import func, select, update

from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.routers.agent_exec_batches import ACTIVE_DISPATCH_KEY
from phaze.services.execution_dispatch import _CHUNK_SIZE, claim_approved_proposals, get_approved_dispatch_selection
from phaze.services.execution_preflight import LISTING_CAP
from tests._approved_content import approved_content
from tests._execute_start import current_selection_version
from tests.review.routers.test_execution_claim import _agent, _proposal, app_client, redis_client  # noqa: F401  (fixtures)
from tests.review.routers.test_execution_inflight import _REFUSAL


if TYPE_CHECKING:
    from unittest.mock import AsyncMock

    from httpx import AsyncClient, Response
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession


_HTMX = {"HX-Request": "true"}


class _Dialog(SimpleNamespace):
    version: str
    listed_total: str
    button: str


async def _open_dialog(client: AsyncClient) -> _Dialog:
    """Render the Apply workspace and read what its confirm dialog would post."""
    soup = BeautifulSoup((await client.get("/s/apply", headers=_HTMX)).text, "html.parser")
    form = soup.select_one('#apply-confirm form[hx-post="/execution/start"]')
    assert form is not None, "the confirm dialog is not rendered"
    fields = {field["name"]: field["value"] for field in form.select("input[type=hidden]")}
    return _Dialog(version=fields["selection_version"], listed_total=fields["listed_total"], button=form.select_one("button").get_text(strip=True))  # type: ignore[union-attr]


async def _confirm(client: AsyncClient, dialog: _Dialog, *, htmx: bool = True) -> Response:
    return await client.post(
        "/execution/start", data={"selection_version": dialog.version, "listed_total": dialog.listed_total}, headers=_HTMX if htmx else None
    )


def _refusal(response: Response) -> dict[str, object]:
    assert response.status_code == 200, response.text
    location = json.loads(response.headers["HX-Location"])
    assert location["path"] == "/s/apply"
    assert location["target"] == "#stage-workspace"
    assert location["push"] == "false", "a reload must not show the notice again"
    return dict(location["values"])


async def _landed(client: AsyncClient, response: Response) -> str:
    """Follow a start that sent work to the Apply workspace its HX-Location names (phaze-kpvij), and return that page's text."""
    assert response.status_code == 200, response.text
    location = json.loads(response.headers["HX-Location"])
    assert (location["path"], location["target"], location["push"]) == ("/s/apply", "#stage-workspace", "false")
    page = await client.get("/s/apply", params=location["values"], headers=_HTMX)
    return " ".join(BeautifulSoup(page.text, "html.parser").get_text(" ").split())


async def _nothing_claimed(session: AsyncSession, redis_client: redis_async.Redis, enqueue: AsyncMock) -> None:
    session.expire_all()
    claimed = (await session.execute(select(RenameProposal.id).where(RenameProposal.exec_batch_id.is_not(None)))).first()
    assert claimed is None, "a refused start left a claim behind"
    statuses = set((await session.execute(select(RenameProposal.status))).scalars())
    assert ProposalStatus.EXECUTING.value not in statuses
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) is None, "a refused start left the dispatch lock behind"
    assert [key async for key in redis_client.scan_iter(match="exec:*")] == [], "a refused start seeded a batch"
    assert enqueue.await_count == 0


async def _notice(client: AsyncClient, values: dict[str, object]) -> tuple[str, BeautifulSoup]:
    soup = BeautifulSoup((await client.get("/s/apply", params=values, headers=_HTMX)).text, "html.parser")
    notice = soup.select_one("#apply-execute-refused")
    assert notice is not None, "the refused start's reason is not shown"
    assert notice.get("role") == "alert"
    # The heading and the sentence; the icon beside them is aria-hidden.
    return " ".join(part.get_text(" ", strip=True) for part in notice.select("h2, p")), soup


# The dialog posts the version of the list it shows


async def test_the_dialog_posts_the_version_of_the_list_it_shows_and_the_count_on_its_button(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    for _ in range(3):
        await _proposal(session)

    dialog = await _open_dialog(client)

    assert dialog.version == await current_selection_version(session)
    assert dialog.listed_total == "3"
    assert dialog.button == "Execute 3", "listed_total counts the same thing as the button"


# A changed list claims nothing and shows the new list


async def test_a_row_approved_after_the_dialog_loaded_claims_nothing_and_shows_the_new_list(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    await _agent(session)
    for _ in range(2):
        await _proposal(session)
    dialog = await _open_dialog(client)
    added = await _proposal(session, name="added-later")

    values = _refusal(await _confirm(client, dialog))

    assert values == {"execute_refused": "changed", "was": "2"}
    await _nothing_claimed(session, redis_client, enqueue)
    text, soup = await _notice(client, values)
    assert text == (
        "The list changed The approved moves changed after this list was shown. Nothing was moved. Was 2, now 3. Check the list below and press Execute again."
    )
    assert "added-later.mp3" in soup.select_one("#apply-confirm").get_text()  # type: ignore[union-attr]
    assert (await session.get(RenameProposal, added.id)).status == ProposalStatus.APPROVED.value  # type: ignore[union-attr]
    # The new dialog carries the new version, and confirming it runs.
    again = await _open_dialog(client)
    assert again.version != dialog.version
    assert "Dispatched 3 proposals" in await _landed(client, await _confirm(client, again))


async def test_a_row_undone_after_the_dialog_loaded_claims_nothing_and_shows_the_new_count(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    await _agent(session)
    first = await _proposal(session)
    await _proposal(session)
    dialog = await _open_dialog(client)
    undone = await session.get(RenameProposal, first.id)
    assert undone is not None
    undone.status = ProposalStatus.PENDING.value
    await session.commit()

    values = _refusal(await _confirm(client, dialog))

    assert values == {"execute_refused": "changed", "was": "2"}
    await _nothing_claimed(session, redis_client, enqueue)
    text, _soup = await _notice(client, values)
    assert "Nothing was moved. Was 2, now 1." in text


async def test_a_row_edited_after_the_dialog_loaded_claims_nothing_and_says_the_moves_changed(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    await _agent(session)
    edited = await _proposal(session, proposed_filename="Before Edit.mp3")
    await _proposal(session)
    dialog = await _open_dialog(client)
    row = await session.get(RenameProposal, edited.id)
    assert row is not None
    row.proposed_filename = "After Edit.mp3"
    await session.commit()

    values = _refusal(await _confirm(client, dialog))

    await _nothing_claimed(session, redis_client, enqueue)
    text, soup = await _notice(client, values)
    assert "Nothing was moved. The number is the same, 2, but some of the moves changed." in text
    dialog_text = soup.select_one("#apply-confirm").get_text()  # type: ignore[union-attr]
    assert "After Edit.mp3" in dialog_text
    assert "Before Edit.mp3" not in dialog_text


async def test_a_moved_source_or_a_new_scan_root_also_refuses(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """Neither touches the proposal row, and both change what the dialog showed."""
    client, enqueue = app_client
    await _agent(session)
    listed = await _proposal(session)
    proposal = await session.get(RenameProposal, listed.id)
    assert proposal is not None
    dialog = await _open_dialog(client)
    file = await session.get(FileRecord, proposal.file_id)
    assert file is not None
    file.current_path = "/music/in/somewhere-else.mp3"
    await session.commit()
    assert _refusal(await _confirm(client, dialog))["execute_refused"] == "changed"

    dialog = await _open_dialog(client)
    agent = await session.get(Agent, "agent-a")
    assert agent is not None
    agent.scan_roots = ["/music", "/archive"]
    await session.commit()
    assert _refusal(await _confirm(client, dialog))["execute_refused"] == "changed"
    await _nothing_claimed(session, redis_client, enqueue)


async def test_a_start_with_no_version_is_refused_with_the_same_message(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """An old tab or a script that posts no version claims nothing, whatever is approved."""
    client, enqueue = app_client
    await _agent(session)
    await _proposal(session)

    assert _refusal(await client.post("/execution/start", headers=_HTMX)) == {"execute_refused": "changed"}
    plain = await client.post("/execution/start")
    assert plain.status_code == 409
    assert (
        plain.text == "The approved moves changed after this list was shown. Nothing was moved. Open Execute, check the list and press Execute again."
    )
    await _nothing_claimed(session, redis_client, enqueue)
    text, _soup = await _notice(client, {"execute_refused": "changed"})
    assert (
        text
        == "The list changed The approved moves changed after this list was shown. Nothing was moved. Check the list below and press Execute again."
    )


@pytest.mark.parametrize("raw", ["", "abc", "-1", "1.5", "1e3", "1234567890", "٣", " 2"])
async def test_a_listed_total_that_is_not_a_sane_number_is_dropped(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, raw: str
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)

    response = await client.post("/execution/start", data={"selection_version": "stale", "listed_total": raw}, headers=_HTMX)

    assert _refusal(response) == {"execute_refused": "changed"}


@pytest.mark.parametrize(
    ("params", "shown"),
    [
        ({"execute_refused": "bogus", "was": "2"}, False),
        ({"was": "2"}, False),
        ({"execute_refused": "changed", "was": "12345678901"}, True),
    ],
)
async def test_the_workspace_shows_a_notice_only_for_a_known_reason_and_a_sane_count(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, params: dict[str, str], shown: bool
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)
    soup = BeautifulSoup((await client.get("/s/apply", params=params, headers=_HTMX)).text, "html.parser")
    notice = soup.select_one("#apply-execute-refused")
    assert (notice is not None) is shown
    if notice is not None:
        assert "Was " not in notice.get_text() and "same" not in notice.get_text()


# The unchanged list runs exactly as listed


@pytest.mark.parametrize("count", [LISTING_CAP + 1, _CHUNK_SIZE + 1])
async def test_an_unchanged_list_claims_exactly_the_listed_selection_in_chunks_of_500(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, count: int
) -> None:
    client, enqueue = app_client
    await _agent(session)
    for index in range(count):
        session.add_all(_bulk_row(index))
    await session.commit()
    listed = [
        (item.proposal_id, item.source_path, item.proposed_path, item.proposed_filename)
        for items in (await get_approved_dispatch_selection(session)).groups.values()
        for item in items
    ]
    dialog = await _open_dialog(client)
    assert dialog.listed_total == str(count)

    response = await _confirm(client, dialog)

    assert f"Dispatched {count} proposals" in await _landed(client, response)
    chunks = [call.kwargs["payload"].proposals for call in enqueue.await_args_list]
    assert [len(chunk) for chunk in chunks] == [min(_CHUNK_SIZE, count - start) for start in range(0, count, _CHUNK_SIZE)]
    sent = [(item.proposal_id, item.source_path, item.proposed_path, item.proposed_filename) for chunk in chunks for item in chunk]
    assert sent == listed, "the dispatch sent the listed rows, in the listed order, with the listed paths"
    session.expire_all()
    executing = (await session.execute(select(RenameProposal.id).where(RenameProposal.status == ProposalStatus.EXECUTING.value))).scalars().all()
    assert sorted(executing) == sorted(row[0] for row in listed)


def _bulk_row(index: int) -> list[object]:
    file_id = uuid.uuid4()
    return [
        FileRecord(
            id=file_id,
            sha256_hash=f"{index:064d}",
            original_path=f"/music/in/bulk-{index:04d}.mp3",
            original_filename=f"bulk-{index:04d}.mp3",
            current_path=f"/music/in/bulk-{index:04d}.mp3",
            file_type="mp3",
            file_size=1_000,
            agent_id="agent-a",
        ),
        RenameProposal(
            id=uuid.uuid4(),
            file_id=file_id,
            proposed_filename=f"Bulk {index:04d}.mp3",
            proposed_path="performances/Example",
            confidence=0.95,
            status=ProposalStatus.APPROVED.value,
            approved_sha256=approved_content(file_id, ProposalStatus.APPROVED.value),
        ),
    ]


# A batch already running, and rows another click has claimed


async def test_a_repeat_click_with_a_live_batch_keeps_its_card_and_its_stream(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """The second click's version is stale (its rows are executing), but it is not told nothing moved."""
    client, enqueue = app_client
    await _agent(session)
    await _proposal(session)
    dialog = await _open_dialog(client)
    assert (await _confirm(client, dialog)).status_code == 200
    batch_id = await redis_client.get(ACTIVE_DISPATCH_KEY)

    again = await _confirm(client, dialog)

    assert again.status_code == 200
    assert "HX-Location" not in again.headers, "the running batch's card must not be swapped away"
    assert _REFUSAL in again.text
    assert f'sse-connect="/execution/progress/{batch_id}"' in again.text
    assert "Nothing was moved" not in again.text
    assert enqueue.await_count == 1


async def test_rows_claimed_by_another_click_before_its_batch_exists_are_said_to_have_started(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """The first click has committed its claim but not yet seeded Redis: the second is told the moves started."""
    client, enqueue = app_client
    await _agent(session)
    await _proposal(session)
    dialog = await _open_dialog(client)
    await claim_approved_proposals(session, uuid.uuid4())
    await session.commit()
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) is None

    values = _refusal(await _confirm(client, dialog))

    assert values == {"execute_refused": "started", "was": "1"}
    assert enqueue.await_count == 0
    text, _soup = await _notice(client, values)
    assert text == (
        "Already started These moves have already been started by another Execute. This click started nothing new. The list below is up to date."
    )
    assert "Nothing was moved" not in text
    plain = await client.post("/execution/start", data={"selection_version": dialog.version})
    assert plain.status_code == 409
    assert plain.text == "These moves have already been started by another Execute. This request started nothing new."


async def test_rows_stranded_executing_by_an_old_batch_do_not_make_a_changed_list_read_as_started(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """A dead batch's row still ``executing`` ten minutes on, not yet released, plus a changed list: the answer is "changed"."""
    client, enqueue = app_client
    await _agent(session)
    stranded = await _proposal(session)
    await claim_approved_proposals(session, uuid.uuid4())
    await session.execute(
        update(RenameProposal).where(RenameProposal.id == stranded.id).values(updated_at=func.statement_timestamp() - timedelta(minutes=10))
    )
    await session.commit()
    await _proposal(session)
    dialog = await _open_dialog(client)
    await _proposal(session)
    assert await redis_client.get(ACTIVE_DISPATCH_KEY) is None

    values = _refusal(await _confirm(client, dialog))

    assert values == {"execute_refused": "changed", "was": "1"}
    assert enqueue.await_count == 0
    text, _soup = await _notice(client, values)
    assert "Nothing was moved. Was 1, now 2." in text
    plain = await client.post("/execution/start", data={"selection_version": dialog.version})
    assert plain.status_code == 409
    assert plain.text.startswith("The approved moves changed after this list was shown. Nothing was moved.")


# The collision check still comes first


async def test_a_collision_that_appeared_after_the_dialog_loaded_gives_the_collision_answer(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, enqueue = app_client
    await _agent(session)
    await _proposal(session, proposed_filename="Same Name.mp3")
    dialog = await _open_dialog(client)
    await _proposal(session, proposed_filename="Same Name.mp3")

    response = await _confirm(client, dialog)

    assert response.status_code == 200
    assert "HX-Location" not in response.headers
    assert "Path collisions detected" in response.text
    await _nothing_claimed(session, redis_client, enqueue)
