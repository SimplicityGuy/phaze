"""phaze-qe6dp: the Propose page's "what is sent" list is tied to what the real prompt carries.

Runs the real ``generate_proposals`` task and the real ``ProposalService`` against seeded files that make every
conditional field appear (completed analysis, tags with raw_tags, a companion, a selected reviewed source, an accepted
Discogs link, a resolved date token); only the provider (``acompletion``) and the agent queue are stubbed. The user
message the provider receives is parsed and every key walked, so a field added by ANY route into the context --
``update()``, a helper, a renamed variable -- is seen here and fails until the page's list names it.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from sqlalchemy.ext.asyncio import async_sessionmaker

from phaze.models.analysis import AnalysisResult
from phaze.models.discogs_link import DiscogsLink
from phaze.models.file import FileRecord
from phaze.models.file_companion import FileCompanion
from phaze.models.metadata import FileMetadata
from phaze.services.proposal import BatchProposalResponse, FileProposalResponse, ProposalService
from phaze.services.proposal_context import SENT_FIELD_GROUPS, SENT_FIELDS_OPTIONAL_IN_A_RUN, load_prompt_template
from phaze.tasks.proposal import generate_proposals
from tests.integration.test_selected_discogs_consumers import committed_session, selected_inventory  # noqa: F401 -- fixture + helper


# Values that are one opaque unit on the page's list, not a set of fields.
_LEAVES = {"tags.raw_tags", "analysis.mood", "analysis.style", "analysis.features"}


def walk_keys(value: Any, path: str = "") -> set[str]:
    """Every dotted key path under ``value``; lists are walked element-wise, ``_LEAVES`` are not entered."""
    if path in _LEAVES:
        return {path}
    if isinstance(value, dict):
        found: set[str] = set()
        for key, child in value.items():
            found |= walk_keys(child, f"{path}.{key}" if path else str(key))
        return found
    if isinstance(value, list | tuple):
        found = set()
        for child in value:
            found |= walk_keys(child, path)
        return found
    return {path}


def prompt_files(message: str) -> list[dict[str, Any]]:
    """The JSON file list inside the rendered user message."""
    start = message.index('[\n  {\n    "index"')
    files, _end = json.JSONDecoder().raw_decode(message[start:])
    return files


class _FakeQueue:
    async def connect(self) -> None:
        return None

    async def apply(self, _name: str, **_kwargs: Any) -> dict[str, Any]:
        return {"contents": [{"filename": "info.nfo", "content": "Artist: Someone"}]}


class _FakeRouter:
    def queue_for(self, _agent: str, _lane: Any) -> _FakeQueue:
        return _FakeQueue()


async def _decorate(session: Any, file: FileRecord) -> None:
    session.add(
        AnalysisResult(
            file_id=file.id,
            bpm=120.0,
            musical_key="C",
            mood="happy",
            style=[{"name": "house", "score": 0.5}],
            dominant_style="house",
            features={"energy": 1},
            analysis_completed_at=datetime.now(UTC),
        )
    )
    session.add(FileMetadata(file_id=file.id, artist="A", title="T", album="B", year=2019, genre="G", raw_tags={"COMM": "note", "LYRICS": "words"}))


async def _sent_paths(db: Any, *, send_files: list[FileRecord], with_router: bool) -> set[str]:
    session = db
    captured: list[str] = []

    async def provider(*, model: str, messages: list[dict[str, str]], **_kw: Any) -> Any:
        captured.append(messages[0]["content"])
        n = len(prompt_files(messages[0]["content"]))
        body = BatchProposalResponse(
            proposals=[FileProposalResponse(file_index=i, proposed_filename=f"n{i}.mp3", confidence=0.9, reasoning="r") for i in range(n)]
        )
        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = body.model_dump_json()
        response.choices[0].finish_reason = "stop"
        return response

    service = ProposalService("test-model", load_prompt_template("naming"), 600)
    ctx = {
        "async_session": async_sessionmaker(session.bind, expire_on_commit=False),
        "redis": AsyncMock(eval=AsyncMock(return_value=1)),
        "proposal_service": service,
        "task_router": _FakeRouter() if with_router else None,
    }
    with patch("phaze.services.proposal.acompletion", side_effect=provider):
        result = await generate_proposals(ctx, file_ids=[str(f.id) for f in send_files], batch_index=0)
    assert result["status"] == "ok", result
    paths: set[str] = set()
    for message in captured:
        for entry in prompt_files(message):
            paths |= walk_keys(entry)
    return paths


async def _every_path_the_prompt_carries(db: Any) -> set[str]:
    session = db
    # File 1: a selected reviewed source plus an accepted Discogs link.
    media, _companion, selected = await selected_inventory(session)
    await _decorate(session, media)
    session.add(
        DiscogsLink(
            source_observation_id=selected.observation_id,
            source_track_position=1,
            discogs_release_id="synthetic-release",
            discogs_artist="Disc Artist",
            discogs_title="Disc Title",
            discogs_year=2020,
            confidence=99,
            status="accepted",
        )
    )
    # File 2: no reviewed source, so its companion text is sent, and a file name with a resolvable date token.
    plain_path = f"/m/{uuid.uuid4().hex}/Artist - Live 31-12-2019.mp3"
    plain = FileRecord(
        agent_id="test-fileserver",
        id=uuid.uuid4(),
        sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        original_path=plain_path,
        original_filename="Artist - Live 31-12-2019.mp3",
        current_path=plain_path,
        file_type="mp3",
        file_size=1,
    )
    nfo_path = f"/m/{uuid.uuid4().hex}/info.nfo"
    nfo = FileRecord(
        agent_id="test-fileserver",
        id=uuid.uuid4(),
        sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        original_path=nfo_path,
        original_filename="info.nfo",
        current_path=nfo_path,
        file_type="companion",
        file_size=1,
    )
    session.add_all([plain, nfo])
    await session.flush()
    session.add(FileCompanion(companion_id=nfo.id, media_id=plain.id))
    await _decorate(session, plain)
    session.info.setdefault("owned_files", []).extend([plain.id, nfo.id])
    await session.commit()

    first = await _sent_paths(session, send_files=[media], with_router=True)
    second = await _sent_paths(session, send_files=[plain], with_router=True)
    return first | second


async def test_the_field_list_names_every_key_the_real_prompt_carries(committed_session: Any) -> None:  # noqa: F811 -- the imported fixture
    """A new prompt field, top-level or nested, fails here until the page's list names it."""
    carried = await _every_path_the_prompt_carries(committed_session)
    listed = {path for _label, paths in SENT_FIELD_GROUPS for path in paths}
    assert carried - listed == set(), f"sent to the provider but not on the page: {sorted(carried - listed)}"
    assert listed - carried - SENT_FIELDS_OPTIONAL_IN_A_RUN == set(), f"on the page but never sent in the real run: {sorted(listed - carried)}"
    # the seeded run really exercised the conditional fields
    assert {"companions.content", "date_convention.date", "reviewed_source_tags.artist", "reviewed_discogs_evidence.id"} <= carried


async def test_a_throwaway_key_added_through_update_is_caught(committed_session: Any, monkeypatch: Any) -> None:  # noqa: F811 -- the imported fixture
    """Proves the test above can fail: a key added with ``ctx.update()`` is sent and is not on the page's list."""
    from phaze.tasks import proposal as proposal_task

    real = proposal_task.build_file_context

    def with_extra(*args: Any, **kwargs: Any) -> dict[str, Any]:
        ctx = real(*args, **kwargs)
        ctx.update({"throwaway_field": "x"})
        return ctx

    monkeypatch.setattr(proposal_task, "build_file_context", with_extra)
    carried = await _every_path_the_prompt_carries(committed_session)
    listed = {path for _label, paths in SENT_FIELD_GROUPS for path in paths}
    assert carried - listed == {"throwaway_field"}
