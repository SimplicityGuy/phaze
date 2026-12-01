"""Exercise updater failure and no-backup reporting without network or databases."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "update-project.sh"
_LOCK = 'version = 1\n\n[[package]]\nname = "demo"\nversion = "1.0.0"\n'


class UpdateProjectShellTests(unittest.TestCase):
    def _run(
        self,
        commands: str,
        *,
        fail_stage: str = "",
        updated_lock: str = _LOCK,
        flags: tuple[str, ...] = (),
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        source = _SCRIPT.read_text()
        self.assertTrue(source.endswith("\nmain\n"))
        # Load the actual functions, parser and ERR trap; omit only the networked main call.
        source = source.removesuffix("main\n")
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        with tempfile.TemporaryDirectory(prefix="phaze-updater-shell-") as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0.0"\n')
            (root / "uv.lock").write_text(_LOCK)
            (root / "updated.lock").write_text(updated_lock)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            tools = {
                "just": (
                    '#!/bin/sh\nprintf "%s\\n" "$1" >> "$TEST_PHASE_LOG"\n'
                    'if [ "$1" = upgrade-lock ]; then cp "$TEST_UPDATED_LOCK" uv.lock; fi\n'
                    'if [ "$1" = "$TEST_FAIL_STAGE" ]; then exit 17; fi\n'
                ),
                "uv": ('#!/bin/sh\nif [ "$1" = run ] && [ "$2" = python ]; then\n  shift 2\n  exec "$TEST_PYTHON" "$@"\nfi\n'),
                **dict.fromkeys(("pre-commit", "git", "curl", "jq"), "#!/bin/sh\nexit 0\n"),
            }
            for name, content in tools.items():
                tool = bin_dir / name
                tool.write_text(content)
                tool.chmod(0o755)
            environment = {
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "TEST_PHASE_LOG": str(root / "phases"),
                "TEST_UPDATED_LOCK": str(root / "updated.lock"),
                "TEST_FAIL_STAGE": fail_stage,
                "TEST_PYTHON": sys.executable,
                "TMPDIR": str(root),
            }
            result = subprocess.run(  # noqa: S603 - actual repo shell functions, hermetic commands
                [bash or "bash", "-c", source + commands, "updater-test", "--no-backup", *flags],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )
            phase_log = root / "phases"
            phases = phase_log.read_text().splitlines() if phase_log.exists() else []
            self.assertEqual(list(root.glob("phaze-update-lock.*")), [])
            return result, phases

    def _assert_failed_stage(self, stage: str) -> None:
        result, phases = self._run("run_tests\ngenerate_summary\necho REACHED_COMPLETE\n", fail_stage=stage)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(phases, ["lint", "typecheck", "test"])
        self.assertNotIn("REACHED_COMPLETE", result.stdout)
        self.assertNotIn("Everything is already up to date", result.stdout)

    def test_lint_failure_returns_nonzero_after_running_every_check(self) -> None:
        self._assert_failed_stage("lint")

    def test_type_failure_returns_nonzero_after_running_every_check(self) -> None:
        self._assert_failed_stage("typecheck")

    def test_python_failure_returns_nonzero_after_running_every_check(self) -> None:
        self._assert_failed_stage("test")

    def test_successful_checks_reach_completion(self) -> None:
        result, phases = self._run("run_tests\ngenerate_summary\necho REACHED_COMPLETE\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(phases, ["lint", "typecheck", "test"])
        self.assertIn("REACHED_COMPLETE", result.stdout)

    def test_explicit_skip_tests_option_remains_an_opt_out(self) -> None:
        result, phases = self._run("run_tests\necho REACHED_COMPLETE\n", flags=("--skip-tests",))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(phases, [])
        self.assertIn("Skipping tests (--skip-tests)", result.stdout)

    def test_dry_run_does_not_execute_validation(self) -> None:
        result, phases = self._run("run_tests\necho REACHED_COMPLETE\n", flags=("--dry-run",))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(phases, [])

    def test_no_backup_reports_package_version_changes(self) -> None:
        result, phases = self._run(
            "update_python_packages\ngenerate_summary\n",
            updated_lock=_LOCK.replace('"1.0.0"', '"2.0.0"'),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(phases, ["upgrade-lock", "setup"])
        self.assertIn("demo: 1.0.0 → 2.0.0", result.stdout)
        self.assertNotIn("Everything is already up to date", result.stdout)

    def test_no_backup_reports_lock_metadata_changes(self) -> None:
        result, _ = self._run(
            "update_python_packages\ngenerate_summary\n",
            updated_lock=_LOCK.replace("version = 1\n", "version = 1\nrevision = 2\n", 1),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("uv.lock", result.stdout)
        self.assertNotIn("Everything is already up to date", result.stdout)

    def test_unchanged_lock_is_a_genuine_noop(self) -> None:
        result, _ = self._run("update_python_packages\ngenerate_summary\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Everything is already up to date", result.stdout)


if __name__ == "__main__":
    unittest.main()
