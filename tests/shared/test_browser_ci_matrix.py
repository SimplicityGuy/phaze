"""The Browser contract CI job runs as a matrix, and the matrix runs every browser test exactly once (phaze-68agn.4).

One job running all of ``tests/browser`` reached its own 20-minute limit (main 19 min 32 s, a PR run
cancelled at 20 min with no failed test). The job is now split into parallel legs, each with its own
Postgres and Valkey. A split is only as good as its coverage: a browser test file that lands in no
leg silently stops running, one in two legs runs twice. These guards read the workflow and the
justfile directly (DB-free) and resolve every leg's ``paths`` against the real tree.
"""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import subprocess
from typing import Any

import pytest
import yaml


_REPO_ROOT = Path(__file__).resolve().parents[2]
_TESTS_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "tests.yml"
_ROOT_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
_JUSTFILE = _REPO_ROOT / "justfile"
_PARITY = "tests/shared/test_tailwind_source_parity.py"


def _browser_job() -> dict[str, Any]:
    return yaml.safe_load(_TESTS_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["browser"]


def _shards() -> list[dict[str, str]]:
    return _browser_job()["strategy"]["matrix"]["shard"]


def _expand(token: str, root: Path = _REPO_ROOT) -> set[str]:
    """Return the test files a pytest path argument selects (a file, or every test file under a directory)."""
    target = root / token
    assert target.exists(), f"the matrix names {token!r}, which does not exist; a renamed or deleted file must be removed from the matrix"
    if target.is_file():
        return {token}
    return {p.relative_to(root).as_posix() for p in target.rglob("test_*.py")}


def _selected(paths: str, root: Path = _REPO_ROOT) -> set[str]:
    selected: set[str] = set()
    ignored: set[str] = set()
    for token in shlex.split(paths):
        if token.startswith("--ignore="):
            ignored |= _expand(token.removeprefix("--ignore="), root)
        else:
            assert not token.startswith("-"), f"unexpected pytest option in a matrix leg: {token!r}"
            selected |= _expand(token, root)
    return selected - ignored


def _universe() -> set[str]:
    return {p.relative_to(_REPO_ROOT).as_posix() for p in (_REPO_ROOT / "tests" / "browser").rglob("test_*.py")} | {_PARITY}


def test_the_matrix_has_parallel_legs_that_do_not_cancel_each_other() -> None:
    job = _browser_job()
    assert len(_shards()) >= 2
    assert job["strategy"]["fail-fast"] is False
    assert len({s["name"] for s in _shards()}) == len(_shards())
    # A leg is EXPECTED to end below 13 minutes; the limit stays at 20 so a slow runner is not a red build.
    assert job["timeout-minutes"] == 20


def test_every_browser_test_file_runs_in_exactly_one_leg() -> None:
    seen: dict[str, list[str]] = {}
    for shard in _shards():
        for file in _selected(shard["paths"]):
            seen.setdefault(file, []).append(shard["name"])
    universe = _universe()
    assert not (universe - seen.keys()), f"in no leg: {sorted(universe - seen.keys())}"
    assert not (seen.keys() - universe), f"legs select files outside the suite: {sorted(seen.keys() - universe)}"
    twice = {f: legs for f, legs in seen.items() if len(legs) > 1}
    assert not twice, f"in more than one leg: {twice}"


def test_a_file_added_later_lands_in_exactly_one_leg(tmp_path: Path) -> None:
    """The last leg is the remainder, so a new file needs no matrix edit.

    Proved on a scratch copy of the tree's file names under ``tmp_path``, never by writing into the real
    ``tests/browser`` (other guards read that tree, and a killed run would leave the file behind).
    """
    for name in _universe() | {"tests/browser/test_zz_matrix_probe.py"}:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()
    legs = [s["name"] for s in _shards() if "tests/browser/test_zz_matrix_probe.py" in _selected(s["paths"], tmp_path)]
    assert len(legs) == 1, legs
    # The same copy proves the claim is not vacuous: every real file is still in exactly one leg.
    for file in _universe():
        assert sum(file in _selected(s["paths"], tmp_path) for s in _shards()) == 1, file


def test_a_named_file_that_no_longer_exists_fails() -> None:
    with pytest.raises(AssertionError, match="does not exist"):
        _selected("tests/browser/test_no_such_file.py")
    with pytest.raises(AssertionError, match="does not exist"):
        _selected("tests/browser --ignore=tests/browser/test_no_such_file.py")


def test_each_leg_runs_its_paths_through_the_justfile_recipe() -> None:
    steps = [s for s in _browser_job()["steps"] if s.get("run", "").strip().startswith("just test-browser")]
    assert [s["run"].strip() for s in steps] == ["just test-browser ${{ matrix.shard.paths }}"]
    uploads = [s for s in _browser_job()["steps"] if "upload-artifact" in s.get("uses", "")]
    assert len(uploads) == 1
    assert "matrix.shard.name" in uploads[0]["with"]["name"], "legs would overwrite each other's trace artifact"


def _just_dry_run(*args: str) -> str:
    return subprocess.run(["just", "--dry-run", *args], cwd=_REPO_ROOT, capture_output=True, text=True, check=True).stderr  # noqa: S603, S607


def test_test_browser_without_arguments_still_runs_the_whole_suite() -> None:
    assert f"pytest tests/browser {_PARITY} -m browser -q" in _just_dry_run("test-browser")
    assert "pytest tests/browser/test_login.py -m browser -q" in _just_dry_run("test-browser", "tests/browser/test_login.py")


@pytest.mark.parametrize("test_result", ["failure", "cancelled", "skipped"])
def test_root_aggregate_is_red_when_the_test_workflow_is_not_a_success(test_result: str) -> None:
    """A failed, timed-out (cancelled) or skipped leg makes the reusable `test` workflow, and so the aggregate, non-success."""
    root = yaml.safe_load(_ROOT_WORKFLOW.read_text(encoding="utf-8"))
    assert root["jobs"]["test"]["uses"] == "./.github/workflows/tests.yml"
    aggregate = root["jobs"]["aggregate-results"]
    assert "test" in aggregate["needs"]
    gate = next(s["run"] for s in aggregate["steps"] if "Pipeline Results Summary" in s.get("run", ""))
    env = {
        **os.environ,
        "CODE_CHANGED": "true",
        "DETECT_RESULT": "success",
        "QUALITY_RESULT": "success",
        "TEST_RESULT": test_result,
        "SECURITY_RESULT": "success",
        "DOCKER_RESULT": "success",
    }
    result = subprocess.run(["/bin/bash", "-c", gate], env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert result.returncode == 1, result.stdout
    assert "Tests did not succeed" in result.stdout


def test_every_browser_leg_is_a_job_of_the_test_workflow_the_aggregate_waits_for() -> None:
    """The aggregate reads the reusable workflow's result, which covers every job in it, the browser matrix included."""
    workflow = yaml.safe_load(_TESTS_WORKFLOW.read_text(encoding="utf-8"))
    assert "browser" in workflow["jobs"]
    assert "continue-on-error" not in workflow["jobs"]["browser"]
