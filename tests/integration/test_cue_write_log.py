"""phaze-bujj6 (review R5 F5): every CUE generate click is recorded in ``cue_write_log``, a second click
while one is queued is refused, unchanged content adds no ``.vN.cue``, and the Audit pane lists it all.

End to end through the real pieces: the generate route, the enqueue service, the job kwargs the fake
broker captured, the real agent task against a temporary directory, the real agent HTTP client, and
the real callback endpoints over ASGI with the seeded agent's token.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch
import uuid

import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select

from phaze.config import AgentSettings
from phaze.enums.cue_write import CueWriteStatus
from phaze.models.cue_write_log import CueWriteLog
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.schemas.local_source_import import ImportLocalSource
from phaze.services.agent_client import PhazeAgentClient
from phaze.services.agent_task_router import AmbiguousEnqueueError
from phaze.services.local_source_import import decide_local_source, import_local_source
from phaze.services.selected_cue import build_selected_cue_artifact
from phaze.tasks.cue_write import write_cue_sheet
from tests._queue_fakes import install_fake_queues
from tests.integration.test_local_source_import import decision, inventory
from tests.integration.test_selected_source_consumers import CUE


if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


_BEAT = {"agent_version": "test", "worker_pid": 1, "queue_depth": 0, "lane": "meta", "selected_cue_v1": True, "cue_write_log_v1": True}


@asynccontextmanager
async def _recording(client: AsyncClient, session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path) -> AsyncIterator[dict[str, Any]]:
    """An applied recording with a reviewed CUE source, a capable agent, and its authenticated HTTP client."""
    client.headers["Origin"] = "http://test"
    agent, token = seed_test_agent
    media, companion, raw = await inventory(session, CUE, "cue", agent_id=agent.id)
    audio = tmp_path / "recording.mp3"
    audio.write_bytes(b"synthetic media")
    media.current_path = str(audio)
    session.add(RenameProposal(file_id=media.id, proposed_filename=media.original_filename, status=ProposalStatus.EXECUTED))
    imported = await import_local_source(session, ImportLocalSource(media_id=media.id, raw_observation_id=raw))
    await decide_local_source(session, decision(media, companion, imported.tracklist_observation_id, ordinal=1), actor="reviewer")
    await session.commit()
    _, router = install_fake_queues(client)
    artifact = await build_selected_cue_artifact(session, media.id)
    cfg = MagicMock(spec=AgentSettings)
    cfg.scan_roots = [str(tmp_path)]
    async with AsyncClient(
        transport=ASGITransport(app=client._transport.app), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
    ) as agent_http:
        assert (await agent_http.post("/api/internal/agent/heartbeat", json=_BEAT)).status_code == 204
        with patch("phaze.tasks.cue_write.get_settings", return_value=cfg):
            yield {
                "media": media,
                "audio": audio,
                "router": router,
                "form": {"binding": artifact.binding.model_dump_json(), "audio_path": str(audio)},
                "ctx": {"api_client": PhazeAgentClient(base_url="http://test", token=token, _client=agent_http)},
                "content_sha256": artifact.binding.content_sha256,
            }


async def _rows(session: AsyncSession, rec: dict[str, Any]) -> list[CueWriteLog]:
    """The recording's rows in click order.

    Click order, not ``created_at``: every test runs inside one outer transaction, where ``now()``
    is the same instant for every row. A row with no captured job (a refused dispatch) sorts last.
    """
    clicks = [str(kwargs["log_id"]) for _, _, kwargs in rec["router"].captures]
    result = await session.execute(select(CueWriteLog).where(CueWriteLog.file_id == rec["media"].id).execution_options(populate_existing=True))
    return sorted(result.scalars(), key=lambda row: clicks.index(str(row.id)) if str(row.id) in clicks else len(clicks))


async def _click(client: AsyncClient, rec: dict[str, Any]) -> str:
    return (await client.post(f"/cue/files/{rec['media'].id}/generate", data=rec["form"])).text


async def test_one_click_queues_one_row_and_the_agent_report_moves_it_to_written_with_the_path(client, session, seed_test_agent, tmp_path):
    """Acceptance 1: one click creates one queued row; the agent's report moves it to written with the path."""
    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        assert "artifact queued" in await _click(client, rec)
        [row] = await _rows(session, rec)
        assert (row.status, row.cue_path, row.cue_version, row.written_at, row.error_message) == ("queued", None, None, None, None)
        assert row.content_sha256 == rec["content_sha256"]
        [(_, task_name, kwargs)] = rec["router"].captures
        assert task_name == "write_cue_sheet" and kwargs["log_id"] == str(row.id)

        result = await write_cue_sheet(rec["ctx"], **kwargs)

        cue = rec["audio"].with_suffix(".cue")
        assert result == {"file_id": str(rec["media"].id), "cue_filename": "recording.cue", "cue_version": 1, "status": "written"}
        [row] = await _rows(session, rec)
        assert (row.status, row.cue_path, row.cue_version, row.error_message) == ("written", str(cue), 1, None)
        assert row.written_at is not None and cue.is_file()


async def test_a_second_click_while_one_is_queued_is_refused(client, session, seed_test_agent, tmp_path):
    """Acceptance 2a: a second click while the first is queued queues nothing and records nothing."""
    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        assert "artifact queued" in await _click(client, rec)
        refused = await _click(client, rec)
        assert "already queued" in refused and "artifact queued" not in refused
        assert [row.status for row in await _rows(session, rec)] == ["queued"]
        assert len(rec["router"].captures) == 1
        # Once the agent reports, the guard lets the next click through.
        await write_cue_sheet(rec["ctx"], **rec["router"].captures[0][2])
        assert "artifact queued" in await _click(client, rec)
        assert [row.status for row in await _rows(session, rec)] == ["written", "queued"]


async def test_unchanged_content_after_a_write_records_noop_and_writes_no_new_file(client, session, seed_test_agent, tmp_path):
    """Acceptance 2b: a click with unchanged content after a write records noop and creates no .v2.cue."""
    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        await _click(client, rec)
        await write_cue_sheet(rec["ctx"], **rec["router"].captures[0][2])
        before = sorted(path.name for path in tmp_path.iterdir())

        assert "artifact queued" in await _click(client, rec)
        result = await write_cue_sheet(rec["ctx"], **rec["router"].captures[1][2])

        assert result["status"] == "noop" and result["cue_version"] == 1
        assert sorted(path.name for path in tmp_path.iterdir()) == before == ["recording.cue", "recording.mp3"]
        written, noop = await _rows(session, rec)
        assert written.status == "written" and noop.status == "noop"
        # The noop row names the identical file already there, and carries the same content digest.
        assert (noop.cue_path, noop.cue_version, noop.content_sha256) == (written.cue_path, 1, written.content_sha256)
        assert noop.written_at is not None


async def test_changed_newest_file_gets_a_new_version_rather_than_a_noop(client, session, seed_test_agent, tmp_path):
    """The noop compares with the NEWEST CUE's bytes: a hand-edited sheet is never mistaken for this one."""
    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        await _click(client, rec)
        await write_cue_sheet(rec["ctx"], **rec["router"].captures[0][2])
        rec["audio"].with_suffix(".cue").write_text("REM edited by hand\n", encoding="utf-8-sig")
        await _click(client, rec)
        result = await write_cue_sheet(rec["ctx"], **rec["router"].captures[1][2])
        assert (result["status"], result["cue_version"]) == ("written", 2)
        assert [row.cue_version for row in await _rows(session, rec)] == [1, 2]
        assert rec["audio"].with_name("recording.v2.cue").is_file()


async def test_the_audit_view_lists_cue_writes(client, session, seed_test_agent, tmp_path):
    """Acceptance 3: /s/audit lists each CUE write with its outcome, path, version and error."""
    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        await _click(client, rec)
        await write_cue_sheet(rec["ctx"], **rec["router"].captures[0][2])
        await _click(client, rec)
        await write_cue_sheet(rec["ctx"], **rec["router"].captures[1][2])
        await _click(client, rec)
        written, noop, queued = await _rows(session, rec)
        failed = CueWriteLog(
            file_id=rec["media"].id,
            content_sha256=rec["content_sha256"],
            status="failed",
            error_message="synthetic disk error",
            written_at=datetime.now(UTC),
        )
        session.add(failed)
        await session.commit()

        page = (await client.get("/s/audit")).text

    assert "CUE sheet writes" in page
    for row, label in ((written, "Written"), (noop, "Unchanged, no new file"), (queued, "Queued"), (failed, "Failed")):
        assert f'data-cue-write-row="{row.id}" data-cue-write-status="{row.status}"' in page
        assert label in page
    assert f"{written.cue_path} (version 1)" in page and "synthetic disk error" in page
    assert f'href="/files/{rec["media"].id}#history"' in page


async def test_audit_says_when_there_are_no_cue_writes_and_when_they_cannot_be_read(client, monkeypatch):
    page = (await client.get("/s/audit")).text
    assert "No CUE sheet writes have been recorded." in page

    from phaze.services.cue_writer import CueWriteAuditRows

    async def unavailable(session: AsyncSession) -> CueWriteAuditRows:
        return CueWriteAuditRows([], True)

    monkeypatch.setattr("phaze.routers.execution.get_recent_cue_writes", unavailable)
    page = (await client.get("/s/audit")).text
    assert "CUE sheet writes could not be loaded." in page and "No CUE sheet writes have been recorded." not in page


async def test_cue_write_audit_read_failure_is_degraded_and_keeps_the_session_usable(session, monkeypatch):
    from phaze.services.cue_writer import get_recent_cue_writes

    async def failed_read(*args: object, **kwargs: object) -> None:
        raise RuntimeError("synthetic read failure")

    with monkeypatch.context() as context:
        context.setattr(session, "execute", failed_read)
        result = await get_recent_cue_writes(session)
    assert result.degraded and not result.rows
    assert (await session.execute(select(func.count()).select_from(CueWriteLog))).scalar_one() == 0


async def test_a_refused_dispatch_records_failed_and_lets_the_next_click_queue(client, session, seed_test_agent, tmp_path):
    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        with patch.object(rec["router"], "enqueue_for_file", side_effect=RuntimeError("synthetic broker refusal")):
            assert "Could not queue" in await _click(client, rec)
        [row] = await _rows(session, rec)
        assert row.status == "failed" and "synthetic broker refusal" in row.error_message and row.written_at is not None
        assert "artifact queued" in await _click(client, rec)


class _FakeJob:
    """The slice of a SAQ job the task touches: ``meta`` that ``update`` persists across a retry."""

    def __init__(self) -> None:
        self.meta: dict[str, Any] = {}

    async def update(self, **kwargs: Any) -> None:
        self.meta = kwargs["meta"]


async def test_a_retry_after_a_failed_report_records_the_file_the_first_attempt_wrote(client, session, seed_test_agent, tmp_path):
    """phaze-9sftf.3 acceptance 1, 3, 4: write succeeds, the report 5xxs, SAQ retries; the row ends WRITTEN, not NOOP.

    Real task, real files, real controller route. The retry replays the path and version the first
    attempt persisted in job meta (not a timing heuristic), creates no second ``.vN.cue``, and the row
    counts as applied work for scan/file delete.
    """
    from phaze.services.scan_deletion import _cue_write_is_applied_work

    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        await _click(client, rec)
        kwargs = rec["router"].captures[0][2]
        job = _FakeJob()
        ctx = {**rec["ctx"], "job": job}
        real_patch = ctx["api_client"].patch_cue_write
        with (
            patch.object(ctx["api_client"], "patch_cue_write", side_effect=httpx.ConnectError("synthetic transport failure")),
            pytest.raises(httpx.ConnectError),
        ):
            await write_cue_sheet(ctx, **kwargs)
        assert [row.status for row in await _rows(session, rec)] == ["queued"]
        assert sorted(path.name for path in tmp_path.iterdir()) == ["recording.cue", "recording.mp3"]

        ctx["api_client"].patch_cue_write = real_patch
        result = await write_cue_sheet(ctx, **kwargs)

        assert (result["status"], result["cue_filename"], result["cue_version"]) == ("written", "recording.cue", 1)
        assert sorted(path.name for path in tmp_path.iterdir()) == ["recording.cue", "recording.mp3"]
        [row] = await _rows(session, rec)
        assert (row.status, row.cue_path, row.cue_version) == ("written", str(rec["audio"].with_suffix(".cue")), 1)
        retained = await session.scalar(select(func.count()).select_from(CueWriteLog).where(CueWriteLog.id == row.id, _cue_write_is_applied_work()))
        assert retained == 1


async def test_a_genuine_noop_is_still_a_noop_even_through_a_retry(client, session, seed_test_agent, tmp_path):
    """phaze-9sftf.3 acceptance 2: identical content already on disk BEFORE this log_id's first attempt stays NOOP."""

    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        await _click(client, rec)
        await write_cue_sheet(rec["ctx"], **rec["router"].captures[0][2])
        await _click(client, rec)
        kwargs = rec["router"].captures[1][2]
        job = _FakeJob()
        ctx = {**rec["ctx"], "job": job}
        real_patch = ctx["api_client"].patch_cue_write
        with (
            patch.object(ctx["api_client"], "patch_cue_write", side_effect=httpx.ConnectError("synthetic transport failure")),
            pytest.raises(httpx.ConnectError),
        ):
            await write_cue_sheet(ctx, **kwargs)
        assert job.meta == {}  # nothing was created, so nothing is remembered
        ctx["api_client"].patch_cue_write = real_patch
        assert (await write_cue_sheet(ctx, **kwargs))["status"] == "noop"
        assert [row.status for row in await _rows(session, rec)] == ["written", "noop"]
        assert sorted(path.name for path in tmp_path.iterdir()) == ["recording.cue", "recording.mp3"]


async def test_an_ambiguous_dispatch_stays_queued_so_a_retry_cannot_double_write(client, session, seed_test_agent, tmp_path):
    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        with patch.object(rec["router"], "enqueue_for_file", side_effect=AmbiguousEnqueueError("synthetic lost ack")):
            assert "artifact queued" in await _click(client, rec)
        assert [row.status for row in await _rows(session, rec)] == ["queued"]
        assert "already queued" in await _click(client, rec)


async def test_agent_side_failures_are_reported_as_failed_rows_without_writing(client, session, seed_test_agent, tmp_path):
    """Containment refusal and a content/binding mismatch end as a failed row with the reason; no file appears."""
    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        await _click(client, rec)
        kwargs = rec["router"].captures[0][2]
        outside = tmp_path.parent / f"outside-{uuid.uuid4().hex}"
        with patch("phaze.tasks.cue_write._write_sync", side_effect=ValueError(f"{outside} escapes the scan roots")):
            assert (await write_cue_sheet(rec["ctx"], **kwargs))["status"] == "failed"
        [row] = await _rows(session, rec)
        assert row.status == "failed" and row.error_message.startswith("ValueError: ") and "escapes the scan roots" in row.error_message

        await _click(client, rec)
        tampered = {**rec["router"].captures[1][2], "content": "REM not the reviewed sheet\n"}
        assert (await write_cue_sheet(rec["ctx"], **tampered))["status"] == "failed"
        assert (await _rows(session, rec))[1].error_message == "CUE content does not match the reviewed artifact"
        assert not list(tmp_path.glob("*.cue"))


async def test_a_cue_source_check_for_another_files_row_is_refused(client, session, seed_test_agent, tmp_path):
    """The pre-write check only accepts the job's own queued row: a log_id of another file is a 409."""
    async with _recording(client, session, seed_test_agent, tmp_path) as rec:
        await _click(client, rec)
        kwargs = rec["router"].captures[0][2]
        response = await rec["ctx"]["api_client"]._client.post(
            "/api/internal/agent/cue-source-check",
            json={
                "file_id": kwargs["file_id"],
                "audio_path": kwargs["audio_path"],
                "source_binding": kwargs["source_binding"],
                "log_id": str(uuid.uuid4()),
            },
        )
        assert response.status_code == 409 and "no longer queued" in response.text


@pytest.mark.parametrize("status", [CueWriteStatus.QUEUED, CueWriteStatus.FAILED])
async def test_one_queued_row_per_file_is_also_enforced_by_the_database(session, seed_test_agent, status):
    from sqlalchemy.exc import IntegrityError

    from phaze.models.file import FileRecord as File

    agent, _ = seed_test_agent
    media = File(
        agent_id=agent.id,
        original_path="/synthetic/a.mp3",
        current_path="/synthetic/a.mp3",
        original_filename="a.mp3",
        file_type="mp3",
        sha256_hash="c" * 64,
        file_size=1,
    )
    session.add(media)
    await session.flush()
    session.add(CueWriteLog(file_id=media.id, content_sha256="d" * 64, status="queued"))
    await session.flush()
    terminal = {"written_at": datetime.now(UTC), "error_message": "x"} if status == CueWriteStatus.FAILED else {}
    session.add(CueWriteLog(file_id=media.id, content_sha256="d" * 64, status=status.value, **terminal))
    if status == CueWriteStatus.QUEUED:
        with pytest.raises(IntegrityError):
            await session.flush()
    else:
        await session.flush()
