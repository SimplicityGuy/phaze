"""phaze-8p487: the confirm step names every copy by full path, resolved groups are listed after a reload
with Undo per group, and Undo is refused, deleting nothing, when a file in the group changed since.
"""

from __future__ import annotations

from datetime import UTC, datetime
import html
import json
import re
from typing import TYPE_CHECKING
import uuid

import pytest
from sqlalchemy import func, select, update

from phaze.models.dedup_resolution import DedupResolution
from phaze.models.file import FileRecord
from phaze.routers.shell import stage_context
from phaze.services.dedup import find_duplicate_group_by_hash, get_resolved_groups


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


_PLAN_ID_RE = re.compile(r'name="plan_id" value="([^"]+)"')
_PLAN_IDS_RE = re.compile(r'name="plan_ids" value="([^"]+)"')
_FILE_STATES_RE = re.compile(r'name="file_states" value="([^"]*)"')


async def _seed(session: AsyncSession, make_file: Callable[..., Awaitable[FileRecord]], count: int = 3) -> list[FileRecord]:
    """``count`` byte-identical copies with the SAME file name in different folders -- the case the bead is about."""
    sha = uuid.uuid4().hex + uuid.uuid4().hex
    files = [await make_file(original_filename="set.mp3", sha256=sha) for _ in range(count)]
    for index, record in enumerate(files):
        record.current_path = f"/test/music/folder-{index}-{uuid.uuid4().hex[:6]}/set.mp3"
    await session.commit()
    return files


async def _resolve(client: AsyncClient, sha: str, keeper: FileRecord) -> str:
    """Review then confirm one group; return the confirm step's HTML."""
    review = await client.post(f"/duplicates/{sha}/review", data={"canonical_id": str(keeper.id)})
    assert review.status_code == 200
    plan = _PLAN_ID_RE.search(review.text)
    assert plan is not None, review.text
    resolved = await client.post(f"/duplicates/{sha}/resolve", data={"plan_id": plan.group(1)})
    assert resolved.status_code == 200 and "Group resolved" in resolved.text
    return review.text


async def _marker_count(session: AsyncSession, keeper_id: uuid.UUID) -> int:
    return (
        await session.execute(select(func.count()).select_from(DedupResolution).where(DedupResolution.canonical_file_id == keeper_id))
    ).scalar_one()


def _undo_payload(page: str) -> str:
    match = _FILE_STATES_RE.search(page)
    assert match is not None, "the Resolved tab rendered no Undo payload"
    return html.unescape(match.group(1))


@pytest.mark.asyncio
async def test_confirm_step_lists_the_keeper_and_every_copy_by_full_path(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """AC1: three copies share the file name ``set.mp3``; the confirm step tells them apart by full path."""
    files = await _seed(session, make_file)
    keeper, copies = files[1], [files[0], files[2]]
    review = await client.post(f"/duplicates/{keeper.sha256_hash}/review", data={"canonical_id": str(keeper.id)})
    body = review.text

    keeper_paths = re.findall(r"<p data-dedupe-keeper-path[^>]*>([^<]*)</p>", body)
    copy_paths = re.findall(r"<li data-dedupe-copy-path[^>]*>([^<]*)</li>", body)
    assert keeper_paths == [keeper.current_path]
    assert sorted(copy_paths) == sorted(copy.current_path for copy in copies)
    assert "Set aside 2 copies" in body


@pytest.mark.asyncio
async def test_bulk_confirm_step_lists_the_keeper_and_every_copy_by_full_path(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """AC1 for the other confirm step: Review auto-selection lists the same full paths per group."""
    files = await _seed(session, make_file)
    review = await client.post("/duplicates/review-all", data={"group_hashes": [files[0].sha256_hash]})
    body = review.text

    keeper_paths = re.findall(r"<p data-dedupe-keeper-path[^>]*>([^<]*)</p>", body)
    copy_paths = re.findall(r"<li data-dedupe-copy-path[^>]*>([^<]*)</li>", body)
    assert len(keeper_paths) == 1
    assert sorted(keeper_paths + copy_paths) == sorted(record.current_path for record in files)


@pytest.mark.asyncio
async def test_resolve_reload_undo_brings_the_group_back(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """AC3: resolve, reload (a full-document GET of the Resolved tab), Undo there, and the group is back."""
    files = await _seed(session, make_file)
    keeper, sha = files[0], files[0].sha256_hash
    await _resolve(client, sha, keeper)
    assert await find_duplicate_group_by_hash(session, sha) is None

    reloaded = await client.get("/s/dedupe?view=resolved")
    assert reloaded.status_code == 200
    page = reloaded.text
    assert 'aria-current="page"' in page and ">Resolved</a>" in page
    assert f'id="resolved-group-{keeper.id}"' in page
    assert keeper.current_path in page
    assert all(copy.current_path in page for copy in files[1:])
    assert f'hx-post="/duplicates/{sha}/undo"' in page

    undone = await client.post(f"/duplicates/{sha}/undo", data={"file_states": _undo_payload(page)})
    assert undone.status_code == 200
    assert "2 files restored" in undone.text
    assert f'id="dupe-group-{sha}"' in undone.text, "the restored keeper-select card replaces the row"

    group = await find_duplicate_group_by_hash(session, sha)
    assert group is not None and group["count"] == 3
    assert f'id="dupe-group-{sha}"' in (await client.get("/s/dedupe")).text
    assert f'id="resolved-group-{keeper.id}"' not in (await client.get("/s/dedupe?view=resolved")).text


@pytest.mark.asyncio
async def test_undo_still_works_after_the_keeper_is_renamed(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """A path change is not a changed file: renaming the keeper through Execute is phaze's normal flow."""
    files = await _seed(session, make_file)
    keeper, sha = files[0], files[0].sha256_hash
    await _resolve(client, sha, keeper)

    keeper_id = keeper.id
    renamed = "/test/music/Renamed Artist/Renamed Artist - Set.mp3"
    await session.execute(update(FileRecord).where(FileRecord.id == keeper.id).values(current_path=renamed))
    await session.commit()

    page = (await client.get("/s/dedupe?view=resolved")).text
    assert renamed in page, "the tab shows the keeper's CURRENT path"
    undone = await client.post(f"/duplicates/{sha}/undo", data={"file_states": _undo_payload(page)})

    assert "Undo refused" not in undone.text
    assert await _marker_count(session, keeper_id) == 0
    group = await find_duplicate_group_by_hash(session, sha)
    assert group is not None and group["count"] == 3


@pytest.mark.asyncio
async def test_undo_is_refused_when_a_copy_changed_and_deletes_nothing(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """AC4: one copy's content changed after resolve -> the tab says so, and the undo is refused with the reason."""
    files = await _seed(session, make_file)
    keeper, changed, sha = files[0], files[1], files[0].sha256_hash
    # Plain values: a refused undo rolls back, which expires the shared test session's ORM objects.
    keeper_id, keeper_path, changed_path = keeper.id, keeper.current_path, changed.current_path
    await _resolve(client, sha, keeper)
    payload = json.dumps([{"id": str(copy.id), "canonical_id": str(keeper.id)} for copy in files[1:]])

    await session.execute(update(FileRecord).where(FileRecord.id == changed.id).values(sha256_hash="f" * 64))
    await session.commit()

    page = (await client.get("/s/dedupe?view=resolved")).text
    row = page[page.index(f'id="resolved-group-{keeper_id}"') :]
    row = row[: row.index("</section>")]
    assert "Undo is not available" in row and changed_path in row
    assert "file_states" not in row, "no Undo is offered for a group already known to have changed"

    refused = await client.post(f"/duplicates/{sha}/undo", data={"file_states": payload})
    assert refused.status_code == 200
    assert "Undo refused" in refused.text
    assert f"{changed_path} no longer has the same content as its keeper {keeper_path}" in html.unescape(refused.text)
    assert await _marker_count(session, keeper_id) == 2, "a refused undo leaves every marker in place"


@pytest.mark.asyncio
async def test_bulk_undo_is_refused_when_a_copy_changed_and_deletes_nothing(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """AC4 on the bulk path: the same check, and the whole Undo All deletes nothing."""
    files = await _seed(session, make_file)
    sha = files[0].sha256_hash
    review = await client.post("/duplicates/review-all", data={"group_hashes": [sha]})
    resolved = await client.post("/duplicates/resolve-all", data={"plan_ids": _PLAN_IDS_RE.findall(review.text)})
    file_states = html.unescape(_FILE_STATES_RE.search(resolved.text).group(1))  # type: ignore[union-attr]
    keeper_id = uuid.UUID(json.loads(file_states)[0]["canonical_id"])
    changed = next(record for record in files if record.id != keeper_id)
    changed_path = changed.current_path

    await session.execute(update(FileRecord).where(FileRecord.id == changed.id).values(sha256_hash="e" * 64))
    await session.commit()

    refused = await client.post("/duplicates/undo-all", data={"file_states": file_states, "group_hashes": [sha]})
    assert "Undo refused" in refused.text and changed_path in html.unescape(refused.text)
    count = (
        await session.execute(select(func.count()).select_from(DedupResolution).where(DedupResolution.canonical_file_id == keeper_id))
    ).scalar_one()
    assert count == 2


@pytest.mark.asyncio
async def test_undo_is_refused_when_phaze_knows_a_file_is_missing_on_disk(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    files = await _seed(session, make_file, count=2)
    keeper, sha = files[0], files[0].sha256_hash
    keeper_id, keeper_path = keeper.id, keeper.current_path
    await _resolve(client, sha, keeper)
    payload = _undo_payload((await client.get("/s/dedupe?view=resolved")).text)
    await session.execute(update(FileRecord).where(FileRecord.id == keeper.id).values(missing_at=datetime(2026, 12, 20, tzinfo=UTC)))
    await session.commit()

    refused = await client.post(f"/duplicates/{sha}/undo", data={"file_states": payload})
    assert f"{keeper_path} is missing on disk (phaze noticed on 2026-12-20)" in html.unescape(refused.text)
    assert await _marker_count(session, keeper_id) == 1


@pytest.mark.asyncio
async def test_undo_is_refused_when_a_file_record_is_gone(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    files = await _seed(session, make_file, count=2)
    keeper, copy, sha = files[0], files[1], files[0].sha256_hash
    keeper_id = keeper.id
    await _resolve(client, sha, keeper)
    gone = uuid.uuid4()
    payload = json.dumps([{"id": str(copy.id), "canonical_id": str(keeper.id)}, {"id": str(gone), "canonical_id": str(keeper.id)}])

    refused = await client.post(f"/duplicates/{sha}/undo", data={"file_states": payload})
    assert f"The copy with file id {gone} no longer has a file record." in refused.text
    assert await _marker_count(session, keeper_id) == 1


@pytest.mark.asyncio
async def test_resolved_tab_says_could_not_be_read_on_a_failed_read(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _failed(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(stage_context, "get_resolved_groups", _failed)
    page = (await client.get("/s/dedupe?view=resolved", headers={"HX-Request": "true"})).text
    assert "Resolved groups could not be read" in page
    assert "No resolved groups" not in page


class _RaisingSession:
    def begin_nested(self) -> object:
        raise RuntimeError("db down")


@pytest.mark.asyncio
async def test_get_resolved_groups_reports_a_failed_read_as_none() -> None:
    assert await get_resolved_groups(_RaisingSession()) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_resolved_tab_is_paged(client: AsyncClient, session: AsyncSession, make_file, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    """One keeper per page here; the newest resolution is on page 1 and the older one behind 'Older'."""
    monkeypatch.setattr(stage_context, "RESOLVED_PAGE_SIZE", 1)
    older = await _seed(session, make_file, count=2)
    await _resolve(client, older[0].sha256_hash, older[0])
    await session.execute(
        update(DedupResolution).where(DedupResolution.canonical_file_id == older[0].id).values(resolved_at=datetime(2026, 1, 1, tzinfo=UTC))
    )
    await session.commit()
    newer = await _seed(session, make_file, count=2)
    await _resolve(client, newer[0].sha256_hash, newer[0])

    first = (await client.get("/s/dedupe?view=resolved", headers={"HX-Request": "true"})).text
    assert f'id="resolved-group-{newer[0].id}"' in first and f'id="resolved-group-{older[0].id}"' not in first
    assert 'hx-get="/s/dedupe?view=resolved&amp;page=2"' in first and "Showing 1 to 1 of 2 resolved groups" in first
    second = (await client.get("/s/dedupe?view=resolved&page=2", headers={"HX-Request": "true"})).text
    assert f'id="resolved-group-{older[0].id}"' in second and f'id="resolved-group-{newer[0].id}"' not in second


@pytest.mark.asyncio
async def test_resolved_tab_handles_an_empty_corpus_a_bad_page_and_a_page_past_the_end(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    """No resolved group says so; a non-numeric page falls back to page 1; a page past the end says it is empty."""
    empty = (await client.get("/s/dedupe?view=resolved", headers={"HX-Request": "true"})).text
    assert "No resolved groups" in empty and "0 resolved groups" in empty

    files = await _seed(session, make_file, count=2)
    await _resolve(client, files[0].sha256_hash, files[0])

    bad_page = (await client.get("/s/dedupe?view=resolved&page=abc", headers={"HX-Request": "true"})).text
    assert f'id="resolved-group-{files[0].id}"' in bad_page and "1 resolved group · newest first" in bad_page

    past_end = (await client.get("/s/dedupe?view=resolved&page=5", headers={"HX-Request": "true"})).text
    assert "No resolved groups on this page" in past_end and "1 resolved group · none on this page" in past_end
