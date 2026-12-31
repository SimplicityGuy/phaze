"""A true late report for a file whose name is stored in NFD is accepted (phaze-yflu8.4, F3).

``ProposalStatePatch`` folds ``current_path`` to NFC; the audit row's destination is the proposal's name as stored,
which can be NFD (a name typed on macOS, or read from a filesystem that keeps NFD). The evidence check compared the
two as they were, so the same name in two forms read as "another destination" and a true report got 409.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
import unicodedata

import pytest

from phaze.models.proposal import ProposalStatus
from tests.review.routers.test_agent_proposal_claim import _seed
from tests.review.routers.test_agent_proposal_late_report import _log, _patch, _state


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


_NAME = "Beyoncé - Live Set.mp3"


@pytest.mark.parametrize("form", ["NFC", "NFD"])
@pytest.mark.parametrize("evidence", [True, False], ids=["completed_row", "no_evidence"])
async def test_a_late_report_compares_the_destination_in_one_normal_form(
    session: AsyncSession, seed_test_agent: tuple[Agent, str], form: str, evidence: bool
) -> None:
    agent, token = seed_test_agent
    stored = unicodedata.normalize(form, _NAME)
    proposal = await _seed(session, agent.id, status=ProposalStatus.APPROVED, proposed_filename=stored)
    proposal_id, file_id = proposal.id, proposal.file_id
    if evidence:
        await _log(session, proposal, status="completed", destination=f"Artist/2024/{stored}")
    before = await _state(session, proposal_id, file_id)
    reported = f"/music/Artist/2024/{stored}"  # the agent sends the path as it moved it; the schema folds it to NFC

    status_code, text = await _patch(session, token, proposal_id, {"proposal_state": "executed", "file_state": "moved", "current_path": reported})

    if evidence:
        assert status_code == 200, text
        assert await _state(session, proposal_id, file_id) == ("executed", unicodedata.normalize("NFC", reported))
    else:
        assert status_code == 409, text
        assert await _state(session, proposal_id, file_id) == before
