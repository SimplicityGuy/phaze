"""Tests for the `phaze backfill reenqueue-incomplete-analyses` management CLI (phaze-kj8dl).

Unit-level: the actual selection/routing behavior is exhaustively covered against a real
database in ``tests/analyze/services/pipeline/test_reanalysis_backfill.py``. This module tests
ONLY the thin argparse + print + exit-code wrapper in ``phaze.cli``, with the service layer and
I/O (``async_session`` / ``AgentTaskRouter``) stubbed out -- mirrors ``tests/agents/cli/
test_agents_add.py``'s split between DB-backed ``test_main_*`` cells and pure-function cells,
minus the DB dependency this module's wrapper does not need to prove.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
import uuid

import pytest

from phaze import cli
from phaze.services.reanalysis_backfill import ReanalysisOutcome


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def test_build_parser_accepts_backfill_reenqueue_incomplete_analyses() -> None:
    """``phaze backfill reenqueue-incomplete-analyses`` parses to the expected namespace."""
    parser = cli._build_parser()

    args = parser.parse_args(["backfill", "reenqueue-incomplete-analyses"])

    assert args.group == "backfill"
    assert args.backfill_command == "reenqueue-incomplete-analyses"


def test_build_parser_backfill_requires_a_subcommand() -> None:
    """A bare ``phaze backfill`` (no subcommand) is a usage error (``required=True`` subparsers)."""
    parser = cli._build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["backfill"])


@pytest.fixture
def _stub_io(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Stub ``async_session`` (a no-op async context manager) and ``AgentTaskRouter.close``.

    Returns the ``AsyncMock`` standing in for ``task_router.close()`` so a test can assert it was
    awaited exactly once (the ``try/finally`` cleanup contract), regardless of what the routed
    service call underneath does.
    """

    @asynccontextmanager
    async def _fake_async_session() -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr(cli, "async_session", _fake_async_session)

    close_mock = AsyncMock()
    fake_router = type("FakeRouter", (), {"close": close_mock})()
    monkeypatch.setattr(cli, "AgentTaskRouter", lambda **_kwargs: fake_router)
    return close_mock


@pytest.mark.asyncio
async def test_run_reenqueue_incomplete_analyses_prints_report_and_exits_zero_on_no_candidates(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], _stub_io: AsyncMock
) -> None:
    """Genuinely nothing to do: both diagnostic counts print, the outcome list is empty, exit 0."""
    monkeypatch.setattr(cli, "count_null_windows_columns_rows", AsyncMock(return_value=3))
    monkeypatch.setattr(cli, "count_applied_incomplete_analyses_rows", AsyncMock(return_value=2))
    monkeypatch.setattr(cli, "enqueue_incomplete_reanalysis", AsyncMock(return_value=[]))

    exit_code = await cli._run_reenqueue_incomplete_analyses()

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "3 legacy row(s) from before bounded-window analysis" in out
    assert "2 file(s) with incomplete prior coverage already executed/moved" in out
    assert "0 file(s) with incomplete prior analysis coverage routed" in out
    _stub_io.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_reenqueue_incomplete_analyses_prints_per_file_outcomes_and_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], _stub_io: AsyncMock
) -> None:
    """Per-file outcome lines print (via the ``on_outcome`` callback) and the tally is alphabetical."""
    monkeypatch.setattr(cli, "count_null_windows_columns_rows", AsyncMock(return_value=0))
    monkeypatch.setattr(cli, "count_applied_incomplete_analyses_rows", AsyncMock(return_value=0))

    queued_id, blocked_id = uuid.uuid4(), uuid.uuid4()
    outcomes = [
        ReanalysisOutcome(queued_id, "/music/a.mp3", "queued"),
        ReanalysisOutcome(blocked_id, "/music/b.mp3", "blocked"),
    ]

    async def _fake_enqueue(_session: Any, _app_state: Any, *, on_outcome: Any = None) -> list[ReanalysisOutcome]:
        for outcome in outcomes:
            if on_outcome is not None:
                on_outcome(outcome)
        return outcomes

    monkeypatch.setattr(cli, "enqueue_incomplete_reanalysis", _fake_enqueue)

    exit_code = await cli._run_reenqueue_incomplete_analyses()

    out = capsys.readouterr().out
    assert f"  {queued_id}  {'queued':<18}  /music/a.mp3" in out
    assert f"  {blocked_id}  {'blocked':<18}  /music/b.mp3" in out
    assert "2 file(s) with incomplete prior analysis coverage routed" in out
    assert "summary: blocked=1 queued=1" in out
    # At least one productive outcome (queued) -> success despite the blocked one.
    assert exit_code == 0


@pytest.mark.asyncio
async def test_run_reenqueue_incomplete_analyses_exits_nonzero_when_nothing_productive(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], _stub_io: AsyncMock
) -> None:
    """Candidates existed but every single one was ``no_active_agent`` -> nonzero exit (finding #7)."""
    monkeypatch.setattr(cli, "count_null_windows_columns_rows", AsyncMock(return_value=0))
    monkeypatch.setattr(cli, "count_applied_incomplete_analyses_rows", AsyncMock(return_value=0))
    stuck = [ReanalysisOutcome(uuid.uuid4(), "/music/a.mp3", "no_active_agent")]
    monkeypatch.setattr(cli, "enqueue_incomplete_reanalysis", AsyncMock(return_value=stuck))

    exit_code = await cli._run_reenqueue_incomplete_analyses()

    assert exit_code == 1
    assert "summary: no_active_agent=1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("args", "runner_name", "runner_kwargs"),
    [
        (["reenqueue-incomplete-analyses"], "_run_reenqueue_incomplete_analyses", {}),
        (["set-projection"], "_run_backfill_set_projection", {"silent_only": False}),
        (["recover-stranded-analyses", "--enqueue"], "_run_recover_stranded_analyses", {"enqueue": True}),
    ],
)
def test_main_backfill_dispatches_to_the_async_runner(
    monkeypatch: pytest.MonkeyPatch, args: list[str], runner_name: str, runner_kwargs: dict[str, bool]
) -> None:
    """Each backfill subcommand reaches its own runner with the operator's flags."""
    runner = AsyncMock(return_value=0)
    monkeypatch.setattr(cli, runner_name, runner)
    monkeypatch.setattr(cli, "configure_logging", lambda: None)

    assert cli.main(["backfill", *args]) == 0
    runner.assert_awaited_once_with(**runner_kwargs)


def test_main_backfill_propagates_nonzero_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_run_reenqueue_incomplete_analyses", AsyncMock(return_value=1))
    monkeypatch.setattr(cli, "configure_logging", lambda: None)

    assert cli.main(["backfill", "reenqueue-incomplete-analyses"]) == 1


def test_companion_import_dispatch_preserves_status_cursor_and_apply_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = AsyncMock(return_value=0)
    monkeypatch.setattr(cli, "run_companion_import", runner)
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    run_id, after = uuid.uuid4(), uuid.uuid4()

    assert (
        cli.main(
            ["backfill", "companion-import", "--agent", "test-fileserver", "--run", str(run_id), "--after", str(after), "--page-size", "7", "--apply"]
        )
        == 0
    )
    runner.assert_awaited_once_with(apply=True, agent_id="test-fileserver", run_id=run_id, page_size=7, after=after)


def test_stranded_recovery_requires_explicit_enqueue_flag() -> None:
    parser = cli._build_parser()

    assert parser.parse_args(["backfill", "recover-stranded-analyses"]).enqueue is False
    assert parser.parse_args(["backfill", "recover-stranded-analyses", "--enqueue"]).enqueue is True


@pytest.mark.asyncio
async def test_stranded_recovery_dry_run_only_counts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], _stub_io: AsyncMock
) -> None:
    keys = {"process_file:synthetic-1", "process_file:synthetic-2"}
    monkeypatch.setattr(cli, "select_stranded_analysis_keys", AsyncMock(return_value=keys))
    recover = AsyncMock()
    monkeypatch.setattr(cli, "recover_orphaned_work", recover)

    assert await cli._run_recover_stranded_analyses(enqueue=False) == 0
    assert capsys.readouterr().out == "2 stranded analysis file(s) selected\n"
    recover.assert_not_awaited()
    _stub_io.assert_not_awaited()


@pytest.mark.asyncio
async def test_stranded_recovery_enqueues_only_selected_keys(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], _stub_io: AsyncMock
) -> None:
    keys = {"process_file:synthetic-1", "process_file:synthetic-2"}
    monkeypatch.setattr(cli, "select_stranded_analysis_keys", AsyncMock(return_value=keys))
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(queue_url="unused", redis_url="unused"))
    recover = AsyncMock(return_value={"stages": {"process_file": {"reenqueued": 2, "skipped": 0, "errored": 0, "unreplayable": 0}}})
    monkeypatch.setattr(cli, "recover_orphaned_work", recover)

    assert await cli._run_recover_stranded_analyses(enqueue=True) == 0
    assert "summary: reenqueued=2 skipped=0 errored=0 unreplayable=0" in capsys.readouterr().out
    assert recover.await_args.kwargs == {"force": True, "only_keys": keys}
    _stub_io.assert_awaited_once()


# phaze-8zf3w: `phaze backfill reanalyze-completed` -- the wrapper only; behaviour is covered against real
# Postgres in tests/integration/test_completed_reanalysis.py.


def test_build_parser_reanalyze_completed_parses_cutoff_limit_and_repeatable_file_ids() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    args = cli._build_parser().parse_args(
        ["backfill", "reanalyze-completed", "--cutoff", "2026-12-01T00:00:00+00:00", "--limit", "12", "--file-id", str(a), "--file-id", str(b)]
    )
    assert args.backfill_command == "reanalyze-completed"
    assert args.cutoff.isoformat() == "2026-12-01T00:00:00+00:00"
    assert (args.limit, args.file_ids, args.apply) == (12, [a, b], False)


@pytest.mark.parametrize(
    "argv",
    [
        ["--cutoff", "2026-12-01T00:00:00"],  # naive
        ["--cutoff", "yesterday"],
        ["--cutoff", "2026-12-01T00:00:00+00:00", "--limit", "0"],
        ["--cutoff", "2026-12-01T00:00:00+00:00", "--limit", "x"],
        ["--cutoff", "2026-12-01T00:00:00+00:00", "--file-id", "not-a-uuid"],
        [],  # --cutoff (or --cancel) is required
        ["--cancel", "--cutoff", "2026-12-01T00:00:00+00:00"],  # one mode or the other
    ],
)
def test_build_parser_reanalyze_completed_refuses_bad_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(["backfill", "reanalyze-completed", *argv])


@pytest.mark.asyncio
async def test_reanalyze_completed_dry_run_prints_the_plan_in_a_read_only_transaction_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC, datetime

    statements: list[str] = []
    rolled_back: list[bool] = []

    class _Session:
        async def execute(self, stmt: Any) -> None:
            statements.append(str(stmt))

        async def rollback(self) -> None:
            rolled_back.append(True)

    @asynccontextmanager
    async def _fake_async_session() -> AsyncIterator[_Session]:
        yield _Session()

    plan = SimpleNamespace(lines=lambda: ["bucket A (...): 3 file(s) -- local=2 cloud=1", "bucket B (...): 0 file(s)"])
    planner = AsyncMock(return_value=plan)
    enqueuer = AsyncMock()
    monkeypatch.setattr(cli, "async_session", _fake_async_session)
    monkeypatch.setattr(cli, "plan_completed_reanalysis", planner)
    monkeypatch.setattr(cli, "enqueue_completed_reanalysis", enqueuer)
    cutoff = datetime(2026, 12, 1, tzinfo=UTC)

    assert await cli._run_reanalyze_completed(cutoff=cutoff, file_ids=None, limit=12, apply=False) == 0

    assert statements == ["SET TRANSACTION READ ONLY"]
    assert rolled_back == [True]
    planner.assert_awaited_once()
    assert planner.await_args.kwargs == {"cutoff": cutoff, "file_ids": None, "limit": 12, "stale_beat_grid": False, "since": None}
    enqueuer.assert_not_awaited()
    out = capsys.readouterr().out
    assert "bucket A (...): 3 file(s) -- local=2 cloud=1" in out
    assert "DRY RUN: nothing written" in out


@pytest.mark.asyncio
async def test_reanalyze_completed_apply_prints_each_outcome_and_a_bucketed_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], _stub_io: AsyncMock
) -> None:
    from datetime import UTC, datetime

    fid = uuid.uuid4()
    outcome = ReanalysisOutcome(fid, "/m/a.mp3", "queued", bucket="A")

    async def _enqueue(_session: Any, _state: Any, **kwargs: Any) -> tuple[Any, list[ReanalysisOutcome]]:
        kwargs["on_outcome"](outcome)
        return SimpleNamespace(lines=lambda: ["total: 1 file(s)"]), [outcome]

    monkeypatch.setattr(cli, "enqueue_completed_reanalysis", _enqueue)

    code = await cli._run_reanalyze_completed(cutoff=datetime(2026, 12, 1, tzinfo=UTC), file_ids=[fid], limit=None, apply=True)

    assert code == 0
    out = capsys.readouterr().out
    assert f"  {fid}  A  queued" in out
    assert "summary: A:queued=1" in out
    _stub_io.assert_awaited_once()  # the task router is closed


def test_main_dispatches_reanalyze_completed(monkeypatch: pytest.MonkeyPatch) -> None:
    """``phaze backfill reanalyze-completed`` reaches its runner with the parsed arguments and returns its exit code."""
    runner = AsyncMock(return_value=3)
    monkeypatch.setattr(cli, "_run_reanalyze_completed", runner)
    monkeypatch.setattr(cli, "configure_logging", lambda: None)

    assert cli.main(["backfill", "reanalyze-completed", "--cutoff", "2026-12-01T00:00:00+00:00", "--apply"]) == 3

    kwargs = runner.await_args.kwargs
    assert (kwargs["file_ids"], kwargs["limit"], kwargs["apply"]) == (None, None, True)
    assert kwargs["cutoff"].isoformat() == "2026-12-01T00:00:00+00:00"


# phaze-3wvoz: `reanalyze-completed --cancel` -- the dispatch only; behaviour is covered against real Postgres in
# tests/integration/test_reanalysis_cancel_and_priority.py.


@pytest.mark.parametrize(("extra", "apply"), [([], False), (["--apply"], True)])
def test_main_dispatches_cancel_as_a_dry_run_unless_applied(monkeypatch: pytest.MonkeyPatch, extra: list[str], apply: bool) -> None:
    cancel, producer = AsyncMock(return_value=3), AsyncMock()
    monkeypatch.setattr(cli, "_run_cancel_reanalysis", cancel)
    monkeypatch.setattr(cli, "_run_reanalyze_completed", producer)
    monkeypatch.setattr(cli, "configure_logging", lambda: None)

    assert cli.main(["backfill", "reanalyze-completed", "--cancel", *extra]) == 3

    cancel.assert_awaited_once_with(apply=apply)
    producer.assert_not_awaited()


@pytest.mark.parametrize("restriction", [["--limit", "5"], ["--file-id", "00000000-0000-0000-0000-000000000001"]])
def test_main_refuses_a_restricted_cancel_instead_of_ignoring_the_restriction(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], restriction: list[str]
) -> None:
    cancel = AsyncMock()
    monkeypatch.setattr(cli, "_run_cancel_reanalysis", cancel)
    monkeypatch.setattr(cli, "configure_logging", lambda: None)

    assert cli.main(["backfill", "reanalyze-completed", "--cancel", "--apply", *restriction]) == 2

    cancel.assert_not_awaited()
    assert "--limit, --file-id, --stale-beat-grid and --since do not apply" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_cancel_dry_run_opens_a_read_only_transaction_and_rolls_back(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    events: list[str] = []

    class _Session:
        async def execute(self, stmt: Any) -> None:
            events.append(str(stmt))

        async def rollback(self) -> None:
            events.append("rollback")

    @asynccontextmanager
    async def _fake_async_session() -> AsyncIterator[_Session]:
        yield _Session()

    apply = AsyncMock()
    monkeypatch.setattr(cli, "async_session", _fake_async_session)
    monkeypatch.setattr(cli, "plan_reanalysis_cancel", AsyncMock(return_value=SimpleNamespace(lines=lambda: ["to remove: x"])))
    monkeypatch.setattr(cli, "cancel_completed_reanalysis", apply)

    assert await cli._run_cancel_reanalysis(apply=False) == 0

    assert events == ["SET TRANSACTION READ ONLY", "rollback"]
    apply.assert_not_awaited()
    assert "DRY RUN: nothing written" in capsys.readouterr().out


# phaze-zy3jk: --stale-beat-grid / --since -- argument handling only; selection is covered against real Postgres.


def test_build_parser_reanalyze_completed_parses_stale_beat_grid_and_since() -> None:
    args = cli._build_parser().parse_args(
        ["backfill", "reanalyze-completed", "--cutoff", "2026-12-15T02:05:00+00:00", "--stale-beat-grid", "--since", "2026-12-02T00:00:00+00:00"]
    )
    assert args.stale_beat_grid is True
    assert args.since == datetime(2026, 12, 2, tzinfo=UTC)
    plain = cli._build_parser().parse_args(["backfill", "reanalyze-completed", "--cutoff", "2026-12-15T02:05:00+00:00"])
    assert plain.stale_beat_grid is False and plain.since is None


@pytest.mark.parametrize(
    "argv",
    [
        ["--cutoff", "2026-12-15T02:05:00+00:00", "--since", "2026-12-02T00:00:00+00:00"],
        ["--cancel", "--stale-beat-grid"],
        ["--cancel", "--since", "2026-12-02T00:00:00+00:00"],
    ],
)
def test_main_refuses_since_without_stale_beat_grid_and_selector_flags_with_cancel(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["backfill", "reanalyze-completed", *argv]) == 2
    assert "error:" in capsys.readouterr().err


def test_main_forwards_stale_beat_grid_and_since(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    async def runner(**kwargs: object) -> int:
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(cli, "_run_reanalyze_completed", runner)
    assert cli.main(["backfill", "reanalyze-completed", "--cutoff", "2026-12-15T02:05:00+00:00", "--stale-beat-grid"]) == 0
    assert seen["stale_beat_grid"] is True and seen["since"] is None
