"""phaze-joow0: the analysis child gets ITS role's export defaults, not the ones its parent applied.

**What went wrong.** phaze-epatb gave the analysis role a 300 s ``OTEL_EXPORTER_OTLP_TIMEOUT`` and applied it
with "set only if unset", so an operator's value wins. But the agent worker's own
``configure_telemetry("agent")`` had already written the base 5 s INTO ``os.environ``, and the analysis
child is spawned from a copy of ``os.environ`` (``telemetry.child_environment()``). The child saw the knob
already set, took phaze's own parent default for an operator setting, and kept 5 s. Production on
2026.12.1 kept logging ``Failed to export ... due to timeout, max retries or shutdown`` from the child with
no ``Transient error`` retry before it -- the signature of the first attempt's 5 s deadline already spent.

phaze-epatb's own test spawned the child from a pytest process that had never applied defaults, so it could
not exhibit this (CLAUDE.md, verification fidelity rule 3). **So this one spawns the real child from a real
parent that has run ``configure_telemetry("agent")``**, through the real ``run_analysis_subprocess``, and
reads the deadline the child's exporters were actually constructed with (see
``export_deadline_probe_target``).

The other half is unchanged and pinned beside it: a value the OPERATOR set before phaze started still wins,
in the parent and in the child.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from phaze.telemetry import _env, context as telemetry_context
from tests._child_process_budget import CHILD_PROCESS_HANG_GUARD_SEC


_REPO_ROOT = Path(__file__).resolve().parents[3]
#: Connection refused at once on loopback: the exporters are constructed and configured, and nothing ever
#: waits on a collector. Exit stays bounded by ``shutdown_telemetry`` whatever the deadline is.
_REFUSING_ENDPOINT = "http://127.0.0.1:1"


def _run_parent(tmp_path: Path, extra_env: dict[str, str]) -> dict[str, Any]:
    """Run the real parent (agent startup's telemetry step + the real spawner); return its JSON report."""
    env = {name: value for name, value in os.environ.items() if not name.startswith(("OTEL_", "PHAZE_TELEMETRY_", "TRACEPARENT"))}
    env["OTEL_EXPORTER_OTLP_ENDPOINT"] = _REFUSING_ENDPOINT
    env["PHAZE_ANALYSIS_CHILD_TARGET"] = "tests.shared.telemetry.export_deadline_probe_target:report_export_settings"
    env.update(extra_env)
    completed = subprocess.run(  # noqa: S603  # our own interpreter running our own module
        [sys.executable, "-m", "tests.shared.telemetry.agent_parent_driver", str(tmp_path / "track.mp3"), str(tmp_path)],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=CHILD_PROCESS_HANG_GUARD_SEC,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    report: dict[str, Any] = json.loads(completed.stdout.strip().splitlines()[-1])
    assert report["parent_configured"] is True, "telemetry was not on in the parent, so nothing was tested"
    assert report["child"]["telemetry_on"] is True, "telemetry was not on in the child, so nothing was tested"
    assert report["child"]["pid"] != report["parent"]["pid"], "the probe ran in the parent, not in a child"
    return report


def _base_knobs(settings: dict[str, Any]) -> dict[str, float]:
    return {
        "OTEL_BSP_MAX_QUEUE_SIZE": settings["bsp_max_queue_size"],
        "OTEL_BSP_SCHEDULE_DELAY": settings["bsp_schedule_delay_millis"],
        "OTEL_BSP_EXPORT_TIMEOUT": settings["bsp_export_timeout_millis"],
        "OTEL_BSP_MAX_EXPORT_BATCH_SIZE": settings["bsp_max_export_batch_size"],
        "OTEL_METRIC_EXPORT_INTERVAL": settings["metric_export_interval_millis"],
        "OTEL_METRIC_EXPORT_TIMEOUT": settings["metric_export_timeout_millis"],
    }


def test_the_child_of_an_agent_worker_exports_under_its_own_300_s_deadline(tmp_path: Path) -> None:
    """THE phaze-joow0 test. Red before the fix: the child reported 5.0 -- its parent's default."""
    report = _run_parent(tmp_path, {})
    child, parent = report["child"], report["parent"]

    assert child["span_export_deadline_sec"] == 300.0, f"the analysis child exports spans under {child['span_export_deadline_sec']} s"
    assert child["metric_export_deadline_sec"] == 300.0, f"the analysis child exports metrics under {child['metric_export_deadline_sec']} s"
    # The parent's own effective values are unchanged: the agent role keeps the base 5 s.
    assert parent["span_export_deadline_sec"] == 5.0
    assert parent["metric_export_deadline_sec"] == 5.0
    # Every other knob: the child resolves phaze's base defaults itself, exactly the values it used to inherit.
    expected = {name: float(value) for name, value in _env._DEFAULTS.items() if name != "OTEL_EXPORTER_OTLP_TIMEOUT"}
    assert {name: float(value) for name, value in _base_knobs(child).items()} == expected
    assert {name: float(value) for name, value in _base_knobs(parent).items()} == expected


def test_an_operator_value_still_wins_in_the_parent_and_the_child(tmp_path: Path) -> None:
    """Set in the real environment before phaze starts, an operator's value is kept by BOTH processes --
    for the knob the analysis role overrides and for a base knob alike."""
    report = _run_parent(tmp_path, {"OTEL_EXPORTER_OTLP_TIMEOUT": "42", "OTEL_BSP_EXPORT_TIMEOUT": "7000"})
    for who in ("parent", "child"):
        assert report[who]["span_export_deadline_sec"] == 42.0, who
        assert report[who]["metric_export_deadline_sec"] == 42.0, who
        assert report[who]["bsp_export_timeout_millis"] == 7000.0, who


def test_an_operator_value_equal_to_phaze_s_own_default_is_still_the_operator_s(tmp_path: Path) -> None:
    """An operator who pinned the knob to exactly the base value (5) is an operator setting: the child keeps
    5 rather than taking the analysis role's 300. Only what phaze ITSELF wrote is withheld from the child."""
    report = _run_parent(tmp_path, {"OTEL_EXPORTER_OTLP_TIMEOUT": "5"})
    assert report["child"]["span_export_deadline_sec"] == 5.0
    assert report["parent"]["span_export_deadline_sec"] == 5.0


# The bookkeeping behind it, at the function level.


@pytest.fixture
def clean_export_knobs(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _env._DEFAULTS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_env, "_applied_to_process", {})


@pytest.mark.usefixtures("clean_export_knobs")
def test_child_environment_withholds_only_what_phaze_applied_to_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_BSP_EXPORT_TIMEOUT", "7000")  # the operator's
    _env.apply_export_defaults(role="agent")
    assert os.environ["OTEL_EXPORTER_OTLP_TIMEOUT"] == "5", "the parent's own process still runs on its defaults"

    child_env = telemetry_context.child_environment()

    assert "OTEL_EXPORTER_OTLP_TIMEOUT" not in child_env
    assert child_env["OTEL_BSP_EXPORT_TIMEOUT"] == "7000"
    _env.apply_export_defaults(child_env, role="analysis")
    assert child_env["OTEL_EXPORTER_OTLP_TIMEOUT"] == "300"
    assert child_env["OTEL_BSP_EXPORT_TIMEOUT"] == "7000"


@pytest.mark.usefixtures("clean_export_knobs")
def test_a_knob_changed_after_phaze_applied_it_is_no_longer_phaze_s() -> None:
    """Withholding is by VALUE, not by name: if something in this process later set the knob to a different
    value, that value is not phaze's default any more and the child gets it."""
    _env.apply_export_defaults(role="agent")
    os.environ["OTEL_EXPORTER_OTLP_TIMEOUT"] = "17"
    assert telemetry_context.child_environment()["OTEL_EXPORTER_OTLP_TIMEOUT"] == "17"


@pytest.mark.usefixtures("clean_export_knobs")
def test_applying_defaults_to_a_caller_s_mapping_records_nothing() -> None:
    """Only a write into THIS process's environment is recorded; a dict the caller owns is the caller's."""
    _env.apply_export_defaults({}, role="agent")
    assert _env._applied_to_process == {}
