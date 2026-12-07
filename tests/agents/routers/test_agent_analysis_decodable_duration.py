"""``analysis.decodable_duration_sec`` travels from ``analyze_file``'s result to its column (phaze-sx6xf).

An mp3 whose audio stops decoding before its header-estimated duration is analyzed over the audio that decodes, and the
completion PUT carries that length. These tests pin the wire half: both producers' payload builders send the key only
when the result has it, the router stores it, a later run that decoded to the end clears it, and an aggregate-only PUT
leaves it alone. ``metadata.duration`` (the estimate) is never written by this path.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from phaze.job_runner import _build_payload
from phaze.models.analysis import AnalysisResult
from phaze.schemas.agent_analysis import AnalysisWritePayload, decodable_duration_payload_fields
from phaze.tasks.functions import _build_analysis_write_payload
from tests.agents.routers.test_agent_analysis import _make_client, _seed_file, _window


if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.agent import Agent


def _result(**extra: Any) -> dict[str, Any]:
    return {
        "bpm": 120.0,
        "fine_windows_analyzed": 3,
        "fine_windows_total": 3,
        "coarse_windows_analyzed": 0,
        "coarse_windows_total": 2,
        "windows": [_window("fine", i, 2.0 * i, 2.0 * i + 2.0, bpm=120.0) for i in range(3)],
        **extra,
    }


def test_the_field_is_sent_only_when_the_result_carries_it() -> None:
    assert decodable_duration_payload_fields(_result()) == {}
    assert decodable_duration_payload_fields(_result(decodable_duration_sec=None)) == {}
    assert decodable_duration_payload_fields(_result(decodable_duration_sec=262.4)) == {"decodable_duration_sec": 262.4}


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf"), 2_000_000.0, "soon"])
def test_a_value_the_wire_would_refuse_is_dropped_not_fatal(bad: object, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="phaze.schemas.agent_analysis"):
        assert decodable_duration_payload_fields({"decodable_duration_sec": bad}) == {}
    assert any("decodable_duration_sec" in r.getMessage() and "dropped" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("build", [_build_payload, _build_analysis_write_payload], ids=["job_runner", "process_file"])
def test_both_producers_carry_it_only_when_measured(build: Any) -> None:
    measured = build(_result(decodable_duration_sec=5.02))
    assert measured.decodable_duration_sec == pytest.approx(5.02)
    assert "decodable_duration_sec" in measured.model_dump(exclude_unset=True)
    unmeasured = build(_result())
    assert "decodable_duration_sec" not in unmeasured.model_dump(exclude_unset=True), "a body unchanged for a file that decoded to its end"


def test_the_bounds_are_the_windows_domain() -> None:
    assert AnalysisWritePayload(decodable_duration_sec=1_500_000.0).decodable_duration_sec == 1_500_000.0
    with pytest.raises(ValueError, match="less than or equal"):
        AnalysisWritePayload(decodable_duration_sec=1_500_000.1)


async def _stored(session: AsyncSession, file_id: uuid.UUID) -> float | None:
    session.expire_all()
    return (await session.execute(select(AnalysisResult.decodable_duration_sec).where(AnalysisResult.file_id == file_id))).scalar_one()


@pytest.mark.asyncio
async def test_the_router_stores_it_keeps_it_on_a_partial_put_and_clears_it_on_a_full_run(
    seed_test_agent: tuple[Agent, str], session: AsyncSession
) -> None:
    agent, raw_token = seed_test_agent
    file_id = await _seed_file(session, agent.id)
    url = f"/api/internal/agent/analysis/{file_id}"
    truncated = _build_payload(_result(decodable_duration_sec=5.02)).model_dump(mode="json", exclude_unset=True)
    complete = _build_payload(_result()).model_dump(mode="json", exclude_unset=True)

    async with _make_client(session, raw_token) as ac:
        assert (await ac.put(url, json=truncated)).status_code == 200
        assert await _stored(session, file_id) == pytest.approx(5.02)

        # An aggregate-only PUT (no windows) is not a new run: the stored length stands.
        assert (await ac.put(url, json={"bpm": 121.0})).status_code == 200
        assert await _stored(session, file_id) == pytest.approx(5.02)

        # A windows-replacing run that decoded to the end does not carry the key: the old length is cleared.
        assert (await ac.put(url, json=complete)).status_code == 200
        assert await _stored(session, file_id) is None


@pytest.mark.asyncio
async def test_a_file_that_decodes_to_its_end_stores_null(seed_test_agent: tuple[Agent, str], session: AsyncSession) -> None:
    agent, raw_token = seed_test_agent
    file_id = await _seed_file(session, agent.id)
    async with _make_client(session, raw_token) as ac:
        r = await ac.put(f"/api/internal/agent/analysis/{file_id}", json=_build_payload(_result()).model_dump(mode="json", exclude_unset=True))
    assert r.status_code == 200, r.text
    assert await _stored(session, file_id) is None
