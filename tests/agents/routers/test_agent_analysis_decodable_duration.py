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
from phaze.services.analysis import analyze_file
from phaze.tasks.functions import _build_analysis_write_payload
from tests._mpeg_junk_fixtures import requires_libmp3lame
from tests.agents.routers.test_agent_analysis import _make_client, _seed_file, _window
from tests.analyze.services.pipeline.test_truncated_audio_duration import _encode


if TYPE_CHECKING:
    from pathlib import Path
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


@requires_libmp3lame
@pytest.mark.asyncio
async def test_a_truncated_mp3_stores_its_decodable_length_and_counts_end_to_end(
    seed_test_agent: tuple[Agent, str], session: AsyncSession, tmp_path: Path
) -> None:
    """Real ``analyze_file`` on the synthetic truncated mp3 -> the real payload builder -> the real router -> the row."""
    intact = tmp_path / "intact.mp3"
    _encode(intact)
    data = intact.read_bytes()
    truncated = tmp_path / "truncated.mp3"
    truncated.write_bytes(data[: len(data) // 4] + bytes(len(data) - len(data) // 4))
    result = analyze_file(str(truncated), str(tmp_path / "no-models"), fine_window_sec=2, coarse_window_sec=4, fine_min_sec=1)
    body = _build_payload(result).model_dump(mode="json", exclude_unset=True)

    agent, raw_token = seed_test_agent
    file_id = await _seed_file(session, agent.id)
    async with _make_client(session, raw_token) as ac:
        r = await ac.put(f"/api/internal/agent/analysis/{file_id}", json=body)
    assert r.status_code == 200, r.text

    session.expire_all()
    row = (await session.execute(select(AnalysisResult).where(AnalysisResult.file_id == file_id))).scalar_one()
    assert row.decodable_duration_sec == pytest.approx(result["decodable_duration_sec"])
    assert row.decodable_duration_sec < result["probed_duration_sec"] / 2
    assert row.fine_windows_analyzed == row.fine_windows_total == result["fine_windows_total"]
    assert row.coarse_windows_total == result["coarse_windows_total"]
    assert row.coarse_windows_total * 4 < result["probed_duration_sec"], "no coarse window past the decodable end is counted"
