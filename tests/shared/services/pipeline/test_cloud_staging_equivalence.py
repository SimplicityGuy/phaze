"""phaze-lkkk3: the drain's candidate statement, pinned row for row, and the CUE index it relies on.

The ~2 s statement in production's slow log is ``get_cloud_staging_candidates`` (``stage_cloud_window``, every
5 minutes). Its cost was the CUE test (``cue_linked_media_clause``), which detoasts an observation's JSONB
``payload`` on every evaluation. Migration 100 answers that test from a partial index instead, and the statement
itself is deliberately unchanged: the drain is staging an in-flight re-analysis sample whose ETAs depend on which
rows are candidates and in what order, so the fix must not move either.

Two guards:

* the shipped function, the statement spelled out here from the default clause builders (the form it had before
  phaze-lkkk3), and an independent Python oracle written from the predicate definitions all agree on the ordered
  output of every band, at several page sizes, through the keyset cursor, over one seeded matrix that crosses every
  input each predicate reads. A future rewrite for speed has to keep this green;
* ``cue_linked_media_clause``'s exact spelling is answerable from ``ix_provider_observations_cue``. A partial index is
  used only when the planner can prove the query implies its predicate, so a re-spelled CUE test would silently fall
  back to detoasting every payload, with every result still correct.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import itertools
from typing import TYPE_CHECKING
import uuid

import pytest
from sqlalchemy import literal, select, text, tuple_

from phaze.models.analysis import AnalysisResult
from phaze.models.cloud_job import CloudJob, CloudJobStatus
from phaze.models.file import FileRecord
from phaze.models.scheduling_ledger import SchedulingLedger
from phaze.models.stage_skip import StageSkip
from phaze.services.pipeline import CLOUD_BANDS, get_cloud_staging_candidates
from phaze.services.pipeline.common import cue_linked_media_clause
from phaze.services.stage_status import awaiting_candidate_clause, reanalysis_hold_clause
from tests.shared.services.pipeline.test_cue_first_ordering import _link


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.services.pipeline.cloud import CloudBand


_HOLD = datetime(2026, 7, 27, 3, 0, 0, tzinfo=UTC)
_BEFORE = _HOLD - timedelta(days=30)
_AFTER = _HOLD + timedelta(hours=2)

# (completed_at, failed_at) for the file's one analysis row, or None for no row. The CHECK constraint makes
# the two timestamps exclusive. ``== _HOLD`` is the boundary: ``>=`` supersedes, ``<`` marks a re-analysis.
_ANALYSIS_STATES: dict[str, tuple[datetime | None, datetime | None] | None] = {
    "none": None,
    "row_without_timestamps": (None, None),
    "completed_before": (_BEFORE, None),
    "completed_at_hold": (_HOLD, None),
    "completed_after": (_AFTER, None),
    "failed_before": (None, _BEFORE),
    "failed_at_hold": (None, _HOLD),
    "failed_after": (None, _AFTER),
}
_LINKS: dict[str, tuple[str, ...]] = {"none": (), "cue": ("cue",), "two_cues": ("cue", "cue"), "non_cue": ("nfo",), "cue_and_non_cue": ("cue", "nfo")}
_LEDGERS: dict[str, str | None] = {"none": None, "process_file": "process_file", "other_function": "extract_file_metadata"}
_SKIPS: dict[str, str | None] = {"none": None, "analyze": "analyze", "metadata": "metadata"}
_STATUSES = (CloudJobStatus.AWAITING.value, CloudJobStatus.SUBMITTED.value)


@dataclass(frozen=True)
class _Case:
    file: FileRecord
    status: str
    analysis: str
    link: str
    ledger: str
    skip: str


def _oracle_band(case: _Case) -> CloudBand | None:
    """The band the case belongs to, or None when it is not a candidate -- straight from the predicate definitions."""
    if case.status != CloudJobStatus.AWAITING.value:
        return None
    if _LEDGERS[case.ledger] == "process_file":  # in_flight(analyze)
        return None
    state = _ANALYSIS_STATES[case.analysis]
    completed, failed = state if state is not None else (None, None)
    superseded = _SKIPS[case.skip] == "analyze" or (completed is not None and completed >= _HOLD) or (failed is not None and failed >= _HOLD)
    if superseded:
        return None
    reanalysis = (completed is not None and completed < _HOLD) or (failed is not None and failed < _HOLD)
    return "cue" if "cue" in _LINKS[case.link] and not reanalysis else "rest"


def _combinations() -> list[tuple[str, str, str, str, str]]:
    """Every analysis state crossed with every link shape, and with every ledger and skip variant.

    The two band predicates read the analysis row and the links together, so those are crossed in full. The
    in-flight and skip predicates are crossed with every analysis state (the skip is a disjunct of the same
    superseded test) over a CUE and a non-CUE file. A non-awaiting status is crossed with enough of the rest to
    show it excludes. A full product of all five axes is 720 files and 3.5 minutes of seeding for no extra branch.
    """
    awaiting = CloudJobStatus.AWAITING.value
    combos = [(awaiting, a, link, "none", "none") for a, link in itertools.product(_ANALYSIS_STATES, _LINKS)]
    combos += [
        (awaiting, a, link, ledger, "none") for a, link, ledger in itertools.product(_ANALYSIS_STATES, ("none", "cue"), _LEDGERS) if ledger != "none"
    ]
    combos += [(awaiting, a, link, "none", skip) for a, link, skip in itertools.product(_ANALYSIS_STATES, ("none", "cue"), _SKIPS) if skip != "none"]
    combos += [
        (status, a, link, "none", "none") for status, a, link in itertools.product(_STATUSES[1:], ("none", "completed_before"), ("none", "cue"))
    ]
    return combos


async def _seed_matrix(session: AsyncSession) -> list[_Case]:
    """One file per combination. ``created_at`` repeats in runs of three, so the ``id`` tie-break is exercised."""
    combos = _combinations()
    cases: list[_Case] = []
    for n, (status, analysis, link, ledger, skip) in enumerate(combos):
        uid = uuid.uuid4()
        f = FileRecord(
            agent_id="test-fileserver",
            id=uid,
            sha256_hash=uid.hex,
            original_path=f"/music/{uid.hex}.flac",
            original_filename=f"{uid.hex}.flac",
            current_path=f"/music/{uid.hex}.flac",
            file_type="flac",
            file_size=1000,
            # Deliberately NOT in combination order, and in tied runs of three.
            created_at=_BEFORE - timedelta(days=60) + timedelta(seconds=(n * 7919 % len(combos)) // 3),
        )
        cases.append(_Case(f, status, analysis, link, ledger, skip))
    session.add_all([c.file for c in cases])
    await session.flush()
    # A file with no cloud_job at all is never a candidate, whatever else it carries.
    stray = FileRecord(
        agent_id="test-fileserver",
        id=uuid.uuid4(),
        sha256_hash=uuid.uuid4().hex,
        original_path="/music/stray.flac",
        original_filename="stray.flac",
        current_path="/music/stray.flac",
        file_type="flac",
        file_size=1000,
        created_at=_BEFORE - timedelta(days=90),
    )
    session.add(stray)
    await session.flush()
    await _link(session, stray, "cue")
    for n, c in enumerate(cases):
        session.add(
            CloudJob(id=uuid.uuid4(), file_id=c.file.id, status=c.status, attempts=0, created_at=_HOLD, updated_at=_HOLD + timedelta(minutes=n))
        )
        state = _ANALYSIS_STATES[c.analysis]
        if state is not None:
            session.add(AnalysisResult(file_id=c.file.id, analysis_completed_at=state[0], failed_at=state[1]))
        func_name = _LEDGERS[c.ledger]
        if func_name is not None:
            session.add(SchedulingLedger(key=f"{func_name}:{c.file.id}", function=func_name, routing="agent", payload={"file_id": str(c.file.id)}))
        stage = _SKIPS[c.skip]
        if stage is not None:
            session.add(StageSkip(file_id=c.file.id, stage=stage, reason="test"))
        for source_format in _LINKS[c.link]:
            await _link(session, c.file, source_format)
    await session.flush()
    return cases


async def _reference_page(
    session: AsyncSession, limit: int, *, band: CloudBand, after: tuple[datetime, uuid.UUID] | None
) -> list[tuple[FileRecord, datetime]]:
    """The candidate statement spelled out from the default correlated builders (the shipped form, kept by phaze-lkkk3)."""
    linked = cue_linked_media_clause() & ~reanalysis_hold_clause()
    stmt = (
        select(FileRecord, CloudJob.updated_at)
        .join(CloudJob, CloudJob.file_id == FileRecord.id)
        .where(awaiting_candidate_clause(), linked if band == "cue" else ~linked)
        .order_by(FileRecord.created_at.asc(), FileRecord.id.asc())
        .limit(limit)
        .with_for_update(of=CloudJob, skip_locked=True)
    )
    if after is not None:
        cursor = tuple_(literal(after[0], FileRecord.created_at.type), literal(after[1], FileRecord.id.type))
        stmt = stmt.where(tuple_(FileRecord.created_at, FileRecord.id) > cursor)
    return [(file, updated_at) for file, updated_at in (await session.execute(stmt)).all()]


async def _walk(fetch: object, session: AsyncSession, band: CloudBand, page: int) -> list[tuple[uuid.UUID, datetime]]:
    """Page a band to exhaustion through its keyset cursor, as the drain does."""
    out: list[tuple[uuid.UUID, datetime]] = []
    cursor: tuple[datetime, uuid.UUID] | None = None
    while rows := await fetch(session, page, band=band, after=cursor):  # type: ignore[operator]
        out.extend((f.id, updated_at) for f, updated_at in rows)
        cursor = (rows[-1][0].created_at, rows[-1][0].id)
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [1, 7, 10_000])
async def test_the_candidate_query_matches_the_reference_statement_and_the_oracle_row_for_row(session: AsyncSession, page: int) -> None:
    cases = await _seed_matrix(session)
    by_id = {c.file.id: c for c in cases}

    for band in CLOUD_BANDS:
        expected_ids = [c.file.id for c in sorted(cases, key=lambda c: (c.file.created_at, c.file.id)) if _oracle_band(c) == band]
        old = await _walk(_reference_page, session, band, page)
        new = await _walk(get_cloud_staging_candidates, session, band, page)

        assert new == old, f"{band}: the shipped query must return the same rows, clocks and order as the reference statement"
        assert [fid for fid, _ in new] == expected_ids, f"{band}: and both must equal the predicate definitions, in (created_at, id) order"

    # The matrix is only evidence if it reaches every branch: both bands non-trivial, a CUE-linked re-analysis in
    # the rest band, superseded and in-flight holds excluded, and a created_at tie inside a band.
    bands = {c.file.id: _oracle_band(c) for c in cases}
    assert sum(b == "cue" for b in bands.values()) >= 10
    assert sum(b == "rest" for b in bands.values()) >= 10
    assert any(b == "rest" and by_id[i].link == "cue" and by_id[i].analysis in {"completed_before", "failed_before"} for i, b in bands.items())
    assert any(b is None and by_id[i].status == "awaiting" and by_id[i].ledger == "process_file" for i, b in bands.items())
    assert any(
        b is None and by_id[i].status == "awaiting" and by_id[i].analysis == "completed_at_hold" and by_id[i].ledger == "none"
        for i, b in bands.items()
    )
    cue_times = [by_id[i].file.created_at for i, b in bands.items() if b == "cue"]
    assert len(cue_times) > len(set(cue_times)), "some CUE-band files share a created_at, so the id tie-break is exercised"


@pytest.mark.asyncio
async def test_the_cue_clause_is_answered_from_the_cue_index_without_reading_a_payload(session: AsyncSession) -> None:
    media = FileRecord(
        agent_id="test-fileserver",
        id=uuid.uuid4(),
        sha256_hash=uuid.uuid4().hex,
        original_path="/music/<track-01>.flac",
        original_filename="<track-01>.flac",
        current_path="/music/<track-01>.flac",
        file_type="flac",
        file_size=1000,
    )
    session.add(media)
    await session.flush()
    await _link(session, media, "cue")
    # Sequential and bitmap-heap reads are priced out, so the plan shows which index the CUE test CAN use: the partial
    # index only if its predicate is provably implied by the clause as spelled, otherwise the primary key plus a
    # ``payload`` filter (a detoast per row).
    await session.execute(text("SET LOCAL enable_seqscan = off"))
    await session.execute(text("SET LOCAL enable_bitmapscan = off"))
    stmt = select(FileRecord.id).where(FileRecord.id == media.id, cue_linked_media_clause())
    compiled = stmt.compile(dialect=session.bind.dialect, compile_kwargs={"literal_binds": True})
    plan = "\n".join((await session.execute(text(f"EXPLAIN {compiled}"))).scalars())

    assert "ix_provider_observations_cue" in plan, plan
    assert "source_format" not in plan, f"no node may still evaluate the payload test:\n{plan}"
    assert (await session.execute(stmt)).scalar_one() == media.id
