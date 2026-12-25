"""Serialize every writer that decides which ``files`` row a path on an agent belongs to (phaze-g6is1).

Execution moves a file by hard-linking it at its destination and THEN reporting the new
``current_path`` (``PATCH /api/internal/agent/proposals/{id}/state``). A scan or watcher post of that
destination can land in between. Row locks cannot order the two: until the PATCH commits, no row is at
the destination, so the upsert locks nothing, inserts a second row and commits, and the PATCH then
points the original row at the same path. Each writer therefore first takes a transaction-scoped
advisory lock on every ``(agent_id, path)`` it is about to resolve, so the two run one after the other
and the second sees what the first committed:

- the agent file upsert (``routers/agent_files._upsert_rows``) -- every posted path;
- the watcher move route (``routers/agent_files.move_file``) -- the new path and every previous one;
- the proposal state PATCH (``routers/agent_proposals.patch_proposal_state``) -- the new current path.

**One order everywhere, so none of them can deadlock with another:** these advisory locks first, all of
them in one statement in ascending key order, and only then the ``files`` row locks, in
``original_path`` order (phaze-zfxy6). No caller takes an advisory lock from this module while holding
a ``files`` row lock, and the PATCH takes its path lock before it locks the proposal row.

**A bounded number of locks per transaction (phaze-9sftf.4).** A lock is taken per path BUCKET, not per
path: :func:`path_lock_key` maps ``(agent_id, path)`` to one of :data:`FILE_PATH_LOCK_BUCKETS` keys per
agent, so one call takes at most that many locks however many paths it names. Advisory locks live in
Postgres's shared lock table, sized ``max_locks_per_transaction`` x (backend slots + prepared
transactions) for the whole server; one lock per path let a few concurrent 1,000-path scan chunks fill
it, and then every session on the server, unrelated requests included, fails with ``out of shared
memory``. With buckets, every connection can hold a full set at once and still use only
``FILE_PATH_LOCK_BUCKETS`` of its ``max_locks_per_transaction`` share (128 by default on Postgres 19,
the image this stack runs), leaving the rest for what the transaction does besides.

Why buckets keep the guarantee: the same ``(agent_id, path)`` always maps to the same key, so two writers
resolving one path still exclude each other. Two different paths sharing a bucket only serialize more
than they need to, never less. Every caller takes its keys in ascending order in one statement, so the
path-lock takers still cannot deadlock with each other. A second call in the same transaction must name
only paths whose keys the first call already took (``move_file``'s fallback upsert re-locks its new
path): re-taking a held advisory lock never waits, so it cannot break the order. The price is
throughput, not safety: a full chunk covers every bucket of its agent, so an agent's concurrent chunks,
watcher posts and execution reports run one after another for the length of a chunk's transaction,
where before only writers of the same path did. Different agents keep separate keys and do not wait on
each other.

The two-key form ``pg_advisory_xact_lock(int4, int4)`` is used with :data:`FILE_PATH_LOCK_CLASS` as the
first key. Postgres keeps two-key and one-key (``bigint``) advisory locks in separate key spaces, and
every other advisory lock in this codebase -- the test-database session lock, the cloud staging window,
the analysis-attempt and companion locks, the tag-write locks -- uses the one-key form, so no key here
can collide with one of theirs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
import zlib

from sqlalchemy import bindparam, or_, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.types import Integer
import structlog

from phaze.models.file import FileRecord
from phaze.services.scan_deletion import delete_file_cascade, retention_blockers


if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession


logger = structlog.get_logger(__name__)


FILE_PATH_LOCK_CLASS = 0x50415448
"""First key of every lock taken here: ``'PATH'`` as four ASCII bytes, inside ``int4``."""

FILE_PATH_LOCK_BUCKETS = 16
"""Path-lock keys per agent, so the most path locks one call for one agent can take (a power of two)."""

_BUCKET_MASK = FILE_PATH_LOCK_BUCKETS - 1

# The CTE is MATERIALIZED and sorted, and the aggregate reads it in that order, so the locks are taken
# in ascending key order in one round trip. Static SQL; the keys arrive as one bound int4[] parameter.
_LOCK_SQL = text(
    "WITH keys AS MATERIALIZED (SELECT DISTINCT k AS key FROM unnest(:keys) AS k ORDER BY 1) "
    "SELECT count(pg_advisory_xact_lock(:lock_class, key)) FROM keys"
).bindparams(bindparam("keys", type_=ARRAY(Integer)), bindparam("lock_class"))


def _crc32(value: str) -> int:
    # surrogatepass: never raise on a path the wire let through; the key only has to be stable.
    return zlib.crc32(value.encode("utf-8", "surrogatepass"))


def path_lock_key(agent_id: str, path: str) -> int:
    """The second key of ``(agent_id, path)``'s lock: the agent's high bits, the path's bucket in the low bits.

    The high 28 bits come from the agent id, so two agents share keys only when their CRC-32s agree
    there (and then they merely wait on each other). The low bits pick one of
    :data:`FILE_PATH_LOCK_BUCKETS` buckets from the path. CRC-32 is the same in every process, unlike
    Python's salted ``hash``. Returned as a signed ``int4``, the type Postgres takes.
    """
    unsigned = (_crc32(agent_id) & ~_BUCKET_MASK & 0xFFFFFFFF) | (_crc32(path) & _BUCKET_MASK)
    return unsigned - (1 << 32) if unsigned >= 1 << 31 else unsigned


async def lock_file_paths(session: AsyncSession, pairs: Iterable[tuple[str, str]]) -> None:
    """Take the transaction-scoped path lock for every ``(agent_id, path)`` pair, in ascending key order.

    At most :data:`FILE_PATH_LOCK_BUCKETS` locks per agent named, however many paths. Released at
    commit or rollback. Call it before locking any ``files`` row (or, in the PATCH, the proposal row) in the
    same transaction.
    """
    keys = sorted({path_lock_key(agent_id, path) for agent_id, path in pairs})
    await session.execute(_LOCK_SQL, {"keys": keys, "lock_class": FILE_PATH_LOCK_CLASS})


@dataclass(slots=True)
class CurrentPathOutcome:
    """What :func:`point_row_at_current_path` did with rows a scan had already made at the new path."""

    duplicates_retired: int = 0
    duplicates_kept: int = 0


async def point_row_at_current_path(session: AsyncSession, record: FileRecord, new_path: str) -> CurrentPathOutcome:
    """Set ``record.current_path`` to ``new_path`` and settle a row a scan admitted there first (phaze-g6is1).

    Called by the execution PATCH. Takes ``new_path``'s path lock, then locks ``record`` and every row at
    ``original_path == new_path`` in ``original_path`` order (the module docstring's one order). A row
    sitting unmoved at ``new_path`` is the file this move just put there, posted by a scan or watcher
    that ran between the agent's hard link and this PATCH. It is retired with
    ``scan_deletion.delete_file_cascade`` only when its hash is identical to ``record``'s and
    ``scan_deletion.retention_blockers(retiring=True)`` names nothing; otherwise both rows are kept,
    logged, and counted in ``duplicates_kept``. Does NOT commit.
    """
    await lock_file_paths(session, [(record.agent_id, new_path)])
    locked = (
        (
            await session.execute(
                select(FileRecord)
                .where(FileRecord.agent_id == record.agent_id, or_(FileRecord.id == record.id, FileRecord.original_path == new_path))
                .order_by(FileRecord.original_path)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    record.current_path = new_path
    await session.flush()
    outcome = CurrentPathOutcome()
    for row in locked:
        if row.id == record.id or row.current_path != new_path:
            continue  # the moved row itself, or a row already moved away from this path
        reasons = (
            ["different content"]
            if row.sha256_hash != record.sha256_hash
            else await retention_blockers(session, row, content_changed=True, retiring=True)
        )
        if reasons:
            outcome.duplicates_kept += 1
            logger.warning(
                "current path: a scan already admitted the moved file's destination as another row; keeping both",
                agent_id=record.agent_id,
                file_id=str(record.id),
                duplicate_file_id=str(row.id),
                current_path=new_path,
                reasons=reasons,
            )
            continue
        logger.info(
            "current path: retiring the row a scan made at the moved file's destination",
            agent_id=record.agent_id,
            file_id=str(record.id),
            duplicate_file_id=str(row.id),
            current_path=new_path,
        )
        await delete_file_cascade(session, row.id)
        outcome.duplicates_retired += 1
    return outcome
