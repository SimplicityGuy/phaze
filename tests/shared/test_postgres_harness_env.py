"""The local PostgreSQL harness can be isolated without replacing a shared container."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from scripts.parallel_test_runner import _parser


REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("variable", "name", "default", "override"),
    [
        ("test_db_container", "PHAZE_TEST_DB_CONTAINER", "phaze-test-db", "phaze-private-test-db"),
        ("test_db_port", "PHAZE_TEST_DB_PORT", "5433", "15433"),
    ],
)
def test_the_justfile_preserves_defaults_and_honours_an_owned_harness(
    variable: str,
    name: str,
    default: str,
    override: str,
) -> None:
    just = shutil.which("just")
    assert just is not None
    environment = dict(os.environ)
    environment.pop(name, None)
    for value, expected in ((None, default), (override, override)):
        if value is not None:
            environment[name] = value
        result = subprocess.run(  # noqa: S603 - fixed executable and literal variable names
            [just, "--evaluate", variable],
            cwd=REPO_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout == expected


def test_the_runner_uses_the_same_postgres_port_and_preserves_explicit_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PHAZE_TEST_DB_PORT", raising=False)
    assert _parser().parse_args([]).pg_port == "5433"
    monkeypatch.setenv("PHAZE_TEST_DB_PORT", "15433")
    assert _parser().parse_args([]).pg_port == "15433"
    assert _parser().parse_args(["--pg-port", "25433"]).pg_port == "25433"
