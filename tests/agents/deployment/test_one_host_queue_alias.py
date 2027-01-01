"""On one host, the agents reach Postgres by a fixed second name, ``phaze-db`` (phaze-dwkiq).

``just up-all`` runs docker-compose.yml and docker-compose.agent.yml as one project, so the three agent
lanes share the api's network and reach the SAQ broker there. ``AgentSettings`` refuses any
``PHAZE_QUEUE_URL`` whose host is ``postgres``: on a separate file server that name is the unresolvable
default, and that guard stays. Found while running the quick start: with the stock settings every lane
crash-looped. The container name would pass the guard, but it changes with the folder and the project
name, so the postgres service carries a fixed alias and the quick start points ``PHAZE_QUEUE_URL`` at it
(pinned in tests/shared/core/test_quick_start_steps.py, so this module reads no prose).

Two layers: the source shape, and Docker Compose itself resolving the two files together (the real
consumer; skipped only where the docker CLI is not installed), on a copy in ``tmp_path`` with a
placeholder ``.env``, so the checkout's own ``.env`` is never read or written.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess  # nosec B404  # runs the docker CLI with a fixed argv
from typing import Any

from pydantic import SecretStr
import pytest
import yaml

from tests._child_process_budget import CHILD_PROCESS_HANG_GUARD_SEC


REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = REPO_ROOT / "docker-compose.yml"
AGENT_COMPOSE = REPO_ROOT / "docker-compose.agent.yml"
ALIAS = "phaze-db"
ONE_HOST_QUEUE_URL = f"postgresql://phaze:placeholder@{ALIAS}:5432/phaze"


def test_postgres_keeps_its_service_name_and_carries_the_fixed_alias() -> None:
    service = yaml.safe_load(COMPOSE.read_text())["services"]["postgres"]
    assert service["networks"] == {"default": {"aliases": [ALIAS]}}


def test_agent_settings_accept_the_alias_and_still_refuse_the_service_name() -> None:
    from pydantic import ValidationError

    from phaze.config import AgentSettings

    common = {"agent_api_url": "https://api:8000", "agent_token": SecretStr("phaze_agent_test-token"), "scan_roots": ["/data/music"]}
    assert AgentSettings(**common, queue_url=ONE_HOST_QUEUE_URL).queue_url == ONE_HOST_QUEUE_URL
    with pytest.raises(ValidationError, match="PHAZE_QUEUE_URL is required"):
        AgentSettings(**common, queue_url="postgresql://phaze:placeholder@postgres:5432/phaze")


def test_compose_puts_the_alias_on_the_network_the_agent_lanes_use(tmp_path: Path) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("the docker CLI is not installed; the source-shape tests above still ran")
    for file in (COMPOSE, AGENT_COMPOSE):
        shutil.copy(file, tmp_path / file.name)
    (tmp_path / ".env").write_text("REDIS_PASSWORD=placeholder\nPOSTGRES_PASSWORD=placeholder\nPHAZE_IMAGE_TAG=2027.1.0\nSCAN_PATH=/tmp/scan\n")
    argv = [docker, "compose", "--project-directory", str(tmp_path), "-p", "one-host-alias-check"]
    argv += ["-f", str(tmp_path / COMPOSE.name), "-f", str(tmp_path / AGENT_COMPOSE.name), "config", "--format", "json"]
    clean = {key: value for key, value in os.environ.items() if not key.startswith(("COMPOSE_", "PHAZE_", "SCAN_PATH"))}
    result = subprocess.run(argv, env=clean, capture_output=True, text=True, check=False, timeout=CHILD_PROCESS_HANG_GUARD_SEC)  # noqa: S603  # nosec B603
    assert result.returncode == 0, result.stderr
    services: dict[str, Any] = json.loads(result.stdout)["services"]
    assert services["postgres"]["networks"]["default"]["aliases"] == [ALIAS]
    for lane in ("api", "worker", "worker-analyze", "worker-meta", "worker-io", "watcher"):
        assert "default" in services[lane]["networks"], f"{lane} is not on the network that carries the alias"
