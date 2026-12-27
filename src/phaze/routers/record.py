"""The canonical per-file record context, drawer fragment, and full-page view.

``GET /record/{file_id}`` and ``GET /files/{file_id}`` compose the file's existing read-only
per-file reads -- the windowed multi-lane timeline (mirrors
:func:`phaze.routers.proposals.proposal_timeline`), metadata and identity, this file's review
state, tracklist, and history -- through one context builder and one content partial. The drawer
remains a bare HTMX fragment swapped into the persistent ``record_host.html`` panel (D-01). It is
a SNAPSHOT: it renders once, carries no self-poll / ``setInterval`` / ``hx-swap-oob`` on the
approval subtree (D-02), and never re-renders the operator's in-progress edit.

Security: the ``file_id`` path param is a typed ``uuid.UUID`` (FastAPI-validated -- closes the
template-path/BAC surface, T-61-03) and EVERY read is scoped strictly by that ``file_id`` (mirrors
proposals.py:283 T-31-06-02). A missing / de-duplicated file resolves to a friendly 404 HTML fragment
(``record_not_found.html`` -- T-61-05), never a 500 / JSON detail / stack trace.
"""

import asyncio
from datetime import UTC, datetime, timedelta
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast as type_cast
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload

from phaze.config import get_settings
from phaze.database import async_session, get_session
from phaze.models.analysis import AnalysisResult, AnalysisWindow
from phaze.models.cloud_job import CloudJob
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.provider_source import ProviderSourceObject
from phaze.models.set_profile import SetProfile
from phaze.models.tag_write_log import TagWriteLog
from phaze.routers.request_guards import require_same_origin_form
from phaze.schemas.companion_details import (
    CompanionDetails,
    DetailPage,
    ObservationPage,
    ReverseMediaPage,
    StoredObservationDetail,
    StoredTextChunk,
    StoredTextRequest,
)
from phaze.services.agent_liveness import non_local_backend_kinds
from phaze.services.analysis_timeline import build_analysis_timeline_context, load_timeline_grids
from phaze.services.companion_acquisition import get_latest_source_attempts
from phaze.services.companion_capture import enqueue_companion_capture
from phaze.services.companion_details import (
    get_companion_details,
    get_companion_media,
    get_source_observations,
    get_stored_observation,
    get_stored_text,
)
from phaze.services.companion_view import (
    CaptureRefreshBaseline,
    capture_refresh_baseline,
    capture_refresh_received,
    companion_overview_context,
    embedded_channels,
    fragment,
    html_requested,
    observation_actions,
    source_review_context,
    visible_parsed_content,
)
from phaze.services.dedupe_wording import DEDUPE_WORDS
from phaze.services.harmonic_journey import build_harmonic_journey
from phaze.services.pipeline import derive_file_lane, get_file_orphan_details, get_file_stage_buckets
from phaze.services.pipeline.files import file_stage_applicability
from phaze.services.poster import build_poster_layout, build_poster_title, poster_track_rows
from phaze.services.record_facts import build_record_facts
from phaze.services.record_metadata import build_metadata_card
from phaze.services.route_control import get_route_control
from phaze.services.set_similarity import SimilarSet, find_similar_sets
from phaze.services.stage_status import SET_ASIDE_PROPOSAL_STATUSES, is_file_set_aside
from phaze.services.track_segments import build_track_segments
from phaze.services.tracklist_review import get_file_tracklist_review
from phaze.version import APP_VERSION
from phaze.web.static import static_asset_url
from phaze.web.template_globals import register_page_name_globals, register_set_glyph_globals


if TYPE_CHECKING:
    from phaze.config import ControlSettings


TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["static_url"] = static_asset_url
register_set_glyph_globals(templates.env)
register_page_name_globals(templates.env)
logger = logging.getLogger(__name__)
router = APIRouter(tags=["record"])


def _history_sort_key(when: datetime | None) -> tuple[bool, datetime]:
    """Stable, tz-safe sort key for merged history rows.

    ExecutionLog.executed_at decodes tz-AWARE (timestamptz) while TagWriteLog.written_at historically
    decoded tz-NAIVE (``timestamp without time zone``). ``sorted()`` over a mix of the two raises
    ``TypeError: can't compare offset-naive and offset-aware datetimes`` -> a 500 on the happy path
    (every tag-written file also carries an execution log). Migration 040 aligns the DB types, but we
    ALSO normalize naive -> UTC-aware here so the merge can never throw regardless of driver decoding.
    ``None`` timestamps sort last (a half-written row never masks real history).
    """
    if when is None:
        return (False, datetime.min.replace(tzinfo=UTC))
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (True, when)


async def _load_lane(session: AsyncSession, file_id: uuid.UUID) -> tuple[str, str | None]:
    """This file's (lane, lane_kind), derived the SAME way the Analyze matrix derives it.

    phaze-lljfx: the facts grid's Lane tile used to hardcode "local" unconditionally. Deriving
    it through ``derive_file_lane`` (COMPUTE-03) off this file's possibly-absent ``CloudJob``
    is what stops the record view contradicting the badge the operator just saw for the same
    file. ``CloudJob.file_id`` is unique -- at most one row.
    """
    # phaze-lljfx: the facts grid's Lane tile used to hardcode "local" unconditionally. Derive it
    # the SAME way the Analyze matrix does (COMPUTE-03, `derive_file_lane`) off this file's
    # (possibly absent) `CloudJob`, so the record view can never contradict the badge the operator
    # just saw for the same file. `CloudJob.file_id` is unique -- at most one row.
    cloud_job = (await session.execute(select(CloudJob).where(CloudJob.file_id == file_id))).scalar_one_or_none()
    kinds = non_local_backend_kinds(type_cast("ControlSettings", get_settings()))
    lane, lane_kind = derive_file_lane(cloud_job.id if cloud_job else None, cloud_job.backend_id if cloud_job else None, kinds)
    return lane, lane_kind


async def _load_history(session: AsyncSession, file_id: uuid.UUID) -> list[dict[str, Any]]:
    """This file's execution + tag-write history, merged into one globally-DESC timeline."""
    # History (read-only, file_id-scoped): ExecutionLog (via its proposal) + TagWriteLog (direct).
    #
    # ``executed_at`` carries no uniqueness constraint, so two execution log rows for the same file
    # can share a value; with a partial ORDER BY, tied rows would come back in ANY order (heap
    # order, which shifts with page layout, vacuum, and plan choice). Appending the unique
    # ``ExecutionLog.id`` (DESC, matching the descending timestamp sort) makes the order TOTAL and
    # deterministic. Same rationale as the paging contract's mandatory unique tiebreaker (rule 4,
    # see :mod:`phaze.services.pagination`).
    exec_stmt = (
        select(ExecutionLog)
        .join(RenameProposal, ExecutionLog.proposal_id == RenameProposal.id)
        .where(RenameProposal.file_id == file_id)
        .order_by(ExecutionLog.executed_at.desc(), ExecutionLog.id.desc())
    )
    exec_logs = list((await session.execute(exec_stmt)).scalars().all())
    tag_stmt = select(TagWriteLog).where(TagWriteLog.file_id == file_id).order_by(TagWriteLog.written_at.desc())
    tag_logs = list((await session.execute(tag_stmt)).scalars().all())
    # Merge-sort by timestamp: concatenating two independently-DESC lists is NOT globally DESC
    # (WR-04). None timestamps sort last so a half-written row never masks real history.
    history: list[dict[str, Any]] = sorted(
        [{"when": e.executed_at, "label": e.operation, "status": e.status, "detail": e.destination_path} for e in exec_logs]
        + [{"when": t.written_at, "label": "tag write", "status": t.status, "detail": t.source} for t in tag_logs],
        key=lambda h: _history_sort_key(h["when"]),
        reverse=True,
    )
    return history


async def _load_pending_rows(session: AsyncSession, file_id: uuid.UUID) -> tuple[list[dict[str, Any]], RenameProposal | None]:
    """This file's PENDING proposals as render rows, plus the one the identity section reuses.

    The second element is ``proposals[0]`` -- with ``file`` eager-loaded, because the identity
    section renders ``proposals/partials/row_detail.html`` verbatim -- or None when this file has
    no pending proposals.
    """
    # Pending approvals for THIS file -- reuse the Phase 60 approve/edit/undo routes verbatim.
    #
    # ``created_at`` carries no uniqueness constraint, so two proposals for the same file can share
    # a value; with a partial ORDER BY, tied rows would come back in ANY order (heap order, which
    # shifts with page layout, vacuum, and plan choice). Appending the unique ``RenameProposal.id``
    # makes the order TOTAL and deterministic. Same rationale as the paging contract's mandatory
    # unique tiebreaker (rule 4, see :mod:`phaze.services.pagination`).
    proposals_stmt = (
        select(RenameProposal)
        .options(selectinload(RenameProposal.file))
        .where(RenameProposal.file_id == file_id, RenameProposal.status == ProposalStatus.PENDING.value)
        .order_by(RenameProposal.created_at, RenameProposal.id)
    )
    proposals = list((await session.execute(proposals_stmt)).scalars().all())
    # phaze-lolyg: a copy set aside on the Duplicates page has nothing to review (approve refuses it), so
    # its pending proposal is listed under the file's proposals as set aside, not as needing review.
    reviewable = [] if proposals and await is_file_set_aside(session, file_id) else proposals
    pending_rows = [
        {
            "id": p.id,
            "filename": p.file.original_filename,
            "proposed_filename": p.proposed_filename,
            "proposed_path": p.proposed_path or "",
            # phaze-exivg: the optimistic-concurrency token the record page's APPROVE button
            # round-trips back to /proposals/{id}/approve.
            "updated_at": p.updated_at,
        }
        for p in reviewable
    ]
    # Identity section reuses proposals/partials/row_detail.html (needs the file eager-loaded).
    identity = proposals[0] if proposals else None
    return pending_rows, identity


_PROPOSAL_STATE_WORDS: dict[str, str] = {
    ProposalStatus.PENDING.value: "Needs review",
    ProposalStatus.APPROVED.value: "Approved",
    ProposalStatus.EXECUTING.value: "Moving",
    ProposalStatus.EXECUTED.value: "Moved",
    ProposalStatus.FAILED.value: "Failed",
    ProposalStatus.REJECTED.value: "Rejected",
}
_RECORD_PROPOSAL_LIMIT = 5


async def _load_file_proposals(session: AsyncSession, file_id: uuid.UUID) -> tuple[str, list[dict[str, str | None]], bool]:
    """This file's proposed name and folder, from the columns Changes Review reads.

    No existing reader takes a file id. A file has at most one PENDING proposal (``uq_proposals_file_id_pending``)
    but any number of settled ones, so the read is ordered (pending first, then newest) and capped.
    Returns ``("unknown", [], False)`` when the read fails, so a failure never reads as "no proposal".
    The third item is True when older proposals were left out by the cap (one extra row is read to know).
    """
    try:
        async with session.begin_nested():
            stmt = (
                select(RenameProposal)
                .where(RenameProposal.file_id == file_id)
                .order_by((RenameProposal.status == ProposalStatus.PENDING.value).desc(), RenameProposal.updated_at.desc(), RenameProposal.id)
                .limit(_RECORD_PROPOSAL_LIMIT + 1)
            )
            fetched = (await session.execute(stmt)).scalars().all()
            more = len(fetched) > _RECORD_PROPOSAL_LIMIT
            proposals = fetched[:_RECORD_PROPOSAL_LIMIT]
            set_aside = bool(proposals) and await is_file_set_aside(session, file_id)
            rows: list[dict[str, str | None]] = [
                {
                    "status": p.status,
                    "state_word": (
                        DEDUPE_WORDS["past"].capitalize()
                        if set_aside and ProposalStatus(p.status) in SET_ASIDE_PROPOSAL_STATUSES
                        else _PROPOSAL_STATE_WORDS.get(p.status, p.status)
                    ),
                    "proposed_filename": p.proposed_filename,
                    "proposed_path": p.proposed_path or None,
                }
                for p in proposals
            ]
    except Exception:
        logger.warning("record_proposals_unreadable", exc_info=True)
        return "unknown", [], False
    return "ok", rows, more


async def build_file_record_context(
    file_id: uuid.UUID,
    session: AsyncSession,
    *,
    include_similar_sets: bool = False,
) -> dict[str, Any] | None:
    """Build the one strictly file-scoped context shared by both record presentations.

    Resolves the ``FileRecord`` by id; a missing / de-duplicated file renders the friendly 404
    response in the caller. Otherwise every read below is scoped strictly by ``file_id``
    (T-31-06-02). Keeping this assembly request- and presentation-agnostic prevents the drawer and
    canonical page from diverging on facts, eligibility, tracklists, proposals, or history.

    ``include_similar_sets`` is the one deliberate exception to that presentation-agnosticism
    (phaze-zb5y9), and it is a read the OTHER two presentations cannot render: ``similar_sets``
    appears only in ``_record_page_body.html``'s sidebar, while the drawer (``record_body.html``) and
    the poster (``poster.svg``) have no slot for it. The similarity scan is a corpus-wide scan of
    ``set_profile``; the drawer is issued on EVERY Files-table row click, so paying that scan
    there bought nothing and cost one full-corpus scan per click. It defaults to ``False`` so a
    new presentation cannot silently inherit the scan -- only the full page opts in.
    """
    file = await session.get(FileRecord, file_id)
    if file is None:
        return None

    # Windowed timeline -- mirror proposals.proposal_timeline (T-31-06-02 file_id scoping).
    # phaze-5ergb: neither this context builder nor its three consumers (the timeline, the
    # track-segment join, the harmonic journey wheel) reads a window's `features` JSONB --
    # only the narrow projection columns tier/start/end/bpm/energy/mood_scores, plus the
    # read-time `camelot` property derived from `musical_key` (migration 066, phaze-6r3eh),
    # exist for that. Deferring it keeps a record-page/drawer/poster load from transferring and
    # decoding ~5 KB per coarse window (1-2 MB on a 12 h set) to compute a few medians.
    windows_stmt = (
        select(AnalysisWindow)
        .options(defer(AnalysisWindow.features))
        .where(AnalysisWindow.file_id == file_id)
        .order_by(AnalysisWindow.tier, AnalysisWindow.window_index)
    )
    windows = list((await session.execute(windows_stmt)).scalars().all())
    # phaze-bxp3m: the file's 15 s mood slices (docs/design/0026-subwindow-mood-and-beat-grid.md). Empty for a file analysed before sub-window
    # mood existed, which makes the track-segment join take its coarse path unchanged.
    # Ordered by (window, sub) so the sub-window river reads them in time order; one load serves both
    # the track segments and the timeline river (phaze-jvo7i).
    grids = await load_timeline_grids(session, file_id)  # one read, shared with the proposal row (phaze-7hcgn.4)
    subwindows = grids.subwindows
    analysis = (await session.execute(select(AnalysisResult).where(AnalysisResult.file_id == file_id))).scalar_one_or_none()

    pending_rows, identity = await _load_pending_rows(session, file_id)
    proposals_state, file_proposals, proposals_more = await _load_file_proposals(session, file_id)
    # phaze-0dt94: any proposal at all (whatever its status) earns the link to its Changes Review view, ?file=<id>.
    proposal_total = (await session.execute(select(func.count()).select_from(RenameProposal).where(RenameProposal.file_id == file_id))).scalar_one()
    history = await _load_history(session, file_id)

    # CONSOLE-01: the six derived per-stage buckets — the SAME stage_status_case derivation the
    # Files matrix renders, single-file-scoped, so the Stage-Eligibility pills match that row.
    stage_history: dict[str, bool] = {}
    stage_buckets = await get_file_stage_buckets(session, file_id, history=stage_history)
    # phaze-cavai: the per-stage "why" facts the pills alone cannot answer. A failed pill gets the
    # STORED failure reason (FileMetadata / AnalysisResult error_message — written on failure,
    # previously never surfaced anywhere in the UI); an orphaned enrich stage gets the ledger facts
    # that explain the strand (get_file_orphan_details — the same predicate recovery re-drives).
    # `analysis` above is this file's AnalysisResult; started-vs-never-started evidence for an
    # orphaned analyze is derived from data already loaded (partial analysis row / windows).
    metadata_row = (await session.execute(select(FileMetadata).where(FileMetadata.file_id == file_id))).scalar_one_or_none()
    stage_failure_reasons = {
        "metadata": metadata_row.error_message if metadata_row is not None else None,
        "analyze": analysis.error_message if analysis is not None else None,
    }
    orphan_details = await get_file_orphan_details(session, file_id)
    analyze_started = bool(windows) or analysis is not None

    # Read the latest stored tracklist without external acquisition.
    tracklist_review = await get_file_tracklist_review(session, file_id)
    companion_details = await get_companion_details(session, file_id, attempt_reader=get_latest_source_attempts)
    companion_parsed = await visible_parsed_content(session, companion_details) if companion_details else ()

    # phaze-x1qr3.6: the tracklist as an INDEX into the window projection -- consecutive scraped
    # timestamps become time segments, each carrying the median BPM, modal key, argmax mood and
    # mean energy of the windows inside it. Built here rather than in the template because the
    # timeline's boundary ticks (phaze-x1qr3.5) read the same segments: one join, two surfaces,
    # so a tick and a table row can never disagree about where a track starts. An empty list is
    # the whole answer for a file with no tracklist or no timestamps.
    track_segments = build_track_segments(
        tracklist_review.tracks if tracklist_review is not None else (),
        windows,
        metadata_row.duration if metadata_row is not None else None,
        subwindows=subwindows,
    )

    lane, lane_kind = await _load_lane(session, file_id)

    # phaze-x1qr3.7: the cached set glyph + the set's key, rendered under the title on the full
    # page. `file_id` is `SetProfile`'s primary key (1:1 with files), so a direct get -- no join,
    # no ordering. `None` on a file never analyzed to completion, or one predating the projection
    # backfill; the glyph macro renders "No coarse windows" for that the same as a fine-only file.
    set_profile = await session.get(SetProfile, file_id)

    # phaze-x1qr3.8: the timeline context is built ONCE and the sidebar reads from it -- the
    # facts list's Duration is the timeline's own analyzed extent and its Windows row is the
    # coverage chip's own sentence, so the sidebar cannot claim a length or a coverage the
    # picture beside it does not show.
    # phaze-jvo7i: the beat grid, read by file_id (1:1 with files). None for a file analyzed before it was
    # stored: the timeline then draws no ruler. The sub-window rows loaded above are reused for the river.
    beat_grid = grids.beat_grid
    timeline_context = build_analysis_timeline_context(
        windows, analysis=analysis, track_segments=track_segments, set_profile=set_profile, subwindows=subwindows, beat_grid=beat_grid
    )
    coverage_chip = timeline_context["coverage_chip"]
    record_facts = build_record_facts(
        file_type=file.file_type,
        sha256_hash=file.sha256_hash,
        total_sec=type_cast("float", timeline_context["total_sec"]),
        lane=lane,
        lane_kind=lane_kind,
        coverage_text=type_cast("str | None", coverage_chip["text"] if isinstance(coverage_chip, dict) else None),
        analysis=analysis,
        camelot_modal=set_profile.camelot_modal if set_profile is not None else None,
        metadata_duration=metadata_row.duration if metadata_row is not None else None,
        metadata_duration_source=metadata_row.duration_source if metadata_row is not None else None,
        mean_vector=set_profile.mean_vector if set_profile is not None else None,
        coarse_windows=[window for window in windows if window.tier == "coarse"],
    )

    # phaze-tuy9m: the extracted-metadata card -- the SAME metadata_row already loaded above for
    # the stage pill's failure reason and the tracklist's duration fallback, now also handed to the
    # template so the tags mutagen wrote (artist/title/album/year/genre/track/bitrate/duration/raw)
    # actually appear somewhere an operator can see them.
    metadata_card = build_metadata_card(metadata_row)

    # phaze-x1qr3.8: the harmonic journey wheel, built from the FINE windows' stored `camelot`
    # column through the same flicker filter `harmonic_discipline` counts with. A file with no
    # key data yields a wheel with no nodes, which the partial renders as an empty wheel plus a
    # text alternative -- never an absent component.
    harmonic_journey = build_harmonic_journey(
        [window for window in windows if window.tier == "fine"],
        stored_discipline=set_profile.harmonic_discipline if set_profile is not None else None,
    )

    # phaze-x1qr3.11: the sidebar's "more like this set" slot -- deterministic similarity over
    # every other file's set_profile row, scored against THIS file's already-loaded profile,
    # bpm, style and mood (no second read of file_id's own data; see
    # set_similarity.find_similar_sets).
    #
    # phaze-zb5y9: run ONLY for the presentation that renders it (the full page). The empty list
    # keeps the context key present for every presentation, so a template reading `similar_sets`
    # sees the same shape either way rather than an undefined name.
    similar_sets: list[SimilarSet] = []
    if include_similar_sets:
        similar_sets = await find_similar_sets(
            session,
            file_id,
            set_profile,
            analysis.bpm if analysis is not None else None,
            analysis.dominant_style if analysis is not None else None,
            analysis.mood if analysis is not None else None,
        )

    return {
        "file": file,
        "stage_buckets": stage_buckets,
        "stage_applicability": file_stage_applicability(file.file_type, stage_buckets, stage_history),
        "analysis": analysis,
        "file_id": file_id,
        "set_profile": set_profile,
        "similar_sets": similar_sets,
        **timeline_context,
        "record_facts": record_facts,
        "metadata_card": metadata_card,
        "harmonic_journey": harmonic_journey,
        "pending_rows": pending_rows,
        "proposals_state": proposals_state,
        "file_proposals": file_proposals,
        "proposals_more": proposals_more,
        "proposal_total": proposal_total,
        "identity": identity,
        "history": history,
        "tracklist_review": tracklist_review,
        "companion_details": companion_details,
        "companion_parsed": companion_parsed,
        **(await companion_overview_context(session, companion_details) if companion_details else {}),
        "companion_embedded_channels": await embedded_channels(session, file_id),
        "track_segments": track_segments,
        "lane": lane,
        "lane_kind": lane_kind,
        "stage_failure_reasons": stage_failure_reasons,
        "orphan_details": orphan_details,
        "analyze_started": analyze_started,
    }


@router.get("/record/{file_id}", response_class=HTMLResponse)
async def file_record(
    request: Request,
    file_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Return the existing bare, no-self-poll drawer fragment for ``file_id``."""
    context = await build_file_record_context(file_id, session)
    if context is None:
        return templates.TemplateResponse(
            request=request,
            name="record/record_not_found.html",
            context={"request": request},
            status_code=404,
        )
    return templates.TemplateResponse(
        request=request,
        name="record/record_body.html",
        context={**context, "request": request, "record_presentation": "drawer"},
    )


@router.get("/files/{file_id}", response_class=HTMLResponse, description="Return an addressable full page backed by the canonical record context.")
async def file_record_page(
    request: Request,
    file_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Return an addressable full page backed by the canonical record context.

    phaze-dnmew: rendered INSIDE the app shell (``shell/shell.html``) -- rail, header with the ⌘K launcher
    and status strip, theme toggle, toast container -- with the record in the ``#stage-workspace``, so a
    deep link never strands the operator. ``stage`` is ``files`` (the rail's Files node is the record's
    parent), and a missing file renders the same not-found section in the shell with a 404.
    """
    # phaze-zb5y9: the ONLY presentation with a "more like this set" slot, so the only one that
    # pays the corpus-wide similarity scan.
    context = await build_file_record_context(file_id, session, include_similar_sets=True)
    file = context["file"] if context is not None else None
    shell_context: dict[str, Any] = {
        **(context or {"file": None}),
        "request": request,
        "record_presentation": "page",
        "stage": "files",
        "stage_partial": "record/_record_page_body.html",
        "document_title": file.original_filename if file is not None else "File not found",
        "app_version": APP_VERSION,
        "oob_counts": False,
        "force_local": await get_route_control(session),
    }
    return templates.TemplateResponse(
        request=request,
        name="shell/shell.html",
        context=shell_context,
        status_code=200 if context is not None else 404,
    )


@router.get("/files/{file_id}/poster.svg", description="Render the one-page printable poster: the energy arc, the Camelot wheel, the tracklist.")
async def file_poster_svg(
    file_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Render the one-page printable poster: the energy arc, the Camelot wheel, the tracklist.

    Read-only (``phaze-x1qr3.13``): nothing is moved, tagged or written. Composes the SAME
    ``build_file_record_context`` every other record presentation renders from -- so a poster can
    never show an energy arc, a wheel or a tracklist that disagrees with the page beside it -- and
    hands it to a dedicated SVG template rather than to a drawer/full-page HTML partial, neither of
    which is a single self-contained document (both mix HTML layout around their SVG lanes).
    """
    context = await build_file_record_context(file_id, session)
    if context is None:
        raise HTTPException(status_code=404, detail="File not found")

    file = type_cast("FileRecord", context["file"])
    tracklist_review = context["tracklist_review"]
    tracklist = tracklist_review.tracklist if tracklist_review is not None else None
    track_rows = poster_track_rows(context["track_segments"])
    display_filename = file.original_filename_repaired or file.original_filename
    svg = templates.get_template("record/poster.svg").render(
        {
            **context,
            "poster": build_poster_layout(len(track_rows)),
            "poster_title": build_poster_title(display_filename, tracklist),
            "poster_track_rows": track_rows,
        }
    )
    return Response(content=svg, media_type="image/svg+xml")


@router.get("/files/{file_id}/companion-details", response_model=CompanionDetails)
async def companion_detail_page(
    request: Request,
    file_id: uuid.UUID,
    offset: int = Query(0, ge=0, le=100000),
    link_offset: int | None = Query(None, ge=0, le=100000),
    source_offset: int | None = Query(None, ge=0, le=100000),
    review_source_id: uuid.UUID | None = None,
    limit: int = Query(20, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
) -> CompanionDetails | HTMLResponse:
    result = await get_companion_details(
        session,
        file_id,
        link_page=DetailPage(offset=offset if link_offset is None else link_offset, limit=limit),
        source_page=DetailPage(offset=offset if source_offset is None else source_offset, limit=limit),
        attempt_reader=get_latest_source_attempts,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="File not found")
    if html_requested(request):
        return fragment(
            templates,
            request,
            "record/companions/_overview.html",
            details=result,
            file_id=file_id,
            link_offset=offset if link_offset is None else link_offset,
            source_offset=offset if source_offset is None else source_offset,
            companion_embedded_channels=await embedded_channels(session, file_id),
            **await companion_overview_context(session, result, review_source_id),
        )
    return result


@router.get("/files/{file_id}/companion-sources/{source_object_id}/observations", response_model=ObservationPage)
async def companion_observation_page(
    request: Request,
    file_id: uuid.UUID,
    source_object_id: uuid.UUID,
    history_only: bool = False,
    offset: int = Query(0, ge=0, le=100000),
    limit: int = Query(20, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
) -> ObservationPage | HTMLResponse:
    result = await get_source_observations(session, file_id, source_object_id, page=DetailPage(offset=offset, limit=limit))
    if result is None:
        raise HTTPException(status_code=404, detail="Source not found for this file")
    if html_requested(request):
        if history_only:
            return fragment(templates, request, "record/companions/_history.html", history=result, file_id=file_id)
        return fragment(
            templates,
            request,
            "record/companions/_review.html",
            review=await source_review_context(session, file_id, source_object_id),
            file_id=file_id,
        )
    return result


@router.get("/files/{file_id}/companion-observations/{observation_id}", response_model=StoredObservationDetail)
async def companion_observation_detail(
    request: Request,
    file_id: uuid.UUID,
    observation_id: uuid.UUID,
    extracted_only: bool = False,
    track_offset: int = Query(0, ge=0, le=100000),
    fact_offset: int = Query(0, ge=0, le=100000),
    limit: int = Query(20, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
) -> StoredObservationDetail | HTMLResponse:
    result = await get_stored_observation(
        session,
        file_id,
        observation_id,
        track_page=DetailPage(offset=track_offset, limit=limit),
        fact_page=DetailPage(offset=fact_offset, limit=limit),
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Observation not found for this file")
    if html_requested(request):
        actions = await observation_actions(session, result)
        return fragment(
            templates,
            request,
            "record/companions/_observation.html",
            detail=result,
            file_id=file_id,
            actions=actions,
            chunk=await get_stored_text(session, file_id, actions["text_id"]) if not extracted_only else None,
            extracted_only=extracted_only,
        )
    return result


@router.get("/files/{file_id}/companion-observations/{observation_id}/text", response_model=StoredTextChunk)
async def companion_stored_text(
    request: Request,
    file_id: uuid.UUID,
    observation_id: uuid.UUID,
    offset: int = Query(0, ge=0, le=262144),
    length: int = Query(8192, ge=1, le=32768),
    session: AsyncSession = Depends(get_session),
) -> StoredTextChunk | HTMLResponse:
    result = await get_stored_text(session, file_id, observation_id, chunk=StoredTextRequest(offset=offset, length=length))
    if result is None:
        raise HTTPException(status_code=404, detail="Observation not found for this file")
    if html_requested(request):
        return fragment(templates, request, "record/companions/_text.html", chunk=result, file_id=file_id)
    return result


@router.get("/files/{companion_id}/linked-media", response_model=ReverseMediaPage)
async def companion_linked_media(
    request: Request,
    companion_id: uuid.UUID,
    offset: int = Query(0, ge=0, le=100000),
    limit: int = Query(20, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
) -> ReverseMediaPage | HTMLResponse:
    result = await get_companion_media(session, companion_id, page=DetailPage(offset=offset, limit=limit))
    if result is None:
        raise HTTPException(status_code=404, detail="Companion not found")
    if html_requested(request):
        return fragment(templates, request, "record/companions/_reverse.html", reverse=result, file_id=companion_id)
    return result


@router.post("/files/{file_id}/companions/{companion_id}/refresh", response_class=HTMLResponse, dependencies=[Depends(require_same_origin_form)])
async def companion_refresh(request: Request, file_id: uuid.UUID, companion_id: uuid.UUID) -> HTMLResponse:
    """Explicit async read; rendering never dispatches work. The agent owns filesystem access."""
    try:
        async with async_session() as session:
            baseline = await capture_refresh_baseline(session, file_id, companion_id)
        async with asyncio.timeout(10):
            payload = await enqueue_companion_capture(async_session, request.app.state.task_router, companion_id, media_id=file_id)
        if payload.target.expected_sha256 != baseline.revision:
            raise ValueError("Companion revision changed while dispatching; update the stored view before retrying")
    except Exception as exc:
        return fragment(templates, request, "record/companions/_action.html", message=f"Refresh could not be queued: {exc}", failed=True)
    return fragment(
        templates,
        request,
        "record/companions/_refresh.html",
        file_id=file_id,
        companion_id=companion_id,
        since=baseline.since.isoformat(),
        after_ordinal=baseline.ordinal,
        revision=payload.target.expected_sha256,
        waiting=True,
        message="Read requested. Waiting for the storage agent to send companion text.",
    )


@router.get("/files/{file_id}/companions/{companion_id}/refresh-status", response_class=HTMLResponse)
async def companion_refresh_status(
    request: Request,
    file_id: uuid.UUID,
    companion_id: uuid.UUID,
    since: datetime,
    revision: str = Query(max_length=64, pattern=r"^[0-9a-f]{64}$"),
    after_ordinal: int = Query(0, ge=0, le=9223372036854775807),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Report observed persisted state; an enqueue alone is never labelled complete."""
    if since.tzinfo is None:
        raise HTTPException(status_code=422, detail="Refresh baseline requires a timezone")
    now, row, valid_pair = await capture_refresh_received(session, file_id, companion_id, CaptureRefreshBaseline(since, after_ordinal, revision))
    if not valid_pair:
        return fragment(
            templates,
            request,
            "record/companions/_action.html",
            message="Companion link, owner or inventory revision changed; retained history remains readable.",
            failed=True,
        )
    waiting = row is None and now - since < timedelta(minutes=2)
    message = (
        "A new read report arrived. Review the available text below."
        if row
        else "Waiting for the storage agent to send companion text."
        if waiting
        else "No new text received. Check that the storage agent is online, then try reading again. Previous text is still available."
    )
    return fragment(
        templates,
        request,
        "record/companions/_refresh.html",
        file_id=file_id,
        companion_id=companion_id,
        since=since.isoformat(),
        after_ordinal=after_ordinal,
        revision=revision,
        waiting=waiting,
        message=message,
        receipt=row,
        source_id=await session.scalar(
            select(ProviderSourceObject.id).where(
                ProviderSourceObject.source_file_id == companion_id,
                ProviderSourceObject.native_id == f"companion:{companion_id}",
                ProviderSourceObject.provider_id == "local",
            )
        )
        if row
        else None,
    )
