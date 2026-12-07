"""phaze-epatb: the analysis child's exports must survive essentia holding the GIL.

**What production showed.** The per-file analysis child logged ~93 ``Failed to export metrics
batch due to timeout, max retries or shutdown.`` and ~11 of the spans equivalent per day, against
a collector that was UP, spread across the whole day and peaking with analysis load. The parent
workers, exporting to the same collector, logged nothing of the kind.

**Why, measured rather than assumed.** essentia's C++ algorithms hold the GIL for the whole call
(a 15 s ``RhythmExtractor2013`` froze a 5 ms ticker thread for 14.9 s), and a real
``analyze_file`` over a 20-minute file spent 260 of its 292 s inside GIL holds longer than 1 s,
the longest 24.6 s. The SDK's export thread therefore runs in slivers. Its per-export deadline is
WALL time (``OTEL_EXPORTER_OTLP_TIMEOUT``), and CPython's ``sendall`` enforces one overall
deadline across its partial sends, re-checked each time the thread gets the GIL back -- so a body
still being sent when essentia takes the GIL runs its deadline out while frozen. The error is
retryable, the remaining deadline is shorter than the SDK's first backoff, and the SDK logs exactly
the production line, with no ``Transient error`` before it. The parent never runs essentia, which
is why it never sees this.

**So the test reproduces THAT, in the real child.** A real ``python -m phaze.analysis_child``
exports through phaze's real bootstrap to a local collector. The collector reads the headers of a
multi-MiB metrics export and pauses before reading its body, so the child's ``sendall`` is
provably mid-body; the stand-in target (``gil_hold_target``) then holds the GIL the way essentia
does -- a libc ``sleep`` through ``ctypes.PyDLL``, which does not release it -- for longer than the
old 5 s deadline. Before phaze-epatb this exact export was lost with the production log line;
after it, it is delivered. The child then exits through the real ``shutdown_telemetry`` path, and
the test also requires the exit flush to have delivered the child's own ``analysis.child`` span.

A collector that is DOWN is a different question, answered by ``test_telemetry_never_breaks_analysis``
(the analysis is never stalled) and ``test_shutdown_after_a_real_analysis_is_bounded_against_a_stalling_collector``
(exit stays bounded); neither is weakened here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
import pytest

from tests._child_process_budget import CHILD_PROCESS_HANG_GUARD_SEC
from tests.shared.telemetry import gil_hold_target


if TYPE_CHECKING:
    from collections.abc import Iterator


_REPO_ROOT = Path(__file__).resolve().parents[3]
#: Longer than the 5 s per-export deadline phaze used to install for every role, so the old default
#: provably expires mid-hold. Production's longest measured hold is 24.6 s; this is a discriminating
#: floor, not a model of the worst case.
_HOLD_SEC = 8
#: A metrics export at least this large is the one the collector pauses. Small exports (the reader's
#: first, empty tick) are answered at once, so the test cannot pass on an export that was never at risk.
_LARGE_EXPORT_BYTES = 4 * 1024 * 1024
#: The collector resumes reading this long after the target says it has taken the GIL, so the
#: export thread is woken INTO the hold rather than racing it.
_RESUME_AFTER_SEC = 0.5
_FAILED_EXPORT = "Failed to export"


@dataclass
class _Received:
    path: str
    declared: int
    read: int
    paused: bool
    body: bytes = field(repr=False)


class _Collector(http.server.ThreadingHTTPServer):
    sync_dir: Path
    received: list[_Received]
    paused_once: bool
    lock: threading.Lock


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _Collector

    def do_POST(self) -> None:  # BaseHTTPRequestHandler's spelling
        declared = int(self.headers.get("Content-Length", "0"))
        with self.server.lock:
            pause = self.path.endswith("/v1/metrics") and declared >= _LARGE_EXPORT_BYTES and not self.server.paused_once
            self.server.paused_once = self.server.paused_once or pause
        if pause:
            (self.server.sync_dir / gil_hold_target.EXPORT_STARTED).touch()
            deadline = time.monotonic() + 30
            while not (self.server.sync_dir / gil_hold_target.GIL_HELD).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(_RESUME_AFTER_SEC)
        body = bytearray()
        try:
            while len(body) < declared:
                chunk = self.rfile.read(min(65536, declared - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
        except OSError:
            pass  # the client gave up mid-body: recorded below as a short read
        with self.server.lock:
            self.server.received.append(_Received(self.path, declared, len(body), pause, bytes(body)))
        if len(body) == declared:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        """Silence the default stderr access log."""


@pytest.fixture
def collector(tmp_path: Path) -> Iterator[_Collector]:
    server = _Collector(("127.0.0.1", 0), _Handler)
    server.sync_dir = tmp_path / "sync"
    server.sync_dir.mkdir()
    server.received = []
    server.paused_once = False
    server.lock = threading.Lock()
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _child_environment(collector: _Collector) -> dict[str, str]:
    """The child's env: phaze's OWN export defaults, never an inherited override of them."""
    env = {name: value for name, value in os.environ.items() if not name.startswith(("OTEL_", "PHAZE_TELEMETRY_", "TRACEPARENT"))}
    env.update(
        {
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{collector.server_address[1]}",
            # Collect soon after the target records its block, so the large export starts within the test.
            "OTEL_METRIC_EXPORT_INTERVAL": "200",
            "PHAZE_ANALYSIS_CHILD_TARGET": "tests.shared.telemetry.gil_hold_target:hold_gil_during_export",
            gil_hold_target.SYNC_DIR_ENV: str(collector.sync_dir),
            gil_hold_target.HOLD_SEC_ENV: str(_HOLD_SEC),
        }
    )
    return env


def _span_names(requests: list[_Received]) -> set[str]:
    names: set[str] = set()
    for request in requests:
        if request.path.endswith("/v1/traces") and request.read == request.declared:
            message = ExportTraceServiceRequest()
            message.ParseFromString(request.body)
            names.update(span.name for resource in message.resource_spans for scope in resource.scope_spans for span in scope.spans)
    return names


def test_an_export_in_flight_across_a_gil_hold_is_delivered(collector: _Collector, tmp_path: Path) -> None:
    """THE phaze-epatb test: the export essentia froze mid-body still reaches the collector."""
    completed = subprocess.run(  # noqa: S603  # our own interpreter running our own module
        [sys.executable, "-m", "phaze.analysis_child", str(tmp_path / "track.mp3"), "--models-dir", str(tmp_path)],
        cwd=_REPO_ROOT,
        env=_child_environment(collector),
        capture_output=True,
        text=True,
        timeout=CHILD_PROCESS_HANG_GUARD_SEC,
        check=False,
    )
    protocol = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    assert completed.returncode == 0, completed.stderr
    assert protocol[-1]["type"] == "result", protocol
    assert protocol[-1]["result"]["held_sec"] == _HOLD_SEC

    paused = [request for request in collector.received if request.paused]
    assert len(paused) == 1, f"the collector never paused a large metrics export: {collector.received}"
    assert (collector.sync_dir / gil_hold_target.GIL_HELD).exists(), "the GIL was never held while the export was in flight"
    # The production symptom, read from the child's own stderr -- the stream the parent frames into
    # `analysis_child_output`.
    failures = [line for line in completed.stderr.splitlines() if _FAILED_EXPORT in line]
    assert failures == [], f"the child dropped an export across a {_HOLD_SEC} s GIL hold: {failures}"
    assert paused[0].read == paused[0].declared, (
        f"the export frozen by the GIL hold arrived truncated ({paused[0].read} of {paused[0].declared} bytes): the child gave up on it"
    )
    # The exit flush delivered the child's own span: `analysis.child` ends only as `main` returns,
    # so it can only have been exported by `shutdown_telemetry` on the real exit path.
    assert "analysis.child" in _span_names(collector.received)


#: RFC 5737 TEST-NET-1: reserved for documentation, not routed. A connect here HANGS.
_BLACK_HOLE = "http://192.0.2.1:4318"
#: phaze's default exit-flush budget (``PHAZE_TELEMETRY_FLUSH_TIMEOUT_MS``) is 3 s, joined at budget + 1 s.
#: The bound below is that plus interpreter start-up and generous scheduling slack. What it refutes is
#: the export deadline leaking into exit: 300 s, the analysis role's per-export deadline.
_EXIT_BOUND_SEC = 30.0


def test_the_long_export_deadline_never_holds_the_child_open_against_a_black_hole(tmp_path: Path) -> None:
    """The other side of the 300 s: a dead collector must still not hold the child's EXIT open.

    The real child, phaze's SHIPPED analysis-role defaults (nothing pinned), a black-holed endpoint, a
    target that finishes at once. Every export is now stuck in a connect that could last 300 s; exit is
    bounded by ``shutdown_telemetry``'s joined thread regardless, because both SDK worker threads are
    daemons. In-process tests cannot run this with the shipped deadline -- the abandoned thread would
    outlive the test -- which is why it is a subprocess here.
    """
    env = {name: value for name, value in os.environ.items() if not name.startswith(("OTEL_", "PHAZE_TELEMETRY_", "TRACEPARENT"))}
    env["OTEL_EXPORTER_OTLP_ENDPOINT"] = _BLACK_HOLE
    env["PHAZE_ANALYSIS_CHILD_TARGET"] = "tests.shared.telemetry.trace_probe_target:report_trace"
    started = time.monotonic()
    completed = subprocess.run(  # noqa: S603  # our own interpreter running our own module
        [sys.executable, "-m", "phaze.analysis_child", str(tmp_path / "track.mp3"), "--models-dir", str(tmp_path)],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=CHILD_PROCESS_HANG_GUARD_SEC,
        check=False,
    )
    elapsed = time.monotonic() - started
    protocol = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    assert completed.returncode == 0, completed.stderr
    assert protocol[-1]["type"] == "result"
    assert protocol[-1]["result"]["child_trace_id"] is not None, "telemetry was not on in the child, so nothing was tested"
    assert elapsed < _EXIT_BOUND_SEC, f"the child took {elapsed:.1f}s to exit against a black hole"
