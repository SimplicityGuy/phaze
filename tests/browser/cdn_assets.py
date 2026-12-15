"""Checked-in copies of every third-party asset the shell loads, served to the browser suite (phaze-irjg4).

The shell loads HTMX, the HTMX SSE extension, Alpine and its focus plugin from public CDNs, and the
accessibility gate loads axe-core from one as well. A CDN blip therefore failed this suite with a generic
``shell never became interactive ... 'htmx': 'undefined'`` -- three different tests in three runs in ninety
minutes -- while telling nobody that the product was fine and the network was not.

**Approach: Playwright routes the pinned CDN URLs to checked-in copies.** Production is unchanged: it still
serves the same pinned URLs with the same SRI hashes, because the browser still evaluates the ``integrity``
attribute against the bytes the route returns. A copy that drifted from the pin is therefore refused by the
browser exactly as a drifted CDN response would be, and ``tests/shared/core/test_vendored_cdn_assets.py``
checks the copies against the template's pins without a browser or a network.

Why not vendoring into ``static/`` or a bounded retry: the first changes how production serves these assets
(CLAUDE.md records "HTMX and Alpine from CDN" as how the product serves them -- a production
change, not a test fix), and the second keeps the dependency and only makes it fail less often.

Everything else that is not the app itself is answered locally too. The Google Fonts stylesheet is not a
script, but layout assertions measure text in it (``test_files_details_width.py`` is sensitive to a
couple of pixels), so it is answered with the stylesheet Google served to a Chrome user agent, VERBATIM,
and every ``fonts.gstatic.com`` file that stylesheet names is served from ``tests/vendor/cdn/fonts/``. An
earlier version of this module generated its own ``@font-face`` rules from older woff2 files in
``docs/diagrams/fonts/`` (Inter v20, weight ranges instead of Google's discrete weights); Linux CI measured
the Details button 0.9px wider than with Google's real fonts and failed the width test. Verbatim bytes and
verbatim rules are what "the real fonts apply" means. The snapshot is dated 2026-12-15; the link in
``shell.html`` is not version-pinned in production, so refresh the snapshot deliberately, not on a CDN's
schedule. Any other foreign request is aborted, so a test cannot quietly start depending on a host this
module does not know.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


VENDOR_DIR = Path(__file__).resolve().parents[1] / "vendor" / "cdn"

# URL exactly as the template (or axe.py) spells it -> checked-in copy. The guard test pins this table to
# shell.html: every SRI-protected script there must appear here, with a copy whose digest matches.
CDN_ASSETS: dict[str, str] = {
    "https://unpkg.com/htmx.org@2.0.10/dist/htmx.min.js": "htmx-2.0.10.min.js",
    "https://cdn.jsdelivr.net/npm/htmx-ext-sse@2.2.4/sse.js": "htmx-ext-sse-2.2.4.js",
    "https://cdn.jsdelivr.net/npm/@alpinejs/focus@3.15.12/dist/cdn.min.js": "alpinejs-focus-3.15.12.min.js",
    "https://cdn.jsdelivr.net/npm/alpinejs@3.15.12/dist/cdn.min.js": "alpinejs-3.15.12.min.js",
    "https://cdn.jsdelivr.net/npm/axe-core@4.10.3/axe.min.js": "axe-core-4.10.3.min.js",
}

# The shell's font stylesheet link (guarded against shell.html), its verbatim snapshot, and the woff2 files it names.
FONT_CSS_URL = "https://fonts.googleapis.com/css2?family=Inter:wght@400;600&family=Jura:wght@300;500&display=swap"
FONT_DIR = VENDOR_DIR / "fonts"
FONT_CSS_FILE = FONT_DIR / "google-fonts.css"
_GSTATIC_PREFIX = "https://fonts.gstatic.com/"


def font_file_for(url: str) -> Path | None:
    """The checked-in woff2 for a ``fonts.gstatic.com`` URL the snapshot names, or None."""
    if not url.startswith(_GSTATIC_PREFIX):
        return None
    path = FONT_DIR / url.rsplit("/", 1)[-1]
    return path if path.is_file() else None


def asset_path(url: str) -> Path:
    """The checked-in copy for a pinned CDN URL."""
    return VENDOR_DIR / CDN_ASSETS[url]


async def _handle_foreign_request(route: Any) -> None:
    url = route.request.url
    if url in CDN_ASSETS:
        # `crossorigin="anonymous"` makes the browser demand CORS headers from a foreign origin, as the real CDNs send.
        await route.fulfill(
            status=200,
            content_type="text/javascript; charset=utf-8",
            headers={"access-control-allow-origin": "*"},
            body=asset_path(url).read_bytes(),
        )
    elif url == FONT_CSS_URL:
        await route.fulfill(
            status=200, content_type="text/css; charset=utf-8", headers={"access-control-allow-origin": "*"}, body=FONT_CSS_FILE.read_bytes()
        )
    elif (font := font_file_for(url)) is not None:
        await route.fulfill(status=200, content_type="font/woff2", headers={"access-control-allow-origin": "*"}, body=font.read_bytes())
    else:
        await route.abort("blockedbyclient")


async def serve_cdn_assets_locally(context: Any, base_url: str) -> None:
    """Route every request that is not the app under test to the checked-in copy, an empty sheet, or an abort."""
    origin = urlsplit(base_url)

    def _is_foreign(url: str) -> bool:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and (parts.hostname, parts.port) != (origin.hostname, origin.port)

    await context.route(_is_foreign, _handle_foreign_request)
