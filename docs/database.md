# Database

> The legacy source-specific acquisition path is retired; [the retirement decision](design/0024-tracklist-source-retirement.md) preserves that boundary. Current registered-provider policy and durable global lookup are described in [Global tracklist providers](global-tracklist-providers.md). Historical evidence does not itself authorize external requests.


phaze persists all state in PostgreSQL (18+) accessed asynchronously via SQLAlchemy 2.0
(`postgresql+asyncpg://`). Models live in `src/phaze/models/`; schema changes are managed
by Alembic using the async template (`alembic/`). Mutable operational models use `created_at` / `updated_at` through `TimestampMixin`. Immutable observations, append-only events and association/cache records deliberately inherit `Base` directly. Models share the constraint naming convention defined in
`src/phaze/models/base.py`.

## Schema

| Table                 | Description                                                            |
|-----------------------|-----------------------------------------------------------------------|
| `agents`              | Distributed worker (file-server) identities that own files and scans  |
| `deployments`         | Host-observed Phaze container, package, and immutable running-image identity |
| `files`               | Central file records; per-stage status is derived on read (no `state` column) |
| `scan_batches`        | Scan operation progress and status (`ScanStatus`)                     |
| `orphan_companion_diagnostics` | Metadata-only accepted companion paths skipped because their directory had no media; owned by a scan batch |
| `metadata`            | Audio tag metadata (1:1 with `files`)                                  |
| `analysis`            | BPM, key, mood, ranked style scores and dominant style (1:1 with `files`) |
| `analysis_window`     | Per-window time series plus nullable energy and mood score projections (1:many with `files`, `ON DELETE CASCADE`) |
| `analysis_subwindow`  | Mood per fixed 15 s sub-window of each coarse window, positional in `MOOD_ORDER` (1:many with `files`, `ON DELETE CASCADE`) |
| `analysis_beat_grid`  | One continuous file-relative beat grid per file, float32 `real[]`, with recorded gaps (`file_id` PK/FK, 1:1 with `files`, `ON DELETE CASCADE`) |
| `analysis_embedding`  | Pooled 1280-d EffNet embedding per coarse window as little-endian float16 `bytea`, replaced on re-analysis (1:many with `files`, `ON DELETE CASCADE`) |
| `set_profile`         | Whole-set projection (`file_id` PK/FK, 1:1 with `files`, `ON DELETE CASCADE`) |
| `proposals`           | AI-generated rename/move proposals (`ProposalStatus`)                  |
| `execution_log`       | Per-proposal execution attempts and terminal status, with source/destination evidence               |
| `tag_write_log`       | Tag-write lifecycle and audit evidence (before/after tags)  |
| `cue_write_log`       | One row per CUE sheet generate click: the reviewed content digest, `queued` until the owning agent reports `written`, `noop` (the newest CUE already held these bytes) or `failed`, and the CUE path and version it wrote or matched; at most one `queued` row per file |
| `file_companions`     | Many-to-many: companion files to media files                          |
| `companion_junk_review` | The junk-companion review queue, audit trail and tombstone: one row per proposal to quarantine one companion, keyed on `(agent_id, original_path, sha256_hash)`, with no foreign key so it outlives the `files` row  |
| `companion_content_features` | What each companion file contains, read on its agent: encoding, media references, tracklist flag, junk class, content fingerprint (1:1 with `files`, `ON DELETE CASCADE`; companion feature extraction) |
| `provider_source_objects` | Opaque provider/native identities and optional current source-file binding; source history survives file deletion |
| `provider_source_reads` | Append-only read order of each source object, so a later read is decided by sequence, not by `retrieved_at` |
| `provider_source_observations` | Immutable revisioned decoded text, parsed facts/tracks, read failures and provenance |
| `provider_recording_candidates` | Pending or accepted source observations associated with each recording |
| `provider_recording_selections` | Explicit current choices for tracklists and release metadata |
| `provider_selection_events` | Append-only reviewed choices with actor, target and observation |
| `provider_acquisition_attempts` | Immutable physical-read attempts with received order, separate from deduplicated source observations |
| `remote_transport_ledgers` | One row per remote provider: reservation counter, pacing anchor, Retry-After not-before and the persistent stop only an operator clears  |
| `remote_transport_attempts` | One row per remote request, committed before it is sent; the evidence the ledger is checked against, and the rolling-window budget count |
| `remote_lookup_batches` | Durable operator-created batch scope, expansion cursor and counts |
| `remote_lookup_work` | One active recording/provider pair, conserved run identity, deferred retry time and typed result |
| `remote_lookup_memberships` | Retained membership of new or existing in-flight pairs in each batch |
| `remote_lookup_reads` | Bounded successful transport responses replayed during the same durable run without new requests |
| `companion_import_runs` | Fixed inventory boundary and durable continuation for a per-agent import run |
| `companion_import_items` | Bounded resumable source work, lease and per-kind outcome checkpoints |
| `tracklists`          | Stored tracklist metadata and historical provenance; legacy source-specific acquisition is retired  |
| `tracklist_versions`  | Versioned tracklist snapshots                                         |
| `tracklist_tracks`    | Individual tracks within a version                                    |
| `discogs_links`       | Candidate/accepted Discogs release matches per tracklist track        |
| `cloud_job`           | Per-`file_id` sidecar for the S3 object-staging / cloud-burst leg (1:1 with `files`) |
| `cloud_budget`        | Durable per-`file_id` cloud-budget ledger that **outlives** the `cloud_job` sidecar (1:1 with `files`, row exists only once a cloud chain has burned out) |
| `pipeline_stage_control` | Durable per-stage pause/priority operator intent (one row per agent pipeline stage) |
| `scheduling_ledger`   | Durable "this stage was scheduled for this item" record (recovery source of truth)  |
| `route_control`       | Single-row (`id = 'global'`) force-local routing override switch       |
| `backend_breaker`     | Per-backend control-plane-unreachable circuit breaker (`backend_id` PK; `tripped_at` NULL = closed). Tripped by reconcile, read by the drain to hold the backend, closed by the presign endpoint  |
| `dedup_resolution`    | Per-file 1:1 sidecar marking a duplicate resolved to a canonical file (marker-row existence = resolved) |
| `stage_skip`          | Per-`(file_id, stage)` sidecar marking an operator force-skip of an enrich stage      |
| `filename_convention` | Corpus-learned filename conventions (e.g. date order), keyed generically by `(scope, scope_value, convention_kind)` with a DB-derived confidence  |
| `dedup_review_plan` | Opaque, immutable keeper choice plus the complete reviewed membership snapshot (`group_hash`, `canonical_file_id`, `member_ids`), committed at most once via `committed_at` (migration `061`) |
| `runtime_config_override` | Shared durable configuration storage: 42 typed scalar settings and separately validated `provider_<id>_policy` JSON records; distinct consumers, one physical table. |

One further table shares the database but is **not** in the list above because it is not an
Alembic-managed model: **`saq_jobs`**. Since Postgres broker migration the SAQ broker is a `PostgresQueue`, and
SAQ creates and owns this table itself (`CREATE TABLE IF NOT EXISTS`, outside the migration
chain). phaze still reads and mutates it directly with raw parameterized SQL from
`services/stage_control.py` — the per-stage pause / resume / priority helpers reorder or park
the *existing* queued backlog that the `before_enqueue` hook can only stamp on new jobs. Because
`saq_jobs` has no `function` column (the name lives inside the serialized `job` BYTEA blob),
those helpers filter on the deterministic key prefix `key LIKE '<function>:%'`, always
guarded by `status = 'queued'`.

### Style queries

`analysis.style` is a JSONB array of `{ "name": string, "score": number }` objects,
ranked by descending score. The scores are duration-weighted averages over coarse
analysis windows. A GIN index supports containment queries for any predicted style;
filter the matching object's score when a minimum is needed:

```sql
SELECT file_id
FROM analysis
WHERE style @> '[{"name":"Electronic/Psy-Trance"}]'::jsonb
  AND EXISTS (
    SELECT 1 FROM jsonb_array_elements(style) AS candidate
    WHERE candidate->>'name' = 'Electronic/Psy-Trance'
      AND (candidate->>'score')::double precision >= 0.6
  );
```

`analysis.dominant_style` is the separate duration-modal coarse-window label,
with a B-tree index for category filters and grouping. It can differ from the
highest averaged score; record views and similarity use that single label.

### Entity relationships

Foreign keys to `agents` are `ON DELETE RESTRICT` (an agent that owns files/scans cannot be
deleted); `analysis_window`, `set_profile`, and `file_companions` cascade with their `files` row
(`ON DELETE CASCADE`), as do `cloud_budget` and `companion_content_features`. `orphan_companion_diagnostics` cascades with its
`scan_batches` row; the remaining per-file sidecars (`metadata`,
`analysis`, `proposals`, `cloud_job`, `dedup_resolution`, `stage_skip`) and the
tracklist chain use the default restricting FK (no cascade). `companion_junk_review` carries no foreign
key at all, so neither scan nor file deletion can be blocked by it or erase it.

![Core file facts](diagrams/database-1.png)

[Open the interactive-size HTML](diagrams/database-1.html) · [Download SVG](diagrams/database-1.svg)

The `evidence:` comments are repo-relative citations. The docs integrity guard resolves every
cited path, and the diagram asset gate verifies source citations and the browser export checks the rendered views.

### Set projection

Migration `063` adds three nullable columns to `analysis_window`: `energy`, `camelot`, and
`mood_scores`. Migration `066` drops `camelot` again: it is a pure lookup of the same row's
`musical_key` through the 24-entry Camelot table, not a projection of the separate `features`
JSONB the way `energy`/`mood_scores` are, so the JSONB-scale argument that justifies persisting
those two does not apply to it. `AnalysisWindow.camelot` survives as a read-time `@property`
computed from `musical_key` via `services.set_projection.camelot_code` (as recorded in the migration baseline, 2026-09-16) — every reader still accesses `window.camelot` unchanged, with no
backfill. 063 also creates `set_profile`, whose `file_id` is both primary key and foreign key
to `files.id`. The FK uses `ON DELETE CASCADE`; `FileRecord.set_profile` is the matching optional,
one-to-one ORM relationship with `delete-orphan` plus `passive_deletes=True` so the database owns
the cascade.

`set_profile` stores the whole-file `mean_vector`, 64-point energy `arc`, cached `glyph`, modal
Camelot key, harmonic-discipline score, peak position, and `projection_version`. The live analysis
callback derives it through `services/set_projection_writer.py`; the resumable
`services/set_projection_backfill.py` derives the same values from stored `analysis_window`
JSONB without re-running Essentia. Projection math and its fixed 11-value mood ordering live in
`services/set_projection.py`.

### Sub-window mood and the beat grid

Migration `098` adds two tables for analysis output the pipeline used to discard
([the storage decision](design/0026-subwindow-mood-and-beat-grid.md)). `analysis_subwindow`
holds one row per 15 s slice of each coarse window, keyed `(file_id, window_index, sub_index)`,
where `window_index` is the coarse window's own index. `start_sec` / `end_sec` are file seconds,
and `mood_scores` is a `float8[]` positional in `MOOD_ORDER`, derived exactly like the coarse
`analysis_window.mood_scores`. A slice that no mood patch centre falls in has `NULL` mood. There is no
FK to `analysis_window`, because that table's `id` changes on every re-analysis.
`analysis_beat_grid` holds one row per file. `beats` is a `real[]` of file-relative seconds, strictly
ascending (`services/beat_grid.py` rounds them for the writer), `beat_count` must match its
cardinality (CHECK), and `gaps`
lists the `[start_sec, end_sec]` spans recorded instead of filled. Both tables cascade with their
`files` row, and a content change or duplicate merge treats them like the rest of the analysis
output.

### Agent attribution

`files` and `scan_batches` each carry a non-null `agent_id` (`String(64)`) that foreign-keys
to `agents.id` with `ON DELETE RESTRICT`. New rows default to the seeded
`legacy-application-server` agent. Uniqueness on `files` is the composite
`(agent_id, original_path)` — the same path may exist under different agents. `scan_batches`
enforces a partial unique index allowing at most one `status = 'live'` watcher batch per agent.
Its `configured_root` preserves the selected agent root separately from `scan_path` when an operator
requests a subpath; migration `064` conservatively backfills legacy rows from `scan_path`.

### Proposal idempotency

`proposals` carries a partial UNIQUE index `uq_proposals_file_id_pending` on `file_id`
`WHERE status = 'pending'` (model `src/phaze/models/proposal.py`, migration `019`). It
structurally guarantees at most one PENDING proposal per file. This index is the
`ON CONFLICT` target for `services.proposal.store_proposals`' upsert
(`on_conflict_do_update` with `index_elements=["file_id"]` and
`index_where=status == 'pending'`): re-running proposal generation overwrites the single
pending row in place rather than accumulating duplicates. Because the index predicate is
scoped to `status = 'pending'`, rows in any other state (`approved`, `executed`, `rejected`,
`failed`) fall outside the index and are never a conflict target — human approvals are
structurally protected from being overwritten by a re-run.

### Derived per-stage status

There is **no `files.state` column and no file-level state enum** — per-stage status migration dropped the
`state` column, the file-level state `StrEnum`, and the `ix_files_state` index (in the
pre-flatten chain's migration `039_drop_files_state_column`, now folded into the `039`
baseline schema). A file's status is instead **derived on read**, per stage,
from its output tables (`metadata`, `analysis`, `proposals`,
`execution_log`), the `cloud_job` sidecar, and the `dedup_resolution` marker.

- `Stage` (`src/phaze/enums/stage.py`, 6 stages): `metadata`, `analyze`,
  `tracklist`, `propose`, `review`, `apply`. Audio fingerprinting was removed as a stage
.
- `Status` (`src/phaze/enums/stage.py`, 5 states): `not_started`, `in_flight`, `done`,
  `skipped`, `failed`, resolved under the precedence ladder
  `in_flight ≻ done ≻ skipped ≻ failed ≻ not_started`. The durable `scheduling_ledger` is the
  authoritative `in_flight` source. The DB-free resolver `resolve_status` and its SQL twin
  `services/stage_status.py` (`stage_status_case`) are locked 1:1 by an equivalence test.
  For `process_file` analysis attempts, the ledger's `enqueued_at` identifies the current
  attempt and nullable `terminal_at` records its acknowledged terminal outcome. A fresh
  enqueue clears that outcome. Recovery compares completion against the current enqueue
  time and retains terminal failures without replacing an older successful analysis;
  see [backfill attempt completion](design/0020-backfill-recovery-attempt-completion.md).
- `CloudJobStatus` (`cloud_job.py`): `awaiting`, `uploading`, `uploaded`, `submitted`,
  `running`, `succeeded`, `failed` — tracks the long-file cloud-burst / tiered-drain detour
  off `analyze` on the standalone `cloud_job` sidecar row (not a file state).
- `ScanStatus` (`scan_batch.py`): `running`, `completed`, `failed`, `live`.
- `ProposalStatus` (`proposal.py`): `pending`, `approved`, `rejected`, `executed`, `failed`.
- `TagWriteStatus` (`tag_write_log.py`, seven members): `queued`, `save_failed`, `completed`, `failed`, `discrepancy`,
  `verify_failed` (the startup serialization change — the on-disk write landed but the immediate verify re-read
  failed; distinct from `discrepancy`, where the write landed the *wrong* values, and from
  `failed`, where it never landed. Non-terminal, so the file resurfaces and a later submit
  self-heals to `completed`), and `no_op` (a *terminal* marker for a file whose
  server-computed proposal has zero changes; the idempotency anti-join evicts it from the
  candidate window so it can never starve qualifying files). The column is a plain
  `String(20)` (no PG enum / CHECK), so adding a member needs no migration.
- `CueWriteStatus` (`enums/cue_write.py`, re-exported from `cue_write_log.py`): `queued`, `written`, `failed`,
  `noop`. Unlike `tag_write_log`, the column is CHECKed (`ck_cue_write_log_known_status`), so adding a
  member needs a migration.
- `ExecutionStatus` is defined in `src/phaze/enums/execution.py` and re-exported from
  `models/execution.py`.

The conceptual per-file stage progression (each node's status is derived, never stored):

![Derived per-stage status](diagrams/database-2.png)

[Open the interactive-size HTML](diagrams/database-2.html) · [Download SVG](diagrams/database-2.svg)

### Full-text search

PostgreSQL `GENERATED ALWAYS ... STORED` `tsvector` columns (`search_vector`) exist on
`files`, `metadata`, and `tracklists`, each backed by a GIN index. The schema also enables the
`pg_trgm` extension and has trigram GIN indexes for `ILIKE` partial matching. `discogs_links`
carries its own GIN FTS index on denormalized artist/title. (Originated in the pre-flatten
chain's migration 009; now part of the `039` baseline schema.)

## Migrations

Schema is managed by Alembic with the async template (`alembic/env.py` overrides
`sqlalchemy.url` from application settings, so no URL is hard-coded in `alembic.ini`).

**As of migration baseline flattening, the entire linear chain was flattened into a single baseline
file: `alembic/versions/039_baseline_schema.py`.** It reuses revision id `039` with
`down_revision = None` — so a production database already stamped `039` by the pre-flatten
chain treats the next `upgrade head` as a no-op, while a fresh (CI / test / new) database
builds the entire current schema, plus required seed rows (`pipeline_stage_control` per-stage
rows, the `route_control` `'global'` row), from this one file. The embedded DDL is a
normalized `pg_dump --schema-only` of the real pre-flatten chain's output
(`scripts/normalize_schema_dump.py`), so every non-metadata artifact the chain accreted
(partial indexes, CHECK constraints, generated `tsvector` columns + GIN/trigram indexes, the
`pg_trgm` extension) is preserved byte-faithfully. Fidelity is guarded going forward by
`tests/integration/test_migrations/test_baseline_schema.py`.

```bash
just upgrade-db              # Apply all pending migrations (alembic upgrade head)
just create-db-revision "message" # Create new migration (alembic revision --autogenerate)
just show-db-revision        # Show current migration (alembic current)
just downgrade-db            # Roll back one migration (alembic downgrade -1)
just show-db-history         # Show migration history (alembic history)
```

`create-db-revision` autogenerates from model changes — all models are imported in
`src/phaze/models/__init__.py` so Alembic can discover them. New migrations now build on top
of the `039` baseline rather than the retired `001`-`039` chain.

`uv run alembic check` on a migrated database reports **no differences**, so an autogenerated
revision contains only the change you made to the models. The objects that exist in the database
on purpose and have no model are named one by one in `src/phaze/models/autogenerate_filter.py`:
`files_state_archive`, SAQ's `saq_*` tables, the three generated `search_vector` columns and the
seven GIN, trigram and full-text indexes `039` creates in raw SQL. The filter never hides an
object a model declares, and a test proves that an undeclared index, column or table still fails
the check. Alembic does not compare partial-index predicates, so a second test compares every
index definition against a `create_all` schema.

### Post-baseline chain (040-108)

`alembic/versions/` holds **70** files: the `039` baseline plus a linear chain to the current
head, **`108`**.

| Rev | Change |
|-----|--------|
| `040` | `tag_write_log` timestamps to `timestamptz` |
| `041` | `tracklist_version` unique constraint |
| `042` | `scheduling_ledger.redrive_attempt` |
| `043` | Discogs link: one accepted per track |
| `044` | `scan_batches` no-duplicate-running |
| `045` | `files.original_filename_repaired` |
| `046` | Drop the fingerprint schema  |
| `047` | Drop `analysis.fingerprint` |
| `048` | `files (original_filename, id)` btree |
| `049` | Convert every remaining naive timestamp column to `timestamptz`  |
| `050` | Create `tracklist_lookup_cache` — persisted positive/negative retired external source lookup cache  |
| `051` | Add tracklist propagation columns — one scraped tracklist propagated to a unique set's duplicates  |
| `052` | Create `tracklist_priority_flags` — persisted operator lookup-priority flag  |
| `053` | Create `filename_convention` — generic corpus-learned convention store  |
| `054` | Add `cloud_job.node_loss_redrives` — independent node-loss re-drive budget  |
| `055` | Add the `cloud_budget` table — durable per-file cloud budget that outlives the `cloud_job` sidecar  |
| `056` | Rename five double-prefixed CHECK constraints to the names the ORM actually renders  |
| `057` | Add `cloud_job.node_loss_pending` — durable carry for a verdict lost across the re-drive deferral  |
| `058` | `analysis (analysis_completed_at)` partial btree for the lane cards' PROCESSED counts  |
| `059` | Durable operator ARM/DISARM state for the tracklist drain |
| `060` | Drop the obsolete `analysis.sampled` column after exhaustive-window analysis shipped |
| `061` | Durable duplicate-review plans |
| `062` | Persist reviewed-before tags and review source versions |
| `063` | Add `analysis_window` energy/Camelot/mood projections and the `set_profile` table |
| `064` | Add `scan_batches.configured_root` and scan-owned orphan companion diagnostics |
| `065` | Add `cloud_job.telemetry_slot` — the burst pod's controller-allocated bounded telemetry identity  |
| `066` | Drop `analysis_window.camelot` — it becomes a read-time property of `musical_key`  |
| `067` | Rebuild ranked `analysis.style` score objects and `analysis.dominant_style` from coarse windows; index both query paths  |
| `068` | `ANALYZE` `metadata` and `cloud_job` so filter columns added by `ALTER` without later writes (`metadata.failed_at`, `cloud_job.telemetry_slot`) carry planner statistics; data-free, downgrade is a no-op  |
| `069` | Add `cloud_job.last_exit_code` / `last_failure_reason` / `last_failed_at` — the reconcile cron's record of why a cloud pod failed, kept after the Job is deleted  |
| `070` | Create `tracklist_file_lookups` — the per-file tracklist drain outcome behind `Stage.TRACKLIST`'s status; no backfill, the next drain slice writes it  |
| `071` | Add the `backend_breaker` table — the per-backend breaker that holds a backend whose pods cannot reach the control plane — and `ANALYZE` `cloud_job`, whose `last_exit_code` / `last_failed_at` its trip rule now filters on  |
| `072` | Add `cloud_job.redrive_after` — when a charged cloud re-drive may enqueue its fresh submit, the backoff deadline that also tells a waiting row from one whose resubmit is already queued; no backfill, NULL means not waiting  |
| `073` | Create `runtime_config_override` — the DB-override layer for hot-reloadable config; pure additive DDL, downgrade drops the table |
| `074` | Create `deployments` — host-observed Phaze container and image versions; pure additive DDL, downgrade drops the table |
| `075` | Add nullable `analysis.coarse_work_percent` for in-flight model-sweep progress, separate from completed-window counts |
| `076` | Add nullable `cloud_job.started_at` for the current Kubernetes Job start time; reconcile fills it from `status.startTime`, and re-submit clears the prior attempt |
| `077` | Add nullable `scheduling_ledger.terminal_at` for the current analysis attempt's terminal outcome, preserving older successful analysis results |
| `078` | Add nullable `tracklist_lookup_cache.retry_url` — the detail-page URL a transient `BLOCKED` / `RENDER_FAILED` attempt chose, offered as a retry hint (never a result; cleared on success, any other outcome, and when the set parks) so the retry skips the search |
| `079` | Create `companion_content_features` — per-companion encoding, media references, tracklist flag, junk class and content fingerprint, read on the owning agent; pure additive DDL, no backfill  |
| `080` | Create `companion_junk_review` — the FK-free junk-companion review queue keyed on `(agent_id, original_path, sha256_hash)`, unique among non-terminal rows; pure additive DDL  |
| `081` | Add `ix_files_agent_id_folder` on `(agent_id, regexp_replace(original_path, '/[^/]*$', ''))` — the files of one agent by folder, so the known-stamp grouping and the junk-review detector read a folder's media from `files` at decision time; index-only, built `CONCURRENTLY`  |
| `082` | Retire legacy external source acquisition: drop lookup/outcome/priority/drain-state tables, preserve stored tracklists, and default new sources to manual  |
| `083` | Add nullable `files.missing_at` — stamped by `phaze backfill reconcile-stale-rows` on a row whose content is nowhere under its agent's scan roots; the row is kept and leaves the enrich pending sets, and any upsert of its path clears it; catalog-only DDL plus `ANALYZE files`, since `missing_at IS NULL` filters every enrich pending set; no backfill  |
| `084` | Add nullable `files.companion_ambiguous_at` — confirmed-absent companions with multiple verified destinations retain inventory and history, separately reported from readable extraction; cleared with `missing_at` on reappearance; catalog-only DDL plus `ANALYZE files`; no backfill  |
| `085` | Add provider-scoped source identity, immutable content/read observations, recording candidates, explicit selections and retained selection events; preserve legacy tracklist UUIDs and pointers; refuse evidence-losing rollback  |
| `086` | Add nullable fresh companion association derivation and target-specific source decision tokens/mappings; preserve unknown historical links and append-only review evidence  |
| `087` | Add immutable acquisition attempts, resumable companion import progress and source-file lookup index  |
| `088` | Bind Discogs links to exactly one legacy track or immutable provider observation/position, preserving accepted UUIDs  |
| `089` | Add the durable remote transport ledger and attempt log: reservations committed before send, pacing, rolling-window budget, Retry-After and persistent stop; refuse rollback once any ledger row exists  |
| `090` | Widen the `provider_source_objects` channel check to allow `remote`, so a remote provider source object (no inventory file, `source_file_id` NULL) can be stored; existing local rows untouched; refuse rollback once a remote source object exists  |
| `091` | Order reads of one provider source object by a monotonic `read_seq` (counter on `provider_source_objects`, append-only `provider_source_reads`) instead of wall-clock `retrieved_at`; observations stay immutable; backfill by (`retrieved_at`, `id`)  |
| `092` | Persist remote lookup batch cursors, deduplicated recording/provider work, batch memberships and bounded successful-read continuation evidence |
| `093` | Add nullable `metadata.duration_source` (`NULL` = legacy, `tags` = the tag reader's length, `audio_frames` = recomputed from the real MPEG frames behind a junk prefix), constrained to those values; existing rows untouched |
| `094` | Add nullable `analysis.coarse_work_done` / `analysis.coarse_work_total`, the coarse work-step counters `coarse_work_percent` is computed from, so the analyze queue can show `step a/T`; `NULL` for existing rows and for agents that predate them |
| `095` | Create the seven stable `analytics_*` views and grant `SELECT` on them (and `USAGE` on `public`) to the read-only role `analytics_ro` (no base-table privilege). The role is **provisioned by the deployment before upgrading** and never created by a migration; 095 fails, before any DDL, while it is absent. See [Read-only analytics access](analytics-read-only-access.md#provisioning-the-role) |
| `096` | Publish each agent's container path prefixes to `analytics_ro`: new view `analytics_agent_path_prefixes` (one row per agent and prefix) and `agent_id` appended to `analytics_files` so a file joins to its agent; no credential column is projected |
| `097` | Add `ix_files_created_at_id` on `files (created_at, id)`, built `CONCURRENTLY`: the cloud staging walk's FIFO keyset order, so a page is an index scan that stops after its `LIMIT` instead of a sort of every awaiting row |
| `098` | Create `analysis_subwindow` (mood per 15 s sub-window of each coarse window) and `analysis_beat_grid` (one stitched float32 beat grid per file); both start empty, existing tables untouched |
| `099` | Create `analysis_embedding` (one float16 `bytea` EffNet embedding per coarse window, key `(file_id, model, window_index)`, `ON DELETE CASCADE`); starts empty, existing tables untouched |
| `100` | Add `ix_provider_observations_cue`, a partial index on `provider_source_observations (id) WHERE payload ->> 'source_format' = 'cue'`, built `CONCURRENTLY`: the CUE test the cloud staging walk applies per candidate is answered from the index instead of detoasting every observation's `payload` |
| `101` | Add nullable `analysis.decodable_duration_sec`: the seconds of audio that decode, set only when an mp3's stream turns undecodable before its header-estimated duration (the window totals are then counted over it); `NULL` for every file that decodes to its end and for every existing row. `metadata.duration` keeps the estimate |
| `102` | Add `cloud_job.reanalysis`, a `NOT NULL` boolean defaulting to `false`: `true` on a cloud hold that `phaze backfill reanalyze-completed` wrote, so its `--cancel` releases exactly its own holds; `false` for every other writer and every existing row |
| `103` | Add nullable `proposals.exec_batch_id` (the Execute batch that claimed the row when `POST /execution/start` moved it `approved -> executing`) and `ix_proposals_exec_batch_id`, built `CONCURRENTLY` with the INVALID-leftover self-heal; the column is added `IF NOT EXISTS` so a re-run after an interrupted build reaches that self-heal. `NULL` on every existing row. The `executing` status itself needs no DDL (`proposals.status` is a bare `String(20)`) |
| `104` | Create `cue_write_log` (one row per CUE generate click; `file_id` FK to `files`, CHECKed status and outcome columns, `uq_cue_write_log_one_queued_per_file` partial unique index on `file_id WHERE status = 'queued'`); a new table, so it starts empty and existing tables are untouched |
| `105` | Add nullable `proposals.exec_started_at`, stamped by the agent's pre-move claim check when it lets a row's move begin; cancelling an Execute batch returns only rows where it is `NULL` to `approved`. Rows already `executing` at upgrade are backfilled as started (their claims were never recorded, so unknown reads as started and cancel leaves them to report); every other row is `NULL`. No index (readers filter by `exec_batch_id` first) |
| `106` | Add `ix_files_agent_id_current_path` on `files (agent_id, current_path)`, built `CONCURRENTLY` with the INVALID-leftover self-heal: the agent file upsert looks up every posted path against the rows' current paths, so a scan or watcher event at a moved file's new path updates that file instead of inserting it again. Deliberately not unique: rows sharing a current path can already exist, and must be counted and cleaned up before a constraint is considered |
| `107` | Set `NOT NULL` on `discogs_links.created_at` / `updated_at` and `tag_write_log.created_at` / `updated_at` / `written_at`, which the models have always declared required. No backfill: the upgrade counts the NULLs in all five columns first and, if any exist, stops before changing anything, naming each table, column and count. Takes an `ACCESS EXCLUSIVE` lock on each table for one scan |
| `108` | Add nullable `proposals.approved_sha256` (`VARCHAR(64)`, the file hash an approval was checked against) and `proposals.sent_back_reason` (`VARCHAR(32)`, why Execute sent a row back to review instead of moving it). Backfill: every `approved` or `executing` row gets its file's current `sha256_hash`, so approvals made before the upgrade stand; a rescan between such an approval and the upgrade is not detected. Catalog-only DDL plus one UPDATE of those rows. See `docs/design/0008-changes-review-approval-boundary.md` — **head** |

**Seven migrations in this chain (`048`, `050`, `058`, `081`, `097`, `103`, `106`) build an index `CREATE INDEX
CONCURRENTLY` on an autocommit connection rather than an ordinary `op.create_index`; each shares
the same three load-bearing properties:**

- **`CREATE INDEX CONCURRENTLY` on an autocommit connection.** The target table is large enough
  that a plain `CREATE INDEX` would hold a write lock across the whole build. `CONCURRENTLY`
  cannot run inside a transaction block and Alembic wraps every migration in one, so the
  statements run inside `op.get_context().autocommit_block()`.
- **Self-healing against an INVALID leftover.** An interrupted `CONCURRENTLY` build leaves an
  index that exists but is unusable, and `IF NOT EXISTS` would then skip it forever. `upgrade()`
  checks `pg_index.indisvalid` (resolved by name via `to_regclass`, so a first-ever run is
  correctly falsy rather than erroring) and drops the invalid remnant before rebuilding.
- **DDL held as static module-level literals.** The statements are constants, not f-strings —
  interpolating even a module-level constant trips semgrep's formatted-SQL-query rule.

**Production position drifts from `head` over time** — migrations land in the repo before they
are applied to the live deployment, so a fresh CI or test database (which always builds straight
to `head`) can be several revisions ahead of production. Check the live position with
`just show-db-revision` before assuming either end matches `head`; do not assume the two are in sync.

## Focused relationship views

The overview above selects the core file facts. These views show related records without
claiming to be a complete physical-schema export. Current ORM metadata declares **49 tables
and 51 foreign keys**. Selected fields are shown; unlinked identifiers do not imply a SQL
constraint. Provider observations and selection events preserve evidence; mutable work,
memberships and read-cache rows have different lifetimes.

### Inventory, companions and cloud state

Selected entities and fields; cardinalities describe these relationships, not the complete physical schema.

![Inventory, companions and cloud state](diagrams/database-companions.png)

[Open HTML](diagrams/database-companions.html) · [Download SVG](diagrams/database-companions.svg)

### Tracklist versions and candidates

Selected entities and fields; cardinalities describe these relationships, not the complete physical schema.

![Tracklist versions and candidates](diagrams/database-tracklists.png)

[Open HTML](diagrams/database-tracklists.html) · [Download SVG](diagrams/database-tracklists.svg)

### Provider observations and read evidence

Selected physical references. Immutable evidence is distinct from mutable work. Unlinked keys are intentionally not invented as SQL foreign keys.

![Provider observations and read evidence](diagrams/database-provider-evidence.png)

[Open HTML](diagrams/database-provider-evidence.html) · [Download SVG](diagrams/database-provider-evidence.svg)

### Global lookup work and policy

Durable batches join reusable work through memberships; read.run_id refers to work. work.media_id and provider IDs are intentionally logical references without file/provider foreign keys. Provider policy is stored in runtime_config_override under provider_<id>_policy, separately from the 42 live scalar settings.

![Global lookup work and policy](diagrams/database-lookup-work.png)

[Open HTML](diagrams/database-lookup-work.html) · [Download SVG](diagrams/database-lookup-work.svg)

### Approved execution and tag writes

Selected physical references. Immutable evidence is distinct from mutable work. Unlinked keys are intentionally not invented as SQL foreign keys.

![Approved execution and tag writes](diagrams/database-execution.png)

[Open HTML](diagrams/database-execution.html) · [Download SVG](diagrams/database-execution.svg)
