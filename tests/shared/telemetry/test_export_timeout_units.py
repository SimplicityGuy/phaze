"""Pin the export-timeout UNITS against the installed SDK (ADR-0016 (transferred model verification)).

``docs/design/0016-transferred-model-verification.md`` names the failure this file exists
for: *a belief carried in from a neighbouring system presents as something you already know
rather than as something you are claiming, so verification never fires.*

The OpenTelemetry SPECIFICATION says ``OTEL_EXPORTER_OTLP_TIMEOUT`` is in **milliseconds**.
opentelemetry-python 1.44.0 reads it in **SECONDS** -- straight into ``requests``'
``timeout=``, defaulting to 10 -- while every ``OTEL_BSP_*`` and ``OTEL_METRIC_EXPORT_*``
knob beside it really is in milliseconds. A value carried over from the spec is therefore
wrong by 1000x, in the direction that hurts: phaze shipped ``"5000"`` meaning five seconds
and got a **5,000-second (83-minute)** per-batch deadline. The analysis itself still
finished -- the exporter runs on its own thread -- but process EXIT hung behind the
exporter's non-daemon worker, which for a k8s analyze Job means a pod that will not die and
a Kueue slot it will not release.

**Why a test and not a comment.** A comment records what was true when it was written. This
asserts it against whatever SDK is installed right now, so the day upstream unifies the
units -- the fix everyone wants -- phaze finds out from a red test rather than from a
1000x-too-short timeout in production.
"""

from __future__ import annotations

import os
from unittest.mock import Mock

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace.export import SpanExportResult
import pytest
from requests import Response, Session

from phaze.telemetry import _env


def test_the_otlp_timeout_is_still_read_in_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole point: phaze's default must be interpreted the way phaze means it.

    Constructs the REAL exporter -- the artifact's real consumer of this variable -- and
    observes the timeout passed to its HTTP transport. A test against the environment string alone would
    prove phaze can set a variable and nothing about what the SDK does with it.
    """
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://192.0.2.1:4318")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TIMEOUT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", raising=False)
    _env.apply_export_defaults()

    response = Response()
    response.status_code = 200
    request = Mock(return_value=response)
    session = Session()
    monkeypatch.setattr(session, "request", request)
    exporter = OTLPSpanExporter(session=session)
    try:
        assert exporter.export([]) is SpanExportResult.SUCCESS
    finally:
        exporter.shutdown()
    request.assert_called_once()
    resolved = request.call_args.kwargs["timeout"]

    assert os.environ["OTEL_EXPORTER_OTLP_TIMEOUT"] == "5"
    # The exporter's deadline budget spends a little time encoding the batch before the request.
    assert resolved == pytest.approx(5, abs=0.1), (
        f"the OTLP exporter resolved a timeout of {resolved}; phaze's default of '5' assumes SECONDS. "
        "If the installed SDK now reads this variable in MILLISECONDS (as the OTel specification says), "
        "phaze's default is 1000x too short -- change it in telemetry/_env.py in the same commit as this test."
    )
    assert resolved < 60, "a per-batch export deadline over a minute cannot bound a k8s Job's exit"


def test_the_bsp_and_metric_knobs_really_are_milliseconds() -> None:
    """The asymmetry is the trap, so both sides of it are pinned.

    These are read by the SDK (not the exporter) and are genuinely in milliseconds; their
    values would be absurd read as seconds, which is what makes a same-shaped default on
    the OTLP knob look right.
    """
    assert _env._DEFAULTS["OTEL_BSP_SCHEDULE_DELAY"] == "5000"
    assert _env._DEFAULTS["OTEL_BSP_EXPORT_TIMEOUT"] == "5000"
    assert _env._DEFAULTS["OTEL_METRIC_EXPORT_INTERVAL"] == "15000"
    assert _env._DEFAULTS["OTEL_METRIC_EXPORT_TIMEOUT"] == "5000"
    # And the OTLP one is deliberately NOT of that shape.
    assert _env._DEFAULTS["OTEL_EXPORTER_OTLP_TIMEOUT"] == "5"


@pytest.mark.parametrize(("role", "expected"), [("analysis", 300), ("api", 5), ("agent", 5), (None, 5)])
def test_only_the_analysis_child_gets_the_gil_tolerant_deadline(role: str | None, expected: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """phaze-epatb: the analysis role -- the essentia child, the only process that runs essentia -- exports
    under a 300 s deadline, because essentia holds the GIL for tens of seconds at a time and the SDK's
    deadline is wall time. Every other role keeps the base 5 s. Read back from the REAL exporter, in
    seconds, for the same reason as the test above."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://192.0.2.1:4318")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TIMEOUT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", raising=False)
    _env.apply_export_defaults(role=role)

    response = Response()
    response.status_code = 200
    request = Mock(return_value=response)
    session = Session()
    monkeypatch.setattr(session, "request", request)
    exporter = OTLPSpanExporter(session=session)
    try:
        assert exporter.export([]) is SpanExportResult.SUCCESS
    finally:
        exporter.shutdown()
    assert request.call_args.kwargs["timeout"] == pytest.approx(expected, abs=0.1)


def test_an_operator_value_beats_the_analysis_role_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 300 s is a default like every other: an operator who set the knob keeps it, on the child too."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TIMEOUT", "42")
    _env.apply_export_defaults(role="analysis")
    assert os.environ["OTEL_EXPORTER_OTLP_TIMEOUT"] == "42"
