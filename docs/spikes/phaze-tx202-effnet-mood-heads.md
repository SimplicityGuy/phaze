# Spike: would EffNet-based mood classifiers replace the 33 mood graphs acceptably?

- **Bead:** `phaze-tx202` (molecule `phaze-vizce`; siblings `phaze-webi9` EffNet embeddings, `phaze-cmsr0` embedding storage)
- **Date:** 2026-11-11
- **Status:** investigation only. No product code, migration, compose, CI or `pyproject.toml` change. Every script lived in the session scratchpad and is described in outline below.
- **Builds on:** `docs/spikes/phaze-webi9-effnet-embeddings.md` (the 1280-d embedding is `PartitionedCall:1`; a second pass costs about 2,060 cpu-hours over the archive) and `docs/spikes/phaze-cmsr0-embedding-storage.md`.

## Question

phaze scores every coarse window with 11 characteristic model sets (`MOOD_ORDER` in `services/set_projection.py`:
seven moods, then danceability, gender, tonality, voice/instrumental). Two baselines exist:

| baseline | what runs | graphs |
|---|---|---|
| **default** (`PHAZE_ANALYSIS_MODEL_VARIANTS` unset or `msd`) | one `musicnn_msd` graph per set | **11** |
| **rollback** (`PHAZE_ANALYSIS_MODEL_VARIANTS=all`) | musicnn-msd, musicnn-mtt and VGGish per set | **33** |

essentia also publishes 11 small classification heads trained on the Discogs-EffNet embedding, one per set. Would
replacing the graphs with **one EffNet embedding pass plus those 11 heads** (a) save time and memory, and (b) keep
the 11 scores, the dominant mood and the energy scalar close enough to be acceptable?

"The 33 mood graphs" in the bead title is the rollback ensemble. The shipped default is the 11-graph baseline, so
both are priced.

## Method

**Environment (what was actually run).** Apple Silicon Mac (`arm64`, Darwin), the repo's `.venv`: Python 3.14,
`essentia-tensorflow 2.1b6.dev1438`, the real production graph files from the operator's model set (33 old graphs,
`discogs-effnet-bs64-1`) plus the 11 `*-discogs-effnet-1` heads downloaded from the essentia models site into the
session scratchpad. **Not run: the amd64 app image, the arm64 agent image, any production node.**

**Audio: synthetic only, never archive audio.** 24 seeded clips (`numpy.random.default_rng(seed)`, seeds 1001 to
1024), 180 s each (one coarse window), 16 kHz mono float32, stratified as 4 tempos (70, 100, 128, 160 BPM) x 3
brightness levels (dark, mid, bright low-pass plus air noise) x 2 layer mixes (detuned chord pad alone; pad plus kick,
off-beat hats and a bass line). Sampling query: none; there is no archive population here. That is the central
limit, stated again below.

**Arms** (each its own process, serial, `nice -n 10`, all 24 windows in one model-major sweep):

| arm | what it does |
|---|---|
| **A-all33** | the real `analysis._run_model_sets_over_windows` with `PHAZE_ANALYSIS_MODEL_VARIANTS=all` (33 graphs + the genre EffNet pass) |
| **A-msd11** | the same function with the default `msd` (11 graphs + the genre pass) |
| **B** | one `TensorflowPredictEffnetDiscogs(output="PartitionedCall:1", batchSize=64)` sweep over all windows, then 11 `TensorflowPredict2D` head sweeps (one graph resident at a time) over the cached embeddings, each head's patch outputs mean-pooled as `_predict_single` does |

Arms A call phaze's own code (rule 3: the real consumer). Arm B's scores go through the same
`positive_class_vector`, `derive_mood` and `energy` functions as arm A's, so differences are the models, not the
reduction. Energy is computed with `bpm_z = 0` (BPM is model-independent), so it measures only the model-driven part.

**Host.** Shared, Apple Silicon. Load average read by `uptime` at each run boundary:

| run | start | end | elapsed |
|---|---|---|---|
| B | 7.59 | 8.41 | 31 s |
| A-msd11 | 8.41 | 20.29 | 581 s |
| A-all33 | 20.29 | 11.02 | 1,818 s (peak sample seen 22.9; never above 23) |

**Wall clock is not comparable between arms: the load differed.** CPU seconds (`time.process_time`) are less
load-sensitive and are reported next to wall time; they still inflate under oversubscription, so read the *ratios*
between arms, not the absolutes. One arm is 31 s against 581 s of wall clock at different loads, so cpu is the primary
cost figure below.

## Licences

| Model family | Count | Licence as stated | Source |
|---|---|---|---|
| musicnn and VGGish classifier graphs phaze uses today | 33 | CC BY-NC-SA 4.0 | essentia models page (below) |
| `*-discogs-effnet-1` classification heads | 11 | CC BY-NC-SA 4.0 | same |
| `discogs-effnet-bs64-1` embedding graph | 1 | CC BY-NC-SA 4.0 | same |

The essentia models page (`https://essentia.upf.edu/models.html`, fetched 2026-11-11) states: "All the models created
by the MTG are licensed under CC BY-NC-SA 4.0 and are also available under proprietary license upon request." The
`.json` sidecars of all 11 heads carry no licence field, and the page does not call out the VGGish base separately.
**Licence does not differentiate the options**: every model in both arms carries the same statement. Whether NC-SA
terms are acceptable for phaze is left open here; this spike does not judge it.

## Evidence

### E1. Coverage: every one of the 11 sets has an EffNet head

All 11 heads exist and loaded: `mood_acoustic`, `mood_electronic`, `mood_aggressive`, `mood_relaxed`, `mood_happy`,
`mood_sad`, `mood_party`, `danceability`, `gender`, `tonal_atonal` (phaze's `tonality`), `voice_instrumental`. All use
`TensorflowPredict2D` on a `[1280]` input (`model/Placeholder`) and a `model/Softmax` output, and each is a
two-class head. Class labels follow the same `non_` / `not_` convention that `_positive_class_prediction` selects by
label, so the by-label positive-class reduction applies unchanged. Published 5-fold accuracies (sidecar `metrics`): 0.87
(`mood_happy`) to 0.98 (`mood_aggressive`), gender 85.6%. The heads are sized 514 KB each, against 3.2 MB per musicnn
graph and 289 MB per VGGish graph.

### E2. Agreement of the 11 scores (n = 24 windows)

Pearson and Spearman across the 24 clips, per score, EffNet heads against each baseline.
"Base self" is today's default against today's rollback on the same clips, which is what "how much do the scores
move when the model set changes at all" looks like for configurations phaze already ships.

| score | mean all33 | mean msd11 | mean EffNet | Pearson vs all33 | Spearman vs all33 | Pearson vs msd11 | Spearman vs msd11 | Pearson msd11 vs all33 (base self) | sd EffNet |
|---|---|---|---|---|---|---|---|---|---|
| mood_acoustic | 0.513 | 0.800 | 0.031 | 0.42 | 0.43 | 0.34 | 0.32 | 0.89 | 0.017 |
| mood_electronic | 0.748 | 0.677 | 0.991 | 0.35 | 0.51 | 0.10 | 0.24 | 0.90 | 0.006 |
| mood_aggressive | 0.074 | 0.160 | 0.083 | 0.39 | 0.35 | 0.40 | 0.44 | 0.81 | 0.091 |
| mood_relaxed | 0.905 | 0.875 | 0.869 | 0.80 | 0.67 | 0.75 | 0.62 | 0.89 | 0.099 |
| mood_happy | 0.080 | 0.133 | 0.061 | 0.47 | 0.70 | 0.52 | 0.68 | 0.91 | 0.048 |
| mood_sad | 0.761 | 0.889 | 0.182 | 0.79 | 0.75 | 0.82 | 0.72 | 0.93 | 0.048 |
| mood_party | 0.114 | 0.053 | 0.442 | 0.59 | 0.61 | 0.53 | 0.72 | 0.91 | 0.235 |
| danceability | 0.581 | 0.615 | 0.942 | 0.10 | 0.35 | -0.00 | 0.31 | 0.95 | 0.045 |
| gender | 0.622 | 0.471 | 0.860 | 0.36 | 0.28 | 0.57 | 0.52 | 0.84 | 0.070 |
| tonality | 0.903 | 0.994 | 0.984 | 0.47 | 0.57 | -0.38 | -0.52 | -0.75 | 0.015 |
| voice_instrumental | 0.727 | 0.727 | 0.957 | -0.07 | 0.35 | -0.14 | 0.22 | 0.98 | 0.073 |

What the table says:

- **The levels move a lot.** Mean absolute differences against the 33-graph ensemble are 0.48 (`mood_acoustic`), 0.58
  (`mood_sad`), 0.33 (`mood_party`), 0.36 (`danceability`). A consumer thresholding a score, or reading it as a
  probability, sees a different quantity.
- **Several EffNet heads saturate on this audio.** `mood_electronic` averages 0.991 with sd 0.006, `danceability`
  0.942 with sd 0.045, `tonality` 0.984, `voice_instrumental` 0.957. A head with almost no spread across 24
  different clips discriminates nothing here, so its correlation with the baseline is low by construction.
- **Today's two shipped configurations already disagree sharply on one score.** `tonality` correlates **-0.75**
  between msd11 and all33. The default and the rollback are not interchangeable on this input either.
- The strongest EffNet agreement is `mood_relaxed` (Pearson 0.80 vs all33) and `mood_sad` (0.79). Neither
  is high enough to call equivalent.

### E3. Dominant mood and energy

| comparison | dominant-mood changed | energy mean |delta| (bpm_z = 0) | energy Pearson | energy Spearman |
|---|---|---|---|---|
| EffNet vs all33 | **21 / 24 (88%)** | 0.206 (max 0.387) | 0.54 | 0.33 |
| EffNet vs msd11 | **20 / 24 (83%)** | 0.201 (max 0.387) | 0.45 | 0.32 |
| **msd11 vs all33 (today's own two configs)** | **19 / 24 (79%)** | n/a | n/a | n/a |

Dominant-mood counts over the 24 windows: all33 `relaxed` 21, `electronic` 3; msd11 `sad` 13, `acoustic` 5,
`electronic` 4, `relaxed` 2; **EffNet `electronic` 24 of 24**. Mean energy is 0.020 (all33), 0.026 (msd11) and 0.227
(EffNet).

Read-out: the EffNet heads pick `electronic` for every clip, so on this audio the dominant mood carries no
information. But **today's default also changes the dominant mood on 79% of these windows against today's rollback**,
so the 88% and 83% figures are not an excess over a stable baseline: on synthetic audio the dominant mood is not a
stable quantity under any change of model set, and these numbers cannot grade quality. Energy moves by about 0.2 on a
0..1 scale in the EffNet arm, mostly through `danceability` (0.58 to 0.94) and `mood_party` (0.11 to 0.44), which carry
weights 0.30 each in `ENERGY_WEIGHTS`.

### E4. Cost (coarse tier, 24 windows of 180 s per arm)

| arm | wall (s) | cpu (s) | cpu per window (s) | cpu of the swapped-out part (s)* | peak RSS (MiB) |
|---|---|---|---|---|---|
| A-all33 | 1,816.0 | 5,908.9 | 246.2 | 5,851.8 | **4,752** |
| A-msd11 | 579.2 | 2,125.8 | 88.6 | 2,066.6 | 1,715 |
| **B (EffNet)** | **19.7** | **69.1** | **2.88** | 69.1 | 1,637 |

\* The sweeps that arm B replaces: arm A's total minus its genre pass. The genre pass (`discogs-effnet-bs64-1`
logits, 21.9 s wall / 57.1 cpu-s in A-all33, 23.3 / 59.2 in A-msd11) runs in both baselines and stays in a
replacement, so it is excluded from the comparison. Arm B's 69.1 cpu-s is 67.7 for the one embedding pass and 1.5
for all 11 heads together (0.13 to 0.14 each).

Per-family cpu inside A-all33: `musicnn_msd` 2,090.9 (11 graphs), `musicnn_mtt` 2,087.0 (11), `vggish` 1,673.8 (11).

| | cpu per coarse window | per audio hour (20 windows) | archive, 121,572.3 h |
|---|---|---|---|
| rollback, 33 graphs | 243.8 s | 4,877 cpu-s | about **164,700 cpu-h** |
| **default, 11 graphs** | 86.1 s | 1,722 cpu-s | about **58,160 cpu-h** |
| EffNet embedding + 11 heads | 2.88 s | 57.6 cpu-s | about **1,944 cpu-h** |

So the EffNet arm is about **30x less cpu than the default** and **85x less than the rollback** on this host. These
are extrapolations of a 24-window synthetic run to 121,572.3 h and carry that uncertainty: cpu-seconds inflate under
load, and the figures are Apple Silicon, not the production amd64 image. For the coarse tier only: the model sweeps run
on coarse windows (`_analyze_coarse_windows`). **The embedding pass in arm B is the same pass `phaze-webi9` sized at
about 2,060 cpu-hours as an extra cost**, so a replacement would make the embedding that molecule wants free, not
additional.

**Memory.** Peak RSS: A-all33 4,752 MiB (starting at 704), A-msd11 1,715 MiB, B 1,637 MiB. The 33-graph peak is
driven by the VGGish sweeps. **Caveat on the memory figures:** the harness holds 24 buffers (about 276 MB of PCM) in one
call, not `analyze_file`'s chunk loop, so these are not `analyze_file` peaks and say nothing about the D-07/D-09
long-file invariants. The one fact they do show is that the 11-graph default and the EffNet arm are within 80 MiB of each
other, so memory is not a differentiator against the default; it is against the rollback.

### E5. Why this evidence cannot settle agreement

Synthetic audio exercises the signal path, not the music the classifiers were trained on. The EffNet heads were trained
on Discogs-EffNet embeddings of real tracks, and out-of-distribution input is exactly where they saturate. The 24
clips span tempo, brightness and layering but not vocals, instrumentation, genre or loudness structure. **The
per-score correlations and the 88% change rate above are not a bound on real-archive agreement in either direction.** They
show that the two model sets are different instruments on this input (levels move, several heads are flat), which is
useful for a re-backfill and threshold plan; they do not tell us whether EffNet is a better or worse mood estimator on
the archive.

## Blast-radius statement (CLAUDE.md rule 4)

This changes the coarse-tier model path, and the stored per-window `features`, `mood`, `danceability`, `mood_scores` and
`energy`, for **all 101,000 files and 121,572.3 audio hours** in the corpus (the population the dispatcher measured with a read-only query on 2026-11-11, recorded in `docs/spikes/phaze-cmsr0-embedding-storage.md`; `phaze-webi9` reuses it),
plus every derived `set_profile` projection built from them. What currently works that this could break:

1. **Stored scores change level, not just noise.** On this input `mood_sad` moves 0.76 to 0.18 and `danceability`
   0.58 to 0.94; any UI threshold, mood-river stacking, tracklist dot or set-similarity vector built on the old scales
   changes meaning. Existing rows are not re-derivable: the projection backfill (`set_projection_backfill.py`, keyed on
   `projection_version`) recomputes from stored JSONB, and the stored JSONB holds the old models' outputs. A replacement
   therefore means **re-analysing the coarse tier** or living with mixed-model rows.
2. **`derive_mood` and `energy` outputs.** `ENERGY_WEIGHTS` was tuned against the old scores.
3. **Rollback mode.** `PHAZE_ANALYSIS_MODEL_VARIANTS=all` would lose its meaning.

The tests that exercise the paths a replacement touches are `tests/shared/services/test_set_projection.py`,
`tests/shared/services/test_set_projection_writer.py`, `tests/shared/tasks/test_analysis_persist_projection.py`,
`tests/analyze/services/pipeline/test_analysis_output_equivalence.py` and `tests/analyze/services/pipeline/test_analysis.py`.
**None of them can prove a replacement still works**: they assert structure and equivalence against the old models'
outputs, so a model swap is by construction a change they would have to be rewritten for. **There is no test `T`
that proves the new scores are acceptable; that is the finding.** The only discharge is the real-audio agreement
measurement below, which has to land before any implementing bead.

## Limits

- **Synthetic audio only.** See E5. The cost result is content-independent (fixed-shape graphs); the agreement result
  is not.
- Apple Silicon, shared host, load 7.6 to 22.9; wall times not comparable across arms. Absolute cpu inflated by load.
- Neither deployment image was run. Peak RSS is from a 24-buffer harness, not `analyze_file`.
- n = 24 windows, one window per clip; correlations on n = 24 are coarse.

## Verdict

**NO-GO on the evidence available: EffNet heads are not shown to be an acceptable replacement**, for the agreement
criterion, which this spike cannot discharge on synthetic audio. This is not a finding against EffNet in principle.

- **Cost: strongly favourable and measured.** About 30x less cpu than the default (1,944 vs 58,160 cpu-h over the
  archive, derived), about 85x less than the rollback, no additional peak RSS against the default, and the 1280-d
  embedding the sibling spikes want comes with it.
- **Agreement: undetermined.** The levels move substantially, several heads are flat on this input, and today's own two
  configurations disagree by 79% on dominant mood and -0.75 on `tonality`, so the baselines themselves are not a stable
  yardstick on this audio.
- **Licence:** identical statement across both arms.

## Recommendation

1. **Do not file an implementing bead yet.** File a measurement bead whose one deliverable is the real-audio agreement
   figure below. The cost case is large enough (about 56,000 cpu-h over the archive, derived) to be worth that
   measurement.
2. **Acceptance rule, fixed before the measurement** and not tuned after: for example per-score
   Spearman, dominant-mood change rate and mean `energy` delta against the default on a stratified real sample, with
   the thresholds named up front. This spike offers no threshold; none was derived.
3. If accepted, an implementing bead owes: a re-analysis or mixed-model plan for the stored rows, a re-tuned
   `ENERGY_WEIGHTS`, the sharing of the embedding pass with the `phaze-webi9`/`phaze-cmsr0` work, the long-file peak-RSS
   test (D-07/D-09), and the rule 4 statement above with a real `T`.
4. **Generalised lesson (rule 5):** a cost win measured on synthetic audio is portable; a *quality* claim is not. A
   comparison whose two baselines disagree with each other on the same input (79% dominant-mood change between
   today's own configurations) has no stable yardstick, so any agreement spike should measure the baselines against
   each other first and report that number beside the candidate's. Written here only; not a product rule.

## Requests (production access belongs to the dispatcher)

1. **Real-audio agreement, read-only, no audio leaves the host.** On a stratified sample of coarse windows from the
   archive (stratified by `files.duration`, container and decade; say 200 windows; the sampling query and the count per
   stratum go in the reply, but no filenames, paths or identifiers), run arm A (default 11, and the 33 if the models are
   present) and arm B with the scripts outlined below and return only the aggregate tables of E2 and E3 (per-score
   Pearson and Spearman, dominant-mood change rate, energy delta, base-self row). Arm A is the real
   `analysis._run_model_sets_over_windows`; arm B is: embed with `TensorflowPredictEffnetDiscogs(output="PartitionedCall:1",
   batchSize=64)`, apply each `TensorflowPredict2D` head (input `model/Placeholder`,
   output `model/Softmax`) to the `[patches, 1280]` embedding, mean over patches, then the same
   `positive_class_vector`, `derive_mood` and `energy(bpm_z=0)` as arm A.
2. **amd64 image:** run arm B's one embedding and one head once on the amd64 app image and the arm64 agent image and
   paste the output shapes, for the same reason as `phaze-webi9`'s first request.
3. **Thresholds:** someone has to name the acceptable agreement thresholds before the measurement (Recommendation 2).
