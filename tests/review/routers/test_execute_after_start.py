# ruff: noqa: F811
"""phaze-kpvij: after Execute starts, the Apply workspace shows the batch it started, not the list it just sent.

Review R2 F1 [major]: right after confirming, the page still said "3 ready to execute" above a live
EXECUTE APPROVED button and listed the same three files; a second press answered with a warning.
Review R2 F13: a running batch sat above an amber "Execution unavailable" and showed no start time.
Review R3 F5: the dialog never said to back up first.

The browser half (one POST on a double press, the page the operator actually sees, the dialog's fit)
is ``tests/browser/test_execute_after_start.py``. Real PostgreSQL, the real Redis harness with the
real claim/release/promote Lua, and the real application. Only the per-agent broker enqueue is a double.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
import uuid

from bs4 import BeautifulSoup
import pytest

from phaze.routers.agent_exec_batches import ACTIVE_DISPATCH_KEY
from tests._execute_start import post_execute_start
from tests.review.routers.test_execution_claim import _agent, _proposal, app_client, redis_client  # noqa: F401  (fixtures)


if TYPE_CHECKING:
    from unittest.mock import AsyncMock

    from httpx import AsyncClient, Response
    import redis.asyncio as redis_async
    from sqlalchemy.ext.asyncio import AsyncSession


pytestmark = pytest.mark.asyncio

_HTMX = {"HX-Request": "true"}


def _location(response: Response) -> dict[str, object]:
    assert response.status_code == 200, response.text
    assert response.text == "", "a start that sent work answers with a redirect, not a card"
    return dict(json.loads(response.headers["HX-Location"]))


async def _apply(client: AsyncClient, params: dict[str, str] | None = None) -> BeautifulSoup:
    return BeautifulSoup((await client.get("/s/apply", params=params, headers=_HTMX)).text, "html.parser")


def _text(node: object) -> str:
    return " ".join(node.get_text(" ").split()) if node is not None else ""  # type: ignore[attr-defined]


def _execute_button(soup: BeautifulSoup) -> object:
    button = soup.select_one('button[aria-label^="Review and execute"]')
    assert button is not None
    return button


async def test_an_htmx_start_sends_the_operator_to_a_fresh_workspace_that_shows_the_batch(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """Acceptance 1, server half: the header, the button and the list all show the running batch; nothing sent is offered again."""
    client, _enqueue = app_client
    await _agent(session)
    for name in ("alpha-take", "bravo-take", "charlie-take"):
        await _proposal(session, name=name)

    location = _location(await post_execute_start(client, session, headers=_HTMX))
    batch_id = await redis_client.get(ACTIVE_DISPATCH_KEY)

    assert (location["path"], location["target"], location["swap"], location["push"]) == ("/s/apply", "#stage-workspace", "innerHTML", "false")
    assert location["values"] == {"started": batch_id}, "no revoked rows, so no skipped count rides along"

    soup = await _apply(client, location["values"])  # type: ignore[arg-type]
    subcount = soup.select_one("#stage-workspace-subcount [x-text]") or soup.select_one('[x-text^="\'Batch running"]')
    assert subcount is not None
    assert subcount["x-text"] == "'Batch running: 3 proposals · 0 approved, waiting · 0 still needing review'"
    assert "ready to execute" not in subcount["x-text"]
    button = _execute_button(soup)
    assert button.has_attr("disabled"), "Execute stays live over the batch it just started"  # type: ignore[attr-defined]
    assert button["aria-describedby"] == "apply-batch-running-reason"  # type: ignore[index]
    assert "It comes back on by itself when the batch ends" in _text(soup.select_one("#apply-batch-running-reason"))
    assert soup.select_one("#apply-confirm") is None, "the dialog that would send the same files again is still on the page"
    card = _text(soup.select_one("#apply-execute-response"))
    assert "Dispatched 3 proposals" in card, "the batch this press started is not named as just dispatched"
    assert "Batch in progress" not in card
    assert "A batch is already running" not in card, "the operator's own start is answered with a warning"
    assert soup.select_one("[data-execute-moves]") is None, "the files just sent are listed again as ready to move"
    assert "Execution unavailable" not in _text(soup)
    assert "No approved operations ready to execute" not in _text(soup)


async def test_a_running_batch_shows_when_it_started_and_no_execution_unavailable(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """Acceptance 4 (review R2 F13), on a plain reload of the page mid-batch."""
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)
    assert (await post_execute_start(client, session)).status_code == 200
    batch_id = await redis_client.get(ACTIVE_DISPATCH_KEY)
    await redis_client.hset(f"exec:{batch_id}", "started_at", "2026-12-27T14:02:09.123456+00:00")

    soup = await _apply(client)

    started = soup.select_one("[data-batch-started] time")
    assert started is not None, "the running batch shows no start time"
    assert started["datetime"] == "2026-12-27T14:02:09Z"
    assert _text(started) == "2026-12-27 14:02:09 UTC"
    assert "Execution unavailable" not in _text(soup)
    assert soup.select_one("#apply-blocked-reason") is None
    assert "Batch in progress: 1 proposal" in _text(soup.select_one("#apply-execute-response")), "a reload is not the press that started it"


async def test_a_row_approved_while_a_batch_runs_waits_and_is_not_offered(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session, name="in-batch")
    assert (await post_execute_start(client, session)).status_code == 200
    await _proposal(session, name="approved-later")

    soup = await _apply(client)

    assert _execute_button(soup).has_attr("disabled")  # type: ignore[attr-defined]
    assert soup.select_one("#apply-confirm") is None
    moves = _text(soup.select_one("[data-execute-moves]"))
    assert moves.startswith("Approved, waiting for the running batch — 1 file")
    assert "approved-later.mp3" in moves
    assert "in-batch.mp3" not in moves
    assert "Waiting for the running batch — 1 operation" in _text(soup)
    assert "Will run —" not in _text(soup)


async def test_a_start_that_skipped_revoked_rows_carries_the_notice_over(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    client, _enqueue = app_client
    await _agent(session)
    await _agent(session, "agent-gone", revoked=True)
    await _proposal(session)
    await _proposal(session, agent_id="agent-gone")

    location = _location(await post_execute_start(client, session, headers=_HTMX))

    assert location["values"] == {"started": await redis_client.get(ACTIVE_DISPATCH_KEY), "skipped_revoked": "1"}
    card = _text((await _apply(client, location["values"])).select_one("#apply-execute-response"))  # type: ignore[arg-type]
    assert "Some proposals skipped" in card
    assert "1 approved proposal could not be dispatched because its agent has been revoked" in card


async def test_a_start_that_sent_nothing_still_answers_with_its_card(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """Every approved row is on a revoked agent: nothing is sent, so there is no batch to show, and the body says so."""
    client, _enqueue = app_client
    await _agent(session, "agent-gone", revoked=True)
    await _proposal(session, agent_id="agent-gone")

    response = await post_execute_start(client, session, headers=_HTMX)

    assert "HX-Location" not in response.headers
    assert "No approved proposals to execute." in response.text


async def test_the_started_value_is_only_a_key_to_look_up(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """An id naming no batch, one naming a batch that is not the running one, junk, and a skipped count without a real start show nothing."""
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)
    assert (await post_execute_start(client, session)).status_code == 200
    running = await redis_client.get(ACTIVE_DISPATCH_KEY)
    other = str(uuid.uuid4())
    await redis_client.hset(f"exec:{other}", mapping={"status": "running", "total": "9"})

    for params in (
        {"started": str(uuid.uuid4()), "skipped_revoked": "4"},
        {"started": other, "skipped_revoked": "4"},
        {"started": "not-a-uuid", "skipped_revoked": "4"},
        {"started": "<script>alert(1)</script>"},
        {"batch": other},
    ):
        soup = await _apply(client, params)
        card = _text(soup.select_one("#apply-execute-response"))
        assert "Batch in progress: 1 proposal" in card, params
        assert "Dispatched" not in card, params
        assert "Some proposals skipped" not in card, params
        assert "<script>" not in str(soup.select_one("#apply-execute-response")), params
        assert f"/execution/progress/{running}" in str(soup), params

    for raw in ("-1", "1e3", "\u0661", "1234567", "2 ", "0x1"):
        card = _text((await _apply(client, {"started": running, "skipped_revoked": raw})).select_one("#apply-execute-response"))
        assert "Dispatched 1 proposal" in card, raw
        assert "Some proposals skipped" not in card, raw


async def test_a_batch_that_has_ended_keeps_its_card_and_execute_comes_back(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """The page the card asks for when its batch ends (``batch=<id>``): final counts, no stream, Execute live again."""
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)
    assert (await post_execute_start(client, session)).status_code == 200
    batch_id = await redis_client.get(ACTIVE_DISPATCH_KEY)
    running = await _apply(client)
    refresh = running.select_one("[data-batch-end-refresh]")
    assert refresh is not None, "a running card has nothing that brings Execute back when the batch ends"
    assert refresh["hx-get"] == f"/s/apply?batch={batch_id}"
    assert refresh["hx-trigger"] == "sse:complete, sse:complete_with_errors, sse:cancelled, sse:stopped"
    assert refresh["hx-target"] == "#stage-workspace"
    await redis_client.hset(f"exec:{batch_id}", mapping={"status": "complete", "completed": "1"})
    await redis_client.delete(ACTIVE_DISPATCH_KEY)
    await _proposal(session, name="next-one")

    soup = await _apply(client, {"batch": str(batch_id)})

    card = soup.select_one("#apply-execute-response")
    assert "Execution complete. All 1 files renamed successfully." in _text(card)
    assert card.select_one("[sse-connect]") is None, "an ended batch's card opens a stream that would replay its end"  # type: ignore[union-attr]
    assert card.select_one("[data-batch-end-refresh]") is None, "an ended card would refresh the page again"  # type: ignore[union-attr]
    assert card.select_one("[data-cancel-batch]") is None  # type: ignore[union-attr]
    assert not _execute_button(soup).has_attr("disabled"), "Execute did not come back when the batch ended"  # type: ignore[attr-defined]
    assert soup.select_one("#apply-confirm") is not None
    assert "1 ready to execute" in soup.select_one("[x-text]")["x-text"]  # type: ignore[index]


async def test_a_batch_the_reconciler_stopped_says_so_and_why_and_execute_comes_back(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis
) -> None:
    """phaze-d3m3b acceptance 3: Execute shows that the batch stopped, and why, in plain words."""
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)
    assert (await post_execute_start(client, session)).status_code == 200
    batch_id = await redis_client.get(ACTIVE_DISPATCH_KEY)
    reason = "The job on agent agent-a failed: OSError: [Errno 5] Input/output error"
    await redis_client.hset(f"exec:{batch_id}", mapping={"status": "stopped", "stopped_reason": reason})
    await redis_client.delete(ACTIVE_DISPATCH_KEY)
    await _proposal(session, name="back-in-approved")

    soup = await _apply(client, {"batch": str(batch_id)})

    card = soup.select_one("#apply-execute-response")
    assert _text(card.select_one("[data-batch-stopped]")) == (  # type: ignore[union-attr]
        f"Batch stopped. {reason} 0 completed and 0 failed before it stopped."
        " The files it still held are back in Approved: press Execute to try them again."
    )
    assert card.select_one("[sse-connect]") is None  # type: ignore[union-attr]
    assert card.select_one("[data-cancel-batch]") is None  # type: ignore[union-attr]
    assert not _execute_button(soup).has_attr("disabled"), "Execute came back"  # type: ignore[attr-defined]


async def test_the_dialog_says_to_back_up_first(app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession) -> None:
    """Acceptance 3 (review R3 F5)."""
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)

    dialog = (await _apply(client)).select_one("#apply-confirm")

    assert dialog is not None
    backup = dialog.select_one("[data-execute-backup]")
    assert backup is not None
    assert _text(backup) == "Back up first: run just backup-db . After the move, the old paths are kept only in the database."
    assert _text(backup.select_one("code")) == "just backup-db"
    assert "max-w-4xl" in dialog["class"], "the dialog that lists files is the wide one"


async def test_the_confirm_form_sends_one_request_however_often_it_is_pressed(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession
) -> None:
    """Acceptance 2, markup half: the browser half counts the POSTs."""
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)

    form = (await _apply(client)).select_one('#apply-confirm form[hx-post="/execution/start"]')

    assert form is not None
    assert form["hx-disabled-elt"] == "find button"
    assert form["hx-sync"] == "this:drop"


@pytest.mark.parametrize("raw", [None, "", "yesterday", "2026-13-45T99:00:00"])
async def test_a_batch_whose_start_time_is_missing_or_unreadable_shows_none(
    app_client: tuple[AsyncClient, AsyncMock], session: AsyncSession, redis_client: redis_async.Redis, raw: str | None
) -> None:
    """A hash written before started_at existed, or a hand-edited one, renders the card without a start line, never a 500."""
    client, _enqueue = app_client
    await _agent(session)
    await _proposal(session)
    assert (await post_execute_start(client, session)).status_code == 200
    batch_id = await redis_client.get(ACTIVE_DISPATCH_KEY)
    if raw is None:
        await redis_client.hdel(f"exec:{batch_id}", "started_at")
    else:
        await redis_client.hset(f"exec:{batch_id}", "started_at", raw)

    soup = await _apply(client)

    assert "Batch in progress: 1 proposal" in _text(soup.select_one("#apply-execute-response"))
    assert soup.select_one("[data-batch-started]") is None
