"""phaze-1cbyn: the Files table renders each file ONCE, and a failed stage says why in the row.

Before this bead ``/s/files`` rendered every file twice -- a ``<tr>`` for the desktop table and an
``<article>`` card for phones, one of them hidden by CSS -- so 50 rows cost two copies of every pill,
every status summary and every record-opening control (the 2026-12-14 review measured 998,158 bytes
for 50 rows on a 146-file seed, with 100 ``[data-record-row]`` elements). A failed stage showed only
a red cross; its stored reason was one click away on the record page.

The size budget below is measured on THIS module's own deterministic seed (``_seed_fifty``), so the
before and after numbers compare like with like:

* before (two layouts, at c9bcc4f4): ``GET /s/files?page_size=50`` = 1,042,294 bytes (fragment
  916,550), 100 ``[data-record-row]`` elements -- ``_TWO_LAYOUT_BYTES``.
* after (one layout, this bead): recorded on the bead; the test below holds it under half.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
import uuid

from bs4 import BeautifulSoup
import pytest

from phaze.models.analysis import AnalysisResult
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import RenameProposal


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


pytestmark = pytest.mark.integration

# A synthetic concert-set name of exactly 100 characters (the review: real set names run 60 to 100).
_TWO_LAYOUT_BYTES = 1_042_294
_LONG_NAME_STEM = "Synthetic Artist Collective - Live at the Example Festival Main Stage (Full Set) 2026-04-1"


def _long_name(index: int) -> str:
    """A 97-character synthetic set name; with the ``NN `` prefix ``_file`` adds, exactly 100."""
    return f"{_LONG_NAME_STEM}{index % 10}.mp3"


def _file(index: int) -> FileRecord:
    uid = uuid.uuid4()
    name = f"{index:02d} {_long_name(index)}"
    path = f"/synthetic/archive/sets/{name}"
    return FileRecord(
        agent_id="test-fileserver",
        id=uid,
        sha256_hash=uid.hex,
        original_path=path,
        original_filename=name,
        current_path=path,
        file_type="mp3",
        file_size=1000,
    )


async def _seed_fifty(session: AsyncSession) -> list[FileRecord]:
    """50 files in a fixed mix: failed metadata, failed analysis, done enrichment, a failed execute, untouched."""
    files = [_file(i) for i in range(50)]
    session.add_all(files)
    await session.commit()
    now = datetime.now(UTC)
    for i, file in enumerate(files):
        if i % 5 == 0:
            session.add(
                FileMetadata(file_id=file.id, failed_at=now, error_message=f"Metadata extraction failed: synthetic reason {i}\nTraceback line")
            )
        elif i % 5 in (1, 2):
            session.add(FileMetadata(file_id=file.id, title=f"Title {i}"))
        if i % 5 == 1:
            session.add(AnalysisResult(file_id=file.id, failed_at=now, error_message=f"Analysis failed: synthetic reason {i}"))
        elif i % 5 == 2:
            session.add(AnalysisResult(file_id=file.id, bpm=120, analysis_completed_at=now))
    await session.commit()
    proposal = RenameProposal(file_id=files[2].id, proposed_filename="renamed.mp3", confidence=0.9, status="failed")
    session.add(proposal)
    await session.commit()
    session.add(
        ExecutionLog(
            proposal_id=proposal.id,
            operation="rename",
            source_path=files[2].current_path,
            destination_path="/synthetic/archive/renamed.mp3",
            sha256_verified=False,
            status="failed",
            error_message="Destination already exists\nsecond line",
        )
    )
    await session.commit()
    return files


def _row(soup: BeautifulSoup, file: FileRecord) -> Any:
    row = soup.select_one(f'tr[data-record-row][hx-get="/record/{file.id}"]')
    assert row is not None, f"no row for {file.original_filename}"
    return row


@pytest.mark.asyncio
async def test_each_file_is_rendered_once(client: AsyncClient, session: AsyncSession) -> None:
    files = await _seed_fifty(session)
    body = (await client.get("/s/files?page_size=50")).text
    soup = BeautifulSoup(body, "html.parser")

    assert len(soup.select("[data-record-row]")) == 50
    assert soup.select("article") == []
    assert "files-mobile-" not in body
    for file in files:
        # The row itself and its Details button: two openers for one rendering of the file.
        assert body.count(f'hx-get="/record/{file.id}"') == 2
        assert len(soup.select(f'[id="files-current-status-{file.id}"]')) == 1
        assert len(soup.select(f'[id="files-stage-pill-metadata-{file.id}"]')) == 1


@pytest.mark.asyncio
async def test_fifty_row_response_is_under_half_the_two_layout_size(client: AsyncClient, session: AsyncSession) -> None:
    await _seed_fifty(session)
    full = await client.get("/s/files?page_size=50")
    assert full.status_code == 200
    assert len(full.content) < _TWO_LAYOUT_BYTES / 2, f"{len(full.content)} bytes for 50 rows; the two-layout page was {_TWO_LAYOUT_BYTES}"


@pytest.mark.asyncio
async def test_every_element_carries_its_table_role_for_the_card_layout(client: AsyncClient, session: AsyncSession) -> None:
    """The card layout changes CSS display, which can drop table semantics, so each role is explicit."""
    await _seed_fifty(session)
    soup = BeautifulSoup((await client.get("/pipeline/files?page_size=50", headers={"HX-Request": "true"})).text, "html.parser")
    table = soup.select_one("table.files-matrix")
    assert table is not None and table["role"] == "table"
    assert all(section.get("role") == "rowgroup" for section in table.select("thead, tbody"))
    assert all(tr.get("role") == "row" for tr in table.select("tr"))
    assert all(td.get("role") == "cell" for td in table.select("td"))
    assert all(th.get("role") in ("columnheader", "rowheader") for th in table.select("th"))
    for row in table.select("tr[data-record-row]"):
        labels = [label.get_text(strip=True) for label in row.select(".fm-label")]
        assert labels == ["Metadata", "Analyze", "Tracklist", "Propose", "Review", "Execute", "Current state"]
        assert all(label.get("aria-hidden") == "true" for label in row.select(".fm-label"))


@pytest.mark.asyncio
async def test_a_failed_stage_shows_the_first_line_of_its_stored_error_escaped(client: AsyncClient, session: AsyncSession) -> None:
    files = await _seed_fifty(session)
    hostile = _file(99)
    silent = _file(98)
    blank = _file(97)
    session.add_all([hostile, silent, blank])
    await session.commit()
    now = datetime.now(UTC)
    session.add(FileMetadata(file_id=hostile.id, failed_at=now, error_message='\n  <script>alert("x")</script> unreadable tag\nsecond line'))
    session.add(AnalysisResult(file_id=silent.id, failed_at=now, error_message=None))
    session.add(FileMetadata(file_id=blank.id, failed_at=now, error_message=" \n\t\n  "))
    await session.commit()
    body = (await client.get("/pipeline/files?page_size=100", headers={"HX-Request": "true"})).text
    soup = BeautifulSoup(body, "html.parser")

    reason = _row(soup, hostile).select_one('[data-failure-reason="metadata"]')
    assert reason is not None
    assert reason.get_text(" ", strip=True) == 'Metadata failed: <script>alert("x")</script> unreadable tag'
    assert "<script>alert" not in body
    assert "&lt;script&gt;alert(" in body
    assert "second line" not in body
    assert _row(soup, silent).select_one('[data-failure-reason="analyze"]').get_text(" ", strip=True) == "Analyze failed: no error detail recorded"
    # A stored error made only of blank lines has no first line to show, so it reads the same as none at all.
    assert _row(soup, blank).select_one('[data-failure-reason="metadata"]').get_text(" ", strip=True) == "Metadata failed: no error detail recorded"

    analyze = _row(soup, files[1]).select_one('[data-failure-reason="analyze"]')
    assert analyze.get_text(" ", strip=True) == "Analyze failed: Analysis failed: synthetic reason 1"
    execute = _row(soup, files[2]).select_one('[data-failure-reason="apply"]')
    assert execute.get_text(" ", strip=True) == "Execute failed: Destination already exists"
    assert "Traceback line" not in body
    # A row with no failed stage says nothing about failure.
    assert _row(soup, files[3]).select_one("[data-failure-reason]") is None


def _pill_state(row: Any, stage: str) -> str:
    pill = row.select_one(f'[id^="files-stage-pill-{stage}-"] [aria-label]')
    return str(pill["aria-label"]).split(": ", 1)[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("index", "stage", "failure_phrase"),
    [
        (0, "metadata", "failed, not terminal — the next metadata run (or Retry) picks it up"),
        (1, "analyze", "terminal failure — retry is manual"),
        (2, "apply", "failed — retry is manual"),
    ],
)
async def test_the_trace_and_the_table_agree_for_a_failed_file(
    client: AsyncClient, session: AsyncSession, index: int, stage: str, failure_phrase: str
) -> None:
    """phaze-1cbyn reproduced the review's disagreement on a fresh seed: a failed metadata stage is in the
    pending set by design, and the trace, which never named the stage's state, read "eligible ... no
    terminal failure" beside the table's red cross. The trace now states the table's own word for the
    stage, and says what the failure means for retry -- "manual" where only the operator re-runs it,
    and never "automatic", because nothing re-runs a failed metadata stage without the operator."""
    files = await _seed_fifty(session)
    file = files[index]
    soup = BeautifulSoup((await client.get("/pipeline/files?page_size=50", headers={"HX-Request": "true"})).text, "html.parser")
    table_state = _pill_state(_row(soup, file), stage)
    assert table_state == "failed"

    trace = BeautifulSoup((await client.get(f"/pipeline/files/{file.id}/trace/{stage}")).text, "html.parser")
    verdict = trace.select_one("[data-trace-state]")
    assert verdict is not None
    assert verdict["data-trace-state"] == "failed"
    label = {"metadata": "Metadata", "analyze": "Analyze", "apply": "Execute"}[stage]
    assert verdict.get_text(strip=True).startswith(f"{label}: {table_state} — ")
    text = trace.get_text(" ", strip=True)
    assert failure_phrase in text
    assert "no terminal failure" not in text
    assert "automatic" not in text.lower()


@pytest.mark.asyncio
async def test_the_trace_names_every_table_state(client: AsyncClient, session: AsyncSession) -> None:
    """Every stage of every seeded file: the trace's state is the table pill's state."""
    files = await _seed_fifty(session)
    soup = BeautifulSoup((await client.get("/pipeline/files?page_size=50", headers={"HX-Request": "true"})).text, "html.parser")
    for file in files[:5]:
        row = _row(soup, file)
        for stage in ("metadata", "analyze", "propose", "review", "apply"):
            trace = BeautifulSoup((await client.get(f"/pipeline/files/{file.id}/trace/{stage}")).text, "html.parser")
            verdict = trace.select_one("[data-trace-state]")
            assert verdict is not None
            word = verdict.get_text(strip=True).split(": ", 1)[1].split(" — ", 1)[0]
            assert word == _pill_state(row, stage), (file.original_filename, stage)


@pytest.mark.asyncio
async def test_a_per_row_retry_keeps_the_other_failure_reasons_in_the_pushed_summary(client: AsyncClient, session: AsyncSession) -> None:
    from tests._queue_fakes import install_fake_queues, make_agent_live

    file = _file(0)
    session.add(file)
    await session.commit()
    now = datetime.now(UTC)
    session.add(FileMetadata(file_id=file.id, failed_at=now, error_message="tag block unreadable"))
    session.add(AnalysisResult(file_id=file.id, failed_at=now, error_message="decoder stalled\nstack"))
    await session.commit()
    await make_agent_live(session)
    install_fake_queues(client)

    response = await client.post(f"/pipeline/files/{file.id}/analysis-failed/retry")
    assert response.status_code == 200
    pushed = BeautifulSoup(response.text, "html.parser")
    summary = pushed.select_one(f"#files-current-status-{file.id}")
    assert summary is not None and summary.get("hx-swap-oob") == "true"
    assert summary.select_one('[data-failure-reason="metadata"]').get_text(" ", strip=True) == "Metadata failed: tag block unreadable"
    assert summary.select_one('[data-failure-reason="analyze"]') is None
    assert len(pushed.select(f'[id="files-stage-pill-analyze-{file.id}"]')) == 1
    assert "files-mobile-" not in response.text
    fresh = BeautifulSoup((await client.get("/pipeline/files", headers={"HX-Request": "true"})).text, "html.parser")
    assert fresh.select_one(f"#files-current-status-{file.id}").get_text(" ", strip=True) == summary.get_text(" ", strip=True)
