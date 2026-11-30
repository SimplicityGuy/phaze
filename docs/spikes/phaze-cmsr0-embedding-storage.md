# Spike: how should per-window embeddings be stored and queried?

- **Bead:** `phaze-cmsr0` (molecule `phaze-vizce`; sibling `phaze-webi9` settles whether the embedding can be read at all)
- **Date:** 2026-11-10; revised 2026-11-11 after review (archive scale corrected, verdict re-checked)
- **Tree:** branch `wt/bead/issue/phaze-cmsr0`, forked at `44caf4d2`
- **Status:** investigation only. No product code, migration, compose, CI or `pyproject.toml` change. Every script lived in the session scratchpad.
- **Builds on:** `docs/spikes/phaze-ytgo.6-vector-index.md` (pgvector at track and window scale, HNSW/IVFFlat, build memory) and `docs/design/0026-subwindow-mood-and-beat-grid.md` (per-window child-table precedent and its measured sizes). Neither is repeated here; this record measures what they leave open for **per-window** rows on the current stack, and gives the infrastructure each option touches.

> **Revision note, 2026-11-11.** The first version sized the archive from 11,492.2 h across 11,412 files (`docs/design/0002-fingerprint-removal.md`, measured 2026-07-28). A read-only production query on 2026-11-11 returned **101,000 files with a duration and 121,572.3 h**, about 10.6x more. This revision uses the new figure as the only scale, recomputes every archive-level number from the unchanged per-row measurements, and re-checks the verdict. The first version's verdict did **not** survive intact: interactive window-level similarity at the coarse tier now needs an index (Verdict, Recommendation 3). The old figure is kept only here as a record of what changed.

## Question

If phaze stores one embedding per analysis window (and possibly per 15 s sub-window), which storage shape should it use: the pgvector extension, a float16 `bytea` column, or an exported columnar file? For the real archive, how big is each, what infrastructure does each change, and which nearest-neighbour queries can each one serve?

**Assumption carried in, not re-measured here:** the embedding is 1280-dimensional, from `discogs-effnet-bs64-1` (`docs/spikes/phaze-ytgo.2-essentia-embeddings.md`, output node `PartitionedCall:1`). Whether the deployed graph yields it on both images is `phaze-webi9`'s question. Every size below is linear in the dimension, and the per-row formula is given so the numbers can be redone if that spike reports otherwise.

## Method

**Environment.** PostgreSQL 18.6 (aarch64, Alpine/musl), pgvector 0.8.1 from Alpine's `postgresql-pgvector` package, in a throwaway container `phaze-cmsr0-pg` on loopback port 5558. It was built with the three-line Dockerfile recipe from `docs/spikes/phaze-ytgo.6-vector-index.md` E1. It is separate from the shared test harness, which cannot create the extension (below). Settings: `shared_buffers=512MB`, `maintenance_work_mem=768MB`, `--shm-size 1g`, `jit=off`. The host was heavily loaded throughout (load average 52 to 81), so **every timing below is pessimistic and unrepeatable; only the byte counts are hardware-independent.**

**Data.** Synthetic: 20,000 rows (200 files x 100 windows), 1280-d unit-normalised Gaussian vectors, seeded. No production connection, no archive audio, no archive identifiers. Size per row is flat in the row count for fixed-width types (E6 of `phaze-ytgo.6` measured this), so per-row constants are measured once and multiplied. Synthetic random vectors are the **incompressible, worst-case** input for TOAST compression and for parquet encodings, and a **harder-than-real** case for ANN recall (`phaze-ytgo.6` E5: ~10 recall points).

**Shapes measured**, all in an identical child table `(file_id uuid, window_index int, emb ...)` with primary key `(file_id, window_index)`, the `analysis_subwindow` shape of the ADR-0026 (sub-window mood and beat grid) record:

| Shape | Column |
|---|---|
| `vector` | `vector(1280)` (float32) |
| `halfvec` | `halfvec(1280)` (float16) |
| `bytea` | `bytea`, 2,560 B = 1280 x float16, little-endian |
| `real[]` | `real[]`, 1280 elements |
| columnar file | parquet, `fixed_size_list<float16>[1280]` and float32, with and without zstd (pyarrow 26.0.1, run in an isolated `uv run --no-project` environment, not added to phaze's dependencies); and a raw `.npy` float16 matrix |

**Archive scale** is **121,572.3 h across 101,000 files with a duration**, measured on 2026-11-11 by the dispatcher (this seat does not connect to production) with this read-only query:

```sql
SELECT count(*) AS files_with_duration, round(sum(duration) / 3600.0, 1) AS audio_hours
FROM metadata WHERE duration IS NOT NULL;
```

No growth case is given: there is no stated basis for one. Previously recorded figures (11,492.2 h on 2026-07-28; a 120,429.1 h set-like inventory in `docs/spikes/phaze-5rhjq-collapse-ratio.md`) are superseded by this measurement.

Rows per audio hour by tier: coarse 180 s = **20**; fine 30 s = **120**; sub-window 15 s = **240** (the ADR-0026 (sub-window mood and beat grid) slice length). Rows = hours x rows/hour. These are the row counts of an exhaustive pass over every file with a duration; they are upper bounds on today's stored windows, since analysis has strided long files (`phaze-ytgo.6` E2: 97.5% coarse and 51.5% fine coverage when measured).

## Evidence

### E1. Bytes per row, measured (`pg_total_relation_size`: heap + TOAST + primary key)

| Shape | Total per row | Of which payload column | Index on the vector |
|---|---|---|---|
| `vector(1280)` | **6,326.3 B** | 5,124 B | HNSW (m=16, ef_construction=64): **8,192.4 B/row** |
| `halfvec(1280)` | **2,890.1 B** | 2,564 B | HNSW: **4,096.4 B/row** |
| `bytea` float16 | **2,890.1 B** | 2,560 B | none |
| `real[]` float32 | **6,326.3 B** | 5,124 B | none |
| parquet float16, uncompressed / zstd | **2,416.1 / 2,414.5 B** | | none |
| parquet float32, uncompressed / zstd | **5,162.5 / 4,783.5 B** | | none |
| `.npy` float16 | **2,560.0 B** | | none |

All four Postgres shapes land in TOAST (`attstorage` = `x` or `e`; every row exceeds the ~2 KB threshold), so the heap stays 1,368,064 B for 20,000 rows (68 B/row) and the vector payload sits out of line. The HNSW figures match `phaze-ytgo.6` E6 (8,192 and 4,096 B/row) on a different Postgres minor and pgvector patch version. Per-row formula: payload `2 x dim` (float16) or `4 x dim` (float32), plus about 330 B of tuple, TOAST-chunk and key overhead.

Compression gave nothing on random data (the float16 parquet saving over the raw 2,560 B is exponent-byte entropy, 5.6%). Real embeddings may compress somewhat; that was not measured and the sizes above are conservative.

### E2. Archive size, derived

Multiplication of E1's measured per-row bytes by the row counts at **121,572.3 h**, decimal GB (1 GB = 10^9 B); the last column is decimal KB (1 KB = 10^3 B), rows per audio hour x E1's bytes per row (for example 20 x 2,890.1 B = 57.8 KB). Index = HNSW (m=16, ef_construction=64).

| Tier | Rows | `bytea` / `halfvec` data | `vector` / `real[]` data | HNSW on `halfvec` | HNSW on `vector` | parquet f16 | Per audio hour (`halfvec` / `vector`) |
|---|---|---|---|---|---|---|---|
| Coarse 180 s | 2,431,446 | **7.03 GB** | 15.38 GB | 9.96 GB | 19.92 GB | 5.87 GB | 57.8 / 126.5 KB |
| Fine 30 s | 14,588,676 | **42.16 GB** | 92.29 GB | 59.76 GB | 119.52 GB | 35.25 GB | 346.8 / 759.2 KB |
| Sub-window 15 s | 29,177,352 | **84.33 GB** | 184.58 GB | 119.52 GB | 239.03 GB | 70.50 GB | 693.6 / 1,518.3 KB |

A **file-level pooled vector** (one mean vector per file, an option rather than a tier) is 101,000 rows x 2,890.1 B = **0.29 GB**.

For scale, `phaze-ytgo.6` recorded **47 GB free** on the production volume and a 212 MB database, both on 2026-07-26 and both now stale (the archive is 10.6x larger than the figure that spike's own derivations assumed in places). **The free-space figure must be re-read before any tier is chosen.** Against it, as a reference only: coarse `halfvec` data plus index is 17.0 GB, fine is 101.9 GB, 15 s is 203.9 GB.

### E3. Queries, measured on 20,000 rows (loaded host, so latencies are upper bounds)

| Query | `halfvec` | `vector` | `bytea` (app-side) | `real[]` |
|---|---|---|---|---|
| Per-file fetch, one file's 100 windows, p50 / p95 | 15.9 / 44.8 ms | 12.1 / 23.6 ms | **7.4 / 16.1 ms** | 40.4 / 126.1 ms |
| kNN top-11, HNSW (`ef_search=100`), p50 / p95 | 7.7 / 11.7 ms | 14.3 / 28.5 ms | not supported in SQL | not supported in SQL |
| kNN top-11, exact sequential scan in SQL, p50 / p95 | 7.4 / 10.7 ms | 10.1 / 13.6 ms | not supported in SQL | not supported in SQL |
| kNN, exact, numpy over the loaded matrix, per query | | | **5.4 ms** (after a one-off 0.72 s fetch of all 20,000 rows) | 17.6 s to fetch all rows (a client-side decode of 25.6 M floats) |
| HNSW build | 49.4 s | 70.2 s | n/a | n/a |
| HNSW recall@10 against exact, 30 queries, synthetic | 0.900 | 0.885 | n/a | n/a |

Read-outs:

- At 20,000 rows HNSW is **not** faster than an exact scan (7.7 ms against 7.4 ms on `halfvec`). The index is a convenience that starts to matter only as the row count grows; the exact scan is linear, about 7.4 ms per 20,000 rows, which scales to **~0.90 s at the coarse tier (2,431,446 rows)**, **~5.4 s at the fine tier (14,588,676)** and **~10.8 s at the 15 s tier (29,177,352)** if the table stays cached. That scaling is arithmetic on a measured constant, not a measurement at those sizes. Against the 200 ms p95 interactive budget recorded in `phaze-ytgo.6`, an exact window-level scan fails from the coarse tier up.
- The recall figures (0.885 / 0.900) are on random vectors, the hard case. `phaze-ytgo.6` measured 0.991 on real vectors at 153,203 rows. They are not evidence about real recall.
- `real[]` is the worst option on every axis: the same bytes as float32 `vector`, no distance operator, and the slowest fetch.
- The dedup all-pairs pass was **not re-run** (CPU-heavy, and the host was loaded). From `phaze-ytgo.6` E7's measured 202 s at 150,000 rows (unloaded M1 Pro, O(n^2)), the exact all-pairs top-10 costs about **14.7 h at 2,431,446 rows (coarse)**, **531 h (22 days) at 14,588,676 (fine)**, and **2,123 h at 29,177,352 (15 s)**, against **~92 s for 101,000 file-level vectors**. Those are scaled figures only.

### E4. Which nearest-neighbour queries phaze would run, and which option serves each

| Query | Shape | `halfvec` + HNSW | `bytea` f16 | columnar file |
|---|---|---|---|---|
| "Sounds like this window" (interactive, top-k across the archive, k about 10 to 50) | one probe vs all rows | **yes**, SQL, ANN or exact | only by holding the matrix in the app process (6.22 GB at coarse; 37.35 GB at fine) and an exact numpy pass (5.4 ms per 20,000 rows, so **~0.66 s at coarse, ~4.0 s at fine**); not interactive | no (offline load) |
| Near-duplicate detection (offline, all pairs or all-vs-nearest) | batch | yes, one ANN probe per row; exact all-pairs is 14.7 h at coarse | exact numpy: 14.7 h at coarse, not practical at fine; **file-level pooled vectors: ~92 s** | yes, DuckDB or numpy, no database load; same O(n^2) |
| Windows of one file (timeline, segment pooling, per-track vectors) | key scan | yes | **yes, fastest measured** | awkward (row-group scan) |
| Per-track or per-segment mean (pool windows by time range) | range read then mean | needs `avg(halfvec)` (pgvector 0.8 provides `avg` for `vector`/`halfvec`) or app-side | app-side | app-side |
| Set-to-set resemblance (two files' window sets) | small-by-small | yes, exact | yes | yes |
| Filter + kNN ("sounds like this, within this label or genre") | kNN with a predicate | works, but a filtered HNSW scan can return fewer than k rows (iterative scans exist in 0.8; not measured) | app-side, trivial | app-side |

At 121,572.3 h, **window-level "sounds like" and window-level dedup both need an index** (or a restriction to file-level vectors). Key scans and set-to-set comparisons do not.

### E5. Infrastructure each option touches

**Today the repo has no vector support, and the shared harness cannot create it.** Measured on the harness container: `pg_available_extensions` returns no `vector` row on `phaze-test-db` (`postgres:18-alpine`); on production, `phaze-ytgo.6` E1 measured the same. The test database is built with `Base.metadata.create_all` (`tests/conftest.py:363`), and no test fixture or provisioning script creates an extension today (`pg_trgm` is created only by the baseline migration, `alembic/versions/039_baseline_schema.py`, and exercised in `tests/integration/test_migrations/test_baseline_schema.py`).

**pgvector (`vector` / `halfvec`)** changes these files, 11 existing files plus 1 new (rows 7 and 9 name more than one file):

| # | File | Change |
|---|---|---|
| 1 | new `docker/postgres/Dockerfile` (path illustrative) | the 3-line recipe, +37 MB (425 MB to 462 MB, measured here) |
| 2 | `docker-compose.yml` | postgres `image:` becomes a published phaze image; `shm_size` (256m today) must cover `maintenance_work_mem` for HNSW builds (`phaze-ytgo.6` E1) |
| 3 | `.github/workflows/tests.yml` | **two** service containers (`image: postgres:18-alpine` at the `tests` and the second job). Actions service containers cannot be built, so the custom image must be published first |
| 4 | `.github/workflows/docker-publish.yml` | build and publish the postgres image alongside the app image |
| 5 | `justfile` | `postgres_image` variable plus every literal (the file has 10 matches for the postgres image variable or pin; `grep -c "postgres:18-alpine"` finds 1 literal) |
| 6 | `scripts/integration-test-harness.sh` | `pg_image` default (3 references) |
| 7 | `scripts/ensure-pg-database.sh` / `scripts/provision-test-seat.sh` / `tests/conftest.py` | `CREATE EXTENSION vector` in every per-seat database before `create_all`, and in the migrations test database; today nothing does this |
| 8 | `tests/agents/deployment/test_postgres_image_pin.py` | the three-way pin guard (justfile, compose, CI) and its "service containers cannot be built" documentation assertion |
| 9 | `scripts/benchmark-db.sh`, `scripts/test-db-gc.sh` | image argument and age-clock comments that name the current image |
| + | one Alembic migration | `CREATE EXTENSION IF NOT EXISTS vector` first; requires a role allowed to create the extension |

Count: **12 files touched (11 existing + 1 new Dockerfile) plus 1 migration** (existing, by row: 1 each in rows 2 to 6 and 8, 3 in row 7, 2 in row 9, so 6 + 3 + 2 = 11), and **5 environments of three kinds** (production compose, 1; CI, **2** service containers; local, the test harness and the integration harness, 2). `docker-compose.dev.yml`, `docker-compose.agent.yml` and `docker-compose.cloud-agent.yml` have no postgres service and do not change. Operationally it also adds a build-memory rule: an HNSW build needs `maintenance_work_mem` above the graph size (8,192.4 B/row `vector`, 4,096.4 `halfvec`) or it either fails on `/dev/shm` or crawls (`phaze-ytgo.6` E9).

**float16 `bytea`** changes **no infrastructure**. It needs one Alembic migration creating the child table (as `alembic/versions/098_subwindow_mood_and_beat_grid.py` did for the ADR-0026 (sub-window mood and beat grid) tables), one model, and a codec (`numpy.float16` `tobytes` / `frombuffer`, endianness fixed to little). No compose, CI, harness, image or role change.

**Exported columnar file (parquet or `.npy`)** needs no change to Postgres, compose or the harness, but it is **not a store**: it adds a writer job, a file location and a refresh policy; it has no transactional link to `files`, so the lifecycle the ADR-0026 (sub-window mood and beat grid) record requires (cascade on file delete, `invalidate_content_state` on changed bytes, `_merge_children` on duplicate merge) would have to be re-implemented in file form. It adds a reader dependency (pyarrow, or DuckDB) that phaze does not have today; this spike used pyarrow only in a throwaway environment.

## Verdict

**GO** on storing per-window embeddings, with the **coarse tier as the first tier** and a **float16 `bytea` child table as the store**. **pgvector is conditional, no longer a flat NO-GO**: the first version's reasoning that an exact pass serves the coarse tier does not hold at 2,431,446 rows. Whether to adopt it depends on one requirement the decision bead must state.

Re-check of the first version against the corrected scale, claim by claim:

1. **Size is still not the discriminator, and the coarse tier is still affordable.** `bytea` and `halfvec` are the same bytes (2,890.1 B/row): coarse **7.03 GB**, fine **42.16 GB**, 15 s **84.33 GB**. Holds. Coarse-first still holds on size and on the ADR-0026 (sub-window mood and beat grid) record's argument that no consumer yet needs a finer embedding; fine and 15 s now cost 42 and 84 GB of data (60 and 120 GB more of HNSW if indexed) and stay deferred.
2. **"Only interactive similarity needs an index, and at coarse it does not" FAILS.** Exact window-level kNN at the coarse tier is ~0.90 s in SQL and ~0.66 s app-side with a 6.22 GB resident matrix, against a 200 ms budget. The first version put it at ~85 ms and ~62 ms. A coarse-tier "sounds like this window" query therefore needs pgvector (`halfvec` + HNSW: 7.03 GB data + 9.96 GB graph = **17.0 GB**).
3. **"Dedup does not need an index" FAILS at window level**: exact all-pairs is 14.7 h at coarse. It still holds at **file level** (~92 s for 101,000 vectors), and file-level pooling needs no extension: 0.29 GB, ~37 ms exact scan in SQL.
4. **"`bytea` converts losslessly to `halfvec` later" HOLDS** and is now the decisive reason to start with `bytea`: the 7.03 GB table converts server-side in one pass whenever an index is wanted, with no information loss.

So the choice turns on a requirement, not on size: **file-level similarity and dedup need no new infrastructure; window-level similarity at the coarse tier or finer needs pgvector** (12 files plus 1 migration, a published image, a harness change; E5) plus a build memory budget near the 9.96 GB graph (`phaze-ytgo.6` E9) and a re-read of free disk.

## Recommendation

1. **Store** one row per coarse window in a child table keyed `(file_id, window_index)` with `emb bytea NOT NULL` (1280 x float16, little-endian, fixed length; 7.03 GB at 121,572.3 h). Follow the ADR-0026 (sub-window mood and beat grid) record: no FK to `analysis_window`, `ON DELETE CASCADE` on `files`, deleted by `invalidate_content_state`, moved by `_merge_children`, replaced wholesale on re-analysis. Add `CHECK (octet_length(emb) = 2560)`, and store the dimension and model id so a model change cannot be misread. Do **not** put the vector on `analysis_window` itself.
2. **Add a file-level pooled vector** (one row per file, `bytea`, 0.29 GB) if the decision bead wants file-level "sounds like" or dedup: it serves both with no extension (exact scan ~37 ms, all-pairs ~92 s, both scaled from measurements at 20,000 and 150,000 rows). How it should be pooled, and whether a mean of window vectors keeps duplicate detection quality, is **not measured** here.
3. **Make pgvector an explicit decision for the decision bead**, keyed to this question: *is window-level similarity across the archive (which window of which set sounds like this one) a requirement?* If yes, adopt pgvector at the coarse tier: `halfvec(1280)` (never `vector`), HNSW `m=16, ef_construction=64`, the change set in E5 (12 files plus 1 migration), a published Postgres image first, `maintenance_work_mem` above the 9.96 GB graph and a larger `shm_size`, after re-reading free disk (17.0 GB at coarse). If no, do not adopt it. Either way the `bytea` table stays the system of record and converts in place.
4. **Defer the fine (30 s) and 15 s tiers.** 42.16 GB and 84.33 GB of data, 14,588,676 and 29,177,352 rows, and 102 GB / 204 GB with an index. At the 15 s tier ADR-0026 (sub-window mood and beat grid) already adds 29,177,352 mood rows; no consumer needs a per-15 s embedding. An exact window-level scan is 5.4 s and 10.8 s there, and HNSW at fine would not build on the benchmark hardware of `phaze-ytgo.6` (E9).
5. **Do not use `real[]`.** Float32 size, no distance operator, slowest fetch.
6. **Columnar export** (parquet float16, 2,416.1 B/row, 5.87 GB at coarse) only as an offline dump, never the system of record. Its exact all-pairs cost is the same O(n^2).

## Not measured, and why

| # | Gap | Why | Who |
|---|---|---|---|
| O1 | Free disk on the production volume | the 47 GB figure is from 2026-07-26 and stale | dispatcher request |
| O2 | The embedding dimension (1280) in this environment, on both images | `phaze-webi9`'s scope | `phaze-webi9` |
| O3 | Real-embedding compressibility, real HNSW recall and file-level pooling quality | synthetic vectors only; no archive audio allowed | a later spike with embeddings from `phaze-webi9`'s runs |
| O4 | Query latency and HNSW build at 2,431,446 rows | measured on 20,000 rows on a loaded host and scaled linearly; HNSW build at this size was never run | the decision bead, if pgvector is chosen |
| O5 | Filtered kNN with HNSW (the "fewer than k rows" case) and iterative scans | out of scope unless pgvector is adopted | only if recommendation 3 triggers |
| O6 | All-pairs dedup re-run | CPU-heavy on a loaded host; scaled from `phaze-ytgo.6` E7 | scaled figures only |

## The general form

Two lessons, one recorded here and one from this revision. First, an extension's cost is not its bytes: float16 in an ordinary column and in an extension type are the same bytes (2,890.1 B per row), and what differs is the number of environments that must agree on an image. Second, **a spike's verdict is a function of its scale input, and a scale taken from an old record is a claim**: the first version's verdict was correct at 11,492.2 h and wrong at 121,572.3 h, because two of its four reasons depended on a row count that had moved 10.6x. Sizes scaled linearly and survived; latencies and all-pairs costs scaled with the row count (or its square) and did not. Query the scale at the time of the decision, and re-run each verdict claim against it. This sits beside the ADR-0026 (sub-window mood and beat grid) record's attribution lesson and CLAUDE.md's rule that a belief carried from another time or system is a claim, not knowledge.
