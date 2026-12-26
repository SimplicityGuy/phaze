"""Long destination names on a cross-filesystem move (phaze-i2eqh, review R5 F1).

Before this bead the staging copy was ``<dest name>.phaze-tmp.<pid>.<uuid>`` and the
commit marker ``<dest name>.phaze-committed.<proposal_id>`` -- 53 bytes longer than the
destination.  A legal 205-byte destination therefore PUBLISHED its copy and then hit
``[Errno 63] File name too long`` creating the marker: the source was kept, the copy
stayed, and every replay refused the copy as a foreign occupant, forever.

What these tests pin, each against the real local engine and real files:

* a 205-byte, a 204-byte CJK, and a NAME_MAX-byte destination name complete a
  cross-filesystem move, a crash-replay (killed after the marker, before the source
  unlink) and a completed-move replay;
* a name longer than the destination's NAME_MAX fails at step ``copy`` with a named
  reason before any directory, staging copy or marker is written, and -- through the
  production job entry -- before the source is even hashed;
* a marker written under the OLD naming by a pre-deploy attempt is still recognised on
  replay, both when the source is still there (reclaim) and when it is gone
  (already-moved), and a foreign proposal's old-style marker still is not.

The cross-filesystem branch is forced here by overriding ``same_filesystem`` inside one
``tmp_path``, exactly as the review reproduced it.  The same names on a genuinely second
device are covered in ``test_execution_cross_device.py``.
"""

from __future__ import annotations

import hashlib
import os
from typing import TYPE_CHECKING
import uuid

import pytest

from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload, ExecuteBatchProposalItem
from phaze.tasks.execution import execute_approved_batch
from phaze.tasks.execution_filesystem import (
    COMMIT_MARKER_SUFFIX,
    COPY_TMP_SUFFIX,
    SIDECAR_NAME_BYTES,
    DestinationNameTooLongError,
    FilesystemMoveRequest,
    LocalExecutionFilesystemEngine,
    LocalFilesystemPrimitives,
    MoveStep,
)
from tests.review.tasks._execution_contract_scenarios import _cross_fs_primitives, _make_api_client_mock, _make_job_mock, _patch_settings


if TYPE_CHECKING:
    from pathlib import Path


_CONTENT = b"long-name-set-bytes" * 4096


def _name_max(directory: Path) -> int:
    return int(os.pathconf(directory, "PC_NAME_MAX"))


def _ascii_name(total_bytes: int) -> str:
    """An ASCII ``.mkv`` name of exactly ``total_bytes`` bytes (one byte per character on every filesystem)."""
    return "A" * (total_bytes - len(".mkv")) + ".mkv"


def _cjk_name_204_bytes() -> str:
    """The review's 204-byte example: 66 CJK characters (3 UTF-8 bytes each), two ASCII letters and ``.mkv``.

    It keeps the source's ``.mkv``: since phaze-vecbf the agent refuses a name that drops the extension.
    """
    name = "漢" * 66 + "ab.mkv"
    assert len(name.encode()) == 204
    return name


class _CrossFsPrimitives(LocalFilesystemPrimitives):
    """Force the cross-filesystem branch inside one tmp_path."""

    def same_filesystem(self, _src: Path, _dst_dir: Path) -> bool:
        return False


class _KilledError(Exception):
    """The process "died" here; a real SIGKILL in this window is pinned in test_execution_commit_marker_durability.py."""


class _CrashAfterMarker(_CrossFsPrimitives):
    """Stand in for a process killed after the marker is durable and before the source unlink."""

    def write_commit_marker(self, marker: Path, proposal_id: uuid.UUID) -> None:
        super().write_commit_marker(marker, proposal_id)
        raise _KilledError


def _seed(tmp_path: Path, name: str, *, proposed_path: str = "Clean") -> tuple[Path, Path, ExecuteBatchProposalItem]:
    original = tmp_path / "in" / "set.mkv"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(_CONTENT)
    item = ExecuteBatchProposalItem(
        proposal_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        source_path=str(original),
        proposed_path=proposed_path,
        proposed_filename=name,
        sha256_hash=hashlib.sha256(_CONTENT).hexdigest(),
    )
    return original, tmp_path / proposed_path / name, item


def _request(tmp_path: Path, item: ExecuteBatchProposalItem, *, replay_corroborated: bool = False) -> FilesystemMoveRequest:
    return FilesystemMoveRequest(item=item, scan_roots=[str(tmp_path)], replay_corroborated=replay_corroborated)


def _sidecars(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if COPY_TMP_SUFFIX in p.name or COMMIT_MARKER_SUFFIX in p.name)


def _long_names(tmp_path: Path) -> list[str]:
    return [_ascii_name(205), _cjk_name_204_bytes(), _ascii_name(_name_max(tmp_path))]


@pytest.mark.parametrize("which", [0, 1, 2], ids=["205-byte", "204-byte-cjk", "name-max"])
async def test_long_destination_name_completes_a_cross_fs_move_and_its_replays(tmp_path: Path, which: int) -> None:
    """The R5 F1 reproduction, inverted: the move, a crash-replay and a completed replay all succeed.

    Pre-fix the 205-byte case raised ``[Errno 63]`` creating the marker after publishing the
    copy; the NAME_MAX case raised it creating the staging copy.
    """
    name = _long_names(tmp_path)[which]
    original, proposed, item = _seed(tmp_path, name)

    # 1. A run killed after the marker is durable, before the source unlink.
    with pytest.raises(_KilledError):
        await LocalExecutionFilesystemEngine(_CrashAfterMarker()).move(_request(tmp_path, item), MoveStep())
    assert original.read_bytes() == _CONTENT
    assert proposed.read_bytes() == _CONTENT
    marker = LocalFilesystemPrimitives().committed_copy_marker_path(proposed, item.proposal_id)
    assert marker.exists()
    assert len(os.fsencode(marker.name)) <= SIDECAR_NAME_BYTES

    # 2. Its replay reclaims the published copy as this proposal's own and finishes the move.
    step = MoveStep()
    result = await LocalExecutionFilesystemEngine(_CrossFsPrimitives()).move(_request(tmp_path, item), step)
    assert result.committed_now is True
    assert result.proposed == proposed
    assert not original.exists()
    assert proposed.read_bytes() == _CONTENT
    assert _sidecars(proposed.parent) == []

    # 3. A replay of the completed move (SAQ retried the batch) reports it already moved.
    again = await LocalExecutionFilesystemEngine(_CrossFsPrimitives()).move(_request(tmp_path, item, replay_corroborated=True), MoveStep())
    assert again.committed_now is False
    assert again.proposed == proposed
    assert proposed.read_bytes() == _CONTENT
    assert sorted(p.name for p in proposed.parent.iterdir()) == [name]


@pytest.mark.parametrize("which", [0, 2], ids=["205-byte", "name-max"])
async def test_long_destination_name_moves_cross_fs_in_one_uninterrupted_run(tmp_path: Path, which: int) -> None:
    """No crash: one run publishes, marks, unlinks the source and leaves no sibling behind."""
    name = _long_names(tmp_path)[which]
    original, proposed, item = _seed(tmp_path, name)

    result = await LocalExecutionFilesystemEngine(_CrossFsPrimitives()).move(_request(tmp_path, item), MoveStep())

    assert result.committed_now is True
    assert not original.exists()
    assert proposed.read_bytes() == _CONTENT
    assert sorted(p.name for p in proposed.parent.iterdir()) == [name]


async def test_long_destination_name_completes_through_the_production_job_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real consumer -- ``execute_approved_batch`` on real primitives forced cross-fs -- moves a 205-byte name cross-fs and reports it executed."""
    _patch_settings(monkeypatch, [str(tmp_path)])
    primitives = _cross_fs_primitives(monkeypatch)
    original, proposed, item = _seed(tmp_path, _ascii_name(205))
    api = _make_api_client_mock()
    payload = ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="agent-a", proposals=[item])

    result = await execute_approved_batch(
        {"api_client": api, "job": _make_job_mock(), "filesystem_primitives": primitives}, **payload.model_dump(mode="json")
    )

    assert result["status"] == "completed"
    assert result["error_count"] == 0
    state_patch = api.patch_proposal_state.await_args.args[1]
    assert state_patch.proposal_state == "executed"
    assert state_patch.current_path == str(proposed)
    assert not original.exists()
    assert sorted(p.name for p in proposed.parent.iterdir()) == [proposed.name]


# -- a name the destination cannot hold ---------------------------------------------------


async def test_name_longer_than_name_max_fails_at_copy_before_anything_is_written(tmp_path: Path) -> None:
    """NAME_MAX + 1 bytes: a named reason, step ``copy``, and no folder, staging copy or marker created."""
    limit = _name_max(tmp_path)
    original, proposed, item = _seed(tmp_path, _ascii_name(limit + 1), proposed_path="Clean/new folder")
    step = MoveStep()
    step.current = "verify"  # prove the engine itself attributes the refusal to "copy"

    with pytest.raises(
        DestinationNameTooLongError, match=rf"destination name too long: {limit + 1} bytes .* at most {limit} bytes per name \(NAME_MAX\)"
    ):
        await LocalExecutionFilesystemEngine(_CrossFsPrimitives()).move(_request(tmp_path, item), step)

    assert step.current == "copy"
    assert original.read_bytes() == _CONTENT
    assert not (tmp_path / "Clean").exists()  # not even the destination folder was created
    assert sorted(p.name for p in tmp_path.iterdir()) == ["in"]
    assert sorted(p.name for p in original.parent.iterdir()) == ["set.mkv"]
    assert not proposed.parent.exists()


async def test_folder_component_longer_than_name_max_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    """A not-yet-existing folder in ``proposed_path`` is a name this move would create too."""
    limit = _name_max(tmp_path)
    folder = "F" * (limit + 1)
    original, _proposed, item = _seed(tmp_path, "Artist - Set.mkv", proposed_path=f"Clean/{folder}")

    with pytest.raises(DestinationNameTooLongError, match=rf"{limit + 1} bytes in 'FFFF"):
        await LocalExecutionFilesystemEngine(_CrossFsPrimitives()).move(_request(tmp_path, item), MoveStep())

    assert original.read_bytes() == _CONTENT
    assert sorted(p.name for p in tmp_path.iterdir()) == ["in"]


async def test_overlong_name_through_the_job_entry_reports_copy_and_never_hashes_the_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The production entry reports ``copy: destination name too long ...`` and spends no read of the source.

    The preflight runs before the write-ahead source hash, so a multi-GB set is not read
    only to be refused for its name.
    """
    _patch_settings(monkeypatch, [str(tmp_path)])
    primitives = _cross_fs_primitives(monkeypatch)
    hashed: list[Path] = []
    monkeypatch.setattr(primitives, "hash_move_source", lambda source: hashed.append(source) or "unused")
    limit = _name_max(tmp_path)
    original, _proposed, item = _seed(tmp_path, _ascii_name(limit + 1))
    api = _make_api_client_mock()
    job = _make_job_mock()
    payload = ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="agent-a", proposals=[item])

    result = await execute_approved_batch({"api_client": api, "job": job, "filesystem_primitives": primitives}, **payload.model_dump(mode="json"))

    assert result["error_count"] == 1
    state_patch = api.patch_proposal_state.await_args.args[1]
    assert state_patch.proposal_state == "failed"
    assert state_patch.error_message.startswith(f"copy: destination name too long: {limit + 1} bytes")
    assert "nothing was written" in state_patch.error_message
    assert job.meta[f"failed_step:{item.proposal_id}"] == "copy"
    assert hashed == []
    assert original.read_bytes() == _CONTENT
    assert sorted(p.name for p in tmp_path.iterdir()) == ["in"]


def test_a_filesystem_too_short_for_the_staging_names_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A NAME_MAX below the fixed sibling names cannot host the move, however short the destination name."""
    primitives = LocalFilesystemPrimitives()
    monkeypatch.setattr(primitives, "name_max", lambda _directory: SIDECAR_NAME_BYTES - 1)

    with pytest.raises(DestinationNameTooLongError, match=rf"NAME_MAX is {SIDECAR_NAME_BYTES - 1} bytes, too short"):
        primitives.check_destination_name_fits(tmp_path / "a.mkv")


def test_a_filesystem_that_reports_no_name_max_is_not_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``pathconf`` refusing the query (or reporting no limit) leaves the kernel to answer; the check never guesses."""
    primitives = LocalFilesystemPrimitives()

    def _refuse(_path: object, _name: str) -> int:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(os, "pathconf", _refuse)
    assert primitives.name_max(tmp_path) is None
    primitives.check_destination_name_fits(tmp_path / _ascii_name(4096))

    monkeypatch.setattr(os, "pathconf", lambda _path, _name: -1)
    assert primitives.name_max(tmp_path) is None


def test_sibling_names_are_fixed_length_whatever_the_destination_is_called(tmp_path: Path) -> None:
    """The root cause, pinned directly: neither sibling name grows with the destination name."""
    primitives = LocalFilesystemPrimitives()
    proposal_id = uuid.uuid4()
    short, long = tmp_path / "a.mkv", tmp_path / _ascii_name(255)

    markers = {primitives.committed_copy_marker_path(p, proposal_id).name for p in (short, long)}
    tmps = {primitives.unique_tmp_path(p).name for p in (short, long)}

    assert {len(os.fsencode(n)) for n in markers} == {36 + 1 + 16 + len(COMMIT_MARKER_SUFFIX)}
    assert {len(os.fsencode(n)) for n in tmps} == {32 + len(COPY_TMP_SUFFIX)}
    assert max(len(os.fsencode(n)) for n in markers | tmps) == SIDECAR_NAME_BYTES
    # Still one destination per marker: the same proposal's marker differs by destination.
    assert len(markers) == 2


# -- a marker written by a pre-deploy attempt -----------------------------------------------


def _publish_with_legacy_marker(proposed: Path, proposal_id: uuid.UUID) -> Path:
    """Leave what a pre-phaze-i2eqh attempt left when killed between marker and source unlink."""
    proposed.parent.mkdir(parents=True, exist_ok=True)
    proposed.write_bytes(_CONTENT)
    legacy = proposed.with_name(f"{proposed.name}{COMMIT_MARKER_SUFFIX}.{proposal_id}")  # the old naming, spelled out
    legacy.write_text(str(proposal_id))
    return legacy


async def test_old_style_marker_with_the_source_still_present_is_reclaimed_on_replay(tmp_path: Path) -> None:
    """Source kept, copy published, OLD-name marker: the replay deletes the source and the marker, keeps the copy."""
    original, proposed, item = _seed(tmp_path, "Artist - Set.mkv")
    legacy = _publish_with_legacy_marker(proposed, item.proposal_id)

    result = await LocalExecutionFilesystemEngine(_CrossFsPrimitives()).move(_request(tmp_path, item), MoveStep())

    assert result.committed_now is True
    assert not original.exists()
    assert proposed.read_bytes() == _CONTENT
    assert not legacy.exists()
    assert sorted(p.name for p in proposed.parent.iterdir()) == [proposed.name]


async def test_old_style_marker_with_the_source_gone_completes_through_the_job_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Source already unlinked, OLD-name marker left, no SAQ meta: the marker alone corroborates the replay."""
    _patch_settings(monkeypatch, [str(tmp_path)])
    original, proposed, item = _seed(tmp_path, "Artist - Set.mkv")
    legacy = _publish_with_legacy_marker(proposed, item.proposal_id)
    original.unlink()
    api = _make_api_client_mock()
    payload = ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="agent-a", proposals=[item])

    result = await execute_approved_batch({"api_client": api, "job": _make_job_mock()}, **payload.model_dump(mode="json"))

    assert result["status"] == "completed"
    assert result["error_count"] == 0
    state_patch = api.patch_proposal_state.await_args.args[1]
    assert state_patch.proposal_state == "executed"
    assert state_patch.current_path == str(proposed)
    assert proposed.read_bytes() == _CONTENT
    assert not legacy.exists()


async def test_another_proposals_old_style_marker_does_not_authorize_a_reclaim(tmp_path: Path) -> None:
    """Negative control: an OLD-name marker for a different proposal id is a foreign occupant's, so the replay refuses."""
    original, proposed, item = _seed(tmp_path, "Artist - Set.mkv")
    foreign = _publish_with_legacy_marker(proposed, uuid.uuid4())

    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        await LocalExecutionFilesystemEngine(_CrossFsPrimitives()).move(_request(tmp_path, item), MoveStep())

    assert original.read_bytes() == _CONTENT
    assert proposed.read_bytes() == _CONTENT
    assert foreign.exists()


def test_removing_markers_tolerates_an_old_style_name_too_long_to_exist(tmp_path: Path) -> None:
    """For a NAME_MAX-length destination the old marker name cannot exist; looking for it is not an error."""
    primitives = LocalFilesystemPrimitives()
    proposed = tmp_path / _ascii_name(_name_max(tmp_path))
    proposal_id = uuid.uuid4()

    assert primitives.commit_marker_present(proposed, proposal_id) is False
    primitives.remove_commit_markers(proposed, proposal_id)  # must not raise ENAMETOOLONG


def test_removing_markers_still_raises_a_real_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only ENAMETOOLONG is tolerated; any other unlink failure on a marker propagates."""
    primitives = LocalFilesystemPrimitives()

    def _eio(self: Path, missing_ok: bool = False) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(type(tmp_path), "unlink", _eio)
    with pytest.raises(OSError, match="Input/output error"):
        primitives.remove_commit_markers(tmp_path / "a.mkv", uuid.uuid4())
