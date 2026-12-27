"""phaze-cvn6.3: resizable columns on the pipeline files table (``GET /pipeline/files``).

The drag itself is client-side Alpine (``$store.colResize`` + ``colResizer()``, registered in
base.html/shell.html next to the theme store) and cannot be exercised from a server-rendered
response -- there is no browser here. What CAN and MUST be pinned server-side is the contract the
JS depends on:

* every header (File plus the six stage-matrix columns, phaze-cvn6.1's single header loop; Type is
  sorted from the "Sort by" control since phaze-1cbyn) carries exactly one resize handle, keyed to
  its own column label via ``data-col-resize-handle`` -- decided ONCE, after both the sortable and
  plain ``<th>`` branches, not per-branch;
* the handle never lands between a sortable header's label and its decorative caret span --
  ``tests/integration/test_files_sort.py::test_stage_header_labels_match_the_stage_matrix_cells``
  anchors on that exact adjacency;
* a ``<colgroup>`` precedes ``<thead>`` with one ``<col data-col="...">`` per header, in the same
  order -- the single width source the JS store's ``:style`` bindings and every cell share;
* the FILE cell WRAPS the whole name (phaze-1cbyn; it used to truncate) and keeps its ``title``
  (the full path), with no fixed ``max-w-*`` cap to fight the operator's drag;
* the stage cells keep cvn6.2's no-wrap contract in the table layout.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import TYPE_CHECKING
import uuid

import pytest

from phaze.models.file import FileRecord
from phaze.routers.pipeline import FILES_SORT


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


pytestmark = pytest.mark.integration

# phaze-1cbyn: Type has no column of its own any more (it rides in the File cell; "Sort by" sorts it).
_RESIZABLE_COLUMNS = ["File", "Metadata", "Analyze", "Tracklist", "Propose", "Review", "Execute"]
_ALL_COLUMNS = [*_RESIZABLE_COLUMNS, "Current state", "Details"]


def _make_file(current_path: str) -> FileRecord:
    uid = uuid.uuid4()
    return FileRecord(
        agent_id="test-fileserver",
        id=uid,
        sha256_hash=uid.hex,
        original_path=current_path,
        original_filename=current_path.rsplit("/", 1)[-1],
        current_path=current_path,
        file_type="mp3",
        file_size=1000,
    )


@pytest.mark.asyncio
async def test_every_header_carries_exactly_one_resize_handle(client: AsyncClient, session: AsyncSession) -> None:
    """Every header -- sortable and (if ever unsortable) plain alike -- gets one handle each.

    Asserted against ``FILES_SORT`` rather than a hardcoded list so this test and
    ``test_every_rendered_header_label_is_whitelisted_and_vice_versa`` share the same anti-drift
    property: a column the contract does not know about would fail THAT test first.
    """
    session.add(_make_file("/music/a.mp3"))
    await session.commit()

    body = (await client.get("/pipeline/files", headers={"HX-Request": "true"})).text
    head = body[body.index("<thead") : body.index("<tbody")]

    handles = re.findall(r'data-col-resize-handle="([^"]+)"', head)
    assert handles == [column.label for column in FILES_SORT.columns if column.label != "Type"]
    assert len(handles) == len(set(handles)) == len(_RESIZABLE_COLUMNS)


@pytest.mark.asyncio
async def test_resize_handle_never_splits_a_sortable_label_from_its_caret(client: AsyncClient, session: AsyncSession) -> None:
    """The handle sits AFTER ``</button>``, never between ``{{ col }}`` and the caret span.

    Guards the exact adjacency ``test_stage_header_labels_match_the_stage_matrix_cells`` (sort
    suite) relies on -- if a future edit moved the handle inside the button or between the label
    and its caret, that sort test would start failing for a reason that has nothing to do with
    sorting, which is the wrong test to fail for a resize regression.
    """
    session.add(_make_file("/music/a.mp3"))
    await session.commit()

    body = (await client.get("/pipeline/files", headers={"HX-Request": "true"})).text
    head = body[body.index("<thead") : body.index("<tbody")]

    for column in (c for c in FILES_SORT.columns if c.label != "Type"):
        label_pos = head.index(f"{column.label}<span")
        handle_pos = head.index(f'data-col-resize-handle="{column.label}"')
        assert handle_pos > label_pos, f"{column.label}'s resize handle must follow its label+caret, not precede it"


@pytest.mark.asyncio
async def test_colgroup_precedes_thead_with_one_col_per_column_in_order(client: AsyncClient, session: AsyncSession) -> None:
    """The ``<colgroup>`` is the single width source: one ``<col data-col>`` per header, same order."""
    session.add(_make_file("/music/a.mp3"))
    await session.commit()

    body = (await client.get("/pipeline/files", headers={"HX-Request": "true"})).text
    colgroup_start = body.index("<colgroup")
    colgroup_end = body.index("</colgroup>")
    thead_start = body.index("<thead")
    assert colgroup_start < colgroup_end < thead_start, "colgroup must precede thead so the browser sizes columns from it"

    colgroup = body[colgroup_start:colgroup_end]
    cols = re.findall(r'<col data-col="([^"]+)"', colgroup)
    assert cols == _ALL_COLUMNS


@pytest.mark.asyncio
async def test_file_cell_wraps_the_whole_name_and_keeps_the_full_path_title(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-1cbyn: the FILE cell WRAPS instead of truncating, so a 100-character set name reads in the row.

    phaze-6ezaw's `table-fixed` stays (asserted in the widths test below): it is what stops an
    unbreakable name from setting its column's width. Wrapping needs `break-words` so a name with no
    spaces still breaks inside the column rather than overflowing it. The full path stays in `title`,
    and no fixed `max-w-*` cap fights the operator's drag (phaze-cvn6.3).
    """
    long_path = "/music/staging/Artist Name - A Rather Long Concert Recording Title (2024-01-01).flac"
    session.add(_make_file(long_path))
    await session.commit()

    body = (await client.get("/pipeline/files", headers={"HX-Request": "true"})).text
    row = body[body.index("<tbody") :]

    cell = re.search(r'<td role="cell" class="fm-name" title="' + re.escape(long_path) + r'"><span class="([^"]*)">([^<]*)</span>', row)
    assert cell is not None, "could not locate the FILE cell for the seeded row"
    assert cell.group(2) == long_path.rsplit("/", 1)[-1]
    classes = cell.group(1).split()
    assert "break-words" in classes
    assert "truncate" not in classes and "whitespace-nowrap" not in classes
    assert not any(c.startswith("max-w-") for c in classes)


def test_stage_cells_keep_the_no_wrap_contract_in_the_table_layout() -> None:
    """cvn6.2's no-wrap stage cells: now one CSS rule for `.fm-stage` in the table layout, not a class per cell."""
    css = (Path(__file__).parents[2] / "assets/src/app.css").read_text()
    table_block = css[css.index("@container files (width >= ") :]
    rule = re.search(r"\.files-matrix > thead > tr > th\.fm-stage-th, \.files-matrix > tbody > tr > td\.fm-stage \{([^}]*)\}", table_block)
    assert rule is not None
    assert "white-space: nowrap" in rule.group(1)


# Stage floors = MEASURED widest content + the cell's px-1 (8px), rounded up. Measured in headless
# Chromium with the vendored Jura (phaze-1cbyn; `table-th` is 11px, uppercase, 0.2em tracking), because
# the stage cells now hold a glyph pill and the HEADER LABEL is the widest thing in each column:
#   Metadata 76.3  Analyze 66.3  Tracklist 80.3  Propose 63.7  Review 56.0  Execute 65.5   (label)
#   + 10 for the active column's sort caret, + 8 cell padding.
#   Metadata/Analyze also hold a failed glyph pill (~28) + the 24 px icon Retry + a 4 px gap = 56 < label.
#   Current state 140: the header wraps to two words (CURRENT 60.5), the summary wraps.
#   Details 113: `ui.btn('secondary', 'sm')` "DETAILS" + its 14 px chevron svg, 88.16 measured, + px-3 each side
#   (phaze-5gde8's standard cell padding, pinned in the browser by test_files_details_width.py).
# The sum (781) plus the 320 FILE floor is 1101, under the 1110 px the table gets at a 1440 viewport.
_EXPECTED_DEFAULT_WIDTHS = {
    "File": "flex",
    "Metadata": 96,
    "Analyze": 86,
    "Tracklist": 100,
    "Propose": 84,
    "Review": 76,
    "Execute": 86,
    "Current state": 140,
    "Details": 113,
}
_HEADER_LABEL_PX = {"Metadata": 76.34, "Analyze": 66.25, "Tracklist": 80.31, "Propose": 63.70, "Review": 55.97, "Execute": 65.52}
_SORT_CARET_PX = 10
_STAGE_CELL_PADDING_PX = 8
_FAILED_GLYPH_PLUS_RETRY_PX = 56
_DETAILS_BUTTON_PX = 88.16
_DETAILS_CELL_PADDING_PX = 24
_TABLE_BOX_AT_1440_PX = 1110
_FILE_FLOOR_PX = 320


def _store_widths(text: str) -> dict[str, int]:
    """Parse a colResize store object literal (``{ Metadata: 100, 'Current state': 152 }``)."""
    return {key.strip("'"): int(value) for key, value in re.findall(r"('[^']+'|\w+): (\d+)", text)}


@pytest.mark.asyncio
async def test_default_column_widths_are_content_fitted_not_equal(client: AsyncClient, session: AsyncSession) -> None:
    """phaze-6ezaw / phaze-1cbyn: per-column defaults fit their content, leaving the remainder to File.

    Pins the rendered ``<col data-default-width>`` values, that the shell's ``colResize`` store
    defaults and drag floors agree with the markup (the store drives the widths client-side), that
    the File floor is 320, that the table stays ``table-fixed``, and that the container-query width
    at which the card layout becomes a table is exactly the table's default minimum -- so the table
    never appears in a pane too narrow for it, which is what put Details off-screen at 1440.
    """
    session.add(_make_file("/music/a.mp3"))
    await session.commit()

    body = (await client.get("/pipeline/files", headers={"HX-Request": "true"})).text
    colgroup = body[body.index("<colgroup") : body.index("</colgroup>")]
    widths = {
        name: (width if width == "flex" else int(width))
        for name, width in re.findall(r'<col data-col="([^"]+)" data-default-width="(\w+)"', colgroup)
    }
    assert widths == _EXPECTED_DEFAULT_WIDTHS
    fixed = {n: w for n, w in widths.items() if isinstance(w, int)}
    for stage, label in _HEADER_LABEL_PX.items():
        assert fixed[stage] >= label + _SORT_CARET_PX + _STAGE_CELL_PADDING_PX, f"{stage} would clip its header"
    for stage in ("Metadata", "Analyze"):
        assert fixed[stage] >= _FAILED_GLYPH_PLUS_RETRY_PX + _STAGE_CELL_PADDING_PX, f"{stage} would clip its failed pill + Retry"
    assert fixed["Details"] >= _DETAILS_BUTTON_PX + _DETAILS_CELL_PADDING_PX, "Details would clip or touch the card edge"

    file_col = re.search(r'<col data-col="File"[^>]*>', colgroup)
    assert file_col is not None
    assert 'style="width' not in file_col.group(0)
    assert re.search(r'<table[^>]*class="[^"]*\btable-fixed\b', body)

    shell = (Path(__file__).parents[2] / "src/phaze/templates/shell/shell.html").read_text()
    defaults_match = re.search(r"defaults: \{([^}]*)\}", shell)
    mins_match = re.search(r"mins: \{([^}]*)\}", shell)
    assert defaults_match is not None
    assert mins_match is not None
    store_defaults, store_mins = _store_widths(defaults_match.group(1)), _store_widths(mins_match.group(1))
    assert store_defaults == fixed
    assert store_mins == {"File": _FILE_FLOOR_PX, **fixed}, "each column's drag floor must hold its widest content"

    css = (Path(__file__).parents[2] / "assets/src/app.css").read_text()
    threshold = re.search(r"@container files \(width >= (\d+)px\)", css)
    assert threshold is not None
    assert int(threshold.group(1)) == _FILE_FLOOR_PX + sum(fixed.values())
    assert int(threshold.group(1)) < _TABLE_BOX_AT_1440_PX, "the table would not fit at a 1440 viewport"
    assert f"var(--files-table-min-width, {threshold.group(1)}px)" in css


def test_retry_indicator_takes_no_layout_space() -> None:
    """The invisible 'Enqueuing...' indicator must not widen a failed stage cell (it sat in the flex row)."""
    partial = (Path(__file__).parents[2] / "src/phaze/templates/pipeline/partials/_files_stage_control.html").read_text()
    indicator = re.search(r'<span id="retry-ind-[^>]*class="([^"]*)"', partial)
    assert indicator is not None
    classes = indicator.group(1).split()
    assert "absolute" in classes
    assert "relative" in re.search(r'\{%-? if not oob %\}<span class="([^"]*)"', partial).group(1).split()  # type: ignore[union-attr]
