"""Pins for the third-party files phaze serves itself: htmx, its SSE extension, Alpine, Alpine Focus, Inter and Jura (phaze-efzqq).

These used to load from unpkg, jsdelivr and Google Fonts, and with those hosts unreachable every button in the admin UI was dead
and nothing said so. Operator decision 2026-12-25 (AskUserQuestion, dispatch session; durable record: epic ``phaze-hlvrl``).
Question as put: *"The admin UI loads htmx, Alpine and fonts from public CDNs. If the internet is down, every button is dead and
nothing says so. The review left the fix to you. Which one?"* Answer as given (selected option label): *"Serve them from phaze
(Recommended)"*.

The files now live in ``src/phaze/static/vendor/`` and the shell loads them through ``static_url()``. This module takes over from
the SRI checks that guarded the CDN URLs (``test_base_html_sri.py``, deleted) and from the copy-vs-pin guard
(``test_vendored_cdn_assets.py``, renamed to this file): with no CDN there is no ``integrity=`` attribute to check, so the pin is
here, as a version and a SHA-256 per file. A changed byte fails :func:`test_every_vendored_file_matches_its_pin`; a file added
without a pin fails :func:`test_every_file_under_vendor_is_pinned_and_every_pin_exists`. CLAUDE.md says how to update a pin.

The browser suite serves the same files: it no longer keeps copies of its own, so the product and the tests run one set.
``tests/vendor/cdn/`` keeps only axe-core, which the browser suite injects and the product never loads.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
from pathlib import Path, PurePosixPath
import re

import pytest
import yaml

from tests.browser.axe import AXE_PATH, AXE_SHA384


_REPO = Path(__file__).resolve().parents[3]
VENDOR_DIR = _REPO / "src" / "phaze" / "static" / "vendor"
_SHELL_HTML = _REPO / "src" / "phaze" / "templates" / "shell" / "shell.html"


@dataclass(frozen=True)
class Pin:
    """One vendored file: what it is, which release, its exact bytes, and where its licence text is."""

    library: str
    version: str
    sha256: str
    licence: str
    # Where the bytes came from, so an update can fetch the next release from the same place.
    upstream: str
    # A string the file itself carries that names its release, when it carries one.
    embedded_version: str | None = None


_INTER = ("Inter", "v21", "licenses/inter-OFL.txt")
_JURA = ("Jura", "v34", "licenses/jura-OFL.txt")


def _font(family: tuple[str, str, str], sha256: str, name: str) -> Pin:
    library, version, licence = family
    return Pin(library, version, sha256, licence, f"https://fonts.gstatic.com/s/{library.lower()}/{version}/{name}")


# Path under src/phaze/static/vendor/ -> pin. Scripts are listed in the order the shell must load them.
SCRIPTS: dict[str, Pin] = {
    "htmx-2.0.10.min.js": Pin(
        "htmx",
        "2.0.10",
        "71ea67185bfa8c98c39d31717c6fce5d852370fcdfd129db4543774d3145c0de",
        "licenses/htmx.txt",
        "https://unpkg.com/htmx.org@2.0.10/dist/htmx.min.js",
        embedded_version='version:"2.0.10"',
    ),
    "htmx-ext-sse-2.2.4.js": Pin(
        "htmx-ext-sse",
        "2.2.4",
        "3b5992a541619babefc4c169505af474df5c3039da51e59b96ccf9241ecd61d2",
        "licenses/htmx-ext-sse.txt",
        "https://cdn.jsdelivr.net/npm/htmx-ext-sse@2.2.4/sse.js",
    ),
    "alpinejs-focus-3.15.12.min.js": Pin(
        "@alpinejs/focus",
        "3.15.12",
        "ea7e215444f5110619549621cd0760cedfe273f708b144d4e658a87b702555f9",
        "licenses/alpinejs-focus.txt",
        "https://cdn.jsdelivr.net/npm/@alpinejs/focus@3.15.12/dist/cdn.min.js",
    ),
    "alpinejs-3.15.12.min.js": Pin(
        "alpinejs",
        "3.15.12",
        "57b37d7cae9a27d965fdae4adcc844245dfdc407e655aee85dcfff3a08036a3f",
        "licenses/alpinejs.txt",
        "https://cdn.jsdelivr.net/npm/alpinejs@3.15.12/dist/cdn.min.js",
        embedded_version='version:"3.15.12"',
    ),
}

FONTS: dict[str, Pin] = {
    "fonts/fonts.css": Pin(
        "Inter + Jura stylesheet",
        "2026-12-15",
        "f8d1ac8e14f8ebae7c1e854e0559592bf9d1ee88866b2eeec6b3bc9150e74cf6",
        "licenses/inter-OFL.txt",
        "https://fonts.googleapis.com/css2?family=Inter:wght@400;600&family=Jura:wght@300;500&display=swap",
    ),
    "fonts/UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa0ZL7SUc.woff2": _font(
        _INTER, "1edcfd00add24ab7d3d5615c581ebcfcb05f18490679092d25ed39551dba086c", "UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa0ZL7SUc.woff2"
    ),
    "fonts/UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa1pL7SUc.woff2": _font(
        _INTER, "3200c2fa36ae1ea9bf3090889e9c3fb97cab4422df551400eb46c2dca3c93ae3", "UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa1pL7SUc.woff2"
    ),
    "fonts/UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa1ZL7.woff2": _font(
        _INTER, "7607354f1c7c3affaa83d5efbc70b35528d5f4a9d2976f5537c21a5ffc9caa90", "UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa1ZL7.woff2"
    ),
    "fonts/UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa25L7SUc.woff2": _font(
        _INTER, "8bfb02595f5ea5b0869793008207c2b3cd9f8bebb4760c53f761c23c5d80b110", "UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa25L7SUc.woff2"
    ),
    "fonts/UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa2JL7SUc.woff2": _font(
        _INTER, "3dbdfc81234bd786067d769931f1d0906c68d28680f642b5a3f2de7b46abb0fe", "UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa2JL7SUc.woff2"
    ),
    "fonts/UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa2pL7SUc.woff2": _font(
        _INTER, "b3d4ae8f6a279afbc6693def1554dfdd725aa35e3fef0ded09e227c644a858be", "UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa2pL7SUc.woff2"
    ),
    "fonts/UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa2ZL7SUc.woff2": _font(
        _INTER, "9f4d457df581f97116a801ebbb317f42fd18c15362ac63622dcd783d757de798", "UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa2ZL7SUc.woff2"
    ),
    "fonts/z7NbdRfiaC4VXcBJURRD.woff2": _font(
        _JURA, "288dbc9f897b39e56a62d1d4b4c0a24919659cb92fbe410f4032901a887c9f9f", "z7NbdRfiaC4VXcBJURRD.woff2"
    ),
    "fonts/z7NbdRfiaC4VXcdJURRD.woff2": _font(
        _JURA, "fd1c4a439b06b21d95dc955d2ee541425a84d89029b5e3f04c970657f89a2654", "z7NbdRfiaC4VXcdJURRD.woff2"
    ),
    "fonts/z7NbdRfiaC4VXchJURRD.woff2": _font(
        _JURA, "10855d8ed94f375e74f46b8678289fc0aeab5f0064d6cae21632adcd50bc3c38", "z7NbdRfiaC4VXchJURRD.woff2"
    ),
    "fonts/z7NbdRfiaC4VXclJURRD.woff2": _font(
        _JURA, "4ac3a1c3c4ec3e9bf96bac76f7909eb144c6cc0ad4d14a1061f934c46742eebd", "z7NbdRfiaC4VXclJURRD.woff2"
    ),
    "fonts/z7NbdRfiaC4VXcpJURRD.woff2": _font(
        _JURA, "8364bcb0173c1f3f4981c1a40766112ed8ee59c1ebd2c3d62638557f59b63527", "z7NbdRfiaC4VXcpJURRD.woff2"
    ),
    "fonts/z7NbdRfiaC4VXcRJUQ.woff2": _font(_JURA, "99a4b2d414e1d6ee78a883c7513d5dd9da4254f2a094c76170b81f07b1620d79", "z7NbdRfiaC4VXcRJUQ.woff2"),
    "fonts/z7NbdRfiaC4VXctJURRD.woff2": _font(
        _JURA, "4cb004a3f961d911b1b9b4d1a140c11a05a82180b29addd3986edc7061897c5e", "z7NbdRfiaC4VXctJURRD.woff2"
    ),
    "fonts/z7NbdRfiaC4VXYxJURRD.woff2": _font(
        _JURA, "88f9464308cfcca1793f45da296c5494563c814ce9d5a7c1aae7a86a5b970467", "z7NbdRfiaC4VXYxJURRD.woff2"
    ),
}

# The licence texts are pinned too: a licence that changes under a fixed library version is a change somebody has to read.
LICENCES: dict[str, str] = {
    "licenses/htmx.txt": "08fee72a0d13bbd429ae27d80ed5096f8c11fe56739da4092aa68a1f0867881e",
    "licenses/htmx-ext-sse.txt": "8c9277e18138e2da91de86c620f7e7b80fa9a0353fb3688d45ee6dfa2263dff3",
    "licenses/alpinejs-focus.txt": "b773644c1d1a73f73a1187dc3e9da4dfe6aea89bd83b3a73dc19cfce23b63e7c",
    "licenses/alpinejs.txt": "5b37296a686d99782de38dc965853680ae1e2c840fd7190beea9f74abe127162",
    "licenses/inter-OFL.txt": "5b9321a4298cfeb6b34354164a1c3afc3db114569984c502b9b35d988fd58c57",
    "licenses/jura-OFL.txt": "54d85ef76f1fcf89671e196a9bca6b02683c68277caa89d89ff1b63a5fe9c421",
}

PINS: dict[str, Pin] = SCRIPTS | FONTS


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- the bytes -------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("relative", sorted(PINS))
def test_every_vendored_file_matches_its_pin(relative: str) -> None:
    path = VENDOR_DIR / relative
    assert path.is_file(), f"{relative} is pinned but missing from {VENDOR_DIR}"
    pin = PINS[relative]
    assert _sha256(path) == pin.sha256, (
        f"{relative} is not the {pin.library} {pin.version} file it is pinned as: expected sha256 {pin.sha256}, got {_sha256(path)}. "
        "If the change is a deliberate update, follow CLAUDE.md's 'Updating a vendored UI file' steps; do not just copy the new digest."
    )


@pytest.mark.parametrize("relative", sorted(LICENCES))
def test_every_licence_text_matches_its_pin(relative: str) -> None:
    assert _sha256(VENDOR_DIR / relative) == LICENCES[relative]


def test_every_file_under_vendor_is_pinned_and_every_pin_exists() -> None:
    on_disk = {path.relative_to(VENDOR_DIR).as_posix() for path in VENDOR_DIR.rglob("*") if path.is_file()}
    pinned = set(PINS) | set(LICENCES)
    assert on_disk == pinned, f"unpinned files: {sorted(on_disk - pinned)}; pinned but missing: {sorted(pinned - on_disk)}"


@pytest.mark.parametrize("relative", sorted(SCRIPTS))
def test_each_script_names_its_pinned_version(relative: str) -> None:
    """The version is in the filename, and in the file itself where the library prints one (htmx.version, Alpine.version)."""
    pin = SCRIPTS[relative]
    assert f"-{pin.version}." in relative, f"{relative} does not carry its pinned version {pin.version} in its name"
    assert f"@{pin.version}/" in pin.upstream
    if pin.embedded_version is not None:
        assert pin.embedded_version in (VENDOR_DIR / relative).read_text(encoding="utf-8")


@pytest.mark.parametrize("relative", sorted(PINS))
def test_each_vendored_file_has_its_licence_text(relative: str) -> None:
    pin = PINS[relative]
    licence = VENDOR_DIR / pin.licence
    assert pin.licence in LICENCES, f"{relative} names {pin.licence}, which is not a pinned licence file"
    text = licence.read_text(encoding="utf-8")
    if pin.licence.endswith("OFL.txt"):
        assert "SIL Open Font License, Version 1.1" in text
    else:
        assert "Permission" in text and "hereby granted" in text, f"{pin.licence} carries no licence grant"
        assert f"{pin.version} (../{relative})" in text, f"{pin.licence} does not say which file and version it covers"


# --- how the shell loads them ----------------------------------------------------------------------------------------------------

_VENDOR_SCRIPT = re.compile(r"<script\b(?P<attrs>[^>]*?)\bsrc=\"\{\{ static_url\('vendor/(?P<file>[^']+)'\) \}\}\"(?P<rest>[^>]*)>")


def _vendor_script_tags() -> list[tuple[str, str]]:
    """(file, whole opening tag) for every vendored script the shell loads, in document order."""
    html = _SHELL_HTML.read_text(encoding="utf-8")
    return [(match.group("file"), match.group(0)) for match in _VENDOR_SCRIPT.finditer(html)]


def test_the_shell_loads_every_vendored_script_through_static_url_in_order() -> None:
    """htmx before its SSE extension, and Alpine Focus before Alpine core: a plugin registers on core's init, so order is load-bearing."""
    assert [name for name, _ in _vendor_script_tags()] == list(SCRIPTS)


def test_only_the_alpine_scripts_are_deferred() -> None:
    deferred = {name: " defer" in tag for name, tag in _vendor_script_tags()}
    assert deferred == {
        "htmx-2.0.10.min.js": False,
        "htmx-ext-sse-2.2.4.js": False,
        "alpinejs-focus-3.15.12.min.js": True,
        "alpinejs-3.15.12.min.js": True,
    }


def test_every_vendored_script_reports_a_load_failure() -> None:
    """Each tag names itself to the failure notice; the browser suite proves the notice then shows (test_offline_assets.py)."""
    for name, tag in _vendor_script_tags():
        assert re.search(r"\bonerror=\"phazeAssetFailed\('[^']+'\)\"", tag), f"{name} has no onerror hook: {tag}"
    html = _SHELL_HTML.read_text(encoding="utf-8")
    assert html.index("window.phazeAssetFailed") < html.index("vendor/htmx-2.0.10.min.js"), "the failure hook must exist before the first script"
    assert re.search(r'<div id="asset-load-notice"[^>]*\bhidden\b', html), "the notice must start hidden, so it never flashes on a normal load"
    notice = re.search(r'<div id="asset-load-notice"[^>]*>', html)
    assert notice is not None and "role=" not in notice.group(0), "the hidden notice must not carry role=alert until it shows (JS adds it)"


def test_the_shell_links_the_self_hosted_font_stylesheet() -> None:
    html = _SHELL_HTML.read_text(encoding="utf-8")
    assert re.findall(r"<link\b[^>]*static_url\('vendor/fonts/[^']+'\)[^>]*>", html) == [
        '<link rel="stylesheet" href="{{ static_url(\'vendor/fonts/fonts.css\') }}">'
    ]


def test_the_font_stylesheet_names_only_files_beside_it_and_all_of_them() -> None:
    css = (VENDOR_DIR / "fonts" / "fonts.css").read_text(encoding="utf-8")
    names = re.findall(r"url\(([^)]+)\)", re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL))
    assert names, "fonts.css names no font files, so this guard would be vacuous"
    assert all("/" not in name and ":" not in name for name in names), f"fonts.css must name files beside it, not other hosts: {names}"
    woff2 = {relative.removeprefix("fonts/") for relative in FONTS if relative.endswith(".woff2")}
    assert set(names) == woff2
    assert all((VENDOR_DIR / "fonts" / name).read_bytes()[:4] == b"wOF2" for name in names)
    faces = set(re.findall(r"font-family: '(\w+)';\s*font-style: normal;\s*font-weight: (\d+);", css))
    assert faces == {("Inter", "400"), ("Inter", "600"), ("Jura", "300"), ("Jura", "500")}


# --- the image carries them ------------------------------------------------------------------------------------------------------


def _dockerignore_excludes(relative: str, rules: list[str]) -> bool:
    """Whether Docker's build context leaves ``relative`` out: the last rule matching the path or any parent of it wins."""
    parts = PurePosixPath(relative).parts
    candidates = [PurePosixPath(*parts[: index + 1]) for index in range(len(parts))]
    excluded = False
    for rule in rules:
        negated = rule.startswith("!")
        pattern = rule.removeprefix("!").rstrip("/")
        if any(candidate.full_match(pattern) for candidate in candidates):
            excluded = not negated
    return excluded


def _dockerignore_rules() -> list[str]:
    lines = (_REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


def test_the_dockerignore_reading_is_discriminating() -> None:
    rules = _dockerignore_rules()
    assert _dockerignore_excludes(".beads/issues.jsonl", rules)
    assert _dockerignore_excludes("src/phaze/static/css/app.css", rules)
    assert _dockerignore_excludes("src/phaze/__pycache__/main.cpython-314.pyc", rules)
    assert not _dockerignore_excludes("src/phaze/main.py", rules)


@pytest.mark.parametrize("relative", sorted(set(PINS) | set(LICENCES)))
def test_the_build_context_carries_every_vendored_file(relative: str) -> None:
    assert not _dockerignore_excludes(f"src/phaze/static/vendor/{relative}", _dockerignore_rules())


def test_the_dockerfile_copies_the_vendored_files_into_the_image() -> None:
    assert re.search(r"(?m)^COPY src/ src/$", (_REPO / "Dockerfile").read_text(encoding="utf-8"))


def test_ci_checks_the_vendored_files_inside_the_built_image() -> None:
    """The rules above read the build inputs; CI's built image is the real consumer, and this step checks it byte for byte."""
    workflow = yaml.safe_load((_REPO / ".github" / "workflows" / "docker-validate.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["validate-dockerfiles"]["steps"]
    runs = [step.get("run", "") for step in steps if "vendored ui files" in step.get("name", "").lower()]
    assert len(runs) == 1, "docker-validate.yml has no step checking the vendored UI files in the built image"
    assert "src/phaze/static/vendor" in runs[0]
    assert "sha256sum" in runs[0] and "-c" in runs[0]
    assert "phaze-validate-api:ci" in runs[0]


# --- the test-only asset ---------------------------------------------------------------------------------------------------------


def test_the_axe_copy_matches_its_pinned_digest() -> None:
    """axe-core is the browser suite's accessibility checker; the product never loads it, so it stays under tests/vendor/."""
    assert base64.b64encode(hashlib.sha384(AXE_PATH.read_bytes()).digest()).decode() == AXE_SHA384
    assert sorted(path.name for path in AXE_PATH.parent.iterdir()) == [AXE_PATH.name], "tests/vendor/cdn/ should hold only axe-core now"
