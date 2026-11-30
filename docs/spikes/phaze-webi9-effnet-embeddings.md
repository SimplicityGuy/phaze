# Spike: can the deployed EffNet graph yield per-window embeddings, and at what cost?

- **Bead:** `phaze-webi9` (molecule `phaze-vizce`; sibling `phaze-cmsr0` sized storage assuming the answer below)
- **Date:** 2026-11-11
- **Tree:** branch `wt/bead/issue/phaze-webi9`, forked at `4df6ec3b`
- **Status:** investigation only. No product code, migration, compose, CI or `pyproject.toml` change. Every script lived in the session scratchpad and is reproduced in outline below.
- **Builds on:** `docs/spikes/phaze-ytgo.2-essentia-embeddings.md` (E1 and E2 already identified the output node and a coarse-window cost on real audio). This record does not repeat its real-audio measurements. It adds what that spike left open for the vector-per-window decision: the exact output contract (dtype, shape, wrapper behaviour), a clean per-archive-hour cost, run-to-run stability, and the chunk-bounded memory question.

## Question

Does the deployed `discogs-effnet-bs64-1` graph expose a per-window embedding through the essentia wrapper phaze already uses? What are its output name, dimension and dtype? What does reading it add in time and memory per window and per archive-hour, and can it be read inside the existing chunked pass without breaking the D-07/D-09 chunk-bounded peak RSS?

## Method

**Environment (what was actually run).** Apple Silicon Mac (`arm64`, Darwin), the repo's own `.venv`: Python 3.14, `essentia-tensorflow 2.1b6.dev1438` (the version `pyproject.toml` pins), numpy 2.5.4, the real `discogs-effnet-bs64-1.pb` and its `.json` sidecar from the project's model set. **Not run: the amd64 app image and the arm64 agent image.** See "Limits" and the requests at the end.

**Audio.** Seeded synthetic noise (`numpy.random.default_rng(0)` / `(42)`, Gaussian, sigma 0.1, 16 kHz mono float32). No archive audio and no archive identifiers. The graph's cost does not depend on content (fixed-shape convolutions), so noise is a fair input for **cost**; it is not for similarity quality, which this spike does not claim anything about.

**Host.** Shared and heavily loaded. Load average read by `uptime` just before and after each group of runs: **53 to 92 (first inspection), 171 to 229 (timing runs), 22 (after)**. `memory_pressure` showed 35 to 38% free throughout. All model runs used `nice -n 10`, were serial, and used 3 to 4 windows. **Every wall-clock figure is therefore pessimistic and unrepeatable.** CPU time (`time.process_time`) is reported next to wall time because it is less sensitive to scheduling, but it still inflates under oversubscription. Treat the added-cost *ratio* between arms, measured back to back, as the result, not the absolute seconds.

**Arms** (each in a fresh process, `batchSize=64` as in `_construct_classifier`):

| arm | what it does | wrapper(s) built |
|---|---|---|
| `logits` | today's pass: `TensorflowPredictEffnetDiscogs(output="PartitionedCall:0")` | 1 |
| `emb` | the same wrapper with `output="PartitionedCall:1"` | 1 |
| `both2pass` | both wrappers built, each called on the same window, mean-pooled per window | 2 |

Each arm ran over **3 windows of 180 s** (the coarse tier), in a loop of 3 repetitions interleaved arm by arm so that drift in load hits all arms alike, after one earlier 4-window pass. The pooled per-window vector is `np.mean(patches, axis=0)` as `_predict_single` already does for the logits.

## Evidence

### E1. The output contract

The model's own sidecar declares it (as `phaze-ytgo.2` E1 recorded):

```console
$ python -c "import json; print(json.load(open('discogs-effnet-bs64-1.json'))['schema'])"
{'inputs':  [{'name': 'serving_default_melspectrogram', 'type': 'float', 'shape': [64, 128, 96]}],
 'outputs': [{'name': 'PartitionedCall:0', 'type': 'float', 'shape': [64, 400],  'op': 'Sigmoid', 'output_purpose': 'predictions'},
             {'name': 'PartitionedCall:1', 'type': 'float', 'shape': [64, 1280], 'op': 'Flatten', 'output_purpose': 'embeddings'}]}
```

Observed on the installed essentia, 30 s of seeded noise (`uv run python -I inspect.py`):

```console
PartitionedCall:0 <class 'numpy.ndarray'> (29, 400)  float32
PartitionedCall:1 <class 'numpy.ndarray'> (29, 1280) float32
```

And on a 180 s window the wrapper returned `(180, 400)` and `(180, 1280)`, **float32**, one row per patch (about 1 patch per second of audio; 29 patches per 30 s, 180 per 180 s). Pooling with `np.mean(axis=0)` gives one **1280-d float32** vector per window. So:

| | |
|---|---|
| output node | `PartitionedCall:1` (`Flatten`, `output_purpose: embeddings`) |
| dimension | **1280** |
| dtype | **float32** |
| selected by | the wrapper's `output` parameter, a single string |

### E2. One wrapper returns one output; the list form is rejected

```console
$ es.TensorflowPredictEffnetDiscogs(graphFilename=p, output=["PartitionedCall:0","PartitionedCall:1"])
TypeError: Error cannot convert parameter VECTOR_STRING to STRING
```

So the wrapper cannot return both nodes in one call. The two ways to read the embedding are a **second wrapper pass** (measured below) or the low-level `TensorflowPredict`, which does accept `outputs=[...]` and **constructed fine with both nodes** here.

**I could not run the low-level route to completion, and this is not a finding against it.** Feeding it a patch tensor built by hand (`TensorflowInputMusiCNN` frames, 128-frame patches at hop 62, which reproduced the wrapper's patch count: 1874 mel frames, 29 patches) failed in the graph with `The first dimension of paddings must be the rank of inputs[4,2] [64,1,1,128,96]` for `[N,1,128,96]` input and with `[1,1,29,128,96]` for `[1,N,128,96]` input: the pool path adds an axis that the graph's rank-3 placeholder does not expect, and `Pool.set` refuses a 3-D array outright. `phaze-ytgo.2` E2 reports that same call returning predictions and embeddings from one session with a cost indistinguishable from predictions alone (0.404 s vs 0.398 s), but with a hand-built front-end that differed from the wrapper by up to 0.34 in absolute element value. **Not reproduced in this spike; I am citing it, not confirming it.** What this spike adds is that the input plumbing is the hard part of that route, and that the wrapper cannot be asked for both outputs.

### E3. Added cost, same windows, back to back

Three repetitions, 3 windows of 180 s each, fresh process per arm, interleaved. "wall" and "cpu" are per 180 s window. Load 171 to 229 for these runs.

| arm | wall / window (s), 3 reps | cpu / window (s), 3 reps | peak RSS at end (MiB), 3 reps | graph build (s) |
|---|---|---|---|---|
| `logits` (today) | 1.86, 1.90, 1.70 | 2.92, 3.08, 3.14 | 1402, 1354, 1203 | 0.03 to 0.05 |
| `emb` | 1.74, 1.90, 1.79 | 2.99, 2.98, 3.20 | 1327, 1223, 1121 | 0.03 to 0.10 |
| `both2pass` | 3.70, 2.91, 3.38 | 5.76, 5.88, 6.13 | 1307, 1247, 1212 | 0.07 to 0.12 |

An earlier 4-window pass at load 214 to 228 agreed (wall 1.44 / 2.00 / 3.81 s). Read-out:

- **Reading the embedding instead of the logits costs the same** (cpu 3.06 vs 3.05 s mean). The output node is a `Flatten` *before* the classification head, so nothing extra is computed.
- **Reading it in addition costs one more full effnet pass**: `both2pass` is **1.9x** the single arm in cpu (5.92 vs 3.05 s mean) and 1.5 to 2.0x in wall (against `logits`, repetition by repetition: 3.70 / 1.86 = 1.99, 2.91 / 1.90 = 1.53, 3.38 / 1.70 = 1.99). A second wrapper re-runs the mel front-end and the whole network; essentia keeps no shared state between wrappers.
- **Graph construction is negligible**: 0.03 to 0.12 s, against 1.7 to 3.7 s of inference per 180 s window.

**Peak RSS shows no systematic difference between arms.** The three arms span 1.09 to 1.37 GiB (1121 to 1402 MiB / 1024) and the spread *within* an arm (1203 to 1402 MiB for `logits`) is larger than the spread *between* arms. The process baseline before any graph is 0.30 to 0.35 GiB (309 to 361 MiB across these runs and the earlier 4-window pass, from the recorded run output, / 1024). The one thing that differs is the returned array, `(180, 1280)` float32 = 0.92 MB against `(180, 400)` = 0.29 MB per window, which is below the noise. Under this load a difference of a few MiB cannot be measured, and none was seen above noise.

### E4. Per archive-hour and for the archive

Coarse tier is 20 windows of 180 s per audio hour (`docs/spikes/phaze-cmsr0-embedding-storage.md`). From E3, one effnet pass costs about **3.0 cpu-s per 180 s window**, so about **61 cpu-s per audio hour** per effnet pass, measured at heavy load.

| | per audio hour | archive (121,572.3 h) |
|---|---|---|
| `emb` replacing `logits` | +0 | +0 |
| `emb` **in addition** (second wrapper pass) | **about +61 cpu-s** (about +30 s wall at the measured mean wall rates: `both2pass` (3.70 + 2.91 + 3.38) / 3 = 3.33 s, `logits` (1.86 + 1.90 + 1.70) / 3 = 1.82 s, 20 x (3.33 - 1.82) = 30.2 s) | about **+7.4 M cpu-s, about 2,060 cpu-hours** |

The same per-audio-hour figure is expected for the fine tier (120 windows of 30 s per hour at about 29 patches each is the same patch count per hour as the coarse tier), **linear in patches by construction, not measured here**.

**Relative to phaze's whole coarse pass** the added pass is small because effnet is one model among many. `phaze-ytgo.2` E2 measured +1.61% on a 34-model baseline (0.77 s on 47.86 s median, real audio). `src/phaze/services/analysis.py` documents 12 active models by default (34 in rollback mode), so against the default configuration the share is larger, in the region of 12/34 of that baseline, **about +4.5%, which is derived arithmetic and not a measurement**. The number that settles it is production's per-model inference time (request 2 below).

### E5. Is the per-window vector stable run to run?

The SHA-256 of the pooled float32 vectors over the 3 windows, in 3 separate processes per arm:

| arm | hash (3 processes) |
|---|---|
| `logits` | `663f3c3bc9447a37` x3 |
| `emb` | `df842265dfab84b7` x3 |
| `both2pass` | `e1aadb2d312e2d7f` x3 |

**Bit-identical across processes** on this host and graph (same audio, same wrapper, same arch). Same audio in, same vector out. **Not claimed:** equality across arm64 and amd64, or across different essentia builds. A vector stored on one image and queried against another needs its own check (request 1).

### E6. Memory: can it be read in the same chunked pass?

What stays alive per window is the pooled vector: `np.mean(...)` returns a **new** 1280 x 4 B = **5,120 B** array, not a view of TF memory. Per coarse chunk of 30 windows that is **150 KiB**; the longest file recorded in `CLAUDE.md` (12 h) has 241 coarse windows, **1.2 MiB**, and about **7 MiB** at the fine tier. That is duration-linear in the *result*, which is expected and tiny, and is not the duration-linear growth in *peak RSS* the D-07/D-09 invariants forbid.

What would break the invariants is not the vector but the second graph:

- **A second wrapper resident at the same time** as the logits wrapper breaks the one-graph-resident rule `_release_classifier` enforces (`phaze-15sw`: 34 co-resident graphs were 3.75 GiB against 0.26 GiB released). One effnet graph is a small 18 MB `.pb`, but the rule is about not letting this grow.
- **A wrapper whose network is not disconnected and collected** would repeat D-09 (about 5 MiB retained per window branch).

The shape that obeys both: **sweep effnet twice, model-major, one graph at a time**: build the logits wrapper, sweep every window of the chunk, release, build the `emb` wrapper, sweep, release. That is how `_sweep_one_model` already treats each of the 12 models, with the embedding sweep as one more entry in the set. Build cost is 0.03 to 0.12 s per chunk (E3).

**What this spike did not measure, stated plainly.** The RSS figures above are for direct wrapper calls on 3 windows, **not** for `analyze_file`'s real chunk loop over a multi-hour file. The claim that the peak stays chunk-bounded rests on E3 (no RSS difference between the arms) and on E6's accounting of what is retained, not on a long-file run. The two tests that hold D-09 (`test_repeated_gated_chunk_decodes_do_not_grow_peak_rss`, `test_the_chunk_decode_leaves_no_connected_network_behind`) need a real essentia and are where the implementing bead should prove it.

### Limits

- **Neither deployment image was run.** The brief asks for the output node, dimension and dtype as observed on the amd64 app image and the arm64 agent image. This host is Apple Silicon with a local daemon that is not the production target; an attempt to run the amd64 wheel in an emulated container failed because the container runtime went down under load (`error waiting for container: unexpected EOF`, then the daemon socket was gone), and this seat does not restart shared services. The output node, dimension and dtype are properties of the `.pb` and of the wrapper's source, so they are very unlikely to differ, but **"very unlikely" is not the observation the acceptance criterion asks for.** It is listed below as the first request.
- The agent image is Python 3.13 with a source-built essentia against a different FFmpeg line (`CLAUDE.md`, "The pins that are load-bearing"): the arm64 build is exactly where a wrapper difference would hide.
- Absolute timings were taken at load 171 to 229 and are not comparable with `phaze-ytgo.2`'s.

## Verdict

**GO**, with the two stated gaps (image observation, long-file RSS) owed before the implementing bead lands.

The deployed graph yields a **1280-d float32 per-patch embedding at `PartitionedCall:1`**, readable through the same wrapper class phaze already uses, selected by a single string parameter. Pooling gives a bit-stable per-window vector. Reading it costs **one extra effnet pass per window** (1.9x the effnet cost, +61 cpu-s per audio hour at load, +7.4 M cpu-s across the archive), with no measurable peak-RSS difference and 5 KiB of retained result per window. `phaze-cmsr0`'s 1280-d assumption holds on this host.

## Recommendation

1. **Plan on the second-pass shape**: a second effnet sweep, model-major, one graph resident at a time, mean-pooled to a 1280-d float32 vector per window and persisted at that dtype (`phaze-cmsr0` decides float16 for storage). It needs no reimplementation of the front-end and no change to how phaze calls essentia.
2. **Do not replace the logits pass** unless the embedding sweep also feeds the classifier head some other way; the genre output is `PartitionedCall:0` and is a separate node.
3. **The fused low-level route is the only way to make it near-free** (`phaze-ytgo.2` E2) and is worth a separate small spike **only if** request 2 shows the +61 cpu-s per audio hour matters against the production pass. This spike found its input plumbing is the obstacle (E2), not its cost.
4. The implementing bead must carry a blast-radius statement (`CLAUDE.md`, rule 4): this changes the coarse-tier path for every file with a duration, **101,000 files, 121,572.3 h**, and the two D-09 tests plus a long-file peak-RSS run are its `T`.
5. **Generalised lesson (rule 5):** an *independent output node of an already-running graph* is a cheap thing to ask for and an expensive thing to ask for **twice**, because essentia wrappers share nothing. Cost questions of the form "can I also read X from the model I already run" should measure the second-wrapper arm first. This is written here only; it is not a general product rule.

## Requests (production access and images belong to the dispatcher)

1. **On the amd64 app image and the arm64 agent image**, run the following and paste the output. It is the acceptance criterion's evidence and it also tests cross-arch determinism (compare the `sha` between images):

   ```console
   python - <<'PY'
   import platform, hashlib, numpy as np, essentia, essentia.standard as es
   p = "<models>/discogs-effnet-bs64-1.pb"
   a = (np.random.default_rng(0).standard_normal(16000 * 30) * 0.1).astype(np.float32)
   print(platform.machine(), essentia.__version__, np.__version__)
   for o in ("PartitionedCall:0", "PartitionedCall:1"):
       r = es.TensorflowPredictEffnetDiscogs(graphFilename=p, output=o)(a)
       print(o, r.shape, r.dtype)
   r = es.TensorflowPredictEffnetDiscogs(graphFilename=p, output="PartitionedCall:1")(a)
   print("sha", hashlib.sha256(np.mean(r, axis=0).astype(np.float32).tobytes()).hexdigest()[:16])
   PY
   ```

   On this host (arm64 Darwin, `essentia 2.1-beta6-dev`) the same script prints `(29, 400) float32`, `(29, 1280) float32` and `sha 8fe61082da560008`. A different `sha` on either image means vectors are not portable across them.

2. **Production, read-only:** the per-model share of today's coarse pass, from the existing `phaze.analysis.model.inference.duration` histogram, by `classifier_type`: the median and p95 for `effnet_discogs` against the sum over all active models, per 180 s window, with the number of active models. That turns E4's derived +4.5% into a measured one.
