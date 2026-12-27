"""``ctx["filesystem_primitives"]`` is a test seam: production never sets it, and the default is the plain local adapter (phaze-fobb2).

``execute_approved_batch`` takes its filesystem primitives from the SAQ ctx so a test can hand in an
object with one primitive overridden, instead of patching private names on ``phaze.tasks.execution``.
That only stays honest while nothing in production puts a different object there: the agent worker's
startup ctx must not carry the key, no source file may set it, and the object used without it must be
exactly ``LocalFilesystemPrimitives`` -- the adapter every other test in this package exercises.
"""

from __future__ import annotations

import ast
import pathlib
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from phaze.schemas.agent_tasks import ExecuteApprovedBatchPayload, ExecuteBatchProposalItem
from phaze.tasks import execution
from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives
from tests.review.tasks._execution_contract_scenarios import _make_api_client_mock, _make_job_mock, _patch_settings


_SEAM_KEY = "filesystem_primitives"


def test_the_default_primitives_are_the_plain_local_adapter() -> None:
    """Not a subclass and not a wrapper: what runs in production is the class the engine tests exercise."""
    assert type(execution._DEFAULT_FILESYSTEM_PRIMITIVES) is LocalFilesystemPrimitives


async def test_a_job_without_the_seam_key_moves_through_the_local_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No ``filesystem_primitives`` in ctx: the move runs on ``LocalFilesystemPrimitives``' own methods."""
    _patch_settings(monkeypatch, [str(tmp_path)])
    source = tmp_path / "incoming" / "set-01.mkv"
    source.parent.mkdir()
    source.write_bytes(b"synthetic audio")
    moves: list[tuple[Path, Path]] = []
    real_move = LocalFilesystemPrimitives.atomic_same_fs_move

    def counted_move(self: LocalFilesystemPrimitives, src: Path, dst: Path) -> None:
        moves.append((src, dst))
        real_move(self, src, dst)

    monkeypatch.setattr(LocalFilesystemPrimitives, "atomic_same_fs_move", counted_move)
    item = ExecuteBatchProposalItem(
        proposal_id=uuid.uuid4(), file_id=uuid.uuid4(), source_path=str(source), proposed_path="sorted", proposed_filename="Artist - Set.mkv"
    )
    payload = ExecuteApprovedBatchPayload(batch_id=uuid.uuid4(), agent_id="agent-a", proposals=[item])

    result = await execution.execute_approved_batch(
        {"api_client": _make_api_client_mock(), "job": _make_job_mock()}, **payload.model_dump(mode="json")
    )

    assert result["error_count"] == 0
    assert moves == [(source, tmp_path / "sorted" / "Artist - Set.mkv")]


def _string_constants(tree: ast.AST) -> list[ast.Constant]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Constant) and node.value == _SEAM_KEY]


def test_no_source_file_sets_the_seam_key() -> None:
    """The key's only appearance in ``src/`` is the one ``ctx.get`` in ``execute_approved_batch``."""
    hits: dict[str, int] = {}
    for path in sorted(Path("src/phaze").rglob("*.py")):
        tree = ast.parse(path.read_text())
        if constants := _string_constants(tree):
            hits[str(path)] = len(constants)
    assert hits == {"src/phaze/tasks/execution.py": 1}

    tree = ast.parse(Path("src/phaze/tasks/execution.py").read_text())
    gets = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "ctx"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == _SEAM_KEY
    ]
    assert len(gets) == 1, "the key is read with ctx.get and nowhere else"


@pytest.mark.asyncio
async def test_the_agent_worker_startup_ctx_has_no_seam_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real ``agent_worker.startup`` builds the ctx every execute job runs with; it must not carry the key."""
    monkeypatch.setenv("PHAZE_ROLE", "agent")
    monkeypatch.setenv("PHAZE_AGENT_API_URL", "http://test")
    monkeypatch.setenv("PHAZE_AGENT_TOKEN", "phaze_agent_SECRET-BYTES-ABCDEF1234567890")
    monkeypatch.setenv("PHAZE_AGENT_QUEUE", "phaze-agent-test-id")
    monkeypatch.setenv("PHAZE_AGENT_SCAN_ROOTS", "/var/empty")
    monkeypatch.setenv("PHAZE_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("PHAZE_QUEUE_URL", "postgresql://phaze:phaze@app-server.example:5432/phaze")

    from phaze.config import AgentSettings
    import phaze.tasks.agent_worker as aw

    fake_cfg = AgentSettings()
    monkeypatch.setattr(aw, "get_settings", lambda: fake_cfg)
    fake_client = AsyncMock()
    fake_client.whoami = AsyncMock(return_value=MagicMock(agent_id="test-id"))
    fake_client.close = AsyncMock()
    monkeypatch.setattr(aw, "construct_agent_client", lambda _cfg: fake_client)
    monkeypatch.setattr(pathlib.Path, "is_dir", lambda _self: True)
    monkeypatch.setattr(aw, "ensure_models_present", lambda _models_dir: None)
    monkeypatch.setattr(aw, "_wait_for_queue_ready", AsyncMock())

    ctx: dict[str, Any] = {}
    await aw.startup(ctx)
    try:
        assert "api_client" in ctx, "startup ran far enough to build the job ctx"
        assert _SEAM_KEY not in ctx
    finally:
        for key in ("heartbeat_task", "config_poll_task"):
            if (task := ctx.get(key)) is not None:
                task.cancel()
        if (watcher := ctx.get("runtime_config_watcher")) is not None:
            await watcher.stop()
