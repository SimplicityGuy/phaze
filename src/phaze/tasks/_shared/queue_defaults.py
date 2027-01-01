"""Shared SAQ `before_enqueue` hook -- applies project-wide Job defaults.

SAQ's ``Worker.__init__`` does **not** accept ``timeout``, ``retries``, or
``keep_result``: passing them through a ``saq <module>.settings`` dict makes the
worker fail to start with ``TypeError``. They are per-Job settings (defaults: 10s
timeout, 1 retry, 600s ttl), so the project's policy (longer timeouts and a larger
retry budget than SAQ ships with) is applied here, as a ``before_enqueue`` callback
on each Queue: :func:`apply_project_job_defaults` reads the role's
``worker_job_timeout`` / ``worker_max_retries`` / ``worker_keep_result`` from
:func:`phaze.config.get_settings` and applies them to every Job whose attribute is
still at its SAQ default.

The "still at its SAQ default" check is necessary because enqueue call sites
(e.g., :mod:`phaze.tasks.execution`) deliberately override per-job settings
for specific batches -- we MUST NOT clobber those overrides.

Both :class:`ControlSettings` and :class:`AgentSettings` expose the three knobs
on the shared :class:`BaseSettings` base, so the hook works for both roles
without further dispatch.

Per-function job policy (phaze-plpnf)
-------------------------------------
The generic fill cannot know that ONE function has its own policy. Recovery's ledger replay
(:func:`phaze.tasks.reenqueue._replay_row`) replays a ``scheduling_ledger`` row's STORED
``timeout``/``retries``, but those columns are nullable; a row carrying NULL replays with
neither kwarg, the generic fill lands on the ROLE default (600s / 4 retries), and a long
``process_file`` analysis burns its whole retry budget at a fraction of the bound it needs and
goes terminal ``ANALYSIS_FAILED``. So after the generic fill, a function in
:data:`_FUNCTION_JOB_POLICY` has its ``timeout`` PINNED to the policy value and its ``retries``
capped to the policy's maximum (each retry can run a full analysis, so extra retries are not
"safer", they are extra hours), whatever the producer or replay path. On the sole
``process_file`` producer, which already emits that policy, this is a no-op.

``execute_approved_batch`` (phaze-3me4j) is in both tables: ``timeout=0`` plus a fixed silence
``heartbeat`` (``constants.EXECUTE_JOB_HEARTBEAT_SEC``), retries at the role default. Its
producer passes no bounds, so this hook is the only place the policy is set, for a fresh
dispatch and a ledger replay alike. Since phaze-d3m3b it also has a third table,
:data:`_FUNCTION_RETRY_DELAY_POLICY`: a fixed ``retry_delay``
(``constants.EXECUTE_JOB_RETRY_DELAY_SEC``), so a short controller outage no longer uses up every
retry in the same few seconds.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from phaze import config as _config, runtime_config as _runtime_config
from phaze.constants import EXECUTE_JOB_HEARTBEAT_SEC, EXECUTE_JOB_RETRY_DELAY_SEC


if TYPE_CHECKING:
    from saq import Job


logger = structlog.get_logger(__name__)


# SAQ Job dataclass defaults -- pinned here so the "still at default"
# predicate is explicit and grep-able. If SAQ bumps these, this module is the
# single source of truth that needs updating.
_SAQ_DEFAULT_TIMEOUT = 10
_SAQ_DEFAULT_RETRIES = 1
_SAQ_DEFAULT_TTL = 600

# phaze-plpnf: per-function policy -- ``{function: (timeout, max_retries)}``.
# Enforced AFTER the generic "still at SAQ default" fill above, unconditionally on every
# enqueue of that function (independent of producer/replay path). ``timeout`` is PINNED
# exactly; ``retries`` is capped to at most the value. Grep-able single source of truth --
# add a new pinned-policy function here, never as a one-off clobber-guard scattered at a
# call site.
#
# ``timeout`` is a PIN, never a FLOOR (phaze-w55w1): ``process_file``'s policy is ``timeout=0``
# -- SAQ's "disabled" -- and ``0`` is below every value a floor could raise from, so a floor
# would leave a replayed job on the 600s role default (a long analysis dying at a fraction of the
# bound it needs). A function listed here has ONE timeout policy, not a minimum.
#
# A ``max_retries`` of ``None`` pins the timeout only and leaves the retry budget to the generic
# fill above (or to the producer).
_FUNCTION_JOB_POLICY: dict[str, tuple[int, int | None]] = {
    # analyze: phaze.services.analysis_enqueue.enqueue_process_file pins timeout=0/retries=2
    # (no wall-clock net -- exhaustive analysis runs for hours by design,
    # ``docs/design/0007-windowed-analysis.md`` §7 -- plus the
    # locked 1-2 retry band that kills long-file re-analysis churn).
    "process_file": (0, 2),
    # phaze-3me4j: one job moves a chunk of up to 500 files and reads each in full at least once,
    # so the 600 s role default caps a chunk at ~45 GB at 150 MB/s while a chunk of concert sets is
    # hundreds of GB. No wall clock fits, so none is set: liveness is the progress-touched
    # heartbeat below. The producer (``execution_dispatch_protocol``) passes no bounds.
    "execute_approved_batch": (0, None),
}

# Functions whose ``heartbeat`` this hook must also pin, and from which setting.
#
# ``heartbeat`` is pinned here and not left to the producer alone because ``timeout=0`` makes it
# the ONLY liveness signal SAQ has: ``Job.stuck`` is
# ``(timeout and ...) or (heartbeat and ...)``, so a ``process_file`` row carrying 0 for BOTH is
# permanently un-stuck -- invisible to SAQ's sweep, excluded from both key reapers (they skip
# ``timeout: 0`` rows by design), and forever "in_flight" to
# ``classify_process_file_collision``. One worker crash would then hold that file's
# deterministic key until a human noticed.
#
# That is not hypothetical: ``reenqueue._replay_row`` replays a ``scheduling_ledger`` row's
# STORED bounds, the ledger captures ``timeout``/``retries`` and NOT ``heartbeat``, so every
# recovery replay reaches this hook with ``heartbeat`` unset. Pinning it here -- the one
# chokepoint every producer and every replay path passes through -- is what makes a replayed
# job as supervised as a fresh one.
#
# A value is either the name of a live runtime-config setting or a fixed number of seconds.
_FUNCTION_HEARTBEAT_POLICY: dict[str, str | int] = {
    "process_file": "analysis_job_heartbeat_sec",
    # phaze-3me4j: the same un-sweepable-row hazard holds for a timeout=0 execute job, and an
    # execute row replayed from the ledger also arrives here with no heartbeat.
    "execute_approved_batch": EXECUTE_JOB_HEARTBEAT_SEC,
}

# phaze-d3m3b: functions whose ``retry_delay`` this hook pins (seconds; ``retry_backoff`` is forced off, see
# ``constants.EXECUTE_JOB_RETRY_DELAY_SEC`` for why a fixed delay). Pinned, not filled-if-absent, for the reason the
# heartbeat is: the ``scheduling_ledger`` does not capture it, so a replayed row arrives without one.
_FUNCTION_RETRY_DELAY_POLICY: dict[str, int] = {
    "execute_approved_batch": EXECUTE_JOB_RETRY_DELAY_SEC,
}


async def apply_project_job_defaults(job: Job) -> None:
    """SAQ ``before_enqueue`` hook -- apply Phaze's policy defaults to ``job``.

    Reads :func:`phaze.config.get_settings` for the running role's policy values
    (``worker_job_timeout``, ``worker_max_retries``, ``worker_keep_result``) and
    overrides the job's ``timeout`` / ``retries`` / ``ttl`` ONLY when the job
    still carries the SAQ default. Call sites that pass explicit values to
    :func:`saq.Queue.enqueue` are left alone.

    Then enforces :data:`_FUNCTION_JOB_POLICY` and :data:`_FUNCTION_HEARTBEAT_POLICY`
    for any function listed there (phaze-plpnf, phaze-w55w1): ``job.timeout`` and
    ``job.heartbeat`` are PINNED to the policy values and ``job.retries`` is capped
    to at most the policy maximum, UNCONDITIONALLY -- this step does not care whether
    the generic fill above just ran or the job already carried an explicit policy.
    That makes it the single chokepoint guaranteeing ``process_file`` runs under its
    current policy (``timeout=0`` + a derived progress ``heartbeat``, ``retries=2``)
    no matter which producer or replay path enqueued it -- including a recovery replay
    of a ``scheduling_ledger`` row with NULL captured bounds, or one carrying an old
    7200s wall clock that must NOT be honoured.

    SAQ awaits the callback before persisting the job to the ``PostgresQueue`` broker,
    so attribute mutations here are seen by the worker that later dequeues the job.
    """
    # Resolve via the `phaze.config` module attribute (not a local import) so
    # tests can monkeypatch `phaze.config.get_settings` and see the override.
    cfg = _runtime_config.effective_settings(_config.get_settings())

    if job.timeout == _SAQ_DEFAULT_TIMEOUT:
        job.timeout = cfg.worker_job_timeout
    if job.retries == _SAQ_DEFAULT_RETRIES:
        job.retries = cfg.worker_max_retries
    if job.ttl == _SAQ_DEFAULT_TTL:
        job.ttl = cfg.worker_keep_result

    policy = _FUNCTION_JOB_POLICY.get(job.function)
    if policy is not None:
        pinned_timeout, max_retries = policy
        job.timeout = pinned_timeout
        if max_retries is not None and job.retries > max_retries:
            job.retries = max_retries

    heartbeat_field = _FUNCTION_HEARTBEAT_POLICY.get(job.function)
    if isinstance(heartbeat_field, int):
        job.heartbeat = heartbeat_field
    elif heartbeat_field is not None:
        # Pinned, not filled-if-absent: a replayed row can carry a STALE heartbeat from an older
        # deployment's configuration just as easily as none at all, and both must land on the
        # current policy. See _FUNCTION_HEARTBEAT_POLICY for why an unpinned heartbeat on a
        # timeout=0 job is a permanently un-sweepable row.
        #
        # Read from the LIVE runtime-config snapshot, not the start-time `cfg` (phaze-mvq8z.21):
        # the deadline is derived from `analysis_stall_timeout_sec`, which is hot-reloadable, so a
        # start-time read would leave it below the watchdog after a live raise. The agent re-stamps
        # it at dispatch from ITS snapshot (`tasks/functions.py`), which is the value that binds.
        job.heartbeat = getattr(_runtime_config.current(), heartbeat_field)

    retry_delay = _FUNCTION_RETRY_DELAY_POLICY.get(job.function)
    if retry_delay is not None:
        job.retry_delay = float(retry_delay)
        job.retry_backoff = False


__all__ = ["apply_project_job_defaults"]
