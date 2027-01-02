"""The shared ``_diff_row.html`` tooltip contract, read out of the RENDERED HTML.

Every assertion here parses the ``title=`` attribute the browser would actually receive. That is
deliberate and it is the point of the module: ADR-0012 (verification fidelity and operator attribution) rule 3 says an artifact is verified with its
REAL consumer, not with the tool that produced it, and the consumer is the rendered attribute --
never the Python dict a router returns. The tooltip now derives directly from the visible ``file``
value (phaze-ogcrr), so a separate context slot cannot be omitted or drift.

One property makes a naive test here structurally unable to fail, so it is defended:

* **``make_file`` seeds ``original_path`` and ``current_path`` to DIFFERENT values** (they differ by
  a uuid path segment). Asserting the tooltip is the filename is therefore decisive in both
  directions: it can distinguish the filename from either column. A fixture that set the two columns
  equal could not, and the test would pass against a tooltip carrying the wrong one.

The contract itself, per the operator's 2026-08-25 decision recorded on phaze-n8o9p: the tooltip
UN-TRUNCATES the visible display name, so it carries the FILENAME at every binding and never a path.
A path belongs in the Destination facet.

Blast-radius evidence re-measured for phaze-ogcrr on 2026-09-22: the latest operator inventory
record contains 0 proposals, 0 ``tag_write_log`` rows, and 11,428 files. This change is confined to
the five rendered review surfaces covered below (Changes Review rename and tag-write sections, the
two row-swap responses, and the Propose list); it does not alter persisted data or the Destination
facet's path value. The file count is expected to change when propose/execute is enabled.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from bs4 import BeautifulSoup
import pytest

from tests._review_tokens import reviewed_form


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.file import FileRecord
    from phaze.models.proposal import RenameProposal


def _assert_tooltip_is_the_filename(body: str, file: FileRecord) -> None:
    """The rendered row shows the filename whole, and no tooltip leaks either path column.

    phaze-jep00: a tag row's title line is truncated, so its ``title=`` un-truncates it with the filename. A proposal
    row's old name is no longer truncated at all (it wraps, review R2 F2), so it needs no tooltip: the whole filename
    is its visible text. Either way the operator's 2026-08-25 rule holds: a tooltip carries the filename, never a path.
    """
    soup = BeautifulSoup(body, "html.parser")
    rows = soup.select("[data-review-row]")
    assert rows, "no _diff_row.html row rendered at all -- the partial did not reach the response"
    titles = [str(element["title"]) for row in rows for element in row.select("[title]")]
    # Decisive because make_file seeds these to values that differ from the filename AND each other.
    assert file.current_path not in titles, f"tooltip leaked current_path {file.current_path!r}: {titles}"
    assert file.original_path not in titles, f"tooltip leaked original_path {file.original_path!r}: {titles}"
    for row in rows:
        for truncated in row.select(".truncate"):
            assert truncated.get("title") == truncated.get_text(strip=True), "a cut-off name carries itself whole as its tooltip"
    shown_whole = [
        code.get_text() for row in rows for code in row.select('code[data-diff-side="before"]') if "truncate" not in (code.get("class") or [])
    ]
    assert file.original_filename in titles or file.original_filename in shown_whole, (
        f"filename {file.original_filename!r} is neither a tooltip nor shown whole: {titles} {shown_whole}"
    )


@pytest.mark.asyncio
async def test_changes_review_rename_row_tooltip_is_the_filename(
    client: AsyncClient,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    """_changes_list.html's Filename/Destination section (the `rename-row` binding)."""
    proposal = await seed_pending_proposal(0.88, original_filename="rename-tooltip.mp3", proposed_filename="After.mp3")

    body = (await client.get("/s/rename?status=all")).text

    assert f'id="rename-row-{proposal.id}"' in body
    _assert_tooltip_is_the_filename(body, proposal.file)


@pytest.mark.asyncio
async def test_changes_review_tagwrite_row_tooltip_is_the_filename(
    client: AsyncClient,
    seed_executed_file_with_metadata: Callable[..., Awaitable[tuple[FileRecord, object]]],
) -> None:
    """_changes_list.html's Tag Changes section -- the binding phaze-n8o9p found as tags.py's twin.

    The seed shape is load-bearing: ``get_tagwrite_review_page`` surfaces a row only when the
    server-computed comparison has >= 1 change, so the filename must derive tags the stored
    metadata lacks. A file whose tags already match renders no row and the test would pass
    vacuously.
    """
    file, _md = await seed_executed_file_with_metadata(
        original_filename="Tooltip Artist - Tooltip Title.mp3", artist=None, title=None, album="Keep Album"
    )

    body = (await client.get("/s/rename?status=all")).text

    assert f'id="tagwrite-row-{file.id}"' in body
    _assert_tooltip_is_the_filename(body, file)


@pytest.mark.asyncio
async def test_proposal_row_swap_response_tooltip_is_the_filename(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    """routers/proposals.py's _diff_row_response -- the partial rendered as a whole response.

    This is the binding that carried ``FileRecord.current_path`` before phaze-n8o9p, so it is the
    one an incomplete change would most plausibly leave on the old value.
    """
    proposal = await seed_pending_proposal(0.95, original_filename="swap-tooltip.mp3")

    response = await client.patch(f"/proposals/{proposal.id}/approve", data=await reviewed_form(session, proposal))

    assert response.status_code == 200
    assert f'id="rename-row-{proposal.id}"' in response.text
    _assert_tooltip_is_the_filename(response.text, proposal.file)


@pytest.mark.asyncio
async def test_tagwrite_row_swap_response_tooltip_is_the_filename(
    client: AsyncClient,
    seed_executed_file_with_metadata: Callable[..., Awaitable[tuple[FileRecord, object]]],
) -> None:
    """routers/tags.py's _tagwrite_diff_row_response, reached via the no-prior-write undo branch."""
    file, _md = await seed_executed_file_with_metadata(original_filename="undo-tooltip.mp3")

    response = await client.post(f"/tags/{file.id}/undo")

    assert response.status_code == 200
    assert f'id="tagwrite-row-{file.id}"' in response.text
    _assert_tooltip_is_the_filename(response.text, file)


@pytest.mark.asyncio
async def test_propose_workspace_filename_tooltip_is_the_filename(
    client: AsyncClient,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    """_propose_list.html's own tooltip -- a different partial fed by the same review.py row shape.

    Not a ``_diff_row.html`` binding, so it is asserted on its own rendered ``title=`` rather than
    through the shared helper: this list renders through ``_file_table.html``.
    """
    proposal = await seed_pending_proposal(0.91, original_filename="propose-tooltip.mp3")
    file = proposal.file

    body = (await client.get("/s/propose?status=pending")).text

    assert f'title="{file.original_filename}"' in body
    assert f'title="{file.current_path}"' not in body
    assert f'title="{file.original_path}"' not in body


@pytest.mark.asyncio
async def test_the_destination_facet_still_shows_the_current_path(
    client: AsyncClient,
    session: AsyncSession,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    """The other half of the rename, and the one a careless edit would break.

    ``services/review.py``'s row key was renamed ``original_path`` -> ``current_path``, and that key
    has TWO readers in _changes_list.html: the tooltip (now the filename) and the Destination
    facet's before/after, which genuinely needs the path. Moving the tooltip to the filename must
    not have taken the Destination with it.
    """
    proposal = await seed_pending_proposal(0.88, original_filename="dest.mp3", proposed_filename="After.mp3", proposed_path="Artist/Event")
    file = proposal.file

    body = (await client.get("/s/rename?status=all")).text

    # phaze-jep00: where the file is now reads as the folder line plus the old name, which together are current_path.
    row = BeautifulSoup(body, "html.parser").select_one(f"#rename-row-{proposal.id}")
    assert row is not None
    folder, name = row.select_one("[data-row-folder]"), row.select_one('code[data-diff-side="before"]')
    assert folder is not None and name is not None
    assert f"{folder.get_text()}/{name.get_text()}" == file.current_path, "the row lost where the file is now"
    destination = row.select_one("[data-row-destination]")
    assert destination is not None and destination.get_text().endswith("Artist/Event/After.mp3")
