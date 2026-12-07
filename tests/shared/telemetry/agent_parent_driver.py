"""A real parent process for the analysis child: ``configure_telemetry("agent")``, then the real spawner.

Run as ``python -m tests.shared.telemetry.agent_parent_driver <file> <models-dir>``. It does what the agent
worker's startup hook does to its own process -- ``configure_telemetry("agent")`` (``tasks/agent_worker.py``)
-- and then spawns the analysis child through the real ``run_analysis_subprocess``, the function both lanes
call. It prints one JSON line: its OWN effective export settings and the ones the child reported.

A separate process rather than the pytest process, on purpose: phaze-joow0 is about what a parent's
``configure_telemetry`` leaves in ``os.environ`` for its children. Running it in pytest would install
one-way global providers there and depend on fixture order to undo the environment; here the parent is a
fresh interpreter whose only history is the agent's startup step, which is the shape production has.
"""

from __future__ import annotations

import asyncio
import json
import sys

from phaze.services.analysis_exec import run_analysis_subprocess
from phaze.telemetry import configure_telemetry, shutdown_telemetry
from tests.shared.telemetry.export_deadline_probe_target import report_export_settings


def main(file_path: str, models_dir: str) -> int:
    configured = configure_telemetry("agent")
    try:
        parent = report_export_settings(file_path, models_dir)
        child = asyncio.run(run_analysis_subprocess(file_path, models_dir, stall_timeout=None))
    finally:
        shutdown_telemetry(200)
    sys.stdout.write(json.dumps({"parent_configured": configured, "parent": parent, "child": child}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
