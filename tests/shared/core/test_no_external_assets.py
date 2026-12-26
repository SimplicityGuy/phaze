"""No page phaze renders asks another host for a script, a stylesheet or a font (phaze-efzqq).

The shell used to load htmx, Alpine and the fonts from unpkg, jsdelivr and Google Fonts, so with no internet every button was dead.
They are served by phaze now (``test_vendored_assets.py`` pins them). This guard keeps any template, and any stylesheet phaze
serves, from bringing a third-party host back: a ``<script src>``, a ``<link href>``, a CSS ``url()`` or an ``@import`` naming
another host fails here, with the file and the line. Plain ``<a href>`` links to other sites are not requests and are not checked.

The browser half -- every page working with all non-local requests blocked -- is ``tests/browser/test_offline_assets.py``.
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest

from phaze.web.static import STATIC_DIR


_REPO = Path(__file__).resolve().parents[3]
_TEMPLATES = _REPO / "src" / "phaze" / "templates"
# The Tailwind input the image compiles into /static/css/app.css. The compiled file is gitignored and only present after
# `just build-tailwind`, so the source is always checked and the build output is checked whenever it exists.
_TAILWIND_INPUT = _REPO / "assets" / "src" / "app.css"

# Absolute (`https://`, `http://`) or protocol-relative (`//host`) -- both leave this server.
_FOREIGN = r"(?:https?:)?//"
_TAG_REQUESTS = (
    re.compile(rf"<script\b[^>]*?\bsrc\s*=\s*[\"']?(?P<url>{_FOREIGN}[^\"'\s>]+)", re.IGNORECASE | re.DOTALL),
    re.compile(rf"<link\b[^>]*?\bhref\s*=\s*[\"']?(?P<url>{_FOREIGN}[^\"'\s>]+)", re.IGNORECASE | re.DOTALL),
)
_CSS_REQUESTS = (
    re.compile(rf"url\(\s*[\"']?(?P<url>{_FOREIGN}[^\"')\s]+)", re.IGNORECASE),
    re.compile(rf"@import\s+(?:url\()?\s*[\"']?(?P<url>{_FOREIGN}[^\"')\s;]+)", re.IGNORECASE),
)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def _blank(match: re.Match[str]) -> str:
    """Replace a comment with the same number of newlines, so reported line numbers still point at the real line."""
    return "\n" * match.group(0).count("\n")


def foreign_requests_in_html(html: str) -> list[tuple[int, str]]:
    """(line, url) for every script, stylesheet or font another host would be asked for, comments aside."""
    text = _HTML_COMMENT.sub(_blank, _JINJA_COMMENT.sub(_blank, html))
    found = [(text.count("\n", 0, m.start()) + 1, m.group("url")) for pattern in _TAG_REQUESTS for m in pattern.finditer(text)]
    # Inline <style> blocks and style="" attributes are CSS too.
    found += foreign_requests_in_css(text)
    return sorted(found)


def foreign_requests_in_css(css: str) -> list[tuple[int, str]]:
    text = _CSS_COMMENT.sub(_blank, css)
    # A set: `@import url(...)` matches both patterns and is one request.
    return sorted({(text.count("\n", 0, m.start()) + 1, m.group("url")) for pattern in _CSS_REQUESTS for m in pattern.finditer(text)})


def _templates() -> list[Path]:
    return sorted(_TEMPLATES.rglob("*.html"))


def _served_css() -> list[Path]:
    return sorted({*STATIC_DIR.rglob("*.css"), _TAILWIND_INPUT})


def test_the_scan_sees_every_shape_the_shell_used_to_load() -> None:
    """Each line the shell carried before phaze-efzqq is flagged, so a green run below means something."""
    before = """
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600&display=swap" rel="stylesheet">
    <script src="https://unpkg.com/htmx.org@2.0.10/dist/htmx.min.js" integrity="sha384-x" crossorigin="anonymous"></script>
    <script defer src="https://cdn.jsdelivr.net/npm/alpinejs@3.15.12/dist/cdn.min.js"></script>
    <style>@import url("//fonts.example.invalid/x.css"); .a { background: url(https://example.invalid/a.woff2) }</style>
    """
    assert [url.split("/")[2] if url.startswith("https") else url for _, url in foreign_requests_in_html(before)] == [
        "fonts.googleapis.com",
        "unpkg.com",
        "cdn.jsdelivr.net",
        "//fonts.example.invalid/x.css",
        "example.invalid",
    ]


def test_the_scan_leaves_local_urls_links_and_comments_alone() -> None:
    allowed = """
    <script src="{{ static_url('vendor/htmx-2.0.10.min.js') }}"></script>
    <link rel="stylesheet" href="/static/css/app.css?v=1">
    <a href="https://github.com/SimplicityGuy/phaze/blob/main/docs/configuration.md">configuration guide</a>
    <!-- <script src="https://unpkg.com/old.js"></script> -->
    {# <link href="https://fonts.googleapis.com/x"> #}
    <style>.a { background: url(/static/a.png) } /* url(https://example.invalid/x) */</style>
    """
    assert foreign_requests_in_html(allowed) == []


def test_there_are_templates_and_stylesheets_to_scan() -> None:
    assert len(_templates()) > 50
    assert _TAILWIND_INPUT in _served_css()
    assert STATIC_DIR / "vendor" / "fonts" / "fonts.css" in _served_css()


@pytest.mark.parametrize("template", _templates(), ids=lambda path: path.relative_to(_TEMPLATES).as_posix())
def test_no_template_requests_an_external_script_style_or_font(template: Path) -> None:
    found = foreign_requests_in_html(template.read_text(encoding="utf-8"))
    assert not found, f"{template.relative_to(_REPO)} asks another host for an asset (line, url): {found}. Serve it from static/vendor/."


@pytest.mark.parametrize("stylesheet", _served_css(), ids=lambda path: path.relative_to(_REPO).as_posix())
def test_no_served_stylesheet_requests_another_host(stylesheet: Path) -> None:
    found = foreign_requests_in_css(stylesheet.read_text(encoding="utf-8"))
    assert not found, f"{stylesheet.relative_to(_REPO)} asks another host for a resource (line, url): {found}"
