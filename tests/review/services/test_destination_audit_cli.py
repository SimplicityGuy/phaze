"""The `phaze proposals audit-destinations` wrapper (phaze-vecbf).

The counting runs against real Postgres in ``tests/review/routers/test_destination_boundaries.py``
(``test_the_audit_counts_violating_live_proposals_in_a_read_only_transaction``). This module covers the
wrapper: it opens a READ ONLY transaction, rolls it back, prints the counts and writes nothing.
"""

from __future__ import annotations

from collections import Counter
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from phaze import cli
from phaze.services.destination_audit import DestinationAudit


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import pytest


class _FakeSession:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.rolled_back = 0
        self.committed = 0

    async def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))

    async def rollback(self) -> None:
        self.rolled_back += 1

    async def commit(self) -> None:  # pragma: no cover - the wrapper must never call it
        self.committed += 1


def test_audit_runs_read_only_and_prints_the_counts(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    session = _FakeSession()
    audit = DestinationAudit(
        checked=Counter({"pending": 5, "approved": 2}),
        violating=Counter({"pending": 2, "approved": 1}),
        by_rule=Counter({"filename.extension_changed": 2, "path.reserved_folder": 1}),
    )

    @asynccontextmanager
    async def _session() -> AsyncIterator[_FakeSession]:
        yield session

    async def _audit(_session: Any) -> DestinationAudit:
        assert session.statements == ["SET TRANSACTION READ ONLY"], "the audit must read inside a READ ONLY transaction"
        return audit

    monkeypatch.setattr(cli, "async_session", _session)
    monkeypatch.setattr(cli, "audit_destinations", _audit)

    assert cli.main(["proposals", "audit-destinations"]) == 0

    assert session.rolled_back == 1
    assert session.committed == 0
    out = capsys.readouterr().out
    assert "checked: 7 live proposals (pending, approved, rejected, executing)" in out
    assert "violating: 3" in out
    assert "  status pending: 2 of 5" in out
    assert "  status rejected: 0 of 0" in out
    assert "  rule filename.extension_changed: 2" in out
    assert "  rule path.reserved_folder: 1" in out
    assert "READ ONLY: nothing was changed." in out
