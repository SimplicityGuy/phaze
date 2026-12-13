# ADR-0026: Storage for sub-window mood and the per-file beat grid

Date: 2026-11-10. Bead: phaze-f6eeb. Epic: phaze-7hcgn. Status: accepted.

Audio analysis computes two things at a finer resolution than it stores, then discards them. Every
mood graph returns a `[patches, classes]` matrix, and `_predict_single` in
`src/phaze/services/analysis.py` averages it into one vector per 180 s coarse window.
`RhythmExtractor2013` returns beat ticks for every 30 s fine window, and `_measure_fine_window`
drops them. This record fixes how both are stored: the sub-window length, the two storage shapes,
and what was measured to choose them. Migration `098` implements it. The rest of the epic (pooling,
stitching, the agent wire, track segments, the timeline) builds on these shapes.

Every choice below was made by the implementing seat, inside the design space the bead states, and
is open to revision at review.

## 1. Measured patch geometry of the mood graphs

Measured on the REAL graphs (`~/essentia-models`, the pinned manifest), essentia 2.1-beta6-dev,
macOS arm64. The buffers were seeded synthetic noise at 16 kHz, not archive audio. A graph's patch
count depends only on the buffer's sample count, never on its content: the framing comes before the
network. The geometry is the closed form below, pinned by
`tests/analyze/services/pipeline/test_subwindow_and_beat_grid_storage.py::test_each_deployed_mood_graph_emits_patches_on_the_stated_hop`.

`frames = (samples - frame_size) // frame_hop + 1`; `patches = (frames - patch) // hop + 1`.

| Graph (classifier) | Frame size / hop (samples @ 16 kHz) | Patch | Patch hop | Patches at 30 / 60 / 179.5 / 180 s |
|---|---|---|---|---|
| `*-musicnn-msd-2` (musicnn) | 512 / 256 (16 ms) | 187 frames = 2.992 s | 93 frames = **1.488 s** | 19 / 39 / 119 / 119 |
| `*-musicnn-mtt-2` (musicnn) | 512 / 256 (16 ms) | 187 frames = 2.992 s | 93 frames = **1.488 s** | 19 / 39 / 119 / 119 |
| `*-vggish-audioset-1` (vggish) | 400 / 160 (10 ms) | 96 frames = 0.96 s | 93 frames = **0.93 s** | 32 / 64 / 192 / 193 |

The formula holds from one patch length upwards. A shorter buffer still yields one patch: a 3 s
buffer gave 1 musicnn patch where the formula gives 0. That is the short-buffer case `_predict_single`
already normalizes with `np.atleast_2d`.

This agrees with the batch-size check recorded beside `_construct_classifier` (musicnn 402, VGGish
645 patches on one buffer). Both counts give a buffer of about 600 s under these formulas. The default
deployment runs only the `musicnn_msd` head of each mood set (`PHAZE_ANALYSIS_MODEL_VARIANTS=msd`).
The `all` rollback adds `musicnn_mtt` and `vggish`, averaged per set as the coarse vector already is.

## 2. Sub-window length: 15 s, with patches attributed by centre

**No length divides cleanly, so the choice turns on attribution.** Patches overlap: a 2.992 s musicnn
patch advances 1.488 s. So some patch straddles any boundary, whatever the length. Lengths that are
a whole number of hops for both graphs (the LCM of 1.488 s and 0.93 s is 7.44 s, so 7.44 s and
14.88 s) still leave patches straddling. They also fail to divide the 180 s coarse window (24.19 and
12.10 slices), which leaves a 1.44 s fragment at the end of every coarse window.

**Attribution rule.** A patch belongs to the one sub-window that holds its centre, half-open
`[start, end)`, the same midpoint rule the track segments already apply to coarse windows. Patch `k`
of a coarse window's buffer is centred at `window.start_sec + k * hop + patch / 2`: musicnn
`1.496 + 1.488 k`, VGGish `0.48 + 0.93 k`. Every patch is counted exactly once, so for each variant
the patch-count-weighted mean of a coarse window's sub-window vectors equals that window's mean. That
is the discriminating test the pooling bead owes. Under the `all` rollback, variants are averaged per
set after pooling, so recovery across variants holds only within the tolerance that bead states. A
full 15 s slice holds 10 or 11 musicnn centres (16 or 17 VGGish). The last slice of a full 180 s
window holds 9 musicnn centres; the last centre sits at 177.08 s.

**A slice with no centre stores NULL mood**, a recorded gap and never an invented vector. This
happens only in the trailing few seconds of a short trailing coarse window. Example: in a 16 s window
the last musicnn centre is at 13.40 s, so the `[15, 16)` slice is empty. The audio after the last
patch of any window is already uncovered today, so this is not a new loss.

**Why 15 s.** It is the bead's ceiling, and it divides both the 180 s coarse window (12 slices) and
the 30 s fine window (2 slices). So with the default window lengths every boundary lands on one
file-wide 15 s grid that lines up with the fine windows, and therefore with the BPM, the key and the
beat grid. Slices are laid from each coarse window's own start
(`src/phaze/services/analysis_windows.py::iter_subwindows`), because a patch belongs to one coarse
window's buffer. A `coarse_window_sec` that is not a multiple of 15 therefore still yields correct
slices. Every coarse window yields `ceil(length / 15)` slices, the last one clipped.

Rejected lengths:

- **10 s.** It also divides 180 and 30. It costs 1.5× the rows (360/h against 240/h) and leaves 6 or 7
  musicnn patches per slice. The consumers' need is met at 15 s: the case the epic names is a track
  under 180 s, and a 60 s track gets 4 slices.
- **7.44 s / 14.88 s (whole hops).** See above: they buy nothing, because patches overlap, and they
  break the alignment with the coarse and fine windows.

## 3. Sub-window mood: a child table, `analysis_subwindow`

One row per slice, keyed `(file_id, window_index, sub_index)`. `window_index` is the coarse window's
own `analysis_window.window_index`, and `sub_index` counts slices inside it from 0. `start_sec` and
`end_sec` are file seconds, stored so no reader re-derives them and a later change of length cannot
re-time stored rows. `mood_scores` is a `float8[]` positional in
`src/phaze/services/set_projection.py::MOOD_ORDER`, the `set_profile.mean_vector` precedent. It is
NULL per §2. The FK to `files` uses `ON DELETE CASCADE`. There is no FK to `analysis_window`, because
`_replace_analysis_windows` deletes and re-inserts those rows, so their `id` changes on every
re-analysis. The table has no surrogate id and no timestamps: rows are written once and replaced
wholesale, never updated.

**Sizes, measured.** I loaded 1,000 synthetic files × 1 h each (240 slices/h, 11-value vectors of
random float64) into PostgreSQL 18.6 on the test harness, then read `pg_total_relation_size` (table +
TOAST + primary key). I scaled the per-hour figures to the archive as it stands on 2026-11-11: 121,572.3 h of audio across
101,000 files with a duration (a read-only production query,
`SELECT count(*), sum(duration)/3600 FROM metadata WHERE duration IS NOT NULL`). Row count = hours ×
240. The per-hour measurements are the ones this record was first written with; only the scale was restated.
An earlier revision scaled them to 11,492.2 h across 11,412 files
(`docs/design/0002-fingerprint-removal.md`, measured 2026-07-28) and to a 120,429.1 h set-like inventory
(`docs/spikes/phaze-5rhjq-collapse-ratio.md`); the archive is about 10.6× the first of those and has
overtaken the second, so neither is used here. The ranking of the shapes is the same at every scale,
because every figure is linear in hours, so the choice below is unchanged.

| Shape | Per hour of audio | At 121,572.3 h (29,177,352 rows) |
|---|---|---|
| **Child table, `float8[]` (chosen)** | **59.2 KB** | **7.2 GB** |
| Child table, `float8[]` + `created_at`/`updated_at` | 63.4 KB | 7.7 GB |
| Child table, JSONB array | 93.4 KB | 11.4 GB |
| Child table, `real[]` (float32) | 52.5 KB | 6.4 GB |
| JSONB array of 12 vectors on the coarse `analysis_window` row (added bytes only) | 39.9 KB | 4.9 GB |

At this scale the chosen table is about 29 million rows, not the 2.8 million the earlier scale gave.

Rejected shapes:

- **A JSONB array on the coarse row.** It is the smallest, but it costs in the wrong place. At 1,660 B
  per coarse row it stays below the 2 KB TOAST threshold, so it is stored inline and widens every
  `analysis_window` heap page. That is the table whose `mood_scores` column exists precisely to keep
  reads narrow (`AnalysisWindow`'s docstring). Every full-entity `select(AnalysisWindow)` (the
  proposals and record pages, the set-projection backfill) would also carry it. And a track segment
  could not select sub-windows by time in SQL: it would have to load every coarse row and expand it.
  The child table answers `file_id = :f AND start_sec < :end AND end_sec > :start` from its primary-key
  prefix, at most about 2,900 rows for the longest file.
- **JSONB array in the child table.** It is 1.6× the size of `float8[]` for the same values.
- **`real[]` in the child table.** It saves 11%, but the writer computes float64 means, and the
  coarse `mood_scores` stores them at float64. float32 sub-window vectors would round differently from
  the coarse vector they are tested against, and a value the agent sends would not read back unchanged.

## 4. Beat grid: a 1:1 table, `analysis_beat_grid`, `real[]`

One row per file: `beats` holds every beat as `real[]` (float4), in file-relative seconds, strictly
ascending, stitched across fine-window seams. `beat_count` is stored beside it, with a CHECK
`cardinality(beats) = beat_count`. `gaps` is a JSONB list of `[start_sec, end_sec]` spans the
stitcher recorded instead of filling (silent or failed windows). It defaults to `[]`. The FK to
`files` uses `ON DELETE CASCADE`, and the table carries `TimestampMixin`.

**float32 is enough, measured.** `RhythmExtractor2013(method="multifeature")` returns float32 ticks
quantized to its 512-sample hop at 44.1 kHz, which is 11.61 ms. The float32 spacing at the longest
analyzed file (12.07 h) is 3.9 ms, so rounding moves a beat by at most 1.95 ms, under a sixth of the
tick resolution. Pinned by `test_real_beat_ticks_are_float32_on_the_512_sample_grid_at_44_1_khz` and
`test_float32_moves_a_position_by_at_most_two_milliseconds_up_to_the_longest_file`. The writer rounds
with `src/phaze/services/beat_grid.py::stored_beat_grid` before the grid goes on the wire, so what an
agent sends is what a read returns, bit for bit.

**Sizes, measured** the same way: 1,000 files × 1 h at 128 BPM, so 7,680 beats per file. The real
density depends on tempo; 128 BPM is the bead's own reference. A 2 h set at 128 BPM is 15,360 beats,
and the longest file is about 92,700.

| Shape | Per hour of audio | At 121,572.3 h |
|---|---|---|
| **`real[]` (chosen)** | **33.3 KB** | **4.0 GB** |
| float32 `bytea` | 33.8 KB | 4.1 GB |
| float64 `bytea` | 64.4 KB | 7.8 GB |
| JSONB array | 66.5 KB | 8.1 GB |

Rejected shapes:

- **JSONB array.** It is twice the size of float32, for precision the ticks do not have.
- **float32 `bytea`.** It is the same size as `real[]` but opaque: it needs a bespoke codec on every
  reader and cannot be read or unnested in SQL. `real[]` round-trips through asyncpg as a list of
  floats and admits the `cardinality` CHECK.
- **A column on `analysis`.** Every query that loads whole `AnalysisResult` entities would read a
  grid of up to about 370 KB it never uses. A separate 1:1 table keeps that read explicit, the
  `set_profile` precedent.

## 5. Lifecycle

Both tables are analysis output of a file's bytes, and they move with the rest of it:

- They cascade on file deletion.
- `invalidate_content_state` (`src/phaze/services/scan_deletion.py`) deletes them when a file's
  content changes.
- `_merge_children` (`src/phaze/services/stale_rows.py`) moves them with a completed analysis that
  wins a duplicate merge, and drops the kept row's copies.

Re-analysis replaces them: the wire bead deletes and re-inserts them in the same transaction as
`analysis_window`.
The grids belong to the run that wrote the windows (phaze-ek9zf). `put_analysis` therefore replaces
both tables whenever it replaces the windows: written if the payload carries `subwindows` /
`beat_grid`, DELETED if it omits them. Omission means "this run produced none", never "keep the old
ones", so a re-analysis by an agent on the previous image leaves no stale grid beside its new windows.
An aggregate-only PUT (no `windows`) touches them only if it carries them.

**Rollout order: server first, then agents and burst images.** The two payload fields are optional, so an
OLDER agent on a NEWER server is valid. The reverse is not: the previous server's `AnalysisWritePayload` is
`extra="forbid"`, so a NEWER agent's completion PUT is answered 422, and `FAILURE_IS_TERMINAL[ANALYZE]` makes
that permanent, discarding a finished multi-hour analysis. Never start an agent or burst image that sends
grids against a control plane that has not been upgraded. See `docs/deployment.md` ("Upgrading: server
first, then agents"). Both tables start empty. Only a re-analysis fills them, and the archive-wide
re-analysis is deliberately held out of this epic.

## 6. Blast radius

This change creates two empty tables and touches no existing table, column or row. Two existing
paths gain statements over the new tables only: content invalidation and the duplicate merge. Nothing
writes the tables yet, so on the deployed system those statements delete zero rows.

What currently works that this could break:

- the existing `analysis` / `analysis_window` schema;
- the content-invalidation path;
- the duplicate-merge path.

The tests that prove each still works:

- `tests/shared/models/test_analysis_subwindow_beat_grid.py::test_existing_analysis_tables_keep_exactly_their_columns`;
- `tests/integration/test_migrations/test_098_subwindow_mood_and_beat_grid.py`, which reads a
  pre-existing `analysis_window` row back unchanged after upgrade and after downgrade;
- the baseline suite's autogenerate-drift and constraint-definition tests;
- `tests/discovery/services/test_moved_file_state.py::test_invalidate_content_state_drops_exactly_the_state_derived_from_the_old_bytes`;
- `tests/discovery/services/test_stale_rows.py::test_a_completed_analysis_on_the_duplicate_replaces_a_failed_one_on_the_kept_row`.

## 7. The general form

The bead asked for a sub-window length that each graph's patches "divide into cleanly". That framing
assumed patches tile the audio. Overlapping windows never tile anything, so the useful question for
any pooling of overlapping frames is an attribution rule that counts each frame exactly once. With
such a rule, the coarse value is exactly recoverable from its parts, and that recovery is the test.
The rule is written down here and in `iter_subwindows`' docstring, so it applies to any later pooling
of per-patch output (for example, per-window embeddings).

## 8. What the pooling and stitching beads settled

Written by phaze-x3gak and phaze-0296l (batch `analysis-outputs`), after running the real extractor and the real graphs.

**Beat seams: pre-roll.** `RhythmExtractor2013` never ticks a beat in its buffer's first samples, so a fine
window decoded from exactly its own start loses the beat that sits on the seam, about one beat per seam.
Operator decision, 2026-11-11, recorded on phaze-0296l. Question as put: "Beat grid (phaze-0296l), a
real-essentia finding: RhythmExtractor2013 never places a beat in a window's first samples. So when the
per-window beat ticks are stitched into one per-file grid, each window seam loses about 1 beat. The bead's
acceptance asks for no missing beat at a seam. How should seams be handled?" Answer as given: "Fix at
source: pre-roll (Recommended)".

The fine pass therefore decodes each window `BEAT_PREROLL_SEC` = 4 s early (never before 0) and runs the
tracker on that longer buffer for TICKS only. `bpm` and `musical_key` still come from the window's own samples,
so they are unchanged (the recorded equivalence tests pass untouched). The length is from measurement, on a
120 BPM click track with windows starting at 30 s and 60 s: with 0, 1 or 2 s of pre-roll the seam beat is absent
from at least one window; with 3, 4, 6 and 8 s it is present in both. 4 s is one second over the smallest length
that worked. A window keeps ticks from `SEAM_TOLERANCE_SEC` = 0.1 s before its start, because the seam beat is
ticked a quantum (11.61 ms) early; a beat seen from both sides is dropped by the half-interval duplicate rule.
Cost: one extra tracker call on a 34 s buffer for every window but the first, and a 4 s overlap of decode per
window, so the chunk's PCM bound is unchanged for practical purposes. `gaps` stays for real gaps: silence and
undetectable sections.

**A seam beat the pre-roll still loses, and the join that recovers it (phaze-dxk8k).** The 4 s pre-roll was measured
on a click track. On real music one beat is still missing at some seams: a gap of 0.7-0.9 s at a multiple of 30 s,
one beat long. Root cause, read from the ticks of the real tracker on real samples (by label; gate switched off so
only the seam logic varies): two things happen together. (1) `RhythmExtractor2013` never ticks the last beat of its
buffer, so window w misses the beat on its end seam (the pre-roll cured only the head). (2) Window w+1's ticks come
from its own tracker run, whose phase differs from w's by 0.03-0.25 s, so the seam beat can sit just below w+1's
ownership floor of `start - SEAM_TOLERANCE_SEC` (one A-short-3 seam: w's last tick at 119.47 s, w+1 ticks the beat at
119.87 s against a floor of 119.9 s, its first kept tick 120.25 s). Neither window owns the beat. No fixed cut fixes it:
ownership boundaries swept from -0.2 s to +0.1 s left between 1 and 26 seams short on A-short-3, and a 4 s post-roll
(tick buffer past the window end) closed some seams but changed the tracker's own tempo and octave choices on B-mkv
(1853 to 1772 beats, 1 to 13 short gaps), so it was dropped: a seam fix must not change which beats the tracker finds
away from the seams.

The fix chooses the join per seam, from ticks both windows already have. `FineWindow.lead_beats` keeps the next
window's own pre-roll ticks from `SEAM_ZONE_SEC` = 1.5 s before its start (measured, then discarded until now), and
`beat_grid.join_seam` picks, where the hard cut would record a gap (a step wider than `GAP_FACTOR` x the wider local
interval), the pair (last tick of w, first tick of w+1) in the zone whose spacing best fits the local interval. A
seam that records no gap is not touched (a join chosen by interval fit on a 150 to 70 BPM click track dropped three
real beats), and a seam next to a window with fewer than two ticks (silent, gated, failed) keeps the hard cut, so
no tick is extended into a real gap. No decode, no tracker call and no stored field is added.

Measured on the 12 sample files, tracker output from the current fine-pass geometry, gate off, files longer than
20 minutes cut to their first 20 minutes (A-long-1 to A-long-4; B-webm was run whole). "Seam gaps" are gaps under 2 s
that contain a multiple of 30 s. Beats farther than 1.7 s from any seam are identical set for set before and after on
all 12.

| sample | seam gaps before | after | beats before | after |
|---|---|---|---|---|
| A-short-1 | 0 | 0 | 527 | 527 |
| A-short-2 | 6 | 0 | 1344 | 1351 |
| A-short-3 | 6 | 0 | 2993 | 2998 |
| A-short-4 | 6 | 2 | 2892 | 2896 |
| A-long-1 | 1 | 0 | 2515 | 2516 |
| A-long-2 | 3 | 0 | 2609 | 2612 |
| A-long-3 | 2 | 0 | 2632 | 2634 |
| A-long-4 | 2 | 0 | 2580 | 2582 |
| B-mkv | 1 | 0 | 1853 | 1854 |
| B-mp4 | 8 | 1 | 1114 | 1121 |
| B-opus | 7 | 0 | 2350 | 2358 |
| B-webm | 56 | 9 | 35182 | 35229 |

The gaps that remain are not lost beats. On A-short-4 the two remaining gaps (269.68 to 270.7 s, 329.80 to 330.82 s)
are windows whose tracker phases differ by 0.33 s on a 0.66 s beat: w ticks 269.68, w+1 ticks 270.01 and 270.70, and
the pair 269.68 / 270.01 is the same beat seen from two phases, which the duplicate rule must drop. That is a
half-beat phase slip between two tracker runs, left recorded as a gap. Reconciling phase between windows is a
different fix. The 15 other short gaps on A-short-3 are tempo-octave regions, unchanged by this fix (phaze-fe20e).
Tests: `test_beat_grid_seam_join.py` (the pure join on the measured tick patterns; real essentia on generated
120 BPM drums, with the join switched off as control, which leaves a seam gap on the same audio). The operator
accepted generated audio plus these measurements as the discharge of "a real-music test" (bead phaze-dxk8k, comment
of 2026-12-12: question "Accept that substitute for 'test on real audio'?", selected label "Accept for all three").

**Measured again on the landed fine pass**, after phaze-0xijg's window selection and phaze-fe20e's re-tracking
(the join sees the selected windows, and a re-tracked window's pre-roll ticks come from its
re-track). Real decode, real audibility; "before" is the same windows with the join switched off; a seam gap is a gap
under 2 s that contains a window boundary. No gap appears that the hard cut did not have, and beats farther than 1.7 s
from any seam are identical set for set.

| sample | seam gaps before | after | beats before | after |
|---|---|---|---|---|
| A-short-1 | 0 | 0 | 527 | 527 |
| A-short-2 (no window selected) | 0 | 0 | 0 | 0 |
| A-short-3 | 5 | 0 | 2883 | 2888 |
| A-short-4 | 5 | 1 | 2927 | 2931 |
| B-mkv | 2 | 1 | 1787 | 1788 |
| B-opus | 7 | 0 | 2002 | 2009 |
| A-long-4, first 20 min | 2 | 0 | 2532 | 2534 |
| A-long-4, whole | 61 | 4 | 59977 | 60033 |

On the whole of A-long-4 the hard cut leaves a gap of 0.64 to 0.80 s at four seams beside a re-tracked window; the join
closes three. The four that remain: three (at 15120, 21120 and 23970 s) are the half-beat phase slip described above,
where the two runs are about half a beat apart and the next window's first tick is dropped as a duplicate; at 22680 s
the window selection had dropped that window's first tick, leaving a hole the pre-roll ticks do not reach. The join
accepts a pair only when the whole sequence from the cut on is free of a gap, so such a seam is returned untouched
rather than having its ticks swapped. The remaining B-mkv seam (840 s) joins windows reading 165.6 and 108.1 BPM.

**The price of the pre-roll, measured (phaze-7hcgn.4).** On the real fine pass over a 600 s synthetic file
(three signals: steady, ramping and wobbling tempo; essentia 2.1-beta6-dev, macOS arm64), CPU time was 14.40 /
14.43 / 14.45 s with the second tracker call and 9.65 / 9.62 / 9.64 s with one call on the pre-rolled buffer: the
tick call costs about 50% of the fine tier. One call cannot keep bpm byte-identical, because bpm measured on the
pre-rolled buffer is the tempo of `[start - 4, end)`, not of the window: with one call the equivalence goldens failed
3 of 28 (a trailing window 150.1 → 150.0, a file-level bpm 128.0 → 128.1). The dispatcher's decision, not the
operator's (relayed 2026-11-13 on phaze-7hcgn.4): keep the two calls. Its reason: the phaze-fzubr profile put
rhythm, key, assembly and the database write together at under 2% of total analysis CPU and the mood graphs at
84.5%, so the one-call saving is under about 1% of the whole, too little to change what stored bpm means. The tick
call runs only when the run asks for grids (`_analyze_fine_windows(beats=...)`, from `include_grids`); without them
the fine pass decodes no pre-roll and calls the tracker once per window.

**Tempo changes between windows (phaze-7hcgn.4).** The stitcher judges a window's beats against that window's own
median interval, and at a seam against both tempos. Judging them against the beats already accepted dropped every
other beat after a tempo jump of more than 2x (a real change, or a tracker octave error) and recorded each step of a
slower window as a gap. On real ticks, a 70 → 150 BPM jump lost 15 of 185 beats and a 150 → 70 BPM drop recorded
9 gaps that do not exist. Tests: `test_a_tempo_jump_of_more_than_2x_at_a_seam_does_not_thin_the_grid`,
`test_a_tempo_drop_of_more_than_2x_at_a_seam_records_no_fake_gaps`. Tests: `test_real_ticks_lose_and_double_nothing_at_each_seam`, and
`test_without_the_pre_roll_the_same_seams_lose_a_beat` as its control.

**Which windows' ticks enter the grid (phaze-0xijg; replaces the confidence-only gate of phaze-0296l).** The old
rule dropped every window whose tick call scored below `MIN_BEAT_CONFIDENCE` = 1.0, on the strength of one measured
pair (a window of leaked edge clicks at 0.19 against clean windows at 3.94). On real music that confidence is not a
measure of whether the ticks are right: phaze-s7e0y found windows at 0.26-0.87 ticking the tempo and count of their
confident neighbours, and the gate recorded them as gaps. The rule now, in `beat_grid.select_window_beats`, an
implementer's design (phaze-0xijg), open to review:

- A window at or above `MIN_BEAT_CONFIDENCE` is an **anchor** and its ticks enter as they are, exactly as before.
- A window below it is **kept** when its ticks agree with an adjacent kept window (index ±1): its tempo within
  `TEMPO_AGREEMENT` = 3.5 % of the neighbour's, or of twice or half it (`TEMPO_MULTIPLES`), and its tick count within
  `COUNT_AGREEMENT` = 10 % of what that tempo predicts over the window. Agreement propagates in both directions, so a
  run of low-confidence windows is kept from an anchor at either end. A file with no anchor keeps nothing.
- A window's tempo is the mean of its **dominant** intervals, those within `DOMINANT_BAND` = 8 % of the median. The
  median alone is quantized to the 11.61 ms hop (2.8 % of a beat at 140 BPM); the mean of all intervals is pulled off
  by holes and by stretches where an unsure tracker wandered (measured at 0.70-0.86 and 1.27-1.43 of the median). A
  window kept by agreement enters **without the interior of those stretches**, which the stitcher records as gaps.
- A window kept by agreement must also be **audible** (peak above -60 dBFS within 50 ms) at no fewer than
  `MIN_AUDIBLE_SHARE` = 0.9 of its ticks. The tick call is pre-rolled into the previous window, and the tracker
  carries that window's tempo on through silence: a near-silent synthetic window was once ticked at 119.2 BPM between
  120 BPM neighbours. Measured audible share: 0.00-0.02 on that silence, 0.98-1.00 on every real window rescued.

What was measured and refused. (1) *Own-call support*: whether the window's own, un-pre-rolled call ticks the same
beats. On real music the two calls of a confident, second-tracker-confirmed window often lock to a different phase:
31 of 66 confident windows of two steady files scored below 1.0, some 0.00, and allowing a half-beat offset still
left confident, confirmed windows of B-opus at 0.00-0.03. (2) *Onset share* (essentia `OnsetRate`): it scored 0.02 on a synthetic window whose ticks were 97 % on the
beat under noise, the live-recording case, so it would refuse real beats. (3) *Seam phase continuity*: too noisy
between confident windows of the same music to use (phase error 0.25-0.38 of a beat at several seams).

**Measured basis** (real essentia 2.1-beta6-dev through the real fine pass, macOS arm64; samples by label, read-only,
the first 40 windows of A-long-4, every window of the rest). Independent reference: essentia `BeatTrackerDegara`, a
different tracker, scored as the share of kept ticks within 70 ms of a Degara beat, against a control of the same
ticks shifted by half a beat.

| window | confidence | tick tempo | kept neighbour | kept? | beats in grid | grid tempo | Degara | shifted |
|---|---|---|---|---|---|---|---|---|
| B-mkv w7 | 0.77 | 139.4 | (via w8) | yes | 69 | 139.4 | 1.00 | 0.00 |
| B-mkv w8 | 0.38 | 138.8 | 143.0 | yes | 56 | 137.5 | 0.89 | 0.00 |
| B-mkv w14 | 0.87 | 142.7 | 144.1 | yes | 70 | 142.7 | 1.00 | 0.00 |
| B-mkv w15 | 0.26 | 142.7 | 146.0 | yes | 60 | 142.7 | 0.42 | 0.35 |
| A-short-3 w2 | 0.63 | 153.2 | 157.4 | yes | 62 | 153.1 | 1.00 | 0.00 |
| A-short-3 w3 | 0.35 | 152.9 | 157.0 | yes | 65 | 154.9 | 1.00 | 0.00 |
| A-short-3 w31 | 0.37 | 83.6 (half) | 169.1 | yes | 34 | 83.6 | 0.65 | 0.00 |
| A-short-3 w37 | 0.75 | 172.8 | 173.5 | yes | 59 | 172.8 | 0.76 | 0.14 |

Over the eleven windows the rule rescued on the four music files, Degara puts a median 0.76 of the kept ticks on its
beats (minimum 0.38), against 0.00 for the shifted control. The grid's tempo in each rescued window is within 0-2.0
BPM of the tracker's ticks there. **Not confirmed by Degara:** B-mkv w15 (0.42 against 0.35) and B-mkv w28, an
outro kept at half its neighbours' tempo (0.38 against 0.31). The operator confirmed both by ear instead. Operator
decision 2026-12-11, recorded on phaze-0xijg. Question as put: "phaze-0xijg rescues windows the old confidence check
threw away. Two of them aren't confirmed by the second, independent tracker: B-mkv window 15, which the acceptance
names, and B-mkv window 28 (an outro at half the neighbours' tempo). Please listen. [excerpt folder in the dev's
git-ignored scratch] Each pair has clicks at the KEPT beats ('_kept') and the same clicks moved half a beat
('_shifted'). Silence in the clicks means the rule trimmed that stretch to a gap. Control: B-mkv_w7_kept/_shifted, a
confirmed window. Then w15 (455-475 s, 142.7 BPM) and w28 (840-860 s, 83.5 BPM). Which sound on the beat?" Answer as
given: "w15 and w28 both on beat".

Stays out: B-opus w0-2 and w43-45 (the erratic intro and outro; the nearest, w43, is 4.0 % off twice its neighbours'
tempo) and A-long-4 w0 (96.5 against 130.0); also A-short-3 w7 (127.1 against 164.0/170.8, and Degara puts its ticks
on the off-beat: 0.15 against 0.63 shifted) and B-mkv w20 (140.5 against 146.0, 3.8 %). Non-music A-short-2 (26
windows) and B-mp4 (23) keep an empty grid: no window anchors. Steady music is untouched: A-short-1, A-short-4 and
A-long-4 w1-39 produce the same grid as before.

Confidence of kept and dropped windows over B-mkv, A-short-3, B-opus and A-long-4 (156 windows with ticks): kept 146
(confidence 0.26-3.87, median 2.77, 11 of them below 1.0); dropped 10 (0.32-0.88, median 0.48). The old gate kept 135
and dropped 21. Grids: B-mkv 1,384 → 1,741 beats, gap time 182.6 → 51.2 s, gaps 5 → 14 (the trimmed stretches);
A-short-3 2,622 → 2,842 beats, 164.1 → 72.5 s, gaps 23 → 31; B-opus and A-long-4 unchanged.

Synthetic, committed (`test_beat_grid_low_confidence_real_essentia.py`, real essentia on generated audio): a window of
clicks under noise at confidence 0.55, 97 % on the beat, is kept with no gap; one the tracker locked to 145.1 BPM is a
gap; noise between music is a gap; noise alone is an empty grid. The silent-middle case is in
`test_beat_grid_real_essentia.py`. The arithmetic is pinned in `test_beat_grid_window_selection.py`. Known limit,
measured: a window ticking 79-80 % on the beat at its neighbours' dominant tempo is kept, wandering stretches
trimmed, the same quality as the real windows above. Side finding: the tracker is not repeatable on near-silent audio
within one process (bead phaze-5qqxn).

Real audio as acceptance evidence. Operator decision 2026-12-11, recorded on phaze-0xijg. Question as put: "Each
bead's acceptance asks for a test on REAL audio or real music, but archive audio can't be committed. All three
developers propose the same substitute: committed tests that run the real beat tracker on generated audio with known
beat times (steady, degraded, octave-ambiguous, erratic, silent, noise), plus before/after measurements on the real
sample files, recorded on each bead and in ADR 0026 by label only. Accept that substitute for 'test on real audio'?" (its "ADR 0026" is this record, 0026-subwindow-mood-and-beat-grid.md)
Answer as given: "Accept for all three".

Blast radius (CLAUDE.md rule 4): this changes the grid of every file re-analysed with grids (the phaze-dqwcv full run
rewrites all of them). What currently works that it could break: non-music keeping an empty grid, and steady music
keeping every window. The tests that prove they still work: `test_a_file_with_no_confident_window_has_an_empty_grid`
(and the A-short-2 / B-mp4 measurement above) and `test_a_low_confidence_window_whose_ticks_are_on_the_beat_is_kept_with_no_gap`
(and A-short-1, A-short-4, A-long-4 above, unchanged). Stored `bpm` is untouched.

**Silent coarse windows have no sub-window rows.** A coarse window with no analyzable signal runs no mood graph,
so there is no patch matrix to pool: it contributes no `analysis_subwindow` rows at all, rather than rows of NULL
mood. A NULL row (section 2) means "a slice with no patch centre inside a window that was analyzed".

**The patch matrix never crosses a process boundary.** `_predict_single` returns its mean as a `PatchMean`
carrying the matrix, and `_run_model_sets_over_windows` pools it into plain floats in the same process, inside the
sweep, before anything is returned. Only plain lists and floats reach the JSON line the child writes. The new output
is opt-in (`analyze_file(include_grids=True)`); the child must request it.

## 9. Rendering: the sub-window river and the beat ruler (phaze-jvo7i)

Written by the implementing seat of phaze-jvo7i; open to review.

**The river uses sub-window steps when they exist, and the coarse river otherwise.** When at least one
`analysis_subwindow` row yields usable geometry, the mood river draws one flat band step per slice, from
the slice's own start to its own end, so it changes where the mood was measured to change. Otherwise the
coarse 180 s river is drawn exactly as before, and its aria-label is unchanged. A NULL slice or a time
hole ends a run, as a coverage gap does: the band is never bridged across it. The stacking follows
`MOOD_NAMES` and the hues come from `MOOD_HUES`, so the 7 bands sum to the lane height at every slice.
A coarse window with no sub-window rows (a silent window, §8) is a gap in the sub-window river, which is
the honest reading.

**The beat ruler is one tick per beat, thinned to the canvas.** Ticks are kept at least
`BEAT_TICK_SPACING_PX` = 4 canvas px apart, earliest first, so a canvas `W` px wide carries at most
`floor(W / 4) + 1` ticks whatever the beat count (`beat_tick_budget`). Recorded `gaps` are drawn as hatched
spans, and no tick is drawn inside one. A file with no beat grid row gets no ruler at all, not an empty one.
The ruler adds no JavaScript: its readout is its own `aria-label`.

**Bounded work per render (phaze-7hcgn.4).** The next tick is found by binary search: the first beat at least
one spacing after the last drawn one. So a render reads O(ticks × log beats) values instead of every beat
(about 92,700 on the longest file). This relies on the grid being strictly ascending and finite, which
`BeatGridPayload` enforces at write. Recorded gaps whose start falls in the same 4 px column are drawn as one
span, so at most `floor(W / 4) + 1` spans are drawn, not up to 50,000. Every recorded gap is in exactly one span,
and the summary counts all of them. As first shipped, gaps were chained into one span whenever each began within
one spacing of the last, and that chain could run a "no beats" span across minutes of real beats; §10 replaces it
with a rule that never claims silence over a beat. One helper,
`load_timeline_grids`, loads the sub-window rows and the beat grid for both the record page and the proposal row.

**Tests (one per acceptance point):** `tests/shared/services/test_analysis_subwindow_river_and_beat_ruler.py`.
The river geometry is asserted on the polygon corners, and the rendered-markup tests render the shipped
partial. The existing timeline lane, JS-static and browser suites still pass unchanged.

## 10. A grid failure never fails an analysis (phaze-7hcgn.5)

Written by the implementing seat of phaze-7hcgn.5, after the second review of PR #802; open to review.

**The rule.** Sub-window mood and the beat grid are secondary display data. A failure on their path degrades to
"no grids for this window or file": the grid is left out, the drop is logged, and it is counted on
`phaze.analysis.grids.dropped{grid_stage}`. The windows, bpm, key and mood are exactly as complete as without
grids. Each site keeps its own narrow `try` around the grid work alone, not a blanket `except` around the PUT, and
`services/grid_drops.record_grid_drop` is the one shared report:

| `grid_stage` | what fails | what is dropped | what is kept |
| --- | --- | --- | --- |
| `fine_ticks` | the tick-only tracker call on a pre-rolled buffer | that window's beats (a recorded gap in the grid) | its bpm and key |
| `coarse_pooling` | pooling one model's patches, or combining a window's pools | all of that window's sub-window mood, never a partial set of variants | its mood, style and danceability |
| `assembly` | building `subwindows` or `beat_grid` from the windows | that grid for the file | the other grid, and the whole result |
| `payload` | validating a grid on the agent, through `AnalysisWritePayload`'s own fields | a malformed sub-window row's whole coarse window; the sub-windows past the wire cap; a malformed beat grid | everything else in the PUT |
| `server_capability` | the control plane does not advertise `analysis_grids` | both grids from the PUT | the PUT |

`analyze_file` also writes one WARNING per run with the count by stage. A dropped key is absent, not `null`: an
absent key means "this run produced none" to the writer, which deletes the stored rows with the windows (§5).

**The counter, not only a log line.** The dispatcher's decision, not the operator's. Question as put (to the
dispatcher, 2026-11-14): option 1, a counter `phaze.analysis.grids.dropped{grid_stage}` costing 5 series per
instance and a re-pricing of the cited series ceilings, or option 2, a count in the WARNING line and on the file
span with the metric left as a follow-up. Answer as given (dispatcher, verbatim excerpt): "option 1, the counter
phaze.analysis.grids.dropped{grid_stage}, with your 5 stages (my decision as dispatcher; record it as such).
Reason: degrading to "no grids" is only safe if it is visible, and a log line or a span attribute is not something
anyone watches; +5 series is cheap." Durable record: bead phaze-7hcgn.5. The ceilings moved with it: per instance
8,612 → 8,617, analysis block 2,290 → 2,295, ceiling 24,642 → 24,682
(`docs/telemetry/metric-catalogue.md` §3, `docs/telemetry/exporter.md`,
`docs/design/0017-telemetry-export-topology.md` §8b).

**A newer agent against an older server: a capability, not a retry.** A control plane that predates the grids
forbids unknown fields, so a grid is a 422 there, and `FAILURE_IS_TERMINAL[ANALYZE]` makes that a discarded
analysis on any rollout that upgrades an agent before its server. GET whoami now lists `capabilities`
(`["analysis_grids"]`); its response model is loose, so an older agent ignores the key, and a body without it reads
as no capabilities. `PhazeAgentClient.put_analysis` asks whoami before every PUT that carries a grid and leaves the
grids out unless the capability is listed, or when whoami cannot be read. It asks fresh on every such PUT, so a
server upgrade or rollback is followed, and it costs one GET per completed analysis. A retry-without-grids on 422
was rejected: a 422 does not say which field was refused, and retrying on it would also hide a real validation
defect in the core fields. This design was approved by the dispatcher (2026-11-14).

**The beat ruler never claims silence over a beat.** A span is drawn as the hatched "no beats" claim only when no
beat lies strictly inside it. A gap's own endpoints are the beats that bound it, so two recorded gaps can never
share one silence span unless they overlap. A span that takes in beats between its gaps is a `cluster`: drawn as a
faint dotted underline, labelled "N recorded gaps from A to B, with K beats among them". The DOM bound is now the
column rule in §9, and the beats inside a cluster are still ticked.

**A track's mood counts its whole measured time.** With partial sub-window coverage, a segment's mood is the
mean over its slices that carry a mood *and* over its coarse windows that no such slice covers. Coverage is
decided by geometry (a mooded slice whose midpoint lies in the coarse window), not by `window_index`. Each
uncovered window stands in for the slices it would have produced: its scores weighted by its slice count. With
full coverage nothing changes, and a segment with no mooded slice keeps the coarse answer, as before.

**Tests.** `tests/analyze/services/pipeline/test_grid_failure_isolation.py` (A, B, C, assembly, and the
acceptance test that each of a validation error, a tick-call exception and a pooling exception leaves the core
analysis complete, end to end through `analyze_file` and both payload builders);
`tests/agents/services/test_agent_client.py` and `tests/agents/routers/test_agent_identity.py` (D, old- and
new-server paths); `tests/shared/services/test_analysis_subwindow_river_and_beat_ruler.py` (E);
`tests/shared/services/test_track_segments.py` (F);
`tests/analyze/services/pipeline/test_subwindow_and_beat_grid_storage.py` (G: a non-finite `mood_scores` value
is refused on the wire, as every other wire float already was).

**The general form (rule 5).** Secondary output gets its own failure scope, and that scope sits inside the
primary output's success, never around it. A `try` shared by primary and secondary work lets the secondary
failure take down the primary. This is now written down here; every call site reports through `services/grid_drops.py`, whose docstring
points at this section.

## 11. An embedding failure never fails an analysis either (phaze-l5mzm)

Written by the implementing seat of phaze-l5mzm; open to review.

The per-window Discogs-EffNet embedding (`analyze_file(include_embeddings=True)`, off by default) is secondary output
too, and §10's rule applies to it unchanged. One difference makes it more than a reporting change: with the option on,
the genre sweep runs a different classifier (`FusedEffnetDiscogs`, which reads the logits and the embedding from one
TensorFlow session). So a failure on the embedding path could otherwise cost a window its genre, or the window itself.
Each stage reports through `analysis_embeddings.record_embedding_drop` and is counted on
`phaze.analysis.embeddings.dropped{embedding_stage}`:

| `embedding_stage` | what fails | what is dropped | what is kept |
| --- | --- | --- | --- |
| `inference` | the fused genre call on a window | that window's embedding | the window and its genre: it is re-swept on the plain genre classifier once the fused graph is released, so one graph is resident at a time, and only a failure there kills it. Counted only when that re-sweep keeps the window |
| `inference` | building the fused graph, checked once per sweep | every live window's embedding in the sweep, with ONE error line | the sweep runs the plain genre classifier, exactly as with the option off |
| `encode` | a pooled vector float16 cannot hold | that window's embedding | everything else, with no second genre pass |
| `assembly` | building the file's `embeddings` key, or an embedding whose coarse window the result does not carry | the key for the file, or that window's embedding | the whole rest of the result |
| `server_capability` | the control plane answers `whoami` without `analysis_embeddings` | the file's embeddings, left off the PUT | the whole rest of the PUT. A `whoami` that FAILS drops nothing: the completion is retried with its full payload |

A window with no patch (2.0 s or less) has no embedding, and that is an absence, not a drop. With the option off, the
genre sweep is the plain wrapper it always was and the result has no `embeddings` key. The operator's switch for it is
`PHAZE_ANALYSIS_EMBEDDINGS` (default on, `docs/configuration.md`).

The second `inference` row, the `assembly` window case and the `server_capability` row were added on 2026-11-15 by the
implementing seat of phaze-t04h6.4 (review fixes on PR #807), as that seat's own design within the isolation rule
quoted below.

**The counter and the isolation design are the dispatcher's decision, not the operator's.** Question as put (to the
dispatcher, 2026-11-13, excerpt): "'Counted' the way 7hcgn.5 counts means a catalogued metric. That forces an edit to
docs/telemetry/metric-catalogue.md and SERIES_CEILING ... My recommendation: a separate counter
phaze.analysis.embeddings.dropped with label embedding_stage = {inference, encode, assembly} ... OK to add the metric +
doc row + ceiling bump?" Answer as given (dispatcher, verbatim excerpt): "approved, all of it (my decision as
dispatcher; record it as such): a separate counter phaze.analysis.embeddings.dropped{embedding_stage=inference|encode|assembly},
plus the catalogue row and the SERIES_CEILING bump ... The isolation design is approved too: on a fused-call failure,
re-sweep that window with the plain wrapper after releasing the fused graph (one graph at a time, genre unchanged);
drop per window on an encode failure; drop the file key on an assembly failure; and with the option off, the exact
current path." Durable record: bead phaze-l5mzm. The ceilings moved with it: per instance 8,617 → 8,620, analysis
block 2,295 → 2,298, ceiling 24,682 → 24,706 (`docs/telemetry/metric-catalogue.md` §3, `docs/telemetry/exporter.md`,
`docs/design/0017-telemetry-export-topology.md` §8b).

**Tests.** `tests/analyze/services/pipeline/test_embedding_failure_isolation.py`: one test per stage, the re-sweep's
one-graph residency, the option-off path, and the end-to-end acceptance test through `analyze_file`. Each was seen to
fail against a hand-planted version of the defect it guards: no private kill list, the retry built while the fused
graph was still resident, an unguarded encode, an unguarded assembly, and the option off running the fused classifier.
`tests/analyze/services/pipeline/test_embeddings_real_models.py`: real graphs, per-window equality with a direct graph
call, and flat peak RSS across repeated multi-chunk runs with the option on.

**The general form** is §10's, with one addition. When turning secondary output on changes the code that produces
primary output, the fallback for a secondary failure must be the primary path as it was without the option, not a
skipped window.

## 12. One tempo octave per window: reconciling the tracker's two calls (phaze-fe20e)

Written by the implementing seat of phaze-fe20e; open to review except where an operator decision (2026-12-11 or
2026-12-12, recorded on phaze-fe20e) is cited below.

**The defect.** The fine pass calls `RhythmExtractor2013` twice per 30 s window: once on the window's own samples (its
`bpm`) and once on a buffer pre-rolled by `BEAT_PREROLL_SEC` (its ticks). The tracker picks its metrical level per call,
so the two calls over the same audio can read an exact octave apart. The window then stores a `bpm` at one octave and
draws its ticks at the other. Measured on 11 samples: 39 of 1,786 windows, in 6 files.

**What changed** (`services/analysis.py` `_retrack_off_octave_windows`, `services/beat_grid.py`):

- A window is a target only when its two calls are an EXACT octave apart. `exact_octave_offset` accepts a power-of-two
  ratio only within the two tempos' frame rounding (`tempo_resolution_octaves`, half a 512-sample frame step at
  44.1 kHz). On the 44 synthetic runs, the worst true octave used 62 % of that bound. The pinned 150 to 70 BPM seam
  (0.0995 octave off 2:1, bound 0.031) is correctly not an octave. A 3:2 split is never a target.
- The kept reading is the FASTER of the two, and it uses nothing from any other window.
- The target is re-measured, by the same `_measure_fine_window`, with a tracker confined to `retrack_band(aim)`. The band
  is about ±log2(4/3)/2 octave around the kept reading, so the tracker cannot land on the 2:3, 3:4, 4:3 or 3:2 level.
  The tracker places the ticks from the audio; nothing is doubled or halved arithmetically. Every aim the fine pass can
  produce gets a band that excludes all four levels. Those aims are the faster of two readings within the native
  tracker's 40 to 208 BPM, so roughly 80 to 216 BPM. Only the clamped bands, below 45 or above 240 BPM, cannot exclude
  them, and no aim reaches those bands. Below about 69 BPM the band is widened evenly to 20 BPM, the narrowest the
  installed essentia accepts (`TempoTapDegara` refuses `maxTempo < minTempo + 20`). A-long-4 found this limit: a
  refused configuration that would have failed the whole file.
- A re-measurement is used only when it can be trusted. The window keeps its first measurement, and a log line records
  why, when any of these happens:
  - the confined tracker cannot be built;
  - the window cannot be decoded or measured;
  - either re-tracked reading lands outside its band (`within_band`, which allows one frame of rounding at each edge);
  - the first measurement was an **anchor** of §8's window selection (phaze-0xijg) and the re-track is not, so a
    measured grid would otherwise be traded for a gap. One A-long-3 window did exactly that under an earlier, wider
    version of the rule.
- A low-confidence window is re-tracked like any other. Its `bpm` is stored either way. Its re-tracked ticks,
  confidence and audibility go to `select_window_beats`, which decides, as it would for a first measurement, whether
  they enter the grid.
- Nothing else moves. A window whose two calls agree, at whatever octave, is kept as measured. A window outside the
  file's octave class is logged as an octave inconsistency. That class comes from `octave_reference`, the folded median,
  and it is used only for this label. No window is folded toward the file or its neighbours.

**Operator decisions.** All were put on 2026-12-11 and 2026-12-12 by dispatcher t73 through AskUserQuestion. The durable record is the
operator-decision comments on bead phaze-fe20e, and, for the listening result, on phaze-rozgt as well. Each entry
below gives the question as put and the selected label.

- 2026-12-11, listening test on click excerpts rendered at both candidate tempos. Selected: A-short-3 "~166 both, same
  pulse"; A-short-4 "~180 both, same pulse"; B-opus "~160 both, same pulse". The file's majority (median) octave is
  therefore the wrong one on 2 of the 3 judged samples.
- 2026-12-11. Q: "Your listening answers: A-short-3 at ~166 (its majority, so correct), but A-short-4 at ~180 (its
  majority reads 92) and B-opus at ~160 (its majority reads 80). On 2 of 3 files the majority octave is the WRONG one.
  The earlier decision, 'Majority now, follow-up', would therefore actively fold A-short-4's correct 178 intro down to
  90, and B-opus's correct 161 windows down to 80: consistent, but at the octave you don't hear. (The stored track BPM,
  the median, is already at that wrong octave on both today.) What should phaze-fe20e do?" Selected: "Fix exact errors
  only, no fold". This supersedes the earlier "Majority now, follow-up (Recommended)".
- 2026-12-11. Q (excerpt): "... The proposed rule B' judges 'exact octave' by the tracker's frame resolution ... It
  counts the two calls as disagreeing only when they are an exact octave apart, and it confines the re-track to a
  narrow band so it can't land on a triplet level. The pinned 150->70 test still passes. Approve B' for whichever
  octave choice you picked above?" Selected: "Approve B' (Recommended)".
- 2026-12-11. Q: "phaze-fe20e: in 12 windows, the tracker's two passes over the same audio disagree by an exact octave.
  Which reading should be kept? In the 5 of those windows that are in files you listened to, the FASTER reading matched
  what you heard 5 of 5 times, the window's own bpm 3 of 5, and the other pass's beats 2 of 5. Choosing the faster
  reading also moves the stored bpm up an octave in 6 windows, and the file's track BPM can shift slightly." Selected:
  "Faster octave wins (Recommended)". The question counted 12 windows, from the samples measured by then. The final
  count over 11 samples is 39.
- 2026-12-12, criterion 4 narrowed. Q: "phaze-fe20e's criterion 4 asks for before/after tempo numbers on all 12
  samples. 11 are done. B-webm can't be measured on this Mac: the UNCHANGED production decode (before any fe20e code
  runs) aborted twice inside essentia's streaming decoder, after about 70 min, at 4.28 GiB peak memory. The same file
  completed fine on [host-prod] in the phaze-dqwcv sample, so this looks like a Mac/essentia-build problem, not fe20e's.
  Narrow criterion 4 to 11 samples?" Selected: "Accept 11 samples (Recommended)". The abort is phaze-tdz9k.
- 2026-12-12, criterion 4 amended. Q: "fe20e's 11-sample results: every one of the 38 windows where the tracker's two
  passes disagree by an exact octave was fixed; none failed or left its allowed range. Criterion 4 says the remaining
  differences must be explained 'by gaps or real tempo changes only'. Two other kinds remain: whole sections at another
  octave (for example A-short-4's 178 intro and B-opus's 161 windows, which you heard as right) and windows whose two
  passes are split by a 3:2 ratio. Both are left as they are and labelled, as your 'Fix exact errors only, no fold' and
  the approved rule B' require. Is that decision enough to cover them under criterion 4?" Selected: "Yes, covered".
  The question was put on the measurement made before phaze-0xijg landed. It counted 38 windows; on the landed base
  the count is 39, and every one was fixed.
- Choosing the octave a listener hears for a whole file is phaze-rozgt, not this bead.

**Measured before and after** on the 11 samples, with B-webm excluded as decided above. The measurement is local, on
real essentia, on the tree that lands (phaze-0xijg included). "Before" is the production fine pass with the re-track
patched out. "After" is the production `_retrack_off_octave_windows` applied to those same windows. Contiguous mean
excludes gap intervals.

| sample | track BPM | span-average | contiguous mean | gaps (count, s) | exact splits re-tracked |
| --- | --- | --- | --- | --- | --- |
| A-short-1 | 121.0 → 121.0 | 120.99 → 120.99 | 120.99 → 120.99 | 0 → 0 | 0 |
| A-short-2 | 105.8 → 105.8 | no grid | no grid | (0 of 26 windows drawn) | 0 |
| A-short-3 | 165.6 → 165.6 | 138.67 → 140.67 | 145.75 → 147.88 | 31 (72.5 s) → 31 (72.5 s) | 1 of 1 |
| A-short-4 | 92.1 → 92.1 | 101.09 → 102.70 | 101.22 → 102.84 | 5 (5.1 s) → 5 (5.1 s) | 1 of 1 |
| A-long-1 | 126.0 → 126.0 | 122.52 → 122.52 | 124.77 → 124.77 | 10 (68.6 s) → 10 (68.6 s) | 0 |
| A-long-2 | 130.9 → 130.9 | 130.28 → 130.28 | 130.44 → 130.44 | 11 (10.9 s) → 11 (10.9 s) | 0 |
| A-long-3 | 136.9 → 136.9 | 133.20 → 133.77 | 133.77 → 134.34 | 29 (58.0 s) → 29 (58.0 s) | 5 of 5 |
| A-long-4 | 135.9 → 135.9 | 128.74 → 130.02 | 129.90 → 131.19 | 70 (278.2 s) → 74 (281.1 s) | 26 of 26 |
| B-mkv | 141.1 → 143.4 | 122.89 → 126.14 | 129.72 → 133.18 | 14 (51.2 s) → 14 (51.2 s) | 3 of 3 |
| B-mp4 | 108.2 → 108.2 | no grid | no grid | (0 of 23 windows drawn) | 0 |
| B-opus | 80.1 → 80.1 | 98.13 → 100.13 | 101.07 → 103.14 | 8 (39.6 s) → 8 (39.6 s) | 3 of 3 |

Every remaining difference between span-average and track BPM has a named cause:

1. **Gaps.** Span-average counts gap time. A-short-2 and B-mp4 draw no window at all: no anchor, so §8's selection keeps
   nothing. A-long-4 gained four seam gaps of 0.64 to 0.80 s next to re-tracked windows (phaze-dxk8k's one-beat seam
   cause).
2. **Real tempo changes.** In-class tick tempos span 97.5 to 178.2 BPM on A-long-3, 97.5 to 161.5 on A-long-4 and
   136.0 to 184.6 on B-mkv.
3. **Octave inconsistencies kept by decision** ("Fix exact errors only, no fold"; criterion 4 amended, "Yes,
   covered"). These are windows whose two calls agree, at a level outside the file's class, kept and labelled. Drawn
   ones:
   - A-long-4: 76 (48 at 1:2, 28 at 2:3);
   - A-long-3: 14 (9 at 2:3, 5 at 1:2);
   - B-opus: 10 (all at 2:1: the 161 BPM windows the operator heard as right);
   - B-mkv: 9 (1:2);
   - A-short-3: 8 (7 at 1:2, 1 at 2:3);
   - A-short-4: 7 (at 2:1: the 178 BPM intro the operator heard as right);
   - A-long-1 and A-long-2: 2 each (1:2).

   A further 9 such windows are not drawn.
4. **Non-exact splits kept by rule B'** (same amendment). These are calls still apart by a ratio that is not an exact
   octave:
   - A-long-4: 15 (13 at 3:2 or 2:3, mostly 139.7 against 92.3; w79 at 1.714; w693 at 0.566);
   - B-mkv: 2 (2:3 at 0.664 and 0.582);
   - B-mp4: 2 (3:2);
   - B-opus: 1 (2:3);
   - A-short-2: 1 (1.836);
   - A-long-1, A-long-2, A-long-3: one each at 0.555, 0.489 and 0.512. The last two are near 1:2 but beyond the two
     tempos' frame rounding, so they are not counted as exact.

B-mkv's track BPM moves because two windows' stored `bpm` moved from 84.0 up to their ticks' tempo (165.5 and 165.9).
That is the shift the decision anticipated. B-mkv w2, a low-confidence window (0.76) with bpm 184.6 and ticks 92.3, is
the one target phaze-0xijg added. Re-tracked, it reads 184.6 for both, at confidence 1.70.

**Blast radius.** This changes the fine-pass path for every analyzed file. The target test runs on every file, and the
output changes only for windows whose two calls are an exact octave apart: 39 of 1,786 windows on the 11 samples, in
6 files. What currently works that this could break:

- every other window's `bpm`, key and ticks, which stay untouched because only targets are re-measured;
- the file's analysis itself: every failure of the re-track keeps the first measurement, and a refused tracker no
  longer propagates.

Its cost is one extra decode of the target windows: 109.9 s on A-long-4's 2,946 s fine pass, and 18.7 s on B-opus's
57.2 s. The tests that prove it:

- `tests/analyze/services/pipeline/test_beat_grid_octaves.py`:
  - a file in one octave constructs no second tracker;
  - no window is folded toward its neighbours;
  - each keep-first path, including a refused tracker, a re-track outside its band and a lost anchor;
  - a low-confidence split, which is re-tracked and handed to the selection;
  - 3:2 is not an octave;
  - every reachable band excludes the four triplet levels, and the real tracker accepts every band from 20 to 400 BPM.
- On real essentia: `test_a_window_split_across_its_two_calls_is_reconciled_on_real_essentia` and its control,
  `test_the_split_fixture_really_splits_without_the_fix`.
- The pinned `test_beat_grid_real_essentia.py::test_a_tempo_drop_of_more_than_2x_at_a_seam_records_no_fake_gaps`.

**Acceptance criterion 3** ("decided on real audio") is discharged in the way the operator accepted: committed
real-essentia tests on generated audio, plus the recorded local measurements above, by sample label only.

**The general form.** A tracker's parameters are part of its input domain. A value derived from data (here, a band
from a tempo) must be checked against what the installed build accepts across the whole range the data can reach, not
only at the values the first samples produced. A correction that re-measures must also check that the re-measurement
landed where it aimed before trusting it, since a confined tracker can still answer at a neighbouring level. And when
another change redefines a field the correction reads (here phaze-0xijg, after which `beats` no longer implies
"confident"), the correction's guards must be restated in the field's new terms, not left to pass on the old ones.
