"""Dedupe-review scenarios moved from ``tests/review/services/test_review_degrade.py``."""

from __future__ import annotations

import logging

import pytest

from phaze.services.review import (
    get_dedupe_groups,
)


class _RaisingSession:
    """Minimal stub whose ``begin_nested`` raises the moment control enters the ``try``.

    Each ``review.py`` read helper opens ``async with session.begin_nested():`` as the first
    statement inside its ``try``. Raising synchronously from ``begin_nested`` drives control
    straight into the ``except Exception`` degrade branch (observable via the return value +
    the emitted warning key).
    """

    def begin_nested(self) -> object:
        raise RuntimeError("db down")


@pytest.mark.asyncio
async def test_get_dedupe_groups_degrades_to_unknown_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    """A failed read returns None -- unknown, rendered as a dash -- never [] (phaze-c38fj)."""
    with caplog.at_level(logging.WARNING):
        result = await get_dedupe_groups(_RaisingSession())  # type: ignore[arg-type]
    assert result is None
    assert any("dedupe_groups_degraded" in r.getMessage() for r in caplog.records)
