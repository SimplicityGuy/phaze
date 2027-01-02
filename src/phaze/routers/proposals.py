"""Proposal review UI router -- serves the approval workflow pages."""

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
import uuid

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import StringConstraints
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from phaze.database import get_session
from phaze.models.agent import Agent
from phaze.models.analysis import AnalysisResult, AnalysisWindow
from phaze.models.file import FileRecord
from phaze.models.proposal import APPROVE_REJECT_FROM, UNDO_FROM, ProposalStatus, RenameProposal
from phaze.models.set_profile import SetProfile
from phaze.routers.response_shape import CHANGES_REVIEW_CHANGED_HEADERS, DUAL_SHAPE_RESPONSE_HEADERS, wants_fragment

# Changes Review's container id + list context, so a bulk action re-renders that surface through
# the SAME builder its GET uses. The edge is one-way -- routers/shell.py does not import this
# module -- so there is no cycle.
from phaze.routers.shell import build_changes_counts_context, build_changes_review_context, changes_view
from phaze.routers.shell.stage_context import changes_bulk_query
from phaze.schemas.agent_proposals import destination_display
from phaze.services.analysis_timeline import build_analysis_timeline_context, load_timeline_grids
from phaze.services.collision import get_review_collision_ids, review_collides
from phaze.services.destination_display import display_destination
from phaze.services.destination_validation import (
    describe_violations,
    source_name_of,
    trim_path_parts,
    validate_proposed_destination,
    validate_proposed_filename,
    validate_proposed_path,
)
from phaze.services.folder_approval import (
    LOCK_CONFLICT,
    LOCK_CONFLICT_SQLSTATES,
    MANIFEST_MAX_LENGTH,
    FolderApprovalRefused,
    approve_folder,
    folder_result_sentence,
    login_session_of,
    open_manifest,
    preview_folder,
    resolve_folder,
    seal_manifest,
)
from phaze.services.proposal_queries import (
    CLEAR_FIELD,
    ProposalContentChangedError,
    ProposalEditRefusedError,
    ProposalPendingConflictError,
    ProposalReviewToken,
    ProposalSetAsideError,
    ProposalStaleWriteError,
    ProposalTransitionError,
    bulk_approve_selected_with_tokens,
    bulk_undo_approved,
    bulk_update_status,
    count_content_changed,
    count_pending_above_confidence,
    get_proposal_with_file,
    preview_bulk_approval_page,
    proposal_review_digest,
    require_content_as_shown,
    update_proposal_fields,
    update_proposal_status,
)
from phaze.services.proposal_review_again import (
    AttemptEvidence,
    ReviewAgainRefusedError,
    attempt_evidence,
    moved_edit_refusal,
    moved_elsewhere_edit_refusal,
    proven_move_of,
    review_again,
)
from phaze.services.review_changes import (
    COLLISION_CONFLICT_MESSAGE,
    agent_scan_roots,
    attempt_context,
    current_folder,
    destination_violation_messages,
    extension_change_for,
    proposal_belongs_to_tab,
    proposal_evidence,
    proposal_reason,
    scan_root_text,
    set_aside_note,
)
from phaze.web.template_globals import register_page_name_globals, register_set_glyph_globals


# The review-UI state machine (phaze-uu17) now lives on the model, beside the enum it constrains --
# phaze-a6hm.11 hoisted it there because the propose workspace render needs the SAME fact to decide
# which rows may be offered a checkbox. These aliases keep this module's existing spelling.
_APPROVE_REJECT_FROM = APPROVE_REJECT_FROM
_UNDO_FROM = UNDO_FROM

# phaze-3yop: the two literal bulk actions bulk_action() whitelists (line ~580), each spelled with
# its own real past tense. `f"{action}d"` happened to be correct for "approve" and wrong for
# "reject" ("rejectd") -- a suffix rule applied to a two-member set where it is only valid for one
# member. Keyed off the SAME literal pair `status_map` there already spells out, so a third action
# can never silently fall through a shared suffix rule again.
_PAST_TENSE = {"approve": "approved", "reject": "rejected"}
ProposalReviewTokenWire = Annotated[str, StringConstraints(max_length=256)]


def _bulk_toast(action: str, *, requested: int, applied: int, content_changed: int = 0) -> str:
    """Phrase the bulk result so it reports REAL transitions, never selection size (phaze-uu17).

    ``requested`` is how many well-formed ids the browser sent; ``applied`` is the UPDATE's rowcount
    after the ``allowed_from`` guard. They differ whenever the selection contained rows that are no
    longer PENDING -- terminal EXECUTED/FAILED rows reachable from the "All" tab, or rows another
    tab/session actioned since this page was rendered. The gap is exactly the information the
    operator needs and the one a naive ``f"{len(ids)} approved"`` destroys, so it is stated rather
    than smoothed over: silence about 38 skipped rows reads as success on all 50.

    Skipped rows retain their existing state. The shared approve/reject toast avoids attributing
    every skip to confidence or collision checks, which apply only to approval.
    """
    verb = _PAST_TENSE[action]
    skipped = requested - applied
    # Counted over the skipped rows whose file changed, whatever else also kept them out (a collision, say): so it says "in N of them", not "N were skipped because".
    why = (
        f" In {content_changed} of them the file's content or name changed after {'it was' if content_changed == 1 else 'they were'} shown."
        if content_changed
        else ""
    )
    return f"{applied} {verb}, {skipped} skipped.{why}" + (" Skipped proposals remain unchanged; reload for individual review." if skipped else "")


async def _guarded_status_update(
    session: AsyncSession,
    proposal_id: uuid.UUID,
    new_status: ProposalStatus,
    allowed_from: frozenset[ProposalStatus],
    expected_updated_at: datetime | None = None,
    *,
    approved_sha256: str | None = None,
) -> RenameProposal | None:
    """Call update_proposal_status, translating state-machine errors into 409 responses."""
    try:
        return await update_proposal_status(
            session, proposal_id, new_status, allowed_from=allowed_from, expected_updated_at=expected_updated_at, approved_sha256=approved_sha256
        )
    # phaze-kh2e6: the operator reads these beside the row, so each names what is true and what to do, never an id or a state-machine arrow.
    except ProposalTransitionError as exc:
        raise HTTPException(
            status_code=409, detail=f"This proposal is now {exc.current_status}, so this cannot be done. Reload this row to see its current state."
        ) from exc
    except ProposalPendingConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail="This file already has another proposal waiting for review, so this one cannot go back to pending. Reload this row to see its current state.",
        ) from exc
    except ProposalStaleWriteError as exc:
        raise HTTPException(
            status_code=409, detail="This proposal changed since you reviewed it. Reload this row to see its current name before deciding."
        ) from exc
    except ProposalSetAsideError as exc:
        raise HTTPException(
            status_code=409,
            detail="This proposal is for a copy that was set aside on the Duplicates page. Undo that group there to review it again.",
        ) from exc


async def _already_in_state(session: AsyncSession, proposal_id: uuid.UUID, state: ProposalStatus) -> RenameProposal | None:
    """The proposal (file eagerly loaded, as the row renderer needs) when it is ALREADY ``state``, else None."""
    result = await session.execute(
        select(RenameProposal)
        .options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile))
        .where(RenameProposal.id == proposal_id, RenameProposal.status == state.value)
    )
    return result.scalar_one_or_none()


def _parse_updated_at_token(token: str | None) -> datetime | None:
    """Parse the APPROVE button's optimistic-concurrency token (phaze-exivg).

    Empty/missing means "no token supplied" (``None``) -- every caller that predates this token
    (API clients, tests, a bare hand-built PATCH) keeps the pre-phaze-exivg status-only guard with
    no behavior change. A token that fails to parse is treated the SAME way rather than 400ing: an
    operator's browser always sends a well-formed ``isoformat()`` value (it round-trips the row's
    own ``updated_at``, minted server-side by :func:`_diff_row_context`), so a malformed one only
    originates from something outside this guard's job to police -- and refusing to approve
    outright over a malformed token would be a worse failure mode than folding the check out.
    """
    if not token:
        return None
    try:
        return datetime.fromisoformat(token)
    except ValueError:
        return None


# phaze-3a2j: a diff-row request must return the matching ``<div>`` partial, facet, and lifecycle
# state, never the legacy table-row shape. Changes Review is the only authorization surface under
# ``docs/design/0008-changes-review-approval-boundary.md``; ``rename-row`` is its sole proposal stem.
# Tag rows remain owned by ``tags.py``.
_V7_ROW_FACETS: dict[str, str] = {
    "rename-row": "filename",
}

# phaze-3tj4: map a proposal's real status to the v7 diff-row lifecycle string so a mutation route
# renders the row's actual affordances instead of hardcoding "pending". The reject route names its
# state "rejected" (phaze-ggrx5: it used to say "skipped"), so REJECTED maps there. phaze-jm3z5: EXECUTING has its
# own row state, which renders no Undo/Edit/Skip (the routes refuse it). The map is total over the
# enum and read with [] below, never .get(..., default): a status missing here is a KeyError, not a
# row silently rendered with "pending" affordances.
_ROW_STATE_FOR_STATUS: dict[ProposalStatus, str] = {
    ProposalStatus.PENDING: "pending",
    ProposalStatus.APPROVED: "approved",
    ProposalStatus.REJECTED: "rejected",
    ProposalStatus.EXECUTING: "executing",
    ProposalStatus.EXECUTED: "executed",
    ProposalStatus.FAILED: "failed",
}


def _row_target(request: Request, proposal_id: uuid.UUID) -> tuple[str, str]:
    """Return the (row_id_prefix, facet) pair to render this mutation's response row with.

    phaze-vvmh: this used to return ``None`` for a request that named no v7 row, and every mutation
    route had a second, LEGACY branch for that case rendering ``approve_response.html`` /
    ``undo_response.html`` / ``proposal_row.html``. Those responses were unreachable in the product
    and actively wrong if they ever HAD been reached: each carried an OOB fragment addressed to
    ``#stats-bar``, an id whose only host (the legacy proposals list page) the Phase-62 cutover
    deleted, so htmx would have discarded it with ``htmx:oobErrorNoTarget``; and the ``<tr>``-shaped
    ``proposal_row.html`` would have dropped table-row markup into a ``<div>`` list. Every live
    approve / reject / undo / edit control in the app is a ``pipeline/partials/_diff_row.html`` whose
    ``hx-target`` is exactly one of the three prefixes below, so the fallback existed only for
    hand-made requests -- and it was the last thing keeping the Execute Approved button's dead host
    chain reachable by the template guard.

    A caller that names no known row now gets the SAME shared ``_diff_row.html`` under the default
    (rename / filename) shape rather than a differently-shaped legacy response: one response shape
    for one route, which is the property the two deleted branches lacked.
    """
    hx_target = request.headers.get("HX-Target", "")
    for prefix, facet in _V7_ROW_FACETS.items():
        if hx_target == f"{prefix}-{proposal_id}":
            return prefix, facet
    return "rename-row", "filename"


def _diff_facet_fields(
    proposal: RenameProposal, file_record: FileRecord, facet: str, scan_roots: Sequence[str] = ()
) -> tuple[str, str, str, dict[str, object]]:
    """The facet-dependent half of a diff row: ``(before, after, edit_facet, extra_context)``.

    The two facets are mirror images -- whichever one the row is diffing becomes ``before``/
    ``after``, and the other becomes the ``secondary_*`` pair shown beneath it. The path facet
    reads its secondary destination straight off the record, while the filename facet has to
    RECONSTRUCT it (proposed path if there is one, else the current parent), which is the only
    real asymmetry between them.
    """
    if facet == "path":
        before = file_record.current_path
        after = proposal.proposed_path or ""
        edit_facet = "path"
        extra_context: dict[str, object] = {
            "diff_label": "Destination",
            "secondary_label": "Filename",
            "secondary_before": file_record.original_filename,
            "secondary_after": proposal.proposed_filename,
        }
    else:
        before = file_record.original_filename
        after = proposal.proposed_filename
        edit_facet = "filename"
        # phaze-5xnfk: the same display rule as the page render, the bulk preview and the Execute dialog,
        # so a row swap names the scan root exactly as the page did.
        destination = display_destination(file_record.current_path, proposal.proposed_path, proposal.proposed_filename, scan_roots)
        extra_context = {
            "destination": destination,
        }
    return before, after, edit_facet, extra_context


def _diff_row_context(
    proposal: RenameProposal,
    row_id_prefix: str,
    facet: str,
    row_state: str,
    *,
    threshold: int = 90,
    scan_roots: Sequence[str] = (),
    evidence: AttemptEvidence | None = None,
) -> dict[str, object]:
    """Build the render context _diff_row.html expects for one proposal (phaze-3a2j).

    phaze-7tiqp: the builder used to take an ``oob`` keyword for a second consumer, the
    bulk-approve-high-confidence response (phaze-71hi), which needed a LIST of these rendered with
    ``oob=True`` because the rename/move workspaces ran no row poll (R-2) to pick a bulk transition
    up on their own. Those workspaces, that route and its template are all retired, so the keyword
    had one possible value left and ``_diff_row.html`` dropped the ``hx-swap-oob`` it fed. The only
    consumer now is :func:`_diff_row_response`, which swaps the row it was targeted at.
    """
    file_record = proposal.file
    before, after, _edit_facet, extra_context = _diff_facet_fields(proposal, file_record, facet, scan_roots)
    pid = proposal.id
    threshold_query = f"?threshold={threshold}" if threshold != 90 else ""
    violations = destination_violation_messages(proposal)
    return {
        "row_id_prefix": row_id_prefix,
        "pid": pid,
        "file": file_record.original_filename,
        "before": before,
        "after": after,
        "approve_url": f"/proposals/{pid}/approve{threshold_query}",
        "content_digest": proposal_review_digest(proposal),
        "reject_url": f"/proposals/{pid}/reject{threshold_query}",
        "undo_url": f"/proposals/{pid}/undo{threshold_query}",
        "edit_url": f"/proposals/{pid}/edit{threshold_query}",
        # phaze-gj5rw: the one way out of FAILED, back to review (never to approved).
        "review_again_url": f"/proposals/{pid}/review-again{threshold_query}",
        # phaze-ijym2: Edit changes the name and the RELATIVE folder together; the scan root is shown as fixed text.
        "edit_filename": proposal.proposed_filename,
        "edit_folder": proposal.proposed_path or "",
        "edit_root": scan_root_text(proposal, scan_roots),
        "row_state": row_state,
        "confidence": proposal.confidence,
        "reason": proposal_reason(proposal),
        # phaze-jep00: the row's facts, its file's record, the folder it is in now and the version token, as the page renders them.
        "evidence": proposal_evidence(proposal),
        "file_id": file_record.id,
        "current_folder": current_folder(proposal),
        "review_token": f"{pid}|{proposal.updated_at.isoformat()}|{proposal_review_digest(proposal)}",
        "bulk_threshold": threshold,
        "bulk_collision": None,
        "extension_change": extension_change_for(proposal),
        # phaze-vecbf: a row breaking a name or folder rule shows why and offers Edit, not Approve.
        "violations": violations,
        "bulk_invalid": bool(violations),
        "show_approve": not violations,
        # phaze-exivg: the optimistic-concurrency token the APPROVE button round-trips back via
        # hx-vals. Always the row's LIVE updated_at at render time -- after an undo/edit/re-propose
        # the next render of this same partial carries the row's NEW value, so a stale button never
        # lingers on screen past its own re-render.
        "updated_at": proposal.updated_at,
        # phaze-5x8za: the same cached glyph phaze-x1qr3.9 wired into the PAGE render of this same
        # partial (_changes_list.html passes `profile=p.set_profile`) -- undefined/None renders the
        # filename cell byte-identical to before this key existed (see the contract in _diff_row.html).
        # `file_record.set_profile` is eager-loaded by the callers of _diff_row_context below
        # (proposal_queries.py's re-fetch statements), never a per-row query.
        "profile": file_record.set_profile,
        **extra_context,
        **attempt_context(proposal, evidence),
    }


async def _diff_row_response(
    request: Request,
    session: AsyncSession,
    proposal: RenameProposal,
    row_id_prefix: str,
    facet: str,
    row_state: str,
    *,
    threshold: int = 90,
    collides: bool | None = None,
    focus_row: bool = False,
    state_note: str | None = None,
) -> HTMLResponse:
    """Render the shared _diff_row.html for a v7 workspace row swap (phaze-3a2j).

    phaze-5xnfk: the owning agent's scan roots are read here so the swapped row names its destination's root
    the way the page render does.

    phaze-ijym2: ``collides`` is this row's answer from :func:`review_collides`, for a response that has
    just changed the row's destination (an edit). ``None`` (every other swap) means no collision proof
    was gathered, and the row says nothing about conflicts, as before.
    """
    roots = await agent_scan_roots(session, {proposal.file.agent_id})
    evidence = (await attempt_evidence(session, [proposal])).get(proposal.id)
    context = _diff_row_context(
        proposal, row_id_prefix, facet, row_state, threshold=threshold, scan_roots=roots.get(proposal.file.agent_id, ()), evidence=evidence
    )
    if context["moved_to"]:
        context["show_edit"] = False  # phaze-gj5rw: a proven move keeps its name and folder (edit_proposal refuses them)
    elif isinstance(move_edit := context["move_edit"], dict):
        # phaze-gj5rw: a move proven to ANOTHER destination: Edit is prefilled with it, the one destination edit accepts.
        context["edit_filename"] = move_edit["filename"]
        context["edit_folder"] = move_edit["folder"]
    if collides:
        context["conflicts"] = [COLLISION_CONFLICT_MESSAGE]
        context["show_approve"] = False
    # phaze-hlvrl.5: a copy set aside on the Duplicates page after the page loaded answers as the page render shows it,
    # set aside with its note and no control, whatever the action was (an undo, an edit, a repeated approve).
    note = await set_aside_note(session, proposal)
    if note is not None:
        row_state = context["row_state"] = "set_aside"
        context["set_aside"] = note
        context["show_approve"] = False
    template = "pipeline/partials/_diff_row.html"
    if request.headers.get("HX-Target") == f"rename-row-{proposal.id}":
        context["bulk_collision"] = collides  # None: a swap that gathered no population collision proof.
        # phaze-3n885: the row's bulk-selection checkbox sits beside the row, outside this swap, so it comes along out of
        # band with the row's new review token and the page render's own rule for whether it can be selected.
        template = "pipeline/partials/_changes_row_response.html"
        context["select_token"] = f"{proposal.id}|{proposal.updated_at.isoformat()}|{context['content_digest']}"
        context["select_enabled"] = row_state == "pending" and not context["violations"] and not collides
    # phaze-gj5rw: the button that was pressed is gone with the old row, so the new row takes focus (as Z's undo does).
    context["focus_row"] = focus_row
    context["state_note"] = state_note
    context["request"] = request
    # phaze-3n885: the decision is announced, and the page re-reads its header, tab and rail counts and its preview once.
    return templates.TemplateResponse(request=request, name=template, context=context, headers=CHANGES_REVIEW_CHANGED_HEADERS)


TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
register_set_glyph_globals(templates.env)
register_page_name_globals(templates.env)
router = APIRouter(prefix="/proposals", tags=["proposals"])

SPARK_W = 80.0
SPARK_H = 24.0


@router.get("/", response_class=RedirectResponse, description="Resolve a legacy ``/proposals/`` bookmark into the v7.0 shell.")
async def list_proposals() -> RedirectResponse:
    """SHELL-05 (D-03): resolve a legacy ``/proposals/`` bookmark into the v7.0 shell.

    phaze-y4s6: this used to also serve an in-page HX-filtered/paginated/sorted table (rendering
    ``proposals/partials/proposal_list.html``, composed of ``proposal_table.html`` +
    ``bulk_actions.html`` + ``pagination.html``). The live v7.0 propose workspace
    (``pipeline/partials/propose_workspace.html`` / ``_propose_list.html``) renders its own list
    through ``routers/shell.py``'s ``_render_stage`` instead -- ``proposals/partials/filter_tabs.html``
    and ``search_box.html`` (still live, included directly by ``propose_workspace.html``) target
    ``/s/propose``, never this bare path. There was no live caller left to preserve an HX-filter
    branch for; the dead list/pagination templates were deleted outright.
    """
    return RedirectResponse(url="/s/propose", status_code=302)


@router.get("/review-counts", response_class=HTMLResponse, description="The live Changes Review header, tab and rail counts, out of band.")
async def review_counts(request: Request, session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    """phaze-3n885: what a decision on Changes Review changed in the counts, read live, as out-of-band swaps.

    The page asks for this once (debounced) after any decision answers with the
    ``changes-review-changed`` event, instead of each decision paying the tag read itself. ``status``
    (the active tab, a query value read by :class:`ListViewState`) decides how many tag decisions
    the header names. Unknown counts render as dashes and say so; the status is still 200, because
    the answer is a true statement about what could be read.
    """
    context = await build_changes_counts_context(request, session)
    return templates.TemplateResponse(request=request, name="pipeline/partials/_changes_counts.html", context=context)


@router.patch("/bulk/undo", response_class=HTMLResponse)
async def bulk_undo(
    request: Request,
    review_tokens: list[ProposalReviewTokenWire] = Form(default=[], max_length=500),
    threshold: int = Form(default=90, ge=90, le=99),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Undo only unchanged approved versions; executed or edited rows remain untouched."""
    reviewed, selected = _parse_bulk_selection(review_tokens, [])
    try:
        reverted = await bulk_undo_approved(session, reviewed)
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=409, detail="Undo conflicts with a new pending proposal. No proposals were reverted; reload and review."
        ) from exc
    context = await build_changes_review_context(request, session, threshold=threshold)
    context["changes_toast"] = (
        f"{reverted} reverted, {len(selected) - reverted} skipped. Edited, executed, or conflicting versions cannot be reverted."
    )
    return templates.TemplateResponse(
        request=request, name="pipeline/partials/_changes_list.html", context=context, headers=CHANGES_REVIEW_CHANGED_HEADERS
    )


# phaze-5wxqa: "Approve this folder" (services/folder_approval.py has the rules). Declared before the /{proposal_id}/...
# routes, which would otherwise take "folder" for a proposal id.
@router.get("/folder/preview", response_class=HTMLResponse, description="List every file of one folder for the Approve this folder dialog.")
async def folder_approval_preview(
    request: Request,
    folder: str = Query(default="", max_length=64),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """The dialog for one folder heading: every pending file under the list's search, with its full new path. Approves nothing."""
    view = changes_view(request)
    try:
        folder_key = await resolve_folder(session, folder)
    except FolderApprovalRefused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.sentence) from refused
    preview = await preview_folder(session, folder_key, view.q)
    context = {
        "preview": preview,
        "folder_digest": folder,
        "manifest": seal_manifest(preview, login_session=login_session_of(request.scope.get("state", {}), request.cookies)) if preview.listed else "",
        "view_query": changes_bulk_query(request, view, selected=request.query_params.get("selected", ""), threshold=90),
    }
    return templates.TemplateResponse(
        request=request, name="pipeline/partials/_changes_folder_approval.html", context=context, headers=DUAL_SHAPE_RESPONSE_HEADERS
    )


@router.patch("/folder/approve", response_class=HTMLResponse, description="Approve exactly the files the Approve this folder dialog listed.")
async def folder_approve(
    request: Request,
    folder: str = Form(default="", max_length=64),
    manifest: str = Form(default="", max_length=MANIFEST_MAX_LENGTH),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Approve the listed files still exactly as listed, whatever their confidence; queue nothing (Execute moves files).

    A manifest phaze did not sign for this login session, one older than 30 minutes, or one for another folder is
    refused before anything is read, with a sentence and no row written; so is an approval Postgres aborted in a lock
    conflict (409, nothing written: press Approve again). The list comes back as after a bulk
    approval: the result sentence, and one batch undo for exactly the rows this approved.
    """
    try:
        checked = open_manifest(manifest, folder_digest=folder, login_session=login_session_of(request.scope.get("state", {}), request.cookies))
        result = await approve_folder(session, checked)
    except FolderApprovalRefused as refused:
        raise HTTPException(status_code=refused.status, detail=refused.sentence) from refused
    context = await build_changes_review_context(request, session, threshold=90)
    context |= {
        "request": request,
        "changes_toast": folder_result_sentence(result, checked.folder),
        "changes_toast_stays": not result.complete,
        "bulk_undo_tokens": [f"{token.proposal_id}|{token.updated_at.isoformat()}|{token.content_digest}" for token in result.approved],
    }
    return templates.TemplateResponse(
        request=request, name="pipeline/partials/_changes_list.html", context=context, headers=CHANGES_REVIEW_CHANGED_HEADERS
    )


@router.patch("/{proposal_id}/approve", response_class=HTMLResponse, description="Approve a proposal and return the updated row.")
async def approve_proposal(
    request: Request,
    proposal_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    expected_updated_at: str | None = Form(default=None),
    content_digest: str | None = Form(default=None),
    threshold: int = Query(default=90, ge=90, le=99),
) -> HTMLResponse:
    """Approve a proposal and return the updated row (phaze-vvmh: one response shape, no OOB stats).

    phaze-exivg: ``expected_updated_at`` is the optimistic-concurrency token the row's own render
    carried (``_diff_row_context``'s ``updated_at``, round-tripped by the APPROVE button's
    hx-vals). Folded into the conditional UPDATE's WHERE clause
    (:func:`~phaze.services.proposal_queries.update_proposal_status`), so a row a concurrent
    ``store_proposals`` upsert rewrote after the page render -- same id, same PENDING status,
    different ``proposed_filename`` / ``proposed_path`` / ``confidence`` -- fails the guard and
    409s instead of being approved sight-unseen. Absent/blank (no token from the browser, e.g. a
    bare API PATCH) is refused with a 400 ("A reviewed proposal version is required"): the check is never skipped.
    """
    parsed_updated_at = _parse_updated_at_token(expected_updated_at)
    if parsed_updated_at is None:
        raise HTTPException(status_code=400, detail="A reviewed proposal version is required")
    # phaze-ggrx5: a repeat of an Approve that already landed (a double click, a second tab) asks for a state the row is already in, so it answers
    # with that row instead of a 409. Only the SAME state is a no-op: every other illegal transition (EXECUTING, EXECUTED, FAILED, REJECTED) and a
    # stale token on a still-pending row keep their refusal below. An APPROVED row cannot be edited (edits are PENDING-only), so what the repeat
    # shows is what was approved.
    repeat = await _already_in_state(session, proposal_id, ProposalStatus.APPROVED)
    if repeat is not None:
        # An APPROVED row is a no-op ONLY for the content the operator reviewed: the digest the Approve button carried must equal the current one.
        # Status alone does not prove that (another tab can undo, edit and approve again). No digest, or a different one, is refused.
        if not content_digest:
            # Nothing was sent to compare, so nothing is claimed about what changed.
            raise HTTPException(
                status_code=409, detail="This proposal is already approved. Nothing was changed. Reload this row to see its current state."
            )
        if content_digest != proposal_review_digest(repeat):
            # The row IS approved: never say "not approved" about it. What changed is its name, or its file's content or name (phaze-ys1oo owns the status).
            raise HTTPException(
                status_code=409,
                detail="This proposal is already approved, but it changed since you reviewed it (its name, or its file's content or name). "
                "Nothing was changed. Reload this row to see its current state.",
            )
        row_id_prefix, facet = _row_target(request, proposal_id)
        return await _diff_row_response(request, session, repeat, row_id_prefix, facet, row_state="approved", threshold=threshold)
    if not content_digest:
        raise HTTPException(status_code=400, detail="A reviewed proposal version is required")
    if str(proposal_id) in await get_review_collision_ids(session):
        raise HTTPException(status_code=409, detail="Destination collides with another pending or approved proposal")
    # phaze-vecbf (operator decision "Block at approve", 2026-12-14, epic phaze-9sftf): a stored row that breaks a name or folder
    # rule stays, but cannot be approved. The row read here is the one the guarded UPDATE below will
    # transition only if its updated_at still equals the reviewed token, so a concurrent rewrite
    # cannot slip an unchecked destination past this check.
    stored = await _stored_destination(session, proposal_id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    filename, path, current_path = stored
    violations = validate_proposed_destination(filename, path, source_name_of(current_path))
    if violations:
        raise HTTPException(status_code=409, detail=f"Cannot approve: {describe_violations(violations)} Edit the proposal first.")
    # phaze-qo9bp: the file's content must still be what the page showed; checked under the row lock, in the transaction the UPDATE commits.
    try:
        checked_sha256 = await require_content_as_shown(session, proposal_id, parsed_updated_at, content_digest)
    except ProposalContentChangedError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="This file's content or name changed after this proposal was shown, so it was not approved. Reload this row to see it as it is now.",
        ) from exc
    if checked_sha256 is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    # phaze-ys1oo: store the hash the digest was just checked against, so Execute can tell a later change of the file.
    proposal = await _guarded_status_update(
        session,
        proposal_id,
        ProposalStatus.APPROVED,
        _APPROVE_REJECT_FROM,
        expected_updated_at=parsed_updated_at,
        approved_sha256=checked_sha256,
    )
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    row_id_prefix, facet = _row_target(request, proposal_id)
    return await _diff_row_response(request, session, proposal, row_id_prefix, facet, row_state="approved", threshold=threshold)


@router.patch("/{proposal_id}/reject", response_class=HTMLResponse, description="Reject a proposal and return the updated row.")
async def reject_proposal(
    request: Request,
    proposal_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    expected_updated_at: str | None = Form(default=None),
    threshold: int = Query(default=90, ge=90, le=99),
) -> HTMLResponse:
    """Reject a proposal and return the updated row (phaze-vvmh: one response shape, no OOB stats)."""
    repeat = await _already_in_state(session, proposal_id, ProposalStatus.REJECTED)  # phaze-ggrx5: a repeat into the SAME state is a no-op
    if repeat is not None:
        row_id_prefix, facet = _row_target(request, proposal_id)
        return await _diff_row_response(request, session, repeat, row_id_prefix, facet, row_state="rejected", threshold=threshold)
    proposal = await _guarded_status_update(
        session, proposal_id, ProposalStatus.REJECTED, _APPROVE_REJECT_FROM, expected_updated_at=_parse_updated_at_token(expected_updated_at)
    )
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    row_id_prefix, facet = _row_target(request, proposal_id)
    return await _diff_row_response(request, session, proposal, row_id_prefix, facet, row_state="rejected", threshold=threshold)


@router.patch("/{proposal_id}/undo", response_class=HTMLResponse, description="Revert a proposal to pending status and return the updated row.")
async def undo_proposal(
    request: Request,
    proposal_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    expected_updated_at: str | None = Form(default=None),
    threshold: int = Query(default=90, ge=90, le=99),
) -> HTMLResponse:
    """Revert a proposal to pending status and return the updated row (phaze-vvmh: no OOB stats)."""
    proposal = await _guarded_status_update(
        session, proposal_id, ProposalStatus.PENDING, _UNDO_FROM, expected_updated_at=_parse_updated_at_token(expected_updated_at)
    )
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    row_id_prefix, facet = _row_target(request, proposal_id)
    # phaze-3n885: a row back in PENDING reserves its destination again, so its swap says whether that collides, as a reload would.
    return await _diff_row_response(
        request,
        session,
        proposal,
        row_id_prefix,
        facet,
        row_state="pending",
        threshold=threshold,
        collides=await review_collides(session, proposal_id),
    )


@router.get(
    "/{proposal_id}/state",
    response_class=HTMLResponse,
    description="Read one proposal's current state as its row: what 'Reload this row' asks after a result the page could not confirm.",
)
async def proposal_state(
    request: Request,
    proposal_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    tab: str = Query(default="all", max_length=32),
    threshold: int = Query(default=90, ge=90, le=99),
) -> HTMLResponse:
    """The row as it stands now, built the way an action's answer is, wherever the open tab is.

    Read only: no write and no lock. A row the open ``tab`` does not list any more carries a sentence saying so, so the
    operator sees what happened to it (approved, rejected, moved) without the row vanishing from under them.
    """
    result = await session.execute(
        select(RenameProposal).options(selectinload(RenameProposal.file).selectinload(FileRecord.set_profile)).where(RenameProposal.id == proposal_id)
    )
    proposal = result.scalar_one_or_none()
    if proposal is None:
        raise HTTPException(status_code=404, detail="This proposal was not found. It may have been removed.")
    row_id_prefix, facet = _row_target(request, proposal_id)
    row_state = _ROW_STATE_FOR_STATUS[ProposalStatus(proposal.status)]
    note = None
    if not await proposal_belongs_to_tab(session, proposal_id, tab):
        note = await _leaves_list_note(session, proposal, row_state)
    return await _diff_row_response(
        request,
        session,
        proposal,
        row_id_prefix,
        facet,
        row_state=row_state,
        threshold=threshold,
        collides=await review_collides(session, proposal_id) if row_state == "pending" else None,
        state_note=note,
        focus_row=True,  # the Reload button that asked is gone with the old row: the new row takes focus
    )


async def _leaves_list_note(session: AsyncSession, proposal: RenameProposal, row_state: str) -> str:
    """``"Approved. This row leaves this list when you reload it."``: the state's name, then what reloading does."""
    word = "Set aside" if await set_aside_note(session, proposal) is not None else _STATE_WORD[row_state]
    return f"{word}. This row leaves this list when you reload it."


_STATE_WORD = {
    "pending": "Waiting for review",
    "approved": "Approved",
    "rejected": "Rejected",
    "executing": "Moving",
    "executed": "Moved",
    "failed": "Failed",
}


@router.patch(
    "/{proposal_id}/review-again",
    response_class=HTMLResponse,
    description="Send a failed rename back to review, as pending (never approved), and return the updated row.",
)
async def review_again_proposal(
    request: Request,
    proposal_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    expected_updated_at: str | None = Form(default=None),
    threshold: int = Query(default=90, ge=90, le=99),
) -> HTMLResponse:
    """phaze-gj5rw (review R1 F2): REVIEW AGAIN on a failed row. See :mod:`phaze.services.proposal_review_again`.

    ``expected_updated_at`` is the failed row's version, as its row rendered it; it is required. The answer is the
    row, now pending, so it can be edited and approved in place. Nothing is approved and no job is queued.
    """
    parsed_updated_at = _parse_updated_at_token(expected_updated_at)
    if parsed_updated_at is None:
        raise HTTPException(status_code=400, detail="A loaded proposal version is required")
    try:
        proposal = await review_again(session, proposal_id, parsed_updated_at)
    except ReviewAgainRefusedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    row_id_prefix, facet = _row_target(request, proposal_id)
    return await _diff_row_response(
        request,
        session,
        proposal,
        row_id_prefix,
        facet,
        row_state="pending",
        threshold=threshold,
        collides=await review_collides(session, proposal_id),
        focus_row=True,
    )


@router.get("/{proposal_id}/detail", response_class=HTMLResponse)
async def row_detail(
    request: Request,
    proposal_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Return the expanded detail panel for a proposal row."""
    proposal = await get_proposal_with_file(session, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return templates.TemplateResponse(
        request=request,
        name="proposals/partials/row_detail.html",
        context={"request": request, "proposal": proposal},
    )


@router.get(
    "/{proposal_id}/timeline",
    response_class=HTMLResponse,
    description="Return the multi-lane analysis-window timeline fragment for a proposal's file.",
)
async def proposal_timeline(
    request: Request,
    proposal_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Return the multi-lane analysis-window timeline fragment for a proposal's file.

    Resolves the proposal to its ``file_id`` and renders the windows scoped
    strictly by that ``file_id`` (broken-access-control mitigation, T-31-06-02),
    behind the same review-UI surface as the rest of this router.
    """
    proposal = await get_proposal_with_file(session, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")

    file_id = proposal.file_id
    stmt = select(AnalysisWindow).where(AnalysisWindow.file_id == file_id).order_by(AnalysisWindow.tier, AnalysisWindow.window_index)
    result = await session.execute(stmt)
    windows = list(result.scalars().all())

    # phaze-w55w1: the Phase 44 AnalysisResult fetch that fed the "Sampled" badge and the
    # "Deepen analysis" button is gone with them (``docs/design/0007-windowed-analysis.md``, §7) -- the timeline renders from
    # AnalysisWindow rows alone, which is the full coverage now that nothing is sampled.
    #
    # phaze-x1qr3.5 reads the row again, for one strictly different purpose: the coverage chip's
    # PLANNED-vs-ANALYZED counters. This is not the "Sampled" badge returning. That badge claimed
    # the analysis had deliberately skipped windows and offered a button to go deeper; the chip
    # states how many of the windows the analysis child itself planned were actually analyzed,
    # which is a fact only this row holds -- counting the stored AnalysisWindow rows can report
    # what exists and can therefore never reveal a window that is missing. There is no deepen
    # path, no cap and no stride to go with it: an incomplete count is a failed or partial run to
    # be shown honestly, not an invitation to re-analyze.
    analysis = (await session.execute(select(AnalysisResult).where(AnalysisResult.file_id == file_id))).scalar_one_or_none()

    # phaze-0zx26: the rest-position `peak_sec` this payload carries has to be the SAME figure
    # the record page shows for this file -- `session.get` mirrors routers/record.py's own read,
    # `None` for a file never analyzed to completion or predating the projection backfill.
    set_profile = await session.get(SetProfile, file_id)

    # phaze-jvo7i / phaze-7hcgn.4: the same sub-window and beat-grid read as routers/record.py (one helper), so a
    # proposal row's river and ruler agree with the record page's for the same file.
    subwindows, beat_grid = await load_timeline_grids(session, file_id)

    return templates.TemplateResponse(
        request=request,
        name="proposals/partials/analysis_timeline.html",
        context={
            "request": request,
            "proposal": proposal,
            "file_id": file_id,
            **build_analysis_timeline_context(windows, analysis=analysis, set_profile=set_profile, subwindows=subwindows, beat_grid=beat_grid),
        },
    )


_EDIT_FIELD_LABELS: dict[str, str] = {"filename": "Filename", "folder": "Folder"}


def _normalize_folder(proposed_path: str) -> str | None:
    """The folder an operator typed, as it would be stored; ``None`` for an empty one (rename in place).

    Whitespace around the value is dropped, and a relative folder loses its trailing ``/`` and doubled
    ``//``. A value starting with ``/`` (or ``\\``) is kept as typed so the validator refuses it as
    absolute: review R5 F3 found ``/etc/cron.d`` stored as the relative ``etc/cron.d`` with no notice,
    and ``///`` must not quietly become "rename in place".
    """
    value = proposed_path.strip()
    if not value:
        return None
    if value.startswith(("/", "\\")):
        return value
    value = trim_path_parts(value).rstrip("/")
    while "//" in value:
        value = value.replace("//", "/")
    return value


def _edit_violations(filename: str, folder: str | None, source_name: str) -> dict[str, str]:
    """Each edited field that breaks a rule, mapped to the sentences of the rules it breaks (phaze-vecbf, phaze-ijym2).

    Both fields go through the one destination validator (:mod:`phaze.services.destination_validation`)
    before anything is written, so an edit is stored whole or not at all.
    """
    found: dict[str, str] = {}
    name_violations = validate_proposed_filename(filename, source_name)
    if name_violations:
        found["filename"] = describe_violations(name_violations)
    folder_violations = validate_proposed_path(folder)
    if folder_violations:
        found["folder"] = describe_violations(folder_violations)
    return found


async def _stored_destination(session: AsyncSession, proposal_id: uuid.UUID) -> tuple[str, str | None, str] | None:
    """``(proposed_filename, proposed_path, current_path)`` of one proposal, or None when it does not exist.

    Read as plain columns, not as an ORM entity: the session is ``expire_on_commit=False``, so an
    entity loaded here would sit in the identity map and the route's later re-select would hand back
    its pre-write attributes (status, ``updated_at``) instead of the row it just wrote.
    """
    row = (
        await session.execute(
            select(RenameProposal.proposed_filename, RenameProposal.proposed_path, FileRecord.current_path)
            .join(FileRecord, RenameProposal.file_id == FileRecord.id)
            .where(RenameProposal.id == proposal_id)
        )
    ).one_or_none()
    return None if row is None else (row[0], row[1], row[2])


@router.patch("/{proposal_id}/edit", response_class=HTMLResponse, description="Save an operator edit of a proposal's name and folder BEFORE approve.")
async def edit_proposal(
    request: Request,
    proposal_id: uuid.UUID,
    proposed_filename: str | None = Form(default=None),
    proposed_path: str | None = Form(default=None),
    expected_updated_at: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
    threshold: int = Query(default=90, ge=90, le=99),
) -> Response:
    """REVIEW-01 (D-05), phaze-ijym2: save the edited file name AND destination folder in one write.

    Both values are validated first; if either breaks a rule, neither is written and the ``400``
    names the field (``Filename:`` / ``Folder:``) in ``detail``, with each field's sentences under
    ``fields`` so the row can show them beside the input. An empty folder stores NULL, "rename in
    place", never ``""``. ``expected_updated_at`` is the row's version when the page loaded, as
    Approve sends it; it is required, and folded into the UPDATE, so an edit typed against a row
    that has changed since is refused (409) instead of overwriting what the operator never saw.

    The row stays PENDING and the LLM is NOT re-run. The response is the row itself
    (``hx-swap="outerHTML"``, R-6), carrying the row's new version and digest so the next Save or
    Approve is accepted, and the destination conflict the edit created or cleared.
    """
    parsed_updated_at = _parse_updated_at_token(expected_updated_at)
    if parsed_updated_at is None:
        raise HTTPException(status_code=400, detail="A loaded proposal version is required")
    # Both fields are always sent, so a client that leaves the folder out cannot clear it by accident: an empty
    # folder ("rename in place") has to be asked for. Presence is read off the form itself, because FastAPI hands
    # an empty form value to the handler as the parameter's default, which would make "" and "not sent" look alike.
    # Exactly one value per field, too: a row sits inside the Changes Review bulk form, and a second value would be
    # another row's input, which FastAPI would silently pick over this row's own (the last value wins).
    sent = await request.form()
    malformed = {
        field: f"{_EDIT_FIELD_LABELS[field]} was not sent." if not sent.getlist(key) else f"{_EDIT_FIELD_LABELS[field]} was sent more than once."
        for field, key in (("filename", "proposed_filename"), ("folder", "proposed_path"))
        if len(sent.getlist(key)) != 1
    }
    if malformed:
        return JSONResponse(status_code=400, content={"detail": " ".join(malformed.values()), "fields": malformed})
    stored = await _stored_destination(session, proposal_id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    # phaze-gj5rw: a row reviewed again after a move phaze can prove keeps the proven destination. The file is no longer
    # at its recorded path; executing THAT destination lets the agent adopt the move, and any other one would fail. So
    # a row already pointing there keeps its name and folder, and one pointing elsewhere may be changed to it alone.
    proven = await proven_move_of(session, proposal_id)
    if proven is not None and proven.own:
        raise HTTPException(status_code=409, detail=moved_edit_refusal(proven.destination))
    filename = (proposed_filename or "").strip()
    folder = _normalize_folder(proposed_path or "")
    if proven is not None and destination_display(folder or "", filename) != proven.destination:
        raise HTTPException(status_code=409, detail=moved_elsewhere_edit_refusal(proven.destination))
    violations = _edit_violations(filename, folder, source_name_of(stored[2]))
    if violations:
        detail = " ".join(f"{_EDIT_FIELD_LABELS[field]}: {message}" for field, message in violations.items())
        return JSONResponse(status_code=400, content={"detail": detail, "fields": violations})
    # phaze-3tj4: edits are only legal on PENDING rows. Without this guard an edit that lands after
    # a concurrent approval rewrote the proposed_path an APPROVED row feeds into execution_dispatch,
    # redirecting a reviewed move to an unreviewed destination (and edits to terminal EXECUTED/FAILED
    # rows corrupted the historical record). update_proposal_fields evaluates the from-state and the
    # loaded version inside the UPDATE and raises ProposalEditRefusedError (phaze-3mru) or
    # ProposalStaleWriteError (phaze-ijym2), both 409 with different words.
    try:
        proposal = await update_proposal_fields(
            session,
            proposal_id,
            proposed_filename=filename,
            proposed_path=CLEAR_FIELD if folder is None else folder,
            allowed_from=_APPROVE_REJECT_FROM,
            expected_updated_at=parsed_updated_at,
        )
    except ProposalEditRefusedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ProposalStaleWriteError as exc:
        raise HTTPException(
            status_code=409, detail="This proposal changed since you loaded it. Reload this row to see its current name and folder before editing."
        ) from exc
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    row_id_prefix, facet = _row_target(request, proposal_id)
    return await _diff_row_response(
        request,
        session,
        proposal,
        row_id_prefix,
        facet,
        row_state=_ROW_STATE_FOR_STATUS[ProposalStatus(proposal.status)],
        threshold=threshold,
        collides=await review_collides(session, proposal_id),
    )


def _parse_bulk_selection(review_tokens: list[str], proposal_ids: list[str]) -> tuple[list[ProposalReviewToken], list[uuid.UUID]]:
    """Parse Changes Review's submitted selection into review tokens plus a deduplicated id list.

    phaze-3st0: ``proposal_ids`` is a browser-held id-set that may be arbitrarily stale (request_
    guards.py contract rule 2, ELEMENT case) -- a malformed/empty entry in EITHER form field is
    SKIPPED rather than rejecting the whole request; mirrors tracklists.trigger_scan's identical
    id-list guard.

    ``review_tokens`` carry the concurrency proof (``id|updated_at|content_digest``) that
    :func:`bulk_approve_selected_above_confidence` needs; ``proposal_ids`` is the wider legacy
    selection with no such proof, used by the reject path instead. The returned ``uuids`` is the
    union of both sources, in the order first seen, deduplicated -- ``bulk_action`` relies on that
    order when it hands the list to ``bulk_update_status``.

    phaze-vu88k.4: the dedup test used to be ``parsed not in uuids`` against a LIST that grows as
    the loop runs -- O(n*m) over the submitted set. ``seen`` mirrors ``uuids`` for the membership
    test ONLY; ``uuids`` stays a list because callers depend on its insertion order.
    """
    reviewed: list[ProposalReviewToken] = []
    for token in review_tokens:
        try:
            raw_id, raw_updated_at, content_digest = token.split("|", 2)
            reviewed.append(
                ProposalReviewToken(
                    proposal_id=uuid.UUID(raw_id),
                    updated_at=datetime.fromisoformat(raw_updated_at),
                    content_digest=content_digest,
                )
            )
        except (TypeError, ValueError):
            continue
    uuids = list(dict.fromkeys(token.proposal_id for token in reviewed))
    seen = set(uuids)
    for pid in proposal_ids:
        try:
            parsed = uuid.UUID(pid)
        except ValueError:
            continue
        if parsed not in seen:
            seen.add(parsed)
            uuids.append(parsed)
    return reviewed, uuids


async def _transition_selected_proposals(
    session: AsyncSession, action: str, reviewed: list[ProposalReviewToken], uuids: list[uuid.UUID], *, threshold: int = 90, search: str = ""
) -> tuple[int, str, list[ProposalReviewToken]]:
    """Apply the operator's chosen bulk action to the parsed selection.

    Returns ``(applied, toast_action, undo_tokens)`` -- the number of rows that ACTUALLY transitioned (never
    the selection size, phaze-uu17), the verb ``_bulk_toast`` phrases it with, and the
    post-approval versions returned by the guarded write.

    phaze-uu17: only PENDING rows may be bulk approved/rejected; terminal EXECUTED/FAILED rows
    selected via the "All" tab are skipped, and the returned count reflects only real transitions.

    phaze-a6hm.11: the reject path's single guarded UPDATE is what makes the endpoint safe to
    double-submit -- ``allowed_from`` is evaluated INSIDE the UPDATE's WHERE clause, in one
    statement, so there is no read-then-write window for a concurrent submission to slip through
    (the phaze-u28m TOCTOU shape), and a replay of the same ids after the first submit matches
    zero rows because those rows are no longer PENDING. The action is idempotent by construction
    rather than by locking or a client-side guard, and the second submission's count is honestly 0
    rather than a repeat of the first answer.

    phaze-p0iy7: ``search`` is the Changes Review search the request was made under. Both writes take it into their
    own UPDATE's WHERE, so neither approves nor rejects a row that does not match it at the moment of the write.
    """
    if action == "approve_eligible":
        try:
            approved = await bulk_approve_selected_with_tokens(session, reviewed, threshold=threshold / 100, search=search)
        except DBAPIError as exc:
            # A lock conflict Postgres broke by aborting this side: the whole transaction rolls back, as for a folder approval.
            if getattr(exc.orig, "sqlstate", None) not in LOCK_CONFLICT_SQLSTATES:
                raise
            await session.rollback()
            raise HTTPException(status_code=409, detail=LOCK_CONFLICT) from exc
        return len(approved), "approve", approved
    return await bulk_update_status(session, uuids, ProposalStatus.REJECTED, allowed_from=_APPROVE_REJECT_FROM, search=search), action, []


@router.patch("/bulk", response_class=HTMLResponse, description="Bulk approve or reject the selection Changes Review submitted.")
async def bulk_action(
    request: Request,
    action: str = Form(...),
    proposal_ids: list[str] = Form(default=[]),
    review_tokens: list[ProposalReviewTokenWire] = Form(default=[], max_length=500),
    threshold: int = Form(default=90, ge=90, le=99),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Bulk approve or reject the selection Changes Review submitted.

    Selection parsing lives in :func:`_parse_bulk_selection` and the transition itself in
    :func:`_transition_selected_proposals`; see their docstrings for the malformed-id skip
    (phaze-3st0), the review-token/dedup semantics, and the idempotent-reject guarantee.

    ONE ROUTE, ONE RESPONSE SHAPE. This endpoint has twice carried a second, ``HX-Target``-forked
    branch that outlived the surface it answered, and both are now gone:

    * phaze-y4s6 removed the legacy ``#proposal-list-container`` fork (``bulk_actions.html`` and
      friends), which had no live caller after the v7 cutover.
    * phaze-7tiqp removed the fallthrough that rendered
      ``pipeline/partials/_propose_bulk_response.html``. Its caller was the Propose bulk bar,
      deleted by phaze-tzy6s.7 (bf45fe06); ``docs/design/0008-changes-review-approval-boundary.md`` then made Changes Review the only surface that
      authorizes anything, so Propose is preparation-only and has no decision controls to reach
      this route with. The one live caller is ``pipeline/partials/_changes_list.html:46``, whose
      ``hx-target`` is ``#{{ changes_list_id }}`` -- always ``CHANGES_LIST_CONTAINER_ID`` -- so the
      fallthrough was reachable only by a hand-built request and answered it with a re-render of a
      container the caller had not asked about.

    A caller that names no ``HX-Target`` at all therefore gets the Changes Review list body, which
    is the surface that owns this action. That is the same property ``_row_target`` settled on for
    the single-row mutations (phaze-vvmh): one shape per route, rather than a second shape kept
    alive by tests.
    """
    if action not in ("approve_eligible", "reject"):
        raise HTTPException(status_code=400, detail="Action must be 'approve_eligible' or 'reject'")
    reviewed, uuids = _parse_bulk_selection(review_tokens, proposal_ids)
    # phaze-p0iy7: the search comes from this request's own URL (the preview builds it from the list's), like the tab.
    count, toast_action, undo_tokens = await _transition_selected_proposals(
        session, action, reviewed, uuids, threshold=threshold, search=changes_view(request).q
    )

    changes_context = await build_changes_review_context(request, session, threshold=threshold)
    changes_context |= {
        "request": request,
        # The toast quotes `count` -- the rows that ACTUALLY transitioned -- and names the
        # skipped remainder explicitly when the two differ (phaze-uu17 acceptance). An operator
        # who selects 50 rows of which 12 were still pending is told "12 approved · 38 skipped
        # (already actioned)", never "50 approved". Reporting the selection size would be a
        # confident lie about an irreplaceable archive, which is the failure that bead names.
        "changes_toast": _bulk_toast(
            toast_action,
            requested=len(uuids),
            applied=count,
            content_changed=(
                await count_content_changed(session, reviewed, exclude={token.proposal_id for token in undo_tokens})
                if toast_action == "approve" and len(uuids) > count
                else 0
            ),
        ),
        "bulk_undo_tokens": [f"{token.proposal_id}|{token.updated_at.isoformat()}|{token.content_digest}" for token in undo_tokens],
    }
    return templates.TemplateResponse(
        request=request, name="pipeline/partials/_changes_list.html", context=changes_context, headers=CHANGES_REVIEW_CHANGED_HEADERS
    )


@router.post("/bulk/preview", response_model=None)
async def bulk_approval_preview(
    request: Request,
    review_tokens: list[ProposalReviewTokenWire] = Form(default=[], max_length=500),
    threshold: int = Form(default=90, ge=90, le=99),
    scope: Literal["selected", "filtered"] = Form(default="selected"),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse | HTMLResponse:
    """Inspect the exact eligible selection without changing any proposal or dispatching work."""
    reviewed, selected = _parse_bulk_selection(review_tokens, [])
    view = changes_view(request)
    preview = await preview_bulk_approval_page(
        session, reviewed if scope == "selected" else None, status=view.status, threshold=threshold / 100, search=view.q
    )
    eligible = preview.tokens
    # phaze-p0iy7: a capped preview says how many pending proposals at the threshold match in all (before the collision and
    # name-rule checks, which only the listed rows get).
    matching_total = await count_pending_above_confidence(session, threshold=threshold / 100, search=view.q) if preview.capped else None
    agent_ids = {proposal.file.agent_id for proposal in preview.proposals}
    agent_roots = (
        {
            row.id: list(row.scan_roots or [])
            for row in (await session.execute(select(Agent.id, Agent.scan_roots).where(Agent.id.in_(agent_ids)))).all()
        }
        if agent_ids
        else {}
    )
    context = {
        "threshold": threshold,
        "scope": scope,
        "capped": preview.capped,
        "search": view.q,
        "matching_total": matching_total,
        "eligible_count": len(eligible),
        "skipped_count": len(set(selected)) - len(eligible) if scope == "selected" else None,
        "eligible_ids": [str(token.proposal_id) for token in eligible],
        "review_tokens": [f"{token.proposal_id}|{token.updated_at.isoformat()}|{token.content_digest}" for token in eligible],
        "view_query": changes_bulk_query(request, view, selected=request.query_params.get("selected", ""), threshold=threshold),
        "preview_rows": [
            {
                "id": str(proposal.id),
                "before_filename": proposal.file.original_filename,
                "before_destination": proposal.file.current_path,
                "after_filename": proposal.proposed_filename,
                "after_destination": display_destination(
                    proposal.file.current_path, proposal.proposed_path, proposal.proposed_filename, agent_roots.get(proposal.file.agent_id, ())
                ),
                "confidence": proposal.confidence,
            }
            for proposal in preview.proposals
        ],
    }
    if wants_fragment(request):
        return templates.TemplateResponse(
            request=request,
            name="pipeline/partials/_changes_bulk_preview.html",
            context=context,
            headers=DUAL_SHAPE_RESPONSE_HEADERS,
        )
    return JSONResponse(context, headers=DUAL_SHAPE_RESPONSE_HEADERS)
