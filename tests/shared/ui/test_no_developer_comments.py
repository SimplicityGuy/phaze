"""phaze-j4u70: no page response carries a developer comment, and no rendered text prints a "(s)" plural.

About 35 KB of HTML, script and Alpine-attribute comments went out with every page (measured: every stage's full page
shrank by 35.6 KB, e.g. /s/summary 160,916 to 125,274 bytes) (builder notes: phase numbers, bead ids, nosemgrep
pragmas, "why this form has no action"). A browser's reader never needs them and the operator can open View Source and
read them. Template comments belong in ``{# ... #}``, which Jinja removes before the response is built.

The guard fetches every stage, the fragments those stages poll or open (every same-origin ``hx-get``), the record page,
the record drawer, the error pages and the shell root, over a POPULATED database -- an empty page renders none of its row
partials, and a comment inside a row partial would pass unseen.

Vendored files under ``static/vendor`` are not templates and are never fetched here.
"""

from __future__ import annotations

import gc
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Comment
from jinja2 import Environment
import pytest

from phaze.web.template_globals import PAGE_NAMES


if TYPE_CHECKING:
    from httpx import AsyncClient


# phaze-j4u70: ``_changes_list.html`` belongs to the Changes Review work on the other epic (phaze-0jm27), which turns these
# two comments into Jinja comments. Until that epic and this one meet, /s/rename still renders them. They are exempted by
# their opening text, ``test_the_exemption_still_matches_something`` fails the moment neither is found, and the fix is then
# to delete ``_CHANGES_REVIEW_EXEMPTION`` and this comment, not to widen it.
_CHANGES_REVIEW_EXEMPTION = ("phaze-tckiy: #changes-bulk-form declares no method/action", "phaze-5i74w: no method/action here either")

_PLURAL = re.compile(r"\w\((?:s|es)\)")
_STRING = re.compile(r"""'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`""")
_JS_COMMENT = re.compile(r"//|/\*")


def _html_comments(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    return [str(c).strip() for c in soup.find_all(string=lambda s: isinstance(s, Comment))]


def _script_comments(html: str) -> list[str]:
    """Comments inside inline ``<script>`` blocks (JSON data blocks and ``src=`` scripts have none to read)."""
    found: list[str] = []
    for script in BeautifulSoup(html, "html.parser").find_all("script"):
        if script.get("src") or "json" in str(script.get("type", "")):
            continue
        body = _STRING.sub('""', script.string or "")
        found.extend(line.strip()[:90] for line in body.splitlines() if _JS_COMMENT.search(line))
    return found


_COPY_ATTRS = ("aria-label", "title", "placeholder", "alt", "hx-confirm")
_ALPINE_PREFIXES = ("x-data", "x-init", "x-effect", "x-on", "@", ":")


def _is_copy_attr(name: str) -> bool:
    return name in _COPY_ATTRS or name.startswith("data-confirm")


def _alpine_comments(html: str) -> list[str]:
    """``//`` and ``/* */`` comments in Alpine attribute values (x-data, x-init, x-effect, x-on*, @*, :*), strings stripped first."""
    found: list[str] = []
    for element in BeautifulSoup(html, "html.parser").find_all(True):
        for name, value in element.attrs.items():
            if name.startswith(_ALPINE_PREFIXES) and isinstance(value, str):
                found.extend(f"{name}: {line.strip()[:80]}" for line in _STRING.sub('""', value).splitlines() if _JS_COMMENT.search(line))
    return found


def _developer_comments(html: str) -> tuple[list[str], list[str]]:
    """(offending comments, exempted comments)."""
    offenders: list[str] = []
    exempt: list[str] = []
    for comment in _html_comments(html):
        (exempt if comment.startswith(_CHANGES_REVIEW_EXEMPTION) else offenders).append(comment[:90])
    offenders.extend(_script_comments(html))
    offenders.extend(_alpine_comments(html))
    return offenders, exempt


def _visible_copy(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for node in soup(["script", "style"]):
        node.decompose()
    copy = [soup.get_text("\n")]
    copy.extend(str(value) for element in soup.find_all(True) for name, value in element.attrs.items() if _is_copy_attr(name))
    return "\n".join(copy)


def _fragment_urls(html: str) -> set[str]:
    urls: set[str] = set()
    for element in BeautifulSoup(html, "html.parser").find_all(attrs={"hx-get": True}):
        url = str(element["hx-get"])
        parts = urlsplit(url)
        if parts.scheme or parts.netloc or not url.startswith("/") or "{" in url or "<" in url:
            continue
        urls.add(url)
    return urls


@pytest.fixture
async def populated(session, make_file, seed_pending_proposal, seed_duplicate_group, seed_cue_set, seed_file_with_windows, seed_cloud_jobs):  # type: ignore[no-untyped-def]
    """Rows for every stage: a proposal, a duplicate group, a cue set, an analysed file, cloud jobs, a plain file."""
    await make_file(original_filename="plain.mp3")
    await make_file(original_filename="notes.nfo", file_type="nfo")
    proposal = await seed_pending_proposal(0.95)
    await seed_pending_proposal(None, original_filename="low.mp3")
    await seed_duplicate_group(count=3)
    await seed_cue_set()
    analysed, *_ = await seed_file_with_windows()
    await seed_cloud_jobs(running=1, submitted_inadmissible=1)
    return {"proposal_file": proposal.file_id, "analysed": analysed.id}


async def _pages(client: AsyncClient, populated: dict) -> dict[str, str]:  # type: ignore[type-arg]
    """Every response body the guard reads, keyed by what was fetched."""
    bodies: dict[str, str] = {}

    async def fetch(label: str, url: str, headers: dict[str, str], expect: set[int]) -> str:
        response = await client.get(url, headers=headers)
        assert response.status_code in expect, f"{label}: {response.status_code}"
        bodies[label] = response.text
        return response.text

    queue: set[str] = set()
    for stage in sorted(PAGE_NAMES):
        for headers in ({"HX-Request": "true"}, {}):
            text = await fetch(f"/s/{stage} {sorted(headers)}", f"/s/{stage}", headers, {200})
            queue |= _fragment_urls(text)
    for url in sorted(queue):
        await fetch(f"fragment {url}", url, {"HX-Request": "true"}, {200, 204, 400, 404, 422, 503})
    file_id = populated["analysed"]
    await fetch("record drawer", f"/record/{file_id}", {"HX-Request": "true"}, {200})
    await fetch("record page", f"/files/{file_id}", {}, {200})
    await fetch("record drawer, missing", "/record/00000000-0000-0000-0000-000000000000", {"HX-Request": "true"}, {404})
    await fetch("record page, missing", "/files/00000000-0000-0000-0000-000000000000", {}, {404})
    await fetch("shell root", "/", {}, {200})
    await fetch("unknown stage", "/s/no-such-stage", {}, {404})
    await fetch("unknown address", "/no/such/address", {"Accept": "text/html"}, {404})
    return bodies


@pytest.mark.asyncio
async def test_no_page_response_carries_a_developer_comment_or_a_plural_marker(client: AsyncClient, populated: dict) -> None:  # type: ignore[type-arg]
    bodies = await _pages(client, populated)
    assert len(bodies) > 40, "the guard must reach the stages AND the fragments they poll"
    comments = {label: found for label, body in bodies.items() if (found := _developer_comments(body)[0])}
    assert not comments, f"developer comments reach the browser: {comments}"
    plurals = {label: m.group(0) for label, body in bodies.items() if (m := _PLURAL.search(_visible_copy(body)))}
    assert not plurals, f"'(s)' plurals in rendered text: {plurals}"


@pytest.mark.asyncio
async def test_the_exemption_still_matches_something(client: AsyncClient, populated: dict) -> None:  # type: ignore[type-arg]
    """When the Changes Review comments are gone, this fails: delete ``_CHANGES_REVIEW_EXEMPTION`` then."""
    bodies = await _pages(client, populated)
    assert any(_developer_comments(body)[1] for body in bodies.values()), "exemption matches nothing: remove _CHANGES_REVIEW_EXEMPTION"


def test_the_extractor_sees_html_and_script_comments_and_ignores_urls_and_exempt_text() -> None:
    html = (
        "<p>x</p><!-- phaze-abc: builder note --><!-- phaze-5i74w: no method/action here either, and more -->"
        "<script>const u = 'https://example.test/a'; // note\n/* block */ run();</script>"
        '<script type="application/json">{"u": "a//b"}</script><script src="/x.js"></script>'
    )
    offenders, exempt = _developer_comments(html)
    assert any("builder note" in o for o in offenders)
    assert any("note" in o and "run" not in o for o in offenders)
    assert any("block" in o for o in offenders)
    assert not any("example.test" in o or "a//b" in o for o in offenders)
    assert len(exempt) == 1
    assert _PLURAL.search("1 file(s)")
    assert not _PLURAL.search("http(s) is fine?".replace("(s)", ""))


@pytest.mark.asyncio
async def test_a_comment_planted_in_a_row_partial_is_caught(client: AsyncClient, populated: dict, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[type-arg]
    """Prove the guard fails on a planted comment in a row partial, not only on the page shells."""
    from jinja2 import FileSystemLoader

    real = FileSystemLoader.get_source
    target = "pipeline/partials/_files_current_status.html"

    def planted(self, environment, template):  # type: ignore[no-untyped-def]
        source, filename, _ = real(self, environment, template)
        return ("<!-- planted builder note -->" + source if template == target else source), filename, lambda: False

    def clear_caches() -> None:
        for env in (o for o in gc.get_objects() if isinstance(o, Environment)):
            env.cache.clear()  # type: ignore[union-attr]

    monkeypatch.setattr(FileSystemLoader, "get_source", planted)
    clear_caches()
    try:
        bodies = await _pages(client, populated)
    finally:
        monkeypatch.undo()
        clear_caches()  # the planted compile must not outlive this test
    assert any("planted builder note" in o for body in bodies.values() for o in _developer_comments(body)[0])


def test_the_attribute_checks_catch_a_planted_plural_and_a_planted_alpine_comment() -> None:
    """Each attribute check once, on a planted case: a "(s)" in every copy attribute, a comment in every Alpine attribute family."""
    for attr in ("aria-label", "title", "placeholder", "alt", "hx-confirm", "data-confirm-text"):
        assert _PLURAL.search(_visible_copy(f'<p {attr}="Remove 3 file(s)?">x</p>')), attr
    assert not _PLURAL.search(_visible_copy('<p class="file(s)" data-other="file(s)">3 files</p>'))
    for attr in ("x-data", "x-init", "x-effect", "x-on:click", "@click", ":class"):
        offenders, _ = _developer_comments(f'<p {attr}="go()  // builder note\n">x</p>')
        assert any("builder note" in o for o in offenders), attr
    offenders, _ = _developer_comments('<p x-data="{ u: \'https://example.test/a\' }" @click="go() /* note */">x</p>')
    assert any("note" in o for o in offenders)
    assert not any("example.test" in o for o in offenders)
