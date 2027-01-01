# phaze -- music collection organizer. Ingests music files and concert recordings, analyzes them,
# proposes AI filenames and destinations, and serves the admin UI where an operator approves every
# rename and move before anything happens.
#
# Run `just` to list every recipe. Each [doc()] is the ONE line `just --list` prints; the detail
# behind a recipe lives in the comment block above it.
#
# NAMING (phaze-aje5d): VERB FIRST, then the noun it acts on -- `upgrade-db`, `build-docker`,
# `logs-worker`. The rules that settle the ambiguous cases:
#   * Compose/docker subcommands are verbs: `up`, `down`, `logs`, `ps`, `build`, `rebuild`, `restart`.
#   * `test` is a VERB when the recipe runs pytest (`test`, `test-cov`, `test-fast`, `test-browser`,
#     `test-integration`, `test-alerts`). `test-db` is a NOUN -- the shared test-database harness --
#     so its recipes are `up-test-db`, `down-test-db` and `<verb>-test-db-seat(s)` for one seat.
#   * `check-*` returns a pass/fail verdict (`check`, `check-fast`, `check-all`, `check-docs`, ...).
#   * A recipe named only for the tool it runs, with no truer verb, is `run-<tool>` (`run-bandit`).
#   * `default`, `install`, `setup`, `lint`, `typecheck`, `rebuild` are already a bare verb.
# `check`, `check-fast`, `check-all` and `setup` are NEVER renamed: bh's fleet.yaml validation
# boundaries and worktree provisioning call them. Every renamed recipe keeps its old name as an
# alias (the block below).
#
# GROUPS: a recipe sits in the group named for the thing it operates on --
#   setup      prepare a working copy (deps, the Tailwind stylesheet)
#   stack      the running Compose topologies and their services
#   docker     container images and Compose files: build, validate, push, arm64/x86 parity
#   gate       the validation gates bh and CI call, and the checks only they compose
#   lint       one static check each (ruff, mypy, pre-commit)
#   test       pytest runs a person starts by hand
#   ci         recipes whose consumer is a GitHub workflow
#   harness    the SHARED test Postgres + Valkey containers and the per-worktree seats on them
#   benchmark  the dedicated synthetic-corpus benchmark database and its measurements
#   db         Alembic migrations and probes against the configured database
#   repowise   refreshing the repowise coverage map
#   security / models / maintenance  as named
set positional-arguments

# Pre-rename recipe names (phaze-aje5d), one alias per renamed recipe, so CI, scripts, the bh
# config, muscle memory and every incident write-up that quotes an old name still resolve.
# Each is [private], so `just --list` stays one line per recipe; the old->new table lives here and
# in docs/just-recipe-contract.md, and `just --summary` (that inventory's source) lists new names
# only. tests/shared/test_just_recipe_contract.py fails if an old name stops resolving to its
# recipe. Do not delete one without checking its callers.
[private]
alias agent-down := down-agent
[private]
alias alerts-test := test-alerts
[private]
alias bandit := run-bandit
[private]
alias benchmark-analyze := measure-analyze-workspace
[private]
alias benchmark-db-down := down-benchmark-db
[private]
alias benchmark-db-up := up-benchmark-db
[private]
alias benchmark-explain := explain-benchmark-db
[private]
alias benchmark-seed := seed-benchmark-db
[private]
alias branch-check := check-branch-coverage
[private]
alias cloud-agent-down := down-cloud-agent
[private]
alias cloud-agent-up := up-cloud-agent
[private]
alias corpus-distribution := measure-corpus-distribution
[private]
alias coverage-combine := combine-coverage
[private]
alias db-current := show-db-revision
[private]
alias db-downgrade := downgrade-db
[private]
alias db-history := show-db-history
[private]
alias db-revision := create-db-revision
[private]
alias db-upgrade := upgrade-db
[private]
alias docker-build := build-docker
[private]
alias docker-compose-validate := validate-compose
[private]
alias docker-ps := ps-docker
[private]
alias docker-validate := validate-dockerfiles
[private]
alias docs-check := check-docs
[private]
alias image-build-arm64 := build-image-arm64
[private]
alias image-push := push-image
[private]
alias integration-test := test-integration
[private]
alias lock-upgrade := upgrade-lock
[private]
alias parity-check := check-parity
[private]
alias parity-dump := dump-parity
[private]
alias parity-golden-regen := regen-parity-golden
[private]
alias pip-audit := run-pip-audit
[private]
alias pre-commit := run-pre-commit
[private]
alias repowise-coverage := refresh-repowise-coverage
[private]
alias repowise-coverage-ci := refresh-repowise-coverage-ci
[private]
alias tailwind := build-tailwind
[private]
alias test-browser-install := install-test-browser
[private]
alias test-browser-install-ci := install-test-browser-ci
[private]
alias test-db := up-test-db
[private]
alias test-db-down := down-test-db
[private]
alias test-db-for := provision-test-db-seat
[private]
alias test-db-gc := gc-test-dbs
[private]
alias test-db-reclaim := reclaim-test-db-seats
[private]
alias test-db-release := release-test-db-seat
[private]
alias test-db-seats := list-test-db-seats
[private]
alias worker-health := check-worker-health
[private]
alias worker-logs := logs-worker
[private]
alias worktree-integrity := check-worktree-integrity

# phaze-tcqq: single source of truth for the pinned Postgres image used by every
# justfile-launched Postgres container (up-test-db, test-integration, up-benchmark-db). Before
# this variable existed the tag was hardcoded at 8 separate justfile sites (4 real
# `docker run` arguments + 4 echo strings that only CLAIM the version), so a partial
# bump could print the old tag while running the new one -- a divergence that survives
# casual review because the log output looks right. docker-compose.yml and
# .github/workflows/tests.yml cannot read a justfile variable, so they keep their own
# literal pins; tests/agents/deployment/test_postgres_image_pin.py is the mechanical guard that
# keeps all three in step -- bump this value AND the other two pins together, or the
# guard test fails and names the mismatch.
postgres_image := "postgres:19-alpine"
# phaze-knwk: match production's docker-compose.yml `shm_size: "256m"` on every
# justfile-launched Postgres container (up-test-db, test-integration, up-benchmark-db), so a
# harness run cannot pass on a Postgres feature (a bigger parallel index build, a
# manually-raised work_mem/maintenance_work_mem) that the 64 MB Docker default would
# reject in production, or vice versa. See docker-compose.yml's `postgres.shm_size`
# comment for the investigation and derivation.
postgres_shm_size := "256m"
# Host bind IP for every ephemeral/test-harness Postgres + Valkey container this justfile
# publishes (up-test-db, test-integration's pinned-port branches, up-benchmark-db). Defaults to
# loopback-only (phaze-v7ki): without a bind IP, `docker run -p PORT:PORT` binds 0.0.0.0
# (dual-stack, so also `::`), publishing the shared test Postgres (superuser phaze/phaze)
# and a passwordless test Valkey to every host on the LAN. Mirrors the loopback pattern the
# `test-integration` dynamic-port branches already use (`-p 127.0.0.1::5432`).
test_db_bind_ip := env_var_or_default("PHAZE_TEST_DB_BIND_IP", "127.0.0.1")
# Host port for the SHARED test-harness Postgres (5433 avoids the dev DB on 5432). This
# container is deliberately reused across every concurrent worktree/session (via `up-test-db`,
# `provision-test-db-seat`, and `check`) -- see phaze-20vd/phaze-pik6 for the concurrency invariants that
# protect it. `test-integration` does NOT use this container; it has its own dedicated pair below.
test_db_port := env_var_or_default("PHAZE_TEST_DB_PORT", "5433")
# Shared by default; an owned container permits image-upgrade validation without replacing
# another seat's running harness. All reuse/image/port and busy-seat guards still apply.
test_db_container := env_var_or_default("PHAZE_TEST_DB_CONTAINER", "phaze-test-db")
# THE TEST HARNESS RUNS VALKEY (phaze-8o294), and since phaze-aje5d every name says so. Each
# `PHAZE_TEST_VALKEY_*` knob below still reads its pre-rename `PHAZE_TEST_REDIS_*` spelling as a
# FALLBACK, so a shell or a CI secret that exports the old name keeps working; when both are set
# the Valkey name wins. tests/shared/test_valkey_env_compat.py pins both halves. Do not drop the
# fallback without checking who still exports the old name.
#
# Host port for the SHARED test-harness Valkey (6380 avoids a dev Valkey/Redis on 6379)
test_valkey_port := env_var_or_default("PHAZE_TEST_VALKEY_PORT", env_var_or_default("PHAZE_TEST_REDIS_PORT", "6380"))
# Container name for the SHARED test-harness Valkey. Overridable (phaze-8o294) ONLY so a seat can
# stand up its own throwaway harness Valkey -- e.g. to verify an image bump against the whole suite
# without recreating the one every concurrent worktree shares. scripts/parallel_test_runner.py and
# tests/shared/scripts/test_caller_seat_lanes.py read the same variables, so the gate, the lane
# runner and the harness tests all agree on which container they are talking to.
#
# The pre-rename `phaze-test-redis` container is NOT reused: the switch to `phaze-test-valkey` is a
# hard one. Operator decision 2026-10-27, durable record bead phaze-aje5d. Question as put: how
# should `just up-test-db` handle the transition, given a running phaze-test-redis may hold other
# worktrees' seats? Answer as given: "stop the running container (no one is using it) and then do
# the hard switch". So `up-test-db` neither reuses nor removes a leftover one; it only warns while one
# is still running, because that one holds port 6380.
test_valkey_container := env_var_or_default("PHAZE_TEST_VALKEY_CONTAINER", env_var_or_default("PHAZE_TEST_REDIS_CONTAINER", "phaze-test-valkey"))
# phaze-8o294: single source of truth for the test-harness Valkey image (up-test-db, test-integration).
# One image across the harness, CI and production closed the Redis 7 (tests) vs Redis 8 (prod)
# skew. docker-compose.yml and .github/workflows/tests.yml cannot read a justfile variable, so they
# carry their own literal pins; tests/agents/deployment/test_redis_image_pin.py keeps all of them in
# step. The image ships `redis-cli`/`redis-server` as symlinks to `valkey-cli`/`valkey-server`, which
# is why every `docker exec ... redis-cli` in this file and in scripts/ works against it.
test_valkey_image := "valkey/valkey:9-alpine"
# Logical database count on the test Valkey. Valkey defaults to 16; we raise it so the per-worktree
# index space (DB 0 is the allocation registry, seats get 1..N-1) comfortably exceeds any realistic
# concurrent-seat count. `just provision-test-db-seat <name>` allocates out of this space.
test_valkey_databases := env_var_or_default("PHAZE_TEST_VALKEY_DATABASES", env_var_or_default("PHAZE_TEST_REDIS_DATABASES", "64"))
# Dedicated, disposable Postgres + Valkey for `just test-integration` ONLY (phaze-pik6). A SEPARATE
# container pair (own names + ports) so test-integration's auto-teardown EXIT trap can never
# `docker rm -f` the SHARED phaze-test-db/phaze-test-valkey harness other concurrent worktrees rely
# on -- the same isolation principle as benchmark_db_container below, applied to the one-shot test path.
# phaze-987z: these are NAME PREFIXES, not fixed names -- the recipe below appends a
# per-invocation unique token (shell PID + $RANDOM) so two concurrent `test-integration` runs
# never share a container name and can never `docker rm -f` each other's containers. Host ports
# default to a dynamically-assigned free port (read back via `docker port`); set
# PHAZE_INTEGRATION_TEST_DB_PORT / PHAZE_INTEGRATION_TEST_VALKEY_PORT to pin a fixed port instead
# (e.g. for a debugger that needs a stable address -- note a pinned port reintroduces the
# two-concurrent-runs race, so only pin it for a single deliberate invocation). The Valkey port
# falls back to the pre-rename PHAZE_INTEGRATION_TEST_REDIS_PORT, like the knobs above.
integration_db_container_prefix := "phaze-integration-test-db"
integration_db_port := env_var_or_default("PHAZE_INTEGRATION_TEST_DB_PORT", "0")
integration_valkey_container_prefix := "phaze-integration-test-valkey"
integration_valkey_port := env_var_or_default("PHAZE_INTEGRATION_TEST_VALKEY_PORT", env_var_or_default("PHAZE_INTEGRATION_TEST_REDIS_PORT", "0"))
# Dedicated reusable Postgres for scale benchmarks. A SEPARATE container (own port 5545) so
# shared test-harness maintenance can never wipe the seeded synthetic corpus mid-measurement.
benchmark_db_container := "phaze-benchmark-db"
benchmark_db_port := env_var_or_default("PHAZE_BENCHMARK_DB_PORT", "5545")
benchmark_db_name := "phaze_benchmark"
benchmark_db_dsn := "postgresql://phaze:phaze@localhost:" + benchmark_db_port + "/" + benchmark_db_name
benchmark_db_sa_dsn := "postgresql+asyncpg://phaze:phaze@localhost:" + benchmark_db_port + "/" + benchmark_db_name
# Standalone Tailwind CSS binary version. Keep in sync with the Dockerfile
# css-build stage. NO Node — the standalone binary compiles assets/src/app.css.
tailwind_version := "v4.3.2"
# Per-platform sha256 digests for the {{ tailwind_version }} standalone binary, taken from
# upstream's own `sha256sums.txt` release asset. The `tailwind` recipe verifies the download
# against these BEFORE chmod +x/promoting it (phaze-hvzd) -- without this, a compromised
# release asset would be downloaded once, cached at ./bin/tailwindcss, and reused indefinitely
# on an operator machine with no re-check. Keep in sync with the Dockerfile css-builder ARGs.
tailwind_sha256_linux_x64 := "5036c4fb4328e0bcdbb6065c70d8ac9452e0d4c947113a788a8f94fd390425c1"
tailwind_sha256_linux_arm64 := "394ddccc2402cfa3abd97dfba56f3587781a3d6e6ce66e65ceada14beb7664b8"
tailwind_sha256_macos_x64 := "cef8f110471e889c3c4409055cf8aff33076f58a081867b0dfc6534b290bfbb0"
tailwind_sha256_macos_arm64 := "b800b0659dc64b9f03ede5660244d9415d777d5739ae2889280877ca37be742a"
# Port the api service is published on (docker-compose.yml: "${API_PORT:-8000}:8000"). Keep
# this in sync with any API_PORT override passed to `just up`/`up-dev`.
api_port := env_var_or_default("API_PORT", "8000")
# The production entrypoint (src/phaze/entrypoint.py) unconditionally serves HTTPS with a
# self-signed internal CA (phaze-a9rr) -- there is no plain-HTTP branch, so operator recipes
# that curl the API must use https:// and trust this CA, same as docs/quick-start.md and
# README.md already do.
api_ca_cert := env_var_or_default("PHAZE_API_CA_CERT", "certs/phaze-ca.crt")
api_base := "https://localhost:" + api_port

# phaze-jktlb: the ONE place that decides which coverage reports a whole-suite run emits.
#
# WHY IT IS HERE AND NOT IN pyproject.toml, which is where it belongs by rights and where
# this bead went looking for it first. Everything coverage.py itself owns IS centralised in
# pyproject -- branch, concurrency, omit, relative_files, source, fail_under, precision,
# show_missing, and (phaze-jktlb) the json/xml output PATHS. Report SELECTION is not
# coverage.py's; `--cov-report` belongs to pytest-cov, which registers eleven command-line
# options and NOT ONE ini key, so there is no `[tool.pytest.ini_options]` setting to hold it.
# Measured against the installed pytest-cov 7.1.0, not inferred from its docs.
#
# WHY NOT `addopts`, WHICH IS pytest-cov's OWN DOCUMENTED ANSWER. It half-works and the other
# half is a trap. Measured: report selection in `addopts` is inert until a run passes `--cov`,
# so `just test` would still cost nothing -- that part is genuinely fine. But `--cov-report=`
# IS NOT A RESET, however much the pytest-cov docs read like one. Its argparse action does
# `cov_report[report_type] = file`, so an empty value merely adds the key `""` alongside
# whatever is already accumulated. With json+xml in `addopts`, `just test-bucket`'s
# `--cov-report=` suppressed nothing and BOTH artifacts were still written. Since
# `COVERAGE_FILE=.coverage.<name>` redirects only the DATA file, a single shard would then
# overwrite a full run's coverage.json -- the exact file `just check-branch-coverage` compares against.
# A missing artifact is an error you can see; a partial one wearing the right filename is a
# wrong answer you cannot. `-o addopts=` does override, but it would also drop `-m 'not
# browser'` and pull the browser suite into every shard.
#
# So: a just variable, which AC3 names as the sanctioned second-best, and which the shard
# recipes simply do not reference -- leaving their `--cov-report=` suppression working
# because nothing has accumulated for it to fail to clear.
#
# ALPHABETICAL, like every coverage flag list in this file (operator instruction 2026-08-22,
# recorded on phaze-jktlb). `term` rather than `term-missing`: `show_missing = true` in
# pyproject already adds the Missing column to a plain terminal report -- measured -- and
# naming it twice is the duplication this bead exists to remove.
cov_reports := "--cov-report=json --cov-report=term --cov-report=xml"

# phaze-7w18f: an argv-visible, per-worktree marker for every `just check` / `just check-fast`
# pytest invocation. Before this, every seat's gate ran the byte-identical `uv run pytest
# tests/ -x -q` (or its `--cov` equivalent), so a `pkill -f` pattern with no worktree path
# could not tell one seat's run from another's -- and once didn't: a same-machine agent meaning
# to stop its OWN suite matched that pattern against four concurrent runs across different
# worktrees, all exited 143 with zero test failures, and the interference was undiagnosable from
# outside the killed processes. `justfile_directory()` is this worktree's own absolute root
# (each linked worktree carries its own copy of this file), so it is unique per seat and stable
# for the run's lifetime. `--rootdir` is a genuine, documented pytest option -- not a fabricated
# flag pytest would reject -- and passing it explicitly is a NO-OP for test collection: a
# `pyproject.toml` with `[tool.pytest.ini_options]` already sits at exactly this directory, so
# pytest's own rootdir inference would already land here. The only observable effect is that the
# path now appears in `ps`/`pgrep -af` output, which is the point: a pattern ANCHORED on the
# marker -- `pgrep -af -- "--rootdir=$(git rev-parse --show-toplevel)( |\$)"` -- now matches this
# seat's pytest and no other's. The bare worktree path alone is NOT that pattern and must not be
# used as one: `-f` is an unanchored substring/regex match against the WHOLE command line, so a
# bare path both PREFIX-COLLIDES (a worktree at `.../phaze-bk9el.1` also matches
# `.../phaze-bk9el.19`, a real sibling bead id shape in this repo) and OVER-MATCHES (it hits any
# process whose argv merely contains that path -- the `sh -c '... > <worktree>/gate.log'` wrapper,
# `bh work check`/`submit`, an editor, `tail -f <worktree>/...` -- not only pytest). See CLAUDE.md's
# "Scope any `pkill -f` to the worktree path" section for the verified forms.
# Do not derive this from a seat NAME instead (e.g. `derive-validate-seat-name.sh`) -- that
# script shells out and hashes, which is failure surface a marker has no business adding; the
# worktree path is already unique and already known to `just` without a subprocess.
# tests/shared/test_validation_gate_recipes.py pins its presence on the `check`/`check-fast` test
# steps.
test_rootdir := justfile_directory()

[doc('List every recipe')]
default:
    @just --list

[doc('Install dev dependencies and build the UI stylesheet')]
[group('setup')]
install: setup build-tailwind

# phaze-gfdx: this is the bh worktree-provisioning entry point (global beadhive config's
# `worktree.init` runs `just setup` whenever a justfile is present), so it MUST be cheap and
# MUST NOT fail when GitHub is unreachable. Deliberately does NOT depend on `tailwind` (that
# recipe curls the standalone Tailwind binary from GitHub releases, chmods/verifies it, then
# compiles app.css -- slow, and a real provisioning failure if GitHub is down) and deliberately
# does NOT alias `install`. `setup` is the automation path; `install` remains the full human
# local-dev bootstrap (tailwind + uv sync) and is left unchanged.
#
# Does NOT run `pre-commit install`: bh worktrees share the main clone's .git/hooks (no
# per-worktree core.hooksPath), so installing from inside an ephemeral worktree overwrites the
# MAIN clone's shared hook and hardcodes THIS worktree's own .venv path into it as
# INSTALL_PYTHON. Once this worktree is torn down (which bh does routinely after submit) that
# path is dangling, breaking the hook for the main clone and every other worktree sharing it --
# and two worktrees provisioning concurrently would race to stomp each other's hook. Verified
# live in this worktree (phaze-gfdx): `uv run pre-commit install` reported success and wrote
# .git/hooks/pre-commit in the MAIN clone with INSTALL_PYTHON pointing at this worktree's
# ephemeral .venv. A `setup` that silently wires a hook this fragile is worse than one that
# only syncs deps, so it's left out; `just run-pre-commit` (run-all-files, no install) and manual
# `uv run pre-commit install` remain available for whoever wants hooks in a durable checkout.
# Cheap, needs no network beyond PyPI, and safe to re-run.
[doc('Sync dependencies only (bh worktree provisioning)')]
[group('setup')]
setup:
    uv sync

# Base Compose file only (docker-compose.yml).
[doc('Start the production application-server stack')]
[group('stack')]
up:
    # phaze-he8m: pre-create the ./certs bind-mount source owned by the invoking
    # operator (uid 1000). Without it, rootful dockerd auto-creates the missing
    # source dir as root:root and the uid-1000 cert bootstrap dies with
    # PermissionError writing /certs/phaze-ca.crt before uvicorn ever binds.
    mkdir -p certs
    # phaze-476w: pass -f docker-compose.yml EXPLICITLY so the dev overlay is
    # NEVER auto-merged. A bare `docker compose up` auto-merges the old
    # docker-compose.override.yml, which replaced the api command with plain-HTTP
    # `uvicorn --reload` and skipped the cert-bootstrap entrypoint. Use `just
    # up-dev` for the live-reload dev overlay.
    docker compose -f docker-compose.yml up -d

# docker-compose.yml plus the docker-compose.dev.yml overlay.
[doc('Start the application server with the live-reload overlay')]
[group('stack')]
up-dev: build-tailwind
    # phaze-476w: the dev overlay (plain-HTTP uvicorn --reload, ./src bind mount,
    # PHAZE_DEBUG=true) is now opt-in and included EXPLICITLY here — it is no
    # longer auto-merged into `just up`. It deliberately skips the cert bootstrap.
    mkdir -p certs
    docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d

# docker-compose.yml plus the docker-compose.dev.yml overlay.
[doc('Stop the live-reload development stack')]
[group('stack')]
down-dev:
    docker compose -f docker-compose.yml -f docker-compose.dev.yml down

# Standalone docker-compose.agent.yml.
[doc('Start the file-server agent stack')]
[group('stack')]
up-agent:
    # phaze-he8m: pre-create the default bind sources ./models and ./certs owned by the
    # operator (avoids a root-owned daemon-created dir). phaze-ynv6w: the worker only
    # VALIDATES ./models (or whatever MODELS_PATH names) -- it never downloads into it.
    mkdir -p models certs
    docker compose -f docker-compose.agent.yml up -d

# Standalone docker-compose.agent.yml.
[doc('Stop the file-server agent stack')]
[group('stack')]
down-agent:
    docker compose -f docker-compose.agent.yml down

# Standalone docker-compose.cloud-agent.yml.
[doc('Start the OCI A1 compute-agent stack')]
[group('stack')]
up-cloud-agent:
    # phaze-he8m: pre-create ./models and ./certs owned by the operator (uid 1000).
    mkdir -p models certs
    docker compose -f docker-compose.cloud-agent.yml up -d

# Standalone docker-compose.cloud-agent.yml.
[doc('Stop the OCI A1 compute-agent stack')]
[group('stack')]
down-cloud-agent:
    docker compose -f docker-compose.cloud-agent.yml down

# Developer convenience: docker-compose.yml plus docker-compose.agent.yml.
[doc('Start the application-server and agent stacks on one host')]
[group('stack')]
up-all:
    # phaze-he8m: pre-create ./certs (api cert bootstrap) and ./models (the default
    # models bind source; provisioned by the operator, never downloaded -- phaze-ynv6w)
    # owned by the operator (uid 1000) before the daemon auto-creates them root:root.
    mkdir -p certs models
    docker compose -f docker-compose.yml -f docker-compose.agent.yml up -d

[doc('Stop the combined application-server and agent stacks')]
[group('stack')]
down-all:
    docker compose -f docker-compose.yml -f docker-compose.agent.yml down

# Base Compose file only (docker-compose.yml).
[doc('Stop the production application-server stack')]
[group('stack')]
down:
    docker compose -f docker-compose.yml down

[doc('Follow the application-server logs')]
[group('stack')]
logs:
    docker compose -f docker-compose.yml logs -f

[doc('Rebuild and restart the application-server stack')]
[group('stack')]
rebuild:
    # phaze-ckui (phaze-476w class): pass -f docker-compose.yml EXPLICITLY, same as
    # `up`/`up-dev`/`up-all` -- a bare `docker compose up` auto-merges a stray
    # docker-compose.override.yml if one exists in the repo root.
    docker compose -f docker-compose.yml up -d --build

# Downloads the standalone Tailwind binary (NO Node), verifies its sha256, then compiles app.css.
[doc('Fetch the pinned Tailwind binary and rebuild app.css')]
[group('setup')]
build-tailwind:
    @mkdir -p src/phaze/static/css bin
    # phaze-y3iyt: the download used to be gated on EXISTENCE only (`[ ! -x ./bin/tailwindcss ]`),
    # so bumping tailwind_version (+ the sha256 pins) had no effect on any machine already holding
    # a cached binary -- every `just build-tailwind`/`up`/`up-dev`/`rebuild` kept compiling app.css with
    # the stale version forever, silently diverging from the Dockerfile css-builder stage (whose
    # cache key is the Docker layer, busted automatically by its ARG). Stamp the version that was
    # actually verified and installed next to the binary, and re-download whenever it doesn't
    # match the currently configured pin -- this also closes the residual phaze-hvzd hole where a
    # binary cached before the sha256 pins existed was never re-checked against any digest.
    @if [ ! -x ./bin/tailwindcss ] || [ "$(cat ./bin/tailwindcss.version 2>/dev/null || true)" != "{{ tailwind_version }}" ]; then \
        echo "⬇️  Downloading standalone Tailwind binary ({{ tailwind_version }})..."; \
        OS=$(uname -s | tr '[:upper:]' '[:lower:]' | sed 's/darwin/macos/'); \
        ARCH=$(uname -m | sed 's/x86_64/x64/;s/aarch64/arm64/'); \
        case "${OS}-${ARCH}" in \
            "linux-x64") TW_SHA256="{{ tailwind_sha256_linux_x64 }}" ;; \
            "linux-arm64") TW_SHA256="{{ tailwind_sha256_linux_arm64 }}" ;; \
            "macos-x64") TW_SHA256="{{ tailwind_sha256_macos_x64 }}" ;; \
            "macos-arm64") TW_SHA256="{{ tailwind_sha256_macos_arm64 }}" ;; \
            *) echo "❌ no pinned sha256 for ${OS}-${ARCH}; refusing to download unverified" >&2; exit 1 ;; \
        esac; \
        rm -f ./bin/tailwindcss.tmp ./bin/tailwindcss.version; \
        curl -fsSL --proto '=https' --tlsv1.2 --retry 3 --retry-delay 5 -o ./bin/tailwindcss.tmp \
            "https://github.com/tailwindlabs/tailwindcss/releases/download/{{ tailwind_version }}/tailwindcss-${OS}-${ARCH}" \
        && { \
            if command -v sha256sum >/dev/null 2>&1; then \
                echo "${TW_SHA256}  ./bin/tailwindcss.tmp" | sha256sum -c -; \
            elif command -v shasum >/dev/null 2>&1; then \
                echo "${TW_SHA256}  ./bin/tailwindcss.tmp" | shasum -a 256 -c -; \
            else \
                echo "❌ neither sha256sum nor shasum available to verify download" >&2; exit 1; \
            fi; \
        } \
        && chmod +x ./bin/tailwindcss.tmp \
        && ./bin/tailwindcss.tmp --help >/dev/null \
        && mv ./bin/tailwindcss.tmp ./bin/tailwindcss \
        && echo "{{ tailwind_version }}" > ./bin/tailwindcss.version \
        || { echo "❌ Tailwind download or verification failed; removing partial binary" >&2; rm -f ./bin/tailwindcss.tmp ./bin/tailwindcss.version; exit 1; }; \
    fi
    ./bin/tailwindcss -i assets/src/app.css -o src/phaze/static/css/app.css --minify

# LOCAL ITERATION ONLY -- deliberately fail-fast and quiet, and deliberately NOT the gate
# (phaze-jnj90). `-x` stops at the first failure, so a red run here characterises only the
# prefix of the suite before it; `-q` suppresses pytest_report_header, so it prints no
# `phaze test database: ...` line and CLAUDE.md's "check the database line before trusting a
# green run" is un-followable against its output. Both are fine for a tight edit/run loop and
# were NOT fine for `just check`, which is what `test-validate` below exists for. Do not
# re-point `check` at this recipe.
[doc('Fast local loop (-x -q); NOT the validation gate')]
[group('test')]
test:
    uv run pytest tests/ -x -q

# The validation-grade pytest invocation (phaze-jnj90), and what `just check` /
# `just check-all` ultimately run. Three properties are load-bearing and each one is the
# fix for a defect that shipped:
#
#   * `--cov` -- bead acceptance criteria in this repo routinely ask for a coverage
#     figure alongside "run the full hive validation". Without this the criterion is
#     structurally unsatisfiable and every developer paid a second full-suite pass to
#     recover the number. It carries no `=phaze` (phaze-jktlb): the source is
#     `source = ["phaze"]` in pyproject, a bare `--cov` measures exactly that -- verified
#     from the artifact, not from the config -- and naming it twice is two places to edit
#     and one place to forget. pyproject's `[tool.coverage.report] fail_under = 95` means
#     pytest-cov ENFORCES a 95% floor here: sub-95 coverage exits nonzero. Since
#     phaze-bk9el.21 turned `branch = true` on, the figure pytest-cov checks is the
#     COMBINED line+branch one -- measured at 98.1559% against the 95 floor, so it stays
#     armed. The LINE floors (95% repo-wide, 90% per module) are enforced explicitly by
#     `scripts/coverage_floor.py` on the next line, which names the metric in every line it
#     prints. Two gates, both armed, neither ambiguous.
#   * no `-x` -- a gate exists to characterise the WHOLE suite. Complete failure counts
#     beat a truncated prefix.
#   * no `-q` -- `-q` suppresses pytest_report_header, and that header
#     (`phaze test database: '<db>' on 127.0.0.1:5433 (from TEST_DATABASE_URL, exclusive)`)
#     is the documented proof that a run used its own isolated seat. tests/conftest.py's
#     hook promises it "on every run ... unconditionally"; under `-q` that promise was false
#     for the one command CLAUDE.md named as the real gate. Three separate agents
#     independently reinvented the same `--collect-only` workaround to recover it, which
#     proves the seat but is not a transcript of the gate's own session.
#
#   * `{{cov_reports}}` -- json, term and xml, from the single variable at the top of this
#     file. `scripts/coverage_floor.py` reads `coverage.json`, and so does `just
#     check-branch-coverage`, which is how a bead proves it did not lower branch coverage on a file
#     it touched (phaze-bk9el.21). Emitting it here is necessary but was not, by itself,
#     SUFFICIENT to make the per-bead branch check free after this gate: measured on the
#     2026-09-22/23 dispatch, `just check-branch-coverage` re-ran real tests unconditionally on every
#     invocation regardless (a cheaper selected subset, or a ~20-24 minute full-suite
#     escalation -- every invocation that dispatch actually hit escalated), because nothing
#     recorded which TREE this report was measured against, so check-branch-coverage had no way to
#     trust it (phaze-vad6y). `scripts/stamp_coverage_scope.py`, bracketing this recipe with a
#     per-run TOKEN (`--record-start` above, `--expect-token` right after this step), is what
#     closes that gap -- see its docstring and `scripts/branch_coverage_check.py`'s
#     `find_reusable_report`.
#     The xml is there so that no consumer is coupled to whichever recipe the developer
#     happened to run (phaze-jktlb): Codecov's artifact is now produced by the local gate
#     too, not only by `combine-coverage` in CI. Destinations come from pyproject, not from
#     a `:DEST` here.
#
# tests/shared/test_validation_gate_recipes.py fails the build if any of these regress.
# The validation-grade primitive the full gates reach: no -x, no -q, 95% repo-wide line floor plus
# 90% per-module line floor.
[doc('Full suite with coverage and both line floors')]
[group('gate')]
test-cov:
    #!/usr/bin/env bash
    set -euo pipefail
    # phaze-vad6y: a shebang script, not plain `just` lines, because the stamp bracket needs a
    # TOKEN threaded from --record-start to the final stamp call across this recipe's own local
    # shell state -- plain (non-shebang) `just` lines each run as their OWN separate `sh`
    # invocation, so a variable set on one line does not survive to the next (verified directly:
    # `x="hi"` on one line, `echo "$x"` on the next, in a bare recipe -- "unbound variable").
    # `|| token=""` keeps a record-start failure (HEAD unresolvable) from aborting the whole test
    # run under `set -e`; an empty token then simply never matches any marker, so the final stamp
    # call degrades to "nothing to stamp" instead of failing this recipe outright.
    token="$(uv run python scripts/stamp_coverage_scope.py --record-start)" || token=""
    uv run pytest --cov {{cov_reports}} --rootdir={{quote(test_rootdir)}}
    uv run python scripts/stamp_coverage_scope.py --expect-token "$token"
    uv run python scripts/coverage_floor.py

# The default non-browser coverage gate, split into two isolated, order-preserving local lanes.
[doc('Full coverage suite in two isolated, ordered lanes')]
[group('gate')]
test-cov-parallel:
    uv run python -m scripts.parallel_test_runner

# The local default uses the reviewed two-worker runner. It derives two stable seats from the
# worktree, provisions both through `provision-test-db-seat`, and releases them without stopping the shared
# harness. PHAZE_TEST_PARALLEL=0 is the operator escape hatch for a host that cannot safely run both
# workers; that fallback is loud and retains the existing per-worktree auto-provisioning path.
#
# A caller-exported triplet (phaze-qov36). CLAUDE.md tells every dispatched seat to export the seat
# `just provision-test-db-seat <bead>` printed, and until this bead that sent exactly those seats down the
# serial path (864 s against 622 s for two lanes, phaze-7kc20). Now the runner CLASSIFIES the
# triplet first: only one of exactly the shape `provision-test-db-seat` prints, on this harness's ports, naming
# a seat registered in the Valkey registry, and with neither CI nor PHAZE_TEST_PARALLEL=0 set, is
# split -- into `<seat>-lane-a` / `<seat>-lane-b`, each provisioned by the real `provision-test-db-seat` and
# released afterwards. The caller's own seat is not handed to either lane. Everything else is still
# an explicit environment contract and runs `test-cov` VERBATIM, provisioning nothing: CI (a 5432
# service container, and CI never runs this recipe anyway), a hand-built DSN, the shared
# `phaze_test`. The classifier prints the condition that declined it; exit 3 is "declined". Exit 5
# is a shape-perfect seat the registry contradicts (released, reclaimed, a stale Valkey index, or
# an unreadable registry): its exported Valkey DB may already belong to another live seat, so it
# fails loudly on EVERY path, serial included. The runner then takes the caller seat's own session
# lock before anything else, so a second gate on the same seat is refused (exit 4) instead of
# sharing its lanes.
# Two isolated local workers by default (also derived from a caller-exported provision-test-db-seat seat);
# a loud serial fallback otherwise.
[doc('Full coverage suite: two lanes, loud serial fallback')]
[group('gate')]
test-validate:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -n "${TEST_DATABASE_URL:-}${MIGRATIONS_TEST_DATABASE_URL:-}${PHAZE_REDIS_URL:-}" ]; then
        bash scripts/ensure-test-seat.sh
        rc=0
        seat="$(uv run python -m scripts.parallel_test_runner --classify-caller-seat \
            --pg-port "{{test_db_port}}" \
            --redis-port "{{test_valkey_port}}" \
            --redis-container "{{test_valkey_container}}")" || rc=$?
        case "$rc" in
          0)
            echo "🛣️  CALLER SEAT '${seat}': running two lanes on its derived seats '${seat}-lane-a' / '${seat}-lane-b'; the caller's own seat is not used by either lane." >&2
            uv run python -m scripts.parallel_test_runner --seat-prefix "$seat"
            ;;
          3)
            echo "↩️  SERIAL FALLBACK: the complete Postgres/Valkey triplet is caller-owned; preserving that explicit environment." >&2
            just test-cov
            ;;
          *)
            echo "❌ caller-seat classification failed (exit ${rc}); nothing was run." >&2
            exit "$rc"
            ;;
        esac
    elif [ "${PHAZE_TEST_PARALLEL:-1}" != "1" ]; then
        echo "↩️  SERIAL FALLBACK: PHAZE_TEST_PARALLEL=${PHAZE_TEST_PARALLEL}; two-worker local execution is disabled." >&2
        just test-validate-serial
    else
        echo "⚡ TWO-WORKER COVERAGE: provisioning two isolated local seats with exact ordered manifests." >&2
        just test-cov-parallel
    fi

# The serial full-coverage gate, with the existing safe per-worktree auto-provisioning.
[doc('Full coverage suite on one auto-provisioned seat')]
[group('gate')]
test-validate-serial:
    #!/usr/bin/env bash
    set -euo pipefail
    seat="$(bash scripts/derive-validate-seat-name.sh)"
    echo "🪑 Serial fallback resolves this worktree's seat '${seat}' without replacing caller-owned settings." >&2
    eval "$(bash scripts/ensure-test-seat.sh \
        "$seat" \
        "{{test_db_container}}" \
        "{{test_db_port}}" \
        "{{test_valkey_container}}" \
        "{{test_valkey_port}}" \
        "{{test_valkey_databases}}" \
        "$(git rev-parse --show-toplevel 2>/dev/null || echo "$PWD")")"
    just test-cov

# THE CHANGE-DRIVEN TEST STEP (phaze-pv3kk). `just check-fast` runs this, and the phaze rig's
# `work.validate_cmd` points at `check-fast`, so this is what `bh work check`, `bh work submit`,
# `bh work merge` and `bh work merge-main` execute. `molecule` -- `bh work finish` -- is the ONLY
# boundary that still runs the whole suite (`just check-all`).
#
# Operator decision 2026-08-25: "use repowise tests_to_run for phaze-pv3kk. While this may produce
# longer than 5 minutes, it is selecting the right set of tests for the change." So there is no time
# budget here on purpose. Selecting the RIGHT tests beats selecting a fixed number of them quickly.
#
# FOUR OUTCOMES. scripts/select_impacted_tests.py prints a verdict and exits 0 / 3 / 1 / 4:
#
#   run       the selector had coverage-backed answers -> run the floor plus the selection
#   escalate  the selector CANNOT speak for this change -> run the FULL gate instead
#   fail      something is wrong that neither running nor escalating fixes (e.g. a dirty worktree)
#   docs      every changed path is prose -> run the PROSE FLOOR, not the suite (phaze-fqfds)
#
# THE DOCS PATH RUNS tests/docs_floor.txt AND NOTHING ELSE -- 193 tests, 9.4-9.9 s, against the
# suite's ~21 minutes (measured 2026-08-25, seat `docsgate`). The operator's answer here was
# PERMISSION, not a mandate: "for docs only changes, no tests are needed!", clarified as "if tests
# run, ok; if they don't also fine" (durable record: bead phaze-fqfds's comments). So WHAT runs is
# an engineering choice, revisable on engineering grounds.
#
# The choice: run every test module that reads tracked prose. Startup dominates at this size, so
# the COMPLETE set costs ~4.5 s more than the three ADR/attribution guards alone -- and a curated
# three would have sailed past a break in docs/runbook.md, docs/configuration.md or
# docs/k8s-burst.md while announcing that "the prose guards ran". A gate whose output overstates
# its coverage is the defect this repo has already paid for twice. Running NOTHING was the other
# real option; 9.6 s was not a saving worth the phaze-f70y9 gap. CI now runs the full test workflow
# for docs-only pushes and PRs (phaze-1cwgr), while this local gate retains its prose floor.
#
# tests/docs_floor.txt is DERIVED: tests/shared/test_fast_gate.py fails the build when a test
# module references a prose path and is missing from it. Do not hand-prune it.
#
# The classification is a strict ALLOW-LIST -- `.md` only, only at the repo root or under docs/,
# .planning/ or design/, only at mode 100644, every entry of the diff, renames on both ends. A
# negation ("not a .py file") would hand the docs path to this justfile, to pyproject.toml, to
# every YAML and every template. Read is_docs_path()/docs_only() in that script and the allow-list
# section of tests/shared/test_fast_gate.py before widening any of it.
#
# ESCALATION IS NOT A FALLBACK BOLTED ON FOR SAFETY -- it is the only honest answer to the states
# `repowise impacted-tests` reports with EXIT 0 AND AN EMPTY SELECTION: no index (the default in a
# bh worktree, since the map lives in the main clone), an empty map, `unknown_files` (every Jinja
# template, pyproject and this justfile), and the three inference tiers repowise itself says "may
# not be read as coverage". Piped naively into pytest each of those runs zero tests and reports
# green. Read that script's docstring before changing anything here; all six failure modes are
# written out with the measurements behind them.
#
# NO `--cov` ON THE SELECTED RUN (operator decision 2026-08-25, bead phaze-pv3kk; answer as given:
# "No coverage gate on the fast suite -- keep it where the full suite runs").
# A subset's figure is meaningless against the 95% floor and must not be quotable as one, and a
# `coverage.json` written here would overwrite the artifact `just check-branch-coverage` reads. The separate
# check-branch-coverage recipe collects scoped branch evidence when needed (phaze-6e2hj).
#
# repowise is READ here and never written. Its coverage still comes only from `just
# refresh-repowise-coverage` and `just refresh-repowise-coverage-ci`, so the "not for repowise" constraint holds.
# The `check-fast` test step (`bh work check` / `submit` / `merge`): the tests repowise says the diff
# touches plus the always-run floor, escalating to the FULL suite whenever the selector cannot
# speak for the change. No coverage.
[doc('Change-selected tests; escalates to the full suite')]
[group('gate')]
test-fast:
    #!/usr/bin/env bash
    set -euo pipefail

    # Provisioning is DEFERRED into the branches that actually run pytest (phaze-fqfds), so a
    # selector refusal costs no container start at all. The escalation branch needs no call
    # either -- `just test-validate` runs this same derivation, so it lands on the same seat name
    # for this worktree. The docs branch DOES call it: those tests touch no database, but
    # `pytest_sessionstart` still takes the session lock, and a transcript whose header reads
    # `unlocked (Postgres unreachable or bypass set)` is one CLAUDE.md trains readers to distrust.
    ensure_seat() {
        seat="$(bash scripts/derive-validate-seat-name.sh)"
        eval "$(bash scripts/ensure-test-seat.sh \
            "$seat" \
            "{{test_db_container}}" \
            "{{test_db_port}}" \
            "{{test_valkey_container}}" \
            "{{test_valkey_port}}" \
            "{{test_valkey_databases}}" \
            "$(git rev-parse --show-toplevel 2>/dev/null || echo "$PWD")")"
    }

    # Kept INSIDE the worktree, which is per-bead by construction (phaze-rlshw): the scratchpad is
    # per-SESSION, so concurrent seats of one dispatch share it and would clobber each other's
    # selection here.
    selection="$(git rev-parse --show-toplevel)/.fast-selection.txt"

    # `|| rc=$?` rather than a bare call: under `set -e` a nonzero exit would abort before the
    # verdict could be read, and exit 3 is a normal, expected outcome rather than an error.
    rc=0
    verdict="$(uv run python scripts/select_impacted_tests.py --floor tests/fast_floor.txt --docs-floor tests/docs_floor.txt --out "$selection")" || rc=$?
    echo "🎯 selector: ${verdict}"

    case "$rc" in
      0)
        mapfile -t fast_args < "$selection"
        if [ "${#fast_args[@]}" -eq 0 ]; then
            echo "❌ the selector reported success over an empty selection — refusing to report a green gate." >&2
            exit 1
        fi
        ensure_seat
        started=$SECONDS
        uv run pytest "${fast_args[@]}" --rootdir={{quote(test_rootdir)}}
        echo "⏱️  just test-fast: ${#fast_args[@]} selected in $((SECONDS - started))s. NOT the full suite — \`just check\` is."
        ;;
      3)
        # Loud, and it names its cause: a gate that silently swaps to the full suite is a
        # twenty-minute surprise with no explanation, and the next seat "optimises" it away.
        echo "⏫ FAST-GATE-ESCALATION: ${verdict#escalate }"
        echo "   Running the FULL suite instead. This is the designed behaviour, not a failure —"
        echo "   the selector discarded what it could not measure rather than running a guess."
        # Also recorded durably, because the transcript is per-run and the question this answers is
        # a trend one: if the fast gate is escalating on most beads, that is a fact about how stale
        # the coverage map has become (`just refresh-repowise-coverage` refreshes it), and nobody should
        # have to rediscover it by reading twenty transcripts. `.git/` is shared by every worktree
        # of this clone and is never tracked, so the log outlives the ephemeral bead worktree that
        # wrote it. One short append per escalation; concurrent seats interleave lines, not bytes.
        printf '%s\t%s\t%s\n' \
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
            "$(git rev-parse --abbrev-ref HEAD)" \
            "${verdict#escalate }" \
            >> "$(git rev-parse --git-common-dir)/fast-gate-escalations.log" || true
        just test-validate
        ;;
      4)
        # Loud for the same reason the escalation is: this arm deliberately does NOT run the suite,
        # and the only thing separating a narrowed gate from the phaze-jnj90 defect is that it says
        # so in its own transcript. Do not quieten it, and do not prune the floor to "just the ADR
        # guards" -- see the header above for why the curated version was measured and rejected.
        echo "📄 DOCS-ONLY: ${verdict#docs }"
        echo "   Running tests/docs_floor.txt -- every test module that reads tracked prose -- and"
        echo "   NOT the suite. Ruff and mypy ran above. CI runs its full test workflow"
        echo "   on docs-only pushes and PRs (phaze-1cwgr)."
        mapfile -t docs_args < "$selection"
        if [ "${#docs_args[@]}" -eq 0 ]; then
            echo "❌ the prose floor is empty — refusing to report a green gate over zero tests." >&2
            exit 1
        fi
        ensure_seat
        started=$SECONDS
        uv run pytest "${docs_args[@]}" --rootdir={{quote(test_rootdir)}}
        echo "⏱️  just test-fast: ${#docs_args[@]} prose-guard module(s) in $((SECONDS - started))s. NOT the full suite."
        # Durable, same argument as the escalation log: "how often does this gate narrow itself"
        # is a trend question, and a per-run transcript cannot answer it. `.git/` is shared by
        # every worktree of this clone and never tracked, so it outlives the bead worktree.
        printf '%s\t%s\t%s\n' \
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
            "$(git rev-parse --abbrev-ref HEAD)" \
            "${verdict#docs }" \
            >> "$(git rev-parse --git-common-dir)/fast-gate-docs-runs.log" || true
        ;;
      *)
        echo "❌ the test selector failed (exit ${rc}); no verdict was produced and nothing was run." >&2
        exit "$rc"
        ;;
    esac

# phaze-tzy6s.14: the real-browser suite. Boots the actual app (uvicorn + real lifespan + real
# Alembic migrations) against its OWN database, derived from this worktree's TEST_DATABASE_URL seat
# by appending `_browser`, and drives it with Playwright.
#
# Playwright is pinned in pyproject.toml's development-only `browser` dependency group. Keeping the
# runner and browser revision in uv.lock prevents the browser toolchain from changing under an
# unchanged commit. Browser binaries
# are a one-off install:
#
#     just install-test-browser     # once per machine
#     just up-test-db                  # the shared Postgres/Valkey harness must be up
#     just test-browser
#
# `-m browser` overrides the `addopts = "-m 'not browser'"` default that keeps this suite out of a
# bare `uv run pytest`.
[doc('Install Chromium for the browser suite (once per machine)')]
[group('test')]
install-test-browser:
    uv run --group browser playwright install --with-deps chromium

# CI runners already contain Chromium's shared libraries. Installing only Playwright's pinned
# headless shell avoids the unconditional apt-get update performed by `install --with-deps`, which
# can hang on an unhealthy Ubuntu mirror even when the browser cache hits.
# No apt/system dependency changes.
[doc('Install only the pinned headless Chromium (CI)')]
[group('ci')]
install-test-browser-ci:
    uv run --group browser playwright install --only-shell chromium

# Depends on `tailwind` deliberately. Without the compiled src/phaze/static/css/app.css the app
# serves an UNSTYLED page: every asset request 404s and every layout assertion (drawer visibility,
# horizontal overflow, touch targets) becomes meaningless while still reporting green, because an
# unstyled document trivially satisfies "does not overflow". The first run of this suite passed the
# overflow test for exactly that reason. A browser suite with no CSS is worse than none.
# Needs `just up-test-db` up; the suite is excluded from the default run.
#
# PATHS (phaze-68agn.4) narrows the run to one CI matrix leg: `just test-browser tests/browser/test_x.py`
# or `just test-browser "tests/browser --ignore=tests/browser/test_x.py"`. With no argument the recipe runs
# the complete suite, exactly as before -- that is what a local run and the matrix's remainder leg rely on.
# CI passes each leg's `paths` from the `browser` job's matrix in .github/workflows/tests.yml.
[doc('Run the Playwright suite or one CI leg (needs up-test-db)')]
[group('test')]
test-browser *PATHS: build-tailwind
    uv run --group browser pytest {{ if PATHS == "" { "tests/browser tests/shared/test_tailwind_source_parity.py" } else { PATHS } }} -m browser -q

# PHAZE_COVERAGE_GREENLET=greenlet is REQUIRED alongside --cov-context=test (phaze-bein3): without
# it coverage.py runs on sys.monitoring, which records only the first test per line. See the
# coverage run table in pyproject.toml.
#
# --cov-context=test is REQUIRED: the binary .coverage shards are the only CI artifacts
# that can retain pytest's per-test execution contexts. `coverage combine` preserves those
# contexts, which lets a downloaded combined report build repowise's test-to-code map.
# coverage.xml is still required for per-file totals, but Cobertura cannot carry contexts.
#
# --cov-fail-under=0 is REQUIRED: a single shard only exercises a fraction of
# phaze, so pytest-cov auto-enforcing pyproject's global fail_under gate against a
# shard's PARTIAL coverage would fail every leg (exit 1) before the shard is uploaded,
# and the combine job (needs: [test]) would never run. The global gate is enforced
# once, on the COMBINED number, by `combine-coverage`.
#
# PATHS is one or more space-separated `tests/...` paths or `--ignore=tests/...` exclusions
# (phaze-crq9k: the CI matrix is driven off tests/ci_shards.json, whose entries can split a
# single tests/<bucket> directory into several parallel shards, e.g. "tests/shared/core" and
# "tests/shared --ignore=tests/shared/core"). NAME is only the shard label used for the
# .coverage.<NAME> shard filename -- it no longer has to equal a directory name.
#
# THIS RECIPE DELIBERATELY DOES NOT USE {{cov_reports}}. Acceptance criterion 4 -- "JSON and XML
# are emitted by every coverage-producing recipe" -- was narrowed to whole-suite recipes by an
# operator decision taken on 2026-08-22 and recorded on bead phaze-jktlb, which is the durable
# record and carries the question as put and the answer as given.
#
# THE EVIDENCE BEHIND THAT DECISION, because the exclusion looks like laziness without it. A shard
# measures a fraction of phaze and nothing consumes a per-shard report -- but the deciding fact is
# that `COVERAGE_FILE` redirects only the binary DATA file, measured. A shard's json/xml would
# still land on the SHARED `coverage.json`/`coverage.xml` names and overwrite a full run's, and
# `just check-branch-coverage` reads exactly that coverage.json. So emitting them turns "no report yet" --
# an error you can see -- into "a report covering one eleventh of the repo", a wrong answer you
# cannot. The shard's whole contract is to defer every judgement to the combined number, which is
# the same reasoning `--cov-fail-under=0` already encodes.
#
# Pinned by `test_running_the_shard_flag_set_actually_writes_no_report`, which RUNS these flags
# rather than reading them, because `--cov-report=` looks like a reset and is not one.
#
# phaze-gurn3: `-o faulthandler_timeout=300` is a BACKSTOP, not a fix. Under `-q` a hung test
# prints nothing, so three CI hangs of the shared-telemetry shard burned the 15-minute job limit
# without naming a test. Any test still running after 300 s now gets every thread's stack dumped
# to the log, test function included; the run is not stopped or failed, so a legitimately slow
# test that trips it costs only log noise. In all three hangs the stuck test started 3m38s-3m40s
# into the job, so a 300 s threshold dumps with about 6 minutes of the 15-minute limit to spare.
# One or more test paths; MODE is serial or parallel.
[doc('Run one CI test shard into .coverage.<NAME>')]
[group('ci')]
test-bucket NAME PATHS MODE="serial":
    #!/usr/bin/env bash
    set -euo pipefail
    name="$1"
    paths="$2"
    mode="$3"
    [[ "$name" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || { echo "❌ bucket NAME must be a lowercase identifier" >&2; exit 2; }
    read -r -a path_args <<<"$paths"
    ((${#path_args[@]} > 0)) || { echo "❌ PATHS must name at least one tests/... path" >&2; exit 2; }
    for path in "${path_args[@]}"; do
        [[ "$path" =~ ^tests/[A-Za-z0-9_./-]+$ || "$path" =~ ^--ignore=tests/[A-Za-z0-9_./-]+$ ]] || {
            echo "❌ invalid test path or exclusion: $path" >&2
            exit 2
        }
    done
    case "$mode" in
        serial) xdist_args=() ;;
        parallel) xdist_args=(-n auto) ;;
        *) echo "❌ MODE must be serial or parallel" >&2; exit 2 ;;
    esac
    PHAZE_COVERAGE_GREENLET=greenlet COVERAGE_FILE=".coverage.${name}" uv run pytest "${path_args[@]}" "${xdist_args[@]}" --cov --cov-context=test --cov-fail-under=0 --cov-report= --junitxml=junit.xml -o junit_family=legacy -o faulthandler_timeout=300 -q

# phaze-bk9el.21 -- READ THIS BEFORE CHANGING EITHER `--fail-under` HERE OR IN pyproject.
#
# `branch = true` changed what `coverage report --fail-under=95` MEASURES, without changing the
# number. With branches on, coverage.py's total is the COMBINED
# `(covered_lines + covered_branches) / (num_statements + num_branches)`, and there is no option to
# make it line-only (verified against coverage 7.15.4). `coverage xml` and `coverage json` honour
# the same config value, so all three steps read the combined figure.
#
# MEASURED on the full suite, 2026-08-21, so this is not left to inference:
#     statements 17554/17771 = 98.7789%   branches 3684/3866 = 95.2923%   combined 21238/21637 = 98.1559%
# The combined figure clears the 95 floor by 3.16 points, so leaving this armed costs nothing and
# keeps the two gate sites in lockstep -- which `tests/shared/test_coverage_gate.py` requires,
# because a `--fail-under` on the CLI silently overrides pyproject's config value.
#
# What criterion 3's "the repo-wide gate stays on LINES at 95%" is satisfied by is the NEXT line:
# `coverage_floor.py` reads `percent_statements_covered` explicitly and enforces 95% repo-wide plus
# 90% per module on lines. That distinction is not academic at the per-module level -- measured, ONE
# module differs between the two metrics (`src/phaze/routers/duplicates.py`: 91.20% statements,
# 75.00% branches, 88.59% combined), so a per-module floor left on the combined number would fail a
# module that has regressed nothing. Nothing here is disarmed; the line gate is simply explicit.
# THE PER-BEAD BRANCH GATE (phaze-bk9el.21, phaze-6e2hj, phaze-vad6y). Run it from your bead's
# worktree after check-fast. If a coverage.json / .fast-coverage.json already matches this exact
# tree -- a CLEAN working tree at the START of the run that produced it, and HEAD unchanged for
# its whole duration -- it reuses that, no test run at all. A tree that is dirty RIGHT NOW is never
# reused, and a selected-subset fallback still can't judge it either (exit 2: the check needs an
# exact, git-addressable tree to compare against) -- but an ESCALATION to the full suite is the one
# path that still judges a dirty tree: its coverage.json comes back unstamped (dirty at start), and
# an absent stamp reads as "unmeasured for freshness", not "refuse", so the file gets scored
# against the baseline anyway. Otherwise it reruns the selected tests under branch instrumentation,
# writing a separate .fast-coverage.json, or escalates to the full suite when the selection can't
# speak for the diff (`_test-branch-scoped`, unchanged). A scoped run below the full baseline is
# unjudgeable and fails closed either way.
#
# It checks ONLY the `src/phaze/**.py` files your bead changed against `--base-ref` (committed,
# staged and unstaged changes all count, so the FILE SELECTION itself is useful mid-flight and not
# just at submit -- even though, per above, artifact REUSE is not: a dirty tree still exits 2), and
# it names every file it checked. The rule is one-directional: raising branch coverage is welcome,
# holding it steady is fine, LOWERING it against the recorded baseline fails. It reports the
# uncovered branch LINE NUMBERS, not just a percentage, so the answer is actionable.
#
# It FAILS CLOSED on a missing baseline: if the check could not perform a comparison, it did not
# pass. The baseline is written by phaze-bk9el.1 (`just check-branch-coverage --write-baseline`), and that
# one bead -- which cannot be blocked by a check consuming the artifact it exists to produce --
# passes `--allow-missing-baseline` explicitly. Nothing else should: an exemption at the call site
# is auditable, one baked into the default is invisible to the twelve wave-2 beads downstream, and
# "exit 0 having measured nothing" is the same defect class as phaze-jnj90 and phaze-nqawu.
#
# Why this and not a repo-wide branch floor: branch coverage sits below the line figure on most of
# this repo, so a repo-wide branch gate fails on day one and the backfill dwarfs the work it was
# protecting. Per-bead is where a refactor can actually regress branches -- decomposing a function
# or flattening a nest keeps every LINE executing and changes only the branch combinations, which
# is the one regression class line coverage structurally cannot see.
# Per-bead branch-coverage gate over the src/phaze files this bead touched.
[doc('Fail if this bead added uncovered branches it touched')]
[group('gate')]
check-branch-coverage *flags:
    #!/usr/bin/env bash
    set -euo pipefail
    # phaze-vad6y: the reuse-or-run decision lives in scripts/branch_coverage_check.py itself
    # (find_reusable_report / run_scoped_evidence_pass), not here. It reuses a same-tree
    # coverage.json / .fast-coverage.json when one exists and says so; only when none does does
    # it shell back out to `just _test-branch-scoped`, exactly as this recipe used to do
    # unconditionally -- which is what made "free after any check" false: nothing ever checked.
    # Trust boundary: these are operator-authored check-branch-coverage CLI arguments, forwarded as
    # discrete argv entries. "$@" is never reparsed as shell syntax.
    uv run python scripts/branch_coverage_check.py "$@"

# Never applies the repo-wide line floor to a subset.
[doc('Collect selected-test evidence for check-branch-coverage')]
[group('gate')]
_test-branch-scoped:
    #!/usr/bin/env bash
    set -euo pipefail
    rm -f .fast-coverage.json .coverage.fast
    selection="$(git rev-parse --show-toplevel)/.fast-selection.txt"
    rc=0
    verdict="$(uv run python scripts/select_impacted_tests.py --floor tests/fast_floor.txt --docs-floor tests/docs_floor.txt --out "$selection")" || rc=$?
    case "$rc" in
      0)
        mapfile -t fast_args < "$selection"
        ((${#fast_args[@]} > 0)) || { echo "❌ empty branch selection" >&2; exit 1; }
        seat="$(bash scripts/derive-validate-seat-name.sh)"
        eval "$(bash scripts/ensure-test-seat.sh \
            "$seat" \
            "{{test_db_container}}" \
            "{{test_db_port}}" \
            "{{test_valkey_container}}" \
            "{{test_valkey_port}}" \
            "{{test_valkey_databases}}" \
            "$(git rev-parse --show-toplevel)")"
        COVERAGE_FILE=.coverage.fast uv run pytest "${fast_args[@]}" --cov --cov-report= --cov-fail-under=0
        uv run python scripts/write_fast_coverage.py
        ;;
      3)
        echo "⏫ BRANCH-ESCALATION: ${verdict#escalate }"
        just test-validate
        ;;
      4)
        echo "📄 No source files changed; no branch evidence needed."
        ;;
      *)
        echo "❌ branch test selector failed (exit ${rc}): ${verdict}" >&2
        exit "$rc"
        ;;
    esac

# ORDERING (phaze-jktlb). `combine` first because everything else reads what it writes; then the
# ARTIFACTS, alphabetically; then the GATES. That artifacts-before-gates split is a deliberate
# departure from straight alphabetical order -- `report` sorts between `json` and `xml` -- and the
# reason is that a coverage failure must still leave behind the two reports that explain WHICH
# module dropped. Gate first and a red run destroys its own evidence.
#
# NOT `stamp_coverage_scope.py` (phaze-vad6y). An earlier draft of that bead bracketed this recipe
# with `--record-start` / a plain stamp call, matching `test-cov`. That was wrong and has been
# removed: each shard (`test-bucket`) runs pytest SEPARATELY, at its own moment, with no promise
# the tree was clean or unchanging during any one shard's run, and `combine` itself never runs
# pytest -- it only merges already-written `.coverage.*` data files after every shard has already
# finished. A bracket placed around `combine`/`json` here would describe "was the tree clean when
# `combine` started", a fact with no relationship to what any shard actually measured, stamping
# the WRONG tree with false confidence. See `scripts/stamp_coverage_scope.py`'s own docstring
# ("WHY NOT `combine-coverage`") for the full reasoning. CI does not upload `coverage.json` either,
# so nothing downstream would have read a stamp here regardless.
#
# `--fail-under=0` on the two artifact steps (phaze-jktlb). Without it they inherit pyproject's
# `fail_under = 95`, and a report writer WRITES its file and only then exits nonzero on the floor
# -- so the recipe aborts partway through the artifacts, before `coverage report` and before
# `coverage_floor.py`, i.e. before either real gate has spoken.
#
# MEASURED, not argued (phaze-jktlb, over deliberately partial shards): the pre-jktlb ordering
# `xml` / `json` / `report` failed at `coverage xml` and left coverage.xml on disk with NO
# coverage.json at all. coverage.json is the file `scripts/coverage_floor.py` and
# `just check-branch-coverage` read, so a sub-floor combine destroyed the artifact you need to find out
# WHICH module dropped, and reported it as a report writer exiting nonzero rather than as a named
# module below its floor. This was never a false green -- it failed, loudly, at the wrong thing.
# With the flags, the same partial-shard combine wrote both reports in full and then failed at
# `coverage report --fail-under=95` with "total of 47.56 is less than fail-under=95.00".
# The floor is enforced on the last two lines, deliberately and by name, and nowhere else.
# Writes coverage.json + coverage.xml, then enforces 95% line total + 90% per-module lines.
[doc('Combine CI shard coverage and enforce the line floors')]
[group('ci')]
combine-coverage:
    uv run coverage combine
    uv run coverage json --fail-under=0
    uv run coverage xml --fail-under=0
    uv run coverage report --fail-under=95
    uv run python scripts/coverage_floor.py

# phaze-2rgq2: refreshing the coverage repowise folds into its health scores is a FIVE-command
# path, and two of those commands are invisible from the tools' own output. Encoding it here is
# the point of the recipe. Verifying it end to end turned up two more, so there are now THREE
# silent-partial shapes and one command whose green output means nothing. Read all of it before
# changing any of it -- every claim below was measured on this repo, not inferred.
#
# WHY BOTH INGESTS. `repowise coverage add .coverage` and
# `coverage xml && repowise coverage add coverage.xml` are NOT alternatives -- they populate two
# DIFFERENT tables, and doing only the first is a silent partial success. The .coverage report
# carries per-test CONTEXTS but no per-file line totals, so that ingest builds the test-to-code map
# (29317 test->file records when this was measured) and nothing else. It prints "Built the
# test-to-code map: N test->file record(s)" and `repowise coverage status` then renders a populated
# map, so every surface says success -- while `line_coverage_pct` stays NULL, `get_health` reports
# coverage {file_count: 0}, and the `untested_hotspot` biomarker keeps firing on files that are
# 96-100% covered. Only the Cobertura coverage.xml populates the per-file table (249 files, 98.4%).
# Conversely coverage.xml carries no contexts, so it can never build the map -- and an empty map
# makes `get_risk`'s tests_to_run and the impacted-tests skill return nothing, which reads as "no
# tests" when it means "unknown". Hence: both, always, and the run FAILS if the second one does
# not land. Exiting 0 with only the map is precisely the state that looks correct while leaving
# every health score wrong.
#
# WHY THE COMMIT PAIRING. Health findings carry line numbers. An index built at commit A paired
# with coverage measured at commit B maps coverage onto lines that have moved. The suite takes ~21
# minutes -- long enough that `main` advanced twice within an hour during the session that filed
# this bead -- so the script pins HEAD before the run, refuses on modified tracked files, warns on
# untracked ones, and fails if HEAD moved by the end.
#
# `ingested_commit_sha` is NOT the field that settles this, however much it looks like it.
# repowise stamps it from `repositories.head_commit`, which `repowise init` sets and
# `repowise update` never refreshes -- it advances `churn_anchor_sha` and state.json's
# `last_sync_commit` instead. Measured here: an update to 85111c59, with git HEAD and
# last_sync_commit BOTH at 85111c59, still stamped a days-old 1c85e2ec on a correct 249-of-249
# ingest. The first version of this gate failed on that and was wrong to -- it would red every
# incrementally-updated repo. The gate now pairs on evidence repowise does maintain
# (`last_sync_commit` == HEAD) plus INGEST FRESHNESS (both `ingested_at` newer than the run's
# start), and treats a stale sha as a note. A MISSING sha still fails: that shape is a broken
# repository registration, and it is how the first verification run got caught.
#
# TRAP 3, AND IT IS WORSE THAN TRAP 1. `repowise coverage add` maps the report's paths onto the
# files it has INDEXED, keeps whatever maps, prints "N report file(s) did not map to the repo tree"
# as a NOTE, and exits 0. Measured: a run that mapped 1 of 249 files and 26 of 29,334 test->file
# pairs reported success on every surface. Trap 1 leaves `line_coverage_pct` NULL, which reads as
# missing; trap 3 fills it in with a plausible number computed from almost nothing, which reads as
# FINE. A reader who only knows traps 1 and 2 will believe a wrong percentage. Hence the gate takes
# `--coverage-xml` and fails when fewer files mapped than the report contains. (Cause, if you hit
# it: repowise keys its index on the repo's ABSOLUTE path. A checkout at a new path gets a NEW,
# EMPTY repository row from `repowise update`, and coverage then maps against that.)
#
# `repowise status` IS NOT A VALIDITY CHECK, and this is the one to remember when wiring CI
# (phaze-6it9k). During the 1-of-249 run it reported `indexed: true`, the CORRECT
# `last_sync_commit`, and `file_count: 2251` -- every signal green while the ingest could map 9
# files. `repowise health --format json` is no better: it re-parses the working tree and reported
# `file_count: 2251` against a repository row holding nothing. `repowise context` on a known file
# also still succeeds. Nothing available fails early, which is why this recipe fails LATE, after
# the suite, by deliberate design rather than omission -- and why the gate reads the stored state
# back instead of trusting an exit code.
#
# THE EXIT CODE OF THE INGEST CARRIES NO INFORMATION. `repowise coverage add` exits 0 even when it
# ingests NOTHING and prints "No indexed files found -- run `repowise init` first" -- verified
# directly, and it exits 0 on the partial mappings above too. Checking `$?` after it therefore
# proves precisely nothing; the ONLY way to know a refresh worked is to read the stored state back,
# which is what the gate does. Anyone automating this later will otherwise check `$?` and believe it.
#
# Per-file health is `repowise health --file <path> --format json` (or the MCP `get_health`). The
# positional argument to `repowise health` is a REPO PATH, so `repowise health src/phaze/foo.py`
# fails with `Not a directory: .../foo.py/.repowise` and then prints a misleading "Healthy 10.0/10".
# Reindex, run the suite with per-test coverage contexts, ingest BOTH coverage artifacts, fold into
# health. Pass a seat name to auto-provision an isolated test DB.
[doc('Refresh repowise from a local coverage run (~21 min)')]
[group('repowise')]
refresh-repowise-coverage seat="":
    @bash scripts/repowise-coverage.sh {{quote(seat)}}

# Reuse CI's combined coverage without re-running the 21-minute suite. The workflow run is the
# source-of-truth for BOTH inputs: its head SHA is temporarily checked out at this durable repo
# path for `repowise update`, and its own `coverage-combined` artifact supplies .coverage plus
# coverage.xml. The script restores the caller's branch even on failure; the durable Repowise
# index intentionally remains at the selected run SHA so source lines and coverage never drift.
#
# With no argument, the newest successful `CI` push on main is selected. Pass a numeric Actions
# run ID to reproduce an older successful main run. Pull-request, failed, incomplete, expired,
# mismatched, or artifact-less runs are rejected before the checkout/index is changed.
# Latest successful main run by default, or pass an exact Actions run ID.
[doc('Refresh repowise from a CI coverage artifact')]
[group('repowise')]
refresh-repowise-coverage-ci run_id="":
    @uv run python scripts/repowise_coverage_from_ci.py {{quote(run_id)}}

# Newline-delimited changed files on stdin; feeds the CI docs-only skip gate (CI-04).
[doc('Classify stdin paths as code-changed=true|false')]
[group('ci')]
detect-code-changes:
    @bash scripts/classify-changed-files.sh

# Ports PHAZE_TEST_DB_PORT / PHAZE_TEST_VALKEY_PORT, defaults 5433 / 6380.
[doc('Start or reuse the shared test Postgres and Valkey')]
[group('harness')]
up-test-db:
    #!/usr/bin/env bash
    set -euo pipefail
    container="{{test_db_container}}"
    port="{{test_db_port}}"
    valkey_container="{{test_valkey_container}}"
    valkey_port="{{test_valkey_port}}"
    # Race-safe bootstrap (phaze-20vd): this recipe is invoked concurrently from multiple
    # worktrees, so the create path must never `docker rm -f` a container we merely
    # observed as absent -- a sibling invocation may have created (or be about to create)
    # it in the window between our inspect and our own action, and `rm -f`ing it would wipe
    # that sibling's freshly-provisioned databases out from under it. Instead: try `docker
    # start` (a no-op success if a stopped container of this name already exists), then
    # fall back to `docker run`. If a racing sibling's `docker run` wins in that same
    # window, ours fails with docker's "name already in use" -- that is the expected LOSER
    # path here, not a fatal error: fall through (via run_or_yield below) and let the
    # readiness wait further down confirm the winner's container came up.
    run_or_yield() {
        local name="$1" verb="$2"
        shift 2
        local run_err
        run_err="$(mktemp)"
        if docker run -d --name "$name" "$@" >/dev/null 2>"$run_err"; then
            rm -f "$run_err"
            return 0
        fi
        if grep -q "is already in use" "$run_err"; then
            echo "🔁 ${name} was ${verb} by a concurrent invocation; continuing"
            rm -f "$run_err"
            return 0
        fi
        cat "$run_err" >&2
        rm -f "$run_err"
        return 1
    }
    # phaze-3yznp: `docker start` resurrects a container with whatever image/port it was
    # ORIGINALLY created with -- it carries none of the currently-configured knobs (unlike
    # `docker run`, which gets every one as an argument). A container left over from before a
    # postgres_image bump, or created under a different PHAZE_TEST_DB_PORT/
    # PHAZE_TEST_VALKEY_PORT, is silently reused while the surrounding echo asserts the
    # CURRENTLY configured values -- and the in-container pg_isready probe below is blind to
    # the host-port mismatch. Verify a reused container's actual image/port before trusting it.
    verify_reused_container() {
        local name="$1" want_image="$2" want_hostport="$3" container_port="$4"
        local got_image got_hostport
        got_image="$(docker inspect -f '{{{{.Config.Image}}' "$name" 2>/dev/null || echo '')"
        got_hostport="$(docker port "$name" "$container_port" 2>/dev/null | head -n1 | sed -E 's/.*:([0-9]+)$/\1/')"
        if [ "$got_image" != "$want_image" ] || [ "$got_hostport" != "$want_hostport" ]; then
            echo "❌ Existing ${name} does not match the configured image/port." >&2
            echo "   configured: image=${want_image} host-port=${want_hostport}" >&2
            echo "   actual:     image=${got_image:-<unknown>} host-port=${got_hostport:-<unknown>}" >&2
            echo "   'docker start' reuses whatever image/port the container was created with;" >&2
            echo "   it does not pick up a postgres_image bump or a port override." >&2
            echo "   Run 'just down-test-db' (PHAZE_TEST_DB_FORCE_DOWN=1 if it reports busy), then retry." >&2
            exit 1
        fi
    }
    if [ "$(docker inspect -f '{{{{.State.Running}}' "$container" 2>/dev/null || echo false)" = "true" ]; then
        verify_reused_container "$container" "{{postgres_image}}" "$port" "5432/tcp"
        echo "🐘 ${container} already running on port ${port}"
    else
        echo "🐘 Starting ${container} ({{postgres_image}}) on host port ${port}..."
        if docker start "$container" >/dev/null 2>&1; then
            verify_reused_container "$container" "{{postgres_image}}" "$port" "5432/tcp"
        else
            run_or_yield "$container" "created" \
                -e POSTGRES_USER=phaze \
                -e POSTGRES_PASSWORD=phaze \
                -e POSTGRES_DB=phaze_test \
                --shm-size {{postgres_shm_size}} \
                -p "{{test_db_bind_ip}}:${port}:5432" \
                {{postgres_image}}
        fi
    fi
    valkey_databases="{{test_valkey_databases}}"
    valkey_running="$(docker inspect -f '{{{{.State.Running}}' "$valkey_container" 2>/dev/null || echo false)"
    valkey_reused=0
    if [ "$valkey_running" = "true" ]; then
        valkey_reused=1
    else
        echo "🟥 Starting ${valkey_container} ({{test_valkey_image}}, ${valkey_databases} logical DBs) on host port ${valkey_port}..."
        if docker start "$valkey_container" >/dev/null 2>&1; then
            valkey_reused=1
        fi
        valkey_running="$(docker inspect -f '{{{{.State.Running}}' "$valkey_container" 2>/dev/null || echo false)"
    fi
    if [ "$valkey_running" = "true" ] && [ "$valkey_reused" = "1" ]; then
        # phaze-aje5d: no pre-Valkey reuse branch any more. phaze-8o294 reused a `redis:` image on
        # this container name with a warning; the container is now `phaze-test-valkey`, a name no
        # `redis:` container was ever created under, and the switch is a hard one (see the
        # test_valkey_container comment at the top) -- so a reused container is verified against
        # test_valkey_image like any other (phaze-3yznp).
        verify_reused_container "$valkey_container" "{{test_valkey_image}}" "$valkey_port" "6379/tcp"
    fi
    if [ "$valkey_running" = "true" ]; then
        # A container started before this setting existed (or with a smaller value) only has 16
        # logical databases. Recreate it rather than silently handing out indices it cannot address.
        # This check applies whether the container was already running or was just reused via
        # `docker start` above -- either way it now genuinely exists, so removing it here is a
        # deliberate resize, never a speculative rm racing a sibling's in-flight create.
        current_databases="$(docker exec "$valkey_container" redis-cli CONFIG GET databases 2>/dev/null | tail -n1 || echo 0)"
        if [ "${current_databases:-0}" -ge "$valkey_databases" ]; then
            echo "🟥 ${valkey_container} running on port ${valkey_port} (${current_databases} logical DBs)"
        else
            echo "♻️  ${valkey_container} has only ${current_databases:-0} logical DBs (need ${valkey_databases}); recreating."
            echo "    This CLEARS the test Valkey, including per-worktree DB allocations. Re-run"
            echo "    'just provision-test-db-seat <name>' in each active worktree afterwards."
            # phaze-1t4gc: this resize is a deliberate rm (see the comment above), but unlike
            # down-test-db (phaze-ieqg) it had no live-seat guard at all -- so raising
            # PHAZE_TEST_VALKEY_DATABASES (including via the exhaustion remedy provision-test-db-seat's own
            # error message suggests) would silently wipe every concurrent worktree's live Valkey
            # keys and the DB-index registry mid-suite. Every live suite also holds a Postgres
            # advisory-lock backend (tests/db_guard.py), so the same pg_stat_activity probe
            # down-test-db uses is a valid liveness signal here too.
            if [ "${PHAZE_TEST_DB_FORCE_DOWN:-}" != "1" ] && \
               [ "$(docker inspect -f '{{{{.State.Running}}' "$container" 2>/dev/null || echo false)" = "true" ]; then
                busy="$(docker exec "$container" psql -U phaze -d postgres -tAc \
                    "SELECT string_agg(DISTINCT datname || '  (backend pid ' || pid || ', ' || coalesce(nullif(application_name, ''), 'unnamed client') || ')', chr(10) || '     ')
                       FROM pg_stat_activity
                      WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() AND datname LIKE 'phaze%'" 2>/dev/null || true)"
                if [ -n "$(printf '%s' "$busy" | tr -d '[:space:]')" ]; then
                    echo "❌ Refusing to recreate ${valkey_container} for the logical-DB resize: another seat is using the shared harness." >&2
                    echo "     ${busy}" >&2
                    echo "" >&2
                    echo "   Recreating now would wipe every concurrent worktree's live Valkey keys and the" >&2
                    echo "   DB-index allocation registry out from under those runs -- the same false-red" >&2
                    echo "   signature down-test-db's guard exists to prevent (phaze-ieqg / phaze-1t4gc)." >&2
                    echo "" >&2
                    echo "   If you are here because allocation ran out of indices, you almost certainly do not" >&2
                    echo "   need this resize at all -- \`just reclaim-test-db-seats\` frees the seats that are no longer" >&2
                    echo "   in use with no teardown, and \`just list-test-db-seats\` shows what it would free (phaze-68wky)." >&2
                    echo "" >&2
                    echo "   Otherwise wait for those runs to finish, or PHAZE_TEST_DB_FORCE_DOWN=1 just provision-test-db-seat ..." >&2
                    echo "   if you know the connections are stale." >&2
                    exit 1
                fi
            fi
            docker rm -f -v "$valkey_container" >/dev/null 2>&1 || true
            run_or_yield "$valkey_container" "recreated" \
                -p "{{test_db_bind_ip}}:${valkey_port}:6379" \
                {{test_valkey_image}} redis-server --databases "$valkey_databases"
        fi
    else
        # Neither running nor startable (no container of this name existed) -- create fresh,
        # tolerating a racing sibling's concurrent create as described above.
        #
        # phaze-aje5d: the pre-rename `phaze-test-redis` is never reused or removed here (hard
        # switch), but if it is still RUNNING it holds this host port and docker's own error says
        # only "port is already allocated". Name the cause first; docker's error still follows.
        if [ "$valkey_container" != "phaze-test-redis" ] && \
           [ "$(docker inspect -f '{{{{.State.Running}}' phaze-test-redis 2>/dev/null || echo false)" = "true" ]; then
            echo "⚠️  The pre-rename harness container phaze-test-redis is still running and may hold port ${valkey_port}." >&2
            echo "   Once no seat uses it: \`docker stop phaze-test-redis\`, then re-run \`just up-test-db\`." >&2
        fi
        run_or_yield "$valkey_container" "created" \
            -p "{{test_db_bind_ip}}:${valkey_port}:6379" \
            {{test_valkey_image}} redis-server --databases "$valkey_databases"
    fi
    echo "⏳ Waiting for Postgres to accept connections..."
    for _ in $(seq 1 30); do
        # phaze-cbf1r: probe over TCP (`-h 127.0.0.1`), not the default unix socket. The
        # postgres entrypoint's first-boot sequence runs a TEMPORARY, socket-only server
        # (`listen_addresses=''`) to create phaze_test and run init scripts before starting
        # the real server -- a socket probe reports OK against that temp server too (PQping
        # only distinguishes "no server answering" from "a server answered"), so the
        # unqualified probe could break out of this loop before phaze_test genuinely exists,
        # intermittently failing the next step (scripts/ensure-pg-database.sh). The temp
        # server never listens on TCP, so `-h 127.0.0.1` is exactly the discriminator between
        # "a server is up" and "the final server, with phaze_test, is up".
        if docker exec "$container" pg_isready -h 127.0.0.1 -U phaze -d phaze_test >/dev/null 2>&1; then
            db_ready=1
            break
        fi
        sleep 1
    done
    if [ "${db_ready:-0}" != "1" ]; then
        echo "❌ ${container} did not become ready within 30s" >&2
        docker logs "$container" >&2 || true
        exit 1
    fi
    echo "⏳ Waiting for Valkey to accept connections..."
    for _ in $(seq 1 30); do
        if docker exec "$valkey_container" redis-cli ping >/dev/null 2>&1; then
            valkey_ready=1
            break
        fi
        sleep 1
    done
    if [ "${valkey_ready:-0}" != "1" ]; then
        echo "❌ ${valkey_container} did not become ready within 30s" >&2
        docker logs "$valkey_container" >&2 || true
        exit 1
    fi
    # phaze-hk8r: tolerate a lost create race against a concurrent `up-test-db`/`provision-test-db-seat`/
    # `check` invocation -- see scripts/ensure-pg-database.sh's header.
    bash scripts/ensure-pg-database.sh "$container" phaze_migrations_test
    # phaze-1dc8g: one SCRAM iteration for the harness role, so each of the suite's ~3,500 fresh
    # NullPool connections skips ~12 ms of asyncpg's pure-Python key derivation. Idempotent, restarts
    # nothing, and refuses any container that is not this harness -- see the script's header.
    bash scripts/harness-scram-iterations.sh "$container"
    echo "✅ ${container} ready on localhost:${port} (phaze_test + phaze_migrations_test)"
    echo "✅ ${valkey_container} ready on localhost:${valkey_port}"

# Creates a correctly-named isolated test DB pair and prints the exports, e.g. `just provision-test-db-seat laqf`.
[doc('Provision an isolated test seat for one worktree')]
[group('harness')]
provision-test-db-seat name:
    #!/usr/bin/env bash
    set -euo pipefail
    # Exists so nobody hand-rolls an isolated database name again. The natural instinct is to
    # SUFFIX the standard name (`phaze_test_<name>`); that shape is accepted by the guard in
    # `tests/db_guard.py`, but this recipe emits the canonical `phaze_<name>_test` pair and,
    # more importantly, prints the exact exports to use. Validate before `just up-test-db`, because
    # starting shared containers is a mutation and a bad seat name must fail before it.
    raw_name="$1"
    bash scripts/derive-seat-name.sh "$raw_name" >/dev/null
    just up-test-db
    # phaze-bk9el.23: the provisioning body used to live inline here. It moved to
    # `scripts/provision-test-seat.sh` when `test-validate` gained a second, gate-driven caller
    # that must provision an IDENTICAL seat -- same normalization (phaze-fmfk), same database
    # pair, same Valkey registry allocation. Two copies of this body is precisely how the gate's
    # seat and the operator's seat for one worktree would silently diverge, so there is one copy
    # and both callers run it. The script prints the three exports on stdout and everything else
    # on stderr; this recipe is the human-facing caller, so it reprints them indented.
    exports="$(bash scripts/provision-test-seat.sh \
        --seat "$raw_name" \
        --pg-container "{{test_db_container}}" \
        --pg-port "{{test_db_port}}" \
        --redis-container "{{test_valkey_container}}" \
        --redis-port "{{test_valkey_port}}" \
        --redis-capacity "{{test_valkey_databases}}" \
        --origin "$PWD")"
    echo ""
    echo "Export these before running pytest in this worktree:"
    printf '%s\n' "$exports" | sed 's/^/  /'
    echo ""
    echo "When this worktree is finished: just release-test-db-seat ${raw_name}  (frees its Valkey index; no teardown)"

# Also shows which allocations look stale.
[doc('Show who holds each harness Valkey DB (read-only)')]
[group('harness')]
list-test-db-seats:
    #!/usr/bin/env bash
    set -euo pipefail
    # phaze-68wky: the registry was invisible before this recipe -- the only way to see it was
    # `docker exec phaze-test-valkey redis-cli HGETALL ...`, so an exhausted cap looked like a dead
    # end rather than a list of seats to hand back. Read-only: allocates nothing, frees nothing.
    bash scripts/redis-seat-registry.sh list \
        --redis-container "{{test_valkey_container}}" \
        --pg-container "{{test_db_container}}" \
        --capacity "{{test_valkey_databases}}"

# Never touches the containers or any other seat.
[doc('Release ONE seat and free its Valkey DB (non-destructive)')]
[group('harness')]
release-test-db-seat name *flags:
    #!/usr/bin/env bash
    set -euo pipefail
    # phaze-68wky: the non-destructive counterpart to `provision-test-db-seat`. Run it when a worktree is
    # finished. It clears that seat's OWN Valkey keys and frees its index for the next seat; every
    # other seat, both containers, and every Postgres database are untouched. This is the remedy
    # `down-test-db` was being misused for. Refuses while a client is connected to the seat's Valkey
    # DB or a backend is on its Postgres database (i.e. a suite is running in it) -- pass --force
    # after `just list-test-db-seats` shows you why, if you know better.
    raw_name="$1"
    shift
    # phaze-cohbr: `just list-test-db-seats` prints the ALREADY-DERIVED registered identifier (e.g.
    # `refresh_data_548751b3`), and re-deriving that unconditionally, as this recipe used to,
    # normalizes+hashes it AGAIN into a different, unregistered string (`..._8cc94c4b`) -- a
    # copy-paste of the tool's own output then misses the seat. So: try the name verbatim against
    # the registry first (`has-seat`, a read-only probe); only derive when it is not itself a
    # registered identifier. A raw operator-chosen name (`laqf`, `my-seat`, a bead id) is never an
    # exact registry key -- `derive-seat-name.sh` always appends a hash suffix -- so this changes
    # nothing for that, the ordinary, case.
    if bash scripts/redis-seat-registry.sh has-seat --redis-container "{{test_valkey_container}}" --seat "$raw_name"; then
        name="$raw_name"
        echo "Seat '${raw_name}' is already a registered identifier; using it verbatim."
    else
        name="$(bash scripts/derive-seat-name.sh "$raw_name")"
        echo "Seat '${raw_name}' -> identifier '${name}'."
    fi
    for flag in "$@"; do
        [[ "$flag" == "--force" ]] || { echo "❌ release-test-db-seat accepts only --force" >&2; exit 2; }
    done
    # phaze-robzi.5: the script exits 5 (not 0) when the derived identifier holds no Valkey index --
    # e.g. a wrong-guessed name, hyphen vs. underscore. `set -euo pipefail` above means that non-zero
    # exit stops THIS recipe right here, so the trailing paragraph below never runs for a no-op --
    # it is reachable only after a REAL release, which is what it describes.
    bash scripts/redis-seat-registry.sh release \
        --redis-container "{{test_valkey_container}}" \
        --pg-container "{{test_db_container}}" \
        --seat "$name" \
        --capacity "{{test_valkey_databases}}" \
        "$@"
    echo ""
    echo "The Postgres databases for this seat were left in place (they hold no index and block nobody);"
    echo "re-running \`just provision-test-db-seat ${raw_name}\` reuses them and takes a fresh Valkey index."

# Sweeps every Valkey logical DB whose seat is no longer in use back into the pool. Dry run by
# default; --apply frees them AND drops each freed seat's own 2 Postgres databases. Never touches the
# containers.
[doc('Reclaim idle seats; --apply drops their Postgres databases')]
[group('harness')]
reclaim-test-db-seats *flags:
    #!/usr/bin/env bash
    set -euo pipefail
    # phaze-68wky: this is the fix for "the registry is full and the only way out is down-test-db".
    # A seat is left alone if a Valkey client is connected to its DB, if a Postgres backend is on its
    # database (pytest holds one for its whole session), or if its lease is still live; everything
    # else is freed. See scripts/redis-seat-registry.sh for the full rule set, and run
    # `just list-test-db-seats` first to see the evidence behind each verdict.
    #
    # phaze-robzi.1 CONTRACT CHANGE: `--apply` also drops each freed seat's own two Postgres
    # databases (`phaze_<seat>_test` / `phaze_<seat>_migrations_test`) -- their Valkey registry
    # entry was the only thing naming them, so leaving them behind is exactly how 652 orphaned
    # databases (6974 MB) accumulated with no non-destructive way to reap them. Every OTHER
    # Postgres database, and both containers, are still never touched.
    # Trust boundary: only the registry script's closed option set is accepted, and every option
    # is forwarded as one argv entry rather than interpolated as a shell fragment.
    for flag in "$@"; do
        case "$flag" in --apply|--include-unstamped|--no-postgres-check) ;; *) echo "❌ invalid reclaim-test-db-seats flag: $flag" >&2; exit 2 ;; esac
    done
    bash scripts/redis-seat-registry.sh reclaim \
        --redis-container "{{test_valkey_container}}" \
        --pg-container "{{test_db_container}}" \
        --capacity "{{test_valkey_databases}}" \
        "$@"

# Drops databases with no registry seat, no Postgres backend, and past an age floor -- only with
# --apply. Never touches the containers or the shared phaze_test/phaze_migrations_test pair.
[doc('Reap orphaned phaze%test% databases (dry run by default)')]
[group('harness')]
gc-test-dbs *flags:
    #!/usr/bin/env bash
    set -euo pipefail
    # phaze-robzi.2: the STOCK half of the epic that phaze-robzi.1's reclaim fix cannot reach --
    # once a seat is reclaimed, its Valkey registry entry (the only thing that ever named its two
    # Postgres databases) is gone, and nothing points at them again. See scripts/test-db-gc.sh for
    # the full three-signal rule set (unregistered + no backends + past an age floor) and the
    # measurement behind the age clock it uses.
    # Trust boundary: these operator arguments are discrete argv entries. The target script owns
    # the closed parser and validates --age-floor-hours before any drop.
    bash scripts/test-db-gc.sh \
        --pg-container "{{test_db_container}}" \
        --redis-container "{{test_valkey_container}}" \
        "$@"

# Stops and removes phaze-test-db + phaze-test-valkey -- affects every concurrent worktree/session
# using them.
[doc('Remove the SHARED test Postgres + Valkey for every seat')]
[group('harness')]
down-test-db:
    #!/usr/bin/env bash
    set -euo pipefail
    container="{{test_db_container}}"
    # phaze-ieqg: this removes containers EVERY concurrent worktree shares, and the doc comment
    # above has said so since phaze-20vd. A warning in `just --list` is read at leisure, not at
    # the moment somebody types the command. On 2026-07-29 18:17 UTC a `down-test-db` (+ implicit
    # recreate) mid-round destroyed 89 per-worktree databases AND the Valkey DB-index allocation
    # registry while five full suites were in flight. Every one of those suites went red with
    # branch-unrelated failures that passed on isolated re-run -- the exact false-red signature
    # this bead was opened to explain, and hours of the round were spent triaging it as a code
    # regression. So: check for live seats instead of warning about them.
    #
    # A pytest session shows up here whether or not it is mid-query: `pytest_sessionstart` holds
    # an advisory-lock connection to its own database for the whole run (tests/db_guard.py), so an
    # idle-looking suite is still a visible `client backend` on a `phaze%` database. The pattern is
    # deliberately NOT narrowed to `phaze%test`: a perf DB misplaced on this shared container (e.g.
    # `phaze_benchmark`, phaze-zpdyg) would otherwise be invisible to this guard even though it lives
    # on the exact container this recipe is about to remove.
    if [ "${PHAZE_TEST_DB_FORCE_DOWN:-}" != "1" ] && \
       [ "$(docker inspect -f '{{{{.State.Running}}' "$container" 2>/dev/null || echo false)" = "true" ]; then
        busy="$(docker exec "$container" psql -U phaze -d postgres -tAc \
            "SELECT string_agg(DISTINCT datname || '  (backend pid ' || pid || ', ' || coalesce(nullif(application_name, ''), 'unnamed client') || ')', chr(10) || '     ')
               FROM pg_stat_activity
              WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() AND datname LIKE 'phaze%'" 2>/dev/null || true)"
        if [ -n "$(printf '%s' "$busy" | tr -d '[:space:]')" ]; then
            echo "❌ Refusing to remove the SHARED test harness: another seat is using it." >&2
            echo "     ${busy}" >&2
            echo "" >&2
            echo "   Removing ${container} now would delete every per-worktree database and the Valkey" >&2
            echo "   DB-index registry out from under those runs. They would not fail cleanly -- they" >&2
            echo "   would report branch-unrelated failures that pass on isolated re-run, which reads" >&2
            echo "   as a code regression and costs a review round to disprove (phaze-ieqg)." >&2
            echo "" >&2
            echo "   If you came here to free Valkey logical DBs, stop: \`just reclaim-test-db-seats\` hands back" >&2
            echo "   every seat that is no longer in use without removing anything, and \`just release-test-db-seat\`" >&2
            echo "   <name> frees a single one. Removing the harness for that was the phaze-68wky defect." >&2
            echo "" >&2
            echo "   Otherwise wait for those runs to finish, or PHAZE_TEST_DB_FORCE_DOWN=1 just down-test-db" >&2
            echo "   if you know the connections are stale." >&2
            exit 1
        fi
    fi
    docker rm -f -v "{{test_db_container}}" >/dev/null 2>&1 || true
    docker rm -f -v "{{test_valkey_container}}" >/dev/null 2>&1 || true
    echo "🧹 Removed {{test_db_container}} + {{test_valkey_container}}"

# HOW TO RUN AND CLEAN UP INTEGRATION TESTS (operator decision 10c, 2026-10-28, bead phaze-aje5d:
# "remove them all, but make sure for integration tests we have clear ways to run the tests and
# clean up after the tests"):
#
#     just test-integration          # run; its own containers go away on success, failure or Ctrl-C
#     just clean-integration-test    # reap leftovers (e.g. after a kill -9); never touches a live run
#
# `test-integration` starts a fresh Postgres + Valkey pair for this one run (names carry a
# per-invocation id; ports are dynamic unless pinned), runs the validation-grade coverage suite on
# it, and removes both containers from an EXIT trap. SIGINT / SIGTERM / SIGHUP are trapped too: the
# harness stops the suite and exits through that same teardown, so an interrupted run leaves nothing
# behind. Only SIGKILL (or a host crash) can strand a run -- that is what `clean-integration-test`
# is for. tests/shared/test_integration_harness.py drives all four endings against a fake docker.
[doc('Full coverage suite on a throwaway Postgres + Valkey pair')]
[group('test')]
test-integration:
    PHAZE_INTEGRATION_POSTGRES_IMAGE={{quote(postgres_image)}} PHAZE_INTEGRATION_VALKEY_IMAGE={{quote(test_valkey_image)}} PHAZE_INTEGRATION_POSTGRES_SHM_SIZE={{quote(postgres_shm_size)}} PHAZE_INTEGRATION_BIND_IP={{quote(test_db_bind_ip)}} PHAZE_INTEGRATION_DB_PORT={{quote(integration_db_port)}} PHAZE_INTEGRATION_VALKEY_PORT={{quote(integration_valkey_port)}} PHAZE_INTEGRATION_DB_PREFIX={{quote(integration_db_container_prefix)}} PHAZE_INTEGRATION_VALKEY_PREFIX={{quote(integration_valkey_container_prefix)}} bash scripts/integration-test-harness.sh run

# The replacement for the removed `integration-test-down RUN_ID` (phaze-aje5d): the same ownership
# rules, with no run id to look up. It finds every labelled integration-test container, removes the
# runs THIS checkout owns whose recorded pid is gone, and leaves alone (and names) any run that is
# still active or that another worktree owns.
[doc('Remove stale integration-test runs this checkout owns')]
[group('test')]
clean-integration-test:
    PHAZE_INTEGRATION_DB_PREFIX={{quote(integration_db_container_prefix)}} PHAZE_INTEGRATION_VALKEY_PREFIX={{quote(integration_valkey_container_prefix)}} bash scripts/integration-test-harness.sh clean

[doc('Run the ruff linter')]
[group('lint')]
lint:
    uv run ruff check .

[doc('Run the mypy type checker')]
[group('lint')]
typecheck:
    uv run mypy .

[doc('Run every pre-commit hook')]
[group('lint')]
run-pre-commit:
    uv run pre-commit run --all-files

# phaze-ofrxb: the first step of BOTH gates is a checkout-integrity probe that runs with no
# `uv run` and no venv. bh worktrees used to live under $TMPDIR, where macOS's dirhelper
# (launchd, 03:35 daily, CLEAN_FILES_OLDER_THAN_DAYS=3) deletes files not accessed for three
# days; a multi-day seat lost 2527 tracked files, its .git pointer and the module files inside
# .venv, and the gate reported it as `ModuleNotFoundError` in ruff/mypy -- read as a code
# regression and bounced as one, three times, before the cause was measured. The root has moved
# to ~/.beadhive/worktrees; this recipe is what turns the next hollowing into a one-line named
# failure instead. See scripts/worktree-integrity.sh and docs/design/0016-transferred-model-verification.md §3.8.
# Catches a missing .git pointer, pyproject.toml, tracked files, or venv modules before lint/mypy
# die with ModuleNotFoundError.
[doc('Fail loudly if this checkout or its venv is hollowed')]
[group('gate')]
check-worktree-integrity:
    bash scripts/worktree-integrity.sh

# THE full local/postland gate. This used to be the per-bead gate (phaze-nqawu), but
# `work.validate_cmd` now points at `check-fast`; keep this whole-suite recipe as the manual
# escape hatch and as the postland/union validation command documented in
# docs/gates-and-isolation.md.
# Before that it ran the machine-wide default `sh -c "just lint && just typecheck"`, which
# executes ZERO tests -- a bead could pass submit against a completely red suite while
# submit's "validated from a pristine checkout" output read as though the suite had run.
# That is the root cause of epic phaze-1i0h6's four-of-four unevidenced validation claims;
# no developer was dishonest, the gate told them it had validated.
#
# The test step is `test-validate`, not `test`: coverage on, no fail-fast, header printed.
# See its comment for why each of those three matters.
# The manual/postland gate. Auto-provisions an isolated test seat when no caller-owned database is
# exported.
[doc('Full gate: lint, typecheck, full suite with coverage')]
[group('gate')]
check: check-worktree-integrity lint typecheck test-validate

# THE per-bead gate (phaze-pv3kk). The phaze rig's `work.validate_cmd` points here, so this is what
# `bh work check`, `bh work submit`, `bh work merge` and `bh work merge-main` run. `just check`
# above is UNCHANGED; `just check-all` remains the `molecule` boundary and is the ONLY boundary that
# still runs the whole suite.
#
# OPERATOR DECISIONS, 2026-08-25 (ADR-0012 (verification fidelity and operator attribution) rule 2). Durable record: bead phaze-pv3kk's COMMENTS --
# not its description, which records the original request and was superseded twice the same day.
# Option labels / answers verbatim:
#   Q: fold change-driven selection into this bead?
#   A: "yes, awesome, use repowise tests_to_run for phaze-pv3kk. While this may produce longer than
#       5 minutes, it is selecting the right set of tests for the change. Let's do this!"
#   Q: which boundaries run it, given ad-hoc beads land through merge-main and never reach finish?
#   A: "merge-main too -- nothing full-suite before main; CI catches it after"
#
#     check / submit / merge / merge-main  ->  this recipe (change-selected)
#     molecule (`bh work finish`)          ->  `just check-all`, the whole suite
#
# WHY THIS DOES NOT SIMPLY UNDO phaze-nqawu, WHOSE COMMENT SITS BESIDE `validate_cmd` IN
# `~/.beadhive/config.yaml`. That bead made submit slow because a fast boundary had produced epic
# phaze-1i0h6's four unevidenced validation claims, and its objection is STRONGER here, not weaker:
# under these boundaries an ad-hoc bead reaches `main` with no full-suite run anywhere before it.
# The answer is NOT "merge still runs everything" -- it no longer does. It is that the selection is
# CHANGE-DRIVEN AND MEASURED rather than a fixed cheap subset: what runs is what repowise's per-test
# coverage map says the diff actually touches, and when the map cannot answer, the recipe escalates
# to the full suite instead of guessing. phaze-nqawu's failure was a gate that ran NO tests while
# printing success; this one refuses to report a verdict it did not measure.
#
# The backstop is post-push CI, which is the model CLAUDE.md already describes for direct pushes:
# "On a direct push, CI runs after the fact -- nothing gates main." That makes CLAUDE.md's other
# standing instruction materially more load-bearing than before: TREAT A RED POST-MERGE CI RUN AS A
# FIX-FORWARD P0, not a routine failure to triage later.
#
# WHAT IS GIVEN UP, named so nobody rediscovers it as a surprise: `bh work merge`'s validation was
# the boundary that caught "green in isolation, red in combination". Change-driven selection narrows
# that class -- the selector picks the tests guarding the changed lines, which is where such
# interactions usually surface -- but it does NOT close it. An interaction can live in a test that
# guards neither side's changed lines, and nothing before CI will see it.
#
# ESCAPE HATCH. `just check` by hand, any time you want the whole suite; say on the bead that you
# did. Nothing records it automatically, deliberately -- a record no tool reads is the
# stale-`review:*`-label shape (phaze-s3d1u).
# `bh work check` / `submit` / `merge` run this: the tests repowise says the change touches,
# escalating to the full suite when it cannot tell. `bh work finish` still runs `just check-all`.
[doc('Per-bead gate: lint, typecheck, change-selected tests')]
[group('gate')]
check-fast: check-worktree-integrity lint typecheck test-fast

# phaze-jjjy8: promtool is the REAL consumer of alerts/phaze-alerts.yml and its unit tests
# (alerts/phaze-alerts.test.yml) -- a YAML/PromQL syntax check accepts an expr that parses
# fine and never fires, which is exactly what test_the_promtool_unit_tests_cover_the_accepted_drain_rate
# (tests/shared/telemetry/test_alert_rules.py) asserts a promtool case exists for but cannot
# itself run. Before this recipe, `alerts/phaze-alerts.test.yml` was executed by no workflow
# and no justfile recipe at all -- only asserted to exist -- so it could diverge from
# phaze-alerts.yml indefinitely with nothing red.
#
# LOUD skip, not a silent one, when `promtool` is not on the local PATH: this must never look
# like a pass. `.github/workflows/code-quality.yml` installs the pinned v3.10.0 binary (the
# SAME version tests/shared/telemetry/test_alert_rules.py's module docstring already names
# for the `docker run` reproduce command) and always runs this recipe for real, so a local
# skip is never the only place this ran. tests/shared/test_validation_gate_recipes.py and
# tests/shared/test_ci_workflow_wiring.py pin both halves of this wiring.
# promtool test rules against alerts/phaze-alerts.test.yml. CI always installs promtool and runs this
# for real.
[doc('Run promtool alert-rule tests (loud skip without promtool)')]
[group('gate')]
test-alerts:
    #!/usr/bin/env bash
    set -euo pipefail
    if ! command -v promtool >/dev/null 2>&1; then
        echo "⚠️  promtool not found on PATH -- SKIPPING alerts/phaze-alerts.test.yml locally." >&2
        echo "    Install: 'brew install prometheus' (macOS) or https://prometheus.io/download/ ." >&2
        echo "    This is NOT a pass -- CI always installs promtool and runs this for real." >&2
        exit 0
    fi
    promtool test rules alerts/phaze-alerts.test.yml

# THE molecule / merge-to-main gate, wired to `work.validate` `molecule:` and `merge-main:`
# for the phaze rig in `~/.beadhive/config.yaml` (phaze-nqawu). The config shipped that
# override commented out and naming `just check-all`, a recipe that had never existed in
# this justfile; this is that recipe, made real rather than deleted, so the pre-land
# boundary can be strictly stronger than the per-bead one.
#
# The delta over `check` is `pre-commit` instead of `lint typecheck`: the full hook set is a
# superset (it runs the same ruff check and the same `uv run mypy .`, and adds ruff-format,
# bandit, shellcheck, shfmt, yamllint, actionlint, hadolint, check-jsonschema and the
# secret/large-file hooks). Those are the checks a single bead's diff can pass individually
# while the assembled molecule fails, which is exactly what a pre-land boundary is for.
# The test step is identical, so this costs one full suite run, not two. `test-alerts` is
# appended for the same reason: a whole-repo external-tool invariant, not something a
# per-bead change-selector would reliably pick up.
# `bh work finish` runs this. Strict superset of `just check`.
[doc('Molecule gate: all pre-commit hooks, full suite, alert rules')]
[group('gate')]
check-all: run-pre-commit test-validate test-alerts

[doc('Audit dependencies for known vulnerabilities')]
[group('security')]
run-pip-audit:
    #!/usr/bin/env bash
    set -e
    IGNORE_ARGS=""
    if [[ -f .pip-audit-ignores ]]; then
        while IFS= read -r line; do
            vuln_id=$(echo "$line" | sed 's/#.*//' | tr -d '[:space:]')
            [[ -z "$vuln_id" ]] && continue
            IGNORE_ARGS="$IGNORE_ARGS --ignore-vuln $vuln_id"
        done < .pip-audit-ignores
    fi
    # shellcheck disable=SC2086
    uv run pip-audit --desc --skip-editable $IGNORE_ARGS

[doc('Run Bandit Python SAST')]
[group('security')]
run-bandit:
    uv run bandit -r src/ -x tests -s B608

[doc('Follow the application-server worker logs')]
[group('stack')]
logs-worker:
    docker compose -f docker-compose.yml logs -f worker

[doc('Check SAQ worker health')]
[group('stack')]
check-worker-health:
    docker compose -f docker-compose.yml exec worker uv run saq phaze.tasks.controller.settings --check

[doc('Build the production application-server images')]
[group('docker')]
build-docker:
    docker compose -f docker-compose.yml build

[doc('Lint the Dockerfiles with hadolint')]
[group('docker')]
validate-dockerfiles:
    bash scripts/validate-containers.sh dockerfiles

# Requires a gh auth token with packages:write.
[doc('Push the application image to GHCR')]
[group('docker')]
push-image:
    bash scripts/container-images.sh push api latest

# Operator fallback to the CI build-arm64 job. BuildKit required -- the essentia compile runs through
# an sccache cache mount.
[doc('Build the arm64 essentia agent image locally')]
[group('docker')]
build-image-arm64 TAG="latest":
    bash scripts/container-images.sh build arm64 {{quote(TAG)}}

# Operator path, from the reference clip; CI (plan 47-04) is authoritative.
[doc('Regenerate the x86 parity golden JSON locally')]
[group('docker')]
regen-parity-golden TAG="latest":
    #!/usr/bin/env bash
    set -e
    # CI publishes the api image at the bare-repo URL (image_suffix="" for api,
    # Phase 29 D-15) — ghcr.io/<owner>/<repo>:<tag>, NOT a /api sub-path. Match it.
    IMAGE="$(bash scripts/container-images.sh ref "$1" api)"
    # 1. Use the operator's provisioned model set when MODELS_PATH names one (phaze-ynv6w:
    #    never re-download a set that already exists); provision ./models only as a fallback.
    MODELS_DIR="$(bash scripts/container-images.sh models-dir)"
    # 2. Run the SHARED dump tool inside the x86 api image over the committed reference clip.
    #    This writes scripts/parity/golden-x86.json for offline inspection.
    #    NOTE: CI (plan 47-04) is the AUTHORITATIVE golden producer; this is the operator regen path.
    echo "🐳 Generating golden-x86.json via ${IMAGE} ..."
    # The image runs as a non-root user that cannot write into the host-owned
    # bind-mounted scripts/parity dir; write into a world-writable output dir and
    # copy the result out host-side (same fix as the dump-parity recipe).
    OUT_DIR=$(mktemp -d)
    chmod 777 "${OUT_DIR}"
    docker run --rm \
        -v "$(pwd)/scripts/parity:/parity:ro" \
        -v "${MODELS_DIR}:/models:ro" \
        -v "${OUT_DIR}:/out" \
        "${IMAGE}" \
        uv run python /parity/dump_analysis.py /parity/reference.wav /models --out /out/golden-x86.json
    cp "${OUT_DIR}/golden-x86.json" scripts/parity/golden-x86.json
    rm -rf "${OUT_DIR}"
    echo "✅ wrote scripts/parity/golden-x86.json"

# RUNTIME is the closed x86 or arm64 interpreter mode.
[doc('Dump analyze_file output from an image')]
[group('docker')]
dump-parity IMAGE MODELS="./models" OUT="scripts/parity/actual.json" RUNTIME="x86":
    #!/usr/bin/env bash
    set -euo pipefail
    # The SHARED dump path BOTH CI parity jobs delegate to (workflows delegate to
    # just — MEMORY). RUNTIME selects the in-image interpreter: the x86 api image
    # runs the uv-managed venv (default "uv run python"); the arm64 agent image
    # installs --system on 3.13 and MUST run python3 directly (uv run would
    # re-validate requires-python >=3.14 and miss the --system packages).
    image="$1"
    models="$2"
    out="$3"
    runtime="$4"
    case "$runtime" in
        x86) interp=(uv run python) ;;
        arm64) interp=(python3) ;;
        *) echo "❌ RUNTIME must be x86 or arm64" >&2; exit 2 ;;
    esac
    OUT_BASE=$(basename "$out")
    # The image runs as a NON-ROOT user that cannot write into the host-owned
    # bind-mounted scripts/ dir (PermissionError on /scripts/parity/<out>.json).
    # Mount scripts read-only and give the container a dedicated world-writable
    # output dir to write --out into, then copy the result host-side.
    OUT_DIR=$(mktemp -d)
    trap 'rm -rf "$OUT_DIR"' EXIT
    chmod 777 "${OUT_DIR}"
    echo "🐳 Dumping analyze_file from ${image} (runtime: ${runtime}) → ${out} ..."
    docker run --rm \
        -v "$(pwd)/scripts:/scripts:ro" \
        -v "$(cd "$models" && pwd -P):/models:ro" \
        -v "${OUT_DIR}:/out" \
        "$image" \
        "${interp[@]}" /scripts/parity/dump_analysis.py /scripts/parity/reference.wav /models --out "/out/${OUT_BASE}"
    cp "${OUT_DIR}/${OUT_BASE}" "$out"
    echo "✅ wrote ${out}"

# Operator mirror of the CI parity-guard.
[doc('Run the arm64-vs-x86 numeric parity check locally')]
[group('docker')]
check-parity TAG="latest":
    #!/usr/bin/env bash
    set -e
    IMAGE="$(bash scripts/container-images.sh ref "$1" arm64)"
    # 1. Use the operator's provisioned model set when MODELS_PATH names one (phaze-ynv6w:
    #    never re-download a set that already exists); provision ./models only as a fallback.
    MODELS_DIR="$(bash scripts/container-images.sh models-dir)"
    # 2. Dump the arm64 actual via the shared recipe — direct python3 for the agent image.
    just dump-parity "${IMAGE}" "${MODELS_DIR}" scripts/parity/actual.json arm64
    # 3. Compare against the committed/CI golden (non-zero exit on any parity break).
    echo "🔬 Comparing scripts/parity/actual.json against scripts/parity/golden-x86.json ..."
    uv run python scripts/parity/compare_analysis.py scripts/parity/golden-x86.json scripts/parity/actual.json

# Base, dev overlay, agent, cloud-agent, and the telemetry example.
[doc('Validate every shipped Compose shape')]
[group('docker')]
validate-compose:
    bash scripts/validate-containers.sh compose

[doc('List the application-server containers')]
[group('stack')]
ps-docker:
    docker compose -f docker-compose.yml ps

# phaze-r6tvl: the step before every Execute (docs/runbook.md, "Back up before every apply"). Runs
# pg_dump and pg_dumpall INSIDE the compose `postgres` container, so the tools match the server's
# major version, and writes a new, verified, never-overwritten backups/<db>_<UTC stamp>/ (mode 0700;
# it holds password hashes and real archive paths). PHAZE_BACKUP_DIR moves it; PHAZE_DB_CONTAINER
# names a container outside compose. A failed run leaves nothing behind. scripts/backup-db.sh.
[doc('Back up the database and its roles before an apply')]
[group('db')]
backup-db:
    bash scripts/backup-db.sh

# phaze-r6tvl: replaces the database with BACKUP. CONFIRM must be the database name (an interactive
# terminal is asked for it instead). Refuses while the api, worker or any agent is connected; keeps
# the replaced database as <db>_pre_restore_<stamp>; deletes the backup's unfinished archive-changing
# jobs so none runs again on its own. Read docs/runbook.md, "Restore a backup", first.
[doc('Restore a backup-db backup over the database')]
[group('db')]
restore-db BACKUP CONFIRM='':
    bash scripts/restore-db.sh "$1" "$2"

[doc('Run Alembic migrations')]
[group('db')]
upgrade-db:
    uv run alembic upgrade head

[doc('Create a new Alembic migration')]
[group('db')]
create-db-revision MESSAGE:
    uv run alembic revision --autogenerate -m {{quote(MESSAGE)}}

[doc('Show current migration status')]
[group('db')]
show-db-revision:
    uv run alembic current

[doc('Downgrade one migration')]
[group('db')]
downgrade-db:
    uv run alembic downgrade -1

[doc('Show migration history')]
[group('db')]
show-db-history:
    uv run alembic history

# Corpus-distribution probe (phaze-d2hgv.5): the fraction of the archive exceeding a duration and/or
# size bound -- docs/design/0012-verification-fidelity-and-operator-attribution.md SS7 R3 /
# guardrail G3.
[doc('Measure the archive share past a duration/size bound')]
[group('db')]
measure-corpus-distribution duration='' size='' dsn='':
    #!/usr/bin/env bash
    set -euo pipefail
    duration="$1"
    size="$2"
    dsn="$3"
    if [ -z "$duration" ] && [ -z "$size" ]; then
        echo "usage: just measure-corpus-distribution DURATION_SEC [SIZE_BYTES] [DSN]  (e.g. just measure-corpus-distribution 6600)" >&2
        exit 1
    fi
    cmd=(uv run python scripts/corpus_distribution.py)
    [ -n "$duration" ] && cmd+=(--duration-sec "$duration")
    [ -n "$size" ] && cmd+=(--size-bytes "$size")
    [ -n "$dsn" ] && cmd+=(--dsn "$dsn")
    "${cmd[@]}"

# The synthetic-corpus benchmark Postgres, after verifying its image and port.
[doc('Start or reuse the benchmark Postgres')]
[group('benchmark')]
up-benchmark-db:
    bash scripts/benchmark-db.sh up {{quote(benchmark_db_container)}} {{quote(benchmark_db_port)}} {{quote(benchmark_db_name)}} {{quote(postgres_image)}} {{quote(postgres_shm_size)}} {{quote(test_db_bind_ip)}}

# Stops and removes only the synthetic-corpus benchmark Postgres.
[doc('Remove the dedicated benchmark Postgres')]
[group('benchmark')]
down-benchmark-db:
    bash scripts/benchmark-db.sh down {{quote(benchmark_db_container)}}

[doc('Migrate the benchmark DB and seed COUNT synthetic rows')]
[group('benchmark')]
seed-benchmark-db COUNT='200000':
    #!/usr/bin/env bash
    set -euo pipefail
    count="$1"
    [[ "$count" =~ ^[1-9][0-9]*$ ]] || { echo "❌ COUNT must be a positive integer" >&2; exit 2; }
    # phaze-euo4a: migration 095 needs the analytics_ro role and no migration creates one; provision it as the
    # container's superuser first, with the same file the compose stack and the test harness use.
    docker exec -i {{quote(benchmark_db_container)}} psql -U phaze -d {{quote(benchmark_db_name)}} -X -q -v ON_ERROR_STOP=1 < deploy/postgres-init/10-analytics-ro.sql
    PHAZE_DATABASE_URL="{{benchmark_db_sa_dsn}}" uv run alembic upgrade head
    uv run python scripts/seed_perf_corpus.py --n "$count" --dsn "{{benchmark_db_dsn}}" --reseed

# Also times /pipeline/stats against the seeded benchmark DB.
[doc('EXPLAIN ANALYZE hot queries on the benchmark DB')]
[group('benchmark')]
explain-benchmark-db ITERATIONS='20':
    #!/usr/bin/env bash
    set -euo pipefail
    iterations="$1"
    [[ "$iterations" =~ ^[1-9][0-9]*$ ]] || { echo "❌ ITERATIONS must be a positive integer" >&2; exit 2; }
    uv run python scripts/perf_explain.py --dsn "{{benchmark_db_dsn}}" --iterations "$iterations"

# Measures the Analyze workspace and pipeline stats against the seeded benchmark DB.
[doc('Time the Analyze workspace on the benchmark DB')]
[group('benchmark')]
measure-analyze-workspace ITERATIONS='10':
    #!/usr/bin/env bash
    set -euo pipefail
    iterations="$1"
    [[ "$iterations" =~ ^[1-9][0-9]*$ ]] || { echo "❌ ITERATIONS must be a positive integer" >&2; exit 2; }
    uv run python scripts/perf_analyze_workspace.py --dsn "{{benchmark_db_dsn}}" --iterations "$iterations"

# THE ONE-SHOT BENCHMARK RUN (operator decision 10b, 2026-10-28, bead phaze-aje5d; selected label:
# "Group + one-shot runner (Recommended)"): up -> seed -> explain -> analyze -> down. The EXIT trap
# brings the benchmark DB down however the run ends -- a failed seed, a failed measurement, or an
# interrupt -- so a broken run never leaves the 5545 container holding a seeded corpus. Each step is
# the ordinary recipe, so the input validation and the scripts are the ones the steps already use.
# tests/shared/test_just_input_safety.py drives the runner against a stub `just` to prove the
# teardown on success and on a mid-run failure.
[doc('Run the benchmark suite: up, seed, explain, analyze, down')]
[group('benchmark')]
run-benchmarks COUNT='200000' EXPLAIN_ITERATIONS='20' ANALYZE_ITERATIONS='10':
    #!/usr/bin/env bash
    set -euo pipefail
    count="$1"
    explain_iterations="$2"
    analyze_iterations="$3"
    for value in "$count" "$explain_iterations" "$analyze_iterations"; do
        [[ "$value" =~ ^[1-9][0-9]*$ ]] || { echo "❌ COUNT and both ITERATIONS must be positive integers" >&2; exit 2; }
    done
    trap 'just down-benchmark-db' EXIT
    # An untrapped SIGINT/SIGTERM would kill bash without running the EXIT trap; exit through it instead.
    trap 'exit 130' INT
    trap 'exit 143' TERM
    just up-benchmark-db
    just seed-benchmark-db "$count"
    just explain-benchmark-db "$explain_iterations"
    just measure-analyze-workspace "$analyze_iterations"

# Explicit: phaze never downloads them at runtime (phaze-ynv6w).
[doc('Provision the essentia ML models into DIR')]
[group('models')]
download-models DIR:
    bash scripts/download-models.sh {{quote(DIR)}}

[doc('Update pre-commit hooks (frozen SHAs)')]
[group('maintenance')]
update-hooks:
    uv run pre-commit autoupdate --freeze

# Includes local anchors and source-cited diagram assets.
[doc('Validate maintained docs, anchors and diagram assets')]
[group('maintenance')]
check-docs:
    uv run python scripts/check_documentation_integrity.py

[doc('Lock and upgrade all dependencies')]
[group('maintenance')]
upgrade-lock:
    uv lock --upgrade

# With no VERSION it is the next number by the CalVer scheme from the existing tags and today's date, so
# re-run it if the release slips into another month. It creates and pushes no tag.
[doc('Set the release number (pyproject.toml, uv.lock)')]
[group('maintenance')]
set-release-version version="":
    uv run python scripts/release_version.py set {{version}}
    uv lock --check

[doc('Fail unless the release number is consistent')]
[group('maintenance')]
check-release-version tag="":
    @if [ -n "{{tag}}" ]; then uv run python scripts/release_version.py check-tag "{{tag}}"; else uv run python scripts/release_version.py check; fi
