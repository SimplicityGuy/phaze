# Operator Runbook — backend lanes, force-local revert & secrets

This is the day-to-day operator runbook for the multi-cloud backend registry (2026.7.1). It
covers the incident controls and read-outs an operator uses in the v7.0 console shell (`/` — the
legacy `GET /pipeline/` 302-redirects there):

- **[Force-local incident revert](#force-local-incident-revert)** — the master toggle that pins
  all analysis to local, live, with no redeploy.
- **[Reading the N lanes](#reading-the-n-lanes)** — how to read the registry-derived lane grid on
  the Analyze workspace (rank order, in-flight/cap, offline, Kueue admission).
- **[Spillover behavior](#spillover-behavior)** — how the tiered scheduler drains long files across
  backends by rank and cap.
- **[Per-backend `_FILE` secrets](#per-backend-_file-secrets)** — where backend credentials live and
  the one rule: never print a secret value.
- **[Stranded `active` SAQ jobs](#legacy-finite-timeout-active-saq-jobs)** — the
  `phaze queue status` guard, what its non-zero exit means, and how to clear a pre-existing backlog.
- **[Removing fingerprint-era data](#removing-fingerprint-era-data)** — a
  one-time, manual, post-deployment cleanup of the retired `audfprint`/Panako sidecars' on-host
  volumes and published images. Not part of routine operation.
- **[Back up before every apply](#back-up-before-every-apply)** — `just backup-db` before every
  Execute, because once a file moves its original path exists only in Postgres.
- **[Restore a backup](#restore-a-backup)** and **[After a restore](#after-a-restore)** —
  `just restore-db`, what it does with the backup's unfinished jobs, and what to check before
  executing anything again.
- **[One-time exhaustive-analysis re-enqueue backfill](#one-time-exhaustive-analysis-re-enqueue-backfill)**
  — a one-time, manual, post-deployment re-enqueue of every file whose prior analysis was capped
  under the pre-exhaustive pipeline. Not part of routine operation.

For the **config model** behind all of this — the `backends.toml` registry, the `[[backends]]` /
`[[buckets]]` schema, and the trivial `cloud_target`→`backends` mapping — see
[configuration.md → Backend registry](configuration.md#backend-registry-backendstoml) and
[configuration.md → Cloud target](configuration.md#cloud-target-removed). For standing
up a cloud target, see [cloud-burst.md](cloud-burst.md) (OCI A1 compute agent) and
[k8s-burst.md](k8s-burst.md) (Kueue cluster). For adding a **2nd+ compute agent**, cost-tiered
across mixed arm64/x86 hosts, see [multi-compute.md](multi-compute.md).

## Force-local incident revert

When a cloud backend misbehaves (a Kueue cluster is wedged, a compute agent is unreachable, or a
staging bucket is throwing errors) and you want **all** analysis to run on the local file server
**right now**, use the **force-local control** in the Config pane. It is the incident
"pull everything back to local" switch — reversible, one click, and **no redeploy**.

**Where it is.** The shell header carries a read-only status pill, seeded on **every** page (not just
Analyze), so the global incident control shows correct state everywhere:

| Pill state | Meaning |
|------------|---------|
| `CLOUD ROUTING` (neutral pill) | Normal operation — backends dispatch by rank across the registry (multi-backend routing active). |
| `FORCED LOCAL` (amber incident pill) | Engaged — all routing is pinned to local; no new cloud/Kueue dispatch happens. |

**Engaging it.** Open Config and use its force-local control to change `CLOUD ROUTING` → `FORCED LOCAL`. This writes a durable
`route_control` row (it survives a restart — the switch is state, not an env var) and takes effect
**live**, gating routing at two places at once:

- **The drain** — `stage_cloud_window` no-ops while forced, so no file is staged to S3 or pushed to
  a compute agent.
- **The duration router** — new long files (duration ≥ the route threshold) route to the **local**
  queue instead of being held for cloud.

![Force-local incident revert](diagrams/runbook-1.png)

[Open the interactive-size HTML](diagrams/runbook-1.html) · [Download SVG](diagrams/runbook-1.svg)

**Reverting it.** Use the same force-local control in Config again to toggle `FORCED LOCAL` → `CLOUD ROUTING`. You will see the
confirmation "Cloud routing restored — backends dispatch by rank." Normal rank-tiered dispatch
resumes on the next drain tick. Reverting is the **safe** direction — there is nothing destructive
about this toggle, so it is fine to flip it during an incident and flip it back once the backend
recovers.

> **Held-file note (read this before you engage it).** Engaging force-local does **not** yank work
> that is already in flight. Files **already held** in `AWAITING_CLOUD` when you engage force-local
> **stay held** — the drain no-ops, so it neither dispatches them nor spills them back to local. It
> is only **new** long files that route local while forced. Held files release and resume normal
> rank-tiered dispatch once you revert to `CLOUD ROUTING` (or, for a single file, once its backend
> comes back and the drain runs). If you need those held files analyzed **locally** during a long
> outage, that is a manual re-drive, not an automatic effect of the toggle.

This toggle replaces the old "set `PHAZE_CLOUD_TARGET=local` and restart the control plane" dance —
that flat selector was removed in backend registry migration (see
[configuration.md → Cloud target](configuration.md#cloud-target-removed)).

## Reading the N lanes

The **Analyze workspace** renders one **lane card per registry backend** — a `local` lane plus one
card for each `compute` and `kueue` backend you declared in `backends.toml`. The grid is the primary
signal for "where is analysis running and is any backend in trouble."

**Rank order = dispatch preference.** Cards render **rank ascending, left-to-right / top-to-bottom**
— the **lowest rank is the most-preferred (cheapest) backend and is used first**, so the **top-left
lane is what gets used first**. The implicit `local` backend sorts last (rank 99). Reading the grid
left-to-right is therefore reading the scheduler's dispatch order.

**Each lane card shows:**

| Element | What it tells you |
|---------|-------------------|
| Title `{glyph} {KIND · ID}` + `RANK {n}` caption | Which backend this is and its cost-tier rank (dispatch preference). |
| Capacity numeral `{in_flight}/{cap}` | How many analyses this backend is running vs its concurrency cap. The capacity bar fills to `in_flight / cap`. |
| `available` sub-label | The lane is up and taking work (e.g. `short sets < 90 min` for local, `long sets ≥ 90 min` for a compute lane). |
| `offline` word (amber) + greyed glyph | The lane's availability probe failed **for this poll only** — it is isolated and never stalls the rest of the grid. |
| Kueue admission caption `{quota_wait} waiting · {inadmissible} inadmissible` | For `kueue` lanes only: how many workloads are waiting on quota vs how many are **Inadmissible**. |

**Quota-wait vs Inadmissible (the Kueue distinction that matters).** On a Kueue lane the caption
separates two very different conditions:

- **`{n} waiting`** — workloads are queued behind cluster **quota** and will admit when capacity
  frees up. This is **healthy back-pressure**; do nothing.
- **`{n} inadmissible`** — one or more workloads are **Inadmissible**: Kueue is refusing to admit
  them because of an **operator/cluster misconfiguration** (a missing or mis-sized LocalQueue /
  ClusterQueue). This segment turns **amber** and is word-labelled as an alert when it is > 0. An
  Inadmissible workload **waits indefinitely without consuming the re-drive budget** — so it will
  not fail on its own; you have to fix the cluster. See
  [k8s-burst.md → Cluster-admin runbook](k8s-burst.md#cluster-admin-runbook) for the LocalQueue /
  ClusterQueue objects to check, and the `localqueues: get` RBAC verb the startup probe needs.

Every lane state is shown with a **word and a glyph**, never color alone — an `offline` lane says
"offline", an Inadmissible count is labelled "inadmissible" — so the grid is readable without relying
on hue.

**If the whole grid is unavailable** you will see `Lane status unavailable` with the note that lane
status could not be read this cycle; it refreshes on the next update. A single failing backend
degrades to that **one** lane rendering `offline`, never a page error.

## Spillover behavior

The tiered scheduler drains long files across the registry **by rank, then spills on cap**:

1. For each long file eligible for cloud analysis, the scheduler considers backends in **ascending
   rank** — cheapest/most-preferred first.
2. A backend is **eligible** only if it is **available** (its probe passed) and its **in-flight count
   is below its `cap`**.
3. If the top-ranked backend is **at `cap`** (its lane shows `{cap}/{cap}`), the file **spills** to
   the next eligible backend down the rank order. If an entire tier is full or offline, work
   continues spilling to the next tier — and ultimately the `local` backend (rank 99) can be the
   final catch.
4. A backend that goes **offline** is simply skipped for that drain tick; its would-be work spills to
   the next eligible lane, and it re-enters the rotation automatically when its probe recovers.

**The full→local spill is staleness-gated; the offline→local spill is not.** The final catch to
`local` is **not** unconditional — the two ways a tier can be unusable are treated differently
(`services/backend_selection.py`):

- **Every non-local backend is `offline`** (probe failed) → `local` becomes eligible **immediately**;
  the file spills to local on that same drain tick.
- **Higher-rank backends are online but `FULL`** (`in_flight` at `cap`) → `local` is eligible **only
  after** the file has waited in `AWAITING_CLOUD` past `cloud_spill_to_local_after_seconds`
  (`PHAZE_CLOUD_SPILL_TO_LOCAL_AFTER_SECONDS`, default **900 s / 15 min**). Until that threshold the
  file **stays held** rather than spilling to slow local — this absorbs a transient full window so
  short cap spikes do not dump long sets onto the local file server. Once the wait elapses (or the
  file exhausts its cloud attempt budget), local becomes eligible and it spills.

Reading this off the grid: when you see the top-left lane sitting at `{cap}/{cap}` and the next lane
picking up new in-flight work, that is spillover working as designed — not a fault. If **every** cloud
tier is at cap and files are **not** yet spilling to `local`, that is the staleness gate holding them
for the 15-minute window, not a stall. Persistent spillover all the way to `local` for **long** files
usually means every cloud tier is either offline or has been at cap past the threshold; check the
offline lanes and any Inadmissible Kueue caption.

![Spillover behavior](diagrams/runbook-2.png)

[Open the interactive-size HTML](diagrams/runbook-2.html) · [Download SVG](diagrams/runbook-2.svg)

While **force-local** is engaged, none of this runs — the drain no-ops and new long files route
straight to local (see [Force-local incident revert](#force-local-incident-revert)).

## "The cloud lane is not draining" warning

A held file is deliberately silent: the drain must not touch the parked row, because its `updated_at`
**is** the staleness clock the spill gate above reads. That silence once hid a full day of starvation —
a lane logging `staged: 0, skipped: 3` every 5 min while a cloud backend sat idle with free capacity.

So the drain now escalates. When **three consecutive ticks** (~15 min) hold **100%** of every candidate
they examined, it logs at WARNING:

```
stage_cloud_window: every candidate held on consecutive ticks -- the cloud lane is not draining
    consecutive_all_held_ticks=3 hold_reasons={'cloud_attempts_exhausted': 14}
    candidates_scanned=14 free_slots=3
```

`hold_reasons` is the actionable part — each names which selection filter rejected the candidates:

| Reason | Means | What to do |
|---|---|---|
| `cloud_attempts_exhausted` | These files spent their cloud budget (`cloud_submit_max_attempts`), so they can only route **local** — and local has no free slot. | **Act.** An attempt counter only grows, so this never clears on its own. Give the local backend headroom (raise its `cap`, or let its in-flight work finish), or investigate why those files kept failing their cloud submits. **Read `cloud_job.node_loss_redrives` first** — it tells you *which* budget ran out. `> 0` means the pod kept dying **with its node**, not that the analysis kept failing: the file is a burst-node killer and the local route is deliberate, so look at the node's kernel journal rather than at the file's analyze logs. `= 0` is the ordinary case — the submits themselves kept failing. |
| `local_spill_not_reached` | Cloud is online but full, and the files have not yet waited out `cloud_spill_to_local_after_seconds`. | **Wait.** This is the staleness gate working; it clears itself when the clock elapses. |
| `no_free_slots` | Every backend is offline or at cap. | Check the lane grid and the offline probes — this is fleet-wide saturation, not a per-file problem. |

The routine per-tick INFO line carries the same `hold_reasons` plus `candidates_scanned`, so you can read
the same breakdown without waiting for the warning.

**Note that holds no longer block the queue.** The drain walks *past* unroutable candidates (paging up to
500 rows per tick) and stages routable work from behind them in the same tick, so a run of permanently
held files slows the lane but does not stop it. A lane that is genuinely stuck — the warning firing tick
after tick — means the unroutable run is longer than the per-tick scan budget, and the table above is how
you clear it.

## Per-backend `_FILE` secrets

Backend credentials follow the same **`_FILE` secret convention** used elsewhere in Phaze — the
secret value lives in a file (a Docker/Swarm secret, a Kubernetes secret mount, or a SOPS-decrypted
file), and the config points at the **path**, never the value.

- **Per-backend secrets live inline in `backends.toml`.** Each `kueue` backend's kubeconfig / SA
  token and each staging bucket's S3 access-key / secret-key are inline **`*_file` pointers** inside
  the registry (e.g. a bucket's `access_key_id_file` / `secret_access_key_file`, a Kueue backend's
  `kubeconfig_file` / `sa_token_file`). They are resolved by the shared secret-file helper and are
  **control-plane only** — they are never sent to the file-server agent or the Kueue pod.
- **Control-plane env secrets** (the LLM API keys and the `database_url` / `redis_url` / `queue_url`
  DSNs) still use the env `<VAR>_FILE` form (e.g. `ANTHROPIC_API_KEY_FILE`,
  `PHAZE_QUEUE_URL_FILE`).

For the exact field list, the `_FILE` resolution semantics (precedence, newline-stripping, fail-fast
on a missing file), and which fields are secret-bearing, see
[configuration.md → Secrets via files](configuration.md#secrets-via-files-_file-convention) and
[configuration.md → Backend registry](configuration.md#backend-registry-backendstoml). This runbook
does **not** restate the field table.

> **The one rule: never print a secret value.** When capturing logs, filing an incident note, or
> pasting a config into a ticket, reference a credential **by its field/pointer name only** (e.g.
> "`secret_access_key_file` for bucket `staging-a`") — never the token, key, or DSN value itself.
> Phaze masks `SecretStr` fields in logs and reprs and logs the resolved registry as a secret-free
> `{id, kind, rank, cap}` projection at boot; keep that discipline in everything you write down.

## Legacy finite-timeout `active` SAQ jobs

### What the alarm means

SAQ's `_enqueue` upsert only overwrites a conflicting key whose status is in
`('aborted','complete','failed')`. `'active'` is not in that list, so **any** `saq_jobs` row left in
`status='active'` holds its deterministic key permanently. In the incident population that key was
`process_file:<file_id>`, and every
re-enqueue of that file — including via the Recover button and the recovery CLI — silently returns
`None`. Rows get left there routinely: `PostgresQueue._dequeue` marks rows `active` in bulk and
buffers them in an in-process `asyncio.Queue`, so a restart, deploy, OOM or kill abandons every
buffered row with nothing alive to finalize it. SAQ's sweeper is the nominal remedy and does not keep
up (it waits on each abort serially); on 2026-07-31 this had reached 2,413 rows on one analyze queue,
keying 2,411 files that had never been analyzed.

That incident population used the retired finite `process_file` timeout. Current `process_file`
jobs are pinned at `timeout=0`, carry a heartbeat derived as `2 × analysis_stall_timeout_sec`, and
use `retries=2`. An explicit zero timeout means unbounded in SAQ, so current rows are excluded from
the generic `active` and `aborting` reapers and from the `stranded` count below; SAQ's heartbeat
sweep owns their automatic liveness. This section therefore applies to other finite-timeout jobs and
to legacy `process_file` rows whose serialized policy predates exhaustive analysis. For a current
heartbeat-owned row reported as `blocked`, use the manual remediation in the exhaustive-analysis
backfill section below.

Read the queue:

```bash
docker compose exec api uv run phaze queue status --queue phaze-agent-<agent>-analyze
```

> **`uv run` is required, not optional.** Every `phaze <subcommand>` example in
> this runbook runs inside the `api` (or `worker`) container via `docker compose exec`, and
> needs the `uv run` prefix: the container's `CMD` is `uv run uvicorn ...`, i.e. the project
> resolves through uv's environment rather than an installed system Python, so a bare
> `docker compose exec api phaze ...` fails with `executable file not found in $PATH`
> (verified against a deployed container, image `2026.8.4`, 2026-08-17). The Dockerfile also
> now puts the venv's `bin/` on `PATH`  so the bare form works too if you type it
> from memory; `uv run` is kept in this runbook anyway because it is correct independent of
> that `PATH` env change.

`stranded` is the count of finite-timeout rows past their own job timeout plus `PHAZE_ACTIVE_REAP_SLACK_SECONDS`
— exactly what `reap_stranded_active_jobs` will delete on its next minute tick. The command **exits
1** when that count exceeds the lane's concurrency, which cannot happen in healthy operation: the lane
runs at most `concurrency` jobs at once, so anything above that is abandoned claims. Run it from a
monitor. Exit 1 is the alarm; a degraded read (unreadable `saq_jobs`) still exits 0, because a missing
measurement is not a detected incident.

### Steady state: nothing to do

The controller runs `reap_stranded_active_jobs` every minute. It DELETEs each stranded row — releasing
the key — and deliberately leaves the file's `scheduling_ledger` row alone. That row is the **recovery
source**, not a second block: `recover_orphaned_work` re-drives `ledger MINUS live-saq_jobs-keys MINUS
domain-completed`, so freeing the key is precisely what turns the ledger row from invisible into an
orphan the next recovery pass replays. Even when that row stores the retired 7200s timeout,
`apply_project_job_defaults` repins the replay to the current `timeout=0`, derived heartbeat, and
`retries=2` policy before it reaches the broker. **Never delete the `scheduling_ledger` rows** as part of a manual cleanup: doing so
destroys the only durable record that the file was ever scheduled, and no path will ever pick it up
again.

### Clearing a pre-existing backlog

A backlog that accumulated before this cron existed drains on its own, but the re-drive is gated, so
it needs one operator action. After deploying:

1. Confirm the reaper is running and the count is falling:

   ```bash
   docker compose exec api uv run phaze queue status --queue phaze-agent-<agent>-analyze   # watch `stranded` drop toward 0
   docker compose logs worker | grep "stranded 'active' jobs reaped"
   ```

   (`worker` — not `controller`, which is not a compose service name; `docker-compose.yml`'s
   `worker` service is the one that runs `PHAZE_ROLE=control`, i.e. the controller role.
   the container uv invocation fix.)

   The log line names every released key, so it is also the record of which files were unblocked.

2. Once `stranded` reaches 0, re-drive the freed files. `recover_orphaned_work`'s automatic pass is
   gated on the queue being empty (a genuine queue-loss), which a busy deployment is not — so use the
   **Recover** button in the Analyze workspace, which calls the same function with `force=True`. That
   bypasses only the no-op detect gate; the per-item deterministic-key dedup still applies, so a
   forced reconcile over a live queue cannot double the queue.

3. Verify the files re-entered the pending set — the Analyze stage card's pending/orphan counts should
   move by the number of keys the reaper logged, and `phaze queue status` should show the lane running
   again.

If `stranded` does **not** fall, the finite-timeout rows are still inside their own timeout window.
A legacy `process_file` row carrying the retired 7200s policy is not eligible until 7200s +
`PHAZE_ACTIVE_REAP_SLACK_SECONDS` after its `started`. That bound is per-row and deliberate — it is
what keeps the reaper from deleting the broker row of a job a worker is still executing. Wait it out
rather than lowering the slack. A current `timeout=0` `process_file` row never appears in this count;
inspect its heartbeat state and follow the `blocked` remediation below instead.

<a id="removing-fingerprint-era-data-phaze-0jpe"></a>

## Removing fingerprint-era data

> **Manual, operator-approved, post-deployment only.** Nothing in this section is automated and
> no agent runs it. It is a one-time cleanup to perform **after** the fingerprint-removal epic
>  has been deployed to the file server and application server and confirmed
> healthy — not before, and not as part of that deployment. Until you have verified the new
> images are running cleanly, leave everything below in place.

**Why this waits for an explicit go.** The on-host `audfprint_data`/`panako_data` Docker volumes
and the historical `fingerprint_results` investigation records are the **only surviving
evidence** for two things this repo needed to make its removal decision: the two production
outages (the audfprint outage investigation's zero-byte audfprint database, the Panako storage investigation's Panako silently storing 19
of 11,411 files), and the capacity measurements in
[docs/design/0002-fingerprint-removal.md](design/0002-fingerprint-removal.md) that the deferred
spike molecule a future fingerprint capacity review depends on if fingerprinting is ever reconsidered. Deleting this data
early destroys evidence that cannot be reconstructed. Do not delete it as a matter of tidiness —
delete it only once you, the operator, have decided it is no longer needed.

### 1. Remove the on-host `audfprint_data` / `panako_data` volumes

On the file-server host, **after** confirming the redeployed agent stack (no `audfprint`/`panako`
sidecar services left in `docker-compose.agent.yml`) has been running healthily for a while:

```bash
docker volume ls | grep -E 'audfprint_data|panako_data'   # confirm exactly what's there first
docker volume rm audfprint_data panako_data                # or the compose-project-prefixed names
                                                            # docker volume ls actually reports
```

This is destructive and irreversible. If you have any doubt about whether the outage
investigation or a future a future fingerprint capacity review capacity re-check might still need this data, **do not run
it** — keep the volumes until you are certain.

### 2. Prune the published sidecar images

The CI matrix that built and published `ghcr.io/simplicityguy/phaze/audfprint` and
`ghcr.io/simplicityguy/phaze/panako` was removed along with the sidecars themselves (fingerprint removal,
infra removal). Existing tags already pushed to GHCR are not deleted automatically. Once you no
longer need them for rollback or forensics:

1. In the repository's GitHub Packages UI (or via `gh api`/the GHCR API), list the tags under
   each of `ghcr.io/simplicityguy/phaze/audfprint` and `ghcr.io/simplicityguy/phaze/panako`.
2. Delete the tags/versions, then delete the now-empty packages if GHCR does not do so
   automatically. There is no `just` recipe for this — it is a registry-console action, not a
   repo operation.
3. Keep at least the last known-good tag of each until you are confident you will not need to
   stand up the sidecars again for a comparison or a rollback.

### 3. Historical `tracklists.source = 'fingerprint'` rows — purged by the migration

Migration `046_drop_fingerprint_schema.py` **purges** `Tracklist` rows with `source = 'fingerprint'`
(the historical output of the retired audio-fingerprint scan path, `scan_live_set`), together with
their `tracklist_versions`, `tracklist_tracks`, and any `discogs_links` attached to those tracks.
**There is nothing for an operator to do here** — it happens automatically when `046` runs.

Two things worth knowing if you are reviewing that migration or debugging a restore:

- **The delete runs child-first, and has to.** No foreign key in the chain
  (`discogs_links` → `tracklist_tracks` → `tracklist_versions` → `tracklists`) declares
  `ON DELETE CASCADE`; they are all `NO ACTION`. A bare `DELETE FROM tracklists WHERE
  source = 'fingerprint'` raises a foreign-key violation in exactly the environments that still
  hold rows. The migration issues four statements leaf-to-root for that reason, each re-deriving
  its own scope from `tracklists.source` so the sequence is idempotent.
- **In production this is a no-op.** Measured 2026-07-29: `tracklists` held **0 rows of any
  source**, and `tracklist_versions` / `tracklist_tracks` were empty too — consistent with both
  engines having been dead for weeks before removal. The purge is written defensively for a
  restored backup or a developer database predating the outage, where the rows *can* exist and
  the ordering *does* matter.

Note this reverses the migration's original recorded decision to leave the rows in place; that
earlier reasoning (they are inert — the tracklist source allowlist permanently excludes them
from any re-read, and operator-triggered tracklist refresh carried that allowlist into the on-demand `refresh_tracklists`)
still holds on the facts. The operator's call was that a
tracklist attributed to a retired engine is not worth keeping as a record.

## COMPANION archive rollout

The one-time archive rollout is complete, with operational evidence recorded on the companion archive rollout:
25,866 files were scanned, producing 14,438 companion rows and 19,983 companion links. The scan
also found 760 unmatched/orphan companion files and skipped them according to the documented
same-directory media-sibling policy. This record intentionally contains aggregate counts only;
archive filenames and paths remain outside tracked content.

## One-time exhaustive-analysis re-enqueue backfill

> **Manual, operator-run, post-deployment only.** This is a one-time archive backfill, not an
> automated step in any deploy pipeline. Run it once after the ordering below has completed;
> re-running it later (e.g. after fixing a failed file) is safe and picks up whatever is still
> incomplete.

The exhaustive-analysis decision (ADR-0007 (windowed analysis) section 7, implemented by exhaustive analysis) removed the
fine/coarse window caps: every file now gets every natural window of both tiers analyzed, not a
strided subset. Files analyzed **before** that change have a partial analysis on record — every
concert set past roughly 30/90 minutes was capped, not fully covered. This backfill re-enqueues
exactly those files for a full re-analysis under the new, uncapped pipeline.

`phaze backfill reenqueue-incomplete-analyses` (a `phaze.cli` command, alongside `agents add` /
`queue status`) is the operator entry point; the selection query, the NULL-legacy-row decision, the
already-executed/moved exclusion, the duration-based cloud routing, and the enqueue/classify loop
all live in `phaze.services.reanalysis_backfill` (see that module's docstring for the full
rationale). It is a `phaze.cli` command rather than a bare `scripts/` file specifically so it ships
in the deployed `api` image: the Dockerfile's `COPY src/ src/` brings `src/phaze/cli/` along, but
`scripts/` is never `COPY`ed at all — a bare script here would exist in the repo and NOWHERE the
operator can actually run it. This section is the five-step deployment ordering that makes the
command safe to run — it is a hard dependency, not just a suggestion: the command's selection
deliberately never references the `analysis.sampled` column, because by the time it can run, that
column is guaranteed to already be gone.

### 1. Merge to main

Merge the exhaustive-analysis implementation and this backfill to `main` together. The
implementation removes the window caps and ships migration `060_drop_analysis_sampled.py`; the
backfill depends on that migration. This ordering makes step 3 below safe.

### 2. Cut a release and build/deploy images

The CI `docker-publish` workflow (`.github/workflows/docker-publish.yml`, called from `ci.yml`)
already builds and pushes the application-server image on every push to `main` — no separate
manual build step is required. Pull the new tag and redeploy both compose stacks (Docker Compose
on the home server): the application server (`docker-compose.yml`) and every file server
(`docker-compose.agent.yml`). See [deployment.md](deployment.md) for the full compose topology and
rollout mechanics.

### 3. Startup migration runs BEFORE any operator action is possible

The deployed `api` service runs `alembic upgrade head` at process startup
(`phaze.database.run_migrations`, called from `main.py`'s FastAPI lifespan, gated by
`PHAZE_AUTO_MIGRATE` — on by default). This is what drops `analysis.sampled`
(migration `060`). With `PHAZE_AUTO_MIGRATE=true`, startup applies that migration before serving requests. If automatic migration is disabled, the operator must apply and verify the schema explicitly before running the backfill. This is why `reanalysis_backfill`'s selection query is windows-columns-only and never references
`sampled`: reading a dropped column would be a hard runtime error, not a style problem, at this
point in the sequence.

Confirm the migration applied before proceeding:

```bash
docker compose logs api | grep "schema at head"
```

### 4. Run the one-time command

From the `api` (or `worker` — both build from the same `Dockerfile`, both have `DATABASE_URL` /
`PHAZE_QUEUE_URL` / `PHAZE_REDIS_URL` wired) container:

```bash
docker compose exec api uv run phaze backfill reenqueue-incomplete-analyses
```

> `uv run` is required here, not optional — see the container uv invocation note under
> ["Stranded `active` SAQ jobs"](#legacy-finite-timeout-active-saq-jobs) above for why.

The command prints, in order: the count of legacy rows from before bounded-window analysis it is deliberately leaving
alone (all four windows columns NULL — see the module docstring for why), the count of
incomplete-coverage files it is deliberately leaving alone because they have already been
executed/moved by the approval workflow (re-analysis at their recorded `original_path` would fail —
see the module docstring's "already-executed/moved decision"), one line per routed file
(`<file_id>  <outcome>  <original_path>`, flushed to stdout as each outcome happens so a partial run
still leaves a readable audit trail), and a final summary tally. `<outcome>` is one of:

| Outcome | Meaning |
|---|---|
| `queued` | A fresh `process_file` job was enqueued locally. |
| `in_flight` | The deterministic key is already held by a live job (a prior run, or a concurrent trigger); nothing new was enqueued. |
| `awaiting_cloud` | The file is long enough to route to cloud analysis (duration ≥ `PHAZE_CLOUD_ROUTE_THRESHOLD_SEC`, cloud enabled, not force-localed) and was **held** for the bounded cloud drain — never enqueued locally (CLOUDROUTE-02: a held long file is never silently analyzed locally). |
| `in_cloud_pipeline` | The file already carries an active `cloud_job` row; skipped without being routed again (the same double-dispatch guard the dashboard's pending-set query applies). |
| `blocked` | The deterministic key is held by a DEAD job (`aborting`/`failed`/`aborted`, or a stale claimed row) — see **"blocked" remediation** below. |
| `unknown` | The key collided but the diagnostic collision-classification probe itself failed; the file was **not** enqueued, but whether it is genuinely in-flight or blocked could not be determined this run. Safe to just re-run the command. |
| `enqueue_error` | The enqueue call itself raised (a transient broker/pool error); unknown whether a job now exists for this file. Safe to just re-run the command. |
| `no_active_agent` | The file's owning fileserver agent was offline at run time; never rerouted to a different agent. |

Local candidates are enqueued **at once** — the backfill has no throttling/batching (2026-08-11) — and drain under the existing lane concurrency caps over the following days;
held long files drain under the existing `stage_cloud_window` bounded window.

Exit code: **0** when there was genuinely nothing to do (no incomplete-coverage candidates) or at
least one file made real progress (`queued` / `in_flight` / `awaiting_cloud` / `in_cloud_pipeline`).
**Non-zero** when candidates existed but NONE of them could be productively routed — e.g. every
owning agent was offline. Treat a non-zero exit from a monitor as worth investigating; a zero exit
needs no operator action.

#### "blocked" remediation

`process_file` runs `timeout=0` (ADR-0007 (windowed analysis) section 8 / exhaustive analysis) — SAQ treats `timeout=0` as
unbounded, so a `process_file` row stuck in `status='aborting'` or stranded `status='active'` is
**excluded** from both automatic key reapers (`aborting_reaper` / `active_reaper`, both built on
the shared `timeout <> 0` guard in `tasks/_saq_reap.py`) and will **not** self-heal on any timer.
Manual remediation vacates the key so a later enqueue can insert it. **First prove worker quiescence:** stop the owning worker through its normal shutdown, verify the process is gone and cannot finalize or report this job, and ensure no other worker has the task buffered. An old timestamp or stale heartbeat alone does not prove this. Inspect the exact key and scheduling intent before deletion; leave workers stopped until the remediation completes. Then, for that verified stranded key only:

```bash
docker compose exec postgres psql -U phaze -d phaze -c \
  "DELETE FROM saq_jobs WHERE key = 'process_file:<file-id>' AND status IN ('aborting', 'active', 'failed', 'aborted');"
```

**Never delete the matching `scheduling_ledger` row** — that is the durable "this file was
scheduled" fact `recover_orphaned_work` replays from; deleting it (rather than just the `saq_jobs`
row above) destroys the only record that the file was ever owed work. After clearing the key,
re-run `phaze backfill reenqueue-incomplete-analyses` — the selection re-derives from the current
`analysis` rows, so it is safe to run over an unrelated backlog too, and the now-vacated key lets
this file re-queue cleanly.

### 5. Watch the drain

There is no dedicated dashboard for this backfill specifically; use the standard Analyze workspace
lane cards and `phaze queue status --queue phaze-agent-<agent>-analyze` (see "Stranded `active` SAQ
jobs" above for reading that output) to watch the `analyze` lane work through the queued jobs, and
the Awaiting-cloud card / `phaze queue status` for held long files. A file re-analyzed through this
path ends with `fine_windows_analyzed == fine_windows_total` and `coarse_windows_analyzed ==
coarse_windows_total` on its `analysis` row once its job completes — the stale historical gap heals
organically, row by row, as each re-run finishes; nothing zeroes the columns by hand.

If the run reports any `no_active_agent` outcomes, no file server was reachable for those files'
owning agent at run time. Bring that agent back online and re-run the command — it is idempotent
(the selection re-derives from the current `analysis` rows, and SAQ's deterministic-key dedup makes
a repeat enqueue of an already-queued file a clean no-op reported as `in_flight`) — no manual
bookkeeping is needed to avoid double-enqueuing.

## Re-analysing completed analyses (`backfill reanalyze-completed`)

`phaze backfill reanalyze-completed` re-enqueues analyses that have already **finished**. Nothing
else in phaze does that: `reenqueue-incomplete-analyses` (above) selects only files whose coverage is
incomplete, the Retry buttons select only failed files, and Run Analysis selects only files with no
analysis. It is the producer for the archive-wide re-analysis; the selection and routing logic lives in
`phaze.services.reanalysis_backfill`.

It is a `phaze.cli` command run by hand from the `api` container, like the backfill above:

```bash
docker compose exec api uv run phaze backfill reanalyze-completed --cutoff <ts> [--limit <n>] [--file-id <id> ...] [--apply]
```

Run `docker compose exec api uv run phaze backfill reanalyze-completed --help` for the flag summary.

### Cutoff

`--cutoff` is required and must be a timezone-aware ISO-8601 timestamp, normally the **start of the
run**, for example `2026-12-01T00:00:00+00:00`. The cutoff is what makes the command safe to re-run:
a file re-analysed after the cutoff is no longer selected, even when it legitimately stores no
embedding. Use the same cutoff for every re-run of the same operation; a new cutoff selects the
files again.

### What gets selected: bucket A and bucket B

Both buckets require the file to be present (not missing), of an analyzable music or video type, not
yet applied or moved (an executed proposal leaves its `original_path` unusable), and not skipped for
the analyze stage.

- **Bucket A**: analysis completed **before the cutoff** and **no** `analysis_embedding` row. These
  were analysed by a build that stored no embeddings, sub-windows or beat grid.
- **Bucket B**: analysis failed **before the cutoff** with the child-died error, "... without a
  result". Other failures are out of scope for this command.

A file with a **live** cloud job (`awaiting`, `uploading`, `uploaded`, `submitted` or `running`) or a
live `process_file` job is not enqueued again. The dry run counts these separately (see the output
below). A finished `succeeded` or `failed` cloud job is not live and does not block the file.

### Routing and priority

Every selected file that is not live is routed by the **live** `cloud_route_threshold_sec` setting.
The code default is 5400 seconds (90 minutes). The dry run prints the value in effect in its
`routing:` line, so read that line rather than this page.

- **At or above the threshold**, and cloud analysis is enabled and not forced local: the file is
  **held for the cloud drain**. The hold replaces any terminal `cloud_job` row for that file. The
  file then enters the drain CUE band first, then FIFO by `files.created_at`, like every other held
  file.
- **Under the threshold, or with no duration**, or with cloud analysis disabled or forced local: the
  file is **enqueued on the owning file server's analyze lane** at a **lower priority than every
  first-pass job** on that lane. Priority is offset by 1000 (`REANALYSIS_PRIORITY_OFFSET`), so a
  first-pass file that is queued arrives first.

The lower priority also holds when orphan recovery re-drives a lost re-analysis job, and when the cloud
drain spills a held re-analysis to the local lane. `phaze backfill reset-cloud-attempts` treats a
re-analysis hold as unfinished work: only a completion or failure at or after the hold excludes a row.

### Dry run and sample

Without `--apply` the command runs in a **read-only** transaction and writes nothing. It prints the
cutoff, then one line per bucket, a total line and the routing line, then `DRY RUN: nothing written`.
Each bucket line shows the count for every route: `local`, `cloud`, `in_cloud_pipeline` (live cloud
job, skipped), and `live_job` (live `process_file` job, skipped).

```bash
docker compose exec api uv run phaze backfill reanalyze-completed --cutoff <ts>
```

To run a sample, restrict the selection before any routing:

- `--limit <n>` keeps the first `n` selected files **ordered by file id**. It is not random, so the
  same cutoff and `--limit` always select the same files.
- `--file-id <id>` restricts the selection to that file. It is repeatable. A listed file that is in
  neither bucket is silently not selected.

Both are applied before routing, so a sample's dry run and its `--apply` run see the same files:

```bash
docker compose exec api uv run phaze backfill reanalyze-completed --cutoff <ts> --limit <n>
docker compose exec api uv run phaze backfill reanalyze-completed --cutoff <ts> --limit <n> --apply
```

### Applying

`--apply` holds the long files and enqueues the rest. The command prints the cutoff line, then one
line per file as its outcome is decided, then the same per-bucket and routing lines as the dry run,
then a summary:

```
cutoff: <ts>
  <file-id>  <bucket>  <outcome>  <original_path>
bucket A (...): ...
...
summary: A:queued=<n> B:in_flight=<n> ...
```

The outcome labels are `queued`, `in_flight` (a live job from an earlier run already holds the key),
`awaiting_cloud` (held for the drain), `in_cloud_pipeline` and `live_job` (skipped as live), `blocked`
(a dead job holds the deterministic key; see
["blocked" remediation](#blocked-remediation) above), `unknown` (the key collided and could not be
classified), `enqueue_error`, `no_active_agent` (the owning file server is offline; the file is not
rerouted), and `vanished` (the file was deleted while being held).

Exit status is `0` when the selection was empty or at least one file was productively routed
(`queued`, `in_flight`, `awaiting_cloud`, `in_cloud_pipeline` or `live_job`). It is `1` only when
candidates existed and none could be routed, for example when every owning agent was offline. A
`1` needs attention; a `0` can still hide per-file `blocked` or `no_active_agent` lines, so read the
summary.

Measured on 2026-11-30 for the archive re-analysis: 24,867 bucket-A files and 236 bucket-B files.
Run the dry run again for current counts before applying.

### Re-running

Re-running with the **same cutoff** is idempotent. SAQ's deterministic job key makes a repeat enqueue
of a live job a no-op reported as `in_flight`. A held file reads `in_cloud_pipeline`. A job lost to a
restart is re-driven by orphan recovery (`recover_orphaned_work`), which judges completion per attempt,
so an old completion does not satisfy a newer, lost re-analysis. The re-driven job keeps the
lower re-analysis priority. Bucket B keeps its `failed_at` and `error_message` until the re-run either succeeds (the analysis
write clears them) or fails again.

Progress is visible in the dry run too. Once a file's re-run completes after the cutoff, it leaves
bucket A (or B), so the same dry run's counts go down.

### Watching progress

- The `--apply` output lists each file's outcome as it happens, so an interrupted run still leaves an
  audit trail.
- Watch the `analyze` lane cards in the Analyze workspace and `phaze queue status --queue
  phaze-agent-<agent>-analyze` (see "Stranded `active` SAQ jobs" above for reading that output).
- Watch the Awaiting-cloud card and `phaze queue status` for held long files.
- Re-run the dry run with the same cutoff to see the remaining bucket counts.

### Cancelling

`--cancel` aborts a run. It is a mode of the same command, it replaces `--cutoff`, and like the run it
is a **dry run unless `--apply`** is given. It always covers all re-analysis work: `--limit` and
`--file-id` are refused with it (exit `2`).

```bash
docker compose exec api uv run phaze backfill reanalyze-completed --cancel
docker compose exec api uv run phaze backfill reanalyze-completed --cancel --apply
```

Stop any `--apply` run of the producer first, or it keeps adding work.

The dry run reads in a read-only transaction and prints two lines; `--apply` prints them again, then
what it removed:

```
to remove: queued_jobs=<n> lost_obligations=<n> cloud_holds=<n>
left running: active_jobs=<n> holds_under_active_job=<n> cloud_in_flight=<n>
removed: queued_jobs=<n> ledger_rows=<n> cloud_holds=<n> busy_skipped=<n>
```

**What it removes**

- `queued_jobs`: queued `process_file` jobs marked as re-analysis, paused (parked) ones included, with
  their scheduling-ledger rows.
- `lost_obligations`: ledger rows marked as re-analysis whose job is already gone. Without this,
  orphan recovery would re-enqueue them after the abort.
- `cloud_holds`: `awaiting` cloud rows over an analysis that is **older than the hold** and fits
  bucket A or bucket B. This includes a re-analysis that spilled to the local lane and is still
  queued.

`ledger_rows` counts the ledger rows of both of the first two kinds. First-pass jobs, first-pass
ledger rows and first-pass holds are not touched. Analyses that already completed keep their results,
and a bucket-B file keeps its failure marker.

**What it leaves running**

A job that is already `active` (`active_jobs`, and `holds_under_active_job` for the hold row under a
running spilled job) and a cloud chain that is uploading, submitted or running (`cloud_in_flight`) are
not interrupted. Their results are written as usual. A SAQ retry can queue such a job again, and a
failed cloud attempt can spill back to a hold, so **run `--cancel` again** once the running work has
settled, until the dry run shows zero everywhere.

Exit status is `0`, or `1` when `busy_skipped` is above zero: something held those files' analysis
lock at that moment, so run it again.

**Limits**

- A hold that `reenqueue-incomplete-analyses` wrote over a file that also fits bucket A or B looks the
  same as a hold from this command and is released with it. If such a file has spilled to the local
  lane, its job carries the re-analysis mark and is removed too.
- A job that was **already lost** before the release with `--cancel` was deployed has no mark on its
  ledger row, so it cannot be told from a first pass and is left for orphan recovery.
- A compute-agent lane's post-push `process_file` job does not carry the mark, so `--cancel` does not
  remove it. Kueue chains are covered by `cloud_in_flight`.

Running the producer again with the same cutoff selects the cancelled files again.

## Local companion text and import backfill

After deploying migration `087` and updated controller/agent workers, inspect all eligible sources
with `uv run phaze backfill companion-import`. This default is read-only and reports counts across
every inventory page. Use `--apply --agent <agent-id>` to start a durable per-agent run;
`--run <run-id>` shows progress and `--run <run-id> --apply` resumes it. Importing creates source
candidates and preserves reviewed selections. It does not apply tags or move files.

See [the companion import implementation notes](design/companion-import-backfill-implementation.md)
for deployment order, outcome meanings, retry behavior and the separate acquisition attempt history.

## COMPANION archive-backfill proposal decision

The 2026-09-14 post-backfill production measurement found zero existing rename proposals. The
operator approved scope **none**: do not regenerate proposals; future first-pass proposal
generation will read the newly associated COMPANION context through the normal pipeline.

## Junk-review rows stuck in executing

`PhazeJunkReviewExecutionStuck` is a triage warning, not proof that a move failed. No timer resets
these rows. First inspect the owning agent's meta worker, quarantine result and matching
`quarantine_companion:<review-id>` job; a job that is active or may still report must finish before
any reset. Confirm the actual source/quarantine destination on that agent, including an ambiguous
move whose callback was lost. Do not replay a move blindly or reset a successfully moved file.

**Recover needs a surviving ledger row.** If the matching `scheduling_ledger` entry exists and no
live job holds its key, the admin **Recover** action replays that payload to its recorded owner.
Bring that agent online first. Recover does not derive work from an executing review row alone;
keep its ledger entry, and check the agent again after recovery.

**Without a ledger or any job, manual re-approval is operator-only.** The review UI cannot approve
an executing row: its status guard intentionally permits approval only from pending. The following
is an implementer runbook method, not a new recovery product action. It requires a separate
operator-authorized database write; the read-only dispatch authorization does not authorize it.
After proving that the file is still at its source and no agent job can report, pause the controller,
API dispatch/recovery callers and owning meta worker during this maintenance transaction. Do not
resume an old in-memory worker with a pending callback. Supply the exact selected review id as a
psql variable; table locks serialize database writers but do not establish agent quiescence.

```sql
-- psql: set review_id to the selected row id before BEGIN.
BEGIN;
LOCK TABLE saq_jobs, scheduling_ledger IN SHARE ROW EXCLUSIVE MODE;
SELECT id, status FROM companion_junk_review
WHERE id = :'review_id'::uuid FOR UPDATE;
UPDATE companion_junk_review AS review
SET status = 'approved', updated_at = now()
WHERE review.id = :'review_id'::uuid
  AND review.status = 'executing'
  AND review.executed_at IS NULL
  AND NOT EXISTS (
    SELECT 1 FROM saq_jobs
    WHERE key = 'quarantine_companion:' || review.id::text
  )
  AND NOT EXISTS (
    SELECT 1 FROM scheduling_ledger
    WHERE key = 'quarantine_companion:' || review.id::text
  )
RETURNING id, status;
-- Commit only when exactly the selected row returned; otherwise ROLLBACK and investigate.
COMMIT;
```

This preserves the prior approval (`decided_at`) and content snapshot. After committing and
resuming dispatch with the owning agent reachable, use the existing **Quarantine approved**
action. It conditionally claims approved rows and dispatches them; the row returns to executing
until its result arrives. That action runs all approved rows, so review its plan before running it.
A terminal result reduces the executing count and recomputes the oldest age on the next successful
minute sample; count and age become zero only when no executing rows remain. General rule:
prove job absence and file state before retrying a filesystem operation; elapsed age is only a
prompt to investigate, never a safe retry predicate.

## Back up before every apply

Once Execute moves or renames a file, its original path exists **only in Postgres**
(`files.original_path`, `execution_log.source_path`). Nothing on disk records where a file came
from, so a lost database cannot be rebuilt from the archive. **Run a backup before every Execute**,
on the application server, from the repository checkout:

```bash
just backup-db
# backup-db: OK backups/phaze_20261225T120000Z (12345678 bytes of dump)
```

- It runs `pg_dump` and `pg_dumpall --roles-only` **inside** the compose `postgres` container, so
  the tools are always the server's own major version, PostgreSQL 18 and 19 alike.
- It writes one new directory, `backups/<db>_<UTC time>/`: `database.dump` (custom format),
  `roles.sql` (the cluster roles, `analytics_ro` included, which a plain dump omits), `MANIFEST`
  and `SHA256SUMS`. It reads the whole dump back with `pg_restore` before it calls the backup good.
- It never overwrites a backup. A failed or unreadable dump leaves nothing behind: the work happens
  in a `.partial` directory that is removed on any failure. Only `backup-db: OK` means you have a
  backup.
- **The backup is sensitive.** `roles.sql` holds password hashes and the dump holds every real
  archive path and name. The directory is created `0700` and its files `0600`; `backups/` is
  ignored by git and kept out of the docker build context. Copy it off the host only to storage you
  would trust with the database itself, and never to a shared or synced folder.
  `PHAZE_BACKUP_DIR` writes somewhere other than `./backups`.
- If it warns that archive-changing jobs were unfinished, an Execute, quarantine, tag write or CUE
  write was still running. That backup is still usable, but a restore deletes that work (see
  below), so prefer one taken when nothing is running.

Old backups are never removed for you. Delete the ones you no longer need with `rm -r`.

## Restore a backup

A restore **replaces the whole database** with the backup. Everything recorded after the backup
leaves the live database: moves, approvals, analysis results.

1. **Stop every client of the database, and leave `postgres` and `redis` running.** Do not use
   `just down` here: it removes the postgres container too, and restore runs its tools inside that
   container, so it stops with `could not read POSTGRES_USER from the postgres container`. It also
   removes Valkey, which [After a restore](#after-a-restore) step 5 reads.

   ```bash
   docker compose -f docker-compose.yml stop api worker
   ```

   Then stop every file-server agent stack (`just down-agent` / `just down-cloud-agent` on those
   hosts). Agents connect to Postgres directly as the SAQ broker. Restore refuses while any session
   is connected and names them.
2. **Restore**, then type the database name when asked (or pass it as the second argument):

   ```bash
   just restore-db backups/phaze_20261225T120000Z
   ```

   It refuses without that confirmation, with any session connected, or when the backup's
   checksums or dump do not read back.
3. **Read what it printed**, then work through [After a restore](#after-a-restore) **before starting
   the stack again**.

**If postgres is not running** (a fresh host, or after `just down`), start only postgres before the
restore. `--wait` returns once its healthcheck passes:

```bash
docker compose -f docker-compose.yml up -d --wait postgres
```

Start Valkey as well, because [After a restore](#after-a-restore) step 5 reads it:

```bash
docker compose -f docker-compose.yml up -d --wait redis
```

Start the rest of the stack only after the restore, at [After a restore](#after-a-restore) step 7.

What it does, in order, with the live database untouched until the last step:

1. Creates the cluster roles from the backup that this server **does not have yet**, with their
   attributes, passwords and settings, and names each one and whether it can log in. A role that
   already exists, `analytics_ro` and the superuser included, is left exactly as it is; its password
   is never overwritten. If the restore fails later, the roles it created are dropped again.
   It refuses a backup whose `roles.sql` is not one whole statement per line (a role setting holding
   a newline, which an ordinary role can set for itself), because such a line could carry a
   statement past the filter to run as the superuser. `backup-db` warns about this when it writes one.
2. Restores the dump into a new side database that nothing connects to.
3. In that side database, in one transaction, removes the backup's unfinished archive-changing work
   (the table below), and prints each count by kind. In the same transaction it takes the agents'
   credentials from the **live** database, because a backup would bring back a token rotated or an
   agent revoked since: each agent gets the live token hash and keeps any live revocation, and an
   agent the live database no longer has is revoked and named. Revocation trusts the live database
   only when it holds at least one of the backup's own agent rows: the same id, created at the same
   moment. One that is new, empty or rebuilt (the volume was lost, phaze started and migrated,
   perhaps a host was registered again, even under its old id) revokes no agent. An agent registered
   again under its old id still gets its new token, which its host now holds, and like a fresh host
   restore lists the restored agents that can still log in.
4. Swaps the names in one transaction: the live database becomes `<db>_pre_restore_<UTC time>` and
   the side database becomes `<db>`. Postgres refuses to rename a database that anyone is connected
   to, so a client that connected late still stops the swap. On any failure the side database is
   dropped and the live database is exactly as it was.

**The replaced database is kept**, as `<db>_pre_restore_<UTC time>`, so you can compare against it
or go back. It uses as much disk as the database did. Once you are satisfied with the restore, drop
it (restore prints the exact command):

```bash
docker compose exec postgres dropdb -U phaze phaze_pre_restore_20261226_093000
```

### What restore does with the backup's queued jobs

The SAQ queue lives in the same database, so a backup also holds the jobs that were queued or
running when it was taken, and the `scheduling_ledger` rows that
`recover_orphaned_work` replays when the controller starts. The ledger is restored to its old state
too, so the ledger's replay safety cannot be relied on against an old picture of the archive.
**Restore therefore removes every unfinished job that changes the archive, and its ledger row.**
Queue again only what is still wanted, after checking the files.

| Job | What it changes | What restore does |
|---|---|---|
| `execute_approved_batch` | moves and renames files | deletes the job. It has no ledger row; its proposals stay `executing` until the batch reconciler returns them to approved. It never executes them |
| `quarantine_companion` | moves a junk companion file into quarantine | deletes the job and its ledger row. The review stays `executing`; restore prints how many, and [Junk-review rows stuck in executing](#junk-review-rows-stuck-in-executing) is the procedure |
| `write_file_tags` | writes tags into the audio file | deletes the job and its ledger row, and closes the `queued` tag write as `failed`, saying why. A queued row would refuse every new tag write for that file |
| `write_cue_sheet` | writes a `.cue` file beside the audio | the same as tag writes. A queued row would refuse every new CUE write for that file |

Every other job only reads files or copies them off the host (analysis, metadata, scans, the cloud
uploads) and is left for the existing recovery to finish. Nothing retries a `failed` tag or CUE write
on its own: both are written again only from the UI.

## After a restore

The database now describes the archive **as it was at backup time**. Anything that happened after
the backup is on disk but not in the database. Before you execute anything:

1. **List what changed on disk since the backup**, from the kept database (the backup time is
   `created_utc` in the backup's `MANIFEST`):

   ```bash
   docker compose exec postgres psql -U phaze -d phaze_pre_restore_20261226_093000 -c "
     SELECT executed_at, status, source_path, destination_path FROM execution_log
     WHERE executed_at > '2026-12-25 12:00:00+00' ORDER BY executed_at;"
   ```

   Each `completed` row is a file that moved after the backup. The restored database still shows
   it at its source path, and its proposal may still show as **approved**. Reject or leave those
   proposals; do not execute them again. The same check applies to `tag_write_log`,
   `cue_write_log` and `companion_junk_review` rows newer than the backup.
2. **If an Execute does run on such a proposal**, the move engine finds no file at the source,
   moves nothing, and marks the proposal **failed** with the reason
   (`tests/review/tasks/test_execution_cancel_real_task.py::test_a_retried_move_whose_source_is_already_gone_ends_failed_visibly`,
   `tests/review/tasks/test_execution_batch_orchestration.py::test_execute_approved_batch_tolerates_patch_failed_log_failure`).
   That is safe, but noisy; step 1 avoids it.
3. **A closed tag or CUE write may already have reached the file.** The agent may have written it
   after the backup was taken. Check the file's tags or its `.cue` file before writing again.
4. **Junk reviews left executing**: follow
   [Junk-review rows stuck in executing](#junk-review-rows-stuck-in-executing). Prove where the
   file is before resetting anything.
5. **Check that no Execute dispatch is still held in Valkey**, which a restore does not touch. Valkey
   must be running: [Restore a backup](#restore-a-backup) step 1 leaves it up, and after `just down`
   start it as shown there:
   `docker compose -f docker-compose.yml run --rm --no-deps -T api uv run python -c 'import redis; from phaze.config import get_settings; print(redis.Redis.from_url(get_settings().redis_url).get("execdispatch:active"))'`
   should print `None`. It runs in a one-off api container, which gets the Valkey password from
   `.env`, so your own shell needs nothing loaded, and it starts no api server while the stack is
   stopped. (A `redis-cli -a "$REDIS_PASSWORD"` typed in your own shell sends an empty password and
   only prints `NOAUTH`.) The same check for a running stack is in
   [deployment.md → The `redis` service runs Valkey](deployment.md#the-redis-service-runs-valkey).
6. **Check the agents and roles** in what restore printed, before you start the stack.
   - An agent registered after the backup is not in the restored database: register it again
     ([deployment.md → Step 3](deployment.md#step-3--register-an-agent-and-mint-a-token)) and give
     its host the new token.
   - An agent restore revoked, or one you revoked yourself, that should have access again: if its
     host still holds the token it had at backup time, clear the revocation,

     ```bash
     docker compose exec postgres psql -U phaze -d phaze -c "UPDATE agents SET revoked_at = NULL WHERE id = '<agent-id>'"
     ```

     otherwise register it again under a new id, as above.
   - When restore listed agents for review (a fresh, empty or rebuilt database), revoke any that
     should no longer log in: `UPDATE agents SET revoked_at = now() WHERE id = '<agent-id>'`.
   - A role restore created may be one that was dropped on purpose after the backup. Drop it again
     if so: `docker compose exec postgres dropuser -U phaze <role>`.
7. Start the stack (`just up`, then the agents) and confirm the dashboard reads as expected.
8. Once satisfied, drop the kept `_pre_restore_` database to free its disk space.

## See also

- [configuration.md → Backend registry](configuration.md#backend-registry-backendstoml) — the
  `backends.toml` schema (`[[backends]]` / `[[buckets]]`, ranks, caps, inline `*_file` secrets).
- [configuration.md → Cloud target](configuration.md#cloud-target-removed) — the removed
  `cloud_target` selector and the 1:1 `cloud_target`→`backends` equivalence.
- [cloud-burst.md](cloud-burst.md) — provisioning an OCI A1 `compute` backend.
- [k8s-burst.md](k8s-burst.md) — provisioning a `kueue` backend + its cluster-admin objects.
- [design/0002-fingerprint-removal.md](design/0002-fingerprint-removal.md) — the ADR for why
  audio fingerprinting was removed in full, including the evidence the volume-removal step above
  protects.
- [design/0007-windowed-analysis.md](design/0007-windowed-analysis.md) — the ADR for removing the
  fine/coarse window caps (ADR-0007 (windowed analysis) section 7), the decision the re-enqueue backfill above pays off.

The removal epic's file-by-file inventory was deleted on 2026-07-29 once the removal was
complete: ADR-0002 (fingerprint removal) and the git history of fingerprint removal are the record of what changed.
