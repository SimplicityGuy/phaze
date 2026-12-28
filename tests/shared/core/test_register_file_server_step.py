"""phaze-yic78: Summary, Discover and Agents give an install with no file server one step, and the next step follows the operator's own work.

Acceptance, by test:

* no registered agent -> the one recommended step is to register a file server, with the working command, on Summary,
  Discover and Agents; no template says psql: ``test_the_fresh_install_step_*``, ``test_discover_*``, ``test_agents_*``,
  ``test_no_template_tells_the_operator_to_use_psql``
* changes to review + an unrelated incident -> review; an incident that blocks the work still wins: ``test_review_*``,
  ``test_execute_*``
* Summary's ready count equals Execute's for the same data: ``test_summary_ready_count_*``
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import re
import shlex
from typing import TYPE_CHECKING, Any

from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
import pytest
from sqlalchemy import delete

from phaze import cli
from phaze.models.agent import Agent
from phaze.routers.shell.summary import _cached_ready_to_execute, _get_summary_aggregates
from phaze.services.execution_preflight import PreflightUpgradeAgent, get_execution_preflight
from phaze.services.pipeline import review_counts
from phaze.web.template_globals import ADD_FILE_SERVER_COMMAND, register_page_name_globals
from tests._execute_capability import execute_capable_status
from tests.review.routers.test_execution_claim import _proposal
from tests.shared.core.test_summary_overview import _derive, _progress


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


_TEMPLATES = Path(__file__).resolve().parents[3] / "src" / "phaze" / "templates"


def _env() -> Environment:
    env = Environment(loader=FileSystemLoader(str(_TEMPLATES)), autoescape=True)
    register_page_name_globals(env)
    return env


def _render(template: str, **context: Any) -> BeautifulSoup:
    return BeautifulSoup(_env().get_template(template).render(**context), "html.parser")


def _text(soup: BeautifulSoup) -> str:
    return " ".join(soup.get_text(" ", strip=True).split())


def _stopped_agent() -> PreflightUpgradeAgent:
    return PreflightUpgradeAgent("store-a", "store-a", 3, (), "dead", "8m ago")


# --- the command works as pasted -------------------------------------------------------------------------------------------------


def test_the_printed_command_runs_as_pasted_and_prints_the_token_and_queue(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI's own checks (id charset, absolute scan root) accept it, and it prints the two values the next step needs."""
    prefix = "docker compose exec api uv run phaze "
    assert ADD_FILE_SERVER_COMMAND.startswith(prefix)
    seen: list[tuple[str, str, list[str], str]] = []

    async def fake_run_add(agent_id: str, name: str, scan_roots: list[str], kind: str = "fileserver") -> str:
        seen.append((agent_id, name, scan_roots, kind))
        return "phaze_agent_TOKEN"

    monkeypatch.setattr(cli, "_run_add", fake_run_add)

    assert cli.main(shlex.split(ADD_FILE_SERVER_COMMAND.removeprefix(prefix))) == 0

    assert seen == [("fileserver-1", "File Server 1", ["/data/music"], "fileserver")]
    out = capsys.readouterr().out
    assert "phaze_agent_TOKEN" in out
    assert "phaze-agent-fileserver-1" in out


# --- Summary ---------------------------------------------------------------------------------------------------------------------


def test_the_fresh_install_step_is_to_register_a_file_server_with_the_command() -> None:
    summary = _derive(_progress(total=0), active_fileservers=0, registered_fileservers=0, revoked_fileservers=0)

    recommended = summary["recommended"]
    assert recommended["title"] == "Register a file server"  # type: ignore[index]
    assert recommended["command"] == ADD_FILE_SERVER_COMMAND  # type: ignore[index]
    assert recommended["href"] == "/s/agents"  # type: ignore[index]
    for words in (recommended["title"], recommended["detail"]):  # type: ignore[index]
        assert "psql" not in words
    assert "PHAZE_AGENT_TOKEN" in recommended["detail"]  # type: ignore[index]
    assert summary["needs_file_server"] is True
    (incident,) = summary["attention"]  # type: ignore[misc]
    assert incident["title"] == "Register a file server" and incident["command"] == ADD_FILE_SERVER_COMMAND


def test_the_fresh_install_step_beats_review_and_every_incident() -> None:
    summary = _derive(_progress(), registered_fileservers=0, revoked_fileservers=0, proposal_pending=5, ready_to_execute=2)

    assert summary["recommended"]["title"] == "Register a file server"  # type: ignore[index]


def test_where_every_file_server_was_revoked_the_step_is_still_to_register_one_and_never_to_start_it() -> None:
    summary = _derive(_progress(total=0), active_fileservers=0, registered_fileservers=0, revoked_fileservers=2)

    detail = summary["recommended"]["detail"]  # type: ignore[index]
    assert summary["recommended"]["title"] == "Register a file server"  # type: ignore[index]
    assert "has been revoked, and a revoked one cannot be started again" in detail
    assert "Register a new one" in detail
    assert "just up-agent" in detail  # only as the step AFTER registering, once the new token is in the file server's .env
    assert not detail.startswith("Start")


def test_a_registered_file_server_that_is_only_stopped_is_not_a_fresh_install() -> None:
    summary = _derive(_progress(total=0), active_fileservers=0, registered_fileservers=1, revoked_fileservers=0)

    assert summary["needs_file_server"] is False
    assert summary["recommended"]["title"] == "Review pipeline incidents"  # type: ignore[index]
    assert "Register" not in summary["attention"][0]["title"]  # type: ignore[index]


def test_an_unmeasured_registration_count_never_claims_a_fresh_install() -> None:
    summary = _derive(_progress(total=0), active_fileservers=1, registered_fileservers=None)

    assert summary["needs_file_server"] is False
    assert summary["recommended"]["href"] == "/s/discover"  # type: ignore[index]


def test_summary_renders_the_command_as_a_copyable_block_in_the_recommendation() -> None:
    summary = _derive(_progress(total=0), active_fileservers=0, registered_fileservers=0, revoked_fileservers=0)

    soup = _render("shell/partials/summary_overview.html", summary=summary)

    block = soup.select_one("#next-action-title ~ [data-add-file-server-command]")
    assert block is not None and block.get_text(strip=True) == ADD_FILE_SERVER_COMMAND


# --- review before incidents -----------------------------------------------------------------------------------------------------


def test_review_comes_first_while_changes_wait_and_an_unrelated_incident_is_one_line_under_it() -> None:
    progress = _progress(metadata={"not_started": 0, "failed": 1})
    summary = _derive(progress, proposal_pending=70, proposal_approved=65, ready_to_execute=65)

    recommended = summary["recommended"]
    assert recommended["title"] == "Review 70 proposed changes"  # type: ignore[index]
    assert recommended["href"] == "/s/rename"  # type: ignore[index]
    assert recommended["detail"].endswith("1 incident needs attention below.")  # type: ignore[index]
    assert summary["attention"], "the incident is still listed in Needs Attention"
    assert "other" not in recommended["detail"], "the step is not itself an incident"  # type: ignore[index]


@pytest.mark.parametrize("paused", [True, False])
def test_a_paused_stage_does_not_hide_the_review_queue(paused: bool) -> None:
    """Reviewing stored proposals needs no stage to run, so a pause (the operator's own) blocks upstream work only."""
    summary = _derive(_progress(), proposal_pending=3, stage_paused={"metadata": paused, "analyze": False})

    assert summary["recommended"]["title"] == "Review 3 proposed changes"  # type: ignore[index]


def test_execute_is_next_once_nothing_waits_for_review() -> None:
    progress = _progress(metadata={"not_started": 0, "failed": 1})
    summary = _derive(progress, proposal_pending=0, proposal_approved=65, ready_to_execute=60)

    assert summary["recommended"]["title"] == "Execute 60 approved changes"  # type: ignore[index]
    assert summary["recommended"]["href"] == "/s/apply"  # type: ignore[index]


def test_execute_with_nothing_ready_is_not_recommended() -> None:
    summary = _derive(_progress(), proposal_pending=0, proposal_approved=3, ready_to_execute=0)

    assert not str(summary["recommended"]["title"]).startswith("Execute")  # type: ignore[index]


def test_an_incident_that_blocks_execute_still_wins_over_it_no_file_server_online() -> None:
    summary = _derive(_progress(), proposal_pending=0, proposal_approved=5, ready_to_execute=5, active_fileservers=0, registered_fileservers=1)

    assert summary["recommended"]["title"] == "Review pipeline incidents"  # type: ignore[index]


def test_an_incident_that_blocks_execute_still_wins_over_it_agent_holding_approved_work_is_not_ready() -> None:
    summary = _derive(_progress(), proposal_pending=0, proposal_approved=5, ready_to_execute=0, blocked_agents=[_stopped_agent()])

    assert summary["recommended"]["title"] == "Review pipeline incidents"  # type: ignore[index]
    (item,) = (one for one in summary["attention"] if one["id"] == "execute-agents-blocked")  # type: ignore[attr-defined,index]
    # The Execute page's own sentences: which agent, stopped or old, last seen when, and the command.
    assert "store-a is not reporting (last seen 8m ago)." in item["detail"]
    assert "Start store-a: run just up-agent on its host" in item["detail"]
    assert item["count"] == 3 and item["href"] == "/s/apply"


# --- the Summary tile is Execute's number ----------------------------------------------------------------------------------------


def test_summary_tile_shows_the_ready_count_and_says_what_the_rest_is() -> None:
    summary = _derive(_progress(), proposal_approved=65, ready_to_execute=60)

    soup = _render("shell/partials/summary_overview.html", summary=summary)
    text = _text(soup)

    assert "Ready to execute 60 of 65 approved; the rest cannot be sent now" in text


def test_summary_tile_falls_back_to_approved_when_the_ready_count_is_not_measured() -> None:
    summary = _derive(_progress(), proposal_approved=65, ready_to_execute=None)

    text = _text(_render("shell/partials/summary_overview.html", summary=summary))

    assert "Approved now 65" in text and "Ready to execute" not in text


async def test_summary_ready_count_is_the_one_the_execute_page_shows_for_the_same_data(session: AsyncSession) -> None:
    session.add(Agent(id="nas-ok", name="nas-ok", scan_roots=["/music"], last_seen_at=datetime.now(UTC), last_status=execute_capable_status()))
    session.add(
        Agent(id="nas-old", name="nas-old", scan_roots=["/music"], last_seen_at=datetime.now(UTC), last_status={"agent_version": "2026.11.0"})
    )
    await session.commit()
    await _proposal(session, agent_id="nas-ok")
    await _proposal(session, agent_id="nas-ok", proposed_filename="../escape.mp3")
    await _proposal(session, agent_id="nas-old")

    preflight = await get_execution_preflight(session, pending=0, rejected=0)
    counts = await review_counts._read_review_counts(session)
    cached = {**counts[0], "executeReady": await review_counts.count_ready(counts[1])}
    review_counts._review_cache.update(cached)
    review_counts._review_cache_available = True
    review_counts._review_cache_measured_at = review_counts.time.monotonic()

    assert preflight.total == 1
    assert _cached_ready_to_execute() == preflight.total


def test_summary_ready_count_is_unknown_until_the_rail_has_measured_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_counts, "_review_cache_available", False)

    assert _cached_ready_to_execute() is None


async def test_the_aggregates_count_registered_and_revoked_file_servers(session: AsyncSession) -> None:
    baseline = await _get_summary_aggregates(session)
    session.add_all(
        [
            Agent(id="fs-one", name="fs-one", scan_roots=["/a"]),
            Agent(id="fs-two", name="fs-two", scan_roots=["/b"]),
            Agent(id="fs-gone", name="fs-gone", scan_roots=["/c"], revoked_at=datetime.now(UTC)),
            Agent(id="burst", name="burst", scan_roots=[], kind="compute"),
        ]
    )
    await session.commit()

    aggregates = await _get_summary_aggregates(session)

    assert (
        aggregates["registered_fileservers"] - baseline["registered_fileservers"],
        aggregates["revoked_fileservers"] - baseline["revoked_fileservers"],
    ) == (2, 1)  # type: ignore[operator]


# --- Discover, Agents, the first-scan screen --------------------------------------------------------------------------------------


def test_the_review_link_keeps_its_spaces() -> None:
    """``inline-flex`` drops the whitespace around a child element, so the three words sit in ONE span (R2 F14)."""
    summary = _derive(_progress(metadata={"not_started": 0, "failed": 1}), proposal_pending=70)

    soup = _render("shell/partials/summary_overview.html", summary=summary)

    link = soup.select_one("a[data-review-changes]")
    assert link is not None
    label = link.find("span")
    assert label is not None and " ".join(label.get_text().split()) == "Review 70 changes"
    assert [child.name for child in link.children if getattr(child, "name", None)] == ["span", "span"]
    assert not [node for node in link.children if isinstance(node, str) and node.strip()], "no loose text next to the flex children"


def test_discover_without_a_file_server_shows_the_step_and_no_live_start_scan() -> None:
    soup = _render("pipeline/partials/trigger_scan_card.html", agents=[])

    assert "Register a file server" in _text(soup)
    assert soup.select_one("[data-add-file-server-command]") is not None
    assert soup.select_one("button[type=submit]") is None and soup.select_one("select#scan-agent") is None
    assert "psql" not in _text(soup)


def test_discover_with_a_file_server_keeps_the_scan_form() -> None:
    agent = Agent(id="fs-one", name="fs-one", scan_roots=["/a"])

    soup = _render("pipeline/partials/trigger_scan_card.html", agents=[agent])

    assert soup.select_one("select#scan-agent") is not None and soup.select_one("button[data-hx-guard]") is not None
    assert soup.select_one("[data-add-file-server-command]") is None


def test_the_first_scan_screen_without_a_file_server_shows_the_same_step() -> None:
    soup = _render("pipeline/partials/empty_state.html", agents=[])

    assert "Register a file server" in _text(soup)
    assert soup.select_one("[data-add-file-server-command]") is not None


async def test_agents_without_a_file_server_shows_the_step_and_never_psql(client: AsyncClient, session: AsyncSession) -> None:
    await session.execute(delete(Agent))
    await session.commit()

    response = await client.get("/s/agents")

    soup = BeautifulSoup(response.text, "html.parser")
    assert response.status_code == 200
    assert "Register a file server" in _text(soup) and "psql" not in _text(soup)
    block = soup.select_one("[data-add-file-server-command]")
    assert block is not None and block.get_text(strip=True) == ADD_FILE_SERVER_COMMAND


def test_no_template_tells_the_operator_to_use_psql() -> None:
    """Every template's rendered text, comments aside: nothing the operator reads says psql."""
    offenders = []
    for path in sorted(_TEMPLATES.rglob("*.html")):
        visible = re.sub(r"\{#.*?#\}", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)
        if "psql" in visible:
            offenders.append(str(path.relative_to(_TEMPLATES)))
    assert offenders == []
