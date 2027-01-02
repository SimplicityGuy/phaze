"""phaze-8p487: the confirm step's sentence about what happens to the other copies, checked against the code.

``services/dedupe_wording.dedupe_effect_sentences`` makes five claims. Each is checked here against the real
queries, so if one stops being true this test fails and the sentence has to be changed to match:

1. No file is moved or deleted -- every ``files`` row is unchanged by a resolve.
2. The copies leave the Duplicates list -- the group no longer reads back.
3. phaze stops reading their tags and analysing them -- the copies leave the metadata and analysis queues.
4. phaze does not propose new names for them or move them -- a copy whose tags and analysis were already done
   leaves the Propose pending set, and a copy whose proposal was already approved is not claimed by Execute
   (operator decision 2026-12-26 on phaze-lolyg: "4. yes").
5. Undo puts them back -- after undo they are in the list, both queues, Propose and Execute again.
"""

from __future__ import annotations

from datetime import UTC, datetime
import html
import re
from typing import TYPE_CHECKING
import uuid

import pytest
from sqlalchemy import select

from phaze.models.analysis import AnalysisResult
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.dedup import find_duplicate_group_by_hash
from phaze.services.dedupe_wording import DEDUPE_WORDS, dedupe_effect_sentences
from phaze.services.execution_dispatch import get_approved_dispatch_selection
from phaze.services.pipeline import get_discovered_files_with_duration, get_metadata_pending_files, get_proposal_pending_batches
from tests._approved_content import approved_content
from tests._execute_capability import mark_execute_capable


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


def _snapshot(record: FileRecord) -> tuple[object, ...]:
    return (record.original_path, record.current_path, record.sha256_hash, record.file_size, record.agent_id, record.missing_at)


async def _rows(session: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[object, ...]]:
    session.expire_all()
    records = (await session.execute(select(FileRecord).where(FileRecord.id.in_(ids)))).scalars().all()
    return {record.id: _snapshot(record) for record in records}


async def _queues(session: AsyncSession) -> tuple[set[uuid.UUID], set[uuid.UUID], set[str], set[uuid.UUID]]:
    metadata = {record.id for record in await get_metadata_pending_files(session)}
    analysis = {record.id for record, _duration in await get_discovered_files_with_duration(session)}
    propose = {file_id for batch in await get_proposal_pending_batches(session, 50) for file_id in batch}
    execute = {item.file_id for items in (await get_approved_dispatch_selection(session)).groups.values() for item in items}
    return metadata, analysis, propose, execute


@pytest.mark.asyncio
async def test_the_effect_sentence_matches_what_resolve_and_undo_do(client: AsyncClient, session: AsyncSession, make_file) -> None:  # type: ignore[no-untyped-def]
    sha = uuid.uuid4().hex + uuid.uuid4().hex
    keeper = await make_file(original_filename="keep.mp3", sha256=sha)
    fresh = await make_file(original_filename="fresh.mp3", sha256=sha)  # nothing read or analysed yet
    done = await make_file(original_filename="done.mp3", sha256=sha)  # tags read and analysed before the resolve
    approved = await make_file(original_filename="approved.mp3", sha256=sha)  # its proposal approved before the resolve
    for record in (done, approved):
        session.add(FileMetadata(file_id=record.id, artist="A", title="T"))
        session.add(AnalysisResult(file_id=record.id, bpm=120.0, analysis_completed_at=datetime.now(UTC)))
    session.add(
        RenameProposal(
            id=uuid.uuid4(),
            file_id=approved.id,
            proposed_filename="A - T.mp3",
            proposed_path="A",
            status=ProposalStatus.APPROVED.value,
            approved_sha256=approved_content(approved.id, ProposalStatus.APPROVED.value),
        )
    )
    await mark_execute_capable(session, "test-fileserver")
    await session.commit()
    ids = [keeper.id, fresh.id, done.id, approved.id]
    fresh_id, done_id, approved_id = fresh.id, done.id, approved.id
    before = await _rows(session, ids)

    metadata, analysis, propose, execute = await _queues(session)
    assert fresh_id in metadata and fresh_id in analysis, "precondition: a new copy is queued for tags and analysis"
    assert str(done_id) in propose, "precondition: an analysed copy is proposable"
    assert approved_id in execute, "precondition: an approved copy would be moved"

    review = await client.post(f"/duplicates/{sha}/review", data={"canonical_id": str(keeper.id)})
    effect = re.search(r"<p data-dedupe-effect[^>]*>([^<]*)</p>", review.text)
    assert effect is not None and html.unescape(effect.group(1)) == dedupe_effect_sentences()
    plan = re.search(r'name="plan_id" value="([^"]+)"', review.text)
    assert plan is not None
    resolved = await client.post(f"/duplicates/{sha}/resolve", data={"plan_id": plan.group(1)})
    file_states = html.unescape(re.search(r'name="file_states"\s+value="([^"]*)"', resolved.text).group(1))  # type: ignore[union-attr]

    # 1. No file is moved or deleted.
    assert await _rows(session, ids) == before
    # 2. Hidden from the Duplicates list.
    assert await find_duplicate_group_by_hash(session, sha) is None
    # 3. Out of the tag-reading and analysis queues.
    metadata, analysis, propose, execute = await _queues(session)
    assert fresh_id not in metadata and fresh_id not in analysis
    # 4. Not proposed and not moved, even when tags, analysis and approval were done before the resolve.
    assert str(done_id) not in propose
    assert approved_id not in execute

    # 5. Undo puts them back.
    await client.post(f"/duplicates/{sha}/undo", data={"file_states": file_states})
    group = await find_duplicate_group_by_hash(session, sha)
    assert group is not None and group["count"] == 4
    metadata, analysis, propose, execute = await _queues(session)
    assert fresh_id in metadata and fresh_id in analysis
    assert str(done_id) in propose
    assert approved_id in execute
    assert await _rows(session, ids) == before


def test_the_sentence_uses_the_one_word_source() -> None:
    """Changing the action's word is a one-line edit in ``DEDUPE_WORDS``; the sentence follows it."""
    assert DEDUPE_WORDS["past"] in dedupe_effect_sentences()
    assert "No file is moved or deleted" in dedupe_effect_sentences()
    assert "Undo puts them back" in dedupe_effect_sentences()
    assert "does not propose new names for them or move them" in dedupe_effect_sentences()
    assert "can still" not in dedupe_effect_sentences(), "the Propose caveat is gone: set-aside copies are not proposed"
