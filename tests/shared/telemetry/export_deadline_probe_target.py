"""A stand-in ``analyze_file`` that reports the export settings the child's REAL exporters run with.

Loaded by ``phaze.analysis_child`` through ``PHAZE_ANALYSIS_CHILD_TARGET`` (the module's documented test
seam), so the real child process, its real ``configure_telemetry("analysis")`` and the environment the
real parent handed it are all exercised; only essentia is not.

**What it reads, and why those attributes.** The OTLP/HTTP exporter in opentelemetry-sdk 1.45.2 resolves
its per-export deadline ONCE, at construction, into ``exporter._client._timeout``, and
``_OTLPHTTPClient.export`` computes ``deadline = time.time() + self._timeout`` from exactly that field --
it is the deadline the child's exports are really given, not a re-reading of the environment string. The
batch span processor and the periodic metric reader likewise hold their resolved knobs. These are private
attributes; if an SDK upgrade moves them, this probe raises and the test fails loudly rather than reading
a default it invented.
"""

from __future__ import annotations

import os
from typing import Any

from phaze.telemetry import bootstrap


def report_export_settings(file_path: str, models_dir: str, **_kwargs: Any) -> dict[str, Any]:
    """Return the child's effective export settings, in the ``analyze_file`` result position."""
    tracer_provider = bootstrap._tracer_provider
    meter_provider = bootstrap._meter_provider
    if tracer_provider is None or meter_provider is None:
        return {"telemetry_on": False, "pid": os.getpid()}
    (span_processor,) = tracer_provider._active_span_processor._span_processors  # type: ignore[attr-defined]
    batch = span_processor._batch_processor
    (reader,) = meter_provider._metric_readers  # type: ignore[attr-defined]
    return {
        "telemetry_on": True,
        "pid": os.getpid(),
        "file_path": file_path,
        "models_dir": models_dir,
        "span_export_deadline_sec": batch._exporter._client._timeout,
        "metric_export_deadline_sec": reader._exporter._client._timeout,
        "bsp_max_queue_size": batch._max_queue_size,
        "bsp_schedule_delay_millis": batch._schedule_delay_millis,
        "bsp_export_timeout_millis": batch._export_timeout_millis,
        "bsp_max_export_batch_size": batch._max_export_batch_size,
        "metric_export_interval_millis": reader._export_interval_millis,
        "metric_export_timeout_millis": reader._export_timeout_millis,
    }
