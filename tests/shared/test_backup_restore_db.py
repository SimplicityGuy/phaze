"""``just backup-db`` and ``just restore-db`` against real throwaway Postgres containers (phaze-r6tvl).

Every container here is started and removed by this module: never the shared ``phaze-test-db``, and
never host port 5432 (each publishes a random loopback port only so alembic, SAQ and the app's own
services can reach it). The scripts themselves only ever ``docker exec`` into the container they are
pointed at.

What is held in place, by acceptance criterion:

* backup: a timestamped 0700 directory of 0600 files, read back in full by pg_restore and checksummed;
  never overwritten; a failed or truncated dump leaves nothing behind.
* restore refuses without the confirmation, with a live session, or with a damaged backup, and each
  refusal leaves every database exactly as it was.
* round trip: row counts and every original path match, the roles the target lacked are created with
  their passwords and grants, the roles it had (analytics_ro, the superuser) keep theirs, and
  analytics_ro can read its views and cannot write.
* after a restore no archive-changing job (execute_approved_batch, quarantine_companion,
  write_file_tags, write_cue_sheet) runs on its own: a real SAQ dequeue and sweep get none, the
  controller's startup reconcilers (backfill_ledger_from_saq_jobs, recover_orphaned_work) enqueue
  none, and a new tag write and a new CUE write for the same file can be queued again.
* backups/ is ignored by git and kept out of the docker build context.
"""

# ruff: noqa: S608 - every value put into SQL here is a literal or a uuid this module generated.

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any
import uuid

import pytest

from tests._throwaway_docker import docker, remove_container_with_volumes, volumes_still_present
from tests.analytics_role import ensure_analytics_role, set_analytics_role_password


if TYPE_CHECKING:
    from collections.abc import Iterator


REPO_ROOT = Path(__file__).resolve().parents[2]
BACKUP_SCRIPT = REPO_ROOT / "scripts" / "backup-db.sh"
RESTORE_SCRIPT = REPO_ROOT / "scripts" / "restore-db.sh"
PG_IMAGE = "postgres:19-alpine"
ARCHIVE_CHANGING = ("execute_approved_batch", "quarantine_companion", "write_file_tags", "write_cue_sheet")
AGENT_ID = "agent-backup-test"
META_QUEUE = f"phaze-agent-{AGENT_ID}-meta"
ANALYZE_QUEUE = f"phaze-agent-{AGENT_ID}-analyze"
FILE_COUNT = 25


def _docker_usable() -> bool:
    return shutil.which("docker") is not None and docker("info").returncode == 0


needs_docker = pytest.mark.skipif(not _docker_usable(), reason="needs a working docker daemon to start throwaway Postgres containers")


# --- containers ------------------------------------------------------------------------------------


@dataclass
class Pg:
    container: str
    port: int
    password: str

    def dsn(self, db: str = "phaze", *, driver: str = "postgresql") -> str:
        return f"{driver}://phaze:{self.password}@127.0.0.1:{self.port}/{db}"


def _start_postgres(label: str, password: str, *, with_init_scripts: bool) -> Pg:
    container = f"phaze-r6tvl-{label}-{uuid.uuid4().hex[:8]}"
    args = ["run", "-d", "--name", container, "-p", "127.0.0.1::5432"]
    args += ["-e", "POSTGRES_USER=phaze", "-e", f"POSTGRES_PASSWORD={password}", "-e", "POSTGRES_DB=phaze"]
    if with_init_scripts:
        # Exactly what docker-compose.yml mounts: a fresh volume gets analytics_ro at first start.
        args += ["-v", f"{REPO_ROOT / 'deploy' / 'postgres-init'}:/docker-entrypoint-initdb.d:ro"]
    started = docker(*args, PG_IMAGE)
    if started.returncode != 0:
        pytest.skip(f"could not start a throwaway Postgres: {started.stderr.strip()}")
    # Probe over TCP: the image's first-boot temporary server listens on the unix socket only.
    for _ in range(240):
        if docker("exec", container, "psql", "-h", "127.0.0.1", "-U", "phaze", "-d", "postgres", "-tAc", "select 1").returncode == 0:
            break
        time.sleep(0.25)
    else:
        _remove(container)
        pytest.skip("throwaway Postgres never became ready")
    port = int(docker("port", container, "5432/tcp").stdout.strip().splitlines()[0].rsplit(":", 1)[1])
    return Pg(container=container, port=port, password=password)


def _remove(container: str) -> None:
    volumes = remove_container_with_volumes(container)
    assert not volumes_still_present(volumes), f"{container} left anonymous volumes behind: {volumes}"


def psql(pg: Pg, sql: str, db: str = "phaze") -> str:
    result = docker("exec", pg.container, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "phaze", "-d", db, "-tAc", sql)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def login(pg: Pg, user: str, password: str, sql: str = "select 1", db: str = "phaze") -> subprocess.CompletedProcess[str]:
    """Log in over the container's network address, which pg_hba routes to scram-sha-256.

    The unix socket and 127.0.0.1 are ``trust`` in this image and would accept any password.
    """
    command = f'psql -X -h "$(hostname -i | cut -d" " -f1)" -U {user} -d {db} -tAc "{sql}"'
    return docker("exec", "-e", f"PGPASSWORD={password}", pg.container, "sh", "-c", command)


def databases(pg: Pg) -> list[str]:
    return psql(pg, "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY 1", db="postgres").splitlines()


def table_counts(pg: Pg, db: str = "phaze") -> dict[str, int]:
    rows = psql(
        pg,
        """
        SELECT table_name, (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM public.%I', table_name), false, true, '')))[1]::text
        FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY 1
        """,
        db=db,
    )
    return {name: int(count) for name, count in (line.split("|") for line in rows.splitlines())}


def run_script(script: Path, *args: str, env: dict[str, str], path_prefix: Path | None = None) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, **env}
    if path_prefix is not None:
        full_env["PATH"] = f"{path_prefix}{os.pathsep}{full_env['PATH']}"
    return subprocess.run(  # noqa: S603 - literal argv
        ["bash", str(script), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        env=full_env,
        stdin=subprocess.DEVNULL,
        cwd=REPO_ROOT,
    )


# --- the source database ---------------------------------------------------------------------------


@dataclass
class Seeded:
    file_ids: list[str] = field(default_factory=list)
    applied_file_id: str = ""
    ledger_keys: dict[str, str] = field(default_factory=dict)
    queued_tag_log: str = ""
    completed_tag_log: str = ""
    queued_cue_log: str = ""


def _migrate(pg: Pg) -> None:
    env = {**os.environ, "PHAZE_DATABASE_URL": pg.dsn(driver="postgresql+asyncpg")}
    env.pop("TEST_DATABASE_URL", None)
    result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], capture_output=True, text=True, check=False, env=env, cwd=REPO_ROOT)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]


async def _seed_queue(pg: Pg, seeded: Seeded) -> None:
    """Real SAQ jobs in every state restore has to handle, written by SAQ itself."""
    from saq.job import Status
    from saq.queue.postgres import PostgresQueue

    meta = PostgresQueue.from_url(pg.dsn(), name=META_QUEUE)
    analyze = PostgresQueue.from_url(pg.dsn(), name=ANALYZE_QUEUE)
    await meta.connect()
    await analyze.connect()
    try:
        batch = str(uuid.uuid4())
        await meta.enqueue("execute_approved_batch", batch_id=batch, agent_id=AGENT_ID, timeout=0)
        active = await meta.dequeue(timeout=5)  # now `active`, as a move in flight is at backup time
        assert active is not None
        assert active.function == "execute_approved_batch"
        await meta.enqueue("execute_approved_batch", batch_id=str(uuid.uuid4()), agent_id=AGENT_ID)
        done = await meta.dequeue(timeout=5)
        assert done is not None
        await meta.finish(done, Status.COMPLETE)  # finished history is kept as it was
        await meta.enqueue("execute_approved_batch", batch_id=str(uuid.uuid4()), agent_id=AGENT_ID)  # queued
        for function in ARCHIVE_CHANGING[1:]:
            await meta.enqueue(function, key=seeded.ledger_keys[function], agent_id=AGENT_ID)
        await analyze.enqueue("process_file", key=seeded.ledger_keys["process_file"], file_id=seeded.file_ids[0], agent_id=AGENT_ID)
    finally:
        await meta.disconnect()
        await analyze.disconnect()


def _seed(pg: Pg) -> Seeded:
    seeded = Seeded(file_ids=[str(uuid.uuid4()) for _ in range(FILE_COUNT)])
    rows = ", ".join(
        f"('{fid}', '{n:064x}', '/music/set-{n:02d}/track-{n:02d}.mp3', 'track-{n:02d}.mp3', '/music/set-{n:02d}/track-{n:02d}.mp3', 'mp3', {1000 + n}, '{AGENT_ID}')"
        for n, fid in enumerate(seeded.file_ids)
    )
    psql(
        pg,
        "INSERT INTO agents (id, name, token_hash, last_seen_at) VALUES "
        f"('{AGENT_ID}', 'backup test agent', 'hash-main', now()), "
        "('agent-later-revoked', 'revoked after the backup', 'hash-revoked', NULL), "
        "('agent-later-deleted', 'deleted after the backup', 'hash-deleted', NULL)",
    )
    psql(pg, f"INSERT INTO files (id, sha256_hash, original_path, original_filename, current_path, file_type, file_size, agent_id) VALUES {rows}")
    seeded.applied_file_id = seeded.file_ids[1]
    psql(
        pg,
        f"INSERT INTO proposals (id, file_id, proposed_filename, status) VALUES ('{uuid.uuid4()}', '{seeded.applied_file_id}', 'renamed.mp3', 'executed')",
    )

    seeded.queued_tag_log, seeded.completed_tag_log, seeded.queued_cue_log = (str(uuid.uuid4()) for _ in range(3))
    review_id = str(uuid.uuid4())
    seeded.ledger_keys = {
        "quarantine_companion": f"quarantine_companion:{review_id}",
        "write_file_tags": f"write_file_tags:{seeded.queued_tag_log}",
        "write_cue_sheet": f"write_cue_sheet:{seeded.queued_cue_log}",
        "process_file": f"process_file:{seeded.file_ids[0]}",
        # No live job holds this key, so recovery owns it: the positive control that recovery really ran.
        "extract_file_metadata": f"extract_file_metadata:{seeded.file_ids[2]}",
    }
    fid = seeded.applied_file_id
    psql(
        pg,
        "INSERT INTO tag_write_log (id, file_id, before_tags, after_tags, source, status) VALUES "
        f"('{seeded.queued_tag_log}', '{fid}', '{{}}', '{{\"title\": \"new\"}}', 'manual_edit', 'queued'), "
        f"('{seeded.completed_tag_log}', '{fid}', '{{}}', '{{\"title\": \"old\"}}', 'manual_edit', 'completed')",
    )
    psql(pg, f"INSERT INTO cue_write_log (id, file_id, content_sha256, status) VALUES ('{seeded.queued_cue_log}', '{fid}', '{'c' * 64}', 'queued')")
    for function, key in seeded.ledger_keys.items():
        natural = key.split(":", 1)[1]
        psql(
            pg,
            "INSERT INTO scheduling_ledger (key, function, routing, payload) VALUES "
            f"('{key}', '{function}', 'agent', '{{\"agent_id\": \"{AGENT_ID}\", \"file_id\": \"{natural}\"}}')",
        )

    asyncio.run(_seed_queue(pg, seeded))

    # Role DDL on analytics_ro goes through the shared helper (tests/shared/test_analytics_role_ddl_confined.py).
    asyncio.run(set_analytics_role_password(pg.dsn("postgres", driver="postgresql+asyncpg"), "ro-source"))
    psql(pg, "CREATE ROLE phaze_app LOGIN PASSWORD 'app-source'", db="postgres")
    psql(pg, "GRANT SELECT ON files TO phaze_app")
    return seeded


@dataclass
class Source:
    pg: Pg
    seeded: Seeded
    backup: Path
    counts: dict[str, int]
    paths: list[str]
    backup_result: subprocess.CompletedProcess[str]


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Source]:
    pg = _start_postgres("source", "pw-source", with_init_scripts=True)
    try:
        _migrate(pg)
        seeded = _seed(pg)
        root = tmp_path_factory.mktemp("r6tvl") / "backups"
        result = run_script(BACKUP_SCRIPT, env={"PHAZE_DB_CONTAINER": pg.container, "PHAZE_BACKUP_DIR": str(root)})
        assert result.returncode == 0, result.stderr
        (backup,) = root.iterdir()
        yield Source(
            pg=pg,
            seeded=seeded,
            backup=backup,
            counts=table_counts(pg),
            paths=psql(pg, "SELECT original_path FROM files ORDER BY original_path").splitlines(),
            backup_result=result,
        )
    finally:
        _remove(pg.container)


# --- backup ----------------------------------------------------------------------------------------


@needs_docker
def test_backup_writes_a_verified_private_timestamped_directory(source: Source) -> None:
    assert re.fullmatch(r"phaze_\d{8}T\d{6}Z", source.backup.name)
    assert stat.S_IMODE(source.backup.stat().st_mode) == 0o700
    assert stat.S_IMODE(source.backup.parent.stat().st_mode) == 0o700, "a backup root the script creates is private too"
    files = sorted(p.name for p in source.backup.iterdir())
    assert files == ["MANIFEST", "SHA256SUMS", "database.dump", "roles.sql"]
    for name in files:
        assert stat.S_IMODE((source.backup / name).stat().st_mode) == 0o600, name
    check = subprocess.run(["shasum", "-a", "256", "-c", "SHA256SUMS"], cwd=source.backup, capture_output=True, text=True, check=False)  # noqa: S607
    assert check.returncode == 0, check.stdout + check.stderr
    roles = (source.backup / "roles.sql").read_text()
    created = {line.removeprefix("CREATE ROLE ").rstrip(";") for line in roles.splitlines() if line.startswith("CREATE ROLE ")}
    assert "analytics_ro" in created, "the cluster role a plain pg_dump omits"
    manifest = (source.backup / "MANIFEST").read_text()
    assert "database=phaze\n" in manifest
    assert "owner=phaze\n" in manifest
    # The active move, the queued move, and one each of quarantine, tag and CUE writes.
    assert "unfinished_archive_changing_jobs=5\n" in manifest
    assert "WARNING: 5 archive-changing job(s) were unfinished" in source.backup_result.stderr


def _fixed_date(bin_dir: Path) -> Path:
    bin_dir.mkdir(exist_ok=True)
    shim = bin_dir / "date"
    shim.write_text("#!/bin/sh\necho 20261225T120000Z\n")
    shim.chmod(0o755)
    return bin_dir


@needs_docker
def test_backup_never_overwrites_an_existing_backup(source: Source, tmp_path: Path) -> None:
    root = tmp_path / "backups"
    env = {"PHAZE_DB_CONTAINER": source.pg.container, "PHAZE_BACKUP_DIR": str(root)}
    shim = _fixed_date(tmp_path / "bin")
    first = run_script(BACKUP_SCRIPT, env=env, path_prefix=shim)
    assert first.returncode == 0, first.stderr
    backup = root / "phaze_20261225T120000Z"
    before = (backup / "SHA256SUMS").read_text(), (backup / "database.dump").read_bytes()

    second = run_script(BACKUP_SCRIPT, env=env, path_prefix=shim)

    assert second.returncode != 0
    assert "refusing to overwrite" in second.stderr
    assert ((backup / "SHA256SUMS").read_text(), (backup / "database.dump").read_bytes()) == before
    assert sorted(p.name for p in root.iterdir()) == [backup.name], "no second or partial directory"


@needs_docker
def test_a_failed_dump_leaves_no_file_behind(source: Source, tmp_path: Path) -> None:
    root = tmp_path / "backups"
    result = run_script(BACKUP_SCRIPT, env={"PHAZE_DB_CONTAINER": source.pg.container, "PHAZE_BACKUP_DIR": str(root), "PHAZE_DB_NAME": "no_such_db"})
    assert result.returncode != 0
    assert "no backup was written" in result.stderr
    assert list(root.iterdir()) == []


@needs_docker
def test_a_truncated_dump_is_caught_and_leaves_no_file_behind(source: Source, tmp_path: Path) -> None:
    """pg_dump "succeeds" but the bytes stop short: only reading the dump back can tell."""
    real_docker = shutil.which("docker")
    assert real_docker is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "docker"
    shim.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        f'  if [ "$a" = pg_dump ]; then "{real_docker}" "$@" | head -c 4096; exit 0; fi\n'
        "done\n"
        f'exec "{real_docker}" "$@"\n'
    )
    shim.chmod(0o755)
    root = tmp_path / "backups"

    result = run_script(BACKUP_SCRIPT, env={"PHAZE_DB_CONTAINER": source.pg.container, "PHAZE_BACKUP_DIR": str(root)}, path_prefix=bin_dir)

    assert result.returncode != 0
    assert "pg_restore cannot read" in result.stderr
    assert list(root.iterdir()) == []


# --- restore refusals ------------------------------------------------------------------------------


def _restore(pg: Pg, backup: Path, *confirm: str) -> subprocess.CompletedProcess[str]:
    return run_script(RESTORE_SCRIPT, str(backup), *confirm, env={"PHAZE_DB_CONTAINER": pg.container})


@needs_docker
@pytest.mark.parametrize("confirm", [(), ("",), ("phaze_wrong",)])
def test_restore_refuses_without_the_confirmation(source: Source, confirm: tuple[str, ...]) -> None:
    before = databases(source.pg), table_counts(source.pg)
    result = _restore(source.pg, source.backup, *confirm)
    assert result.returncode != 0
    assert "refusing: no confirmation" in result.stderr
    assert (databases(source.pg), table_counts(source.pg)) == before


# Run inside the database the holder is connected to, so the view is scoped to it and the probe excludes itself.
_HOLDER = "SELECT {} FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() AND query LIKE 'SELECT pg_sleep%'"


@needs_docker
def test_restore_refuses_while_a_session_is_connected(source: Source) -> None:
    holder = docker("exec", "-d", source.pg.container, "psql", "-U", "phaze", "-d", "phaze", "-c", "SELECT pg_sleep(60)")
    assert holder.returncode == 0, holder.stderr
    try:
        for _ in range(40):
            if psql(source.pg, _HOLDER.format("pid")):
                break
            time.sleep(0.25)
        before = databases(source.pg), table_counts(source.pg)
        result = _restore(source.pg, source.backup, "phaze")
        assert result.returncode != 0
        assert "refusing: 1 session(s) are connected to 'phaze'" in result.stderr
        assert (databases(source.pg), table_counts(source.pg)) == before
    finally:
        psql(source.pg, _HOLDER.format("pg_terminate_backend(pid)"))


@needs_docker
def test_restore_refuses_a_damaged_backup(source: Source, tmp_path: Path) -> None:
    damaged = tmp_path / source.backup.name
    shutil.copytree(source.backup, damaged)
    dump = damaged / "database.dump"
    data = bytearray(dump.read_bytes())
    data[len(data) // 2] ^= 0xFF
    dump.write_bytes(bytes(data))
    before = databases(source.pg)
    result = _restore(source.pg, damaged, "phaze")
    assert result.returncode != 0
    assert "checksums do not match" in result.stderr
    assert databases(source.pg) == before


# --- the round trip --------------------------------------------------------------------------------


@dataclass
class Restored:
    pg: Pg
    result: subprocess.CompletedProcess[str]


@pytest.fixture(scope="module")
def restored(source: Source) -> Iterator[Restored]:
    """A different host: no init scripts, its own superuser password, and its own analytics_ro password."""
    pg = _start_postgres("target", "pw-target", with_init_scripts=False)
    try:
        # Provisioned the deployment's way (deploy/postgres-init), with this host's own password.
        target_url = pg.dsn("postgres", driver="postgresql+asyncpg")
        asyncio.run(ensure_analytics_role(target_url))
        asyncio.run(set_analytics_role_password(target_url, "ro-target"))
        result = _restore(pg, source.backup, "phaze")
        assert result.returncode == 0, result.stdout + result.stderr
        yield Restored(pg=pg, result=result)
    finally:
        _remove(pg.container)


@needs_docker
def test_round_trip_row_counts_and_original_paths_match(source: Source, restored: Restored) -> None:
    counts = table_counts(restored.pg)
    changed = {"saq_jobs", "scheduling_ledger"}
    assert {t: c for t, c in counts.items() if t not in changed} == {t: c for t, c in source.counts.items() if t not in changed}
    assert counts["files"] == FILE_COUNT
    # Five unfinished archive-changing jobs are gone; the finished move and the queued analysis stay.
    assert counts["saq_jobs"] == source.counts["saq_jobs"] - 5
    # Three ledger rows of archive-changing work are gone; process_file and extract_file_metadata stay.
    assert counts["scheduling_ledger"] == source.counts["scheduling_ledger"] - 3
    assert psql(restored.pg, "SELECT original_path FROM files ORDER BY original_path").splitlines() == source.paths
    kept = [db for db in databases(restored.pg) if db.startswith("phaze_pre_restore_")]
    assert len(kept) == 1, "the replaced database is kept, not dropped"
    assert "the previous database is kept as" in restored.result.stdout
    assert f"dropdb -U phaze {kept[0]}" in restored.result.stdout


@needs_docker
def test_restore_creates_only_missing_roles_and_never_changes_existing_ones(restored: Restored) -> None:
    pg = restored.pg
    assert "created missing role phaze_app (can log in)" in restored.result.stdout
    # Missing on the target: created with the backup's password, and its grant came back with the dump.
    assert login(pg, "phaze_app", "app-source", "SELECT count(*) FROM files").stdout.strip() == str(FILE_COUNT)
    # Present on the target: their passwords are the target's, never the backup's.
    assert login(pg, "phaze", "pw-target").returncode == 0
    assert login(pg, "phaze", "pw-source").returncode != 0
    assert login(pg, "analytics_ro", "ro-target").returncode == 0
    assert login(pg, "analytics_ro", "ro-source").returncode != 0


@needs_docker
def test_the_analytics_role_reads_its_views_and_cannot_write(restored: Restored) -> None:
    pg = restored.pg
    read = login(pg, "analytics_ro", "ro-target", "SELECT count(*) FROM analytics_files")
    assert read.returncode == 0, read.stderr
    assert read.stdout.strip() == str(FILE_COUNT)
    assert login(pg, "analytics_ro", "ro-target", "SELECT count(*) FROM files").returncode != 0, "no base-table access"
    write = login(pg, "analytics_ro", "ro-target", "CREATE TABLE analytics_probe (x int)")
    assert write.returncode != 0
    assert "read-only transaction" in write.stderr


# --- nothing archive-changing runs again on its own ------------------------------------------------


@needs_docker
def test_restore_reports_what_it_closed_by_kind(restored: Restored) -> None:
    out = restored.result.stdout
    for kind in ARCHIVE_CHANGING:
        assert re.search(rf"unfinished job\(s\): .*\b{kind}=\d", out), kind
    assert "execute_approved_batch=2" in out
    assert re.search(r"ledger row\(s\): .*quarantine_companion=1", out)
    assert "queued tag write(s) closed as failed: 1" in out
    assert "queued CUE write(s) closed as failed: 1" in out
    assert "junk review(s) left executing: 0" in out
    # A fresh host has no live agents table to take credentials from, so the operator is shown who can log in.
    assert _no_lineage(0) + "agent-backup-test, agent-later-deleted, agent-later-revoked" in out


@needs_docker
def test_no_archive_changing_job_is_left_unfinished(restored: Restored) -> None:
    unfinished = psql(
        restored.pg,
        "SELECT convert_from(job, 'UTF8')::jsonb->>'function', status FROM saq_jobs WHERE status IN ('new', 'queued', 'active', 'aborting') ORDER BY 1",
    )
    assert unfinished == "process_file|queued", "only the analysis survives; every archive-changing job is gone"
    assert psql(restored.pg, "SELECT count(*) FROM saq_jobs WHERE status = 'complete'") == "1", "finished history is untouched"
    assert sorted(psql(restored.pg, "SELECT function FROM scheduling_ledger").splitlines()) == ["extract_file_metadata", "process_file"]


@needs_docker
async def test_a_real_saq_worker_dequeues_no_archive_changing_job(restored: Restored) -> None:
    from saq.queue.postgres import PostgresQueue

    meta = PostgresQueue.from_url(restored.pg.dsn(), name=META_QUEUE)
    analyze = PostgresQueue.from_url(restored.pg.dsn(), name=ANALYZE_QUEUE)
    await meta.connect()
    await analyze.connect()
    try:
        await meta.sweep()  # what a worker does every minute: requeue stuck active jobs
        assert await meta.dequeue(timeout=1) is None
        job = await analyze.dequeue(timeout=5)
        assert job is not None, "positive control: the restored queue still serves the analysis job"
        assert job.function == "process_file"
    finally:
        await meta.disconnect()
        await analyze.disconnect()


@dataclass
class _RecordingQueue:
    calls: list[str]

    async def connect(self) -> None:
        return None

    async def enqueue(self, function: str, **_: Any) -> object:
        self.calls.append(function)
        return object()


@dataclass
class _RecordingRouter:
    calls: list[str] = field(default_factory=list)

    def queue_for(self, agent_id: str, lane: str) -> _RecordingQueue:  # noqa: ARG002 - the router interface
        return _RecordingQueue(self.calls)

    async def enqueue_for_agent(self, *, agent_id: str, task_name: str, payload: Any) -> object:  # noqa: ARG002 - the router interface
        self.calls.append(task_name)
        return object()

    async def enqueue_for_file(self, *, file_record: Any, task_name: str, payload: Any) -> object:  # noqa: ARG002 - the router interface
        self.calls.append(task_name)
        return object()


async def _controller_startup(dsn: str) -> tuple[list[str], dict[str, Any]]:
    """The controller's startup reconcilers against ``dsn``: ledger backfill, then a FORCED recovery."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from phaze.tasks.reenqueue import backfill_ledger_from_saq_jobs, recover_orphaned_work

    engine = create_async_engine(dsn)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            await backfill_ledger_from_saq_jobs(session)
            await session.commit()
        router = _RecordingRouter()
        outcome = await recover_orphaned_work({"async_session": sessions, "queue": None, "task_router": router}, force=True)
        return router.calls, outcome
    finally:
        await engine.dispose()


@needs_docker
async def test_controller_startup_after_a_restore_enqueues_no_archive_changing_job(source: Source, restored: Restored) -> None:
    calls, outcome = await _controller_startup(restored.pg.dsn(driver="postgresql+asyncpg"))

    assert calls == ["extract_file_metadata"], "positive control: recovery ran and replayed the one read-only orphan"
    for kind in ARCHIVE_CHANGING[1:]:
        assert outcome["stages"][kind]["reenqueued"] == 0, kind
    assert psql(restored.pg, f"SELECT count(*) FROM scheduling_ledger WHERE function IN {ARCHIVE_CHANGING}") == "0", "backfill re-created none"


@needs_docker
async def test_without_the_ledger_cleanup_recovery_would_replay_them(source: Source) -> None:
    """Negative control: delete only the jobs (not the ledger rows) in a copy, and recovery replays all three."""
    pg = source.pg
    psql(pg, "CREATE DATABASE phaze_ctrl TEMPLATE phaze", db="postgres")
    try:
        psql(pg, f"DELETE FROM saq_jobs WHERE convert_from(job, 'UTF8')::jsonb->>'function' IN {ARCHIVE_CHANGING}", db="phaze_ctrl")
        calls, _ = await _controller_startup(pg.dsn("phaze_ctrl", driver="postgresql+asyncpg"))
        assert sorted(set(calls) & set(ARCHIVE_CHANGING)) == sorted(ARCHIVE_CHANGING[1:])
    finally:
        psql(pg, "DROP DATABASE phaze_ctrl", db="postgres")


@needs_docker
async def test_a_new_tag_write_and_cue_write_can_be_queued_for_the_same_file(source: Source, restored: Restored) -> None:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from phaze.models.file import FileRecord
    from phaze.schemas.agent_tasks import CueSourceBinding, WriteCueSheetPayload
    from phaze.services.cue_writer import enqueue_cue_write
    from phaze.services.tag_writer import enqueue_tag_write

    seeded = source.seeded
    closed = psql(restored.pg, f"SELECT status, error_message FROM tag_write_log WHERE id = '{seeded.queued_tag_log}'")
    assert closed.startswith("failed|cancelled by restore-db"), closed
    assert psql(restored.pg, f"SELECT status FROM tag_write_log WHERE id = '{seeded.completed_tag_log}'") == "completed"
    assert psql(restored.pg, f"SELECT status FROM cue_write_log WHERE id = '{seeded.queued_cue_log}'") == "failed"

    engine = create_async_engine(restored.pg.dsn(driver="postgresql+asyncpg"))
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        router = _RecordingRouter()
        async with sessions() as session:
            file_record = (await session.execute(select(FileRecord).where(FileRecord.id == uuid.UUID(seeded.applied_file_id)))).scalar_one()
            tag_log = await enqueue_tag_write(session, router, file_record, {"title": "again"}, "manual_edit")  # type: ignore[arg-type]
            digest = "d" * 64
            binding = CueSourceBinding(
                observation_id=uuid.uuid4(),
                selection_token=uuid.uuid4(),
                media_sha256=digest,
                source_sha256=digest,
                source_revision=None,
                parser_version="1",
                target_mapping_digest=digest,
                content_sha256=digest,
            )
            payload = WriteCueSheetPayload(
                file_id=file_record.id, source_binding=binding, agent_id=AGENT_ID, audio_path=file_record.current_path, content="FILE"
            )
            cue_log = await enqueue_cue_write(session, router, file_record, payload)  # type: ignore[arg-type]
        assert tag_log.status == "queued"
        assert cue_log.status == "queued"
        assert router.calls == ["write_file_tags", "write_cue_sheet"]
    finally:
        await engine.dispose()


# --- the backups never leave the host --------------------------------------------------------------


def test_backups_are_ignored_by_git() -> None:
    probe = "backups/phaze_20261225T120000Z/database.dump"
    result = subprocess.run(["git", "check-ignore", "--no-index", "-q", probe], cwd=REPO_ROOT, check=False)  # noqa: S603, S607 - literal argv
    assert result.returncode == 0, f"{probe} is not ignored by .gitignore"


def _dockerignore_excludes(path: str) -> bool:
    """Docker's rule: the LAST matching pattern wins, and a `!` pattern re-includes."""
    excluded = False
    for raw in (REPO_ROOT / ".dockerignore").read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        pattern = line.lstrip("!").rstrip("/")
        parts = path.split("/")
        prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]
        if any(re.fullmatch(re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*"), prefix) for prefix in prefixes):
            excluded = not negate
    return excluded


def test_backups_are_kept_out_of_the_docker_build_context() -> None:
    assert _dockerignore_excludes("backups/phaze_20261225T120000Z/roles.sql")
    assert "\nbackups/\n" in (REPO_ROOT / ".dockerignore").read_text(), "named explicitly, not only by the allowlist's `*`"
    # The matcher is not vacuous: a path the image needs is still sent.
    assert not _dockerignore_excludes("src/phaze/main.py")


def _no_lineage(registered_again: int) -> str:
    return (
        "agents: the live database is not a continuation of the backup (none, new, empty or rebuilt), so no agent was revoked; "
        f"{registered_again} registered again given the live token; review these, which can still log in: "
    )


async def _authenticates(dsn: str, token: str) -> str | None:
    """Ask the app's own bearer check which agent a token logs in as, or None for its 403."""
    from fastapi import HTTPException
    from fastapi.security import HTTPAuthorizationCredentials
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from phaze.routers.agent_auth import get_authenticated_agent

    engine = create_async_engine(dsn)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            try:
                agent = await get_authenticated_agent(HTTPAuthorizationCredentials(scheme="Bearer", credentials=token), session)
            except HTTPException:
                return None
            return agent.id
    finally:
        await engine.dispose()


@needs_docker
def test_a_restore_over_a_new_migrated_database_revokes_no_agent(source: Source) -> None:
    """The likeliest disaster: the volume was lost, phaze started and migrated, one agent was registered again.

    That live database has an agents table but shares no agent with the backup, so it is no authority
    on the backup's agents: none is revoked, and the operator is shown who can log in.
    """
    pg = _start_postgres("rebuilt", "pw-rebuilt", with_init_scripts=True)
    try:
        _migrate(pg)
        psql(pg, "INSERT INTO agents (id, name, token_hash) VALUES ('agent-new', 'registered after the loss', 'hash-new')")
        result = _restore(pg, source.backup, "phaze")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _no_lineage(0) + "agent-backup-test, agent-later-deleted, agent-later-revoked" in result.stdout
        assert psql(pg, "SELECT id FROM agents WHERE revoked_at IS NOT NULL") == "", "no agent is locked out"
        assert psql(pg, "SELECT count(*) FROM agents") == "3", "the restored database holds the backup's agents"
    finally:
        _remove(pg.container)


@needs_docker
def test_an_agent_registered_again_under_its_old_id_keeps_its_new_token_and_revokes_no_other(source: Source) -> None:
    """After a lost volume the natural step is to register the same host again under the SAME id.

    The rebuilt row has the backup's id but a new created_at, so it is not the backup's agent: the
    live database is still no authority on the others, and none is revoked. The host now holds the
    new token, so that is the one the restored row must accept, checked by the app's own bearer check.
    """
    from phaze.routers.agent_auth import hash_token

    new_token = "phaze_agent_registered-again-after-the-loss"
    pg = _start_postgres("same-id", "pw-same-id", with_init_scripts=True)
    try:
        _migrate(pg)
        psql(pg, f"INSERT INTO agents (id, name, token_hash) VALUES ('{AGENT_ID}', 'registered again', '{hash_token(new_token)}')")
        result = _restore(pg, source.backup, "phaze")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _no_lineage(1) + "agent-backup-test, agent-later-deleted, agent-later-revoked" in result.stdout
        assert psql(pg, "SELECT id FROM agents WHERE revoked_at IS NOT NULL") == "", "no agent is locked out"
        assert asyncio.run(_authenticates(pg.dsn(driver="postgresql+asyncpg"), new_token)) == AGENT_ID
        assert asyncio.run(_authenticates(pg.dsn(driver="postgresql+asyncpg"), "phaze_agent_not-a-token")) is None
    finally:
        _remove(pg.container)


@needs_docker
def test_a_role_setting_that_spans_lines_is_refused_not_run(source: Source, tmp_path: Path) -> None:
    """An ordinary role can set its own session defaults, so a value holding a newline is attacker-shaped.

    Restore filters roles.sql line by line. Were a continuation line passed through, the statement in
    it would run as the superuser; instead the backup is refused before any role is touched.
    """
    pg = source.pg
    psql(pg, r"ALTER ROLE phaze_app SET application_name = E'x\nCREATE ROLE smuggled SUPERUSER LOGIN;\n'", db="postgres")
    try:
        backed = run_script(BACKUP_SCRIPT, env={"PHAZE_DB_CONTAINER": pg.container, "PHAZE_BACKUP_DIR": str(tmp_path / "b")})
    finally:
        psql(pg, "ALTER ROLE phaze_app RESET application_name", db="postgres")
    assert backed.returncode == 0, backed.stdout + backed.stderr
    assert "restore-db will refuse this backup" in backed.stderr
    (backup,) = (tmp_path / "b").iterdir()
    assert "CREATE ROLE smuggled" in (backup / "roles.sql").read_text(), "the payload really is on a line of its own"
    target = _start_postgres("smuggle", "pw-smuggle", with_init_scripts=False)
    try:
        # The role already exists here, so the filter drops the setting's FIRST line: the line after it
        # is the one that would have run on its own.
        psql(target, "CREATE ROLE phaze_app LOGIN", db="postgres")
        before = databases(target), psql(target, "SELECT rolname FROM pg_roles ORDER BY 1", db="postgres")
        result = _restore(target, backup, "phaze")
        assert result.returncode != 0
        assert "a quoted name or value runs onto the next line" in result.stderr
        assert "refusing: roles.sql is not one whole statement per line" in result.stderr
        assert (databases(target), psql(target, "SELECT rolname FROM pg_roles ORDER BY 1", db="postgres")) == before
        assert psql(target, "SELECT count(*) FROM pg_roles WHERE rolname = 'smuggled'", db="postgres") == "0"
    finally:
        _remove(target.container)


@needs_docker
def test_a_failed_restore_leaves_no_new_role_and_no_side_database(source: Source, tmp_path: Path) -> None:
    """pg_restore fails after the missing roles were created: the roles go again, and so does the side database."""
    real_docker = shutil.which("docker")
    assert real_docker is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "docker"
    shim.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = --single-transaction ]; then echo "pg_restore: simulated failure" >&2; exit 1; fi\n'
        "done\n"
        f'exec "{real_docker}" "$@"\n'
    )
    shim.chmod(0o755)
    pg = _start_postgres("failing", "pw-failing", with_init_scripts=True)
    try:
        before = databases(pg), psql(pg, "SELECT rolname FROM pg_roles ORDER BY 1", db="postgres")
        result = run_script(RESTORE_SCRIPT, str(source.backup), "phaze", env={"PHAZE_DB_CONTAINER": pg.container}, path_prefix=bin_dir)
        assert result.returncode != 0
        assert "simulated failure" in result.stderr
        assert "'phaze' was not changed" in result.stderr
        assert (databases(pg), psql(pg, "SELECT rolname FROM pg_roles ORDER BY 1", db="postgres")) == before
    finally:
        _remove(pg.container)


_APP_TABLES = ("saq_jobs", "scheduling_ledger", "tag_write_log", "cue_write_log", "companion_junk_review", "agents", "files")


def test_every_application_table_in_the_scripts_is_schema_qualified() -> None:
    """Superuser SQL runs with search_path=pg_catalog, so an unqualified application table would not even resolve."""
    for script in (BACKUP_SCRIPT, RESTORE_SCRIPT):
        text = script.read_text()
        for table in _APP_TABLES:
            bare = re.findall(rf"(?:FROM|UPDATE|INTO|JOIN)\s+{table}\b", text)
            assert not bare, f"{script.name}: unqualified {table}: {bare}"


@needs_docker
def test_every_psql_session_pins_its_search_path(source: Source) -> None:
    """A function planted in `public` must never shadow a built-in for the superuser (CVE-2018-1058)."""
    lib = REPO_ROOT / "scripts" / "db-backup-lib.sh"
    snippet = f'source "{lib}"; PG_USER=phaze; pg_sql phaze "SHOW search_path"; echo "SHOW search_path" | pg_script phaze'
    result = subprocess.run(  # noqa: S603 - literal argv
        ["bash", "-c", snippet],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PHAZE_DB_CONTAINER": source.pg.container},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["pg_catalog", "pg_catalog"]


def test_the_recipes_run_the_scripts() -> None:
    justfile = (REPO_ROOT / "justfile").read_text()
    assert "backup-db:\n    bash scripts/backup-db.sh\n" in justfile
    assert 'restore-db BACKUP CONFIRM=\'\':\n    bash scripts/restore-db.sh "$1" "$2"\n' in justfile


# --- last: an in-place restore (it replaces the source database) ------------------------------------


@needs_docker
def test_restore_on_the_same_host_swaps_and_keeps_the_replaced_database(source: Source) -> None:
    """Last in the module on purpose: it replaces the source database the tests above read."""
    pg = source.pg
    psql(pg, f"DELETE FROM files WHERE id = '{source.seeded.file_ids[-1]}'")
    # After the backup: a token is rotated, an agent is revoked, and another is deleted.
    psql(pg, f"UPDATE agents SET token_hash = 'hash-main-rotated' WHERE id = '{AGENT_ID}'")
    psql(pg, "UPDATE agents SET revoked_at = now() WHERE id = 'agent-later-revoked'")
    psql(pg, "DELETE FROM agents WHERE id = 'agent-later-deleted'")
    result = _restore(pg, source.backup, "phaze")
    assert result.returncode == 0, result.stdout + result.stderr
    # Credentials come from the live database, never from the backup.
    assert "agents: 2 given the live token or revocation; revoked because the live database no longer has them: agent-later-deleted" in result.stdout
    agents = psql(pg, "SELECT id, token_hash, revoked_at IS NOT NULL FROM agents ORDER BY id").splitlines()
    assert agents == [
        f"{AGENT_ID}|hash-main-rotated|f",
        "agent-later-deleted|hash-deleted|t",
        "agent-later-revoked|hash-revoked|t",
    ]
    assert psql(pg, "SELECT count(*) FROM files") == str(FILE_COUNT)
    (kept,) = (db for db in databases(pg) if db.startswith("phaze_pre_restore_"))
    assert psql(pg, "SELECT count(*) FROM files", db=kept) == str(FILE_COUNT - 1), "the kept database is the one that was replaced"
    assert not [db for db in databases(pg) if db.startswith("phaze_restore_")], "no side database is left behind"
