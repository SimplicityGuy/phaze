"""phaze-8zf3w: the live-``process_file`` read refuses to guess on an unreadable broker.

A MISSING ``saq_jobs`` table (SQLSTATE 42P01) proves no broker job exists, so nothing is live; any other
broker error propagates, because treating it as "nothing is live" could hold a file whose local job is
running and analyse it twice. DB-free: the two branches are about how a driver error is classified.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
import uuid

import pytest
from sqlalchemy.exc import ProgrammingError

from phaze.services.reanalysis_backfill import _live_process_file_ids


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


class _Session:
    def __init__(self, sqlstate: str) -> None:
        self.sqlstate = sqlstate

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def scalars(self, _stmt: Any) -> Any:
        raise ProgrammingError("SELECT ...", {}, SimpleNamespace(sqlstate=self.sqlstate))


@pytest.mark.asyncio
async def test_a_missing_broker_table_means_nothing_is_live() -> None:
    assert await _live_process_file_ids(_Session("42P01"), [uuid.uuid4()]) == set()  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_any_other_broker_error_propagates() -> None:
    with pytest.raises(ProgrammingError):
        await _live_process_file_ids(_Session("42501"), [uuid.uuid4()])  # type: ignore[arg-type]
