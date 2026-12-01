"""Narrow every-minute in-flight K8s reconcile cron (Phase 54, Plan 06 -- KSUBMIT-02..06, D-01..D-08).

THE SAFETY NET THAT OWNS THE KUEUE JOB LIFECYCLE. ``submit_cloud_job`` (Plan 05) does ONE fast kube
POST and returns; the one-shot pod runs the analysis and PUTs its result back through the existing
``/api/internal/agent/analysis/{file_id}`` callback -- which is the SOLE authoritative result writer
(KSUBMIT-03). This cron NEVER writes an analysis result. It is a cron-only POLL (D-01): every tick it
re-reads the in-flight Jobs/Workloads; there is NO live kube watch stream.

Iteration source (D-02): ``SELECT cloud_job WHERE status IN (SUBMITTED, RUNNING)`` -- the durable
``cloud_job`` sidecar is the in-flight registry, NOT a kube watch and NOT ``recover_orphaned_work``.
For each row it reads the Job (succeeded/failed -- the most direct terminal signal) and, when the Job
is not yet terminal, the paired Kueue Workload (admission state: Pending vs Inadmissible vs Evicted vs
Admitted) and maps the ``(type, status, reason)`` condition tuples to an outcome (RESEARCH
§Status->Outcome Mapping).

The load-bearing correctness property is the delete-after-record ordering (D-04): on a terminal
outcome phaze records the result in the DB and COMMITS *before* it deletes the Job, so the status read
can never lose to GC -- ``ttlSecondsAfterFinished`` (900s) is only the never-reconciled backstop. On a
no-callback terminal (Failed/Evicted) it also deletes the staged S3 object (D-05); the success path
does NOT (the callback already deleted it inline). A no-callback terminal under the cap re-drives a
fresh ``submit_cloud_job`` (D-08); at the cap the cloud_job sidecar is re-stamped ``status='awaiting'`` via
the single spill-mode writer (``hold_awaiting_cloud``, D-04/D-12) with NO ``FileRecord.state`` write, so the
next drain tick routes it to the local safety net (``attempts >= cap``) rather than hard-failing.
Inadmissible (operator misconfig) holds indefinitely + alerts and NEVER consumes
the cap (D-06/D-07); healthy Pending is silent.

phaze-32wz: the re-drive (D-08) only ENQUEUES the fresh ``submit_cloud_job`` -- it does not (cannot)
confirm the re-submitted Job exists in the same transaction, since the actual kube POST runs later on
the controller queue. The row's state model explicitly distinguishes three things a ``None`` Job read
can mean, rather than collapsing them: **pending confirmation** (a resubmit was just enqueued and
hasn't run yet -- recorded by clearing ``kueue_workload``, held quietly with NO attempt charged),
**confirmed vanished** (pending confirmation that outlived the pending-submit bound with still no Job --
NOW a genuine no-callback terminal), and **terminal** (a real Failed/Evicted signal from the Job or
Workload itself). Only "confirmed vanished" and "terminal" burn a re-drive attempt.

phaze-1q4g -- A NODE-LOSS RE-DRIVE IS BOUNDED, NOT FREE. ``cloud_job.attempts`` is the file's ANALYZE
retry budget; a re-drive taken because the pod died WITH ITS NODE does not charge it (an
infrastructure fault is not the file's fault). "Not charged" had silently become "NOT BOUNDED": one
pathological file produced EIGHT pods over five days against a cap of three, taking the burst node
down on every one (spike ``phaze-wcrb`` §5). That path now spends its OWN counter,
``cloud_job.node_loss_redrives``, against its OWN (tightest) ceiling ``cloud_node_loss_max_redrives``
-- so the cases stay distinguishable on the row itself, and the total pods one row can ever produce
is ``1 + cloud_submit_max_attempts + cloud_node_loss_max_redrives``. At the node-loss ceiling the row
takes the SAME terminal as the attempts cap (spill to ``'awaiting'`` with ``attempts=cap``): out of
IN_FLIGHT, cloud-ineligible, drain-owned, routed to the local safety net -- never left SUBMITTED or
RUNNING, which is the shape that strands. The other half of the same defect is in
``kube_staging.build_job_manifest``: ``backoffLimit: 0`` bounds *counted failures*, not *pod
creations*, so the default ``podReplacementPolicy: TerminatingOrFailed`` was free to mint replacement
pods for a pod stuck Terminating on a dead node -- a re-drive phaze never made and could not count.
``podReplacementPolicy: Failed`` closes it.

AUDIT (phaze-1q4g acceptance -- can any OTHER branch re-drive without charging a budget?). Every
re-drive path in the system was walked; findings, including the negatives:

* ``_reconcile_one`` phantom-row hold (``kueue_workload IS NULL``, fresh) -- holds WITHOUT charging,
  by design, but creates NO pod and cannot loop: it is bounded by
  :data:`PENDING_SUBMIT_CONFIRMATION_SECONDS`, after which it terminalizes through the charged path.
  NOT a bypass.
* ``_handle_no_callback_terminal`` still-terminating deferral -- returns with NO budget charged and NO
  pod created; the next tick re-decides. NOT a bypass. (phaze-mwbz3: it DOES stash the classified
  node-loss verdict, if any, onto ``cloud_job.node_loss_pending`` so the eventual re-drive still spends
  the right counter -- that write is a durable RECORD of the verdict, not a charge against either
  budget.)
* ``Inadmissible`` hold (D-06/D-07) -- deliberately never consumes the cap, and deliberately creates
  no pod: it holds one Job that is not admitting. NOT a bypass.
* ``KueueBackend._reap_stranded_staging`` -- charges ``min(attempts + 1, cap)``. Bounded.
* ``submit_cloud_job`` SAQ retries -- idempotent (deterministic Job name + 409->refresh + a CAS'd
  upsert), so N retries converge on ONE Job. Not a pod multiplier.
* **A REAL SECOND BYPASS, found here and FIXED by phaze-2mwyo (migration 055).** ``attempts`` lived only
  on the ``cloud_job`` row, and ``routers/agent_analysis``'s D-14 reaper DELETES that row
  (``DELETE FROM cloud_job WHERE file_id = ... AND status = 'awaiting'``) on BOTH analyze-terminal
  seams -- the analysis-result PUT and the analysis-failure POST. A file that spent its cloud budget,
  spilled to local, and then failed locally therefore lost its entire attempt history: a later
  re-analysis of the same file started a FRESH chain with ``attempts = 0``, and the ceiling this bead
  bounds reset with it. That is consistent with the production evidence -- ``713a368e``'s eight pods
  are two chains of four, 07-24..07-25 and 07-29, with a four-day gap between them, while the other
  three files show exactly one chain of four each. Fixing it was NOT a one-line WHERE-clause change:
  the reaper exists to stop ``ix_cloud_job_awaiting`` scanning a monotonically growing dead set at
  200K rows, and simply retaining budget-spent rows recreates the phaze-9sqa head-of-line poison the
  drain was paginated to walk past. So the reaper is UNCHANGED and the budget moved instead: the
  ``cloud_budget`` table (``models/cloud_budget.py``) is a durable per-file ledger the reaper has no
  reason to touch, folded exactly once per chain by ``hold_awaiting_cloud`` -- including the at-ceiling
  spill below -- and read by ``select_backend`` alongside this row's ``attempts``. This file's ceiling
  still bounds ONE chain; that ledger bounds how many chains there may be.

phaze-202e -- NO WALL CLOCK MAY KILL A RUN. There is no ``activeDeadlineSeconds`` on the Job by
default and no age-based terminal for a Job-backed row anywhere in this file. A wedged row is found by
POD STATE (:func:`_pod_wedge_reason` -> ``kube_staging.classify_job_pods``): a fatal container waiting
reason, scheduling that has failed past a probe, or an un-suspended Job with no pod at all. A pod that
is Running is NEVER terminalized, at any age. The one surviving age rule bounds SUBMIT machinery, not
work: a row with no ``kueue_workload`` has no pod anywhere, so
:data:`PENDING_SUBMIT_CONFIRMATION_SECONDS` can only reclaim bookkeeping, never kill an analyze. This
reverses phaze-1b39's deadline-and-slack design, which killed every 2-6 h concert-set analyze at
exactly 3h and burned each file's whole cloud attempt budget (incident 2026-07-28); the wedged-pod
protection 1b39 wanted is preserved, the collateral damage is not.

phaze-d28sn -- A CHARGED RE-DRIVE WAITS OUT A BACKOFF, HOLDING ITS SLOT. The re-drive used to enqueue its
fresh submit in the same tick that saw the failure, so a file spent one submit and three re-drives in
about three minutes and any fault longer than that exhausted every in-flight file (spike
``phaze-79mu7``). A re-drive that charges ``attempts`` or ``node_loss_redrives`` now deletes the failed
Job, charges the counter and stamps ``cloud_job.redrive_after`` = ``last_failed_at`` + the
``cloud_redrive_backoff_sec`` entry for that re-drive (default 2 / 10 / 30 min), and enqueues nothing;
:func:`_reconcile_backoff` enqueues it on the first tick past that instant. The wait is not an attempt:
the counter moved once, for the failure, and a waiting tick writes nothing.

HOLD, NOT RELEASE (implementer's decision). The waiting row stays SUBMITTED, so it keeps its burst-lane
slot and its staged object. Releasing it to ``'awaiting'`` would free the slot for another file, but it
would delete and later re-upload the staged object on every re-drive, hand the row to the drain, whose
``cloud_spill_to_local_after_seconds`` clock could spill it to local mid-wait, and make reconcile
claim slots back, which it never does today (``KueueBackend.reconcile``'s reconcile-only-decrements
proof). During the lane-wide fault the backoff exists for, an idle slot costs nothing: a new file
dispatched into it would fail the same way. The price is that one file failing on its own merits
idles one slot for 42 min at the default schedule over its whole chain.

The uncharged re-drive (``EXIT_CONTROL_PLANE_UNREACHABLE``, phaze-j0ixx) does not wait: it charges
nothing, and the backend breaker bounds it -- a second unreachable exit on the row, or three distinct
files, holds the backend. Backing it off as well would only delay that trip.

CONTROL-ONLY: needs PostgreSQL (``ctx["async_session"]``) + the controller queue (``ctx["queue"]``) for
the re-drive enqueue, and the kube surface via ``kube_staging`` -- exactly like ``stage_cloud_window`` /
``recover_orphaned_work``. Register ONLY in ``phaze.tasks.controller`` (``tests/shared/core/test_task_split.py``
enforces the agent worker stays free of it). FastAPI-free: imports neither ``fastapi`` nor
``phaze.routers``. DO NOT re-add a general auto-advance / ``recover_orphaned_work`` cron here -- this is
narrow, in-flight K8s reconcile ONLY (mirror the ``controller.py`` cron-scope guard comments).
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import kr8s
from sqlalchemy import select
import structlog

from phaze.config import get_settings
from phaze.models.cloud_job import CloudJob, CloudJobStatus, CloudPhase
from phaze.models.file import FileRecord
from phaze.runtime_config import effective_settings
from phaze.services import backend_breaker, kube_staging, s3_staging
from phaze.tasks.cloud_reconcile_observation import (
    NO_POD_PROBE_SECONDS as _NO_POD_PROBE_SECONDS,
    PENDING_SUBMIT_CONFIRMATION_SECONDS as _PENDING_SUBMIT_CONFIRMATION_SECONDS,
    JobDisposition,
    PendingConfirmationDisposition,
    TerminalFailure,
    Wedge,
    WorkloadDisposition,
    classify_job,
    classify_pending_confirmation,
    classify_workload,
    condition_true as _observe_condition_true,
    job_counter as _observe_job_counter,
    job_has_true_condition as _observe_job_has_true_condition,
    observe_analysis_completed,
    observe_job_gone,
    observe_pod_wedge_reason,
    observe_terminal_failure,
    observe_terminal_node_loss_reason,
    quota_hold_reason as _observe_quota_hold_reason,
    row_age_seconds as _observe_row_age_seconds,
    workload_condition as _observe_workload_condition,
)
from phaze.tasks.submit_cloud_job import submit_cloud_job_key


if TYPE_CHECKING:
    from collections.abc import Sequence
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.config import ControlSettings
    from phaze.config_backends import KubeConfig


logger = structlog.get_logger(__name__)

# Compatibility exports: tests and downstream diagnostics import these constants from the controller
# facade even though their ownership now lives with observation/classification.
NO_POD_PROBE_SECONDS = _NO_POD_PROBE_SECONDS
PENDING_SUBMIT_CONFIRMATION_SECONDS = _PENDING_SUBMIT_CONFIRMATION_SECONDS

# phaze-1xngw: the explicit ``cloud_job.last_failure_reason`` markers for a no-callback terminal with
# no pod to read an exit status from. Each names WHICH branch saw no pod, so the row says why its
# ``last_exit_code`` is NULL rather than leaving the two columns silently empty.
FAILURE_JOB_VANISHED = "job_vanished"  # the Job 404'd before reconcile read it (TTL GC, external delete)
FAILURE_PENDING_CONFIRMATION_EXPIRED = "pending_confirmation_expired"  # no Job was ever stamped within the bound
FAILURE_POD_NOT_FOUND = "pod_not_found"  # the Job read Failed/Evicted but listed no pod

# phaze-j0ixx: the ``budget`` label of a re-drive that charges NEITHER counter -- a pod that exited
# ``EXIT_CONTROL_PLANE_UNREACHABLE`` failed because the control plane could not be reached, not because of
# its file. What bounds it instead is the backend breaker (``services/backend_breaker.py``).
BUDGET_UNCHARGED = "uncharged_control_plane_unreachable"


def redrive_backoff_seconds(schedule: Sequence[int], redrive_number: int) -> int:
    """Seconds to wait before the ``redrive_number``-th charged re-drive (1-based); the last entry repeats (phaze-d28sn).

    ``redrive_number`` is the value the charged counter takes on this re-drive, so each budget walks the
    schedule from its own start: a node-loss re-drive after two ordinary ones waits the FIRST entry.
    """
    if not schedule or redrive_number < 1:
        return 0
    return schedule[min(redrive_number, len(schedule)) - 1]


@dataclass(frozen=True, slots=True)
class _RowReconcile:
    """The per-row reconcile unit's shared environment (phaze-bk9el.8, primitive_obsession).

    ``ctx``, ``session``, ``cloud_job``, ``cap``, ``tally`` and ``kube`` travelled together, unchanged,
    through nearly every helper below -- CodeScene's 11 primitive_obsession findings in this file were
    almost entirely this one recurring group. Bundling it names the concept it always was: "this row's
    reconcile execution context". A helper that does not need one of the fields simply does not read
    it -- that is cheaper than re-deriving the six-parameter list per call site, and matches the ``ctx``
    dict pattern already used everywhere else in ``phaze.tasks``.

    Deliberately NOT folded in: ``name`` (the row's current Job name -- cleared mid-reconcile by a
    re-drive), ``job`` / ``workload`` (read fresh, per tick, from the kube seam), and
    ``node_loss_reason`` / ``probe_node_loss`` (classification results, not environment). Each of those
    varies within a single row's reconcile, so folding them in would blur "the environment this call
    runs in" with "what this particular call computed" -- the distinction the bead's AC 3 draws between
    parameters that model one concept and ones that do not.
    """

    ctx: dict[str, Any]
    session: AsyncSession
    cloud_job: CloudJob
    cap: int
    tally: dict[str, int]
    kube: KubeConfig


async def _terminal_node_loss_reason(name: str, kube: KubeConfig) -> str | None:
    """Return a node-loss reason when the Job's own pods say the NODE took them, else None (phaze-1q4g).

    The Job-terminal branches (a Job reading Failed, a Workload reading Evicted) know only THAT the
    work ended, never WHY -- with ``backoffLimit: 0`` a pod disrupted by its node reads exactly like a
    pod whose analysis crashed. This asks the pods, which do carry the distinction
    (``status.reason=NodeShutdown/NodeLost/...`` or a ``DisruptionTarget`` condition).

    One extra list call, on the TERMINAL path only (never on the healthy per-tick read), and it MUST
    NOT raise: a classification is a refinement of a terminal the caller has ALREADY decided on, so
    letting a kube hiccup escape would abort that terminal, hand the row to the per-row rollback guard,
    and leave it in-flight holding a burst-lane slot -- trading a bounded retry for a wedged row.
    ``contextlib.suppress`` therefore degrades any failure to None, i.e. "cannot prove node loss" ->
    charge the ordinary attempt budget, which is exactly the pre-phaze-1q4g behaviour. Being wrong in
    that direction costs one retry; being wrong the other way would hand a node-killing file the looser
    of the two budgets, which is the whole defect this bead closes.
    """
    return await observe_terminal_node_loss_reason(name, kube)


async def _terminal_failure(name: str, kube: KubeConfig) -> TerminalFailure | None:
    """Return the Job's terminated pod exit code + reason, or None when no pod is readable (phaze-1xngw).

    The Job is deleted on every re-drive and spill, so this read -- taken BEFORE that delete -- is the
    only chance to keep the pod's exit status (spike phaze-79mu7). Like :func:`_terminal_node_loss_reason`
    it refines a terminal already decided on and must not raise, so a kube failure degrades to None.
    """
    return await observe_terminal_failure(name, kube)


def _effective_failure(cloud_job: CloudJob, failure: TerminalFailure) -> TerminalFailure:
    """Prefer an exit status stashed by the still-terminating deferral over a caller's pod-less marker.

    The deferral in :func:`_redrive_under_ceiling` reads the pods of a Job it has just deleted, then
    returns without spending a budget. If that Job has finished vanishing by the next tick,
    ``_reconcile_one`` re-enters through the vanished-Job branch, which has no pods left and would
    record ``job_vanished`` over the exit code the deferral saw -- the same blind spot phaze-mwbz3
    closed for the node-loss verdict. The deferral therefore records ``last_exit_code`` /
    ``last_failure_reason`` with ``last_failed_at`` left NULL, and that combination IS the pending
    record: every re-drive and spill stamps ``last_failed_at``, so nothing else produces it.
    """
    if failure.exit_code is None and cloud_job.last_failed_at is None and cloud_job.last_failure_reason is not None:
        return TerminalFailure(cloud_job.last_exit_code, cloud_job.last_failure_reason)
    return failure


def _record_failure(cloud_job: CloudJob, failure: TerminalFailure, *, failed_at: datetime | None) -> None:
    """Write the terminal's exit status onto the row (phaze-1xngw); ``failed_at=None`` marks it pending."""
    cloud_job.last_exit_code = failure.exit_code
    cloud_job.last_failure_reason = failure.reason
    cloud_job.last_failed_at = failed_at


def _row_age_seconds(cloud_job: CloudJob) -> float:
    """Seconds since the row's last state transition (``updated_at``).

    ``updated_at`` carries ``onupdate=func.now()``, which fires ONLY on a real UPDATE -- and every
    in-flight branch below mutates only when a field actually changes -- so a row re-affirmed RUNNING
    tick after tick keeps the timestamp of the transition INTO RUNNING.

    phaze-202e narrowed the ONE caller of this to the pending-confirmation (no ``kueue_workload``)
    branch. It is deliberately NOT consulted for a row that has a Job: a Job-backed row's liveness is
    decided by POD STATE (:func:`_pod_wedge_reason`), because a wall clock cannot tell a legitimate
    2-6 h concert-set analyze from a hang -- and when phaze-1b39 asked it to, it killed every long
    recording at exactly 3h.

    models/base.py declares the timestamp columns without ``timezone=True``, so ``create_all`` yields
    naive datetimes while a TIMESTAMPTZ migration column hands asyncpg tz-aware ones. Match the row's
    awareness (assume-UTC, the scan_reaper / release_awaiting_cloud convention) so the subtraction can
    never raise inside the cron.
    """
    return _observe_row_age_seconds(cloud_job)


def _job_counter(job: Any, key: str) -> int:
    """Read an integer ``status`` counter (``succeeded``/``failed``) off a Job, defaulting to 0.

    kr8s exposes ``.status`` as a dict; with ``backoffLimit: 0`` a non-zero ``succeeded``/``failed`` is
    the most direct terminal signal (the Job is the source of truth for succeeded-vs-failed).
    """
    return _observe_job_counter(job, key)


def _job_has_true_condition(job: Any, cond_type: str) -> bool:
    """Return whether the Job carries a ``(cond_type, status=True)`` entry in ``status.conditions``."""
    return _observe_job_has_true_condition(job, cond_type)


def _workload_condition(workload: Any, cond_type: str) -> dict[str, Any] | None:
    """Return the first ``status.conditions`` entry of ``cond_type`` on a Kueue Workload, or None."""
    return _observe_workload_condition(workload, cond_type)


async def _job_gone(name: str | None, kube: KubeConfig) -> bool:
    """Return whether the Job ``name`` is gone (deleted) on ``kube``'s cluster -- ``get_job`` returns None or 404s.

    The re-drive race guard (D-08): after ``delete_job`` we confirm the prior Job is GONE before
    enqueuing the fresh ``submit_cloud_job``. If it is still terminating, the deterministic-name
    409->refresh inside ``submit_job`` would re-acquire the still-present Failed Job and the next tick
    would re-see Failed and burn an extra attempt. A real ``get_job`` raises ``NotFoundError`` on a 404
    (the desired end state); the fake-kube seam returns None.

    phaze-1b39: a phantom row (``kueue_workload IS NULL``) has no Job to wait on -- nothing can
    409->refresh under us -- so it is trivially gone.
    """
    return await observe_job_gone(name, kube)


async def _pod_wedge_reason(job: Any, name: str, kube: KubeConfig) -> Wedge | None:
    """Return a :class:`Wedge` when ``job``'s pod is PROVABLY not working, else None (phaze-202e).

    THE REPLACEMENT FOR THE WALL CLOCK. phaze-1b39 answered "is this row wedged?" with
    ``activeDeadlineSeconds + slack``, which cannot distinguish a 4h concert-set analyze from a hang --
    so in production it killed every long recording at exactly 3h and burned the file's whole cloud
    attempt budget (incident 2026-07-28). This asks the pod instead, and only ever terminalizes on
    positive proof that no work is happening:

    * **the pod died WITH ITS NODE** (phaze-1q4g -- ``PodLiveness.NODE_LOST``: a node-scoped
      ``status.reason`` or a ``DisruptionTarget`` condition). Returned with ``node_loss=True`` so the
      caller charges the SEPARATE, tighter ``cloud_node_loss_max_redrives`` budget rather than the
      file's analyze ``attempts`` -- see :func:`_handle_no_callback_terminal`;
    * a container waiting in a fatal reason (ImagePullBackOff / ErrImagePull / InvalidImageName /
      CreateContainerConfigError -- a bad image, or the missing operator ConfigMap/Secret that was
      1b39's motivating wedge);
    * scheduling that has been failing past the scheduling probe (``PodScheduled=False/Unschedulable``);
    * an un-suspended, non-terminal Job with NO pod at all past :data:`NO_POD_PROBE_SECONDS`. This one
      stays ``node_loss=False``: an empty pod list cannot tell "the node took the pod" from "a pod was
      never created", and inferring node loss from an ABSENCE is exactly how a label drift would hand
      the whole burst lane the wrong budget.

    **A Running pod returns None, always.** :func:`kube_staging.classify_job_pods` short-circuits on
    ALIVE before it looks at any clock, so no age, no cluster, and no config can terminalize genuine
    work through this path.

    The zero-pod probe is guarded three ways so a pod-label drift cannot mass-terminalize a healthy
    burst lane: the classifier must not have said ALIVE, ``list_pods_for_job`` must have returned
    EMPTY (not merely un-alive), the Job must independently report ``status.active == 0``, must be
    un-suspended, and must carry a readable ``status.startTime`` older than the probe. Any of those
    being unreadable holds the row instead (an in-flight row that is merely un-observable is left for
    a later tick -- the pre-1b39 behaviour, minus the permanence).
    """
    return await observe_pod_wedge_reason(job, name, kube)


async def _analysis_completed(session: AsyncSession, cloud_job: CloudJob) -> bool:
    """Return whether the file's analysis result already landed for THIS chain (phaze-8zf3w: not older than ``created_at``).

    phaze-2o8p: the ``/api/internal/agent/analysis/{file_id}`` callback (KSUBMIT-03) stamps
    ``analysis_completed_at`` and deletes the staged S3 object, but NEVER advances ``cloud_job.status``.
    A callback-completed file therefore sits SUBMITTED/RUNNING until reconcile next reads its Job. If
    the reconcile lag exceeds ``ttlSecondsAfterFinished`` (900s) the succeeded Job is GC'd, so the
    vanished-Job path would misclassify a DONE file as a no-callback terminal and re-drive it against a
    staged object the callback already deleted. This lets that path recognise the success instead.
    """
    return await observe_analysis_completed(session, cloud_job)


async def _enqueue_resubmit(ctx: dict[str, Any], file_id: uuid.UUID) -> None:
    """Enqueue a fresh ``submit_cloud_job`` on the controller queue with the deterministic dedup key.

    The re-drive (D-08) is a fresh submit on the controller queue (where the kube creds live);
    ``submit_cloud_job_key`` collapses a still-live submit to a no-op (mirrors the staging-cron dedup).
    Writes NO scheduling-ledger row (KSUBMIT-06) -- the re-drive routes the SAME ``submit_cloud_job``
    that the cloud_job sidecar tracks, never a ``process_file`` ledger seed.
    """
    queue = ctx["queue"]
    await queue.connect()
    await queue.enqueue("submit_cloud_job", key=submit_cloud_job_key(file_id), file_id=str(file_id))


async def _record_success(row: _RowReconcile, name: str | None) -> None:
    """Succeeded Job: record SUCCEEDED + COMMIT, THEN delete the Job on ``row.kube``'s cluster (D-04). No S3 delete, no result.

    The analysis result already landed via the ``/api/internal/agent/*`` callback (KSUBMIT-03), which
    also deleted the staged S3 object inline (D-05) -- so the success path makes ZERO S3 calls and
    NEVER writes an analysis result. Recording + committing before the delete means the status read can
    never lose to GC.
    """
    row.cloud_job.status = CloudJobStatus.SUCCEEDED.value
    row.cloud_job.inadmissible = False  # CR-01: a transiently-Inadmissible row that then succeeds must clear the alert flag.
    row.cloud_job.cloud_phase = CloudPhase.FINISHED.value  # D-04: admission progression terminus (orthogonal to the fault flag).
    await row.session.commit()
    if name is not None:  # phaze-1b39: a phantom row (kueue_workload IS NULL) has no Job to delete.
        await kube_staging.delete_job(name, row.kube)
    row.tally["succeeded"] += 1


async def _spill_to_awaiting_at_ceiling(
    cfg: ControlSettings,
    row: _RowReconcile,
    name: str | None,
    *,
    next_attempt: int,
    ceiling: int,
    budget: str,
    effective_node_loss_reason: str | None,
    failure: TerminalFailure,
) -> None:
    """The at-ceiling terminal of :func:`_handle_no_callback_terminal` -- spill the sidecar to 'awaiting'.

    Reached when ``next_attempt > ceiling`` on EITHER budget; see that function's docstring for why the
    two ceilings deliberately share this one terminal, and why it is not a hard analyze failure.
    """
    await _spill_to_awaiting(cfg, row, name, attempts=row.cap, failure=failure)
    row.tally["failed"] += 1
    logger.warning(
        "reconcile_cloud_jobs: submit cap reached -> cloud_job re-stamped 'awaiting' + spill to local",
        file_id=str(row.cloud_job.file_id),
        attempt=next_attempt,
        cap=ceiling,
        budget=budget,  # phaze-1q4g: WHICH ceiling ran out -- 'attempts' (the file kept failing) or
        node_loss_reason=effective_node_loss_reason,  # 'node_loss_redrives' (the node kept dying under it).
        exit_code=failure.exit_code,  # phaze-1xngw: the pod's terminated exit status, or None + a marker reason.
        reason=failure.reason,
    )


async def _spill_to_awaiting(cfg: ControlSettings, row: _RowReconcile, name: str | None, *, attempts: int, failure: TerminalFailure) -> None:
    """Spill an in-flight row back to 'awaiting' with ``attempts`` stamped, delete its staged object and Job.

    The shared body of the at-ceiling spill (``attempts=cap``, the budget-spent marker that routes the file
    to local) and the phaze-j0ixx breaker hold (``attempts`` UNCHANGED, so the file stays cloud-eligible and
    nothing is charged). Logging and the tally belong to the caller, which knows which of the two it is.
    """
    file_id = row.cloud_job.file_id
    # SCHED-03/D-04/phaze-1q4g: either retry ceiling spends the cloud budget and spills to ``awaiting``
    # without double-incrementing attempts or writing ANALYSIS_FAILED. This makes the next drain choose
    # local even when node loss left attempts at 0.
    # MKUE-04: delete the recorded old staged object before the status flip commits and releases
    # advisory lock 5_000_504. Re-dispatch reuses the file-scoped S3 key, so deleting after unlock could
    # destroy the new object. Cleanup is best-effort under the lock; the per-bucket TTL is its backstop.
    old_bucket_id = row.cloud_job.staging_bucket  # captured pre-mutation -- the authoritative old identity.
    bucket = s3_staging.resolve_bucket_config(cfg, old_bucket_id)
    with contextlib.suppress(Exception):
        if bucket is not None:
            await s3_staging.delete_staged_object(file_id, bucket)  # MKUE-04: under the still-held lock, BEFORE the commit.
    # D-04/D-12: swap the retired FileRecord.state write + FAILED pre-mutation for the SINGLE go-forward
    # awaiting writer in spill mode (reconcile is its FOURTH caller, alongside agent_s3/agent_push). The
    # rowcount-guarded CAS OWNS the status write (UPDATE cloud_job ... WHERE status IN (SUBMITTED,RUNNING)),
    # so we do NOT pre-mutate cloud_job.status here -- an autoflush of a dirty status would make the CAS
    # miss its own row (RESEARCH Landmine 3). On the at-ceiling path ``attempts=cap`` is the budget-spent
    # MARKER (a set, NOT an increment), so the next drain tick's ``select_backend`` sees ``attempts >= cap``
    # and routes the file to local; on the phaze-j0ixx breaker hold it is the row's own unchanged value, so
    # the file stays cloud-eligible. ``clear_cloud_phase=True`` nulls cloud_phase (WR-01, off the "Running" tile). Unlike the
    # agent_s3/agent_push siblings (which KEEP the gated FileRecord dual-write, 83 D-00c), reconcile writes
    # NO FileRecord.state at all (D-04): the spilled kueue file stays at its prior PUSHED state, which
    # satisfies the loosened pushed/pushing shadow invariants -- fixing the HARD state=AWAITING_CLOUD +
    # cloud_job.status=FAILED shadow violation live on main today.
    from phaze.services.backends import hold_awaiting_cloud  # noqa: PLC0415 -- deferred to break the backends<->reconcile_cloud_jobs import cycle

    # The helper's spill-mode CAS dereferences file.id (it does NOT write file.state); load the FileRecord.
    # The FK files.id <- cloud_job.file_id guarantees the row exists, so None is unreachable in practice --
    # the guard is for mypy (scalar_one_or_none is Optional) and defense-in-depth (a None file skips the CAS
    # cleanly, matching the agent_s3/agent_push no-op).
    file = (await row.session.execute(select(FileRecord).where(FileRecord.id == file_id))).scalar_one_or_none()
    if file is not None:
        await hold_awaiting_cloud(
            row.session,
            file,
            attempts=attempts,
            expect_status=(CloudJobStatus.SUBMITTED.value, CloudJobStatus.RUNNING.value),
            clear_cloud_phase=True,
        )
    row.cloud_job.inadmissible = False  # terminal row must not keep the operator alert lit (helper does not stamp it).
    row.cloud_job.staging_bucket = None  # clear so no pre-repurpose reader is misled about the (now-gone) object.
    row.cloud_job.node_loss_pending = None  # phaze-mwbz3: row is leaving in-flight -- no verdict left to carry.
    row.cloud_job.redrive_after = None  # phaze-d28sn: nor a backoff left to wait out.
    # phaze-1xngw: the exit status that ended this chain or tripped the hold -- written AFTER the CAS above so no dirty
    # attribute can autoflush ahead of it, and before the commit that precedes the Job delete.
    _record_failure(row.cloud_job, failure, failed_at=datetime.now(UTC))
    await row.session.commit()  # releases the per-row lock -- the old object is ALREADY gone (clean-before-flip).
    if name is not None:  # phaze-1b39: a phantom row (kueue_workload IS NULL) has no Job to delete.
        await kube_staging.delete_job(name, row.kube)  # Job delete stays POST-commit (D-04 status-read-vs-GC; cleanup only).


async def _redrive_under_ceiling(
    row: _RowReconcile,
    name: str | None,
    *,
    next_attempt: int,
    budget: str,
    effective_node_loss_reason: str | None,
    failure: TerminalFailure,
    backoff_seconds: int,
) -> None:
    """The under-ceiling re-drive of :func:`_handle_no_callback_terminal` -- delete, confirm gone, re-submit.

    See that function's docstring for the delete-then-confirm-gone race guard, the deferral that charges
    no budget, and the ``kueue_workload=None`` pending-confirmation record this commit leaves behind.

    phaze-d28sn: a positive ``backoff_seconds`` charges the budget and deletes the Job exactly as before
    but enqueues nothing; it stamps ``redrive_after`` instead and :func:`_reconcile_backoff` enqueues the
    submit once that passes. ``0`` (every uncharged re-drive, or a schedule entry of 0) enqueues now.
    """
    cloud_job = row.cloud_job
    file_id = cloud_job.file_id
    # Under the ceiling -> re-drive. Delete the prior Job, then confirm it is gone before re-submitting.
    if name is not None:  # phaze-1b39: a phantom row (kueue_workload IS NULL) has no Job to delete.
        await kube_staging.delete_job(name, row.kube)
    if not await _job_gone(name, row.kube):
        # phaze-nq3c: COMMIT before returning. This deferral path makes no OTHER DB mutation worth persisting
        # (only a kube-side delete_job ran), but the per-row unit acquired pg_advisory_xact_lock(5_000_504) at
        # the top of KueueBackend.reconcile and the design (SCHED-02 / Pitfall 2) RELIES on _reconcile_one
        # committing per row to auto-release that transaction-scoped lock at row granularity. Returning without
        # a commit was the ONLY non-committing exit in this file -- it leaked the lock past the row boundary
        # until some later row's commit (or session close if this was the last in-flight row), stalling a
        # concurrent stage_cloud_window drain tick that blocks on the same key. Commit to end the txn and
        # release the lock, matching every other no-op path here (lines with 'release the per-row advisory
        # lock (Pitfall 2)').
        #
        # phaze-mwbz3: DO persist the node-loss verdict, though -- ``effective_node_loss_reason`` is the ONLY
        # durable copy of "this terminal's cause was NODE_LOST", and it dies with this stack frame otherwise.
        # If the Job finally vanishes before the NEXT tick, ``_reconcile_one`` re-enters through the
        # vanished-Job branch, which has no pods left to classify and passes no ``node_loss_reason`` argument
        # at all -- without this, that re-entry would silently charge ``attempts`` instead of the tighter
        # ``node_loss_redrives`` ceiling (the whole defect phaze-1q4g exists to prevent). A ``None`` here
        # (ordinary, non-node-loss cause) correctly clears any stale marker from an earlier, unrelated Job
        # under this same deterministic name.
        cloud_job.node_loss_pending = effective_node_loss_reason
        # phaze-1xngw: persist the exit status for the same reason -- this deferral just deleted the Job, so
        # its pods may be gone by the next tick. ``failed_at=None`` is the pending record
        # :func:`_effective_failure` reads back; the re-drive that eventually runs stamps it.
        _record_failure(cloud_job, failure, failed_at=None)
        await row.session.commit()
        logger.info(
            "reconcile_cloud_jobs: prior Job still terminating; deferring re-drive",
            file_id=str(file_id),
            kueue_workload=name,
            node_loss_reason=effective_node_loss_reason,
            exit_code=failure.exit_code,
            reason=failure.reason,
        )
        return
    # phaze-1q4g: charge the budget this cause spends -- and ONLY that one. A node-loss re-drive leaves
    # ``attempts`` untouched (the file has not failed an analysis), so the two causes stay separable on
    # the row forever; an ordinary re-drive leaves ``node_loss_redrives`` untouched for the same reason.
    # phaze-j0ixx: an unreachable-control-plane re-drive charges neither; the breaker bounds it.
    if budget == BUDGET_UNCHARGED:
        pass
    elif effective_node_loss_reason is not None:
        cloud_job.node_loss_redrives = next_attempt
    else:
        cloud_job.attempts = next_attempt
    cloud_job.status = CloudJobStatus.SUBMITTED.value
    cloud_job.started_at = None
    cloud_job.inadmissible = False  # CR-01: re-driving a failed Job clears any stale Inadmissible flag.
    cloud_job.node_loss_pending = None  # phaze-mwbz3: verdict spent -- the NEXT Job under this name starts fresh.
    # phaze-32wz: clear the (now-deleted) Job's name so the NEXT tick reads this row as "pending
    # confirmation" (the phantom-row branch's fresh-hold path), not as a fresh no-callback terminal
    # against the OLD, already-confirmed-gone name -- this is what stops the enqueue-time attempt bump
    # above from being immediately re-charged before the re-submitted Job even exists.
    cloud_job.kueue_workload = None
    failed_at = datetime.now(UTC)
    _record_failure(cloud_job, failure, failed_at=failed_at)  # phaze-1xngw: the Job is already deleted.
    if backoff_seconds > 0:
        # phaze-d28sn: the backoff clock is ``last_failed_at``, the instant this failure was recorded.
        cloud_job.redrive_after = failed_at + timedelta(seconds=backoff_seconds)
        cloud_job.cloud_phase = None  # no pod exists while it waits -- off the Running tile (WR-01's spill does the same).
        await row.session.commit()
        row.tally["backoff_held"] += 1
        logger.info(
            "reconcile_cloud_jobs: re-drive charged, waiting out its backoff before re-submitting",
            file_id=str(file_id),
            attempt=next_attempt,
            budget=budget,
            backoff_seconds=backoff_seconds,
            redrive_after=cloud_job.redrive_after.isoformat(),
            node_loss_reason=effective_node_loss_reason,
            exit_code=failure.exit_code,
            reason=failure.reason,
        )
        return
    await row.session.commit()
    await _enqueue_resubmit(row.ctx, file_id)
    row.tally["redriven"] += 1
    logger.info(
        "reconcile_cloud_jobs: re-driving submit_cloud_job",
        file_id=str(file_id),
        attempt=next_attempt,
        budget=budget,  # phaze-1q4g: which of the two re-drive budgets this one spent, and (when it is
        node_loss_reason=effective_node_loss_reason,  # the node-loss one) the pod evidence that classified it.
        exit_code=failure.exit_code,  # phaze-1xngw: why the previous pod ended, or None + a marker reason.
        reason=failure.reason,
    )


async def _handle_no_callback_terminal(
    row: _RowReconcile,
    name: str | None,
    *,
    failure: TerminalFailure,
    node_loss_reason: str | None = None,
) -> None:
    """Failed/Evicted (no-callback terminal): bounded re-drive under cap, spill the sidecar to 'awaiting' at cap (D-08/SCHED-03).

    At cap (``attempts + 1 > cloud_submit_max_attempts``) the ordering is the load-bearing terminal
    sequence (MKUE-04 clean-before-flip, D-01/D-03/D-04): capture the OLD (backend_id, staging_bucket)
    identity, ``delete_staged_object`` the old object UNDER the still-held per-row advisory lock (before
    the spill commit) -> re-stamp the cloud_job sidecar ``status='awaiting'`` via the single spill-mode
    writer (``hold_awaiting_cloud``, D-04/D-12 -- reconcile writes NO ``FileRecord.state``) + clear
    ``staging_bucket`` + COMMIT (which releases the lock) -> ``delete_job`` (post-commit). Deleting the old
    object before the commit that makes the file a drain candidate closes Pitfall 9: a concurrent drain
    tick cannot re-dispatch + re-stage a new object under the same ``file_id`` key until this txn commits,
    so the trailing delete can never destroy the new owner's object. The file is NOT hard-failed on cloud
    flakiness (SCHED-03): because ``cloud_job.attempts`` already equals ``cap``, the next drain tick's
    ``select_backend`` excludes every cloud backend (``attempts >= cap``) and routes the file to the local
    safety net -- ANALYSIS_FAILED then comes only from a local failure (D-04), never from this branch. The
    spilled kueue file stays at its prior ``PUSHED`` state (reconcile no longer touches ``FileRecord``),
    which satisfies the loosened pushed/pushing shadow invariants -- fixing the HARD ``state=AWAITING_CLOUD``
    + ``cloud_job.status=FAILED`` shadow violation that is live on ``main`` today.

    Under cap it is a re-drive: delete the prior Job and CONFIRM it is gone (the race guard) BEFORE
    incrementing ``attempts`` + committing and enqueuing the fresh ``submit_cloud_job``. If the prior
    Job is still terminating the re-drive is deferred to a later tick with NO BUDGET charged -- so no
    extra attempt is burned and the deterministic-name 409->refresh cannot latch onto the dying Job.
    phaze-mwbz3: the deferral DOES persist ``cloud_job.node_loss_pending`` (the classified verdict, if
    any) across the wait -- see :data:`CloudJob.node_loss_pending` -- so a Job that finally vanishes
    between ticks still re-drives against the right counter instead of losing the verdict to the
    vanished-Job branch's blind spot. The staged S3 object is PRESERVED on the re-drive path (the
    re-submitted Job still needs it); it is deleted only on the genuinely-terminal at-cap path.

    phaze-32wz (pending-vs-vanished, the TOCTOU this closes): ``_enqueue_resubmit`` only ENQUEUES the
    fresh ``submit_cloud_job`` -- the actual re-create-and-stamp is asynchronous and runs later, on the
    controller queue. Between this commit and that later run, ``cloud_job`` reads ``status=SUBMITTED``
    with NO Job under its (deterministic, unchanged) name -- indistinguishable from a genuinely-vanished
    terminal unless something records "a resubmit is in flight". Rather than inferring that purely from
    elapsed time, this clears ``cloud_job.kueue_workload`` to ``None`` in the SAME commit as the attempts
    bump: a cleared ``kueue_workload`` on a SUBMITTED/RUNNING row is the durable, explicit
    pending-confirmation record (mirrors ``NULL`` s3_key et al -- state IS the record here, no extra
    column/migration needed). The very next ``_reconcile_one`` tick then reads ``name is None`` and takes
    the SAME phantom-row branch already built for "a submit that crashed between insert and workload
    stamp, or is mid-flight right now" (below) -- which holds quietly (no attempt charged) while fresh,
    and only escalates to ``_handle_no_callback_terminal`` again (a NEW, independently-charged attempt)
    once the pending resubmit has been silent past ``PENDING_SUBMIT_CONFIRMATION_SECONDS``, i.e. is now CONFIRMED vanished
    rather than merely pending. Once the enqueued ``submit_cloud_job`` actually runs, its upsert
    re-stamps ``kueue_workload`` to the fresh Job name (unchanged deterministic string) -- exiting the
    pending state and resuming the normal get_job read on the next tick. No new attempt is burned for
    the SAME re-drive merely waiting on its own enqueue to execute.

    phaze-1q4g -- THE SECOND BUDGET. ``node_loss_reason`` (set when the pod died WITH ITS NODE:
    ``PodLiveness.NODE_LOST``) switches WHICH counter this re-drive spends: ``node_loss_redrives``
    against ``cloud_node_loss_max_redrives``, instead of ``attempts`` against
    ``cloud_submit_max_attempts``. Everything else about the branch -- the delete-then-confirm-gone
    race guard, the ``kueue_workload=None`` pending-confirmation record, the enqueue, and the
    at-ceiling terminal below -- is IDENTICAL, because the two cases differ in whose fault it is, not
    in what has to happen next.

    Why a SEPARATE counter rather than making node loss charge ``attempts``: a node reboot is not the
    file's fault, and spending the file's analyze budget on infrastructure is the mistake phaze-1b39
    made in the other direction (a wall clock burned every long recording's whole cloud budget). Why a
    counter AT ALL, when this path used to charge nothing: "not charged" had silently become "not
    bounded", and a node-loss re-drive is the single case most likely to RECUR -- whatever killed the
    node is still there and the same file is about to meet it again. One file used that to produce
    EIGHT pods over five days against a cap of three, taking the burst node down every time (spike
    ``phaze-wcrb`` §5). The ceiling is deliberately the tightest of the three budgets (default 1): one
    free retry for the genuinely-transient case, and no more. Total pods a row can ever produce is
    therefore ``1 + cloud_submit_max_attempts + cloud_node_loss_max_redrives``.

    **The at-ceiling terminal is the SAME terminal as the at-cap one, deliberately** -- spill the
    sidecar to ``'awaiting'`` with ``attempts=cap`` (the budget-spent marker), taking the row OUT of
    ``IN_FLIGHT`` (releasing its burst-lane slot) and making it a drain candidate ``select_backend``
    can only route to LOCAL. It is specifically NOT a hard analyze failure (reconcile writes no
    ``FileRecord.state`` and no analysis result -- D-04/KSUBMIT-03: cloud flakiness must not fail a
    file), and specifically NOT a hold: leaving the row SUBMITTED/RUNNING is the shape that STRANDS,
    because no writer but this cron can advance it and this cron would only re-drive it again.

    phaze-1xngw: ``failure`` is the terminal's exit status as its caller could observe it -- the pod's
    terminated exit code and reason, or an explicit marker when there was no pod. Both terminals below
    persist it onto the row before the Job is deleted, and both log lines carry it.
    """
    cloud_job = row.cloud_job
    failure = _effective_failure(cloud_job, failure)
    cfg = cast("ControlSettings", effective_settings(get_settings()))
    # phaze-j0ixx: the pod said, by its own exit code, that it never reached the control plane. That is
    # the environment's fault on every file alike, so it spends no budget -- checked before the
    # node-loss choice below, since a pod that exited on its own was not taken by its node.
    if failure.exit_code == backend_breaker.UNREACHABLE_EXIT_CODE:
        await _hold_control_plane_unreachable(cfg, row, name, failure=failure)
        return
    # phaze-mwbz3: the still-terminating deferral below commits with NO other DB mutation, so a FRESH
    # node-loss verdict computed for THIS call (``node_loss_reason`` not None) must be persisted across
    # it -- otherwise it dies with this stack frame and, once the Job finally vanishes, the NEXT tick
    # re-enters through the vanished-Job branch (:631) with no pods left to classify and no
    # ``node_loss_reason`` argument at all, silently charging ``attempts`` instead of
    # ``node_loss_redrives`` (the tighter, deliberately-1 ceiling phaze-1q4g exists to enforce).
    # ``cloud_job.node_loss_pending`` is that durable record, one row per file, scoped to the CURRENT
    # Job (cleared below whenever this call actually spends a budget or the row leaves in-flight). A
    # fresh classification always wins; when this call's own classification is unavailable (``None`` --
    # either a genuinely non-node-loss cause, or a caller that structurally cannot classify), fall back
    # to whatever an earlier deferral on this SAME Job already stashed.
    effective_node_loss_reason = node_loss_reason if node_loss_reason is not None else cloud_job.node_loss_pending
    # phaze-1q4g: pick the budget this re-drive spends. The counter, its ceiling and its log label move
    # together; every line below is otherwise cause-agnostic.
    if effective_node_loss_reason is not None:
        next_attempt, ceiling, budget = cloud_job.node_loss_redrives + 1, cfg.cloud_node_loss_max_redrives, "node_loss_redrives"
    else:
        next_attempt, ceiling, budget = cloud_job.attempts + 1, row.cap, "attempts"

    if next_attempt > ceiling:
        await _spill_to_awaiting_at_ceiling(
            cfg,
            row,
            name,
            next_attempt=next_attempt,
            ceiling=ceiling,
            budget=budget,
            effective_node_loss_reason=effective_node_loss_reason,
            failure=failure,
        )
        return

    await _redrive_under_ceiling(
        row,
        name,
        next_attempt=next_attempt,
        budget=budget,
        effective_node_loss_reason=effective_node_loss_reason,
        failure=failure,
        backoff_seconds=redrive_backoff_seconds(cfg.cloud_redrive_backoff_sec, next_attempt),  # phaze-d28sn
    )


async def _hold_control_plane_unreachable(cfg: ControlSettings, row: _RowReconcile, name: str | None, *, failure: TerminalFailure) -> None:
    """The ``EXIT_CONTROL_PLANE_UNREACHABLE`` terminal: charge nothing, feed the backend breaker (phaze-j0ixx).

    Spike phaze-79mu7: two infrastructure faults made every burst pod fail its presign request, and
    charging each of those against ``attempts`` spent 302 healthy files' whole cloud budget. Neither
    ``attempts`` nor ``node_loss_redrives`` moves here, in either branch.

    * **Breaker closed** (the rule in ``services/backend_breaker.py`` did not trip on this exit): re-drive
      in place through the ordinary delete / confirm-gone / pending-confirmation machinery, keeping the
      staged object, with :data:`BUDGET_UNCHARGED`. A fault that clears within a minute costs one pod.
    * **Breaker open** (this exit tripped it, or it already was): spill the row back to ``'awaiting'``
      with ``attempts`` UNCHANGED -- releasing its slot and staying cloud-eligible -- instead of
      re-driving into a fault the drain has stopped dispatching into. The staged object is deleted like
      every spill's (the re-dispatch after the breaker closes re-stages it).

    "Not charged" must still be bounded (the phaze-1q4g lesson): the breaker's repeat clause trips on a
    row's SECOND unreachable exit within the window, so a lone file costs at most two pods before it is
    held, and while held the drain grants at most one probe slot per interval.

    A row with no ``backend_id`` cannot feed a breaker, so it takes the held branch -- a spill that
    charges nothing and cannot loop. KueueBackend.reconcile only selects rows stamped with its own id, so
    this is defence in depth, not a live path.
    """
    cloud_job = row.cloud_job
    now = datetime.now(UTC)
    backend_id = cloud_job.backend_id
    verdict = (
        await backend_breaker.record_unreachable_exit(
            row.session,
            backend_id,
            cloud_job.file_id,
            now,
            previous_exit_code=cloud_job.last_exit_code,
            previous_failed_at=cloud_job.last_failed_at,
        )
        if backend_id is not None
        else backend_breaker.UnreachableVerdict(held=True, tripped_now=False, reason="cloud_job has no backend_id")
    )
    if not verdict.held:
        # phaze-d28sn: no backoff -- nothing is charged, and the breaker trips on this row's next unreachable exit.
        await _redrive_under_ceiling(
            row, name, next_attempt=cloud_job.attempts, budget=BUDGET_UNCHARGED, effective_node_loss_reason=None, failure=failure, backoff_seconds=0
        )
        return
    await _spill_to_awaiting(cfg, row, name, attempts=cloud_job.attempts, failure=failure)
    row.tally["unreachable_held"] += 1
    logger.warning(
        "reconcile_cloud_jobs: control plane unreachable from the pod -> backend held, cloud_job re-stamped 'awaiting' uncharged",
        file_id=str(cloud_job.file_id),
        backend_id=backend_id,
        attempts=cloud_job.attempts,
        breaker_tripped_now=verdict.tripped_now,
        breaker_reason=verdict.reason,
        exit_code=failure.exit_code,
        reason=failure.reason,
    )


async def _finalize_or_redrive(
    row: _RowReconcile,
    name: str | None,
    *,
    no_pod_marker: str,
    probe_node_loss: bool = False,
) -> None:
    """The terminal seam every no-callback branch shares: finalize a landed callback, else re-drive.

    phaze-2o8p / phaze-73sv: each terminal path below asks the SAME question first -- "did the
    analysis result already land?" -- because the ``/analysis`` callback (KSUBMIT-03) keys off
    ``file_id``, not the Job, and records the result + deletes the staged object (D-05) WITHOUT ever
    advancing ``cloud_job.status``. So a Job that reads vanished / Failed / Evicted AFTER its own
    success callback completed is a SUCCESS whose bookkeeping is merely lagging: re-driving it
    re-submits a pod that 404s the now-deleted staged object (EXIT_DOWNLOAD) and re-fails, burning the
    whole cap. Finalize it as the success it is instead. This helper is the single copy of that guard;
    the four callers below differ only in what they had already proved before reaching it.

    ``probe_node_loss`` (phaze-1q4g) asks the pods WHICH budget the re-drive spends. It is probed only
    on the not-already-completed path -- ``_terminal_node_loss_reason`` is a kube read and must not run
    for a row that is about to be recorded a success -- and only for the two branches that still have a
    real Job whose pods can be classified (Job Failed, Workload Evicted). The phantom-row and
    vanished-Job callers have no pods left to ask and leave it False, exactly as before.

    phaze-1xngw: the same two branches also read the pods' terminated exit status; every caller names
    the ``no_pod_marker`` recorded instead when there is no pod to read it from.
    """
    if await _analysis_completed(row.session, row.cloud_job):
        await _record_success(row, name)
        return
    node_loss_reason = None
    failure = None
    if probe_node_loss and name is not None:
        node_loss_reason = await _terminal_node_loss_reason(name, row.kube)
        failure = await _terminal_failure(name, row.kube)
    await _handle_no_callback_terminal(row, name, failure=failure or TerminalFailure(None, no_pod_marker), node_loss_reason=node_loss_reason)


async def _reconcile_backoff(row: _RowReconcile) -> None:
    """A charged re-drive waiting out its backoff: hold until ``redrive_after``, then enqueue the submit (phaze-d28sn).

    Holding writes nothing, so the wait charges nothing and ``updated_at`` stays put. Enqueueing clears
    ``redrive_after`` in its own commit, which moves ``updated_at`` to now: the row is then an ordinary
    pending-confirmation row whose :data:`PENDING_SUBMIT_CONFIRMATION_SECONDS` bound runs from the
    enqueue, not from the failure, so no schedule entry can age it into a vanished terminal. The Job was
    deleted when the attempt was charged, so no pod runs during the wait and nothing here bounds one.
    """
    cloud_job = row.cloud_job
    due = cast("datetime", cloud_job.redrive_after)
    if due.tzinfo is None:  # the _row_age_seconds convention: assume UTC so the comparison never raises.
        due = due.replace(tzinfo=UTC)
    if datetime.now(UTC) < due:
        await row.session.commit()  # WR-01: no mutation, but release the per-row advisory lock (Pitfall 2).
        row.tally["backoff_held"] += 1
        return
    cloud_job.redrive_after = None
    await row.session.commit()
    await _enqueue_resubmit(row.ctx, cloud_job.file_id)
    row.tally["redriven"] += 1
    logger.info(
        "reconcile_cloud_jobs: backoff elapsed -> re-driving submit_cloud_job",
        file_id=str(cloud_job.file_id),
        attempts=cloud_job.attempts,
        node_loss_redrives=cloud_job.node_loss_redrives,
        exit_code=cloud_job.last_exit_code,
        reason=cloud_job.last_failure_reason,
    )


async def _reconcile_pending_confirmation(row: _RowReconcile) -> None:
    """A row with NO ``kueue_workload``: hold while the pending submit is fresh, terminalize past the bound."""
    cloud_job = row.cloud_job
    # phaze-1b39 / phaze-32wz: this row has PENDING CONFIRMATION, not a Job to read, so no terminal
    # signal can arrive for it yet -- the pre-1b39 behaviour (warn + skip) re-logged the same line
    # every tick forever while the row kept its burst-lane cap slot: a permanent phantom. Two
    # equally-legitimate ways a row lands here with status in {SUBMITTED, RUNNING}: (a) the FIRST
    # submit crashed between the row insert and the workload stamp, or is mid-flight right now; (b) a
    # no-callback-terminal RE-DRIVE just cleared ``kueue_workload`` (phaze-32wz, above) after
    # confirming the OLD Job gone, and its freshly-enqueued ``submit_cloud_job`` has not yet run to
    # re-stamp a new one. Both are "pending confirmation", explicitly recorded by the cleared column
    # rather than inferred from elapsed time -- bound ONLY the "how long is too long" question by
    # age. Fresh -> hold quietly, so a live/pending submit is never stolen and NO attempt is charged
    # for a submit that simply hasn't run yet. Past the pending-submit bound the pending resubmit is
    # CONFIRMED VANISHED (not merely pending) -> terminalize through the SAME no-callback path
    # everything else uses (bounded re-drive under cap -- a NEW, independently-charged attempt --
    # spill to local at cap), which is what returns the cap slot without operator surgery.
    age_seconds = _row_age_seconds(cloud_job)
    if classify_pending_confirmation(age_seconds) is PendingConfirmationDisposition.FRESH:
        logger.warning("reconcile_cloud_jobs: cloud_job missing kueue_workload; skipping", cloud_job_id=str(cloud_job.id))
        await row.session.commit()  # WR-01: no mutation, but release the per-row advisory lock (Pitfall 2).
        return
    logger.warning(
        "reconcile_cloud_jobs: cloud_job missing kueue_workload past the pending-submit bound -- terminalizing phantom row",
        cloud_job_id=str(cloud_job.id),
        file_id=str(cloud_job.file_id),
        age_seconds=int(age_seconds),
    )
    # The callback may have landed anyway (it keys off file_id, not the Job) -- ``_finalize_or_redrive``
    # finalizes that as the success it is rather than re-driving an already-analyzed file. name=None:
    # there is no Job to delete, and no pods to classify, so no node-loss probe.
    await _finalize_or_redrive(row, None, no_pod_marker=FAILURE_PENDING_CONFIRMATION_EXPIRED)


async def _reconcile_job_terminal_signal(row: _RowReconcile, job: Any, name: str) -> bool:
    """Job terminal signals first -- the Job is the source of truth for succeeded-vs-failed.

    Returns True when the Job carried a terminal signal and this row is fully handled, False when the
    Job is still in flight and the caller must go on to read the paired Kueue Workload.
    """
    disposition = classify_job(job)
    if disposition is JobDisposition.SUCCEEDED:
        await _record_success(row, name)
        return True
    if disposition is JobDisposition.FAILED:
        # phaze-73sv: mirror the vanished-Job guard. A Job can read Failed AFTER its success callback
        # landed -- activeDeadlineSeconds firing just after the callback PUT completed, an OOM/preempt in
        # the post-callback teardown window -- because the /analysis callback records the result + deletes
        # the staged object (D-05) but never advances cloud_job.status. ``_finalize_or_redrive`` holds that
        # guard. phaze-1q4g: with ``backoffLimit: 0`` a Job reads Failed for BOTH "the analysis died" and
        # "the node took the pod", and the two must not share a retry budget. The Job cannot tell them
        # apart; its pods can. Ask them once, here on the terminal path only (probe_node_loss).
        await _finalize_or_redrive(row, name, no_pod_marker=FAILURE_POD_NOT_FOUND, probe_node_loss=True)
        return True
    return False


async def _terminalize_if_wedged(row: _RowReconcile, job: Any, name: str) -> bool:
    """phaze-202e wedge detection, run BEFORE the RUNNING re-affirm. True when the row was terminalized.

    Admission state alone says nothing about progress: an admitted Workload whose pod never runs
    (ImagePullBackOff / CreateContainerConfigError from a missing operator ConfigMap/Secret) leaves the
    Job non-terminal, so the caller below would stamp RUNNING and return -- every tick, forever -- while
    the row holds its burst-lane cap slot. That is the phaze-1b39 failure, and it is still covered here.

    What changed is HOW. phaze-1b39 answered it with a wall clock (activeDeadlineSeconds + slack) and
    phaze-uui9 then had to bolt on a "only if already observed RUNNING" gate to stop that clock from
    killing a pod the instant it was admitted after a long healthy quota wait. Both were fighting the
    same unfixable ambiguity: elapsed time cannot distinguish a 2-6 h concert-set analyze from a hang. In
    production it resolved that ambiguity the wrong way -- every long recording SIGTERM'd at exactly 3h,
    the whole cloud attempt budget burned, 14 files permanently barred from Kueue (incident 2026-07-28).

    ``_pod_wedge_reason`` asks the POD instead. It returns a reason ONLY on positive proof that no work
    is happening (fatal container waiting reason, persistent unschedulable, or an un-suspended Job with
    no pod at all) and returns None for a Running pod at ANY age. No wall clock bounds a run, so the
    uui9 status gate is no longer needed and is GONE: pod state is equally valid on a row's first
    admitted tick and on its thousandth.

    The analysis-result guard stays: the callback (KSUBMIT-03) keys off file_id, so a row whose result
    already landed is finalized by the normal terminal paths, never re-driven.
    """
    wedge = await _pod_wedge_reason(job, name, row.kube)
    if wedge is None or await _analysis_completed(row.session, row.cloud_job):
        return False
    logger.warning(
        "reconcile_cloud_jobs: in-flight Job's pod is provably not working -- terminalizing",
        cloud_job_id=str(row.cloud_job.id),
        file_id=str(row.cloud_job.file_id),
        kueue_workload=name,
        wedge_reason=wedge.reason,
        node_loss=wedge.node_loss,  # phaze-1q4g: which budget the re-drive below will spend.
    )
    # phaze-1xngw: a wedged pod usually never started, so it has no exit code; the wedge reason is then the record.
    observed = await _terminal_failure(name, row.kube)
    failure = observed if observed is not None and observed.exit_code is not None else TerminalFailure(None, wedge.reason)
    await _handle_no_callback_terminal(row, name, failure=failure, node_loss_reason=wedge.reason if wedge.node_loss else None)
    return True


def _condition_true(condition: dict[str, Any] | None) -> bool:
    """A Job/Workload condition tuple that is PRESENT and reads ``status="True"``."""
    return _observe_condition_true(condition)


def _quota_hold_reason(quota_reserved: dict[str, Any] | None) -> Any:
    """The ``reason`` of a ``QuotaReserved=False`` condition -- the axis the two admission holds select on.

    ``None`` whenever the condition is absent or is not False, so neither hold can fire on it. Keeping this
    one resolution here is what lets ``_reconcile_workload_state`` read as the mapping table it is
    (RESEARCH Status->Outcome Mapping) rather than re-deriving the same three-part condition per branch.
    """
    return _observe_quota_hold_reason(quota_reserved)


async def _hold_inadmissible(row: _RowReconcile, name: str) -> None:
    """Inadmissible (operator misconfig): loud + hold, NEVER consumes the cap (D-06/D-07)."""
    cloud_job = row.cloud_job
    if not cloud_job.inadmissible:
        cloud_job.inadmissible = True
    await row.session.commit()  # WR-01: commit unconditionally (no-op when already flagged) to release the lock.
    row.tally["inadmissible"] += 1
    logger.warning(
        "reconcile_cloud_jobs: Workload Inadmissible -- K8s Jobs not admitting; check LocalQueue config",
        cloud_job_id=str(cloud_job.id),
        file_id=str(cloud_job.file_id),
        kueue_workload=name,
    )


async def _hold_pending_quota(row: _RowReconcile) -> None:
    """Healthy Pending: silent hold, waits indefinitely -- no cap, no alert (D-07, Pitfall 3)."""
    cloud_job = row.cloud_job
    if cloud_job.inadmissible:  # CR-01: the misconfig was fixed -- Workload is back to a healthy quota wait.
        cloud_job.inadmissible = False
    if cloud_job.cloud_phase != CloudPhase.QUEUED_BEHIND_QUOTA.value:  # D-04: behind quota, waiting for admission.
        cloud_job.cloud_phase = CloudPhase.QUEUED_BEHIND_QUOTA.value
    # WR-01: commit unconditionally (a clean no-op when neither field changed) to release the per-row lock.
    await row.session.commit()
    row.tally["pending"] += 1


async def _advance_admitted(row: _RowReconcile, job: Any, name: str, *, admitted_true: bool) -> None:
    """Admitted / QuotaReserved=True -> in-flight running; advance SUBMITTED -> RUNNING (after the wedge check)."""
    if await _terminalize_if_wedged(row, job, name):
        return
    cloud_job = row.cloud_job
    # D-04 admission progression (ORTHOGONAL to the status advance): Admitted=True means the pod
    # is un-gated and running -> RUNNING; QuotaReserved-only (quota granted, not yet un-suspended)
    # is the intermediate ADMITTED phase. The cloud_job ``status`` axis still advances to RUNNING
    # in both cases (unchanged).
    next_phase = CloudPhase.RUNNING.value if admitted_true else CloudPhase.ADMITTED.value
    started_at = kube_staging.job_started_at(job)
    if started_at is not None:
        cloud_job.started_at = started_at
    if cloud_job.status != CloudJobStatus.RUNNING.value or cloud_job.inadmissible or cloud_job.cloud_phase != next_phase:
        cloud_job.status = CloudJobStatus.RUNNING.value
        cloud_job.inadmissible = False  # CR-01: an admitted Workload is no longer Inadmissible -- clear the alert.
        cloud_job.cloud_phase = next_phase
    # WR-01: commit unconditionally (a clean no-op when already RUNNING in the target phase) to release the lock.
    await row.session.commit()
    row.tally["running"] += 1


async def _reconcile_workload_state(row: _RowReconcile, job: Any, workload: Any, name: str) -> None:
    """Map the paired Kueue Workload's admission conditions to this row's outcome (RESEARCH Status->Outcome Mapping)."""
    disposition = classify_workload(workload)
    # Evicted/deactivated -> no-callback terminal (re-drive under cap).
    if disposition is WorkloadDisposition.EVICTED:
        # phaze-73sv: same guard as the Job-Failed branch -- a Kueue eviction under quota pressure can
        # land AFTER the pod's success callback PUT completed, and ``_finalize_or_redrive`` finalizes such
        # a row as the success it is rather than re-driving an already-analyzed file against a staged
        # object the callback already deleted. phaze-1q4g: same question about WHICH budget, too -- a
        # Kueue eviction is usually quota pressure (ordinary), but a node going down also evicts, and the
        # pods say which.
        await _finalize_or_redrive(row, name, no_pod_marker=FAILURE_POD_NOT_FOUND, probe_node_loss=True)
        return

    if disposition is WorkloadDisposition.INADMISSIBLE:
        await _hold_inadmissible(row, name)
        return
    if disposition is WorkloadDisposition.PENDING:
        await _hold_pending_quota(row)
        return

    if disposition in (WorkloadDisposition.ADMITTED, WorkloadDisposition.QUOTA_RESERVED):
        await _advance_admitted(row, job, name, admitted_true=disposition is WorkloadDisposition.ADMITTED)
        return

    # phaze-pe41d: an unrecognised condition set -- the reason vocabulary this reconciler pins
    # (tasks/cloud_reconcile_observation.py's ``_REASON_PENDING`` / ``_REASON_INADMISSIBLE``) drifted
    # or a Kueue upgrade added a state phaze has never seen. The row is still HELD for a later tick
    # (this reconciler holds when it cannot prove anything, by design -- see D-08's "no wall clock may
    # kill a run"), but that hold must be LOUD, not the silent commit it used to be: a drift here
    # strands the in-flight registry with nothing failing. ``conditions`` is the raw
    # ``(type, status, reason)`` tuple list for the operator log, not re-derived from any of the
    # named literals above (this branch is reached exactly when none of them matched).
    cloud_job = row.cloud_job
    conditions = (getattr(workload, "status", None) or {}).get("conditions", []) or []
    logger.warning(
        "reconcile_cloud_jobs: Workload condition set not recognised -- reason vocabulary drift? holding for a later tick",
        cloud_job_id=str(cloud_job.id),
        file_id=str(cloud_job.file_id),
        kueue_workload=name,
        conditions=conditions,
    )
    row.tally["unknown_workload_disposition"] += 1
    await row.session.commit()  # WR-01: no mutation, but release the per-row advisory lock (Pitfall 2).


async def _reconcile_one(ctx: dict[str, Any], session: AsyncSession, cloud_job: CloudJob, cap: int, tally: dict[str, int], kube: KubeConfig) -> None:
    """Reconcile a single in-flight ``cloud_job`` row against its Job + Kueue Workload on ``kube``'s cluster.

    Phase 70 (MKUE-01/D-04): ``kube`` is THIS row's owning backend ``KubeConfig`` (threaded from
    ``KueueBackend.reconcile``), so every ``get_job`` / ``get_workload_for`` / ``delete_job`` targets the
    file's own cluster.

    phaze-vu88k.7: this is the same decision tree in the same order as before it was split into helpers
    (``_reconcile_pending_confirmation``, ``_finalize_or_redrive``, ``_reconcile_job_terminal_signal``,
    ``_reconcile_workload_state`` and its holds) -- a pure decomposition, not a behaviour change. Each
    step's own incident history moved WITH it, into the helper that owns that branch.

    phaze-bk9el.8: the six parameters below (unchanged from the caller's perspective, ``kueue.py``
    threads them positionally) are bundled ONCE, here, into a :class:`_RowReconcile` and passed as that
    single object to every helper from this point down -- see the class docstring for which fields were
    deliberately left OUT and why.
    """
    row = _RowReconcile(ctx=ctx, session=session, cloud_job=cloud_job, cap=cap, tally=tally, kube=kube)
    name = cloud_job.kueue_workload
    if not name:
        # phaze-d28sn: a row with no Job is either waiting out a charged re-drive's backoff (``redrive_after``
        # set, nothing enqueued yet) or pending confirmation of a submit that IS enqueued.
        if cloud_job.redrive_after is not None:
            await _reconcile_backoff(row)
        else:
            await _reconcile_pending_confirmation(row)
        return

    # WR-01: a vanished Job (real kube 404 -> NotFoundError; fake seam -> None) on an in-flight row is a
    # no-callback terminal, NOT a transient error. Route it to the bounded re-drive / at-cap spill-back
    # handler instead of letting NotFoundError bubble to the per-row guard, where it would be rolled back
    # and skipped every tick -- leaving the row stuck in-flight forever (e.g. a Failed Job GC'd by
    # ttlSecondsAfterFinished before reconcile read it, or an enqueue that raised after the attempt commit).
    try:
        job = await kube_staging.get_job(name, kube)
    except kr8s.NotFoundError:
        job = None
    if job is None:
        # phaze-2o8p: distinguish a callback-completed-then-TTL-GC'd Job from a genuine no-callback
        # terminal -- ``_finalize_or_redrive`` records the former as the SUCCESS it is (its Job was reaped
        # by ttlSecondsAfterFinished before this lagging tick read it) instead of re-driving an
        # already-analyzed file against a staged object the success callback already deleted. There are no
        # pods left to classify here, so no node-loss probe.
        await _finalize_or_redrive(row, name, no_pod_marker=FAILURE_JOB_VANISHED)
        return

    # 1. Job terminal signals first -- the Job is the source of truth for succeeded-vs-failed.
    if await _reconcile_job_terminal_signal(row, job, name):
        return

    # 2. Not terminal -> read the paired Kueue Workload for admission state (D-02 by job-uid).
    uid = str(getattr(getattr(job, "metadata", None), "uid", "") or "")
    workload = await kube_staging.get_workload_for(uid, kube) if uid else None
    if workload is None:
        # Admission state unreadable this tick (label miss + owner-ref miss) -> stay in-flight, no-op.
        await session.commit()  # WR-01: no mutation, but release the per-row advisory lock (Pitfall 2).
        return

    await _reconcile_workload_state(row, job, workload, name)


async def reconcile_cloud_jobs(ctx: dict[str, Any]) -> dict[str, int]:
    """Reconcile every backend's in-flight ``cloud_job`` rows per-backend; return an aggregate tally.

    The every-minute cron body (D-01/D-03; phaze-i3pkb.1), Phase-69 SCHED-05 form: dispatch reconcile PER-BACKEND
    (``for b in resolve_backends(cfg): await b.reconcile(session, ctx)``) instead of a single global
    ``select(CloudJob WHERE status IN {SUBMITTED, RUNNING})`` query. Removing that global un-scoped query
    closes the double-owner vector: a compute ``cloud_job`` row's PRIMARY terminalization stays its
    ``/pushed``/``/mismatch``/``/failed`` callback path -- ``ComputeAgentBackend.reconcile`` only reaps
    the AGE-STRANDED rows those callbacks never reach (phaze-j7m18); ``LocalBackend.reconcile`` stays a
    genuine no-op (local completion is synchronous). The Kueue rows are owned by
    ``KueueBackend.reconcile`` (backend_id-scoped, per-row advisory-locked). Each backend's tally is
    aggregated into the cron's return dict (same shape); the per-row guard + delete-after-record
    ordering + "never raise out of the cron" discipline live inside each backend's ``reconcile``
    (KSUBMIT-03: still never writes a result).

    ``resolve_backends`` is imported FUNCTION-LOCALLY (deferred) because ``services.backends`` does a
    module-top ``from phaze.tasks.reconcile_cloud_jobs import _reconcile_one`` -- a module-top import
    here would be a ``backends -> reconcile_cloud_jobs -> backends`` collection-time ImportError.
    """
    from phaze.services.backends import resolve_backends  # noqa: PLC0415 -- deferred to break the backends<->reconcile_cloud_jobs import cycle

    cfg = cast("ControlSettings", effective_settings(get_settings()))
    tally = {
        "reconciled": 0,
        "succeeded": 0,
        "failed": 0,
        "redriven": 0,
        "inadmissible": 0,
        "pending": 0,
        "running": 0,
        # phaze-pe41d: aggregated even though the fold below tolerates a missing key (``.get(key, 0)``)
        # -- listed explicitly so this dict stays the single place naming every tally key, matching
        # every other key here.
        "unknown_workload_disposition": 0,
        # phaze-j0ixx: unreachable-control-plane rows spilled uncharged because their backend is held.
        "unreachable_held": 0,
        # phaze-d28sn: rows waiting out a charged re-drive's backoff this tick (including the tick that charged it).
        "backoff_held": 0,
    }

    async with ctx["async_session"]() as session:
        for backend in resolve_backends(cfg):
            backend_tally = await backend.reconcile(session, ctx)
            # Kueue and Compute return per-backend tallies; Local's reconcile is a genuine no-op (None).
            if backend_tally:
                for key, value in backend_tally.items():
                    tally[key] = tally.get(key, 0) + value

    logger.info("reconcile_cloud_jobs complete", **tally)
    return tally
