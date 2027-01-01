# 📖 Phaze Documentation

**Phaze is a music collection organizer that analyzes and AI-renames music and concert files behind a human-in-the-loop approval UI.**

This is the repository's documentation index. For the project overview, quick start, and technology stack, see the [main README](../README.md).

The documents listed below describe the current product and maintained developer contract. Dated
design specifications, spikes, and most of the `.planning/` tree are historical evidence: retain
their measurements and conclusions, but do not treat an old “current” label as the live backlog.
The [planning boundary](../.planning/README.md) and [specification boundary](superpowers/specs/README.md)
explain that distinction; the [documentation audit](documentation-audit-2026-08-19.md) records the
2026-08-19 historical snapshot, not the current inventory.
Unresolved repository-local targets in historical snapshots are intentionally classified
`historical_by_boundary`, not presented as current navigation.

## 🏁 Getting Started

| Document | Purpose |
| -------- | ------- |
| **[Quick Start Guide](quick-start.md)** | 🚀 From a clone to your first approved move, on one host |
| **[Configuration](configuration.md)** | ⚙️ Environment variables and settings reference |
| **[Configuration Inventory](configuration-inventory.md)** | Settings, deployment inputs, readers and reload behavior |
| **[Runtime Setting Audit](runtime-config-settings-audit.md)** | 🔎 Reader evidence and keep/remove verdict for every Runtime Config key |
| **[Agentic Git Flow](AGF.md)** | 🐝 Beadhive roles, lifecycle, review, integration, and test isolation |

## 🧰 Development and Validation

| Document | Purpose |
| -------- | ------- |
| **[Gates and Isolation](gates-and-isolation.md)** | 🧪 Validation-boundary evidence, PostgreSQL/Redis seat isolation, and trustworthy gate output |
| **[Zero-selection Review Release Verification](zero-selection-review-release-verification.md)** | Deployed empty-state control evidence and pending A5 release and eligible-selection checks |
| **[Bead Feedback Readback](bead-feedback-readback.md)** | 📊 Existing validation and review acceptance evidence, explicit membership, and unknown velocity boundaries |
| **[Coverage Baseline Refresh](coverage-baseline-refresh.md)** | 📏 Full-suite coverage provenance, every changed module, and repaired boundary gaps |
| **[Current Quality Coverage Assessment](quality-assessment/coverage-baseline.md)** | Exact-commit CI line/context evidence, source growth, low-line candidates and selector limits |
| **[Testing Risk Inventory](quality-assessment/testing-risk-inventory.md)** | Current coverage, churn, assertion and consumer gaps, and bounded hunt slices |
| **[Test Runtime Assessment](quality-assessment/runtime-profile.md)** | Current floor, fixture, collection, local lane and CI shard measurements with safe experiment boundaries |
| **[Runtime Optimization Proposal](quality-assessment/runtime-optimization-proposal.md)** | Ranked guard, fixture, admission and shard experiments with accepted-bead metrics and preserved safety contracts |
| **[Immutable Parse Pilot Disposition](quality-implementation/immutable-parse-disposition.md)** | R1 bounded preflight, explicit execution exclusion, existing guard boundaries and unmeasured velocity |
| **[Mutation and Replay Hunt](quality-assessment/mutation-hunt.md)** | Bounded first-round findings, independent verification, synthetic observations and checkpoint metrics |
| **[Analysis and Worker Hunt](quality-assessment/analysis-hunt.md)** | Exhaustive analysis and orchestration slice, verified recovery/liveness findings, real-consumer limits and round metrics |
| **[Companion Persistence and Consumer Hunt](quality-assessment/companion-hunt.md)** | Complete third-round slice, synthetic attribution failure, deferred source-only finding and browser limits |
| **[Stronger Assertion Proposal](quality-assessment/assertion-proposal.md)** | Six canonical failing regressions, independent guard operands, real consumer oracles and bounded controls |
| **[Implementation Design and Final Decision](quality-assessment/implementation-plan.md)** | Complete evidence synthesis, proposed dependency graph, task dispositions and operator GO design decision on 2026-10-11 UTC  |
| **[Focused Coverage Proposal](quality-assessment/coverage-proposal.md)** | Specific failure oracles, module line targets, negative controls and runtime classes for proposed backfills |
| **[Bead Feedback Measurement](bead-feedback-measurement.md)** | ⏱️ Retained gate attempts, escalation causes, reuse, queue latency, and the reproducible quality-assessment recipe |
| **[Selection and Evidence Proposal](quality-assessment/selector-proposal.md)** | Safe coverage refresh ownership, real consumer mappings, preserved floors and measured bead-velocity rollout |
| **[Coverage Generation Disposition](quality-implementation/coverage-generation-disposition.md)** | 📏 Installed Repowise capability evidence and safe non-adoption of immutable generation publication |
| **[Selector Equivalence Disposition](quality-implementation/selector-equivalence-disposition.md)** | Preserved selection authority, unfulfilled shadow prerequisites and explicit pilot exclusion |
| **[Mixed Validation Disposition](quality-implementation/mixed-validation-disposition.md)** | Complete prose and code authority retained while the conditional mixed-mode pilot is excluded |
| **[Consumer Mapping Disposition](quality-implementation/consumer-mapping-disposition.md)** | Files-table and revision-085 consumer boundaries, preserved escalation and explicit mapping-pilot exclusion |
| **[Partial Tag-Save Undo Recovery](quality-implementation/tag-partial-save-undo.md)** | Partial-save audit classification, original Undo anchors, rollout ordering and regression evidence |
| **[Durable Reviewed Tag Revisions](quality-implementation/tag-reviewed-revision.md)** | Revision refusal at queued/NO_OP authorization, metadata callback locks and regression limits |
| **[Accepted Quality Increment](quality-implementation/accepted-increment.md)** | Frozen accepted coverage and diagnostics delivery, preserved histories, and remaining final verification obligations |
| **[Telemetry Capture Disposition](quality-implementation/telemetry-capture-disposition.md)** | Independent real SDK producers retained; bounded exclusion, stale baseline and unmeasured runtime limits |
| **[Optional Pilot Disposition Manifest](quality-implementation/pilot-disposition-manifest.md)** | Every optional pilot adopted, excluded or deferred before final assembled verification; R4 matched-CI evidence and cohort limits |
| **[Final Union Verification](quality-implementation/final-union-verification.md)** | G0 canonical A-row fault receipts, oracle-gap controls, harness bounds and what the assembled gate must show |
| **[Quality Implementation Outcome](quality-implementation/implementation-outcome.md)** | A0 requirement audit, measured coverage/runtime by run, unproven claims, documented choices and open follow-ups |
| **[Git Topology and Verification](git-topology-and-verification.md)** | 🌳 Worktree topology, verification fidelity, and operator-attribution rules |
| **[Public Just Recipe Contract](just-recipe-contract.md)** | 🔧 Complete executable inventory of public recipes and their consumers |
| **[Operator Copy Inventory](operator-copy-inventory.md)** | Authored presentation boundaries, retained historical/support provenance and focused regression checks |
| **[Repository Maintenance Contract](repository-maintenance-contract.md)** | 🧹 Reproducible code-comment and documentation inventory/classification rules |
| **[Maintenance Audit — 2026-09-10](maintenance-audit-2026-09-10.md)** | ✅ Final inventory, dispositions, limitations, and validation evidence for the maintenance sprint |
| **[Structural Maintenance Rebaseline — 2026-09-11](structural-maintenance-rebaseline-2026-09-11.md)** | 🧭 Post-maintenance boundaries, compatibility inventories, invariants, and GO dispositions for the structural follow-on |
| **[Structural Maintenance Audit — 2026-09-12](structural-maintenance-audit-2026-09-12.md)** | ✅ Final facade decisions, behavior evidence, and same-ruler structural comparison for the structural follow-on |
| **[Test Bucket Mapping](../tests/BUCKETS.md)** | 🪣 Historical reorganization baseline plus the live CI bucket and shard boundaries |
| **[Review and Proposal Capability Tests](../tests/review/capabilities/README.md)** | 🧩 Capability ownership and preserved scenario mapping for review and proposal tests |
| **[Recovery and Cloud-Reconciliation Capability Tests](../tests/analyze/recovery_cloud/README.md)** | ♻️ State/ownership families and preserved scenario mapping for recovery and cloud-reconciliation tests |
| **[Watcher Developer Guide](../src/phaze/agent_watcher/README.md)** | 👁️ Watcher flow, bootstrap, configuration, import boundary, and operational behavior |

## 📐 Reference

| Document | Purpose |
| -------- | ------- |
| **[Architecture Overview](architecture.md)** | 🏛️ System design, data flow, distributed agents, and source-cited HTML/SVG diagrams |
| **[API Reference](api.md)** | 🔌 REST and HTMX UI endpoints, plus the distributed Agent API |
| **[Database Schema & Migrations](database.md)** | 🗄️ PostgreSQL schema and Alembic migrations |
| **[Read-only analytics access](analytics-read-only-access.md)** | 🔒 The `analytics_ro` role, its stable views and network exposure |
| **[Companion Source Capture](operations/companion-capture.md)** | Revision-bound owning-agent text capture and immutable offline observations |
| **[Companion Viewing](operations/companion-viewing.md)** | Music and video detail views, stored text, parsed sources, explicit selection and capture status |
| **[Read-only archive access](operations/readonly-archive-access.md)** | Read-only view of archive audio for consumers, per-agent path-prefix mapping and the write-refusal check |
| **[Local Tracklist Syntax](design/local-tracklist-parser-implementation.md)** | Narrow CUE/text grammars, source origins, excluded lines and exact timing evidence |
| **[Project Structure](project-structure.md)** | 📁 Codebase layout and module organization |
| **[Essentia Analysis & Replacement](essentia-analysis.md)** | 🔬 Where essentia is used, its true compute profile (DSP/decode-bound), the feature surface to preserve, and why no lighter drop-in replacement exists |
| **[Degenerate Audio](degenerate-audio.md)** | 🔇 Measured signal-quality failure, historical operator record (2026-10-03), and absent measurement semantics |
| **[Analysis Evaluation](analysis-evaluation.md)** | 📊 Result contract, quality and performance criteria, and paired UpCloud corpus |
| **[UpCloud Evaluation Handoff](analysis-evaluation-upcloud-runbook.md)** | 🧪 Completed baselines, frozen DB reference, staged candidate launcher, and exact remaining steps |
| **[One-Variant Analysis Candidate](analysis-evaluation-one-variant-candidate.md)** | ⚡ Essentia-based single-variant experiment, output coverage, and measured speed |
| **[Analysis Evaluation Report Template](analysis-evaluation-report-template.md)** | 📝 Comparable baseline and candidate measurements, coverage, and quality evidence |
| **[Pipeline Stats Performance](pipeline-stats-performance.md)** | ⏱️ Current poll baseline, skip-probe diagnosis, and post-deployment verification |
| **[Files Workspace Performance](performance/files-workspace.md)** | Synthetic list/navigation baseline, query boundaries and repeatable profiling |
| **[Postgres JIT](postgres-jit.md)** | 🧮 Measured JIT cost vs benefit across every admin and worker statement, the 500,000-cost cliff, and the read-only host-prod confirmation script |
| **[Global Tracklist Providers](global-tracklist-providers.md)** | Provider Settings, durable bulk discovery, deferred work and explicit candidate review |
| **[Tracklist Acquisition Retirement](tracklist-retirement.md)** | Removal decision and upgrade instructions |
| **[Architecture Decisions](design/)** | 🧭 Accepted decisions and their status |
| **[Historical Evidence Audit](historical-evidence-audit-2026-09-11.md)** | 🧾 Reproducible identifier, numeric-equivalence, archive-boundary, link, Mermaid, and graph-reference reconciliation |
| **[Stranded Analysis Recovery](stranded-analysis-recovery.md)** | 🔄 Diagnosis, measured replay cost, and the scoped operator command for orphaned fine-tier analyses |
| **[UI Design Reference](ui-design-reference.md)** | 🎛️ Current production visual and interaction contract |
| **[UI Reference Fixtures](ui-reference-fixtures.html)** | 🖼️ Maintained visual fixture catalogue used by the UI reference |

## 🎨 Design System

| Document | Purpose |
| -------- | ------- |
| **[Design System](../design/DESIGN_SYSTEM.md)** | 🎨 Tokens, components, accessibility, and interaction patterns |
| **[Resonant Precision](../design/resonant-precision.md)** | 🎚️ Design language and implementation direction |

## 📈 Telemetry

| Document | Purpose |
| -------- | ------- |
| **[Alerting](telemetry/alerting.md)** | 🚨 Alert rules and operator response |
| **[Concurrent Identity](telemetry/concurrent-identity.md)** | 🔀 Measured collector behaviour for concurrent producers, and the worker-slot decision |
| **[Exporter](telemetry/exporter.md)** | 📤 Metrics export contract and configuration |
| **[Metric Catalogue](telemetry/metric-catalogue.md)** | 📊 Maintained metric names, labels, and meanings |
| **[Overhead](telemetry/overhead.md)** | ⏱️ Telemetry cost and measurement guidance |
| **[Traces](telemetry/traces.md)** | 🔎 Trace spans and correlation contract |

## 🚀 Operations

| Document | Purpose |
| -------- | ------- |
| **[Deployment Guide](deployment.md)** | 🐳 Docker Compose deploy, image pipeline, and remote agents |
| **[Operator Runbook](runbook.md)** | 🛠️ Force-local incident revert, reading the N backend lanes, spillover, and per-backend `_FILE` secrets |
| **[Companion Availability](operations/companion-availability.md)** | Guarded reconciliation, missing/ambiguous reporting, retained history, and separate production authorization |
| **[Cloud Burst](cloud-burst.md)** | ☁️ OCI A1 compute-agent deploy, Tailscale ACL, broker role, enabled via a `kind="compute"` entry in `backends.toml` |
| **[Multi-Compute Agents](multi-compute.md)** | ⚙️ Add a 2nd+ compute agent, mixed arm64/x86 rank/cap cost-tiering, per-agent compose, N-lane read-out |
| **[Agent Queue Lanes](agent-queue-lanes.md)** | 🛤️ Per-lane file-server workers (analyze/meta/io), core budget + thread pinning, per-lane heartbeats, legacy-queue drain runbook |
| **[Kubernetes Burst](k8s-burst.md)** | ☸️ Kueue Job-runner runbook: ResourceFlavor/ClusterQueue/LocalQueue, namespaced RBAC, `_FILE` Secret, S3 staging, enabled via a `kind="kueue"` entry in `backends.toml` |
| **[arm64 Agent Image](arm64-agent-image.md)** | 🦾 `Dockerfile.agent-arm64` build recipe for the Ampere A1 compute-agent image: Python 3.13 exception, essentia built from source, tag naming |

## 💡 Future Ideas

Idea backlog only — nothing here is a decision or a commitment; each idea needs its own bead.

| Document | Purpose |
| -------- | ------- |
| **[Decision-Model Opportunities](ideas/decision-model-opportunities.md)** | 🎯 Where a typed decision model (Jev) could take closed-set judgments out of the proposal LLM, calibrate the review queue, and rerank matches — from a review of 551 shipwithjev.com builds |

## 🗃️ Repository Boundaries and Fixtures

| Document | Purpose |
| -------- | ------- |
| **[Repository Conventions](../CONVENTIONS.md)** | 🔒 No-local-identifiers policy and safe placeholders |
| **[Third-Party Notice](../NOTICE.md)** | ⚖️ Essentia and the MTG models: versions, licences as upstream states them, which images contain them |
| **[Planning Archive Boundary](../.planning/README.md)** | 🕰️ What remains historical evidence and what is maintained |
| **[Spike Archive Boundary](spikes/README.md)** | 🧪 How to read retained spike evidence and unresolved historical links |
| **[Specification Archive Boundary](superpowers/specs/README.md)** | 📜 Status of retained design specifications |
| **[Telemetry Measurement Boundary](telemetry/measurements/README.md)** | 📏 Status and interpretation of retained telemetry measurements |

______________________________________________________________________

<div align="center">
↩️ Back to the <a href="../README.md">main README</a>
</div>

## Documentation maintenance

- [Diagram authoring, offline exports and upstream provenance](diagram-authoring.md)
- [Phaze diagram checker style profile](../scripts/vendor/diagram_design/skills/diagram-design/references/style-guide.md)
- [Current-design review and per-guide evidence scope](audits/current-design-review.md)
- [Classified documentation inventory](audits/documentation-inventory.tsv)
