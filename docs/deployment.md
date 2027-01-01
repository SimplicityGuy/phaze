# Phaze Deployment Guide

Production Phaze runs as **two compose files on two (or more) hosts**:

- **Application server** (`docker-compose.yml`): API/UI, controller worker, Postgres, Redis. No music/model/output file mounts. HTTPS via an internal CA. Redis `requirepass` + LAN binding.
- **File servers** (`docker-compose.agent.yml`, one per host): three per-lane agent workers (`worker-analyze`, `worker-meta`, `worker-io`) and a watcher. Holds music/video files locally; reaches the app-server over HTTPS for application state, Postgres for the SAQ broker, and Redis for cache/counters.

This guide walks through bringing up a fresh two-host deployment from a clean checkout, then covers the build pipeline, rollback, and monitoring.

Optionally, the control plane can offload analysis to **cloud backends** declared in a `backends.toml` — a cloud-compute agent and/or one-or-more Kueue clusters. Cloud offload is entirely additive: with no `backends.toml` mounted, the deployment is the local-only two-host topology below.

![Phaze Deployment Guide](diagrams/deployment-1.png)

[Open the interactive-size HTML](diagrams/deployment-1.html) · [Download SVG](diagrams/deployment-1.svg)

## Deployment Targets

The repo ships three deployment compose files plus a dev overlay:

| File | Host | Services | Notes |
|------|------|----------|-------|
| `docker-compose.yml` | Application server | `api`, `worker` (control role), `postgres`, `redis` | Built locally from `Dockerfile`. No file mounts on `api`/`worker` except `./certs/` on `api`. |
| `docker-compose.agent.yml` | File server (one per host) | `worker-analyze`, `worker-meta`, `worker-io` (three per-lane agent-role workers, plus an off-by-default `worker-drain` profile service), `watcher` | All services pull from GHCR via `PHAZE_IMAGE_TAG` (`ghcr.io/simplicityguy/phaze`). See [agent-queue-lanes.md](agent-queue-lanes.md) for the lane split. |
| `docker-compose.cloud-agent.yml` | OCI A1 (cloud) | `worker` (agent role, `kind=compute`) | arm64 image, no media, host-bound scratch directory. Cloud-burst compute agent over Tailscale. See [cloud-burst.md](cloud-burst.md). |
| `docker-compose.dev.yml` | Application server (dev only) | overlays `api` + `worker` | **Explicit opt-in only** — included via `just up-dev` (`-f docker-compose.yml -f docker-compose.dev.yml`), NEVER auto-merged (explicit dev compose overlays: it was formerly `docker-compose.override.yml`, which `docker compose` auto-merged and silently hijacked the production `just up`). Mounts `./src` for live reload, runs `uvicorn --reload`, sets `PHAZE_DEBUG=true`, and deliberately skips the cert-bootstrap entrypoint. `just up` (base compose only) is unaffected. |

### Deployment version inventory

The **Deployments** section of **Agents & Clusters** shows each reported Phaze container by Docker host. It shows the process role and lane, package version read from that running container, configured image reference, and Docker's immutable `.Image` SHA-256 image ID. The latter identifies the image the container actually runs even if a mutable tag has since moved. A missing value appears as **Unknown**; reports older than two minutes appear as **Stale**. An empty inventory does not mean Phaze is undeployed: the host collector below must report containers separately. Compose names both the control worker and the cloud agent `worker`, so the reporter reads only `PHAZE_ROLE` and `PHAZE_AGENT_LANE` from Docker's environment metadata to distinguish them; it never transmits any other environment value. Compute backends without a reported Phaze container do not appear in this section.

Run the collector on **each Docker host**, from that host's Phaze Compose directory, once per minute (for example with a host systemd timer). It reads Docker through the host CLI and sends only allowlisted Phaze service names, container IDs, image identity, and package version to the private-LAN control API. Do not mount the Docker socket into an application container. On the API host use its local URL; on an agent host use the same reachable control-plane URL and CA certificate configured for agent access:

```bash
uv run python scripts/report-deployments.py --api-url https://<control-host>:8000 --ca-file certs/phaze-ca.crt --token-file <token-file>
```

The endpoint requires a dedicated bearer, `PHAZE_DEPLOYMENT_REPORT_TOKEN` (or `PHAZE_DEPLOYMENT_REPORT_TOKEN_FILE`), set on the control-plane `api`. It is compared in constant time, and a missing or wrong token gets HTTP 401 and writes nothing. **If the server token is unset, every report is refused** (fail closed) and the API logs `deployment_report_refused`. The collector sends the same value as `Authorization: Bearer`, read from `--token-file` or the `PHAZE_DEPLOYMENT_REPORT_TOKEN` environment variable (never a command-line value, which would show in the process list). This token is separate from agent tokens.

The collector uses Docker Compose's `com.docker.compose.project.working_dir` label to select only containers belonging to the directory where it runs. The stock collector accepts only `api`, `worker`, `worker-analyze`, `worker-meta`, `worker-io`, `worker-drain` and `watcher` service labels. For customized Compose names, the deployment must provide an explicit allowlist and role/lane mapping adaptation before scheduling the collector; there is no service-mapping CLI flag. Installing the script alone does not install a timer, and repository support does not mean host automation has been deployed. Verify both scheduling and label compatibility on each host as separate operator prerequisites. A stopped container disappears after the next successful host report. If reporting stops, its last observation remains visible as stale. Inventory reporting is independent of agent heartbeats, so mixed application versions continue to exchange the existing liveness protocol during a rolling deploy.

### Application-server services (`docker-compose.yml`)

| Service | Image / build | Command | Ports | Role |
|---------|---------------|---------|-------|------|
| `api` | build `Dockerfile` | `uv run python -m phaze.entrypoint` | `${API_BIND_IP:-127.0.0.1}:${API_PORT:-8000}:8000` | FastAPI + admin UI behind TLS. Loopback-only by default; set `API_BIND_IP` to the app-server's private LAN IP so agents and other machines' browsers reach it (mirrors `REDIS_BIND_IP`). Answers only to the names in `PHAZE_API_TLS_SANS` (see [The API answers only to its own names](#the-api-answers-only-to-its-own-names)). Mounts `${CA_PATH:-./certs}:/certs:rw` for the cert bootstrap. |
| `worker` | build `Dockerfile` | `uv run saq phaze.tasks.controller.settings` | — | Control-role SAQ worker (`PHAZE_ROLE=control`). Fileless; no volume mounts. |
| `postgres` | `postgres:19-alpine` | — | `${POSTGRES_BIND_IP:-127.0.0.1}:5432:5432` | Primary database. Loopback-only by default; set `POSTGRES_BIND_IP` to the app-server's private LAN IP in production so agents reach the SAQ broker (mirrors `REDIS_BIND_IP`). `POSTGRES_PASSWORD` is `${POSTGRES_PASSWORD:?}` — compose parse fails if unset. `shm_size: "256m"`  — Docker's 64 MB `/dev/shm` default starves Postgres's parallel dynamic-shared-memory allocations, which surfaces as failed parallel queries and index builds rather than as an obvious out-of-memory; `justfile:21` mirrors the same value for the test container. Data on the `pgdata` named volume mounted at `/var/lib/postgresql`. |
| `redis` | `valkey/valkey:9-alpine` | `valkey-server --requirepass ${REDIS_PASSWORD:?...}` | `${REDIS_BIND_IP:-127.0.0.1}:6379:6379` | Cache / rate-limit / counters (no longer the SAQ broker — Postgres is, via `PHAZE_QUEUE_URL`). `--requirepass` fails fast at compose-parse time if `REDIS_PASSWORD` is unset. |

`api` and `worker` are built from the same `Dockerfile` and differ only by their `command`: `api` runs the cert-bootstrap entrypoint then uvicorn; `worker` runs the controller SAQ worker with `PHAZE_ROLE=control`.

#### Bumping the Postgres tag

The main Postgres image pins must move together:

| # | Site | Form |
|---|------|------|
| 1 | `justfile` (`postgres_image`) | `postgres_image := "postgres:19-alpine"` (test container) |
| 2 | `docker-compose.yml` (`postgres.image`) | `image: postgres:19-alpine` (production) |
| 3 | `.github/workflows/tests.yml` (`services.postgres.image`) | `image: postgres:19-alpine` (test and browser CI services) |

`tests/agents/deployment/test_postgres_image_pin.py` fails the build if they disagree, so a
partial bump is caught in CI rather than in production. This is the archive rollout outcome: the tag
was previously hardcoded in **10** places — four of them `echo` strings, so a partial bump would
happily *print* the old tag while *running* the new one. That was consolidated to these three
sites plus the guard test, not to a single source of truth, because Compose and GitHub Actions
cannot read a `justfile` variable. The standalone integration harness fallback and the real-server
fixtures for SCRAM, seat registration and test-database garbage collection must match too; the
same guard checks these defaults.

**Existing PostgreSQL 18 clusters need an explicit major upgrade.** Changing this image tag does
not migrate data. The parent volume mount remains `/var/lib/postgresql`; the default data directory
changes from `18/docker` to `19/docker`. The official image detects older cluster directories and
refuses to initialize over them. Do not delete the volume, change `PGDATA` to hide the old cluster,
or run `docker compose down -v` to bypass that refusal.

Keep an existing installation on its PostgreSQL 18 image until a planned migration. Stop all
writers, including API/controller workers and file-server agents using the SAQ broker, and take a
verified backup of databases and roles (`just backup-db`, [below](#backups)). Rehearse a logical
dump/restore using PostgreSQL 19 dump
tools into a **separate PostgreSQL 19 volume**, or `pg_upgrade --check` with both major versions
installed, before the cutover. Preserve
the original volume; verify application migrations, row counts, roles and queue health on 19 before
allowing writes. See the [PostgreSQL upgrade guide](https://www.postgresql.org/docs/19/upgrading.html).

Before writes resume, an untouched 18 volume and matching image provide a rollback point. Once 19
accepts writes, reverting to that volume loses the new writes; rollback then needs an explicit data
reconciliation/restore plan. `pg_upgrade --link` also invalidates the old cluster when the new server
starts, so it needs a separate backup rather than relying on the linked old volume. A binary
downgrade cannot reuse the 19 cluster. This repository update does not perform the migration.

#### Backups

Back up the database before every Execute: `just backup-db` writes a verified, private,
never-overwritten dump of the database and its cluster roles to `backups/`, and `just restore-db`
puts one back. Once a file is applied, its original path exists only in Postgres. The procedure, what
a restore does with the queued jobs, and what to check after one are in
[runbook.md → Back up before every apply](runbook.md#back-up-before-every-apply) and
[runbook.md → Restore a backup](runbook.md#restore-a-backup).

#### The `redis` service runs Valkey

The `redis` service runs `valkey/valkey:9-alpine`  — the same image as the
local test harness (`test_valkey_image` in the `justfile`), both CI service containers, and the
real-server test fixtures; `tests/agents/deployment/test_redis_image_pin.py` fails the build if any
of them drift. The service keeps its name, port and `REDIS_PASSWORD`, and the app keeps redis-py, so
nothing that connects to it changes.

**Cutting an existing deployment over from `redis:8-alpine`.** The service holds only TTL'd cache,
counter and progress state, so there is no data to migrate — **except** in-flight execution-batch
state (`exec:*`, `execdispatch:active`). Replacing the container mid-batch drops the dispatch
sentinel and the batch's progress hash, so cut over only with **no execution batch running**:

```bash
# Before: `None` means no dispatch holds the sentinel. (A `redis-cli -a "$REDIS_PASSWORD"` typed in your
# own shell runs with an empty password, because .env is not loaded there, and only prints NOAUTH.)
# Runs inside the api container, which has the Valkey password; your own shell does not need it.
docker compose exec api uv run python -c 'import redis; from phaze.config import get_settings; print(redis.Redis.from_url(get_settings().redis_url).get("execdispatch:active"))'
docker compose pull redis && docker compose up -d redis
# After: the healthcheck only proves the server is up -- valkey-cli, like redis-cli, exits 0 on a
# NOAUTH reply -- so check authentication from the app's side too.
docker compose ps redis
docker compose logs --since 5m api worker | grep -c NOAUTH   # expect 0
```

### File-server services (`docker-compose.agent.yml`)

| Service | Image / build | Command | Role |
|---------|---------------|---------|------|
| `worker-analyze` | `ghcr.io/simplicityguy/phaze:${PHAZE_IMAGE_TAG:?…}` | `uv run saq phaze.tasks.agent_worker.settings` | Agent-role SAQ worker (`PHAZE_ROLE=agent`) consuming the `analyze` lane (`process_file`; host-derived concurrency, replacing the retired fixed default 4). Heartbeats with `lane=analyze` (`PHAZE_AGENT_HEARTBEAT=true` — as do all three lane workers, per-lane agent heartbeats). |
| `worker-meta` | `ghcr.io/simplicityguy/phaze:${PHAZE_IMAGE_TAG:?…}` | `uv run saq phaze.tasks.agent_worker.settings` | Agent-role SAQ worker consuming the `meta` lane (`extract_file_metadata`/`scan_directory`/`execute_approved_batch`; default concurrency 2). Heartbeats with `lane=meta`. |
| `worker-io` | `ghcr.io/simplicityguy/phaze:${PHAZE_IMAGE_TAG:?…}` | `uv run saq phaze.tasks.agent_worker.settings` | Agent-role SAQ worker consuming the `io` lane (`s3_upload`/`push_file`; default concurrency 4). Heartbeats with `lane=io`. |
| `worker-drain` (profile `drain`, off by default) | `ghcr.io/simplicityguy/phaze:${PHAZE_IMAGE_TAG:?…}` | `uv run saq phaze.tasks.agent_worker.settings` | Transitional all-mode consumer of the legacy un-suffixed `phaze-agent-<agent_id>` queue during the lane-split migration. Start with `docker compose -f docker-compose.agent.yml --profile drain up -d worker-drain`. The only worker with `PHAZE_AGENT_HEARTBEAT=false`: it is unlaned, so an untagged beat would wipe the per-lane breakdown the three lane workers maintain. |
| `watcher` | `ghcr.io/simplicityguy/phaze:${PHAZE_IMAGE_TAG:?…}` | `uv run python -m phaze.agent_watcher` | Always-on directory watcher (`PHAZE_ROLE=agent`). |

Every service uses the fail-fast `${SCAN_PATH:?SCAN_PATH required}` source. `worker-meta` mounts it `rw`
because its lane owns archive mutations; the off-by-default all-mode `worker-drain` also mounts it
`rw` because it registers those same functions. `worker-analyze`, `worker-io`, and `watcher` mount it
`ro`. There is **no `postgres` or `redis` service here** — agents reach the app-server's Redis
(cache/counters) and, as of the Postgres queue-backend migration, the app-server's **Postgres broker**
directly over the LAN via `PHAZE_QUEUE_URL` (Postgres:5432). Application/file metadata is still
reached only via the HTTP API — and there is **no `DATABASE_URL`** on any agent service;
the agent's only Postgres connection is the SAQ broker pool. See
[agent-queue-lanes.md](agent-queue-lanes.md) for the full lane topology, concurrency knobs, and the
legacy-queue drain runbook.

## Cloud backends (`backends.toml`)

Cloud offload is **optional and additive**. The control plane discovers its execution backends from a
`backends.toml` file mounted into the `api` + `worker` (control) services and loaded via
`PHAZE_BACKENDS_CONFIG_FILE` (default `/etc/phaze/backends.toml`). **If no file is mounted, the app
resolves an implicit local-only registry and cloud offload is off** — there is no env master toggle
to set. (As of backend registry migration, the old `PHAZE_CLOUD_TARGET=local|a1|k8s` selector and the flat
`kube_*` / `s3_*` / `compute_*` fields are **removed with no back-compat**; the app-server compose
comments document the mount that replaces them.)

`backends.toml` is a typed list of `[[backends]]` entries, each with a `kind`, a cost-tier `rank`
(lower runs sooner), and a concurrency `cap`:

| `kind` | Purpose | Requires |
|--------|---------|----------|
| `local` | On-prem file-server queues (the default). | nothing beyond `rank`/`cap` |
| `compute` | Cloud-compute agent (rsync/push) — e.g. an OCI Ampere A1 (arm64) over Tailscale for **long** sets that would occupy a file-server analysis lane for an extended period. | `agent_ref` + `scratch_dir` |
| `kueue` | A Kubernetes **Kueue** cluster that runs one-shot Jobs. **N clusters can be declared simultaneously**, each with its own LocalQueue and S3 staging bucket. | a nested `[backends.kube]` table (api_url / namespace / local_queue + `_file`-mounted kubeconfig/SA-token) |

Per-backend S3 staging is declared in `[[buckets]]` entries bound to backends by id. Each bucket
carries a `scope` — `shared` (referenceable by any number of kueue backends) or `cluster-specific`
(the sharing-cardinality invariant fails fast if a `cluster-specific` bucket is referenced by
more than one kueue backend). Bucket `endpoint_url` values carry a per-bucket http(s) SSRF guard.

Cloud on/off is therefore **derived** from the registry (`cloud_enabled` is true iff at least one
non-`local` backend resolves), never set by an env flag.

### Deep-dive runbooks

The current configuration surface for **every** cloud path is this one `backends.toml`. The two
sibling runbooks below are the operational deep-dives (provisioning, transport, credentials, deploy
ordering); both are being updated to the registry model, so treat `backends.toml` as authoritative
where they differ:

- **[cloud-burst.md](cloud-burst.md)** — the `kind=compute` agent: the `docker-compose.cloud-agent.yml`
  walkthrough, the OCI A1 provisioning runbook (OpenTofu spec, Tailscale grants ACL, least-privilege
  `phaze_broker` Postgres role), and the smoke test. On the file-server/agent host, bring the compute
  agent up/down with **`just up-cloud-agent`** / **`just down-cloud-agent`** (standalone
  `docker-compose.cloud-agent.yml`).
- **[k8s-burst.md](k8s-burst.md)** — the `kind=kueue` clusters: the cluster-admin Kueue objects
  (ResourceFlavor / ClusterQueue / LocalQueue), the namespaced RBAC Role phaze's ServiceAccount needs
  to submit/watch Jobs, the `_FILE`-mounted kubeconfig/SA-token + S3-credential Secret, the S3 staging
  bucket + lifecycle rule, and the transport (Tailscale **or** WireGuard) to the kube API and S3
  endpoint.

### Disabling cloud offload

Because on/off is derived from the registry, disabling cloud offload means **removing the non-`local`
entries from `backends.toml`** (or unmounting the file entirely, which resolves the implicit
local-only registry).

**Since runtime configuration hot reload (2026-09), `backends.toml` is hot-reloadable** — see
[Runtime config hot-reload](#runtime-config-hot-reload) below. A restart is no longer
required: an edit that lands via the watched directory, or a `docker compose kill -s HUP worker
api`, re-validates and swaps the registry live. A **restart still works** too
(`docker compose up -d --force-recreate worker api`) and is the only option pre-runtime configuration hot reload
images. Either way, the change is subject to the same removal-safety rule as any other hot
reload: a `backends.toml` edit that would remove a backend still referenced by an in-flight
`cloud_job` row is **rejected outright** — the reload fails closed with the blocked backend(s)
named, and the previous registry stays in force until no `cloud_job` row references that backend
any more.

Once the registry swaps (live or via restart), **every** file routes to the local file-server
queues exactly as it did before any cloud backend existed; in-flight work drains rather than aborting
(files already dispatched finish on their current backend). You do **not** need to tear down the kube
API, LocalQueues, S3 buckets, mounted Secrets, or the OCI A1 host to disable — they can all be left in
place, inert. Re-enabling later is just re-adding the `[[backends]]`/`[[buckets]]` entries plus a
reload (or a restart), with no re-provisioning.

## Runtime config hot-reload

Since runtime configuration hot reload (2026-09) a subset of settings — worker/lane concurrency, the analysis
process-pool size, analysis thread counts for new children, the analysis stall timeout, the
cloud route threshold, log level, and `backends.toml` — can be changed on a **running**
deployment without a restart and without dropping in-flight jobs. Design rationale and the full
reloadable-key list with what each key's live update actually does:
[docs/configuration.md → Runtime config hot-reload](configuration.md#runtime-config-hot-reload)
(ADR-0019 (runtime config hot-reload), [docs/design/0019-runtime-config-hot-reload.md](design/0019-runtime-config-hot-reload.md)). This
section is the deployment-side mount/trigger reference.

### Mounting `runtime.toml` and `backends.toml`

**Mount the DIRECTORY, never a single file — for both `runtime.toml` and `backends.toml`.**

- `runtime.toml` lives in the directory named by `PHAZE_RUNTIME_CONFIG_DIR` (default
  `/etc/phaze/runtime`), read by `api`, the control worker, **and** every agent lane worker (all
  three roles hold a `RuntimeConfigStore`).
- `backends.toml` lives in the directory containing the path named by
  `PHAZE_BACKENDS_CONFIG_FILE` (default `/etc/phaze/backends.toml`), watched **only** on the
  control-plane processes (`api`, the control worker) — an agent process holds no backend
  registry.
- The two default to **different directories entirely**; mount them as two separate volumes
  unless your deployment has deliberately colocated them.

**Why a single-file bind mount or a k8s `subPath` mount does not work here.** A single-file
Docker bind mount pins the container's view to the **inode** that existed at mount time. The
conventional *safe* way to update a config file — write to a temp file, then atomically `mv` it
into place — replaces that inode at the host path, so the container keeps looking at the OLD
(now-unlinked) inode and never observes the edit. It is not merely stale: the filesystem reload measurement
measured a single-file-mounted path go from "reads fine" to `cat: ...: No such file or
directory` after exactly this rename, because the bind-mount reference broke outright. A
Kubernetes `subPath` ConfigMap mount has the equivalent failure shape for a different reason:
`subPath` is specifically the case kubelet's ConfigMap-refresh mechanism does not cover, so a
`subPath`-mounted file never updates after the pod starts, however the ConfigMap itself changes.
Mounting the **directory** the file lives in (and letting phaze watch inside it) sidesteps both
failure shapes.

```yaml
# docker-compose.yml (app server) -- directory mount, not a single-file mount
services:
  api:
    volumes:
      - ./runtime-config:/etc/phaze/runtime:ro
      - ./backends-config:/etc/phaze/backends:ro
    environment:
      PHAZE_RUNTIME_CONFIG_DIR: /etc/phaze/runtime
      PHAZE_BACKENDS_CONFIG_FILE: /etc/phaze/backends/backends.toml
```

Editing `./runtime-config/runtime.toml` or `./backends-config/backends.toml` on the host with the
conventional atomic-rename safe-write pattern (write a temp file, `mv -f` it into place) is what
the directory mount is *for* — both the native watcher backend and the polling fallback observe a
rename-into-place as a delete+create pair (never a single "moved" event) and coalesce it into one
debounced reload.

**Polling default, and why.** the filesystem reload measurement measured, inside a real container on this
project's macOS/Colima development setup, that the native `watchdog` backend sees **zero** host
edits through a Colima/virtiofs directory bind mount — for either the atomic-rename or the
in-place edit pattern — with no error of any kind: the process boots clean, the watch appears to
be running, and a config edit simply never triggers a reload. `PollingObserver` catches both edit
patterns reliably, at roughly its poll-interval latency. Docker Desktop and a native Linux host
mount (the production target) were **not verified** either way in that measurement — a
native-Linux-host-mount inotify is a much more standard claim than the macOS VM-boundary case,
but an unverified claim is not knowledge. **The shipped default is therefore polling**
(`PHAZE_RUNTIME_CONFIG_WATCH_POLLING=true`, `PHAZE_RUNTIME_CONFIG_WATCH_POLL_INTERVAL_SECONDS=1`)
on all three roles — a silently-inert trigger is a strictly worse failure than the modest,
bounded cost of polling one small directory once a second. If you have verified native inotify
delivery on your specific deployment (a real Linux host with a native bind mount, not a VM-backed
Docker runtime), you can set `PHAZE_RUNTIME_CONFIG_WATCH_POLLING=false` to use the native backend
instead. This is unrelated to `AgentSettings.watcher_polling_mode` — that knob governs the
separate, agent-only media-file watcher; the runtime-config watch is a different mechanism
covering all three roles and has its own knob.

### SIGHUP

Every process that holds a `RuntimeConfigStore` (`api`, the control worker, and every agent lane
worker) installs a phaze-owned `SIGHUP` handler. Sending it triggers exactly one reload on that
process and does **not** stop it (today's un-handled default, which every image before this
feature had, is the opposite — SIGHUP kills the process; installing a handler is the fix):

```bash
# Reload one service's runtime.toml + backends.toml + DB-override layers immediately,
# without waiting for the watched-directory debounce or restarting anything:
docker compose kill -s HUP api
docker compose -f docker-compose.agent.yml kill -s HUP worker-analyze
```

`docker compose kill -s HUP <service>` delivers the signal to the container's PID 1. Every
container here runs `uv run ...`, and `uv` **forks** rather than `exec`-replacing itself for a
single-hop command (the worker and watcher services), or execs into a second `uv run` for the
api's double-hop entrypoint chain — the filesystem reload measurement verified, against the real `uv` image and
both process shapes, that `SIGHUP` sent to the container reaches the innermost phaze process
either way, so the plain `docker compose kill -s HUP` form above is sufficient; no extra
`--signal`/exec-form plumbing is needed in any compose file here.

### The admin panel

The "Config" page in the admin shell (`/s/runtime-config`, opened from the header gear icon rather than the rail, also reachable standalone at
`GET /admin/runtime-config/_table`) lists every reloadable key with its live effective value and
source layer (`override`/`file`/`env`/`default`), plus every restart-only key shown read-only as
"requires restart". Setting or clearing a key there writes the DB-override layer
(`POST`/`DELETE /admin/runtime-config/<key>`) and triggers an immediate in-process reload — like
every other operator admin surface in this repo (`route_control`, `/admin/agents`, …), it carries
**no authentication of its own** and sits behind the same private-LAN reverse-proxy trust
boundary; every set/clear attempt, accepted or rejected, is audit-logged as the compensating
control (see [docs/configuration.md](configuration.md#runtime-config-hot-reload)). An
invalid value is rejected with nothing written to the database. The same page carries the
"Analysis routing override" section (the force-local control, `shell/partials/_routing_override_section.html`);
it was the whole of the separate Routing page, which was removed — `/s/operations` now 307-redirects to
`/s/runtime-config`.

The DB-override table is created by Alembic migration `073_runtime_config_override` (chained
after main's `072_cloud_job_redrive_after`, current head `076` — see
[database.md](database.md) for the full migration chain); its downgrade drops the table, which is
why the whole runtime configuration hot reload molecule was deliberately landed as a single `--no-ff` merge to
`main` — the recorded rollback boundary (2026-09-27) — so a single `git revert -m 1`
cleanly removes both the code and the migration together.

## Controller vs Agent roles

Phaze selects its settings class at process boot from the `PHAZE_ROLE` env var (default `control`), via `phaze.config.get_settings()`:

- `PHAZE_ROLE=control` → `ControlSettings` (LLM proposal generation, Discogs matching, fileless tasks). Used by the app-server `api` + `worker`.
- `PHAZE_ROLE=agent` → `AgentSettings` (HTTP client to the app-server, file-bound tasks). Used by the file-server's three lane workers (`worker-analyze`/`worker-meta`/`worker-io`) + `watcher`. The validators in `AgentSettings` raise at construction time if `PHAZE_AGENT_API_URL`, `PHAZE_AGENT_TOKEN`, or `PHAZE_AGENT_SCAN_ROOTS` is missing — agents fail fast with a clear error rather than emitting runtime 401s.

The `api` container does **not** start uvicorn directly. It runs `uv run python -m phaze.entrypoint`, which:

1. Runs `phaze.cert_bootstrap.ensure_certs_present(/certs, ...)` to generate (or no-op past) the internal CA + leaf cert **before** uvicorn binds.
2. `os.execvpe`-replaces the process with `uvicorn phaze.main:app --ssl-keyfile /certs/phaze-server.key --ssl-certfile /certs/phaze-server.crt`, so signals and PID 1 propagate cleanly. uvicorn's environment always carries `PHAZE_API_TLS_SANS` and `PHAZE_API_HOST`, defaults filled in, which is what keeps the Host check on.
3. A failed application startup ends the container non-zero. uvicorn exits 3 ("Application startup failed. Exiting."), and the entrypoint's exit status is the container's, so `restart: unless-stopped` recovers it once the cause is fixed (for example a rotated database or broker password). The broker pool is closed when its connect fails (`ResilientPostgresQueue.connect`); before that fix, its retrying pool workers kept the process alive, and the container stayed up and unhealthy.

The entrypoint reads three env vars, all with safe defaults so a plain `docker compose up` works in dev: `PHAZE_CERTS_DIR` (default `/certs`), `PHAZE_API_HOST` (default `localhost`, baked into the leaf CN), and `PHAZE_API_TLS_SANS` (default `localhost,127.0.0.1,api`). An empty or comma-only value means the default. The bootstrap is idempotent — restarts against a populated `/certs/` skip regeneration, and a changed `PHAZE_API_TLS_SANS` re-issues the leaf from the existing CA on the next restart.

### The API answers only to its own names

Every request must name the server in its `Host` header (port ignored): one of the entries in `PHAZE_API_TLS_SANS`, the `PHAZE_API_HOST` name, or `localhost`, `127.0.0.1`, `[::1]` or `api` (the compose service name agents on the app server use). Anything else gets `400` with a message naming `PHAZE_API_TLS_SANS`, on every method, before the same-origin check and before any route runs. A missing, doubled or malformed `Host` gets `400` too, and `X-Forwarded-Host` / `Forwarded` are never read. `/health` is exempt, so a probe can address the server by any IP.

This closes the gap the same-origin check left: it compares `Origin` with the request's own `Host`, so a page whose name was re-pointed at the server (DNS rebinding) sent a matching pair and could approve and execute. The certificate already stopped that over HTTPS; the Host check also covers `just up-dev`'s plain HTTP. `docker-compose.dev.yml` sets `PHAZE_API_TLS_SANS` itself, because `just up-dev` skips the entrypoint.

The check is switched on by the **presence** of `PHAZE_API_TLS_SANS` in the api process's environment. A bare `uvicorn phaze.main:app` without it (the test suite runs this way) answers to any name, and logs `host check OFF` once at startup; a running api logs `host check on: the api answers only to ...` instead.

## Internal CA / server TLS and bearer authentication

`phaze.cert_bootstrap` generates a self-signed ECDSA P-384 CA (10-year validity) and a CA-signed leaf cert (2-year validity) into `/certs/` on the app-server's first start:

| File | Mode | Distribution |
|------|------|--------------|
| `phaze-ca.crt` | 0644 | **Public.** Copied to every file server; agents point `PHAZE_AGENT_CA_FILE` at it. |
| `phaze-ca.key` | 0600 | **Private CA signing key. Never leaves the app-server host.** |
| `phaze-server.crt` | 0644 | Leaf cert presented by uvicorn over TLS. |
| `phaze-server.key` | 0600 | Leaf private key. |

An install whose CA was generated as P-256 keeps it: the CA is never regenerated for its curve, so agents need no new `phaze-ca.crt`. Its leaf stays as it is until a re-issue is due (SAN change, 30 days or less to expiry, or a missing or unreadable leaf); the new leaf is P-384, signed by the existing P-256 CA with SHA-256.

On actual generation (not the idempotent no-op path) a loud banner is emitted via **both** `print()` (interactive `docker compose up`) and `logger.warning()` (`docker compose logs api`). The banner references only the public CA path. Agents trust the app-server by validating its TLS chain against the operator-distributed `phaze-ca.crt`; the agent's outbound bearer token (`PHAZE_AGENT_TOKEN`) is what authenticates the agent to the app-server.

The env vars that gate this bootstrap on the agent side are `PHAZE_AGENT_CA_FILE` (default `/certs/phaze-ca.crt`), `PHAZE_AGENT_API_URL` (must be `https://` when `PHAZE_AGENT_ENV=production`), and `PHAZE_AGENT_TOKEN`. See [docs/configuration.md](configuration.md) for the full env-var reference.

## Prerequisites

- Docker Engine 20.10+ and `docker compose` v2.x on both hosts
- `just` installed on both hosts (or run `docker compose` directly)
- Both hosts on the same private LAN; no firewall blocking ports 6379 (Redis cache), 5432 (Postgres SAQ broker — agents reach it directly as of Postgres broker migration), or 8000 (API) between them
- Postgres + Redis are NOT directly exposed to the public internet (LAN-only; the agent→Postgres:5432 edge is private-LAN scoped)
- On the app-server host: `./certs/` (materialized by `git clone` via a committed `.gitkeep`, then cert-populated on first start; must be owned by uid 1000 — bind-mount ownership provisioning), `.env`
- On each file-server host: `./certs/` (CA only, scp'd from app-server), `./models/` (or whatever `MODELS_PATH` names) **already holding the essentia model set** — the worker validates it at boot and never downloads it; both owned by uid 1000 — bind-mount ownership provisioning), `.env`

## Step 1 — Bring up the application server

On the **app-server host**:

```bash
git clone https://github.com/simplicityguy/phaze.git
cd phaze
cp .env.example .env
# Edit .env: set POSTGRES_PASSWORD to a strong unique value — compose parse FAILS if unset
# Edit .env: set POSTGRES_BIND_IP to the app-server's private LAN IP (e.g., 192.168.1.10) so
#            agents can reach the SAQ broker; at the 127.0.0.1 default they cannot
# Edit .env: set REDIS_PASSWORD to a strong unique value (>= 32 chars)
# Edit .env: set REDIS_BIND_IP to the app-server's private LAN IP (e.g., 192.168.1.10)
# Edit .env: set API_BIND_IP to the same LAN IP so agents and other machines reach the API;
#            at the 127.0.0.1 default only the app server itself can
# Edit .env: add the app server's LAN name and IP to PHAZE_API_TLS_SANS (e.g.,
#            localhost,127.0.0.1,api,phaze.lan,192.168.1.10): the API answers only to these names
# Edit .env: set PHAZE_QUEUE_URL (raw libpq postgresql:// DSN) — the SAQ Postgres broker.
#            Defaults to the in-compose `postgres` service; treat as a secret (PHAZE_QUEUE_URL_FILE).
mkdir -p certs   # bind-mount ownership provisioning: own ./certs as the operator (uid 1000) BEFORE `up`
just up
```

`just up` runs `docker compose -f docker-compose.yml up -d` (base compose only, so the dev overlay
is never auto-merged — explicit dev compose overlays; it also runs `mkdir -p certs` for you). The `api` container
bind-mounts `./certs:/certs:rw` and runs as the non-root `phaze` user (uid 1000). **The `./certs`
dir must exist and be owned by uid 1000 before `up`**: on a rootful Linux docker engine
a *missing* bind-mount source is auto-created by the daemon as `root:root`, and the uid-1000 cert
bootstrap then dies with `PermissionError` writing `/certs/phaze-ca.crt` before uvicorn binds — an
opaque crash-loop. A fresh `git clone` already materializes `./certs/` (it ships a committed
`.gitkeep`) owned by the cloning operator, and `just up` re-creates it defensively; the explicit
`mkdir -p certs` above is belt-and-suspenders. If you hit the crash anyway, the entrypoint now prints
the exact fix: `sudo chown -R 1000:1000 certs`.

**The `analytics_ro` database role must exist before `api` starts.** Migration 095 grants to it, never creates it,
and fails the upgrade while it is absent. A fresh `pgdata` volume gets it from `deploy/postgres-init/` (mounted at
`/docker-entrypoint-initdb.d`). An existing volume, or a Postgres you provision yourself, needs that file run as the
cluster superuser first. See [Provisioning the role](analytics-read-only-access.md#provisioning-the-role).

On first start, the `api` container's entrypoint generates the internal CA + leaf cert into
`./certs/`. Watch the logs:

```bash
docker compose logs -f api
```

You will see a multi-line banner:

```
==============================================================
GENERATED NEW PHAZE INTERNAL CA at /certs/phaze-ca.crt
COPY THIS FILE TO EVERY FILE SERVER and point each agent's
PHAZE_AGENT_CA_FILE env var at it. EXISTING AGENTS WILL FAIL
TO CONNECT UNTIL THEY HAVE THIS NEW CA.
==============================================================
```

After the banner, uvicorn binds port 8000 with TLS.

**Verify**: `curl --cacert ./certs/phaze-ca.crt https://localhost:8000/docs` returns the OpenAPI UI, and `curl --cacert ./certs/phaze-ca.crt https://localhost:8000/health` returns `{"status":"ok"}` once Postgres is reachable.

## Step 2 — Copy the CA cert to each file server

The CA private key (`./certs/phaze-ca.key`) **stays on the app-server host** (mode 0600). Only the public CA cert (`./certs/phaze-ca.crt`, mode 0644) is distributed to file-server hosts.

From the app-server host, for each file server:

```bash
scp ./certs/phaze-ca.crt operator@fileserver-east:/home/operator/phaze/certs/phaze-ca.crt
```

<!-- VERIFY: operator@fileserver-east:/home/operator/phaze and the file-server hostnames are deployment-specific examples; substitute your real operator account, hostnames, and paths. -->

Or use rsync, ansible, or any one-time file transfer mechanism. The operator-distributed CA is a public cert; non-secret.

## Step 3 — Register an agent and mint a token

On the **app-server host**, run the bundled `phaze agents add` management CLI (it
ships with the application image; run it inside the API container, or any
environment that has the `phaze` package installed and `DATABASE_URL` configured):

```bash
docker compose exec api uv run phaze agents add \
    --id fileserver-east \
    --name "File Server East" \
    --scan-roots /data/music,/data/concerts
```

> **`uv run` is required, not optional.** The `api`/`worker` containers' `CMD`
> is `uv run ...` — the project resolves through uv's environment rather than an installed
> system Python — so a bare `docker compose exec api phaze agents add ...` fails with
> `executable file not found in $PATH` (verified against a deployed container, image
> `2026.8.4`, 2026-08-17; same defect as `docs/runbook.md`'s "Stranded `active` SAQ jobs"
> section). The image also now puts the venv's `bin/` on `PATH`, so the bare form works too
> if you type it from memory — `uv run` is kept here anyway because it's correct regardless
> of that `PATH` env change. Outside the container (a host or CI environment with `phaze`
> `pip`/`uv`-installed directly and `DATABASE_URL` reachable), drop the `docker compose exec
> api uv run` prefix and just run `phaze agents add ...`.

The CLI mints a strong bearer token, stores only its sha256 hash in the `agents`
table, and prints two things you need:

- **The cleartext token** — printed **exactly once**. **Save it now — it is NOT
  recoverable from the database** (only the hash is stored). This is the value
  you put in `PHAZE_AGENT_TOKEN` on the file-server side (Step 4).
- **The derived queue name** `phaze-agent-fileserver-east` — put this in
  `PHAZE_AGENT_QUEUE` on the file-server side (Step 4). The queue name is always
  `phaze-agent-<agent_id>`; the agent worker asserts this at startup and exits if
  it disagrees, so copy the value the CLI printed.

The `--id` must match `^[a-z0-9]+(-[a-z0-9]+)*$` (the `agents.id` charset
constraint); the CLI rejects an invalid id (or a non-absolute scan root) with a
non-zero exit **before** touching the database, and reports a friendly error if
the id already exists. `--name` defaults to the titleized id when omitted.

A sentinel `LIVE` ScanBatch row is auto-created the first time the agent posts a file.

<details>
<summary>Under the hood / SQL fallback (no CLI access)</summary>

`phaze agents add` is equivalent to inserting the row by hand. If you only have a
psql session, generate a token and insert its sha256 hash (the **full** wire
string, prefix included) yourself:

```bash
python -c "import secrets; print('phaze_agent_' + secrets.token_urlsafe(32))"
```

```sql
INSERT INTO agents (id, name, token_hash, scan_roots, created_at)
VALUES (
    'fileserver-east',
    'File Server East',
    -- token_hash is sha256() of the chosen plaintext token (prefix included)
    encode(sha256('phaze_agent_REPLACE_WITH_RANDOM_32_URLSAFE'::bytea), 'hex'),
    '["/data/music", "/data/concerts"]'::jsonb,
    now()
);
```

Same rules apply: save the plaintext token (only the hash is stored), and the
agent's queue name is `phaze-agent-fileserver-east`.

</details>

## Step 4 — Populate the file-server `.env`

On the **file-server host**, get the compose file and the `.env` template. All agent images are pulled from GHCR, so the checkout is only needed for `docker-compose.agent.yml` + `.env.example.agent` — not to build anything locally for a normal deployment:

```bash
git clone https://github.com/simplicityguy/phaze.git
cd phaze
cp .env.example.agent .env
mkdir -p models certs   # bind-mount ownership provisioning: own ./models and ./certs as uid 1000
```

The `mkdir -p models certs` (also run for you by `just up-agent`) is required for the same
reason as Step 1: both bind-mount sources must exist owned by uid 1000 before
`up`, otherwise rootful dockerd creates them `root:root`. A `git clone` already materializes
both via committed `.gitkeep` files.

**The models must be there before the first `up`.** Since model provisioning validation the worker mounts
`MODELS_PATH` read-only (`./models:/models:ro`) and only **validates** it at boot — every one
of the 68 `.pb`/`.json` files at its pinned byte size — and exits naming the directory and the
missing files otherwise. It never downloads them. Either set `MODELS_PATH` in `.env` to a
directory that already holds the consolidated set, or provision `./models` once with
`just download-models models` (see [Provisioning models](#provisioning-models)).

Edit `.env` to set the required variables. The agent stack uses `${VAR:?msg}` interpolation on `SCAN_PATH`, so docker compose fails fast at parse time if it is unset:

- `PHAZE_AGENT_API_URL=https://<app-server-lan-ip>:8000`
- `PHAZE_REDIS_URL=redis://<app-server-lan-ip>:6379/0` + `REDIS_PASSWORD=<the app-server's REDIS_PASSWORD>` (cache only — no longer the SAQ broker). **Prefer this split form over hand-typing
  `redis://default:<REDIS_PASSWORD>@<app-server-lan-ip>:6379/0`**: `config.py`'s `_apply_redis_password`
  percent-encodes `REDIS_PASSWORD` into the URL for you, so a strong password
  containing `/`, `#`, `?`, or `%` can't corrupt the DSN the way pasting it directly into the URL
  would.
- `PHAZE_QUEUE_URL=postgresql://<user>:<password>@<app-server-lan-ip>:5432/phaze` — the SAQ Postgres broker DSN (**raw libpq form**, NOT `postgresql+asyncpg://`). The agent now opens a psycopg3 pool to the app-server Postgres, so its host must be reachable on 5432 (requires broker access through the firewall). Treat it as a secret — prefer `PHAZE_QUEUE_URL_FILE=/run/secrets/phaze_queue_url`.
- `PHAZE_AGENT_ID=fileserver-east`
- `PHAZE_AGENT_TOKEN=<the plaintext token from Step 3>`
- `PHAZE_AGENT_QUEUE=phaze-agent-fileserver-east` — by convention this MUST equal `phaze-agent-<agent_id>` (the value `phaze agents add` printed in Step 3). There is no queue column on the `agents` table; the worker derives the expected name from the token's agent_id and exits non-zero on mismatch.
- `PHAZE_AGENT_CA_FILE=/certs/phaze-ca.crt`
- `PHAZE_AGENT_ENV=production`
- `SCAN_PATH=/path/to/your/music/library`
- `MODELS_PATH=./models` — a HOST path only; it picks the bind-mount source. Every worker +
  watcher service pins its own container-side `MODELS_PATH=/models`, so this
  value never changes where the container looks for models — only which host directory
  backs `/models`.
- `CA_PATH=./certs`
- `PHAZE_AGENT_SCAN_ROOTS=/data/music,/data/concerts`
- `PHAZE_IMAGE_TAG=2027.1.0` (required: the compose file has no default and refuses to start without it). Use the release
  the server runs. 2027.1.0 is the first release that can run Execute, and it must be published before `up` can pull it:
  `docker manifest inspect ghcr.io/simplicityguy/phaze:2027.1.0` prints `manifest unknown` until it is. See
  [Pinning the agent image for production](#pinning-the-agent-image-for-production).

See [docs/configuration.md](configuration.md) for the complete env-var reference and defaults.

## Step 5 — Bring up the agent stack

On the **file-server host**:

```bash
just up-agent
```

`just up-agent` runs `docker compose -f docker-compose.agent.yml up -d`, which brings up all three lane workers (`worker-analyze`, `worker-meta`, `worker-io`) plus `watcher` (the off-by-default `worker-drain` profile service is not included). On first start, the lane workers call `/api/internal/agent/whoami` to verify their token and validate ~3.1 GB of essentia weights (68 model/config files) in the read-only `./models/` mount — a per-file size check that takes well under a second. A lane that finds a file missing or wrong-size exits naming it and is restarted until the set is provisioned; nothing is downloaded. The watcher comes up in parallel.

Watch any lane's logs. Every active lane worker publishes its own heartbeat; `worker-analyze` is
usually the most useful stream when checking audio-analysis startup:

```bash
docker compose -f docker-compose.agent.yml logs -f worker-analyze
```

You should see (per lane worker; `lane=` varies by service):

- `phaze.tasks.agent_worker startup role=agent api=https://... auth_id_prefix=phaze_agent_a1b2... queue=phaze-agent-fileserver-east-analyze lane=analyze`
- `validating model weights -- essentia weights at /models (~3.1 GB across 68 files); ...`
- A missing or wrong-size model is a provisioning failure; runtime workers validate the read-only model set and never acquire a download lock.
  (the sibling lanes on a fresh start)
- `models validated`
- `phaze.tasks.agent_worker startup complete agent_id=fileserver-east queue=phaze-agent-fileserver-east-analyze lane=analyze`

After each lane completes startup, its heartbeat — an asyncio background task in **each** of the three lane workers (every 30s, each beat tagged with its own lane; see [agent-queue-lanes.md](agent-queue-lanes.md)) — starts firing against `POST /api/internal/agent/heartbeat`.

> **Run both stacks on one host (dev convenience):** `just up-all` runs `docker compose -f docker-compose.yml -f docker-compose.agent.yml up -d`. This is for development only — production keeps the app-server and file-server stacks on separate hosts to preserve filesystem isolation. On one host, set `PHAZE_QUEUE_URL` to the host `phaze-db`, a fixed second name of the `postgres` service on the project's own network: the agents refuse the name `postgres`, which on a separate file server is the unresolvable default. The [Quick Start](quick-start.md) walks through it.

## Step 6 — Verify on the admin page

From any browser on the LAN (or via SSH tunnel from your laptop):

```bash
# Trust the CA in your local browser, or use curl:
curl --cacert ./certs/phaze-ca.crt https://<app-server-lan-ip>:8000/admin/agents
```

The `/admin/agents` page renders an agent table and self-refreshes via an HTMX poll every 5 seconds. Each agent row shows a liveness status derived from `agents.last_seen_at` (`phaze.services.agent_liveness.classify`):

| Status | Condition |
|--------|-----------|
| **alive** | `now - last_seen_at < 90s` (3x the 30s heartbeat cadence) |
| **stale** | `90s <= now - last_seen_at < 300s` (one or more missed beats) |
| **dead** | `now - last_seen_at >= 300s` (~10 missed beats) |
| **never** | agent registered but has never sent a heartbeat (`last_seen_at IS NULL`) |
| **revoked** | agent has a `revoked_at` timestamp |

You should see the agent reach **alive** within ~60s of `just up-agent`.

If the row shows **never**: the agent worker has not completed startup yet. Check the worker logs.

If the row shows **stale** then **dead**: the worker is up but heartbeats are not reaching the app-server. Check the agent worker logs for `heartbeat failed:...` WARNING lines, and verify the agent can reach `https://<app-server>:8000/api/internal/agent/heartbeat` with the correct CA cert and token. If a **busy** worker (high CPU, actively analyzing) still appears stale/dead, confirm the agent image carries the background heartbeat build — before it, the heartbeat ran as a SAQ cron job that competed for the `worker_max_jobs` dispatch slots and was starved by multi-hour `process_file` jobs; the fix runs the heartbeat as an in-process asyncio background task that cannot be starved.

## The watcher service

The `watcher` service (`src/phaze/agent_watcher/`, runnable via `python -m phaze.agent_watcher`) is an always-on asyncio process — **not** a SAQ worker. On startup it:

1. Loads `AgentSettings` via `get_settings()` (raises if `PHAZE_ROLE != agent`).
2. Calls `/api/internal/agent/whoami` with bounded retry to resolve the calling agent's identity and scan roots. A bad token short-circuits immediately (fail fast, no restart loop).
3. Schedules one `watchdog` Observer per scan root and posts each settled file to the app-server.

Tunables (see `AgentSettings` in `docs/configuration.md`): `PHAZE_WATCHER_SETTLE_SECONDS` (default 10), `PHAZE_WATCHER_SWEEP_INTERVAL_SECONDS` (default 2), `PHAZE_WATCHER_MAX_PENDING_SECONDS` (default 3600), and `PHAZE_WATCHER_POLLING_MODE` (default false — set true for macOS Docker bind mounts where inotify does not propagate).

## Build Pipeline

Images are built and published to the GitHub Container Registry (GHCR) by two reusable GitHub Actions workflows, both invoked from `.github/workflows/ci.yml` via `workflow_call`.

### `docker-validate.yml` (validation, runs on every PR/push)

Called from the CI `docker` job (after `quality`, only when non-markdown files change). It:

- Builds each Dockerfile via a **two-entry** matrix and lints them with **hadolint** (`failure-threshold: error`): `Dockerfile` (api) and `Dockerfile.agent-arm64` (the cloud-compute arm64 agent image — **lint-only** here, its `build:`/`push:` steps are guarded off because a full QEMU C++ essentia compile on the x86 runner is forbidden; the real native build runs in `docker-publish.yml`).
- Validates both compose files parse cleanly: `docker compose -f docker-compose.yml config --quiet` (with placeholder `REDIS_PASSWORD`/`REDIS_BIND_IP`) and `docker compose -f docker-compose.agent.yml --env-file .env.agent config --quiet` (with placeholder agent vars).

No images are pushed by this workflow — it is a gate.

### `docker-publish.yml` (build + push to GHCR)

Called from the CI `docker-publish` job, which runs only after `aggregate-results` passes and only when code changed. It:

This workflow produces **three** GHCR artifacts across three build stages (`push` is `true` for non-PR events):

- A **single-image matrix** (`build-and-push`) builds `Dockerfile` (api) on `linux/amd64`.
- A native-arm64 stage builds `Dockerfile.agent-arm64` on an `ubuntu-24.04-arm` runner, with the essentia C++ compile going through an `sccache` cache mount that the job restores from `actions/cache` (see `docs/arm64-agent-image.md`). It `load`s (does not push) the image, runs an import smoke test, and hands the resolved `-arm64` tags + OCI labels to a **parity-gated pusher** (`parity-guard`) — the arm64 image reaches GHCR only after its analysis output matches the x86 golden under the comparator's exact BPM/key and configured score tolerances, so a parity-divergent image can never publish ahead of the guard.
- A `build-job-runner` stage builds `Dockerfile.job` **FROM** the freshly-pushed x86 api image (a `needs: build-and-push` dependent, not a matrix row) — the Kueue one-shot Job image.

| Artifact | Dockerfile | Platform | Consumed by |
|----------|------------|----------|-------------|
| `ghcr.io/simplicityguy/phaze` | `Dockerfile` | amd64 | app-server `api`/`worker` (built locally) **and** `docker-compose.agent.yml`'s three lane workers (`worker-analyze`/`worker-meta`/`worker-io`) + `watcher` (pulled) |
| `ghcr.io/simplicityguy/phaze:*-arm64` | `Dockerfile.agent-arm64` | arm64 | `docker-compose.cloud-agent.yml` cloud-compute agent (`kind=compute`); parity-gated push |
| `ghcr.io/simplicityguy/phaze/job` | `Dockerfile.job` | amd64 | Kueue backend (`kind=kueue`) one-shot Jobs submitted by the control plane |

- The `api` image publishes to the **bare** repo URL `ghcr.io/simplicityguy/phaze` (no sub-path) so `docker-compose.agent.yml`'s three lane workers + `watcher` can pull it directly; the arm64 variant is the same bare URL with a `-arm64` tag suffix. `ghcr.io/simplicityguy/phaze/api` is a **deprecated/orphaned** path from a former publishing convention — it is no longer published and must NOT be pulled or referenced.
- Tag strategy (via `docker/metadata-action`): `latest` on the default branch, plus `{{version}}` and `{{major}}.{{minor}}` semver tags, `ref`-based tags (tag/branch/PR), and a dated schedule tag. Tagged releases therefore produce **both** `:latest` and `:<version>`.
- Release tags MUST be 3-part CalVer (`YYYY.M.REVISION`, e.g. `2026.7.0`) — `ci.yml` triggers the publish pipeline on `push` of a `[0-9]+.[0-9]+.[0-9]+` tag, and the `{{version}}` / `{{major}}.{{minor}}` image tags are only produced for a 3-part ref. A 2-part tag (`2026.7`) will not match the trigger and will not publish version-pinnable images, so the 3-part shape is still required.
- Builds with `provenance: true` and `sbom: true` for supply-chain attestation, on `linux/amd64`.

**Release version scheme (CalVer).** Releases use CalVer `YYYY.M.REVISION` with a **bare** tag (no `v` prefix — the first CalVer tag is `2026.7.0`) and a **no-leading-zero month** (`2026.7.0`, not `2026.07.0`). REVISION is a **per-month zero-based** counter: the Nth release within a given `YYYY.M`, starting at `0` and **resetting each calendar month**, so same-month patch releases just increment REVISION (`2026.7.0` → `2026.7.1`). Milestones are named; versions are dated — the two are decoupled.

**Cutting a release.** The release number is static: it lives in `pyproject.toml` and in the `phaze` entry of `uv.lock`, and the header, the agent heartbeat and `scripts/report-deployments.py` all read it from the installed package. A tag alone changes none of them, so the number is set first and the tag second:

1. `just set-release-version` writes the next number to both files. It takes the highest `YYYY.M.REVISION` tag of the current month, plus one (zero in a new month), so it depends on the date: **run it again on the day you release** if the release slips into another month (a December number such as `2026.12.4` becomes `2027.1.0`; the number in this repository is `2027.1.0` for the January release). `just set-release-version 2027.1.0` sets an explicit number. It runs `uv lock --check` afterwards.
2. Merge that change.
3. Tag the merge commit with exactly that number, bare (no `v`), and push the tag. Tagging is the operator's step; no recipe or workflow creates or pushes one.

`docker-publish.yml` starts with a `release-version-guard` job that every image-pushing job waits for. On a tag it runs `scripts/release_version.py check-tag <tag>` and fails the run, before any image is built or pushed, when the tag differs from the number in `pyproject.toml` or when `pyproject.toml` and `uv.lock` disagree. `just check-release-version [tag]` runs the same check locally. The workflow is reachable only through `ci.yml`, so a manual or scheduled run passes through the guard too.

**What the header shows between releases.** An image built from `main` carries the number of the commit's `pyproject.toml`, which is the last release's number until `just set-release-version` is merged, and the next release's number from then until it is tagged. Two different `main` builds can therefore report the same number; the header names a release line, not a build. The commit is not shown in the header. The published image carries it as the `org.opencontainers.image.revision` label (`docker inspect`), and `scripts/report-deployments.py` reports the immutable image ID, which tells builds apart.

**Publish triggers.** The committed CI workflow publishes on pushes to `main` and matching
three-part version tags. A tag created only locally publishes nothing. The workflow matches
the pushed ref; it does not require Git's annotated-tag form. Tagged releases produce
version-pinnable image tags; keep the deployment pin aligned with a published release.


![docker-publish.yml` (build + push to GHCR)](diagrams/deployment-2.png)

[Open the interactive-size HTML](diagrams/deployment-2.html) · [Download SVG](diagrams/deployment-2.svg)

The `Dockerfile` is multi-stage. A `css-builder` stage (`FROM python:3.14-slim AS css-builder`) compiles `assets/src/app.css` → `src/phaze/static/css/app.css` with the pinned standalone Tailwind v4 binary (`TAILWIND_VERSION=v4.3.2`, kept in sync with the justfile `tailwind` recipe — no Node, no CDN); the final `base` stage (`FROM python:3.14-slim AS base`) copies only the generated CSS. `base` installs deps with `uv sync --frozen --no-dev` in cached layers, copies `src/`, `alembic/`, and `alembic.ini`, runs as the non-root `phaze` user, and exposes port 8000. The `api` and `worker` containers share this image and diverge only by `command`.

You can also build/push manually with `just`: `just build-docker`, `just validate-dockerfiles` (hadolint), `just validate-compose`, and `just push-image` (requires a `gh` token with `packages:write`).

### Static asset caching

Every `/static/...` URL the app's templates emit (`app.css`, favicons, `site.webmanifest`, `og_image.png`) carries a `?v=<content-hash>` query parameter — `phaze.web.static.STATIC_VERSION`, a SHA-256 fingerprint over the content of every file under `src/phaze/static/`, computed once at process import time. `shell/shell.html` (which also renders the full record page, with `record/_record_page_body.html` as its workspace partial) builds these URLs via the `static_url(...)` Jinja global, registered per-router on each router's own `Jinja2Templates` instance in `shell.py`, `record.py`, `execution.py` and `pipeline/_common.py`. (`base.html` was deleted in the console recovery summary once audit/agents/files moved onto the shell and it had zero remaining callers; `shell/shell.html` is now the only full page layout; the full record page at `/files/<id>` renders inside it.)

`RevalidatingStaticFiles` (`src/phaze/web/static.py`, mounted at `/static` in `main.py`) answers a request whose `?v=` matches the CURRENT `STATIC_VERSION` with `Cache-Control: max-age=31536000, immutable` — safe forever, because that exact URL can never later serve different bytes: if the content changes, the fingerprint changes too, and the browser fetches the new URL instead of reusing anything. Any other request (a stale fingerprint from a previous deploy, or a direct request with no `?v=` at all — e.g. a browser's automatic `/favicon.ico` probe, or the icon paths inside `site.webmanifest` itself, which is static JSON and not template-rendered) falls back to `Cache-Control: no-cache`, forcing a cheap conditional-request/304 revalidation instead of a stale heuristic hit.

This replaces the earlier cache fix's no-cache-only fix (every hit, even an unchanged file, paid a round trip) and closes the defect it was filed against: a browser that had visited the site before a CSS-changing deploy previously kept rendering the OLD stylesheet against the NEW server HTML on an ordinary reload, because stock `StaticFiles` sent no `Cache-Control` at all and browsers applied heuristic freshness across deploys. Because the compiled `src/phaze/static/css/app.css` is produced by the Dockerfile's `css-builder` stage and `COPY --from=css-builder`'d into the final image (never a stale local copy — see `.dockerignore`), `STATIC_VERSION` computed at container startup always reflects exactly what that specific deployed image serves.

## Environment Setup

The full environment-variable reference, including required-vs-optional status and defaults, lives in [docs/configuration.md](configuration.md). The two templates in the repo are `.env.example` (app-server) and `.env.example.agent` (file-server agent).

Production-critical variables:

| Variable | Host | Why it matters |
|----------|------|----------------|
| `POSTGRES_PASSWORD` | app-server | `${POSTGRES_PASSWORD:?}` — compose parse fails if unset; there is no weak silent default. Use a strong unique value and keep `DATABASE_URL` / `PHAZE_QUEUE_URL` in sync with it. |
| `POSTGRES_BIND_IP` | app-server | Interface the published `:5432` binds to. Must be the app-server's private LAN IP so agents can open their `PHAZE_QUEUE_URL` psycopg3 pool to the broker — at the `127.0.0.1` default they cannot reach it. Never `0.0.0.0`, never a public IP. Mirrors `REDIS_BIND_IP`. |
| `REDIS_PASSWORD` | app-server | `valkey-server --requirepass`; compose parse fails if unset. Use a unique high-entropy value (>= 32 chars). |
| `REDIS_BIND_IP` | app-server | Must be the app-server's private LAN IP so agents on other hosts can reach Redis. Never `0.0.0.0`, never a public IP. |
| `API_BIND_IP` | app-server | Interface the published API port binds to. Default `127.0.0.1`: only the app server reaches the API. Set it to the app-server's private LAN IP (the same value as `REDIS_BIND_IP`) so file-server agents, cloud and Kueue agents and browsers on other machines reach it. Never `0.0.0.0`, never a public IP. |
| `PHAZE_API_TLS_SANS` | app-server | The certificate's names **and** the names the API answers to. Every name or IP that agents (`PHAZE_AGENT_API_URL`) and browsers use for the app server must be in it, or they get `400`. |
| `PHAZE_QUEUE_URL` | app-server + file-server | The SAQ Postgres broker DSN (**raw libpq** `postgresql://…`, NOT `+asyncpg`). On agents it points at the app-server Postgres LAN IP:5432 — open that firewall edge (relaxes). Carries DB credentials; use the `_FILE` secret form. Keep the per-queue pool budget under Postgres `max_connections`. |
| `PHAZE_AGENT_ENV=production` | file-server | Activates the `AgentSettings` guards: refuses non-`https://` `agent_api_url`  and passwordless `redis_url`. Note: there is no production credential guard on `PHAZE_QUEUE_URL` yet — protect it via the LAN-scoped firewall + a strong DB password. |
| `PHAZE_AGENT_TOKEN` | file-server | The plaintext bearer token; must match the `token_hash` row in `agents`. Generate via `secrets.token_urlsafe(32)`. |
| `PHAZE_AGENT_CA_FILE` | file-server | Path to the operator-distributed `phaze-ca.crt`; the agent's HTTP client verifies the app-server TLS chain against it. |
| `PHAZE_IMAGE_TAG` | file-server | Required, no default: the published release the agent runs (for example, `2026.12.3`), the same one the server runs. `docker compose` refuses to start without it. |
| `SCAN_PATH` | file-server | The music-library root. Compose parse fails if unset. It is `rw` only for `worker-meta` and the profile-gated `worker-drain`; `worker-analyze`, `worker-io`, and `watcher` are `ro`. |

### Secrets via files (Docker secrets)

Every secret-bearing variable accepts a `<VAR>_FILE` sibling that points at a file holding the value, so you can mount a Docker/Swarm secret (or a Kubernetes secret / SOPS-decrypted file) instead of inlining cleartext into the environment. Supported: `DATABASE_URL`, `REDIS_URL`, `PHAZE_QUEUE_URL` (the SAQ Postgres broker DSN — `queue_url`), `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` (each also via its `PHAZE_*` alias where one exists), and `PHAZE_AGENT_TOKEN` / `AGENT_TOKEN`. See [docs/configuration.md → Secrets via files](configuration.md#secrets-via-files-_file-convention) for the precedence and newline-stripping rules.

Example — mount the Anthropic key as a Docker secret on the app server and reference it by path (no `ANTHROPIC_API_KEY` in the environment):

```yaml
# docker-compose.yml (app server)
secrets:
  anthropic_api_key:
    file: ./secrets/anthropic_api_key   # contents: the raw sk-ant-... key

services:
  api:
    secrets: [anthropic_api_key]
    environment:
      ANTHROPIC_API_KEY_FILE: /run/secrets/anthropic_api_key
```

The same pattern works for the agent's bearer token on a file server — mount the secret and set `PHAZE_AGENT_TOKEN_FILE=/run/secrets/phaze_agent_token`. The file's trailing newline is stripped, so the hashed wire string still matches the `token_hash` row (a stray `\n` would otherwise cause a permanent 401). A `_FILE` path that is missing or unreadable fails fast at startup with a clear error.

## Upgrading: server first, then agents

### Read first: the API does not start until the operator password is set

After this upgrade every page and action of phaze needs one shared operator password, and the `api`
service does not start without it: `docker-compose.yml` now runs it with `PHAZE_CONTROL_ENV=production`
(unless `.env` says otherwise), the api image treats an unset `PHAZE_CONTROL_ENV` as production too
(`PHAZE_API_DEFAULT_ENV=production`, so `docker run` and a hand-written Compose file are the same), and in
production a missing `PHAZE_OPERATOR_PASSWORD` stops startup with
`PHAZE_CONTROL_ENV=production requires PHAZE_OPERATOR_PASSWORD (or PHAZE_OPERATOR_PASSWORD_FILE)`.
Add this line to the app server's `.env` **before** `just up`, with your own passphrase of at least 12
characters (for example the output of `openssl rand -base64 24`):

```bash
PHAZE_OPERATOR_PASSWORD=<your passphrase, at least 12 characters>
```

Or keep it in a file and set `PHAZE_OPERATOR_PASSWORD_FILE` to its path inside the container (see
[Secrets via files](#secrets-via-files-docker-secrets)); an empty `PHAZE_OPERATOR_PASSWORD=` line left
beside it counts as unset, so the file is read. A password of only spaces stops startup; one shorter than 12
characters starts, with a warning in the api log. Then `just up` and open phaze: it asks for the
password once per browser, and the session lasts 7 days from that login (fixed; using phaze does not extend
it). Agents, the deployment reporter and `/health` keep their own tokens and need no login, and a batch
already running is never stopped by a login ending.

**Scripts** log in once and keep the cookie. Put `{"password": "..."}` in a file only you can read, then:

```bash
curl --cacert ./certs/phaze-ca.crt -c phaze.cookies -H 'Content-Type: application/json' \
  --data @login.json https://localhost:8000/login
curl --cacert ./certs/phaze-ca.crt -b phaze.cookies https://localhost:8000/admin/agents
```

The login answers `204`; a wrong password `401`; more than 5 tries in 15 minutes from one browser (or,
for a browser that never logged in, from one address) `429` with `Retry-After`.

**Locked out by the attempt limit** (somebody else typed wrong passwords from your address, before your
browser ever logged in): wait the 15 minutes the message names, or clear the counters at once on the app
server:

```bash
docker compose exec api uv run python -c 'import redis; from phaze.config import get_settings; r = redis.Redis.from_url(get_settings().redis_url); keys = list(r.scan_iter("phaze:login:attempts:*")); print(f"cleared {r.delete(*keys) if keys else 0} attempt counter(s)")'
```

It runs inside the `api` container, which already has the Valkey password, so nothing has to be loaded into
your own shell first. It deletes only the attempt counters, never a session. The same command is the fix when
the login says phaze cannot read its login attempt counter (something other than phaze wrote a value that is not
a count into Valkey): until it is cleared, phaze refuses logins from that browser or address and checks no password.

The address is the one uvicorn reports. uvicorn takes it from `X-Forwarded-For` when the connection comes
from `127.0.0.1` or `::1` (its `FORWARDED_ALLOW_IPS` default), so a client on the api container's own
loopback, or a bare `uvicorn` on a host where every local program is loopback, can pick a new address, and so
a new budget, per try. Clients reaching the published port arrive from Docker's bridge address and cannot.
(Accepted as low risk.)

**To end every session** (the log-out button in the header ends only that browser's), from a logged-in
script: `curl --cacert ./certs/phaze-ca.crt -b phaze.cookies -H 'Content-Type: application/json' --data '{"everywhere": "1"}' https://localhost:8000/logout`.
Changing `PHAZE_OPERATOR_PASSWORD` and restarting the api also ends every session and every browser's
remembered login. Sessions live in Valkey, so phaze refuses (never opens) while Valkey is down.

`just up-dev` (`docker-compose.dev.yml`) keeps `PHAZE_CONTROL_ENV=dev`: with no password it runs open, and
every page says so. (The scrypt check, the Valkey sessions, the 7-day life, the attempt limit and the names
are implementation choices, not settings.)

### Read first: the API listens on 127.0.0.1, and answers only to its own names

This release changes who can reach the application server's API. Do both steps below **before** you run `just up`
with it, or agents stop working.

**1. The API port is published on `API_BIND_IP`, default `127.0.0.1`.** Until now `docker-compose.yml` published it
on every interface. After the upgrade, with `API_BIND_IP` unset, only the app server itself reaches the API. These
lose access:

- every file server: its watcher and its `worker-analyze`, `worker-meta` and `worker-io` agents (no heartbeats,
  scans, analysis results, tag writes or Execute);
- the cloud compute agent and Kueue burst pods (they cannot connect to report their results);
- the deployment reporter (`scripts/report-deployments.py`) if it runs on another machine;
- every browser on another machine, including the admin UI on a laptop or phone.

One line in the app server's `.env` restores it. Use the app server's private LAN IP: the address your agents
already reach Postgres and Redis on (`POSTGRES_BIND_IP`, `REDIS_BIND_IP`):

```bash
API_BIND_IP=192.168.1.10
```

Then `just up`. Never `0.0.0.0`, never a public IP. (The name `API_BIND_IP` and the `127.0.0.1` default are the
implementer's decision, not the operator's.)

**2. The API answers only to the names in `PHAZE_API_TLS_SANS`.** It also accepts the `PHAZE_API_HOST` name and
`localhost`, `127.0.0.1`, `[::1]` and `api`; any other `Host` gets `400`. Agents already verify the certificate's
names over HTTPS, so an agent that works today uses a name in that list and keeps working (an agent talking plain
HTTP to `just up-dev` checked nothing, and needs its name added too). Browsers are the hosts
that change: if you open phaze by a name or IP that is not in the list, you used to click past a certificate
warning, and now you get `400 phaze does not answer to the name '...'`. Add every name and IP you open it by to
the existing `PHAZE_API_TLS_SANS` line in the app server's `.env`, for example:

```bash
PHAZE_API_TLS_SANS=localhost,127.0.0.1,api,phaze.lan,192.168.1.10
```

Then `just up`. The certificate has to be made again for the new names, and the entrypoint does that itself on that
restart: a changed SAN list re-issues the leaf certificate, signed by the **same** CA, so no agent needs a new
`phaze-ca.crt`. A browser that does not trust `phaze-ca.crt` still warns, now without the name mismatch. If
`PHAZE_API_TLS_SANS` is absent from `.env`, the default `localhost,127.0.0.1,api` applies, so only the app server
itself and agents that use the name `api` keep working.

### Server first, then agents

Upgrade the **application server first**, then the file-server agents and any burst (Kueue / cloud) images.
Never the other way round.

The analysis completion callback (`PUT /api/internal/agent/analysis/{file_id}`) gained optional fields:
`subwindows` and `beat_grid` (`docs/design/0026-subwindow-mood-and-beat-grid.md` section 5), and `embeddings`, the
per-window Discogs-EffNet embeddings (base64 little-endian float16, 1280 values per coarse window).

- **Older agent, newer server:** works. The fields are optional, the analysis persists as before, and any grids
  and embeddings stored for that file are deleted, because they belonged to a previous run.
- **Newer agent, older server:** the agent asks `whoami` first and sends `subwindows`, `beat_grid` and `embeddings`
  only to a server that lists `analysis_grids` / `analysis_embeddings`, so the analysis completes without them.
  Do not rely on that: the supported order is still server first. A server that predates a field rejects it with
  a 422, and `FAILURE_IS_TERMINAL[ANALYZE]` makes that permanent, so a finished multi-hour analysis is discarded and
  the file does not come back around.
- **A `whoami` that fails** (rather than answering without a capability) sends no PUT at all. The completion is
  retried the way a failed PUT is: the worker lane's SAQ retry, or the burst pod's `EXIT_CALLBACK` re-drive. A PUT
  stripped of fields the server merely failed to confirm would make the server delete the file's stored grids and
  embeddings and keep none of this run's.
- **Turning embeddings off without a rollback:** set `PHAZE_ANALYSIS_EMBEDDINGS=off` in the agent's environment (and
  in the agent-env ConfigMap for burst pods) and restart. The genre sweep then runs the plain classifier and the PUT
  carries no `embeddings`; see `docs/configuration.md`.
- **Body size:** embeddings cost about 3.4 kB per coarse window (3,416 base64 characters), so a 12 h file at 180 s
  coarse windows (240 windows) adds about 0.8 MB to the PUT. The application sets no request-body limit on this
  route (uvicorn and FastAPI have none by default); the schema caps `embeddings` at 5,000 windows (about 17 MB).
  If you put a reverse proxy in front of the app server, its body limit (for example nginx's
  `client_max_body_size`, whose default is 1 MB and which a 12 h file's embeddings already approach) must be raised to
  at least 20 MB.

So before pulling a new `PHAZE_IMAGE_TAG` on any file server, or dispatching a burst image built from the new
tag, confirm the app server is already running it. A rollback runs the other way: agents first, then the server.

### Execute sends file moves only to agents that re-check each claim

Since PR #860 an agent asks the server, before moving each file, whether that proposal is still claimed for the
batch, so a proposal the operator released or re-reviewed after dispatch is never moved. An agent
image older than that check moves whatever its queued job names. The server therefore sends an
`execute_approved_batch` job only to an agent whose execute lane (`worker-meta`, the lane that runs execute jobs)
reported the `execute_claim_v1` capability in a heartbeat within the last 90 seconds. Every other
agent's approved proposals stay **Approved** and unclaimed, and the Execute page lists them under **Agent must be
upgraded**, naming each agent and the package version its lanes last reported. The Agents page shows that package
version for every agent.

What this means for agents already deployed when the server is upgraded to this release:

- **Every running agent gets no Execute work until it is upgraded**, including agents that already have the claim
  check: only images from this release on send `execute_claim_v1`. Scans, analysis, tag writes, CUE writes and
  quarantine are unaffected.
- **An agent whose `worker-meta` container is stopped or wedged also gets no Execute work**, even while its other
  lanes keep it alive on the Agents page, because the capability is judged from that lane's own beat.
- **A server older than this release** rejects a beat that carries `execute_claim_v1`; the agent re-sends the beat
  without its optional fields, so it stays alive there exactly as before.

Rollout order: upgrade the server, then each file server (set `PHAZE_IMAGE_TAG` to the server's release and run
`just up-agent`), then confirm on the Execute page that **Agent must be upgraded** is gone before you execute.
Proposals approved in the meantime wait as Approved; nothing is lost and nothing needs re-approval. A rollback of an
agent past this release stops Execute for that agent again, which is the intended result.

Tag writes, CUE writes and companion quarantine are not gated by `execute_claim_v1`. CUE writes already need the
`selected_cue_v1` and `cue_write_log_v1` capabilities from the same lane. Tag writes and quarantine
did not change agent-side in PR #860, so an older agent runs them exactly as a newer one does.

## Rollback Procedure

There is no automated rollback in CI — rollback is a manual re-deploy of a previously published image tag.

**File servers (agent stack)** pull from GHCR, so rolling back is a tag swap:

```bash
# On the file-server host:
# 1. Edit .env: set PHAZE_IMAGE_TAG back to the last-known-good version, e.g.
#    PHAZE_IMAGE_TAG=2026.7.0
# 2. Re-pull and recreate the agent containers:
docker compose -f docker-compose.agent.yml pull
docker compose -f docker-compose.agent.yml up -d
```

Because `docker-publish.yml` tags both `:latest` and `:<version>`, every release remains pullable by its version tag — keep `PHAZE_IMAGE_TAG` pinned in production so a rollback is just editing one line.

**Application server** is built locally from the checkout, so rolling back means checking out the previous git tag and rebuilding:

```bash
# On the app-server host:
git checkout 2026.7.0        # the last-known-good CalVer release tag (a pre-CalVer rollback legitimately still uses its old v4.0.0 tag — mechanism unchanged)
just rebuild                 # docker compose -f docker-compose.yml up -d --build
```

To stop and restart cleanly without rebuilding: `just down` (`docker compose down`) then `just up`. The `pgdata` named volume and `./certs/` persist across `down`/`up`, so no data or cert state is lost.

> Do **not** `rm -rf ./certs/` as part of a rollback — that triggers a full CA regeneration and breaks every agent until the new `phaze-ca.crt` is re-distributed (see CA Rotation below).

## One-time cleanup after the background heartbeat fix

Builds before the background heartbeat used a SAQ `CronJob` with a deterministic
`cron:heartbeat_tick` key. A rolling deployment can leave old workers alive on other queues.
Before deleting a legacy cron row, replace or stop **every owner of the targeted queue**, prove
that no old worker can reschedule/finalize the task and that no buffered execution remains,
and inspect the exact queue/key. A new image on one host alone is insufficient proof.
Against the broker database (`PHAZE_QUEUE_URL`), inspect first and delete only that verified row:

```sql
SELECT queue, key, status FROM saq_jobs WHERE key = 'cron:heartbeat_tick';
-- Replace <verified-queue> only after the worker-quiescence checks above.
DELETE FROM saq_jobs WHERE queue = '<verified-queue>' AND key = 'cron:heartbeat_tick';
```

The deletion is idempotent when that exact row is absent. Keep the owning workers stopped
until remediation finishes; current workers use the in-process heartbeat and do not need a cron row.

## Set-projection backfill (after an energy-weights or projection-version change)

Changing the energy scalar's weights, or bumping `set_projection_writer.CURRENT_PROJECTION_VERSION` for any other reason, follows the four-step checklist in [docs/design/0018-set-projection-and-file-viewer.md](design/0018-set-projection-and-file-viewer.md) §4, "Adjusting the energy weights". The last of those four steps is a production backfill, run on the **app-server host** after the carrying release is deployed:

```bash
# On the app-server host:
docker compose exec api uv run phaze backfill set-projection
```

The command is idempotent — it re-derives only missing `SetProfile` rows and rows whose `projection_version` is behind the code's current value, never the whole corpus, so re-running it costs nothing. It prints a report including files scanned/projected/skipped/failed and the wall-clock duration; record the derived rows/s and that wall-clock figure as a dated amendment under the ADR's §10, the same way prior version bumps were recorded.

## Historical: sidecar volume chown runbook (removed, fingerprint removal)

Prior revisions of this guide carried a one-time volume-ownership repair for the `audfprint`/
`panako` fingerprint sidecars (a uid-999-to-1000 mismatch on pre-`7b9adec` hosts). Both engines
and their sidecars were removed in full — 2026-07-28, fingerprint removal; see
[docs/design/0002-fingerprint-removal.md](design/0002-fingerprint-removal.md) for why — so the
runbook no longer applies to a current checkout and has been deleted from this guide. The live
`audfprint_data`/`panako_data` Docker volumes on any already-deployed file server are **not**
touched by this removal; their disposal is a separate, explicitly-approved operator step (see
`docs/runbook.md`, the fingerprint runtime dependency verification) because they are the only surviving evidence for the two
production outages the ADR cites.

## Monitoring & Health

- **API health endpoint:** `GET /health` returns `{"status":"ok"}` and checks database connectivity (`SELECT 1`). It requires Postgres to be reachable. Use it as the app-server liveness probe: `curl --cacert ./certs/phaze-ca.crt https://<app-server>:8000/health`.
- **Agent heartbeat / liveness:** **every** lane worker (`worker-analyze`/`worker-meta`/`worker-io`, all with `PHAZE_AGENT_HEARTBEAT=true`) runs an asyncio background task (every 30s — `phaze.tasks.heartbeat._heartbeat_loop`, gated by `PHAZE_AGENT_HEARTBEAT`) that POSTs to `/api/internal/agent/heartbeat` with `{agent_version, worker_pid, queue_depth, lane}`. It is launched in the worker `startup` hook and cancelled on `shutdown`, so it runs outside the SAQ job-dispatch pool and is never starved by long-running analysis jobs. Each beat carries its own lane tag and that lane's depth; the control plane keeps the per-lane breakdown and sums an honest all-lane `queue_depth`, while `last_seen_at` is inherently `max(last_seen)` across lanes. This replaced the former single-heartbeat convention: pinning liveness to `worker-analyze` alone meant one stalled process marked the whole agent DEAD and cost it work-routing rank (`select_active_agent` orders by `last_seen_at DESC`) while its other lanes were busy. Only the transitional `worker-drain` sets `PHAZE_AGENT_HEARTBEAT=false` — it is unlaned, and an untagged beat would wipe the per-lane breakdown (see [agent-queue-lanes.md](agent-queue-lanes.md)). The endpoint stamps `agents.last_seen_at` and persists the payload to the `agents.last_status` JSONB column. The `/admin/agents` page classifies each agent as alive/stale/dead/never/revoked from `last_seen_at` (thresholds: alive < 90s, dead >= 300s) and self-refreshes every 5s via HTMX.
- **Worker health:** `just check-worker-health` runs the SAQ `--check` against the controller worker; `just logs-worker` follows its logs.
- **Logging and optional telemetry:** services log to stdout/stderr (`docker compose logs -f <service>`). The cert-bootstrap banner additionally lands in `docker compose logs api` via `logger.warning()`. OpenTelemetry export is disabled when no OTLP endpoint is configured; set the standard `OTEL_EXPORTER_OTLP_*` variables to push metrics and traces to the operator-owned collector. `docker-compose.telemetry.example.yml` is a development illustration only, not part of the production topology. See [telemetry/exporter.md](telemetry/exporter.md).

## Filesystem-Isolation Smoke

To verify  (the app-server has no way to read or write music files), exec into the api container and try to read a file:

```bash
docker compose exec api ls -la /data/music
# Expected: ls: cannot access '/data/music': No such file or directory
```

Or trust the structural test that runs in CI:

```bash
uv run pytest tests/agents/deployment/ -v
```

The compose-parse tests assert that `docker-compose.yml` declares no `SCAN_PATH`, `MODELS_PATH`, or `OUTPUT_PATH` bind mounts on `api` or `worker` services — only `./certs/` is mounted on `api` (and that one is required for the cert bootstrap).

## CA Rotation (caution)

The CA + leaf cert generated in Step 1 is valid for 10 years (CA) / 2 years (leaf). If you ever need to rotate:

```bash
# On the app-server host:
rm -rf ./certs/                       # destructive — all current cert state is lost
docker compose restart api            # cert_bootstrap regenerates + prints the loud banner again
# Then repeat Step 2 (copy ./certs/phaze-ca.crt to every file server) and restart each agent.
```

Every file-server agent will fail to connect until you re-distribute the new `phaze-ca.crt`. The loud banner is the only safeguard — do not delete the certs directory casually.

> **Kubernetes burst path (v6.0).** The K8s one-shot Job does **not** bake the CA into its image — it mounts the public `phaze-ca.crt` from the operator-created `core/v1` Secret named by `[backends.kube].ca_secret_name` (default `phaze-internal-ca`) read-only at `/certs`. After regenerating the CA above, update that Secret in its configured namespace with the new public `phaze-ca.crt` (for the example namespace: `kubectl create secret generic phaze-internal-ca --namespace phaze --from-file=phaze-ca.crt=./certs/phaze-ca.crt --dry-run=client -o yaml | kubectl apply -f -`) and let in-flight Jobs re-submit — no Job-image rebuild. See [k8s-burst.md §6](k8s-burst.md) for the full runbook.

## Pinning the agent image for production

`PHAZE_IMAGE_TAG` has no default: `docker compose` refuses to start the agent stack until `.env` names a
published release. Pin the release the server runs:

```bash
# On the file-server host's .env:
PHAZE_IMAGE_TAG=2027.1.0
```

Then `just up-agent` pulls exactly that version. **The release must exist first.** Check it before you set it:

```bash
docker manifest inspect ghcr.io/simplicityguy/phaze:2027.1.0
```

It prints a JSON manifest when the release is published, and `manifest unknown` (exit 1) when it is not; then `up`
fails the same way. 2027.1.0 is the first release whose agents can run Execute: an agent on 2026.12.3 or older gets no
Execute work (see [Execute sends file moves only to agents that re-check each claim](#execute-sends-file-moves-only-to-agents-that-re-check-each-claim)). The `docker-publish.yml` workflow tags both `:latest` and `:<version>` on tagged releases. The pin MUST be a 3-part CalVer `YYYY.M.REVISION` value (for example, `2027.1.0`) matching a published release tag (version tags come from matching three-part tag pushes; `main` also publishes development images).

## Provisioning models

phaze never downloads models at runtime: the worker validates the set it is
given and refuses to start without it. On a host that has no copy, provision one explicitly
**before** `just up-agent`:

```bash
# On the file-server host BEFORE just up-agent:
just download-models models        # -> ./models, the default MODELS_PATH bind source
```

The MTG models it fetches are under a NonCommercial Creative Commons licence, not under phaze's
MIT licence; see [Third-party licences](../README.md#third-party-licences).

This runs `bash scripts/download-models.sh models` (the output directory is required; nothing
pulls ~3.1 GB by default). On a host that already holds the consolidated model directory, set
`MODELS_PATH` in `.env` to it instead and provision nothing.


## Production Checklist

Before shipping a file-server host to production:

- [] `POSTGRES_PASSWORD` set to a strong unique value — `docker compose` fails to parse without it; `DATABASE_URL` / `PHAZE_QUEUE_URL` updated to match
- [] `POSTGRES_BIND_IP` set to the app-server's private LAN IP — at the `127.0.0.1` default agents cannot reach the `PHAZE_QUEUE_URL` broker on `:5432` (never `0.0.0.0`, never the public IP)
- [] `REDIS_PASSWORD` set to a unique high-entropy value (>= 32 chars) — never the default
- [] `REDIS_BIND_IP` set to the app-server's private LAN IP (never `0.0.0.0`, never the public IP)
- [] `API_BIND_IP` set to the same LAN IP — at the `127.0.0.1` default no agent and no other machine reaches the API
- [] `PHAZE_API_TLS_SANS` lists every name and IP agents and browsers use for the app server — any other name gets `400`
- [] `PHAZE_AGENT_ENV=production` — enables the redis-password-required and https-required guards in `AgentSettings`
- [] `PHAZE_AGENT_TOKEN` generated via `secrets.token_urlsafe(32)`, not a placeholder
- [] `phaze-ca.crt` distributed via secure channel (scp over SSH, not email/chat)
- [] `phaze-ca.key` NEVER copied off the app-server host
- [] `PHAZE_IMAGE_TAG` set to the server's release (for example, `2026.12.3`); the compose file refuses to start without it
- [] `SCAN_PATH` points at the actual music library root (compose parse fails if unset)
- [] Production bring-up uses `just up` (base `docker-compose.yml` only) — the dev overlay `docker-compose.dev.yml` is opt-in via `just up-dev` and is no longer auto-merged, so it cannot bypass the cert-bootstrap entrypoint
- [] Filesystem-isolation smoke confirmed (see above) — `docker compose exec api ls /data/music` returns "No such file or directory"
- [] `/admin/agents` page shows **alive** status within ~60s of `just up-agent`

## See also

- `.env.example` — app-server environment template
- `.env.example.agent` — file-server agent environment template
- `docker-compose.yml` — app-server compose
- `docker-compose.agent.yml` — file-server agent compose
- `docker-compose.cloud-agent.yml` — OCI A1 cloud compute-agent compose (`just up-cloud-agent` / `down-cloud-agent`)
- `docker-compose.dev.yml` — dev-only overlay (live reload; `just up-dev`, explicit `-f`, never auto-merged)
- `backends.toml` — the cloud-backend registry (mounted at `PHAZE_BACKENDS_CONFIG_FILE`; absent ⇒ implicit local-only)
- [docs/cloud-burst.md](cloud-burst.md) — `kind=compute` agent deploy + runbook (deep-dive; config surface is `backends.toml`)
- [docs/k8s-burst.md](k8s-burst.md) — `kind=kueue` cluster deploy + runbook (deep-dive; config surface is `backends.toml`)
- [docs/configuration.md](configuration.md) — full environment-variable reference
- [docs/architecture.md](architecture.md) — system architecture overview
