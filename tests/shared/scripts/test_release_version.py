"""phaze-po6hw: every build reports its real release number, and a release tag that differs from it fails before any publish.

Acceptance criteria and the tests that discharge them:

* guard passes on an equal tag and fails on a different one -> ``test_check_tag_*``, and ``test_cli_guard_*`` runs the real
  script the workflow runs, in a subprocess, against a repository copy;
* the guard runs before the publish jobs -> ``test_every_image_pushing_job_waits_for_the_guard`` (the workflow's job graph);
* header, heartbeat and report-deployments report the new number -> ``test_the_installed_package_reports_the_committed_number``
  (all three read ``importlib.metadata.version("phaze")``, pinned by ``test_all_three_consumers_read_package_metadata``);
* ``uv lock --check`` -> ``test_pyproject_and_lock_agree``.
"""

from __future__ import annotations

import datetime
import importlib.metadata
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

from scripts import release_version as rv


ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "docker-publish.yml"


def _copy(tmp_path: Path, version: str) -> Path:
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copy(ROOT / name, tmp_path / name)
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "release_version.py", tmp_path / "scripts" / "release_version.py")
    rv.set_version(tmp_path, version)
    return tmp_path


def test_next_version_counts_this_months_releases_from_zero() -> None:
    today = datetime.date(2026, 12, 27)
    assert rv.next_version([], today) == "2026.12.0"
    assert rv.next_version(["2026.12.0", "2026.12.3", "2026.12.1", "2026.11.9", "2025.12.7", "v2026.12.8", "2026.12"], today) == "2026.12.4"


def test_next_version_resets_in_a_new_month_and_year() -> None:
    assert rv.next_version(["2026.12.3"], datetime.date(2027, 1, 2)) == "2027.1.0"
    assert rv.next_version(["2026.9.7"], datetime.date(2026, 10, 1)) == "2026.10.0"


def test_pyproject_and_lock_agree() -> None:
    project, lock = rv.read_versions(ROOT)
    assert project == lock
    assert rv.VERSION_RE.fullmatch(project)
    assert rv.check(ROOT) == project


def test_the_installed_package_reports_the_committed_number() -> None:
    assert importlib.metadata.version("phaze") == rv.read_versions(ROOT)[0]


def test_all_three_consumers_read_package_metadata() -> None:
    assert 'importlib.metadata.version("phaze")' in (ROOT / "src/phaze/version.py").read_text().replace("'", '"')
    assert 'importlib.metadata.version("phaze")' in (ROOT / "src/phaze/tasks/heartbeat.py").read_text()
    assert "importlib.metadata.version('phaze')" in (ROOT / "scripts/report-deployments.py").read_text()


def test_check_tag_passes_on_an_equal_tag(tmp_path: Path) -> None:
    root = _copy(tmp_path, "2027.1.0")
    assert rv.check(root, "2027.1.0") == "2027.1.0"


@pytest.mark.parametrize("tag", ["2027.1.1", "v2027.1.0", "2026.12.4", "2027.01.0", "main"])
def test_check_tag_fails_on_a_different_tag(tmp_path: Path, tag: str) -> None:
    root = _copy(tmp_path, "2027.1.0")
    with pytest.raises(SystemExit, match="does not match"):
        rv.check(root, tag)


def test_check_fails_when_pyproject_and_lock_disagree(tmp_path: Path) -> None:
    root = _copy(tmp_path, "2027.1.0")
    lock = root / "uv.lock"
    lock.write_text(lock.read_text().replace('name = "phaze"\nversion = "2027.1.0"', 'name = "phaze"\nversion = "2026.10.9"'))
    with pytest.raises(SystemExit, match=r"uv\.lock says 2026\.10\.9"):
        rv.check(root)


@pytest.mark.parametrize("version", ["2026.10", "2026.07.0", "v2026.7.0", "2026.7.01", ""])
def test_set_refuses_a_number_that_is_not_calver(tmp_path: Path, version: str) -> None:
    with pytest.raises(SystemExit, match="not CalVer"):
        rv.set_version(_copy(tmp_path, "2027.1.0"), version)


def test_check_refuses_a_malformed_committed_number(tmp_path: Path) -> None:
    root = _copy(tmp_path, "2027.1.0")
    for name in ("pyproject.toml", "uv.lock"):
        path = root / name
        path.write_text(path.read_text().replace("2027.1.0", "2027.01.0", 1))
    with pytest.raises(SystemExit, match="not CalVer"):
        rv.check(root)


def test_a_missing_entry_is_reported(tmp_path: Path) -> None:
    root = _copy(tmp_path, "2027.1.0")
    (root / "uv.lock").write_text("")
    with pytest.raises(SystemExit, match="found 0"):
        rv.read_versions(root)


def _run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-I", str(root / "scripts" / "release_version.py"), *args], capture_output=True, text=True, check=False)  # noqa: S603


def test_cli_guard_passes_on_an_equal_tag_and_fails_on_a_different_one(tmp_path: Path) -> None:
    """The command the workflow runs: exit 0 on the equal tag, non-zero naming both numbers on a different one."""
    # The script reads the repository it lives in, so run the copy: its ROOT is tmp_path.
    root = _copy(tmp_path, "2027.1.0")
    assert _run(root, "check-tag", "2027.1.0").returncode == 0
    assert _run(root, "check").returncode == 0
    bad = _run(root, "check-tag", "2027.1.1")
    assert bad.returncode != 0
    assert "2027.1.1" in bad.stderr
    assert "2027.1.0" in bad.stderr


def test_cli_set_writes_both_files_and_next_prints_a_number(tmp_path: Path) -> None:
    root = _copy(tmp_path, "2027.1.0")
    done = _run(root, "set", "2027.2.0")
    assert done.returncode == 0
    assert rv.read_versions(root) == ("2027.2.0", "2027.2.0")


def test_main_next_and_set_default_use_tags_and_today(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    today = datetime.datetime.now(datetime.UTC).date()
    monkeypatch.setattr(rv, "_git_tags", lambda: [f"{today.year}.{today.month}.2"])
    assert rv.main(["next"]) == 0
    assert capsys.readouterr().out.strip() == f"{today.year}.{today.month}.3"
    root = _copy(tmp_path, "2027.1.0")
    monkeypatch.setattr(rv, "ROOT", root)
    assert rv.main(["set"]) == 0
    assert rv.read_versions(root)[0] == f"{today.year}.{today.month}.3"
    assert rv.main(["check"]) == 0
    assert rv.main(["check-tag", f"{today.year}.{today.month}.3"]) == 0


def test_git_tags_lists_this_repositorys_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    class Done:
        stdout = "2026.12.3\n2026.12.2\n"

    monkeypatch.setattr(rv.subprocess, "run", lambda *_a, **_k: Done())
    assert rv._git_tags() == ["2026.12.3", "2026.12.2"]


def _jobs() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    jobs: dict[str, Any] = loaded["jobs"]
    return jobs


def _needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _ancestors(jobs: dict[str, Any], name: str) -> set[str]:
    seen: set[str] = set()
    todo = _needs(jobs[name])
    while todo:
        job = todo.pop()
        if job not in seen:
            seen.add(job)
            todo.extend(_needs(jobs[job]))
    return seen


def test_every_image_pushing_job_waits_for_the_guard() -> None:
    jobs = _jobs()
    pushing = [
        name
        for name, job in jobs.items()
        if any(
            "push" in step.get("with", {}) and str(step["with"]["push"]).lower() not in ("false", "${{ false }}")
            for step in job.get("steps", [])
            if isinstance(step.get("with"), dict)
        )
    ]
    assert {"build-and-push", "parity-guard", "build-job-runner"} <= set(pushing)
    for name in pushing:
        assert "release-version-guard" in _ancestors(jobs, name), f"{name} can push an image before the release-version guard ran"


def test_the_guard_runs_the_script_and_the_dead_build_argument_is_gone() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    guard = _jobs()["release-version-guard"]
    runs = "\n".join(step.get("run", "") for step in guard["steps"])
    assert 'release_version.py check-tag "${REF_NAME}"' in runs
    assert "github.ref_type" in str(guard)
    assert "BUILD_VERSION" not in text
