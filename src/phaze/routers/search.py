"""Unified search UI router -- serves the cross-entity search page."""

from datetime import date
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from phaze.database import get_session
from phaze.routers.response_shape import DUAL_SHAPE_RESPONSE_HEADERS, wants_fragment
from phaze.services.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, MIN_PAGE_SIZE
from phaze.services.pg_text import sanitize_pg_text
from phaze.services.search_queries import SearchFacets, SearchResult, distinct_artists, search
from phaze.web.template_globals import palette_pages, register_page_name_globals, register_set_glyph_globals


TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
register_set_glyph_globals(templates.env)
register_page_name_globals(templates.env)
router = APIRouter(prefix="/search", tags=["search"])


# The palette's commands, by (id, visible label). Both POST and change state, so neither may ever be the
# automatically selected row (phaze-45uu); the template marks them ``data-unsafe`` and the palette script
# skips them when it picks the default.
PALETTE_COMMANDS: tuple[tuple[str, str], ...] = (("analyze", "Run analysis"), ("metadata", "Extract metadata"))


def _label_rank(label: str, needle: str) -> int | None:
    """0 when the label or one of its words starts with ``needle``, 1 for a plain substring, None for no match."""
    folded = label.casefold()
    if folded.startswith(needle) or any(word.startswith(needle) for word in folded.split()):
        return 0
    return 1 if needle in folded else None


def rank_navigation(query: str | None) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    """The Navigate pages and Commands to show for ``query`` (phaze-ga13v).

    No query: every page and command, in display order, so Summary stays the first row (a safe GET).
    A query: only the rows whose visible label matches it, case-insensitively, prefix/word-start matches ahead
    of substring matches, ties in the page table's order. Hiding the rest is what keeps file matches inside the
    visible box instead of below 15 static rows.
    """
    pages = palette_pages()
    needle = (query or "").strip().casefold()
    if not needle:
        return pages, list(PALETTE_COMMANDS)
    ranked = [(rank, i, page) for i, page in enumerate(pages) if (rank := _label_rank(page[1], needle)) is not None]
    ranked.sort(key=lambda t: (t[0], t[1]))
    commands = [c for c in PALETTE_COMMANDS if _label_rank(c[1], needle) is not None]
    return [page for _r, _i, page in ranked], commands


@router.get("/", response_class=HTMLResponse)
async def search_page(
    request: Request,
    q: str | None = Query(None),
    artist: str | None = Query(None),
    genre: str | None = Query(None),
    # phaze-z3tx (wire_bounds rule 6): declared as `date`, not `str`, so FastAPI parses/rejects at
    # the boundary. FileRecord.created_at is DateTime and Tracklist.date is Date -- a raw str bind
    # renders `$1::VARCHAR` against both and Postgres has no `timestamp >= varchar` operator, so
    # EVERY value 500s. The type is the bound; there is no width or range to additionally cap.
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    bpm_min: float | None = Query(None),
    bpm_max: float | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=MIN_PAGE_SIZE, le=MAX_PAGE_SIZE),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Render the search page, or an HTMX results fragment."""
    # SHELL-05 (D-03/D-04): /search is renamed to the v7.0 ⌘K command palette. A plain
    # (non-HX) GET / bookmark redirects to the shell root with ?palette=1, which the shell
    # Alpine reads to auto-open the palette. The in-page HX results fragment branch below
    # is left intact so live search-as-you-type still works (D-01).
    #
    # phaze-64uy (HYGIENE, not a live defect): ``wants_fragment`` per response_shape.py contract
    # rule 1, which bans the raw header outright. Nothing currently pushes a ``/search/`` URL --
    # ``shell/partials/cmdk_modal.html`` and ``search/partials/palette_results.html`` both issue
    # the GET without ``hx-push-url`` -- so no restore can reach this handler today and the raw
    # check was not reachable-broken. It is converted so that adding ``hx-push-url`` to the
    # palette later cannot silently re-introduce the defect.
    if not wants_fragment(request):
        # phaze-r6e5m (response_shape.py contract rule 6): this same URL also answers with the
        # palette-results fragment below depending on request headers alone (guarded against
        # today only because nothing yet pushes a /search/ URL -- see the phaze-64uy note above),
        # so the redirect must be as browser-uncacheable as the fragment is.
        # phaze-ga13v: a search link keeps its query. ``q`` is untrusted, so it only ever travels
        # percent-encoded through ``urlencode`` here; the shell puts it in the input with
        # ``input.value`` (never as markup or script), so nothing in it can be interpreted.
        cleaned = sanitize_pg_text(q) if q else ""
        target = "/?" + urlencode({"palette": "1", "q": cleaned}) if cleaned else "/?palette=1"
        return RedirectResponse(url=target, status_code=302, headers=DUAL_SHAPE_RESPONSE_HEADERS)

    # phaze-qiwc: q/artist/genre are predicate operands (tsquery text, ILIKE pattern), never
    # persisted, so silently stripping an unstorable char changes neither meaning nor a stored
    # value the way it would for a filesystem path. PostgreSQL cannot bind a NUL (U+0000) or a
    # lone surrogate at all -- asyncpg raises CharacterNotInRepertoireError -- so sanitize before
    # any of these reach search()/distinct_artists(), and re-test truthiness so a NUL-only ``q``
    # degrades to the empty-palette branch below rather than searching for "".
    q = sanitize_pg_text(q) or None if q else q
    artist = sanitize_pg_text(artist) or None if artist else artist
    genre = sanitize_pg_text(genre) or None if genre else genre

    # v7.0 (RECORD-02, D-03/D-05): the /search HX branch IS the ⌘K grouped command palette.
    # The unified search() results are split into Files / Tracklists / Discogs groups; the
    # Artists group is the one sanctioned additive read (distinct_artists(), gated on
    # len(q) >= 2 — Pitfall 4). The four static Commands (D-03) live in palette_results.html.
    # A non-HX GET already 302-redirected to /?palette=1 above, so this is always the palette.
    results: list[SearchResult] = []
    if q:
        results, _pagination = await search(
            session,
            q,
            facets=SearchFacets(
                artist=artist,
                genre=genre,
                date_from=date_from,
                date_to=date_to,
                bpm_min=bpm_min,
                bpm_max=bpm_max,
            ),
            page=page,
            page_size=page_size,
        )

    artists: list[str] = []
    if q and len(q) >= 2:
        artists = await distinct_artists(session, q)

    nav_pages, commands = rank_navigation(q)

    context = {
        "request": request,
        "nav_pages": nav_pages,
        "commands": [c[0] for c in commands],
        "query": q,
        "file_results": [r for r in results if r.result_type == "file"],
        "tracklist_results": [r for r in results if r.result_type == "tracklist"],
        "discogs_results": [r for r in results if r.result_type == "discogs_release"],
        "artists": artists,
        "artist": artist,
    }

    return templates.TemplateResponse(
        request=request, name="search/partials/palette_results.html", context=context, headers=DUAL_SHAPE_RESPONSE_HEADERS
    )
