"""CI workflow wiring guard (Phase 63-02/63-03, CI-02 matrix wiring + CI-03 gate deferral).

Two Phase 63 invariants are structurally fragile and had NO automated guard before this
file: the parallel-CI matrix staying wired to the canonical shard list (CI-02), and the
combine/gate deferral protocol that makes the fan-out possible at all (CI-03).

**CI-03 is the highest-value assertion here.** The `just test-bucket` recipe MUST defer
pytest-cov's `fail_under` gate (`--cov-fail-under=0`) because a single shard only
exercises a fraction of ``phaze`` — enforcing the pyproject-wide global coverage gate against
one shard's PARTIAL coverage fails every matrix leg (exit 1) before its shard is uploaded,
which starves the ``combine`` job (``needs: [test]``) of any input and the whole gate
never runs. **This exact regression already happened once during this phase** — the
verifier caught every matrix leg exiting 1 for precisely this reason before the fix
landed. ``test_bucket_recipe_defers_the_coverage_gate`` below is a unit-speed tripwire
for that regression: it reads the ``test-bucket`` recipe body directly out of the
justfile and fails loud if ``--cov-fail-under=0`` is ever dropped.

The remaining tests assert the rest of the combine/gate protocol (the global coverage gate
is enforced exactly once, on the COMBINED number) and the CI-02 matrix-to-``ci_shards.json``
wiring (the matrix is derived via ``fromJSON`` of the setup job's output — not a
hardcoded, driftable shard list inline in the workflow). Each matrix leg also emits
JUnit XML and uploads those test results to Codecov independently from the combined
line-coverage report.

phaze-crq9k split the flat ``tests/buckets.json`` bucket-name list (still the single source
of truth for the ``tests/<bucket>/`` DIRECTORY partition the ``test_partition_guard.py``
guard enforces) from a NEW ``tests/ci_shards.json`` — the CI matrix source. Every shard is a
``{"name": ..., "paths": ...}`` object; most shards map 1:1 onto a ``tests/buckets.json``
bucket directory, but a bucket whose wall time dominates the matrix (``analyze``, ``shared``
as of this split) can be represented by SEVERAL shards, each a space-separated subset of
that bucket's subdirectories. Splitting the file (rather than overloading buckets.json's
shape) keeps the partition guard's directory-membership invariant untouched.

This guard is DB-free. It parses ``justfile`` and the workflows directly; one root-aggregate
contract executes that repository-owned shell fragment with synthetic job results to prove
both required failure paths. It lives in ``tests/shared/`` so it rides the ``shared-rest``
shard (see ``test_partition_guard.py`` for why bucket placement matters).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tomllib
from typing import Any

from packaging.requirements import Requirement
import pytest
import yaml

from tests._child_process_budget import CHILD_PROCESS_HANG_GUARD_SEC


# tests/shared/test_ci_workflow_wiring.py -> parents[2] == repo root.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_JUSTFILE = _REPO_ROOT / "justfile"
_WORKFLOW_PATH = _REPO_ROOT / ".github" / "workflows" / "tests.yml"
_CODE_QUALITY_WORKFLOW_PATH = _REPO_ROOT / ".github" / "workflows" / "code-quality.yml"
_DOCKER_PUBLISH_WORKFLOW_PATH = _REPO_ROOT / ".github" / "workflows" / "docker-publish.yml"
_SECURITY_WORKFLOW_PATH = _REPO_ROOT / ".github" / "workflows" / "security.yml"
_ROOT_WORKFLOW_PATH = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
_DEPENDABOT_PATH = _REPO_ROOT / ".github" / "dependabot.yml"
_PYPROJECT_PATH = _REPO_ROOT / "pyproject.toml"
_BUCKETS_JSON = _REPO_ROOT / "tests" / "buckets.json"
_CI_SHARDS_JSON = _REPO_ROOT / "tests" / "ci_shards.json"


def _extract_recipe(justfile_text: str, name: str) -> str:
    """Return the indented body of the top-level `just` recipe `name`.

    `just` recipe headers start at column 0 (optionally followed by parameters, then a
    trailing colon); the recipe body is every following line indented with whitespace.
    Anchoring the header match to the start of a line (``re.MULTILINE`` + ``^``) is
    load-bearing: it is what stops a recipe *name* merely mentioned inside a comment
    (e.g. the backtick-quoted ``coverage-combine`` reference in the ``test-bucket``
    doc comment) from being mistaken for the recipe's own header.
    """
    # `(?![\w-])` rather than `\b`: a `\b` after `test-browser` also matched the `test-browser-install`
    # header, which is the recipe this used to hand back. Dependencies may follow the colon.
    pattern = re.compile(rf"^{re.escape(name)}(?![\w-])[^\n:]*:(?!=)[^\n]*\n((?:[ \t]+.*\n?)*)", re.MULTILINE)
    match = pattern.search(justfile_text)
    assert match is not None, f"recipe {name!r} not found as a top-level header in {_JUSTFILE}"
    return match.group(1)


def _load_workflow() -> dict[str, Any]:
    assert _WORKFLOW_PATH.is_file(), f"missing workflow: {_WORKFLOW_PATH}"
    loaded: dict[str, Any] = yaml.safe_load(_WORKFLOW_PATH.read_text(encoding="utf-8"))
    return loaded


def _load_root_workflow() -> dict[str, Any]:
    assert _ROOT_WORKFLOW_PATH.is_file(), f"missing workflow: {_ROOT_WORKFLOW_PATH}"
    loaded: dict[str, Any] = yaml.safe_load(_ROOT_WORKFLOW_PATH.read_text(encoding="utf-8"))
    return loaded


def _load_code_quality_workflow() -> dict[str, Any]:
    assert _CODE_QUALITY_WORKFLOW_PATH.is_file(), f"missing workflow: {_CODE_QUALITY_WORKFLOW_PATH}"
    loaded: dict[str, Any] = yaml.safe_load(_CODE_QUALITY_WORKFLOW_PATH.read_text(encoding="utf-8"))
    return loaded


def _load_security_workflow() -> dict[str, Any]:
    assert _SECURITY_WORKFLOW_PATH.is_file(), f"missing workflow: {_SECURITY_WORKFLOW_PATH}"
    loaded: dict[str, Any] = yaml.safe_load(_SECURITY_WORKFLOW_PATH.read_text(encoding="utf-8"))
    return loaded


def test_dependabot_update_directories_exist() -> None:
    """Every Dependabot update entry must point at a directory present in the repository."""
    assert _DEPENDABOT_PATH.is_file(), f"missing Dependabot config: {_DEPENDABOT_PATH}"
    config: dict[str, Any] = yaml.safe_load(_DEPENDABOT_PATH.read_text(encoding="utf-8"))

    for update in config["updates"]:
        # `directory` and `directories` are mutually exclusive; one entry may list several directories.
        directories = [update["directory"]] if "directory" in update else update["directories"]
        for directory in directories:
            assert isinstance(directory, str) and directory.startswith("/"), directory
            if "*" in directory:
                assert list(_REPO_ROOT.glob(directory.lstrip("/"))), f"Dependabot glob matches nothing: {directory}"
                continue
            path = _REPO_ROOT / directory.lstrip("/")
            assert path.is_dir(), f"Dependabot directory does not exist: {directory}"


def _find_codecov_token_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every step in `job` whose text representation contains CODECOV_TOKEN."""
    hits: list[dict[str, Any]] = []
    for step in job.get("steps", []):
        if "CODECOV_TOKEN" in json.dumps(step):
            hits.append(step)
    return hits


def _browser_job() -> dict[str, Any]:
    """Return the real-browser job from the canonical test workflow."""
    return _load_workflow()["jobs"]["browser"]


def _find_run_step(job: dict[str, Any], needle: str) -> dict[str, Any]:
    """Return the unique run step containing ``needle``."""
    # Token-bounded: `just install` must not also match `just install-test-browser-ci`.
    hits = [step for step in job["steps"] if re.search(rf"{re.escape(needle)}(?![\w-])", step.get("run", ""))]
    assert len(hits) == 1, f"expected one browser step containing {needle!r}, found {len(hits)}"
    return hits[0]


def test_browser_ci_requires_the_template_class_guard_after_pinned_install() -> None:
    job = _browser_job()
    steps = job["steps"]
    install = _find_run_step(job, "just install")
    guard = _find_run_step(job, "pytest tests/shared/test_template_classes_resolve.py")
    assert guard["env"]["PHAZE_REQUIRE_TAILWIND"] == "1"
    assert "if" not in guard and not guard.get("continue-on-error", False)
    assert steps.index(install) < steps.index(guard) < steps.index(_find_run_step(job, "playwright --version"))
    justfile = _JUSTFILE.read_text(encoding="utf-8")
    assert "install: setup build-tailwind" in justfile


def test_root_ci_does_not_serialize_tests_behind_quality() -> None:
    """Tests may start after change detection while quality runs independently.

    The aggregate job owns the AND relationship between the two required results. Putting
    quality in ``test.needs`` adds the quality duration to the critical path without making
    the final verdict stricter.
    """
    jobs = _load_root_workflow()["jobs"]

    assert jobs["test"]["needs"] == ["detect-changes"]
    assert {"quality", "test"} <= set(jobs["aggregate-results"]["needs"])


@pytest.mark.parametrize(("test_result", "expected_exit"), [("success", 0), ("failure", 1), ("skipped", 1)])
def test_docs_only_pr_requires_a_passing_test_job(test_result: str, expected_exit: int) -> None:
    """The docs-only PR #559 shape must reach the whole-tree guards and fail if they fail."""
    jobs = _load_root_workflow()["jobs"]
    test_job = jobs["test"]
    assert test_job["needs"] == ["detect-changes"]
    assert "if" not in test_job, "docs-only changes must not skip the test workflow"

    classifier = _REPO_ROOT / "scripts" / "classify-changed-files.sh"
    changed_files = "docs/design/0018-set-projection-and-file-viewer.md\n"
    classified = subprocess.run(  # noqa: S603 - fixed in-repo script
        [str(classifier)], input=changed_files, capture_output=True, text=True, check=True
    )
    assert classified.stdout.strip() == "code-changed=false"

    gate = _find_run_step(jobs["aggregate-results"], "Pipeline Results Summary")["run"]
    env = {
        **os.environ,
        "CODE_CHANGED": "false",
        "DETECT_RESULT": "success",
        "QUALITY_RESULT": "success",
        "TEST_RESULT": test_result,
        "SECURITY_RESULT": "success",
        "DOCKER_RESULT": "skipped",
    }
    result = subprocess.run(["/bin/bash", "-c", gate], env=env, capture_output=True, text=True, check=False)  # noqa: S603 - trusted workflow
    assert result.returncode == expected_exit, result.stdout
    if expected_exit:
        assert "Tests did not succeed on docs-only change" in result.stdout
    else:
        assert "All required pipeline workflows passed" in result.stdout


def test_python_security_job_calls_the_public_bandit_recipe() -> None:
    """The workflow must use the current public recipe name, not the retired alias."""
    steps = _load_security_workflow()["jobs"]["python-security"]["steps"]
    runs = [step["run"] for step in steps if "run" in step]

    assert "just run-bandit" in runs
    assert "just security" not in runs


@pytest.mark.parametrize(
    ("quality_result", "test_result", "failure_message"),
    [
        pytest.param("failure", "success", "Code quality did not pass", id="quality-fails"),
        pytest.param("success", "failure", "Tests did not succeed", id="tests-fail"),
    ],
)
def test_root_ci_aggregate_rejects_each_required_gate_failure(quality_result: str, test_result: str, failure_message: str) -> None:
    """Either quality or tests failing must independently fail the aggregate verdict."""
    aggregate = _load_root_workflow()["jobs"]["aggregate-results"]
    gate = _find_run_step(aggregate, "Pipeline Results Summary")["run"]
    env = {
        **os.environ,
        "CODE_CHANGED": "true",
        "DETECT_RESULT": "success",
        "QUALITY_RESULT": quality_result,
        "TEST_RESULT": test_result,
        "SECURITY_RESULT": "success",
        "DOCKER_RESULT": "success",
    }

    result = subprocess.run(["/bin/bash", "-c", gate], env=env, capture_output=True, text=True, check=False)  # noqa: S603 - trusted in-repo workflow

    assert result.returncode == 1, result.stdout
    assert failure_message in result.stdout


def test_root_ci_retains_pull_request_cancellation() -> None:
    """Parallel startup must retain cancellation of superseded pull-request runs."""
    assert _load_root_workflow()["concurrency"] == {
        "group": "ci-${{ github.ref }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_bucket_recipe_defers_the_coverage_gate() -> None:
    """`just test-bucket` MUST pass --cov-fail-under=0 (CI-03, the regression tripwire).

    Without this flag, pytest-cov enforces pyproject's global fail_under gate against a single
    bucket's PARTIAL coverage, failing every matrix leg before its shard is uploaded —
    this happened once already this phase (verifier-caught) and starved `combine`.
    """
    recipe_body = _extract_recipe(_JUSTFILE.read_text(encoding="utf-8"), "test-bucket")
    assert "--cov-fail-under=0" in recipe_body, f"test-bucket recipe lost its gate deferral:\n{recipe_body}"
    # Sanity: the recipe still runs pytest against an explicit, caller-supplied shard path
    # (not vacuous). phaze-crq9k: PATHS is now a parameter (one or more `tests/...` paths
    # from tests/ci_shards.json) rather than always synthesizing `tests/<NAME>`, since a
    # single bucket directory can be split across several shards.
    assert 'pytest "${path_args[@]}"' in recipe_body, f"test-bucket recipe must run pytest against validated PATHS argv:\n{recipe_body}"


def test_bucket_recipe_records_per_test_coverage_contexts() -> None:
    """Every binary coverage shard retains the contexts required by repowise.

    Cobertura XML carries per-file totals but cannot represent pytest's per-test execution
    contexts. The binary ``.coverage.<bucket>`` shards are therefore the only CI output that can
    build repowise's test-to-code map after ``coverage combine``. Keep the flag in the shared
    recipe so every matrix leg records compatible context-bearing data.
    """
    recipe_body = _extract_recipe(_JUSTFILE.read_text(encoding="utf-8"), "test-bucket")
    assert "--cov-context=test" in recipe_body, f"test-bucket recipe lost per-test coverage contexts:\n{recipe_body}"


def test_bucket_recipe_emits_legacy_junit_xml_for_codecov() -> None:
    """Every matrix leg writes the pytest result file consumed by Codecov."""
    recipe_body = _extract_recipe(_JUSTFILE.read_text(encoding="utf-8"), "test-bucket")
    assert "--junitxml=junit.xml" in recipe_body, f"test-bucket recipe lost its JUnit XML output:\n{recipe_body}"
    assert re.search(r"(?:^|\s)-o\s+junit_family=legacy(?:\s|$)", recipe_body) is not None, (
        f"test-bucket recipe must use pytest's legacy JUnit family:\n{recipe_body}"
    )


def test_bucket_recipe_dumps_a_hung_test_before_the_job_limit() -> None:
    """phaze-gurn3: a hung shard must name its test before CI's job limit cancels it silently.

    The threshold must sit below the test job's ``timeout-minutes``, or the dump never prints.
    """
    recipe_body = _extract_recipe(_JUSTFILE.read_text(encoding="utf-8"), "test-bucket")
    match = re.search(r"(?:^|\s)-o\s+faulthandler_timeout=(\d+)(?:\s|$)", recipe_body)
    assert match is not None, f"test-bucket recipe lost its hung-test faulthandler dump:\n{recipe_body}"
    job_limit_sec = 60 * int(_load_workflow()["jobs"]["test"]["timeout-minutes"])
    assert 0 < int(match.group(1)) < job_limit_sec


def test_faulthandler_timeout_names_the_hung_test(tmp_path: Path) -> None:
    """Runs pytest's own ``faulthandler_timeout`` (the backstop above) against a test that outlives it.

    Checked here rather than assumed: the dump must carry the stuck test's own frame, or the
    backstop would still leave a hang anonymous.
    """
    (tmp_path / "test_sleeper.py").write_text("import time\n\n\ndef test_outlives_the_threshold():\n    time.sleep(3)\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "test_sleeper.py", "-p", "no:cacheprovider", "-q", "-o", "faulthandler_timeout=1"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=CHILD_PROCESS_HANG_GUARD_SEC,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Timeout (0:00:01)!" in output, output
    assert "in test_outlives_the_threshold" in output, output


def test_coverage_combine_recipe_enforces_the_gate_exactly_once() -> None:
    """`coverage-combine` merges shards and enforces the global gate on the COMBINED number.

    The per-bucket deferral in test-bucket only makes sense if something enforces the
    real gate afterward. This recipe is that "afterward": combine -> xml -> json ->
    report --fail-under, run once against the merged coverage data. Phase 64 raised the
    gate above the 90.38% baseline; test_coverage_gate.py owns the exact-value invariant,
    so here we only assert the recipe still enforces a global fail-under gate at all.
    """
    recipe_body = _extract_recipe(_JUSTFILE.read_text(encoding="utf-8"), "combine-coverage")
    assert "coverage combine" in recipe_body
    assert "coverage xml" in recipe_body
    assert re.search(r"coverage report --fail-under=\d+", recipe_body) is not None


def test_codecov_uploads_matrix_test_results_and_combined_coverage_separately() -> None:
    """Matrix legs publish JUnit results without changing combined coverage upload behavior."""
    workflow = _load_workflow()
    jobs = workflow["jobs"]

    test_job_hits = _find_codecov_token_steps(jobs["test"])
    assert len(test_job_hits) == 1, f"expected one CODECOV test-results step in each matrix leg, found {test_job_hits}"
    (test_results_step,) = test_job_hits
    assert test_results_step.get("name") == "📊 Upload test results to Codecov", test_results_step
    assert test_results_step.get("if") == "${{ !cancelled() }}", test_results_step
    assert test_results_step.get("uses") == "codecov/codecov-action@303a32d7a59b442fa8d48b6a1cc6825c09c847a5", test_results_step
    assert test_results_step.get("with") == {
        "disable_search": True,
        "files": "./junit.xml",
        "report_type": "test_results",
        "token": "${{ secrets.CODECOV_TOKEN }}",
    }, test_results_step

    combine_job_hits = _find_codecov_token_steps(jobs["combine"])
    assert len(combine_job_hits) == 1, f"expected exactly one CODECOV_TOKEN-bearing step in combine, found {len(combine_job_hits)}"
    (codecov_step,) = combine_job_hits
    assert codecov_step.get("uses") == "codecov/codecov-action@303a32d7a59b442fa8d48b6a1cc6825c09c847a5", codecov_step
    assert codecov_step.get("with") == {"flags": "unittests", "disable_search": True, "files": "./coverage.xml"}, codecov_step
    assert codecov_step.get("env") == {"CODECOV_TOKEN": "${{ secrets.CODECOV_TOKEN }}"}, codecov_step


def test_setup_uv_cache_has_one_writer_and_parallel_jobs_are_restore_only() -> None:
    """One deterministic job persists uv's shared key; parallel consumers never race to create it."""
    workflow_paths = (
        _CODE_QUALITY_WORKFLOW_PATH,
        _WORKFLOW_PATH,
        _SECURITY_WORKFLOW_PATH,
        _DOCKER_PUBLISH_WORKFLOW_PATH,
    )
    setup_uv_steps: list[tuple[str, str, dict[str, Any]]] = []
    for path in workflow_paths:
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in workflow["jobs"].items():
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("astral-sh/setup-uv@"):
                    setup_uv_steps.append((path.name, job_name, step))

    assert setup_uv_steps, "expected setup-uv steps in CI workflows"
    cache_writers: list[tuple[str, str]] = []
    for workflow_name, job_name, step in setup_uv_steps:
        inputs = step.get("with", {})
        assert inputs.get("enable-cache") is True, (workflow_name, job_name, inputs)
        if inputs.get("save-cache") is True:
            cache_writers.append((workflow_name, job_name))
        else:
            assert inputs.get("save-cache") is False, (workflow_name, job_name, inputs)

    assert cache_writers == [("code-quality.yml", "code-quality")]


def test_combine_job_downloads_shards_and_runs_the_combine_recipe() -> None:
    """`combine` fans in every bucket's shard artifact then delegates to `just combine-coverage`.

    This is the other half of CI-03: a single combined upload requires the combine job
    to actually download every `coverage-*` artifact (not just the last one) before
    running the recipe that merges + gates them.
    """
    jobs = _load_workflow()["jobs"]
    combine_job = jobs["combine"]
    steps = combine_job["steps"]

    download_steps = [s for s in steps if "download-artifact" in s.get("uses", "")]
    assert len(download_steps) == 1, f"expected exactly one artifact-download step in combine, found {len(download_steps)}"
    download_with = download_steps[0].get("with", {})
    assert download_with.get("pattern") == "coverage-*", download_with
    assert download_with.get("merge-multiple") is True, download_with

    run_steps = [s.get("run", "") for s in steps if "run" in s]
    assert any(run.strip() == "just combine-coverage" for run in run_steps), run_steps

    # combine must wait on the full matrix fan-out, not run ahead of shard uploads.
    assert combine_job["needs"] == ["test"]


def test_combine_job_exports_both_repowise_coverage_inputs() -> None:
    """The run artifact exposes the contextual map and the per-file totals together.

    CI must not ingest into its ephemeral repowise index. It does need to preserve the combined
    binary report (per-test contexts) alongside ``coverage.xml`` (per-file totals), so a human can
    download a commit-paired report while the durable local refresh remains
    ``just refresh-repowise-coverage <seat>``.
    """
    combine_steps = _load_workflow()["jobs"]["combine"]["steps"]
    uploads = [step for step in combine_steps if "actions/upload-artifact" in step.get("uses", "")]
    combined_uploads = [step for step in uploads if step.get("with", {}).get("name") == "coverage-combined"]
    assert len(combined_uploads) == 1, f"expected one coverage-combined artifact upload, found: {combined_uploads}"

    upload_with = combined_uploads[0]["with"]
    uploaded_paths = set(upload_with["path"].splitlines())
    assert uploaded_paths == {".coverage", "coverage.xml"}, upload_with
    assert upload_with.get("include-hidden-files") is True, upload_with
    assert upload_with.get("if-no-files-found") == "error", upload_with


def test_matrix_bucket_list_is_derived_via_fromjson_not_hardcoded() -> None:
    """CI-02: the test job's matrix comes from setup's buckets output, not an inline list.

    A hardcoded bucket array in the matrix could silently drift from buckets.json (add
    a bucket to the json without ever adding it to the matrix -> a whole shard's worth
    of coverage silently stops running). Deriving the matrix via fromJSON of the setup
    job's output makes drift structurally impossible.
    """
    jobs = _load_workflow()["jobs"]
    test_job = jobs["test"]

    strategy = test_job["strategy"]
    assert strategy["fail-fast"] is False, "fail-fast must stay disabled so one bucket's failure doesn't hide others"

    matrix_bucket_expr = strategy["matrix"]["bucket"]
    assert matrix_bucket_expr == "${{ fromJSON(needs.setup.outputs.buckets) }}", (
        f"matrix.bucket must be sourced via fromJSON(needs.setup.outputs.buckets), got: {matrix_bucket_expr!r}"
    )
    assert test_job["needs"] == ["setup"], "test job must depend on setup to receive the buckets output"


def test_setup_job_reads_the_canonical_ci_shards_json() -> None:
    """CI-02: setup's `buckets` output is read from tests/ci_shards.json, the single source
    of truth also consumed by `just test-bucket` — never a copy hardcoded into the workflow.

    phaze-crq9k: this is deliberately `tests/ci_shards.json`, NOT `tests/buckets.json` (the
    latter stays the partition guard's fixed 8-directory-name list — see
    `test_partition_guard.py`). The two are related but distinct: every shard's `paths`
    must resolve under a known bucket directory, checked below.
    """
    jobs = _load_workflow()["jobs"]
    setup_job = jobs["setup"]

    assert setup_job["outputs"]["buckets"] == "${{ steps.buckets.outputs.buckets }}"

    run_steps = [s.get("run", "") for s in setup_job["steps"] if "run" in s]
    assert any("tests/ci_shards.json" in run for run in run_steps), (
        f"setup job must read tests/ci_shards.json (single source of truth), steps were: {run_steps}"
    )

    assert _CI_SHARDS_JSON.is_file(), f"missing canonical CI shard list: {_CI_SHARDS_JSON}"
    shards = json.loads(_CI_SHARDS_JSON.read_text(encoding="utf-8"))
    assert shards, "ci_shards.json parsed to an empty list"

    names = [shard["name"] for shard in shards]
    assert len(names) == len(set(names)), f"duplicate shard names in ci_shards.json: {names}"

    # Every shard's paths must be non-empty and resolve under a bucket the partition guard
    # actually knows about (drift-proofing the drift-proofer): a shard path of
    # "tests/shared/routers" or "tests/shared --ignore=tests/shared/core" both key off the
    # `shared` bucket; a typo'd bucket segment here would silently stop running real tests.
    assert _BUCKETS_JSON.is_file(), f"missing canonical bucket list: {_BUCKETS_JSON}"
    known_buckets = set(json.loads(_BUCKETS_JSON.read_text(encoding="utf-8")))
    selected_by_file: dict[Path, list[str]] = {}
    for shard in shards:
        assert shard.get("paths"), f"shard {shard.get('name')!r} has empty paths"
        tokens = shlex.split(shard["paths"])
        for token in tokens:
            if token.startswith("--"):
                # A pytest flag (e.g. --ignore=tests/shared/core), not a collection path.
                assert token.startswith("--ignore=tests/"), f"shard {shard['name']!r} has unsupported pytest flag {token!r}"
                continue
            assert token.startswith("tests/"), f"shard {shard['name']!r} path {token!r} must start with tests/"
            bucket = token.removeprefix("tests/").split("/")[0]
            assert bucket in known_buckets, f"shard {shard['name']!r} path {token!r} references unknown bucket {bucket!r}"

        ignored = [(_REPO_ROOT / token.removeprefix("--ignore=")).resolve() for token in tokens if token.startswith("--ignore=")]
        selected: set[Path] = set()
        for token in (token for token in tokens if not token.startswith("--")):
            path = (_REPO_ROOT / token).resolve()
            assert path.exists(), f"shard {shard['name']!r} path does not exist: {token!r}"
            candidates = [path] if path.is_file() else list(path.rglob("*.py"))
            selected.update(candidate for candidate in candidates if candidate.name.startswith("test_") or candidate.name.endswith("_test.py"))
        for ignored_path in ignored:
            selected = {candidate for candidate in selected if candidate != ignored_path and ignored_path not in candidate.parents}
        for candidate in selected:
            selected_by_file.setdefault(candidate, []).append(shard["name"])

    browser_root = (_REPO_ROOT / "tests" / "browser").resolve()
    expected = {
        path.resolve()
        for path in (_REPO_ROOT / "tests").rglob("*.py")
        if (path.name.startswith("test_") or path.name.endswith("_test.py")) and browser_root not in path.resolve().parents
    }
    actual = set(selected_by_file)
    assert actual == expected, (
        "CI shards must collect every non-browser test file exactly once; "
        f"missing={sorted(str(path.relative_to(_REPO_ROOT)) for path in expected - actual)!r}, "
        f"extra={sorted(str(path.relative_to(_REPO_ROOT)) for path in actual - expected)!r}"
    )
    duplicates = {str(path.relative_to(_REPO_ROOT)): owners for path, owners in selected_by_file.items() if len(owners) != 1}
    assert not duplicates, f"CI shard test files overlap: {duplicates!r}"


def _assert_browser_group_is_exactly_pinned_playwright(browser_group: list[str]) -> None:
    """Assert the `browser` dependency-group's SHAPE, not its value (phaze-noxs2).

    The invariant is that the group holds exactly one requirement, it is playwright, and
    its specifier is a single exact ``==`` pin -- never that the pin names any particular
    version. Unlike the litellm pin (phaze-85zxu), nothing in this repo's browser suite
    measures a verdict against a specific playwright release: `just install-test-browser`'s
    own comment states the reason for the pin is keeping the resolved browser *revision*
    reproducible across an unchanged commit (via `uv.lock`), not that 1.62.0 itself has any
    load-bearing behavior. So the guard here is a pure structural policy check, and a
    deliberate playwright bump passes it without editing this test -- only a widened,
    dropped, or diluted pin trips it.

    """
    assert len(browser_group) == 1, f"`browser` dependency-group must hold exactly one requirement; got {browser_group!r}"
    requirement = Requirement(browser_group[0])
    assert requirement.name == "playwright", f"`browser` dependency-group's sole requirement must be playwright; got {requirement.name!r}"
    specs = list(requirement.specifier)
    assert len(specs) == 1, f"playwright's specifier must be a single exact pin; got {str(requirement.specifier)!r}"
    (spec,) = specs
    assert spec.operator == "==", f"playwright must be pinned with `==`, not {spec.operator!r} ({browser_group[0]!r})"


def test_browser_toolchain_is_exactly_pinned_in_an_optional_group() -> None:
    """The browser runner cannot float independently of the reviewed lockfile.

    Playwright is a development-only dependency group, deliberately isolated from the
    runtime dependency set. See
    `_assert_browser_group_is_exactly_pinned_playwright` for why the check is structural
    rather than a duplicated literal.
    """
    pyproject = tomllib.loads(_PYPROJECT_PATH.read_text(encoding="utf-8"))
    _assert_browser_group_is_exactly_pinned_playwright(pyproject["dependency-groups"]["browser"])

    justfile_text = _JUSTFILE.read_text(encoding="utf-8")
    install_recipe = _extract_recipe(justfile_text, "install-test-browser")
    ci_install_recipe = _extract_recipe(justfile_text, "install-test-browser-ci")
    test_recipe = _extract_recipe(justfile_text, "test-browser")
    for recipe in (install_recipe, ci_install_recipe, test_recipe):
        assert "--group browser" in recipe
        assert "--with playwright" not in recipe


@pytest.mark.parametrize(
    ("browser_group", "match"),
    [
        pytest.param(["playwright>=1.62.0"], "must be pinned with `==`", id="floor-only-not-exact"),
        pytest.param(["playwright"], "single exact pin", id="unpinned"),
        pytest.param([], "exactly one requirement", id="empty-group"),
        pytest.param(["playwright==1.62.0", "pytest==8.0.0"], "exactly one requirement", id="second-package-added"),
    ],
)
def test_browser_group_guard_rejects_every_broken_shape(browser_group: list[str], match: str) -> None:
    """RED before green, four ways, each failing the real guard for its own reason (phaze-noxs2 AC2/AC3).

    Calls `_assert_browser_group_is_exactly_pinned_playwright` directly -- the guard's own
    assertion helper -- rather than re-implementing its checks inline. A discrimination test
    that restates the loop it discriminates only proves it agrees with itself (phaze-prla2).
    """
    with pytest.raises(AssertionError, match=re.escape(match)):
        _assert_browser_group_is_exactly_pinned_playwright(browser_group)


def test_browser_group_guard_accepts_a_deliberate_playwright_bump() -> None:
    """The property the old duplicated-literal guard lacked, and the reason it drifted.

    A routine ``playwright==1.62.0`` -> ``==1.63.0`` bump is exactly the case this bead
    exists to let pass WITHOUT editing this test. The four rejection cases above only prove
    the guard is strict; without this, a future tightening of the helper (e.g. pinning the
    version after all) could keep every rejection case green while silently reintroducing
    the defect.
    """
    _assert_browser_group_is_exactly_pinned_playwright(["playwright==1.63.0"])


def test_browser_ci_installs_headless_shell_without_apt() -> None:
    """Hosted CI must never enter Playwright's unconditional apt update path."""
    browser_job = _browser_job()
    browser_job_text = json.dumps(browser_job)
    assert browser_job["runs-on"] == "ubuntu-latest"
    assert "apt-get" not in browser_job_text
    assert "--with-deps" not in browser_job_text

    justfile_text = _JUSTFILE.read_text(encoding="utf-8")
    local_recipe = _extract_recipe(justfile_text, "install-test-browser")
    ci_recipe = _extract_recipe(justfile_text, "install-test-browser-ci")
    assert "playwright install --with-deps chromium" in local_recipe
    assert "playwright install --only-shell chromium" in ci_recipe


def test_browser_cache_key_tracks_locked_toolchain_platform_and_payload() -> None:
    """An incompatible browser build must not be restored across toolchain/platform changes."""
    browser_job = _browser_job()
    cache_steps = [step for step in browser_job["steps"] if "actions/cache" in step.get("uses", "")]
    assert len(cache_steps) == 1
    cache_step = cache_steps[0]
    assert cache_step["id"] == "chromium-cache"
    assert cache_step["with"]["key"] == ("playwright-${{ runner.os }}-${{ runner.arch }}-${{ steps.playwright.outputs.version }}-headless-shell")

    version_step = _find_run_step(browser_job, "playwright --version")
    assert "uv run --group browser" in version_step["run"]


def test_browser_install_timeout_preserves_the_real_exit_status() -> None:
    """The install is bounded and distinguishes timeout 124 from other failures."""
    install_step = _find_run_step(_browser_job(), "just install-test-browser-ci")
    run = install_step["run"]
    assert "timeout --kill-after=5s 300 just install-test-browser-ci" in run
    assert "status=$?" in run
    assert "if ! timeout" not in run
    assert 'if [ "${status}" -eq 124 ]' in run
    assert 'exit "${status}"' in run


def test_browser_launch_smoke_precedes_the_contract_suite() -> None:
    """A bounded real launch separates browser infrastructure failures from test failures."""
    browser_job = _browser_job()
    steps = browser_job["steps"]
    smoke_step = _find_run_step(browser_job, "playwright.chromium.launch()")
    suite_steps = [step for step in steps if step.get("run", "").strip() == "just test-browser ${{ matrix.shard.paths }}"]
    assert len(suite_steps) == 1
    (suite_step,) = suite_steps
    assert "timeout --kill-after=5s 30" in smoke_step["run"]
    assert steps.index(smoke_step) < steps.index(suite_step)


# phaze-jjjy8: `alerts/phaze-alerts.test.yml` was executed by no workflow and no justfile
# recipe at all -- only asserted to exist (test_the_promtool_unit_tests_cover_the_accepted_drain_rate)
# -- so it could diverge from `phaze-alerts.yml` indefinitely with nothing red. `just
# alerts-test` (a dependency of `just check-all`) closes the justfile half;
# `.github/workflows/code-quality.yml` installing a real `promtool` and running that recipe
# closes the CI half, so a local-only skip is never the only place this runs.
_ALERTS_TEST_ALERT_YAML = _REPO_ROOT / "alerts" / "phaze-alerts.test.yml"
_ALERT_RULES_TEST_MODULE = _REPO_ROOT / "tests" / "shared" / "telemetry" / "test_alert_rules.py"

# Matches `v3.10.0` / `3.10.0` wherever it appears, so the same pattern reads a `prom/
# prometheus:vX.Y.Z` docker tag, a GitHub release tag, and a `prometheus-X.Y.Z...` asset name.
_PROMETHEUS_VERSION_RE = re.compile(r"\bv?(\d+\.\d+\.\d+)\b")


def _promtool_versions_cited(text: str) -> set[str]:
    """Every Prometheus version cited near the word ``prometheus`` in ``text``.

    Deliberately narrow (only lines mentioning ``prometheus``) rather than every bare
    ``X.Y.Z`` in the file -- a CalVer-style date or an unrelated dependency pin would
    otherwise false-positive as a second, disagreeing citation.
    """
    versions: set[str] = set()
    for line in text.splitlines():
        if "prometheus" not in line.lower():
            continue
        versions.update(_PROMETHEUS_VERSION_RE.findall(line))
    return versions


def test_code_quality_installs_and_runs_promtool_for_alert_rules() -> None:
    """CI must actually RUN the alert-rule promtool tests, not merely wire a skippable recipe.

    `just test-alerts` loudly skips when `promtool` is not on the local PATH -- correct for a
    developer machine, wrong for CI. This pins that CI installs the binary and then runs the
    recipe, so the skip path is never the only place phaze-jjjy8 acceptance 2/3 actually run.
    """
    steps = _load_code_quality_workflow()["jobs"]["code-quality"]["steps"]
    runs = [step.get("run", "") for step in steps]

    install_steps = [run for run in runs if "promtool" in run and "install" in run.lower()]
    assert install_steps, "no step in code-quality.yml installs promtool"

    alerts_test_steps = [run for run in runs if run.strip() == "just test-alerts"]
    assert len(alerts_test_steps) == 1, f"expected exactly one `just test-alerts` step, found {len(alerts_test_steps)}"

    install_index = next(i for i, run in enumerate(runs) if run in install_steps)
    alerts_test_index = next(i for i, run in enumerate(runs) if run.strip() == "just test-alerts")
    assert install_index < alerts_test_index, "promtool must be installed BEFORE `just test-alerts` runs, not after"


def test_promtool_version_pin_agrees_across_ci_and_alert_fixtures() -> None:
    """The v3.10.0 pin must be the SAME number everywhere it is cited.

    Three independent places name a Prometheus version: the `docker run` reproduce command
    in `alerts/phaze-alerts.test.yml`'s header comment, the identical reproduce command in
    `tests/shared/telemetry/test_alert_rules.py`'s module docstring, and the binary CI
    actually installs in `code-quality.yml`. This is the hadolint-pin shape
    (`test_hadolint_version_pin.py`) applied to a second external tool: two of the three
    citations are prose a human could edit independently of the one CI reads, and drifting
    apart would mean a developer's local `docker run` reproduces a DIFFERENT promtool
    version than the one that actually gates CI.
    """
    code_quality_text = _CODE_QUALITY_WORKFLOW_PATH.read_text(encoding="utf-8")
    alerts_test_text = _ALERTS_TEST_ALERT_YAML.read_text(encoding="utf-8")
    module_docstring_text = _ALERT_RULES_TEST_MODULE.read_text(encoding="utf-8")

    ci_versions = _promtool_versions_cited(code_quality_text)
    alerts_versions = _promtool_versions_cited(alerts_test_text)
    docstring_versions = _promtool_versions_cited(module_docstring_text)

    assert ci_versions, "code-quality.yml cites no Prometheus version near the word 'prometheus'"
    assert alerts_versions, "alerts/phaze-alerts.test.yml cites no Prometheus version"
    assert docstring_versions, "test_alert_rules.py's module docstring cites no Prometheus version"

    assert ci_versions == alerts_versions == docstring_versions, (
        f"promtool version pin has drifted: code-quality.yml={ci_versions}, "
        f"alerts/phaze-alerts.test.yml={alerts_versions}, test_alert_rules.py={docstring_versions}"
    )
