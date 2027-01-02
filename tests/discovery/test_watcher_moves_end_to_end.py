"""phaze-oxn2m: a file moved within the watched tree keeps ONE row, at its new path, with its final hash.

Real-consumer guard (CLAUDE.md rule 3). Nothing here constructs a watchdog event: a real native
observer -- inotify on Linux, which is what CI and the deployed agents run; FSEvents on a macOS
dev box -- watches ``tmp_path``, the files are written and renamed with ``os``, and the events it
reports flow through the production :class:`WatcherEventHandler` -> :class:`Debouncer` ->
``_post_ready_paths`` -> :class:`Poster` -> the real ``/api/internal/agent/files[/move]`` handlers
-> Postgres. The production incident was a download client finishing into
``incoming/incomplete/<release>/`` and then moving the whole release directory out, so the
directory move -- whose per-file events watchdog synthesizes -- is the case under test.

Timing is driven, not slept: ``settle_period=0`` sweeps whatever the observer has reported so far,
and ``_until`` waits for the observer's events to reach the debouncer.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import os
import sys
import time
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select
from watchdog.events import FileCreatedEvent
from watchdog.observers import Observer

import phaze.agent_watcher.__main__ as watcher_main
from phaze.agent_watcher.debouncer import Debouncer
from phaze.agent_watcher.observer import WatcherEventHandler
from phaze.agent_watcher.poster import Poster
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.scan_batch import ScanBatch, ScanStatus
from phaze.schemas.agent_proposals import ProposalStatePatch
from phaze.services.agent_client import PhazeAgentClient
from phaze.services.dedup import find_duplicate_groups
from phaze.tasks.scan import scan_directory
from tests._approved_content import approved_content


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path
    import uuid

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent
    from phaze.schemas.agent_proposals import ProposalStateResponse


pytestmark = pytest.mark.asyncio

_PARTIAL = b"\x01" * 4096
_FINAL = _PARTIAL + b"\x02" * 4096


def test_the_native_observer_on_linux_is_inotify() -> None:
    """The bead's acceptance names inotify; on Linux the default ``Observer`` must be it, not polling."""
    if not sys.platform.startswith("linux"):
        pytest.skip("inotify exists only on Linux; this platform's native observer is exercised by the tests below")
    from watchdog.observers.inotify import InotifyObserver

    assert Observer is InotifyObserver


async def _until(predicate: Callable[[], bool], what: str, timeout: float = 15.0) -> None:
    """Yield to the loop (where the observer's ``call_soon_threadsafe`` callbacks land) until ``predicate``."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            pytest.fail(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0.05)


@asynccontextmanager
async def _watching(root: Path, debouncer: Debouncer) -> AsyncIterator[None]:
    handler = WatcherEventHandler(loop=asyncio.get_running_loop(), debouncer_touch=debouncer.touch, debouncer_move=debouncer.move)
    observer = Observer()
    observer.schedule(handler, path=str(root), recursive=True)
    observer.start()
    try:
        await asyncio.sleep(0.5)  # FSEvents drops events from before its stream is live
        yield
    finally:
        observer.stop()
        observer.join(timeout=10.0)


async def _sweep_and_post(debouncer: Debouncer, poster: Poster) -> list[str]:
    ready, evicted = debouncer.sweep(settle_period=0.0, max_pending=3600.0)
    assert evicted == []
    await watcher_main._post_ready_paths(poster, ready, debouncer)
    return ready


async def _live_poster(session: AsyncSession, agent: Agent, authenticated_client: AsyncClient) -> Poster:
    session.add(ScanBatch(agent_id=agent.id, scan_path="<watcher>", status=ScanStatus.LIVE.value, total_files=0, processed_files=0))
    await session.commit()
    client = PhazeAgentClient(
        base_url=str(authenticated_client.base_url),
        token="unused-test-token",  # noqa: S106 -- the injected client already carries the fixture token
        _client=authenticated_client,
    )
    return Poster(client=client, agent_id=agent.id)


async def _rows(session: AsyncSession) -> list[FileRecord]:
    session.expire_all()
    return list((await session.execute(select(FileRecord).order_by(FileRecord.original_path))).scalars().all())


async def test_a_release_posted_mid_download_then_moved_out_of_incomplete_keeps_one_row_with_the_final_hash(
    tmp_path: Path,
    authenticated_client: AsyncClient,
    seed_test_agent: tuple[Agent, str],
    session: AsyncSession,
) -> None:
    """The production sequence: posted while partial, finished in place, directory moved out."""
    agent, _token = seed_test_agent
    poster = await _live_poster(session, agent, authenticated_client)
    debouncer = Debouncer()
    staging = tmp_path / "incomplete" / "rel"
    staging.mkdir(parents=True)
    partial_path = staging / "01.mp3"
    sibling_path = staging / "02.mp3"

    async with _watching(tmp_path, debouncer):
        partial_path.write_bytes(_PARTIAL)
        sibling_path.write_bytes(_FINAL)
        await _until(lambda: debouncer.pending_count() == 2, "both partial files to be reported")
        assert sorted(await _sweep_and_post(debouncer, poster)) == [str(partial_path), str(sibling_path)]
        (first_row, _) = await _rows(session)
        first_id = first_row.id
        assert first_row.sha256_hash == hashlib.sha256(_PARTIAL).hexdigest(), "the row was hashed mid-download"

        with partial_path.open("ab") as handle:  # the download finishes in place
            handle.write(_FINAL[len(_PARTIAL) :])
        (tmp_path / "incomplete" / "rel").rename(tmp_path / "rel")  # the client moves the release out

        final_path, final_sibling = tmp_path / "rel" / "01.mp3", tmp_path / "rel" / "02.mp3"
        await _until(
            lambda: debouncer.lineage(str(final_path)) == [str(partial_path)] and debouncer.lineage(str(final_sibling)) == [str(sibling_path)],
            "the directory move's per-file events to reach the debouncer",
        )
        ready = await _sweep_and_post(debouncer, poster)

    assert str(partial_path) not in ready, "the vanished staging name is never posted"
    rows = await _rows(session)
    assert [(row.original_path, row.current_path) for row in rows] == [(str(final_path), str(final_path)), (str(final_sibling), str(final_sibling))]
    by_path = {row.original_path: row for row in rows}
    assert by_path[str(final_path)].id == first_id
    assert by_path[str(final_path)].sha256_hash == hashlib.sha256(_FINAL).hexdigest()
    assert by_path[str(final_sibling)].sha256_hash == hashlib.sha256(_FINAL).hexdigest()


async def test_a_file_moved_before_it_was_ever_posted_is_posted_once_under_its_new_name(
    tmp_path: Path,
    authenticated_client: AsyncClient,
    seed_test_agent: tuple[Agent, str],
    session: AsyncSession,
) -> None:
    """Race: the move lands while the old name is still pending in the debouncer."""
    agent, _token = seed_test_agent
    poster = await _live_poster(session, agent, authenticated_client)
    debouncer = Debouncer()
    (tmp_path / "incomplete").mkdir()
    old, new = tmp_path / "incomplete" / "set.mp3", tmp_path / "set.mp3"

    async with _watching(tmp_path, debouncer):
        old.write_bytes(_FINAL)
        await _until(lambda: debouncer.pending_count() == 1, "the new file to be reported")
        old.rename(new)
        await _until(lambda: debouncer.lineage(str(new)) == [str(old)], "the move to reach the debouncer")
        ready = await _sweep_and_post(debouncer, poster)

    assert ready == [str(new)]
    rows = await _rows(session)
    assert [(row.original_path, row.sha256_hash) for row in rows] == [(str(new), hashlib.sha256(_FINAL).hexdigest())]


async def test_a_rename_while_the_old_names_post_is_in_flight_still_yields_one_row(
    tmp_path: Path,
    authenticated_client: AsyncClient,
    seed_test_agent: tuple[Agent, str],
    session: AsyncSession,
) -> None:
    """Race: the rename is reported while the old name's POST has not completed yet.

    The rename happens from inside the poster's own POST, after the old name was hashed and
    before the controller wrote its row -- the window a real slow request leaves open. The
    observer's event lands while that post is awaiting, so the new name inherits the lineage.
    """
    agent, _token = seed_test_agent
    poster = await _live_poster(session, agent, authenticated_client)
    debouncer = Debouncer()
    old, new = tmp_path / "a.mp3", tmp_path / "b.mp3"
    real_upsert = poster._client.upsert_files

    async def _upsert_then_rename(chunk):  # type: ignore[no-untyped-def]
        old.rename(new)
        await _until(lambda: debouncer.lineage(str(new)) == [str(old)], "the rename to reach the debouncer mid-post")
        return await real_upsert(chunk)

    async with _watching(tmp_path, debouncer):
        old.write_bytes(_FINAL)
        await _until(lambda: debouncer.pending_count() == 1, "the new file to be reported")
        poster._client.upsert_files = _upsert_then_rename  # type: ignore[method-assign]
        assert await _sweep_and_post(debouncer, poster) == [str(old)]
        poster._client.upsert_files = real_upsert  # type: ignore[method-assign]
        assert await _sweep_and_post(debouncer, poster) == [str(new)]

    rows = await _rows(session)
    assert [row.original_path for row in rows] == [str(new)]


async def _execute_move_on_disk(session: AsyncSession, old: Path, new: Path) -> uuid.UUID:
    """phaze-g6is1: execute's move as the engine does it -- hard link, unlink, then the state PATCH -- with an observer watching.

    The engine never renames, so the watcher sees a NEW file at the destination (and the source going
    away), not a move. Returns the claimed proposal's id; the caller sends the report with :func:`_report`.
    """
    (row,) = await _rows(session)
    proposal = RenameProposal(
        file_id=row.id,
        proposed_filename=new.name,
        proposed_path=str(new.parent),
        status=ProposalStatus.EXECUTING,
        approved_sha256=approved_content(row.id, ProposalStatus.EXECUTING),
    )
    session.add(proposal)
    await session.commit()
    proposal_id = proposal.id
    os.link(old, new)
    old.unlink()
    return proposal_id


async def _report(poster: Poster, proposal_id: uuid.UUID, new: Path) -> ProposalStateResponse:
    return await poster._client.patch_proposal_state(
        proposal_id, ProposalStatePatch(proposal_state="executed", file_state="moved", current_path=str(new))
    )


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason=(
        "FSEvents (macOS) reports no event for a hard link's new name -- measured: os.link then os.unlink gave only the "
        "source's modified and deleted events. Deployed agents run inotify (Linux), which reports the link as created; "
        "the on_created test below covers every platform"
    ),
)
@pytest.mark.parametrize("report_first", [True, False], ids=["report-then-watch", "watch-then-report"])
async def test_an_executed_move_seen_by_the_watcher_keeps_one_row(
    tmp_path: Path,
    authenticated_client: AsyncClient,
    seed_test_agent: tuple[Agent, str],
    session: AsyncSession,
    report_first: bool,
) -> None:
    """phaze-g6is1 (review R2 F2): the watcher's on_created for an applied move's destination updates the moved row.

    Linux only: inotify reports the hard link's new name as a created file, which is what the deployed
    agents run. FSEvents on macOS reports NO event for it at all -- measured: ``os.link`` then
    ``os.unlink`` produced only the source's modified and deleted events -- so a macOS watcher never
    posts the destination, and the test below drives the same handler with the event inotify sends.
    """
    agent, _token = seed_test_agent
    poster = await _live_poster(session, agent, authenticated_client)
    debouncer = Debouncer()
    (tmp_path / "incoming").mkdir()
    (tmp_path / "sorted").mkdir()
    old, new = tmp_path / "incoming" / "set.mp3", tmp_path / "sorted" / "Artist - Set.mp3"

    async with _watching(tmp_path, debouncer):
        old.write_bytes(_FINAL)
        await _until(lambda: debouncer.pending_count() == 1, "the new file to be reported")
        await _sweep_and_post(debouncer, poster)
        (first,) = await _rows(session)
        first_id = first.id

        proposal_id = await _execute_move_on_disk(session, old, new)
        if report_first:
            await _report(poster, proposal_id, new)
        await _until(lambda: str(new) in debouncer._pending, "the hard link at the destination to be reported")
        assert str(new) in await _sweep_and_post(debouncer, poster)
        if not report_first:
            assert len(await _rows(session)) == 2, "the watcher's post landed before the report: a second row, for now"
            result = await _report(poster, proposal_id, new)
            assert (result.duplicates_retired, result.duplicates_kept) == (1, 0)

    rows = await _rows(session)
    assert [(row.id, row.original_path, row.current_path) for row in rows] == [(first_id, str(old), str(new))]
    assert rows[0].sha256_hash == hashlib.sha256(_FINAL).hexdigest()


async def test_a_rescan_after_an_executed_move_keeps_one_row(
    tmp_path: Path,
    authenticated_client: AsyncClient,
    seed_test_agent: tuple[Agent, str],
    session: AsyncSession,
) -> None:
    """phaze-g6is1 (review R2 F2): the real scan task walking the tree after an applied move finds the moved row."""
    agent, _token = seed_test_agent
    agent_id = agent.id
    poster = await _live_poster(session, agent, authenticated_client)
    (tmp_path / "incoming").mkdir()
    (tmp_path / "sorted").mkdir()
    old, new = tmp_path / "incoming" / "set.mp3", tmp_path / "sorted" / "Artist - Set.mp3"
    old.write_bytes(_FINAL)
    await poster.post_one(str(old))
    await _report(poster, await _execute_move_on_disk(session, old, new), new)
    (moved,) = await _rows(session)
    moved_id = moved.id
    batch = ScanBatch(agent_id=agent_id, scan_path=str(tmp_path), status=ScanStatus.RUNNING.value, total_files=0, processed_files=0)
    session.add(batch)
    await session.commit()
    batch_id = batch.id

    result = await scan_directory({"api_client": poster._client}, scan_path=str(tmp_path), batch_id=str(batch_id), agent_id=agent_id)

    assert result == {"status": "completed", "files_posted": 1}
    rows = await _rows(session)
    assert [(row.id, row.original_path, row.current_path) for row in rows] == [(moved_id, str(old), str(new))]
    assert await find_duplicate_groups(session) == []


@pytest.mark.parametrize("report_first", [True, False], ids=["report-then-watch", "watch-then-report"])
async def test_the_watchers_on_created_for_an_executed_moves_destination_keeps_one_row(
    tmp_path: Path,
    authenticated_client: AsyncClient,
    seed_test_agent: tuple[Agent, str],
    session: AsyncSession,
    report_first: bool,
) -> None:
    """phaze-g6is1: the production handler's ``on_created`` for the destination, on every platform.

    The event is the one inotify sends for ``link()`` (see the Linux-only test above); everything after
    it -- the handler, the debouncer, the poster and the real routes -- is production code.
    """
    agent, _token = seed_test_agent
    poster = await _live_poster(session, agent, authenticated_client)
    debouncer = Debouncer()
    handler = WatcherEventHandler(loop=asyncio.get_running_loop(), debouncer_touch=debouncer.touch, debouncer_move=debouncer.move)
    (tmp_path / "incoming").mkdir()
    (tmp_path / "sorted").mkdir()
    old, new = tmp_path / "incoming" / "set.mp3", tmp_path / "sorted" / "Artist - Set.mp3"
    old.write_bytes(_FINAL)
    await poster.post_one(str(old))
    (first,) = await _rows(session)
    first_id = first.id

    proposal_id = await _execute_move_on_disk(session, old, new)
    if report_first:
        await _report(poster, proposal_id, new)
    handler.on_created(FileCreatedEvent(src_path=str(new)))
    await _until(lambda: str(new) in debouncer._pending, "the created event to reach the debouncer")
    assert await _sweep_and_post(debouncer, poster) == [str(new)]
    if not report_first:
        result = await _report(poster, proposal_id, new)
        assert (result.duplicates_retired, result.duplicates_kept) == (1, 0)

    rows = await _rows(session)
    assert [(row.id, row.original_path, row.current_path) for row in rows] == [(first_id, str(old), str(new))]
    assert await find_duplicate_groups(session) == []
