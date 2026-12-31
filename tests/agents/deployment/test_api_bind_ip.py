"""The api publishes on 127.0.0.1 unless API_BIND_IP names an interface (phaze-ggg10).

Round 3 F6 of the 2026-12-26 re-judge: ``ports: "${API_PORT:-8000}:8000"`` published the API on
every interface, while Postgres and Valkey in the same file default to ``127.0.0.1``. The name
``API_BIND_IP`` and its ``127.0.0.1`` default are the implementer's decision (phaze-ggg10).

Two layers: the source shape (always runs), and Docker Compose itself resolving the file (the real
consumer of the ``${...}`` syntax; skipped only where the docker CLI is not installed). The compose
run works on a copy in ``tmp_path`` with a placeholder ``.env`` there, so the checkout's own
``.env`` is never read or written.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess  # nosec B404  # runs the docker CLI with a fixed argv
from typing import Any

import pytest
import yaml

from tests._child_process_budget import CHILD_PROCESS_HANG_GUARD_SEC


REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = REPO_ROOT / "docker-compose.yml"
DEV_COMPOSE = REPO_ROOT / "docker-compose.dev.yml"


def _service(path: Path, name: str) -> dict[str, Any]:
    service: dict[str, Any] = yaml.safe_load(path.read_text())["services"][name]
    return service


def test_the_api_port_is_bound_to_api_bind_ip_with_a_loopback_default() -> None:
    assert _service(COMPOSE, "api")["ports"] == ["${API_BIND_IP:-127.0.0.1}:${API_PORT:-8000}:8000"]


DEV_TLS_SANS = "PHAZE_API_TLS_SANS=${PHAZE_API_TLS_SANS:-localhost,127.0.0.1,api}"
DEV_CONTROL_ENV = "PHAZE_CONTROL_ENV=${PHAZE_CONTROL_ENV:-dev}"


def test_the_dev_overlay_keeps_the_host_check_on() -> None:
    """``just up-dev`` skips the entrypoint that normally supplies the names, so the overlay sets them."""
    assert DEV_TLS_SANS in _service(DEV_COMPOSE, "api")["environment"]


def test_the_dev_overlay_api_sets_exactly_the_host_names_and_dev_mode_and_the_base_file_stays_production() -> None:
    """The overlay's api environment is exactly these two entries, so nothing else slips in unnoticed (phaze-64ozp).

    ``PHAZE_CONTROL_ENV`` defaults to ``dev`` only here: ``just up-dev`` may run without an operator password.
    ``docker-compose.yml`` itself defaults the api to ``production``, which refuses to start without one.
    """
    environment = _service(DEV_COMPOSE, "api")["environment"]
    assert sorted(environment) == sorted([DEV_TLS_SANS, DEV_CONTROL_ENV])
    assert len(environment) == 2, environment
    base = _service(COMPOSE, "api")["environment"]
    control = [entry for entry in base if entry.startswith("PHAZE_CONTROL_ENV=")]
    assert control == ["PHAZE_CONTROL_ENV=${PHAZE_CONTROL_ENV:-production}"], control


def _compose_config(tmp_path: Path, *files: Path, env: dict[str, str]) -> dict[str, Any]:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("the docker CLI is not installed; the source-shape tests above still ran")
    for file in files:
        shutil.copy(file, tmp_path / file.name)
    (tmp_path / ".env").write_text("REDIS_PASSWORD=placeholder\nPOSTGRES_PASSWORD=placeholder\n")
    clean = {key: value for key, value in os.environ.items() if key not in {"API_BIND_IP", "API_PORT", "PHAZE_API_TLS_SANS"}}
    argv = [docker, "compose", "--project-directory", str(tmp_path)]
    for file in files:
        argv += ["-f", str(tmp_path / file.name)]
    argv += ["config", "--format", "json"]
    result = subprocess.run(argv, env=clean | env, capture_output=True, text=True, check=False, timeout=CHILD_PROCESS_HANG_GUARD_SEC)  # noqa: S603  # nosec B603
    assert result.returncode == 0, result.stderr
    config: dict[str, Any] = json.loads(result.stdout)
    return config


def _api_ports(config: dict[str, Any]) -> list[tuple[str, str]]:
    return [(port["host_ip"], port["published"]) for port in config["services"]["api"]["ports"]]


def test_compose_publishes_on_loopback_when_api_bind_ip_is_unset(tmp_path: Path) -> None:
    assert _api_ports(_compose_config(tmp_path, COMPOSE, env={})) == [("127.0.0.1", "8000")]


def test_compose_publishes_on_the_api_bind_ip_that_is_set(tmp_path: Path) -> None:
    config = _compose_config(tmp_path, COMPOSE, env={"API_BIND_IP": "192.168.1.10", "API_PORT": "8443"})
    assert _api_ports(config) == [("192.168.1.10", "8443")]


def test_compose_dev_overlay_resolves_the_names_and_keeps_the_base_environment(tmp_path: Path) -> None:
    environment = _compose_config(tmp_path, COMPOSE, DEV_COMPOSE, env={})["services"]["api"]["environment"]
    assert environment["PHAZE_API_TLS_SANS"] == "localhost,127.0.0.1,api"
    assert environment["MODELS_PATH"] == "/models"
    configured = _compose_config(tmp_path, COMPOSE, DEV_COMPOSE, env={"PHAZE_API_TLS_SANS": "phaze.lan"})["services"]["api"]["environment"]
    assert configured["PHAZE_API_TLS_SANS"] == "phaze.lan"
