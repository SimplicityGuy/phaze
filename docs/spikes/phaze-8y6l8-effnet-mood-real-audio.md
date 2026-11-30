# phaze-8y6l8: EffNet mood heads on real archive audio

Parent spike: `docs/spikes/phaze-tx202-effnet-mood-heads.md` (synthetic audio only, verdict NO-GO on the
evidence it could gather, with a request for this real-audio measurement). This document carries
**aggregates only**. The seven archive files appear as `<set-01>` to `<set-07>`; no paths, ids, titles or
other identifying values are recorded here.

The measurement ran on 2026-11-12. Before landing, the draft was checked against that run's recorded tool
output, and wording was corrected from that record. Nothing was re-measured.

## Question

On real archive audio, do the EffNet-Discogs mood and attribute heads reproduce the per-window scores
that the deployed MusiCNN/VGGish graphs stored in Postgres closely enough to replace them? Two parts:

1. **Control.** Do the deployed graphs, re-run today on the same windows, reproduce the stored
   `mood_scores`? If they do not, nothing measured against the stored values is interpretable.
2. **EffNet arm.** Per mood: Pearson and Spearman against the stored value, mean level shift, and
   dominant-mood agreement.

## Method

- **Selection.** 7 files, one per stored dominant-mood label, 20 to 65 minutes each: 91 coarse windows
  in total. The selection was a small purposive sample, not a random one.
- **Stored values.** Read from production Postgres through read-only sessions (`BEGIN READ ONLY`,
  statement timeout, `SELECT` only, `ROLLBACK`). Fields: window bounds, `mood`, `mood_scores`,
  `energy`, `danceability`, `bpm` and the stored model-variant names, plus each file's current and
  original paths and the owning agent's scan roots, used to map the file to its container path.
- **Audio.** Read on the analysis host inside one throwaway container at a time:
  `docker run --rm --network none --cpus 2 --memory 6g`, archive mounted `:ro`, the harness and heads
  mounted `:ro` from a `mktemp -d` workdir, the models volume mounted `:ro`, a single `:rw` output
  directory inside that workdir, `nice -n 10` inside. The load averages recorded during the runs ranged
  from 4.7 to 6.7 on 8 cores (the host also runs production analysis). Nothing was written to the
  archive or the database. The containers, the remote
  workdir and every local scratch copy were removed afterwards (see Cleanup).
- **Decode.** The stored window bounds were decoded with the production `_decode_windows` at 16 kHz, so
  both arms see the same samples. All 91 windows decoded; none were skipped.
- **Control arm.** The production model-major sweep (`_run_model_sets_over_windows`) with the image's
  own models, in the variant mode that matches what was stored for each file:
  `msd` (11 graphs) for `<set-01>` to `<set-04>`, and `all` (the 33-graph ensemble) for `<set-05>` to `<set-07>`.
  The stored variant sets are therefore mixed across the archive, which Recommendation 3 asks to have recorded.
- **EffNet arm.** One `discogs-effnet-bs64-1` embedding sweep, then all 11 public mood/attribute heads
  (`TensorflowPredict2D`), same windows. Licence: CC BY-NC-SA 4.0 for all MTG models, as recorded in
  the parent spike.
- **Scores.** Both arms go through the production `positive_class_vector` (positive class selected by
  label) and `derive_mood`, so the comparison uses the same reductions the UI does.
- **Threads.** `<set-01>` to `<set-04>` ran at the deployed 1 TensorFlow intra-op thread. `<set-05>` to
  `<set-07>` ran with `TF_NUM_INTRAOP_THREADS=2` inside the same `--cpus 2` cap, because the ensemble at
  1 thread was projected to take hours. `OMP_NUM_THREADS=1` and `TF_NUM_INTEROP_THREADS=1` were kept in
  both settings.
- **Control tolerance.** **1e-6 absolute difference, per score, per window**, not bit-exact. It was set
  during the run for the three 2-thread files, before they ran, because thread count can change float
  summation order. No numeric tolerance had been fixed beforehand for the four 1-thread files, whose
  results were already known by then; applying 1e-6 to them is after the fact.

## Evidence

### Control: the deployed graphs reproduce the stored scores

| quantity | result |
|---|---|
| windows compared | 91 (7 files) |
| max absolute difference, any of the 11 scores | 2.4e-7 |
| worst per-score mean absolute difference | 2.7e-8 |
| Pearson control vs stored, every score | 1.0000 |
| `<set-05>` to `<set-07>` (2 threads) against the 1e-6 tolerance | met: all 35 windows within 1e-6 (this stratum's own max was not recorded separately; it cannot exceed 2.4e-7, the max across all 91) |
| `<set-01>` to `<set-04>` (1 thread) | max 2.4e-7; exact on one file |

All 91 windows are within 1e-6 (largest difference 2.4e-7). The re-run is a valid reference for the
stored scores.

### Finding: the stored `mood` label does not follow the stored scores on part of the ensemble stratum

The stored `mood` label equals the control's `derive_mood` on `<set-01>` to `<set-05>` (66 of 66 windows)
but only on 5 of 25 windows in `<set-06>` and `<set-07>` (1 of 11 and 4 of 14). On `<set-05>` to `<set-07>` both
sides were also compared with the argmax of their own score vectors: the control's `derive_mood` matches
it on 35 of 35 windows, and the stored label matches the stored argmax on the same 10 of 10, 1 of 11 and
4 of 14. The stored *scores* in those windows reproduce within 2.4e-7,
so the scores are sound and the stored *label* disagrees with them in 20 windows (the label pairs seen:
stored relaxed vs recomputed party, stored sad vs aggressive, stored electronic vs party, stored sad vs
electronic). The cause is not established here: the label was written at analysis time and may have come
from a different derivation than the current `derive_mood`. Because of this, dominant-mood agreement
below is reported against both the stored label and the control's derived mood.

### EffNet vs stored, all 91 windows

| score | mean stored | mean EffNet | shift | Pearson | Spearman |
|---|---|---|---|---|---|
| mood_acoustic | 0.289 | 0.076 | -0.212 | 0.80 | 0.82 |
| mood_electronic | 0.575 | 0.677 | +0.102 | 0.76 | 0.73 |
| mood_aggressive | 0.543 | 0.385 | -0.158 | 0.48 | 0.47 |
| mood_relaxed | 0.440 | 0.298 | -0.142 | 0.78 | 0.65 |
| mood_happy | 0.520 | 0.284 | -0.236 | 0.63 | 0.65 |
| mood_sad | 0.384 | 0.099 | -0.286 | 0.59 | 0.80 |
| mood_party | 0.555 | 0.736 | +0.181 | 0.86 | 0.84 |
| danceability | 0.787 | 0.829 | +0.042 | 0.79 | 0.86 |
| gender | 0.398 | 0.463 | +0.064 | 0.84 | 0.80 |
| tonality | 0.935 | 0.980 | +0.044 | 0.41 | 0.48 |
| voice_instrumental | 0.175 | 0.348 | +0.173 | 0.70 | 0.54 |

### By stored variant set

| stratum | files | windows | dominant: EffNet = stored label | dominant: EffNet = control-derived |
|---|---|---|---|---|
| `msd`, 1 thread | 4 | 56 | 10 | 10 |
| `all` ensemble, 2 threads | 3 | 35 | 15 | 14 |
| all | 7 | 91 | 25 | 24 |

Per-file dominant agreement against the stored label ranges from 0 windows (two files) to 8 windows
(two files). For scale: with seven mood classes, a uniform random guess would match about
1 in 7, which is 13 of 91 windows, so 25 of 91 is about twice that and not a reliable label match. Stored
labels can vary within a file, and the score for always guessing the most
common stored label was not computed, so 13 of 91 is not the strongest naive baseline.

Per-mood Pearson by stratum, `msd` (4 files) vs `all` (3 files):

| score | `msd` shift | `msd` Pearson | `all` shift | `all` Pearson |
|---|---|---|---|---|
| mood_acoustic | -0.307 | 0.78 | -0.061 | 0.67 |
| mood_electronic | +0.065 | 0.68 | +0.161 | 0.88 |
| mood_aggressive | -0.154 | 0.45 | -0.165 | 0.51 |
| mood_relaxed | -0.214 | 0.78 | -0.027 | 0.71 |
| mood_happy | -0.243 | 0.61 | -0.226 | 0.62 |
| mood_sad | -0.367 | 0.53 | -0.155 | 0.71 |
| mood_party | +0.212 | 0.86 | +0.131 | 0.78 |
| danceability | -0.002 | 0.86 | +0.113 | 0.62 |

### Cost on the same 91 windows (cpu seconds are the comparable figure; wall times were at different
host loads)

| arm | wall s | cpu s | note |
|---|---|---|---|
| control, `msd`, 1 thread (4 files, 56 windows) | 5728 | 5725 | 11 graphs |
| control, `all`, 2 threads (3 files, 35 windows) | 4868 | 9061 | 33 graphs |
| EffNet, 1 thread (4 files) | 214 | 214 | embedding + 11 heads |
| EffNet, 2 threads (3 files) | 89 | 149 | embedding + 11 heads |

Control total 14786 cpu-s against 363 cpu-s for the EffNet arm over 91 windows: about 41 times less cpu
(27 times on the `msd` files, 61 times on the ensemble files). Peak resident memory per container was
0.95 to 1.95 GiB (970 to 2000 MiB / 1024), well inside the 6 GiB cap. Decode took 15 to 36 s per file.

## Verdict

**NO-GO as a drop-in replacement for the stored scores; the cost case stays strong.**

- The control reproduces the stored scores, so the comparison is sound.
- The EffNet heads track the stored scores as a ranking signal for several moods (Pearson 0.76 to 0.86
  for electronic, party, relaxed, acoustic, danceability and gender) but not for aggressive (0.48),
  happy (0.63), sad (0.59), voice_instrumental (0.70) or tonality (0.41).
- Absolute levels differ by up to 0.29 in the mean. The UI and any threshold on stored values would
  change meaning, so existing thresholds cannot carry over unchanged.
- Dominant-mood agreement is 25 of 91 against the stored label (24 of 91 against the control-derived
  mood), about twice a uniform random guess (13 of 91). The heads are not interchangeable for the label.

Caveats that limit this verdict: seven files and a purposive selection (one file per stored dominant-mood label);
windows inside one file are strongly correlated, so 91 windows count for far fewer independent
observations; the stored variant set is confounded with the stored-label stratum (`msd` files vs
ensemble files); the stored label disagrees with its own scores on part of the ensemble stratum, so
"agreement with the stored label" there is not a clean target.

## Recommendation

1. Do not replace the deployed graphs with the EffNet heads on this evidence.
2. If the cost saving is still wanted, treat the heads as a new, separately versioned feature set
   (own score keys, own thresholds) and calibrate level against a labelled sample, not against the
   existing graphs. Tonality and aggressive need their own check before use.
3. Open a follow-up to find out why the stored `mood` label disagrees with the stored scores in the
   ensemble stratum (20 of the 25 windows in `<set-06>` and `<set-07>`), and to record the mixed `msd`/`all` stored variant sets,
   since both affect what any downstream consumer of the stored data can assume.
4. A larger, randomly drawn selection across more files would be needed before any stronger claim.

## Cleanup

Each throwaway container ran with `--rm`. The cleanup commands and their output, as recorded on
2026-11-12 after the figures above were taken (the workdir and scratch paths are omitted):

On the analysis host, counting this bead's containers, then removing the remote workdir and its name file
and counting what was left:

```text
workdir name pattern ok
-- docker ps -a, mine (count):
0
-- remote leftovers (count):
0
```

On the workstation, after deleting the scratch directories (selection, stored windows, container
inspection output, harness, downloaded heads, results) and the saved progress report:

```text
scratchpad now:
       0
worktree status:
?? docs/spikes/phaze-8y6l8-effnet-mood-real-audio.md
stray result/selection files anywhere in worktree (rg -uuu):
       0
```

One more git-ignored file, a saved copy of the final status message (aggregates, no file identifiers), was
written after that cleanup and was deleted from the worktree before this document was committed. The
analysis host was not contacted again.

**No writes.** The archive was mounted `:ro` in every container, which also ran with `--network none`; the
only writable mount was the output directory in the temporary workdir removed above. The database sessions
ran `SELECT` statements inside `BEGIN READ ONLY` and ended with `ROLLBACK`.
