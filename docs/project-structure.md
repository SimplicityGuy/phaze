# Project Structure

This page is an inventory of maintained package boundaries, not a hand-maintained file tree.
Individual files are discoverable with `rg --files`; the tables below name the directories and
load-bearing modules whose roles matter architecturally.

## Generated package inventory

The Python-file counts are generated recursively with:

```bash
for area in agent_watcher cli enums models routers schemas services tasks telemetry utils web; do
  rg --files "src/phaze/$area" -g '*.py' | wc -l
done
```

`tests/shared/core/test_docs_ia_current.py` recomputes these values, so adding, moving, or deleting
a module makes the inventory fail until this page is reconciled.

| Package area | Python files | Responsibility |
| ------------ | -----------: | -------------- |
| `agent_watcher/` | 6 | Standalone filesystem observer and HTTP poster, plus the one-shot agent-side checks of the stale-row cleanups; no ORM imports |
| `cli/` | 2 | Operator commands, including agent management, projection backfill, companion import and the junk quarantine dispatch |
| `enums/` | 6 | DB-free shared stage, execution, tag-write, cue-write, junk-review, and tracklist vocabulary |
| `models/` | 35 | SQLAlchemy application schema, including companion acquisition attempts, resumable import progress and the remote transport ledger, plus the list of database-only objects `alembic check` skips |
| `routers/` | 70 | FastAPI UI, public, and internal-agent endpoints, and the operator login page; includes `pipeline/` and `shell/` packages |
| `schemas/` | 31 | Pydantic wire contracts; agent payloads remain ORM-free |
| `services/` | 177 | Business rules and infrastructure adapters, including bounded companion acquisition/import, companion detail/view projection, the remote transport effect and the operator-triggered remote lookup; includes `backends/` and `pipeline/` packages |
| `tasks/` | 54 | SAQ controller/agent jobs, periodic junk-review observations, and shared queue policy |
| `telemetry/` | 12 | OpenTelemetry bootstrap, producer identity, and HTTP, DB, SAQ, and pipeline instrumentation |
| `utils/` | 2 | Dependency-light general helpers |
| `web/` | 6 | Static/template globals, SAQ web mounting, the same-origin/frame-header request middleware, and the operator login middleware |

25 Python modules live directly under `src/phaze/`. The main process boundaries are:

| Module | Role |
| ------ | ---- |
| `main.py` | FastAPI composition root and lifespan |
| `database.py` | Application SQLAlchemy engine/session construction |
| `config.py`, `config_*.py` | Public settings facade plus role-specific settings, secrets, Redis, and backend policy domains |
| `entrypoint.py`, `cert_bootstrap.py` | Container entry and TLS bootstrap |
| `job_runner.py` | One-shot Kueue analysis job |
| `analysis_child.py` | Killable per-file analysis subprocess entry point |
| `logging_config.py` | Shared structured logging setup |

Outside the package, `alembic/versions/` contains 54 migrations (`039` baseline through head
`092`), `src/phaze/templates/` contains the server-rendered UI, `scripts/` contains maintenance
and validation tools, and `tests/` is organized into the buckets documented in
`tests/BUCKETS.md`.

## Load-bearing module groups

| Concern | Live modules |
| ------- | ------------ |
| Shell routing | `routers/shell/__init__.py`, `stage_maps.py`, `stage_context.py`, `summary.py` |
| Pipeline routing | `routers/pipeline/` package plus `pipeline_scans.py`, `pipeline_stages.py`, and `scan.py` |
| Worker inventory | `services/worker_inventory.py` shares visibility and configured-backend counts between the Agents table, heading and shell seeds |
| Pipeline reads | `services/pipeline/` package; stage status remains centralized in `services/stage_status.py` |
| Backend lanes | `services/backends/`, `backend_selection.py`, `cloud_staging.py`, `kube_staging.py`, `s3_staging.py` |
| Queue policy | `tasks/_shared/queue_factory.py`, `queue_defaults.py`, `deterministic_key.py`, `stage_control.py`, `resilient_queue.py`; `live_worker.py` makes SAQ worker concurrency live-resizable |
| Settings | `config.py` is the public facade over `config_base.py`, `config_control.py`, `config_agent.py`, and the existing settings-policy collaborators |
| Proposal generation | `services/proposal.py` is the stable facade over context, parsing, provider, and persistence modules |
| Review workspaces | `services/review.py` is the stable facade over changes, cue, dedupe, and tag-write read models; `services/dedupe_wording.py` holds the Duplicates page's words for what resolving does; `services/proposal_review_again.py` sends a failed rename back to review and reads what its earlier attempts left; `services/folder_approval.py` lists one folder for Approve this folder and approves exactly that signed list |
| Approved execution | `tasks/execution.py` orchestrates SAQ and reporting; `tasks/execution_filesystem.py` owns guarded local moves |
| Recovery orchestration | `tasks/reenqueue.py` is the facade over recovery backfill, policy, queries, and replay modules |
| Cloud reconciliation | `tasks/reconcile_cloud_jobs.py` owns transitions and effects; `tasks/cloud_reconcile_observation.py` owns observation and classification |
| Set projection | `services/set_projection.py`, `set_projection_writer.py`, `set_projection_backfill.py` |
| Set views | `services/analysis_timeline.py`, `harmonic_journey.py`, `track_segments.py`, `record_facts.py`, `set_glyph_colors.py`, `set_similarity.py` |
| Record composition | `routers/record.py`, `templates/record/`, `templates/proposals/partials/analysis_timeline.html`, `templates/ui/set_marks.html` |

## Structural capability ownership

The structural-maintenance follow-on kept six stable facades because each still has a production,
framework-registration, or recorded compatibility consumer. Private names used by tests and
diagnostics remain part of that compatibility surface when they intercept a real operation. The
terminal audit found no shim that was consumer-free across Python imports, literal patch paths,
runtime configuration, and maintained documentation, so it removed none.

| Stable facade | Capability owners | Facade-owned contract |
| ------------- | ----------------- | --------------------- |
| `phaze.config` | `config_base.py`, `config_control.py`, `config_agent.py`; existing `config_backends.py`, `config_registry_policies.py`, `config_secrets.py`, and `config_redis.py` collaborators | Role dispatch, cached construction, LLM-key export, `Settings` alias, and the import-time control singleton |
| `phaze.services.review` | `review_changes.py`, `review_tagwrite.py`, `review_dedupe.py`, `review_cue.py` | Router entry points, collaborator injection, bounded-scan patch points, and degrade-safe reader composition |
| `phaze.services.proposal` | `proposal_context.py`, `proposal_parsing.py`, `proposal_persistence.py`, `proposal_provider.py` | `ProposalService`, provider/persistence injection, supported response models, and literal patch points |
| `phaze.tasks.execution` | `execution_filesystem.py` | SAQ task identity, API reporting/progress/terminal ordering, and the one filesystem-primitives object it hands the engine |
| `phaze.tasks.reenqueue` | `recovery_backfill.py`, `recovery_policy.py`, `recovery_queries.py`, `recovery_replay.py` | Recovery task identity, transaction sequencing, queue ownership, and service-private query/classification imports |
| `phaze.tasks.reconcile_cloud_jobs` | `cloud_reconcile_observation.py` | Reconciliation effects, commit/cleanup/redrive ordering, Kueue's `_reconcile_one` import, and the deferred backend cycle break |

The diagram records the live import direction. Capability modules do not import back through their
facade; callers retain the stable path while each owner remains independently testable.

![Structural capability ownership](diagrams/project-structure-1.png)

[Open the interactive-size HTML](diagrams/project-structure-1.html) · [Download SVG](diagrams/project-structure-1.svg)

## Shell templates and `/s/<stage>` routing

The console's structural templates live under `templates/shell/`; rail-node content lives under
`templates/pipeline/partials/`:

| Template | Role |
| -------- | ---- |
| `templates/shell/shell.html` | Full console document served by `GET /` |
| `templates/shell/_stage_fragment.html` | Bare content response for an HTMX stage swap |
| `templates/shell/partials/rail.html` | Labelled navigation rail and live counts |
| `templates/shell/partials/header.html` | Command palette, agent status, theme, and routing state |
| `templates/shell/partials/record_host.html` | Host dialog for the per-file record drawer |
| `templates/shell/partials/summary_overview.html` | Actionable Summary landing |

`src/phaze/routers/shell/stage_maps.py` maps rail-node ids to templates through static
`STAGE_PARTIALS` and `UTILITY_PANES` dictionaries. No request value is interpolated into a
template path.

| `/s/<stage>` | Workspace partial |
| ------------ | ----------------- |
| `/s/summary` | `shell/partials/summary_overview.html` |
| `/s/files` | `pipeline/partials/files_workspace.html` |
| `/s/discover` | `pipeline/partials/discover_workspace.html` |
| `/s/metadata`, `/s/analyze` | `pipeline/partials/metadata_workspace.html`, `analyze_workspace.html` |
| `/s/tracklist` | `pipeline/partials/tracklist_workspace.html` |
| `/s/propose` | `pipeline/partials/propose_workspace.html` |
| `/s/rename`, `/s/tagwrite`, `/s/move` | Compatibility aliases for `pipeline/partials/changes_workspace.html` |
| `/s/dedupe`, `/s/cue` | `pipeline/partials/dedupe_workspace.html`, `cue_workspace.html` |
| `/s/junk` | `pipeline/partials/junk_workspace.html` (decisions: `routers/junk_review.py`) |
| `/s/apply` | `pipeline/partials/apply_workspace.html` |
| `/s/audit`, `/s/agents`, `/s/runtime-config` | Utility panes under shell, execution, and admin templates; Config (`/s/runtime-config`) opens from the header gear, and `/s/operations` 307-redirects to it |

The legacy top-level page routes redirect into these workspaces; the API and callback endpoints
documented in [API Reference](api.md) remain separate.

## Verified module layering

The application uses pragmatic layering rather than a strict `routers → services → models`
pipeline. Routers call services where a reusable seam exists, but many routers also import
SQLAlchemy models and `phaze.database.get_session` directly for request-scoped queries. That is
intentional and visible in `routers/record.py`, `routers/proposals.py`, and the internal-agent
callback routers. Models do not import routers or services.

The agent boundary is narrower and strict: agent workers and the watcher may use DB-free schemas,
services, and tasks, and the agent worker connects to the SAQ `PostgresQueue` broker, but neither
side imports the application ORM. Application-state reads and writes cross the authenticated
internal HTTP API.

Each dependency line below carries a repo-relative source citation in the preceding `evidence:`
comment. The docs guard resolves those paths and verifies the direct router-to-model import and
agent ORM exclusion.

![Verified module layering](diagrams/project-structure-2.png)

[Open the interactive-size HTML](diagrams/project-structure-2.html) · [Download SVG](diagrams/project-structure-2.svg)

The broker boundary is deliberately separate from ORM transaction ownership. SAQ owns
`saq_jobs` through its psycopg pool; application rows use SQLAlchemy sessions. Control-side queue
construction may attach a SQLAlchemy `ledger_sessionmaker` for scheduling-ledger hooks, while
agent-side queue construction omits it and remains ORM-free (`tasks/_shared/queue_factory.py`).

---

**Related docs:** [Architecture](architecture.md) · [Database](database.md) ·
[API Reference](api.md) · [Essentia Analysis](essentia-analysis.md)

## Capability detail views

### Review capability ownership

![Review capability ownership](diagrams/structure-review.png)

[Open HTML](diagrams/structure-review.html) · [Download SVG](diagrams/structure-review.svg)

### Proposal capability ownership

![Proposal capability ownership](diagrams/structure-proposal.png)

[Open HTML](diagrams/structure-proposal.html) · [Download SVG](diagrams/structure-proposal.svg)

### Execution capability ownership

![Execution capability ownership](diagrams/structure-execution.png)

[Open HTML](diagrams/structure-execution.html) · [Download SVG](diagrams/structure-execution.svg)

### Recovery capability ownership

![Recovery capability ownership](diagrams/structure-recovery.png)

[Open HTML](diagrams/structure-recovery.html) · [Download SVG](diagrams/structure-recovery.svg)

### Cloud reconciliation ownership

![Cloud reconciliation ownership](diagrams/structure-reconcile.png)

[Open HTML](diagrams/structure-reconcile.html) · [Download SVG](diagrams/structure-reconcile.svg)
