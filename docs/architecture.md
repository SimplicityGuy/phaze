# 🏛️ Architecture Overview

This document covers Phaze's internals in depth: the full processing pipeline, how
services communicate, the human-in-the-loop approval gate, the v4.0 distributed
file-server agent subsystem, and the cloud-burst / Kueue / pluggable-backend subsystem
(arm64 image / force-local routing, headlined by [Multi-Cloud Backends](#-multi-cloud-backends-202671)). For
the high-level summary and service port table, see the
[README](../README.md). For the codebase layout, see
[Project Structure](project-structure.md); for the schema, see [Database](database.md);
for endpoints, see [API Reference](api.md); for env vars, see
[Configuration](configuration.md).

## 🎯 System Overview

Phaze turns a messy archive of music and live-concert recordings into a properly named,
organized, deduplicated collection — and never moves a file without human approval. The
end-to-end flow is:

1. **Ingest** — a directory scan (or the always-on watcher) discovers files, SHA-256
   hashes them, classifies them by extension, and upserts `FileRecord` rows.
2. **Metadata** — `mutagen` extracts audio tags into a `FileMetadata` row.
3. **Analyze** — `essentia-tensorflow` derives BPM, key, mood, and style.
4. **Propose** — an LLM (via `litellm`) generates a structured filename + destination-path
   proposal, validated by Pydantic and stored as a `RenameProposal`.
5. **Review** — every proposal is queued for human review in the web UI; nothing proceeds
   without an explicit approve/reject.
6. **Execute** — approved proposals run through a **guarded publish → verify (SHA-256) → unlink**
   protocol with a write-ahead audit log.

> Audio fingerprinting (two engines: audfprint landmark + Panako tempo-robust) was a stage
> between Metadata and Analyze through 2026-07-27. It was removed in full — engines, sidecars,
> and every integration point — on 2026-07-28; see
> [docs/design/0002-fingerprint-removal.md](design/0002-fingerprint-removal.md) for why.

Each per-file stage after ingest is **operator-triggered** from its stage workspace in the
DAG-centric shell (manual pipeline advancement removed the implicit auto-chaining), and every stage is idempotent by
construction (see [Pipeline Determinism & Observability](#-pipeline-determinism--observability)).

The system is layered and asynchronous: a FastAPI application server owns the database and
the UI, while CPU- and disk-bound work runs in SAQ workers backed by a **Postgres-broker
queue** (`PostgresQueue`, since Postgres broker migration — Redis is cache/rate-limit/exec-progress only). As
of v4.0, that worker tier can be **distributed** across remote file-server hosts that reach
the application server over authenticated HTTP for application data and separately over Postgres for the SAQ broker.

## 📐 Service Architecture

Two deployment shapes share one container image. The **application server** stack
(`docker-compose.yml`) runs the API, the control-role worker, Postgres, and Redis. Each
remote **file-server agent** stack (`docker-compose.agent.yml`) runs an agent-role worker and
a filesystem watcher — with **no database of its own**.

Every dependency line in this maintained diagram carries an `evidence:` comment naming the live
source that establishes it. `tests/shared/core/test_docs_ia_current.py` resolves those paths and
checks the import claims; The diagram manifest records those citations, and browser rendering is part of documentation validation.

![Service Architecture](diagrams/architecture-1.png)

[Open the interactive-size HTML](diagrams/architecture-1.html) · [Download SVG](diagrams/architecture-1.svg)

| Service | Port | Role | Application ORM | SAQ broker | Entry point |
| ------- | ---- | ---- | --------------- | ---------- | ----------- |
| **API** | 8000 | FastAPI app, UI, internal-agent callbacks, and queue producers | Yes | Yes | `phaze.main:app` |
| **Control Worker** | -- | Fileless SAQ jobs (LLM, tracklists, Discogs, recovery) | Yes | Yes | `saq phaze.tasks.controller.settings` |
| **Agent Worker** | -- | File-bound SAQ jobs (scan, metadata, analyze, execute) | **No**; application state crosses HTTP | **Yes**; psycopg-backed `PostgresQueue` | `saq phaze.tasks.agent_worker.settings` |
| **Watcher** | -- | Filesystem observer that POSTs settled files | No | No | `python -m phaze.agent_watcher` |
| **Postgres** | 5432 | Application tables plus SAQ-owned `saq_jobs` | -- | -- | `docker-compose.yml` |
| **Redis** | 6379 | Rate-limit cache, execution progress, and pipeline counters; not the task broker | -- | -- | `docker-compose.yml` |

The **control / agent split is an application-persistence boundary, not a no-Postgres-socket
claim**. `phaze.tasks.agent_worker`, `phaze.tasks.heartbeat`, and `phaze.agent_watcher` must not
transitively import `phaze.database`, `phaze.models`, or SQLAlchemy at runtime. Agent tasks read and
write application state through `/api/internal/agent/*`, while the worker separately connects to
the SAQ broker through `PHAZE_QUEUE_URL` and SAQ's psycopg-backed `PostgresQueue`. The subprocess
guards in `tests/shared/core/test_task_split.py` enforce the ORM-free import surface.

Queue construction supplies psycopg with the configured pool bounds and `open=False` before
SAQ can open connections; SAQ owns the normal pool lifecycle. Factory defaults are one to four
connections, while control-side dispatch queues normally use configured zero-to-two bounds.
These are per-pool limits: cached agent/lane handles, controller and SQLAlchemy pools, and each
application process contribute separately to deployment connection demand. The router closes
its cached handles at shutdown; it does not evict distinct agent identities during normal use.

## 🔄 File-Processing Pipeline

There is **no single `state` column** on `files` and **no file-level state enum** — both were
dropped in per-stage status migration (migration `039_drop_files_state_column` in the pre-flatten chain, now
folded into the single `039` baseline schema, [Database → Migrations](database.md#migrations)).
Instead a file's per-stage
status is **DERIVED on read** from its output tables (`metadata`,
`analysis`, `proposals`, `execution_log`), the `cloud_job` sidecar, and the
`dedup_resolution` marker. Two twin resolvers own that derivation and are locked 1:1 by an
equivalence test so they can never drift: the DB-free `phaze.enums.stage.resolve_status`
(`Stage` × output-table scalars → `Status`) and its SQL `ColumnElement` counterpart
`services/stage_status.py` (`stage_status_case`), the single place every later reader drops a
per-stage predicate into a `.where(...)`.

A file moves conceptually through six **stages** (`Stage` StrEnum): `metadata`,
`analyze`, `tracklist`, `propose`, `review`, `apply` (audio fingerprinting was removed as a
stage, fingerprint removal). Each stage resolves to
one of five **statuses** (`Status` StrEnum) under the precedence ladder
`in_flight ≻ done ≻ skipped ≻ failed ≻ not_started` — the durable `SchedulingLedger` is the
authoritative `in_flight` source (guarding the 2026-06-18 over-enqueue class).

![File-Processing Pipeline](diagrams/architecture-2.png)

[Open the interactive-size HTML](diagrams/architecture-2.html) · [Download SVG](diagrams/architecture-2.svg)

The long-file cloud-burst / tiered-drain detour off `analyze` is **not** a set of file-state
members anymore — it is tracked by the standalone `cloud_job` sidecar row, whose
`CloudJobStatus` progresses `awaiting → uploading → uploaded → submitted → running →
succeeded` (or `failed`), while a `dedup_resolution` row records a duplicate-resolved
outcome. The `Stage` / `Status` vocabulary, the `cloud_job` sidecar, and the `ProposalStatus`
and `ScanStatus` enums are documented in [Database](database.md).

## 🌊 Data Flow

Tracing one music file from disk to a finished move:

1. **Scan trigger.** `POST /pipeline/scans` (`routers/pipeline_scans.py::trigger_scan`)
   takes an `agent_id` + `scan_root` (+ optional `subpath`) form submit from the Discover
   workspace, NFC-normalizes and rejects `..` traversal, validates the agent + its
   `scan_roots` prefix, creates a RUNNING `ScanBatch`, and dispatches the file-discovery
   walk as a `scan_directory` SAQ job on that agent's own queue  — the
   walk always runs on the owning file-server agent, never in-process on the api server.
2. **Discover + hash.** `scan_directory` (`tasks/scan.py`, agent role, HTTP-only — it never
   imports `phaze.database`) walks the tree (`os.walk`, `followlinks=False`), skips unknown
   extensions via `EXTENSION_MAP`, NFC-normalizes paths, computes SHA-256
   (`asyncio.to_thread`), and POSTs chunks of discovered files to
   `POST /api/internal/agent/files`, which idempotently upserts `FileRecord` rows via
   `INSERT ... ON CONFLICT DO UPDATE` (resumable). The agent PATCHes the `ScanBatch`'s
   `processed_files` after each chunk and a terminal status at the end. Discovery persists
   rows **only** — manual pipeline advancement removed the per-discovery auto-enqueue of metadata
   extraction.
3. **Operator-triggered stages.** Metadata and analyze are each enqueued
   independently by the operator from their DAG-rail stage workspaces (no auto-chaining). The SAQ tasks
   in `src/phaze/tasks/` are: `extract_file_metadata` (mutagen, `metadata_extraction.py`)
   and `process_file` (essentia analysis run in a real per-file child process via
   `services/analysis_exec.py` + `phaze.analysis_child`, bounded by an `asyncio.Semaphore`
   sized from `worker_process_pool_size` — analysis subprocess retired the earlier pebble
   `ProcessPoolExecutor`, `functions.py`). On a distributed agent, `process_file` reads the
   local file and **PUTs** results back via
   `PUT /api/internal/agent/analysis/{file_id}` rather than touching the database directly.
4. **Proposal generation.** `generate_proposals` (control role) calls `ProposalService`
   (`services/proposal.py`), which assembles per-file context (tags, analysis, companion
   files), enforces a Redis-backed LLM rate limit (`check_rate_limit`,
   `INCR`/`EXPIRE` over a 60s window), calls the LLM with a Pydantic
   `BatchProposalResponse` schema, clamps confidence to `[0,1]`, and `store_proposals`
   **upserts** the one active `RenameProposal` per file (idempotent partial-index upsert;
   see [Pipeline Determinism & Observability](#-pipeline-determinism--observability)).
   It writes **no file-level state** — per-stage status migration dropped that enum, so the propose stage's
   `done` is derived on read from the existence of the `proposals` row itself.
5. **Human review.** Proposals appear at `GET /proposals/` (`routers/proposals.py`) for
   approve/reject — see the [Approval Pipeline](#-approval-pipeline) below.
6. **Execution.** Approved proposals run guarded filesystem execution on the owning agent (same-filesystem hard-link publication or bounded cross-filesystem copy, followed by verification before source unlink)
   (`tasks/execution.py::execute_approved_batch`), attempting a start `ExecutionLog` record per proposal and reporting its terminal outcome.

## ✅ Approval Pipeline

Human review is the mandatory gate between a proposal and any file movement. No code path
copies, renames, or deletes a file while a proposal is `PENDING` or `REJECTED`.

- **Review UI.** `routers/proposals.py` serves `/proposals/` with HTMX fragments for
  filtering (defaults to `pending`), search, sorting, and pagination. Approve / reject are
  `PATCH /proposals/{id}/approve` and the reject counterpart, returning OOB-swapped rows,
  stats, and a toast.
- **Status transitions.** A proposal moves `PENDING → APPROVED` or `PENDING → REJECTED`
  (`ProposalStatus` in `models/proposal.py`). Only `APPROVED` proposals are picked up by
  execution; `get_approved_proposals_grouped_by_agent` (`services/execution_dispatch.py`)
  selects and groups them per owning agent for dispatch.
- **Safe execution.** `tasks/execution.py` delegates filesystem work to
  `tasks/execution_filesystem.py`. Source and destination are resolved within allowed roots;
  path traversal and symlink escapes are rejected. When an expected SHA-256 exists, the source
  is checked before mutation. A new destination is claimed without overwriting another file.
  On the same filesystem, publication uses a hard link followed by source unlink (with explicit
  same-entry/case-only handling). Across filesystems, a bounded temporary copy is fsynced and
  published, the destination is reverified when a hash is supplied, and the commit marker plus
  destination-directory durability barrier precede source unlink. Directory fsync is best effort
  on filesystems that do not support it; file fsync is mandatory. Replay requires corroborating
  move state or the per-proposal marker rather than treating an arbitrary destination as success.
- **Audit/reporting.** The task attempts one `ExecutionLog` start record per proposal with
  `IN_PROGRESS`, then patches its terminal outcome; it does not create a row for every internal
  copy/verify/delete step. A start-log API failure is logged and execution can proceed; terminal
  reporting repairs a missing audit row. A committed move whose inventory report is not
  acknowledged retries reporting with replay protection. An audit row is therefore not a hard
  prerequisite guaranteeing every mutation was durably logged first.

## 🧮 Pipeline Determinism & Observability

Pipeline stage advancement is **operator-triggered** from its DAG-rail workspace; continuation of already persisted cloud, companion or lookup intent is separate. Enqueueing is made
**idempotent by construction**, so a repeat click or a reboot re-enqueue collapses to a
no-op instead of doubling work (the lesson of the 2026-06-11 queue-doubling incident).

### Deterministic enqueue keys

A single `before_enqueue` chokepoint, `apply_deterministic_key`
(`tasks/_shared/deterministic_key.py`), assigns `job.key = "<function>:<natural_id>"` for
every registered pipeline task — overriding any caller-supplied key so no call site can
drift back to a random UUID (anti-drift, threat ). The registry (`_KEY_BUILDERS`)
maps each task's payload to its natural id: `process_file`,
`extract_file_metadata`, `push_file`,
`s3_upload`, and `submit_cloud_job` key on `<file_id>`;
`match_tracklist_to_discogs` keys on `<tracklist_id>`; and the batch task
`generate_proposals` keys on an order-independent
SHA-256 of its sorted `file_ids` set. The hook is registered on **every** enqueue seam —
both worker queues (`tasks/controller.py`, `tasks/agent_worker.py`) and the per-agent
`AgentTaskRouter` queues (`services/agent_task_router.py`) — alongside
`apply_project_job_defaults`. SAQ's per-queue `incomplete`-set dedup then collapses a
repeat enqueue of the same logical work to a no-op. The `process_file` builder computes the
identical string as `services/analysis_enqueue.process_file_job_key`, so the already-keyed
analyze path stays no-op-equivalent.

### Maintained counters

`services/pipeline_counters.py` keeps two durable Redis counters per function in a bounded,
7-name namespace (`PIPELINE_FUNCTIONS`): `phaze:pipeline:enqueued:<fn>` (bumped best-effort inside the same
`before_enqueue` hook, one INCR per enqueue attempt) and `phaze:pipeline:completed:<fn>`
(bumped by the `increment_completed` `after_process` hook — registered as a Worker
constructor kwarg in both settings dicts — only on a `Status.COMPLETE` outcome). These are
a **non-authoritative cache**: the DB reconcile always owns the rendered `done` value
. Counter writes are strictly best-effort — a Redis hiccup is logged, never raised,
so it can never block an enqueue or job teardown.

### Proposal idempotency

`store_proposals` (`services/proposal.py`) upserts the one active proposal per file with
`INSERT ... ON CONFLICT DO UPDATE` against the partial unique index
`uq_proposals_file_id_pending` (`ON (file_id) WHERE status = 'pending'`, alembic 019,
declared in `models/proposal.py`). Because the index covers only PENDING rows, a re-run of
`generate_proposals` overwrites an existing pending proposal in place instead of appending a
second one, while an APPROVED / EXECUTED / REJECTED / FAILED proposal is never a conflict target —
human approvals survive any number of re-runs. That index predicate **is** the whole guard: since
per-stage status migration there is no file-level state to drag backwards, and a duplicate resolution is recorded on
the standalone `dedup_resolution` sidecar row  rather than as a file state, so
neither is reachable from a proposal re-run. `store_proposals` also rejects an out-of-range LLM
`file_index` rather than wrapping onto the wrong file.

### Per-stage DB-truth progress

`get_stage_progress` (`services/pipeline/stages.py`) is the authoritative per-DAG-node source. It
counts `COUNT(DISTINCT file_id / tracklist_id)` against each stage's OUTPUT table
(`metadata`, `analysis`, `tracklists`,
`tracklist_versions`, `discogs_links`, `proposals`, and completed `execution_log`), so a
file that is BOTH metadata-extracted and analyzed contributes to both node counts — impossible
to express through a single-valued per-file state column (the retired `state` column /
file-state enum, dropped in per-stage status migration) that only one status could occupy at a time. Each stage
is wrapped in `_safe_count` (degrade-to-0 + session rollback) so one
failing stage never 500s the 5-second poll. The Scan/Search node is counter-only
(`total=None`, rendered `done / —`): no table defines "should get a tracklist", so no
denominator is fabricated.

`get_global_reconciliation` / `get_agent_reconciliations` (`services/pipeline/reconciliation.py`) explain the
Discovery `COUNT(files)` vs agent scan-total (`SUM(scan_batches.total_files)`) gap as dedup, not
lost work: `scanned` sums each agent's LATEST completed batch (re-scan-safe via `row_number()`) and
`deduped = max(0, scanned − discovery_done)`. The Discovery node renders a `scanned · deduped`
subtitle and each Recent Scans row a per-agent `→ N unique · M deduped` annotation, both shown only
when `deduped > 0` and degrade-safe (None / `{}` → hidden).

### Request-scoped display reads

A healthy Summary request supplies its current stage-progress snapshot to the full-document
rail seed, so its overview and rail use the same read. The seed still reads its other DAG inputs.
A degraded Summary source leaves the seed free to retry independently; there is no snapshot
cache across requests, and the five-second poll remains a fresh read. Analyze continues to
reuse the stats and DAG context it already builds. `routers/shell/summary.py` and
`routers/shell/store_seed.py` own these request boundaries.

The reporting orphan aggregate guards its existing predicate with a SQL `CASE` on the required
scheduling intent. Unscheduled files avoid the expensive retry/completion/broker checks;
eligibility, recovery and displayed bucket definitions retain their existing predicates and
SAVEPOINT degradation (`services/pipeline/buckets.py`). The
[dated dashboard experiment](spikes/dashboard-polling-latency.md) records the measured effect
and remaining shared-count cost; it is not a deployment latency guarantee.

The Files query materializes a bounded ID-only membership CTE before deriving badges and
history. Membership filters, sorting, offset and the page-plus-sentinel limit share one SQL
statement and snapshot with the outer derivation. The outer query repeats ordering, and one
additional bulk profile load remains bounded to those IDs. Stage filters and stage sorting
still require corpus-wide predicate work; this is not a persisted status cache or a promise
that every read is proportional only to page size. See the
[Files workspace contract and dated measurements](performance/files-workspace.md).

### Worker inventory in the shell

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

### DAG rail & stage workspaces

`_build_dag_context` (`routers/pipeline/dashboard_stats.py`) reconciles three sources per node:
`get_stage_progress` DB-truth `done`/`total` (the authority), the maintained `completed`
counters (a degrade backstop via `_reconciled_done`, capped at the node total), and
`get_queue_activity` (the per-node ACTIVE state). It is assembled by
`build_dashboard_context` and feeds both the v7.0 Analyze workspace and the 5-second
`/pipeline/stats` OOB poll that keeps every count live. In the v7.0 shell the pipeline DAG
is the **left rail** (`templates/shell/partials/rail.html`) — the navigation spine — where
each node shows its live count (bound to `$store.pipeline`) and clicking a node swaps its
workspace into `#stage-workspace` over HTMX (`GET /s/<stage>`). The standalone pipeline
dashboard page and its single-partial DAG canvas were removed; the
underlying stage-progress services (`get_stage_progress`, `get_queue_activity`,
`build_dashboard_context`) are unchanged and now back the Analyze workspace instead, and
`/pipeline/` is a pure 302 redirect into the shell root `/`, which now renders the actionable
**Summary** from live collection metrics, activity, routing state, and review/apply counts. Analyze
remains directly reachable at `/s/analyze`. The stage graph itself is
unchanged: only Metadata and Analyze converge into Proposals; the tracklist
subgraph has no edge into Proposals.

## 🤖 Distributed Execution Architecture

v4.0 lets file-bound work run on remote file-server hosts that never use the application ORM or
database models. Agent workers do connect to PostgreSQL through the narrow SAQ broker DSN
(`PHAZE_QUEUE_URL`); all application state reads and writes still cross the authenticated HTTP API.
Each host is modeled as an `Agent` (`models/agent.py`): a kebab-case `id`, an `scan_roots`
list, a hashed bearer token, and `last_seen_at` / `revoked_at` liveness fields. Every
`FileRecord` and `ScanBatch` carries a non-null `agent_id` FK (defaulting to the seeded
`legacy-application-server`).

### Per-agent task routing

The application server owns one SAQ queue per agent, named exactly
`phaze-agent-<agent_id>`. `AgentTaskRouter` (`services/agent_task_router.py`) lazily caches
a `Queue` per agent and enqueues tasks via `enqueue_for_agent` /
`enqueue_for_file` (which reads `file_record.agent_id`). It is constructed once in the API
lifespan as `app.state.task_router`.

### Worker roles

- **Control role** (`tasks/controller.py`) runs the fileless queue `controller`:
  `generate_proposals` and Discogs matching over stored tracklists. It also owns the **cloud/backend control plane**:
  `stage_cloud_window` (the tiered-drain top-up cron, `tasks/release_awaiting_cloud.py`), `submit_cloud_job`
  (Kueue Job submission), and `reconcile_cloud_jobs` (the every-minute in-flight cloud-job
  reconcile cron). It further registers the control-only reapers and recovery producer:
  `reap_stalled_scans` (every-minute no-progress scan reaper), `reap_stuck_aborting_jobs`
  (every-minute reaper for SAQ rows stuck in `status='aborting'`, `tasks/aborting_reaper.py`,
  the reanalysis recovery change — deleting them releases the deterministic key so the blocked file is
  re-queueable), `reap_stranded_active_jobs` (its every-minute sibling for `status='active'`,
  `tasks/active_reaper.py`, stranded queue job recovery — the OTHER status outside SAQ's `_enqueue` overwrite
  allowlist; `_dequeue` marks rows `active` in bulk and buffers them in-process, so a worker
  death strands every buffered row, and 2,413 such rows had made 2,411 files un-requeueable
  by any path on the live deployment), and `recover_orphaned_work` (the gated boot-time
  queue-loss recovery pass). It connects to Postgres directly.

  The two key reapers share their three guards verbatim (`tasks/_saq_reap.py`): an age bound on
  the FROZEN `started` (never the sweeper-bumped `touched`), a PER-ROW bound derived from that
  row's own serialized `timeout`, and a status CAS in the DELETE's `WHERE`. Both delete ONLY the
  `saq_jobs` row and deliberately leave the file's `scheduling_ledger` row in place: that row is
  the recovery SOURCE (`recover_orphaned_work` replays `ledger MINUS live-saq_jobs-keys MINUS
  domain-completed`), so freeing the key is what turns it from invisible into an orphan the
  recovery pass re-drives. `reap_resolved_ledger_rows` is the counterpart that clears such a row
  once — and only once — its stage has domain-completed.
- **Agent role** (`tasks/agent_worker.py`) runs the per-agent queue and registers the **9**
  file-bound functions: `process_file`, `extract_file_metadata`,
  `scan_directory`, `execute_approved_batch`, `write_file_tags`, `write_cue_sheet`,
  `read_companion_files`, `capture_companion_source`, `extract_companion_features`,
  and `quarantine_companion` (archive operations run on the agent that mounts the media), `push_file`
  (SSH file transfer — the fileserver rsync-over-SSH push of a long file to the compute agent's scratch
  dir), and `s3_upload` (S3 staging — the multipart-PUT upload to presigned S3 URLs; registered
  under an explicit `(name, func)` tuple so its SAQ name stays `s3_upload`). With
  `PHAZE_AGENT_LANE` set, the worker registers **only that lane's subset** — `analyze` / `meta` /
  `io` per `LANE_TASKS` (`services/enqueue_router.py`, the single source of truth for
  task→lane membership); all-mode registers all 12, and the union of the three lanes equals
  `AGENT_TASKS` (asserted in `tests/shared/core/test_task_split.py`).
  Its startup hook
  authenticates against the application server, validates pre-provisioned essentia weights without downloading them, sizes
  the per-file analysis
  concurrency semaphore (`analysis_semaphore`, from `worker_process_pool_size` — analysis subprocess
  retired the earlier pebble process pool), and launches the liveness heartbeat as an
  asyncio background task.

### Startup identity, heartbeat, and liveness

![Startup identity and heartbeat](diagrams/architecture-3.png)

[Open the interactive-size HTML](diagrams/architecture-3.html) · [Download SVG](diagrams/architecture-3.svg)

- **Bootstrap.** `tasks/agent_worker.startup` calls `whoami_with_retry` with bounded
  exponential backoff (six sleeps totalling 63 seconds across seven outer calls; each call also has the HTTP client retry/request budget, so 63 seconds is not a wall-clock cap) and refuses to start if the token-derived `agent_id` does not match
  the operator-supplied `PHAZE_AGENT_QUEUE` suffix (anti-misconfiguration guard). For fresh
  dev stacks, `services/agent_bootstrap.ensure_dev_agent` idempotently seeds a `dev-agent`
  row at API startup (gated by `dev_seed_agent`).
- **HTTP client.** `services/agent_client.py` (`PhazeAgentClient`) wraps a single
  `httpx.AsyncClient` and funnels every call through a tenacity retry loop: 5xx and
  transient network errors receive up to three total attempts with exponential jitter, while
  **4xx is never retried** (auth/validation failures surface immediately). Config polls deliberately
  use one short-timeout attempt so a failed fetch does not consume the heartbeat budget. It exposes a 4-class exception
  hierarchy (`AgentApiError` base, plus auth / client / server subclasses).
- **Heartbeat.** `tasks/heartbeat._heartbeat_loop` is an in-process asyncio background task
  (launched in the agent worker `startup` hook, cancelled on `shutdown`) that calls
  `send_heartbeat` every 30 seconds (`AGENT_HEARTBEAT_INTERVAL_SECONDS`) to POST agent
  version, worker PID, and queue depth; failures log a warning and the loop ticks again on
  the next interval. It is deliberately **not** a SAQ cron job: a CronJob competes for the
  `worker_max_jobs` dispatch slots and gets starved by multi-hour `process_file` jobs,
  marking a healthy busy agent DEAD (background heartbeat incident). Because `process_file` runs essentia
  in a real per-file child process (the analysis subprocess `analysis_exec`/`analysis_child` subprocess
  driver, which retired the earlier pebble ProcessPool from bounded-window analysis), the parent's event
  loop is free for the background task to tick on cadence regardless of dispatch saturation.
- **Liveness.** `services/agent_liveness.py` (pure functions) classifies each agent as
  `alive` (< 90s since last seen), `stale` (90-300s), `dead` (>= 300s), `revoked`, or
  `never`, and provides the sort key for the read-only admin page at `/admin/agents`
  (`routers/admin_agents.py`).

### Watcher service

`src/phaze/agent_watcher/` is an always-on filesystem observer (not a SAQ worker; entry
point `python -m phaze.agent_watcher`). It watches the agent's `scan_roots` with `watchdog`,
debounces events by mtime stability (default 10s settle window), and POSTs each settled file
to `POST /api/internal/agent/files`. Files bind to the agent's sentinel `LIVE` `ScanBatch`.
Like the agent worker, it reaches the database only through the HTTP boundary.

### Batch execution dispatch

When the operator clicks "Execute" (`routers/execution.py` → `start_execution`), the
controller fans out approved proposals across agents:

1. `get_approved_proposals_grouped_by_agent` (`services/execution_dispatch.py`) joins
   `RenameProposal → FileRecord → Agent`, filters out any agent with `revoked_at` set, and
   groups the survivors by `agent_id` (deterministically ordered by `created_at`).
2. `count_revoked_skipped_proposals` supplies the "Agent X revoked; N proposals skipped"
   banner count.
3. `chunk_proposals` slices each group into sub-lists of <= 500 (matching the
   `ExecuteApprovedBatchPayload.proposals` cap).
4. Each (agent, chunk) is enqueued as one `execute_approved_batch` job via
   `AgentTaskRouter.enqueue_for_agent`, and the `exec:{batch_id}` Redis hash is seeded for
   progress tracking.
5. Agents report per-proposal terminal state to
   `POST /api/internal/agent/exec-batches/{batch_id}/progress`, the sole writer of the
   progress hash's `HINCRBY` counters; the UI streams `progress`, `agents_table`, and a
   one-shot `dispatch_summary` over Server-Sent Events.

### Internal-agent HTTP API

All agent → server communication funnels through **13** routers under
`/api/internal/agent/*` (registered in `main.py`): `files`, `metadata`,
`execution`, `heartbeat`, `identity`, `analysis`, `push`, `s3`, `proposals`,
`scan-batches`, `scratch`, `exec-batches`, and `tag-writes` (agent-side file writes the terminal outcome of
an on-agent tag write; the only path by which a queued `TagWriteLog` row ever
resolves). (`routers/agent_auth.py` is **not** a router — it exports
the `get_authenticated_agent` dependency the handlers depend on.) The `agent_id` is always
taken from the authenticated
bearer token (`get_authenticated_agent`), never from the request body, so a forged body
field returns `422`. Full endpoint reference: [API Reference](api.md).

## ☁️ Multi-Cloud Backends (2026.7.1)

arm64 image / force-local routing grew the single on-prem worker tier into a **pluggable, cost-tiered backend
registry**: one control plane dispatches long (slow-to-analyze) files across the **local**
file-server, **one-or-more Kueue clusters**, and **one-or-more cloud compute agents**
simultaneously — statically configured, no runtime provisioning. Short files still analyze
in-place on their owning file-server agent as before; only the long-file lane is routed.

### Backend registry

Backends are declared in a **`backends.toml`** file (pointed at by `PHAZE_BACKENDS_CONFIG_FILE`,
default `/etc/phaze/backends.toml`). An absent file means an **implicit local-only** registry
(one `kind=local` backend, `id=local`, `rank=99`, host-derived `cap`). The file is a typed `[[backends]]`
list discriminated by `kind` — `local | compute | kueue` — each carrying a cost-tier `rank`
(ascending = preferred first; local sits last at rank 99) and a concurrency `cap`. The registry
schema (pydantic v2 discriminated union + `[kube]` / `[[buckets]]` tables) lives in
`src/phaze/config_backends.py`; the runtime dispatch objects — `LocalBackend`,
`ComputeAgentBackend`, `KueueBackend`, conforming to a structural `Backend`
`typing.Protocol` — live in `src/phaze/services/backends/`. Whether cloud is on at all is
**derived**, not a flag: `ControlSettings.cloud_enabled` is true when any non-local backend
is resolved. (The flat `PHAZE_CLOUD_TARGET` env switch and `s3_*` / `kube_*` / `compute_*`
scalar fields were **removed** in backend registry migration.) N Kueue clusters each hold their own `kr8s`
client and are **failure-isolated** — one unreachable cluster never blocks the others — and
each backend stages its per-file bytes through its own S3 bucket (`CloudJob` tracks per-file
staging).

![Backend registry](diagrams/architecture-4.png)

[Open the interactive-size HTML](diagrams/architecture-4.html) · [Download SVG](diagrams/architecture-4.svg)

### Tiered drain & backend selection

The bounded top-up cron `stage_cloud_window` (`tasks/release_awaiting_cloud.py`) fires every
~5 minutes under a single advisory lock. Once per tick it **snapshots** every resolved
backend's `is_available()` and its `remaining = cap - in_flight_count()`, then walks the
oldest `AWAITING_CLOUD` files (FIFO, `FOR UPDATE SKIP LOCKED`) and routes each through the
pure policy `select_backend` (`services/backend_selection.py`). The walk is a **paged keyset
walk, not a single fixed-size pull**: a candidate the policy holds does not
consume a free slot, so the tick keeps fetching further pages until either the free slots are
filled, a short page proves the queue is exhausted, or the `_MAX_CANDIDATE_SCAN = 500`
per-tick scan budget is spent — which bounds the lock footprint. Unroutable candidates are
therefore *skipped past* rather than blocking the drain behind them, and each held candidate
is binned by the `select_backend` filter that rejected it (`hold_reasons`) for the completion
log line and the repeated-all-held warning. This matches
[runbook.md → tiered drain](runbook.md). The policy is
**rank-first with spillover**: the available lowest-rank backend with a free slot wins; a
full lowest-rank tier spills to the next rank (ties broken by in-flight/cap utilization, then
id). The **local backend (detected by class identity, not the rank-99 literal) is gated**:
when higher ranks are *online-but-full* it becomes eligible only after the file has waited
past `cloud_spill_to_local_after_seconds`; but when every non-local backend is *offline*,
local is eligible **immediately** (the staleness gate covers the full→local path, not the
offline→local path). A per-file attempt count excludes backends past
`cloud_submit_max_attempts`, and `select_backend` returning `None` is a clean hold to the
next tick. The whole snapshot + select + dispatch runs in one transaction, so overlapping
ticks serialize on the lock and no backend's `cap` is ever overshot.

An operator can hard-override the whole subsystem: `POST /pipeline/routing/force-local`
writes a durable `route_control` row; while set, the **effective** `cloud_enabled` is
`registry cloud_enabled AND NOT force_local`, so every file routes to the local backend.

![Tiered drain & backend selection](diagrams/architecture-5.png)

[Open the interactive-size HTML](diagrams/architecture-5.html) · [Download SVG](diagrams/architecture-5.svg)

## 🪵 Observability / logging

Every process configures logging through one entry point —
`phaze.logging_config.configure_logging()` — called exactly once per OS process: the FastAPI
lifespan (before migrations), each SAQ worker `startup` hook (control + agent), the watcher
`main()`, and the CLI / `download_models` scripts. Because each SAQ worker and the watcher run
as their own OS process, they do **not** inherit the api's configuration; configuring inside
each startup is what keeps worker and watcher logs visible in `docker logs`.

`configure_logging()` builds a single [structlog](https://www.structlog.org/) `ProcessorFormatter`
bridge that renders BOTH structlog-native events and foreign stdlib records — uvicorn's
`uvicorn.error` / `uvicorn.access` and SAQ's loggers are re-routed through the same root
handler — so one pipeline produces consistent output: JSON (one object per line) when stdout is
not a TTY, and a human-friendly console renderer otherwise. A shared processor chain includes
`PositionalArgumentsFormatter` so legacy `logger.info("text %s", value)` calls still interpolate,
and noisy libraries (`httpx`, `httpcore`, `asyncio`) are pinned to `WARNING` unless the level is
`DEBUG`. `logging_config.py` imports only stdlib + structlog (never `phaze.database` / SQLAlchemy)
so it stays inside the agent's Postgres-free import boundary.

The watcher calls `configure_logging()` bare (env-driven) **before** `get_settings()`, so a
pydantic `ValidationError` for a missing `PHAZE_AGENT_*` var is still logged through the pipeline
rather than crashing on settings construction. Verbose output for triaging a running scan or
model download: set `PHAZE_LOG_LEVEL=DEBUG` (see
[Configuration → Logging / observability](configuration.md#logging--observability-all-roles)).

## 📄 List Paging Contract

Every operator-facing list in phaze is bounded by ONE shared contract, owned by
`src/phaze/services/pagination.py`. Read that module's docstring before adding a paged read — this
is a summary, the module is the source of truth.

**Why it exists.** The Analyze workspace once server-rendered its entire working set inline —
10,132 rows / 12.7 MB, ~180x the sibling tabs — behind a docstring that merely *asserted* the set
was "naturally bounded". Nothing enforced it. An assumption is not a bound; a bound is a `LIMIT`.

| Rule | Decision |
| ---- | -------- |
| Paging style | **OFFSET**, not cursor. One shape everywhere; supports the Prev/Next affordance and arbitrary sort orders. |
| Totals | **Never a whole-corpus `COUNT`.** `has_next` rides a `page_size + 1` sentinel row. The UI shows "Page N" with Prev/Next, never "page X of Y". |
| Page size | `DEFAULT_PAGE_SIZE = 50`, clamped to `[MIN_PAGE_SIZE=10, MAX_PAGE_SIZE=100]`. Owned in one place; routers import the constant rather than spelling a default. |
| **Tiebreaker** | **Mandatory and unique.** `paged_stmt()` raises `ValueError` without one. A non-unique `ORDER BY` (`ts_rank`, `executed_at`, `created_at`, a score) silently *skips and duplicates* rows across pages. `created_at` is NOT valid here — Postgres timestamp defaults are transaction-time constant, so rows inserted together tie exactly. Use a primary key. |
| Out-of-range input | **Clamps, never raises.** Negative/zero page → 1; page size → `[MIN, MAX]`. A page past the end is a normal empty page, not an error. |
| Degradation | Paged render reads run in a `begin_nested()` SAVEPOINT and return an empty `Page` on error — they never 500 a render. |
| Render vs enqueue | A bounded render read is **never** the enqueue set. Where a "pending" set feeds both a table and a bulk-enqueue button, the render pages and the enqueue stays unbounded — paging it would silently under-enqueue. |

```python
stmt = paged_stmt(
    select(Thing).where(...),
    page=page, page_size=page_size,
    order_by=(Thing.created_at.desc(),),  # display order; may tie
    tiebreaker=(Thing.id.desc(),),        # REQUIRED, unique
)
rows, has_next = split_sentinel((await session.execute(stmt)).all(), page_size)
```

Both enrich workspaces (metadata / analyze) ship an empty host `div` that
`hx-get`s a bounded fragment on load; none server-renders a file row inline.

## 🧮 Wire Bounds Contract

Every value crossing the HTTP boundary is bounded to fit the column it lands in. The contract is
owned by `src/phaze/schemas/wire_bounds.py` and **mechanically enforced** by
`tests/shared/schemas/test_wire_bounds_contract.py` — read the module docstring before adding an
inbound field; this table is a summary.

**Why it exists.** `agent_tracklists` accepted an unbounded `timestamp` into a `varchar(20)` and an
unbounded `external_id` into the `varchar(50)` NOT NULL idempotency key. Postgres answers
over-width input with `StringDataRightTruncation`, and there is no DB exception handler anywhere in
the app — so the aborted transaction escaped as an unhandled **500 instead of a 422**, after the
1-hour idempotency lock was already taken. Seven sibling defects shared the exact shape. The
convention that prevents it already existed and was applied exactly; it was simply never written
down, so it was possible to deviate silently.

| Rule | Decision |
| ---- | -------- |
| Strings | `max_length` **equals** the mapped `String(N)` width. Not less (you reject what the column accepts), not more (you hand Postgres a value it must raise on). |
| `Text` columns | **No cap.** `Text` is unbounded; a cap invents a limit the storage does not have. Don't add one "for safety". |
| Integers | Prefer a **real domain bound** (`ge=0, le=100` for a 0–100 score) over the storage bound. Fall back to the column's range — int4 is `[-2147483648, 2147483647]` (`INT32_MIN`/`INT32_MAX`); int2/int8 constants are exported too. |
| **Layer** | **422 at the boundary, never a caught DB exception downstream.** A `try/except` around the insert is the wrong layer: it still admits the value, still opens the transaction, still takes the lock, and turns a poison payload into a politer infinite retry. |
| Entry shapes | Applies to **all four**: `Field` bodies, `Path` segments, `Query` params, `Form` fields. "It's only a path parameter" is not an exemption. |
| Types, not just ranges | Declare the type that **matches the column** — a `date` filter declared `str` and forwarded unparsed renders `$1::VARCHAR` and 500s on the cast. A bound would not have helped; the type was wrong. |
| DoS bounds | A bound that exists to cap work per request (e.g. `tracks` `max_length=2000`) is **not** a width cap and says so, so nobody "corrects" it to a column width that doesn't exist. |
| Paging params | Defer to the [paging contract](#-list-paging-contract) **and** still declare the route guard. The service-layer clamp is the belt; `ge=`/`le=` is the braces. A raw `limit`/`offset` that bypasses `services/pagination.py` needs its own `ge=`. |

The enforcing test is a live checklist, not a suppression list: known gaps are recorded as
**strict xfail**, so when a fix lands the entry stops matching and the suite fails until the entry
is deleted. A new unclassified wire field also fails — that is what stops the next regression.

## 🛡️ Untrusted-Input Contract

Every request path that parses a raw client string, or looks up a row an earlier request named,
follows ONE shared contract, owned by `src/phaze/routers/request_guards.py`. Read that module's
docstring before adding such a handler — this is a summary, the module is the source of truth.

**Why it exists.** The duplicate undo endpoints called `json.loads(file_states)` bare on a raw form
string and fed the result into `undo_resolve`, whose docstring advertised "a malformed id is dropped
(no HTTP 500)". That was true only for the id *value* inside a well-formed dict. `not-json` raised
`JSONDecodeError`; `[1,2]` raised `AttributeError` on `int.get`. Both escaped as HTTP 500 through a
handler documenting a graceful no-op. An asserted invariant is not an invariant; a tested one is.

| Rule | Decision |
| ---- | -------- |
| Parse guards | **No bare `json.loads` / `uuid.UUID` / `int` / `datetime.fromtimestamp` on a wire value.** An unparseable or wrong-container **envelope** is **HTTP 422** — the same code FastAPI's own validation returns. Never a parallel 400. |
| **Shape ≠ parse** | **Parsing successfully is not receiving the expected structure.** `"[1,2]"`, `"{}"` and `"null"` all decode fine and explode at the first attribute access. Assert shape *separately, at the same boundary*: a **Pydantic model** where fields are named, an explicit container check where the payload is a loose best-effort id-set. |
| Envelope vs element | **Envelope malformed → 422** (whole request unintelligible). **Element malformed → skip it, keep going, return the count acted on** (browser-held id-sets are arbitrarily stale; one bad id must not void a valid bulk action). This is the repo-wide answer to "malformed id: 4xx or skip?". |
| Row lookups | **`scalar_one()` is the bug.** Use `scalar_one_or_none()` + an explicit `None` branch. What the branch returns (clean 200 hold / 404 / skip) is the handler's call; an escaping `NoResultFound` never is. In-repo reference: `report_push_mismatch`'s over-cap branch. |
| Integrity errors | Catch `IntegrityError` around the flush for a **genuine race** (referent deleted between render and POST). `ON CONFLICT (id)` does **not** absorb an FK violation. **Boundary vs constrain-at-the-wire:** if a stricter signature could have rejected the value, it 422s at the wire and catching `IntegrityError` for it is wrong; if it was valid when checked and another transaction invalidated it, this contract owns it. |
| Transaction state | A failed statement aborts the Postgres transaction. Run the risky statement in a **`session.begin_nested()` SAVEPOINT** and roll back only that scope — same mechanism as the paging contract's degrade-safe reads. **Never** a full `session.rollback()` as recovery: it expires loaded ORM objects and 500s on the very hiccup it claims to survive. |
| Documented guarantees | **A docstring promising "no HTTP 500" is a test obligation.** Ship regression tests for unparseable input, wrong-container and wrong-element-type input, and the specific malformed value the docstring names. Untested shape → the docstring may not claim it. |

```python
from phaze.routers.request_guards import parse_json_array_payload

parsed_states = parse_json_array_payload(file_states, field="file_states")  # 422 on non-JSON / non-array
restored = await undo_resolve(session, parsed_states)                       # drops unusable elements
```

## 🧱 Key Abstractions

### Models (`src/phaze/models/`)

| Abstraction | File | Role |
| ----------- | ---- | ---- |
| `FileRecord` | `file.py` | Central file record; **no** stored state column — per-stage status is derived on read (per-stage status migration dropped the `state` column / file-state enum; now part of the `039` baseline schema) |
| `AnalysisWindow` | `analysis.py` | Per-window time series; migration `063` adds the nullable `energy`, `camelot`, and `mood_scores` projection columns |
| `SetProfile` | `set_profile.py` | Per-file projection sidecar (`file_id` is its PK/FK); 1:1 with `FileRecord` and `ON DELETE CASCADE` |
| `Stage` + `Status` / `resolve_status` | `enums/stage.py` | 6-stage × 5-status derived per-stage status resolver (DB-free twin of `services/stage_status.py`) |
| `CloudJob` + `CloudJobStatus` | `cloud_job.py` | Cloud-burst / tiered-drain sidecar row tracking the long-file detour off `analyze` |
| `RenameProposal` + `ProposalStatus` | `proposal.py` | AI rename proposal (one active PENDING row, upserted in place) + approval status; partial unique index `uq_proposals_file_id_pending` |
| `ExecutionLog` | `execution.py` | Append-only copy-verify-delete audit trail |
| `Agent` | `agent.py` | File-server identity (token, scan roots, liveness) |
| `ScanBatch` + `ScanStatus` | `scan_batch.py` | Scan progress; sentinel `LIVE` batch per agent |

### Services (`src/phaze/services/`)

| Abstraction | File | Role |
| ----------- | ---- | ---- |
| `scan_directory` | `tasks/scan.py` | Agent-side chunked directory walk + SHA-256 hash, POSTed to `/api/internal/agent/files` for upsert (rows only; no auto-enqueue). agent-side scanning removed the older api-server-side `services/ingestion.py::run_scan` path. |
| Proposal generation | `proposal.py`, `proposal_context.py`, `proposal_parsing.py`, `proposal_persistence.py`, `proposal_provider.py` | Stable service facade over context loading, response parsing, sequential transaction-neutral persistence, and the rate-limited provider edge |
| Review read models | `review.py`, `review_changes.py`, `review_tagwrite.py`, `review_dedupe.py`, `review_cue.py` | Stable router facade over four degrade-safe operator workspace capabilities; each reader owns its nested transaction scope |
| `get_stage_progress` / `_derive_stats` | `services/pipeline/stages.py` / `routers/pipeline/dashboard_stats.py` | Per-DAG-node DB-truth `COUNT(DISTINCT)` off each stage's output table (the rendering authority); `_derive_stats` re-expresses the former state-grouped `get_pipeline_stats` keys off this derived source  |
| `get_global_reconciliation` / `get_agent_reconciliations` | `services/pipeline/reconciliation.py` | Scanned-vs-file-row dedup reconciliation (latest completed batch per agent); degrade-safe, hidden when `deduped == 0` |
| `incr_*` / `read_counters` | `pipeline_counters.py` | Durable Redis per-function enqueued/completed counters (non-authoritative cache) |
| `execute_approved_batch` | `tasks/execution.py`, `tasks/execution_filesystem.py` | Agent task/reporting facade over the containment-safe copy → verify → delete and crash-replay filesystem engine |
| `AgentTaskRouter` | `agent_task_router.py` | Per-agent SAQ enqueuer (`phaze-agent-<id>`) |
| `execution_dispatch` helpers | `execution_dispatch.py` | Group / revoked-filter / chunk approved proposals |
| `PhazeAgentClient` | `agent_client.py` | Agent → server HTTP wrapper (tenacity, no-4xx-retry) |
| `classify` / `sort_key` | `agent_liveness.py` | Agent liveness classification for admin UI |
| `enqueue_process_file` / `process_file_job_key` | `analysis_enqueue.py` | FastAPI-free shared seam: builds the complete `ProcessFilePayload` and pins `timeout=0`, `retries=2`, and `heartbeat=analysis_job_heartbeat_sec`; the central hook stamps `process_file:<file_id>` and re-pins the same policy on recovery replay |
| Set projection math / writer / backfill | `set_projection.py`, `set_projection_writer.py`, `set_projection_backfill.py` | Pure projection math, the live analysis-completion writer, and resumable stored-JSONB backfill; none re-runs analysis |
| Timeline / journey / segments / facts / glyphs | `analysis_timeline.py`, `harmonic_journey.py`, `track_segments.py`, `record_facts.py`, `set_glyph_colors.py` | Presentation helpers over the narrow stored projection, shared by the record, proposal, pipeline, search, and review surfaces |

### Tasks (`src/phaze/tasks/`)

| Abstraction | File | Role |
| ----------- | ---- | ---- |
| `apply_deterministic_key` / `increment_completed` | `_shared/deterministic_key.py` | Central `before_enqueue` deterministic-key hook (13-function registry) + `after_process` completed-counter hook |
| Control settings | `controller.py` | SAQ entry for fileless jobs; on boot runs the gated `recover_orphaned_work` (queue-loss recovery, no-op on a durable restart) — no steady-state auto-advance cron  |
| Agent-worker settings | `agent_worker.py` | SAQ entry for file-bound jobs; the liveness heartbeat runs as a startup asyncio background task, not a cron |
| `process_file` | `functions.py` | essentia analysis → PUT via HTTP |
| `extract_file_metadata` | `metadata_extraction.py` | mutagen tag extraction → PUT via HTTP (operator-triggered) |
| `recover_orphaned_work` | `reenqueue.py`, `recovery_policy.py`, `recovery_queries.py`, `recovery_replay.py`, `recovery_backfill.py` | Stable task facade over pure orphan/replay planning, database inputs, queue/regeneration effects, and startup ledger backfill. `process_file` is always re-normalized to `timeout=0`, `retries<=2`, and the current derived heartbeat |
| `reconcile_cloud_jobs` | `reconcile_cloud_jobs.py`, `cloud_reconcile_observation.py` | Controller cron facade: observation/classification is read-only; the facade retains advisory-lock, commit, cleanup, redrive, and Kueue `_reconcile_one` ownership |
| `execute_approved_batch` | `execution.py`, `execution_filesystem.py` | Per-chunk agent orchestration over the guarded destructive filesystem engine (one injected `FilesystemPrimitives` object does every filesystem operation) |
| `_heartbeat_loop` / `send_heartbeat` | `heartbeat.py` | 30s heartbeat POST run as a startup asyncio background task, not a SAQ cron; `heartbeat_tick` retained as a thin back-compat shim |

## 🖥️ User Interface / Information Architecture (v7.0)

The admin UI is a responsive persistent console shell. It began as the console shell / console layout three-column
"Hybrid Console" and has since gained an actionable Summary, grouped navigation, shared workspace
primitives, and narrow-screen drawer behavior. The current rail/templates are authoritative; the
dated v7 design specifications describe the original cutover, not every later refinement.

### Shell layout

- **Left — rail (navigation spine).** Fourteen destinations in four labelled groups, each
  pipeline node carrying a live count bound to `$store.pipeline`:
  **Overview** (Summary · Files) · **Pipeline** (Discover · Metadata · Analyze · Tracklists ·
  Propose changes) · **Review** (Changes Review · Duplicates · Junk review · Cue sheets · Execute approved) ·
  **Operations** (Audit log · Agents & compute lanes). `/s/audit` and
  `/s/agents` are resolved through the shell's `UTILITY_PANES` whitelist (the console utility panes/.4) the
  same way a DAG stage is, so they swap into `#stage-workspace` rather than navigating to the
  legacy `/audit/` / `/admin/agents` pages (which now 301-redirect into these panes, preserving
  the query string). Config (`/s/runtime-config`, titled "Config") is a utility pane too but is not
  a rail destination: it opens from the gear icon (`#config-trigger`) in the header, and carries the
  force-local routing override (`shell/partials/_routing_override_section.html`). The former Routing
  page was removed, so the rail went from fourteen destinations to thirteen, and
  `/s/operations` now 307-redirects to `/s/runtime-config`.

  Two consolidations produced the grouping above, and both are easy to mis-read from an older
  revision of this file. The Enrich group lost its Fingerprint node and the Identify group its
  Track-ID node when audio fingerprinting was removed (2026-07-28). Then the review selection change /
  ADR-0008 (changes review approval boundary) replaced the three separate Rename / Path, Tag write and Move files nodes with the
  single **Changes Review** destination — the only surface that authorizes filename/destination
  proposals and the separate, reversible tag-write decisions — taking the rail from sixteen
  destinations to fourteen. `rename`, `tagwrite`
  and `move` survive only as compatibility aliases that all resolve to Changes Review
  (`DOCUMENT_TITLES` in `routers/shell.py`). The grouping above matches
  `templates/shell/partials/rail.html`.
- **Main — stage workspace.** The selected rail node's file queue / lane summary / approval
  diffs.
- **Overlay — per-file record drawer.** It opens on demand without creating a second approval path.

### Rail-as-nav swap contract

`src/phaze/routers/shell.py` owns the shell. `GET /` renders the full shell with the actionable
**Summary** selected; `_derive_summary_overview` supplies collection metrics, pipeline flow,
recommended action, recent activity, and problem counts. Analyze stays directly reachable at
`/s/analyze`. Clicking a rail node
issues an HTMX `GET /s/<stage>` that
returns only the stage's content fragment and swaps it into the single `#stage-workspace`
target (`hx-push-url` keeps the URL bookmarkable). `stage` is resolved through a strict
static whitelist, `STAGE_PARTIALS` (`shell.py`), that maps each rail-node id to its
workspace partial (e.g. `analyze` → `pipeline/partials/analyze_workspace.html`) — `stage` is
never interpolated into a template path (template-path-injection mitigation); an
unknown stage 404s. The full-page-vs-fragment fork mirrors the legacy `search.py` shape, and
the legacy top-level routes (`/proposals`, `/tracklists`, `/tags`, `/cue`, `/duplicates`,
`/preview`, `/pipeline`, `/search`) now **302-redirect into the corresponding shell stage**
so old bookmarks survive.

Live per-stage counts, agent liveness, and pause/priority state all ride the **single**
existing `/pipeline/stats` 5-second poll  via out-of-band swaps into an Alpine
`$store.pipeline` store — the shell adds no second poll loop.

### Global surfaces

- **⌘K command palette** (`shell/partials/cmdk_modal.html`) — a Cmd-K combobox unifying
  search over files / tracklists / artists plus quick commands; it reuses the existing
  `/search/` HX branch and replaces the former Search tab.
- **Header status strip** (`shell/partials/header.html`) — a single `agentOnline` liveness
  dot plus an **Agents · {n}** link (bound to `$store.pipeline.agentOnline`, refreshed by the
  existing `/pipeline/stats` 5-second OOB poll), and the force-local routing **force-local** routing-override
  pill (`shell/partials/_force_local_pill.html`, seeded from `get_route_control`, hx-posting the
  thin write endpoint). The per-backend N-lane grid lives in the **Analyze** workspace, not the
  header.
- **Per-file record slide-in** (`shell/partials/record_host.html`) — a `role="dialog"
  aria-modal` panel that slides in over the shell from a file row or from ⌘K, carrying the
  file's windowed analysis timeline, metadata/identity, and its pending approvals.

### Review & Apply gate

The Review group separates proposal authorization from execution. **Changes Review** is the one
surface for filename/destination proposal decisions and separate reversible tag-write decisions;
selected rows use the guarded `/proposals/bulk` path, while the former corpus-wide
`bulk-approve-high-confidence` route is removed. Duplicates and CUE sheets retain their own review
workspaces. **Execute approved** then shows a preflight manifest and confirmation before it calls
`POST /execution/start`; it dispatches already-approved proposals and grants no new approval.

## 🗂️ Directory Rationale

The package is organized by responsibility so the control/agent import boundary stays clean.
See [Project Structure](project-structure.md) for the full tree; the load-bearing
top-level directories under `src/phaze/` are:

- `models/` — SQLAlchemy ORM models and their enums (the schema source of truth).
- `enums/` — DB-free enums importable without SQLAlchemy, so agent-side schemas can use them
  without dragging in the ORM.
- `schemas/` — Pydantic request/response contracts; `agent_*.py` schemas are DB-free and
  load inside the agent worker.
- `routers/` — FastAPI endpoints: UI routers, the `/api/v1` public API, and the
  `/api/internal/agent/*` internal API plus `/admin/agents`.
- `services/` — business logic, kept free of FastAPI/request concerns so tasks and routers
  can both call it.
- `tasks/` — SAQ jobs split by role into `controller.py` (fileless) and `agent_worker.py`
  (file-bound), with `_shared/` holding the DB-free startup helpers and the central
  deterministic-key `before_enqueue` / counter hooks.
- `agent_watcher/` — the standalone watchdog-based file watcher (agent role, not a SAQ
  worker).
- `templates/` + `static/` — server-rendered HTMX/Tailwind UI assets.

______________________________________________________________________

**Related docs:** [Project Structure](project-structure.md) ·
[Database](database.md) · [API Reference](api.md) · [Configuration](configuration.md) ·
[Deployment](deployment.md)
