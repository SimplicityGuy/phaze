"""A stand-in ``analyze_file`` that holds the GIL the way essentia does, while an export is in flight.

Loaded by ``phaze.analysis_child`` through ``PHAZE_ANALYSIS_CHILD_TARGET`` (the module's documented
test seam), so the REAL child process exports through the REAL telemetry bootstrap and exits through
the REAL ``shutdown_telemetry`` path. See ``test_child_export_survives_gil_holds.py`` for why.

The hold is a libc ``sleep`` called through :class:`ctypes.PyDLL`, which -- unlike ``ctypes.CDLL`` --
does NOT release the GIL around the foreign call. That is exactly the shape of an essentia C++ call:
the interpreter cannot switch threads until it returns, so the SDK's export thread is frozen for the
whole hold. Measured on this repo's essentia wheel: a 15 s ``RhythmExtractor2013`` call froze a 5 ms
ticker thread for 14.9 s.
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import time
from typing import Any

from opentelemetry import metrics


#: Directory the collector stub and this target coordinate through (two marker files).
SYNC_DIR_ENV = "PHAZE_STUB_GIL_SYNC_DIR"
#: Whole seconds the GIL is held once the collector says the large export is in flight.
HOLD_SEC_ENV = "PHAZE_STUB_GIL_HOLD_SEC"
#: Written by the collector once the large export's headers have arrived and its body has not been read.
EXPORT_STARTED = "export_started"
#: Written by this target immediately before it takes the GIL.
GIL_HELD = "gil_held"

#: Enough series, each carrying a long attribute, that one cumulative metrics export is several MiB --
#: far past what the loopback socket buffers hold, so the SDK's ``sendall`` is still mid-body when the
#: collector pauses reading. Production's analysis block is ~650 KB against a LAN collector.
_SERIES = 1500
_PAD = "x" * 4096
_WAIT_SEC = 30.0


def hold_gil_during_export(file_path: str, models_dir: str, *, progress_cb: Any = None, heartbeat_cb: Any = None, **_kwargs: Any) -> dict[str, Any]:
    """Record a large metric block, wait until its export is in flight, then hold the GIL."""
    sync = Path(os.environ[SYNC_DIR_ENV])
    hold_sec = int(os.environ[HOLD_SEC_ENV])
    counter = metrics.get_meter("phaze.tests.gil_hold").create_counter("phaze_test_gil_hold_series")
    for index in range(_SERIES):
        counter.add(1, {"series": index, "pad": _PAD})

    deadline = time.monotonic() + _WAIT_SEC
    while not (sync / EXPORT_STARTED).exists():
        if time.monotonic() > deadline:
            msg = "the collector never saw the large metrics export start"
            raise RuntimeError(msg)
        time.sleep(0.01)  # releases the GIL, so the export thread can encode and start sending

    (sync / GIL_HELD).touch()
    ctypes.PyDLL(None).sleep(hold_sec)  # GIL HELD for the whole call, like an essentia algorithm
    return {"file_path": file_path, "models_dir": models_dir, "held_sec": hold_sec}
