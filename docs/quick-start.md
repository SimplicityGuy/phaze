# 🚀 Quick Start

This guide takes you from a fresh clone to your first approved file move, with everything on
**one host**: the app server (the web console, the database, the queue) and one file server (the
agent that reads and moves your files). The short version is in the [README](../README.md#quick-start).

One host is good for a first look and for a small collection. For a real archive, keep the app
server and the file servers apart: see the [Deployment Guide](deployment.md).

Each step has one command or one action, and then what you should see. Configuration details live
in [Configuration](configuration.md).

## 📋 Before you start

| Tool | Version | Purpose | Install |
| ---- | ------- | ------- | ------- |
| **Docker + Docker Compose** | Compose v2 | Runs all the containers | https://docs.docker.com/get-docker/ |
| **uv** | latest | Python package manager (replaces `pip`) | https://docs.astral.sh/uv/ |
| **just** | latest | Command runner for all project recipes | https://just.systems/ |
| **Python** | `>=3.14,<3.15` | Application runtime (`uv` installs it for you) | https://www.python.org/ |

You also need:

- **About 10 GB of free disk**: 3.1 GB for the analysis models and the rest for the images.
- **A published phaze release that can run Execute.** The file-server containers are pulled from
  GHCR at the tag you set in `PHAZE_IMAGE_TAG`. The first release that can run Execute is
  `2027.1.0`; older ones, such as `2026.12.3`, scan and analyze but never get Execute work. That
  release **must exist on GHCR** before step 11 can pull it. Step 4 shows how to check.
- **An API key for one LLM provider** (Anthropic or OpenAI). Generating proposals sends your file
  names, full paths, tags and analysis results to that provider, and it costs money. The full list
  is in [What is sent to the LLM provider](configuration.md#what-is-sent-to-the-llm-provider).
- **A linux/amd64 host.** The published image is amd64 only. On an arm64 host (Apple silicon, a
  Raspberry Pi) Docker has to emulate it, and analysis is then very slow.
- **A folder of music files** for the file server to read. Phaze only moves a file after you
  approve it and start Execute. For a first try, use a copy of a few files, not your archive.

## 🛠️ One host, from clone to first move

1. **Get the code.**

   ```bash
   git clone https://github.com/SimplicityGuy/phaze.git
   cd phaze
   ```

   You should see a new `phaze` folder. Run every later command inside it.

2. **Install the Python tools and build the web styles.**

   ```bash
   just install
   ```

   It runs `uv sync` and then builds `src/phaze/static/css/app.css`. The last lines are
   `≈ tailwindcss v4.3.2` and `Done in …ms`.

3. **Make your settings file.**

   ```bash
   cp .env.example .env
   ```

   `.env` holds your passwords. It is ignored by git; never commit it.

4. **Set the passwords, the release, the music folder and the LLM key in `.env`.**

   Open `.env` in an editor. Set these lines; add any that are missing. Make each password with
   `openssl rand -hex 24` (hex, because the database password also goes inside two URLs, where
   `/`, `+` and `@` would break them).

   ```bash
   POSTGRES_PASSWORD=<database password>
   DATABASE_URL=postgresql+asyncpg://phaze:<database password>@postgres:5432/phaze
   PHAZE_QUEUE_URL=postgresql://phaze:<database password>@phaze-db:5432/phaze
   REDIS_PASSWORD=<Valkey password>
   PHAZE_OPERATOR_PASSWORD=<your login password, at least 12 characters>
   PHAZE_IMAGE_TAG=2027.1.0
   SCAN_PATH=/absolute/path/to/your/music
   ANTHROPIC_API_KEY=<your Anthropic key>
   ```

   - **The database password** appears three times: `POSTGRES_PASSWORD`, and inside
     `DATABASE_URL` and `PHAZE_QUEUE_URL`. All three must match.
   - **`PHAZE_QUEUE_URL` uses the host `phaze-db`**, not `postgres`. It is the same database
     under a second, fixed name. The file-server containers refuse the name `postgres`, because on
     a separate file server that name is a mistake; on one host, `phaze-db` reaches it.
   - **`PHAZE_OPERATOR_PASSWORD`** is the one password that opens the web console, and phaze does
     not start without it. With no password the api container stops with
     `PHAZE_OPERATOR_PASSWORD is not set. PHAZE_CONTROL_ENV=production requires PHAZE_OPERATOR_PASSWORD (or PHAZE_OPERATOR_PASSWORD_FILE)`.
     A password shorter than 12 characters starts, with a warning in the log. An existing install
     that upgrades to this release does not start either until its `.env` has this line: see
     [the upgrade note](deployment.md#read-first-the-api-does-not-start-until-the-operator-password-is-set).
   - **`PHAZE_IMAGE_TAG`** is the release the file-server containers run. Check that it exists:

     ```bash
     docker manifest inspect ghcr.io/simplicityguy/phaze:2027.1.0
     ```

     A published release prints a JSON manifest. `manifest unknown` means it is not published
     yet: stop here, because step 11 cannot pull it.
   - **`SCAN_PATH`** is the folder on this host that holds your music. Inside the containers it
     is always `/data/music`.
   - **The LLM key**: `ANTHROPIC_API_KEY` works with the default model (`LLM_MODEL=claude-sonnet-5`).
     For OpenAI, set `OPENAI_API_KEY` and an OpenAI model in `LLM_MODEL` instead.

   Then check the file:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.agent.yml config --quiet
   ```

   It prints nothing when the file is complete. An error such as
   `required variable PHAZE_IMAGE_TAG is missing a value` names the line you still have to set.

5. **Download the analysis models.**

   ```bash
   just download-models models
   ```

   It fetches 68 files (3.1 GB) into `./models` and prints one `model download complete` line per
   file. Phaze never downloads them by itself: the file-server containers check them when they
   start and stop if one is missing. The models are under a NonCommercial Creative Commons
   licence, not under phaze's MIT licence; see
   [Third-party licences](../README.md#third-party-licences). If you already have the 68 files,
   set `MODELS_PATH` in `.env` to their folder and skip this step.

6. **Start the app server.**

   ```bash
   just up
   ```

   It builds the image the first time (a few minutes), then starts four containers: `api`,
   `worker`, `postgres` and `redis` (Valkey). You should see `Started` for each. The api upgrades
   the database by itself on start.

7. **Check that it answers.**

   ```bash
   curl --cacert ./certs/phaze-ca.crt https://localhost:8000/health
   ```

   You should see `{"status":"ok"}`. If the connection is refused, wait a few seconds and try
   again; `just logs` shows what the api is doing. Phaze speaks HTTPS with its own certificate
   authority, which it writes to `certs/phaze-ca.crt`. It listens on `127.0.0.1` only, so only this
   host can open it (see [Deployment](deployment.md#read-first-the-api-listens-on-127001-and-answers-only-to-its-own-names)
   to open it to your network).

8. **Log in.**

   Open <https://localhost:8000> in a browser. It warns about the certificate until you trust
   `certs/phaze-ca.crt`. You should see the login page: type your `PHAZE_OPERATOR_PASSWORD`. A
   login lasts 7 days in that browser. The Summary then shows one step: **Register a file server**.

   A script logs in with `POST /login` and keeps the cookie; see
   [Scripts](deployment.md#read-first-the-api-does-not-start-until-the-operator-password-is-set).

9. **Register the file server.**

   ```bash
   docker compose exec api uv run phaze agents add --id fileserver-1 --name "File Server 1" --scan-roots /data/music
   ```

   You should see `Agent 'fileserver-1' registered.`, a `token:` line and
   `queue: phaze-agent-fileserver-1`. **Copy the token now**: it is printed once and cannot be
   shown again (phaze stores only its hash). Do not paste it anywhere but `.env`.

10. **Tell the file server who it is.** Add these lines to `.env`:

    ```bash
    PHAZE_AGENT_API_URL=https://api:8000
    PHAZE_AGENT_ID=fileserver-1
    PHAZE_AGENT_TOKEN=<the token from step 9>
    PHAZE_AGENT_QUEUE=phaze-agent-fileserver-1
    PHAZE_AGENT_CA_FILE=/certs/phaze-ca.crt
    PHAZE_AGENT_ENV=production
    PHAZE_AGENT_SCAN_ROOTS=/data/music
    ```

    `api` is the app server's name inside Docker. The queue is always `phaze-agent-` plus the id.

11. **Start the file server next to the app server.**

    ```bash
    just up-all
    ```

    It pulls `ghcr.io/simplicityguy/phaze:2027.1.0` and starts `worker-analyze`, `worker-meta`,
    `worker-io` and `watcher`; `api` and `worker` restart to read the new lines. After about a
    minute, check one of them:

    ```bash
    docker compose -f docker-compose.yml -f docker-compose.agent.yml logs worker-meta | grep "startup complete"
    ```

    You should see `startup complete agent_id=fileserver-1 queue=phaze-agent-fileserver-1-meta lane=meta`.
    The **Agents** page in the console shows the file server as online.

12. **Scan your music.** In the console, open **Discover**, choose **File Server 1
    (fileserver-1)** and the scan root `/data/music`, and press **Start Scan**.

    You should see `Scan complete`, with the number of files found (for example `3 / 3 files`).

13. **Read the tags.** Open **Metadata** and press **EXTRACT ALL**, then confirm.

    You should see `Enqueued <n> files for metadata extraction.`

14. **Analyze the audio.** Open **Analyze** and press **RUN ANALYSIS**, then confirm.

    You should see `Enqueued <n> local, 0 cloud, 0 awaiting cloud for analysis.` A file takes
    roughly its own length, or less, on a normal amd64 host. Proposals need both tags and analysis.

15. **Generate proposals.** Open **Propose changes** and press **GENERATE ALL**, then confirm.
    This is the step that sends your file data to the LLM provider.

    You should see `Enqueued <n> files for proposal generation in <b> batches.`, and then each file
    with a proposed name and folder. Nothing moves: a proposal is only a suggestion. How phaze names files is described in the
    [README](../README.md#how-phaze-names-files).

16. **Review.** Open **Changes Review**. Each row shows the file's path now and after, for example
    `/data/music/performances/radioshows/Essential Night/Mira Vale - Live @ Essential Night Episode 12.mp3`.
    Press **APPROVE** on the rows you want (you can edit a row first), and reject or skip the rest.

    Approved rows move to the **Approved** tab. Still nothing moves on disk.

17. **Back up the database.**

    ```bash
    just backup-db
    ```

    You should see `backup-db: OK backups/phaze_<time> (<n> bytes of dump)` after a few seconds. Do this before
    every Execute: once a file is moved, its old path exists only in the database. How to restore
    is in the [runbook](runbook.md#restore-a-backup).

18. **Execute approved.** Open **Execute approved**. It lists every file it will move and to where.
    Press **EXECUTE APPROVED**. The dialog names each move and says `Back up first: run just backup-db`;
    press **Execute <n>** to start.

    You should see the batch run to the end. Each file is copied to its new place, checked, and
    only then removed from the old one. The **Audit log** shows each move as `Move` with `✓ Completed`,
    and the file is now in its new folder under `SCAN_PATH`. If a rename failed, press **REVIEW AGAIN** on its row in Changes Review: it goes back to
    Needs Review, where you can edit and approve it again.

To stop everything, run `just down-all`. Your database and settings stay for the next `just up-all`.

### The pipeline in one picture

A file moves through six stages. Each stage's state (`not_started`, `in_flight`, `done`,
`skipped`, `failed`) is read from that stage's own results; see
[Database → Derived per-stage status](database.md#derived-per-stage-status).

![Your First Workflow](diagrams/quick-start-1.png)

[Open the interactive-size HTML](diagrams/quick-start-1.html) · [Download SVG](diagrams/quick-start-1.svg)

## 🧪 Running the tests

The suite needs real Postgres and Redis. The manual full gate starts the shared harness and
automatically carves an isolated seat when the three resource exports are not already set:

```bash
just check          # lint + typecheck + full suite + 95% line-coverage floor
```

Beadhive uses `just check-fast` at the per-bead `check` and `submit` boundaries. It runs the
change-selected tests plus the fixed documentation floor, escalating to the full suite when the
coverage map cannot safely select. The assembled molecule runs `just check-all`, which adds every
pre-commit hook to the full gate. The exact boundary map is maintained in [Agentic Git Flow](AGF.md).

**One database, one pytest process.** `tests/conftest.py` creates the schema at session start and
drops it at session teardown, so two pytest processes on the same database destroy each other —
whichever finishes first pulls the schema out from under the other, and the loser fails with
hundreds of `relation "…" does not exist` errors that all pass on isolated re-run.

Since the pytest session lock that is prevented rather than merely documented: `pytest_sessionstart` takes a
Postgres advisory lock on the resolved database and holds it for the whole run. A second process is
refused **before collection** with `SharedTestDatabaseError`, naming the holder's pid. That error
comes from `tests/db_guard.py`; it is a harness precondition, not a bug in the suite.

The trap is ordinary: re-running a subset "just to check something" in a second terminal while the
full suite is still going is enough to trigger it.

**Working in more than one worktree at a time?** Isolate each seat — never share Postgres *or*
Redis:

```bash
just provision-test-db-seat <name>
```

It normalizes `<name>` into `<derived>` (hyphens become underscores, plus a short hash of the
original `<name>` so e.g. `my-seat` and `my_seat` can't collide onto one shared seat), creates
`phaze_<derived>_test` + `phaze_<derived>_migrations_test`, and allocates a dedicated Redis
logical database, then prints three exports. **Copy the exports it prints** rather than
constructing the DSN from `<name>` yourself — they agree only when `<name>` has no hyphens.
Export **all three**:

```bash
export TEST_DATABASE_URL="postgresql+asyncpg://phaze:phaze@127.0.0.1:5433/phaze_<derived>_test"
export MIGRATIONS_TEST_DATABASE_URL="postgresql+asyncpg://phaze:phaze@127.0.0.1:5433/phaze_<derived>_migrations_test"
export PHAZE_REDIS_URL="redis://127.0.0.1:6380/<index>"
```

Exporting only the first is the common mistake: Redis stays shared and one seat's fixture sweep
deletes another's live keys mid-test. Two worktrees with their own `provision-test-db-seat` databases are the
supported way to run concurrently.

**When the worktree is finished, hand its Redis index back** — the logical-DB space is finite (64
by default) and shared by every seat on the machine:

```bash
just release-test-db-seat <name> # frees this seat's index; stops and clears nothing
just list-test-db-seats       # who holds what, and why each seat is considered in use
just reclaim-test-db-seats    # dry run: which seats a sweep would free (--apply to do it)
```

If allocation ever refuses because the space is full, `just reclaim-test-db-seats` is the answer.
**Never `just down-test-db`** — it removes the containers every other seat is using and destroys
their databases mid-run.

Every run prints its resolved target in the pytest header — check it before trusting a green run.
`exclusive` means this process holds the lock; `unlocked` means it does not, and the run is
unprotected. See [CLAUDE.md](../CLAUDE.md) for the full rules.

## 🩹 Common Setup Issues

- **The api stops with `PHAZE_OPERATOR_PASSWORD is not set`.**
  Set `PHAZE_OPERATOR_PASSWORD` in `.env` (at least 12 characters) and run `just up` again.

- **The file-server containers restart with `PHAZE_QUEUE_URL is required when PHAZE_ROLE=agent`.**
  `PHAZE_QUEUE_URL` still names the host `postgres`. On one host use `phaze-db`
  (step 4); on a separate file server use the app server's LAN address.

- **Execute lists the file server under "Agent must be upgraded".**
  `PHAZE_IMAGE_TAG` names a release older than `2027.1.0`. Set it to the release the server
  runs and run `just up-all` again.

- **The worker exits with `essentia models are not provisioned at /models`.**
  The analyze stage needs the pre-trained TensorFlow models, and phaze never downloads
  them. The message lists every missing or wrong-size file. Point
  `MODELS_PATH` at the consolidated model directory, or provision the default one:

  ```bash
  just download-models models
  ```

  Confirm the 68 `.pb`/`.json` files exist under the directory named by `MODELS_PATH`
  (default `./models`).

- **API returns 500s about missing tables / relations.**
  The schema has not been migrated. Apply migrations and confirm the current revision:

  ```bash
  just upgrade-db      # uv run alembic upgrade head
  just show-db-revision # uv run alembic current
  ```

- **`just up` fails with a port already in use (8000, 5432, or 6379).**
  Another process is bound to one of the published ports. Stop the conflicting service,
  or change the mapping — `API_PORT`, `POSTGRES_BIND_IP` (the 5432 publish, default
  `127.0.0.1`), and `REDIS_BIND_IP` are configurable in `.env`.
  Inspect what is running with `just ps-docker`.

## ➡️ Next Steps

- [Architecture Overview](architecture.md) — services, data flow, and the approval pipeline.
- [Configuration](configuration.md) — every environment variable, default, and required setting.
- [Database Schema & Migrations](database.md) — PostgreSQL schema and Alembic workflow.
- [API Reference](api.md) — REST and HTMX endpoints for scan, pipeline, proposals, and execution.
- [Deployment Guide](deployment.md) — distributed two-host (control + agent) production setup.
- [Project Structure](project-structure.md) — codebase layout and module organization.
