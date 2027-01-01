# API Reference

Every route that changes something (`POST`, `PUT`, `PATCH`, `DELETE`) has one row below: method, path, and what it changes. Request and response bodies are not documented here; the app's own OpenAPI (`/docs`) has them. `just check-docs` compares this page with the app's routes both ways and fails on a changing route with no row or a row with no route; the `/saq` mount is one row and is not compared.

## Console shell

The responsive console shell. `shell.py` owns the application root (`GET /`) and the rail workspaces; `record.py` serves the per-file full-record fragment.

| Method | Path              | Description                                                              |
|--------|-------------------|-------------------------------------------------------------------------|
| GET    | `/`               | Console shell root with the actionable Summary selected                 |
| GET    | `/s/{stage}`      | Single rail-node stage workspace (`stage` whitelisted via `STAGE_PARTIALS`; unknown stage 404s) |
| GET    | `/record/{file_id}` | Per-file full-record read-only detail fragment (typed `uuid.UUID`, strictly `file_id`-scoped) |
| GET    | `/files/{file_id}`  | Addressable full-record **page** for one file (same canonical record context, plus similar-set projection results) |
| GET    | `/files/{file_id}/poster.svg` | Printable SVG poster from that same canonical context (energy arc, Camelot wheel, and tracklist) |

`/record/{file_id}` and `/files/{file_id}` are the same record behind two presentations, both served by
`record.py` off one `build_file_record_context` call: `/record/` returns the drawer *fragment* the shell
swaps in place (`record_body.html`, `record_presentation="drawer"`), while `/files/` returns a
standalone, linkable *page* — the full app shell (`shell/shell.html`, with the rail, header and status
strip) whose workspace is the record (`record/_record_page_body.html`, `record_presentation="page"`).
Both 404 into their own presentation's not-found rendering rather than raising; the page's 404 renders
that not-found section inside the shell.

The record context reads the narrow migration-`063` projection rather than decoding each window's
large `features` JSONB: `SetProfile` plus persisted `AnalysisWindow.energy` and `.mood_scores` (with `.camelot` computed at read time from `musical_key`, following migration `066`)
feed the timeline, harmonic journey, record facts, track segments, glyph, poster, and deterministic
similar-set ranking. There is no separate projection API; analysis completion writes it as part of
the existing internal analysis callback, and the three record presentations are read-only.

A direct/bookmark navigation to `/` or `/s/{stage}` renders the full shell chrome; an `HX-Request` rail swap returns a bare content fragment. `stage` is never interpolated into a template path — the partial name always comes from the static `STAGE_PARTIALS` dict (template-path-injection mitigation).

## Sign-in (`/login`, `/logout`)

One shared operator password protects every page and action (`web/login.py`). A request
without a live session is refused before routing: a page `GET` gets `303` to `/login?next=<page>`, an HTMX
request gets `401` with `HX-Redirect`, anything else gets `401` JSON. Exempt: `/health`, `/static/...`,
`/login`, `/login/status`, `/api/internal/agent/...` and `/api/internal/deployments` (the last two keep
their own bearer tokens). This page lists those exempt routes like any other; a route it does not name as
exempt needs the session.

| Method | Path            | Description                                                   |
|--------|-----------------|---------------------------------------------------------------|
| GET    | `/login`        | The sign-in page (`next` is a same-site path to return to)    |
| POST   | `/login`        | Check the password and start a session (form: `303` to `next`; JSON: `204` and the cookies) |
| POST   | `/logout`       | End this session (`everywhere=1`: every session of the current password) |
| GET    | `/login/status` | `{"logged_in": true\|false}`, asked by the shell after an event stream fails |

## Health

| Method | Path      | Description     |
|--------|-----------|-----------------|
| GET    | `/health` | Health check (verifies DB connectivity) |

## Pipeline (`/api/v1`, `/pipeline`)

| Method | Path                           | Description                              |
|--------|--------------------------------|------------------------------------------|
| POST   | `/api/v1/extract-metadata`     | Enqueue metadata extraction jobs (operator-triggered only) |
| POST   | `/api/v1/analyze`              | Enqueue audio analysis jobs              |
| POST   | `/api/v1/proposals/generate`   | Enqueue LLM proposal generation          |
| GET    | `/pipeline/`                   | Legacy route: 302-redirects to the console root (`/`) |
| GET    | `/pipeline/stats`              | Pipeline stats bar + per-job-type DAG node counts (HTMX partial) |
| POST   | `/pipeline/extract-metadata`   | HTMX trigger for metadata extraction     |
| POST   | `/pipeline/analyze`            | HTMX trigger for audio analysis          |
| POST   | `/pipeline/proposals`          | HTMX trigger for proposal generation     |
| POST   | `/pipeline/match-tracklists`   | HTMX trigger for bulk Discogs matching over the pending set  |
| POST   | `/pipeline/recover`            | HTMX trigger for manual restart/queue-loss recovery across all stages  |
| POST   | `/pipeline/cue-link-review/decide` | Approve or reject every checked CUE link candidate through the audited single-review path, all or none |
| POST   | `/pipeline/cue-conflicts/resolve`  | Use the checked CUE for a recording and reject its other CUE files, in one audited step |
| POST   | `/pipeline/remote-lookup-queue`    | Save a batch of remote lookups and enqueue its expansion; nothing is selected automatically |
| GET    | `/pipeline/recover/status`     | Poll the outcome of the most recent `/pipeline/recover` run (`{running, result, failed}`; process-local, non-durable) |

Each stage has a JSON trigger (`/api/v1/*`) and an HTMX twin (`/pipeline/*`) that wraps the same enqueue logic and returns a `trigger_response.html` fragment. Both forms enqueue work in a fire-and-forget background task and return immediately with the expected job count, so a large backlog never blocks the HTTP response.

**Complete payloads.** The two agent-task triggers build and enqueue the *full* validated payload, never a bare `file_id`:

- `analyze` → `process_file` enqueues a 5-field `ProcessFilePayload` (`file_id`, `original_path`, `file_type`, `agent_id`, models path) via the shared `services.analysis_enqueue.enqueue_process_file` producer. The model carries two FURTHER fields that this local bulk path deliberately omits — `expected_sha256` and `scratch_path`, both defaulting to `None` so the local producer stays byte-identical under `extra="forbid"`. They are set only on the cloud push path: `expected_sha256` pins `FileRecord.sha256_hash` so the compute agent can verify the rsync'd copy before analysis, and `scratch_path is not None` is ITSELF the compute-read/ephemeral signal — there is no separate boolean flag.
- `extract-metadata` → `extract_file_metadata` enqueues `ExtractMetadataPayload` (`file_id`, `original_path`, `file_type`, `agent_id`).

The agent worker validates each payload with `extra="forbid"`, so a `file_id`-only enqueue would dead-letter every job. The per-file deterministic SAQ key (e.g. `process_file:<file_id>`) is applied centrally by the `before_enqueue` hook, letting a repeat enqueue of an in-flight file collapse to a no-op.

**`process_file` liveness policy.** Every producer and recovery replay is normalized by
`tasks/_shared/queue_defaults.py` to `timeout=0` (no elapsed-time kill), at most `retries=2`, and
`heartbeat=analysis_job_heartbeat_sec`. That outer broker deadline is derived as twice
`analysis_stall_timeout_sec`; the task touches it from child-process progress while
`services/analysis_exec.py` independently kills the child only after the inner stall threshold of
silence. A progressing multi-hour set therefore survives, while a silent child or dead worker is
still bounded.

**Routing & agent availability.** Both agent-task triggers resolve a target queue through `services.enqueue_router.resolve_queue_for_task`. When no non-revoked agent is active, the JSON triggers return `{"enqueued": 0, "message": "No active agent available — start an agent worker and retry"}` and the HTMX triggers render a `no_active_agent` fragment instead of enqueuing.

**Metadata extraction is operator-triggered only.** The `POST /api/internal/agent/files` discovery upsert no longer auto-enqueues metadata extraction — discovery only persists file rows. `extract-metadata` (JSON or HTMX) is now the sole producer of `extract_file_metadata` jobs, and it queues every music/video file regardless of state (backfill/re-extraction).

**`proposals` convergence gate.** The shared proposal producer requires Metadata and Analyze
both satisfied (`done` or explicitly skipped), neither stage in flight, and no existing proposal.
A row's mere existence is insufficient. Eligible files are batched using `llm_batch_size`
(default 10); `generate_proposals` runs on the controller queue. Selected source facts are
optional, but a selected binding must remain fresh and usable when the proposal consumes it.


**The legacy source-specific acquisition path is retired.** Stored tracklists remain available for review, Discogs matching and cue generation. Registered remote providers have a separate deliberate enablement and durable lookup workflow; see [Global tracklist providers](global-tracklist-providers.md).

**Bulk match.** `POST /pipeline/match-tracklists` enqueues one `match_tracklist_to_discogs` job per **pending match** tracklist (every tracklist **not** reachable from `discogs_links` via the `version → track → link` walk — the complement of `match.done`). It is a **controller** task (task routing rule), routed through `enqueue_router.resolve_queue_for_task` to the **controller** queue — never the consumer-less default queue — and it never raises `NoActiveAgentError` (no agent empty-state). Already-linked tracklists are skipped, and the deterministic key `match_tracklist_to_discogs:<tracklist_id>` dedups in-flight replays, so a double-click/refresh cannot multiply the backlog. The button is gated disabled: **"Needs tracklist"** until at least one tracklist exists (`matchTotal === 0`); **"Matching…"** while a batch is in flight (`matchBusy > 0`, checked **before** the nothing-pending state so a running batch is always visible); and **"All matched"** once the pending set is empty. The endpoint enqueues nothing and returns 200 (rendering `No tracklists ready for matching`) when the pending set is empty. Manual only — no auto-trigger.

**Explicit advancement and intent continuation.** Operators advance pipeline stages deliberately; the controller does not automatically chain Metadata → Analyze → Propose. Existing durable intent can continue automatically through cloud submission/reconciliation, lookup-batch continuation and companion import/recovery. A separate gated recovery pass on controller startup also exists: `recover_orphaned_work(ctx)` runs a `count_inflight_jobs` queue-loss detector and **no-ops** when any `saq_jobs` row is queued/active. Since Postgres broker migration the SAQ broker is **Postgres** (durable across restarts — SAQ re-dequeues the surviving `saq_jobs` rows itself), so a normal reboot loses nothing and recovery is a no-op; it reconciles all eight stages only on a genuine queue-loss (truncate / restore-from-backup / fresh migration). The every-5-min `reenqueue_discovered` auto-advance cron (and the producer itself) were **removed** — `reap_stalled_scans` (every minute) is unchanged; `refresh_tracklists` is **no longer a cron at all** (operator-triggered tracklist refresh made it an on-demand, operator-targeted re-arm of the drain). The DAG's global **Recover** button (`POST /pipeline/recover`) calls the **same** idempotent producer with `force=True` as the cold-boot safety net: `force` bypasses **only** the no-op detect gate, never the per-item dedup, so a forced reconcile over a live queue collapses every still-in-flight item to a skipped no-op. Every re-enqueue flows through the identical deterministic-key producers the manual triggers use (`<task>:<natural_id>`), so recovery and manual paths cannot drift and recovery can never double the backlog (the duplicate-enqueue failure class is closed). The endpoint schedules the producer fire-and-forget in a background task and returns a "recovery started" fragment immediately, so it never blocks or 500s the HTTP response.

**DAG counts and worker inventory on the 5s poll.** `GET /pipeline/stats` emits the stats
bar and OOB seeds from its live DAG context. The full-document seed uses the same producers;
individual stage counts retain their DB-truth/degraded-counter policies.

The Agents rail subtitle and Agents & Clusters heading share inventory policy from
`services/worker_inventory.py`: non-revoked agents are visible, including offline ones, except
compute callback identities that have never heartbeaten. Configured clusters are every non-local
backend, including idle/offline entries; the legacy unattributed cloud row is not a configured
cluster. `laneCount` includes local backends. This inventory is separate from `agentOnline` and
`computeLanesActive`, which describe liveness and activity rather than registration.

Full-document SSR seeds the same values that Alpine renders and the existing five-second
`/pipeline/stats` poll refreshes through `dag-seed-<storeKey>` OOB targets. The keys
`visibleAgentCount`/`visibleAgentCountKnown` and `clusterCount`/`clusterCountKnown` distinguish a
measured zero from an unavailable source; global `seedKnown` also gates first paint. A failed
source renders “Agents unavailable” or “Clusters unavailable”, never a fabricated inventory zero.
Rail swaps preserve the shared store and pre-mounted poll targets; no second timer is added.
### Multi-cloud backend lanes (2026.7.1)

Operator overrides and control-side agent callbacks for the pluggable multi-backend routing lanes (local → Kueue(N) → cloud-compute, cost-tier ranks). These extend the pipeline dashboard with cloud-lane controls and back the S3-staging / rsync-push transports.

| Method | Path                                   | Description                                                                 |
|--------|----------------------------------------|-----------------------------------------------------------------------------|
| POST   | `/pipeline/backfill-cloud`             | Backfill eligible long Analyze failures with orphaned scheduling intent to the cloud lane (HTMX) |
| POST   | `/pipeline/routing/force-local`        | Flip the global force-local routing override (durable `route_control` `'global'` row) (HTMX) |

`backfill-cloud` requires a derived Analyze failure, duration at or above the routing threshold and retained scheduling intent; active cloud or live broker ownership is excluded. It does not sweep every failed file.

`force-local` engages/reverts an all-local routing override in one click with no redeploy; it is the write surface for the `route_control` mechanism and returns the re-rendered header pill plus an OOB toast. `backfill-cloud` routes through the same duration router / `enqueue_router` seams as "Run Analysis" (never the consumer-less default queue) and honors the force-local / cloud-enabled gates.

> **Removed:** `POST /pipeline/files/{file_id}/deepen` and `GET /pipeline/files/{file_id}/deepen-progress`. They re-analyzed one file at an unbounded window budget, which is now simply what analysis does — every file gets every window (ADR-0007 (windowed analysis) §7). There is nothing left to deepen.

**Control-side agent callbacks (`/api/internal/agent`).** File-server, compute and pod agents report S3-staging and rsync-push outcomes through these token-authenticated internal callbacks (same bearer-token contract as the Distributed Agent API below; `file_id` always on the URL path, never the body).

| Method | Path                                                | Description                                                                 |
|--------|-----------------------------------------------------|-----------------------------------------------------------------------------|
| POST   | `/api/internal/agent/s3/{file_id}/uploaded`         | S3-staging multipart-upload success ack (control completes the multipart, flips `cloud_job` `UPLOADING → UPLOADED`) |
| POST   | `/api/internal/agent/s3/{file_id}/failed`           | S3-staging upload failure (bounded re-drive, or terminal cleanup + spill to `AWAITING_CLOUD` at the cap) |
| POST   | `/api/internal/agent/push/{file_id}/pushed`         | rsync push success (`cloud_job.status` `submitted → succeeded` + ledger clear, committed before `process_file` enqueue on the compute queue) |
| POST   | `/api/internal/agent/push/{file_id}/mismatch`       | rsync post-transfer sha256 mismatch (capped re-drive, or spill to `AWAITING_CLOUD` at the cap) |
| POST   | `/api/internal/agent/push/{file_id}/failed`         | terminal `push_file` failure (SAQ retries exhausted): spill `cloud_job` to `AWAITING_CLOUD` with its cloud budget spent, routing the file to local |
| POST   | `/api/internal/agent/files/{file_id}/presign-download` | Mint a fresh short-TTL presigned GET URL for a file's staged bytes (409 unless `cloud_job` is `UPLOADED`) |

> **Transport state belongs to the `cloud_job` sidecar.** Its stored values are `awaiting`,
> `uploading`, `uploaded`, `submitted`, `running`, `succeeded` and `failed`. The legacy labels
> `PUSHING`/`PUSHED` are not enum members or stored file states. Compute push completion uses
> the `submitted → succeeded` compare-and-set above. `files.state` and the `FileState` enum are
> removed; `services/stage_status.py` derives stage status from sidecars and output tables.
> See [the cloud-burst walkthrough](cloud-burst.md) for the operator sequence.

![Multi-cloud backend lanes](diagrams/api-1.png)

[Open the interactive-size HTML](diagrams/api-1.html) · [Download SVG](diagrams/api-1.svg)

### Per-stage pause / priority controls (drain scheduler)

Operator controls that steer the two agent pipeline stages (`metadata` / `analyze`) at runtime. Each endpoint mutates the durable `PipelineStageControl` intent row **and** the live `saq_jobs` backlog in one transaction, then returns `{stage, priority, paused}` from the control row. `stage` is validated against the `STAGE_TO_FUNCTION` allowlist (unknown stage → 422).

| Method | Path                                  | Description                                                              |
|--------|---------------------------------------|-------------------------------------------------------------------------|
| POST   | `/pipeline/stages/{stage}/priority`   | Apply a signed priority delta (clamped `[0,100]`, lower dequeues sooner) and reorder the queued backlog |
| POST   | `/pipeline/stages/{stage}/pause`      | Drain-pause: active jobs finish, the queued backlog is parked           |
| POST   | `/pipeline/stages/{stage}/resume`     | Un-park ONLY the pause-parked backlog rows                              |

### Per-file drill-down, retry, and skip surfaces

| Method | Path                                                | Description                                                              |
|--------|-----------------------------------------------------|---------------------------------------------------------------------------|
| GET    | `/pipeline/files`                                   | Per-file table fragment, paginated + filterable by stage/bucket           |
| GET    | `/pipeline/analyze-files`                           | Analyze workspace per-file table fragment (bounded default set or a filtered page) |
| GET    | `/pipeline/pending-files`                           | Pending-files table fragment for a stage (`?stage=`, paginated + sortable)  |
| GET    | `/pipeline/tracklist-sets`                          | Tracklist-sets table fragment (paginated + sortable)                       |
| GET    | `/pipeline/lanes/{backend_id}`                      | Lane-detail body fragment for a backend lane (local/Kueue/cloud)           |
| GET    | `/pipeline/files/{file_id}/trace/{stage}`           | Per-file, per-stage eligibility trace (diagnostic)                        |
| POST   | `/pipeline/files/{file_id}/skip/{stage}`            | Force-skip an ENRICH stage for one file (writes a `StageSkip` marker)      |
| POST   | `/pipeline/analysis-failed/retry`                   | Bulk retry of terminal Analyze failures derived from `analysis.failed_at`                     |
| POST   | `/pipeline/metadata-failed/retry`                   | Bulk retry of every terminally-failed metadata file                       |
| POST   | `/pipeline/files/{file_id}/analysis-failed/retry`   | Per-file retry of one terminal Analyze failure                              |
| POST   | `/pipeline/files/{file_id}/metadata-failed/retry`   | Per-file retry of one terminally-failed metadata file                     |

## Pipeline Scans (`/pipeline/scans`)

Admin-UI endpoints that drive the user-initiated scan flow on the pipeline dashboard. Separate from the `pipeline` router (which serves the dashboard page and pipeline-stage triggers).

| Method | Path                           | Description                                        |
|--------|--------------------------------|----------------------------------------------------|
| GET    | `/pipeline/scans/agent-roots`  | Agent scan-root selector (HTMX partial)            |
| GET    | `/pipeline/scans/recent`       | Recent Scans mini-table (HTMX 5s poll partial)     |
| POST   | `/pipeline/scans`              | Create a scan batch and dispatch it to an agent    |
| GET    | `/pipeline/scans/{batch_id}`   | Scan-batch progress (HTMX poll partial)            |
| DELETE | `/pipeline/scans/{batch_id}`   | Delete a terminal scan and its machine-derived data (HTMX) |

Only **terminal** scans (`completed` / `failed`) are deletable; the delete runs an ordered transactional cascade that removes the `ScanBatch` and the file-bound rows (metadata, analysis, proposals + execution log, tracklists → versions → tracks → discogs links, tag-write log, CUE-write log, file companions, files), scoped strictly to that batch. Provider source observations and selection events retain their evidence history: deleting a source file clears its optional source binding, while recording-bound candidates and current selections follow their file foreign keys (`models/provider_source.py`). A scan is also **refused, with nothing deleted**, while any of its files carries applied or in-flight work: a relocated file, a proposal that is approved, executing, executed, failed or rejected, a tag-write row (including a queued one), a CUE-write row other than `noop` (`cue_write_log`: queued, written, or failed, since a failed write may have left a partial file), or a resolved duplicate group (`scan_deletion.scope_retention_blockers`, the set-based form of `retention_blockers`; `delete_file_cascade` applies the same check). The alert names how many files block and why. Only pending, machine-derived work is discarded with a scan. A `running` scan or the `live` watcher sentinel is never deleted. It does **not** return 409: the endpoint answers **200** (`response_shape.RENDERABLE_ALERT_STATUS`) and swaps in the refreshed table carrying an `alert_message` — "Cannot delete a running scan; wait for it to complete or fail.", "Cannot delete this scan: N files (proposal:executed) … Nothing was deleted." or "The live watcher batch cannot be deleted." (an already-gone batch likewise renders "That scan is already gone — table refreshed."). This is deliberate and is contract rule 3 in `routers/response_shape.py`: htmx 2.x's default `responseHandling` does not swap 4xx/5xx bodies, so a 409 here would fetch the `role="alert"` markup and then discard it — the operator would see the spinner flash and no indication the delete was refused. The error semantics live in the BODY, not the status line. This is not a general "errors are 200" rule: an unparseable request is still 422 (`request_guards.MALFORMED_PAYLOAD_STATUS`). On success the endpoint returns the re-rendered Recent Scans table for an HTMX `outerHTML` swap into `#recent-scans`.

## Proposals (`/proposals`)

| Method | Path                          | Description                        |
|--------|-------------------------------|------------------------------------|
| GET    | `/proposals/`                 | Legacy route: 302-redirects into the v7.0 shell's Propose workspace (`/s/propose`) |
| PATCH  | `/proposals/{proposal_id}/approve`     | Approve a proposal                 |
| PATCH  | `/proposals/{proposal_id}/reject`      | Reject a proposal                  |
| PATCH  | `/proposals/{proposal_id}/undo`        | Revert to pending                  |
| PATCH  | `/proposals/{proposal_id}/review-again` | Send a failed rename back to review as pending, never approved |
| GET    | `/proposals/{proposal_id}/detail`      | Expanded detail panel              |
| GET    | `/proposals/{proposal_id}/timeline`    | Windowed multi-lane analysis timeline |
| PATCH  | `/proposals/{proposal_id}/edit`        | Save a pending proposal's new filename and destination folder in one write (`proposed_filename`, `proposed_path` relative to the scan root, empty = rename in place, and the loaded `expected_updated_at`; a row changed since is refused) |
| POST   | `/proposals/bulk/preview`     | Show the exact eligible selection; changes nothing and dispatches nothing |
| PATCH  | `/proposals/bulk/undo`        | Undo only unchanged approved versions; executed or edited rows stay as they are |
| GET    | `/proposals/folder/preview`   | The Approve this folder dialog for one folder (`folder` = the heading's digest): every pending file under the search, with its full new path; changes nothing |
| PATCH  | `/proposals/folder/approve`   | Approve exactly the files that dialog listed (a signed `manifest`), whatever their confidence; queues nothing (see docs/design/0008-changes-review-approval-boundary.md) |
| PATCH  | `/proposals/bulk`             | Bulk approve/reject — the live Changes Review bulk path (`action=approve_eligible\|reject` over selected `review_tokens`) |

> **Removed:** `PATCH /proposals/bulk-approve-high-confidence`. The
> server-predicate bulk approve (confidence ≥ 0.9) lost its only two callers when the review selection change /
> ADR-0008 (changes review approval boundary) consolidated the Rename and Move workspaces into Changes Review, which bulk-approves a
> reviewed *selection* through `/proposals/bulk` instead. The old route had no remaining template caller
> and was removed with its obsolete helpers. The route, its
> `_BULK_HIGH_CONFIDENCE_TARGETS` map, the OOB row branch,
> `_bulk_approve_high_confidence_response.html` and the `approve_pending_above_confidence` service
> function are all gone. phaze is a single-user admin tool on a private network with no external API
> consumers, and none were found. A caller that wants the old behaviour selects the rows in Changes
> Review — which is the point of ADR-0008 (changes review approval boundary): nothing is approved without being seen.

## Execution (`/execution`, `/audit`)

| Method | Path                              | Description                          |
|--------|-----------------------------------|--------------------------------------|
| POST   | `/execution/start`                | Run approved guarded filesystem moves |
| POST   | `/execution/batches/{batch_id}/cancel` | Cancel a running batch: no new file is started, a file already being moved finishes and is recorded, every proposal no job has started goes back to `approved`, and the next `/execution/start` can dispatch. Same-origin only; behind a confirm dialog on the batch card. Safe to repeat |
| GET    | `/execution/progress/{batch_id}`  | SSE stream with real-time progress   |
| GET    | `/execution/agents-table`         | Per-agent execution table re-sorted by a header-chosen column (`?batch_id=&sort=&order=`, HTMX partial) |
| GET    | `/audit/`                         | Audit log (HTML, filterable)         |
| GET    | `/audit/{log_id}/detail`          | Expanded per-entry drill-down: which file, which proposal, and a failed entry's actual error text |

## Duplicates (`/duplicates`)

| Method | Path                          | Description                        |
|--------|-------------------------------|------------------------------------|
| GET    | `/duplicates/`                | Legacy route: 302-redirects into the v7.0 shell's Dedupe workspace (`/s/dedupe`) |
| GET    | `/duplicates/groups`          | HTMX "Load more" fragment: the next `GROUP_PAGE_SIZE` duplicate groups (`?offset=`) |
| POST   | `/duplicates/{group_hash}/review`   | Build an opaque review plan for one group without resolving it |
| POST   | `/duplicates/{group_hash}/resolve`  | Commit exactly one reviewed plan (`plan_id`); marks non-canonical as duplicates |
| POST   | `/duplicates/{group_hash}/undo`     | Undo resolution                    |
| POST   | `/duplicates/review-all`      | Build the bulk review plan over the selected groups without resolving any |
| POST   | `/duplicates/resolve-all`     | Bulk resolve all groups            |
| POST   | `/duplicates/undo-all`        | Undo bulk resolution               |

**Dedupe is two-phase: review builds a plan, resolve commits it.** `POST /{group_hash}/review`
(and its bulk twin `POST /review-all`) persists a `DedupReviewPlan` and renders the keeper
selection for confirmation; it changes no file state. `POST /{group_hash}/resolve` takes that
plan's `plan_id` and is the only endpoint that mutates, rejecting a stale, replayed, or forged
plan. Every zero-resolved shape — invalid `group_hash`, a resubmit of an already-resolved card, a
concurrent resolve that already claimed the canonical, a group member deleted mid-flight — renders
the group's current state with an honest "nothing changed" response rather than an error, because
`resolved_count` is the single honest signal for all four.

**Resolving moves and deletes nothing.** It writes one `dedup_resolution` row per other copy. Those
rows take the copies off the Duplicates list and out of the tag-extraction and analysis queues; they
do not take them out of Propose, so a copy whose tags and analysis were already done can still be
proposed. Undo deletes the rows. The page states this from `services/dedupe_wording.py`, and
`tests/review/capabilities/dedupe/test_effect_sentence.py` checks it against the queries.

**Resolved groups and their Undo survive a reload.** `/s/dedupe?view=resolved&page=N` lists them
from the `dedup_resolution` rows, newest first, `RESOLVED_PAGE_SIZE` keepers per page, and each
row's Undo posts the same `file_states` payload to `POST /{group_hash}/undo`. Both undo endpoints
refuse, deleting nothing and naming each file, when a copy's sha256 no longer equals its keeper's,
a file record is gone, or phaze knows a file is missing on disk. A changed path does not refuse
it: renaming the keeper through Execute is the normal flow. The check runs under the same locks
`resolve_group` takes.

`GET /duplicates/groups` is the Dedupe workspace's paging seam. `services/review.get_dedupe_groups`
renders `GROUP_PAGE_SIZE` groups at a time; this endpoint supplies the offset override, swapping the
next page's cards in via `hx-swap-oob="beforeend:"` alongside the refreshed subcount. It is the only
live caller of the offset plumbing in `services/dedup.py` — do not delete that plumbing on a
"no live caller" reading without checking here first.

> **Removed:** `GET /duplicates/{group_hash}/compare` (commit `053997bf`, 2026-08-20). The
> standalone comparison table and its template were deleted; the live Dedupe workspace
> (`pipeline/partials/dedupe_workspace.html`) renders each group's files inline on the card, so
> there was no caller left for a separate compare view.

## Junk review (`/junk-review`)

The page is the shell workspace `/s/junk`; these routes are its excerpt fragment and its actions.

| Method | Path                               | Description                        |
|--------|------------------------------------|------------------------------------|
| GET    | `/junk-review/{sha256_hash}/excerpt` | Bounded, escaped content excerpt of one copy, read on its owning agent (read-only) |
| POST   | `/junk-review/{sha256_hash}/{action}` | One route for one group, `action` one of `approve` (mark every pending copy approved; nothing moves, Undo still applies), `reject` (keep every identical copy, never propose it again), `undo` (approved-but-not-run and rejected copies back to pending) or `quarantine` (the run step: queue quarantine for the approved copies) |
| POST   | `/junk-review/bulk`                | `approve`, `reject` or `quarantine` (`action`) every selected group (`review_tokens`), all or nothing |

**Approve, then run.** Approving only marks a group approved; the separate `quarantine` action is the
only caller of `services/junk_quarantine.enqueue_quarantine`, and it dispatches only approved copies.
Undo returns approved-but-not-run copies to pending; once a copy is executing it can no longer
be undone. The [`junk-review routes`](../src/phaze/routers/junk_review.py) enforce this boundary.

**Every action carries the card's review token**, the tags review's optimistic-concurrency
pattern: the route recomputes a digest of the group's live `companion_junk_review` rows and answers
a mismatch with **409** and the refreshed card, applying nothing; a bulk submit with any stale token
applies nothing at all. A malformed token, or one for a different group, is **422** (the
`routers/request_guards.py` envelope rule; the tags review predates it and answers 400). The target
status comes from the route, never from the form, and the decisions are
`services/companion_junk_review.decide_content_group`.

## Tracklists (`/tracklists`)

The interactive tracklists UI was removed with the v7.0 shell cutover; the tracklist workflow now lives in the shell's Tracklists workspace (`/s/tracklist`). A single legacy route remains:

| Method | Path                                    | Description                          |
|--------|-----------------------------------------|--------------------------------------|
| GET    | `/tracklists/`                          | Legacy route: 302-redirects into the v7.0 shell's Tracklists workspace (`/s/tracklist`) |

## Tags (`/tags`)

| Method | Path                          | Description                        |
|--------|-------------------------------|------------------------------------|
| GET    | `/tags/`                      | Legacy route: 302-redirects into the v7.0 shell's Tag Write workspace (`/s/tagwrite`) |
| POST   | `/tags/{file_id}/write`       | **Enqueues** a tag write — commits a durable `TagWriteLog` row and dispatches the `write_file_tags` task to the owning agent's **meta lane**. Does not touch the file: the api container has no media mount. The row resolves on the agent's callback |
| POST   | `/tags/bulk-write-no-discrepancies` | Server-predicate bulk tag-write over files with no discrepancies (same enqueue semantics, one dispatch per file) |
| POST   | `/tags/{file_id}/undo`        | **Enqueues** an undo (restore prior tags) through the same queued-`TagWriteLog` + meta-lane path |

> **These endpoints hand off; they do not write.** A `200` means *queued on the owning agent*, not
> *applied to disk* — the `TagWriteLog` row stays `QUEUED` until the agent reports back through
> `PATCH /api/internal/agent/tag-writes/{log_id}` (see the Distributed Agent API table below).
> A second call while a write is already in flight for the same file raises
> `TagWriteAlreadyQueuedError` and redraws the row as "queued" rather than dispatching a
> concurrent second write. Undo only becomes available once the agent has reported
> the before-tags snapshot. This moved onto the agent in agent-side file writes.

## CUE Sheets (`/cue`)

| Method | Path                          | Description                        |
|--------|-------------------------------|------------------------------------|
| GET    | `/cue/`                       | Legacy route: 302-redirects into the v7.0 shell's CUE workspace (`/s/cue`) |
| POST   | `/cue/files/{media_id}/generate` | **Enqueues** CUE generation for one recording's selected CUE source: checks the reviewed source binding, then dispatches the write to the owning agent's **meta lane**, which writes the file. The api container has no media mount |

## Search (`/search`)

| Method | Path        | Description                              |
|--------|-------------|------------------------------------------|
| GET    | `/search/`  | Global search page (HTML)                |

## Companion Files (`/api/v1`)

| Method | Path                    | Description                              |
|--------|-------------------------|------------------------------------------|
| POST   | `/api/v1/associate`     | Link companion files to media files      |
| GET    | `/api/v1/duplicates`    | List duplicate groups by SHA256          |

## Preview (`/preview`)

| Method | Path        | Description                              |
|--------|-------------|------------------------------------------|
| GET    | `/preview/` | Legacy route: 302-redirects into the v7.0 shell's Move workspace (`/s/move`) |

## Agents Admin (`/admin/agents`)

Operator-facing liveness page for registered worker agents. Read-only; these endpoints serve HTML and HTMX partials and are not part of the authenticated agent contract below.

| Method | Path                                | Description                                       |
|--------|-------------------------------------|----------------------------------------------------|
| GET    | `/admin/agents`                     | 301-redirects into the shell's Agents pane (`/s/agents`), preserving the query string  |
| GET    | `/admin/agents/_table`              | Agent liveness table (HTMX poll partial, ~5s)       |
| GET    | `/admin/agents/{agent_id}/_activity`| Agent-activity detail-pane fragment (per-agent stage counts, lane depths, recent scans) |
| GET    | `/admin/agents/compute-lanes/{backend_id}` | Compute-lane detail fragment for a non-local backend lane |

## Runtime config and remote providers (`/admin`)

| Method | Path                                        | Description                                  |
|--------|---------------------------------------------|----------------------------------------------|
| POST   | `/admin/runtime-config/{key}`               | Set a reloadable key's database override     |
| DELETE | `/admin/runtime-config/{key}`               | Clear the override: the key falls back to the file, environment or default layer |
| POST   | `/admin/remote-providers/{provider_id}/policy` | Save one remote provider's request policy |
| POST   | `/admin/remote-providers/{provider_id}/clear-stop` | Lift the provider's persistent stop (from the provider settings page) |

## Remote lookups, local sources and Discogs review

| Method | Path                                                | Description                                   |
|--------|-----------------------------------------------------|-----------------------------------------------|
| POST   | `/files/{file_id}/remote-lookup/lookup`             | Ask one provider for candidates for a file; held for review, never selected |
| POST   | `/files/{file_id}/remote-lookup/load`               | Load one held candidate as a pending version; selection is separate |
| POST   | `/files/{file_id}/remote-lookup/decision`           | Select, reject or reopen a loaded candidate  |
| POST   | `/api/remote-lookups/lookup`                        | Same as the file route above, for one recording and provider |
| POST   | `/api/remote-lookups/load`                          | Load one discovered candidate and import it as a pending version |
| POST   | `/api/remote-lookups/decision`                      | Select or reject a loaded remote candidate   |
| POST   | `/api/remote-lookups/providers/{provider_id}/clear-stop` | Lift a provider's persistent stop; records who and why |
| POST   | `/api/local-sources/import`                         | Import local sources as pending versions; review is a separate decision |
| POST   | `/api/local-sources/reimport`                       | Re-import local sources; they stay pending until decided |
| POST   | `/api/local-sources/decision`                       | Record the operator's decision on a local source (checks revisions and tokens) |
| POST   | `/files/{file_id}/companions/{companion_id}/refresh` | Explicit read of one companion file on its agent; rendering never dispatches work |
| POST   | `/recording-discogs/{media_id}/match`               | Queue Discogs matching for a recording's reviewed source |
| POST   | `/recording-discogs/{media_id}/links/{link_id}`     | Save the operator's decision on one Discogs link |

## SAQ Monitoring UI (`/saq`)

SAQ's built-in queue-monitoring dashboard is mounted in the API at `/saq`, with no separate
web-server port. It uses the controller queue and opens the three lane queues plus legacy base
queue for each non-revoked `kind=fileserver` agent. The dashboard does not list compute-agent
queues; this selection does not mean long-lived compute workers bypass the Postgres SAQ broker.
One-shot Kueue pods are the separate worker-free execution path. Each opened queue owns its
configured psycopg pool; cached handles are disconnected at application shutdown. See the
[architecture queue boundary](architecture.md) for the application/broker split.

The mount is gated by `PHAZE_ENABLE_SAQ_UI` (default on; see [configuration.md](configuration.md)). When disabled, no `/saq` route is registered.

**Authentication:** the operator session (see Sign-in above) covers `/saq` like every other page, because the login middleware runs before routing for the mount too. The reverse proxy still terminates TLS.

| Method | Path    | Description                                       |
|--------|---------|---------------------------------------------------|
| GET    | `/saq/` | SAQ monitoring dashboard (queues, workers, jobs). The mount is ONE row: SAQ's own routes under it (retry, abort and so on) are not listed and not checked, because the lifespan adds the mount and `scripts/check_documentation_integrity.py` does not start it |

## Distributed Agent API (`/api/internal/agent`)

These endpoints form the HTTP contract used by remote worker agents. They back the distributed-execution work added in HTTP agent worker / agent security (HTTP-backed agent worker, watcher service, and distributed execution dispatch): a remote agent walks the filesystem and analyzes audio, and reports results back to the central server over this API rather than opening application ORM sessions. Long-lived workers independently connect to the Postgres SAQ broker; one-shot Kueue pods do not run a SAQ worker.

**Authentication:** Every endpoint in this section requires a per-agent bearer token. Send it in the `Authorization` header:

```http
Authorization: Bearer phaze_agent_<32 urlsafe-base64 bytes>
```

The server stores only `sha256(token)` (in `agents.token_hash`) and verifies each request with a single indexed lookup that excludes revoked agents. A missing or malformed header returns `401 Unauthorized` (with `WWW-Authenticate: Bearer`); a well-formed token whose hash is unknown or whose agent row has been revoked returns `403 Forbidden`. The two 403 cases are intentionally indistinguishable. Revocation takes effect on the next request with no server restart.

| Method | Path                                                  | Description                                                                 |
|--------|-------------------------------------------------------|----------------------------------------------------------------------------|
| GET    | `/api/internal/agent/whoami`                          | Agent identity probe (returns the calling agent's identity)                 |
| POST   | `/api/internal/agent/heartbeat`                       | Liveness signal; updates `last_seen_at` and `last_status` (204 No Content). `HeartbeatRequest` may carry an optional `effective_config` (the agent's own resolved reloadable-config snapshot, agent effective configuration) |
| GET    | `/api/internal/agent/config`                          | DB overrides for reloadable keys (not per-agent), with a content digest; current clients request typed values with `X-Phaze-Config-Version: 2`, while absent/version-1 requests retain the legacy key envelope |
| POST   | `/api/internal/agent/files`                           | Idempotent chunked upsert of discovered file records (persists rows only; no auto-enqueue, `enqueued` is always 0 per manual pipeline advancement). A posted path that is a moved file's `current_path` updates that file's row instead of inserting a second one; `content_held` counts such rows whose bytes changed but which carry reviewed state, so their recorded hash was kept |
| PUT    | `/api/internal/agent/metadata/{file_id}`              | Idempotent tag-metadata write for a file                                    |
| POST   | `/api/internal/agent/metadata/{file_id}/failed`       | Terminal-ack for a retries-exhausted `extract_file_metadata` run (clears the ledger row) |
| PUT    | `/api/internal/agent/analysis/{file_id}`              | Idempotent analysis/window upsert; also derives and stores the migration-`063` set projection |
| POST   | `/api/internal/agent/analysis/{file_id}/progress`     | Counter-only mid-flight progress upsert (fine-window counts; no completion side effects) |
| POST   | `/api/internal/agent/analysis/{file_id}/failed`       | Record terminal analysis failure in `analysis.failed_at` (derived stage status)                |
| POST   | `/api/internal/agent/proposals/{proposal_id}/claim`   | Pre-move check the execute job makes before touching each file: 204 only while the proposal is `executing` for the job's batch with the job's `proposed_filename`/`proposed_path`; 409 with the reason otherwise (the agent records it and moves on to the next proposal); 403 for another agent's proposal. A 204 stamps `proposals.exec_started_at` (once; a retry from the same batch gets 204 again), which is what tells a batch cancel this file's move has begun. An agent that gets 404 here (a controller older than the route) fails the job with nothing moved |
| PATCH  | `/api/internal/agent/proposals/{proposal_id}/state`   | Proposal-status transition and optional `FileRecord.current_path` update in one transaction; no stored file-state cascade. A row a scan already made at the new path is retired when it is the same file with nothing reviewed on it (`duplicates_retired`), else kept and counted (`duplicates_kept`) |
| POST   | `/api/internal/agent/execution-log`                   | Create an execution-log (audit-trail) row; agent supplies the row `id`      |
| PATCH  | `/api/internal/agent/execution-log/{execution_log_id}`| Update an existing execution-log row                                        |
| POST   | `/api/internal/agent/exec-batches/{batch_id}/progress`| Report a per-proposal terminal-state event for an execution batch           |
| PATCH  | `/api/internal/agent/scan-batches/{batch_id}`         | Advance a scan-batch state-machine (with cross-tenant guard)               |
| POST   | `/api/internal/agent/scratch/live`                    | Compute-scratch janitor liveness probe — answers "is a durable job still claiming this scratch entry?" off `saq_jobs`  |
| PATCH  | `/api/internal/agent/tag-writes/{log_id}/before-snapshot` | Durably record the pre-write on-disk tag snapshot, first-write-wins; accepted only while the row is still `queued`  |
| PATCH  | `/api/internal/agent/tag-writes/{log_id}`             | Terminal outcome of an on-agent tag write — **the only endpoint that resolves a queued `TagWriteLog`**  |
| POST   | `/api/internal/agent/files/move`                      | Record a settled file that arrived by an in-tree move: one row, at its new path |
| POST   | `/api/internal/agent/scan-batches/{batch_id}/orphan-companions` | Store a retry-safe chunk of orphan-companion diagnostics for the caller's running scan batch |
| POST   | `/api/internal/agent/companion-captures`              | Store a companion capture read by the agent |
| POST   | `/api/internal/agent/companion-features`              | Upsert a chunk of companion content features |
| POST   | `/api/internal/agent/cue-source-check`                | Pre-write check that a CUE write's source binding is still current (204, else 403 or 409) |
| PATCH  | `/api/internal/agent/cue-writes/{log_id}`             | Outcome of an on-agent CUE write: moves a `queued` `CueWriteLog` row |
| POST   | `/api/internal/deployments`                           | Replace one host's running-container inventory (its own bearer token, not the agent's) |
| PATCH  | `/api/internal/agent/junk-quarantine/{review_id}`     | Outcome of an on-agent junk quarantine move: `quarantined` marks the `executing` review row and retires the moved file's `files` row, `failed` records the agent's reason; only the owning agent's rows, idempotent  |

Long-lived workers poll the config endpoint with their heartbeat cadence; heartbeat-disabled
workers and the watcher have independent config polling. A rejected or failed fetch retains
last-good policy. One-shot Kueue jobs fetch once at startup before work and do not start a
worker heartbeat loop. `tasks/heartbeat.py`, `agent_watcher/__main__.py` and `job_runner.py` own
these distinct schedules; the shared `runtime_config_agent.py` helper owns validation/reload.
