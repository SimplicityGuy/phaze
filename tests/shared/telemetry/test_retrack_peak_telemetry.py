"""The re-track peak reaches the telemetry sink under its own tier, and the fine series is untouched (phaze-twcf3).

The sink runs in strict mode (see ``conftest.py``), so an undeclared tier value RAISES here rather than being dropped
with a warning as it is in production. That makes this test the real check that ``retrack`` is a declared domain
value of the ``tier`` label, not just a string the caller happens to pass.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import phaze.services.analysis as analysis_mod
from phaze.telemetry.catalogue import TIER


if TYPE_CHECKING:
    import pytest

    from tests.shared.telemetry.conftest import TelemetrySink


def test_retrack_is_a_declared_tier_value() -> None:
    assert "retrack" in TIER.values
    assert TIER.cardinality == len(TIER.values)


def test_the_retrack_peak_is_recorded_under_the_retrack_tier_only(telemetry_sink: TelemetrySink, monkeypatch: pytest.MonkeyPatch) -> None:
    """One reading, labelled ``retrack``. No fine or coarse reading is produced by the re-track's recorder."""
    monkeypatch.setattr(analysis_mod, "_peak_rss_gib", lambda: 1.5)

    analysis_mod._record_chunk_peak_rss("retrack")

    assert telemetry_sink.attribute_sets("phaze.analysis.chunk.peak_rss") == [{"tier": "retrack"}]
    assert telemetry_sink.count("phaze.analysis.chunk.peak_rss") == 1
