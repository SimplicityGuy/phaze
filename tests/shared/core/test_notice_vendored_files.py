"""phaze-hlvrl.4: NOTICE.md names every UI file phaze serves itself, with its version, licence and licence text.

The pins in ``test_vendored_assets.py`` say which bytes are vendored. This module holds NOTICE.md to them: a vendored file or
licence text that is added, removed, or changes version or bytes without NOTICE.md following fails here. It reads the
section's two tables and compares them with the pins; it makes no legal judgement, and it does not check what the licence
texts say, only that the table records the pinned version and SHA-256.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.shared.core.test_vendored_assets import LICENCES, PINS, VENDOR_DIR


_REPO = Path(__file__).resolve().parents[3]
NOTICE = _REPO / "NOTICE.md"
SECTION = "## UI files phaze serves itself"
FILE_HEADER = "| File (under `src/phaze/static/vendor/`) | Library | Version | Licence text |"
LICENCE_HEADER = "| Licence text | Licence named in the file | Copyright line in the file | SHA-256 of the licence text |"


def _section() -> list[str]:
    text = NOTICE.read_text(encoding="utf-8")
    assert SECTION in text, f"NOTICE.md has no section named {SECTION!r}"
    body = text.split(SECTION, 1)[1]
    end = body.find("\n## ")
    return (body if end == -1 else body[:end]).splitlines()


def _rows(header: str) -> list[list[str]]:
    lines = _section()
    assert header in lines, f"NOTICE.md's {SECTION!r} section has no table with the header {header!r}"
    rows: list[list[str]] = []
    for line in lines[lines.index(header) + 2 :]:
        if not line.startswith("|"):
            break
        rows.append([cell.strip().strip("`").strip() for cell in line.strip().strip("|").split("|")])
    return rows


def _on_disk_files() -> set[str]:
    return {p.relative_to(VENDOR_DIR).as_posix() for p in VENDOR_DIR.rglob("*") if p.is_file() and p.relative_to(VENDOR_DIR).parts[0] != "licenses"}


def _on_disk_licences() -> set[str]:
    return {p.relative_to(VENDOR_DIR).as_posix() for p in (VENDOR_DIR / "licenses").rglob("*") if p.is_file()}


def test_notice_has_the_section() -> None:
    assert _section(), "the UI-files section is empty"


def test_every_vendored_file_has_exactly_one_row_and_no_row_names_a_missing_file() -> None:
    names = [row[0] for row in _rows(FILE_HEADER)]
    assert len(names) == len(set(names)), f"a file has two rows: {sorted({n for n in names if names.count(n) > 1})}"
    assert set(names) == _on_disk_files(), (
        f"NOTICE.md's rows and the files under the vendor directory differ: "
        f"unrecorded {sorted(_on_disk_files() - set(names))}; recorded but absent {sorted(set(names) - _on_disk_files())}"
    )


@pytest.mark.parametrize("relative", sorted(PINS))
def test_each_file_row_records_its_pinned_version_and_licence_text(relative: str) -> None:
    rows = [row for row in _rows(FILE_HEADER) if row[0] == relative]
    assert len(rows) == 1, f"{relative} needs exactly one row in NOTICE.md, found {len(rows)}"
    _, library, version, licence = rows[0]
    pin = PINS[relative]
    assert version == pin.version, f"NOTICE.md records {relative} as version {version}; it is pinned as {pin.version}"
    assert licence == pin.licence, f"NOTICE.md names licence text {licence} for {relative}; it is pinned to {pin.licence}"
    assert library, f"NOTICE.md gives no library for {relative}"


def test_every_licence_text_has_exactly_one_row() -> None:
    licences = [row[0] for row in _rows(LICENCE_HEADER)]
    assert len(licences) == len(set(licences)), f"a licence text has two rows: {sorted(set(licences))}"
    assert set(licences) == _on_disk_licences(), (
        f"NOTICE.md's licence rows and the licence files differ: "
        f"unrecorded {sorted(_on_disk_licences() - set(licences))}; recorded but absent {sorted(set(licences) - _on_disk_licences())}"
    )


@pytest.mark.parametrize("relative", sorted(LICENCES))
def test_each_licence_row_records_the_pinned_sha256(relative: str) -> None:
    rows = [row for row in _rows(LICENCE_HEADER) if row[0] == relative]
    assert len(rows) == 1, f"{relative} needs exactly one licence row in NOTICE.md, found {len(rows)}"
    _, named, _, sha = rows[0]
    assert named, f"NOTICE.md names no licence for {relative}"
    assert sha == LICENCES[relative], f"NOTICE.md records {relative} as {sha}; the pinned licence text is {LICENCES[relative]}"
