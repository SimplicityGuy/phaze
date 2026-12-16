"""Behaviour tests for the Redis logical-DB seat registry behind ``just provision-test-db-seat`` (phaze-68wky).

``just provision-test-db-seat <name>`` gives each worktree ("seat") an exclusive Redis logical database,
because two redis-backed test modules run global ``scan_iter``+``delete`` sweeps in fixture setup
AND teardown — on a shared logical database one seat's fixture deletes another seat's live keys
mid-test (phaze-fwo7, guarded by :mod:`tests.shared.test_redis_worktree_isolation`).

**The defect these tests pin.** Allocation used to be ``INCR phaze:test:redis-db-counter``: a
monotonic counter with no reclaim. Every seat that ever ran ``test-db-for`` burned an index
forever, so the counter walked past the 64-database cap and then refused every new seat — indices
68, 73, 74 and 80 were observed live, mostly held by worktrees that no longer existed. Refusing
was right (wrapping onto an occupied index restores phaze-fwo7 silently), but the only remedies
the error offered were ``just down-test-db`` variants, and ``test-db-down`` removes the ONE
Postgres+Redis pair every concurrent worktree shares — the phaze-ieqg incident, where a mid-round
teardown destroyed 89 per-worktree databases and this registry under five in-flight suites. Five
independent fleet reports (hq-6hb, hq-8zr, hq-el5, hq-ew2, hq-ij4) hit that wall, and each invented
a different workaround; one of them dropped Redis isolation altogether, i.e. straight back into
phaze-fwo7.

**Why these tests use a real Redis — and, for L2, a real Postgres.** The properties that regressed
are properties of the
*allocator's arithmetic and its evidence*, not of anything mockable: which index a seat is handed,
whether a released one comes back, and whether a seat still in use is protected. A fake would
re-implement exactly the logic under test. So each test drives ``scripts/redis-seat-registry.sh``
— the same entry point the justfile recipe calls — against a **throwaway** container this module
starts and removes itself. It has a random name, publishes **no port at all** (everything goes
through ``docker exec``), and is configured with a deliberately tiny 6-database space so
exhaustion is reachable in four allocations. It is never the shared ``phaze-test-valkey`` on 6380;
touching that is what this bead exists to make unnecessary. The L2 tests start a throwaway
**Postgres** under the same discipline, for the same reason: L2 is the guard that stands between a
sweep and a running suite, and demonstrating it needs a real backend on a real database — which is
the one thing that must not happen on the shared ``phaze-test-db``.

The liveness rules the sweep applies are documented in the script's header. Restated here because
these tests are the executable form of them: a seat is IN USE while a Redis client is connected to
its logical DB (L1), while a Postgres backend is on its database (L2 — pytest holds one for the
whole session), or while its lease is unexpired (L3). Two conditions override L3 but never L1/L2:
its origin worktree is gone (O1), or its index is past the cap so no client could be using it (O2).
An entry with no lease stamp predates this mechanism, has genuinely unknown age, and is left alone
unless ``--include-unstamped`` is passed — see
:func:`test_unstamped_legacy_entries_are_left_alone_by_default`.

L2 in particular has three states, not two, and collapsing them is phaze-gmkua: evidence
*obtained* (an answer, empty or not), evidence *unavailable* (a container was named and did not
answer — which says nothing about any seat), and evidence *waived* by ``--no-postgres-check``. Only
the first is a finding.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from tests._throwaway_docker import remove_container_with_volumes, volumes_still_present


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


# tests/shared/test_redis_seat_registry.py -> parents[2] == repo root.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "redis-seat-registry.sh"
_JUSTFILE = _REPO_ROOT / "justfile"

# 6 logical databases: DB 0 is the registry, so seats get 1..5 and the exhaustion path is four
# allocations away instead of sixty-three.
_CAPACITY = 6
_ALLOCATABLE = _CAPACITY - 1

_REGISTRY_KEY = "phaze:test:redis-db-index"
_SEEN_KEY = "phaze:test:redis-db-seen"
_ORIGIN_KEY = "phaze:test:redis-db-origin"
# The old monotonic counter's key, now the persisted all-time high-water mark (phaze-08sww).
_HIGHWATER_KEY = "phaze:test:redis-db-counter"

# A container name nothing will ever answer to, for the "L2 evidence was asked for and did not
# arrive" state. Distinct from passing no --pg-container at all, which is the operator declining to
# ask — telling those two apart is the whole of phaze-gmkua defect B.
_ABSENT_PG_CONTAINER = "phaze-seatreg-test-no-such-postgres"

# Matches docker-compose/CI, so the catalogue
# view these tests read is the one the script meets in production.
_PG_IMAGE = "postgres:19-alpine"


def _docker(*args: str) -> subprocess.CompletedProcess[str]:
    """Every docker invocation in this module, in one place.

    Single entry point so the `S603`/`S607` waiver is stated once rather than at seven call sites:
    the executable is a literal, the arguments are test literals and a container name this module
    generated, and nothing here is shell-interpolated.
    """
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False)  # noqa: S603, S607 - literal argv, test-generated container name


def _docker_usable() -> bool:
    return shutil.which("docker") is not None and _docker("info").returncode == 0


pytestmark = pytest.mark.skipif(not _docker_usable(), reason="needs a working docker daemon to start a throwaway Redis")


@pytest.fixture(scope="module")
def throwaway_redis() -> Iterator[str]:
    """A private Redis container for this module alone.

    Deliberately NOT the shared ``phaze-test-valkey``: a test that allocated, released and swept
    entries on the harness every other worktree depends on would be the very hazard this bead is
    about. No port is published, so it cannot collide with 6380 (or anything else) even if two
    worktrees run this module at the same time.
    """
    container = f"phaze-seatreg-test-{uuid4().hex[:10]}"
    started = _docker("run", "-d", "--name", container, "valkey/valkey:9-alpine", "redis-server", "--databases", str(_CAPACITY))
    if started.returncode != 0:
        pytest.skip(f"could not start a throwaway Redis: {started.stderr.strip()}")
    try:
        for _ in range(60):
            ping = _docker("exec", container, "redis-cli", "PING")
            if ping.returncode == 0 and "PONG" in ping.stdout:
                break
            time.sleep(0.25)
        else:
            pytest.skip("throwaway Redis never became ready")
        yield container
    finally:
        volumes = remove_container_with_volumes(container)
        assert not volumes_still_present(volumes), f"{container} left anonymous volumes behind: {volumes}"


def _postgres_ready(container: str) -> bool:
    """True once the FINAL server -- not the image's temporary init server -- is accepting connections.

    The image's entrypoint initialises a fresh data directory by starting a TEMPORARY
    server with ``listen_addresses=''`` (Unix socket only), running ``initdb``, then stopping it and
    starting the real server. A readiness probe over the socket (``docker exec ... psql -tAc 'select
    1'`` with no ``-h``) can observe that temporary server as ready, and the *next* probe then lands
    in the stop/restart gap -- exactly the ``psql: error: connection to server on socket ... No such
    file or directory`` failure this fixture used to produce intermittently (phaze-avcxd). The
    temporary server never listens on TCP, so probing over ``-h 127.0.0.1`` instead only ever
    observes the final server. Confirmed against a live container: the socket probe transitions
    fail -> succeed (temporary server) -> fail (restart gap) -> succeed (final server), while a
    TCP probe stays failed until the final server's own success.
    """
    return _docker("exec", container, "psql", "-h", "127.0.0.1", "-U", "phaze", "-d", "postgres", "-tAc", "select 1").returncode == 0


@pytest.fixture(scope="module")
def throwaway_postgres() -> Iterator[str]:
    """A private Postgres for the L2 tests, held to the same discipline as the Redis one.

    L2 is the STRONGEST liveness signal the registry has and the only one that protects a running
    pytest: a suite holds a session-level advisory-lock connection for its whole run and frequently
    holds no Redis connection at all, so L1 and L3 can both look idle while a suite is mid-test.
    Exercising it needs a real backend on a real database — but never on the shared
    ``phaze-test-db``, where attaching sleeping backends and dropping ``phaze%`` databases is the
    2026-07-29 incident in miniature.
    """
    container = f"phaze-seatreg-pg-{uuid4().hex[:10]}"
    started = _docker(
        "run", "-d", "--name", container, "-e", "POSTGRES_USER=phaze", "-e", "POSTGRES_PASSWORD=phaze", "-e", "POSTGRES_DB=postgres", _PG_IMAGE
    )
    if started.returncode != 0:
        pytest.skip(f"could not start a throwaway Postgres: {started.stderr.strip()}")
    try:
        for _ in range(160):
            if _postgres_ready(container):
                break
            time.sleep(0.25)
        else:
            pytest.skip("throwaway Postgres never became ready")
        yield container
    finally:
        volumes = remove_container_with_volumes(container)
        assert not volumes_still_present(volumes), f"{container} left anonymous volumes behind: {volumes}"


# Both catalogue queries below are scoped with ``current_database()`` and run while connected to the
# database they are asking about, rather than sweeping `datname LIKE 'phaze%'` from the `postgres`
# database. `pg_stat_activity` is CLUSTER-wide, and `tests/shared/test_cluster_wide_catalog_scoping`
# fails the build on an unscoped `FROM` for exactly that reason (phaze-ieqg).
#
# Being honest about the risk here: these run against a THROWAWAY container this module started, so
# no other worktree's backends can appear in them and the cross-seat bug the guard exists to catch
# is structurally impossible. The guard is a blunt source scan and does not know that. Scoping is
# still the right answer -- an exemption would blunt a build-failing check for every other module to
# excuse two queries that lose nothing by being precise, and "it is fine because of where it runs"
# is exactly the reasoning that stops being true when someone later points a helper at the shared
# harness.
_BACKENDS_ON_THIS_DATABASE = (
    "select count(*) from pg_stat_activity where backend_type = 'client backend' and datname = current_database() and pid <> pg_backend_pid()"
)


@pytest.fixture
def postgres(throwaway_postgres: str) -> Iterator[str]:
    """Hand each test an empty Postgres: no ``phaze%`` databases and no backends left attached."""
    yield throwaway_postgres
    _reset_postgres(throwaway_postgres)


_POSTGRES_RESET = """
for database in $(psql -U phaze -d postgres -tAc "select datname from pg_database where datname like 'phaze%'"); do
  psql -U phaze -d "$database" -tAc \
    "select pg_terminate_backend(pid) from pg_stat_activity where datname = current_database() and pid <> pg_backend_pid()" >/dev/null
  dropdb -U phaze --if-exists "$database"
done
"""


def _reset_postgres(container: str) -> None:
    """Clear test databases through one Docker boundary and real per-database psql processes."""
    result = _docker("exec", container, "sh", "-ceu", _POSTGRES_RESET)
    assert result.returncode == 0, result.stderr


def _psql(container: str, sql: str, *, database: str = "postgres") -> str:
    result = _docker("exec", container, "psql", "-U", "phaze", "-d", database, "-tAc", sql)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _seat_database(container: str, database: str) -> None:
    _psql(container, f'create database "{database}"')


def _attach_backend(container: str, database: str) -> None:
    """Hold a client backend open on ``database`` — the L2 signal, as a real connection.

    ``pg_sleep`` stands in for what pytest actually does: hold one connection open, doing nothing
    visible, for the whole session. That is the case no connection-to-Redis check can see.
    """
    attached = _docker("exec", "-d", container, "psql", "-U", "phaze", "-d", database, "-c", "select pg_sleep(600)")
    assert attached.returncode == 0, attached.stderr
    # Counted from INSIDE `database`, so the predicate is `current_database()` rather than an
    # interpolated name -- which also retires the S608 waiver this line used to carry. Excluding our
    # own pid is what keeps the count meaningful: the counting psql is itself a client backend on
    # this database, so without it the loop would succeed on the first pass whether or not the
    # sleeper ever attached, and every L2 test would be asserting against its own connection.
    for _ in range(80):
        if int(_psql(container, _BACKENDS_ON_THIS_DATABASE, database=database)) >= 1:
            return
        time.sleep(0.25)
    pytest.skip(f"could not attach a Postgres backend to {database}")


@pytest.fixture(scope="module")
def prepared_registry(throwaway_redis: str) -> Iterator[tuple[str, dict[str, bool]]]:
    """Establish the first clean state; per-test teardown maintains it thereafter."""
    _reset(throwaway_redis)
    yield throwaway_redis, {"clean": True}


@pytest.fixture
def registry(prepared_registry: tuple[str, dict[str, bool]]) -> Iterator[str]:
    """Hand each test an empty registry AND no parked clients; the container is reused for speed.

    Disconnecting matters as much as flushing: the L1 liveness signal is a connected client, so a
    ``BLPOP`` left parked by an earlier test would keep a later test's seat looking live and the
    sweep would correctly refuse to touch it — a false red that says nothing about the code.
    """
    container, state = prepared_registry
    assert state["clean"], "the previous registry cleanup failed; refusing to share dirty state"
    state["clean"] = False
    try:
        yield container
    finally:
        _reset(container)
        state["clean"] = True


_REDIS_RESET = """
redis-cli CLIENT KILL TYPE normal >/dev/null
attempt=0
while redis-cli CLIENT LIST | grep -q 'cmd=blpop'; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 40 ]; then
    echo 'parked Redis client did not disconnect' >&2
    exit 1
  fi
  sleep 0.1
done
redis-cli FLUSHALL >/dev/null
"""


def _reset(container: str) -> None:
    """Disconnect clients and flush Redis through one fail-closed Docker boundary."""
    result = _docker("exec", container, "sh", "-ceu", _REDIS_RESET)
    assert result.returncode == 0, result.stderr


def _redis(container: str, *args: str) -> str:
    result = _docker("exec", container, "redis-cli", *args)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _registry_cli(container: str, *args: str) -> str:
    return _redis(container, "-n", "0", *args)


def _run(container: str, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Drive the real script, with the same arguments the justfile recipe passes it."""
    assert _SCRIPT.is_file(), f"seat registry script missing: {_SCRIPT}"
    return subprocess.run(  # noqa: S603 - fixed, in-repo executable; every argument is a test literal
        [str(_SCRIPT), args[0], "--redis-container", container, *args[1:]],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **(env or {})},
    )


def _interleave_at_docker_call(
    tmp_path: Path, match: str, action: str, *, occurrence: int = 1, shim_name: str = "shim-bin", counter_name: str = "calls"
) -> tuple[dict[str, str], Path]:
    """Env that makes the script run ``action`` just before its ``occurrence``-th call matching ``match``.

    Generalizes the ``docker`` PATH-shim trick both interleaving families in this module rely on: a
    real timing window in the script's own sequence of ``docker exec`` calls, forced open
    deterministically instead of raced with sleeps — see ``_interleave_at_client_list`` (the
    phaze-r311e precedent, keyed on ``CLIENT LIST``) for the full rationale. ``match`` is a
    ``case``-pattern fragment tested against `` $* `` (space-padded, so ``"-n 3 FLUSHDB"`` matches
    only that literal call, not a substring of some other argument).

    Returns the env AND the counter file path, so a caller can assert how many times ``match`` was
    actually seen — including zero, which is itself the interesting outcome when a fix removes a
    round trip a test used to be able to interleave into.
    """
    real_docker = shutil.which("docker")
    assert real_docker is not None, "the module-level skip should have caught this"

    action_script = tmp_path / f"interleaved-{shim_name}-action.sh"
    action_script.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\nexport PATH={shlex.quote(os.environ['PATH'])}\n{action}\n", encoding="utf-8")
    action_script.chmod(0o755)

    counter = tmp_path / counter_name
    bin_dir = tmp_path / shim_name
    bin_dir.mkdir()
    shim = bin_dir / "docker"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        'case " $* " in\n'
        f'  *"{match}"*)\n'
        f"    seen=$(( $(cat {shlex.quote(str(counter))} 2>/dev/null || echo 0) + 1 ))\n"
        f'    printf %s "$seen" >{shlex.quote(str(counter))}\n'
        f'    if [ "$seen" = "{occurrence}" ]; then {shlex.quote(str(action_script))} >&2; fi\n'
        "    ;;\n"
        "esac\n"
        f'exec {shlex.quote(real_docker)} "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}, counter


def _interleave_at_client_list(tmp_path: Path, action: str, *, occurrence: int = 2) -> dict[str, str]:
    """Env that makes the script run ``action`` just before its ``occurrence``-th ``CLIENT LIST``.

    The window phaze-r311e lives in is *inside* one ``reclaim --apply`` run: between the single
    classification pass and the destruction that acts on its snapshot. Nothing in the script's
    interface exposes that moment, and a sleep-and-hope test would prove nothing about it. So this
    borrows the one thing the script demonstrably does at exactly that boundary — it reaches Redis
    through ``docker`` — and puts a shim on ``PATH`` that forwards every call to the real binary
    but fires ``action`` first on the Nth match.

    ``CLIENT LIST`` call 1 is classification's L1 read; call 2 is the re-verification the apply
    loop performs immediately before destroying a seat. Firing between them lands the interference
    precisely in the gap, deterministically, with no timing at all — and against the real script
    rather than a re-implementation of it. ``action`` runs with the ORIGINAL ``PATH``, so its own
    ``docker`` calls reach the real binary and cannot re-enter the shim.
    """
    env, _counter = _interleave_at_docker_call(tmp_path, "CLIENT LIST", action, occurrence=occurrence)
    return env


def _allocate(container: str, seat: str, *, origin: str | None = None, capacity: int = _CAPACITY) -> subprocess.CompletedProcess[str]:
    extra = ["--origin", origin] if origin is not None else []
    return _run(container, "allocate", "--seat", seat, "--capacity", str(capacity), *extra)


def _index_of(result: subprocess.CompletedProcess[str]) -> int:
    """The allocator prints the index on stdout and nothing else; humans get stderr."""
    assert result.returncode == 0, result.stderr
    return int(result.stdout.strip())


def _allocated_seats(container: str) -> dict[str, str]:
    flat = _registry_cli(container, "HGETALL", _REGISTRY_KEY).splitlines()
    return dict(zip(flat[::2], flat[1::2], strict=True))


def _blocking_client(container: str, index: int) -> None:
    """Park a client on logical DB ``index`` — the L1 liveness signal, as a real connection."""
    parked = _docker("exec", "-d", container, "sh", "-c", f"redis-cli -n {index} BLPOP phaze-seatreg-test-idle 0")
    assert parked.returncode == 0, parked.stderr
    for _ in range(40):
        if f"db={index}" in _redis(container, "CLIENT", "LIST"):
            return
        time.sleep(0.1)
    pytest.skip("could not park a client on the throwaway Redis")


# Reachability probe (phaze-yq7jk) — phaze-nu09o
#
# The top-level `docker exec "$redis_container" redis-cli PING` probe retries up to three times,
# 0.3s apart, before declaring Redis unreachable. It exists because a single `docker exec` can fail
# against a container that is up and answering — observed with four suites in flight, where it
# turned an `allocate` that should have refused with the exhaustion message into the false
# diagnosis "not reachable, start the harness with `just up-test-db`" about a harness already running.
# `_fail_first_ping_then_succeed` forces that exact window deterministically: a PATH shim answers
# the probe's own first `docker exec ... redis-cli PING` itself (no output, exit 1) and forwards
# every later one — matched, not counted, so the loop's OWN retries are what recovers — to the real
# `docker` binary.


def _fail_first_ping_then_succeed(tmp_path: Path) -> dict[str, str]:
    """Env that fails the reachability probe's first `redis-cli PING` and lets later ones through.

    Matches on the literal ``"redis-cli PING"`` — the probe's exact call, with no ``-n`` flag and no
    other arguments. Nothing else in the script produces that substring: `registry_cli` always
    passes ``-n 0`` first, and the other bare `redis-cli` calls (`TIME`, `CONFIG GET databases`)
    have their own distinct trailing tokens. So this shim cannot fire on any call except the probe.
    """
    real_docker = shutil.which("docker")
    assert real_docker is not None, "the module-level skip should have caught this"

    bin_dir = tmp_path / "ping-fail-shim"
    bin_dir.mkdir()
    counter = tmp_path / "ping_calls"
    shim = bin_dir / "docker"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"counter={shlex.quote(str(counter))}\n"
        'case " $* " in\n'
        '  *"redis-cli PING"*)\n'
        '    seen=$(( $(cat "$counter" 2>/dev/null || echo 0) + 1 ))\n'
        '    printf %s "$seen" >"$counter"\n'
        '    if [ "$seen" -eq 1 ]; then exit 1; fi\n'
        "    ;;\n"
        "esac\n"
        f'exec {shlex.quote(real_docker)} "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}


def test_a_transient_first_ping_failure_is_retried_and_not_reported_as_unreachable(registry: str, tmp_path: Path) -> None:
    """phaze-yq7jk: one failed `docker exec ... PING` against a live Redis must not become
    "not reachable, start the harness with `just up-test-db`" about a harness that is already running.

    Deterministic reproduction of the phaze-b2qs9 contention, not a sleep racing a real concurrent
    `docker exec`: the shim fails the probe's first attempt itself and forwards the second to the
    real, live `throwaway_redis`, so the retry loop's own second iteration is what has to recover —
    exactly the window the fix added. Proven to fail against the pre-fix script: checked out at
    ``cac798b2^`` (the single, un-retried `docker exec ... redis-cli PING`), the identical shim and
    command exit 1 with the "not reachable" message this test asserts is absent — see the bead
    report for the manual run, since that revision is not what this suite exercises.
    """
    env = _fail_first_ping_then_succeed(tmp_path)

    result = _run(registry, "list", "--capacity", str(_CAPACITY), env=env)

    assert result.returncode == 0, result.stderr
    assert "not reachable" not in result.stderr
    seen = int((tmp_path / "ping_calls").read_text())
    assert seen >= 2, "the fix's own retry loop must have made a second PING attempt to recover"


def test_a_genuinely_absent_redis_container_still_fails_fast_with_the_unreachable_message(tmp_path: Path) -> None:
    """The other direction the same acceptance criteria asks for, pinned next to the retry above.

    No `throwaway_redis` fixture: the container name is one nothing will ever answer to, so this is
    the genuinely-absent path at real `docker` speed, with no shim of any kind — the probe's own
    three attempts, ~0.3s apart, all fail against a container Docker has never heard of, and the
    script still exits with the same operator-facing diagnosis the retry loop exists to reserve for
    this case alone.
    """
    result = _run("phaze-seatreg-test-container-does-not-exist", "list", "--capacity", str(_CAPACITY))

    assert result.returncode == 1
    assert "not reachable" in result.stderr
    assert "just up-test-db" in result.stderr


# Allocation


def test_allocation_is_idempotent_for_one_seat(registry: str, tmp_path: Path) -> None:
    """Re-running for the same seat returns the SAME index and burns no new one.

    CLAUDE.md states this outright and every agent recipe relies on it — re-running ``test-db-for``
    to recover the exports for an existing worktree must not mint a second seat, which would strand
    the first index and orphan its keys. Under the old monotonic counter the ``HGET`` short-circuit
    provided this; the replacement has to provide it too, and from the same registry key.
    """
    first = _index_of(_allocate(registry, "seat_alpha", origin=str(tmp_path)))
    second = _index_of(_allocate(registry, "seat_alpha", origin=str(tmp_path)))
    third = _index_of(_allocate(registry, "seat_alpha", origin=str(tmp_path)))

    assert first == second == third
    assert 1 <= first < _CAPACITY, "DB 0 holds the registry and must never be handed to a seat"
    assert _allocated_seats(registry) == {"seat_alpha": str(first)}


def test_distinct_seats_never_share_an_index(registry: str, tmp_path: Path) -> None:
    """Two seats sharing one logical DB IS phaze-fwo7. Fill the space and check for duplicates."""
    indices = [_index_of(_allocate(registry, f"seat_{n}", origin=str(tmp_path))) for n in range(_ALLOCATABLE)]

    assert sorted(indices) == list(range(1, _CAPACITY)), "the allocatable space is 1..capacity-1, each handed out once"
    assert len(set(indices)) == len(indices)


def test_exhaustion_fails_loudly_and_never_wraps(registry: str, tmp_path: Path) -> None:
    """Past capacity the allocator refuses. A wrap would silently restore cross-seat interference.

    This is the one behaviour of the original design that was RIGHT, and the reclaim work must not
    trade it away: the fix for a full registry is to free a seat, never to double one up.
    """
    for n in range(_ALLOCATABLE):
        _index_of(_allocate(registry, f"seat_{n}", origin=str(tmp_path)))
    before = _allocated_seats(registry)

    overflow = _allocate(registry, "seat_overflow", origin=str(tmp_path))

    assert overflow.returncode == 3
    assert _allocated_seats(registry) == before, "a refused allocation must not touch the registry"


def test_exhaustion_names_the_non_destructive_remedy_first(registry: str, tmp_path: Path) -> None:
    """The error must lead with reclaim, and must not offer ``test-db-down`` as the fix.

    This is the whole reported defect, not a cosmetic point about wording. Five agents read this
    message, found only ``just down-test-db`` on offer, and went around it — one of them by
    dropping Redis isolation entirely. A remedy an operator must not run is not a remedy.
    """
    for n in range(_ALLOCATABLE):
        _allocate(registry, f"seat_{n}", origin=str(tmp_path))
    message = _allocate(registry, "seat_overflow", origin=str(tmp_path)).stderr

    assert "just reclaim-test-db-seats" in message
    assert "just release-test-db-seat" in message

    reclaim_at = message.index("just reclaim-test-db-seats")
    resize_at = message.index("PHAZE_TEST_VALKEY_DATABASES")
    assert reclaim_at < resize_at, "reclaiming must be offered before the remedy that recreates the container"

    teardown_lines = [line for line in message.splitlines() if "down-test-db" in line]
    assert teardown_lines, "the message should still name test-db-down — to warn AGAINST it"
    assert all("do NOT" in line or "phaze-ieqg" in line for line in teardown_lines), f"down-test-db must not be offered as a remedy: {teardown_lines}"


def test_a_freed_index_is_handed_out_again(registry: str, tmp_path: Path) -> None:
    """The reclaim property itself: once every index is held, releasing one unblocks a new seat.

    Under the monotonic counter this was impossible — the counter never looked at what was free,
    only at what it had already issued.
    """
    held = {seat: _index_of(_allocate(registry, seat, origin=str(tmp_path))) for seat in (f"seat_{n}" for n in range(_ALLOCATABLE))}
    assert _allocate(registry, "seat_new", origin=str(tmp_path)).returncode == 3

    released = _run(registry, "release", "--seat", "seat_2", "--capacity", str(_CAPACITY))
    assert released.returncode == 0, released.stderr

    assert _index_of(_allocate(registry, "seat_new", origin=str(tmp_path))) == held["seat_2"]


def test_a_never_used_index_is_preferred_over_a_recycled_one(registry: str, tmp_path: Path) -> None:
    """Recycling is the last resort, not the first — and releasing the TOP seat must not change that.

    Reclaim can only be as good as its evidence, and one hazard survives every check: a shell that
    still has a stale ``PHAZE_REDIS_URL`` exported keeps writing to its old index after the
    registry hands it back. Handing out untouched indices first means that hazard is only taken
    when the space genuinely demands it.

    This test used to release index 1, comfortably BELOW the high-water mark, and so passed against
    an allocator that derived the mark from the currently registered entries — where freeing the
    top seat collapses it and the very next allocation recycles an index that was in use seconds
    ago (phaze-08sww). Releasing the top index is the case that tells the two apart, and it is also
    the realistic one: a sweep frees the seats that are done, and the newest seats are the ones a
    stale export is most likely to still name.
    """
    for n in range(3):
        _allocate(registry, f"seat_{n}", origin=str(tmp_path))
    _run(registry, "release", "--seat", "seat_2", "--capacity", str(_CAPACITY))

    assert _index_of(_allocate(registry, "seat_fresh", origin=str(tmp_path))) == 4, "freeing the TOP index must not collapse the high-water mark"

    assert _index_of(_allocate(registry, "seat_filler", origin=str(tmp_path))) == 5
    assert _index_of(_allocate(registry, "seat_recycler", origin=str(tmp_path))) == 3, "with nothing untouched left, the freed index is reused"


def test_releasing_the_top_seat_of_a_pre_existing_registry_still_raises_the_mark(registry: str, tmp_path: Path) -> None:
    """The mark has to be raised BEFORE the entry is freed, because freeing erases the evidence.

    A registry written before this key existed carries no mark at all, and the entries themselves
    are the only record of what has been handed out. Reading them at allocation time is not enough:
    by then ``release`` has already deleted the one that mattered, and the allocator sees a mark of
    2 where the truth is 3. So both freeing paths raise the mark first (phaze-08sww).
    """
    for seat, index in (("seat_legacy_a", "1"), ("seat_legacy_b", "2"), ("seat_legacy_c", "3")):
        _registry_cli(registry, "HSET", _REGISTRY_KEY, seat, index)
    assert _registry_cli(registry, "GET", _HIGHWATER_KEY) == "", "the fixture starts with no mark, as a pre-existing container would"

    released = _run(registry, "release", "--seat", "seat_legacy_c", "--capacity", str(_CAPACITY))
    assert released.returncode == 0, released.stderr

    assert _index_of(_allocate(registry, "seat_next", origin=str(tmp_path))) == 4, "index 3 was handed out; the next seat must not be handed it back"


def test_an_out_of_range_allocation_is_repaired_in_place(registry: str, tmp_path: Path) -> None:
    """The 68/73/74/80 allocations the old counter minted are moved back into range.

    Redis refuses ``SELECT`` past its database count, so such a seat is already broken rather than
    live — repointing it cannot disturb anything, and leaving it alone would keep the worktree that
    owns it permanently unable to run the suite.
    """
    _registry_cli(registry, "HSET", _REGISTRY_KEY, "seat_wild", "68")

    repaired = _allocate(registry, "seat_wild", origin=str(tmp_path))

    assert _index_of(repaired) < _CAPACITY
    assert "out-of-range" in repaired.stderr


def test_a_recycled_index_is_cleared_before_handover(registry: str, tmp_path: Path) -> None:
    """A new seat must never inherit the previous holder's keys.

    Foreign keys inside a supposedly private database is phaze-fwo7 seen from the other side: the
    sweeps and keyspace-counting assertions in the redis-backed modules cannot tell them from
    their own.

    The space is filled first so that recycling is genuinely forced. This test used to allocate one
    seat, drop it, and allocate again — which only recycled because the high-water mark collapsed
    with the entry, i.e. because of the phaze-08sww defect. With the mark persisted, an untouched
    index is preferred and the handover under test never happened.
    """
    held = {seat: _index_of(_allocate(registry, seat, origin=str(tmp_path))) for seat in (f"seat_{n}" for n in range(_ALLOCATABLE))}
    index = held["seat_2"]
    _redis(registry, "-n", str(index), "SET", "exec:leftover", "stale-value")
    _registry_cli(registry, "HDEL", _REGISTRY_KEY, "seat_2")

    reused = _index_of(_allocate(registry, "seat_second", origin=str(tmp_path)))

    assert reused == index, "with nothing untouched left, the freed index is the one handed over"
    assert _redis(registry, "-n", str(index), "DBSIZE") == "0"


# Release — the non-destructive path that did not exist


def test_release_frees_the_index_and_clears_only_that_seats_keys(registry: str, tmp_path: Path) -> None:
    """Release touches one logical DB and the registry fields. Nothing else, and no container."""
    mine = _index_of(_allocate(registry, "seat_mine", origin=str(tmp_path)))
    theirs = _index_of(_allocate(registry, "seat_theirs", origin=str(tmp_path)))
    _redis(registry, "-n", str(mine), "SET", "exec:mine", "x")
    _redis(registry, "-n", str(theirs), "SET", "exec:theirs", "x")

    released = _run(registry, "release", "--seat", "seat_mine", "--capacity", str(_CAPACITY))

    assert released.returncode == 0, released.stderr
    assert _allocated_seats(registry) == {"seat_theirs": str(theirs)}
    assert _redis(registry, "-n", str(mine), "DBSIZE") == "0"
    assert _redis(registry, "-n", str(theirs), "DBSIZE") == "1", "another seat's keys are none of release's business"
    assert _registry_cli(registry, "HGET", _SEEN_KEY, "seat_mine") == ""
    assert _registry_cli(registry, "HGET", _ORIGIN_KEY, "seat_mine") == ""


def test_free_seat_folds_the_registry_delete_and_the_flush_into_one_atomic_script(registry: str, tmp_path: Path) -> None:
    """phaze-atu2e: ``free_seat``'s registry delete and its ``FLUSHDB`` used to be two round trips.

    Before this fix, ``free_seat`` CAS-deleted the registry entry inside one ``EVAL``, then issued
    ``FLUSHDB`` on the freed index as a SEPARATE ``docker exec``. Between those two calls the index
    was registry-free — and worst exactly when the registry is FULL, which is exactly when an
    operator runs ``reclaim --apply`` (the bead's own point): a concurrent ``allocate`` has nowhere
    else to go but the just-freed index, so it legitimately claims it, clears what it sees as
    leftover data from the old seat, and starts writing. The still-pending, now-stale ``FLUSHDB``
    then wipes the new holder's live keys.

    So this fills every allocatable index first, forcing recycling to be the ONLY option, then
    interleaves a racing ``allocate`` + write at exactly the old two-round-trip boundary — the same
    PATH-shim technique ``_interleave_at_client_list`` uses for phaze-r311e: intercept the specific
    ``-n <index> FLUSHDB`` call ``free_seat`` used to issue as its second round trip, and fire the
    racer immediately before forwarding that call to the real Redis. Against the fix, no such call
    exists on this path any more — folded into the same ``EVAL`` as the delete — so the shim's
    target is never matched at all (asserted below via the zero-occurrence counter file), and the
    same race, driven sequentially instead, shows the freed index comes back clean and stays that
    way.
    """
    seats = {seat: _index_of(_allocate(registry, seat, origin=str(tmp_path))) for seat in (f"seat_{n}" for n in range(_ALLOCATABLE))}
    old = seats["seat_2"]
    _redis(registry, "-n", str(old), "SET", "old-marker", "x")

    racer_env, occurrences = _interleave_at_docker_call(
        tmp_path,
        f"-n {old} FLUSHDB",
        action=(
            f"{shlex.quote(str(_SCRIPT))} allocate --redis-container {shlex.quote(registry)} "
            f"--seat seat_racer --capacity {_CAPACITY} --origin {shlex.quote(str(tmp_path))} >/dev/null\n"
            f"docker exec {shlex.quote(registry)} redis-cli -n {old} SET racer-canary 1 >/dev/null\n"
        ),
        shim_name="shim-bin-flushdb",
        counter_name="flushdb-calls",
    )

    released = _run(registry, "release", "--seat", "seat_2", "--capacity", str(_CAPACITY), env=racer_env)

    assert released.returncode == 0, released.stderr
    assert not occurrences.exists(), (
        "free_seat must no longer issue a separate `-n <index> FLUSHDB` round trip after its registry "
        "delete -- that second round trip is the phaze-atu2e window this test guards against"
    )

    # The interception above never fired -- there is no separate FLUSHDB left to intercept -- so drive
    # the identical race sequentially instead: whoever claims the freed index next must get it clean,
    # and nothing left running from the already-finished `release` call may still act on it afterward.
    reused = _index_of(_allocate(registry, "seat_racer", origin=str(tmp_path)))
    assert reused == old, "with the registry full, the freed index is the only one left to hand over"
    _redis(registry, "-n", str(reused), "SET", "racer-canary", "1")

    assert _redis(registry, "-n", str(reused), "GET", "racer-canary") == "1", "the new holder's key must survive release"
    assert _redis(registry, "-n", str(reused), "DBSIZE") == "1", "nothing from the finished `release` call may still act on this index"


def test_release_of_an_unknown_seat_is_distinguishable_from_a_real_release(registry: str) -> None:
    """A no-op release is scriptable by exit code, not only by parsing prose (phaze-robzi.5).

    Before this fix, releasing a name that resolved to no allocated seat returned 0 and printed
    reassuring-looking prose — indistinguishable from a real release to any caller checking only
    the exit code. The observed incident (epic phaze-o8sie) was exactly a wrong-guessed name
    (hyphen vs. underscore derive to different identifiers by design): the command exited 0, the
    dispatcher recorded the seat as released, and the real seat stayed allocated. A no-op must also
    say what to do next, since the failure mode IS a wrong guess at the name.
    """
    result = _run(registry, "release", "--seat", "seat_absent", "--capacity", str(_CAPACITY))

    assert result.returncode == 5, result.stderr
    assert result.returncode != 0
    assert "nothing was released" in result.stderr
    assert "just list-test-db-seats" in result.stderr, "point at the command that lists real identifiers"
    assert "just reclaim-test-db-seats" in result.stderr, "point at the command that reads liveness instead of a guessed name"


def test_release_of_a_corrupt_registry_value_does_not_read_it_as_a_regex(registry: str, tmp_path: Path) -> None:
    """A registry VALUE is data, and ``release`` used to hand it straight to a ``grep`` (phaze-nbfuc).

    ``classify_seats`` has always validated the value with ``^[0-9]+$`` before using it as an index;
    ``cmd_release`` did not. So a value of ``.*`` reached ``seat_is_redis_live``'s ``grep -qx`` as a
    REGEX, matched every ``CLIENT LIST`` line — including the registry's own connection, which is
    always there — and the seat reported permanently in use. It could not be released without
    ``--force``, which is a state no operator would diagnose from the message they got.

    It fails safe, so this is P3 rather than a data-loss bug: it refuses to free rather than freeing
    something live. But an unreleasable seat is exactly the exhaustion this whole registry exists to
    make recoverable.

    ``seat_bystander`` holds a real index with a real connection: the corrupt entry must not become
    a blanket refusal in the other direction either, and releasing it must not disturb the seat that
    the runaway regex used to match.
    """
    bystander = _index_of(_allocate(registry, "seat_bystander", origin=str(tmp_path)))
    _blocking_client(registry, bystander)
    _registry_cli(registry, "HSET", _REGISTRY_KEY, "seat_corrupt", ".*")

    released = _run(registry, "release", "--seat", "seat_corrupt", "--capacity", str(_CAPACITY))

    assert released.returncode == 0, released.stderr
    assert "corrupt registry value" in released.stderr, f"the operator has to be told what was wrong: {released.stderr}"
    assert ".*" in released.stderr
    assert _allocated_seats(registry) == {"seat_bystander": str(bystander)}, "the corrupt entry goes, the live seat stays"


def test_release_of_a_corrupt_registry_value_never_touches_logical_db_zero(registry: str, tmp_path: Path) -> None:
    """The sanitized index is 0, and 0 is the registry's own database — it must not be flushed.

    ``free_seat`` has always guarded its L1 check with ``-ge 1`` for this reason; the release path
    now sanitizes the same way, so the guard has to be there too. Flushing DB 0 would delete the
    entire registry, which is a far worse outcome than the unreleasable seat this fixes.
    """
    _allocate(registry, "seat_other", origin=str(tmp_path))
    _registry_cli(registry, "HSET", _REGISTRY_KEY, "seat_corrupt", "not-an-index")

    released = _run(registry, "release", "--seat", "seat_corrupt", "--capacity", str(_CAPACITY))

    assert released.returncode == 0, released.stderr
    assert "seat_other" in _allocated_seats(registry), "the registry itself must survive; DB 0 is where it lives"
    assert _registry_cli(registry, "HGET", _REGISTRY_KEY, "seat_corrupt") == ""
    assert "logical DB 0" not in released.stdout, f"nothing was freed from DB 0, so nothing should say so: {released.stdout}"


def test_release_refuses_while_a_client_is_connected(registry: str, tmp_path: Path) -> None:
    """L1: a connected client means a suite is live in that seat. Refuse, and say why."""
    index = _index_of(_allocate(registry, "seat_busy", origin=str(tmp_path)))
    _blocking_client(registry, index)

    refused = _run(registry, "release", "--seat", "seat_busy", "--capacity", str(_CAPACITY))

    assert refused.returncode == 4
    assert "connected" in refused.stderr
    assert _allocated_seats(registry) == {"seat_busy": str(index)}

    forced = _run(registry, "release", "--seat", "seat_busy", "--capacity", str(_CAPACITY), "--force")
    assert forced.returncode == 0, forced.stderr
    assert _allocated_seats(registry) == {}


def test_release_refused_by_a_connected_client_leaves_the_highwater_mark_untouched(registry: str, tmp_path: Path) -> None:
    """A REFUSED release must not mutate anything -- not even a key its own output never mentions.

    ``cmd_release`` used to call ``raise_highwater`` unconditionally, before ANY of its refusal
    checks (L1 here, L2 further down). So a release that declined to free anything -- and said so,
    with "nothing was cleared" on stderr -- had nonetheless written to
    ``phaze:test:redis-db-counter`` in DB 0. The effect was always benign (the mark only ever
    rises, and only to values genuinely present in the registry, so it could never cause a wrong
    allocation), but a command that reports no action while having mutated the registry is a
    surprise worth removing (phaze-4xsbe).

    Fails against the pre-fix revision (7716938e, where ``raise_highwater`` ran at the top of
    ``cmd_release`` before the L1 check below): naively releasing an ``allocate``d seat does NOT
    reproduce the defect, because ``allocate`` already raises the mark to cover the index it just
    handed out, so a pre-fix release's redundant raise is a no-op and the bug is invisible. The
    entry here bypasses ``allocate`` entirely (``HSET`` straight into the registry, the same
    "legacy" shape ``test_releasing_the_top_seat_of_a_pre_existing_registry_still_raises_the_mark``
    uses), so nothing has raised the mark for it yet and a pre-fix run's unconditional raise moves
    it from unset straight to this entry's index -- on a call that refuses and clears nothing.
    After the fix the raise lives inside ``free_seat``'s own atomic script (see
    ``FREE_SEAT_LUA``'s comment) and is reached only on an actual free, so a refusal -- from L1
    here, from L2, or from ``free_seat``'s own compare-and-delete losing a race -- leaves this key
    exactly as it found it, the same way ``reclaim``'s dry run does (see
    ``test_reclaim_is_a_dry_run_until_apply``).
    """
    index = 2
    _registry_cli(registry, "HSET", _REGISTRY_KEY, "seat_legacy_busy", str(index))
    _blocking_client(registry, index)
    assert _registry_cli(registry, "GET", _HIGHWATER_KEY) == "", (
        "the fixture starts with no mark, and this entry bypassed `allocate` so nothing has raised it yet"
    )

    refused = _run(registry, "release", "--seat", "seat_legacy_busy", "--capacity", str(_CAPACITY))

    assert refused.returncode == 4, refused.stderr
    assert _registry_cli(registry, "GET", _HIGHWATER_KEY) == "", (
        "a refused release must leave the high-water mark exactly as it found it, the same as a refused reclaim does"
    )


# Reclaim — the sweep, and what it refuses to do


def _reclaim(container: str, *extra: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return _run(container, "reclaim", "--capacity", str(_CAPACITY), "--no-postgres-check", *extra, env=env)


def _expire_lease(container: str, seat: str) -> None:
    """Backdate a seat's lease stamp well past the default 72h window."""
    _registry_cli(container, "HSET", _SEEN_KEY, seat, "100")


def test_reclaim_is_a_dry_run_until_apply(registry: str, tmp_path: Path) -> None:
    """The sweep reports before it acts. A destructive default is how phaze-ieqg happened."""
    index = _index_of(_allocate(registry, "seat_old", origin=str(tmp_path)))
    _expire_lease(registry, "seat_old")

    mark_before = _registry_cli(registry, "GET", _HIGHWATER_KEY)

    preview = _reclaim(registry)

    assert preview.returncode == 0, preview.stderr
    assert "would reclaim" in preview.stdout
    assert _allocated_seats(registry) == {"seat_old": str(index)}, "a dry run must change nothing"
    assert _registry_cli(registry, "GET", _HIGHWATER_KEY) == mark_before, "not even the high-water mark — a dry run means a dry run"

    applied = _reclaim(registry, "--apply")
    assert applied.returncode == 0, applied.stderr
    assert _allocated_seats(registry) == {}


def test_reclaim_frees_a_seat_whose_worktree_is_gone(registry: str, tmp_path: Path) -> None:
    """O1: the recorded origin directory no longer exists, so the seat cannot come back.

    This is the common case behind the wild indices — worktrees are removed when a bead lands, and
    nothing ever told the registry.
    """
    gone = tmp_path / "removed-worktree"
    gone.mkdir()
    _allocate(registry, "seat_gone", origin=str(gone))
    _allocate(registry, "seat_here", origin=str(tmp_path))
    gone.rmdir()

    applied = _reclaim(registry, "--apply")

    assert list(_allocated_seats(registry)) == ["seat_here"]
    assert "no longer exists" in applied.stdout


def test_reclaim_leaves_a_seat_with_a_live_lease_alone(registry: str, tmp_path: Path) -> None:
    """L3: a seat claimed recently is left alone even though nothing is connected to it.

    This is the case no connection-based check can see, and getting it wrong would be worse than
    the exhaustion it fixes: a developer between runs would have their index handed to someone else
    while their shell still exports it.
    """
    index = _index_of(_allocate(registry, "seat_idle", origin=str(tmp_path)))

    applied = _reclaim(registry, "--apply")

    assert _allocated_seats(registry) == {"seat_idle": str(index)}
    assert "left 1 in-use seat(s) alone" in applied.stdout


def test_reclaim_leaves_a_seat_with_a_connected_client_alone(registry: str, tmp_path: Path) -> None:
    """L1 beats an expired lease: evidence of use always outranks evidence of age."""
    index = _index_of(_allocate(registry, "seat_running", origin=str(tmp_path)))
    _expire_lease(registry, "seat_running")
    _blocking_client(registry, index)

    applied = _reclaim(registry, "--apply")

    assert _allocated_seats(registry) == {"seat_running": str(index)}, applied.stdout


def test_reclaim_leaves_a_live_seat_alone_even_when_its_worktree_is_gone(registry: str, tmp_path: Path) -> None:
    """O1 does not override L1 either. A suite running out of a deleted directory is still running."""
    gone = tmp_path / "deleted-mid-run"
    gone.mkdir()
    index = _index_of(_allocate(registry, "seat_zombie", origin=str(gone)))
    gone.rmdir()
    _blocking_client(registry, index)

    _reclaim(registry, "--apply")

    assert _allocated_seats(registry) == {"seat_zombie": str(index)}


def test_unstamped_legacy_entries_are_left_alone_by_default(registry: str) -> None:
    """An entry allocated before lease stamping has unknown age — and unknown is not stale.

    Backfilling a plausible age would be exactly the invented liveness test this design refuses;
    the honest move is to report them, leave them, and let each one stamp itself the next time its
    worktree runs ``test-db-for``. ``--include-unstamped`` clears the backlog deliberately.
    """
    _registry_cli(registry, "HSET", _REGISTRY_KEY, "seat_legacy", "3")

    default_sweep = _reclaim(registry, "--apply")
    assert _allocated_seats(registry) == {"seat_legacy": "3"}
    assert "predate lease stamping" in default_sweep.stdout

    opted_in = _reclaim(registry, "--apply", "--include-unstamped")
    assert opted_in.returncode == 0, opted_in.stderr
    assert _allocated_seats(registry) == {}


def test_a_sweep_does_not_make_the_next_allocation_recycle(registry: str, tmp_path: Path) -> None:
    """The high-water preference must survive the sweep, which is the moment it is needed most.

    ``--apply`` frees the seats an operator has just decided are done, so the indices it hands back
    are the ones a shell somewhere is most likely to still have exported. Deriving the mark from
    the surviving entries made it collapse to zero exactly then, and the next ``test-db-for`` was
    handed an index that had been in use seconds earlier (phaze-08sww).
    """
    for n in range(3):
        _allocate(registry, f"seat_{n}", origin=str(tmp_path))
        _expire_lease(registry, f"seat_{n}")

    swept = _reclaim(registry, "--apply")
    assert _allocated_seats(registry) == {}, swept.stdout

    assert _index_of(_allocate(registry, "seat_next", origin=str(tmp_path))) == 4, "an emptied registry must not reset the all-time mark"


def test_a_sweep_of_a_pre_existing_registry_still_raises_the_mark(registry: str, tmp_path: Path) -> None:
    """The sweep half of the same ordering rule, on a registry that carries no mark of its own.

    Entries written before this key existed are the only evidence that their indices were ever
    handed out, and ``--apply`` deletes all of them in one pass. Raising the mark from the snapshot
    before the first deletion is what stops the very next ``test-db-for`` from starting again at 1.
    """
    for seat, index in (("seat_legacy_a", "1"), ("seat_legacy_b", "2"), ("seat_legacy_c", "3")):
        _registry_cli(registry, "HSET", _REGISTRY_KEY, seat, index)

    swept = _reclaim(registry, "--apply", "--include-unstamped")
    assert _allocated_seats(registry) == {}, swept.stdout

    assert _index_of(_allocate(registry, "seat_next", origin=str(tmp_path))) == 4, "the swept indices were handed out and must not be first in line"


def test_reclaim_refuses_without_postgres_evidence(registry: str, tmp_path: Path) -> None:
    """L2 is mandatory: unknown must not be read as free.

    pytest holds a Postgres connection for its whole session and often none to Redis, so without
    that evidence a running suite looks idle. The sweep would then clear its keys mid-run and
    produce the branch-unrelated red that phaze-ieqg cost a round to disprove.
    """
    _allocate(registry, "seat_any", origin=str(tmp_path))

    blind = _run(registry, "reclaim", "--capacity", str(_CAPACITY), "--apply")

    assert blind.returncode == 1
    assert "--no-postgres-check" in blind.stderr
    assert _allocated_seats(registry) != {}, "a refused sweep must free nothing"


def test_reclaim_refuses_when_the_named_postgres_does_not_answer(registry: str, tmp_path: Path) -> None:
    """An unreachable Postgres is not evidence of an idle seat (phaze-gmkua defect B).

    The liveness query used to end ``2>/dev/null || true``, so a container that never answered
    returned an EMPTY database list — byte-identical to "no seat has a backend attached". A sweep
    would then read every running suite as idle while reporting nothing unusual.
    """
    _allocate(registry, "seat_any", origin=str(tmp_path))

    blind = _run(registry, "reclaim", "--capacity", str(_CAPACITY), "--pg-container", _ABSENT_PG_CONTAINER, "--apply")

    assert blind.returncode == 1
    assert _allocated_seats(registry) != {}, "a refused sweep must free nothing"


def test_no_postgres_check_warns_even_when_pg_container_is_also_passed(registry: str, tmp_path: Path) -> None:
    """The warning is gated on the EVIDENCE, not on which flags were typed (phaze-gmkua defect A).

    The old gate was ``--no-postgres-check AND no --pg-container``. But the justfile recipe always
    passes ``--pg-container``, so ``just reclaim-test-db-seats --no-postgres-check`` — the only shape an
    operator ever types — swept with L2 missing and printed nothing at all. The tests never caught
    it because they only ever exercised the bare form.
    """
    _allocate(registry, "seat_old", origin=str(tmp_path))
    _expire_lease(registry, "seat_old")

    justfile_shape = _run(registry, "reclaim", "--capacity", str(_CAPACITY), "--pg-container", _ABSENT_PG_CONTAINER, "--no-postgres-check", "--apply")

    assert justfile_shape.returncode == 0, justfile_shape.stderr
    assert "⚠️" in justfile_shape.stderr, f"a sweep with L2 missing must say so: {justfile_shape.stderr}"
    assert "--no-postgres-check" in justfile_shape.stderr
    assert _allocated_seats(registry) == {}, "the waiver still lets the sweep proceed on L1/L3/O1/O2"


def test_list_reports_an_unreachable_postgres_instead_of_calling_seats_stale(registry: str, tmp_path: Path) -> None:
    """``list`` must not launder a missing L2 into a stale verdict either.

    ``test-db-seats`` is what an operator reads before deciding to sweep. If a Postgres that never
    answered made every seat look reclaimable, the recommendation it prints would be built on the
    absence of evidence rather than on evidence of absence.
    """
    gone = tmp_path / "vanished"
    gone.mkdir()
    _allocate(registry, "seat_gone", origin=str(gone))
    gone.rmdir()

    listing = _run(registry, "list", "--capacity", str(_CAPACITY), "--pg-container", _ABSENT_PG_CONTAINER)

    assert listing.returncode == 0, listing.stderr
    assert "did not answer" in listing.stderr
    row = next(line for line in listing.stdout.splitlines() if "seat_gone" in line)
    assert "in-use" in row, f"O1 must not fire while L2 is unknown: {row}"
    assert "unknown is never read as free" in row


def test_list_reports_an_out_of_range_seat_as_stale_even_when_postgres_is_unreachable(registry: str) -> None:
    """O2 does not need L2 at all: its evidence is structural, not observational (phaze-hrnww).

    An index past the container's database count has no logical DB left for any client to
    ``SELECT``, so it cannot possibly be in use whether or not Postgres answers. Before this fix
    ``classify_seats`` checked ``unavailable`` L2 evidence ahead of O2, so an unreachable Postgres
    reported exactly the 68/73/74/80-shaped wedged entries phaze-68wky exists to surface as
    "in-use" — silencing the diagnostic at the moment an operator running ``test-db-seats`` with
    Postgres down is most likely to need it. Unlike O1 (the previous test), O2 must fire regardless
    of L2 state.
    """
    _registry_cli(registry, "HSET", _REGISTRY_KEY, "seat_wild_legacy", "68")

    listing = _run(registry, "list", "--capacity", str(_CAPACITY), "--pg-container", _ABSENT_PG_CONTAINER)

    assert listing.returncode == 0, listing.stderr
    assert "did not answer" in listing.stderr
    row = next(line for line in listing.stdout.splitlines() if "seat_wild_legacy" in line)
    assert "stale" in row, f"O2 must fire even while L2 is unknown: {row}"
    assert "(O2)" in row


def test_a_seat_reclaimed_mid_sweep_survives_the_sweep(registry: str, tmp_path: Path) -> None:
    """The TOCTOU that made the sweep able to destroy a live seat (phaze-r311e).

    ``reclaim`` classifies every seat ONCE and then destroys them from that snapshot — 5.46s for a
    five-seat sweep, 20s+ on a realistic registry. An agent running ``just provision-test-db-seat`` inside
    that window is handed its existing index back and its lease refreshed, correctly and
    atomically; the sweep then flushed the database anyway and freed the index for the next
    allocate. Two seats on one logical DB is phaze-fwo7, reached from a snapshot that was merely
    stale rather than wrong.

    The re-claim here happens at exactly that point — after classification, before destruction —
    and is the same command an agent would type.
    """
    index = _index_of(_allocate(registry, "seat_racer", origin=str(tmp_path)))
    _expire_lease(registry, "seat_racer")
    _redis(registry, "-n", str(index), "SET", "exec:in-flight", "x")
    reclaim_it = (
        f"{shlex.quote(str(_SCRIPT))} allocate --redis-container {shlex.quote(registry)} "
        f"--seat seat_racer --capacity {_CAPACITY} --origin {shlex.quote(str(tmp_path))} >/dev/null"
    )

    swept = _reclaim(registry, "--apply", env=_interleave_at_client_list(tmp_path, reclaim_it))

    assert swept.returncode == 0, swept.stderr
    assert _allocated_seats(registry) == {"seat_racer": str(index)}, swept.stdout
    assert _redis(registry, "-n", str(index), "DBSIZE") == "1", "the re-claimed seat's keys must survive"
    assert "re-claimed since classification" in swept.stdout


def test_a_seat_that_connects_mid_sweep_survives_the_sweep(registry: str, tmp_path: Path) -> None:
    """L1 is re-read immediately before destruction, not only at classification.

    The lease-stamp comparison catches a seat that re-ran ``test-db-for``. This catches the other
    half: a suite that was merely idle when the sweep started and opened its Redis connection
    while the sweep was still walking the registry.
    """
    index = _index_of(_allocate(registry, "seat_waker", origin=str(tmp_path)))
    _expire_lease(registry, "seat_waker")
    connect = (
        f"docker exec -d {shlex.quote(registry)} sh -c 'redis-cli -n {index} BLPOP phaze-seatreg-test-idle 0'\n"
        "for _ in $(seq 1 40); do\n"
        f"  if docker exec {shlex.quote(registry)} redis-cli CLIENT LIST | grep -q ' db={index} '; then exit 0; fi\n"
        "  sleep 0.1\n"
        "done\n"
        "exit 1\n"
    )

    swept = _reclaim(registry, "--apply", env=_interleave_at_client_list(tmp_path, connect))

    assert swept.returncode == 0, swept.stderr
    assert _allocated_seats(registry) == {"seat_waker": str(index)}, swept.stdout
    assert "connected to DB" in swept.stdout


# L2 — the strongest signal, against a real Postgres (phaze-esmn3)
#
# Every reclaim test above passes --no-postgres-check, so until this section existed the branch
# that protects a RUNNING SUITE was the one branch nothing exercised. That gap is also what let
# phaze-gmkua hide: the justfile's real argument shape was never covered either.


def _reclaim_with_postgres(container: str, pg: str, *extra: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """The justfile's real argument shape: --pg-container present, no --no-postgres-check."""
    return _run(container, "reclaim", "--capacity", str(_CAPACITY), "--pg-container", pg, *extra, env=env)


def _stale_seat(container: str, seat: str, tmp_path: Path) -> int:
    """A seat that L1, L3 and O1 all agree is reclaimable, so only L2 can save it."""
    gone = tmp_path / f"worktree-{seat}"
    gone.mkdir()
    index = _index_of(_allocate(container, seat, origin=str(gone)))
    gone.rmdir()
    _expire_lease(container, seat)
    return index


def test_reclaim_refuses_to_free_a_seat_with_a_live_postgres_backend(registry: str, postgres: str, tmp_path: Path) -> None:
    """The guard that stands between a sweep and a running suite, exercised for real.

    pytest holds one Postgres connection for its entire session and often none to Redis, so a suite
    that is merely thinking looks idle to L1 and — after 72 hours, or the moment its worktree is
    removed — to L3 and O1 as well. L2 is the only thing left, and it was never under test.
    """
    index = _stale_seat(registry, "seat_pytest", tmp_path)
    _seat_database(postgres, "phaze_seat_pytest_test")
    _attach_backend(postgres, "phaze_seat_pytest_test")
    _redis(registry, "-n", str(index), "SET", "exec:mid-run", "x")

    swept = _reclaim_with_postgres(registry, postgres, "--apply")

    assert swept.returncode == 0, swept.stderr
    assert _allocated_seats(registry) == {"seat_pytest": str(index)}, swept.stdout
    assert _redis(registry, "-n", str(index), "DBSIZE") == "1", "a running suite's keys must survive the sweep"
    assert "left 1 in-use seat(s) alone" in swept.stdout


def test_the_migrations_database_counts_as_evidence_too(registry: str, postgres: str, tmp_path: Path) -> None:
    """``test-db-for`` hands out a PAIR of databases, so both must be watched.

    A migrations run holds its connection on the second one only. Matching just ``phaze_<seat>_test``
    would read that seat as idle.
    """
    index = _stale_seat(registry, "seat_migrating", tmp_path)
    _seat_database(postgres, "phaze_seat_migrating_migrations_test")
    _attach_backend(postgres, "phaze_seat_migrating_migrations_test")

    swept = _reclaim_with_postgres(registry, postgres, "--apply")

    assert _allocated_seats(registry) == {"seat_migrating": str(index)}, swept.stdout


def test_l2_protects_only_the_seat_it_names(registry: str, postgres: str, tmp_path: Path) -> None:
    """The matcher must be exact, or L2 becomes a blanket refusal that frees nothing.

    ``seat_bus`` is a strict prefix of ``seat_busy`` and ``seat_busy_extra`` extends it, so a
    substring match would let one live suite pin two idle seats. A guard that never releases
    anything is how the registry filled up in the first place.
    """
    busy = _stale_seat(registry, "seat_busy", tmp_path)
    _stale_seat(registry, "seat_bus", tmp_path)
    _stale_seat(registry, "seat_busy_extra", tmp_path)
    for seat in ("seat_busy", "seat_bus", "seat_busy_extra"):
        _seat_database(postgres, f"phaze_{seat}_test")
    _attach_backend(postgres, "phaze_seat_busy_test")

    swept = _reclaim_with_postgres(registry, postgres, "--apply")

    assert _allocated_seats(registry) == {"seat_busy": str(busy)}, swept.stdout


def test_the_justfile_shape_still_consults_postgres_under_no_postgres_check(registry: str, postgres: str, tmp_path: Path) -> None:
    """``--no-postgres-check`` waives the REFUSAL, not evidence that is there for the taking.

    ``just reclaim-test-db-seats --no-postgres-check`` always passes ``--pg-container`` too, because the
    recipe does. A reachable Postgres therefore still protects a running suite on that path — and
    the sweep says which of the two it did, because the operator asked for one and got the other.
    """
    index = _stale_seat(registry, "seat_waived", tmp_path)
    _seat_database(postgres, "phaze_seat_waived_test")
    _attach_backend(postgres, "phaze_seat_waived_test")

    swept = _run(registry, "reclaim", "--capacity", str(_CAPACITY), "--pg-container", postgres, "--no-postgres-check", "--apply")

    assert swept.returncode == 0, swept.stderr
    assert _allocated_seats(registry) == {"seat_waived": str(index)}, swept.stdout
    assert "--no-postgres-check" in swept.stderr, "the waiver must be reported whether or not it changed the outcome"
    assert "⚠️" not in swept.stderr, f"nothing was missing, so nothing should be warned about: {swept.stderr}"


def test_release_refuses_while_a_postgres_backend_is_attached(registry: str, postgres: str, tmp_path: Path) -> None:
    """``release`` names one seat, but L2 still outranks the operator's assertion — until --force."""
    index = _index_of(_allocate(registry, "seat_running", origin=str(tmp_path)))
    _seat_database(postgres, "phaze_seat_running_test")
    _attach_backend(postgres, "phaze_seat_running_test")

    refused = _run(registry, "release", "--seat", "seat_running", "--capacity", str(_CAPACITY), "--pg-container", postgres)

    assert refused.returncode == 4
    assert "Postgres" in refused.stderr
    assert _allocated_seats(registry) == {"seat_running": str(index)}

    forced = _run(registry, "release", "--seat", "seat_running", "--capacity", str(_CAPACITY), "--pg-container", postgres, "--force")
    assert forced.returncode == 0, forced.stderr
    assert _allocated_seats(registry) == {}


def test_list_reports_the_evidence_behind_every_verdict(registry: str, tmp_path: Path) -> None:
    """``just list-test-db-seats`` exists so a full registry reads as a list of seats, not a dead end."""
    _allocate(registry, "seat_live", origin=str(tmp_path))
    gone = tmp_path / "vanished"
    gone.mkdir()
    _allocate(registry, "seat_dead", origin=str(gone))
    gone.rmdir()
    _registry_cli(registry, "HSET", _REGISTRY_KEY, "seat_legacy", "5")
    before = _allocated_seats(registry)

    listing = _run(registry, "list", "--capacity", str(_CAPACITY))

    assert listing.returncode == 0, listing.stderr
    assert "seat_live" in listing.stdout
    assert "in-use" in listing.stdout
    assert "stale" in listing.stdout
    assert "unknown" in listing.stdout
    assert _allocated_seats(registry) == before, "list is read-only"


# Reclaim's Postgres CONTRACT CHANGE (phaze-robzi.1) -- --apply now drops a freed seat's own two
# databases, since its Redis registry entry was the only thing naming them. Leaving them behind on
# every reclaim is exactly how 652 orphaned databases (6974 MB) accumulated with no non-destructive
# tool able to reap them (see the epic phaze-robzi). `release` is UNCHANGED -- see the plain L2
# tests above, none of which assert on database survival because release never drops one.


def _database_names(container: str) -> set[str]:
    return {row.strip() for row in _psql(container, "select datname from pg_database where datname like 'phaze%'").splitlines() if row.strip()}


def test_reclaim_apply_drops_the_freed_seats_own_two_postgres_databases(registry: str, postgres: str, tmp_path: Path) -> None:
    """The FLOW half the epic closes: freeing a seat's Redis entry must not orphan its databases.

    The dry run must NAME both databases (criterion 1's first half) and drop neither; `--apply`
    must drop exactly the two databases this seat owns and nothing else.
    """
    index = _stale_seat(registry, "seat_flowclose", tmp_path)
    _seat_database(postgres, "phaze_seat_flowclose_test")
    _seat_database(postgres, "phaze_seat_flowclose_migrations_test")
    _seat_database(postgres, "phaze_seat_bystander_test")  # must survive: it belongs to nobody in this sweep

    preview = _reclaim_with_postgres(registry, postgres)
    assert preview.returncode == 0, preview.stderr
    assert "phaze_seat_flowclose_test" in preview.stdout
    assert "phaze_seat_flowclose_migrations_test" in preview.stdout
    assert _allocated_seats(registry) == {"seat_flowclose": str(index)}, "a dry run must free nothing"
    assert {"phaze_seat_flowclose_test", "phaze_seat_flowclose_migrations_test"} <= _database_names(postgres), "a dry run must drop nothing"

    applied = _reclaim_with_postgres(registry, postgres, "--apply")
    assert applied.returncode == 0, applied.stderr
    assert _allocated_seats(registry) == {}
    remaining = _database_names(postgres)
    assert "phaze_seat_flowclose_test" not in remaining
    assert "phaze_seat_flowclose_migrations_test" not in remaining
    assert "phaze_seat_bystander_test" in remaining, "a database not owned by the freed seat must survive"


def test_reclaim_refuses_to_free_or_drop_a_seat_with_a_live_postgres_backend(registry: str, postgres: str, tmp_path: Path) -> None:
    """L2 must protect the DATABASE now, not merely the Redis index (criterion 2).

    Companion to ``test_reclaim_refuses_to_free_a_seat_with_a_live_postgres_backend`` above, which
    predates this bead and only checked the registry; this asserts the database itself survives.
    """
    index = _stale_seat(registry, "seat_protected", tmp_path)
    _seat_database(postgres, "phaze_seat_protected_test")
    _attach_backend(postgres, "phaze_seat_protected_test")

    swept = _reclaim_with_postgres(registry, postgres, "--apply")

    assert swept.returncode == 0, swept.stderr
    assert _allocated_seats(registry) == {"seat_protected": str(index)}, swept.stdout
    assert "phaze_seat_protected_test" in _database_names(postgres), "a live seat's database must survive the sweep"


def test_reclaim_without_postgres_evidence_frees_the_index_but_never_drops_a_database_blind(registry: str, postgres: str, tmp_path: Path) -> None:
    """Missing L2 evidence must fail closed on the DESTRUCTIVE drop specifically (criterion 2).

    ``--no-postgres-check`` with no ``--pg-container`` at all waives the REFUSAL (the Redis half
    frees exactly as it always has), but must never turn into a blind ``DROP DATABASE``: the fresh
    per-seat evidence this bead adds stays ``waived`` throughout, so the drop step is skipped for
    this seat rather than either refusing the whole free or acting without evidence.
    """
    index = _stale_seat(registry, "seat_blind", tmp_path)
    _seat_database(postgres, "phaze_seat_blind_test")

    swept = _reclaim(registry, "--apply")  # no --pg-container: pg_evidence stays 'waived' throughout

    assert swept.returncode == 0, swept.stderr
    assert _allocated_seats(registry) == {}, "the Redis half must still free, exactly as before this bead"
    assert "not obtained" in swept.stderr, f"the operator must be told the drop was skipped, not silently done: {swept.stderr}"
    assert "phaze_seat_blind_test" in _database_names(postgres), "without L2 evidence the database must not be dropped blind"
    assert index >= 1


def test_the_drop_refuses_when_a_backend_appears_on_the_database_between_classification_and_the_drop(
    registry: str, postgres: str, tmp_path: Path
) -> None:
    """Criterion 3: the drop re-derives its OWN evidence immediately before acting.

    The identical re-read-before-acting shape ``free_seat`` already applies to L1 (phaze-r311e),
    now extended to L2 for the new destructive step. Without this, a suite that started running in
    the gap between reclaim's one-time classification snapshot and the moment THIS seat is
    destroyed would have its database DROPPED out from under it -- strictly worse than phaze-r311e,
    which only ever risked a Redis FLUSHDB.

    Uses the same deterministic PATH-shim technique as
    ``test_a_seat_that_connects_mid_sweep_survives_the_sweep``, generalized via
    ``_interleave_at_docker_call`` (the L1 test is keyed on ``CLIENT LIST``; this one is keyed on
    the ``pg_stat_activity`` query both the initial classification AND free_seat's fresh recheck
    issue) rather than a real timing race: occurrence 1 is classification's one-time evidence
    collection at the top of ``cmd_reclaim``; occurrence 2 is free_seat's fresh re-check for this
    (the only) candidate seat -- exactly the boundary this bead added.
    """
    index = _stale_seat(registry, "seat_lateconnect", tmp_path)
    _seat_database(postgres, "phaze_seat_lateconnect_test")
    connect = (
        f"docker exec -d {shlex.quote(postgres)} psql -U phaze -d phaze_seat_lateconnect_test -c 'select pg_sleep(600)' >/dev/null\n"
        "for _ in $(seq 1 80); do\n"
        f"  n=$(docker exec {shlex.quote(postgres)} psql -U phaze -d phaze_seat_lateconnect_test -tAc {shlex.quote(_BACKENDS_ON_THIS_DATABASE)})\n"
        '  if [ "${n:-0}" -ge 1 ]; then exit 0; fi\n'
        "  sleep 0.1\n"
        "done\n"
        "exit 1\n"
    )
    env, _counter = _interleave_at_docker_call(tmp_path, "pg_stat_activity", connect, occurrence=2)

    swept = _reclaim_with_postgres(registry, postgres, "--apply", env=env)

    assert swept.returncode == 0, swept.stderr
    assert _allocated_seats(registry) == {"seat_lateconnect": str(index)}, swept.stdout
    assert "phaze_seat_lateconnect_test" in _database_names(postgres), "a database a backend connected to mid-sweep must survive"


def test_release_never_drops_a_postgres_database_even_with_force(registry: str, postgres: str, tmp_path: Path) -> None:
    """The negative space of the contract change: ``release`` -- forced or not -- stays untouched.

    The epic's operator decision (2026-08-25, epic phaze-robzi's own description: "Drop the
    seat's own 2 DBs under --apply") scoped the drop to ``reclaim --apply`` alone; ``test-db-release``
    keeps its documented non-destructive-of-Postgres behaviour, force included.
    """
    index = _index_of(_allocate(registry, "seat_release_only", origin=str(tmp_path)))
    _seat_database(postgres, "phaze_seat_release_only_test")
    _seat_database(postgres, "phaze_seat_release_only_migrations_test")

    forced = _run(registry, "release", "--seat", "seat_release_only", "--capacity", str(_CAPACITY), "--pg-container", postgres, "--force")

    assert forced.returncode == 0, forced.stderr
    assert _allocated_seats(registry) == {}
    assert index >= 1
    assert {"phaze_seat_release_only_test", "phaze_seat_release_only_migrations_test"} <= _database_names(postgres), (
        "release must never drop a Postgres database, force or not"
    )


def _record_every_docker_subcommand(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """Env that logs every docker SUBCOMMAND (``$1``) this process issues, then forwards for real.

    Not a filter or an interception like ``_interleave_at_docker_call`` -- a full audit trail, so
    "no container is stopped, removed or recreated" (criterion 5) is something a test can assert on
    the ACTUAL sequence of docker verbs used by a real ``--apply`` run, not merely infer from the
    outcome.
    """
    real_docker = shutil.which("docker")
    assert real_docker is not None, "the module-level skip should have caught this"
    log = tmp_path / "docker-subcommands.log"
    bin_dir = tmp_path / "docker-audit-shim"
    bin_dir.mkdir()
    shim = bin_dir / "docker"
    shim.write_text(
        f'#!/usr/bin/env bash\nprintf \'%s\\n\' "$1" >>{shlex.quote(str(log))}\nexec {shlex.quote(real_docker)} "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}, log


def test_reclaim_apply_never_stops_removes_or_recreates_a_container_even_while_dropping_databases(
    registry: str, postgres: str, tmp_path: Path
) -> None:
    """Criterion 5, ASSERTED rather than merely observed.

    The full docker-verb audit trail from a real ``--apply`` sweep that frees a seat AND drops its
    two databases must contain only ``exec`` -- never ``stop``, ``rm``, ``create``, or ``run``.
    """
    _stale_seat(registry, "seat_audited", tmp_path)
    _seat_database(postgres, "phaze_seat_audited_test")
    _seat_database(postgres, "phaze_seat_audited_migrations_test")
    env, log = _record_every_docker_subcommand(tmp_path)

    applied = _reclaim_with_postgres(registry, postgres, "--apply", env=env)

    assert applied.returncode == 0, applied.stderr
    assert _allocated_seats(registry) == {}
    assert "phaze_seat_audited_test" not in _database_names(postgres), "the drop must actually have run for this assertion to mean anything"
    subcommands = {line.strip() for line in log.read_text(encoding="utf-8").splitlines() if line.strip()}
    assert subcommands, "the shim must have recorded at least one docker call"
    assert subcommands == {"exec"}, f"reclaim --apply must only ever `docker exec`, never stop/rm/create/run: saw {subcommands}"


def test_the_script_source_never_uses_a_docker_verb_other_than_exec() -> None:
    """The narrower, static form of criterion 5.

    No ``docker stop``/``rm``/``create``/``run`` anywhere in the script source, so the runtime
    audit above is not the only thing standing between a future edit and a container teardown.
    """
    source = _SCRIPT.read_text(encoding="utf-8")
    for verb in ("stop", "rm", "create", "run"):
        assert f"docker {verb}" not in source, f"scripts/redis-seat-registry.sh must never call `docker {verb}`"


# Wiring — the recipes an operator actually reaches for


def _recipe_body(name: str) -> str:
    """The text of one justfile recipe, from its signature to the next `[doc(` attribute."""
    justfile = _JUSTFILE.read_text(encoding="utf-8")
    _, _, after = justfile.partition(f"\n{name}")
    assert after, f"could not locate the `{name}` recipe in the justfile"
    return after.split("\n[doc(", 1)[0]


def _recipe_commands(name: str) -> str:
    """The same recipe with comment lines stripped.

    These recipes discuss ``test-db-down`` and the old ``INCR`` counter at length — that is the
    rationale a reader needs at the moment they are choosing between them. Assertions about what a
    recipe *does* must therefore read the commands, not the prose, or every explanation becomes a
    test failure and the pressure is to delete the explanation.
    """
    return "\n".join(line for line in _recipe_body(name).splitlines() if not line.strip().startswith("#"))


def test_test_db_for_allocates_through_the_registry_script(tmp_path: Path, run_provisioner: Callable[..., tuple[str, str]]) -> None:
    """Running the provisioner MUST call the registry allocator -- observed, not grepped.

    ``derive-seat-name.sh`` and ``ensure-pg-database.sh`` established the principle: the recipe
    orchestrates, the scripts decide, and the scripts are what the tests can drive. phaze-bk9el.23
    took the same step once more, moving provisioning into ``provision-test-seat.sh`` so
    ``just test-validate`` and ``just provision-test-db-seat`` cannot drift apart.

    The allocation must come from the ATOMIC REGISTRY, not a hash of the name: ``hash(name) % 16``
    collides ~35% of the time across 8 seats, which would restore phaze-fwo7 intermittently. This
    asserts the registry was actually invoked, with ``allocate``, against the DERIVED seat name and
    the capacity -- so a future edit that computed an index inline would fail here even if it left
    the string "redis-seat-registry.sh" in a comment.
    """
    _stdout, argv = run_provisioner(tmp_path, seat="my-seat")

    assert "redis-seat-registry.sh" in argv, f"the registry allocator was never invoked; calls were:\n{argv}"
    assert "allocate" in argv, f"the registry was invoked without `allocate`:\n{argv}"
    assert "--capacity 64" in argv, f"allocation must be bounded by the container's database count:\n{argv}"
    # phaze-fmfk: the seat reaching the registry is the DERIVED identifier, never the raw name --
    # `my-seat` and `my_seat` must not collapse onto one seat.
    assert "--seat my_seat_" in argv, f"the registry must be keyed on the derived identifier:\n{argv}"
    assert "--seat my-seat " not in argv, f"the raw (un-normalized) name reached the registry:\n{argv}"


def test_the_provisioner_is_not_a_monotonic_counter() -> None:
    """The phaze-68wky defect must not return: no INCR anywhere on the provisioning path."""
    body = _recipe_commands("provision-test-db-seat name:")
    provisioner = (Path(__file__).resolve().parents[2] / "scripts" / "provision-test-seat.sh").read_text(encoding="utf-8")

    assert "INCR" not in body + provisioner, "the monotonic counter is the defect; it must not survive"


def test_test_validate_provisions_through_the_same_script_as_test_db_for() -> None:
    """phaze-bk9el.23: the gate's seat and an operator's seat for one worktree cannot diverge.

    ``just test-validate`` is what ``just check`` / ``just check-all`` -- and therefore
    ``bh work check`` and ``bh work submit`` -- ultimately run. When it provisions for itself it
    must use the same normalization (phaze-fmfk), the same database pair and the same Redis
    registry allocation the operator gets from ``just provision-test-db-seat``. A second copy of that body is
    exactly how the two would silently drift apart.
    """
    validate = _recipe_commands("test-validate:")
    serial = _recipe_commands("test-validate-serial:")
    runner = (Path(__file__).resolve().parents[2] / "scripts" / "parallel_test_runner.py").read_text(encoding="utf-8")
    resolver = (Path(__file__).resolve().parents[2] / "scripts" / "ensure-test-seat.sh").read_text(encoding="utf-8")

    assert "just test-cov-parallel" in validate
    assert "scripts/ensure-test-seat.sh" in serial
    assert "scripts/provision-test-seat.sh" in resolver
    assert "scripts/derive-validate-seat-name.sh" in serial
    assert "scripts/derive-validate-seat-name.sh" in runner
    assert '"provision-test-db-seat"' in runner
    assert "/phaze_test" not in validate, "the shared-seat fallback is the defect; it must not come back"


def test_the_non_destructive_recipes_exist_and_do_not_tear_anything_down() -> None:
    """``test-db-release`` / ``test-db-reclaim`` / ``test-db-seats`` are the point of the bead.

    Their absence is what left ``test-db-down`` as the only offered remedy, so a regression that
    deleted them would restore the reported defect in full.
    """
    for recipe, subcommand in (
        ("release-test-db-seat name *flags:", "release"),
        ("reclaim-test-db-seats *flags:", "reclaim"),
        ("list-test-db-seats:", "list"),
    ):
        body = _recipe_commands(recipe)
        assert f"scripts/redis-seat-registry.sh {subcommand}" in body
        assert "docker rm" not in body, f"`{recipe}` must never remove a container"
        assert "down-test-db" not in body, f"`{recipe}` is the alternative to test-db-down, not a wrapper for it"


def test_the_teardown_guards_point_at_reclaim_instead() -> None:
    """Both ``docker rm`` paths on the shared harness must name the non-destructive route.

    An operator who reaches ``test-db-down`` or the logical-DB resize because the registry filled
    up is one step from the phaze-ieqg incident; that is the moment to say ``test-db-reclaim``.
    """
    for recipe in ("down-test-db:", "up-test-db:"):
        body = _recipe_body(recipe)
        assert "reclaim-test-db-seats" in body, f"`{recipe}`'s guard should offer reclaim before a teardown"


def _doc_line_for(recipe_signature: str) -> str:
    """The ``[doc('...')]`` attribute line immediately preceding one recipe's signature."""
    lines = _JUSTFILE.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if line.strip() == recipe_signature.strip():
            for j in range(i - 1, -1, -1):
                if lines[j].startswith("[doc("):
                    return lines[j]
            break
    raise AssertionError(f"could not find a `[doc(...)]` line preceding `{recipe_signature}`")


def test_the_reclaim_doc_states_the_revised_postgres_contract() -> None:
    """Criterion 6: the operator-facing `just --list` line must say --apply drops databases too.

    Before phaze-robzi.1 this line, and the recipe's own comment, said nothing about Postgres at
    all -- accurate under the old contract, silently wrong under the new one.
    """
    doc = _doc_line_for("reclaim-test-db-seats *flags:")
    assert "drop" in doc.lower(), f"the reclaim doc must state the new database-dropping behaviour: {doc}"
    assert "postgres database" in doc.lower(), f"the reclaim doc must name what it now drops: {doc}"


def test_no_tracked_text_still_claims_reclaim_leaves_every_postgres_database_untouched() -> None:
    """Criterion 6's negative half: the OLD contract's exact claim must not survive for RECLAIM.

    Scoped to the reclaim recipe and the whole script -- ``test-db-release``'s own comment still
    says this, correctly: ``release`` genuinely never touches a Postgres database, force or not
    (see ``test_release_never_drops_a_postgres_database_even_with_force`` above), so that phrase
    surviving THERE is not the defect this test guards against.
    """
    for phrase in ("every Postgres database are untouched", "every Postgres database is untouched"):
        assert phrase not in _SCRIPT.read_text(encoding="utf-8"), f"the script still claims the old, now-false reclaim contract: {phrase!r}"
        assert phrase not in _recipe_body("reclaim-test-db-seats *flags:"), f"the reclaim recipe still claims the old, now-false contract: {phrase!r}"


def test_a_no_op_release_through_the_real_recipe_never_prints_the_left_in_place_paragraph(registry: str) -> None:
    """End to end through ``just release-test-db-seat`` itself, not just the script (phaze-robzi.5).

    The "Postgres databases ... were left in place / re-running test-db-for reuses them" paragraph
    lives in the JUSTFILE recipe, not in the script -- ``cmd_release`` never prints it. Proving it
    is absent after a no-op therefore means running the real recipe. ``--set`` points the recipe's
    container variables at this module's throwaway Redis and at a Postgres container name nothing
    answers to; that is safe here because the no-op path returns before any Postgres evidence is
    gathered (see ``cmd_release``'s empty-``raw`` branch), so the shared ``phaze-test-db`` is never
    touched and never needs to be.
    """
    just = shutil.which("just")
    assert just is not None
    result = subprocess.run(  # noqa: S603 - fixed executable; every argument is a test literal or the throwaway container name
        [
            just,
            "--set",
            "test_valkey_container",
            registry,
            "--set",
            "test_db_container",
            _ABSENT_PG_CONTAINER,
            "release-test-db-seat",
            "never-allocated-seat-xyz",
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = result.stdout + result.stderr

    assert result.returncode != 0, combined
    assert "were left in place" not in combined, f"the real-release paragraph must not appear after a no-op: {combined}"
    assert "nothing was released" in combined, combined
    assert "just list-test-db-seats" in combined, combined
    assert "just reclaim-test-db-seats" in combined, combined


# `test-db-release` accepting a copy-pasted, already-registered identifier verbatim (phaze-cohbr)
#
# `just release-test-db-seat <name>` used to re-derive UNCONDITIONALLY (normalize + hash of the raw
# name), so passing the exact identifier `just list-test-db-seats` itself prints -- e.g.
# `refresh_data_548751b3` -- normalized+hashed it AGAIN into a different, unregistered string
# (`refresh_data_548751b3_8cc94c4b`) and missed the seat, same failure shape as phaze-robzi.5's
# wrong-guessed name but self-inflicted: the operator copied the tool's OWN output. All three
# acceptance cases live in the RECIPE, one layer above `cmd_release` -- the script only ever sees
# an already-resolved `--seat`, so these drive the real `just release-test-db-seat` (and, for the
# headline case, the real `just list-test-db-seats` that produces the pasted identifier) end to end
# rather than the script directly, the same discipline `test_a_no_op_release_through_the_real_recipe_...`
# above already uses for the no-op path.


def _run_test_db_release_recipe(redis_container: str, pg_container: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Drive ``just release-test-db-seat`` itself -- the name resolution under test is the recipe's."""
    just = shutil.which("just")
    assert just is not None
    return subprocess.run(  # noqa: S603 - fixed executable; every argument is a test literal or a throwaway container name
        [
            just,
            "--set",
            "test_valkey_container",
            redis_container,
            "--set",
            "test_db_container",
            pg_container,
            "release-test-db-seat",
            *args,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_test_db_seats_recipe(redis_container: str, pg_container: str) -> subprocess.CompletedProcess[str]:
    """Drive ``just list-test-db-seats`` -- the real producer of the identifiers an operator pastes."""
    just = shutil.which("just")
    assert just is not None
    return subprocess.run(  # noqa: S603 - fixed executable; every argument is a test literal or a throwaway container name
        [just, "--set", "test_valkey_container", redis_container, "--set", "test_db_container", pg_container, "list-test-db-seats"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


# `  %-6s  %-40s  %-9s  %s` -- DB, SEAT, STATE, EVIDENCE (`cmd_list`'s own printf). EVIDENCE is the
# only field that can contain spaces, so the row pattern stops matching after the first three
# columns rather than trying to also capture it.
_SEATS_TABLE_ROW = re.compile(r"^\s*(\d+)\s+(\S+)\s+(\S+)\s+")


def _seat_names_from_test_db_seats_output(stdout: str) -> set[str]:
    """The SEAT column of ``just list-test-db-seats``'s table -- the exact artifact an operator pastes."""
    return {match.group(2) for line in stdout.splitlines() if (match := _SEATS_TABLE_ROW.match(line))}


def _derive_seat_name(raw_name: str) -> str:
    """Run the real derivation script -- the same interface ``test-db-for``/``test-db-release`` use."""
    derive_script = _REPO_ROOT / "scripts" / "derive-seat-name.sh"
    result = subprocess.run(  # noqa: S603 - fixed, in-repo executable; input is a test literal
        [str(derive_script), raw_name],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_release_accepts_the_identifier_copied_verbatim_from_test_db_seats(registry: str, tmp_path: Path) -> None:
    """The headline acceptance case: paste the SEAT column of ``test-db-seats`` straight back in.

    Allocates under a REAL derived identifier (``derive-seat-name.sh`` on a raw name, exactly what
    ``test-db-for`` would produce), confirms ``test-db-seats`` really does print that identifier
    verbatim, then feeds that harvested string straight into ``test-db-release`` -- never a
    hand-built one. Before the fix, this re-derived the already-derived string into a second,
    different, unregistered one and released nothing.
    """
    derived = _derive_seat_name("refresh-data")
    _index_of(_allocate(registry, derived, origin=str(tmp_path)))

    seats = _run_test_db_seats_recipe(registry, _ABSENT_PG_CONTAINER)
    assert seats.returncode == 0, seats.stderr
    listed = _seat_names_from_test_db_seats_output(seats.stdout)
    assert derived in listed, f"the seat should be listed under its real, derived identifier: {seats.stdout}"

    released = _run_test_db_release_recipe(registry, _ABSENT_PG_CONTAINER, derived, "--force")
    combined = released.stdout + released.stderr

    assert released.returncode == 0, combined
    assert "using it verbatim" in combined, combined
    assert "-> identifier" not in combined, f"a copy-pasted identifier must not be re-derived into a second string: {combined}"
    assert _allocated_seats(registry) == {}, "the exact seat pasted back in must actually be released"


def test_release_still_derives_for_an_ordinary_raw_seat_name(registry: str, tmp_path: Path) -> None:
    """Derived-name callers are unaffected -- the second acceptance case.

    An ordinary raw, operator-chosen name is never itself an exact registry key --
    ``derive-seat-name.sh`` always appends a hash suffix -- so it must still resolve through
    derivation and release exactly as it did before this fix.
    """
    raw_name = "review-polite"
    derived = _derive_seat_name(raw_name)
    assert derived != raw_name, "the fixture is only meaningful if derivation actually changes the name"
    _index_of(_allocate(registry, derived, origin=str(tmp_path)))

    released = _run_test_db_release_recipe(registry, _ABSENT_PG_CONTAINER, raw_name, "--force")
    combined = released.stdout + released.stderr

    assert released.returncode == 0, combined
    assert f"-> identifier '{derived}'" in combined, combined
    assert _allocated_seats(registry) == {}


def test_release_of_a_name_matching_neither_form_still_exits_5(registry: str) -> None:
    """The third acceptance case: phaze-robzi.5's exit-5 semantics survive the new probe.

    A name that is neither an exact registry key nor derives into one is still a real no-op, not a
    crash and not silent success (see :func:`test_release_of_an_unknown_seat_is_distinguishable_from_a_real_release`
    for the script-level pin of the same contract) -- driven here through the real recipe, where
    the new exact-match probe now runs ahead of derivation.
    """
    released = _run_test_db_release_recipe(registry, _ABSENT_PG_CONTAINER, "never-allocated-seat-xyz")

    assert released.returncode == 5, released.stdout + released.stderr
