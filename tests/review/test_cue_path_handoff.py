"""phaze-pqib3 (seam C5): the CUE ``FILE`` line vs. the directory the ``.cue`` is written into.

**The two halves of CUE generation disagreed about which path they meant, and no test could
see it because each half was tested against its own view of the world.**

``services/selected_cue.py`` (behind ``routers/cue.py::generate_selected_cue``; the per-tracklist
``generate_cue`` this module first drove was retired by ADR-0027 (retire legacy timestamp
qualification)) renders ``FILE "<basename>"`` from the UNRESOLVED ``FileRecord.current_path``; ``tasks/cue_write.py::_write_sync`` resolves that same path
(``resolve_and_check_containment``) and writes the ``.cue`` beside the RESOLVED file. For an entry
whose ``current_path`` is a symlink into a differently-named target, the sheet therefore lands in
the target's directory naming the symlink's basename -- a file that is not beside it.

That is ADR-0012 (verification fidelity and operator attribution) rule 3 at one remove. The artifact is a CUE sheet; its real consumer is a parser
or player that opens the ``.cue`` and resolves ``FILE`` **relative to the .cue's own directory**.
Both existing modules validate it against the PRODUCER's view instead:

* ``tests/review/routers/test_cue.py`` asserts the rendered text and the enqueue, and never writes;
* ``tests/review/tasks/test_cue_write.py`` writes, and its fixtures pass a real path whose
  ``realpath`` is itself -- so producer and writer can never disagree about the basename.

This module is written so neither mock can satisfy it: it drives the REAL ``POST
/cue/files/{media_id}/generate`` over a really selected CUE source, hands the REAL enqueued payload
to the REAL ``write_cue_sheet`` task (whose source check runs over authenticated agent HTTP), then
performs the CONSUMER's operation -- read the ``FILE`` line out of the bytes on disk and resolve it
from the directory the ``.cue`` actually occupies.

**What fails without the fix.** ``test_file_line_names_a_sibling_of_the_written_cue`` fails at
HEAD 705287e4: the sheet is written to the archive directory while its ``FILE`` line names the
symlink's basename. Recorded on the bead, per the ``phaze-l832u.3`` precedent.

**The invariant this pins**, and the reason the other two cases are here: a symlink is only a
problem when it moves the basename. A farm entry that keeps the target's name, and a plain
non-symlinked file, must stay green -- so a fix cannot discharge this module by making every
``FILE`` line something other than a name.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch
import uuid

from httpx import ASGITransport, AsyncClient
import pytest

from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.agent_client import PhazeAgentClient
from phaze.services.selected_cue import build_selected_cue_artifact
from phaze.tasks.cue_write import write_cue_sheet
from tests._queue_fakes import install_fake_queues
from tests._selected_cue import cue_sheet, select_cue


if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


async def _seed_generatable_selection(session: AsyncSession, agent: Agent, current_path: str) -> FileRecord:
    """An APPLIED recording with a reviewed, selected CUE, on an agent that reports CUE support.

    READ-05/D-01: applied means an ``executed`` proposal exists, never ``files.state``.
    """
    media = FileRecord(
        id=uuid.uuid4(),
        agent_id=agent.id,
        sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        original_path="/music/ingest/<set-01>.mp3",
        original_filename="<set-01>.mp3",
        current_path=current_path,
        file_type="mp3",
        file_size=50_000_000,
    )
    session.add(media)
    await session.flush()
    session.add(RenameProposal(id=uuid.uuid4(), file_id=media.id, proposed_filename="<set-01>.mp3", status=ProposalStatus.EXECUTED))
    await select_cue(
        session,
        media,
        cue_sheet(("Track Artist 1", "Track Title 1", "10:00:00"), ("Track Artist 2", "Track Title 2", "20:00:00"), performer="DJ Example"),
    )
    now = datetime.now(UTC).isoformat()
    agent.last_status = {
        "lanes": {
            "meta": {"selected_cue_v1": True, "selected_cue_v1_received_at": now, "cue_write_log_v1": True, "cue_write_log_v1_received_at": now}
        }
    }
    await session.commit()
    return media


def _agent_settings(scan_roots: list[str]) -> Any:
    """A stand-in ``AgentSettings`` carrying only ``scan_roots``.

    ``spec=`` matters: ``write_cue_sheet`` gates on ``isinstance(cfg, AgentSettings)``, and only a
    spec'd mock satisfies that (same shape as ``tests/review/tasks/test_cue_write.py``).
    """
    from phaze.config import AgentSettings

    cfg = MagicMock(spec=AgentSettings)
    cfg.scan_roots = scan_roots
    return cfg


async def _generate_then_write(client: AsyncClient, session: AsyncSession, media: FileRecord, token: str, scan_root: Path) -> None:
    """Drive the REAL router, then the REAL agent task, over the payload the router really enqueued.

    No hand-built payload: whatever ``generate_selected_cue`` put on the wire (round-tripped through
    the production SAQ serializer by ``FakeQueue``, phaze-9nz1g) is exactly what the writer receives.
    """
    client.headers["Origin"] = "http://test"
    artifact = await build_selected_cue_artifact(session, media.id)
    _controller_queue, router = install_fake_queues(client)
    response = await client.post(
        f"/cue/files/{media.id}/generate", data={"binding": artifact.binding.model_dump_json(), "audio_path": media.current_path}
    )
    assert response.status_code == 200 and "artifact queued" in response.text, response.text

    assert len(router.captures) == 1, f"expected one enqueue, got {router.captures}"
    _queue_name, task_name, kwargs = router.captures[0]
    assert task_name == "write_cue_sheet"

    async with AsyncClient(
        transport=ASGITransport(app=client._transport.app),  # type: ignore[attr-defined]
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    ) as agent_http:
        api = PhazeAgentClient(base_url="http://test", token=token, _client=agent_http)
        with patch("phaze.tasks.cue_write.get_settings", return_value=_agent_settings([str(scan_root)])):
            await write_cue_sheet({"api_client": api}, **kwargs)


def _assert_file_line_resolves_beside_the_cue(scan_root: Path) -> None:
    """The CONSUMER's operation: read ``FILE`` off disk and resolve it from the .cue's own directory.

    A CUE sheet's ``FILE`` is a bare name, and every parser resolves it relative to the sheet, not
    relative to whatever the producer happened to be looking at. The sheet is located by sweeping
    the tree rather than by assuming a directory -- assuming one would re-encode the very producer
    view this module exists to distrust.
    """
    cues = sorted(scan_root.rglob("*.cue"))
    assert len(cues) == 1, f"expected exactly one written .cue, found {[c.name for c in cues]}"
    written = cues[0]

    file_lines = [line for line in written.read_text(encoding="utf-8-sig").splitlines() if line.startswith("FILE ")]
    assert len(file_lines) == 1, f"expected exactly one FILE directive, got {file_lines}"
    named = file_lines[0].split('"')[1]

    sibling = written.parent / named
    assert sibling.exists(), (
        f"the written CUE names FILE {named!r}, which does not exist beside it: "
        f"the sheet is in {written.parent.name}/ and that directory holds "
        f"{sorted(p.name for p in written.parent.iterdir())}"
    )


@pytest.mark.asyncio
async def test_file_line_names_a_sibling_of_the_written_cue(
    client: AsyncClient, session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path
) -> None:
    """SEAM C5: a symlinked ``current_path`` whose target carries a DIFFERENT name.

    The realistic archive shape behind this: a symlink farm whose entries are named for the event
    while the canonical archive names the file something else. ``current_path`` is the farm entry;
    the resolve in ``_write_sync`` lands the sheet in the archive.

    RED at HEAD 705287e4 -- the sheet lands beside ``<set-02>.mp3`` naming ``<set-01>.mp3``.
    """
    archive = tmp_path / "archive"
    archive.mkdir()
    farm = tmp_path / "farm"
    farm.mkdir()

    real_audio = archive / "<set-02>.mp3"
    real_audio.write_text("fake audio")
    link = farm / "<set-01>.mp3"
    link.symlink_to(real_audio)

    agent, token = seed_test_agent
    media = await _seed_generatable_selection(session, agent, str(link))
    await _generate_then_write(client, session, media, token, tmp_path)
    _assert_file_line_resolves_beside_the_cue(tmp_path)


@pytest.mark.asyncio
async def test_file_line_resolves_for_a_name_preserving_symlink(
    client: AsyncClient, session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path
) -> None:
    """A symlink that keeps the target's basename is already correct, and must STAY correct.

    Green at HEAD: the two halves disagree about the DIRECTORY here but not about the NAME, and the
    sheet lands beside a real file of exactly that name. Present so a fix cannot satisfy this module
    by degrading the ``FILE`` line into something that is not a plain sibling name.
    """
    archive = tmp_path / "archive"
    archive.mkdir()
    farm = tmp_path / "farm"
    farm.mkdir()

    real_audio = archive / "<set-01>.mp3"
    real_audio.write_text("fake audio")
    link = farm / "<set-01>.mp3"
    link.symlink_to(real_audio)

    agent, token = seed_test_agent
    media = await _seed_generatable_selection(session, agent, str(link))
    await _generate_then_write(client, session, media, token, tmp_path)
    _assert_file_line_resolves_beside_the_cue(tmp_path)


@pytest.mark.asyncio
async def test_file_line_resolves_for_a_plain_unsymlinked_file(
    client: AsyncClient, session: AsyncSession, seed_test_agent: tuple[Agent, str], tmp_path: Path
) -> None:
    """The overwhelming majority of the corpus: ``current_path`` IS its own realpath.

    The control case. It is green at HEAD and its job is to stay green -- the blast-radius guard for
    every file the seam does not touch.
    """
    archive = tmp_path / "archive"
    archive.mkdir()
    real_audio = archive / "<set-01>.mp3"
    real_audio.write_text("fake audio")

    agent, token = seed_test_agent
    media = await _seed_generatable_selection(session, agent, str(real_audio))
    await _generate_then_write(client, session, media, token, tmp_path)
    _assert_file_line_resolves_beside_the_cue(tmp_path)
