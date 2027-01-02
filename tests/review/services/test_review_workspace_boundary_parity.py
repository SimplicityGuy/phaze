"""Differential ruler for the review workspace boundary extraction.

The baseline module is the exact ``review.py`` blob at this bead's starting revision.  Each
capability reads the same seeded database state through the baseline and live modules, so moving
queries or row construction behind a facade cannot change row shapes, warning copy, ordering,
pagination, bounded-page honesty, or degrade behavior.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from phaze.models.proposal import ProposalStatus
from phaze.services import review
from tests._approved_content import approved_content_of_row
from tests.review.capabilities.tag_write.test_degrade import _seed_applied_tagwrite_file
from tests.review.services.test_review_refactor_parity import _load_old_review_module


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.file import FileRecord
    from phaze.models.proposal import RenameProposal


_BOUNDARY_BASE_SHA = "74a647b5e161a6f70c8d66e2b713d1d988196574"


@pytest.fixture(scope="module")
def baseline_review() -> Any:
    return _load_old_review_module(_BOUNDARY_BASE_SHA)


@pytest.mark.asyncio
async def test_changes_workspace_preserves_rows_warning_copy_order_and_pagination(
    session: AsyncSession,
    baseline_review: Any,
    seed_pending_proposal: Callable[..., Awaitable[RenameProposal]],
) -> None:
    absent = await seed_pending_proposal(None, original_filename="boundary-absent.mp3")
    absent.proposed_path = None
    absent.reason = "Operator-visible reason."
    low = await seed_pending_proposal(0.4, original_filename="boundary-low.mp3")
    approved = await seed_pending_proposal(0.99, original_filename="boundary-approved.mp3")
    approved.status = ProposalStatus.APPROVED.value
    approved.approved_sha256 = approved_content_of_row()
    await session.commit()

    expected = await baseline_review.get_changes_review_page(session, status="not-a-status", page=99, page_size=1)
    actual = await review.get_changes_review_page(session, status="not-a-status", page=99, page_size=1)

    # phaze-vecbf: the additive violations channel is empty for these valid destinations.
    assert all(row["violations"] == [] for row in actual.rows)
    # phaze-lolyg: no seeded file is set aside, so the additive set-aside note is None on every row.
    assert all(row["set_aside"] is None for row in actual.rows)
    # phaze-gj5rw: no seeded row has an attempt on record, so the additive attempt keys are None on every row.
    assert all((row["last_failure"], row["moved_to"], row["attempt_notice"], row["move_edit"]) == (None,) * 4 for row in actual.rows)
    # phaze-ys1oo: no seeded row was sent back by Execute, so the additive sent-back note is None on every row.
    assert all(row["sent_back_note"] is None for row in actual.rows)
    original_rows = [
        {
            key: value
            for key, value in row.items()
            if key
            not in {
                "violations",
                "set_aside",
                "reason",
                "extension_change",
                "destination_display",
                "scan_root",
                "last_failure",  # phaze-gj5rw: the attempt keys, asserted None above
                "moved_to",
                "attempt_notice",
                "move_edit",
                "current_folder",  # phaze-jep00: the folder line and the facts phaze read, both additive
                "evidence",
                "sent_back_note",  # phaze-ys1oo: asserted None above
            }
        }
        for row in actual.rows
    ]
    # phaze-mt925: the baseline's Approved was approved + executing + executed; those are now two terms.
    assert actual.stats is not None and expected.stats is not None
    assert (actual.stats.all, actual.stats.needs_review, actual.stats.approved + actual.stats.executed) == tuple(expected.stats)[:3]
    assert (actual.stats.blocked, actual.stats.rejected) == tuple(expected.stats)[3:]
    # phaze-lolyg: the stats' set_aside field is additive and zero here (no seeded copy is set aside).
    assert actual.stats.set_aside == 0, actual.stats
    # phaze-jep00: the rows' warning sentences had no reader left (the row shows confidence and "(same folder)" itself).
    expected_rows = [{key: value for key, value in row.items() if key != "warnings"} for row in expected.rows]
    assert actual._replace(rows=original_rows, stats=None) == expected._replace(rows=expected_rows, stats=None)
    assert actual.pagination.page == 2
    assert actual.rows[0]["id"] == low.id
    absent_page = await review.get_changes_review_page(session, status="needs_review", page=1, page_size=1)
    assert absent_page.rows[0]["id"] == absent.id
    # phaze-5xnfk: the reason is its own field ("Why"), never a warning.
    assert "warnings" not in absent_page.rows[0] and "other_warnings" not in absent_page.rows[0]
    assert absent_page.rows[0]["reason"] == "Operator-visible reason."


@pytest.mark.asyncio
async def test_tagwrite_workspace_preserves_complete_page_shape(session: AsyncSession, baseline_review: Any) -> None:
    await _seed_applied_tagwrite_file(session)

    expected = await baseline_review.get_tagwrite_review_page(session)
    actual = await review.get_tagwrite_review_page(session)

    assert actual == expected
    assert actual.partial is False


@pytest.mark.asyncio
async def test_dedupe_workspace_preserves_pagination_and_order(
    session: AsyncSession,
    baseline_review: Any,
    seed_duplicate_group: Callable[..., Awaitable[list[FileRecord]]],
) -> None:
    for _ in range(3):
        await seed_duplicate_group(count=2)

    expected = await baseline_review.get_dedupe_groups(session, limit=1, offset=1)
    actual = await review.get_dedupe_groups(session, limit=1, offset=1)
    # phaze-6ak0q: ``strictly_better`` is a KEY the pinned snapshot cannot carry (the badge's tie-vs-win
    # state is new, additive, and recorded on that bead). Assert the new side carries it, then strip it
    # so the raw ``==`` keeps its teeth on every other key.
    assert all("strictly_better" in group for group in actual)
    actual = [{k: v for k, v in group.items() if k != "strictly_better"} for group in actual]
    # phaze-8p487: each file's ``current_path`` is likewise a new, additive key (the confirm step lists every
    # copy by it). Assert it is present, then strip it too.
    assert all("current_path" in file for group in actual for file in group["files"])
    actual = [{**group, "files": [{k: v for k, v in file.items() if k != "current_path"} for file in group["files"]]} for group in actual]
    # phaze-hkbaq: ``tags_read`` is the same kind of additive key (Duplicates says "tags not read yet" only when no metadata row was read).
    # These files have no metadata row, so the right value is False on every file; assert that, then strip it.
    assert all(file["tags_read"] is False for group in actual for file in group["files"])
    actual = [{**group, "files": [{k: v for k, v in file.items() if k != "tags_read"} for file in group["files"]]} for group in actual]

    assert actual == expected
    assert len(actual) == 1


class _FailingNested:
    async def __aenter__(self) -> None:
        raise RuntimeError("synthetic read failure")

    async def __aexit__(self, *_args: object) -> None:
        return None


class _TransactionProbe:
    def __init__(self) -> None:
        self.begin_nested_calls = 0

    def begin_nested(self) -> _FailingNested:
        self.begin_nested_calls += 1
        return _FailingNested()


_DEGRADE_RESULT_CHANGED_SINCE_BASELINE: dict[str, object] = {"get_dedupe_groups": None, "get_cue_review_cards": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reader", "kwargs"),
    [
        ("get_changes_review_page", {"status": "all", "page": 1, "page_size": 25}),
        ("get_pending_proposal_rows", {}),
        ("get_proposal_workspace_page", {"status": "all", "search": "", "page": 1, "page_size": 25}),
        ("get_tagwrite_review_page", {}),
        ("get_dedupe_groups", {}),
        ("count_cue_review_candidates", {}),
        ("get_cue_review_cards", {}),
    ],
)
async def test_each_workspace_preserves_nested_transaction_ownership_and_degrade_result(
    baseline_review: Any,
    reader: str,
    kwargs: dict[str, object],
) -> None:
    expected_probe = _TransactionProbe()
    actual_probe = _TransactionProbe()

    expected = await getattr(baseline_review, reader)(expected_probe, **kwargs)
    actual = await getattr(review, reader)(actual_probe, **kwargs)

    if reader == "get_changes_review_page":
        # phaze-3n885 changed this on purpose: a failed read's counts are unknown (None, shown as a dash), not zeros.
        assert tuple(expected.stats) == (0, 0, 0, 0, 0)  # the baseline reads zeros in its five-field stats
        expected = expected._replace(stats=None)
    if reader == "get_tagwrite_review_page":
        # phaze-3n885: likewise the tag queue -- unknown, never an empty queue counted as "0 tag decisions".
        assert expected == review.TagwriteReviewPage(rows=[], partial=False)
        expected = None

    if reader in _DEGRADE_RESULT_CHANGED_SINCE_BASELINE:
        # phaze-c38fj changed these two on purpose: a failed read is unknown (None, shown as a dash),
        # not an empty list the workspace showed as "nothing here". The transaction shape is unchanged.
        assert expected == []
        expected = _DEGRADE_RESULT_CHANGED_SINCE_BASELINE[reader]
    if reader == "get_changes_review_page":
        # phaze-3n885: a failed read's stats are None on the new side too, so phaze-lolyg's additive set_aside has nothing to strip.
        assert actual.stats is None
    assert actual == expected
    assert expected_probe.begin_nested_calls == actual_probe.begin_nested_calls == 1
