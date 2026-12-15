"""Guard for the checked-in CDN copies the browser suite serves (phaze-irjg4).

``tests/browser/cdn_assets.py`` answers the shell's CDN requests from ``tests/vendor/cdn/`` so a CDN blip
cannot fail the browser job. That is only worth anything if the copies ARE the assets production pins:
this test reads the pins out of ``shell.html`` -- the real consumer's source of truth -- and checks the
copies against them, with no browser and no network. Production's URLs and SRI hashes are untouched by the
change, and this is the test that keeps them tied to what the browser suite exercises.
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
import re

import pytest

from tests.browser.axe import AXE_SHA384, AXE_URL
from tests.browser.cdn_assets import CDN_ASSETS, FONT_CSS_FILE, FONT_CSS_URL, FONT_DIR, VENDOR_DIR, asset_path, font_file_for


_SHELL_HTML = Path(__file__).resolve().parents[3] / "src" / "phaze" / "templates" / "shell" / "shell.html"
# Every external script, whether or not it carries SRI: an unpinned one would be a hole this guard must see.
_EXTERNAL_SCRIPT = re.compile(r"<script\b[^>]*?\bsrc=[\"'](https?://[^\"']+)[\"'][^>]*>", re.IGNORECASE | re.DOTALL)
_INTEGRITY = re.compile(r"\bintegrity=[\"']([^\"']+)[\"']", re.IGNORECASE)


def _shell_cdn_scripts() -> dict[str, str | None]:
    """URL -> integrity attribute (None when absent) for every external script tag in shell.html."""
    scripts: dict[str, str | None] = {}
    for match in _EXTERNAL_SCRIPT.finditer(_SHELL_HTML.read_text()):
        integrity = _INTEGRITY.search(match.group(0))
        scripts[match.group(1)] = integrity.group(1) if integrity else None
    return scripts


def _sri(path: Path, algo: str = "sha384") -> str:
    return f"{algo}-{base64.b64encode(hashlib.new(algo, path.read_bytes()).digest()).decode('ascii')}"


def test_the_shell_loads_external_scripts_so_this_guard_is_not_vacuous() -> None:
    assert len(_shell_cdn_scripts()) >= 4


@pytest.mark.parametrize("url", sorted(_shell_cdn_scripts()))
def test_every_external_shell_script_is_pinned_and_has_a_matching_copy(url: str) -> None:
    integrity = _shell_cdn_scripts()[url]
    assert integrity is not None, f"{url} carries no SRI integrity attribute"
    assert url in CDN_ASSETS, (
        f"{url} is loaded by shell.html but tests/browser/cdn_assets.py has no copy of it, so the browser suite would hit the CDN"
    )
    copy = asset_path(url)
    assert copy.is_file(), f"{copy} is missing"
    algo = integrity.partition("-")[0]
    assert _sri(copy, algo) == integrity, f"{copy.name} is not the asset shell.html pins for {url}: expected {integrity}, got {_sri(copy, algo)}"


def test_the_axe_copy_matches_its_pinned_digest() -> None:
    assert AXE_URL in CDN_ASSETS
    assert _sri(asset_path(AXE_URL)) == f"sha384-{AXE_SHA384}"


def test_there_are_no_stale_copies_or_entries() -> None:
    wanted = set(_shell_cdn_scripts()) | {AXE_URL}
    assert set(CDN_ASSETS) == wanted, f"CDN_ASSETS drifted from shell.html + axe: extra={set(CDN_ASSETS) - wanted} missing={wanted - set(CDN_ASSETS)}"
    on_disk = {p.name for p in VENDOR_DIR.glob("*.js")}
    assert on_disk == set(CDN_ASSETS.values()), f"unreferenced or missing files under {VENDOR_DIR}: {on_disk ^ set(CDN_ASSETS.values())}"


def test_the_font_stylesheet_the_suite_answers_is_the_one_shell_html_links() -> None:
    hrefs = re.findall(r"<link\b[^>]*\bhref=[\"'](https://fonts\.googleapis\.com/[^\"']+)[\"']", _SHELL_HTML.read_text(), re.IGNORECASE)
    assert hrefs == [FONT_CSS_URL]


def test_every_font_file_the_snapshot_names_is_checked_in_and_nothing_else_is() -> None:
    names = re.findall(r"url\((https://fonts\.gstatic\.com/[^)]+)\)", FONT_CSS_FILE.read_text())
    assert names, "the font stylesheet snapshot names no font files, so this guard would be vacuous"
    missing = [url for url in names if font_file_for(url) is None]
    assert not missing, f"font files named by the snapshot but not checked in: {missing}"
    on_disk = {p.name for p in FONT_DIR.glob("*.woff2")}
    assert on_disk == {url.rsplit("/", 1)[-1] for url in names}, "unreferenced font files under tests/vendor/cdn/fonts"
    assert all(font_file_for(url).read_bytes()[:4] == b"wOF2" for url in names), "a checked-in font is not a woff2 file"
