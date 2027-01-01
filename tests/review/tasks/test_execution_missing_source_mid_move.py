"""A source that goes away DURING a move is the missing-source case, and only when it really is gone (phaze-d3m3b).

The dispatcher's conditions for the agent side, 2026-12-31: (a) only through the existing missing-source path, so a
recorded move is adopted with its proof as before and identical bytes alone never make the row EXECUTED (the stranger
case lives in ``test_execution_two_process_race.py``); (b) the reason keeps "the source is missing" and names the
destination, the original error stays in the log; (c) an unreadable source or a mount that is down is not called
missing; (d) a file of ours at the destination that may be incomplete is never offered as a possible finished move.

Real files under ``tmp_path`` and the real task; the controller is a mock.
"""

from __future__ import annotations

from pathlib import Path
import shutil
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
import uuid

import pytest
from structlog.testing import capture_logs

from phaze.schemas.agent_exec_batches import BATCH_NOT_FOUND_DETAIL
from phaze.schemas.agent_proposals import MISSING_SOURCE_PHRASE
from phaze.services.agent_client import AgentApiClientError, AgentApiServerError
from phaze.tasks import execution
from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives
from tests.review.tasks._execution_contract_scenarios import _make_api_client_mock, _make_job_mock, _patch_settings
from tests.review.tasks.test_execution_lost_report_recovery import _adoptable, _api_with_prior_move


if TYPE_CHECKING:
    import os

    from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload


pytestmark = pytest.mark.asyncio


def _api_without_record() -> Any:
    """The controller mock, answering the claim with no recorded move (the default mock's answer is itself a mock)."""
    from phaze.schemas.agent_proposals import ProposalClaimAnswer

    api = _make_api_client_mock()
    api.claim_execution_proposal = AsyncMock(return_value=ProposalClaimAnswer(prior_move=None))
    return api


def _failure(api: Any) -> str:
    patch = api.patch_proposal_state.await_args.args[1]
    assert patch.proposal_state == "failed"
    return str(patch.error_message)


def _with_source(payload: ExecuteApprovedBatchPayload, data: bytes) -> Path:
    source = Path(payload.proposals[0].source_path)
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(data)
    return source


# --- (c) gone, not unreadable ------------------------------------------------------------------------------------


def test_only_a_missing_entry_in_a_live_directory_is_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "root"
    (root / "incoming").mkdir(parents=True)
    source = root / "incoming" / "x.mp3"
    assert execution._source_is_gone(source, root) is True

    source.write_bytes(b"x")
    assert execution._source_is_gone(source, root) is False, "present"

    real_lstat = Path.lstat

    def _denied(self: Path) -> os.stat_result:
        if self == source:
            raise PermissionError(13, "Permission denied", str(self))
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", _denied)
    assert execution._source_is_gone(source, root) is False, "unreadable is not gone"
    monkeypatch.undo()

    source.unlink()
    (root / "incoming").rmdir()
    (root / "other").mkdir()
    assert execution._source_is_gone(source, root) is False, "its directory is gone too: a mount that is down looks like this"

    (root / "other").rmdir()
    (root / "incoming").mkdir()
    (root / "incoming").rmdir()
    assert execution._source_is_gone(root / "x.mp3", root) is False, "an empty scan root: a mount point with nothing mounted"

    (root / "incoming").mkdir()
    (root / "incoming" / "y.mp3").write_bytes(b"y")
    (root / "incoming").chmod(0o311)  # the directory can be passed through but not listed; the root still lists
    try:
        assert execution._source_is_gone(source, root) is True
    finally:
        (root / "incoming").chmod(0o755)
    root.chmod(0o311)
    try:
        assert execution._source_is_gone(source, root) is False, "a scan root that cannot be read is not evidence"
    finally:
        root.chmod(0o755)


def test_a_source_folder_replaced_by_a_file_between_the_two_reads_is_not_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The race the S_ISDIR check is for: the source's entry answered "no such file", then its folder became a file."""
    root = tmp_path / "root"
    folder = root / "incoming"
    folder.mkdir(parents=True)
    (root / "other.mp3").write_bytes(b"o")  # the scan root lists something, so only the folder check can say no
    source = folder / "x.mp3"
    real = execution._source_entry_missing

    def _folder_becomes_a_file(path: Path) -> bool:
        missing = real(path)
        folder.rmdir()
        folder.write_bytes(b"not a folder")
        return missing

    monkeypatch.setattr(execution, "_source_entry_missing", _folder_becomes_a_file)
    assert execution._source_is_gone(source, root) is False, "a folder that is now a file is no evidence the source is gone"
    assert folder.is_file(), "the race really happened"


async def test_an_unreadable_source_is_never_called_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real unreadable source: its directory cannot be searched, so the file may well be there.

    ``Path.exists()`` answers False for it (it swallows the permission error), which is what the check used to ask.
    """
    _patch_settings(monkeypatch, [str(tmp_path)])
    payload, _destination = _adoptable(tmp_path)
    source = _with_source(payload, b"synthetic audio x")
    api = _api_without_record()
    source.parent.chmod(0o000)
    try:
        assert not source.exists(), "the old check's question reads this file as missing"
        await execution.execute_approved_batch({"api_client": api, "job": _make_job_mock()}, **payload.model_dump(mode="json"))
    finally:
        source.parent.chmod(0o755)

    reason = _failure(api)
    assert MISSING_SOURCE_PHRASE not in reason, reason
    assert source.read_bytes() == b"synthetic audio x", "the source was not touched"


async def test_a_source_on_a_mount_that_is_down_is_never_called_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The source's scan root is an empty mount point; the destination root is fine."""
    mount = tmp_path / "mnt"
    mount.mkdir()
    library = tmp_path / "library"
    library.mkdir()
    _patch_settings(monkeypatch, [str(mount), str(library)])
    payload, _destination = _adoptable(library)
    item = payload.proposals[0].model_copy(update={"source_path": str(mount / "incoming" / "messy_x.mp3")})
    payload = payload.model_copy(update={"proposals": [item]})
    api = _api_without_record()

    await execution.execute_approved_batch({"api_client": api, "job": _make_job_mock()}, **payload.model_dump(mode="json"))

    reason = _failure(api)
    assert MISSING_SOURCE_PHRASE not in reason, reason
    assert str(mount / "Clean" / "clean_x.mp3") in reason, f"it still names the destination: {reason}"
    assert "phaze's record" not in reason, reason


# --- (b) a source lost during the move -----------------------------------------------------------------------------


class _SourceVanishesAfterHash(LocalFilesystemPrimitives):
    """The source is hashed, then somebody deletes it before our first write."""

    def hash_move_source(self, source: Path) -> str:
        digest = super().hash_move_source(source)
        source.unlink()
        return digest


async def test_a_source_lost_during_the_move_fails_naming_the_destination_and_logs_the_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_settings(monkeypatch, [str(tmp_path)])
    payload, destination = _adoptable(tmp_path)
    _with_source(payload, b"synthetic audio x")
    api = _api_without_record()
    ctx = {"api_client": api, "job": _make_job_mock(), "filesystem_primitives": _SourceVanishesAfterHash()}

    with capture_logs() as logs:
        await execution.execute_approved_batch(ctx, **payload.model_dump(mode="json"))

    reason = _failure(api)
    assert MISSING_SOURCE_PHRASE in reason, reason
    assert str(destination) in reason, reason
    assert "no record that this proposal moved it there" in reason, reason
    first = [entry["event"] for entry in logs if "failed at step=" in entry["event"]]
    assert len(first) == 1, logs
    assert "No such file or directory" in first[0], "the original error stays in the log"
    closed = api.patch_execution_log.await_args.args[1]
    assert (closed.status, closed.error_message) == ("failed", reason), "the attempt's own audit row is closed with it"
    assert destination.read_bytes() == b"synthetic audio x", "the file there is left as it is"


async def test_a_source_lost_during_the_move_of_a_recorded_move_is_adopted_and_the_attempts_row_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a): the claim named an earlier finished move of this proposal to this destination, and the bytes are the file's."""
    _patch_settings(monkeypatch, [str(tmp_path)])
    payload, destination = _adoptable(tmp_path)
    _with_source(payload, b"synthetic audio x")
    api = _api_with_prior_move(destination)
    ctx = {"api_client": api, "job": _make_job_mock(), "filesystem_primitives": _SourceVanishesAfterHash()}

    result = await execution.execute_approved_batch(ctx, **payload.model_dump(mode="json"))

    assert (result["status"], result["error_count"]) == ("completed", 0)
    patch = api.patch_proposal_state.await_args.args[1]
    assert (patch.proposal_state, patch.current_path, patch.batch_id) == ("executed", str(destination), payload.batch_id)
    closed = api.patch_execution_log.await_args.args[1]
    assert closed.status == "failed", "this attempt moved nothing; the earlier attempt's COMPLETED row stays the record"
    assert MISSING_SOURCE_PHRASE in closed.error_message
    assert str(destination) in closed.error_message


class _SourceFolderRemovedAfterHash(LocalFilesystemPrimitives):
    """The source is hashed, then its whole folder is removed before our first write (independent check F1)."""

    def hash_move_source(self, source: Path) -> str:
        digest = super().hash_move_source(source)
        shutil.rmtree(source.parent)
        return digest


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded_move", "no_record"])
async def test_a_source_whose_folder_goes_during_the_move_is_adopted_only_with_proof_and_never_called_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    """F1 after a failed move: the proof decides the adoption, whatever became of the folder; the words follow _source_is_gone."""
    _patch_settings(monkeypatch, [str(tmp_path)])
    payload, destination = _adoptable(tmp_path)
    _with_source(payload, b"synthetic audio x")
    api = _api_with_prior_move(destination) if recorded else _api_without_record()
    ctx = {"api_client": api, "job": _make_job_mock(), "filesystem_primitives": _SourceFolderRemovedAfterHash()}

    result = await execution.execute_approved_batch(ctx, **payload.model_dump(mode="json"))

    patch = api.patch_proposal_state.await_args.args[1]
    if recorded:
        assert (result["error_count"], patch.proposal_state, patch.current_path) == (0, "executed", str(destination))
    else:
        reason = _failure(api)
        assert str(destination) in reason, reason
        assert MISSING_SOURCE_PHRASE not in reason, "its folder is not there: that is not provably a missing file"
    assert destination.read_bytes() == b"synthetic audio x"


# --- F6: only the progress route's own 404 is final -----------------------------------------------------------------


def test_only_the_progress_routes_own_404_makes_a_lost_completion_event_final(tmp_path: Path) -> None:
    payload, _destination = _adoptable(tmp_path)
    item = payload.proposals[0]
    gone = AgentApiClientError("POST .../progress -> 404", status_code=404, detail=BATCH_NOT_FOUND_DETAIL)
    execution._report_progress_failure(item, True, gone)  # final: no raise

    for other in (
        AgentApiClientError("POST .../progress -> 404", status_code=404, detail="Not Found"),
        AgentApiClientError("POST .../progress -> 404", status_code=404, detail=None),
        AgentApiServerError("POST .../progress -> 503"),
    ):
        with pytest.raises(execution.ExecBatchTerminalReportError):
            execution._report_progress_failure(item, True, other)
    execution._report_progress_failure(item, False, AgentApiServerError("telemetry"))  # not the last: never raises


# --- (d) a file of ours that may be incomplete ---------------------------------------------------------------------


class _PublishedThenBroken(LocalFilesystemPrimitives):
    """Cross-filesystem: our copy is published, then the source goes and our copy turns out short."""

    def same_filesystem(self, src: Path, dst_dir: Path) -> bool:  # noqa: ARG002
        return False

    async def verify_hash_or_raise(self, path: Path, expected_hash: str, *, label: str, suffix: str = "") -> None:
        if "post-publish" in suffix:
            self.source.unlink()
            path.write_bytes(path.read_bytes()[:3])
        await super().verify_hash_or_raise(path, expected_hash, label=label, suffix=suffix)

    source: Path


async def test_our_own_published_copy_that_fails_its_check_is_never_named_as_a_possible_finished_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_settings(monkeypatch, [str(tmp_path)])
    payload, destination = _adoptable(tmp_path)
    destination.unlink()
    source = _with_source(payload, b"synthetic audio x")
    primitives = _PublishedThenBroken()
    primitives.source = source
    api = _api_without_record()
    ctx = {"api_client": api, "job": _make_job_mock(), "filesystem_primitives": primitives}

    await execution.execute_approved_batch(ctx, **payload.model_dump(mode="json"))

    reason = _failure(api)
    assert MISSING_SOURCE_PHRASE not in reason, reason
    assert reason.startswith("verify: sha256 mismatch for published destination"), reason


async def test_every_state_report_names_its_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Rule (1)'s input: the controller can tell a stale batch's failure only if the report says which batch sent it."""
    _patch_settings(monkeypatch, [str(tmp_path)])
    payload, destination = _adoptable(tmp_path)
    destination.unlink()
    _with_source(payload, b"synthetic audio x")
    api = _api_without_record()

    await execution.execute_approved_batch({"api_client": api, "job": _make_job_mock()}, **payload.model_dump(mode="json"))
    done = api.patch_proposal_state.await_args.args[1]
    assert (done.proposal_state, done.batch_id) == ("executed", payload.batch_id)

    other = payload.model_copy(update={"batch_id": uuid.uuid4()})
    api = _api_without_record()
    await execution.execute_approved_batch({"api_client": api, "job": _make_job_mock()}, **other.model_dump(mode="json"))
    failed = api.patch_proposal_state.await_args.args[1]
    assert (failed.proposal_state, failed.batch_id) == ("failed", other.batch_id)
