"""Per-file sidecar for cloud staging, submission, and reconciliation.

One row per file (unique FK to ``files.id`` -- one active cloud burst per file) tracking the
ephemeral S3 staging object: its ``s3_key`` (file_id-scoped), the stage ``status`` (a
DB-checked enum), and the multipart ``upload_id`` so the control plane can complete/abort the
upload. The control plane presigns the PUT/GET and deletes the object; this
row is the durable record of where the bytes live and what stage the burst is in.

Kubernetes bursts also record the workload name, bounded analysis and node-loss re-drive counters,
admission phase, and inadmissibility alert state. Node loss remains a separate budget because an
infrastructure failure must not consume a file's analysis-failure attempts.

The ``status`` column is a string-backed :class:`CloudJobStatus` StrEnum (FileState precedent):
new members need no enum migration, only the CHECK-constraint membership list. ``created_at`` /
``updated_at`` come from :class:`TimestampMixin` -- do not redeclare them here.
"""

from datetime import datetime
import enum
import uuid

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from phaze.models.base import Base, TimestampMixin


class CloudJobStatus(enum.StrEnum):
    """Stage of the S3 staging upload for a file (string-backed; FileState precedent).

    String-backed so future members (e.g. a download/verify stage) need only the CHECK
    membership list updated, not a Postgres enum-type migration. The DB CHECK constraint
    (``ck_cloud_job_status_enum``) is the authoritative membership gate.
    """

    UPLOADING = "uploading"
    UPLOADED = "uploaded"
    FAILED = "failed"
    # The reconcile cron drives a
    # cloud_job row SUBMITTED -> RUNNING -> SUCCEEDED (or FAILED); only the CHECK membership
    # list changes (string-backed, no Postgres enum-type migration).
    SUBMITTED = "submitted"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    # An awaiting file carries a cloud_job row
    # status='awaiting' (s3_key/upload_id NULL). String-backed -- only the CHECK membership list widens,
    # no Postgres enum-type migration. 'awaiting' is 8 chars, fits status String(16).
    AWAITING = "awaiting"


class CloudPhase(enum.StrEnum):
    """Kueue admission progression for a Kubernetes cloud burst.

    ORTHOGONAL to the ``inadmissible`` fault flag: ``cloud_phase`` tracks how far a Job has
    progressed through Kueue admission (quota wait -> admitted -> running -> finished), NOT
    whether the LocalQueue is misconfigured. NULL for a1/local rows (admission is k8s-only).
    The DB CHECK constraint (``ck_cloud_job_cloud_phase_enum``) is the authoritative membership
    gate; new members need only the CHECK list updated, not a Postgres enum-type migration.
    """

    QUEUED_BEHIND_QUOTA = "queued_behind_quota"
    ADMITTED = "admitted"
    RUNNING = "running"
    FINISHED = "finished"


class CloudJob(TimestampMixin, Base):
    """One row per file_id tracking an ephemeral cloud burst."""

    __tablename__ = "cloud_job"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Unique FK to files.id: one active cloud burst per file (metadata.py precedent).
    file_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("files.id"), unique=True, nullable=False)
    # file_id-scoped staging key in the bucket (KSTAGE-04). D-08: now nullable -- a compute
    # burst carries no S3 object (it rsync-pushes over Tailscale), so its cloud_job row leaves s3_key NULL;
    # Kueue/S3-staged rows still stamp it as before.
    s3_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # String-backed CloudJobStatus; the DB CHECK below is the membership gate.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # Multipart upload id so the control plane can complete/abort the upload (D-01); NULL until
    # the multipart upload is initiated.
    upload_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # D-09: the Kueue/Job name stamped at submit; the reconcile cron looks the Job up
    # by this name. NULL until the file is submitted to Kube.
    kueue_workload: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Bounded re-drive counter (D-08): incremented on each Failed/Evicted re-submit; once it
    # exceeds cloud_submit_max_attempts the file is marked ANALYSIS_FAILED.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    # phaze-1q4g: the SECOND, independent re-drive budget -- re-drives taken because the pod died WITH
    # ITS NODE (kube_staging.PodLiveness.NODE_LOST), which deliberately do NOT charge ``attempts``.
    # An infra fault is not the file's fault, so it must not spend the file's analyze retry budget;
    # but "not charged" was silently reading as "not bounded", and a file that reliably takes the burst
    # node down is exactly the case where an unbounded re-drive is worst (one file, eight pods, five
    # days -- spike phaze-wcrb §5). Bounded by ``cloud_node_loss_max_redrives``, separately from
    # ``cloud_submit_max_attempts``, so the two causes stay distinguishable in the row itself: a row
    # with attempts=3/node_loss_redrives=0 failed three analyses, one with attempts=0/
    # node_loss_redrives=1 lost a node once. Total pods per row is bounded by
    # 1 + cloud_submit_max_attempts + cloud_node_loss_max_redrives.
    node_loss_redrives: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    # phaze-mwbz3: durable carry for a node-loss verdict classified WHILE the still-terminating re-drive
    # deferral is waiting (``reconcile_cloud_jobs._handle_no_callback_terminal``, the "prior Job still
    # terminating" branch). That deferral commits with no OTHER row mutation to release the per-row
    # advisory lock (phaze-nq3c) and returns for a later tick to re-decide; the pod-list classification
    # that produced the verdict is a per-call, in-memory-only argument, so without a durable copy it dies
    # with the stack frame. If the Job finishes vanishing before the next tick, ``_reconcile_one`` re-enters
    # through the vanished-Job branch, which has no pods left to classify and passes no verdict at all --
    # this column is what lets that re-entry still charge ``node_loss_redrives`` instead of silently
    # falling through to the looser ``attempts`` ceiling (the whole defect phaze-1q4g bounds). NULL means
    # "no pending verdict"; set to the classified reason string on a deferral, cleared the moment a re-drive
    # actually charges a budget or the row leaves in-flight (spill to 'awaiting'). Free-text (mirrors
    # ``_terminal_node_loss_reason``'s ``f"node_lost ({...})"`` shape) rather than a boolean so the
    # eventually-charged re-drive's log line still carries the original pod evidence.
    node_loss_pending: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Drives the D-06 operator alert: set when the Kueue Workload is Inadmissible (never enters
    # the re-drive cap path).
    inadmissible: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false", default=False)
    # phaze-zy3jk (migration 102): true on a hold ``phaze backfill reanalyze-completed`` wrote, false on every other row
    # (and every row that predates the column). ``--cancel`` releases exactly the holds carrying it, plus the older
    # bucket A/B-shaped holds. Reset by any plain hold over the same row, so a later first-pass hold is never mistaken.
    reanalysis: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false", default=False)
    # D-04: the Kueue admission progression (queued_behind_quota -> admitted -> running ->
    # finished). NULL for a1/local rows (admission is k8s-only); kept ORTHOGONAL to ``inadmissible``.
    cloud_phase: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # D-06: config-derived backend registry id stamped at dispatch (per-backend in-flight
    # accounting substrate, BACK-02). NULLABLE with NO backfill -- the a1/k8s paths were never deployed
    # live so there are ~zero rows to migrate, and a migration cannot know a registry entry id; new rows
    # stamp it going forward. Plain free-text (no CHECK/enum).
    backend_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # D-01/D-06: records which ``BucketConfig.id`` staged the current object (MKUE-04).
    # NULLABLE with NO backfill -- the a1/k8s paths were never deployed live (~zero rows) and a
    # migration cannot know a per-file bucket choice; new rows stamp it going forward. Plain
    # free-text (no CHECK/enum). The recorded value is AUTHORITATIVE -- presign/cleanup READ it,
    # never re-derive. ``unique(file_id)`` (L72) is preserved -- cloud_job stays one-row-per-file (D-02).
    staging_bucket: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # phaze-w15ju: the BOUNDED TELEMETRY WORKER SLOT this burst Job's pod exports under, allocated by
    # the controller at submit and injected into the Job env as ``PHAZE_TELEMETRY_SLOT``.
    #
    # **Why the controller and not the pod.** Concurrent analysis producers must carry distinct
    # ``service.instance.id`` values or a collector's Prometheus exporter keeps one series per identity
    # and takes the last write -- measured, that produced a DECREASING cumulative counter and an
    # ``increase()`` 84.4% above the truth, growing to 221.5% over twice the exports
    # (``docs/telemetry/concurrent-identity.md``). The host lane allocates its slot in the one process
    # that bounds its concurrency (``phaze.telemetry.slots.SlotPool``). A burst-lane child runs in a
    # one-shot Kueue pod that is Postgres-less and shares no memory with its peers, so the only seat
    # that can see every competitor is the controller -- and the only place its decision survives a
    # controller restart is this column.
    #
    # **OCCUPANCY IS DERIVED FROM ``status``, WHICH IS WHY NOTHING HAS TO RELEASE A SLOT.**
    # ``burst_telemetry_slots.allocate_slot`` reads the held set as "the slots on OTHER cloud_job rows
    # whose status is in ``backends.base.IN_FLIGHT``". So the instant a row leaves the in-flight set --
    # succeeded, failed, or spilled back to 'awaiting' by the reconcile cron or
    # ``KueueBackend._reap_stranded_staging`` -- its slot is free, by construction and with no writer
    # to forget. A crashed or evicted pod leaks nothing: the same reconcile tick that terminalizes its
    # row frees its slot. That is the property acceptance 1 asks for, and an explicit free list
    # persisted here could not have it -- every terminal writer would need a release call, and the one
    # that was missed would shrink the pool permanently.
    #
    # The value is deliberately NOT cleared on terminalization: it is inert (the query filters on
    # status) and it is the post-mortem record of which identity a finished Job's counters landed on.
    # A re-submit re-allocates rather than trusting a stale value -- see ``allocate_slot``.
    telemetry_slot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # phaze-1xngw: the most recent no-callback terminal the reconcile cron observed, written on every
    # re-drive and at-ceiling spill (``reconcile_cloud_jobs``). The cron deletes the Job on both paths,
    # so without these the pod's exit status is gone within a minute (spike phaze-79mu7 could read it
    # only from the node's containerd journal). ``last_exit_code`` is the analyze container's
    # ``state.terminated.exitCode`` (``job_runner.EXIT_*``) and ``last_failure_reason`` its
    # ``terminated.reason``; when no terminated container exists the exit code is NULL and the reason
    # is an explicit marker (``job_vanished`` / ``pending_confirmation_expired`` / ``pod_not_found``)
    # or the pod-state summary. Never cleared: a re-submit keeps the previous failure visible while
    # the next attempt runs, and the spilled 'awaiting' row keeps the one that exhausted its budget.
    last_exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # phaze-d28sn: when a CHARGED re-drive may enqueue its fresh submit. Set by the reconcile cron in the
    # same commit that charges the attempt and deletes the failed Job (``last_failed_at`` + the
    # ``cloud_redrive_backoff_sec`` entry for that attempt); while it is in the future the row waits
    # SUBMITTED with no ``kueue_workload``, keeping its burst-lane slot and charging nothing more.
    # Cleared when the resubmit is enqueued and whenever the row leaves in-flight. It is what tells a
    # waiting row from a pending-confirmation one: both have no Job, but only the latter has a submit queued.
    redrive_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Kubernetes Job startTime for the current attempt, independent of mutable updated_at.
    # Cleared on re-submit so a retry cannot inherit its predecessor's elapsed time.
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # Bare name "status_enum"; the ck_%(table_name)s_%(constraint_name)s convention re-prefixes it.
        CheckConstraint(
            "status IN ('uploading', 'uploaded', 'submitted', 'running', 'succeeded', 'failed', 'awaiting')",
            name="status_enum",
        ),
        CheckConstraint(
            "cloud_phase IN ('queued_behind_quota', 'admitted', 'running', 'finished')",
            name="cloud_phase_enum",
        ),
        # phaze-w15ju: a telemetry slot is an index into a bounded pool, so a negative one is
        # meaningless. The UPPER bound is deliberately NOT here: it is the sum of the kueue backends'
        # configured caps, which lives in backends.toml and can be raised without a migration.
        CheckConstraint("telemetry_slot IS NULL OR telemetry_slot >= 0", name="telemetry_slot_nonnegative"),
        # PERF-01, migration 032: awaiting-lookup partial index mirroring migration 032.
        Index("ix_cloud_job_awaiting", "file_id", postgresql_where=text("status = 'awaiting'")),
    )
