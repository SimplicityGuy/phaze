"""phaze-l5mzm on the REAL graph: the fused classifier IS the wrapper, plus the embedding, at flat memory.

Every test here loads the real ``discogs-effnet-bs64-1.pb`` and runs real essentia, and SKIPS where the
weights are absent (CI today) -- a skip, not a pass. None of them can be satisfied by a mocked essentia:
the claim under test is that a hand-built front end feeding the low-level ``TensorflowPredict`` reproduces
``TensorflowPredictEffnetDiscogs`` exactly, and that only the real graph can answer.

The reference ("a direct graph call") is the wrapper phaze has always used for the genre model, asked for
each output in turn: ``output="PartitionedCall:0"`` for the logits and ``output="PartitionedCall:1"`` for
the embedding, pooled with ``np.mean(axis=0)`` exactly as ``_predict_single`` pools the logits.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import numpy as np
import pytest

from phaze.services import analysis as analysis_mod
from phaze.services.analysis import GENRE_MODEL, FusedEffnetDiscogs
from phaze.services.analysis_embeddings import EMBEDDING_DIM, EMBEDDING_OUTPUT, LOGITS_DIM, LOGITS_OUTPUT, embedding_of
from tests._real_models import ENV_VAR as _REAL_MODELS_ENV_VAR


_REAL_MODELS_DIR = os.environ.get(_REAL_MODELS_ENV_VAR) or None

pytestmark = pytest.mark.skipif(
    _REAL_MODELS_DIR is None,
    reason=f"REAL-GRAPH EMBEDDING TESTS NOT RUN (a skip, not a pass): {_REAL_MODELS_ENV_VAR} is unset or empty",
)

_SAMPLE_RATE = 16000

# Lengths chosen for the patch arithmetic (128-frame patches at hop 62, 64 patches per batch), all
# measured against the wrapper on 2026-11-13: 2.1 s is the one-patch case (phaze-ouz0y squeezes it to
# 1-D in some paths), 4.0 / 4.1 s sit either side of a patch boundary, 30 s is one partial batch, 63.9 /
# 64.5 s are 63 patches (one short of a full batch), 180 s is the coarse window (180 patches, three
# batches), 200.5 s a non-integral length past it.
_LENGTHS_SEC = (2.1, 4.0, 4.1, 30.0, 63.9, 64.5, 180.0, 200.5)
_SHORT_SEC = (0.5, 2.0)  # under one patch: the wrapper yields no patch at all

# float16 has an 11-bit significand: a narrowed value is within 2**-11 of itself, relatively.
_FLOAT16_RTOL = 2.0**-11


def _graph_path() -> str:
    assert _REAL_MODELS_DIR is not None
    return str(Path(_REAL_MODELS_DIR) / f"{GENRE_MODEL.filename}.pb")


def _noise(seconds: float, seed: int) -> np.ndarray:
    return (np.random.default_rng(seed).standard_normal(int(_SAMPLE_RATE * seconds)) * 0.1).astype(np.float32)


def _tone_mix(seconds: float) -> np.ndarray:
    """A deterministic, pitched, gated signal: not noise, so the graph's activations are structured."""
    t = np.arange(int(_SAMPLE_RATE * seconds)) / _SAMPLE_RATE
    return (0.3 * np.sin(2 * np.pi * 220 * t) + 0.2 * np.sin(2 * np.pi * 331 * t) * (np.sin(2 * np.pi * 2 * t) > 0)).astype(np.float32)


@pytest.fixture(scope="module")
def wrappers() -> dict[str, Any]:
    import essentia.standard as es

    return {output: es.TensorflowPredictEffnetDiscogs(graphFilename=_graph_path(), output=output) for output in (LOGITS_OUTPUT, EMBEDDING_OUTPUT)}


@pytest.fixture(scope="module")
def fused() -> FusedEffnetDiscogs:
    return FusedEffnetDiscogs(_graph_path())


def _assert_matches_the_wrapper(audio: np.ndarray, wrappers: dict[str, Any], fused: FusedEffnetDiscogs) -> None:
    reference_logits = np.atleast_2d(np.asarray(wrappers[LOGITS_OUTPUT](audio)))
    reference_embedding = np.mean(np.atleast_2d(np.asarray(wrappers[EMBEDDING_OUTPUT](audio))), axis=0)

    got = fused(audio)
    embedding = embedding_of(got)

    assert got.shape == reference_logits.shape
    assert got.shape[1] == LOGITS_DIM
    # The logits are what the genre model has always read: the fused route must not move them at all,
    # or switching the option on would change every file's genre output.
    np.testing.assert_array_equal(np.asarray(got), reference_logits)
    assert embedding is not None
    assert embedding.shape == (EMBEDDING_DIM,)
    assert embedding.dtype == np.float32
    np.testing.assert_array_equal(embedding, reference_embedding)
    # ...and what leaves the process is the float16 narrowing, within float16's own precision.
    np.testing.assert_allclose(embedding.astype(np.float16).astype(np.float32), reference_embedding, rtol=_FLOAT16_RTOL, atol=1e-7)


@pytest.mark.parametrize("seconds", _LENGTHS_SEC)
def test_fused_logits_and_embedding_equal_the_wrapper_on_noise(seconds: float, wrappers: dict[str, Any], fused: FusedEffnetDiscogs) -> None:
    _assert_matches_the_wrapper(_noise(seconds, seed=int(seconds * 10)), wrappers, fused)


def test_fused_logits_and_embedding_equal_the_wrapper_on_a_tone_mix(wrappers: dict[str, Any], fused: FusedEffnetDiscogs) -> None:
    _assert_matches_the_wrapper(_tone_mix(180.0), wrappers, fused)


@pytest.mark.parametrize("seconds", _SHORT_SEC)
def test_under_one_patch_the_fused_classifier_answers_like_the_wrapper(seconds: float, wrappers: dict[str, Any], fused: FusedEffnetDiscogs) -> None:
    """The wrapper returns a bare ``(0,)`` array and no embedding exists; the fused route says the same."""
    audio = _noise(seconds, seed=1)
    reference = np.asarray(wrappers[LOGITS_OUTPUT](audio))

    got = fused(audio)

    assert reference.shape == (0,)
    assert got.shape == reference.shape
    assert embedding_of(got) is None


def test_the_fused_classifier_is_reusable_across_buffers(wrappers: dict[str, Any], fused: FusedEffnetDiscogs) -> None:
    """One instance sweeps every window of a chunk: no state may carry from one buffer to the next."""
    for seed, seconds in ((11, 30.0), (12, 7.0), (13, 30.0)):
        _assert_matches_the_wrapper(_noise(seconds, seed), wrappers, fused)


# --- memory: repeated sweeps must not grow the live heap ----------------------------------------------

_SWEEP_WINDOWS = 6
_SWEEP_WINDOW_SEC = 150.0  # 148 patches: three batches, the last one partial
_SWEEP_WARMUP = 1
_SWEEP_MEASURED = 3
# Retaining ONE padded input batch per call ([64, 1, 128, 96] float32, 3 MiB) -- the smallest leak this
# route could have, e.g. a Pool kept alive -- is 3 batches x 6 windows x 3 sweeps = 162 MiB. The budget is
# far under that and far over the clean sweep's measured growth (below).
_SWEEP_BUDGET_BYTES = 48 * 1024 * 1024

# WHAT is measured, and why. The question is "does a fused sweep RETAIN memory", so the quantity is the
# process's LIVE HEAP after each sweep -- bytes allocated and not yet freed -- read in a FRESH interpreter:
#   * malloc's own in-use count (macOS ``malloc_zone_statistics`` over every zone; Linux glibc ``mallinfo2``
#     ``uordblks + hblkhd``, all arenas plus mmapped chunks). TensorFlow's CPU allocator, essentia's C++
#     objects (Pool storage, algorithms, a streaming network's buffers) and numpy's data all allocate here;
#   * plus pymalloc's allocated blocks (``sys._debugmallocstats``), which malloc never sees: small Python
#     objects live in mmap-backed arenas of their own.
# A HIGH-WATER MARK (``ru_maxrss``, what this test used to read) cannot answer it: one sweep's transient peak
# is ~900 MiB over a ~270 MiB live heap and lands a little higher or lower each time, so the mark ratchets up
# with no retention at all. Measured on Apple silicon under load (load average 15-36), clean sweeps: live heap
# +0.06 MiB over the 3 measured sweeps while ru_maxrss rose +12 to +185 MiB (the test failed 1 run in 3).
# The CURRENT-footprint figures the cover-art harness reads do not work here either: on clean sweeps macOS
# ``ri_phys_footprint`` swung 324-1437 MiB with no trend (falling below the pre-sweep baseline as the VM
# compressed and swapped), ``ri_resident_size`` likewise. The live heap does not page: it is the same
# number whether the pages are resident, compressed or swapped.
# WHAT IT MISSES: native code that calls ``mmap`` itself, outside malloc and pymalloc, is not seen. Measured on
# macOS: a 3 MiB anonymous mapping kept per call (54 MiB over the 3 sweeps) moved the live heap 0.1 MiB. The
# graph itself is in malloc: a classifier kept alive per sweep grows malloc by 105.6 MiB a sweep and the process
# footprint by 88.4 on macOS, and malloc by 104.5 and Rss by 102.8 on native arm64 Linux.
# Do NOT re-chase Rss growth seen under amd64 EMULATION (the x86_64 image on an Apple-silicon Docker VM): there a
# clean sweep grows Rss by ~200 MiB a sweep with the live heap flat, all of it in one mapping in the
# translator's own address range; on native arm64 Linux the same clean sweep's Rss is flat after the first.
_SWEEP_CHILD = """
import ctypes, gc, json, os, sys, tempfile
import essentia
from phaze.services import analysis
from phaze.services.analysis import FusedEffnetDiscogs
from phaze.services.analysis_embeddings import embedding_of
import numpy as np

graph, leak = sys.argv[1], sys.argv[2]
warmup, measured, windows, window_sec = int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]), float(sys.argv[6])

def malloc_in_use():
    if sys.platform == "darwin":
        class Stats(ctypes.Structure):
            _fields_ = [("blocks_in_use", ctypes.c_uint), ("size_in_use", ctypes.c_size_t),
                        ("max_size_in_use", ctypes.c_size_t), ("size_allocated", ctypes.c_size_t)]
        stats = Stats()
        ctypes.CDLL(None).malloc_zone_statistics(None, ctypes.byref(stats))
        return stats.size_in_use
    class Mallinfo2(ctypes.Structure):
        _fields_ = [(n, ctypes.c_size_t) for n in
                    ("arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost")]
    libc = ctypes.CDLL("libc.so.6")
    libc.mallinfo2.restype = Mallinfo2
    info = libc.mallinfo2()
    return info.uordblks + info.hblkhd

def pymalloc_allocated():
    with tempfile.TemporaryFile("w+") as out:
        saved = os.dup(2)
        os.dup2(out.fileno(), 2)
        try:
            sys._debugmallocstats()
        finally:
            os.dup2(saved, 2)
            os.close(saved)
        out.seek(0)
        for line in out:
            if line.startswith("# bytes in allocated blocks"):
                return int(line.split("=")[1].replace(",", ""))
    raise RuntimeError("sys._debugmallocstats printed no pymalloc block count")

retained = []
if leak == "pool":  # every Pool the fused call builds stays alive: one padded batch per call
    class LeakyEssentia:
        def __getattr__(self, name):
            return getattr(essentia, name)
        def Pool(self):
            pool = essentia.Pool()
            retained.append(pool)
            return pool
    analysis.essentia = LeakyEssentia()
elif leak == "pyobj":  # every call keeps a list of small Python objects, which live in pymalloc arenas
    real_call = FusedEffnetDiscogs.__call__
    def leaky_call(self, audio):
        retained.append([(i, float(i)) for i in range(35_000)])
        return real_call(self, audio)
    FusedEffnetDiscogs.__call__ = leaky_call
elif leak != "none" and leak != "graph":
    raise SystemExit(f"unknown leak {leak!r}")

buffers = [(np.random.default_rng(100 + i).standard_normal(int(16000 * window_sec)) * 0.1).astype(np.float32) for i in range(windows)]

def sweep():
    analysis._classifier_cache["fused-heap-probe"] = FusedEffnetDiscogs(graph)
    if leak == "graph":  # the classifier -- graph, TF session and its allocations -- is never freed
        retained.append(analysis._classifier_cache["fused-heap-probe"])
    try:
        for buf in buffers:
            assert embedding_of(analysis._classifier_cache["fused-heap-probe"](buf)) is not None
    finally:
        analysis._release_classifier("fused-heap-probe")

series = []
for _ in range(warmup + measured):
    sweep()
    gc.collect()
    series.append((malloc_in_use(), pymalloc_allocated()))
assert "fused-heap-probe" not in analysis._classifier_cache
live = [m + p for m, p in series]
print(json.dumps({"growth": live[-1] - live[warmup - 1], "series_mib": [[round(m / 2**20, 2), round(p / 2**20, 2)] for m, p in series],
                  "essentia": essentia.__file__}))
"""


def _live_heap_growth(leak: str) -> tuple[int, str]:
    """Live-heap growth in bytes over the measured sweeps, in a fresh interpreter, plus a description for a failure message."""
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _SWEEP_CHILD, _graph_path(), leak, *map(str, (_SWEEP_WARMUP, _SWEEP_MEASURED, _SWEEP_WINDOWS, _SWEEP_WINDOW_SEC))],
        check=False,
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, f"the sweep child exited {out.returncode}: {out.stderr[-3000:]}"
    result = json.loads(out.stdout.strip().splitlines()[-1])
    return int(result["growth"]), f"[malloc, pymalloc] MiB after each sweep {result['series_mib']}; essentia {result['essentia']}"


@pytest.mark.integration
def test_repeated_fused_sweeps_do_not_grow_the_live_heap() -> None:
    """N identical sweeps of a chunk must not cost N times one sweep's memory (the D-09 shape, for the new graph call).

    Each sweep is what the genre sweep does per chunk with the option on: build the classifier, run it
    over every window, keep only the pooled embedding per window, release it through the production
    ``_release_classifier`` path. Nothing changes between sweeps, so the live heap may settle on the
    first and must then hold. Measured over the 3 measured sweeps: +0.02 to +0.08 MiB on macOS (Apple silicon,
    7 runs), +0.03 MiB on Linux in the x86_64 image (emulated) and in the arm64 image (native).
    """
    grew, described = _live_heap_growth("none")
    assert grew < _SWEEP_BUDGET_BYTES, (
        f"the live heap grew {grew / 2**20:.1f} MiB across {_SWEEP_MEASURED} identical fused sweeps "
        f"(budget {_SWEEP_BUDGET_BYTES / 2**20:.0f} MiB): the fused EffNet call is retaining memory per call. {described}"
    )


# Each leak, measured by this harness over the 3 measured sweeps (growth in MiB; macOS Apple silicon /
# Linux x86_64 image, emulated / Linux arm64 image, native):
#   pool   -- every essentia Pool kept: 182.4-209.7 / 162.1 / 162.1
#   graph  -- every sweep's classifier kept: 316.9 / 231.3 / 313.5
#   pyobj  -- small Python objects kept per call (malloc alone sees 5.7 of it on macOS): 82.4-82.5 / 82.9 / 82.15
@pytest.mark.integration
@pytest.mark.parametrize("leak", ["pool", "graph", "pyobj"])
def test_the_live_heap_harness_fails_a_sweep_that_retains_memory(leak: str) -> None:
    """The positive control: the same harness, with a deliberate retention, must exceed the budget the guard holds."""
    grew, described = _live_heap_growth(leak)
    assert grew >= _SWEEP_BUDGET_BYTES, (
        f"a sweep retaining memory ({leak}) grew the live heap only {grew / 2**20:.1f} MiB, under the "
        f"{_SWEEP_BUDGET_BYTES / 2**20:.0f} MiB budget: the guard above could not have failed. {described}"
    )


# --- a fused graph that cannot be built (phaze-t04h6.4) ------------------------------------------------


def test_a_fused_graph_that_cannot_be_built_leaves_the_real_genre_output_identical(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Real essentia refuses the fused graph (a path with no graph behind it); the sweep falls back once, on the real wrapper.

    The genre predictions must equal the option-off sweep's exactly, no embedding may be produced, and the build failure
    must be logged once for the sweep rather than once per window (what happened when ``_get_classifier`` raised inside
    every window's ``_predict_single``).
    """
    assert _REAL_MODELS_DIR is not None
    buffers = [(idx, _noise(30.0, seed=40 + idx)) for idx in range(3)]

    plain_failed: set[int] = set()
    plain = analysis_mod._sweep_genre(buffers, _REAL_MODELS_DIR, plain_failed, _fail_on_any_window, None)

    real_fused = analysis_mod.FusedEffnetDiscogs
    attempts: list[str] = []

    def fused_from_a_missing_graph(graph_path: str) -> FusedEffnetDiscogs:
        attempts.append(graph_path)
        return real_fused(str(Path(graph_path).with_name("no-such-graph.pb")))

    monkeypatch.setattr(analysis_mod, "FusedEffnetDiscogs", fused_from_a_missing_graph)
    out: dict[int, str] = {}
    fused_failed: set[int] = set()
    with caplog.at_level("WARNING"):
        swept = analysis_mod._sweep_genre(buffers, _REAL_MODELS_DIR, fused_failed, _fail_on_any_window, out)

    assert len(attempts) == 1, "the fused build is tried once for the sweep"
    assert out == {}, "no embeddings are produced"
    assert fused_failed == plain_failed == set()
    assert sorted(swept) == sorted(plain) == [0, 1, 2]
    for idx in plain:
        np.testing.assert_array_equal(np.asarray(swept[idx][0]), np.asarray(plain[idx][0]))
        assert swept[idx][1] == plain[idx][1]
    errors = [r for r in caplog.records if r.levelname == "ERROR" and "embedding dropped at inference" in r.getMessage()]
    assert len(errors) == 1, [r.getMessage() for r in caplog.records]
    assert analysis_mod._classifier_cache == {}


def _fail_on_any_window(window_index: int) -> None:
    raise AssertionError(f"window {window_index} was killed; the plain genre path must keep every window")
