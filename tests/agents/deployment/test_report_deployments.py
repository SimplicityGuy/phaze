"""The host collector sends actual running image IDs and only this Compose project."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest


SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "report-deployments.py"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("report_deployments", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_collect_selects_only_phaze_containers_and_running_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module()
    working_dir = Path("/srv/phaze")
    entries = [
        {
            "Id": "a" * 64,
            "Image": "sha256:" + "b" * 64,
            "Config": {
                "Image": "ghcr.io/simplicityguy/phaze:latest",
                "Labels": {"com.docker.compose.service": "worker-analyze", "com.docker.compose.project.working_dir": str(working_dir)},
                "Env": ["PHAZE_ROLE=agent", "PHAZE_AGENT_LANE=analyze", "PHAZE_AGENT_TOKEN=never-send-this"],
            },
        },
        {
            "Id": "1" * 64,
            "Image": "sha256:" + "2" * 64,
            "Config": {
                "Image": "ghcr.io/simplicityguy/phaze:latest-arm64",
                "Labels": {"com.docker.compose.service": "worker", "com.docker.compose.project.working_dir": str(working_dir)},
                "Env": ["PHAZE_ROLE=agent", "PHAZE_AGENT_LANE=analyze"],
            },
        },
        {
            "Id": "3" * 64,
            "Image": "sha256:" + "4" * 64,
            "Config": {
                "Image": "phaze-worker:latest",
                "Labels": {"com.docker.compose.service": "worker", "com.docker.compose.project.working_dir": str(working_dir)},
                "Env": ["PHAZE_ROLE=control"],
            },
        },
        {
            "Id": "c" * 64,
            "Image": "sha256:" + "d" * 64,
            "Config": {
                "Image": "postgres:18-alpine",
                "Labels": {"com.docker.compose.service": "postgres", "com.docker.compose.project.working_dir": str(working_dir)},
            },
        },
        {
            "Id": "e" * 64,
            "Image": "sha256:" + "f" * 64,
            "Config": {
                "Image": "ghcr.io/simplicityguy/phaze:latest",
                "Labels": {"com.docker.compose.service": "api", "com.docker.compose.project.working_dir": "/another/project"},
            },
        },
    ]

    def fake_docker(*args: str, timeout: int = 10) -> str:
        if args[:2] == ("ps", "-q"):
            return "\n".join(entry["Id"] for entry in entries)
        assert args[0] == "inspect"
        return json.dumps(entries)

    monkeypatch.setattr(module, "_docker", fake_docker)
    monkeypatch.setattr(module, "_app_version", lambda _container_id: "2026.9.7")
    assert module.collect(working_dir) == [
        {
            "container_id": "a" * 64,
            "service": "worker-analyze",
            "role": "agent",
            "lane": "analyze",
            "app_version": "2026.9.7",
            "image_ref": "ghcr.io/simplicityguy/phaze:latest",
            "image_digest": "sha256:" + "b" * 64,
        },
        {
            "container_id": "1" * 64,
            "service": "worker",
            "role": "agent",
            "lane": "analyze",
            "app_version": "2026.9.7",
            "image_ref": "ghcr.io/simplicityguy/phaze:latest-arm64",
            "image_digest": "sha256:" + "2" * 64,
        },
        {
            "container_id": "3" * 64,
            "service": "worker",
            "role": "control",
            "lane": None,
            "app_version": "2026.9.7",
            "image_ref": "phaze-worker:latest",
            "image_digest": "sha256:" + "4" * 64,
        },
    ]


def _run_main(module: ModuleType, monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> dict[str, object]:
    """Run ``main`` against a recording fake httpx client; return what was posted."""
    posted: dict[str, object] = {}

    class _Response:
        status_code = 204

        def raise_for_status(self) -> None:
            return None

    class _Client:
        def __init__(self, **_kwargs: object) -> None:
            return None

        def __enter__(self) -> "_Client":
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> _Response:
            posted["url"] = url
            posted.update(kwargs)
            return _Response()

    monkeypatch.setattr(module.httpx, "Client", _Client)
    monkeypatch.setattr(module, "collect", lambda _working_dir: [])
    monkeypatch.setattr(module.sys, "argv", ["report-deployments.py", "--api-url", "https://control:8000", *argv])
    module.main()
    return posted


def test_reporter_sends_bearer_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module()
    monkeypatch.setenv("PHAZE_DEPLOYMENT_REPORT_TOKEN", " env-token \n")
    posted = _run_main(module, monkeypatch, [])
    assert posted["headers"] == {"Authorization": "Bearer env-token"}
    assert posted["url"] == "https://control:8000/api/internal/deployments"


def test_reporter_sends_bearer_from_token_file_over_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = _module()
    token_file = tmp_path / "token"
    token_file.write_text("file-token\n", encoding="utf-8")
    monkeypatch.setenv("PHAZE_DEPLOYMENT_REPORT_TOKEN", "env-token")
    posted = _run_main(module, monkeypatch, ["--token-file", str(token_file)])
    assert posted["headers"] == {"Authorization": "Bearer file-token"}


def test_reporter_refuses_to_send_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module()
    monkeypatch.delenv("PHAZE_DEPLOYMENT_REPORT_TOKEN", raising=False)
    with pytest.raises(ValueError, match="no reporter token"):
        _run_main(module, monkeypatch, [])
