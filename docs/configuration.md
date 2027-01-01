# Configuration

Startup settings use environment variables and `.env`; live scalar policy also uses `runtime.toml` and database overrides. Backend and bucket resources use a separate reloadable `backends.toml` registry. See [`.env.example`](../.env.example) for the operator-facing defaults.

The canonical public import surface is [`src/phaze/config.py`](../src/phaze/config.py). The [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/) hierarchy lives behind that facade in [`config_base.py`](../src/phaze/config_base.py), [`config_control.py`](../src/phaze/config_control.py), and [`config_agent.py`](../src/phaze/config_agent.py).

## How settings are loaded

Phaze splits settings into a shared `BaseSettings` class plus two role-specific subclasses, selected at process boot by the `PHAZE_ROLE` env var:

| `PHAZE_ROLE` | Settings class    | Role                                                                 |
|--------------|-------------------|---------------------------------------------------------------------|
| `control` (default) | `ControlSettings` | Application server: LLM proposals, Discogs matching, fileless tasks |
| `agent`      | `AgentSettings`   | File server: HTTP client to the app server, file-bound SAQ tasks    |

`get_settings()` (cached via `lru_cache`) is the single dispatch point. A module-level `settings = ControlSettings()` singleton is preserved for back-compat with existing `from phaze.config import settings` call sites; agent entry points call `get_settings()` / `AgentSettings()` directly.

**Env var binding:** most fields bind to the uppercased field name (e.g., `scan_path` ← `SCAN_PATH`). Several fields are bound to an explicit `PHAZE_*` alias via `validation_alias=AliasChoices(...)`, in which case the `PHAZE_*` form is the documented operator-facing name and the bare name still works for in-process / test convenience. Both forms are listed below where they differ.

## Secrets via files (`_FILE` convention)

Every **secret-bearing** setting also accepts a `<VAR>_FILE` sibling that points at a file containing the secret — the same convention used by the official Postgres/Redis images and our sibling service `discogsography`. This lets a deployment share a single Docker/Swarm secret (`/run/secrets/...`), a Kubernetes secret mount, or a SOPS-decrypted file with Phaze without inlining the cleartext into an env var.

The secret-bearing fields and their `_FILE` siblings:

| Field | Roles | `_FILE` variables (any one works) |
|-------|-------|-----------------------------------|
| `anthropic_api_key` | control | `ANTHROPIC_API_KEY_FILE` |
| `openai_api_key`    | control | `OPENAI_API_KEY_FILE` |
| `database_url`      | all     | `PHAZE_DATABASE_URL_FILE`, `DATABASE_URL_FILE` |
| `redis_url`         | all     | `PHAZE_REDIS_URL_FILE`, `REDIS_URL_FILE` |
| `queue_url`         | all     | `PHAZE_QUEUE_URL_FILE` |
| `agent_token`       | agent   | `PHAZE_AGENT_TOKEN_FILE`, `AGENT_TOKEN_FILE` |
| `push_ssh_key`      | agent   | `PHAZE_PUSH_SSH_KEY_FILE` (whitespace **preserved**) |
| `push_known_hosts`  | agent   | `PHAZE_PUSH_KNOWN_HOSTS_FILE` (whitespace **preserved**) |

> **Removed in 2026.7.1:** the flat control-plane S3 and kube
> secret env vars are gone with no shim. Per-backend secrets now live as inline
> `*_file` pointers inside `backends.toml` (each S3 bucket's access/secret key and
> each Kueue backend's kubeconfig / SA token), resolved by the shared secret-file
> helper. Only the control-plane secrets above (LLM keys + `database_url` /
> `redis_url` / `queue_url`) remain on the env `<VAR>_FILE` path. See
> **[Backend registry (`backends.toml`)](#backend-registry-backendstoml)** below.

Semantics (implemented by the shared `_resolve_secret_files` validator in `config_secrets.py`, which derives the `_FILE` names from each field's existing aliases):

- **One `_FILE` per accepted env name.** A field bound to both `PHAZE_DATABASE_URL` and `DATABASE_URL` honors `PHAZE_DATABASE_URL_FILE` **and** `DATABASE_URL_FILE`.
- **Precedence:** an explicitly-set direct env var always wins over its `_FILE` sibling. The file is read only when the direct var is unset.
- **Newline stripping:** surrounding whitespace and trailing newlines are stripped (`.strip()`). This is critical for `PHAZE_AGENT_TOKEN` — the *entire* wire string (prefix included) is hashed by `phaze.routers.agent_auth.hash_token`, so a stray `\n` from a heredoc/`echo`-created secret file would otherwise make the hash never match (a permanent 401).
- **Whitespace-preserved exceptions:** `push_ssh_key` and `push_known_hosts` are the **only** `_FILE` secrets kept **verbatim** (NOT stripped), because OpenSSH requires the trailing newline on key material / known_hosts lines — stripping it makes `ssh` reject the key (`invalid format` / `error in libcrypto`). They are members of `AgentSettings.SECRET_FILE_PRESERVE_WHITESPACE` in `config_agent.py`.
- **Fail-fast:** if a `_FILE` var is set but the path is missing or unreadable, startup raises a `ValidationError` naming the variable and path — it never silently falls back to an empty secret.
- Resolution runs **before** the required-field and production guards (`_enforce_required_agent_fields`, the HTTPS/Redis-password validators), so a `_FILE`-sourced `PHAZE_AGENT_TOKEN` satisfies the required-field guard. `SecretStr` fields stay `SecretStr` (masked in logs/reprs) after resolution.

Example (Docker secret mounted at `/run/secrets/anthropic_api_key`):

```bash
ANTHROPIC_API_KEY_FILE=/run/secrets/anthropic_api_key   # no ANTHROPIC_API_KEY needed
```

Resolution order for a single secret-bearing field (`_resolve_secret_files`):

![Secrets via files (`_FILE` convention)](diagrams/configuration-1.png)

[Open the interactive-size HTML](diagrams/configuration-1.html) · [Download SVG](diagrams/configuration-1.svg)

## Core settings (all roles)

| Variable                          | Required | Default                                                  | Description                                                                 |
|-----------------------------------|----------|----------------------------------------------------------|-----------------------------------------------------------------------------|
| `PHAZE_ROLE`                      | No       | `control`                                                | Selects the settings subclass: `control` or `agent`.                        |
| `PHAZE_DATABASE_URL` (or `DATABASE_URL`) | No | `postgresql+asyncpg://phaze:phaze@postgres:5432/phaze`    | PostgreSQL connection string. Use `localhost` when running on the host instead of in Compose. |
| `PHAZE_REDIS_URL` (or `REDIS_URL`)| No       | `redis://redis:6379/0`                                    | Redis connection string. **Cache / rate-limit / counters only** — no longer the SAQ broker (see `PHAZE_QUEUE_URL`). In production agent mode, a password is required (see Per-environment overrides). |
| `REDIS_PASSWORD` (or `redis_password`) | No | (none) | Raw (un-encoded) Redis AUTH password. When set, percent-encoded into `redis_url`'s userinfo at construction time — safe for a password containing `/`, `#`, `?`, or `%`, which would otherwise break `redis.asyncio.Redis.from_url`'s RFC-3986 parser if embedded raw into the URL. Wins over any password already present in `redis_url`/`PHAZE_REDIS_URL`. Under docker compose, `REDIS_PASSWORD` is the SAME value `redis-server --requirepass` uses, passed through as its own env var rather than pre-assembled into a DSN. |
| `PHAZE_QUEUE_URL` (or `queue_url`)| No       | `postgresql://phaze:phaze@postgres:5432/phaze`            | SAQ Postgres broker DSN. Must be the **raw libpq** form (`postgresql://…`), NOT the SQLAlchemy `postgresql+asyncpg://` dialect — psycopg3's pool cannot parse the `+driver` suffix (an `+asyncpg`/`+psycopg` value is auto-normalized). Carries DB credentials, so it is secret-bearing (`PHAZE_QUEUE_URL_FILE`). On agent hosts it points at the app-server Postgres LAN IP:5432 — agents open a psycopg3 pool to it (a separate broker connection in addition to authenticated HTTP). |
| `DEBUG`                           | No       | `false`                                                  | Enable SQLAlchemy statement echo (separate from application log detail).                                                          |
| `SCAN_PATH`                       | No       | `/data/music`                                            | Music directory mounted for scanning.                                       |
| `MODELS_PATH`                     | No       | `/models` (config default; `.env.example` uses `./models`) | Essentia audio-analysis model directory, mounted read-only and validated at worker boot; phaze never downloads models. Point it at the consolidated set, or provision one with `just download-models <dir>`. |
| `PHAZE_ENABLE_SAQ_UI` (or `enable_saq_ui`) | No | `true`                                          | Mount SAQ's built-in queue-monitoring dashboard at `/saq` in the `phaze-api` app (reusing the lifespan SAQ `PostgresQueue` instances; no extra broker, no extra port). Set `false` to skip the mount entirely. See [api.md](api.md) → SAQ Monitoring UI. |


`API_HOST` and `OUTPUT_PATH` are not consumed Settings inputs. The certificate entrypoint reads `PHAZE_API_HOST` for the certificate common name, while Compose reads `API_PORT` for the host mapping; neither changes the API process's internal bind port.

## Worker / task queue settings (all roles)

| Variable                       | Required | Default | Description                                          |
|--------------------------------|----------|---------|------------------------------------------------------|
| `WORKER_MAX_JOBS`              | No       | `8`     | Concurrent SAQ jobs per worker.                      |
| `WORKER_JOB_TIMEOUT`          | No       | `600`   | Per-job timeout in seconds.                          |
| `WORKER_MAX_RETRIES`          | No       | `4`     | Max attempts per job (1 initial + 3 retries).        |
| `WORKER_PROCESS_POOL_SIZE`    | No       | `4`     | Concurrency bound (`asyncio.Semaphore`) on in-flight essentia analysis subprocesses per agent worker. |
| `WORKER_KEEP_RESULT`          | No       | `3600`  | Seconds SAQ retains a finished job's result.         |
| `PHAZE_ABORTING_REAP_SLACK_SECONDS` (or `aborting_reap_slack_seconds`) | No | `300` | Seconds of grace ADDED ON TOP OF a finite-timeout job's own `timeout` before a `saq_jobs` row stuck in `status='aborting'` is reaped (deleted, releasing its deterministic key). The bound is PER-ROW (`job_timeout + this`, the queue-monitor integration), not one fixed value — under the retired policy, a 7200s `process_file` job received a 7200s+slack window rather than the same window as a 600s default job. The bound is on `started`, not `touched` — SAQ's sweeper bumps `touched` on every abort pass, so a touched-based bound would never trigger. A row whose blob carries no explicit `timeout` falls back to the bare SAQ default (10s) plus this slack. Explicit `timeout=0` rows are excluded; current `process_file` liveness is heartbeat-owned. |
| `PHAZE_ACTIVE_REAP_SLACK_SECONDS` (or `active_reap_slack_seconds`) | No | `900` | The sibling of the knob above, for `status='active'` — the OTHER status outside SAQ's `_enqueue` overwrite allowlist. `PostgresQueue._dequeue` marks rows `active` in bulk and buffers them in-process, so any worker death strands every buffered row with nothing alive to finalize it; under the retired finite-timeout policy, each row held `process_file:<file_id>` hostage and made its file un-requeueable by every path, including the recovery CLI (2,413 such rows / 2,411 un-analyzed files measured on the live deployment). Same three guards as the `aborting` reaper (per-row `job_timeout + this`, measured on the frozen `started`, with a status CAS in the DELETE). **Wider default than the 300s `aborting` slack on purpose:** `aborting` is a post-give-up status while `active` is a live one. The current `process_file` policy is different: `timeout=0`, a heartbeat derived from `analysis_stall_timeout_sec`, and `retries=2`; both generic reapers exclude it. The reaper deletes an eligible finite-timeout `saq_jobs` row ONLY; the file's `scheduling_ledger` row is the recovery source and is deliberately kept. |
| `PHAZE_SCAN_STALL_SECONDS` (or `SCAN_STALL_SECONDS`) | No | `86400` (24h) | Seconds with no progress before a RUNNING scan is reaped as stalled by the control worker's every-minute cron. Lives on `BaseSettings`, so both roles parse it, but only the control worker runs the reaper. `scan_directory` is an unbounded (`timeout=0`) BULK job, so this progress-based reaper is its sole liveness guard — the generous 24h default keeps a healthy-but-slow scan (e.g. SHA-256 hashing a multi-GB concert video on a network mount) from being falsely reaped. The admin UI flips a RUNNING scan to an amber "stalled?" indicator at **half** this threshold (12h), before the hard reap. `.env.example` ships only a commented example, so the effective default is the field default. |

`WORKER_JOB_TIMEOUT=600` and `WORKER_MAX_RETRIES=4` are generic role defaults, not the analysis
policy. Every fresh enqueue and every scheduling-ledger replay passes through
`apply_project_job_defaults`, which pins `process_file` to **`timeout=0`**, a heartbeat derived as
**`2 × analysis_stall_timeout_sec`** (`3600` at the `1800` default), and **`retries=2`**. The hook
also replaces a legacy replay carrying the retired `timeout=7200` value, so recovery cannot silently
restore the old wall clock.

The same hook pins `execute_approved_batch` to **`timeout=0`** and a fixed **`heartbeat` of 1800 s**
(`constants.EXECUTE_JOB_HEARTBEAT_SEC`), and leaves its retries at `WORKER_MAX_RETRIES`.
One execute job moves a chunk of up to 500 files and reads each one in full, so the 600 s role
default capped a chunk at roughly 45 GB at 150 MB/s (arithmetic, not observed). The job touches its heartbeat while it hashes or
copies bytes and as each proposal finishes, so only 1800 s with no progress gets it swept and
retried. Jobs enqueued before this change keep the `timeout=600` they were stored with.

### Per-lane agent-worker concurrency

Only the agent lane worker (started with `PHAZE_AGENT_LANE` set) reads these; they live on `BaseSettings` so both roles parse cleanly.

| Variable                       | Required | Default | Description                                          |
|--------------------------------|----------|---------|------------------------------------------------------|
| `PHAZE_LANE_ANALYZE_CONCURRENCY` (or `lane_analyze_concurrency`) | No | *(host-derived)* | Concurrency of the analyze lane worker (`process_file`; one CPU-bound Essentia `analysis_child` subprocess per active job). **Not a fixed default**: a `default_factory` returns `derive_sizing().concurrency`, i.e. `physical_cores // intra_op_threads` — see [Thread sizing](#thread-sizing--derived-from-the-host-not-configured), which derives both halves together. This matters for memory: peak analyze RSS is *concurrency × per-child-process peak*, so a host with more physical cores runs more Essentia child processes, not larger ones. Set it explicitly to pin the lane (the cloud-agent compose's `worker` service sets `1`). |
| `PHAZE_LANE_META_CONCURRENCY` (or `lane_meta_concurrency`) | No | `2` | Concurrency of the meta lane worker (extract/scan/execute; light/fast). |
| `PHAZE_LANE_IO_CONCURRENCY` (or `lane_io_concurrency`) | No | `4` | Concurrency of the io lane worker (`s3_upload`/`push_file`; network-bound, off CPU budget). |
| `PHAZE_AGENT_HEARTBEAT` (or `agent_heartbeat_enabled`) | No | `true` | Whether this agent worker launches the liveness heartbeat background task. **Compose sets this `true` on all three lane workers** (`worker-analyze`, `worker-meta`, `worker-io`), each beat tagged with its own lane, so a dead lane is visible instead of being masked by a live sibling. It is `false` only on the unlaned transitional `worker-drain` service, whose beat would carry no lane tag. **Do not reintroduce the former "exactly one heartbeat per agent, on worker-analyze" rule** — it was reverted by per-lane agent heartbeats because it pinned the agent's whole liveness signal (and its work-routing rank, via `select_active_agent`'s `ORDER BY last_seen_at DESC`) to one process, so a single stalled analyze worker marked the entire agent DEAD and cost it routing while its other lanes were busy. The control plane keeps `max(last_seen)` plus a per-lane depth breakdown. |

### Database connection pool tuning (all roles)

These size the SQLAlchemy engine pool shared by the api and control-worker engines, plus the control-side per-`(agent, lane)` dispatch queues in `services/agent_task_router.py`. Defaults are deliberately conservative because phaze reaches Postgres through PgBouncer in session mode, where every client connection pins one upstream server connection for its lifetime.

| Variable                       | Required | Default | Description                                          |
|--------------------------------|----------|---------|------------------------------------------------------|
| `PHAZE_DB_POOL_SIZE` (or `db_pool_size`) | No | `5` | SQLAlchemy engine `pool_size` for the api + control-worker engines. |
| `PHAZE_DB_MAX_OVERFLOW` (or `db_max_overflow`) | No | `5` | SQLAlchemy engine `max_overflow` for the api + control-worker engines. |
| `PHAZE_DB_POOL_TIMEOUT` (or `db_pool_timeout`) | No | `10` | Seconds to wait for a pooled connection before failing fast. |
| `PHAZE_DB_POOL_RECYCLE` (or `db_pool_recycle`) | No | `1800` | Recycle a pooled connection after this many seconds (30 min) so idle server slots are freed rather than pinned indefinitely. |
| `PHAZE_DB_POOL_PRE_PING` (or `db_pool_pre_ping`) | No | `true` | Validate a pooled connection before checkout, dropping dead server connections instead of handing one out. |
| `PHAZE_DISPATCH_QUEUE_MIN_SIZE` (or `dispatch_queue_min_size`) | No | `0` | psycopg3 `min_size` for each control-side per-(agent,lane) dispatch queue. `0` avoids minimum-pool prewarming; used connections may remain idle until `max_idle` shrink maintenance. It does not force immediate eviction. |
| `PHAZE_DISPATCH_QUEUE_MAX_SIZE` (or `dispatch_queue_max_size`) | No | `2` | psycopg3 `max_size` for each control-side per-(agent,lane) dispatch queue, capping the enqueue burst. |

## Runtime config hot-reload

Since runtime configuration hot reload (2026-09), a **subset** of settings can be changed on a running `api` /
control-worker / agent-worker process — no restart, no dropped in-flight jobs. Everything else
keeps today's static, read-once-at-start path (the tables throughout this document). Design
rationale, layering, trigger decisions and the SAQ-subclass mechanics:
[`docs/design/0019-runtime-config-hot-reload.md`](design/0019-runtime-config-hot-reload.md)
(ADR-0019 (runtime config hot-reload)). This section is the operator how-to plus the key list.

### How to change a reloadable key

Three triggers, all converging on the same validate → atomic swap → apply pipeline
(`src/phaze/runtime_config.py`) — a trigger only decides *when* to rebuild, never what the
rebuilt snapshot contains:

1. **Admin UI/API** (writes the top, DB-override layer) — the "Config" page in the admin
   shell (`/s/runtime-config`), backed by `POST`/`DELETE /admin/runtime-config/<key>`. Carries
   **no authentication of its own** — it sits behind the same private-LAN trust boundary as every
   other operator admin surface in this repo (ADR-0019 (runtime config hot-reload) §10); every attempt, accepted or rejected,
   is audit-logged as the compensating control. An invalid value is rejected (400, with the
   validation error) with **nothing stored** — it is previewed through the same validation path a
   real reload uses before the DB write happens, never written-then-rolled-back.
2. **Watched `runtime.toml`** — edit the file inside the **directory** named by
   `PHAZE_RUNTIME_CONFIG_DIR` (default `/etc/phaze/runtime`); a flat top-level `key = value` TOML
   file, e.g. `worker_max_jobs = 12`. See
   [deployment.md → Mounting `runtime.toml` and `backends.toml`](deployment.md#mounting-runtimetoml-and-backendstoml)
   for the mount requirement — **mount the directory, never the file itself**.
3. **SIGHUP** — `docker compose kill -s HUP <service>` (api, control worker, or an agent lane
   worker) re-reads the `file` and `override` layers on that one process. It is a plain reload
   trigger; it never stops the process, and does not disturb SAQ's own `SIGINT`/`SIGTERM`
   handling.

A reload builds a fresh, immutable snapshot **off** the event loop (file IO, TOML parse, pydantic
validation, the core-oversubscription check), and only then **atomically swaps** the reference
every reader sees — one attribute assignment, so a reader never sees a partially-applied config.
A candidate that fails validation, or that a registered validator vetoes (e.g. registry reload hooks's
"a `backends.toml` removal cannot drop a backend with in-flight `cloud_job` rows"), **rejects the
whole reload** and keeps the last-good snapshot in force — reported as a structured error, never
a crash and never a partial apply. Every reload attempt, successful or not, logs one structured
line (`phaze.runtime_config reload`) with the trigger source, every changed key's old/new value,
and the outcome, and emits `phaze_config_reloads_total` / `phaze_config_last_reload_successful` /
`phaze_config_last_reload_success_timestamp_seconds` (see
[`docs/telemetry/metric-catalogue.md`](telemetry/metric-catalogue.md), the authoritative source
for these names).

### Layer precedence (highest wins)

For a reloadable key only:

1. **override** — the DB override table, set via the admin API/UI
2. **file** — the watched `runtime.toml`
3. **env** — `*_FILE` / `.env`, resolved once when the process starts (this layer is fixed for
   the life of the process — a container's environment does not change under it)
4. **default** — the code defaults (`derive_sizing()` for the two thread-count keys; the plain
   pydantic-settings default for everything else)

A **restart-only** key never participates in this ladder: an attempt to set one through the
`file` or `override` layer **rejects the whole reload**, reporting "requires restart" and the
key's *name only* (several restart-only keys carry credentials, so only the name is ever logged
or returned). That includes the admin API's own rejection line: a POST to a restart-only or unknown
key logs the key, never the submitted value.

**The override table is shared, so its readers filter it**. A row whose key a
later build renamed or made restart-only (a *stale* row), or a key only a newer control plane knows,
is **ignored and reported by name** by both readers — the api/control-worker override provider
and each agent's config poll — and every other override still applies. The admin pane lists stale
rows under "Stale overrides (ignored)" with a Remove control; `DELETE /admin/runtime-config/<key>`
removes one even though the key is not reloadable. The local `runtime.toml` is **not** filtered:
an unknown key there is this host's own typo and still rejects the reload.

**A thread env var is a ceiling** (stale override filtering, an implementer decision). When an agent's
process environment sets `TF_NUM_INTRAOP_THREADS` or `OMP_NUM_THREADS`, the `file` and `override`
layers may **lower** that key on that agent but never raise it: a higher value is capped at the env
value, logged, and reported with source `env` in the agent's effective config. The override table is
fleet-wide, and the arm64 agent image's `OMP_NUM_THREADS=1` is a correctness pin
([`arm64-agent-image.md`](arm64-agent-image.md) fix #4), so an `analysis_omp_threads` raise meant for
x86 agents never reaches an arm64 agent's analysis children. To make a thread key fully live-tunable
on a host, leave its env var unset there.

### Reloadable keys

| Key | Env var (unchanged meaning) | Applies |
|-----|------------------------------|---------|
| `log_level` | `PHAZE_LOG_LEVEL` | Immediately — `configure_logging` is re-applied (already idempotent). Accepted values: `DEBUG` \| `INFO` \| `WARNING` \| `ERROR` \| `CRITICAL`, fixed and identical across every process type (api, control worker, every agent lane worker) — see the note below the table. |
| `worker_max_jobs` | `WORKER_MAX_JOBS` | Grow: immediately — the phaze SAQ `Worker` subclass (ADR-0019 (runtime config hot-reload) §8) spawns the extra job loops right away. Shrink: by attrition — a loop parked idle in dequeue is trimmed at once, but a loop mid-job finishes that job first; never a forced kill. |
| `lane_analyze_concurrency` | `PHAZE_LANE_ANALYZE_CONCURRENCY` | Same grow/shrink shape as `worker_max_jobs`, on the analyze-lane agent worker only (effective concurrency is `min(lane knob, worker_max_jobs)`). |
| `lane_meta_concurrency` | `PHAZE_LANE_META_CONCURRENCY` | Same, on the meta-lane agent worker. |
| `lane_io_concurrency` | `PHAZE_LANE_IO_CONCURRENCY` | Same, on the io-lane agent worker. |
| `worker_process_pool_size` | `WORKER_PROCESS_POOL_SIZE` | Grow: wakes any analysis call already waiting on the semaphore immediately. Shrink: lowers the ceiling and drains by attrition — an in-flight essentia `analysis_child` subprocess is never cancelled. Also resizes the per-agent telemetry worker-slot pool to match (see [`docs/design/0017-telemetry-export-topology.md`](design/0017-telemetry-export-topology.md) §8), so the two can never drift apart. |
| `analysis_intra_op_threads` | `TF_NUM_INTRAOP_THREADS` — an env override read directly, not a settings field; defaults from `derive_sizing()` | New analysis children only. Stamped into a child's environment at spawn time; a child already running keeps whatever thread counts it was `exec`'d with, unaffected. |
| `analysis_omp_threads` | `OMP_NUM_THREADS`, same shape as above | New analysis children only, same as above. For both thread keys, a value set in the agent's env is a ceiling the reloadable layers cannot raise (above). |
| `analysis_stall_timeout_sec` | `PHAZE_ANALYSIS_STALL_TIMEOUT_SEC` | The **next** job's liveness window. A job already in flight keeps the stall timeout it started with. |
| `cloud_route_threshold_sec` | `PHAZE_CLOUD_ROUTE_THRESHOLD_SEC` | The next routing decision — read fresh from the live snapshot per file, never cached. |

The following policy controls also reload through the same validated path. Their environment inputs retain their existing names and precedence. Enter boolean values as `true` or `false`, retry delays as a JSON array such as `[120, 600, 1800]`, and fractional controls as decimal numbers. The API/controller applies valid overrides after persistence; agent workers adopt them on their next bounded config poll. The standalone watcher polls independently every 30 seconds; local file edits there apply on SIGHUP. Pending files retain their captured settle/grace policy. One-shot cloud analysis fetches policy before starting work.

| Key | Environment baseline | Applies |
|---|---|---|
| `aborting_reap_slack_seconds` | `PHAZE_ABORTING_REAP_SLACK_SECONDS` | Grace added to each aborting job's own serialized timeout on the next reap. Changing it never changes job timeouts or progress-only analysis exclusions. |
| `active_reap_slack_seconds` | `PHAZE_ACTIVE_REAP_SLACK_SECONDS` | Grace added to each stranded active job's own serialized timeout on the next reap. Progress-only heartbeat jobs remain excluded. |
| `analysis_progress_interval_sec` | `PHAZE_ANALYSIS_PROGRESS_INTERVAL_SEC` | Minimum seconds between progress reports for the next analysis job. Final progress always flushes; zero disables throttling. |
| `cloud_budget_cooldown_days` | `PHAZE_CLOUD_BUDGET_COOLDOWN_DAYS` | Cloud cooldown checked at the next routing decision. Durable chain exhaustion timestamps remain intact; zero disables cooldown. |
| `cloud_budget_max_chains` | `PHAZE_CLOUD_BUDGET_MAX_CHAINS` | Lifetime cloud-chain ceiling checked at the next routing decision. Spent chains remain recorded; zero disables the ceiling. Local remains eligible. |
| `cloud_budget_max_node_loss` | `PHAZE_CLOUD_BUDGET_MAX_NODE_LOSS` | Lifetime node-loss ceiling checked at the next routing decision. Spent redrives remain recorded; zero disables the ceiling. |
| `cloud_node_loss_max_redrives` | `PHAZE_CLOUD_NODE_LOSS_MAX_REDRIVES` | Node-loss redrive ceiling at the next failure decision. Existing charges are retained. |
| `cloud_redrive_backoff_sec` | `PHAZE_CLOUD_REDRIVE_BACKOFF_SEC` | JSON array of seconds before successive charged redrives. The last value repeats. New redrive decisions use it; already scheduled waits retain their deadline. |
| `cloud_spill_to_local_after_seconds` | `PHAZE_CLOUD_SPILL_TO_LOCAL_AFTER_SECONDS` | Waiting seconds before full cloud capacity permits local spill at the next routing decision. Existing waiting timestamps remain intact. |
| `convention_date_fallback_enabled` | `PHAZE_CONVENTION_DATE_FALLBACK_ENABLED` | Include learned date conventions in the next proposal batch. Approval still gates filesystem changes. |
| `convention_date_min_purity` | `PHAZE_CONVENTION_DATE_MIN_PURITY` | Minimum supporting share for a learned convention in the next proposal batch. One requires unanimity. |
| `convention_date_min_supporting` | `PHAZE_CONVENTION_DATE_MIN_SUPPORTING` | Minimum supporting files for a learned convention in the next proposal batch. |
| `discogs_match_concurrency` | `DISCOGS_MATCH_CONCURRENCY` | Matching concurrency in the next Discogs task. Running task semaphores drain normally. |
| `llm_batch_size` | `LLM_BATCH_SIZE` | Proposal items per batch at the next Generate action. Already queued batches keep their item lists. |
| `llm_max_companion_chars` | `LLM_MAX_COMPANION_CHARS` | Companion context character cap for the next proposal batch. More characters supply more context and tokens. |
| `llm_max_rpm` | `LLM_MAX_RPM` | LLM request ceiling per minute. Waiting callers recheck after each wait; the same Redis window and consumed requests remain intact. |
| `llm_model` | `LLM_MODEL` | Model for the next proposal batch. Already running calls and their parsers retain their model. |
| `push_connect_timeout_sec` | `PHAZE_PUSH_CONNECT_TIMEOUT_SEC` | SSH connection seconds for the next push. Running handshakes retain their limit. |
| `push_max_attempts` | `PHAZE_PUSH_MAX_ATTEMPTS` | Push redrive ceiling at the next failure decision. Existing attempt counters are retained. |
| `push_timeout_sec` | `PHAZE_PUSH_TIMEOUT_SEC` | I/O silence timeout for the next transfer. Live values cannot exceed the 600-second policy used by already queued multipart jobs. Running transfers retain their captured timeout. |
| `s3_client_timeout_sec` | `PHAZE_S3_CLIENT_TIMEOUT_SEC` | Connect and read seconds in newly constructed S3 clients. An active SDK operation retains its client and timeout. |
| `s3_multipart_part_size_bytes` | `PHAZE_S3_MULTIPART_PART_SIZE_BYTES` | Part size for the next staged upload. Existing upload manifests and part boundaries remain intact. |
| `s3_presign_get_ttl_sec` | `PHAZE_S3_PRESIGN_GET_TTL_SEC` | Lifetime of newly signed download URLs. Existing signatures retain their original lifetime. |
| `s3_presign_put_ttl_sec` | `PHAZE_S3_PRESIGN_PUT_TTL_SEC` | Lifetime of newly signed upload URLs. Existing signatures remain valid for their original lifetime; upload job safety minimums still apply. |
| `scan_chunk_size` | `PHAZE_SCAN_CHUNK_SIZE` | Files per chunk for the next scan. The server's separate chunk ceiling always clamps this value; running scans retain their chunk size. |
| `scan_stall_seconds` | `PHAZE_SCAN_STALL_SECONDS` | No-progress seconds before the next scan reap considers a running scan stalled. Progress timestamps are retained. |
| `worker_job_timeout` | `WORKER_JOB_TIMEOUT` | Default timeout for newly enqueued finite-duration jobs. Existing job limits remain serialized; exhaustive analysis always retains its zero wall-clock timeout. |
| `worker_keep_result` | `WORKER_KEEP_RESULT` | Retention seconds on newly enqueued jobs; zero retains results indefinitely and negative values delete them immediately. Existing jobs retain their serialized retention. |
| `worker_max_retries` | `WORKER_MAX_RETRIES` | Default total-attempt budget on newly enqueued jobs, including the initial execution. Explicit job limits and the analysis attempt ceiling remain in force. |
| `analysis_tf_batch_size` | `PHAZE_ANALYSIS_TF_BATCH_SIZE` | TensorFlow inference patches per batch in new analysis children. Smaller batches trade throughput for lower inference memory demand; measured peak RSS is flat below the default 32. Running children keep their original batch. Fixed-batch graphs retain their required size. An agent rejects live values above its deployment baseline (32 when unset); raising that ceiling requires deployment configuration and restart. The API host does not judge agent memory ceilings. |
| `watcher_settle_seconds` | `PHAZE_WATCHER_SETTLE_SECONDS` | Quiet seconds required before a newly discovered path is posted. The standalone watcher adopts policy on its next bounded poll; existing pending files keep their captured settle/grace policy and lineage. |
| `watcher_max_pending_seconds` | `PHAZE_WATCHER_MAX_PENDING_SECONDS` | Maximum pending age before a newly discovered path receives its one grace extension. The standalone watcher adopts policy on its next bounded poll; existing pending entries retain their captured cap and grace state. |

Older agents retain the original ten-key scalar policy envelope. Upgrade an agent to adopt the new policy controls; newer clients explicitly request the typed envelope and remain compatible with older servers.

Policy changes retain durable cloud budgets, attempt counters, Redis request history, stop states and scheduled retry deadlines. Running scans/transfers/proposal batches retain their captured policy; new operations use updated policy. A live push timeout must fit the existing queued-job safety margin; an inference batch must not exceed the host's startup ceiling. Invalid changes preserve the previous snapshot and resources.

`cloud_submit_max_attempts` remains restart-only: spent-chain accounting encodes its exhaustion edge using that ceiling. A live cap change requires persisted per-chain cap identity to avoid losing or double-counting a chain. Other restart-only resource/security inputs remain separate; the [complete inventory](configuration-inventory.md) gives a concrete reason for every retained input and accounts for direct entrypoint, native-library and deployment configuration.

`DEBUG` controls SQLAlchemy statement echo, distinct from application log detail. The development-overlay `PHAZE_DEBUG` input was never an accepted alias and is removed. The `UID`/`GID` example inputs were also unwired and are removed; configure container users/mount ownership through deployment/image settings. Use `PHAZE_LOG_LEVEL=DEBUG` for normal diagnostics. Host `API_PORT`, certificate `PHAZE_API_HOST`/`PHAZE_API_TLS_SANS`, and separate ORM/broker URLs keep their supported behavior.

**`log_level` accepts the same five levels in every process:** `DEBUG`, `INFO`, `WARNING`,
`ERROR` and `CRITICAL`. Validation does not depend on the process logging registry; uvicorn's
extra `TRACE` level is not accepted as a live setting. The separate startup environment path
retains `configure_logging`'s logged INFO fallback for an unknown level.

Everything else — every other field on `ControlSettings`/`AgentSettings`, documented in its own
section throughout the rest of this page (DB/queue/Redis connection URLs, auth tokens and
credentials, `PHAZE_AGENT_ID`/`PHAZE_AGENT_LANE`, TLS/CA material, `SCAN_PATH`/scan roots, and so
on) — is **restart-only**: today's static, read-once-at-boot path, unchanged by this feature. An
attempt to set one of these through `runtime.toml` or the admin API is rejected outright, naming
the key.

`RELOADABLE_KEYS` in [`src/phaze/runtime_config.py`](../src/phaze/runtime_config.py) is the
code's authoritative set for the table above;
[`test_configuration_reloadable_keys_table_matches_the_code_exactly`](../tests/shared/core/test_docs_ia_current.py)
parses this table out of this file and fails the build the moment the two disagree in either
direction — a key added to the code without a doc row, or a doc row for a key the code no longer
reloads.

### `backends.toml` reloads too, with its own removal rule

The [Backend registry](#backend-registry-backendstoml) (`backends.toml`) is reloadable through
its **own** watched directory (the directory `PHAZE_BACKENDS_CONFIG_FILE` lives in — independent
of `runtime_config_dir`; the two default to two entirely separate directories) and the same
SIGHUP/admin-reload pipeline, but it is not one of the `runtime.toml` keys above: it is validated
and swapped as a whole registry, and a reload that would **remove** a backend still referenced by
an in-flight `cloud_job` row is **rejected outright** — the whole reload fails closed rather than
partially dropping that one backend. This is the atomic reload boundary (2026-09-27;
full citation in [ADR-0019 (runtime config hot-reload) §9](design/0019-runtime-config-hot-reload.md#9-backendstoml-reload-and-the-backend-removal-policy)):
*"Reject while in-flight"*. The backend becomes removable once no `cloud_job` row references it
any longer.

### Effective config visibility

- **Control plane** (api, control worker): the admin "Config" page renders the live
  snapshot's resolved value **and** source layer (`override`/`file`/`env`/`default`) per key,
  plus every restart-only key shown read-only as "requires restart" — `GET
  /admin/runtime-config/_table`.
- **Remote agents**: a control-plane process shares Postgres, so `api`/the control worker learn
  of a DB-override reload via Postgres `NOTIFY` (with a fallback poll for a missed notify). A
  remote agent does not read application configuration tables directly (its separate SAQ broker still uses Postgres), so it instead polls the
  agent-authenticated `GET /api/internal/agent/config` on the **same ~30s cadence as its own
  liveness heartbeat** (ADR-0019 (runtime config hot-reload) §14, an accepted latency — *"~30s is fine"*) and reloads its
  local store only when the returned digest changes. The resolved effective config (value, source
  layer, restart-required keys, last reload result) rides an optional `effective_config` field on
  the heartbeat request into `agents.last_status`, rendered in the per-agent activity panel on
  `/admin/agents`.

### One-shot Kubernetes policy

A Kueue pod fetches the authenticated typed policy envelope before starting its one file.
The shared poller in `runtime_config_agent.py` does not start heartbeat machinery or update
agent liveness. The analysis child then retains its captured stall, thread and inference-batch
policy; a later override affects subsequent work. Pod credentials, mounts and observer topology
remain deployment resources. See [Kubernetes burst jobs](k8s-burst.md#hot-reload-and-burst-jobs).

## Backend registry (`backends.toml`)

**As of 2026.7.1  the typed backend registry is the SOLE cloud config surface.** It replaces the flat `PHAZE_CLOUD_TARGET` selector and global bucket/credential, Kubernetes-resource and compute-scratch environment inputs, which were **removed with no back-compat shim**. Instead of one global cloud target, you declare a *registry* of backends (and their staging buckets) in a TOML file.

**Loading + zero-config default.** The registry is loaded from a TOML file pointed at by `PHAZE_BACKENDS_CONFIG_FILE` (default `/etc/phaze/backends.toml`). If the file is **absent**, the control plane synthesizes an **implicit single `kind=local` backend** — an all-local deploy needs **zero** config edits. The registry is sourced **only** from the TOML file (it is deliberately not an env var), and a present-but-empty `backends = []` fails fast at startup rather than silently booting with no backend.

![Backend registry (`backends.toml`)](diagrams/configuration-2.png)

[Open the interactive-size HTML](diagrams/configuration-2.html) · [Download SVG](diagrams/configuration-2.svg)

**`[[backends]]` — the analysis backends.** An array-of-tables; each entry is a discriminated union on `kind`:

| Field | Applies to | Description |
|-------|-----------|-------------|
| `id` | all | Unique backend identifier (used in logs + bucket refs). |
| `kind` | all | `local` \| `compute` \| `kueue`. Selects the variant + its required config. |
| `rank` | all | Cost-tier ordering; lower ranks are preferred by the scheduler. |
| `cap` | all | Concurrency cap for this backend (replaces the old flat in-flight window). |
| `agent_ref` | `compute` | **REQUIRED** — names the compute agent node the rsync push dispatches to; construction **fails fast** (id-tagged `ValueError`) if absent. Not a `kueue` field: a Kueue cluster dispatches by submitting Jobs, never by addressing an agent queue. (`kueue` accepted an optional `agent_ref` between the analysis sizing coherence check and the registry validation change purely to key the admin-page dedupe, which is now structural; a leftover key in an existing `backends.toml` is ignored, not an error.) |
| `scratch_dir` | `compute` | **REQUIRED** — remote scratch dir the rsync push lands in (was the flat compute-scratch mirror). Construction fails fast if absent (a missing value would build a literal `"None/<file_id>"` push path). |
| `push_host` | `compute` | **REQUIRED**  — the rsync/ssh push destination host. Construction fails fast if absent (a missing value would build a literal `"None:..."` remote spec); rejected if it contains whitespace or shell metacharacters. |
| `ssh_user` | `compute` | Optional ssh login user for the push. Omitted ⇒ the push falls back to the fileserver's configured user; rejected if it contains whitespace or shell metacharacters. |
| `[backends.kube]` | `kueue` | Nested Kueue cluster config: API URL, namespace, per-cluster kubeconfig `context`, local-queue, Job image/resources, workload apiVersion, CA/ConfigMap/Secret names, and inline `kubeconfig_file` / `sa_token_file` secret pointers. |
| `buckets` | `kueue` | List of `[[buckets]]` `id`s this Kueue backend stages through. |

> **Worked multi-compute scenario.** For a worked mixed arm64/x86 cost-tiered example — two `kind="compute"` backends (free arm64 preferred, paid x86 spill) plus the local catch, with the per-agent compose recipe and the rank-tiered drain — see [multi-compute.md](multi-compute.md). This section stays the canonical field reference.

`[backends.kube]` keys of note: `api_url`, `namespace`, `local_queue` (all **required** on a `kind="kueue"` backend), plus `context` — the **per-cluster kubeconfig context** name  that selects among N clusters; when omitted the client uses the kubeconfig's current-context. `context` is a plain kubeconfig context name, **not** a secret. Further optional keys: `env_configmap_name` (default `phaze-agent-env`) and `env_secret_name` (default `phaze-agent-token`) — the operator-created ConfigMap/Secret names the submitted Job's pod pulls its agent env and token from (referenced by name only, like `ca_secret_name`); and `active_deadline_seconds` (default **`None` — no deadline**; when set, bounded `gt=0`) — an **opt-in** Job-level wall-clock bound emitted as `spec.activeDeadlineSeconds`. Left unset, the key is absent from the manifest entirely and **nothing kills a running analyze**. It was a required 3h bound under the stalled analysis incident; that SIGTERM'd every 2–6 h concert-set analyze at exactly 3h, burned `cloud_submit_max_attempts` per file and stalled the burst lane (incident 2026-07-28). The wedged-pod protection it was reaching for now comes from **pod-state detection** in `reconcile_cloud_jobs`: a pod whose container is waiting in `ImagePullBackOff` / `ErrImagePull` / `InvalidImageName` / `CreateContainerConfigError`, a pod unschedulable past a 15 min scheduling probe, or an un-suspended Job with zero pods past a 15 min probe, is a no-callback terminal — and a **Running pod is never terminalized, at any age**. Setting this key re-arms the incident behaviour on that backend; do not set it as a matter of course. Existing configs carrying it still validate.

`[backends.kube].models_pvc_name` (optional) names an **operator-provisioned** `ReadOnlyMany` PersistentVolumeClaim pre-populated with the essentia weights. When set, `build_job_manifest` mounts that claim **read-only** at `/models` (which **must** equal the agent-env ConfigMap's `PHAZE_MODELS_DIR`) so the analyze pod reads its weights from provisioned storage — instead of a fat image or a runtime download. phaze **creates no PV/PVC** and references the claim **by name only** (same posture as the LocalQueue / Secret / ConfigMap it references by name); the PVC carries **only** model weights, never secrets or certs. Like `context`, `models_pvc_name` is a plain Kubernetes object name, **not** a secret. Unset ⇒ no models volume/mount is emitted (the Job manifest is byte-identical to the CA-only form). See [k8s-burst.md](k8s-burst.md) "Models provisioning".

**`[[buckets]]` — the S3 staging-bucket registry.** An array-of-tables of the S3-compatible staging buckets Kueue backends reference:

| Field | Description |
|-------|-------------|
| `id` | **REQUIRED** — unique **registry key** referenced by a backend's `buckets` list. This is *not* the S3 bucket name (see `bucket`). |
| `bucket` | **REQUIRED** — the actual **S3 bucket name** the staging objects are written to (distinct from `id`, which is only the registry key). |
| `scope` | **REQUIRED** — `shared` (any number of Kueue backends may reference it) or `cluster-specific` (**at most one** Kueue backend may reference it — a cardinality invariant enforced at startup). |
| `endpoint_url` | **REQUIRED** — S3-compatible endpoint URL (validated as a well-formed http(s) URL with a host at registry construction; a scheme-less or non-http value is rejected — SSRF guard). |
| `region`, `addressing_style` | Optional S3 connection tuning (`addressing_style` defaults to `path`). |
| `access_key_id_file`, `secret_access_key_file` | Inline `*_file` secret pointers (control-plane only; never sent to the agent or pod). |

Whole-registry invariants (enforced by the `_validate_registry` model validator at startup): non-empty registry; every Kueue backend's `buckets` ids resolve to a declared bucket and the resolved set is non-empty; a `cluster-specific` bucket is referenced by at most one Kueue backend. The resolved registry is logged **secret-free** at boot as an `{id, kind, rank, cap}` projection.

The global tuning knobs below (route threshold, retry budgets, S3 presign/lifecycle/part-size) are **not** per-backend and remain env vars on `ControlSettings`.

## Cloud-burst settings

> **Superseded in 2026.7.1:** the flat `cloud_target` / `cloud_max_in_flight` / compute-scratch and flat `s3_*` / `kube_*` knobs in the tables below were **removed with no shim** — backend selection, caps, cluster config, and bucket config now come from the **[Backend registry](#backend-registry-backendstoml)** above. The rows are retained only as a historical field reference; the **global** knobs still marked as kept (`cloud_route_threshold_sec`, `push_max_attempts`, `cloud_submit_max_attempts`, `cloud_spill_to_local_after_seconds`, `cloud_uploading_stale_after_sec` / `cloud_uploaded_stale_after_sec` / `cloud_submitted_stale_after_sec`, the `s3_presign_*` / `s3_lifecycle_ttl_days` / `s3_multipart_part_size_bytes` / `s3_client_timeout_sec` knobs, and the agent-side `cloud_scratch_dir` / push-SSH fields) remain supported environment inputs; the reload timing above identifies which controls apply without restart.

Cloud burst (v5.0) offloads **long** audio sets (duration ≥ the route threshold) to a free OCI A1 arm64 **compute agent** over Tailscale via an rsync push — instead of occupying a local file-server analysis lane for an extended period. The full feature walkthrough, runbook, and smoke test live in [cloud-burst.md](cloud-burst.md); this section is the canonical knob reference.

Descriptions are sourced from the `Field(...)` text in `config_base.py`, `config_control.py`, and `config_agent.py`, all exported through [`phaze.config`](../src/phaze/config.py). The `Class` column is the role the field lives on (`ControlSettings` = the application server that owns routing; `AgentSettings` = a file-server or compute agent). All knobs use the `PHAZE_*` (or bare-name) dual form described above unless noted.

| Knob | Env var (alias) | Class | Default | `_FILE`? | Description |
|------|-----------------|-------|---------|----------|-------------|
| `cloud_target` | ~~`PHAZE_CLOUD_TARGET`~~ (removed) | Control | *n/a* | no | **REMOVED in 2026.7.1  — no shim.** This flat selector no longer exists; backend selection now comes from the [Backend registry](#backend-registry-backendstoml). Nothing in `src/phaze/` reads it, and because `model_config` is `extra="ignore"` a stale `PHAZE_CLOUD_TARGET` env var left in a live `.env` is **silently dropped** (not honored) — it does **not** change routing. Delete it. See the 1:1 `cloud_target`→`backends` equivalence in *[Cloud target](#cloud-target-removed)* below. |
| `cloud_route_threshold_sec` | `PHAZE_CLOUD_ROUTE_THRESHOLD_SEC` (or `cloud_route_threshold_sec`) | Control | `5400` | no | Duration threshold (seconds) at/above which a file is routed to a cloud compute agent. Default 5400 (90 min); bounded `gt=0, lt=86400` (out-of-range fails fast at startup). |
| `cloud_max_in_flight` | ~~`PHAZE_CLOUD_MAX_IN_FLIGHT`~~ (removed) | Control | *n/a* | no | **REMOVED in 2026.7.1  — no shim.** This flat ≤N backpressure window no longer exists as a settings field; per-backend concurrency is now the `cap` field on each `[[backends]]` entry in [`backends.toml`](#backend-registry-backendstoml). A stale `PHAZE_CLOUD_MAX_IN_FLIGHT` env var is silently dropped (`extra="ignore"`), not honored. |
| `push_max_attempts` | `PHAZE_PUSH_MAX_ATTEMPTS` (or `push_max_attempts`) | Control | `3` | no | Max push re-drives of a sha256-mismatched file before it **spills back to `AWAITING_CLOUD`** (tiered cloud drain: at the cap the file no longer hard-fails — its cloud budget is marked spent so the next drain tick routes it to local). Bounded `gt=0, lt=20`. |
| `cloud_spill_to_local_after_seconds` | `PHAZE_CLOUD_SPILL_TO_LOCAL_AFTER_SECONDS` (or `cloud_spill_to_local_after_seconds`) | Control | `900` | no | **Live — the tiered-drain staleness gate.** Seconds a long file waits in `AWAITING_CLOUD` while higher-rank backends are online-but-**FULL** before slow local (rank 99) becomes an eligible spill target. Offline backends spill to local immediately (not staleness-gated). Bounded `gt=0, lt=86400`. |
| `cloud_uploading_stale_after_sec` | `PHAZE_CLOUD_UPLOADING_STALE_AFTER_SEC` (or `cloud_uploading_stale_after_sec`) | Control | `21600` | no | **Live — stranded-upload reaper.** Seconds a `cloud_job` may sit `UPLOADING` with no timestamp movement before the reconcile reaper spills it back to awaiting. Generous default (6h) because a multi-GB multipart upload is legitimately slow and bumps no timestamp while it transfers; MUST exceed the largest `s3_upload` SAQ net. Bounded `gt=0, lt=604800`. |
| `cloud_uploaded_stale_after_sec` | `PHAZE_CLOUD_UPLOADED_STALE_AFTER_SEC` (or `cloud_uploaded_stale_after_sec`) | Control | `900` | no | **Live — lost-submit reaper.** Seconds a `cloud_job` may sit `UPLOADED` with no submit enqueued before the reconcile reaper spills it back to awaiting. Much tighter than the `UPLOADING` bound: `report_uploaded` commits durable `UPLOADED` intent before enqueueing `submit_cloud_job`; an enqueue failure can leave this recoverable intermediate state. Bounded `gt=0, lt=604800`. |
| `cloud_submitted_stale_after_sec` | `PHAZE_CLOUD_SUBMITTED_STALE_AFTER_SEC` (or `cloud_submitted_stale_after_sec`) | Control | `21600` | no | **Live — lost-push reaper.** Seconds a compute `cloud_job` may sit `SUBMITTED` with no live `push_file` broker key before the reconcile reaper spills it back to awaiting. Default 6h, the same as the `UPLOADING` bound it mirrors; MUST exceed the largest `push_file` SAQ net. Bounded `gt=0, lt=604800`. |
| `compute_scratch_dir` | ~~`PHAZE_COMPUTE_SCRATCH_DIR`~~ (removed) | Control | *n/a* | no | **REMOVED in backend registry migration (superseded), accessor retired in multi-compute routing.** This flat control-side scratch-dir mirror no longer exists as a settings field; the control plane now reads each compute backend's `scratch_dir` from [`backends.toml`](#backend-registry-backendstoml) directly. **MUST match `cloud_scratch_dir`** on the compute agent (a drift surfaces as a sha256/transfer failure). |
| `cloud_scratch_dir` | `PHAZE_CLOUD_SCRATCH_DIR` (or `cloud_scratch_dir`) | Agent | `None` | no | Remote scratch directory on the compute agent where pushed files land and are later read by `process_file`. **MUST match the control-plane compute backend's `scratch_dir` in [`backends.toml`](#backend-registry-backendstoml)** (the flat control-side `compute_scratch_dir` field was **removed in backend registry migration**); it is also the cloud-agent Compose host-bind path. |
| `push_ssh_user` | `PHAZE_PUSH_SSH_USER` (or `push_ssh_user`) | Agent | `None` | no | SSH username for the rsync push target. |
| `push_timeout_sec` | `PHAZE_PUSH_TIMEOUT_SEC` (or `push_timeout_sec`) | Agent | `600` | no | rsync I/O-stall timeout (seconds) for a single `push_file` transfer; MUST stay below the SAQ `push_file` job timeout so the kill is deterministic. Bounded `gt=0, lt=86400`. |
| `push_connect_timeout_sec` | `PHAZE_PUSH_CONNECT_TIMEOUT_SEC` (or `push_connect_timeout_sec`) | Agent | `30` | no | SSH connect-handshake timeout (seconds) for the rsync push. Bounded `gt=0, lt=3600`. |
| `push_ssh_key` | `PHAZE_PUSH_SSH_KEY` (or `push_ssh_key`) | Agent | `None` | **YES** (whitespace **preserved**) | SSH identity private key for the rsync push, file-mounted via `PHAZE_PUSH_SSH_KEY_FILE`. Never logged. |
| `push_known_hosts` | `PHAZE_PUSH_KNOWN_HOSTS` (or `push_known_hosts`) | Agent | `None` | **YES** (whitespace **preserved**) | Pinned `known_hosts` for strict SSH host-key checking of the push target, file-mounted via `PHAZE_PUSH_KNOWN_HOSTS_FILE`. Must be re-provisioned with the compute agent's host key after it comes up. Never logged. |
| `agent_token` | `PHAZE_AGENT_TOKEN` (or `AGENT_TOKEN`) | Agent | required | **YES** | Bearer token the compute agent authenticates with (same field as any agent). File-mount via `PHAZE_AGENT_TOKEN_FILE`. |
| `worker_max_jobs` | `WORKER_MAX_JOBS` | all | `8` | no | **Agent concurrency** — concurrent SAQ jobs per worker. On the 12 GB Always-Free A1, set this to **`1`**: this is the conservative single-file deployment policy, not a current memory measurement. |
| *n/a (raw env var)* | `PHAZE_AGENT_QUEUE` | Agent | required | no | **Cloud queue name** the compute agent consumes (`phaze-agent-<agent_id>`). ⚠️ This is the single structural exception below — it is **not** a pydantic-settings field, so it has **no alias** and no `_FILE` support. |

### Kube submit/reconcile settings (v6.0)

Kubernetes burst (v6.0 Kubernetes Burst) adds Kueue-cluster analysis: the control plane submits **suspended Kueue Jobs** via the kube API and polls/reconciles their status. These knobs are the kube client surface the submit seam, submit task, and reconcile cron read.

> **Superseded in 2026.7.1.** In v6.0 these were flat `PHAZE_KUBE_*` env vars gated by `PHAZE_CLOUD_TARGET=k8s`; that selector and the flat `kube_*` knobs (plus the `_enforce_kube_config_when_k8s` validator) were **removed with no shim**. A Kueue backend now declares this config under its `[[backends]] kind="kueue"` → `[backends.kube]` submodel in [`backends.toml`](#backend-registry-backendstoml), and the discriminated-union submodel requires the API URL / namespace / local-queue **per backend** at startup (via `_validate_registry`). The rows below are retained as a **historical field reference**; kube credentials live on the **control plane only** (the agent and pod never receive them) as inline `*_file` secret pointers in `backends.toml`.

| Knob | Env var (alias) | Class | Default | `_FILE`? | Description |
|------|-----------------|-------|---------|----------|-------------|
| `cloud_submit_max_attempts` | `PHAZE_CLOUD_SUBMIT_MAX_ATTEMPTS` (or `cloud_submit_max_attempts`) | Control | `3` | no | Charged kube re-drive ceiling before the sidecar spills to awaiting and the next drain selects the local safety net. Cloud exhaustion does not itself hard-fail analysis. A **distinct** budget from `push_max_attempts` (the rsync leg). Bounded `gt=0, lt=20`. |
| `cloud_redrive_backoff_sec` | `PHAZE_CLOUD_REDRIVE_BACKOFF_SEC` (or `cloud_redrive_backoff_sec`) | Control | `120,600,1800` | no | Seconds to wait before each **charged** kube Job re-drive, comma-separated: entry *n* is the wait before the *n*-th re-drive of `attempts` or `node_loss_redrives`, and the last entry repeats. The default spaces the three re-drives of the default cap over 2 + 10 + 30 = 42 minutes, so a fault shorter than that cannot spend a file's whole budget, where the old every-tick re-drive spent it in about three minutes. The waiting row **keeps its burst-lane slot** and its staged object and is not charged again for the wait. An uncharged re-drive (exit `14`, control plane unreachable) never waits; the backend breaker bounds it. `0` re-drives on the tick that saw the failure. Each entry `0..86400`, at least one entry. |
| `cloud_node_loss_max_redrives` | `PHAZE_CLOUD_NODE_LOSS_MAX_REDRIVES` (or `cloud_node_loss_max_redrives`) | Control | `1` | no | Max re-drives of a kube Job whose **pod died with its node** before the file spills to the local safety net. A **third**, separate budget: it charges `cloud_job.node_loss_redrives`, never `attempts`, because a node reboot is not the file's fault — but it *is* bounded, and deliberately the tightest of the three, because a node-loss re-drive is the case most likely to recur (whatever killed the node is still there). Total pods one `cloud_job` row can produce is `1 + cloud_submit_max_attempts + cloud_node_loss_max_redrives`. Bounded `gt=0, lt=20`. |
| `cloud_budget_cooldown_days` | `PHAZE_CLOUD_BUDGET_COOLDOWN_DAYS` (or `cloud_budget_cooldown_days`) | Control | `14.0` | no | Days a file is barred from **cloud** backends after a cloud chain burns out its budget. The three per-chain budgets above all live on the `cloud_job` sidecar, which the awaiting-row reaper deletes at every analyze terminal — so a file that spilled to local and then failed there used to come back with `attempts = 0` and a whole fresh budget (`<set-01>`'s 8 pods are **two chains of four**, four days apart). This is the durable, cross-chain bound. A cooldown rather than a ban because it is **self-clearing**: a file grounded by one bad node flies again with no operator action. Default 14 — comfortably above the 4-day re-chain gap observed in the incident. `0` disables it. Bounded `ge=0, le=3650`. |
| `cloud_budget_max_chains` | `PHAZE_CLOUD_BUDGET_MAX_CHAINS` (or `cloud_budget_max_chains`) | Control | `3` | no | Lifetime ceiling on how many cloud chains **one file** may burn out before it stops being offered cloud at all. The intrinsic-cause backstop behind the cooldown: ~6 weeks of evidence at the default cooldown. Persistent but **not permanent** — raising this knob (or setting it to `0`) re-admits the file with no row edited and no migration, which is how the policy changes once the runaway-memory investigation explains the >8 GiB growth. Local is never excluded, so this can ground a file but never strand it. Bounded `ge=0, lt=100`. |
| `cloud_budget_max_node_loss` | `PHAZE_CLOUD_BUDGET_MAX_NODE_LOSS` (or `cloud_budget_max_node_loss`) | Control | `3` | no | Lifetime ceiling on **node-loss** re-drives charged to one file across all its cloud chains. Deliberately separate from `cloud_budget_max_chains` — the same discipline `cloud_node_loss_max_redrives` applies per chain — so "kept failing analysis" and "kept taking nodes down" stay legible as different situations, one level up. Looser than its per-chain sibling because ADR-0005 (analyze job memory limits)'s pod memory limit turns a runaway into a pod-scoped OOMKill rather than a node crash. `0` disables it. Bounded `ge=0, lt=100`. |
| `kube_api_url` | `[backends.kube]` `api_url` | Control | `None` | no | Kubernetes API server URL the control plane submits/watches Jobs against. **Required on a `kind="kueue"` backend** (its `[backends.kube]` submodel validates it at startup). |
| `kube_namespace` | `[backends.kube]` `namespace` | Control | `None` | no | Namespace the Kueue Jobs are submitted into. **Required on a `kind="kueue"` backend** (submodel-validated at startup). |
| `kube_local_queue` | `[backends.kube]` `local_queue` | Control | `None` | no | Kueue LocalQueue name stamped on submitted Jobs (`kueue.x-k8s.io/queue-name` label). **Required on a `kind="kueue"` backend** (submodel-validated at startup). |
| `kube_job_image` | `[backends.kube]` `job_image` | Control | `None` | no | Container image the submitted analysis Job runs. Optional. |
| `kube_job_cpu_request` | `[backends.kube]` `cpu_request` | Control | `None` | no | CPU resource request stamped on the submitted Job's pod spec (e.g. `2`). Optional. **Validated as a Kubernetes Quantity at config load**: a malformed value (`4GB` for `4Gi`, `4K` for `4k`, a stray trailing newline) now refuses to load and names the field, instead of being accepted by phaze and rejected only by a live apiserver one submit round-trip later. **Format only** — no value is judged or rewritten, so `cpu_request = "500"` (500 whole CPUs, if `500m` was meant) is well-formed and still passes; that one surfaces as a Kueue quota rejection. |
| `kube_job_memory_request` | `[backends.kube]` `memory_request` | Control | `None` | no | Memory resource request stamped on the submitted Job's pod spec (e.g. `4Gi`). Optional. **Validated as a Kubernetes Quantity at config load**: a malformed value (`4GB` for `4Gi`, `4K` for `4k`, a stray trailing newline) now refuses to load and names the field, instead of being accepted by phaze and rejected only by a live apiserver one submit round-trip later. **Format only** — no value is judged or rewritten, so `memory_request = "4G"` (4 × 10⁹ bytes decimal — about 7% under the `4Gi` almost certainly meant) is well-formed and still passes; that one surfaces as a pod scheduled slightly smaller than intended, never as an error. |
| `kube_workload_api_version` | `[backends.kube]` `workload_api_version` | Control | `kueue.x-k8s.io/v1beta1` | no | apiVersion of the Kueue Workload/Job resources the control plane submits and reconciles. |
| `kube_ca_secret_name` | `[backends.kube]` `ca_secret_name` | Control | `phaze-internal-ca` | no | Name of the **operator-created** `core/v1` Secret (key `phaze-ca.crt`) holding the internal CA cert. The suspended Job mounts it read-only at `/certs` and sets `PHAZE_AGENT_CA_FILE=/certs/phaze-ca.crt`, so the one-shot pod verifies the control-plane TLS chain. The CA is **not baked** into the Job image; rotation is a Secret update + re-submit, no rebuild. phaze references it by name only — see [k8s-burst.md §6](k8s-burst.md). |
| `models_pvc_name` | `[backends.kube]` `models_pvc_name` only (no env var) | Control | `None` | no | **Optional.** Name of an **operator-provisioned** `ReadOnlyMany` PersistentVolumeClaim pre-populated with the essentia weights. When set, the suspended Job mounts it **read-only** at `/models` (which **must** equal the agent-env ConfigMap's `PHAZE_MODELS_DIR`), so the analyze pod reads its weights from provisioned storage — never a fat image or a runtime download (the Job image stays weights-free). phaze **creates no PV/PVC** and references the claim **by name only**; the PVC carries **only** model weights, never secrets/certs. A plain Kubernetes object name, **not** a secret. Unset ⇒ no models volume/mount (byte-identical manifest). See [k8s-burst.md](k8s-burst.md) "Models provisioning". |
| `kube_kubeconfig` | `[backends.kube]` `kubeconfig` (inline `kubeconfig_file` pointer) | Control | `None` | no (TOML `*_file`) | Kubeconfig contents for the control plane's kube client (`SecretStr`), loaded via the inline `kubeconfig_file` secret pointer in `backends.toml` — no env var. Never logged. |
| `kube_sa_token` | `[backends.kube]` `sa_token` (inline `sa_token_file` pointer) | Control | `None` | no (TOML `*_file`) | ServiceAccount bearer token for the control plane's kube client (`SecretStr`), loaded via the inline `sa_token_file` secret pointer in `backends.toml` — no env var. Never logged. |

### S3 object-staging settings (v6.0)

S3 staging (v6.0) adds the **S3 object-staging leg** a Kueue backend needs: an ephemeral Kueue Job pod has no persistent local disk, so the control plane presigns a multipart **PUT** (the file-server agent uploads the long file's bytes over the presigned URL — it never sees bucket credentials) and a just-in-time **GET** (the pod downloads at startup), then deletes the staged object on every terminal outcome with a bucket-lifecycle TTL backstop. Works against **any** S3-compatible backend (MinIO / Backblaze / AWS / …) via an explicit `endpoint`. The control plane is the **only** holder of bucket credentials (the agent and pod never receive bucket credentials), so both credential fields honor the `_FILE` convention.

> **Superseded in 2026.7.1.** In v6.0 the endpoint, bucket identity and credentials were flat environment inputs gated by `PHAZE_CLOUD_TARGET=k8s` (with the `_enforce_s3_config_when_k8s` validator). That selector, the global resource/credential fields, and the single-shared-bucket assumption were **removed with no shim**. Staging buckets now live in the **[`[[buckets]]` registry](#backend-registry-backendstoml)**  — one or more S3-compatible buckets a Kueue backend references by `id`, each with its own inline `*_file` credential pointers. The rows below are retained as a **historical field reference** for the per-bucket fields.

All bounded knobs (`gt`/`ge`/`lt`) reject an out-of-range operator value at startup so a misconfig never reaches the presign/upload code path .

| Knob | Env var (alias) | Class | Default | `_FILE`? | Description |
|------|-----------------|-------|---------|----------|-------------|
| `endpoint` | `[[buckets]]` `endpoint_url` | Control | `None` | no | S3-compatible endpoint URL (e.g. `https://s3.us-west-1.amazonaws.com` or a MinIO/Backblaze URL). Must be a well-formed **http(s)** URL with a host — a scheme-less or non-http value is rejected at registry validation (the outbound endpoint boundary). **Required on each `[[buckets]]` entry** — the current TOML key is `endpoint_url`. |
| `id` (bucket name) | `[[buckets]]` `id` + `bucket` | Control | `None` | no | The old flat `s3_bucket` splits into two required `[[buckets]]` keys: `id` (the **registry key** a Kueue backend's `buckets` list references) and `bucket` (the **actual S3 bucket name** staging objects are written to). Both required on each `[[buckets]]` entry. |
| `s3_region` | `[[buckets]]` `region` | Control | `None` | no | S3 region (e.g. `us-west-1`). Optional for many S3-compatible backends. |
| `s3_addressing_style` | `[[buckets]]` `addressing_style` | Control | `path` | no | S3 addressing style. `path` (default) maximizes S3-compatible-backend support; `virtual` for AWS virtual-hosted-style. |
| `s3_access_key_id` | `[[buckets]]` `access_key_id` (inline `access_key_id_file` pointer) | Control | `None` | no (TOML `*_file`) | Per-bucket S3 access key id (`SecretStr`, control-plane only), loaded via the inline `access_key_id_file` secret pointer in `backends.toml` — no env var. Never logged. |
| `s3_secret_access_key` | `[[buckets]]` `secret_access_key` (inline `secret_access_key_file` pointer) | Control | `None` | no (TOML `*_file`) | Per-bucket S3 secret access key (`SecretStr`, control-plane only), loaded via the inline `secret_access_key_file` secret pointer in `backends.toml` — no env var. Never logged. |
| `s3_presign_put_ttl_sec` | `PHAZE_S3_PRESIGN_PUT_TTL_SEC` (or `s3_presign_put_ttl_sec`) | Control | `3600` | no | TTL (seconds) for the presigned multipart PUT/part URLs minted for the upload leg. Bounded `gt=0, lt=86400`. |
| `s3_presign_get_ttl_sec` | `PHAZE_S3_PRESIGN_GET_TTL_SEC` (or `s3_presign_get_ttl_sec`) | Control | `900` | no | TTL (seconds) for the just-in-time presigned GET URL minted at pod startup. Default 900 (short — minted post-admission so it never expires during a Kueue wait). Bounded `gt=0, lt=86400`. |
| `s3_lifecycle_ttl_days` | `PHAZE_S3_LIFECYCLE_TTL_DAYS` (or `s3_lifecycle_ttl_days`) | Control | `2` | no | Bucket lifecycle TTL (days) — the backstop that deletes any staged object the inline callback delete missed. Bounded `gt=0, lt=30`. |
| `s3_multipart_part_size_bytes` | `PHAZE_S3_MULTIPART_PART_SIZE_BYTES` (or `s3_multipart_part_size_bytes`) | Control | `67108864` | no | Multipart upload part size (bytes) the agent streams over presigned part URLs. Default 67108864 (64 MiB); bounded to the S3 `[5 MiB, 5 GiB)` part-size range (`ge=5242880, lt=5368709120`). |
| `s3_client_timeout_sec` | `PHAZE_S3_CLIENT_TIMEOUT_SEC` (or `s3_client_timeout_sec`) | Control | `30` | no | **Live for newly constructed clients.** Connect and read timeouts (seconds) for control-side S3 SDK calls (complete/abort/delete multipart), not a task wall-clock cap. The pre-existing `AioConfig(max_attempts=1)` permits an initial request plus one SDK retry; this is separate from the agent's captured multipart HTTP timeouts. Bounded `gt=0, lt=600`. |

### Fail-fast startup validators vs. the non-fatal runtime LocalQueue probe

Two **distinct** guard layers protect the Kueue path, and it is worth keeping them apart:

- **Startup fail-fast (config completeness).** The `_validate_registry` model validator rejects an incomplete `backends.toml` at construction — the controller worker + api refuse to start. For each `kind="kueue"` backend the discriminated-union submodel requires its `[backends.kube]` API URL / namespace / local-queue and a non-empty resolved `[[buckets]]` set (the S3→Kueue byte path); a `kind="compute"` backend requires its `scratch_dir`. (In v6.0 these were three flat per-`cloud_target` validators — `_enforce_s3_config_when_k8s`, `_enforce_kube_config_when_k8s`, `_enforce_compute_scratch_dir_when_a1` — all removed in backend registry migration when the flat selector went away.)
- **Runtime non-fatal LocalQueue admission probe (warn + surface).** A correctly-*configured* local-queue can still point at a LocalQueue/ClusterQueue that the cluster admin has mis-set so Kueue never **admits** the Job. That is a *cluster-side* condition phaze cannot detect at startup, so it is handled at runtime, **non-fatally**: the every-minute `reconcile_cloud_jobs` cron maps an `Inadmissible` Workload condition to a warning log and an **Inadmissible** operator-alert card on the pipeline dashboard (it clears when admission recovers). It never crashes the controller — the value was *present* (so startup passed); only the cluster's admission of it is wrong.

In short: **incomplete backend config → startup crash**; **present-but-unadmittable LocalQueue → live dashboard warning**. Cluster-side setup of the Kueue ResourceFlavor / ClusterQueue / LocalQueue, the namespaced RBAC Role, and the `_FILE`-mounted Secret lives in [k8s-burst.md](k8s-burst.md).

### ⚠️ `PHAZE_AGENT_QUEUE` is the one knob NOT configurable via pydantic-settings

Every cloud-burst parameter above is a [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/) field **except `PHAZE_AGENT_QUEUE`**. The agent worker (`phaze.tasks.agent_worker`) must hand SAQ a `Queue` object at **module import time**, which is **before** `get_settings()` constructs the settings instance. So the queue name is read as a **raw `os.environ` lookup at SAQ import time**, not through a settings field — it therefore cannot honor `_FILE` resolution or a settings alias, and it remains a **required operator env var**. This is intentional and structural (moving it into the settings class would fight the import-time ordering), not an omission. By convention it MUST equal `phaze-agent-<PHAZE_AGENT_ID>`; the worker asserts this against the agent_id resolved from its token at startup and exits non-zero on mismatch. Use the exact value `phaze agents add` prints (see [deployment.md](deployment.md) Step 3).

### Cloud target (removed)

> **Removed in 2026.7.1  — no back-compat shim.** The flat `PHAZE_CLOUD_TARGET` selector was **removed outright**. Nothing in `src/phaze/` reads it; because `model_config` is `extra="ignore"`, a stale `PHAZE_CLOUD_TARGET=…` left in a live `.env` is **silently dropped** (not honored) — it does **not** pin routing. Delete it. Backend selection, caps, and per-cluster/bucket config now come from the declarative **[Backend registry](#backend-registry-backendstoml)** (`backends.toml`).

**Why it changed.** One global `local|a1|k8s` selector could name only a **single** target. The registry lets you declare *N* backends at once (local + one-or-more Kueue clusters + one-or-more compute agents), each with a cost `rank` and concurrency `cap`, and the tiered scheduler drains long files across them by rank (top-ranked/cheapest first, spilling to the next when a lane is at `cap`). See [cloud-burst.md](cloud-burst.md) / [k8s-burst.md](k8s-burst.md).

**1:1 `cloud_target`→`backends` equivalence.** For anyone reading an old config, each former `cloud_target` value maps to a trivial one-entry registry:

| Old `cloud_target` | Equivalent `backends.toml` |
|--------------------|-----------------------------|
| `local` (default)  | **No file needed** — an absent `backends.toml` synthesizes an implicit single `kind="local"` backend (all-local). |
| `a1`               | One `[[backends]]` with `kind="compute"` (its `scratch_dir` replaces the old flat compute-scratch knob). |
| `k8s`              | One `[[backends]]` with `kind="kueue"` (its `[backends.kube]` submodel carries the former flat `kube_*` knobs) **plus** the `[[buckets]]` entry it stages through (the former flat `s3_*` knobs). |

There is **no migration runbook and no removal date** — the flat knobs are already gone; this table exists only to read an old config at a glance.

**Reverting all routing to local (incident response).** This no longer means editing a selector and restarting. The Config pane carries the **force-local** control; the header displays its read-only warning. The control writes a durable `route_control` row and gates both the drain and the duration router **live** — reversible, no redeploy. Files already held `AWAITING_CLOUD` when force-local engages **stay held** (the drain no-ops); new long files route local. See [runbook.md → Force-local incident revert](runbook.md#force-local-incident-revert).

## Logging / observability (all roles)

Phaze routes every process's logs — native app logs plus foreign stdlib / uvicorn / SAQ
logs — through a single [structlog](https://www.structlog.org/) pipeline configured once per
OS process. Both knobs live on `BaseSettings`, so they apply identically to the api, the SAQ
workers (control + agent), the watcher, and the CLI/scripts.

| Variable          | Required | Default                          | Description                                                                                          |
|-------------------|----------|----------------------------------|------------------------------------------------------------------------------------------------------|
| `PHAZE_LOG_LEVEL` | No       | `INFO`                           | Root log level: `DEBUG` \| `INFO` \| `WARNING` \| `ERROR` \| `CRITICAL`. Set `DEBUG` for verbose per-file / intermediate detail. |
| `PHAZE_LOG_JSON`  | No       | auto (JSON when stdout is not a TTY) | `true` = one JSON object per line (production / Docker); `false` = human-friendly console; unset = auto. |

INFO proves work is happening — model downloads, scans (`scan started` / `scan progress` /
`scan completed`), metadata extraction, executions, Discogs/tracklist matching,
and per-agent task enqueues all emit at INFO. `DEBUG` adds per-file (`file discovered`,
`model ok`) and intermediate detail; the 30-second agent heartbeat background task stays at
DEBUG so it never floods INFO. To watch a running scan in detail: `PHAZE_LOG_LEVEL=DEBUG`.

## Internal agent API settings (all roles)

| Variable               | Required | Default          | Description                                                   |
|------------------------|----------|------------------|---------------------------------------------------------------|
| `AGENT_TOKEN_PREFIX`   | No       | `phaze_agent_`   | Required prefix for agent bearer tokens.                      |
| `AGENT_FILE_CHUNK_MAX` | No       | `1000`           | Max file records per chunk in the internal agent API. `scan_directory`'s effective chunk size (`PHAZE_SCAN_CHUNK_SIZE`, below) is clamped to this value, so raising `PHAZE_SCAN_CHUNK_SIZE` past it has no effect unless this is raised too. |

## Bring-up settings (all roles)

| Variable                  | Required | Default | Description                                                                                   |
|---------------------------|----------|---------|-----------------------------------------------------------------------------------------------|
| `PHAZE_AUTO_MIGRATE`      | No       | `true`  | Run `alembic upgrade head` in the api lifespan startup. Set `false` in production to gate migrations behind a maintenance window. |
| `PHAZE_DEV_SEED_AGENT`    | No       | `false` | On a fresh `agents` table, seed a single dev-agent row so the watcher can authenticate on first start. Keep `false` in production. |
| `PHAZE_DEV_AGENT_TOKEN`   | No       | (random)| Optional fixed bearer for the dev-seeded agent. If unset, the api generates a random one and logs it at INFO. Format: `phaze_agent_<32 urlsafe-base64 bytes>`. |

## HTTPS / internal CA settings

The application server generates a self-signed CA + leaf certificate pair into the certs directory on first startup (idempotent). The pre-uvicorn entrypoint ([`src/phaze/entrypoint.py`](../src/phaze/entrypoint.py)) reads three env vars directly (it must not load `phaze.config`):

| Variable             | Required | Default                       | Description                                                                 |
|----------------------|----------|-------------------------------|-----------------------------------------------------------------------------|
| `PHAZE_CERTS_DIR`    | No       | `/certs`                      | Directory the cert bootstrap writes to and uvicorn loads TLS material from (bind-mount target). |
| `PHAZE_API_HOST`     | No       | `localhost`                   | CN baked into the auto-generated leaf certificate.                          |
| `PHAZE_API_TLS_SANS` | No       | `localhost,127.0.0.1,api`     | Comma-separated SAN list for the leaf cert, **and the names the API answers to**: a request whose `Host` is not one of these, `PHAZE_API_HOST`, `localhost`, `127.0.0.1`, `[::1]` or `api` gets `400`. Production should add the app server's LAN hostname / IP. Empty or only commas means the default. |

`PHAZE_API_HOST` and `PHAZE_API_TLS_SANS` are read directly by the certificate entrypoint, which passes both, defaults filled in, to uvicorn; `phaze.web.request_security` reads them there as the Host allow-list. The Host check is on whenever `PHAZE_API_TLS_SANS` is present in the api's environment, which the entrypoint and `docker-compose.dev.yml` guarantee. `API_PORT` and `API_BIND_IP` control the Compose host port and interface; the API process binds to port 8000 inside its container.

## Control role settings (`PHAZE_ROLE=control`)

These fields exist only on `ControlSettings` (the application server).

### Deployment mode

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `PHAZE_CONTROL_ENV` (or `control_env`) | No | `dev` | Control-plane deployment mode: `dev` or `production`. `production` refuses passwordless Redis URLs on the api/controller (the production Redis credential guard; mirrors the agent-side `PHAZE_AGENT_ENV` guard). `dev` permits passwordless Redis so a fresh clone works without extra ceremony. |

### LLM / litellm settings

| Variable                  | Required | Default                      | Description                                       |
|---------------------------|----------|------------------------------|---------------------------------------------------|
| `LLM_MODEL`               | No       | `claude-sonnet-5`            | LLM model used for filename/path proposals.       |
| `ANTHROPIC_API_KEY`       | No*      | (none)                       | Anthropic API key (`SecretStr`). Required only if using an Anthropic model. |
| `OPENAI_API_KEY`          | No*      | (none)                       | OpenAI API key (`SecretStr`). Required only if using an OpenAI model. |
| `LLM_MAX_RPM`             | No       | `30`                         | Max LLM requests per minute.                      |
| `LLM_BATCH_SIZE`          | No       | `10`                         | Files per LLM batch call.                         |
| `LLM_MAX_COMPANION_CHARS` | No       | `3000`                       | Max characters of companion-file content sent per file. |

\* Neither key is required by the config schema, but at least one matching the selected `LLM_MODEL` provider is needed to generate proposals at runtime.

#### What is sent to the LLM provider

Proposal generation sends data about your files to the provider that the `LLM_MODEL` setting selects
(the default model, `claude-sonnet-5`, is an Anthropic model, so by default that is Anthropic; an
OpenAI model sends to OpenAI). The provider and model are whatever the setting names, so read this
as "the configured provider". The call is made by the controller worker through LiteLLM. The
fields below come from `services/proposal_context.py` and `tasks/proposal.py`; they were checked by
rendering one prompt from a synthetic file.

Each request is one user message: the fixed prompt text (`src/phaze/prompts/naming.md`) followed by
the JSON list of files in the batch. Per file:

| Field | What it is | When it is present |
| --- | --- | --- |
| `index` | Position in the batch | Always |
| `original_filename` | The file name, with mojibake repaired | Always |
| `original_path` | The **full path** on the file server, unmodified | Always |
| `file_type` | The file type | Always |
| `analysis` | `bpm`, `musical_key`, `mood`, `style`, `features` | Only from a completed analysis; `null` otherwise (see below) |
| `tags` | `artist`, `title`, `album`, `year`, `genre`, and `raw_tags` | Only when tags were read; `null` if the tag read failed or was skipped |
| `tags.raw_tags` | **Every embedded text tag** the file carries, including comment and lyrics fields | Same as `tags`. Phaze applies no size or count limit to it |
| `companions` | `filename` and text `content` of linked companion files (for example `.nfo` or `.txt`) | Only when the file has linked companions, the owning agent answers within 30 seconds (otherwise none are sent), and no reviewed source is selected for the file. ASCII-art lines are removed and each file's text is cut to `LLM_MAX_COMPANION_CHARS` (default 3000) characters, then marked `[...truncated]` |
| `reviewed_source_tags` | `artist`, `album`, `title`, `genre`, `year` from the tracklist or release-metadata source **you selected** | Only when you selected a source and it is current. A selected source that is stale or unavailable keeps the file out of the batch |
| `reviewed_source_evidence` | Bookkeeping for that source: kind, observation and selection ids, revision, parser version, availability, the media and source SHA-256 hashes, and the agent ids | Same as `reviewed_source_tags` |
| `reviewed_discogs_evidence`, and Discogs `artist`, `title`, `year` merged into `reviewed_source_tags` | The Discogs match **you accepted** for that file | Only when you accepted a Discogs link |
| `date_convention` | A resolved scene date (`date`, `raw`, `origin`, `source`) and, when it came from a learned release-group convention, the counts behind it | Only when an `NN-NN-YYYY` token resolved and `PHAZE_CONVENTION_DATE_FALLBACK_ENABLED` is on (the default) |

`raw_tags` is a best-effort dump of the file's tags. It leaves out every embedded picture, whatever
the container: ID3 `APIC` (and the ID3v2.2 `PIC`) frames, M4A `covr`, the Vorbis-comment keys
`metadata_block_picture`, `coverart` and `coverartmime` that Ogg, Opus and FLAC files use, WMA
`WM/Picture` and APEv2 `Cover Art (...)` items. Keys are matched by name and without regard to letter
case, never by looking at the value, so a long comment or lyrics tag is never mistaken for a picture.
Rows stored before pictures were left out are filtered the same way when the prompt is built (and
when the file record page shows the tags), so no stored image is sent. Everything else is converted
to text and sent as is, with no size limit.

Not sent: the audio itself, the file's own SHA-256 hash and database id, and your review notes.
The reviewed-source evidence above does include hashes and agent ids, as listed.

**When it is sent.** Only after you start it: the **Generate** button on the Propose changes
workspace (after its confirmation dialog) or a call to `POST /api/v1/proposals/generate`. Files
go in batches of `LLM_BATCH_SIZE` (default 10), paced by `LLM_MAX_RPM` (default 30 requests a
minute). Both entry points enqueue only files whose metadata and analysis stages are satisfied.
Nothing in the controller's schedule starts proposal generation on its own.

**A batch you started can be sent more than once.** A job that raises (a provider error or an
unparseable completion) is retried by the queue. New jobs get `WORKER_MAX_RETRIES` attempts, default
4, so a batch that keeps failing can be sent up to four times, and each attempt sends the prompt
again. The queue's recovery (`recover_orphaned_work`, run at controller startup when the queue
looks lost, and by the **Recover** action) can also re-enqueue a batch you started that never
reported back; the stored batch is replayed and the prompt is rebuilt from the data as it is at
that moment. Neither path adds files that were not in the batch. LiteLLM or the provider's client library
may add transport retries of its own; phaze does not configure or count them.

**`analysis` is null when.** A button press or direct API call only enqueues files whose analysis
completed or was skipped by an operator force-skip, so a normal press sends real `analysis` values.
The `null` case is a force-skipped analysis, or a replay or retry where the file's analysis row is no
longer complete when the job runs (for example after a re-analysis started). Tags follow the same
rule: `null` for a force-skipped or failed tag read.

**Local models are not supported.** Phaze has no setting for a provider address and does not
support pointing it at a local model. The underlying LiteLLM library does read `OPENAI_API_BASE`
from the process environment, so a value of that name in the controller's environment changes where
the data goes. It was tested only against a throwaway local stub server on the loopback interface
(a request reached it and its reply was parsed), never against a real local model, and it is not a
supported configuration. Treat any such change as sending the fields above to that address.

### Rename-proposal date-order fallback

A corpus-learned release-group date-order fallback used by the rename-proposal path when the
LLM itself doesn't return a usable date.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `PHAZE_CONVENTION_DATE_FALLBACK_ENABLED` (or `convention_date_fallback_enabled`) | No | `true` | Enable the corpus-learned release-group date-order fallback in the rename-proposal path. |
| `PHAZE_CONVENTION_DATE_MIN_SUPPORTING` (or `convention_date_min_supporting`) | No | `50` | Minimum `supporting_count` before a learned release-group date-order convention is trusted enough to be applied as a fallback. Bounded `ge=1`. |
| `PHAZE_CONVENTION_DATE_MIN_PURITY` (or `convention_date_min_purity`) | No | `1.0` | Minimum `filename_convention.confidence` (supporting share of the learned convention) required before the fallback applies. Bounded `[0.0, 1.0]`. |

### Discogs settings

| Variable                    | Required | Default                       | Description                          |
|-----------------------------|----------|-------------------------------|--------------------------------------|
| `DISCOGSOGRAPHY_URL`        | No       | `http://discogsography:8000`  | Discogsography service endpoint.     |
| `DISCOGS_MATCH_CONCURRENCY` | No       | `5`                           | Concurrent Discogs match tasks.      |

## Remote tracklist providers

Registered providers declare a `RemoteProviderSpec` (provider ID and credential names).
`src/phaze/config_remote_providers.py` reads `PHAZE_PROVIDER_<ID>_*` startup defaults,
where `<ID>` is the upper-cased provider ID. Providers remain listed even when disabled.
The registry does not freeze a disabled-provider snapshot: effective enablement, pacing and
request budget are resolved through the live provider-policy service before outbound requests.
A provider with no configuration defaults to disabled; enabling one never enables another.
See [Global tracklist providers](global-tracklist-providers.md) for queueing, blocked work,
continuation and stop controls. Merely listing providers or rendering Settings performs no
provider traffic.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `PHAZE_PROVIDER_<ID>_ENABLED` | No | `false` | Turns this one provider on. Boolean (`true`/`false`/`1`/`0`); anything else fails at startup. |
| `PHAZE_PROVIDER_<ID>_<CREDENTIAL>` | No | unset | A credential the provider declared by name. Held as a pydantic `SecretStr`: masked in `str`/`repr`, never logged. |
| `PHAZE_PROVIDER_<ID>_<CREDENTIAL>_FILE` | No | unset | The `<VAR>_FILE` form of the same credential (file contents, whitespace-stripped). A direct variable wins over it. |
| `PHAZE_PROVIDER_<ID>_MIN_INTERVAL_SECONDS` | No | unset | Override of the minimum delay between requests. Must be `> 0`. Unset means the transport's own conservative default, never unlimited. |
| `PHAZE_PROVIDER_<ID>_MAX_REQUESTS_PER_RUN` | No | unset | Override of the per-run request budget. Integer `> 0`. Unset means the transport's default. |

The environment values above are **startup defaults**. Credentials remain deployment secrets
and require restart. Enablement, minimum interval and request budget also have a separate
live-policy path: Settings persists typed JSON under `provider_<id>_policy` in the shared
`runtime_config_override` table. This is separate from the 42 scalar `RELOADABLE_KEYS` and
`runtime.toml`; it uses the provider-policy API rather than admitting arbitrary environment
names into the scalar admin endpoint. Policy edits preserve charged usage, reservations,
Retry-After and persistent stops; only an explicit reviewed stop-clear action clears a stop.
Credential names may not be `enabled`, `min_interval_seconds`, `max_requests_per_run`, or end
in `_file`.
`test_documented_defaults_match_the_code` in
[`tests/shared/core/test_docs_ia_current.py`](../tests/shared/core/test_docs_ia_current.py)
pins the defaults in this table to the loader.

### TrackId.net (`<ID>` = `TRACKID`)

`src/phaze/tracklist_providers/trackid.py` declares one credential, `CLIENT_CREDENTIALS`
(`PHAZE_PROVIDER_TRACKID_CLIENT_CREDENTIALS`, or `PHAZE_PROVIDER_TRACKID_CLIENT_CREDENTIALS_FILE`). Its value
is TrackId's own Authorization format, `<client id>:<client secret>`, for example
`tkid_EXAMPLE:example-not-a-real-secret` (a placeholder; never paste a real value into a tracked file). The
transport adds the `Bearer ` prefix and sends it as the `Authorization` header. A value that is not exactly
one id and one secret separated by a colon is rejected at startup by naming the setting, never the value. If
the provider is enabled without the credential, its configured enabled state is preserved but it is unavailable with `credential_missing`; no unauthenticated request is sent.

The profile's own pacing is conservative and is a **floor**: a 6 s gap between requests, 16 requests per
run, 60 per rolling hour, and a 262144-byte response bound. `MIN_INTERVAL_SECONDS` can only raise the gap
and `MAX_REQUESTS_PER_RUN` can only lower the budget; a value on the wrong side of the profile is ignored.
Discovery reads at most 3 list pages of 20, so one lookup costs at most 3 requests plus one per loaded
stream.

## Agent role settings (`PHAZE_ROLE=agent`)

These fields exist only on `AgentSettings()` (the file server). When `PHAZE_ROLE=agent`, a model validator fails fast at startup if any **required** field is missing.

### Required agent fields

| Variable                                      | Required | Default | Description                                                                 |
|-----------------------------------------------|----------|---------|-----------------------------------------------------------------------------|
| `PHAZE_AGENT_API_URL` (or `AGENT_API_URL`)    | **Yes**  | (empty) | Base URL of the application server (e.g., `http://api:8000` in Compose). In `production` mode this must be `https://`. |
| `PHAZE_AGENT_TOKEN` (or `AGENT_TOKEN`)        | **Yes**  | (empty) | Bearer token (`SecretStr`) issued at agent registration. Must match the stored hash in the `agents` table. Format: `phaze_agent_<32 urlsafe-base64 bytes>`. |
| `PHAZE_AGENT_SCAN_ROOTS` (or `SCAN_ROOTS`)    | **Yes, fileserver**  | (empty) | Comma-separated list of absolute paths the agent may read/write, used for path-traversal containment (e.g., `/data/music,/data/concerts`). |
| `PHAZE_AGENT_QUEUE` (no alias)                | **Yes**  | (empty) | SAQ queue the agent worker consumes. ⚠️ Not a pydantic-settings field — a raw `os.environ` read at SAQ import time, so no bare-name alias and no `_FILE` support (see the cloud-burst section's structural-exception note). By convention it MUST equal `phaze-agent-<PHAZE_AGENT_ID>`. There is **no queue column** on the `agents` table: both the control plane and the agent worker derive the queue name from the agent_id. At startup `phaze.tasks.agent_worker` resolves the agent_id from the token via `/whoami` and asserts `PHAZE_AGENT_QUEUE == f"phaze-agent-{agent_id}"`, exiting non-zero on mismatch. Use the exact value printed by `phaze agents add` (see [deployment.md](deployment.md) Step 3). |

### Optional agent fields

| Variable                                          | Required | Default              | Description                                                                 |
|---------------------------------------------------|----------|----------------------|-----------------------------------------------------------------------------|
| `PHAZE_AGENT_KIND` (or `kind`)                    | No       | `fileserver`         | Agent capability marker: `fileserver` (owns media + scan roots) or `compute` (cloud agent — owns no media/scan roots, which relaxes the empty-`scan_roots` required-field gate). The config constraint is the middle layer of the 3-layer kind defense (CLI `choices=` + DB CHECK bracket it). |
| `PHAZE_AGENT_ENV` (or `AGENT_ENV`)                | No       | `dev`                | Deployment mode: `dev` or `production`. `production` enforces `https://` agent URL and a passworded Redis URL. |
| `PHAZE_AGENT_CA_FILE` (or `AGENT_CA_FILE`)        | No       | `/certs/phaze-ca.crt`| Path to the operator-distributed CA cert the agent's HTTP client uses to verify the app-server TLS endpoint. |
| `PHAZE_WATCHER_SETTLE_SECONDS` (or `WATCHER_SETTLE_SECONDS`) | No | `10` | Seconds a file's mtime must be stable before the watcher posts it.          |
| `PHAZE_WATCHER_MAX_PENDING_SECONDS` (or `WATCHER_MAX_PENDING_SECONDS`) | No | `3600` | Pending-age cap captured for each new path. One grace extension precedes eviction on the second unsettled crossing.|
| `PHAZE_WATCHER_SWEEP_INTERVAL_SECONDS` (or `WATCHER_SWEEP_INTERVAL_SECONDS`) | No | `2` | How often the watcher's sweep task checks for settled files.               |
| `PHAZE_WATCHER_POLLING_MODE` (or `WATCHER_POLLING_MODE`) | No | `false` | Use watchdog's `PollingObserver` instead of native inotify. Required for macOS Docker bind mounts where inotify events do not propagate. |
| `PHAZE_SCAN_CHUNK_SIZE` (or `SCAN_CHUNK_SIZE`)    | No       | `500`                | Number of file-upsert rows per chunk in `scan_directory`. Clamped to `AGENT_FILE_CHUNK_MAX` (above) -- values above the cap are silently capped, never rejected. |

### Agent analysis tuning (windowed analysis)

The agent worker uses these settings for windowed time-series audio analysis.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `PHAZE_ANALYSIS_STALL_TIMEOUT_SEC` (or `analysis_stall_timeout_sec`) | No | `1800` | Seconds of **no reported analysis progress** before the analysis child is killed as stalled. This bounds SILENCE, never runtime: a file that keeps completing windows runs to completion however long it takes, which is the point — analysis is exhaustive, so a concert set legitimately runs for hours. The child heartbeats window completions, chunk decodes and model sweeps; the parent driver (`services/analysis_exec.py`) kills only on total silence past this bound. The SAQ `process_file` job's own `heartbeat` is DERIVED from this (2x, `config.BaseSettings.analysis_job_heartbeat_sec`) rather than equal to it — the outer net watches a narrower signal, so it needs slack or it sweeps jobs the inner watchdog is correctly holding healthy — and the job carries `timeout=0`, i.e. no wall clock at all. Bounded `gt=0, lt=86400`. Raising this raises the outer net with it, by construction. |
| `PHAZE_ANALYSIS_PROGRESS_INTERVAL_SEC` (or `analysis_progress_interval_sec`) | No | `5.0` | Minimum seconds between mid-flight analyze-progress POSTs; the final count is always flushed regardless, and `0` disables throttling. Bounded `ge=0.0`. |
| `PHAZE_ANALYSIS_TF_BATCH_SIZE` | No | `32` | `TensorflowPredict*` `batchSize` for tunable model graphs (11 in the current default strategy; 33 in the full ensemble). **Not** a Settings model field: the exported process environment establishes the host ceiling, and the live `analysis_tf_batch_size` policy may lower it for new children. Raising beyond that ceiling requires a deployment change and restart. The child classifier still reads its stamped environment; a value only in `.env` without being exported does not establish the host ceiling. Essentia's own default is `64`; `32` is the measured knee — `-33.7%` peak analysis RSS for `+0.36%` wall end to end, with lower values flat on memory and batch 1 costing `+55.7%` wall. A malformed or non-positive value logs a warning and falls back to `32`. `discogs-effnet-bs64-1` ignores this entirely and always uses `64`: its graph Placeholder is `[64, 128, 96]`. |
| `PHAZE_ANALYSIS_EMBEDDINGS` | No | `on` | Whether analysis computes the per-window Discogs-EffNet embeddings. On, the genre sweep runs the fused EffNet classifier, which reads the same genre logits and the 1280-d embedding from one TensorFlow session, and the completion PUT carries `embeddings`. `off` (also `0`, `false`, `no`) runs the plain genre classifier, with no embeddings computed or sent; a re-analysis then clears the file's stored embeddings, which belonged to the windows it replaces. Use it to take the fused path out of service without an image rollback. **Not** a Settings model field: the analysis child reads its own environment, inherited from the agent worker or, on the burst lane, from the pod (put it in the agent-env ConfigMap). Takes effect for analyses started after a restart. Any other value logs a line and leaves embeddings on. |

> **Removed:** `PHAZE_ANALYSIS_FINE_WINDOW_SEC`, `PHAZE_ANALYSIS_COARSE_WINDOW_SEC`, and
> `PHAZE_ANALYSIS_FINE_MIN_SEC` were settings fields with no runtime reader. Analysis uses its own
> fixed window defaults. Setting these environment variables had no effect.
>
> **Removed:** `PHAZE_ANALYSIS_INNER_TIMEOUT_SEC` (the 6600 s wall-clock SIGKILL of
> the analysis child) and `PHAZE_ANALYSIS_FINE_CAP` / `PHAZE_ANALYSIS_COARSE_CAP` (the 60/30 window
> caps). Every file now receives every natural window of both tiers; per-file memory is bounded by
> chunking rather than by discarding audio, and liveness is progress-based rather than wall-clock.
> See [ADR-0007](design/0007-windowed-analysis.md) §7–§8. Setting any of the three has no effect.

### Thread sizing — derived from the host, not configured

**You do not need to set any of these.** `services/analysis_sizing.py` derives them at import
time, before TensorFlow builds its thread pools, from the **schedulable physical core count**.
They are listed because they are readable, overridable, and load-bearing for memory.

TensorFlow sizes its intra-op pool from the machine's core count and gives each worker thread
its own allocation arena, so an *uncapped* analyze process peaks higher on a bigger box —
per-process peak becomes a function of the host rather than of the workload. Capping intra-op
is the mechanism that decouples the two; without it no published memory figure is portable
across hardware. The derivation is one relationship, applied in one function
(`analysis_sizing.py::derive_sizing`):

```
intra_op_threads = min(4, physical_cores)   # 4 is the measured knee, and it is a CAP
inter_op_threads = 1
omp_threads      = intra_op_threads
concurrency      = physical_cores // intra_op_threads

                       intra_op_threads x concurrency  ~=  physical_cores
```

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `TF_NUM_INTRAOP_THREADS` | No | `min(4, physical_cores)` | TensorFlow intra-op pool size. Derived and stamped onto the process environment immediately before `import essentia` (TF reads it when it builds the pool; a value set later is read by nothing). **An operator-set value always wins** — the derivation only fills a variable that is absent or blank, and each of the three is considered independently. |
| `TF_NUM_INTEROP_THREADS` | No | `1` | TensorFlow inter-op pool size. Pinned rather than derived: essentia drives one `TensorflowPredict*` graph at a time through a synchronous binding, so a wider inter-op pool has no second independent op to run and is pure arena cost. |
| `OMP_NUM_THREADS` | No | `min(4, physical_cores)` | OpenMP pool for essentia's own non-TF DSP. Tracks the intra-op value, never the host's core count. |
| `PHAZE_ANALYSIS_PHYSICAL_CORES` | No | *(detected)* | Overrides the **input** to the derivation, so both knobs move together and stay in the relationship above — as opposed to overriding one output and silently breaking the pairing. Use it when the detection cannot see the truth (a CPU limit expressed outside cgroup v2, a hypervisor misreporting topology) or to rehearse another host's sizing. A malformed or non-positive value logs a warning and falls back to detection. |

**Detection order** (each source intersected with `sched_getaffinity`, then clamped by the
cgroup v2 `cpu.max` quota): `PHAZE_ANALYSIS_PHYSICAL_CORES` → sysfs
`topology/thread_siblings_list` → `/proc/cpuinfo` `(physical id, core id)` pairs → Darwin
`sysctl hw.physicalcpu_max` → the schedulable **logical** count as a last resort. The
detection is of cores *this process may run on*, not of the machine, so a `taskset`ed or
CPU-limited container derives from its own slice.

**Physical, not `nproc`.** the concurrent extractor measurement measured essentia's linear-scaling claim as validated
to the physical core count (3.61× on 4 workers, 90.3% efficiency) and contradicted past it
(4 → 8 workers gained +3.9% for double the per-file latency). SMT is not free capacity for
this workload.

The same derivation supplies the `cap` of the implicit all-local backend (`config_backends.py`
zero-config registry), so the two knobs cannot drift apart on a host with no
`backends.toml`. An explicit `backends.toml` `cap` overrides it, as before.

## Docker Compose-only variables

These are consumed by the Compose stack (`docker-compose.yml`, `docker-compose.agent.yml`), not by `phaze.config` — with one exception noted below.

| Variable           | Required | Default       | Description                                                                 |
|--------------------|----------|---------------|-----------------------------------------------------------------------------|
| `API_PORT` | No | `8000` | Host port mapped to the API container's fixed port 8000; not a Settings field. |
| `API_BIND_IP` | No | `127.0.0.1` | Host interface the API port is published on (`docker-compose.yml`'s `api.ports`). At the default only the app server reaches the API; production sets the app-server's LAN IP (the same value as `REDIS_BIND_IP`) so agents and other machines' browsers can. **Never `0.0.0.0`**, never a public IP. The name and default are the implementer's decision, not the operator's; see `docs/deployment.md`, "Read first: the API listens on 127.0.0.1". |
| `POSTGRES_USER`    | No       | `phaze`       | PostgreSQL superuser for the `postgres` service.                            |
| `POSTGRES_PASSWORD`| **Yes**  | (none)        | PostgreSQL password for the `postgres` service. Compose fails at parse time if unset (`${POSTGRES_PASSWORD:?POSTGRES_PASSWORD required}` in the service environment) — there is **no** default. |
| `POSTGRES_DB`      | No       | `phaze`       | PostgreSQL database name created on first boot.                            |
| `POSTGRES_BIND_IP` | No       | `127.0.0.1`   | Host interface to bind Postgres `:5432` on (`docker-compose.yml`'s `postgres.ports`). Production overrides to the app-server's LAN IP so off-host agents can connect. **Never set this to `0.0.0.0`** — that exposes the database on every interface. Mirrors `REDIS_BIND_IP`. |
| `REDIS_PASSWORD`   | **Yes**  | (none)        | Password for `valkey-server --requirepass`. Compose fails at parse time if unset (`${REDIS_PASSWORD:?...}`). `.env.example` ships a `changeme` placeholder for dev. **Also read by `phaze.config`** (see the Core settings table above, Redis password encoding) — the api + worker services now pass it through unchanged instead of pre-assembling it into `REDIS_URL`. |
| `REDIS_BIND_IP`    | No       | `127.0.0.1`   | Host interface to bind Redis `:6379` on. Production overrides to a LAN IP so off-host agents can connect. |
| `CA_PATH`          | No       | `./certs`     | Host path bind-mounted read-only to `/certs` in agent containers (operator-distributed CA cert). |
| `PHAZE_IMAGE_TAG`  | Yes      | none          | GHCR release tag pulled by both agent compose files (e.g., `2027.1.0`, the first release whose agents can run Execute; it must be published before it can be pulled); compose refuses to start without it. |

## Config file format

Startup Settings load environment variables and `.env` via pydantic-settings (`env_file=".env"`). Live policy uses `runtime.toml` and validated database overrides; resource registries use `backends.toml`. These have separate validation and activation boundaries, described above. Unknown env vars are ignored (`extra="ignore"`).

A minimal `.env` for a single-host dev bring-up:

```bash
# Database + queue broker + Redis cache (synthetic development credentials)
POSTGRES_PASSWORD=phaze
DATABASE_URL=postgresql+asyncpg://phaze:phaze@postgres:5432/phaze
PHAZE_QUEUE_URL=postgresql://phaze:phaze@postgres:5432/phaze   # libpq form, NOT +asyncpg
REDIS_URL=redis://redis:6379/0
REDIS_PASSWORD=changeme

# App
SCAN_PATH=/data/music
MODELS_PATH=./models

# Dev agent bring-up (so the watcher can authenticate on a fresh DB)
PHAZE_DEV_SEED_AGENT=true
PHAZE_AGENT_API_URL=http://api:8000
PHAZE_AGENT_TOKEN='phaze_agent_<token-from-docker-compose-logs-api>'
PHAZE_AGENT_SCAN_ROOTS=/data/music
```

## Required vs optional settings

Almost every field has a safe default so a fresh clone runs with `docker compose up`. The settings that cause a **fail-fast at startup** if missing or misconfigured:

- **Agent role (`PHAZE_ROLE=agent`)** — `PHAZE_AGENT_API_URL` and `PHAZE_AGENT_TOKEN` are required; file-server agents also require `PHAZE_AGENT_SCAN_ROOTS`. `kind=compute` deliberately permits empty scan roots. The `_enforce_required_agent_fields` model validator raises `ValueError` at construction if any is empty.
- **Redis password (Compose)** — `REDIS_PASSWORD` must be set or `docker compose` aborts at parse time (`${REDIS_PASSWORD:?REDIS_PASSWORD required}`).
- **Postgres password (Compose)** — `POSTGRES_PASSWORD` must be set or `docker compose` aborts at parse time (`${POSTGRES_PASSWORD:?POSTGRES_PASSWORD required}` in `docker-compose.yml`'s `postgres` service).
- **Scan path (agent Compose)** — `SCAN_PATH` must be set or `docker compose -f docker-compose.agent.yml` aborts at parse time. It is enforced on **all five** agent services with `${SCAN_PATH:?SCAN_PATH required}`, mounted `rw` on the meta and drain workers and `ro` everywhere else.

These three are *parse-time* failures — Compose refuses to render the file at all, before any container starts — as distinct from the agent-role fields above, which fail at application startup inside a container that did launch.

## Defaults

Defaults are defined in `src/phaze/config_base.py`, `src/phaze/config_control.py`, and `src/phaze/config_agent.py`. Highlights:

- `database_url` → `postgresql+asyncpg://phaze:phaze@postgres:5432/phaze`
- `queue_url` → `postgresql://phaze:phaze@postgres:5432/phaze` (libpq form for the SAQ Postgres broker)
- `redis_url` → `redis://redis:6379/0`
- `scan_path` → `/data/music`, `models_path` → `/models`
- `worker_max_jobs` → `8`, `worker_job_timeout` → `600`, `worker_max_retries` → `4`
- `llm_model` → `claude-sonnet-5`, `llm_max_rpm` → `30`, `llm_batch_size` → `10`
- `agent_env` → `dev`, `agent_ca_file` → `/certs/phaze-ca.crt`
- `watcher_settle_seconds` → `10`, `watcher_sweep_interval_seconds` → `2`, `scan_chunk_size` → `500`

## Per-environment overrides

There are no `.env.development` / `.env.production` files; environment selection is explicit:

- **Host vs container connection strings** — `.env.example` defaults to the Docker service names `postgres` / `redis`. When running a service directly on the host with `uv run`, switch `DATABASE_URL`, `PHAZE_QUEUE_URL`, and `REDIS_URL` to `localhost` (or an SSH tunnel to the home server).
- **Agent dev vs production** — set `PHAZE_AGENT_ENV=production` on agents. This activates two guards:
  - `_enforce_https_in_production` — `agent_api_url` must start with `https://`, otherwise the bearer token travels in cleartext.
  - `_enforce_redis_password_in_production` — `redis_url` must contain a password, paired with the server-side `--requirepass` + LAN-bound port hardening. `dev` (default) permits passwordless Redis so a fresh clone works without extra ceremony.
- **Control plane dev vs production** — set `PHAZE_CONTROL_ENV=production` on the api/controller. This activates the control-plane twin of the Redis guard: `control_env=production` refuses a passwordless `redis_url` at startup. Setting only `PHAZE_AGENT_ENV=production` does **not** guard the control plane — the two knobs are independent and must both be set in production.
- **Redis exposure** — keep `REDIS_BIND_IP=127.0.0.1` in dev; set it to the app server's LAN IP in production so agents on other hosts can reach Redis.
- **TLS SANs** — extend `PHAZE_API_TLS_SANS` with the app server's production LAN hostname / IP so agents can verify the TLS handshake and browsers on other machines are not refused with `400`.
- **API exposure** — keep `API_BIND_IP=127.0.0.1` in dev; set it to the app server's LAN IP in production so agents and other machines can reach the API.
- **Migrations** — set `PHAZE_AUTO_MIGRATE=false` in production to run Alembic migrations manually during a maintenance window.
- **Agent images** — `docker-compose.agent.yml` pulls `ghcr.io/simplicityguy/phaze:${PHAZE_IMAGE_TAG:?…}`; `PHAZE_IMAGE_TAG` (e.g., `2026.12.3`) is required, with no `latest` fallback.
