"""Read-only observation and pure state classification for cloud-job reconciliation.

This module names what the reconciliation controller can observe without deciding or applying any
side effect.  It may read Kubernetes and PostgreSQL state, but it does not mutate ORM rows, commit or
roll back transactions, enqueue work, delete Jobs or staged objects, or invoke backend adapters.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import kr8s
from sqlalchemy import select

from phaze.models.analysis import AnalysisResult
from phaze.services import kube_staging


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.config_backends import KubeConfig
    from phaze.models.cloud_job import CloudJob


# PINNED (phaze-pe41d) against real Kueue Workload API source at v0.19.0 -- the CONFIRMED deployed
# release (operator-authorized read-only ``kubectl``, recorded on phaze-pe41d and phaze-tkkor: image
# ``registry.k8s.io/kueue/kueue:v0.19.0``, feature gates ``DisableWaitForPodsReady=true`` only). Also
# cross-checked against v0.5.0 (oldest stable tag carrying the v1beta1 package) through the latest
# stable tag (v0.19.6, checked before the deployed-version measurement came back and re-verified
# byte-identical to v0.19.0 for every string here) -- the string values below are unchanged across
# that whole range (see tests/analyze/services/backends/_kueue_k8s_reason_vocabulary.py's docstring
# for the detail). Replaces a proxy (``tests/kube_fakes.py``, "exercising every Kueue
# admission/terminal transition with ZERO HTTP") that stood in for this vocabulary with no check
# against any real, versioned source.
# ``_TYPE_*`` are ``WorkloadQuotaReserved`` / ``WorkloadAdmitted`` / ``WorkloadEvicted``
# (``apis/kueue/v1beta1/workload_types.go``, identical string values in v1beta2); ``_REASON_PENDING``
# / ``_REASON_INADMISSIBLE`` are the LEGACY ``WorkloadPending`` / ``WorkloadInadmissible`` reasons for
# ``QuotaReserved=False`` -- CONFIRMED what production actually emits (the
# ``UnadmittedWorkloadsObservability`` feature gate that would replace them with granular reasons,
# e.g. ``WaitingForQuota``/``NoMatchingFlavor``/``Suspended``, is measured OFF on the real cluster
# today), but that gate is enableable by the operator on this exact deployed release without any
# upgrade -- this is the one KNOWN drift risk that is not closed by the v0.5.0->v0.19.6 cross-check
# above, and it is version-independent, not a "confirm the version" problem. See
# ``tests/vendor/kueue-v0.19.0/workload_types.go``,
# ``tests/analyze/services/backends/_kueue_k8s_reason_vocabulary.py`` and
# ``tests/analyze/services/backends/test_kueue_k8s_reason_vocabulary.py``. THE DRIFT THIS BEAD WORRIES
# ABOUT IS NOT HYPOTHETICAL: if that feature gate is (or becomes) enabled, every Kueue Workload will
# start reporting a granular reason phaze does not recognise, and ``classify_workload`` below falls
# through to :attr:`WorkloadDisposition.UNKNOWN` -- now surfaced loudly (see
# ``_reconcile_workload_state`` in ``reconcile_cloud_jobs.py``) rather than a silent held row.
_TYPE_QUOTA_RESERVED = "QuotaReserved"
_TYPE_ADMITTED = "Admitted"
_TYPE_EVICTED = "Evicted"
_REASON_PENDING = "Pending"
_REASON_INADMISSIBLE = "Inadmissible"

# PINNED (phaze-pe41d) as ``batchv1.JobComplete`` / ``batchv1.JobFailed`` in
# ``staging/src/k8s.io/api/batch/v1/types.go`` at Kubernetes v1.36.2 -- see
# ``tests/vendor/kubernetes-v1.36.2/reason_vocabulary.go``.
_JOB_CONDITION_COMPLETE = "Complete"
_JOB_CONDITION_FAILED = "Failed"

# The only age bound on submission bookkeeping. It is not a run deadline.
PENDING_SUBMIT_CONFIRMATION_SECONDS = 3600

# An un-suspended Job with no active or listed pod is held until this probe elapses.
NO_POD_PROBE_SECONDS = 900


class JobDisposition(StrEnum):
    """Observed Job states in their load-bearing precedence order."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    IN_FLIGHT = "in_flight"


class WorkloadDisposition(StrEnum):
    """Observed Kueue Workload states before any reconciliation effect is selected."""

    EVICTED = "evicted"
    INADMISSIBLE = "inadmissible"
    PENDING = "pending"
    ADMITTED = "admitted"
    QUOTA_RESERVED = "quota_reserved"
    UNKNOWN = "unknown"


class PendingConfirmationDisposition(StrEnum):
    """Whether submission bookkeeping is still inside its confirmation window."""

    FRESH = "fresh"
    EXPIRED = "expired"


class Wedge(NamedTuple):
    """A terminalizing pod verdict and whether node loss caused it."""

    reason: str
    node_loss: bool


class TerminalFailure(NamedTuple):
    """Why a no-callback terminal ended: the pod's terminated exit code and reason, or a marker (phaze-1xngw).

    ``exit_code`` is ``None`` whenever no container terminated; ``reason`` is then an explicit marker
    or the pod-state summary, never empty.
    """

    exit_code: int | None
    reason: str


def row_age_seconds(cloud_job: CloudJob) -> float:
    """Return seconds since the row's last transition, accepting naive or aware timestamps."""
    now = datetime.now(UTC)
    updated = cloud_job.updated_at
    if updated.tzinfo is None:
        now = now.replace(tzinfo=None)
    return (now - updated).total_seconds()


def job_counter(job: Any, key: str) -> int:
    """Read a Job status counter, defaulting malformed or absent values to zero."""
    status = getattr(job, "status", None) or {}
    try:
        return int(status.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def job_has_true_condition(job: Any, cond_type: str) -> bool:
    """Return whether a Job has a condition of ``cond_type`` with status ``True``."""
    status = getattr(job, "status", None) or {}
    return any(cond.get("type") == cond_type and cond.get("status") == "True" for cond in status.get("conditions", []) or [])


def workload_condition(workload: Any, cond_type: str) -> dict[str, Any] | None:
    """Return the first Kueue Workload condition of ``cond_type``."""
    status = getattr(workload, "status", None) or {}
    for condition in status.get("conditions", []) or []:
        if condition.get("type") == cond_type:
            return cast("dict[str, Any]", condition)
    return None


def condition_true(condition: dict[str, Any] | None) -> bool:
    """Return whether a present Job or Workload condition has status ``True``."""
    return condition is not None and condition.get("status") == "True"


def quota_hold_reason(quota_reserved: dict[str, Any] | None) -> Any:
    """Return the reason of a ``QuotaReserved=False`` condition, otherwise ``None``."""
    if quota_reserved is None or quota_reserved.get("status") != "False":
        return None
    return quota_reserved.get("reason")


def classify_job(job: Any) -> JobDisposition:
    """Classify a Job, preserving callback-compatible success primacy over failure."""
    if job_counter(job, "succeeded") >= 1 or job_has_true_condition(job, _JOB_CONDITION_COMPLETE):
        return JobDisposition.SUCCEEDED
    if job_counter(job, "failed") >= 1 or job_has_true_condition(job, _JOB_CONDITION_FAILED):
        return JobDisposition.FAILED
    return JobDisposition.IN_FLIGHT


def classify_workload(workload: Any) -> WorkloadDisposition:
    """Classify Kueue conditions in the controller's established transition order."""
    if condition_true(workload_condition(workload, _TYPE_EVICTED)):
        return WorkloadDisposition.EVICTED

    quota_reserved = workload_condition(workload, _TYPE_QUOTA_RESERVED)
    hold_reason = quota_hold_reason(quota_reserved)
    if hold_reason == _REASON_INADMISSIBLE:
        return WorkloadDisposition.INADMISSIBLE
    if hold_reason == _REASON_PENDING:
        return WorkloadDisposition.PENDING

    if condition_true(workload_condition(workload, _TYPE_ADMITTED)):
        return WorkloadDisposition.ADMITTED
    if condition_true(quota_reserved):
        return WorkloadDisposition.QUOTA_RESERVED
    return WorkloadDisposition.UNKNOWN


def classify_pending_confirmation(age_seconds: float) -> PendingConfirmationDisposition:
    """Classify the only age-bounded state: a row with no confirmed Job name."""
    if age_seconds <= PENDING_SUBMIT_CONFIRMATION_SECONDS:
        return PendingConfirmationDisposition.FRESH
    return PendingConfirmationDisposition.EXPIRED


def classify_pod_wedge(job: Any, pods: list[Any], *, now: datetime) -> Wedge | None:
    """Classify a provably dead pod state without reading external state or causing effects."""
    verdict = kube_staging.classify_job_pods(pods, now=now)
    if verdict is kube_staging.PodLiveness.ALIVE:
        return None
    if verdict in (kube_staging.PodLiveness.NODE_LOST, kube_staging.PodLiveness.DEAD_BEFORE_START, kube_staging.PodLiveness.UNSCHEDULABLE):
        return Wedge(f"{verdict.value} ({kube_staging.describe_job_pods(pods)})", verdict is kube_staging.PodLiveness.NODE_LOST)
    if pods or job_counter(job, "active") != 0 or kube_staging.job_is_suspended(job):
        return None
    started = kube_staging.job_started_at(job)
    if started is None or (now - started).total_seconds() <= NO_POD_PROBE_SECONDS:
        return None
    return Wedge("no_pod (job un-suspended with zero active pods past the probe)", False)


def terminal_node_loss_reason(pods: list[Any]) -> str | None:
    """Classify whether terminal Job pods prove that their node took them."""
    if kube_staging.classify_job_pods(pods) is not kube_staging.PodLiveness.NODE_LOST:
        return None
    return f"node_lost ({kube_staging.describe_job_pods(pods)})"


def terminal_failure(pods: list[Any]) -> TerminalFailure | None:
    """Return the analyze container's terminated ``exitCode`` and ``reason`` from a Job's pods (phaze-1xngw).

    ``None`` when there is no pod at all, so the caller records its own explicit marker. When pods
    exist but no container has terminated (a fatal waiting reason, a pod lost with its node) the exit
    code is ``None`` and the reason is the pod-state summary. With several terminated containers the
    most recent ``finishedAt`` wins; an unreadable one sorts first.
    """
    if not pods:
        return None
    latest: tuple[str, TerminalFailure] | None = None
    for pod in pods:
        status = getattr(pod, "status", None) or {}
        for container in status.get("containerStatuses", []) or []:
            terminated = (container.get("state") or {}).get("terminated")
            if not terminated:
                continue
            exit_code = terminated.get("exitCode")
            failure = TerminalFailure(exit_code if isinstance(exit_code, int) else None, str(terminated.get("reason") or "terminated"))
            finished = str(terminated.get("finishedAt") or "")
            if latest is None or finished >= latest[0]:
                latest = (finished, failure)
    if latest is not None:
        return latest[1]
    return TerminalFailure(None, kube_staging.describe_job_pods(pods))


async def observe_terminal_failure(name: str, kube: KubeConfig) -> TerminalFailure | None:
    """Read terminal Job pods best-effort and return their terminated exit status, or None when none is readable.

    Like :func:`observe_terminal_node_loss_reason` this runs on a terminal the caller has already
    decided on, so a kube failure degrades to ``None`` (recorded as a marker) rather than aborting it.
    """
    pods: list[Any] = []
    with contextlib.suppress(Exception):
        pods = await kube_staging.list_pods_for_job(name, kube)
    return terminal_failure(pods)


async def observe_terminal_node_loss_reason(name: str, kube: KubeConfig) -> str | None:
    """Read terminal Job pods best-effort and return a node-loss classification."""
    pods: list[Any] = []
    with contextlib.suppress(Exception):
        pods = await kube_staging.list_pods_for_job(name, kube)
    return terminal_node_loss_reason(pods)


async def observe_job_gone(name: str | None, kube: KubeConfig) -> bool:
    """Return whether the named Job is absent; a phantom row is trivially gone."""
    if name is None:
        return True
    try:
        job = await kube_staging.get_job(name, kube)
    except kr8s.NotFoundError:
        return True
    return job is None


async def observe_pod_wedge_reason(job: Any, name: str, kube: KubeConfig) -> Wedge | None:
    """Read a Job's pods and classify whether positive evidence proves they are not working."""
    pods = await kube_staging.list_pods_for_job(name, kube)
    return classify_pod_wedge(job, pods, now=datetime.now(UTC))


async def observe_analysis_completed(session: AsyncSession, cloud_job: CloudJob) -> bool:
    """Return whether the authoritative analysis callback completed THIS cloud chain's file.

    A completion counts only when it is not older than ``cloud_job.created_at`` (phaze-8zf3w). A
    re-analysis hold is written over a file that already has a completed analysis; reading bare
    ``analysis_completed_at IS NOT NULL`` would take that OLD result for the callback of the current
    attempt, so a vanished Job would be recorded SUCCEEDED with no re-analysis done and a wedged pod
    would never be terminalized. ``created_at`` is the same chain epoch the drain's
    :func:`~phaze.services.stage_status.hold_superseded_clause` reads. A first-pass file is unaffected:
    its only completion is the callback of an attempt that started after the row was created.
    """
    completed_at = (
        await session.execute(select(AnalysisResult.analysis_completed_at).where(AnalysisResult.file_id == cloud_job.file_id))
    ).scalar_one_or_none()
    return completed_at is not None and completed_at >= cloud_job.created_at
