"""Every per-stage context builder, and the ``stage -> builder`` dispatch map that indexes them.

Split out of the single-module ``routers/shell.py`` by phaze-bk9el.16. Each builder moved
VERBATIM -- same body, same signature, same docstring -- as did ``_STAGE_CONTEXT_BUILDERS``, whose
key set and key ORDER are pinned by the characterization golden.

``build_propose_list_context`` and ``build_changes_review_context`` are public because they have a
SECOND caller outside the shell (``proposals.bulk_action`` re-renders the same list after a bulk
action); the rest are private to the render path. They live here rather than in their own module
because they are stage contexts like the others -- ``propose`` and ``rename``/``move``/``tagwrite``
are their entries in the map below.

PATCH TARGETS MOVED WITH THE CODE. ``_metadata_stage_context`` resolves
``get_metadata_selection_summary`` and peers, and ``_dedupe_stage_context`` /
``_cue_stage_context`` resolve ``get_dedupe_groups`` / ``get_cue_review_cards``, through THIS
module's globals -- so a test that substitutes them patches
``phaze.routers.shell.stage_context.<name>``. A consequence of moving the functions, not a change
to them.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from urllib.parse import urlencode
import uuid

from fastapi import HTTPException
from sqlalchemy import func, select
import structlog

from phaze.config import get_settings
from phaze.enums.stage import Stage, Status
from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.routers.admin_agents import build_agents_pane_context
from phaze.routers.admin_runtime_config import build_runtime_config_pane_context
from phaze.routers.execution import build_audit_log_context, load_active_batch_context
from phaze.routers.pipeline import FILES_SORT, build_dashboard_context
from phaze.routers.pipeline_scans import RECENT_SCANS_SORT, build_recent_scans
from phaze.routers.proposal_sort import CHANGES_SORT, PROPOSE_SORT
from phaze.routers.shell.stage_maps import _EMPTY_STATE_PARTIAL, CHANGES_LIST_CONTAINER_ID, PROPOSE_LIST_CONTAINER_ID, _stage_partial
from phaze.routers.shell.summary import _build_summary_context
from phaze.routers.view_state import PAGE_SIZE_CHOICES, ListViewState
from phaze.runtime_config import effective_settings
from phaze.services.dedup import GROUP_PAGE_SIZE, RESOLVED_PAGE_SIZE, count_duplicate_groups, get_resolved_groups
from phaze.services.execution_preflight import get_execution_preflight
from phaze.services.junk_review_page import GROUP_PAGE_SIZE as JUNK_GROUP_PAGE_SIZE, count_open_groups, list_open_groups
from phaze.services.pagination import DEFAULT_PAGE_SIZE, clamp_page, clamp_page_size
from phaze.services.pipeline import (
    MAX_NAME_FILTER_LENGTH,
    ORPHANED_BUCKET,
    analyze_lanes_content_hash,
    count_proposal_pending_files,
    get_files_page,
    get_match_pending_tracklists,
    get_metadata_activity_summary,
    get_metadata_selection_summary,
    get_metadata_status_snapshot,
    get_stage_activity_snapshot,
    get_stage_progress,
    normalize_name_filter,
)
from phaze.services.pipeline.review_counts import note_execute_ready, note_review_pending, read_live_execute_ready
from phaze.services.proposal_context import SENT_FIELD_GROUPS, llm_provider_name
from phaze.services.proposal_queries import (
    CHANGES_SEARCH_MAX_LENGTH,
    Pagination,
    changes_search_matches,
    get_proposal_stats,
    normalize_changes_search,
)
from phaze.services.review import (
    ChangesReviewStats,
    count_cue_review_candidates,
    dedupe_subcount_text,
    get_changes_file_page,
    get_changes_group_counts,
    get_changes_review_page,
    get_changes_review_stats,
    get_cue_review_cards,
    get_dedupe_groups,
    get_proposal_workspace_page,
    get_tagwrite_review_page,
)
from phaze.services.review_changes import CHANGES_TAB_KEYS, CHANGES_TABS, GROUP_DIGEST_LENGTH, ChangesFilePage, ChangesReviewPage, group_digest
from phaze.services.review_tagwrite import TagwriteReviewPage, get_recent_completed_tagwrite_links
from phaze.utils.humanize import NO_DATA, format_count


logger = structlog.get_logger(__name__)


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    # phaze-bk9el.16: type-only here. None of these builders is a FastAPI endpoint -- the two
    # route handlers stayed in the package __init__ -- so nothing resolves these annotations at
    # runtime and the TYPE_CHECKING move that CLAUDE.md warns about for Pydantic/FastAPI models
    # does not apply.
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.config import ControlSettings


async def _analyze_file_count(session: AsyncSession) -> int:
    """Return the total ``FileRecord`` count, degrade-safe (RECORD-04).

    A lightweight ``COUNT(*)`` read. On ANY error it returns a non-zero sentinel so a
    transient DB issue can NEVER falsely trip the first-run empty state (better to show
    the normal dashboard than to wrongly claim the archive is empty).

    The read runs inside a SAVEPOINT (``session.begin_nested()``), mirroring the CR-01 idiom
    :func:`phaze.services.pipeline._agent_stage_buckets` / :func:`~phaze.services.pipeline.get_agent_recent_scans`
    already document: ``_render_stage``'s analyze branch calls this AFTER ``build_dashboard_context``
    has loaded ``Agent`` / ``ScanBatch`` ORM rows into the SAME request session's identity map. A
    plain ``session.rollback()`` here would expire those already-loaded rows and 500 the subsequent
    Jinja render on the next lazy load (WR-05) -- exactly the DB hiccup this degrade path exists to
    survive. On error the nested scope is rolled back ALONE, recovering the aborted transaction
    without poisoning downstream reads on this same session.
    """
    try:
        async with session.begin_nested():
            result = await session.execute(select(func.count(FileRecord.id)))
    except Exception:
        # Broad by design (see docstring): ANY failure of this COUNT(*) -- driver error,
        # pool exhaustion, a transient network blip -- must degrade to "not empty" rather
        # than propagate, so a DB hiccup can never falsely trip the first-run empty state.
        return 1
    return int(result.scalar() or 0)


async def build_propose_list_context(request: Request, session: AsyncSession) -> dict[str, Any]:
    """Build every context key ``_propose_list.html`` needs, from ``request.query_params`` alone.

    Phase 60 (60-03, D-01): the Propose generation view over the shared RenameProposal source (NOT a
    diff). The Model column renders the model RECORDED on each row (phaze-qe6dp), not the setting; ``llm_model`` is the
    configured one, named in the "what is sent" notice; a plain str off ``effective_settings(get_settings())``'s process-wide ``ControlSettings`` instance (no
    DB, no enqueue). oob_counts stays False (Pitfall 5); the live sub-count rides the single chrome
    poll's OOB seeds.

    phaze-a6hm.2 / .9: the row read is the FILTERED + SEARCHED + PAGINATED
    ``get_proposal_workspace_page``, not the flat pending-only ``get_pending_proposal_rows``. Both
    emit the same row dict shape, so ``_file_table.html`` is unchanged by the swap. The display state
    comes from ``ListViewState.from_request`` -- the query string is the single source of truth for
    which slice is on screen, which is what makes the view bookmarkable, swap-stable and
    restore-correct in one move (see view_state.py). Defaults to ``status="pending"``: the
    workspace's job is the review queue, and landing on "all" would bury it under executed rows.

    phaze-a6hm.11 EXTRACTED this out of ``_render_stage`` so it has a SECOND caller:
    ``proposals.bulk_action``, which must re-render this exact list after a bulk approve/reject.
    That is the whole reason it is a function rather than an inline branch. A bulk action that
    rebuilt the context itself would be a second, independently-drifting description of what the
    container holds -- and "two producers of one container that disagree" is the phaze-7j50 defect
    this molecule already paid for once. Because BOTH callers derive the view from
    ``request.query_params`` through the same ``ListViewState.from_request``, the post-action
    re-render lands on the same filter/search/sort/page by construction, not by the bulk form
    remembering to restate six values (the phaze-gc5d guarantee, obtained structurally).

    The returned mapping is merged into the caller's base context; it is never a whole context on
    its own (it carries no ``request``/chrome keys).
    """
    settings = cast("ControlSettings", effective_settings(get_settings()))
    view = ListViewState.from_request(request)
    # phaze-a6hm.10: the ONE resolution of this table's sort. `view.sort`/`view.order` are still
    # untrusted here -- ListViewState is a total PARSER, not a validator, so it will happily hand
    # back `sort="; DROP"` from a hand-edited URL. `resolve` is the gate: it matches by equality
    # against the enumerated keys and degrades anything else to `confidence`, so the string
    # cannot reach a column (column_sort rule 2) and does not 422 a render-path GET (rule 3).
    #
    # `sort_view_state()` is what makes the two contracts compose instead of compete. Header URLs
    # are spelled by SortState.url_for -- that is what _file_table.html calls, for all nine
    # workspaces that include it -- and this feeds it the status/search/page_size to preserve,
    # derived from ListViewState.params so the two can never enumerate different parameters. The
    # pager, tabs and search box keep spelling their own URLs with view.query(), which already
    # carries sort/order through, so a page change stays inside the operator's chosen order.
    sort_state = PROPOSE_SORT.resolve(sort=view.sort, order=view.order, view_state=view.sort_view_state())
    page = await get_proposal_workspace_page(
        session,
        status=view.status,
        search=view.q,
        page=view.page,
        page_size=view.page_size,
        sort=sort_state,
    )
    # phaze-1aybg: the GENERATE ALL confirm must quote the population the trigger actually
    # enqueues -- POST /pipeline/proposals batches ``get_proposal_pending_batches``'s convergence
    # set (files with metadata + completed analysis and NO proposal row yet), which is DISJOINT
    # from ``propose_stats.pending`` (RenameProposal rows already generated and awaiting review).
    # ``count_proposal_pending_files`` shares the exact predicate (`_proposal_pending_clauses`)
    # with the batching producer, so this count and the trigger's enqueue set can never drift
    # apart. Kept separate from ``propose_stats``, which stays the review-tab counts only.
    generation_pending = await count_proposal_pending_files(session)
    return {
        "propose_view": view,
        "sort": sort_state,
        "propose_proposals": page.rows,
        "propose_pagination": page.pagination,
        "propose_stats": page.stats,
        "propose_generation_pending": generation_pending,
        "propose_list_id": PROPOSE_LIST_CONTAINER_ID,
        # The pager's destination and page-size choices live in the BASE context (not a template
        # {% with %}) because _propose_list.html has three producers -- the full workspace render,
        # the bare fragment the router returns for a container-targeted swap, and the bulk response.
        # A value threaded in by only one of them would be missing on the others, and the pager
        # would render with empty hx-get URLs: controls that look fine and navigate nowhere.
        "pager_url": "/s/propose",
        "pager_target": f"#{PROPOSE_LIST_CONTAINER_ID}",
        "page_size_choices": PAGE_SIZE_CHOICES,
        "llm_model": settings.llm_model,
        "llm_provider": llm_provider_name(settings.llm_model),
        "llm_sent_fields": [label for label, _keys in SENT_FIELD_GROUPS],
    }


def _parse_selected_ids(raw_value: str, limit: int = 100) -> list[str]:
    """The valid UUIDs in a comma-separated ``selected`` query value, capped at ``limit``.

    Unparseable entries are skipped rather than rejected -- the value round-trips through URLs the
    operator can edit, and one bad id should not discard a whole selection. The cap bounds what a
    hand-edited URL can push into the downstream IN () clause.
    """
    selected: list[str] = []
    for raw in raw_value.split(","):
        try:
            selected.append(str(uuid.UUID(raw)))
        except ValueError:
            continue
        if len(selected) >= limit:
            break
    return selected


_CHANGES_STATUSES = CHANGES_TAB_KEYS
CHANGES_SORT_CHOICES: tuple[tuple[str, str], ...] = (("confidence", "Confidence"), ("name", "Old name"), ("folder", "Folder"))
"""The Sort control's choices, ``(CHANGES_SORT key, label)`` (phaze-p0iy7); every key is one of the contract's columns."""
_TAG_ROW_STATUSES = frozenset({"all", "needs_review", "blocked"})
"""The Changes Review tabs that list tag rows; Approved and Rejected hold filename and destination decisions only."""


class ChangesReviewCounts(NamedTuple):
    """Every number the Changes Review header, tabs and rail show, from one read (phaze-3n885).

    ``None`` is unknown, never 0: a failed proposal or tag read makes every combined count unknown,
    because a total missing one of its parts is not a smaller true number.
    """

    stats: ChangesReviewStats | None
    """Proposal counts plus tag rows, per tab."""
    review_pending: int | None
    """Pending proposals alone: the rail's Changes Review count (``reviewPending``)."""
    tag_decisions: int | None
    """Tag rows the active tab lists, unsearched: the header's number."""
    tag_partial: bool
    corpus: ChangesReviewStats | None = None
    """phaze-p0iy7: the unsearched counts (proposals plus tag rows) the header names while ``stats`` counts matches."""
    searched: bool = False
    """phaze-p0iy7: a search is active, so ``stats`` (the tab chips) counts the matching rows only."""

    @property
    def header(self) -> ChangesReviewStats | None:
        """The counts the header line names: corpus-wide, like the rail, whatever the search."""
        return self.corpus if self.searched else self.stats


def _tag_rows_for(tag_page: TagwriteReviewPage | None, status: str, search: str = "") -> list[dict[str, Any]]:
    """The tag rows a tab lists. phaze-p0iy7: with a search, only those whose file name matches it, by the same rule."""
    if tag_page is None or status not in _TAG_ROW_STATUSES:
        return []
    return [row for row in tag_page.rows if (status == "all" or row["status"] == status) and changes_search_matches(search, row.get("filename"))]


def _with_tag_rows(proposal_stats: ChangesReviewStats, tag_rows: list[dict[str, Any]]) -> ChangesReviewStats:
    return ChangesReviewStats(
        all=proposal_stats.all + len(tag_rows),
        needs_review=proposal_stats.needs_review + sum(row["status"] == "needs_review" for row in tag_rows),
        approved=proposal_stats.approved,
        executed=proposal_stats.executed,
        blocked=proposal_stats.blocked + sum(row["status"] == "blocked" for row in tag_rows),
        rejected=proposal_stats.rejected,
        set_aside=proposal_stats.set_aside,
    )


def combine_changes_counts(
    proposal_stats: ChangesReviewStats | None,
    tag_page: TagwriteReviewPage | None,
    status: str,
    *,
    search: str = "",
    corpus_stats: ChangesReviewStats | None = None,
) -> ChangesReviewCounts:
    """Combine the proposal counts and the tag rows into what the tabs and header show.

    phaze-p0iy7: with a ``search``, ``proposal_stats`` holds the MATCHING proposal counts and ``corpus_stats`` the
    unsearched ones. The tab chips then count matching proposals plus matching tag rows; the header and the rail stay
    corpus-wide, whatever the search, so they agree with each other and with the Execute page.
    """
    searched = bool(search)
    corpus_proposals = corpus_stats if searched else proposal_stats
    review_pending = None if corpus_proposals is None else corpus_proposals.needs_review
    if proposal_stats is None or tag_page is None:
        return ChangesReviewCounts(stats=None, review_pending=review_pending, tag_decisions=None, tag_partial=False, searched=searched)
    corpus = None if corpus_proposals is None else _with_tag_rows(corpus_proposals, list(tag_page.rows))
    return ChangesReviewCounts(
        stats=_with_tag_rows(proposal_stats, [row for row in tag_page.rows if changes_search_matches(search, row.get("filename"))]),
        review_pending=review_pending,
        tag_decisions=len(_tag_rows_for(tag_page, status)),
        tag_partial=tag_page.partial,
        corpus=corpus,
        searched=searched,
    )


def changes_subcount_text(counts: ChangesReviewCounts) -> str:
    """The Changes Review header line. A dash and "could not be read" when the counts are unknown, never 0.

    Corpus-wide with a search too (phaze-p0iy7): the header is the queue's size, like the rail, not the search's.
    """
    header = counts.header
    if header is None or counts.tag_decisions is None:
        return f"{NO_DATA} awaiting approval · filename + destination · {NO_DATA} tag decisions · the counts could not be read from the database"
    tags = f"{format_count(counts.tag_decisions)}{'+' if counts.tag_partial else ''}"
    return f"{format_count(header.needs_review)} awaiting approval · filename + destination · {tags} tag decisions"


def changes_view(request: Request) -> ListViewState:
    """The Changes Review view as the URL states it, every value checked: the one parse every Changes route uses.

    An unknown tab is Needs Review; the search is trimmed and cut at 200 characters (phaze-p0iy7); sort and order are
    resolved against ``CHANGES_SORT``, so an unknown value is the default, never an error. Page and page size are
    already bounded by :class:`ListViewState` (the page is clamped to the last one by the reader).
    """
    view = ListViewState.from_request(request, status="needs_review", sort="confidence")
    if view.status not in _CHANGES_STATUSES:
        view = view.with_(status="needs_review")
    sort = CHANGES_SORT.resolve(sort=view.sort, order=view.order)
    return view.with_(q=normalize_changes_search(view.q), sort=sort.key, order=sort.order)


GROUP_BY_FOLDER = "folder"
"""The one value of ``group`` that groups Changes Review by destination folder (phaze-0dt94); anything else is the flat list."""
_MAX_GROUP_DIGESTS = 100
_DIGEST_RE = re.compile(rf"[0-9a-f]{{{GROUP_DIGEST_LENGTH}}}")
IN_PLACE_HEADING = "Rename in place (no folder change)"
FILE_MESSAGES = {
    "malformed": "That is not a file id, so there is no proposal to show.",
    "unknown_file": "No file has that id, so there is no proposal to show.",
    "no_proposal": "This file has no proposal. Nothing has been proposed for it.",
    "unreadable": "The proposal could not be read from the database. Reload to try again.",
}


def changes_group(request: Request) -> bool:
    """``?group=folder`` asks for the folder-grouped list; any other value (or none) is the flat one. Never an error."""
    return request.query_params.get("group") == GROUP_BY_FOLDER


def changes_bulk_query(request: Request, view: ListViewState, *, selected: str, threshold: int) -> str:
    """THE query string every bulk URL carries: the view (tab, search, sort, page), grouping, selection and threshold.

    The preview requests, the approve form the preview answers with, the bulk form and the batch undo all take it
    from here, so a bulk action's answer re-renders the same view: the grouping is not lost to a URL that omitted it.
    """
    params: dict[str, Any] = view.params() | {"selected": selected, "threshold": str(threshold)}
    if changes_group(request):
        params["group"] = GROUP_BY_FOLDER
    return urlencode(params)


def changes_file_param(request: Request) -> str | None:
    """``?file=<id>`` as typed (trimmed), or ``None`` when absent or empty. Its meaning is checked by the reader, not here."""
    raw = (request.query_params.get("file") or "").strip()
    return raw[:100] or None


def changes_group_digests(request: Request) -> list[str]:
    """The folder digests (``g``) the live-count refresh sends: at most 100, each exactly 12 hex digits, the rest ignored."""
    seen: list[str] = []
    for raw in request.query_params.getlist("g")[: _MAX_GROUP_DIGESTS * 2]:
        if _DIGEST_RE.fullmatch(raw) and raw not in seen:
            seen.append(raw)
        if len(seen) == _MAX_GROUP_DIGESTS:
            break
    return seen


def changes_file_notice(page: ChangesFilePage) -> dict[str, Any]:
    """What the file view's notice says: the tab the shown proposal is under now, or the plain message when none is shown."""
    tab_label = dict(CHANGES_TABS).get(page.tab or "")
    return {
        "outcome": page.outcome,
        "message": FILE_MESSAGES.get(page.outcome),
        "tab": page.tab,
        "tab_label": tab_label,
        "tab_url": f"/s/rename?{urlencode({'status': page.tab})}" if page.tab else None,
        "others": page.others,
    }


def _group_heads(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The heading before each run of rows with one folder, keyed by the id of the run's first row (str)."""
    heads: dict[str, dict[str, Any]] = {}
    previous: str | None = None
    for row in rows:
        key = row["group_key"]
        if key != previous:
            digest = group_digest(key)
            heads[str(row["id"])] = {
                "digest": digest,
                "label": row["group_display"] if key else IN_PLACE_HEADING,
                "key": key,
                "roots": set(),
                "in_place": not key,
                "count": row.get("group_count"),
                "shown": 0,
                "continued_from": False,
                "continues": False,
            }
            last = heads[str(row["id"])]
            previous = key
        last["shown"] += 1
        last["roots"].add(row.get("scan_root"))
    for head in heads.values():
        # Rows of one folder under DIFFERENT scan roots (two file servers, one relative folder): a root in the label would be
        # wrong for some of them, so the heading says only the relative folder, which is true for all.
        if len(head.pop("roots")) > 1 and head["key"]:
            head["label"] = head["key"]
    if heads:
        next(iter(heads.values()))["continued_from"] = bool(rows[0].get("group_continued_from_previous"))
        list(heads.values())[-1]["continues"] = bool(rows[-1].get("group_continues_on_next"))
    return heads


async def _changes_stats_pair(session: AsyncSession, search: str) -> tuple[ChangesReviewStats | None, ChangesReviewStats | None]:
    """The tab counts of ``search`` and the corpus counts. One read when there is no search: they are the same numbers."""
    if not search:
        stats = await get_changes_review_stats(session)
        return stats, stats
    return await get_changes_review_stats(session, search=search), await get_changes_review_stats(session)


async def build_changes_counts_context(request: Request, session: AsyncSession) -> dict[str, Any]:
    """The live counts a Changes Review decision changes: header, tab chips and rail (phaze-3n885).

    Every decision on the page (a row's Approve, Reject, Undo or Edit, a tag write or undo, a bulk
    approval) answers with its own swap plus the ``changes-review-changed`` event, and the page then
    asks for this once (debounced). It reads the proposal counts AND the tag rows live, the same two
    reads a fresh page load makes, so the numbers it returns are the ones a reload would show.

    The tag read is the expensive half (912 ms median at 2,500 executed files, measured for
    phaze-3n885) and it cannot become a cheap COUNT without restating its rules in SQL: a tag row
    exists only where ``compute_proposed_tags`` finds a change, a Python predicate over each file's
    metadata, tracklist and Discogs link. That is why it runs here, after the decision's own swap,
    and not inside the decision's request.

    The rail's cached ``reviewPending`` takes the pending count read here, so the next 5 s poll
    agrees with what the page now shows.
    """
    view = changes_view(request)
    proposal_stats, corpus_stats = await _changes_stats_pair(session, view.q)
    tag_page = await get_tagwrite_review_page(session)
    counts = combine_changes_counts(proposal_stats, tag_page, view.status, search=view.q, corpus_stats=corpus_stats)
    # phaze-z4o10: the same decision moves a proposal in or out of Execute's ready set, so the rail's other count is read live too.
    # Both are read BEFORE either is written to the cache, with no await between the two writes, so the 5 s poll can never
    # hand the page one count from after the decision and the other from before it.
    execute_ready: int | None
    try:
        execute_ready = await read_live_execute_ready(session)
    except Exception:
        logger.warning("changes counts: the Execute ready count could not be read", exc_info=True)
        execute_ready = None
    if counts.review_pending is not None:
        note_review_pending(counts.review_pending)
    if execute_ready is not None:
        note_execute_ready(execute_ready)
    context: dict[str, Any] = {
        "execute_ready": execute_ready,
        "changes_counts": counts,
        "changes_subcount": changes_subcount_text(counts),
        "changes_tabs": CHANGES_TABS,
    }
    # phaze-0dt94: a heading's count and the file view's notice are live too, out of band, never the rows. The folder
    # digests (not names) come from the page; the file id is the one in the URL.
    file_raw = changes_file_param(request)
    if file_raw is not None:
        context["changes_file"] = changes_file_notice(await get_changes_file_page(session, file_raw))
    elif changes_group(request):
        digests = changes_group_digests(request)
        found = await get_changes_group_counts(session, status=view.status, search=view.q, digests=digests)
        # A folder with no row left under this tab is absent from the grouped result: it reads 0, not "unchanged".
        context["changes_group_live"] = {} if found is None else {digest: found.get(digest, 0) for digest in digests}
    return context


async def build_changes_review_context(request: Request, session: AsyncSession, *, threshold: int | None = None) -> dict[str, Any]:
    """Build the canonical review list from URL-borne filter, page, and selection state."""
    view = changes_view(request)
    selected = _parse_selected_ids(request.query_params.get("selected", ""), limit=500)
    try:
        threshold = int(request.query_params.get("threshold", "90")) if threshold is None else threshold
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Threshold must be an integer from 90 to 99") from exc
    if not 90 <= threshold <= 99:
        raise HTTPException(status_code=422, detail="Threshold must be from 90 to 99")

    sort = CHANGES_SORT.resolve(sort=view.sort, order=view.order)
    file_raw = changes_file_param(request)
    grouped = changes_group(request) and file_raw is None
    file_notice: dict[str, Any] | None = None
    if file_raw is not None:
        # phaze-0dt94: ?file=<id> wins. The search, tab and page in the URL are ignored; the one proposal is the whole list.
        file_page = await get_changes_file_page(session, file_raw, threshold=threshold)
        file_notice = changes_file_notice(file_page)
        view = view.with_(q="", page=1)
        proposals = ChangesReviewPage(
            rows=file_page.rows,
            pagination=Pagination(page=1, page_size=view.page_size, total=len(file_page.rows)),
            stats=await get_changes_review_stats(session),
        )
    else:
        proposals = await get_changes_review_page(
            session,
            status=view.status,
            page=view.page,
            page_size=view.page_size,
            threshold=threshold,
            search=view.q,
            sort=sort,
            group_by_folder=grouped,
        )
    # phaze-p0iy7: the reader clamps an out-of-range page; every link is built from the page it actually showed.
    view = view.with_(page=proposals.pagination.page)
    corpus_stats = (await get_changes_review_stats(session)) if view.q else proposals.stats
    tag_page = await get_tagwrite_review_page(session)
    tag_rows = _tag_rows_for(tag_page, view.status, view.q)
    counts = combine_changes_counts(proposals.stats, tag_page, view.status, search=view.q, corpus_stats=corpus_stats)
    extra = {"threshold": str(threshold)} if threshold != 90 else {}
    if grouped:
        extra["group"] = GROUP_BY_FOLDER
    if selected:
        extra["selected"] = ",".join(selected)

    def url_for(*, status: str | None = None, page: int | None = None, selected_ids: list[str] | None = None, q: str | None = None) -> str:
        params = view.params(status=status or view.status, page=page or view.page, q=view.q if q is None else q)
        params["selected"] = ",".join(selected if selected_ids is None else selected_ids)
        if grouped:
            params["group"] = GROUP_BY_FOLDER
        if threshold != 90:
            params["threshold"] = str(threshold)
        return f"/s/rename?{urlencode(params)}"

    stats = counts.stats
    other_matches = (
        [(key, label, getattr(stats, key)) for key, label in CHANGES_TABS if key not in {"all", view.status} and getattr(stats, key)]
        if view.q and stats is not None and not proposals.rows and not tag_rows
        else []
    )
    return {
        "changes_view": view,
        "changes_group": grouped,
        "changes_group_heads": _group_heads(proposals.rows) if grouped else {},
        "changes_file": file_notice,
        "changes_sort": sort,
        "changes_sort_choices": CHANGES_SORT_CHOICES,
        "changes_search": view.q,
        "changes_search_max": CHANGES_SEARCH_MAX_LENGTH,
        "changes_clear_search_url": url_for(q="", page=1),
        "changes_other_matches": other_matches,
        "changes_threshold": threshold,
        "changes_bulk_query": changes_bulk_query(request, view, selected=",".join(selected), threshold=threshold),
        "changes_proposals": proposals.rows,
        "changes_pagination": proposals.pagination,
        "changes_stats": counts.stats,
        "changes_counts": counts,
        "changes_tabs": CHANGES_TABS,
        "changes_subcount": changes_subcount_text(counts),
        # phaze-3n885: a failed read says so; the list and the tag section never claim "nothing matches" for it.
        "changes_unreadable": proposals.stats is None,
        "changes_tag_unreadable": tag_page is None,
        "changes_selected": selected,
        "changes_tag_rows": tag_rows,
        "changes_tag_partial": counts.tag_partial,
        "tagwrite_history_links": await get_recent_completed_tagwrite_links(session),
        "changes_urls": {one: url_for(status=one, page=1) for one in _CHANGES_STATUSES},
        # phaze-p0iy7: the shared pager (_list_pager.html), in its Changes Review shape.
        "page_size_choices": PAGE_SIZE_CHOICES,
        "changes_pager_extra": urlencode(extra),
        "changes_list_id": CHANGES_LIST_CONTAINER_ID,
    }


async def _analyze_stage_context(request: Request, session: AsyncSession, stage: str) -> dict[str, Any]:
    """Build the Analyze stage's context update: the shared dashboard DAG content, the
    reload-safe selected-lane highlight, the poll content hash, and the first-run empty state.

    ``stage`` is passed in (never hardcoded to ``"analyze"``) so this stays correct if
    ``_STAGE_CONTEXT_BUILDERS`` ever aliases a second key at this function, the same way
    ``rename``/``move``/``tagwrite`` already alias at :func:`build_changes_review_context`.

    Phase 88 (88-01, DRILL-03 / D-02): a reload of /s/analyze?lane={id} seeds the selected-lane
    highlight server-side for the initial full grid (the poll re-applies it thereafter). Resolved
    by lookup-in-known-set against the seeded snapshot (T-88-01) -- an unknown/absent id highlights
    nothing, never errors.

    Phase 95 (phaze-zqvh.3): seed the #analyze-lanes content hash on the INITIAL render over the SAME
    inputs the /pipeline/stats poll hashes (lanes + selected highlight), so the first poll tick after
    an unchanged load is already a no-op OOB grid swap (the client htmx:oobBeforeSwap skip hook).

    Phase 61 (61-05, RECORD-04): first-run empty state. When NO files exist, swap the analyze
    stage_partial to the empty-state guide and inject the non-revoked agent list (for the
    agent-roots cards). file_count>0 leaves the dashboard render untouched; the fragment fork +
    oob_counts=False discipline stays intact (analyze_workspace.html is NOT edited -- the swap is
    purely via stage_partial).
    """
    update = dict(await build_dashboard_context(request.app.state, session))
    update["stage"] = stage
    update["stage_partial"] = _stage_partial(stage)
    update["oob_counts"] = False
    lane_param = request.query_params.get("lane")
    seeded_lanes = update.get("lanes") or []
    update["selected_lane"] = lane_param if any(one.get("id") == lane_param for one in seeded_lanes) else None
    update["lanes_hash"] = analyze_lanes_content_hash(seeded_lanes, update["selected_lane"])
    if await _analyze_file_count(session) == 0:
        update["stage_partial"] = _EMPTY_STATE_PARTIAL
        # SER-01: only kind="fileserver" agents host media and can be scan targets;
        # exclude kind="compute" (media-less burst backends) from the picker.
        agents_stmt = select(Agent).where(Agent.revoked_at.is_(None), Agent.kind == "fileserver").order_by(Agent.name)
        update["agents"] = (await session.execute(agents_stmt)).scalars().all()
    return update


async def _files_stage_context(request: Request, session: AsyncSession, stage: str) -> dict[str, Any]:
    """Build the Files stage's context: the SAME default-first-page read the standalone GET
    /pipeline/files route builds (pipeline.pipeline_files) -- the bounded, per-page-derived,
    SAVEPOINT degrade-safe get_files_page with stage/bucket filters unset (the unfiltered
    overview; the _status_filter_bar in the partial drives filtering via /pipeline/files links).

    ``stage`` is passed in (never hardcoded to ``"files"``) for the same alias-robustness
    reason as :func:`_analyze_stage_context`.

    phaze-a6hm.3: this is the UNSORTED default landing, so resolve against no wire sort/order --
    reuses the SAME FILES_SORT contract instance pipeline.pipeline_files() resolves against
    (contract rule 6: one contract object per table), never a second one built here.
    """

    def query_int(name: str, default: int) -> int:
        try:
            return int(request.query_params.get(name, default))
        except (TypeError, ValueError):
            return default

    page = clamp_page(query_int("page", 1))
    page_size = clamp_page_size(query_int("page_size", DEFAULT_PAGE_SIZE))
    try:
        active_stage = Stage(request.query_params["stage"]) if request.query_params.get("stage") else None
    except ValueError:
        active_stage = None
    requested_bucket = request.query_params.get("bucket")
    valid_buckets = {status.value for status in Status} | {ORPHANED_BUCKET}
    active_bucket = requested_bucket if requested_bucket in valid_buckets else None
    active_scope = request.query_params.get("scope")
    if active_scope not in (None, "media"):
        raise HTTPException(status_code=422, detail="Unknown file scope")
    raw_name = request.query_params.get("name")
    active_name = normalize_name_filter(raw_name)
    files_sort_state = FILES_SORT.resolve(
        sort=request.query_params.get("sort"),
        order=request.query_params.get("order"),
        view_state={
            "page_size": page_size,
            "stage": active_stage.value if active_stage is not None else None,
            "bucket": active_bucket,
            "scope": active_scope,
            "name": active_name,
        },
    )
    files_page = await get_files_page(
        session,
        page=page,
        page_size=page_size,
        stage=active_stage,
        bucket=active_bucket,
        sort=files_sort_state,
        media_only=active_scope == "media",
        name=active_name,
    )
    # phaze-t0b8: files_workspace.html now composes _workspace_scaffold.html like every other
    # STAGE_PARTIALS host, which both supplies the <h1 tabindex="-1"> focus target this stage was
    # missing and unconditionally includes _workspace_poll_seeds.html itself -- so the former
    # `include_poll_seeds` context flag (87-09 gap-fix's hand-rolled substitute for that same
    # include) has no remaining producer and is removed rather than left to double-emit the seeds.
    return {
        "files_page": files_page,
        "active_stage": active_stage.value if active_stage is not None else None,
        "active_bucket": active_bucket,
        "active_scope": active_scope,
        "active_name": active_name,
        "name_text": raw_name[:MAX_NAME_FILTER_LENGTH] if raw_name else None,
        "sort": files_sort_state,
        "stage": stage,
        "stage_partial": _stage_partial(stage),
        "oob_counts": False,
    }


async def _discover_stage_context(session: AsyncSession) -> dict[str, Any]:
    """Build the Discover stage's context: the existing recent-scans table (the SAME helper
    build_dashboard_context uses) plus the non-revoked agent list for the Trigger Scan form.

    phaze-8f9j: mounts the REAL recent_scans_table.html (delete control, failed-row
    error_message, stall indicator, sortable headers), so it needs that table's two context
    keys. `scans_poll=False` suppresses the partial's own 5s loop (WORK-05: one chrome poll);
    `poll=0` rides in the sort contract's view_state so a header click re-requests
    GET /pipeline/scans/recent WITH the flag. Resolved with sort=None/order=None because this
    is the FIRST render: header clicks go straight to pipeline_scans, never back through the
    shell, so there is no operator-chosen order to carry here yet.
    """
    scans_sort = RECENT_SCANS_SORT.resolve(sort=None, order=None, view_state={"poll": "0"})
    recent_scans = await build_recent_scans(session, sort=scans_sort)
    # SER-01: only kind="fileserver" agents host media and can be scan targets;
    # exclude kind="compute" (media-less burst backends) from the picker.
    agents_stmt = select(Agent).where(Agent.revoked_at.is_(None), Agent.kind == "fileserver").order_by(Agent.name)
    agents = (await session.execute(agents_stmt)).scalars().all()
    return {"sort": scans_sort, "scans_poll": False, "recent_scans": recent_scans, "agents": agents}


async def _metadata_stage_context(session: AsyncSession) -> dict[str, Any]:
    """Build the Metadata stage's context.

    phaze-5462: deliberately carries NO file-list context. It used to seed `metadata_files`
    from get_metadata_pending_files, which is UNBOUNDED (no LIMIT, no ORDER BY) -- the same
    latent cliff that made the Analyze tab ship 12.7 MB. The workspace hx-gets the bounded
    GET /pipeline/pending-files fragment on load instead, so there is no file read on this path.
    """
    return {
        "metadata_activity": await get_metadata_activity_summary(session),
        "metadata_selection": await get_metadata_selection_summary(session),
        "metadata_status": await get_metadata_status_snapshot(session),
        "metadata_queue": await get_stage_activity_snapshot(session),
    }


async def _tracklist_stage_context(session: AsyncSession) -> dict[str, Any]:
    """Build the Tracklist stage's context: stage progress plus the MATCH ALL enqueue count.

    phaze-1wvb: the per-set table is NOT seeded here -- get_tracklist_set_rows was an unbounded
    row-per-Tracklist read rendered inline. The workspace hx-gets the bounded
    GET /pipeline/tracklist-sets fragment on load instead. `tracklist_match_pending` stays as
    it is: it feeds the MATCH ALL *enqueue* set (paging contract rule 7), never a render.
    """
    return {
        "tracklist_steps": await get_stage_progress(session),
        "tracklist_match_pending": len(await get_match_pending_tracklists(session)),
    }


async def _dedupe_stage_context(session: AsyncSession) -> dict[str, Any]:
    """The Dedupe stage's scored duplicate groups (each keeper == score_group's canonical_id).

    get_dedupe_groups is a read-only, SAVEPOINT-wrapped, degrade-safe assembly over the
    existing dedup reads (NO new query path, NO enqueue, NO backend change) that returns None
    on any DB error, so no router try/except is needed. phaze-c38fj: None, not [] -- the workspace
    shows a dash and "could not be read", never "No duplicates found" for a read that failed.

    phaze-4iq5t: also carries ``dedupe_total_groups`` (one ``count_duplicate_groups`` corpus-wide
    COUNT -- the SAME call the Apply-stage preflight below already pays every render, so this is one
    additional scan per Dedupe-stage VISIT, not a per-page-render cost the general paging contract's
    rule 2 (services/pagination.py) forbids) and ``dedupe_page_size`` (GROUP_PAGE_SIZE), so the
    template can render an honest "Showing N of M" subcount and a bounded "Load more" affordance
    instead of silently rendering only the first page as though it were everything.
    """
    groups = await get_dedupe_groups(session)
    total = await count_duplicate_groups(session)
    return {
        "dedupe_groups": groups,
        "dedupe_total_groups": total,
        "dedupe_page_size": GROUP_PAGE_SIZE,
        "dedupe_subcount": dedupe_subcount_text(None if groups is None else len(groups), total),
    }


async def _dedupe_resolved_stage_context(request: Request, session: AsyncSession) -> dict[str, Any]:
    """The Duplicates page's Resolved tab, ``/s/dedupe?view=resolved&page=N`` (phaze-8p487).

    Resolved groups are read from the ``dedup_resolution`` markers (``services/dedup.get_resolved_groups``),
    so they are listed after a reload, newest first, ``RESOLVED_PAGE_SIZE`` keepers per page. Each row's
    Undo posts to the existing ``/duplicates/{hash}/undo`` with the same payload the resolve toast carries.
    ``dedupe_resolved`` is ``None`` when the read failed, which the tab shows as "could not be read".
    """
    try:
        page = clamp_page(int(request.query_params.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    resolved = await get_resolved_groups(session, limit=RESOLVED_PAGE_SIZE, offset=(page - 1) * RESOLVED_PAGE_SIZE)
    if resolved is None:
        subcount = "Resolved duplicate groups could not be read"
    else:
        shown, total = len(resolved["groups"]), resolved["total"]
        first = (page - 1) * RESOLVED_PAGE_SIZE + 1
        noun = "group" if total == 1 else "groups"
        if shown >= total:
            subcount = f"{total:,} resolved {noun} · newest first"
        elif shown:
            subcount = f"Showing {first:,} to {first + shown - 1:,} of {total:,} resolved {noun} · newest first"
        else:
            subcount = f"{total:,} resolved {noun} · none on this page"
    return {
        "dedupe_view": "resolved",
        "dedupe_resolved": resolved,
        "dedupe_resolved_page": page,
        "dedupe_resolved_page_size": RESOLVED_PAGE_SIZE,
        "dedupe_subcount": subcount,
    }


async def _junk_stage_context(request: Request, session: AsyncSession) -> dict[str, Any]:
    """The Junk review stage: one page of open content groups -- awaiting a decision or the quarantine run (phaze-l1j35).

    ``junk_total_groups`` is one COUNT(DISTINCT) over the open rows of ``companion_junk_review`` --
    the review queue, not the corpus (thousands of rows at the measured population, epic
    phaze-4x319), paid once per visit like ``_dedupe_stage_context``'s group count, so the page can
    say how many groups wait and whether a next page exists. ``?page=`` is clamped, never trusted.
    """
    try:
        page = clamp_page(int(request.query_params.get("page", "1")))
    except ValueError:
        page = 1
    offset = (page - 1) * JUNK_GROUP_PAGE_SIZE
    return {
        "junk_groups": await list_open_groups(session, offset=offset, limit=JUNK_GROUP_PAGE_SIZE),
        "junk_total_groups": await count_open_groups(session),
        "junk_page": page,
        "junk_page_size": JUNK_GROUP_PAGE_SIZE,
    }


async def _cue_stage_context(session: AsyncSession) -> dict[str, Any]:
    """The Cue stage's legacy tracklist cards -- all gated, display-only (ADR-0027 (retire legacy timestamp qualification)) -- built IN MEMORY.

    get_cue_review_cards is a read-only, SAVEPOINT-wrapped, degrade-safe assembly over the
    existing cue reads (NO write_cue_file, NO enqueue, NO backend change) that returns None on
    any DB error, so no router try/except is needed. phaze-c38fj: None renders as a dash, never as
    "0 legacy tracklists".
    """
    return {"cue_cards": await get_cue_review_cards(session)}


async def _cue_count_or_none(session: AsyncSession) -> int | None:
    """The CUE candidate count, or ``None`` when the read failed (the lenient count answers 0 for a failure, which reads as "none")."""
    try:
        return await count_cue_review_candidates(session, strict=True)
    except Exception:
        logger.warning("apply_cue_count_unreadable", exc_info=True)
        return None


async def _apply_stage_context(request: Request, session: AsyncSession) -> dict[str, Any]:
    """Build the Apply (Execute) stage's context: aggregate proposal counts plus the full
    execution preflight manifest.

    phaze-tzy6s.12 / D-10: get_execution_preflight deliberately reuses start_execution's OWN
    reads so the manifest cannot drift from the dispatch it describes.

    phaze-tzy6s.17: the three adjacent counts (dedupe/cue/tagwrite) are real COUNT queries, not
    `len()` of the three list readers -- those saturate silently at their page caps, and doing
    the full list-building work just to keep `len()` was wasted work on the one screen that
    must not be wrong. Tag writes get `partial` instead of a COUNT because eligibility there is
    a Python predicate (compute_proposed_tags per candidate); TagwriteReviewPage.partial already
    means "row cap hit with the candidate set not provably exhausted" (phaze-a2ytu).
    """
    stats = await get_proposal_stats(session)
    # phaze-jl62i: a failed read is UNKNOWN (None), never 0. get_tagwrite_review_page answers None on a failed read and the
    # strict cue count raises, so Execute shows a dash and "could not be read" instead of a confident zero.
    tagwrite_page = await get_tagwrite_review_page(session)
    preflight = await get_execution_preflight(
        session,
        pending=stats.pending,
        rejected=stats.rejected,
        tagwrite_pending=None if tagwrite_page is None else len(tagwrite_page.rows),
        tagwrite_pending_at_least=tagwrite_page is not None and tagwrite_page.partial,
        dedupe_pending=await count_duplicate_groups(session),
        cue_pending=await _cue_count_or_none(session),
    )
    # phaze-4hhli (review R1 F2): a batch already in flight is shown on load, not only after a click.
    # Its claimed rows are EXECUTING, so the preflight above reads "nothing approved" while it runs.
    # phaze-kpvij: a start that sent work, and a running card whose batch has just ended, come back here naming the batch
    # (``started`` / ``batch``) so its card, and its final counts once it has ended, stay on the page.
    redis_client = getattr(request.app.state, "redis", None)
    started = _batch_id_param(request, "started")
    shown = started or _batch_id_param(request, "batch")
    active_batch = await load_active_batch_context(redis_client, session, batch_id=shown) if redis_client is not None else None
    started_now = active_batch is not None and started is not None and active_batch["batch_id"] == str(started)
    return {
        "stats": stats,
        "preflight": preflight,
        "active_batch": active_batch,
        "batch_running": active_batch is not None and active_batch["status"] == "running",
        # Only for the batch this press started, and only when the batch named is the one on the card.
        "started_now": started_now,
        "skipped_revoked": _small_count_param(request, "skipped_revoked") if started_now else 0,
        "execute_refused": _execute_refused_notice(request),
        # phaze-ys1oo: how many files the last Execute sent back to review instead of moving them (display only).
        "sent_back": _small_count_param(request, "sent_back"),
        "cancel_result": _cancel_result_notice(request),
    }


# The words ``routers/execution.cancel_result`` can send. Anything else in ``cancel`` is ignored, never shown.
CANCEL_RESULTS = frozenset({"cancelled", "released", "finished", "waiting"})
_SMALL_COUNT_DIGITS = 6


def _batch_id_param(request: Request, name: str) -> uuid.UUID | None:
    """A batch id from the query string, or ``None``. It is only a key to look up: a batch that does not exist shows nothing."""
    raw = request.query_params.get(name)
    if not raw:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def _small_count_param(request: Request, name: str) -> int:
    """A whole number of at most six digits from the query string, else 0. For display only."""
    raw = request.query_params.get(name, "")
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= _SMALL_COUNT_DIGITS else 0


def _cancel_result_notice(request: Request) -> str | None:
    """What the last cancel did, from the one fixed word its HX-Location sends here (phaze-kpvij), or ``None``."""
    result = request.query_params.get("cancel")
    return result if result in CANCEL_RESULTS else None


_EXECUTE_REFUSED_KINDS = frozenset({"changed", "started"})
_WAS_DIGITS = 9


def _execute_refused_notice(request: Request) -> dict[str, Any] | None:
    """Why the last Execute claimed nothing, from the one-shot values a refused POST /execution/start sends here (phaze-np6nr).

    ``execute_refused`` is ``changed`` (the approved list is no longer the one the dialog showed) or
    ``started`` (another Execute claimed these rows first). ``was`` is the count the confirm button
    showed, for display only: anything but a plain number of at most nine digits is dropped.
    """
    kind = request.query_params.get("execute_refused")
    if kind not in _EXECUTE_REFUSED_KINDS:
        return None
    raw_was = request.query_params.get("was", "")
    was = int(raw_was) if raw_was.isascii() and raw_was.isdigit() and len(raw_was) <= _WAS_DIGITS else None
    return {"kind": kind, "was": was}


async def _audit_stage_context(request: Request, session: AsyncSession) -> dict[str, Any]:
    """Build the Audit utility pane's context (UTILITY_PANES, not a DAG pipeline stage).

    phaze-uvmcr.3: ``execution.audit_log``'s non-fragment branch redirects a plain request /
    bookmark / history-restore of GET /audit/ HERE, carrying the request's whole query string,
    so the status/page/page_size/sort/order it arrives with must resolve to the SAME filtered
    view on this side. Parsed off ``request.query_params`` and clamped with the SAME
    ``phaze.services.pagination`` helpers every other paged read in this router composes, so an
    absurd/unparseable value degrades to the same safe default everywhere else (never a 422 on
    a render path). The context comes from :func:`build_audit_log_context`, the SAME function
    the GET /audit/ fragment endpoint calls, so the two producers cannot independently drift.
    """
    audit_params = request.query_params
    try:
        audit_page_num = clamp_page(int(audit_params.get("page", "1")))
    except ValueError:
        audit_page_num = clamp_page(1)
    try:
        audit_page_size = clamp_page_size(int(audit_params.get("page_size", str(DEFAULT_PAGE_SIZE))))
    except ValueError:
        audit_page_size = clamp_page_size(DEFAULT_PAGE_SIZE)
    return await build_audit_log_context(
        session,
        status=audit_params.get("status"),
        page=audit_page_num,
        page_size=audit_page_size,
        sort=audit_params.get("sort"),
        order=audit_params.get("order"),
    )


async def _agents_stage_context(request: Request, session: AsyncSession, stage: str) -> dict[str, Any]:
    """Build the Agents/Compute utility pane's context (UTILITY_PANES, below-the-line).

    ``stage`` is passed in (never hardcoded to ``"agents"``) for the same alias-robustness
    reason as :func:`_analyze_stage_context`.

    phaze-uvmcr.4: context comes from admin_agents.build_agents_pane_context, the SAME assembly
    GET /admin/agents's redirect target uses -- shared so this pane and the (now-redirecting)
    legacy route can never diverge on what a render needs. That function reads
    ?agent=/?clane=/?sort=/?order= straight off request.query_params (mirroring the ``analyze``
    stage's ?lane= resolution) rather than declaring typed Query() params on THIS route, so the
    wire-bounds contract stays scoped to the routes that actually declare them.
    """
    update = dict(await build_agents_pane_context(request, session))
    update["stage"] = stage
    update["stage_partial"] = _stage_partial(stage)
    update["oob_counts"] = False
    return update


# stage -> async context-update builder, dispatched by _render_stage. Every value has the
# signature (request, session, stage) -> dict[str, Any] -- `stage` is always the SAME string
# used to key this dict entry (T-57-01: never used to build a template path itself), passed
# through explicitly rather than assumed by the callee, so a builder stays correct if a second
# key is ever aliased at it -- exactly like `rename`/`move`/`tagwrite` already alias at
# build_changes_review_context below, which is stage-agnostic and ignores the argument. A stage
# absent from this map (none today) keeps the base context untouched, matching the
# pre-decomposition behavior of an if/elif chain with no matching branch.
_STAGE_CONTEXT_BUILDERS: dict[str, Callable[[Request, AsyncSession, str], Awaitable[dict[str, Any]]]] = {
    "summary": lambda request, session, _stage: _build_summary_context(request.app.state, session),
    "analyze": _analyze_stage_context,
    "files": _files_stage_context,
    "discover": lambda _request, session, _stage: _discover_stage_context(session),
    "metadata": lambda _request, session, _stage: _metadata_stage_context(session),
    "tracklist": lambda _request, session, _stage: _tracklist_stage_context(session),
    "rename": lambda request, session, _stage: build_changes_review_context(request, session),
    "move": lambda request, session, _stage: build_changes_review_context(request, session),
    "tagwrite": lambda request, session, _stage: build_changes_review_context(request, session),
    "propose": lambda request, session, _stage: build_propose_list_context(request, session),
    "dedupe": lambda request, session, _stage: (
        _dedupe_resolved_stage_context(request, session) if request.query_params.get("view") == "resolved" else _dedupe_stage_context(session)
    ),
    "junk": lambda request, session, _stage: _junk_stage_context(request, session),
    "cue": lambda _request, session, _stage: _cue_stage_context(session),
    "apply": lambda request, session, _stage: _apply_stage_context(request, session),
    "audit": lambda request, session, _stage: _audit_stage_context(request, session),
    "agents": _agents_stage_context,
    # phaze-mvq8z.6: shares build_runtime_config_pane_context with GET /admin/runtime-config/_table
    # so the pane and the standalone fragment endpoint cannot independently drift (mirrors "agents").
    "runtime-config": lambda _request, session, _stage: build_runtime_config_pane_context(session),
}
