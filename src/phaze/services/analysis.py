"""Audio analysis service: the essentia analysis pipeline and its decision records.

This module owns the parts that touch essentia and the three invariants the analysis path is
held to -- **D-07** (exhaustive coverage, bounded by CHUNK and never by a cap), **D-08**
(liveness is progress-based, never a wall clock) and **D-09** (a chunk's streaming network is
DISCONNECTED, not merely dropped). All three, and every function that implements them, stayed
here through the phaze-bk9el.15 split; what left were declarations and pure reductions that
import no essentia and carry no invariant logic:

* :mod:`phaze.services.analysis_models` -- the selected model registry and the TF batch-size policy;
* :mod:`phaze.services.analysis_derive` -- mood / style / danceability derivation;
* :mod:`phaze.services.analysis_windows` -- window geometry, the two per-window records, and
  the aggregate reductions;
* :mod:`phaze.services.analysis_probe` -- the D-10 ``ffprobe`` duration probe;
* :mod:`phaze.services.analysis_decoder` -- the streaming decoder (phaze-1i0h6.1).

Every name any of them owns is re-exported below, so ``phaze.services.analysis`` remains the
one import site for dependents and tests -- see the note on the import block.
"""

from __future__ import annotations

import contextlib
import ctypes
from dataclasses import dataclass, field, replace
import gc
import json
import logging
import os
from pathlib import Path
import platform
import resource
import time
from typing import TYPE_CHECKING, Any

import numpy as np

# THE `analysis_*` MODULES BELOW ARE AN INTERNAL SPLIT OF THIS ONE (phaze-bk9el.15), not a
# new public surface: `phaze.services.analysis` stays the import site for every dependent and
# every test. Names those files own but this module no longer calls itself are therefore
# re-exported here anyway (marked F401-exempt), and the re-export is not cosmetic -- because the
# pipeline below resolves `_probe_duration_sec`, `derive_mood` and friends through THIS
# module's globals, `patch("phaze.services.analysis.<name>")` and
# `monkeypatch.setattr(analysis, ...)` still reach the pipeline's own call sites, which is
# what the 20+ tests patching `_probe_duration_sec` rely on. Import from here, not from the
# split files. None of the four imports essentia, and none carries D-07/D-08/D-09 logic.
from phaze.services import analysis_decoder
from phaze.services.analysis_decoder import NoAudioRuns, live_exception_reason
from phaze.services.analysis_derive import (
    _positive_class_prediction,  # re-export only; see the note above  # noqa: F401
    derive_danceability,
    derive_mood,
    derive_style,
)
from phaze.services.analysis_embeddings import (
    BATCH,
    EMBEDDING_DIM,
    EMBEDDING_OUTPUT,
    FRAME_HOP,
    FRAME_SIZE,
    INPUT_NODE,
    LOGITS_DIM,
    LOGITS_OUTPUT,
    MEL_BANDS,
    count_patches,
    embedding_of,
    embeddings_payload,
    encode_embedding,
    patch_batches,
    record_embedding_drop,
    with_embedding,
)
from phaze.services.analysis_models import (
    _DEFAULT_TF_BATCH_SIZE,  # re-export only; see the note above  # noqa: F401
    _FIXED_BATCH_SIZE,  # re-export only; see the note above  # noqa: F401
    _TF_BATCH_SIZE_ENV,  # re-export only; see the note above  # noqa: F401
    GENRE_EMBEDDING_MODEL,
    GENRE_MODEL,
    MODEL_SETS,
    ModelConfig,
    ModelSetConfig,  # re-export only; see the note above  # noqa: F401
    _resolve_tf_batch_size,
)
from phaze.services.analysis_probe import (
    AnalysisProbeError,  # re-export only; see the note above  # noqa: F401
    _duration_from_ffprobe_payload,  # re-export only; see the note above  # noqa: F401
    _probe_duration_sec,
)
from phaze.services.analysis_sizing import apply_thread_env
from phaze.services.analysis_subwindows import PATCH_GEOMETRY, combine_variants, n_slices_for, patch_matrix, pool_positive_class, with_patches
from phaze.services.analysis_windows import (
    CoarseWindow,
    FineWindow,
    _iter_windows,
    _representative_features,
    aggregate_bpm,
    aggregate_danceability,
    aggregate_dominant,
    aggregate_key,
    iter_subwindows,
)
from phaze.services.beat_grid import (
    AUDIBLE_FLOOR,
    AUDIBLE_RADIUS_SEC,
    BEAT_PREROLL_SEC,
    MIN_BEAT_CONFIDENCE,
    SEAM_TOLERANCE_SEC,
    SEAM_ZONE_SEC,
    WindowTicks,
    exact_octave_offset,
    join_seam,
    octave_offset,
    octave_reference,
    retrack_band,
    select_window_beats,
    stitch_beat_grid,
    stored_beat_grid,
    tick_tempo,
    to_stored_precision,
    within_band,
)
from phaze.services.grid_drops import record_grid_drop, tally_grid_drops
from phaze.telemetry import instruments as telemetry, tracing as otel


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence


# Suppress TF C++ logging before any essentia/TF import
os.environ["TF_CPP_MIN_LOG_LEVEL"] = "2"

# phaze-rvcn: derive TF_NUM_INTRAOP_THREADS / TF_NUM_INTEROP_THREADS / OMP_NUM_THREADS from
# the host's SCHEDULABLE PHYSICAL core count -- here, because TF reads all three when it
# builds its thread pools and a value stamped after the first session is read by nothing.
#
# Left unset, TF sizes its intra-op pool from the machine's core count and gives each worker
# thread its own allocation arena, which makes the per-process analyze peak a function of the
# HOST rather than of the workload: every figure in docs/k8s-burst.md would rise silently on
# a bigger box, reintroducing the node-scoped OOM ADR-0005 (analyze job memory limits) exists to prevent. The cap is the
# mechanism that decouples the two -- see services/analysis_sizing.py for the policy, the
# measurements behind the constants, and the env overrides (an operator-set value wins).
#
# Bound to a name rather than called bare so the derivation stays inspectable after import (and
# so this pre-import stamp reads as an assignment, like the TF_CPP_MIN_LOG_LEVEL line above).
ANALYSIS_SIZING = apply_thread_env()

# E402 is deliberate and load-bearing on BOTH lines: essentia pulls TensorFlow in at import, and
# TF reads TF_CPP_MIN_LOG_LEVEL and its thread-pool env at that point -- so these imports MUST come
# after the two stamps above. (ruff waives E402 after a bare `os.environ` mutation but not after the
# `apply_thread_env` call, which is why only these two lines carry the marker.)
import essentia  # noqa: E402
import essentia.standard as es  # noqa: E402
import essentia.streaming as ess  # noqa: E402


log = logging.getLogger(__name__)


# A streaming chunk decode is one blocking ``essentia.run`` call, so Python cannot
# report progress from the decoding thread until it returns.  A small watchdog thread
# emits truthful liveness while that call is still running.  Sixty seconds is 30x
# inside D-08's 1 800 s silence bound, leaving ample scheduling slack without making
# heartbeat traffic meaningful at archive scale.
_DECODE_HEARTBEAT_INTERVAL_SEC = 60.0


class AnalysisDecodeError(RuntimeError):
    """EVERY analysis window failed to decode -- the file's audio stream is unusable (phaze-zibn).

    Raised by :func:`analyze_file` when the natural window count was non-zero (the duration
    probe read a positive length) but the per-window ``EasyLoader`` decode failed on every fine
    AND every coarse window -- e.g. a truncated download whose valid ID3 header reports a long
    duration over no decodable frames. Without this floor the per-window failure isolation
    returned a success dict with all-``None`` aggregates and zero analyzed windows, the
    completion PUT stamped ``analysis_completed_at``, and the undecodable file was permanently
    recorded as successfully analyzed. Raising instead routes the file to the callers' existing
    terminal failure handling (``report_analysis_failed`` / ``ANALYSIS_FAILED``), consistent
    with the timeout/crash paths.

    NOTE (phaze-by30): "the duration probe succeeded" does NOT imply "the natural window count
    is non-zero" -- a duration probe can itself read 0 seconds (a container whose readable
    header nonetheless yields zero-length audio properties, or a genuinely sub-1-second file
    truncating to 0). That produces ``fine_total == coarse_total == 0``, which this class's own
    guard deliberately does NOT raise on (0/0 is exempted so a probe-level non-decode isn't
    double-reported here) -- callers that need a floor on THAT case check the coverage fields
    directly instead of relying on this exception (see ``tasks/functions.py::process_file``).
    """


# Module-level caches for lazy loading in ProcessPoolExecutor workers

# _classifier_cache holds the ONE graph currently being swept across the coarse windows.
#
# It used to hold all 34 for the process's lifetime. That was a deliberate, documented
# time optimization -- "inference-only; no per-window graph reload" -- priced against
# wall-clock and never against a memory bound. Spike phaze-esut measured the residency it
# bought: +4.090 GiB on macOS / +3.995 GiB on Linux (phaze-7i0k) with ZERO inference
# performed, ~50% of the Linux peak, while `_run_model_sets` used the graphs strictly one
# at a time. The memory bound became the binding constraint (node-scoped OOM kills), so
# phaze-15sw repriced the trade rather than fixing a bug: `_run_model_sets_over_windows`
# iterates MODEL-major, so each graph is constructed exactly once per file (the load cost
# the cache existed to avoid is unchanged), swept across every coarse window, then released
# by `_release_classifier` before the next is built.
#
# Keyed by `_classifier_key`, the model's full identity, never by its graph file alone (phaze-t04h6.4):
# GENRE_MODEL and GENRE_EMBEDDING_MODEL share one `.pb` but build different classifiers (the wrapper and
# FusedEffnetDiscogs), and a filename key would hand either sweep the other's object.
_classifier_cache: dict[str, Any] = {}
_labels_cache: dict[str, list[str]] = {}
_essentia_logging_suppressed = False

# The streaming decode's sink-key namespace and its chunk-gate margin live with the decoder
# that uses them, in `analysis_decoder`. They were duplicated here during the extraction; two
# copies of a load-bearing constant can silently diverge, so this module has none.


# Helper functions


def _suppress_essentia_logging() -> None:
    """Suppress essentia info/warning logging (safe to call multiple times)."""
    global _essentia_logging_suppressed
    if not _essentia_logging_suppressed:
        essentia.log.infoActive = False
        essentia.log.warningActive = False
        _essentia_logging_suppressed = True


def _resolve_malloc_trim() -> Callable[[int], int] | None:
    """Resolve glibc's ``malloc_trim`` once, or ``None`` where it does not exist.

    Deliberately narrow: ``malloc_trim`` is a glibc extension. macOS and musl do not have it,
    and a ``CDLL(None)`` lookup there raises ``AttributeError`` -- so this returns ``None`` and
    :func:`_malloc_trim` becomes a no-op rather than a per-call exception. Resolution is
    memoised in :data:`_MALLOC_TRIM` because the lookup is the expensive part, not the call.

    Gated on ``platform.libc_ver`` rather than ``sys.platform`` because the C library, not the
    kernel, is what owns this symbol -- musl Linux would pass a ``sys.platform`` check and then
    fail the lookup. (It also keeps the body reachable for a type checker running on macOS,
    which narrows ``sys.platform`` to a literal and would call everything below it dead.)
    """
    return analysis_decoder._resolve_malloc_trim(platform_module=platform, ctypes_module=ctypes)


_MALLOC_TRIM: Callable[[int], int] | None = _resolve_malloc_trim()


def _malloc_trim() -> None:
    """Hand the decode pass's freed transient back to the OS (phaze-rc1q rec. 4).

    ``free()`` returns a block to glibc's arena, not to the kernel, and glibc only trims
    the top of the main arena on its own. The streaming fan-out (:func:`_decode_windows`)
    frees a transient roughly twice the size of a tier's PCM the instant its ``Pool`` is
    dropped; TensorFlow's own arena allocations in the model sweep that follows do NOT
    reuse those retained pages, so without this call the sweep's 2.5 GiB stacks *on top of*
    the decode transient instead of sitting under it.

    **This is a BACKSTOP, and the measurement says so.** phaze-rc1q 6b priced it at
    ``-0.403 GiB`` for ``+0.13%`` wall -- but every variant that spike measured kept the
    ``Pool`` alive through the sweep, so most of what its trim reclaimed was ``Pool`` slack
    that :func:`_decode_windows_streaming` now never holds. Ablated one knob at a time on THIS
    implementation (phaze-5lop, vox, deployed image, 60-min file at saturated caps, 1.3999 GiB
    baseline): dropping the ``Pool`` keys is worth **-0.3495 GiB**, and this trim on top of it
    only **-0.0106 GiB**. Kept anyway because it costs nothing measurable (-0.2%, inside
    run-to-run spread) and because the same ablation shows it worth **3x more** (-0.0299 GiB)
    when a large freed transient IS retained -- which is exactly the regression it is here to
    absorb. phaze-7i0k 4 measured the same call worth 0.0% against the pre-phaze-5lop workload
    and was right: that workload freed no large transient at all.

    Never raises -- a failed trim is a missed optimisation, not an analysis failure.
    """
    analysis_decoder._malloc_trim(_MALLOC_TRIM, log)


def _get_classifier(model: ModelConfig, models_dir: str) -> Any:
    """Get or create the cached classifier instance for the given model.

    Construction now passes an explicit ``batchSize`` (phaze-0582) instead of inheriting
    essentia's default of 64 -- see :func:`_resolve_tf_batch_size` and
    :data:`_DEFAULT_TF_BATCH_SIZE` for the measurement behind the value, and
    :data:`~phaze.services.analysis_models._FIXED_BATCH_SIZE` for the one model that cannot take it.

    What changed before that (phaze-15sw) is the LIFETIME of what this caches. Under
    model-major iteration the caller sweeps one model across every window before calling
    :func:`_release_classifier`, so this still constructs each graph exactly once per file
    -- the cache hit rate on the hot path is identical -- but the cache holds one graph
    instead of 34.

    The cache key is :func:`_classifier_key`, so the plain and the fused EffNet classifier never stand in
    for each other although they load the same graph file.
    """
    key = _classifier_key(model)
    if key in _classifier_cache:
        return _classifier_cache[key]

    graph_path = str(Path(models_dir) / (model.filename + ".pb"))
    batch_size = _resolve_tf_batch_size(model)

    # phaze-m1drf.1 acceptance 2: graph CONSTRUCTION is timed separately from inference.
    # It is timed HERE rather than around the whole call because a cache hit -- which is
    # every window after the first of a sweep -- constructs nothing, and folding those
    # zero-cost returns into the histogram would report a build cost near zero for the
    # models whose graphs are most expensive to build. D-07 pays this once per model per
    # CHUNK, which is the cost the chunking trades for a duration-independent peak, and
    # this metric is how much that trade actually costs.
    with otel.timed_metric("phaze.analysis.model.graph.build.duration", **_model_labels(model)):
        classifier = _construct_classifier(model, graph_path, batch_size)

    _classifier_cache[key] = classifier
    return classifier


def _classifier_key(model: ModelConfig) -> str:
    """The cache identity of ``model``'s classifier: its graph file, plus the classifier kind built over it.

    A plain model's key is its ``filename`` unchanged. The fused EffNet classifier loads the SAME file but is a
    different object with a different call contract, so its key carries a suffix and the two never collide.
    """
    return f"{model.filename}+fused-embedding" if model.fused_embedding else model.filename


def _model_labels(model: ModelConfig) -> dict[str, str]:
    """The bounded model identity metric label set for one model.

    The ONLY dimension the analysis metrics carry beyond ``tier``. Model identity is
    bounded by the registry in ``analysis_models.py`` (12 active models by default, 34
    in rollback mode); file, window and chunk identity are span attributes and never reach a metric.
    See ``phaze/telemetry/catalogue.py`` for the budget this label set is costed in.
    """
    return {"model_name": model.name, "model_variant": model.variant, "classifier_type": model.classifier_type}


def _construct_classifier(model: ModelConfig, graph_path: str, batch_size: int) -> Any:
    """Build one ``TensorflowPredict*`` graph. Extracted from :func:`_get_classifier` so
    the construction can be timed without the cache-hit path in the same measurement."""
    if model.classifier_type == "musicnn":
        classifier = es.TensorflowPredictMusiCNN(graphFilename=graph_path, batchSize=batch_size)
    elif model.classifier_type == "vggish":
        classifier = es.TensorflowPredictVGGish(graphFilename=graph_path, batchSize=batch_size)
    elif model.classifier_type == "effnet_discogs" and model.fused_embedding:
        # phaze-l5mzm: the same graph and the same logits, plus the embedding, from one session. The batch is
        # the graph's fixed 64 (the wrapper's own, below), so ``batch_size`` has nothing to set here.
        classifier = FusedEffnetDiscogs(graph_path)
    elif model.classifier_type == "effnet_discogs":
        # batchSize stays 64 here (via analysis_models._FIXED_BATCH_SIZE) because the graph's Placeholder
        # is fixed at 64, and `lastBatchMode` stays unpassed at its default "same" --
        # zero-pad the final batch, then erase exactly the padded predictions -- which is
        # the behaviour phaze-rc1q 3d flagged as batch-coupled.
        #
        # phaze-0582 checked that interaction on the wheel rather than assuming it:
        # `lastBatchMode` is a parameter of THIS algorithm ONLY. TensorflowPredictMusiCNN
        # and TensorflowPredictVGGish -- the 33 graphs whose batch actually moves -- do not
        # expose it at all, so the padding branch is unreachable for them. And the returned
        # patch count is invariant to batchSize across 64/32/16/8/1 (musicnn 402, vggish
        # 645 on the same buffer), so nothing is padded in or dropped. The one algorithm
        # the padding DOES apply to is the one this change does not touch.
        classifier = es.TensorflowPredictEffnetDiscogs(graphFilename=graph_path, batchSize=batch_size)
    else:
        msg = f"Unknown classifier type: {model.classifier_type}"
        raise ValueError(msg)
    return classifier


def _get_labels(model_filename: str, models_dir: str) -> list[str]:
    """Get or load cached labels for the given model file."""
    if model_filename in _labels_cache:
        return _labels_cache[model_filename]

    json_path = Path(models_dir) / (model_filename + ".json")
    with json_path.open() as f:
        metadata = json.load(f)

    labels = [label.replace("---", "/") for label in metadata["classes"]]
    _labels_cache[model_filename] = labels
    return labels


def _predict_single(audio_16k: Any, model: ModelConfig, models_dir: str) -> Any:
    """Run a single model prediction and return mean activations.

    ``classifier(audio_16k)`` is documented (and normally observed) to return a 2D
    ``[patches, classes]`` array, averaged over ``axis=0`` into the per-class mean
    activation vector callers expect. But on a short enough buffer -- the trailing
    coarse/fine window of a short file is the reproducing case (phaze-ouz0y) -- essentia
    squeezes the patch dimension away and returns a bare 1D ``[classes]`` vector instead.
    ``np.mean`` on a 1D array with ``axis=0`` has no batch axis left to reduce over, so it
    collapses the WHOLE vector to a single 0-d ``numpy.float64`` scalar. That scalar then
    reaches ``zip(labels, predictions)`` in ``_run_model_sets_over_windows``, and ``zip``
    raises exactly the production crash: ``TypeError: 'numpy.float64' object is not
    iterable``.

    ``np.atleast_2d`` normalizes the single-patch case by prepending a length-1 batch axis
    (``[classes]`` -> ``[1, classes]``) before the mean, so the reduction always has a real
    axis to collapse and always returns the ``[classes]`` vector callers need -- a no-op for
    the normal ``[patches, classes]`` shape, since ``atleast_2d`` never touches an
    already-2D array.
    """
    classifier = _get_classifier(model, models_dir)
    # phaze-m1drf.1 acceptance 2 + 8: INFERENCE PROPER, separated from the construction
    # timed inside ``_get_classifier`` above. This is the histogram phaze-8ifq8 reads to
    # answer "what does a window cost, per model, by classifier_type" -- musicnn, vggish
    # and effnet_discogs do not cost the same and this is where that becomes visible.
    # The window index is deliberately NOT a label; it would be unbounded across a corpus
    # whose longest file has 241 coarse windows.
    with otel.timed_metric("phaze.analysis.model.inference.duration", **_model_labels(model)):
        activations = classifier(audio_16k)
    matrix = patch_matrix(activations)
    # The mean is computed from the SAME matrix as ever, so it is byte-identical; the matrix rides
    # along on it (phaze-x3gak) for the sub-window pooling in _run_model_sets_over_windows.
    # No patches (a buffer shorter than one patch, phaze-9aife) has no mean: the empty vector it has always
    # produced, so the variant's prediction list stays empty and derive_mood skips it.
    mean = np.mean(matrix, axis=0) if len(matrix) else np.empty(0)
    return with_patches(mean, matrix)


def _release_classifier(model_key: str) -> None:
    """Evict one graph from ``_classifier_cache`` and hand its native memory back.

    The `TensorflowPredict*` wrapper owns a C++ TF session; dropping the last Python
    reference runs its destructor, which is what actually returns the graph's arena.
    **Measured (phaze-15sw, on the Linux burst node, deployed image + model set):** the
    refcount drop alone already returns it -- popping a vggish graph moves instantaneous
    RSS 0.500 -> 0.219 GiB *before* any collection, and building then releasing all 34 in
    turn leaves RSS at 0.263 GiB against 3.751 GiB when they are held co-resident. So the
    eviction frees memory; it does not merely drop a name.

    ``gc.collect()`` is therefore insurance, not the mechanism: it costs ~0.2 s across the
    34 releases of a file and closes the case where something in a reference cycle keeps
    the wrapper alive past the pop. The one such path this module could create -- retaining
    a caught exception, whose traceback pins ``_predict_single``'s frame and with it the
    classifier -- is closed at the source in :func:`_sweep_one_model`, which reports a
    window failure inside the handler and retains only the window index.

    No-op when the model is not cached, so it is safe in a ``finally``.
    """
    if _classifier_cache.pop(model_key, None) is None:
        return
    gc.collect()


def _release_classifier_timed(model: ModelConfig) -> None:
    """:func:`_release_classifier` with the release duration recorded (acceptance 2).

    A separate function rather than a context manager inside ``_release_classifier``
    because that one is called from a ``finally`` on the failure path with only a
    filename in hand, and the metric needs the whole ``ModelConfig`` for its labels.
    Both callers reach the same eviction; only the timed one carries labels.
    """
    with otel.timed_metric("phaze.analysis.model.graph.release.duration", **_model_labels(model)):
        _release_classifier(_classifier_key(model))


class FusedEffnetDiscogs:
    """``TensorflowPredictEffnetDiscogs(output="PartitionedCall:0")`` plus the embedding, from ONE session (phaze-l5mzm).

    Called like the wrapper: ``classifier(audio_16k)`` returns the same ``[patches, 400]`` logits matrix
    the wrapper returns -- bit for bit, measured -- as an
    :class:`~phaze.services.analysis_embeddings.EffnetActivations` carrying the window's pooled 1280-d
    embedding, or a bare ``(0,)`` array (the wrapper's own answer) when the buffer holds under one patch.
    Rationale, the measurements and the memory account: :mod:`phaze.services.analysis_embeddings`.

    Only standard-mode algorithms, so there is no streaming network to disconnect (D-09). The graph is
    held by ``_predict`` and released like any wrapper: :func:`_release_classifier` drops the instance.
    """

    def __init__(self, graph_path: str) -> None:
        self._predict = es.TensorflowPredict(graphFilename=graph_path, inputs=[INPUT_NODE], outputs=[LOGITS_OUTPUT, EMBEDDING_OUTPUT])

    def __call__(self, audio_16k: Any) -> Any:
        bands = _effnet_mel_bands(audio_16k)
        n_patches = count_patches(len(bands))
        if n_patches == 0:
            return np.zeros(0, dtype=np.float32)
        logits = np.empty((n_patches, LOGITS_DIM), dtype=np.float32)
        embedding_rows = np.empty((n_patches, EMBEDDING_DIM), dtype=np.float32)
        start = 0
        for batch, real in patch_batches(bands):
            pool = essentia.Pool()
            pool.set(INPUT_NODE, batch)
            out = self._predict(pool)
            logits[start : start + real] = np.asarray(out[LOGITS_OUTPUT]).reshape(BATCH, LOGITS_DIM)[:real]
            embedding_rows[start : start + real] = np.asarray(out[EMBEDDING_OUTPUT]).reshape(BATCH, EMBEDDING_DIM)[:real]
            start += real
        # The same float32 mean _predict_single takes over the logits, so "pooled" means one thing for both.
        return with_embedding(logits, np.mean(embedding_rows, axis=0))


def _effnet_mel_bands(audio_16k: Any) -> Any:
    """The wrapper's front end: ``TensorflowInputMusiCNN`` bands over 512/256 frames, as ``[frames, 96]``."""
    cutter = es.FrameCutter(frameSize=FRAME_SIZE, hopSize=FRAME_HOP)
    mel = es.TensorflowInputMusiCNN()
    audio = np.ascontiguousarray(audio_16k, dtype=np.float32)
    rows = []
    while len(frame := cutter(audio)):
        rows.append(mel(frame))
    return np.asarray(rows, dtype=np.float32).reshape(-1, MEL_BANDS)


def _vm_hwm_from_status_lines(status_lines: Iterable[str]) -> float | None:
    """``VmHWM`` in GiB from ``/proc/self/status``'s lines, or ``None`` if the field is absent.

    Split out of :func:`_peak_rss_gib` (phaze-48ghg.3) so the kB divisor -- the one number an
    error here would misreport by 1024x -- sits next to the ``proc(5)`` citation that fixes
    it, rather than four levels inside a platform dispatch. It parses lines and reads nothing.
    """
    for line in status_lines:
        if line.startswith("VmHWM:"):
            vm_hwm_kib = int(line.split()[1])  # proc(5): always kB, never bytes
            return vm_hwm_kib / (1024 * 1024)
    return None


def _vm_hwm_gib() -> float | None:
    """The Linux kernel's own peak-RSS accounting, or ``None`` when ``/proc`` is unreadable.

    ``None`` covers both ways the source can fail to answer -- ``/proc/self/status`` cannot be
    opened or read (a sandboxed or non-Linux-proc container), or it can but carries no
    ``VmHWM:`` line -- because :func:`_peak_rss_gib` falls back to ``ru_maxrss`` in exactly
    the same way for both.
    """
    try:
        with Path("/proc/self/status").open() as status_file:
            return _vm_hwm_from_status_lines(status_file)
    except OSError:
        return None


def _peak_rss_gib() -> float | None:
    """This process's peak (high-water) RSS in GiB so far, or ``None`` if unreadable.

    phaze-7qfd -- makes the memory floor spikes `phaze-esut`/`phaze-7i0k` measured by hand a
    routine observable instead of something reconstructed from OOM forensics after the fact.

    **The unit differs by platform and was verified, not assumed** (both directly against a
    live process on each platform, and against `phaze-7i0k`'s independent cross-check, which
    found `ru_maxrss` and `/proc/self/status:VmHWM` agree to the byte on Linux):

    * **Linux** -- read `/proc/self/status:VmHWM`, which `proc(5)` documents in kB (kibibytes)
      *always*, regardless of `getrusage`'s platform-dependent unit. This is the TRUE
      high-water mark -- the kernel's own peak-RSS accounting -- not a resident-at-this-instant
      sample, so it is unaffected by exactly where in the job this function is called.
    * **Darwin** (dev/test only; never the production job pod) -- `getrusage(RUSAGE_SELF)
      .ru_maxrss` is in **bytes**. Reusing the Linux divisor here would under-report by 1024x.
    * Anywhere else, return ``None`` rather than guess a unit that was never verified.

    Dispatches on ``platform.system()`` rather than ``sys.platform`` -- the latter is
    special-cased by mypy for cross-platform-typeshed conditionals (``--python-platform``
    defaults to the host running the type checker), which would mark whichever branch
    that host isn't as permanently unreachable instead of a real runtime dispatch.
    """
    system = platform.system()
    if system == "Linux":
        kernel_peak_gib = _vm_hwm_gib()
        if kernel_peak_gib is not None:
            return kernel_peak_gib
        # /proc unreadable (e.g. a sandboxed or non-Linux-proc container): ru_maxrss is KiB
        # on Linux, unlike Darwin's bytes -- see the docstring's platform note.
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
    if system == "Darwin":
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024**3)
    return None


def _log_job_peak_rss() -> None:
    """Log this job's peak RSS once, at INFO, after analysis completes.

    **What this measures, post-`phaze-15sw`.** Model-major coarse inference means only ONE
    `TensorflowPredict*` graph is ever resident at a time (see the `_classifier_cache` module
    comment) -- there is no longer a single "all models loaded" instant to log after, the way
    there was under the old window-major loop. `VmHWM`/`ru_maxrss` is a HIGH-WATER MARK, not a
    point-in-time sample, so calling this once at the end of :func:`analyze_file` still reports
    the job's true peak regardless of which stage produced it (in practice, the coarse pass's
    first model sweep -- see `phaze-7i0k` section 2d). That peak is this job's contribution to
    the design-peak figure `docs/k8s-burst.md` sizes cluster memory from.
    """
    peak_gib = _peak_rss_gib()
    if peak_gib is None:
        return
    log.info("analyze job peak RSS (high-water mark): %.3f GiB", peak_gib)


# Observability signals -- one seam for progress + liveness (phaze-mp0op)
#
# phaze-w55w1's heartbeat feature added exactly ONE signal (liveness) and had to thread an
# optional callback param through six functions, each with its own hand-written
# ``if cb is not None:`` guard, to do it -- on top of the ``progress_cb`` signal already
# paying the same tax on a narrower path on the progress path. AnalysisSignals collapses both
# into one object with two TOTAL methods: an unset channel is a no-op call, never a ``None``
# a caller has to test, so the guards disappear from every call site instead of multiplying
# with every new signal.
#
# Carries NO I/O and no transport -- it emits an ``(int, int, int, int)`` progress count or a
# ``(str, int, int)`` stage beat exactly as the raw callbacks did. Throttling and the
# HTTP/pickle boundary stay downstream in the lane bridge (``analysis_child.py`` /
# ``services/analysis_exec.py``), so this seam stays importable by the essentia child.
#
# phaze-bp9kz WIDENED ``.progress()`` from ``(analyzed, total)`` (fine tier only) to
# ``(fine_analyzed, fine_total, coarse_analyzed, coarse_total)``. The prior fine-only shape
# (WORK-04) was a deliberate scope cut, not an oversight -- documented in
# ``analysis_child.py``'s protocol docstring and in ``AnalysisProgressPayload`` -- and this
# bead's whole acceptance is to lift it: the coarse tier is 50.7-94.69% of wall clock
# (duration-dependent, phaze-bg115) and was invisible on this channel, so the in-flight bar
# and the pod log both sat at a false 100% for the remainder of every run (phaze-zaf2l §3b).
@dataclass(frozen=True)
class AnalysisSignals:
    """Progress + liveness callbacks for one ``analyze_file`` run, collapsed into one seam."""

    progress_cb: Callable[[int, int, int, int], None] | None = None
    heartbeat_cb: Callable[[str, int, int], None] | None = None

    def progress(self, fine_analyzed: int, fine_total: int, coarse_analyzed: int, coarse_total: int) -> None:
        """Fire the UI progress channel with BOTH tiers' window counts. A no-op when unset.

        Both totals are the natural (pre-skip) window counts, known and constant for the
        WHOLE run before either tier starts (phaze-bp9kz) -- identical to the completion
        PUT's ``fine_windows_total``/``coarse_windows_total`` from the first call, which is
        what lets a consumer combine them into a whole-job percentage without guessing at a
        duration-dependent wall-clock weighting (see ``job_runner._make_progress_cb``).
        """
        if self.progress_cb is not None:
            self.progress_cb(fine_analyzed, fine_total, coarse_analyzed, coarse_total)

    def beat(self, stage: str, done: int, total: int) -> None:
        """Fire the liveness channel. A no-op when unset."""
        if self.heartbeat_cb is not None:
            self.heartbeat_cb(stage, done, total)


NO_SIGNALS = AnalysisSignals()


def _noop() -> None:
    """Total default for ``_decode_windows``'s ``on_beat`` / ``_run_model_sets_over_windows``'s ``on_model_done``."""


# Main analysis function (synchronous, for ProcessPoolExecutor)

# Sample rates for the two analysis passes (fixed by the windowed-analysis decision).
_FINE_SAMPLE_RATE = 44100
_COARSE_SAMPLE_RATE = 16000

# AgentSettings defaults (config.py). analyze_file accepts overrides so the
# agent worker can pass settings.analysis_* values; defaults mirror the config.
_DEFAULT_FINE_WINDOW_SEC = 30
_DEFAULT_COARSE_WINDOW_SEC = 180
_DEFAULT_FINE_MIN_SEC = 15

# D-07: analysis is exhaustive and chunk-bounded, never capped (phaze-w55w1).
# Every natural fine and coarse window is analyzed. Chunking bounds live PCM independently of
# file duration while preserving model-major inference: only one TensorflowPredict graph is
# resident within a chunk. The chunk sizes retain the measured 60-window fine and 30-window
# coarse residency envelope. See ``docs/design/0007-windowed-analysis.md``.
_FINE_CHUNK_WINDOWS = 60
_COARSE_CHUNK_WINDOWS = 30


# D-09: every streaming-network edge is explicitly disconnected before its Python proxy is
# dropped (phaze-u1n7j). Merely clearing references retains ~5 MiB per branch and makes process
# RSS grow with file duration; teardown runs in ``finally`` and tolerates partial construction.
# The measured cross-platform evidence and exact before/after values are preserved in
# ``docs/design/0007-windowed-analysis.md`` and
# ``docs/spikes/phaze-u1n7j-host-compute-fix-verification.md``.
def _disconnect_network(algos: Sequence[Any]) -> None:
    """Sever every connection held by ``algos`` so essentia releases the C++ side (D-09).

    Dropping a streaming algorithm's Python proxy does NOT free its connection buffers or the
    ``PoolStorage`` a Pool sink creates; only an explicit disconnect does. Without this, each
    chunk decode leaks ~5 MB per window branch and whole-process peak RSS grows linearly with
    the file's duration until the pod is OOMKilled (phaze-b2qs9 measured it; phaze-u1n7j found
    it here).

    Tolerant by construction: it accepts a partially built network (``None`` entries, algorithms
    with no ``connections`` map, edges already severed) because its most important caller is the
    failure path. It never raises.
    """
    analysis_decoder._disconnect_network(algos, log)


def _release_decode_network() -> None:
    """Complete a chunk decode's teardown: collect the network's proxies, then trim (D-09).

    The second half of the phaze-u1n7j fix, and it must run OUTSIDE
    :func:`_decode_windows_streaming` -- that function's own ``finally`` still has ``source``
    bound to the gate's connector, so the network is reachable there and a collect would do
    nothing. By the time this runs the frame is gone and the only thing keeping each streaming
    algorithm alive is the reference cycle it was born with (``self.connections`` is keyed by a
    connector holding ``self``), which is exactly what the cyclic collector is for.

    The ``malloc_trim`` that follows is unchanged and still the phaze-rc1q backstop; it is
    ordered after the collect deliberately, so it trims pages the collect has just freed rather
    than pages it is about to.
    """
    analysis_decoder._release_decode_network(collect=gc.collect, trim=_malloc_trim)


def _record_chunk_peak_rss(tier: str) -> None:
    """Record whole-process peak RSS at a chunk boundary (phaze-m1drf.1 acceptance 2).

    A HISTOGRAM, not a gauge, and the reason is the deployment rather than the datum: an
    analyze Job is a k8s pod that runs for hours and exits, so a gauge's last value is
    simply never scraped. A histogram's buckets are counters and survive the final push.

    ``_peak_rss_gib`` is a HIGH-WATER MARK, not an instantaneous sample, so this reports
    the peak of the run SO FAR at each chunk boundary rather than that chunk's own peak.
    That is exactly the series D-07 and D-09 need: a flat line across chunks is the
    invariant holding, and a line with slope is the duration-linear growth phaze-b2qs9
    measured at +0.31 GiB per fine chunk before the D-09 fix. Nothing here is a sizing
    input -- growth is a bug, not a reason to raise a limit.

    Returns silently on a platform whose unit was never verified (``_peak_rss_gib``
    returns ``None`` rather than guess), because a wrong-by-1024x memory series is worse
    than no memory series.
    """
    peak_gib = _peak_rss_gib()
    if peak_gib is None:
        return
    telemetry.record("phaze.analysis.chunk.peak_rss", peak_gib * (1024**3), tier=tier)


def _chunked(windows: list[tuple[int, float, float]], size: int) -> list[list[tuple[int, float, float]]]:
    """Split a tier's window list into consecutive chunks of at most ``size`` entries.

    Window order and original indices are preserved (chunk boundaries are the ONLY thing
    introduced), so a chunked run analyzes the identical window set an unchunked one would.
    An empty input yields no chunks, so a zero-window tier does no decode work at all.
    """
    return analysis_decoder._chunked(windows, size)


def _decode_windows_streaming(
    file_path: str,
    sample_rate: int,
    windows: Sequence[tuple[int, float, float]],
    *,
    stop_at_sec: float | None = None,
) -> dict[int, Any]:
    """Decode EVERY window of one chunk in a SINGLE streaming pass (phaze-5lop).

    Returns ``{window_index: float32 buffer}``, omitting any window the pass produced no
    audio for. Raises if the network itself cannot be built or run -- :func:`_decode_windows`
    owns that fallback.

    **Why this exists.** ``es.EasyLoader`` does not seek: standard ``EasyLoader`` wraps the
    *streaming* ``EasyLoader`` composite, so ``Trimmer``'s "tell my parent to stop" optimisation
    (``trimmer.cpp``, a line upstream itself marks ``FIXME``) cannot cross the ``MonoLoader``
    composite boundary and the file is decoded and resampled from byte 0 for **every** window.
    Per-file decode was therefore ``O(n_windows x total_duration)`` -- 6.15 hours of
    single-threaded libsamplerate for a 12-hour file at production caps (phaze-esut 8,
    remeasured phaze-rc1q 4a). This function decodes once per tier and fans the ONE resampled
    stream out to a ``Trimmer`` per window, which is 3.5x / 10.9x / ~15x / ~18x faster on
    decode at 10 / 60 / 180 / 720 minutes for byte-identical buffers (phaze-rc1q 4, 5).

    **Three upstream traps this shape closes** -- all read out of ``MTG/essentia@master``,
    none of them stylistic:

    1. ``MonoLoader`` per TIER, not one shared loader fanned to both. ``monoloader.cpp`` builds
       ``AudioLoader -> MonoMixer -> Resample`` unconditionally with no ratio-1.0 short circuit,
       so hanging a second ``Resample(44100->16000)`` off a 44.1 kHz loader would run the coarse
       tier through TWO libsamplerate passes and produce a different signal than
       ``EasyLoader(sampleRate=16000)`` does. One loader per tier is bit-for-bit each
       ``EasyLoader``'s own internal chain -- which is also why this takes no ``inputSampleRate``:
       ``MonoLoader`` reads the native rate off ``AudioLoader`` at configure time, exactly as
       ``EasyLoader`` does. (phaze-rc1q 3a)
    1. ``Scale(factor=1.0)`` is interposed per branch and is LOAD-BEARING, not decorative.
       A streaming ``Trimmer`` calls ``_input.source()->parent()->shouldStop(true)`` when it
       reaches ``endTime``; hung straight off the shared loader, the earliest-ending window
       would shut the shared decode down and truncate every other window. The interposer gives
       each ``Trimmer`` a private parent to stop. It is ``EasyLoader``'s own composition
       (``db2amp(-6+6) == 1.0``, same default clipping), so it is free of semantic risk and
       costs 13% of the fine tier / 0.6% of a full ``analyze_file``. (phaze-rc1q 3b, 7c)
    1. The buffer is extracted and its ``Pool`` key **removed immediately**, so the ``Pool``'s
       copy dies with the loop iteration instead of staying live through the model sweep.
       ``pool[key]`` copies (verified: two reads do not alias, and an extracted array survives
       ``pool.remove``), so leaving the keys in place holds every window's PCM TWICE. **Measured
       by ablating this one line on the deployed image, 60-min file at saturated caps: peak
       1.7383 -> 2.0878 GiB, +0.3495, for 1.1% less wall.** It is the single largest term in the
       change's memory cost -- larger than the ``malloc_trim`` below by 33x -- and without it a
       decode this fast would have cost `phaze-3j67` a pod sizing tier. (phaze-rc1q rec. 3)

    Not applicable here, recorded so it is not rediscovered: the standard/streaming
    normalization divergence upstream documents is ``TensorflowPredictFSDSINet``-only, and
    phaze runs none of it -- musicnn / vggish / effnet normalize in NEITHER mode. The one
    mode-coupled behaviour that does touch phaze's set is ``EffnetDiscogs`` batch padding, and
    it cannot bind because the models stay in standard mode; only the DECODE moves.
    (phaze-rc1q 3c, 3d)

    **``stop_at_sec`` -- the chunk gate (phaze-w55w1).** Exhaustive analysis processes a tier in
    bounded chunks (D-07), and each chunk needs its own decode because ``MonoLoader`` cannot
    seek. Left ungated that would decode the WHOLE file once per chunk. The gate turns trap 2
    above from a hazard into the mechanism: a ``Trimmer`` hung STRAIGHT off the loader (no
    ``Scale`` interposer) is exactly what stops the shared decode, so one interposed at the head
    of the fan-out with ``endTime`` just past the chunk's last window ends the decode there.
    ``duration x (K + 1) / 2`` is the AUDIO VOLUME a gated run decodes across ``K`` chunks,
    against ``K x duration`` ungated -- it is not a wall-clock model. phaze-b2qs9 §4 measured the
    gate directly: it IS taken on the deployed essentia (zero fallbacks, full window sets, every
    non-final chunk of every tier of every file) and it IS worth something -- **18.5-36.0%** of a
    non-final chunk's decode in a controlled A/B (§4c, §4e) -- but per-chunk decode time is NOT
    proportional to the chunk boundary. Across every full run it instead FALLS monotonically with
    chunk index, and the ungated final chunk -- which decodes the whole file -- is consistently
    the CHEAPEST chunk of all (§4b, §4d); a fine chunk admitting 11x the audio of chunk 0 cost
    only 1.16x the wall clock. Treat the formula as the volume it is, not the saving it was
    written to claim. It is still an OPTIMISATION only: ``startTime`` stays 0 so every window
    keeps absolute file time, the margin (``analysis_decoder._CHUNK_GATE_MARGIN_SEC``) guarantees the last
    window of the chunk is complete, and the final chunk is passed ``stop_at_sec=None`` because
    it runs to EOF anyway. If the gated network cannot be built or run, :func:`_decode_windows`
    retries UNGATED before falling back to the per-window loader, so a gate that misbehaves on
    some future essentia costs wall clock and never correctness.
    """
    runtime = analysis_decoder.StreamingRuntime(
        pool=essentia.Pool,
        mono_loader=ess.MonoLoader,
        scale=ess.Scale,
        trimmer=ess.Trimmer,
        run=essentia.run,
        disconnect_network=_disconnect_network,
    )
    return analysis_decoder._decode_windows_streaming(
        analysis_decoder.DecodeTarget(file_path, sample_rate, windows),
        runtime=runtime,
        stop_at_sec=stop_at_sec,
    )


def _decode_windows(
    file_path: str,
    sample_rate: int,
    windows: Sequence[tuple[int, float, float]],
    on_skip: Callable[[int, float, float, bool], None],
    *,
    stop_at_sec: float | None = None,
    on_beat: Callable[[], None] = _noop,
) -> dict[int, Any]:
    """Decode one chunk's windows, streaming fan-out first, per-window ``EasyLoader`` as fallback.

    Returns ``{window_index: buffer}`` for the windows that decoded. ``on_skip(idx, start, end,
    exc_info)`` fires once per window that did not, with ``exc_info`` False when there is no
    live exception to render (a window the streaming pass simply produced no audio for).

    The fallback is not defensive padding: it is what preserves phaze-zibn's contract. The
    per-window loop isolates a bad window from the rest of the file, and a single shared network
    cannot -- one raise takes the whole tier. So a network-level failure drops back to the
    decode this replaced, which then fails (or skips) exactly the windows it always did, and
    ``analyze_file``'s all-windows-failed floor still sees the same evidence.

    The ``malloc_trim`` is here rather than at the call sites because THIS is where the fan-out's
    transient dies: the ``Pool`` doubling slack is freed the moment the loop above finishes, and
    glibc keeps those pages unless asked. (phaze-rc1q rec. 4 -- measured -0.403 GiB for +0.13% wall.)

    ``stop_at_sec`` is the chunk gate (phaze-w55w1). It is a pure wall-clock optimisation, so it
    gets its OWN retry rung: a gated pass that fails is retried UNGATED before the per-window
    fallback engages. Without that rung a gate broken by some future essentia would demote every
    chunk of every file to the ``O(n_windows x duration)`` decode phaze-5lop removed -- a far
    worse outcome than simply decoding each chunk from byte 0.

    **``on_beat`` fires once per window of the FALLBACK loop, and it is not optional dressing.**
    That loop is the longest silent stretch anywhere in the pipeline: each ``EasyLoader`` call
    re-decodes the file from byte 0 (it cannot seek -- the whole reason phaze-5lop exists), so
    on a long file a single window takes minutes and a chunk takes hours, with nothing emitted
    in between. Under the stall watchdog (D-08) that silence is indistinguishable from a hang,
    so an UNBEATEN fallback would be reliably killed and the file terminally marked
    ANALYSIS_FAILED -- the degradation path destroying exactly the work it exists to salvage.
    The beat says "still decoding", which is true and is all the watchdog needs.

    The streaming rungs run under a watchdog because ``essentia.run`` is one blocking C++
    call.  The watchdog beats every 60 seconds until that call returns, decoupling D-08's
    silence threshold from file duration and source sample rate.
    """

    runtime = analysis_decoder.DecodeRuntime(
        streaming_decode=_decode_windows_streaming,
        easy_loader=es.EasyLoader,
        release_decode_network=_release_decode_network,
        logger=log,
        heartbeat_interval_sec=_DECODE_HEARTBEAT_INTERVAL_SEC,
    )
    return analysis_decoder._decode_windows(
        analysis_decoder.DecodeTarget(file_path, sample_rate, windows),
        analysis_decoder.DecodeSignals(on_skip, on_beat, watchdog_enabled=on_beat is not _noop),
        runtime=runtime,
        stop_at_sec=stop_at_sec,
    )


def _sweep_one_model(
    model: ModelConfig,
    buffers: list[tuple[int, Any]],
    models_dir: str,
    failed: set[int],
    on_failure: Callable[[int], None],
) -> dict[int, tuple[Any, list[str]]]:
    """Construct ONE model's graph, run it across every still-live buffer, release it.

    The model-major primitive (phaze-15sw). ``buffers`` is ``(window_index, audio_16k)``
    in window order; ``failed`` is the shared per-window kill list, read to skip windows an
    earlier model already failed on and added to when this model fails on one.
    Returns ``{window_index: (mean_activations, labels)}`` for the windows that succeeded.

    This function is now exactly the residency contract -- build implicitly on first use,
    sweep, release -- with the sweep itself in :func:`_infer_live_windows` and one window's
    inference in :func:`_infer_one_window` (phaze-48ghg.3, nesting only; the call order,
    the kill-list writes and the log lines are unchanged).

    The ``finally`` is the load-bearing line here: it is what bounds residency to one graph
    even when the consumer raises partway through a sweep -- including the bare ``raise``
    :func:`_run_model_sets` reports with, which travels out through it from two frames down.
    """
    labels = _model_labels(model)
    with otel.timed(
        "phaze.analysis.model.sweep.duration",
        "analysis.model_sweep",
        # SPAN attributes (free-form, per-occurrence) vs METRIC labels (catalogued,
        # bounded). The buffer count belongs on the span: it varies with the chunk and
        # with per-window failures, and as a label it would be unbounded.
        attributes={**labels, "phaze.analysis.buffer_count": len(buffers)},
        **labels,
    ):
        try:
            return _infer_live_windows(model, buffers, models_dir, failed, on_failure)
        finally:
            _release_classifier_timed(model)


def _infer_live_windows(
    model: ModelConfig,
    buffers: list[tuple[int, Any]],
    models_dir: str,
    failed: set[int],
    on_failure: Callable[[int], None],
) -> dict[int, tuple[Any, list[str]]]:
    """Run one already-resident model across every buffer no earlier model has killed.

    The sweep half of :func:`_sweep_one_model`, which owns the graph's lifetime around it.
    Windows are visited in ``buffers`` order and the result preserves that order, which is
    what keeps the assembled feature dicts byte-identical to the window-major build.
    """
    out: dict[int, tuple[Any, list[str]]] = {}
    for key, buf in buffers:
        if key in failed:
            continue  # a previous model already killed this window; the window-major loop had abandoned it too
        inferred = _infer_one_window(model, models_dir, key, buf, failed, on_failure)
        if inferred is None:
            continue  # killed and reported in-handler by the call above
        out[key] = inferred
    return out


def _infer_one_window(
    model: ModelConfig,
    models_dir: str,
    window_index: int,
    audio_16k: Any,
    failed: set[int],
    on_failure: Callable[[int], None],
) -> tuple[Any, list[str]] | None:
    """One model's inference on ONE window, or ``None`` once that window has been killed.

    The prediction call order is ``_predict_single`` then ``_get_labels``, identical to the
    window-major loop this replaced, so a raising ``_get_labels`` fails exactly the same
    windows it failed before (all of them, one at a time).

    ``on_failure(window_index)`` is invoked from INSIDE the ``except`` block, and only the
    index is retained afterwards. That is deliberate and memory-load-bearing: keeping the
    caught exception would keep its traceback, whose ``_predict_single`` frame holds a
    reference to ``classifier`` -- pinning for the rest of the file the very graph
    :func:`_sweep_one_model`'s ``finally`` is about to evict, and re-creating in the failure
    path exactly the co-residency this restructure exists to remove. Reporting in-handler
    also keeps ``log.warning(..., exc_info=True)`` rendering the same traceback it always
    did, and keeps :func:`_run_model_sets`' bare-``raise`` reporter re-raising a live
    exception rather than ``RuntimeError: No active exception to reraise``. That is why the
    handler was extracted WITH this call and not left behind at the loop.

    The kill list is written HERE rather than by the caller, and before the report, so that the
    two statements keep the order and the frame they had when this was one inlined ``except``:
    ``failed.add`` then ``on_failure``, both inside the handler.
    """
    try:
        predictions = _predict_single(audio_16k, model, models_dir)
        labels = _get_labels(model.filename, models_dir)
    except Exception:  # per-window failure isolation, hoisted from _analyze_coarse_windows
        failed.add(window_index)
        on_failure(window_index)  # report NOW; see the docstring on why the exception is not retained
        return None
    return predictions, labels


def _run_model_sets_over_windows(
    buffers: list[tuple[int, Any]],
    models_dir: str,
    on_failure: Callable[[int], None],
    on_model_done: Callable[[], None] = _noop,
    *,
    slices_by_window: dict[int, int] | None = None,
    pooled_out: dict[int, dict[str, list[tuple[list[float], list[int]]]]] | None = None,
    embeddings_out: dict[int, str] | None = None,
) -> tuple[dict[int, dict[str, Any]], set[int]]:
    """Run all 11 characteristic model sets + the genre model over EVERY coarse buffer of a chunk.

    **Model-major** (phaze-15sw): models are the outer loop, windows the inner one, so
    exactly one ``TensorflowPredict*`` graph is resident at any instant instead of 34.
    The price is holding the chunk's decoded buffers concurrently
    (:data:`_COARSE_CHUNK_WINDOWS` x 180 s x 16 kHz x 4 B ~= 345 MB) instead of 4.09 GiB of
    idle graphs. See the ``_classifier_cache`` comment for the measurement that motivated
    the reprice.

    Since phaze-w55w1 the CALLER passes one chunk at a time rather than the whole file, so
    each graph is constructed once per chunk instead of once per file. That is the cost the
    D-07 chunking pays to keep PCM residency independent of duration; the co-residency
    invariant this function exists to hold -- ONE graph at a time -- is unchanged, and it is
    the invariant that was worth 4 GiB.

    ``on_failure(window_index)`` fires once, in-handler, for each window an inference
    fails on; that window is excluded from every later model. ``on_model_done()`` fires
    after each selected model sweep completes -- the liveness heartbeat for a chunk that can
    otherwise spend many minutes inside C++ without emitting a window completion.

    **Sub-window pooling (phaze-x3gak).** When ``slices_by_window`` (window index -> number of
    sub-window slices) and ``pooled_out`` are given, each model's patch matrix is pooled into that
    window's slices by patch centre as the sweep returns it, and the pooled ``(sums, counts)`` are
    appended to ``pooled_out[window_index][set_name]``, one entry per variant. The matrices are never
    stored: what is kept is a few floats per slice, so nothing outlives the chunk. The return value
    and the feature dicts are untouched.

    **Embeddings (phaze-l5mzm).** When ``embeddings_out`` is given, the genre sweep reads each window's
    pooled 1280-d Discogs-EffNet embedding from the same TensorFlow session as its genre logits and
    stores it, encoded, in ``embeddings_out[window_index]``; see :func:`_sweep_genre`. The genre
    predictions are bit-identical either way. ``None`` (the default) runs the genre model exactly as before.

    Returns ``({window_index: features}, {failed window_index})``. Feature-dict key
    insertion order is pinned to ``MODEL_SETS`` order (pre-seeded) with ``"genre"`` last,
    matching the window-major build byte for byte -- the dicts are JSON-serialized
    downstream, where insertion order is output.
    """
    features: dict[int, dict[str, Any]] = {key: {model_set.name: {} for model_set in MODEL_SETS} for key, _ in buffers}
    failed: set[int] = set()
    pool_failed: set[int] = set()  # windows whose sub-window pooling raised: no sub-window mood, mood kept
    audible_buffers = []
    for key, buf in buffers:
        if _has_analyzable_signal(buf):
            audible_buffers.append((key, buf))
        else:
            # Keep a completed window with absent measurements, never a failed/skipped one.
            features[key]["genre"] = {"predictions": []}

    for model_set in MODEL_SETS:
        for model in model_set.models:
            for key, (predictions, labels) in _sweep_one_model(model, audible_buffers, models_dir, failed, on_failure).items():
                features[key][model_set.name][model.variant] = [
                    {"label": label, "prediction": float(pred)} for label, pred in zip(labels, predictions, strict=False)
                ]
                patches = getattr(predictions, "patches", None)
                if (
                    pooled_out is not None
                    and slices_by_window is not None
                    and patches is not None
                    and key in slices_by_window
                    and key not in pool_failed
                    and model.classifier_type in PATCH_GEOMETRY
                ):
                    # Pooling has its OWN per-window failure scope (phaze-7hcgn.5 finding C): a raise drops this
                    # window's sub-window mood -- all of it, never a partial set of variants -- and keeps its mood.
                    try:
                        pooled = pool_positive_class(patches, labels, model.classifier_type, slices_by_window[key])
                    except Exception:
                        pool_failed.add(key)
                        pooled_out.pop(key, None)
                        record_grid_drop("coarse_pooling", f"coarse window {key} sub-window mood", exc_info=True)
                    else:
                        pooled_out.setdefault(key, {}).setdefault(model_set.name, []).append(pooled)
            on_model_done()

    for key, (genre_predictions, genre_labels) in _sweep_genre(audible_buffers, models_dir, failed, on_failure, embeddings_out).items():
        genre_pairs = list(zip(genre_labels, genre_predictions, strict=False))
        genre_pairs.sort(key=lambda pair: float(pair[1]), reverse=True)
        features[key]["genre"] = {
            "predictions": [{"label": label, "confidence": float(conf)} for label, conf in genre_pairs[:10]],
        }
    on_model_done()

    return features, failed


def _sweep_genre(
    buffers: list[tuple[int, Any]],
    models_dir: str,
    failed: set[int],
    on_failure: Callable[[int], None],
    embeddings_out: dict[int, str] | None,
) -> dict[int, tuple[Any, list[str]]]:
    """The genre sweep, reading each window's embedding alongside its logits when ``embeddings_out`` is given.

    ``None``: exactly :func:`_sweep_one_model` over :data:`GENRE_MODEL`, the path phaze has always run.

    Otherwise the sweep runs :data:`GENRE_EMBEDDING_MODEL` (the fused classifier, same graph, same logits)
    and an embedding failure is never an analysis failure:

    - a fused graph that cannot be BUILT is found once, before the sweep (phaze-t04h6.4): the whole sweep's
      embeddings are dropped with ONE logged error (``inference``, counted per live window) and the sweep is
      exactly the plain one above. Without this, the build raised inside every window's call, so the build
      was retried and a traceback logged once per window;
    - a window whose fused call raises is NOT killed. It goes on a private kill list, its traceback is
      logged, and once the fused graph is released it is re-swept on the plain wrapper under the real kill
      list and reporter, so its genre is what it would have been without the option and only a failure
      THERE kills it. Its embedding drop (``inference``) is counted only if that re-sweep keeps the window:
      a window the plain classifier also kills lost its genre, not merely its embedding, and is reported
      as a window failure. The re-sweep builds its graph after the fused one is released, so one graph is
      resident at a time;
    - a pooled vector float16 cannot hold drops that window's embedding (``encode``) and nothing else;
    - a window with no embedding at all (under one patch, where the graph yields no patch) is absent,
      not dropped.
    """
    if embeddings_out is None:
        return _sweep_one_model(GENRE_MODEL, buffers, models_dir, failed, on_failure)

    live = [key for key, _buf in buffers if key not in failed]
    if live:
        try:
            _get_classifier(GENRE_EMBEDDING_MODEL, models_dir)  # the sweep below finds it cached and builds nothing
        except Exception:
            record_embedding_drop(
                "inference",
                f"{len(live)} coarse window(s): the fused genre graph could not be built, so this sweep runs the plain genre classifier",
                count=len(live),
                exc_info=True,
                level=logging.ERROR,
            )
            return _sweep_one_model(GENRE_MODEL, buffers, models_dir, failed, on_failure)

    def _note_fused_failure(window_index: int) -> None:
        log.warning("fused genre call failed on coarse window %d; its genre is re-run without the embedding", window_index, exc_info=True)

    fused_failed = set(failed)  # private: a fused failure must not reach the shared kill list
    swept = _sweep_one_model(GENRE_EMBEDDING_MODEL, buffers, models_dir, fused_failed, _note_fused_failure)
    for key, (predictions, _labels) in swept.items():
        embedding = embedding_of(getattr(predictions, "patches", None))
        if embedding is None:
            continue  # under one patch: there is no embedding to drop
        try:
            embeddings_out[key] = encode_embedding(embedding)
        except Exception:
            record_embedding_drop("encode", f"coarse window {key}", exc_info=True)
    retry = [(key, buf) for key, buf in buffers if key in fused_failed and key not in failed]
    if retry:
        kept = _sweep_one_model(GENRE_MODEL, retry, models_dir, failed, on_failure)
        swept.update(kept)
        if kept:
            record_embedding_drop(
                "inference", f"coarse window(s) {sorted(kept)}: the fused genre call raised; genre re-run without the embedding", count=len(kept)
            )
    return swept


def _run_model_sets(audio_16k: Any, models_dir: str) -> dict[str, Any]:
    """Run all 11 characteristic model sets + the genre model on ONE buffer.

    The single-buffer entry point, retained for callers/harnesses that hold exactly one
    window; it is a thin wrapper over :func:`_run_model_sets_over_windows` so there is
    one inference path, not two. Failure semantics are the pre-phaze-15sw ones: the
    exception propagates rather than being isolated, because with one window there is
    nothing to isolate it from. The bare ``raise`` re-raises the exception currently being
    handled by :func:`_sweep_one_model` -- so the caller still sees the original error and
    traceback, without that exception ever being stored.
    """

    def _propagate(_window_index: int) -> None:
        raise  # intentional bare re-raise: only ever called from inside _sweep_one_model's except block

    features, _failed = _run_model_sets_over_windows([(0, audio_16k)], models_dir, _propagate)
    return features[0]


def _chunk_stop_sec(chunks: list[list[tuple[int, float, float]]], position: int) -> float | None:
    """``endTime`` for a chunk's decode gate, or ``None`` for the last chunk.

    The last chunk runs to EOF, so gating it buys nothing and could only risk clipping the
    file's final window; every earlier chunk stops just past its own last window's end.
    """
    if position >= len(chunks) - 1:
        return None
    return chunks[position][-1][2]


def _resolve_srand() -> Callable[[int], None] | None:
    """Resolve the C library's ``srand`` once, or ``None`` where it cannot be reached."""
    try:
        seed: Callable[[int], None] = ctypes.CDLL(None).srand
    except (AttributeError, OSError):
        return None
    seed.argtypes = [ctypes.c_uint]  # type: ignore[attr-defined]
    seed.restype = None  # type: ignore[attr-defined]
    return seed


_SRAND: Callable[[int], None] | None = _resolve_srand()

#: The seed every beat-tracker call starts from. Any constant does; what matters is that it is the same one every call.
_TRACKER_SEED = 1


def _track(rhythm_extractor: Any, audio: Any) -> Any:
    """Run ``RhythmExtractor2013`` on ``audio`` from a fixed random state, so its answer is a function of ``audio`` alone.

    The extractor draws from the C library's process-global ``rand()`` stream, which every call advances. On audio the
    tracker is sure of, the draw does not matter; on a buffer with next to nothing in it (a silent window whose edges
    leaked a few hundred samples) it decides the result, so the same window gave bpm 101.1-144.3 and 53-70 ticks over 12
    calls in one process, while a fresh process repeated its first answer. A new extractor per call and ``reset()`` both
    leave the stream alone, so neither helps; seeding it before the call does. Music windows are unchanged by this (every
    one of 6 generated click tracks, 70-174 BPM, returned byte-identical bpm, ticks and confidence seeded and not).
    If the C library's ``srand`` cannot be reached the call is made as before, and that window stays unrepeatable.
    """
    if _SRAND is not None:
        _SRAND(_TRACKER_SEED)
    return rhythm_extractor(audio)


def _has_analyzable_signal(audio: Any) -> bool:
    """Reject empty PCM and signal whose peak does not exceed -100 dBFS.

    The conservative 1e-5 amplitude floor is below one 16-bit PCM quantization step;
    it catches digital silence and negligible decoder noise without using the rhythm
    extractor's misleading confidence (30 s silence scored 4.6929). This checks one
    already-decoded window, so temporary PCM remains bounded by the existing chunk.
    """
    return bool(np.max(np.abs(audio), initial=0.0) > 1e-5)


def _audible_tick_share(audio: Any, origin_sec: float, ticks: tuple[float, ...]) -> float:
    """Share of ``ticks`` (file-relative seconds) at which ``audio`` (starting at ``origin_sec``) is audible.

    A tick is audible when the peak within :data:`~phaze.services.beat_grid.AUDIBLE_RADIUS_SEC` of it exceeds
    :data:`~phaze.services.beat_grid.AUDIBLE_FLOOR` (-60 dBFS). ``0.0`` with no ticks. The window's selection uses it
    to refuse ticks the tracker carried through silence (phaze-0xijg).
    """
    if not ticks:
        return 0.0
    radius = round(AUDIBLE_RADIUS_SEC * _FINE_SAMPLE_RATE)
    audible = 0
    for tick in ticks:
        centre = round((tick - origin_sec) * _FINE_SAMPLE_RATE)
        around = audio[max(0, centre - radius) : max(0, centre + radius + 1)]
        audible += bool(np.max(np.abs(around), initial=0.0) > AUDIBLE_FLOOR)
    return audible / len(ticks)


def _measure_fine_window(
    rhythm_extractor: Any,
    key_extractor: Any,
    span: tuple[int, float, float],
    decoded_chunk: dict[int, Any],
    on_skip: Callable[[int, float, float, bool], None],
    preroll_sec: float = 0.0,
) -> FineWindow | None:
    """Consume ONE window's PCM out of a decoded chunk and measure its tempo and key.

    Returns ``None`` when the chunk holds no audio for this window (already reported by the
    decode) or when the measurement fails (reported here, in-handler). Extracted from
    :func:`_analyze_fine_windows` (phaze-48ghg.3) so the D-07 chunk/window iteration reads at
    two levels instead of four; the iteration itself is untouched.

    **The buffer's lifetime is this call.** It is ``pop``-ed rather than indexed so the chunk's
    map stops holding it, and ``del`` in a ``finally`` drops this frame's reference on every
    path -- the same two lines the loop used to carry, moved together so nothing outlives the
    window it belongs to and ``_malloc_trim`` at the chunk boundary has nothing pinned.

    The two extractors are the caller's file-scoped ones (phaze-ap8y) -- passed in, never
    constructed here, because rebuilding either per window cost 7.55 s of a 31.50 s fine tier
    on a 60-window file (measured, phaze-i93a section 6a).

    The ``except`` travels with the extractor calls rather than staying at the loop so that
    ``on_skip``'s ``exc_info=True`` still renders the live exception's traceback.
    """
    idx, start, end = span
    full = decoded_chunk.pop(idx, None)  # pop, not [], so each window's PCM dies as it is consumed
    if full is None:
        return None  # no audio for this window; already reported by the decode
    # With a pre-roll the decoded buffer starts ``lead`` seconds before the window. bpm and key are measured
    # on the window's OWN samples (a view past the lead, so no copy and byte-identical to the pre-roll-free
    # decode); only the beat ticks come from the longer buffer. See beat_grid.BEAT_PREROLL_SEC.
    lead = min(preroll_sec, start)
    lead_samples = round(lead * _FINE_SAMPLE_RATE)
    buf = full[lead_samples:] if lead_samples else full
    try:
        if not _has_analyzable_signal(buf):
            return FineWindow(window_index=idx, start_sec=start, end_sec=end, bpm=None, musical_key=None)
        bpm, beat_ticks, confidence, _, _beats_intervals = _track(rhythm_extractor, buf)
        key, scale, _strength = key_extractor(buf)
        tick_origin = start
        beat_confidence = confidence
        if lead_samples:
            # The tick-only call has its OWN failure scope (phaze-7hcgn.5 finding B): ticks are grid data, so a raise
            # here costs this window its beats -- a recorded gap in the grid -- never its bpm and key.
            try:
                _bpm, beat_ticks, beat_confidence, _, _ = _track(rhythm_extractor, full)
                tick_origin = start - lead
            except Exception:
                record_grid_drop("fine_ticks", f"fine window {idx} [{start}, {end}) beat ticks", exc_info=True)
                beat_ticks, beat_confidence = (), 0.0
        beats = _owned_ticks(beat_ticks, tick_origin, start)
        return FineWindow(
            window_index=idx,
            start_sec=start,
            end_sec=end,
            bpm=round(float(bpm), 1) if confidence > 0.0 else None,
            musical_key=f"{key} {scale}" if _strength > 0.0 else None,
            confidence=float(confidence),
            # Window-relative ticks -> file-relative seconds. Python floats, so no essentia array
            # outlives the window (phaze-0296l). Kept whatever the confidence: _beat_grid_payload decides (phaze-0xijg).
            beats=beats,
            beat_confidence=float(beat_confidence),
            beat_audible=_audible_tick_share(full, start - lead, beats),
            lead_beats=_lead_ticks(beat_ticks, tick_origin, start),
        )
    except Exception:  # per-window failure isolation: skip, never fail the file
        on_skip(idx, start, end, True)
        return None
    finally:
        del buf, full


def _lead_ticks(ticks: Any, origin_sec: float, start_sec: float) -> tuple[float, ...]:
    """File-relative ticks in the seam zone BEFORE the window's own ticks: ``[start - SEAM_ZONE_SEC, start - SEAM_TOLERANCE_SEC)``.

    They are the previous window's tail as THIS window's tracker run saw it, with its own phase. They are never
    part of the grid on their own: ``beat_grid.join_seam`` may choose one as the first beat after a seam.
    """
    low, high = start_sec - SEAM_ZONE_SEC, start_sec - SEAM_TOLERANCE_SEC
    return tuple(t for t in (origin_sec + float(tick) for tick in ticks) if low <= t < high)


def _owned_ticks(ticks: Any, origin_sec: float, start_sec: float) -> tuple[float, ...]:
    """File-relative ticks a window owns: those from ``SEAM_TOLERANCE_SEC`` before its start on.

    ``origin_sec`` is the file time of the buffer the ticks are relative to (the window start, or the
    start of its pre-roll). Ticks inside the pre-roll belong to the previous window and are dropped.
    """
    floor = start_sec - SEAM_TOLERANCE_SEC
    return tuple(t for t in (origin_sec + float(tick) for tick in ticks) if t >= floor)


def _own_span_reporter(
    spans: Sequence[tuple[int, float, float]],
    on_skip: Callable[[int, float, float, bool], None],
) -> Callable[[int, float, float, bool], None]:
    """Wrap ``on_skip`` so a skip reported with a pre-rolled decode span names the window's own span.

    The fine pass decodes each window from ``BEAT_PREROLL_SEC`` before its start, and the decode reports
    a skipped window with the span it was given. A factory, for the same reason as
    :func:`_make_span_reporter`: built per chunk, it binds this chunk's geometry rather than the loop's.
    """
    geometry = {idx: (start, end) for idx, start, end in spans}

    def _report(window_index: int, start: float, end: float, exc_info: bool = True) -> None:
        own_start, own_end = geometry.get(window_index, (start, end))
        on_skip(window_index, own_start, own_end, exc_info)

    return _report


@dataclass
class _DecodedExtent:
    """How far the fine tier's decode actually delivered audio (phaze-sx6xf).

    The window grid is built over the PROBED duration, and for an mp3 without an exact length header the probe is an
    estimate from bitrate x size (ffprobe: "Estimating duration from bitrate"). When the stream turns undecodable
    part-way -- the production files phaze-9aife examined -- every window past that point gets no audio. The fine tier
    decodes every window anyway, so it measures where the audio ends for free: ``audio_end_sec`` is the furthest decoded
    sample, ``no_audio`` the windows the decode delivered nothing for (not the ones that raised).
    """

    audio_end_sec: float = 0.0
    no_audio: set[int] = field(default_factory=set)

    def note_decoded(self, decoded: dict[int, Any], spans: Sequence[tuple[int, float, float]], sample_rate: int) -> None:
        """Advance ``audio_end_sec`` past every buffer in a decoded chunk; ``spans`` are the spans that were decoded."""
        starts = {idx: start for idx, start, _end in spans}
        for idx, buf in decoded.items():
            if idx in starts and len(buf):
                self.audio_end_sec = max(self.audio_end_sec, starts[idx] + len(buf) / sample_rate)

    def decodable_sec(self, probed_sec: float, fine_total: int) -> float | None:
        """The decodable length when the audio ends before the probed duration, else ``None`` (unchanged analysis).

        Ends early means: the LAST window of the probed grid got no audio, and some earlier window did. A file whose
        last window decoded -- every intact file, whether its duration was exact or estimated -- returns ``None``, as
        does a file that decoded nothing at all (that one still fails with ``AnalysisDecodeError``). A gap in the
        middle followed by audio is not an early end either.
        """
        if fine_total == 0 or (fine_total - 1) not in self.no_audio:
            return None
        if not 0.0 < self.audio_end_sec < probed_sec:
            return None
        return self.audio_end_sec


def _clip_fine_to_decodable(fine_windows: list[FineWindow], decodable_sec: float, win_sec: int, min_sec: int) -> tuple[list[FineWindow], int]:
    """The fine result as if the file were ``decodable_sec`` long: its own grid, the windows on it, clipped ends (phaze-sx6xf).

    Both grids start at 0 with the same width, so a window keeps its index. The window the audio ends inside is clipped
    to the decodable end; if what decoded of it is shorter than ``min_sec`` it is dropped, exactly as
    :func:`_iter_windows` drops a short trailing window of any file. The count returned is the grid's, so no window
    past the decodable end is counted as failed.
    """
    grid = {idx: end for idx, _start, end in _iter_windows(decodable_sec, win_sec, min_sec, drop_short_trailing=True)}
    kept = [w if w.end_sec <= grid[w.window_index] else replace(w, end_sec=grid[w.window_index]) for w in fine_windows if w.window_index in grid]
    return kept, len(grid)


def _analyze_fine_windows(
    file_path: str,
    total_sec: float,
    win_sec: int,
    min_sec: int,
    *,
    signals: AnalysisSignals = NO_SIGNALS,
    coarse_total: int = 0,
    beats: bool = True,
    no_audio: NoAudioRuns | None = None,
    extent: _DecodedExtent | None = None,
) -> tuple[list[FineWindow], int]:
    """FINE pass: BPM + key for EVERY ``win_sec`` window, in bounded 44.1 kHz chunks.

    Returns ``(windows, total)`` where ``total`` is the natural window count. Since
    phaze-w55w1 every natural window is analyzed -- there is no stride and no cap -- so
    ``len(windows)`` equals ``total`` except for per-window failures, which are skipped.

    **Chunking (D-07).** The tier is processed :data:`_FINE_CHUNK_WINDOWS` windows at a time:
    decode the chunk, extract BPM/key from it, drop it, trim, move on. Peak PCM residency is
    therefore ``chunk x 30 s x 44 100 Hz x 4 B ~= 317 MB`` -- the SAME figure the capped
    implementation was measured at, and independent of the file's duration. Each chunk needs
    its own streaming decode (``MonoLoader`` cannot seek); the non-final chunks pass a
    ``stop_at_sec`` gate so their decode ends at the chunk boundary instead of at EOF.

    PROG-01 / phaze-bp9kz: ``signals.progress`` fires a START signal
    ``signals.progress(0, len(natural), 0, coarse_total)`` BEFORE the loop and then
    ``signals.progress(len(fine_windows), len(natural), 0, coarse_total)`` after every
    successful append. ``coarse_total`` is the coarse tier's OWN natural window count,
    precomputed by the caller before either tier starts (cheap window-geometry arithmetic,
    no decode) so the coarse-tier denominator is visible on this channel from the very first
    call -- not just after the fine tier finishes. The fine denominator is the natural count
    -- IDENTICAL to the ``fine_windows_total`` the completion PUT reports, so the in-flight
    bar and final coverage agree (denominator invariant, now extended to both tiers: see
    :func:`_analyze_coarse_windows`). This seam emits only an ``(int, int, int, int)`` count
    and does NO I/O; throttling and transport live DOWNSTREAM in the lane bridge, never here
    (keeps the compute seam HTTP/pickle-free).

    phaze-w55w1 adds ``signals.beat(stage, done, total)`` alongside it: the LIVENESS channel.
    It fires on window completions AND on chunk-decode boundaries, because the supervising
    layer now kills only on absence of progress (never on elapsed time) and a chunk decode is
    the longest stretch of this pass that completes no windows. ``signals.progress`` cannot
    serve that role even after phaze-bp9kz widened it to both tiers: it fires only on a
    COMPLETED window, so it still says nothing during a chunk's decode -- the same stretch
    ``beat`` exists to cover.

    ``RhythmExtractor2013`` and ``KeyExtractor`` are constructed ONCE per file and reused
    across every window and every chunk (phaze-ap8y), not rebuilt per window: neither takes a
    per-window parameter, and construction was 7.55 s of the 31.50 s fine tier on a 60-window
    file (measured, phaze-i93a §6a). ``reset()`` between windows was verified NOT required —
    0/60 output mismatches with and without it, across the full ``(window_index, bpm, key,
    confidence)`` tuple — so it is deliberately not called here.

    Decode failures within a chunk are discovered, and logged, before that chunk's extraction
    rather than interleaved with it (phaze-5lop): only the ORDER of the warnings moves, never
    which windows are dropped.

    ``beats`` (phaze-7hcgn.4) asks for each window's beat ticks. They need a buffer pre-rolled by
    ``BEAT_PREROLL_SEC`` and a SECOND tracker call on it, because bpm must stay a measurement of the
    window's own samples (byte-identical to before the grid existed). With ``beats=False`` the windows
    are decoded without pre-roll and the tracker runs once per window. ``analyze_file`` passes its
    ``include_grids``. The cost of ``beats=True`` is measured in
    ``docs/design/0026-subwindow-mood-and-beat-grid.md`` section 8.

    One window's measurement lives in :func:`_measure_fine_window` (phaze-48ghg.3). The D-07
    structure above it is deliberately whole and stays here: the chunk list, the per-chunk
    decode with its ``stop_at_sec`` gate, the window loop, and the ``clear`` + ``_malloc_trim``
    that close each chunk. Nothing about the chunk bound moved with the extraction.

    ``extent`` (phaze-sx6xf), when given, is told how far each chunk's decode delivered audio and which windows it
    delivered none for; ``analyze_file`` reads the file's decodable length out of it. Nothing here changes because of it.
    """
    natural = _iter_windows(total_sec, win_sec, min_sec, drop_short_trailing=True)
    total = len(natural)
    signals.progress(0, total, 0, coarse_total)  # START: fine_analyzed=0, fine_total=natural, coarse not yet begun

    # The windows the decode delivered no audio for (phaze-9aife): reported by ``analyze_file`` once per file when it
    # passes its own collector, or by this tier when it ends.
    owned = no_audio is None
    runs = NoAudioRuns(file_path, log) if no_audio is None else no_audio

    def _skip(idx: int, start: float, end: float, exc_info: bool = True) -> None:
        # exc_info True: reported in-handler, so the line carries the live exception's reason (phaze-9aife). False: the
        # decode delivered no audio for the window -- held in ``runs`` and reported once (see above).
        if exc_info:
            log.warning("fine window %d [%.1f, %.1f) failed (%s); skipping", idx, start, end, live_exception_reason(), exc_info=True)
        else:
            runs.add("fine", idx, start, end)
            if extent is not None:
                extent.no_audio.add(idx)
        # Counted HERE rather than at the call sites because this one function is what
        # both failure paths -- a window the decode produced no audio for, and a
        # measurement that raised -- already funnel through.
        telemetry.add("phaze.analysis.windows", 1, tier="fine", outcome="skipped")

    rhythm_extractor = es.RhythmExtractor2013(method="multifeature")
    key_extractor = es.KeyExtractor(profileType="edma")
    preroll_sec = BEAT_PREROLL_SEC if beats else 0.0
    fine_windows: list[FineWindow] = []
    chunks = _chunked(natural, _FINE_CHUNK_WINDOWS)
    # ``runs`` first, so a tier that owns it reports when the tier ends -- after the last chunk, or on a raise.
    with (
        runs if owned else contextlib.nullcontext(),
        otel.timed(
            "phaze.analysis.tier.duration",
            "analysis.tier",
            attributes={"phaze.analysis.tier": "fine", "phaze.analysis.window_total": total, "phaze.analysis.chunk_total": len(chunks)},
            tier="fine",
        ),
    ):
        for position, chunk in enumerate(chunks):
            with otel.span(
                "analysis.chunk",
                {"phaze.analysis.tier": "fine", "phaze.analysis.chunk_index": position, "phaze.analysis.chunk_windows": len(chunk)},
            ):
                signals.beat("fine_decode", len(fine_windows), total)
                # With beats, each window is decoded from BEAT_PREROLL_SEC early (never before 0): a few seconds
                # of overlap per window, so the chunk's PCM bound (D-07) is unchanged for practical purposes.
                spans = [(idx, max(0.0, start - preroll_sec), end) for idx, start, end in chunk]
                with otel.timed(
                    "phaze.analysis.chunk.decode.duration",
                    "analysis.chunk.decode",
                    attributes={"phaze.analysis.tier": "fine", "phaze.analysis.chunk_index": position},
                    tier="fine",
                ):
                    decoded = _decode_windows(
                        file_path,
                        _FINE_SAMPLE_RATE,
                        spans,
                        # The decode reports a skip with the span it was handed, which starts at the pre-roll;
                        # the report names the window's OWN span (phaze-7hcgn.4).
                        _own_span_reporter(chunk, _skip),
                        stop_at_sec=_chunk_stop_sec(chunks, position),
                        # Keeps the per-window EasyLoader fallback audible to the stall watchdog; see
                        # _decode_windows' docstring for why an unbeaten fallback is always killed.
                        on_beat=lambda: signals.beat("fine_decode", len(fine_windows), total),
                    )
                if extent is not None:
                    extent.note_decoded(decoded, spans, _FINE_SAMPLE_RATE)
                for idx, start, end in chunk:
                    # The fine tier's counterpart to a coarse model sweep: this is the tier's
                    # "inference proper", so it gets the same per-unit histogram treatment
                    # (acceptance 1 -- the two tiers must be comparable).
                    with otel.timed_metric("phaze.analysis.fine_window.duration"):
                        measured = _measure_fine_window(rhythm_extractor, key_extractor, (idx, start, end), decoded, _skip, preroll_sec)
                    if measured is None:
                        continue  # no audio, or a failed measurement already reported in-handler
                    fine_windows.append(measured)
                    telemetry.add("phaze.analysis.windows", 1, tier="fine", outcome="analyzed")
                    signals.progress(len(fine_windows), total, 0, coarse_total)  # bump (throttle lives downstream, not here)
                    signals.beat("fine", len(fine_windows), total)
                decoded.clear()  # this chunk's PCM is consumed; nothing crosses the chunk boundary
                _malloc_trim()
                # AFTER the trim, so the reading is the peak the chunk actually left behind
                # rather than the peak plus a transient the trim was about to return.
                _record_chunk_peak_rss("fine")
                telemetry.add("phaze.analysis.chunks", 1, tier="fine")
        if beats:
            fine_windows = _retrack_off_octave_windows(file_path, fine_windows, natural, key_extractor, signals)
    return fine_windows, total


def _off_octave(window: FineWindow, reference: float) -> bool:
    """Whether the window's bpm, or the tempo its ticks are drawn at, sits outside ``reference``'s octave class."""
    tempos = (window.bpm, tick_tempo(window.beats))
    return any(tempo is not None and octave_offset(tempo, reference) != 0 for tempo in tempos)


def _is_anchor(window: FineWindow) -> bool:
    """Whether ``window``'s ticks enter the grid on their own confidence (an anchor of :func:`beat_grid.select_window_beats`)."""
    return window.beat_confidence >= MIN_BEAT_CONFIDENCE and len(window.beats) > 0


def _winning_tempo(bpm: float, ticks: float) -> float:
    """Which of a window's two readings, an exact octave apart, is kept: the FASTER one.

    Operator decision, 2026-12-11, put through dispatcher t73. Question as put: "phaze-fe20e: in 12 windows, the tracker's
    two passes over the same audio disagree by an exact octave. Which reading should be kept? In the 5 of those windows
    that are in files you listened to, the FASTER reading matched what you heard 5 of 5 times, the window's own bpm 3 of
    5, and the other pass's beats 2 of 5. Choosing the faster reading also moves the stored bpm up an octave in 6 windows,
    and the file's track BPM can shift slightly." Selected: "Faster octave wins (Recommended)". Durable record: the
    operator-decision comments on bead phaze-fe20e. It uses nothing from any other window, so it is not the file's
    majority; which octave a listener hears for a whole file is phaze-rozgt.
    """
    return max(bpm, ticks)


def _split_octave_aim(window: FineWindow) -> float | None:
    """The tempo to re-track ``window`` at, if its two tracker calls are an exact octave apart; else ``None``.

    The bpm (the window's own samples) and the ticks (the same tracker on the pre-rolled buffer) are two readings of the
    SAME audio, so an exact octave between them is the tracker's own error, whatever the rest of the file reads. "Exact" is
    :func:`beat_grid.exact_octave_offset`: within the tracker's frame resolution, so a 3:2 split is not one.
    """
    ticks = tick_tempo(window.beats)
    if window.bpm is None or ticks is None or exact_octave_offset(window.bpm, ticks) == 0:
        return None
    return _winning_tempo(window.bpm, ticks)


def _log_octave_inconsistencies(file_path: str, fine_windows: list[FineWindow], reference: float | None) -> None:
    """Record every window outside the file's octave class, labelled: kept as measured, never silently folded.

    ``reference`` is ``None`` only for a file with no window bpm at all, which has no class to be outside of.
    """
    if reference is None:
        return
    for window in fine_windows:
        if not _off_octave(window, reference):
            continue
        ticks = tick_tempo(window.beats)
        log.warning(
            "octave inconsistency: fine window %d [%.1f, %.1f) of %s reads bpm %s, ticks %s BPM, outside the file's %.1f BPM "
            "octave class: kept as measured",
            window.window_index,
            window.start_sec,
            window.end_sec,
            file_path,
            window.bpm,
            None if ticks is None else round(ticks, 1),
            reference,
        )


def _retrack_off_octave_windows(
    file_path: str,
    fine_windows: list[FineWindow],
    natural: list[tuple[int, float, float]],
    key_extractor: Any,
    signals: AnalysisSignals,
) -> list[FineWindow]:
    """Reconcile every window whose two tracker calls are an exact octave apart, and label every window off the file's octave
    (phaze-fe20e).

    ``RhythmExtractor2013`` picks its metrical level per call. The fine pass calls it twice per window -- on the window's own
    samples for the bpm, on the buffer pre-rolled by :data:`beat_grid.BEAT_PREROLL_SEC` for the ticks -- and the two can
    land an octave apart: a bpm of 80 beside a grid drawn at 161. Such a window, and only such a window, is corrected
    (operator decision cited on phaze-fe20e, 2026-12-11: "Fix exact errors only, no fold"). It is decoded again and measured
    by the SAME :func:`_measure_fine_window`, with a tracker whose ``minTempo``/``maxTempo`` are
    :func:`beat_grid.retrack_band` of the kept reading (:func:`_split_octave_aim`): narrow enough to exclude 4:3 and 3:2,
    so the tracker cannot trade an octave error for a triplet one. The tracker itself places the ticks from the audio;
    nothing is doubled or halved arithmetically, so no beat is invented and none is dropped by guessing a phase. Both calls
    now run in one band, so the window's bpm and ticks agree. Its key is measured again on the same samples: unchanged.

    No window is moved toward the file's octave or its neighbours': which octave a listener hears is not something the
    tracker's numbers tell (phaze-rozgt). A window whose calls agree, at whatever octave, is kept as measured, and every
    window outside the file's octave class -- the class of the median-based :func:`beat_grid.octave_reference` -- is
    logged as a labelled octave inconsistency, so none is drawn at another density silently.

    The re-decode is chunk-bounded exactly like the pass above (D-07): at most :data:`_FINE_CHUNK_WINDOWS` windows held
    at once, each chunk gated at its last window unless it holds the file's final window. A file with no split window
    decodes nothing more. A window that cannot be re-measured keeps its first measurement, and so does one whose re-track
    falls under the beat-confidence gate where the first measurement was an anchor (:func:`_is_anchor`): a correction
    never trades an anchor's beats for a gap. A low-confidence window is re-tracked like any other -- its bpm is stored
    either way -- and its re-tracked ticks, confidence and audibility go to :func:`beat_grid.select_window_beats`
    (phaze-0xijg), which decides as it would for a first measurement whether they enter the grid.
    """
    reference = octave_reference([w.bpm for w in fine_windows if w.bpm is not None and w.confidence != 0.0])
    aims = {w.window_index: aim for w in fine_windows if (aim := _split_octave_aim(w)) is not None}
    targets = [(w.window_index, w.start_sec, w.end_sec) for w in fine_windows if w.window_index in aims]
    if not targets:
        _log_octave_inconsistencies(file_path, fine_windows, reference)
        return fine_windows
    log.info(
        "%s: %d of %d fine windows read an octave apart in their two tracker calls; re-tracking them", file_path, len(targets), len(fine_windows)
    )
    # One confined tracker per band, built once: windows aimed alike share one.
    trackers: dict[tuple[int, int], Any] = {}

    def _tracker(idx: int) -> Any:
        band = retrack_band(aims[idx])
        if band not in trackers:
            trackers[band] = es.RhythmExtractor2013(method="multifeature", minTempo=band[0], maxTempo=band[1])
        return trackers[band]

    remeasured: dict[int, FineWindow] = {}

    def _not_retracked(idx: int, start: float, end: float, exc_info: bool = True) -> None:
        log.warning(
            "fine window %d [%.1f, %.1f) of %s: its two tracker calls stay an octave apart, it could not be re-tracked",
            idx,
            start,
            end,
            file_path,
            exc_info=exc_info,
        )

    first = {w.window_index: w for w in fine_windows}
    last_natural = natural[-1][0]
    for chunk in _chunked(targets, _FINE_CHUNK_WINDOWS):
        signals.beat("fine_octave", len(remeasured), len(targets))
        spans = [(idx, max(0.0, start - BEAT_PREROLL_SEC), end) for idx, start, end in chunk]
        decoded = _decode_windows(
            file_path,
            _FINE_SAMPLE_RATE,
            spans,
            _own_span_reporter(chunk, _not_retracked),
            stop_at_sec=None if chunk[-1][0] == last_natural else chunk[-1][2],
            on_beat=lambda: signals.beat("fine_octave", len(remeasured), len(targets)),
        )
        for span in chunk:
            try:
                tracker = _tracker(span[0])
            except Exception:  # a tracker the build refuses costs this window its correction, never the file its analysis
                _not_retracked(*span)
                continue
            measured = _measure_fine_window(tracker, key_extractor, span, decoded, _not_retracked, BEAT_PREROLL_SEC)
            if measured is None:
                continue  # no audio, or a failed measurement: either way already reported through _not_retracked
            if _is_anchor(first[measured.window_index]) and not _is_anchor(measured):
                log.info(
                    "fine window %d of %s: the re-track's ticks fell under the beat-confidence gate; kept as first measured",
                    measured.window_index,
                    file_path,
                )
                continue
            band = retrack_band(aims[span[0]])
            ticks = tick_tempo(measured.beats)
            if measured.bpm is None or not within_band(measured.bpm, band) or (ticks is not None and not within_band(ticks, band)):
                log.warning(
                    "fine window %d [%.1f, %.1f) of %s: the re-track aimed at %.1f BPM read bpm %s, ticks %s BPM, outside its %s band;"
                    " kept as first measured",
                    *span,
                    file_path,
                    aims[span[0]],
                    measured.bpm,
                    None if ticks is None else round(ticks, 1),
                    band,
                )
                continue
            remeasured[measured.window_index] = measured
            signals.beat("fine_octave", len(remeasured), len(targets))
        decoded.clear()
        _malloc_trim()
        # Its own tier, so the fine series keeps meaning the fine pass only. AFTER the trim, like the fine pass: the
        # reading is the peak the chunk left behind.
        _record_chunk_peak_rss("retrack")
    result = [remeasured.get(w.window_index, w) for w in fine_windows]
    _log_octave_inconsistencies(file_path, result, reference)
    return result


def _make_span_reporter(
    spans: list[tuple[int, float, float]],
    on_skip: Callable[[int, float, float, bool], None],
) -> Callable[[int], None]:
    """Adapt ``on_skip(idx, start, end, exc_info)`` to the ``on_failure(idx)`` sweep contract.

    A factory, not an inline lambda: the coarse pass builds one of these per CHUNK, and a
    closure written inside that loop would capture the loop's binding rather than this
    chunk's, so a late-firing report would render another chunk's window geometry.
    """
    geometry = {idx: (start, end) for idx, start, end in spans}

    def _report(window_index: int) -> None:
        start, end = geometry[window_index]
        on_skip(window_index, start, end, True)

    return _report


def _derive_coarse_window(
    span: tuple[int, float, float],
    features_by_window: dict[int, dict[str, Any]],
    failed: set[int],
    on_skip: Callable[[int, float, float, bool], None],
    pooled: dict[str, list[tuple[list[float], list[int]]]] | None = None,
    embedding: str | None = None,
) -> CoarseWindow | None:
    """Derive mood / style / danceability for ONE swept window and assemble its record.

    Phase (3) of a coarse chunk, for one window. Returns ``None`` when the window is on the
    sweep's kill list -- already reported, in-handler, by the model that failed it -- and when
    the derivation itself raises, reported here: per-window failure isolation, never fail the
    file. Extracted from :func:`_analyze_coarse_windows` (phaze-48ghg.3) so the D-07 chunk
    loop and its three phases read at two levels instead of four; the chunking is untouched.

    The feature lookup is INSIDE the ``try`` on purpose -- a window absent from the sweep's
    output is skipped exactly like a derivation that raises, which is the behaviour the
    inlined version had and what keeps a surprise there from failing the whole file. The
    handler travels with the derivation so ``on_skip``'s ``exc_info=True`` still renders the
    live exception's traceback.
    """
    idx, start, end = span
    if idx in failed:
        return None  # already reported, in-handler, by the model sweep that failed it
    # () when the patch matrices were unavailable: absent, not a row of NULLs. Combined in its OWN try, before the
    # window's (phaze-7hcgn.5 finding C): a sub-window error costs the window its slices, never its mood or style.
    subwindow_moods: tuple[tuple[float, ...] | None, ...] = ()
    if pooled:
        try:
            subwindow_moods = combine_variants(pooled, n_slices_for(start, end))
        except Exception:
            record_grid_drop("coarse_pooling", f"coarse window {idx} sub-window mood", exc_info=True)
    try:
        features = features_by_window[idx]
        return CoarseWindow(
            window_index=idx,
            start_sec=start,
            end_sec=end,
            mood=derive_mood(features),
            style=derive_style(features["genre"]),
            danceability=derive_danceability(features),
            features=features,
            subwindow_moods=subwindow_moods,
            embedding=embedding,
        )
    except Exception:  # per-window failure isolation: skip, never fail the file
        on_skip(idx, start, end, True)
        return None


def _analyze_coarse_windows(
    file_path: str,
    total_sec: float,
    win_sec: int,
    models_dir: str,
    *,
    signals: AnalysisSignals = NO_SIGNALS,
    fine_analyzed: int = 0,
    fine_total: int = 0,
    include_embeddings: bool = False,
    no_audio: NoAudioRuns | None = None,
) -> tuple[list[CoarseWindow], int]:
    """COARSE pass: mood/style/danceability for EVERY ``win_sec`` window (no length floor).

    Returns ``(windows, total)`` mirroring :func:`_analyze_fine_windows`. Every natural
    window is analyzed since phaze-w55w1 -- no stride, no cap.

    **Chunking (D-07).** The tier is processed :data:`_COARSE_CHUNK_WINDOWS` windows at a
    time, and each chunk runs the same three phases the whole tier used to:

    1. **decode** the chunk's windows up front -- ``chunk x 180 s x 16 kHz x 4 B ~= 345 MB``
       held concurrently, deliberately, in exchange for not holding 34 co-resident TF graphs
       (~4 GiB, phaze-15sw). This is the SAME residency the capped implementation had; what
       changed is that it is now bounded by the chunk rather than by the cap, so it no longer
       grows with duration;
    1. **infer** model-major across the chunk, one resident graph at a time;
    1. **derive + assemble** in window order, then release the chunk.

    The model-major sweep is why the coarse chunk cannot be 1: it needs every buffer of its
    unit in hand before the first graph is built. Chunking therefore costs one graph
    construction per selected model per chunk (12 by default, 34 in rollback mode)
    instead of per file -- the deliberate price for a peak that does
    not scale with duration. It does NOT weaken the phaze-15sw invariant: exactly one
    ``TensorflowPredict*`` graph is resident at any instant, within a chunk and across chunk
    boundaries alike (``_sweep_one_model``'s ``finally`` releases before the next is built).

    Per-window failure isolation is preserved across all three phases: a decode failure drops
    that window before inference, an inference failure kills only that window (later models
    skip it), and derivation failure drops it at assembly. Same warning, same ``exc_info``;
    only the ORDER of the log lines changes, since a window's inference failure is discovered
    during the sweep rather than in window order.

    ``signals.beat(stage, done, total)`` is the liveness channel (phaze-w55w1). The coarse
    tier is the part of a long analysis that goes longest without completing a window, so it
    beats at chunk-decode start, after EVERY selected model sweep, and at chunk
    assembly -- enough that a live multi-hour analysis is never mistaken for a hang.

    Phase (3) for one window lives in :func:`_derive_coarse_window` (phaze-48ghg.3). The D-07
    structure stays here in full: the chunk list, the gated per-chunk decode, the model-major
    sweep over exactly that chunk's buffers, and the ``clear`` + ``_malloc_trim`` between the
    peak and assembly. Only the innermost per-window body moved.
    """
    natural = _iter_windows(total_sec, win_sec, 0, drop_short_trailing=False)
    total = len(natural)

    # The windows the decode delivered no audio for (phaze-9aife): reported by ``analyze_file`` once per file when it
    # passes its own collector, or by this tier when it ends.
    owned = no_audio is None
    runs = NoAudioRuns(file_path, log) if no_audio is None else no_audio

    def _skip(idx: int, start: float, end: float, exc_info: bool = True) -> None:
        # As in the fine tier (phaze-9aife): a raise is reported in-handler with its reason; no decoded audio is held
        # in ``runs`` and reported once.
        if exc_info:
            log.warning("coarse window %d [%.1f, %.1f) failed (%s); skipping", idx, start, end, live_exception_reason(), exc_info=True)
        else:
            runs.add("coarse", idx, start, end)
        # As in the fine tier: the one funnel every coarse failure path already reaches --
        # a decode that produced no audio, a model that killed the window, a derivation
        # that raised. The window index is a log field, never a metric label.
        telemetry.add("phaze.analysis.windows", 1, tier="coarse", outcome="skipped")

    coarse_windows: list[CoarseWindow] = []

    chunks = _chunked(natural, _COARSE_CHUNK_WINDOWS)
    models_per_chunk = sum(len(model_set.models) for model_set in MODEL_SETS) + 1
    work_per_chunk = models_per_chunk + 1  # model sweeps, then assembly
    work_total = len(chunks) * work_per_chunk
    # Publish the real step denominator before decoding or sweeping the first chunk.
    # Window totals are already visible during Fine; windows and work steps are different units.
    signals.beat("coarse_work", 0, work_total)
    # THE COARSE-TIER BLIND SPOT (phaze-zaf2l section 3b, and its 2026-08-28 forward note).
    # 94.69% of wall clock on the 4,761.835 s file that spike measured -- a DURATION-DEPENDENT
    # share, 50.7% on a 10 h 03 m file -- but blind at any length. Everything below was, until
    # phaze-m1drf.1's OTEL spans/histograms and phaze-bp9kz's progress-channel fix, invisible
    # from outside the process on the UI channel specifically: the progress channel was
    # fine-tier-only by design (WORK-04), so the bar reached 100% at 5.31% of the job and then
    # reported nothing for the remaining 1 h 52 m of a measured production run. phaze-bp9kz
    # closes that gap below with ``signals.progress`` calls carrying this tier's own counts
    # alongside the fine tier's frozen final counts (the denominator invariant, extended). The
    # OTEL spans below are given three separate instruments, deliberately, because the whole
    # point of the exercise is to see how the tier SPLITS -- an aggregate would restore the
    # blind spot at a finer granularity.
    signals.progress(fine_analyzed, fine_total, 0, total)  # START: coarse not yet begun
    with (
        runs if owned else contextlib.nullcontext(),
        otel.timed(
            "phaze.analysis.tier.duration",
            "analysis.tier",
            attributes={"phaze.analysis.tier": "coarse", "phaze.analysis.window_total": total, "phaze.analysis.chunk_total": len(chunks)},
            tier="coarse",
        ),
    ):
        for position, chunk in enumerate(chunks):
            with otel.span(
                "analysis.chunk",
                {"phaze.analysis.tier": "coarse", "phaze.analysis.chunk_index": position, "phaze.analysis.chunk_windows": len(chunk)},
            ):
                # (1) decode
                signals.beat("coarse_decode", len(coarse_windows), total)
                with otel.timed(
                    "phaze.analysis.chunk.decode.duration",
                    "analysis.chunk.decode",
                    attributes={"phaze.analysis.tier": "coarse", "phaze.analysis.chunk_index": position},
                    tier="coarse",
                ):
                    decoded = _decode_windows(
                        file_path,
                        _COARSE_SAMPLE_RATE,
                        chunk,
                        _skip,
                        stop_at_sec=_chunk_stop_sec(chunks, position),
                        on_beat=lambda: signals.beat("coarse_decode", len(coarse_windows), total),
                    )
                spans: list[tuple[int, float, float]] = [(idx, start, end) for idx, start, end in chunk if idx in decoded]
                buffers: list[tuple[int, Any]] = [(idx, decoded.pop(idx)) for idx, _start, _end in spans]

                # (2) infer, model-major. The failure reporter is built by a factory rather than
                # closed over the loop variable, so each chunk's callback holds ITS OWN geometry map
                # instead of whatever the last iteration left behind (ruff B023). The per-model
                # build / inference / release timings are taken INSIDE the sweep, one level down.
                models_done = 0

                def _model_done(_chunk_start: int = position * work_per_chunk) -> None:
                    nonlocal models_done
                    models_done += 1
                    signals.beat("coarse_model", len(coarse_windows), total)
                    signals.beat("coarse_work", _chunk_start + models_done, work_total)

                pooled_by_window: dict[int, dict[str, list[tuple[list[float], list[int]]]]] = {}
                # One encoded vector per window, ~3.4 kB: like the pooled mood, nothing larger outlives the sweep.
                embeddings_by_window: dict[int, str] | None = {} if include_embeddings else None
                features_by_window, failed = _run_model_sets_over_windows(
                    buffers,
                    models_dir,
                    _make_span_reporter(spans, _skip),
                    _model_done,
                    slices_by_window={idx: n_slices_for(start, end) for idx, start, end in spans},
                    pooled_out=pooled_by_window,
                    embeddings_out=embeddings_by_window,
                )
                buffers.clear()  # the peak is behind us; do not carry ~345 MB of PCM through assembly
                _malloc_trim()

                # (3) derive + assemble, in window order
                with otel.timed(
                    "phaze.analysis.chunk.derive.duration",
                    "analysis.chunk.derive",
                    attributes={"phaze.analysis.tier": "coarse", "phaze.analysis.chunk_index": position},
                    tier="coarse",
                ):
                    for span in spans:
                        derived = _derive_coarse_window(
                            span,
                            features_by_window,
                            failed,
                            _skip,
                            pooled_by_window.get(span[0]),
                            embedding=embeddings_by_window.get(span[0]) if embeddings_by_window is not None else None,
                        )
                        if derived is None:
                            continue  # killed by the sweep, or a failed derivation -- either way already reported in-handler
                        coarse_windows.append(derived)
                        telemetry.add("phaze.analysis.windows", 1, tier="coarse", outcome="analyzed")
                        # phaze-bp9kz: the coarse-tier bump this docstring's blind-spot note is
                        # about. fine_analyzed/fine_total are frozen at the fine tier's final
                        # values (passed in by the caller) for every call in this tier.
                        signals.progress(fine_analyzed, fine_total, len(coarse_windows), total)
                signals.beat("coarse", len(coarse_windows), total)
                signals.beat("coarse_work", (position + 1) * work_per_chunk, work_total)
                _record_chunk_peak_rss("coarse")
                telemetry.add("phaze.analysis.chunks", 1, tier="coarse")
    return coarse_windows, total


def analyze_file(
    file_path: str,
    models_dir: str,
    *,
    fine_window_sec: int = _DEFAULT_FINE_WINDOW_SEC,
    coarse_window_sec: int = _DEFAULT_COARSE_WINDOW_SEC,
    fine_min_sec: int = _DEFAULT_FINE_MIN_SEC,
    progress_cb: Callable[[int, int, int, int], None] | None = None,
    heartbeat_cb: Callable[[str, int, int], None] | None = None,
    include_grids: bool = False,
    include_embeddings: bool = False,
) -> dict[str, Any]:
    """Analyze a single audio file via essentia as a two-tier time-series.

    The main synchronous function called from ``run_in_process_pool``. Instead of
    decoding the whole file into one buffer (the latent OOM) and feeding long
    audio to ``RhythmExtractor2013`` (the ``OnsetDetectionGlobal`` overflow), it
    analyzes the file as a set of short windows (windowed-analysis strategy) so no
    essentia algorithm ever sees more than one window. Since phaze-5lop those windows
    come off ONE streaming decode pass per tier (:func:`_decode_windows`) instead of one
    non-seeking ``EasyLoader`` call per window: same windows, byte-identical PCM, but
    the file is decoded and resampled twice per analysis rather than 80-90 times.

    Two passes:
      * FINE (44.1 kHz): ``RhythmExtractor2013`` + ``KeyExtractor`` per
        ``fine_window_sec`` window; trailing windows shorter than
        ``fine_min_sec`` are dropped (except window 0).
      * COARSE (16 kHz): the 12 selected TF models per ``coarse_window_sec`` window
        (34 with the ensemble rollback setting);
        every window with audio is analyzed (no minimum-length floor).

    **Coverage is EXHAUSTIVE (phaze-w55w1 / ADR-0007 (windowed analysis) §7).** Every natural window of both
    tiers is analyzed, on files of every length; there is no cap, no even stride, and no
    "sampled" result. What bounds per-file memory instead is CHUNKING: each tier is decoded
    and analyzed :data:`_FINE_CHUNK_WINDOWS` / :data:`_COARSE_CHUNK_WINDOWS` windows at a
    time, so peak PCM residency is ~317 MB (fine) / ~345 MB (coarse) regardless of duration
    — the same per-tier figures the capped implementation was measured at. See the D-07
    decision record above :data:`_FINE_CHUNK_WINDOWS` for why those numbers, and what the
    chunking costs.

    Each pass holds only its own current chunk and nothing of the other's, deliberately.
    COARSE (phaze-15sw) holds a whole chunk's 16 kHz windows at once because its inference is
    model-major: one ``TensorflowPredict*`` graph is built, run across every window of the
    chunk, and released before the next is built. That trades ~345 MB of PCM for the ~4 GiB
    of co-resident TF graphs the window-major loop used to hold (phaze-esut / phaze-7i0k).
    FINE holds its 44.1 kHz chunk the same way because a single decode pass per chunk is what
    makes the tier fast (phaze-5lop) — and that transient is released, and its pages returned
    to the OS, BEFORE the coarse pass runs, so the two never stack. **The passes run in
    sequence, never fanned off one shared decode: sharing is only 5.3% faster and holds
    +0.364 GiB, because the tiers' resamplers differ and so the expensive stage cannot be
    shared at all (phaze-rc1q §8).**

    Per-window failures are logged and skipped — one bad window never fails the
    file. The one floor (phaze-zibn): if EVERY window fails in BOTH passes while
    the natural window count was non-zero, :class:`AnalysisDecodeError` is raised
    instead of returning an empty success — total decode failure is a file-level
    failure, not a completed analysis. Window sizes default to the
    ``AgentSettings`` defaults (30/180/15) and may be overridden by the agent
    worker.

    Returns a dict with the representative aggregates
    (``bpm``/``musical_key``/``mood``/``style``/``danceability``/``features``)
    PLUS ``windows``: a flat list of fine + coarse window dicts, each ready for
    ``AnalysisWindowPayload(**w)`` — PLUS four progress counts
    (``fine_windows_analyzed``/``fine_windows_total``/``coarse_windows_analyzed``/
    ``coarse_windows_total``). ``*_total`` is the natural window count and
    ``*_analyzed`` the count actually analyzed, so the two are EQUAL on a healthy file
    and differ only by per-window skips. They no longer express a coverage gap — there
    is none to express — they are the progress denominators the in-flight bar and the
    completion PUT share.

    PROG-01: an optional sync ``progress_cb(fine_analyzed, fine_total,
    coarse_analyzed, coarse_total)`` is threaded into BOTH tiers' per-window loops
    (``_analyze_fine_windows`` / ``_analyze_coarse_windows``) — a START signal per tier then a
    per-window bump. The callback emits only an ``(int, int, int, int)`` count;
    ``analyze_file`` itself does NO I/O and imports no HTTP client (the exec'd-child
    JSON-protocol boundary, ``phaze.analysis_child`` / ``services.analysis_exec``, plus the
    ``tests/shared/core/test_task_split.py`` essentia import boundary, stay intact). Transport
    + throttle are the LANE's job.

    **phaze-bp9kz widened this from fine-only.** WORK-04 deliberately scoped
    ``progress_cb`` to the fine tier alone; that scope cut is what left the coarse tier — 50.7
    to 94.69% of wall clock, duration-dependent, phaze-zaf2l §3b / phaze-bg115 — invisible on
    this channel, so the in-flight bar and the pod log both read a false 100% for the rest of
    every run. Both tiers now call ``progress_cb`` with all four counts on every bump; the
    fine pair is frozen at its final values once the coarse tier starts, and both totals are
    known and constant from the very first call (computed as pure window-geometry arithmetic
    before either tier begins), so a consumer can always tell "not done yet" from "100%"
    without a wall-clock-weighted guess at the split (see ``job_runner._make_progress_cb``'s
    combined percentage).

    **The one exception to "constant from the first call" (phaze-sx6xf).** An mp3 whose audio stops
    decoding part-way is probed at the length its file size implies, and the fine tier finds where the
    audio really ends. Its totals are then recounted over the decodable length, so the coarse tier's
    START call carries SMALLER totals than the fine tier reported, once, and they stay constant from
    there to the completion PUT. Such a result also carries ``decodable_duration_sec`` (where the
    audio ends) and ``probed_duration_sec`` (the estimate); every other file's result has neither key
    and is exactly what it was.

    phaze-w55w1 adds ``heartbeat_cb(stage, done, total)``: the same shape, but the LIVENESS
    channel rather than the UI one. Both tiers beat on it, and so do the stages between
    window completions (chunk decode, each coarse model sweep), because the supervising layer
    now decides "stuck" from ABSENCE OF PROGRESS rather than from elapsed wall clock — see
    ``services/analysis_exec.py``. It carries no I/O either; the child turns it into a
    protocol line and the parent turns that into a watchdog reset.

    ``include_grids`` (phaze-x3gak / phaze-0296l, default ``False``) adds two keys to the result:
    ``subwindows`` (the mood pooled into fixed sub-windows) and ``beat_grid`` (the one stitched
    file-relative beat grid). Off, the returned dict is byte-for-byte what it was before they
    existed -- the contract the completion PUT and the recorded equivalence tests pin. The data is
    computed either way (it is a few floats per slice and per beat); the flag only decides whether it
    travels, so the wire bead can switch it on once the control plane accepts it.

    ``include_embeddings`` (default ``False``) adds one key, ``embeddings``: the model identity plus one
    pooled 1280-d Discogs-EffNet vector per coarse window, as base64 of little-endian float16
    (:func:`~phaze.services.analysis_embeddings.embeddings_payload`). Unlike the grids it also changes
    what RUNS: the genre sweep reads both graph outputs from one session instead of the logits alone,
    which is measured to cost nothing (``analysis_embeddings``' docstring) and leaves the genre output
    bit-identical. Off, neither the path nor the returned dict changes. An embedding failure drops that
    window's embedding, or at assembly the key, and never fails the analysis.
    """
    _suppress_essentia_logging()

    # One AnalysisSignals shared by both tiers (phaze-mp0op) -- analyze_file's own signature
    # keeps the two raw callbacks unchanged (analysis_child.py passes both by keyword), and
    # builds the seam once here rather than threading progress_cb/heartbeat_cb separately.
    signals = AnalysisSignals(progress_cb, heartbeat_cb)
    with otel.span("analysis.file", {"phaze.file.path": file_path}) as file_span, tally_grid_drops(f"analysis of {file_path}"):
        return _analyze_file_traced(
            file_path,
            models_dir,
            signals,
            file_span,
            fine_window_sec=fine_window_sec,
            coarse_window_sec=coarse_window_sec,
            fine_min_sec=fine_min_sec,
            include_grids=include_grids,
            include_embeddings=include_embeddings,
        )


def _analyze_file_traced(
    file_path: str,
    models_dir: str,
    signals: AnalysisSignals,
    file_span: Any,
    *,
    fine_window_sec: int,
    coarse_window_sec: int,
    fine_min_sec: int,
    include_grids: bool = False,
    include_embeddings: bool = False,
) -> dict[str, Any]:
    """:func:`analyze_file`'s body, inside its root span (phaze-m1drf.1).

    Extracted rather than nested so ``analyze_file``'s own docstring and signature -- the
    contract every caller and the exec'd child are written against -- stay exactly as they
    were, and so the span/measurement bookkeeping does not add a level of indentation to
    every line of the pipeline it observes.

    The ``finally`` records the run even when it RAISES. An ``AnalysisDecodeError`` on a
    12-hour set still cost twelve hours of node time, and a histogram that only sees
    successes reports a throughput the operator does not have.
    """
    started = time.perf_counter()
    outcome = "error"
    total_sec = 0.0
    try:
        total_sec = _probe_duration_sec(file_path)
        file_span.set_attribute("phaze.analysis.audio_duration_sec", total_sec)

        # phaze-bp9kz: the coarse tier's natural window count is pure window-geometry
        # arithmetic (no decode) -- cheap to compute BEFORE either tier starts, so the fine
        # tier's very first progress call already carries the coarse denominator instead of
        # reporting it only once the coarse tier begins.
        coarse_total_natural = len(_iter_windows(total_sec, coarse_window_sec, 0, drop_short_trailing=False))
        # phaze-9aife: ONE report for every window of the file the decode delivered no audio for, both tiers together,
        # logged when this block exits -- so before AnalysisDecodeError when nothing decoded at all. The production case
        # is an mp3 whose stream turns undecodable minutes in while ffprobe estimates the full length from the size.
        extent = _DecodedExtent()
        with NoAudioRuns(file_path, log) as no_audio:
            fine_windows, fine_total = _analyze_fine_windows(
                file_path,
                total_sec,
                fine_window_sec,
                fine_min_sec,
                signals=signals,
                coarse_total=coarse_total_natural,
                beats=include_grids,
                no_audio=no_audio,
                extent=extent,
            )
            # phaze-sx6xf: an mp3 whose audio stops part-way is probed at the length its size implies. Once the fine tier
            # has found where the audio really ends, the file is counted -- and the coarse tier run -- over THAT length,
            # so it reads as complete over its real audio instead of as mostly failed, and the dead tail is not decoded
            # a second time. The coarse tier's START progress then carries the corrected totals of both tiers.
            decodable_sec = extent.decodable_sec(total_sec, fine_total)
            if decodable_sec is not None:
                log.warning(
                    "audio of %s ends at %.1f s of a probed %.1f s; counting its windows over the audio that decodes",
                    file_path,
                    decodable_sec,
                    total_sec,
                )
                file_span.set_attribute("phaze.analysis.decodable_duration_sec", decodable_sec)
                fine_windows, fine_total = _clip_fine_to_decodable(fine_windows, decodable_sec, fine_window_sec, fine_min_sec)
            coarse_windows, coarse_total = _analyze_coarse_windows(
                file_path,
                total_sec if decodable_sec is None else decodable_sec,
                coarse_window_sec,
                models_dir,
                signals=signals,
                fine_analyzed=len(fine_windows),
                fine_total=fine_total,
                include_embeddings=include_embeddings,
                no_audio=no_audio,
            )
        result = _assemble_analysis_result(
            file_path, fine_windows, fine_total, coarse_windows, coarse_total, include_grids=include_grids, include_embeddings=include_embeddings
        )
        if decodable_sec is not None:
            # Both figures, so neither is silently replaced: the stored metadata.duration keeps the estimate, and the
            # completion PUT carries the decodable length to analysis.decodable_duration_sec (migration 101).
            result["decodable_duration_sec"] = decodable_sec
            result["probed_duration_sec"] = total_sec
        outcome = "ok"
    finally:
        telemetry.record("phaze.analysis.run.duration", time.perf_counter() - started, outcome=outcome)
        # Audio-seconds admitted. Divided by wall clock this is the audio-hours-per-wall-hour
        # figure phaze-zaf2l derived by joining analysis_completed_at to metadata.duration by
        # hand over a 7-day window -- 2.7183 there, and continuously available here.
        telemetry.add("phaze.analysis.audio.duration", total_sec, outcome=outcome)
    if file_span.is_recording():
        file_span.set_attributes(
            {
                "phaze.analysis.fine_windows_analyzed": result["fine_windows_analyzed"],
                "phaze.analysis.fine_windows_total": result["fine_windows_total"],
                "phaze.analysis.coarse_windows_analyzed": result["coarse_windows_analyzed"],
                "phaze.analysis.coarse_windows_total": result["coarse_windows_total"],
            }
        )
    return result


def _subwindow_payloads(coarse_windows: list[CoarseWindow]) -> list[dict[str, Any]]:
    """One dict per sub-window slice of every coarse window that carries pooled mood (phaze-x3gak).

    ``mood_scores`` is positional in ``MOOD_ORDER`` and ``None`` for a slice holding no patch centre
    (docs/design/0026-subwindow-mood-and-beat-grid.md section 2). A window without pooled mood contributes no rows at all.
    """
    rows: list[dict[str, Any]] = []
    for window in coarse_windows:
        if not window.subwindow_moods:
            continue
        for (sub_index, sub_start, sub_end), mood in zip(iter_subwindows(window.start_sec, window.end_sec), window.subwindow_moods, strict=True):
            rows.append(
                {
                    "window_index": window.window_index,
                    "sub_index": sub_index,
                    "start_sec": sub_start,
                    "end_sec": sub_end,
                    "mood_scores": list(mood) if mood is not None else None,
                }
            )
    return rows


def _beat_grid_payload(fine_windows: list[FineWindow]) -> dict[str, Any]:
    """The file's one stitched beat grid, at stored (float32) precision (phaze-0296l).

    Positions are rounded BEFORE stitching, so "strictly ascending" and "no duplicate at the seam"
    are judged on the values that will actually be stored. Silent or failed windows add no beats and
    are left as recorded gaps, never interpolated, and so does a low-confidence window whose ticks do not
    agree with a kept neighbour (:func:`~phaze.services.beat_grid.select_window_beats`, phaze-0xijg).
    """
    ordered = sorted(fine_windows, key=lambda w: w.start_sec)
    selected = select_window_beats(
        [
            WindowTicks(
                w.window_index, w.start_sec, w.end_sec, tuple(to_stored_precision(beat) for beat in w.beats), w.beat_confidence, w.beat_audible
            )
            for w in ordered
        ]
    )
    # The join works on the SELECTED windows: an unselected (gapped) neighbour is empty here, which keeps the hard cut.
    own = [list(ticks) for ticks in selected]
    lead = [[to_stored_precision(beat) for beat in window.lead_beats] for window in ordered]
    for i in range(len(ordered) - 1):
        # Only windows that touch: a missing window between two leaves a real gap that no join may bridge.
        if ordered[i + 1].window_index == ordered[i].window_index + 1:
            own[i], own[i + 1] = join_seam(own[i], lead[i + 1], own[i + 1], ordered[i].end_sec)
    stitched = stitch_beat_grid(own)
    return {
        "beats": stored_beat_grid(stitched.beats),
        "gaps": [[to_stored_precision(start), to_stored_precision(end)] for start, end in stitched.gaps],
    }


def _assemble_analysis_result(
    file_path: str,
    fine_windows: list[FineWindow],
    fine_total: int,
    coarse_windows: list[CoarseWindow],
    coarse_total: int,
    *,
    include_grids: bool = False,
    include_embeddings: bool = False,
) -> dict[str, Any]:
    """The zibn floor plus the returned aggregate dict, unchanged. See :func:`analyze_file`."""

    # phaze-zibn: per-window failure isolation must not mask TOTAL decode failure. If the
    # file naturally had windows to analyze but every single one failed in BOTH passes, the
    # audio stream is undecodable (e.g. a valid header over a truncated/corrupt payload) --
    # raise so the callers route it to their terminal failure handling instead of recording
    # an empty all-None result as a completed analysis. A partial failure (>=1 window
    # analyzed in either pass) remains a genuine partial success.
    if not fine_windows and not coarse_windows and (fine_total > 0 or coarse_total > 0):
        msg = f"all analysis windows failed to decode ({fine_total} fine + {coarse_total} coarse natural windows, 0 analyzed): {file_path}"
        raise AnalysisDecodeError(msg)

    windows: list[dict[str, Any]] = [w.as_payload_dict() for w in fine_windows]
    windows.extend(w.as_payload_dict() for w in coarse_windows)

    # phaze-7qfd: log the job's peak RSS once the memory-dominant work is done, so the
    # floor is a routine observable instead of something reconstructed from OOM forensics.
    # See _log_job_peak_rss's docstring for what this does and does not measure post-15sw.
    _log_job_peak_rss()

    result: dict[str, Any] = {
        "bpm": aggregate_bpm(fine_windows),
        "musical_key": aggregate_key(fine_windows),
        "mood": aggregate_dominant(coarse_windows, "mood"),
        "style": aggregate_dominant(coarse_windows, "style"),
        "danceability": aggregate_danceability(coarse_windows),
        "features": _representative_features(coarse_windows),
        "windows": windows,
        "fine_windows_analyzed": len(fine_windows),
        "fine_windows_total": fine_total,
        "coarse_windows_analyzed": len(coarse_windows),
        "coarse_windows_total": coarse_total,
    }
    if include_grids:
        # Each grid in its own scope (phaze-7hcgn.5): a grid that cannot be assembled is left OUT of the result, which
        # the writer reads as "this run produced none" -- the windows and aggregates above are already complete.
        for key, build in (("subwindows", lambda: _subwindow_payloads(coarse_windows)), ("beat_grid", lambda: _beat_grid_payload(fine_windows))):
            try:
                result[key] = build()
            except Exception:
                record_grid_drop("assembly", f"the file's {key}", exc_info=True)
    if include_embeddings:
        # Its own scope, like each grid: an embeddings key that cannot be built is left OUT, and everything above stands.
        try:
            result["embeddings"] = embeddings_payload({w.window_index: w.embedding for w in coarse_windows if w.embedding is not None})
        except Exception:
            record_embedding_drop("assembly", "the file's embeddings", exc_info=True)
    return result
