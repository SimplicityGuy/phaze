"""PUT /api/internal/agent/analysis/{file_id} -- idempotent audio-analysis upsert (Phase 26 D-26).

Mirrors `agent_metadata.py` exactly: `pg_insert` + `on_conflict_do_update` with
`exclude_unset` semantics (Phase 25 CR-01 fix). Natural key:
`AnalysisResult.file_id` (unique=True per models/analysis.py:19).

Storage representation: `AnalysisResult.mood` is a `String(50)` summary.
`AnalysisResult.style` is a JSONB array of typed name/score objects, while
`dominant_style` is a `String(50)` duration-modal label. An old agent's score
dict is converted to the ranked array during a rolling upgrade (phaze-z66hq).

Overflow funnel: D-26's wire schema also includes `danceability` and `energy`
fields that have no dedicated column on `AnalysisResult` yet. The handler
funnels any wire field without a backing column into the existing `features`
JSONB column, so the wire contract is honored end-to-end without a migration
this phase. Plan 11's process_file rewrite produces the same wire shape; a
future migration can promote these to dedicated columns.

PK NOTE: `AnalysisResult.id` has a Python-only `default=uuid.uuid4`, which fires
only through ORM `session.add()`, NOT through `pg_insert(...).values()`. We
therefore stamp `payload["id"] = uuid.uuid4()` explicitly so a fresh INSERT
doesn't raise `NotNullViolationError`. `ON CONFLICT DO UPDATE` preserves the
existing row's id (`excluded.id` is not in the SET clause).

NULL-GUARD FOR A CONCURRENTLY-DELETED FileRecord (request_guards.py rules 3-5, phaze-wn1l):
`AnalysisResult.file_id` is a bare `ForeignKey("files.id")` with NO `ondelete`, and
`services/scan_deletion.delete_scan_cascade` can remove a file's row (and cascade its
analysis row) while a multi-hour `process_file` run is still in flight -- the cascade's
own docstring elects this as "the correct, cheap place for that race to resolve", but
nothing on THIS end previously handled the resulting `ForeignKeyViolation`. Every write
in this module that upserts an `AnalysisResult` row (`put_analysis`,
`post_analysis_progress`, `report_analysis_failed`) now runs its `pg_insert` through
`request_guards.execute_guarding_vanished_file`, which wraps it in a
`session.begin_nested()` SAVEPOINT and maps a caught `IntegrityError` to a clean 200
hold -- mirroring `agent_push.py`'s vanished-FileRecord branch -- rather than letting an
unhandled 500 propagate. A 200 (not 404) is deliberate: `agent_client.py`'s retry
predicate treats 4xx as non-retryable but 5xx as retryable, so a 404 here would still
have looked like a transient server error to a caller checking only the status family,
burning the same wasted re-analysis this guard exists to stop. (`execute_guarding_vanished_file`
also replaces `agent_metadata.py`'s identical try/except -- phaze-bk9el.9 consolidated the two
five-call-site duplicates into the one helper.)
"""

from typing import TYPE_CHECKING, Annotated, Any, cast
import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
import structlog

from phaze.config import get_settings
from phaze.database import get_session
from phaze.models.agent import Agent
from phaze.models.analysis import AnalysisBeatGrid, AnalysisEmbedding, AnalysisResult, AnalysisSubwindow, AnalysisWindow
from phaze.models.cloud_job import CloudJob, CloudJobStatus
from phaze.models.set_profile import SetProfile
from phaze.routers.agent_auth import get_authenticated_agent
from phaze.routers.request_guards import execute_guarding_vanished_file
from phaze.schemas.agent_analysis import (
    AnalysisFailurePayload,
    AnalysisFailureResponse,
    AnalysisProgressPayload,
    AnalysisProgressResponse,
    AnalysisWindowPayload,
    AnalysisWritePayload,
    AnalysisWriteResponse,
    BeatGridPayload,
    SubwindowPayload,
)
from phaze.services import s3_staging
from phaze.services.agent_upsert import build_field_lww_set_clause
from phaze.services.analysis_embedding_store import replace_embeddings
from phaze.services.bulk_insert import chunk_rows
from phaze.services.pg_text import sanitize_pg_text
from phaze.services.scheduling_ledger import clear_ledger_entry
from phaze.services.set_projection import build_profile
from phaze.services.set_projection_writer import CURRENT_PROJECTION_VERSION, annotate_window_rows, build_set_profile_upsert_statement, logged_sources


if TYPE_CHECKING:
    from phaze.config import ControlSettings


logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/internal/agent/analysis", tags=["agent-internal"])

# Phase 81 (FAIL-01, D-07): bound the persisted analyze-failure detail to the payload's wire bound.
# `analysis.error_message` is `Text` (unbounded), so truncate the composed `reason: error` string
# defensively before persist -- the same DoS-via-huge-string class the `error` field's max_length caps.
# Mirrors agent_metadata.py's `_ERROR_MESSAGE_MAX` (FAIL-02) so both failure writers share the bound.
_ERROR_MESSAGE_MAX = 2000

# Columns that physically exist on the `analysis` table. Wire-format fields
# accepted by AnalysisWritePayload but absent here (e.g. `danceability`,
# `energy`) are bundled into the `features` JSONB column instead -- the model
# stays unchanged this phase (no Alembic migration), while D-26's wire contract
# is fully honored end-to-end. Plan 11's process_file rewrite produces the same
# wire shape; a future migration can promote these to dedicated columns.
_ANALYSIS_COLUMN_FIELDS: frozenset[str] = frozenset(
    {
        "bpm",
        "musical_key",
        "mood",
        "style",
        "dominant_style",
        "fingerprint",
        "features",
        # Windowed-analysis progress counts -- dedicated columns (migration 021),
        # so these hit real columns instead of the `features` JSONB overflow (Pitfall 3).
        "fine_windows_analyzed",
        "fine_windows_total",
        "coarse_windows_analyzed",
        "coarse_windows_total",
        # phaze-sx6xf, migration 101: the decodable length of a file whose audio ends before its probed duration.
        "decodable_duration_sec",
    }
)


def _summarize_dict_to_string(value: dict[str, float]) -> str:
    """Convert ``dict[str, float]`` to ``"k=v,k=v,k=v"`` summary, top-3 by score, max 50 chars.

    Sort order: primary by ``-score`` (descending), secondary by ``key``
    (ascending alphabetical) for deterministic tiebreak when scores are equal
    (W6 invariant -- verified by `test_summarize_dict_to_string`). Hard 50-char
    cap matches the existing `AnalysisResult.mood` `String(50)` column.
    """
    items = sorted(value.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    summary = ",".join(f"{k}={v:.2f}" for k, v in items)
    return summary[:50]


async def _delete_staged_object_if_cloud(session: AsyncSession, file_id: uuid.UUID) -> None:
    """Delete the staged S3 object inline once the analysis result has landed (D-02, KSTAGE-04).

    Guarded on a ``cloud_job`` row existing for ``file_id``: an all-local file (no staging
    row) makes ZERO S3 calls -- no aiobotocore client is built and no S3 config is required, so
    deploys without object storage are completely unaffected (T-53-22). This is CRITICAL: the
    guard must short-circuit BEFORE any ``s3_staging`` call so the all-local path never raises
    on an unconfigured backend.

    MKUE-02: the delete acts on the RECORDED ``staging_bucket`` (resolved to its ``BucketConfig``,
    never re-derived). A row whose ``staging_bucket`` is NULL (a compute row with no S3 object, or an
    unstaged file) ALSO short-circuits with zero S3 calls -- mirroring the all-local guard.

    When a bucketed staging row IS present, the staged object is provably no longer needed once the
    result lands, so it is deleted (the delete half of KSTAGE-04). phaze-uoiw: both callers invoke this
    AFTER their ``session.commit()`` -- the analysis result is already DURABLY recorded (record-first
    discipline made literally true at the commit boundary, T-53-21), so a transient cleanup error is
    logged-and-swallowed and never risks the committed result. The bucket-lifecycle TTL (Plan 02) is
    the backstop for a missed delete; Phase 54's reconcile may invoke the same delete for an evicted
    Job. ``file_id`` is the PATH value only (AUTH-01).

    phaze-7jfgi: the guard SELECT below autobegins a NEW transaction on this session (SQLAlchemy's
    default autobegin), separate from the caller's already-committed one. Under PgBouncer SESSION
    mode the upstream server slot is pinned by the CHECKOUT, not by transaction state, so that new
    transaction must also be committed -- BEFORE the S3 call -- to release the connection. Mirrors
    agent_s3.py's phaze-1v37 capture-then-commit-then-S3 ordering: capture the values this function
    needs into locals, commit to release the connection, THEN make the S3 call, so a wedged S3
    endpoint never pins a pooled connection idle-in-transaction.
    """
    row = (await session.execute(select(CloudJob.id, CloudJob.staging_bucket).where(CloudJob.file_id == file_id))).first()
    if row is None:
        # All-local path: no staged object exists -> no S3 call, no client build (T-53-22).
        return
    bucket = s3_staging.resolve_bucket_config(cast("ControlSettings", get_settings()), row.staging_bucket)
    if bucket is None:
        # Compute / unstaged row: no S3 object was staged -> skip the S3 op cleanly (no client build).
        return
    # phaze-7jfgi: release the connection BEFORE the S3 round-trip -- the SELECT above took no row
    # lock (READ COMMITTED) and wrote nothing, so committing here just returns the pooled connection.
    await session.commit()
    try:
        await s3_staging.delete_staged_object(file_id, bucket)
    except Exception:
        # Record-first: the result is already written; a cleanup blip is logged, never raised,
        # so the recorded analysis result is preserved (T-53-21). The lifecycle TTL reaps the
        # object the inline delete missed.
        logger.warning("inline staged-object delete failed; lifecycle TTL will reap", file_id=str(file_id), exc_info=True)


async def _finalize_analysis_outcome(session: AsyncSession, file_id: uuid.UUID) -> None:
    """Shared post-write tail for both a successful analysis write (``put_analysis``) and a
    terminal analyze failure (``report_analysis_failed``): clear the agent-stage scheduling-ledger
    row, reap the file's inert ``awaiting`` cloud_job hold-over row, commit, then best-effort
    delete its staged S3 object if it has one. Callers have already written their own outcome
    (the AnalysisResult upsert) in the SAME transaction before calling this.

    Phase 45 (L-02): the ledger clear joins the caller's already-open transaction and is keyed
    from ``file_id`` alone -- the PATH value only, never a body field (AUTH-01 / T-45-05).
    ``clear_ledger_entry`` carries its own ownership guard (phaze-3yln), so a re-analysis
    re-enqueue that lands a fresh ledger + saq_jobs row for this key before this callback runs is
    not deleted here. phaze-9z49b: a local agent sends both callbacks from INSIDE its still-active
    ``process_file`` job, so the clear passes ``from_running_job`` -- otherwise that ``active`` row
    blocks it and every local analysis left its row for the ledger reaper. A compute-pod callback has
    no ``saq_jobs`` row for the key at all, so the flag changes nothing for it.

    D-14 reaper: the DELETE against the file's ``awaiting`` cloud_job row (D-05's conjunct, chosen
    over row deletion) joins the same transaction (no new commit) and is scoped to
    ``status='awaiting'``, leaving a SUCCEEDED/RUNNING row untouched -- without it
    ``ix_cloud_job_awaiting`` scans a monotonically growing dead set (phaze-9sqa). phaze-2mwyo:
    DELIBERATELY UNCHANGED even though this DELETE also destroys the row's ``attempts`` retry
    budget -- the durable per-file ``cloud_budget`` ledger (``services/cloud_budget.py``) now holds
    that budget instead, so narrowing this predicate to "preserve" it would be redundant.

    phaze-uoiw: the staged-object S3 delete runs strictly AFTER ``session.commit()``, not inside
    the transaction -- it is an irreversible external side effect, and running it pre-commit both
    risked deleting the staged object while a commit failure rolled back the recorded outcome
    (T-53-21) and pinned the pooled connection across a full S3 round-trip while holding this
    file's row locks. Best-effort: a miss is backstopped by the lifecycle TTL. No-op (zero S3
    calls) when no cloud_job row exists (all-local).
    """
    await clear_ledger_entry(session, f"process_file:{file_id}", from_running_job=True)
    await session.execute(delete(CloudJob).where(CloudJob.file_id == file_id, CloudJob.status == CloudJobStatus.AWAITING.value))
    await session.commit()
    await _delete_staged_object_if_cloud(session, file_id)


async def _replace_subwindows(session: AsyncSession, file_id: uuid.UUID, subwindows: list[SubwindowPayload]) -> None:
    """Replace this file's ``analysis_subwindow`` rows wholesale, in the caller's transaction (phaze-ek9zf).

    Same contract as :func:`_replace_analysis_windows`: DELETE then chunked INSERT on the CALLER's session,
    so re-analysis replaces rather than appends and a half-written set is never committed. The file id is
    the PATH value only (AUTH-01).
    """
    await session.execute(delete(AnalysisSubwindow).where(AnalysisSubwindow.file_id == file_id))
    rows = [{"file_id": file_id, **s.model_dump()} for s in subwindows]
    for chunk in chunk_rows(rows):
        await session.execute(pg_insert(AnalysisSubwindow).values(chunk))


async def _replace_beat_grid(session: AsyncSession, file_id: uuid.UUID, grid: BeatGridPayload) -> None:
    """Replace this file's ``analysis_beat_grid`` row, in the caller's transaction (phaze-ek9zf).

    ``beat_count`` is derived here from the stored array so the ``cardinality(beats) = beat_count`` CHECK can
    never disagree with it; the wire never carries it. An EMPTY grid is stored as a row with zero beats (a
    recorded "analyzed, no beats found"), not as an absent row.
    """
    await session.execute(delete(AnalysisBeatGrid).where(AnalysisBeatGrid.file_id == file_id))
    await session.execute(pg_insert(AnalysisBeatGrid).values(file_id=file_id, beats=grid.beats, beat_count=len(grid.beats), gaps=grid.gaps))


async def _replace_analysis_windows(session: AsyncSession, file_id: uuid.UUID, windows: list[Any], *, agent_id: str) -> None:
    """Replace this file's AnalysisWindow rows wholesale, in the caller's transaction.

    Called only when the wire body carried a ``windows`` key at all; an explicit empty list is a
    deliberate "clear the windows" and must not be confused with omission, which is why the caller
    tests ``is not None`` rather than truthiness.

    ATOMICITY: the DELETE and every insert chunk execute on the CALLER's session inside its
    transaction, alongside the aggregate upsert, so the replace stays all-or-nothing -- a
    half-written window set is never committed (it would read as a complete analysis).

    phaze-x1qr3.3: also computes and writes the per-window projection (``energy`` / ``camelot`` /
    ``mood_scores``) and upserts the file's ``set_profile`` row, in the SAME transaction as the
    window replace above -- "one projection, then everything rides it" (epic docstring). A
    projection failure must NEVER fail the analysis this callback is completing, split by failure
    DOMAIN (review finding 1): the pure computation (``annotate_window_rows`` / ``build_profile`` /
    building the upsert statement) is guarded by a plain try/except, since none of it touches the
    database; the ``set_profile`` upsert's EXECUTION is guarded by
    ``execute_guarding_vanished_file`` -- the SAME SAVEPOINT-based guard ``put_analysis``'s own
    aggregate upsert uses just below -- because ``set_profile.file_id`` carries the same
    ``ON DELETE CASCADE`` FK to ``files.id`` and can lose the same vanished-file race (phaze-wn1l).
    A bare try/except around the execute would catch the ``IntegrityError`` but leave the whole
    request transaction poisoned (request_guards.py rule 5), which is a worse failure than the one
    it was meant to absorb: the window insert just above would then fail to commit too.

    phaze-qj926: THE PROFILE IS REPLACED WHOLESALE WITH ITS WINDOWS -- the ``set_profile`` DELETE
    below runs unconditionally, in the same transaction and immediately after the window DELETE,
    so the only way a row survives this call is that the projection *just* rebuilt it from the
    windows this call *just* wrote. The previous version deleted nothing and relied on the upsert
    to overwrite, which made the surviving row correct only on the paths that reach the upsert.
    Two paths do not, and on both the stale row is UNREACHABLE by the repair the docstring used to
    promise ("left NULL/stale for ... the backfill to fill in"):

    - ``windows == []`` -- a deliberate clear. Every window row is deleted and the ``if windows:``
      block is skipped entirely, so the old profile survives describing windows that no longer
      exist. ``select_files_needing_projection`` scans FROM ``analysis_window``, so a file with no
      window rows is not a row the backfill can ever visit at all -- deleting the profile here is
      the only possible repair, not merely the tidiest one.
    - a projection failure (either try/except below, or a vanished-file hold on the upsert). The
      old profile survives at ``CURRENT_PROJECTION_VERSION`` over freshly-written windows whose
      projection columns are NULL, and that predicate matches only a MISSING or VERSION-BEHIND
      row -- so ``phaze backfill set-projection`` reports 0 projected and exits 0. Deleting first
      leaves exactly the "missing" state the predicate does select, and the next backfill run
      repairs the file from the stored windows with no re-analysis.

    Unconditional rather than per-branch on purpose: the invariant is then structural ("windows and
    the profile derived from them are replaced together"), so a failure branch added here later
    inherits it instead of having to remember it. Cost is a DELETE + INSERT where the happy path
    previously did an ``ON CONFLICT DO UPDATE``; nothing reads ``set_profile.created_at``, and the
    backfill still takes the update branch.
    """
    await session.execute(delete(AnalysisWindow).where(AnalysisWindow.file_id == file_id))
    await session.execute(delete(SetProfile).where(SetProfile.file_id == file_id))
    if windows:
        # pg_insert bypasses the Python-only `default=uuid.uuid4` PK, so stamp `id`
        # explicitly per row (mirrors the aggregate path above).
        rows = [{"id": uuid.uuid4(), "file_id": file_id, **w.model_dump()} for w in windows]

        # Compute BEFORE inserting: `annotate_window_rows` raises atomically (rows untouched on
        # failure -- see its docstring), so a failure here means every row inserted below simply
        # omits the three projection columns and they read their column default (NULL) -- exactly
        # the same "not yet projected" gap a file that has not reached this bead's code at all
        # would show, never a partially-annotated window set.
        projected = True
        try:
            annotate_window_rows(rows)
        except Exception:
            projected = False
            logger.warning("set_projection_window_annotate_failed", file_id=str(file_id), exc_info=True)

        # phaze-syxv: CHUNKED, because an explicit multi-row VALUES binds
        # `len(rows) * params_per_row` parameters in ONE statement and PostgreSQL's Bind
        # message caps that at int16 (32767) -- 2,730 rows at this model's 12 parameters,
        # BELOW the ~2,880 windows a 24h recording produces and 18x below the schema's own
        # 50,000 cap. `chunk_rows` derives the split from the rows' actual parameter count
        # (see services/bulk_insert.py), so adding a column cannot silently reintroduce it.
        # ATOMICITY: every chunk executes on THIS session inside the SAME transaction as the
        # aggregate upsert and the preceding DELETE, so the replace stays all-or-nothing --
        # a half-written window set is never committed (it would read as a complete analysis).
        for chunk in chunk_rows(rows):
            await session.execute(pg_insert(AnalysisWindow).values(chunk))

        # `build_profile` + the `set_profile` upsert only run when the per-window fields above
        # were actually computed -- a profile built over an all-NULL window set would itself read
        # as "no coarse windows, no key" for a file that DOES have them, which is worse than the
        # ABSENT profile the unconditional DELETE above already left behind. phaze-qj926: absent
        # is the state `select_files_needing_projection` selects, so the next backfill run repairs
        # this file from its stored windows; the STALE row this branch used to leave is the one
        # state that predicate cannot see.
        if projected:
            try:
                orm_windows = [AnalysisWindow(**row) for row in rows]
                projection = build_profile(orm_windows)
                stmt = build_set_profile_upsert_statement(file_id, projection)
            except Exception:
                logger.warning("set_profile_upsert_failed", file_id=str(file_id), exc_info=True)
            else:
                # phaze-wn1l: same vanished-file race `put_analysis`'s own aggregate upsert guards
                # just below -- run through the SAME shared SAVEPOINT helper rather than a bare
                # try/except, so a caught IntegrityError unwinds only its own SAVEPOINT and leaves
                # this transaction (the window insert above, the aggregate upsert still to come)
                # usable for the rest of the request.
                result = await execute_guarding_vanished_file(
                    session, stmt, logger=logger, handler_name="_replace_analysis_windows", file_id=file_id, agent_id=agent_id
                )
                if result is not None:
                    logger.info(
                        "set_profile_projected",
                        file_id=str(file_id),
                        sources=logged_sources(orm_windows),
                        projection_version=CURRENT_PROJECTION_VERSION,
                    )


def _dominant_from_windows(windows: list[AnalysisWindowPayload]) -> str | None:
    """Reconstruct the duration-modal style for callbacks from older agents."""
    weights: dict[str, float] = {}
    for window in sorted(windows, key=lambda item: item.window_index):
        if window.tier == "coarse" and window.style:
            weights[window.style] = weights.get(window.style, 0.0) + (window.end_sec - window.start_sec)
    return max(weights, key=lambda name: weights[name]) if weights else None


def _fold_wire_fields(dumped: dict[str, Any]) -> None:
    """Fold the wire payload into this model's columns, in place.

    Two boundary conversions that must both happen before the upsert is built, and that the
    metadata sibling performs identically:

    - ``mood`` scores collapse to a bounded "k=v,k=v" summary. A legacy ``style``
      dict or string becomes the typed ranked array used by the new JSONB column.
    - Any wire field without a dedicated column funnels into the ``features`` JSONB. D-26's wire
      schema includes ``danceability``/``energy`` (and future-proofs additions) while the model
      only has bpm/musical_key/mood/style/dominant_style columns; the funnel keeps the wire contract intact
      without a migration, and merges rather than clobbers ``features`` the caller set itself.
    """
    # Storage conversion stays inside ``dumped`` so the rest of the upsert pipeline
    # remains identical to agent_metadata.py.
    raw_mood = dumped.get("mood")
    if isinstance(raw_mood, dict):
        dumped["mood"] = _summarize_dict_to_string(raw_mood)
    raw_style = dumped.get("style")
    if isinstance(raw_style, dict):
        ranked = sorted(raw_style.items(), key=lambda item: (-item[1], item[0]))
        dumped["style"] = [{"name": name, "score": score} for name, score in ranked]
        if ranked and "dominant_style" not in dumped:
            dumped["dominant_style"] = ranked[0][0]
    elif isinstance(raw_style, str):
        dumped["style"] = [{"name": raw_style, "score": 1.0}]
        dumped.setdefault("dominant_style", raw_style)
    elif isinstance(raw_style, list) and raw_style and "dominant_style" not in dumped:
        dumped["dominant_style"] = raw_style[0]["name"]

    # Funnel any wire-format fields without a dedicated column into `features` JSONB.
    # D-26's wire schema includes `danceability`/`energy` (and future-proofs additions);
    # the model currently only has columns for bpm/musical_key/mood/style/dominant_style. The funnel
    # keeps the wire contract intact without requiring a migration this phase.
    overflow = {k: dumped.pop(k) for k in list(dumped) if k not in _ANALYSIS_COLUMN_FIELDS}
    if overflow:
        # Merge into any features the caller also set explicitly (avoid clobbering).
        existing_features = dumped.get("features")
        merged_features: dict[str, object] = dict(existing_features) if isinstance(existing_features, dict) else {}
        merged_features.update(overflow)
        dumped["features"] = merged_features


@router.put(
    "/{file_id}",
    status_code=status.HTTP_200_OK,
    response_model=AnalysisWriteResponse,
    description="Idempotently upsert AnalysisResult for a file. Natural key: ``analysis.file_id`` (UQ).",
)
async def put_analysis(
    file_id: uuid.UUID,
    body: AnalysisWritePayload,
    agent: Annotated[Agent, Depends(get_authenticated_agent)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AnalysisWriteResponse:
    """Idempotently upsert AnalysisResult for a file. Natural key: ``analysis.file_id`` (UQ).

    Field-level last-write-wins per D-14 / Phase 25 CR-01: only fields the
    client *explicitly set* (via Pydantic's ``exclude_unset`` dump semantics)
    land in the UPDATE SET clause. Unset Optional fields preserve whatever was
    already on the row. `agent_id` comes from the auth dep, NEVER from body
    (AUTH-01); `extra='forbid'` on the payload returns 422 on attempted forgery.

    Storage conversion: incoming ``mood`` scores become a bounded summary;
    a legacy ``style`` dict becomes a ranked array. ``dominant_style`` retains
    the separate duration-modal category label.

    Empty-body PUT (``{}``) is a no-op against an existing row: the INSERT path
    falls back to ``ON CONFLICT DO NOTHING`` (Postgres rejects an empty SET
    clause). New rows still get an INSERT (with all NULL fields) on first call.
    """
    # CR-01 fix: only fields the client explicitly set participate in the UPDATE.
    dumped = body.model_dump(exclude_unset=True)

    # `windows` is the per-window child time-series, NOT an aggregate column. Pop it
    # out of the aggregate dump BEFORE the overflow funnel so it never lands in the
    # `features` JSONB. Child rows are replaced separately, after the aggregate upsert,
    # guarded on `body.windows is not None` (partial-PUT). The bool of an empty list is
    # falsy, so read the field off `body` directly to distinguish [] from None.
    dumped.pop("windows", None)
    # Likewise the grids (phaze-ek9zf): child tables, never aggregate columns or `features` overflow.
    dumped.pop("subwindows", None)
    dumped.pop("beat_grid", None)
    dumped.pop("embeddings", None)  # phaze-qijoh: a child table too

    if "dominant_style" not in dumped and body.windows:
        dominant = _dominant_from_windows(body.windows)
        if dominant is not None:
            dumped["dominant_style"] = dominant

    # phaze-sx6xf: the decodable length describes the run that produced the windows, like the grids. A windows-replacing
    # PUT that does not carry it decoded to the end (or came from an agent that predates the field and so never measured
    # it), so a value a previous run stored is cleared rather than left beside counts it no longer describes. Only on a
    # non-empty body, so a windows-only PUT stays exactly the non-completing write it was.
    if dumped and body.windows is not None:
        dumped.setdefault("decodable_duration_sec", None)

    _fold_wire_fields(dumped)

    # Stamp PK explicitly because AnalysisResult.id has a Python-only default,
    # which pg_insert bypasses.
    payload = {**dumped, "file_id": file_id, "id": uuid.uuid4()}
    stmt = pg_insert(AnalysisResult).values([payload])
    if dumped:
        # `set_` covers the user-provided fields (D-14 field-level LWW) PLUS an UNCONDITIONAL
        # failure-marker clear (Phase 81 FAIL-01 / D-13): a real analysis success must wipe any
        # `failed_at`/`error_message` left by a prior `report_analysis_failed`, else a successful
        # (re)analysis reads FAILED forever. `failed_at`/`error_message` sit OUTSIDE `exclude_unset`
        # (the wire body never carries them). Clearing `failed_at` here is ALSO what lets the
        # completion branch below stamp `analysis_completed_at` without violating the migration-033
        # XOR CHECK (both columns can never be non-NULL). Excludes file_id AND id from the SET clause
        # (both are conflict-target / immutable PK -- existing row keeps its existing id).
        # build_field_lww_set_clause (services/agent_upsert.py, phaze-bk9el.9) is the shared shape
        # with agent_metadata.put_metadata -- this was the pair's worst clone (32 lines, co-changed
        # 3x) before the extraction.
        stmt = stmt.on_conflict_do_update(index_elements=["file_id"], set_=build_field_lww_set_clause(stmt, dumped))
    else:
        # Empty body -- no-op for existing rows; INSERT still happens for fresh ones.
        # Avoids Postgres "SET clause empty" syntax error; matches ``agent_metadata.put_metadata``.
        stmt = stmt.on_conflict_do_nothing(index_elements=["file_id"])
    # phaze-wn1l: a concurrent scan deletion can remove this file's FileRecord between the
    # worker starting its (multi-hour) analysis and this callback landing. Run the upsert
    # through the shared guard (request_guards.py rules 4-5, module docstring) so a caught
    # IntegrityError (ForeignKeyViolation) unwinds only its own SAVEPOINT, leaving the session
    # usable, and holds with a clean 200 rather than letting the 500 propagate and burn a
    # wasted re-analysis retry.
    if await execute_guarding_vanished_file(session, stmt, logger=logger, handler_name="put_analysis", file_id=file_id, agent_id=agent.id) is None:
        return AnalysisWriteResponse(agent_id=agent.id, file_id=file_id)

    # Child-row replace (Phase 31, ANL-01): idempotently REPLACE this file's windows
    # in the SAME transaction as the aggregate upsert. Guarded on `is not None` so an
    # aggregate-only PUT (windows omitted) leaves existing windows untouched (partial-PUT).
    # A present-but-empty list explicitly clears all windows. The DELETE predicate and each
    # inserted row's file_id use the PATH `file_id` ONLY -- the body never carries a
    # file/window-owner id (cross-file-deletion mitigation, AUTH-01).
    if body.windows is not None:
        await _replace_analysis_windows(session, file_id, body.windows, agent_id=agent.id)

    # phaze-ek9zf: the sub-window mood and beat grid belong to the run that produced the windows, so they are
    # replaced in the SAME transaction whenever the windows are: written if sent, DELETED if omitted. Absent means
    # "this run produced none" (an agent on the previous image), never "keep the old ones" -- a kept grid would sit
    # next to new windows as stale data that reads as current. An aggregate-only PUT (no `windows`) touches the grids
    # only if it carries them explicitly.
    replacing_run = body.windows is not None
    if replacing_run or body.subwindows is not None:
        await _replace_subwindows(session, file_id, body.subwindows or [])
    if body.beat_grid is not None:
        await _replace_beat_grid(session, file_id, body.beat_grid)
    elif replacing_run:
        await session.execute(delete(AnalysisBeatGrid).where(AnalysisBeatGrid.file_id == file_id))
    # phaze-qijoh: the per-window embeddings follow the same rule, in the same transaction: written if sent, DELETED if
    # omitted on a windows-replacing PUT (an agent on the previous image produced none, and a kept set would sit next to
    # new windows as stale data that reads as current). phaze-t04h6.4: the stored embeddings are replaced AS A SET, every
    # model's rows, because every model's rows were computed over the windows this PUT just replaced. A model-scoped
    # delete left another model's rows outliving their windows. The schema guarantees embeddings arrive only with
    # windows (AnalysisWritePayload._embeddings_name_this_puts_coarse_windows), so a PUT carrying them is always
    # a replacing one and this delete always runs first.
    if replacing_run:
        await session.execute(delete(AnalysisEmbedding).where(AnalysisEmbedding.file_id == file_id))
    if body.embeddings is not None:
        await replace_embeddings(session, file_id, body.embeddings.model_dump(mode="python"))

    # Phase 43 state-advance: a non-empty write (any aggregate/coverage field the
    # client actually set) means analysis produced a real result, so advance the
    # file to ANALYZED in the SAME transaction. This is what was missing -- without
    # it every analyzed file stayed `discovered`, so re-triggers re-enqueued the
    # whole archive. An empty-body PUT (`{}`) leaves `dumped` falsy and is a no-op:
    # state is preserved. `file_id` is the PATH value only (AUTH-01).
    if dumped:
        # Phase 90 (D-09): the ANALYZED files.state write was removed; analysis_completed_at is now
        # the sole derived completion authority (done(analyze) reads it, not files.state).
        # Phase 57.1 (D-03 KEY RISK): stamp the completion discriminator in the SAME txn as the
        # result write. Server-set via func.now() ONLY -- analysis_completed_at is excluded from the
        # wire payload + _ANALYSIS_COLUMN_FIELDS, so a client cannot forge completion (T-57.1-12).
        # An in-flight/partial row (D-03 START upsert) skips this branch -> stays NULL, so the
        # proposal convergence gate (analysis_completed_at IS NOT NULL) can never batch it.
        await session.execute(
            update(AnalysisResult).where(AnalysisResult.file_id == file_id).values(analysis_completed_at=func.now(), coarse_work_percent=100)
        )

    # Ledger clear, awaiting-cloud-job reap, commit, best-effort staged-object delete --
    # the shared tail with `report_analysis_failed`'s terminal-failure path (D-14, phaze-uoiw,
    # phaze-2mwyo; see `_finalize_analysis_outcome`'s docstring).
    await _finalize_analysis_outcome(session, file_id)
    return AnalysisWriteResponse(agent_id=agent.id, file_id=file_id)


@router.post(
    "/{file_id}/progress",
    status_code=status.HTTP_200_OK,
    response_model=AnalysisProgressResponse,
    description="Counter-only mid-flight progress upsert -- a SIBLING of ``put_analysis``, NOT a call into it.",
)
async def post_analysis_progress(
    file_id: uuid.UUID,
    body: AnalysisProgressPayload,
    agent: Annotated[Agent, Depends(get_authenticated_agent)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AnalysisProgressResponse:
    """Counter-only mid-flight progress upsert -- a SIBLING of ``put_analysis``, NOT a call into it (Phase 57.1 D-01/D-02; widened phaze-bp9kz).

    Upserts ``fine_windows_analyzed`` + ``fine_windows_total`` on the file's ``analysis``
    row (``file_id`` UQ natural key), and -- when the body carries them -- the matching
    coarse pair. The START call carries ``(fine_analyzed=0, fine_total=N)``; bumps carry
    ``(fine_analyzed=k, fine_total=N)``, with the coarse pair riding along once that tier
    begins (phaze-bp9kz: ``AnalysisProgressPayload`` was fine-only, WORK-04). A second POST
    for the same ``file_id`` overwrites the counts (idempotent counter, NO second row).

    The coarse pair is optional on the body (``int | None``, matching the schema) so a job
    pod running an older image mid-rolling-upgrade -- sending only the two fine fields --
    still validates and still updates fine progress; this handler simply leaves the coarse
    columns untouched on that POST (SET clause omits them) rather than writing a false ``0``
    that would clobber whatever a later, upgraded run of the same file already reported.

    This handler reuses ``put_analysis``'s ``pg_insert…on_conflict_do_update``
    *mechanism* but STRIPS every completion side effect (KEY RISK / T-57.1-03):
    it does NOT flip ``FileState.ANALYZED``, does NOT write/replace
    ``analysis_window`` rows, does NOT ``clear_ledger_entry``, does NOT
    ``_delete_staged_object_if_cloud``, and does NOT stamp ``analysis_completed_at``.
    The partial row it writes therefore leaves ``analysis_completed_at`` NULL, so the
    proposal convergence gate (``analysis_completed_at IS NOT NULL``) keeps it out of
    ``generate_proposals``. Completion stays solely on ``put_analysis``.

    ``agent`` comes from ``get_authenticated_agent`` (token, NEVER body -- AUTH-01,
    T-57.1-01); ``file_id`` rides the PATH only; ``extra='forbid'`` on the payload
    makes a forged ``agent_id``/``file_id`` a 422 (T-57.1-02).
    """
    # Counter-only upsert: SET clause covers the count columns the body actually carries. PK
    # `id` is stamped explicitly because AnalysisResult.id has a Python-only default that
    # pg_insert bypasses (mirrors put_analysis). file_id is the PATH value only.
    payload: dict[str, Any] = {
        "fine_windows_analyzed": body.fine_windows_analyzed,
        "fine_windows_total": body.fine_windows_total,
        "file_id": file_id,
        "id": uuid.uuid4(),
    }
    # phaze-bp9kz: coarse fields are optional on the body (rolling-upgrade tolerance, see
    # AnalysisProgressPayload's docstring) -- included in the INSERT/SET only when BOTH are
    # present, never a lone one, matching the schema's "always both or neither" pairing.
    include_coarse = body.coarse_windows_analyzed is not None and body.coarse_windows_total is not None
    if include_coarse:
        payload["coarse_windows_analyzed"] = body.coarse_windows_analyzed
        payload["coarse_windows_total"] = body.coarse_windows_total
    if body.coarse_work_percent is not None:
        payload["coarse_work_percent"] = body.coarse_work_percent
    # phaze-s03fz: the step counters behind the percent, only when BOTH arrive (an older agent sends neither).
    include_steps = body.coarse_work_done is not None and body.coarse_work_total is not None
    if include_steps:
        payload["coarse_work_done"] = body.coarse_work_done
        payload["coarse_work_total"] = body.coarse_work_total
    stmt = pg_insert(AnalysisResult).values([payload])
    set_: dict[str, Any] = {
        "fine_windows_analyzed": stmt.excluded.fine_windows_analyzed,
        "fine_windows_total": stmt.excluded.fine_windows_total,
        # TimestampMixin.updated_at's ORM onupdate=func.now() never fires on this Core ON
        # CONFLICT DO UPDATE path -- stamp it explicitly so a progress bump moves updated_at
        # instead of freezing it at first write (phaze-c8nz). created_at stays pinned.
        "updated_at": func.now(),
    }
    if include_coarse:
        set_["coarse_windows_analyzed"] = stmt.excluded.coarse_windows_analyzed
        set_["coarse_windows_total"] = stmt.excluded.coarse_windows_total
    if body.coarse_work_percent is not None:
        # A new run's initial zero clears stale progress; all later posts are monotonic.
        set_["coarse_work_percent"] = (
            0
            if body.coarse_work_percent == 0 and body.fine_windows_analyzed == 0 and body.coarse_windows_analyzed == 0
            else func.greatest(AnalysisResult.coarse_work_percent, stmt.excluded.coarse_work_percent)
        )
    if include_steps:
        # Same reset/monotonic rule as the percent: a new run's initial zero clears stale steps, later posts only advance.
        new_run = body.coarse_work_done == 0 and body.fine_windows_analyzed == 0 and body.coarse_windows_analyzed == 0
        set_["coarse_work_done"] = 0 if new_run else func.greatest(AnalysisResult.coarse_work_done, stmt.excluded.coarse_work_done)
        set_["coarse_work_total"] = stmt.excluded.coarse_work_total
    stmt = stmt.on_conflict_do_update(index_elements=["file_id"], set_=set_)
    # phaze-wn1l: same concurrently-deleted-FileRecord race as put_analysis (module
    # docstring) -- this is the START-of-analysis progress POST, so it fires at the
    # BEGINNING of every run and is the most frequently-hit of the three vanished-file
    # vectors in this module.
    if (
        await execute_guarding_vanished_file(session, stmt, logger=logger, handler_name="post_analysis_progress", file_id=file_id, agent_id=agent.id)
        is None
    ):
        return AnalysisProgressResponse(agent_id=agent.id, file_id=file_id)
    # NO FileRecord state flip, NO AnalysisWindow delete/insert, NO ledger clear,
    # NO staged-object delete, NO analysis_completed_at stamp -- this is what makes
    # it a sibling, not a reuse (T-57.1-03).
    await session.commit()
    return AnalysisProgressResponse(agent_id=agent.id, file_id=file_id)


@router.post(
    "/{file_id}/failed",
    status_code=status.HTTP_200_OK,
    response_model=AnalysisFailureResponse,
    description="Mark a file's analysis as terminally failed.",
)
async def report_analysis_failed(
    file_id: uuid.UUID,
    body: AnalysisFailurePayload,
    agent: Annotated[Agent, Depends(get_authenticated_agent)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AnalysisFailureResponse:
    """Mark a file's analysis as terminally failed (Phase 43).

    The Postgres-free worker calls this when windowed analysis terminally fails
    (timeout / crash / error) so the file leaves `discovered`/in-flight and lands
    in ``ANALYSIS_FAILED`` -- making the outcome durable and visible, and keeping
    re-triggers from re-enqueuing it. Mirrors ``put_analysis``'s auth + path-only
    ``file_id`` shape: ``agent`` comes from ``get_authenticated_agent`` (token,
    never body) and the UPDATE is scoped strictly to the PATH ``file_id`` so a
    forged body cannot fail an arbitrary file (AUTH-01, T-43-05). The
    ``reason``/``error`` detail is validated + bounded by the payload (T-43-06);
    the terminal state itself is the durable signal recorded here.

    Phase 81 (FAIL-01, D-05 dual-write) introduced a durable per-stage marker on the file's
    ``analysis`` row -- ``failed_at = now()`` + ``error_message = "<reason>: <error>"``. Phase 80's
    recovery derives ``failed(analyze)`` from this marker (D-02). Phase 90 (D-09) has since removed
    the companion ``files.state = ANALYSIS_FAILED`` write now that its readers have cut over: the
    ``analysis.failed_at`` marker upserted here is the sole derived failure authority. The upsert is
    ``INSERT .. ON CONFLICT (file_id) DO UPDATE`` because a pure analyze failure never wrote an
    ``analysis`` row -- a bare UPDATE would silently no-op (D-06). It clears ``analysis_completed_at``
    in the same row so the migration-033 CHECK (``analysis_completed_at`` XOR ``failed_at``) can never
    see a mixed row (D-06). All writes commit in ONE transaction, ordered marker -> ledger ->
    staged-object-delete (RESEARCH Discretion #1).

    WR-01-equivalent CAS guard (phaze-ts1d): ``process_file`` can be re-enqueued for an
    ALREADY-COMPLETED file (the removed ``deepen_analysis`` did it deliberately; the operator-gated
    bulk/single retry endpoints and a recovery replay still do), so this endpoint IS reachable for
    a row that already reads DONE
    (``analysis_completed_at IS NOT NULL``). Analyze failures are terminal and non-auto-retryable
    (``FAILURE_IS_TERMINAL`` / ``ELIGIBLE_AFTER_FAILURE``, enums/stage.py), so an unguarded stamp here
    would silently and permanently regress a completed file to ``ANALYSIS_FAILED`` -- the same class
    of defect ``report_metadata_failed`` guards against (agent_metadata.py WR-01). The conflict
    predicate below (``where=AnalysisResult.analysis_completed_at.is_(None)``) restricts the DO UPDATE
    to a not-yet-complete row (fresh / in-flight / already-failed); a completed row is left untouched
    (a benign no-op, not an error). The ledger clear, staged-object delete, and awaiting-row reap stay
    UNCONDITIONAL either way -- the run did terminate.
    """
    if body.attempt_enqueued_at is not None:
        from phaze.services.analysis_attempt import analysis_failure_ack_matches  # noqa: PLC0415

        if not await analysis_failure_ack_matches(session, f"process_file:{file_id}", body.attempt_enqueued_at):
            logger.info("analysis_failure_stale_attempt_ignored", file_id=str(file_id), agent_id=agent.id)
            return AnalysisFailureResponse(agent_id=agent.id, file_id=file_id)
    # FAIL-01 / D-07: compose + defensively truncate the persisted detail (the column is unbounded Text;
    # `error` is already max_length=2000 at the wire). Mirrors report_metadata_failed's `reason: error`.
    # T-81-05-03 PG-invalid limb: NUL clears pydantic but Postgres rejects it
    # (CharacterNotInRepertoireError), aborting the transaction that also clears the ledger below ->
    # the file re-enqueues and fails identically forever. Sanitize BEFORE truncating; stripping can
    # only shorten, so the bound still holds.
    now = func.now()
    error_message = sanitize_pg_text(f"{body.reason}: {body.error}")[:_ERROR_MESSAGE_MAX]
    # FAIL-01 / D-05 dual-write, D-06: durable analyze-failure marker on the 1:1 `analysis` row. ON
    # CONFLICT DO UPDATE (not a bare UPDATE) because a pure analyze failure has no prior `analysis` row;
    # clear `analysis_completed_at` so the migration-033 XOR CHECK never sees a mixed row. Stamp the PK
    # explicitly because `AnalysisResult.id` has a Python-only default that `pg_insert` bypasses. Server-
    # set `failed_at=func.now()`; `file_id` is the PATH value only (AUTH-01 / T-81-05-01).
    stmt = pg_insert(AnalysisResult).values(
        [{"file_id": file_id, "id": uuid.uuid4(), "failed_at": now, "error_message": error_message, "analysis_completed_at": None}]
    )
    # phaze-ts1d: guard the failure stamp so it NEVER downgrades a row that already reads DONE.
    # a re-analysis of an already-COMPLETED file is a real, reachable case, so
    # a timeout on that re-run would otherwise null `analysis_completed_at` and stamp `failed_at` onto
    # the good row -- losing `propose` eligibility permanently (analyze failures are terminal /
    # non-auto-retryable). The `WHERE analysis_completed_at IS NULL` conflict predicate means the
    # UPDATE fires ONLY on a not-yet-complete row (fresh insert conflict, in-flight, or already-failed);
    # a completed row is left untouched (a benign no-op, mirroring report_metadata_failed's WR-01).
    stmt = stmt.on_conflict_do_update(
        index_elements=["file_id"],
        set_={
            "failed_at": now,
            "error_message": error_message,
            "analysis_completed_at": None,
            # TimestampMixin.updated_at's ORM onupdate=func.now() never fires on this Core ON
            # CONFLICT DO UPDATE path -- stamp it explicitly (reusing the same `now` value as
            # failed_at) so the failure marker bumps updated_at instead of freezing it at first
            # write (phaze-c8nz). created_at stays pinned. The CAS `where=` predicate below is
            # unchanged -- this addition only touches which columns the guarded UPDATE writes.
            "updated_at": now,
        },
        where=AnalysisResult.analysis_completed_at.is_(None),
    )
    # phaze-wn1l: same concurrently-deleted-FileRecord race as put_analysis (module docstring).
    # This is the TERMINAL ack -- the worker's non-retryable last attempt after SAQ retries are
    # exhausted -- so an unhandled 500 here previously left no control-side record of the
    # outcome at all (the deleting scan's own delete_scan_cascade already purges this file's
    # process_file:<file_id> ledger row per phaze-u5dn, so there is nothing left to clear on
    # this path -- the guard here is purely about not 500ing the worker's terminal ack).
    #
    # An INSERT .. ON CONFLICT DO UPDATE returns a CursorResult at runtime (exposing rowcount); the
    # async stubs type it as the base Result, so the shared guard casts to read the affected-row
    # count (mirrors agent_push.py / services/scan_deletion.py).
    result = await execute_guarding_vanished_file(
        session, stmt, logger=logger, handler_name="report_analysis_failed", file_id=file_id, agent_id=agent.id
    )
    if result is None:
        return AnalysisFailureResponse(agent_id=agent.id, file_id=file_id)
    if result.rowcount == 0:
        # CAS skip: the row was already COMPLETED. Log so an operator can see a failed re-analysis
        # over a done file rather than it silently vanishing (fix hint's optional visibility ask).
        logger.info(
            "analysis_failed_skipped_already_completed",
            file_id=str(file_id),
            agent_id=agent.id,
            reason=body.reason,
        )
    # Phase 90 (D-09): the ANALYSIS_FAILED files.state dual-write was removed. The durable
    # `analysis.failed_at` marker upserted above is now the sole derived failure authority
    # (failed_clause(Stage.ANALYZE), stage_status.py); readers cut over in PR-A.
    # Phase 45 (L-02, locked decision #1 -- THE POISON CASE): a terminal analyze failure must
    # NOT recovery-re-queue. Ledger clear, awaiting-cloud-job reap, commit, best-effort
    # staged-object delete -- the shared tail with `put_analysis`'s success path (D-14,
    # phaze-uoiw, phaze-2mwyo; see `_finalize_analysis_outcome`'s docstring).
    if body.attempt_enqueued_at is not None:
        from phaze.services.scheduling_ledger import mark_analysis_attempt_terminal  # noqa: PLC0415

        await mark_analysis_attempt_terminal(session, f"process_file:{file_id}", body.attempt_enqueued_at)
    await _finalize_analysis_outcome(session, file_id)
    logger.warning(
        "analysis_failed reported",
        file_id=str(file_id),
        agent_id=agent.id,
        reason=body.reason,
        error=body.error,
    )
    return AnalysisFailureResponse(agent_id=agent.id, file_id=file_id)
