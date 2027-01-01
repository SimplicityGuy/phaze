<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="design/assets/banner_dark.png">
  <source media="(prefers-color-scheme: light)" srcset="design/assets/banner_light.png">
  <img alt="Phaze — Align Your Music" src="design/assets/banner_dark.png" width="600">
</picture>

<br><br>

[![CI](https://github.com/SimplicityGuy/phaze/actions/workflows/ci.yml/badge.svg)](https://github.com/SimplicityGuy/phaze/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/SimplicityGuy/phaze/branch/main/graph/badge.svg)](https://codecov.io/gh/SimplicityGuy/phaze)
![License: MIT](https://img.shields.io/github/license/SimplicityGuy/phaze)
![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)

**Organize a large music and concert archive without surrendering control of the files.**

</div>

Phaze discovers music and concert recordings, extracts metadata, performs exhaustive audio
analysis, finds tracklists, and asks an LLM to propose better filenames and destinations. Its
private admin console keeps those proposals behind a human review boundary: generation does not
authorize a change, approval does not move a file, and only an explicitly started apply batch
executes approved work.

Phaze is a single-operator application intended for a private network. It is not a hosted music
service, player, or unattended library mutator.
Every page and action needs one shared operator password; see [How access works](#how-access-works).

## What Phaze does

- Discovers audio, video, playlist, CUE, and companion files through registered file-server
  agents.
- Reads tags with Mutagen and analyzes BPM, key, mood, style, and related features with
  `essentia-tensorflow`.
- Analyzes every natural fine and coarse window. There is no sampling cap or deepen mode; live
  PCM and process peak RSS are bounded at the chunk/process boundary, and long-running work stays
  live through progress heartbeats rather than a wall-clock timeout.
- Reads stored tracklists and local cue companions, supports deliberately enabled remote-provider lookup batches, and matches reviewed source facts to Discogs data. See [Global tracklist providers](docs/global-tracklist-providers.md).
- Generates structured rename and destination proposals through LiteLLM. When you press Generate,
  file names, **full paths**, embedded tags, analysis results and companion-file text are sent to the
  LLM provider you configure; nothing is sent until you start it. The complete list of fields, when
  each is sent and what can cause a resend is in
  [What is sent to the LLM provider](docs/configuration.md#what-is-sent-to-the-llm-provider). Using a
  local model is not supported.
- Proposes companion files to quarantine in **Junk review**: approving a group only marks it, and
  a separate run step queues the quarantine, so nothing moves on approval alone.
- Presents filename and destination decisions together in **Changes Review**. Tags remain a
  separate, reversible authorization after execution.
- Applies only approved work through agent-owned guarded filesystem publication, verification and source unlink, with replay-aware outcome reporting.
- Detects exact duplicates from discovery-time SHA-256 hashes. Audio fingerprinting was removed;
  there are no audfprint, Panako, AcoustID, or fingerprint pipeline stages. The system Chromaprint package remains deliberately installed under the [permanent retention decision](docs/design/0002-fingerprint-removal.md); it is not a product fingerprinting feature.

## The operator workflow

The responsive console is one persistent shell with a labeled DAG rail organized into four
navigation groups:

| Group | Workspaces |
| --- | --- |
| Overview | Summary, Files |
| Pipeline | Discover, Metadata, Analyze, Tracklists, Propose changes |
| Review | Changes Review, Duplicates, Junk review, Cue sheets, Execute approved |
| Operations | Audit log, Agents & compute lanes |

`GET /` opens the actionable Summary. Native links work normally; HTMX enhances `/s/<stage>`
navigation into in-place workspace swaps. The command palette and record drawer provide global
search and per-file context without creating alternate approval paths.

The Agents & Clusters navigation subtitle shows shared inventory counts, including offline agents
and idle configured clusters. It uses the same policy as the workspace heading; unavailable reads
are named explicitly rather than shown as zero. Activity and online counts remain separate signals.

The usual flow is:

![The operator workflow](docs/diagrams/overview-1.png)

[Open the interactive-size HTML](docs/diagrams/overview-1.html) · [Download SVG](docs/diagrams/overview-1.svg)

Metadata and analysis are independent enrichment stages. Steady-state advancement is
operator-triggered. Startup recovery is gated by queue-loss detection; the Recover action can explicitly reconcile existing intent without that gate. Cloud, companion and lookup work can continue persisted intent automatically. Deterministic keys prevent duplicate work from repeated enqueue requests.

## Architecture

Phaze separates decisions from file custody.

![Architecture](docs/diagrams/overview-2.png)

[Open the interactive-size HTML](docs/diagrams/overview-2.html) · [Download SVG](docs/diagrams/overview-2.svg)

- **PostgreSQL** is the system of record and the durable SAQ broker (`saq_jobs`). Agents use a
  raw libpq `PHAZE_QUEUE_URL` for their queue pool; application ORM access remains control-side.
- **Redis-compatible Valkey 9** is not the task broker. It provides caches, rate limiting, execution progress, and
  operational counters.
- **The application server** runs the API/UI and controller worker without an archive mount.
- **Each file server** runs a watcher plus `analyze`, `meta`, and `io` lane workers. Archive
  mutation stays on the owning agent.
- **Optional compute backends** are declared in `backends.toml`: local, rsync/Tailscale compute
  agents, and one or more Kueue clusters with S3 staging. Ranks and caps drive tiered dispatch;
  an absent registry is local-only.

See [Architecture](docs/architecture.md), [Agent queue lanes](docs/agent-queue-lanes.md), and the
[Operator runbook](docs/runbook.md) for the detailed contracts.

## Quick start

The [Quick Start](docs/quick-start.md) takes you from a clone to your first approved move, with
the app server and one file server on one host. In short:

1. `git clone https://github.com/SimplicityGuy/phaze.git`, `cd phaze`, `just install`.
2. `cp .env.example .env`, then set the database and Valkey passwords, `PHAZE_OPERATOR_PASSWORD`
   (phaze does not start without it), `PHAZE_IMAGE_TAG`, `SCAN_PATH` and one LLM key.
3. `just download-models models` (3.1 GB), then `just up`, and log in at <https://localhost:8000>.
4. `docker compose exec api uv run phaze agents add ...` registers the file server; its token goes
   into `.env`. Then `just up-all`.
5. In the console: scan, read tags, analyze, generate proposals, review and approve.
6. `just backup-db`, then **Execute approved**.

Prerequisites are Docker with Compose v2, `uv`, `just`, and a Python 3.14-capable host. Python
support is deliberately `>=3.14,<3.15`, and `uv` is the only supported package manager.

`PHAZE_IMAGE_TAG` must name a published release that can run Execute. The first one is `2027.1.0`:
it has to exist on GHCR before `just up-all` can pull it, and an older release such as `2026.12.3`
gets no Execute work. The quick start shows how to check.

The MTG models that `just download-models` fetches are under a NonCommercial Creative Commons
licence, not under phaze's MIT licence; see [Third-party licences](#third-party-licences).

## How access works

- **One shared operator password** (`PHAZE_OPERATOR_PASSWORD`) protects every page and every
  action. There are no user accounts. A browser asks for it once, and the login lasts 7 days. The
  api refuses to start without it, and so does an existing install that upgrades to a release with
  the login, until the line is in `.env`.
- **The console listens on `127.0.0.1`** by default, so only the host it runs on can reach it. Set
  `API_BIND_IP` to the host's private LAN address to reach it from your network. Never a public
  address.
- **It answers only to its own names**, the ones in `PHAZE_API_TLS_SANS`, and speaks HTTPS with
  its own certificate authority (`certs/phaze-ca.crt`).
- **File servers use their own tokens**, one per agent, made by `phaze agents add`. They need no
  login.

Details: [Deployment → Read first](docs/deployment.md#read-first-the-api-does-not-start-until-the-operator-password-is-set).

## How phaze names files

The LLM proposes a new name and a folder for each file, and you approve or edit it before anything
moves. The rules are fixed in [`src/phaze/prompts/naming.md`](src/phaze/prompts/naming.md), which is
part of the image; there is no setting for another pattern. To change them, edit that file and
rebuild.

- **Live sets, festival and radio recordings:** `{Artist} - Live @ {Venue|Event} {day/stage} {YYYY.MM.DD}.{ext}`,
  in `performances/artists/{Artist}/`, `performances/festivals/{Festival} {Year}/`,
  `performances/concerts/{Concert} {Year}/` or `performances/radioshows/{Show}/`.
- **Album tracks:** `{Artist} - {Track #} - {Title}.{ext}`, in `music/{Artist}/{Album}/`
  (`music/Compilations/{Album}/` for a Various Artists release).
- **Dates** are `YYYY.MM.DD`, with `x` for an unknown part (`2024.05.xx`). The extension never changes.
- **The destination** is the file's own scan root plus the proposed folder. A proposal with no
  folder renames the file where it is.

Three made-up examples, for a file under the scan root `/data/music`:

| Before | After |
| --- | --- |
| `nova_harborfest_2024-05-01_FM.mp3` | `performances/festivals/Harbor Fest 2024/DJ Nova - Live @ Harbor Fest 2024.05.01.mp3` |
| `03-starfield_trio-glass_river-WEB.mp3` | `music/Starfield Trio/Low Orbit/Starfield Trio - 03 - Glass River.mp3` |
| `mira.vale.essential.night.ep12.mp3` | `performances/radioshows/Essential Night/Mira Vale - Live @ Essential Night Episode 12.mp3` |

## Development and validation

Always run project tools through `uv run` or a `just` recipe:

```bash
uv sync
uv run ruff check .
uv run mypy .
uv run pytest tests/shared/core/test_shell_routes.py
uv run pre-commit run --all-files
```

The manual full gate starts the shared PostgreSQL/Valkey harness and carves an isolated seat when
the three test-resource exports are not already set:

```bash
just check
```

`just check` runs lint, type checking, and the full pytest suite. A trustworthy pytest header names
a database on port 5433 and says the session holds the exclusive lock. An unreachable harness or
`PHAZE_TEST_DB_ALLOW_SHARED=1` produces an unlocked run whose failures are not concurrency-safe.
Beadhive uses `just check-fast` for a bead's `check` and `submit` boundary and `just check-all` for
the assembled molecule; see the [Agentic Git Flow guide](docs/AGF.md) for the complete mapping.

For concurrent worktrees, never share PostgreSQL or Valkey. Allocate a seat and copy all three
exports printed by the recipe:

```bash
just provision-test-db-seat my-seat
# Copy all three exports printed by the command before running tests.
```

The seat name is normalized and hashed, and Valkey receives a dedicated logical database. Do not
hand-construct these values. One database also supports only one pytest process; the session lock
refuses a competing process before collection.
When the worktree is finished, `just release-test-db-seat my-seat` returns only that seat's Valkey index.
Never use `just down-test-db` for seat cleanup: the containers are shared by every active seat.

Browser contracts are a separate real-application Playwright suite:

```bash
just install-test-browser  # once per machine
just test-browser
```

The suite is excluded from default pytest, boots the real app against PostgreSQL and Valkey, and
requires the compiled Tailwind bundle. CI runs it as a blocking matrix of parallel jobs (promoted 2026-08-21;
split over parallel legs, see `docs/gates-and-isolation.md`) and uploads traces, screenshots, and logs on failure.
`just test-browser` with no argument runs the complete suite locally.

To refresh Repowise with both line coverage and per-test coverage contexts:

```bash
just refresh-repowise-coverage my-seat
```

## Deployment

Production uses separate Compose files:

| File | Placement | Services |
| --- | --- | --- |
| `docker-compose.yml` | Application server | `api`, controller `worker`, `postgres`, `redis` (the Valkey service) |
| `docker-compose.agent.yml` | Each file server | `worker-analyze`, `worker-meta`, `worker-io`, `watcher`; plus `worker-drain` (compose profile `drain`: off by default, read-write archive mount, transitional legacy-queue consumer) |
| `docker-compose.cloud-agent.yml` | Optional compute host | One analysis-only compute worker |
| `docker-compose.dev.yml` | Local development overlay | Reloading API/worker overrides |

Production image tags use CalVer `YYYY.M.REVISION` and should be pinned rather than left at
`latest`. The complete rollout, rollback, TLS, secrets, release, and image-publish procedures live
in [Deployment](docs/deployment.md). Kueue and compute-agent setup live in
[Kubernetes burst](docs/k8s-burst.md), [Cloud burst](docs/cloud-burst.md), and
[Multi-compute](docs/multi-compute.md).

## Documentation map

- [Documentation index](docs/README.md)
- [Configuration reference](docs/configuration.md)
- [Database and migrations](docs/database.md)
- [API and HTMX endpoints](docs/api.md)
- [Project structure](docs/project-structure.md)
- [Essentia analysis constraints](docs/essentia-analysis.md)
- [UI compatibility reference](docs/ui-design-reference.md)
- [Architecture decisions](docs/design/)
- [Documentation audit inventory](docs/documentation-audit-2026-08-19.md)

The dated spike, design-specification, incident, and `.planning/` trees are retained evidence, not
the current operator manual. Their measurements and historical decisions remain exact; use the
canonical pages above for current behavior.

## License

Phaze is released under the [MIT License](LICENSE).

## Third-party licences

phaze's own code is MIT. The components below are not phaze's code and keep their own licences.
[NOTICE.md](NOTICE.md) has the versions, the exact upstream files and their SHA-256, what each file
says word for word, and the open questions. Everything here was read from those upstream files on
2026-12-26; it is a factual record, not legal advice.

| Component | Version | Licence as the upstream file states it | Read from | Published images that contain it |
|---|---|---|---|---|
| Essentia, as the `essentia-tensorflow` wheel | `2.1b6.dev1438` (`uv.lock`), built from MTG/essentia [`8dbdc073`](https://github.com/MTG/essentia/tree/8dbdc0735c0dc54fc2c57e083883b4baba7bf272) | GNU AGPL v3; wheel metadata `AGPL-3.0-only` | the wheel's `COPYING.txt`, identical to [`COPYING.txt` at `8dbdc073`](https://github.com/MTG/essentia/blob/8dbdc0735c0dc54fc2c57e083883b4baba7bf272/COPYING.txt) | `ghcr.io/simplicityguy/phaze:<tag>` and `ghcr.io/simplicityguy/phaze/job:<tag>` (linux/amd64) |
| Essentia, built from source | MTG/essentia [`b9fa6cb6`](https://github.com/MTG/essentia/tree/b9fa6cb674ca43dfb94d28d293aeda441c6745db) (`ESSENTIA_SHA` in `Dockerfile.agent-arm64`) | GNU AGPL v3; source headers add "or (at your option) any later version" | [`COPYING.txt` at `b9fa6cb6`](https://github.com/MTG/essentia/blob/b9fa6cb674ca43dfb94d28d293aeda441c6745db/COPYING.txt) | `ghcr.io/simplicityguy/phaze:<tag>-arm64` (linux/arm64) |
| MTG Essentia models: 34 models, 68 files | `version` 1 in each `.json`; list in [NOTICE.md](NOTICE.md#mtg-essentia-models) | Creative Commons NonCommercial 4.0: CC BY-NC-ND in the `LICENSE` heading, CC BY-NC-SA in its link and in `README.md`; a proprietary licence for commercial use on request | [`models/LICENSE`](https://essentia.upf.edu/models/LICENSE), [`models/README.md`](https://essentia.upf.edu/models/README.md) | none; fetched by `just download-models` and mounted at run time |

- **The models' licence is NonCommercial.** Both upstream files name NonCommercial terms, and MTG's
  `LICENSE` says that "for a commercial use, the models are also available under proprietary license
  upon request".
- **Upstream is inconsistent in two places**, quoted as found in [NOTICE.md](NOTICE.md#open-questions):
  the models' NonCommercial-NoDerivatives heading against the NonCommercial-ShareAlike link, and
  Essentia's `AGPL-3.0-only` wheel metadata against its "any later version" source headers.
- **Not covered here:** the amd64 wheel also bundles `libtensorflow` and `libdrm`, and its licence
  folder carries only Essentia's own files.
