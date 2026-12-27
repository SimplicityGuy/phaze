"""phaze-qe6dp: each proposal keeps the model that wrote it, Propose has one review button, and the page says what is sent."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING
import uuid

import pytest
from sqlalchemy import select

from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.proposal import BatchProposalResponse, FileProposalResponse, store_proposals
from phaze.services.proposal_context import SENT_FIELD_GROUPS, llm_provider_name
from phaze.services.proposal_persistence import LLM_MODEL_CONTEXT_KEY


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


def _batch(name: str) -> BatchProposalResponse:
    return BatchProposalResponse(
        proposals=[FileProposalResponse(file_index=0, proposed_filename=name, proposed_path=None, confidence=0.9, reasoning="r")]
    )


async def _file(session: AsyncSession) -> uuid.UUID:
    fid = uuid.uuid4()
    session.add(
        FileRecord(
            agent_id="test-fileserver",
            id=fid,
            sha256_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            original_path=f"/music/{uuid.uuid4().hex}/o.mp3",
            original_filename="o.mp3",
            current_path="/music/o.mp3",
            file_type="music",
            file_size=1,
        )
    )
    await session.flush()
    return fid


async def _pending(session: AsyncSession, fid: uuid.UUID) -> RenameProposal:
    return (
        await session.execute(select(RenameProposal).where(RenameProposal.file_id == fid, RenameProposal.status == ProposalStatus.PENDING))
    ).scalar_one()


@pytest.mark.asyncio
async def test_new_proposal_records_the_model_and_a_replay_rewrites_it(session: AsyncSession) -> None:
    fid = await _file(session)
    context = [{"index": 0, "original_filename": "o.mp3"}]
    await store_proposals(session, [str(fid)], _batch("a.mp3"), context, model="model-one")
    await session.commit()
    assert (await _pending(session, fid)).context_used[LLM_MODEL_CONTEXT_KEY] == "model-one"

    await store_proposals(session, [str(fid)], _batch("b.mp3"), context, model="model-two")
    await session.commit()
    assert (await _pending(session, fid)).context_used[LLM_MODEL_CONTEXT_KEY] == "model-two"


@pytest.mark.asyncio
async def test_the_recorded_model_never_reaches_the_prompt_context(session: AsyncSession) -> None:
    fid = await _file(session)
    context = [{"index": 0, "original_filename": "o.mp3"}]
    await store_proposals(session, [str(fid)], _batch("a.mp3"), context, model="model-one")
    await session.commit()
    row = await _pending(session, fid)
    assert LLM_MODEL_CONTEXT_KEY not in row.context_used["input_context"]
    assert "model-one" not in json.dumps(context), "the model is stored beside the prompt context, never in it"


@pytest.mark.asyncio
async def test_workspace_shows_the_recorded_model_after_the_setting_changes_and_not_recorded_for_old_rows(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    from phaze.config import get_settings

    new = await seed_pending_proposal(0.95, proposed_filename="New.mp3", original_filename="new-src.mp3")
    new.context_used = {LLM_MODEL_CONTEXT_KEY: "recorded-model-x"}
    old = await seed_pending_proposal(0.9, proposed_filename="Old.mp3", original_filename="old-src.mp3")
    await session.commit()
    assert old.context_used is None
    assert get_settings().llm_model != "recorded-model-x", "the setting differs from the recorded model"

    body = (await client.get("/s/propose", headers={"HX-Request": "true"})).text
    assert "recorded-model-x" in body
    assert "not recorded" in body


@pytest.mark.asyncio
async def test_one_review_button_with_candidates_ready(client: AsyncClient, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]) -> None:
    await seed_pending_proposal(0.95)
    body = (await client.get("/s/propose", headers={"HX-Request": "true"})).text
    assert len(re.findall(r'<a [^>]*href="/s/rename"', body)) == 1
    assert "Executed" in body or "executed" in body, "the Executed tab stays"


@pytest.mark.asyncio
async def test_operator_edit_keeps_the_recorded_model(
    client: AsyncClient, session: AsyncSession, seed_pending_proposal: Callable[..., Awaitable[RenameProposal]]
) -> None:
    p = await seed_pending_proposal(0.9)
    p.context_used = {LLM_MODEL_CONTEXT_KEY: "recorded-model-x"}
    await session.commit()
    await session.refresh(p)
    pid = p.id
    resp = await client.patch(
        f"/proposals/{pid}/edit",
        # phaze-ijym2 (the Changes Review epic): an edit saves the name and the folder together, against the loaded version.
        data={"proposed_filename": "Edited.mp3", "proposed_path": p.proposed_path or "", "expected_updated_at": p.updated_at.isoformat()},
        headers={"HX-Request": "true", "HX-Target": f"rename-row-{pid}"},
    )
    assert resp.status_code == 200
    session.expire_all()
    edited = await session.get(RenameProposal, pid)
    assert edited is not None and edited.proposed_filename == "Edited.mp3", "the edit was saved"
    assert edited.context_used[LLM_MODEL_CONTEXT_KEY] == "recorded-model-x"


@pytest.mark.asyncio
async def test_page_says_what_is_sent_and_names_provider_and_model(client: AsyncClient) -> None:
    from phaze.config import get_settings

    body = (await client.get("/s/propose", headers={"HX-Request": "true"})).text
    model = get_settings().llm_model
    provider = llm_provider_name(model)
    assert "full file paths" in body and "every tag embedded in the file" in body, "stated without a click"
    assert model in body
    assert (
        f"to {provider}, the configured provider" if provider else "to the provider your model setting selects, using the configured model"
    ) in body
    assert "<details" in body
    for label, _keys in SENT_FIELD_GROUPS:
        assert label.split(",")[0].split(" (")[0] in body
