"""Filesystem engine for approved rename proposals.

This module owns the destructive half of execution: containment-safe destination
resolution, no-clobber claims, same- and cross-filesystem movement, bounded
streaming copies, hashes, commit markers, and crash/replay recovery.  It has no
SAQ, HTTP-client, reporting, or application-persistence dependency.  The
``phaze.tasks.execution`` task owns those concerns and hands the engine one
``FilesystemPrimitives`` object; a test overrides a primitive on that object.

The crash model is intentionally asymmetric.  A same-filesystem move is claimed
with a hard link before the source is removed.  A cross-filesystem move is copied
to a unique sibling, fsynced, published with the same no-clobber claim, marked for
the proposal, and only then removes the source.  Content identity alone never
authorizes deleting a source: replay also requires proposal-specific corroboration.

Sibling names (phaze-i2eqh).  The staging copy and the commit marker live in the
destination directory, so the destination filesystem's NAME_MAX bounds them too.
Both are built from fixed-length ids only (``SIDECAR_NAME_BYTES``): a name derived
from the destination would let a legal long destination publish its copy and then
fail to create its marker, so every replay refuses the copy as a foreign occupant.
The replay still recognises a marker written under the old, name-derived naming,
and ``check_destination_name_fits`` refuses a name the destination cannot hold
before anything is written.

Liveness (phaze-3me4j).  An execute job has no wall-clock bound, only a SAQ
heartbeat, so a multi-hour copy must keep touching its job while it works.  The
hash and copy loops run in worker threads and cannot await anything, so they only
count the bytes they handle (``report_io_progress``); ``offload_io`` waits for the
thread in slices and touches the job after each slice in which that count moved.
The touch therefore comes from the coroutine that also writes the job's metadata,
never concurrently with it, and a read that hangs stops the touches.
"""

from __future__ import annotations

import asyncio
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
import errno
import hashlib
import os
import shutil
import stat
import time
from typing import TYPE_CHECKING, BinaryIO, Literal, Protocol
import uuid

import structlog

from phaze.services.containment import resolve_contained_twin
from phaze.services.destination_validation import require_valid_destination


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator
    from pathlib import Path

    from phaze.schemas.agent_tasks import ExecuteBatchProposalItem


FailedAtStep = Literal["copy", "verify", "delete"]

COPY_CHUNK_BYTES = 16 * 1024 * 1024
COPY_TMP_SUFFIX = ".phaze-tmp"
COMMIT_MARKER_SUFFIX = ".phaze-committed"
# Hex digits of sha256(destination name) carried in the marker name, so the marker
# stays specific to the destination it certifies (as the old name-prefixed marker was)
# without its length depending on that name.
_MARKER_DEST_DIGEST_HEX = 16
# Byte length of the longest sibling name the engine creates beside a destination:
# ``<32 hex>.phaze-tmp`` (42) and ``<proposal uuid>.<16 hex>.phaze-committed`` (69).
SIDECAR_NAME_BYTES = max(32 + len(COPY_TMP_SUFFIX), 36 + 1 + _MARKER_DEST_DIGEST_HEX + len(COMMIT_MARKER_SUFFIX))

# Filesystems that cannot fsync a directory fd say so with one of these; any other
# errno is a real failure and propagates.
_DIR_FSYNC_UNSUPPORTED_ERRNOS = frozenset({errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP})

logger = structlog.get_logger(__name__)


class IoLiveness:
    """Progress-gated job touches for one execute job's file I/O (phaze-3me4j).

    ``progressed`` counts bytes hashed or copied plus proposals finished. ``maybe_touch`` calls
    ``touch`` only when that count moved since the last touch AND at least ``interval_sec`` has
    passed, so a progressing job touches about once per interval and a stuck one not at all.
    ``advance`` is called from worker threads; the only writer at any moment is the one thread
    doing the I/O, and a lost increment would only delay a touch.
    """

    def __init__(self, touch: Callable[[], Awaitable[None]], interval_sec: float) -> None:
        self.interval_sec = interval_sec
        self.progressed = 0
        self._touch = touch
        self._touched_at = 0
        self._last_touch = time.monotonic()

    def advance(self, units: int) -> None:
        self.progressed += units

    async def maybe_touch(self) -> None:
        if self.progressed == self._touched_at or time.monotonic() - self._last_touch < self.interval_sec:
            return
        self._touched_at = self.progressed
        self._last_touch = time.monotonic()
        await self._touch()

    async def offload[T](self, fn: Callable[..., T], *args: object) -> T:
        """Run ``fn`` in a thread, touching the job after each interval in which it made progress."""
        task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=self.interval_sec)
                if done:
                    return task.result()
                await self.maybe_touch()
        finally:
            # A cancelled job stops waiting; the thread itself runs on, as with a bare to_thread.
            task.cancel()


_IO_LIVENESS: ContextVar[IoLiveness | None] = ContextVar("phaze_execute_io_liveness", default=None)


@contextlib.contextmanager
def io_liveness(liveness: IoLiveness | None) -> Iterator[None]:
    """Route this context's offloaded I/O and its progress through ``liveness`` (``None``: plain threads)."""
    token = _IO_LIVENESS.set(liveness)
    try:
        yield
    finally:
        _IO_LIVENESS.reset(token)


def report_io_progress(units: int) -> None:
    """Count ``units`` bytes of hashing or copying; a no-op outside an execute job.

    Called from worker threads: ``asyncio.to_thread`` copies the caller's context, so the
    thread sees the job's ``IoLiveness``.
    """
    liveness = _IO_LIVENESS.get()
    if liveness is not None:
        liveness.advance(units)


async def offload_io[T](fn: Callable[..., T], *args: object) -> T:
    """``asyncio.to_thread`` that keeps an execute job's heartbeat while ``fn`` makes progress."""
    liveness = _IO_LIVENESS.get()
    if liveness is None:
        return await asyncio.to_thread(fn, *args)
    return await liveness.offload(fn, *args)


class _ProgressWriter:
    """A write-only file wrapper that counts each chunk ``shutil.copyfileobj`` writes (phaze-3me4j)."""

    def __init__(self, destination: BinaryIO) -> None:
        self._destination = destination

    def write(self, data: bytes) -> int:
        written = self._destination.write(data)
        report_io_progress(len(data))
        return written


class DestinationNameTooLongError(ValueError):
    """A destination path component exceeds the destination filesystem's NAME_MAX.

    Raised by the preflight before any directory, staging copy, link or marker is
    created, so the move fails at step ``copy`` with nothing written.
    """


@dataclass
class MoveStep:
    """Mutable failure-attribution state shared with the orchestration adapter."""

    current: FailedAtStep = "copy"
    published: bool = False
    """True once this attempt has put its own entry at the destination (a cross-filesystem copy is published there).

    A later failure (the post-publish re-verify, the marker, the source's unlink) leaves that entry behind, possibly not
    yet verified. The agent then never reads the failure as "the source is missing, look at the destination"
    (phaze-d3m3b): the file there is ours and may be incomplete. A same-filesystem move publishes by linking the
    source's own inode, which is complete by construction, so it does not set this.
    """


@dataclass(frozen=True)
class FilesystemMoveRequest:
    """Everything the filesystem engine needs for one proposal move."""

    item: ExecuteBatchProposalItem
    scan_roots: list[str]
    replay_corroborated: bool = False
    # phaze-3me4j: the caller hashed the source in THIS attempt, immediately before this call,
    # and it matched ``item.sha256_hash``. The engine then skips its own re-hash of the source,
    # a second full read that could only repeat the same answer. A replay passes False: the
    # source may have changed since the attempt that hashed it.
    source_verified: bool = False


@dataclass(frozen=True)
class FilesystemMoveResult:
    """A resolved destination plus whether this call committed the move."""

    proposed: Path
    committed_now: bool


class FilesystemPrimitives(Protocol):
    """Replaceable local-I/O primitives used by the engine."""

    def resolve_containment(self, candidate: str, roots: list[str]) -> tuple[Path, Path]: ...

    def hash_move_source(self, source: Path) -> str: ...

    def resolve_destination(
        self,
        item: ExecuteBatchProposalItem,
        original: Path,
        owning_root: Path,
        scan_roots: list[str],
    ) -> Path: ...

    def committed_copy_marker_path(self, proposed: Path, proposal_id: uuid.UUID) -> Path: ...

    def legacy_committed_copy_marker_path(self, proposed: Path, proposal_id: uuid.UUID) -> Path: ...

    def commit_marker_present(self, proposed: Path, proposal_id: uuid.UUID) -> bool: ...

    def remove_commit_markers(self, proposed: Path, proposal_id: uuid.UUID) -> None: ...

    def check_destination_name_fits(self, proposed: Path) -> None: ...

    def write_commit_marker(self, marker: Path, proposal_id: uuid.UUID) -> None: ...

    def same_filesystem(self, src: Path, dst_dir: Path) -> bool: ...

    def is_same_file(self, a: Path, b: Path) -> bool: ...

    def is_case_only_same_entry(self, original: Path, proposed: Path) -> bool: ...

    def destination_is_committed_copy(self, original: Path, proposed: Path, expected_hash: str | None) -> bool: ...

    async def verify_hash_or_raise(self, path: Path, expected_hash: str, *, label: str, suffix: str = "") -> None: ...

    def atomic_cross_fs_copy(self, src: Path, dst: Path) -> None: ...

    def atomic_same_fs_move(self, src: Path, dst: Path) -> None: ...

    @property
    def hash_file_for_offload(self) -> Callable[[Path], str]: ...

    @property
    def cross_fs_copy_for_offload(self) -> Callable[[Path, Path], None]: ...


class ExecutionFilesystemEngine(Protocol):
    """Consumer-facing capability for executing one approved filesystem move."""

    async def move(self, request: FilesystemMoveRequest, step: MoveStep) -> FilesystemMoveResult: ...


class LocalFilesystemPrimitives:
    """Concrete local-filesystem adapter used by ``LocalExecutionFilesystemEngine``."""

    def __init__(self) -> None:
        self._dir_fsync_unsupported: set[Path] = set()

    def resolve_containment(self, candidate: str, roots: list[str]) -> tuple[Path, Path]:
        # phaze-9pg11: `candidate` (FileRecord.current_path for a move SOURCE, or a proposed
        # destination) can be stored NFC-normalized (the identity/dedup key); resolve the SOURCE
        # case against the real on-disk entry -- an NFD-named file's stored path otherwise never
        # matches its own directory entry. A no-op for a destination path that legitimately does
        # not exist yet (no on-disk entry's NFC form matches it). phaze-2tei9: the twin is looked
        # up FIRST and containment is checked on IT, so the move touches only a checked path.
        return resolve_contained_twin(candidate, roots)

    def resolve_destination(
        self,
        item: ExecuteBatchProposalItem,
        original: Path,
        owning_root: Path,
        scan_roots: list[str],
    ) -> Path:
        """Check the proposed name and folder, then build and containment-check the absolute destination.

        phaze-vecbf: the controller refuses a destination that breaks a name or folder rule at edit,
        approval and dispatch; this re-check is the agent's own, before any file is touched. It
        matters most for ``proposed_path``: joined onto the owning root, an absolute folder replaces
        the root outright and a ``..`` part climbs out of it -- possibly into ANOTHER scan root, which
        the containment check below would accept. Raises
        :class:`~phaze.services.destination_validation.InvalidDestinationError` naming every rule.
        The byte budget is the one rule left out here: ``check_destination_name_fits`` measures each
        name against the NAME_MAX of the filesystem it will be created on, which is the real limit.
        """
        require_valid_destination(item.proposed_filename, item.proposed_path or None, original.name, name_bytes=False)
        dest_dir = (owning_root / item.proposed_path) if item.proposed_path else original.parent
        resolved, _ = self.resolve_containment(str(dest_dir / item.proposed_filename), scan_roots)
        return resolved

    def hash_move_source(self, source: Path) -> str:
        """Capture authoritative source identity with bounded, no-follow reads."""
        digest = hashlib.sha256()
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("move source is not a regular file")
            for chunk in iter(lambda: handle.read(COPY_CHUNK_BYTES), b""):
                digest.update(chunk)
                report_io_progress(len(chunk))
        return digest.hexdigest()

    def sha256_of_file(self, path: Path) -> str:
        """Hash a file without loading it into memory."""
        digest = hashlib.sha256()
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
                report_io_progress(len(chunk))
        return digest.hexdigest()

    def committed_copy_marker_path(self, proposed: Path, proposal_id: uuid.UUID) -> Path:
        """Return the per-proposal marker for a committed cross-filesystem copy.

        Fixed length (``SIDECAR_NAME_BYTES`` at most) whatever the destination name: the
        proposal id plus a digest of the destination name's on-disk bytes, so a marker
        still certifies one destination, never any file this proposal might occupy.
        """
        digest = hashlib.sha256(os.fsencode(proposed.name)).hexdigest()[:_MARKER_DEST_DIGEST_HEX]
        return proposed.with_name(f"{proposal_id}.{digest}{COMMIT_MARKER_SUFFIX}")

    def legacy_committed_copy_marker_path(self, proposed: Path, proposal_id: uuid.UUID) -> Path:
        """Return the marker name written before phaze-i2eqh: the destination name plus a suffix.

        Only ever read or removed, never written: a pre-deploy attempt that crashed between
        publish and source unlink left one, and its replay must still reclaim the copy.
        """
        return proposed.with_name(f"{proposed.name}{COMMIT_MARKER_SUFFIX}.{proposal_id}")

    def commit_marker_present(self, proposed: Path, proposal_id: uuid.UUID) -> bool:
        """Return whether this proposal's commit marker for ``proposed`` exists, under either naming."""
        # A legacy name longer than NAME_MAX cannot exist; ``Path.exists`` answers False for it.
        return (
            self.committed_copy_marker_path(proposed, proposal_id).exists() or self.legacy_committed_copy_marker_path(proposed, proposal_id).exists()
        )

    def remove_commit_markers(self, proposed: Path, proposal_id: uuid.UUID) -> None:
        """Remove this proposal's commit marker for ``proposed`` under either naming, if present."""
        for marker in (self.committed_copy_marker_path(proposed, proposal_id), self.legacy_committed_copy_marker_path(proposed, proposal_id)):
            try:
                marker.unlink(missing_ok=True)
            except OSError as exc:
                # The legacy name of a long destination is itself too long to exist.
                if exc.errno != errno.ENAMETOOLONG:
                    raise

    def name_max(self, directory: Path) -> int | None:
        """Return ``directory``'s filesystem NAME_MAX in bytes, or None when it does not say."""
        try:
            limit = os.pathconf(directory, "PC_NAME_MAX")
        except (OSError, ValueError):
            return None
        return limit if limit > 0 else None

    def check_destination_name_fits(self, proposed: Path) -> None:
        """Refuse a destination whose names the destination filesystem cannot hold.

        Every path component this move would create -- the not-yet-existing folders and
        the file name -- is measured in on-disk bytes against the NAME_MAX of the nearest
        existing ancestor, the filesystem they would be created on.  The fixed-length
        staging and marker names are checked too.  Nothing is written by this check.
        A filesystem that reports no NAME_MAX is not checked here.
        """
        anchor = proposed.parent
        created = [proposed.name]
        while not anchor.exists() and anchor != anchor.parent:
            created.append(anchor.name)
            anchor = anchor.parent
        limit = self.name_max(anchor)
        if limit is None:
            return
        for name in reversed(created):
            size = len(os.fsencode(name))
            if size > limit:
                shown = name if len(name) <= 48 else f"{name[:48]}…"
                msg = (
                    f"destination name too long: {size} bytes in {shown!r}, but the destination filesystem allows at most {limit} "
                    "bytes per name (NAME_MAX); nothing was written"
                )
                raise DestinationNameTooLongError(msg)
        if limit < SIDECAR_NAME_BYTES:
            msg = f"destination filesystem NAME_MAX is {limit} bytes, too short for phaze's {SIDECAR_NAME_BYTES}-byte staging names; nothing was written"
            raise DestinationNameTooLongError(msg)

    def fsync_directory(self, directory: Path) -> None:
        """Make the directory's entries (creates, links, unlinks) durable, where the filesystem can.

        Best-effort: a destination filesystem that cannot fsync a directory fd
        (reported by some network and FUSE mounts) must not turn every cross-fs
        move onto it into a failure.  It is logged once per directory, without
        the path, and the move proceeds without the directory fsync.
        """
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in _DIR_FSYNC_UNSUPPORTED_ERRNOS:
                raise
            if directory not in self._dir_fsync_unsupported:
                self._dir_fsync_unsupported.add(directory)
                logger.warning(
                    "directory fsync unsupported; continuing", path_role="destination_dir", errno=exc.errno, error=errno.errorcode.get(exc.errno)
                )
        finally:
            os.close(fd)

    def write_commit_marker(self, marker: Path, proposal_id: uuid.UUID) -> None:
        """Durably create the commit marker: its bytes, then its directory entry.

        phaze-ihje6: the marker exists to survive a crash between publish and
        source unlink, so returning from ``write`` is not enough -- a power loss
        can drop an un-fsynced file or directory entry.  The marker is a sibling
        of the published destination, so the directory fsync also makes the
        destination's own link durable, which ``atomic_cross_fs_copy`` does not.
        """
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        with os.fdopen(fd, "w") as handle:
            handle.write(str(proposal_id))
            handle.flush()
            os.fsync(handle.fileno())
        self.fsync_directory(marker.parent)

    def unique_tmp_path(self, dst: Path) -> Path:
        """Return a destination-sibling staging path unique to this attempt.

        Fixed length whatever ``dst`` is called (phaze-i2eqh): a fresh uuid only, so a
        destination name near NAME_MAX still has room for its staging copy.
        """
        return dst.with_name(f"{uuid.uuid4().hex}{COPY_TMP_SUFFIX}")

    def same_filesystem(self, src: Path, dst_dir: Path) -> bool:
        """Return whether source and destination directory share a device."""
        return src.stat().st_dev == dst_dir.stat().st_dev

    def is_same_file(self, a: Path, b: Path) -> bool:
        """Return whether two paths identify the same device and inode."""
        try:
            return os.path.samestat(a.stat(), b.stat())
        except OSError:
            return False

    def is_case_only_same_entry(self, original: Path, proposed: Path) -> bool:
        """Return whether paths differ only by case in the same directory."""
        return original.parent == proposed.parent and original.name != proposed.name and original.name.casefold() == proposed.name.casefold()

    def destination_is_committed_copy(self, original: Path, proposed: Path, expected_hash: str | None) -> bool:
        """Return whether the destination is byte-identical to the source."""
        proposed_hash = self.sha256_of_file(proposed)
        if expected_hash is not None:
            return proposed_hash == expected_hash
        return proposed_hash == self.sha256_of_file(original)

    def streamed_copy(self, src: Path, dst: Path) -> None:
        """Copy in bounded chunks to an exclusively created, fsynced destination."""
        with os.fdopen(os.open(src, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "wb") as destination:
                shutil.copyfileobj(source, _ProgressWriter(destination), length=COPY_CHUNK_BYTES)
                destination.flush()
                os.fsync(destination.fileno())
        shutil.copystat(src, dst)

    def claim_destination_by_link(self, src: Path, dst: Path) -> bool:
        """Atomically claim ``dst`` or fail, including when hard links are unsupported.

        A prior exists check cannot authorize an overwrite-capable rename: a
        competing entry can arrive before publication. Keep the source intact
        when this filesystem cannot provide the exclusive claim (phaze-pc0dr).
        """
        os.link(src, dst, follow_symlinks=False)
        return True

    def atomic_cross_fs_copy(self, src: Path, dst: Path) -> None:
        """Publish a bounded cross-filesystem copy atomically without clobbering."""
        tmp = self.unique_tmp_path(dst)
        try:
            self.streamed_copy(src, tmp)
            self.claim_destination_by_link(tmp, dst)
        finally:
            tmp.unlink(missing_ok=True)

    def atomic_same_fs_move(self, src: Path, dst: Path) -> None:
        """Move within a filesystem through an atomic no-clobber claim."""
        self.claim_destination_by_link(src, dst)
        src.unlink()

    @property
    def hash_file_for_offload(self) -> Callable[[Path], str]:
        return self.sha256_of_file

    @property
    def cross_fs_copy_for_offload(self) -> Callable[[Path, Path], None]:
        return self.atomic_cross_fs_copy

    async def verify_hash_or_raise(self, path: Path, expected_hash: str, *, label: str, suffix: str = "") -> None:
        """Verify a streaming hash off-loop and retain the established error copy."""
        actual = await offload_io(self.hash_file_for_offload, path)
        if actual != expected_hash:
            msg = f"sha256 mismatch for {label}: expected {expected_hash}, got {actual}{suffix}"
            raise ValueError(msg)


class LocalExecutionFilesystemEngine:
    """Local implementation of the filesystem-move capability."""

    def __init__(self, primitives: FilesystemPrimitives | None = None) -> None:
        self._primitives = primitives or LocalFilesystemPrimitives()

    async def move(self, request: FilesystemMoveRequest, step: MoveStep) -> FilesystemMoveResult:
        """Resolve, verify, and execute one move while preserving replay semantics."""
        item = request.item
        original, owning_root = self._primitives.resolve_containment(item.source_path, request.scan_roots)
        proposed = self._primitives.resolve_destination(item, original, owning_root, request.scan_roots)
        step.current = "copy"
        self._primitives.check_destination_name_fits(proposed)

        already_moved = self._check_replay_corroborated(original, proposed, item, request.replay_corroborated)
        if already_moved and item.sha256_hash is not None:
            step.current = "verify"
            await self._primitives.verify_hash_or_raise(
                proposed,
                item.sha256_hash,
                label=item.source_path,
                suffix=f" (already-moved replay check against {proposed})",
            )

        if already_moved:
            self._primitives.remove_commit_markers(proposed, item.proposal_id)
            return FilesystemMoveResult(proposed=proposed, committed_now=False)

        if item.sha256_hash is not None and not request.source_verified:
            step.current = "verify"
            await self._primitives.verify_hash_or_raise(original, item.sha256_hash, label=item.source_path)

        await self._apply_file_move(original, proposed, item, step)
        return FilesystemMoveResult(proposed=proposed, committed_now=True)

    def _check_replay_corroborated(
        self,
        original: Path,
        proposed: Path,
        item: ExecuteBatchProposalItem,
        moved_flag_present: bool,
    ) -> bool:
        if original.exists() or not proposed.exists():
            return False
        return moved_flag_present or self._primitives.commit_marker_present(proposed, item.proposal_id)

    async def _reclaim_or_refuse_existing_destination(
        self,
        original: Path,
        proposed: Path,
        item: ExecuteBatchProposalItem,
        step: MoveStep,
        *,
        same_fs: bool,
    ) -> None:
        # A marker under either naming corroborates: a pre-deploy attempt wrote the legacy one.
        if (
            not same_fs
            and self._primitives.commit_marker_present(proposed, item.proposal_id)
            and await offload_io(self._primitives.destination_is_committed_copy, original, proposed, item.sha256_hash)
        ):
            step.current = "delete"
            original.unlink()
            self._primitives.remove_commit_markers(proposed, item.proposal_id)
            return
        msg = f"destination already exists, refusing to overwrite: {proposed}"
        raise FileExistsError(msg)

    def _move_same_fs_entry(self, original: Path, proposed: Path, step: MoveStep) -> None:
        if original != proposed and not self._primitives.is_case_only_same_entry(original, proposed) and original.stat().st_nlink > 1:
            step.current = "delete"
            original.unlink()
        else:
            original.replace(proposed)

    async def _move_across_filesystem(
        self,
        original: Path,
        proposed: Path,
        item: ExecuteBatchProposalItem,
        step: MoveStep,
    ) -> None:
        await offload_io(self._primitives.cross_fs_copy_for_offload, original, proposed)
        step.published = True
        if item.sha256_hash is not None:
            step.current = "verify"
            await self._primitives.verify_hash_or_raise(
                proposed,
                item.sha256_hash,
                label=f"published destination {proposed}",
                suffix=" (post-publish re-verify)",
            )
        marker = self._primitives.committed_copy_marker_path(proposed, item.proposal_id)
        # Durability order (phaze-ihje6): copy bytes fsynced (streamed_copy) ->
        # publish link -> marker fsynced -> destination directory fsynced -> only
        # then unlink the source.  Source and destination are on DIFFERENT
        # filesystems with independent journals, so nothing else orders the
        # source unlink after the destination entry: without the directory
        # fsync a power loss can keep the unlink and lose the published file.
        # A durable marker is what lets the replay reclaim the destination
        # instead of refusing it as a foreign occupant.
        # The directory fsync is best-effort on mounts that cannot fsync a
        # directory fd (see fsync_directory); the file fsync is mandatory.
        await offload_io(self._primitives.write_commit_marker, marker, item.proposal_id)
        step.current = "delete"
        original.unlink()
        marker.unlink(missing_ok=True)

    async def _apply_file_move(
        self,
        original: Path,
        proposed: Path,
        item: ExecuteBatchProposalItem,
        step: MoveStep,
    ) -> None:
        step.current = "copy"
        proposed.parent.mkdir(parents=True, exist_ok=True)
        same_fs = self._primitives.same_filesystem(original, proposed.parent)
        if proposed.exists() and not self._primitives.is_same_file(original, proposed):
            await self._reclaim_or_refuse_existing_destination(original, proposed, item, step, same_fs=same_fs)
        elif same_fs:
            if self._primitives.is_same_file(original, proposed):
                self._move_same_fs_entry(original, proposed, step)
            else:
                self._primitives.atomic_same_fs_move(original, proposed)
        else:
            await self._move_across_filesystem(original, proposed, item, step)
