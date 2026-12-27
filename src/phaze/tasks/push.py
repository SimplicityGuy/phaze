"""SAQ task: push_file -- rsync-over-SSH push of a media file to the compute scratch dir.

The file-server agent (which owns the media mount) rsyncs a cloud-routed long file to the compute
agent's scratch directory over SSH-over-Tailscale, then reports success through a control-side
callback (the agent is Postgres-free, so the push -> process_file handoff goes via HTTP, NOT a
direct enqueue). The file-server initiates; the compute agent only receives (CLOUDPIPE-02).

This module MUST NOT import phaze.database, phaze.models.*, or sqlalchemy. Enforced by
tests/shared/core/test_task_split.py (D-25 import boundary). It carries ONLY stdlib (asyncio/subprocess/
pathlib/tempfile), phaze.config (AgentSettings narrowing), phaze.schemas (PushFilePayload),
phaze.services.media_path_resolve (stdlib-only NFC/NFD fallback, phaze-9pg11), and
references PhazeAgentClient via ctx["api_client"] at runtime.

Transport invariants (D-06/D-07):
- argv is a Python list spawned via ``asyncio.create_subprocess_exec`` -- NEVER a shell
  (no shell-injection surface; the remote path is the server UUID, never the untrusted filename).
- the SSH host key is PINNED: ``StrictHostKeyChecking=yes`` + a fixed ``UserKnownHostsFile``;
  ``BatchMode=yes`` makes ssh fail fast instead of hanging a worker slot on an auth prompt.
- atomicity comes for free from rsync's default temp-file-then-rename behavior -- we DO NOT use
  ``--inplace`` (which would let a reader see a half-written file). ``--partial-dir`` keeps a
  resumable partial out of the final-name space; ``--timeout`` bounds an I/O stall.
- ``-z``/``-c``/``-a`` are omitted: audio is already compressed, the app-level sha256 verify
  (``process_file``'s ``_verify_scratch_integrity``) covers integrity, and perms/owner preservation
  is irrelevant for ephemeral scratch.
- a missing rsync/ssh binary is a clear TERMINAL error -- the task NEVER falls back to local
  analysis (CLOUDROUTE-02 invariant).
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING, Any

from phaze.config import AgentSettings, get_settings
from phaze.runtime_config import effective_settings
from phaze.schemas.agent_tasks import PushFilePayload
from phaze.services.media_path_resolve import resolve_media_path


if TYPE_CHECKING:
    import uuid

    from phaze.services.agent_client import PhazeAgentClient


# Bound the rsync stderr snippet that crosses into an error message so a runaway rsync cannot ship
# a multi-megabyte string into the SAQ job error / logs (T-50-secret-leak DoS bound).
_STDERR_SNIPPET_MAX = 500

# The outer asyncio.wait_for bound sits ABOVE the rsync --timeout so rsync's own I/O-stall kill
# (exit 30) fires first on a stall; this outer layer is the belt-and-suspenders cap for the rare
# case rsync itself wedges without honoring --timeout (mirrors the process_file inner<outer pattern).
_OUTER_TIMEOUT_BUFFER_SEC = 30

# rsync's --timeout is an I/O-INACTIVITY timeout, not a total-transfer bound, and stays the primary
# stall kill. The outer cap is derived from the file size over a minimum-throughput floor, because a
# fixed cap kills a healthy multi-GB transfer over a home uplink mid-flight (phaze-2qpn). The floor is
# deliberately low (~8 Mbps) so a healthy transfer is never killed; a real stall trips --timeout first.
_MIN_PUSH_THROUGHPUT_BYTES_PER_SEC = 1_000_000

# WR-03: the SAQ job-net timeout a producer MUST stamp on a push_file enqueue sits strictly ABOVE the
# asyncio outer guard: a SAQ timeout cancels via CancelledError (not TimeoutError), and only the asyncio
# guard reaps the rsync child before the secret-shredding finally. Both are size-derived so they scale
# together. Producers run on the control plane, which cannot see the agent's push_timeout_sec, so the
# floor uses the default (600); raising PHAZE_PUSH_TIMEOUT_SEC past it is caught by _require_push_config.
_SAQ_JOB_TIMEOUT_MARGIN_SEC = 30


def push_transfer_budget_sec(file_size_bytes: int, *, io_stall_timeout_sec: int) -> int:
    """Total wall-clock budget for a HEALTHY push of ``file_size_bytes`` (the asyncio outer guard).

    Derived from the file size divided by a conservative minimum-throughput floor, never below the
    single-transfer I/O-stall timeout (so small files keep a ~630s cap). rsync's
    ``--timeout`` (I/O inactivity) remains the primary stall kill; this budget only bounds a genuine
    wedge. Scaling with size is what stops healthy long transfers from being killed (phaze-2qpn).
    """
    size_budget = int(max(0, file_size_bytes) / _MIN_PUSH_THROUGHPUT_BYTES_PER_SEC)
    return max(io_stall_timeout_sec, size_budget) + _OUTER_TIMEOUT_BUFFER_SEC


def push_file_saq_timeout_sec(file_size_bytes: int, *, io_stall_timeout_sec: int = 600) -> int:
    """SAQ job-net timeout a producer MUST stamp on a push_file enqueue, SCALED by file size (WR-03).

    Sits strictly above the size-derived asyncio outer guard by a fixed margin so a job-net
    cancellation never pre-empts the guard that reaps the rsync child.
    """
    return push_transfer_budget_sec(file_size_bytes, io_stall_timeout_sec=io_stall_timeout_sec) + _SAQ_JOB_TIMEOUT_MARGIN_SEC


# Small-file floor baseline, retained for the layering fail-fast check and for callers/tests that
# reference a nominal value. Size-scaled producers MUST call ``push_file_saq_timeout_sec(file_size)``.
PUSH_FILE_SAQ_TIMEOUT_SEC = push_file_saq_timeout_sec(0)

# SAQ retries for a push_file job: rsync's ``--partial`` resumes an interrupted transfer, so a killed
# push can re-drive from the partial instead of being permanently stranded (phaze-2qpn). Total attempts
# = retries + 1.
PUSH_FILE_SAQ_RETRIES = 2


def _agent_settings() -> AgentSettings:
    """Return the AgentSettings for this worker process (mirrors functions._agent_settings).

    ``push_file`` is registered ONLY on the agent worker (``PHAZE_ROLE=agent``), so
    ``effective_settings(get_settings())`` returns an :class:`AgentSettings`. The module-level ``settings`` singleton is
    ``ControlSettings``-typed and intentionally lacks the agent-only push_* fields, so we MUST
    resolve via ``effective_settings(get_settings())`` and narrow.
    """
    cfg = effective_settings(get_settings())
    if not isinstance(cfg, AgentSettings):  # pragma: no cover - defensive; worker always agent-role
        msg = f"push_file requires PHAZE_ROLE=agent; effective_settings(get_settings()) returned {type(cfg).__name__}"
        raise RuntimeError(msg)
    return cfg


def build_scratch_path(scratch_dir: str, file_id: uuid.UUID, file_type: str) -> str:
    """The single source of truth for a pushed file's compute-scratch path (phaze-l0ec0, Seam A6).

    ``push_file``'s rsync destination (this module's ``_build_rsync_argv``, below) and
    ``process_file``'s ``ProcessFilePayload.scratch_path`` (stamped by
    ``routers/agent_push.py``'s ``report_pushed`` handler when it enqueues ``process_file``) name
    the SAME landed file on the SAME compute scratch dir, one on the fileserver agent and one on
    the control plane (`docs/spikes/phaze-d2hgv.6-artifact-seam-inventory-2026-08-20.md` row A6).
    A format divergence between them (a trailing slash, a different join) does not corrupt data,
    since the sha256 verify still gates analysis, but shows as an endless silent push/mismatch
    re-push loop: a wrong-format ``scratch_path`` reads as "the pushed copy is missing".

    Both callers MUST derive the path from this function rather than re-deriving it locally.
    """
    return f"{scratch_dir}/{file_id}.{file_type}"


def _build_rsync_argv(
    cfg: AgentSettings,
    payload: PushFilePayload,
    *,
    key_path: str,
    known_hosts_path: str,
    source_path: str | None = None,
) -> list[str]:
    """Build the shell-free rsync argv for one push transfer (pure -- unit-testable, no I/O).

    The ``-e "ssh …"`` is a SINGLE argv element that rsync parses internally (it is NOT handed to a
    shell). The remote destination's path is ``build_scratch_path(...)`` -- the server-generated
    UUID, never the untrusted original filename (eliminates path-traversal / shell-metachar risk and
    makes the cleanup/janitor target deterministically computable from file_id). ``report_pushed``
    (``routers/agent_push.py``) MUST compute ``process_file``'s ``scratch_path`` with the SAME
    function so the two sides can never format-diverge (Seam A6).

    D-04 (MCOMP-03): the host + scratch dir + user come from the payload (``dest_host`` /
    ``dest_scratch_dir`` / ``dest_ssh_user``) so N compute agents each receive files at their OWN
    destination, resolved per file; ``cfg.push_ssh_host`` and ``cfg.cloud_scratch_dir`` are not
    read here. ``dest_ssh_user=None`` falls back to ``cfg.push_ssh_user``.

    ``source_path`` (phaze-9pg11): the rsync SOURCE operand. Defaults to ``payload.original_path``,
    but the real ``push_file`` call site passes
    the ``resolve_media_path``-resolved on-disk path instead, so a stored NFC path that no longer
    matches an NFD directory entry does not rsync a nonexistent source.
    """
    ssh_cmd = (
        f"ssh -i {key_path} -o StrictHostKeyChecking=yes "
        f"-o UserKnownHostsFile={known_hosts_path} -o BatchMode=yes "
        f"-o ConnectTimeout={cfg.push_connect_timeout_sec}"
    )
    ssh_user = payload.dest_ssh_user or cfg.push_ssh_user
    # Fail fast on a destination-less payload rather than build a broken `...@None:None/...` remote
    # spec: ComputeAgentBackend.dispatch and the /mismatch re-drive always stamp both, so a None here
    # is a producer bug.
    if payload.dest_host is None or payload.dest_scratch_dir is None:
        raise ValueError(f"push payload for {payload.file_id} is missing dest_host/dest_scratch_dir (destination-less push)")
    remote_dest = f"{ssh_user}@{payload.dest_host}:{build_scratch_path(payload.dest_scratch_dir, payload.file_id, payload.file_type)}"
    return [
        "rsync",
        "--partial-dir=.rsync-partial",  # resumable partial kept OUT of the final-name space
        f"--timeout={cfg.push_timeout_sec}",  # I/O-stall timeout -> rsync exit 30
        "-e",
        ssh_cmd,
        "--",  # argv terminator: no operand below can smuggle an rsync flag (#sec argv-injection)
        source_path if source_path is not None else payload.original_path,  # media-mount source (read by the fileserver)
        remote_dest,
    ]


def _require_push_config(cfg: AgentSettings) -> None:
    """Fail fast (clear terminal error) if the operator-provisioned push config is incomplete.

    D-04: the remote target travels per file on the payload (``dest_host`` / ``dest_scratch_dir``),
    so it is not required here. Required: the SSH secret material (``push_ssh_key`` +
    ``push_known_hosts``, D-03) and ``push_ssh_user`` (the ``dest_ssh_user=None`` fallback).
    ``cloud_scratch_dir`` is not required HERE, but the AgentSettings field must stay: the compute
    agent's own janitor (agent_worker.py) reads it.
    """
    # `not` (not `is None`) so an operator-set empty string (e.g.
    # PHAZE_PUSH_SSH_USER="") fails fast the same as a missing value -- an empty push_ssh_user would
    # otherwise fall through as the `dest_ssh_user or cfg.push_ssh_user` source and build a broken
    # "@host:..." remote spec.
    missing = [name for name in ("push_ssh_user", "push_ssh_key", "push_known_hosts") if not getattr(cfg, name)]
    if missing:
        msg = f"push_file missing required push config: {', '.join(missing)} (operator-provisioned)"
        raise RuntimeError(msg)
    # WR-03: the layering MUST stay inner(rsync) < outer(asyncio) < SAQ-net, otherwise a SAQ
    # CancelledError reaps the rsync child before the asyncio guard's secret-shredding finally runs.
    # PUSH_FILE_SAQ_TIMEOUT_SEC is derived on the control plane from the DEFAULT push_timeout_sec, so
    # raising PHAZE_PUSH_TIMEOUT_SEC on the agent alone would silently invert it and SAQ would cancel
    # healthy long transfers early. Fail loudly at the first push instead.
    outer_guard = cfg.push_timeout_sec + _OUTER_TIMEOUT_BUFFER_SEC
    if outer_guard >= PUSH_FILE_SAQ_TIMEOUT_SEC:
        msg = (
            f"push_file timeout layering inverted: rsync+asyncio outer guard ({cfg.push_timeout_sec}+"
            f"{_OUTER_TIMEOUT_BUFFER_SEC}={outer_guard}s) must be STRICTLY BELOW the control-side SAQ "
            f"net timeout PUSH_FILE_SAQ_TIMEOUT_SEC ({PUSH_FILE_SAQ_TIMEOUT_SEC}s). You raised "
            f"PHAZE_PUSH_TIMEOUT_SEC on the agent without raising the control-side margin — SAQ would "
            f"cancel healthy long transfers before the rsync child is reaped."
        )
        raise RuntimeError(msg)


async def push_file(ctx: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Rsync a cloud-routed file to the compute scratch dir, then report success/failure via HTTP.

    rc==0 -> ``api.report_pushed(file_id)`` (control flips the file to PUSHED and enqueues
    ``process_file`` against the scratch copy). rc!=0 -> RuntimeError (SAQ retry; ``--partial``
    resumes). Missing rsync/ssh binary -> clear terminal RuntimeError, NO local fallback. The SSH
    key + known_hosts SecretStr contents are materialized to private temp files (0600) for the
    duration of the transfer and shredded in ``finally`` -- their paths/contents are never logged
    (T-50-secret-leak).

    Every raise here (destination-less payload, missing push config, missing binary, a
    wedged/killed transfer, a non-zero rsync exit) is acked on the NON-retryable attempt
    (``ctx["job"].retryable`` False) with ``api.report_push_failed(file_id, detail)`` before
    re-raising, the same guard every sibling file-keyed task uses. Without the ack ``cloud_job``
    stays ``SUBMITTED`` forever with no reconciler (phaze-c53x). A retryable attempt reports
    NOTHING (the in-place SAQ retry + rsync ``--partial`` resume owns recovery); a SAQ job-net
    cancellation (``asyncio.CancelledError``) also reports nothing (SAQ owns whatever comes next).
    """
    payload = PushFilePayload.model_validate(kwargs)
    api: PhazeAgentClient = ctx["api_client"]
    try:
        cfg = _agent_settings()
        _require_push_config(cfg)

        # Materialize the file-mounted secrets (SecretStr CONTENTS) into a private temp dir so ssh -i /
        # UserKnownHostsFile have real paths to read. The dir is 0700 and the key file 0600 (ssh refuses
        # a world-readable identity); both are removed in finally.
        tmp_dir = Path(tempfile.mkdtemp(prefix="phaze-push-"))
        key_path = tmp_dir / "id_key"
        known_hosts_path = tmp_dir / "known_hosts"
        try:
            key_path.write_text(cfg.push_ssh_key.get_secret_value())  # type: ignore[union-attr]  # _require_push_config asserts not None
            key_path.chmod(0o600)
            known_hosts_path.write_text(cfg.push_known_hosts.get_secret_value())  # type: ignore[union-attr]
            known_hosts_path.chmod(0o600)

            # phaze-9pg11: `original_path` is stored NFC-normalized (the identity/dedup key);
            # resolve it against the real on-disk entry ONCE here and reuse the result for both
            # the size stat below and the rsync source operand -- an NFD-named file's stored path
            # otherwise never matches its own directory entry (permanent rsync source-not-found).
            source_path = await asyncio.to_thread(resolve_media_path, payload.original_path)

            argv = _build_rsync_argv(cfg, payload, key_path=str(key_path), known_hosts_path=str(known_hosts_path), source_path=source_path)

            # A failed stat falls back to 0, the small-file floor, so a missing size never shortens the
            # budget. Off-loaded because the media mount is typically NFS/SMB and an on-loop .stat()
            # would block the event loop, and the liveness heartbeat with it, for a whole stall
            # (phaze-2yjf). It MUST run BEFORE the subprocess spawn (phaze-piqai): there must be no await
            # between create_subprocess_exec and the guarded proc.communicate(), because a SAQ
            # cancellation landing on an await there skips the proc.kill()/proc.wait() reap and leaks a
            # running rsync child past the finally that shreds its SSH secrets.
            try:
                file_size = (await asyncio.to_thread(Path(source_path).stat)).st_size
            except OSError:
                file_size = 0
            outer_guard = push_transfer_budget_sec(file_size, io_stall_timeout_sec=cfg.push_timeout_sec)

            try:
                # Fixed list argv, no shell; remote path is the server UUID (T-50-injection): neither
                # ruff S603 nor bandit B603 flags create_subprocess_exec with a list argv.
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                # rsync (or ssh) is not installed/on PATH. TERMINAL -- surface clearly and NEVER fall
                # back to local analysis (CLOUDROUTE-02).
                missing = exc.filename or "rsync/ssh"
                msg = f"push_file: required binary {missing!r} not found; cannot push (no local fallback)"
                raise RuntimeError(msg) from exc

            try:
                _out, err = await asyncio.wait_for(proc.communicate(), timeout=outer_guard)
            except (TimeoutError, asyncio.CancelledError):
                # Outer-layer kill (rsync wedged past its own --timeout) OR a SAQ job-net cancellation
                # (CancelledError, NOT TimeoutError -- WR-03). Either way reap the child BEFORE the
                # ``finally`` shreds id_key/known_hosts, so no live ``ssh -i`` keeps reading secret files
                # we are about to delete and no rsync child is orphaned. ``--partial`` resumes on retry.
                proc.kill()
                await proc.wait()
                raise

            if proc.returncode != 0:
                snippet = err.decode(errors="replace")[:_STDERR_SNIPPET_MAX]
                msg = f"push_file: rsync exit {proc.returncode} for file_id={payload.file_id}: {snippet}"
                raise RuntimeError(msg)
        finally:
            # Shred the materialized secrets regardless of outcome.
            for secret_file in (key_path, known_hosts_path):
                secret_file.unlink(missing_ok=True)
            tmp_dir.rmdir()
    except asyncio.CancelledError:
        # A SAQ job-net cancellation (WR-03): the child was already reaped above (if the transfer was
        # in flight). SAQ owns the re-drive; no premature terminal report (mirrors upload_file_s3).
        raise
    except Exception as exc:
        # Report ONLY on the terminal attempt: a premature report would let a transient rsync/ssh blip
        # spill a file to local that the next attempt would have pushed (phaze-c53x).
        job = ctx.get("job")
        if job is not None and not job.retryable:
            # Best-effort: a failure delivering the FAILURE report must not mask the original error.
            with contextlib.suppress(Exception):
                await api.report_push_failed(payload.file_id, detail=str(exc)[:_STDERR_SNIPPET_MAX])
        raise

    # rc==0: the push landed atomically (rsync temp-then-rename). Hand off to control (D-08).
    await api.report_pushed(payload.file_id)
    return {"file_id": str(payload.file_id), "status": "pushed"}
