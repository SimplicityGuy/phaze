"""phaze-8p1uq: data seeding for the real-browser suite.

Why this module exists
======================

``phaze-tzy6s.14`` built the harness -- uvicorn, migrations, Chromium -- and left the database
empty. ``conftest.py`` DROPs and CREATEs the browser database at session start and the app migrates
it on boot, so every workspace rendered its empty state and nothing else. That is not a gap in the
tests, it is a gap in what the tests can *reach*: proposal approval, a real execute dispatch, scan
management, duplicate resolution and every OOB/SSE path are structurally unreachable from an empty
corpus. Four of the five fragile flows this bead named were uncovered for exactly that reason.

The seeding contract
====================

Seeding writes through **the application's own SQLAlchemy models**, over a connection this test
process owns, to the SAME database the live uvicorn is serving. It deliberately does not go through
the HTTP API: the API is the thing under test, and half the states worth covering (a FAILED scan
batch carrying an ``error_message``, a proposal already APPROVED, a file whose only marker is an
EXECUTED proposal) have no operator-reachable route that produces them on demand.

Two consequences follow and both are load-bearing:

* **The app must not be holding a stale read.** It won't -- every request opens its own session and
  the app runs ``READ COMMITTED``, so a committed row is visible to the next request. But nothing
  here may be seeded *after* the page that reads it has already rendered; seed first, navigate
  second. Tests that need a mid-flight change (the live-refresh state) seed and then wait for the
  shell's own 5s poll to pick it up, which is the real refresh path rather than a reload.
* **Every seeder commits.** A held-open transaction would be invisible to the app and the test
  would fail as though the feature were broken.

Isolation
=========

:func:`reset` truncates every application table before each test. It is the whole isolation story
for this suite -- there is no per-test transaction to roll back, because the writes have to be
visible to a different process. ``alembic_version`` and SAQ's own tables are excluded: dropping the
former would make the app think it is unmigrated, and the latter is queue state the app's lifespan
owns.

No private archive identifiers
==============================

Every path, filename and hash below is synthetic and follows the ``docs/spikes`` placeholder
vocabulary (``<set-NN>``, ``<track-NN>``, ``<archive-mount>``). Nothing here was copied from, or
derived from, a real archive. Keep it that way: a browser test that needs "a realistic filename"
needs an *invented* realistic filename.

The single seeding surface (phaze-jimgu)
=========================================

``tests/browser/_seed.py`` (from ``phaze-fk1ww``) landed in the same PR as this module (from
``phaze-8p1uq``) without either bead seeing the other's work, so the suite briefly had two
independent definitions of "a populated database". ``phaze-jimgu`` folded ``_seed.py`` in here:
:func:`reset_dsn` and :func:`seed_populated` are that module's two entry points, moved onto this
module's engine/session plumbing (:func:`sessionmaker_for`) and its full-catalogue :func:`reset`
instead of the narrower ``TRUNCATE files, agents, tracklists CASCADE`` the old module ran by hand.
That widening is deliberate and safe: every table the old cascade could not reach (because nothing
FK's up to ``files``/``agents``/``tracklists``) is a table :func:`seed_populated` never wrote to
either, so the wider reset changes no test's observable state, only its robustness -- it also picks
up the deadlock retry that only the ``Seeder`` path had before.

Both surviving entry points keep their original shapes deliberately:

* :class:`Seeder` builds ONE row (or a small deliberately-linked handful) per call, for tests that
  assert a specific state -- an APPROVED proposal, a FAILED scan, an unresolved duplicate group.
  It is bound to a session this test process already holds open (see the ``seed`` fixture in
  ``conftest.py``).
* :func:`seed_populated` builds rows behind EVERY rail destination at once, for tests that walk the
  whole shell (the responsive/theme/state matrix, the wide-table keyboard check) and need something
  in every workspace rather than one behaviour under test. It takes a raw DSN rather than a session
  because its callers seed *between page navigations* against the live app's database from outside
  any fixture-held session, and it is not rebuilt on top of ``Seeder`` because it needs models
  (``TracklistVersion``, ``TracklistTrack``) ``Seeder`` has no factories for -- states no
  single-behaviour test in this suite currently needs one row at a time.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from phaze.enums.execution import ExecutionStatus
from phaze.models.agent import Agent
from phaze.models.analysis import AnalysisBeatGrid, AnalysisResult, AnalysisSubwindow, AnalysisWindow
from phaze.models.companion_junk_review import CompanionJunkReview
from phaze.models.dedup_resolution import DedupResolution
from phaze.models.execution import ExecutionLog
from phaze.models.file import FileRecord
from phaze.models.metadata import FileMetadata
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.models.scan_batch import ScanBatch, ScanStatus
from phaze.models.set_profile import SetProfile
from phaze.models.tracklist import Tracklist, TracklistTrack, TracklistVersion
from phaze.services.agent_capabilities import EXECUTE_CLAIM_CAPABILITY
from phaze.services.analysis_windows import iter_subwindows
from phaze.services.beat_grid import stored_beat_grid
from phaze.services.set_projection import MOOD_ORDER, build_profile
from tests._approved_content import approved_content
from tests._execute_capability import execute_capable_status


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession


# The archive mount every seeded path hangs off. A PLACEHOLDER, per CLAUDE.md's conventions -- it is
# not where anybody's music actually lives and must never be replaced with a path that is.
ARCHIVE_MOUNT = "/archive-mount"

# The agent every seeded file belongs to unless a test says otherwise. A single default keeps
# execute-dispatch grouping (which groups by ``FileRecord.agent_id``) predictable: one agent means
# one group, which is what a golden-path assertion wants to be able to count.
DEFAULT_AGENT_ID = "browser-fileserver"

# Tables the app owns but this module must not touch. ``alembic_version`` is the app's own record of
# a successful migration -- truncating it makes the next boot believe the schema is unbuilt. The SAQ
# tables are queue state owned by the lifespan of the *running* server, not by any test.
_PRESERVED_TABLES = frozenset({"alembic_version", "saq_jobs", "saq_versions", "saq_stats"})


def _sha256() -> str:
    """A unique, syntactically valid 64-hex-char digest.

    Synthetic by construction: it is two UUID4 hexes concatenated, never a digest of real content.
    Content digests taken from live data are on CLAUDE.md's never-commit list, and a *derived*
    identifier is exactly the shape that gets committed by accident.
    """
    return uuid.uuid4().hex + uuid.uuid4().hex


# phaze-x1qr3.10: the two synthetic projection curves ``analysis_windows(projected=True)`` writes.
# Both are shaped so the thing under test is UNAMBIGUOUS: the energy curve has one interior
# maximum, so the resting peak is a real argmax and not a boundary an off-by-one would also land
# on; the mood scores put a different mood on top in the first half than in the second, so an
# inspection that never updated the mood would still be wrong somewhere in the file.


def _synthetic_energy(index: int, count: int) -> float:
    """A single-humped 0..1 energy curve whose maximum is unique and strictly interior.

    Deliberately ASYMMETRIC: a tent centred on the middle ties on an even window count, and
    ``energy_peak`` resolves ties to the earliest window -- so a test written against a tie
    would pass whether or not the argmax was computed at all.
    """
    if count <= 1:
        return 0.5
    peak_index = min(count - 2, round(count * 0.6)) if count >= 3 else 0
    spread = max(peak_index, count - 1 - peak_index) or 1
    return round(0.2 + 0.7 * (1.0 - abs(index - peak_index) / spread), 4)


def _synthetic_mood_scores(index: int) -> dict[str, float]:
    """A full 11-name score dict whose ARGMAX flips halfway through the file."""
    scores = dict.fromkeys(MOOD_ORDER, 0.1)
    scores["mood_happy" if index % 2 == 0 else "mood_relaxed"] = 0.8
    return scores


def _subwindow_rows(file_id: uuid.UUID, coarse_count: int, coarse_window_sec: float, *, projected: bool) -> list[AnalysisSubwindow]:
    """One ``analysis_subwindow`` row per 15 s slice of every coarse window (phaze-jvo7i).

    Mood is positional in ``MOOD_ORDER``, as the writer stores it, and is the coarse window's own synthetic
    vector, so the sub-window river and the coarse river agree on which mood dominates each window.
    """
    rows: list[AnalysisSubwindow] = []
    for coarse_index in range(coarse_count):
        scores = _synthetic_mood_scores(coarse_index)
        vector = [scores[name] for name in MOOD_ORDER]
        for sub_index, start, end in iter_subwindows(coarse_index * coarse_window_sec, (coarse_index + 1) * coarse_window_sec):
            null_slice = (coarse_index == 1 and sub_index == 0) or not projected
            rows.append(
                AnalysisSubwindow(
                    file_id=file_id,
                    window_index=coarse_index,
                    sub_index=sub_index,
                    start_sec=start,
                    end_sec=end,
                    mood_scores=None if null_slice else vector,
                )
            )
    return rows


def _beat_grid_row(file_id: uuid.UUID, total_sec: float) -> AnalysisBeatGrid:
    """A 120 BPM grid over the file with the middle tenth recorded as a gap and no beats inside it."""
    gap_start, gap_end = round(total_sec * 0.5, 3), round(total_sec * 0.6, 3)
    beats: list[float] = []
    beat = 0.5
    while beat < total_sec:
        if not gap_start <= beat < gap_end:
            beats.append(beat)
        beat += 0.5
    stored = stored_beat_grid(beats)
    return AnalysisBeatGrid(file_id=file_id, beats=stored, beat_count=len(stored), gaps=[[gap_start, gap_end]])


_RESET_DEADLOCK_RETRIES = 4


def _is_deadlock(exc: BaseException) -> bool:
    """True for Postgres SQLSTATE 40P01 (deadlock_detected), whatever driver wrapped it."""
    codes = {getattr(e, "sqlstate", None) or getattr(getattr(e, "orig", None), "sqlstate", None) for e in (exc, exc.__cause__)}
    return "40P01" in codes or "deadlock detected" in str(exc).lower()


async def reset(session: AsyncSession) -> None:
    """TRUNCATE every application table so each test starts from the empty state the app booted on.

    ``CASCADE`` is required rather than tidy: ``files`` is referenced by nine tables and
    ``scan_batches``/``agents`` sit upstream of it, so a per-table DELETE would need a topological
    order that changes every time a model is added. One TRUNCATE of the whole set, computed from the
    live catalogue, cannot drift out of date with the schema.

    The table list is read from ``information_schema`` rather than from ``Base.metadata`` on
    purpose. The authority on what exists in this database is the database -- a model this test
    process happens not to import would be silently left populated, and cross-test bleed through a
    table nobody remembered is precisely the failure this function exists to prevent.
    """
    result = await session.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"),
    )
    existing = {name for (name,) in result.all()}
    tables = sorted(existing - _PRESERVED_TABLES)
    if not tables:
        return
    # Interpolated rather than bound because identifiers cannot be parameters in SQL. Safe: every
    # name came from pg_tables on this connection a statement ago, not from any caller input.
    quoted = ", ".join(f'public."{name}"' for name in tables)

    # Retried on deadlock, which is EXPECTED here rather than exceptional. TRUNCATE takes an
    # AccessExclusiveLock on every table at once, while the live app under test is concurrently
    # holding AccessShareLock on some of them -- the shell runs a 5s stats poll and keeps SSE
    # streams open, so it is never quiescent. Postgres resolves the resulting lock cycle by killing
    # one side, and which side it picks is arbitrary:
    #
    #   DeadlockDetectedError: Process A waits for AccessExclusiveLock ... blocked by process B;
    #   Process B waits for AccessShareLock ... blocked by process A.
    #
    # Observed once in 124 browser tests, on one parametrized cell -- i.e. a flake that reports as
    # a setup ERROR on an unrelated test and reads as that test being broken. Retrying is correct
    # rather than a paper-over: the truncate is idempotent, the loser of the deadlock has already
    # been rolled back by the server, and the only alternative (quiescing the app first) would mean
    # not testing it live.
    for attempt in range(_RESET_DEADLOCK_RETRIES):
        try:
            await session.execute(text(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE"))
            if "saq_jobs" in existing:
                # The SAQ TABLES stay (the server owns their schema), but the JOBS are test state: a
                # job one test enqueued (Extract All) otherwise survives every later reset, so the
                # Metadata stage reads as busy -- Extract disabled, the "no queued or active jobs"
                # note absent -- for every test after it. Delete rows, never the table.
                await session.execute(text("DELETE FROM saq_jobs"))
            await session.commit()
            return
        except DBAPIError as exc:
            await session.rollback()
            if not _is_deadlock(exc) or attempt == _RESET_DEADLOCK_RETRIES - 1:
                raise
            await asyncio.sleep(0.25 * (attempt + 1))


@dataclass
class Seeder:
    """Model-level factories for the browser suite, bound to one session on the browser database.

    Every method commits before returning. See the module docstring for why that is not optional.
    """

    session: AsyncSession
    heartbeat: ExecuteHeartbeat | None = None
    _agents: set[str] = field(default_factory=set)

    # --- agents ---------------------------------------------------------------------------

    async def agent(
        self,
        agent_id: str = DEFAULT_AGENT_ID,
        *,
        name: str | None = None,
        scan_roots: Sequence[str] | None = None,
        revoked: bool = False,
    ) -> Agent:
        """Insert (or return) one registered agent.

        Idempotent within a test: ``file()`` calls this implicitly, so a test that also wants to
        name the agent explicitly does not have to order the two calls carefully.
        """
        if agent_id in self._agents:
            existing = await self.session.get(Agent, agent_id)
            if existing is not None:
                return existing
        status = execute_capable_status()
        record = Agent(
            id=agent_id,
            name=name or agent_id,
            kind="fileserver",
            scan_roots=list(scan_roots) if scan_roots is not None else [f"{ARCHIVE_MOUNT}/incoming"],
            last_seen_at=datetime.now(UTC),
            revoked_at=datetime.now(UTC) if revoked else None,
            # phaze-xxmru: a seeded agent reports the pre-move claim check, so Execute sends it work.
            last_status=status,
        )
        self.session.add(record)
        await self.session.commit()
        self._agents.add(agent_id)
        if self.heartbeat is not None and not revoked:
            self.heartbeat.keep(agent_id, status)
        return record

    # --- files ----------------------------------------------------------------------------

    async def file(
        self,
        *,
        filename: str = "<set-01>.mp3",
        agent_id: str = DEFAULT_AGENT_ID,
        sha256: str | None = None,
        file_type: str = "mp3",
        file_size: int = 8_388_608,
        subdirectory: str | None = None,
    ) -> FileRecord:
        """Insert one file record, creating its agent if needed.

        ``subdirectory`` defaults to a fresh UUID segment so the ``(agent_id, original_path)``
        unique index never collides across calls that share a filename -- which duplicate-group
        seeding does by design.
        """
        await self.agent(agent_id)
        segment = subdirectory if subdirectory is not None else uuid.uuid4().hex[:12]
        record = FileRecord(
            id=uuid.uuid4(),
            agent_id=agent_id,
            sha256_hash=sha256 or _sha256(),
            original_path=f"{ARCHIVE_MOUNT}/incoming/{segment}/{filename}",
            original_filename=filename,
            current_path=f"{ARCHIVE_MOUNT}/incoming/{segment}/{filename}",
            file_type=file_type,
            file_size=file_size,
        )
        self.session.add(record)
        await self.session.commit()
        await self.session.refresh(record)
        return record

    async def metadata(
        self,
        file: FileRecord,
        *,
        artist: str | None = "Example Artist",
        title: str | None = "Example Title",
        album: str | None = None,
        year: int | None = None,
        genre: str | None = None,
        track_number: int | None = None,
        duration: float | None = 2_400.0,
        bitrate: int | None = 320_000,
    ) -> FileMetadata:
        """Attach tag metadata to a file (the dedupe ranking's bitrate/tag-completeness input)."""
        record = FileMetadata(
            id=uuid.uuid4(),
            file_id=file.id,
            artist=artist,
            title=title,
            album=album,
            year=year,
            genre=genre,
            track_number=track_number,
            duration=duration,
            bitrate=bitrate,
        )
        self.session.add(record)
        await self.session.commit()
        return record

    async def analysis_windows(
        self,
        file: FileRecord,
        *,
        fine_count: int = 24,
        coarse_count: int = 6,
        fine_window_sec: float = 30.0,
        projected: bool = False,
        grids: bool = True,
    ) -> list[AnalysisWindow]:
        """Attach exhaustive synthetic fine/coarse windows for timeline browser journeys.

        ``projected`` (``phaze-x1qr3.10``) additionally fills the two remaining PROJECTION
        columns ``phaze-x1qr3.1`` added -- ``energy`` and ``mood_scores`` on the coarse windows.
        ``camelot`` is NOT one of these any more: since migration 066 (phaze-6r3eh) it is a
        read-time property of ``musical_key``, so every fine window below carries its Camelot
        code regardless of ``projected`` -- there is no "analysed but not yet projected" state
        for it left to simulate. It is opt-in and defaults OFF on purpose: the existing journeys
        assert against a file with no energy anywhere, which is the state in which the timeline
        has no peak to rest on, and turning that on for everyone would quietly move where those
        tests start.

        The energy curve rises to a single interior maximum and falls, so the peak is a real
        argmax rather than the first or last window -- an off-by-one in the resting state would
        otherwise land on a boundary and still look right.
        """
        total_sec = fine_count * fine_window_sec
        result = AnalysisResult(
            id=uuid.uuid4(),
            file_id=file.id,
            bpm=128.0,
            musical_key="Am",
            mood="focused",
            dominant_style="electronic",
            fine_windows_analyzed=fine_count,
            fine_windows_total=fine_count,
            coarse_windows_analyzed=coarse_count,
            coarse_windows_total=coarse_count,
            analysis_completed_at=datetime.now(UTC),
        )
        windows = [
            AnalysisWindow(
                id=uuid.uuid4(),
                file_id=file.id,
                tier="fine",
                window_index=index,
                start_sec=index * fine_window_sec,
                end_sec=(index + 1) * fine_window_sec,
                bpm=126.0 + (index % 5),
                # Two Camelot runs, so the harmonic wheel draws two nodes and one edge and the
                # inspection ring has somewhere to move BETWEEN. "A minor" reads as 8A, "C major"
                # as 8B, its major partner -- an adjacent move on the wheel, which is the common
                # case. `camelot` is a read-time property of `musical_key` since migration 066
                # (phaze-6r3eh), so the split lives on the key directly now.
                musical_key="A minor" if index < fine_count / 2 else "C major",
            )
            for index in range(fine_count)
        ]
        coarse_window_sec = total_sec / coarse_count
        windows.extend(
            AnalysisWindow(
                id=uuid.uuid4(),
                file_id=file.id,
                tier="coarse",
                window_index=index,
                start_sec=index * coarse_window_sec,
                end_sec=(index + 1) * coarse_window_sec,
                mood="focused" if index % 2 == 0 else "energetic",
                style="electronic",
                energy=_synthetic_energy(index, coarse_count) if projected else None,
                mood_scores=_synthetic_mood_scores(index) if projected else None,
            )
            for index in range(coarse_count)
        )
        rows: list[object] = [result, *windows]
        if grids:
            # phaze-jvo7i: the sub-window slices and the beat grid the timeline draws from. Mood is written on
            # every slice only when ``projected``; otherwise every slice is NULL and the river falls back to the
            # coarse one, as on an unprojected file. Slice 0 of coarse window 1 is NULL in both cases: the one
            # recorded gap in the river. The grid has one recorded silent span over the middle tenth of the file.
            rows.extend(_subwindow_rows(file.id, coarse_count, coarse_window_sec, projected=projected))
            rows.append(_beat_grid_row(file.id, total_sec))
        self.session.add_all(rows)
        await self.session.commit()
        return windows

    async def set_profile(self, file: FileRecord, windows: Sequence[AnalysisWindow]) -> SetProfile:
        """Persist the cached set projection for ``file``, built from its OWN stored windows.

        Built through :func:`set_projection.build_profile` rather than hand-written, so the
        glyph the record page renders has exactly one cell per coarse window of ``windows``, in
        their order. ``phaze-x1qr3.10``'s cursor marks the glyph BY CELL ORDINAL, so a glyph
        assembled by hand -- with a different cell count, or cells in a different order from
        the payload's coarse windows -- would let the marker pass a test while landing on the
        wrong cell in production.
        """
        projection = build_profile(list(windows))
        record = SetProfile(
            file_id=file.id,
            mean_vector=projection.mean_vector,
            arc=projection.arc,
            glyph=projection.glyph,
            camelot_modal=projection.camelot_modal,
            harmonic_discipline=projection.harmonic_discipline,
            peak_sec=projection.peak_sec,
        )
        self.session.add(record)
        await self.session.commit()
        return record

    async def analysis(self, file: FileRecord, *, completed: bool = True) -> AnalysisResult:
        """Attach one reachable Analyze-row marker to ``file``."""
        record = AnalysisResult(
            id=uuid.uuid4(),
            file_id=file.id,
            bpm=128.0,
            musical_key="Am",
            mood="energetic",
            dominant_style="techno",
            fine_windows_analyzed=10,
            fine_windows_total=10,
            coarse_windows_analyzed=5,
            coarse_windows_total=5,
            analysis_completed_at=datetime.now(UTC) if completed else None,
        )
        self.session.add(record)
        await self.session.commit()
        return record

    async def tracklist(
        self,
        *,
        file: FileRecord | None = None,
        artist: str = "Example Artist",
        external_id: str | None = None,
    ) -> Tracklist:
        """Insert one matched set or unmatched manual candidate for a browser journey."""
        record = Tracklist(
            id=uuid.uuid4(),
            external_id=external_id or f"ext-{uuid.uuid4().hex[:12]}",
            source_url="https://example.test/tracklist",
            file_id=file.id if file is not None else None,
            artist=artist,
            match_confidence=95 if file is not None else None,
            status="approved",
        )
        self.session.add(record)
        await self.session.commit()
        await self.session.refresh(record)
        return record

    # --- proposals ------------------------------------------------------------------------

    async def proposal(
        self,
        *,
        status: ProposalStatus = ProposalStatus.PENDING,
        confidence: float | None = 0.95,
        filename: str = "<set-01>.mp3",
        proposed_filename: str | None = None,
        proposed_path: str | None = None,
        agent_id: str = DEFAULT_AGENT_ID,
        file: FileRecord | None = None,
    ) -> RenameProposal:
        """Insert one rename proposal (and, unless one is supplied, the file it renames.

        ``proposed_path`` defaults to a destination unique to this proposal. That is not cosmetic:
        ``/execution/start`` runs ``detect_collisions`` before it will dispatch anything, and two
        proposals sharing a destination short-circuit the whole flow into the collision-block
        partial -- which looks, from a test, exactly like a broken Execute button.

        phaze-vecbf (review R3 F20): ``proposed_path`` is the RELATIVE destination DIRECTORY
        (``schemas/agent_tasks.ExecuteBatchProposalItem``), resolved under the owning scan root.
        This seed used to store an absolute file path, so every seeded row showed a folder named
        after a file and the UI was never judged against the real shape. The default name drops
        the ``<``/``>`` of the placeholder source names, which the destination rules refuse.
        """
        target = file if file is not None else await self.file(filename=filename, agent_id=agent_id)
        name = proposed_filename or f"Renamed {filename.replace('<', '').replace('>', '')}"
        record = RenameProposal(
            id=uuid.uuid4(),
            file_id=target.id,
            proposed_filename=name,
            proposed_path=proposed_path if proposed_path is not None else f"organized/{uuid.uuid4().hex[:12]}",
            confidence=confidence,
            status=status.value,
            approved_sha256=approved_content(target.id, status.value),
        )
        self.session.add(record)
        await self.session.commit()
        await self.session.refresh(record)
        return record

    async def approved_proposals(self, count: int = 2, *, agent_id: str = DEFAULT_AGENT_ID) -> list[RenameProposal]:
        """Seed ``count`` APPROVED proposals -- the precondition for a real execute dispatch.

        This is the state ``preflight.can_execute`` gates on, and therefore the state that makes
        ``#apply-confirm`` exist at all. Without it the Execute control is disabled and every
        browser assertion downstream of a dispatch is unreachable, which is the situation
        ``test_shell_contract.py`` documents at its ``test_execute_always_states_the_scope`` docstring.
        """
        return [
            await self.proposal(status=ProposalStatus.APPROVED, filename=f"<set-{index + 1:02d}>.mp3", agent_id=agent_id) for index in range(count)
        ]

    # --- execution history ------------------------------------------------------------------

    async def execution_log(
        self,
        *,
        status: ExecutionStatus = ExecutionStatus.COMPLETED,
        operation: str = "rename",
        error_message: str | None = None,
        sha256_verified: bool = True,
        filename: str = "<set-01>.mp3",
        proposal: RenameProposal | None = None,
    ) -> ExecutionLog:
        """Insert one audit-log row, and unless one is supplied the EXECUTED proposal it records.

        The Audit Log workspace is reachable from an empty corpus but says only "No renames have been
        executed yet" -- its filter tabs, its per-tab counts and its filtered-to-nothing branch are all
        downstream of this table having rows, and ``execution_log`` gains one ONLY when an approved
        proposal is executed. That is a manual, LLM-costing operator sequence with no fixture-friendly
        HTTP route, which is exactly the case the module docstring reserves model-level seeding for.

        ``status`` is a real :class:`ExecutionStatus` rather than a free string. The audit filter tabs
        compare against ``pending`` / ``in_progress`` / ``completed`` / ``failed`` verbatim, so a value
        outside the enum renders a row that the "All" tab counts and no other tab can ever reach --
        a seeded state the product cannot produce, which would make a filter assertion meaningless.
        """
        target = proposal if proposal is not None else await self.proposal(status=ProposalStatus.EXECUTED, filename=filename)
        record = ExecutionLog(
            id=uuid.uuid4(),
            proposal_id=target.id,
            operation=operation,
            source_path=f"{ARCHIVE_MOUNT}/incoming/{filename}",
            destination_path=f"{ARCHIVE_MOUNT}/{target.proposed_path}/{target.proposed_filename}"
            if target.proposed_path
            else f"{ARCHIVE_MOUNT}/organized/{filename}",
            sha256_verified=sha256_verified,
            status=status.value,
            error_message=error_message,
        )
        self.session.add(record)
        await self.session.commit()
        await self.session.refresh(record)
        return record

    # --- tag writes -------------------------------------------------------------------------

    async def bulk_eligible_tag_change(
        self,
        *,
        filename: str = "Artist - Original Track.mp3",
        agent_id: str = DEFAULT_AGENT_ID,
    ) -> FileRecord:
        """Seed one applied file whose stored tags disagree with what its filename implies.

        The precondition for a row in the Tag Changes bulk-write form (phaze-5i74w): an ``applied``
        file (:func:`~phaze.services.stage_status.applied_clause` -- an ``executed`` proposal exists;
        mirrors ``tests/review/routers/test_tags.py``'s ``_create_executed_file``) whose
        ``compute_proposed_tags`` comparison against the stored :class:`FileMetadata` yields at least
        one change, no existing tag blanked, and no prior :class:`~phaze.models.tag_write_log.TagWriteLog`
        entry -- exactly ``_build_tagwrite_row``'s ``bulk_eligible`` predicate in
        ``phaze/services/review.py``.

        ``artist``/``title`` are left ``None`` deliberately, NOT set to some other seed value:
        ``compute_proposed_tags``'s priority cascade is FileMetadata > filename per field, so any
        *non-null* stored value would win over ``filename``'s parse and produce zero changes --
        the mistake this method's first draft made (it looked eligible in isolation and was silently
        empty through the real read path; ``file_metadata.artist``/``title`` NULL is what makes the
        filename's "Artist - Original Track.mp3" -> ``{artist, title}`` parse the ONLY source, which
        is guaranteed non-empty and is a current-None -> proposed-value change, never a blank).
        """
        file_record = await self.file(filename=filename, agent_id=agent_id)
        self.session.add(
            FileMetadata(
                id=uuid.uuid4(),
                file_id=file_record.id,
            )
        )
        self.session.add(
            RenameProposal(
                id=uuid.uuid4(),
                file_id=file_record.id,
                proposed_filename=filename,
                proposed_path=None,
                confidence=0.95,
                status=ProposalStatus.EXECUTED.value,
            )
        )
        await self.session.commit()
        await self.session.refresh(file_record)
        return file_record

    # --- duplicates -----------------------------------------------------------------------

    async def duplicate_group(self, *, count: int = 2, bitrates: Sequence[int] | None = None) -> list[FileRecord]:
        """Seed ``count`` files sharing one sha256 -- one unresolved duplicate group.

        Distinct bitrates give ``score_group`` an unambiguous keeper, so the card's recommendation
        (and therefore what the review/resolve round-trip asserts) is deterministic rather than
        decided by a tie-break on path ordering.
        """
        shared = _sha256()
        rates = list(bitrates) if bitrates is not None else [320_000 - (index * 64_000) for index in range(count)]
        files: list[FileRecord] = []
        for index in range(count):
            record = await self.file(filename=f"<track-{index + 1:02d}>.mp3", sha256=shared)
            await self.metadata(record, bitrate=rates[index], title=f"Example Title {index + 1}")
            files.append(record)
        return files

    async def resolve_duplicate(self, *, keeper: FileRecord, archived: Sequence[FileRecord]) -> None:
        """Mark a duplicate group already resolved (the state the dedupe reader filters OUT)."""
        for record in archived:
            self.session.add(
                DedupResolution(
                    id=uuid.uuid4(),
                    file_id=record.id,
                    canonical_file_id=keeper.id,
                )
            )
        await self.session.commit()

    # --- junk review --------------------------------------------------------------------

    async def junk_group(
        self, *, count: int = 2, reason: str = "known_stamp", file_type: str = "nfo", file_size: int = 96
    ) -> list[CompanionJunkReview]:
        """Seed ``count`` pending junk-review rows sharing one sha256 -- one undecided junk content group.

        Each row gets the ``files`` row the detector would have read it from, so the card's member
        list, size and link state render as they would in production (phaze-l1j35).
        """
        shared = _sha256()
        rows: list[CompanionJunkReview] = []
        for index in range(count):
            record = await self.file(filename=f"<set-0{index + 1}>-info.{file_type}", sha256=shared, file_type=file_type, file_size=file_size)
            row = CompanionJunkReview(
                agent_id=record.agent_id,
                original_path=record.original_path,
                sha256_hash=shared,
                file_id=record.id,
                file_type=file_type,
                file_size=file_size,
                reason=reason,
                content_group=shared,
            )
            self.session.add(row)
            await self.session.commit()
            rows.append(row)
        return rows

    # --- scans ----------------------------------------------------------------------------

    async def scan_batch(
        self,
        *,
        status: ScanStatus = ScanStatus.COMPLETED,
        agent_id: str = DEFAULT_AGENT_ID,
        scan_path: str | None = None,
        total_files: int = 12,
        processed_files: int | None = None,
        error_message: str | None = None,
        age: timedelta = timedelta(minutes=5),
    ) -> ScanBatch:
        """Insert one scan batch.

        ``age`` backdates ``created_at`` so a test seeding several batches gets a deterministic
        Recent-Scans ordering instead of three rows sharing one ``now()`` and sorting arbitrarily.
        """
        await self.agent(agent_id)
        now = datetime.now(UTC)
        record = ScanBatch(
            id=uuid.uuid4(),
            agent_id=agent_id,
            scan_path=scan_path or f"{ARCHIVE_MOUNT}/incoming",
            status=status.value,
            total_files=total_files,
            processed_files=total_files if processed_files is None else processed_files,
            error_message=error_message,
            completed_at=now - age if status in {ScanStatus.COMPLETED, ScanStatus.FAILED} else None,
            last_progress_at=now - age,
        )
        record.created_at = now - age
        record.updated_at = now - age
        self.session.add(record)
        await self.session.commit()
        await self.session.refresh(record)
        return record


# How often a seeded agent's execute capability is re-stamped. The real liveness window
# (``AGENT_LIVENESS_ALIVE_SECONDS``, 90 s) is left exactly as it is; a real agent keeps beating, so a seeded
# one that is meant to stay alive has to as well. A third of the window tolerates two missed ticks.
EXECUTE_HEARTBEAT_INTERVAL_SEC = 30.0


class ExecuteHeartbeat:
    """Keeps NAMED seeded agents beating, as a real agent does, while it is running.

    A seeded beat is one timestamp and the controller trusts it for 90 s only (phaze-xxmru), so a demo
    or test that runs longer would see Execute lapse. The window is left exactly as it is; this re-stamps
    the receipt on its own connection every ``interval_sec``.

    * Only the agents added with :meth:`keep` are touched, never "every agent": other browser tests set an
      agent stale or stopped on purpose, and a blanket re-stamp would revive it.
    * It remembers the ``last_status`` it wrote. When the stored value is no longer that, something else
      (a test) changed the agent, and the agent is dropped from the keep-alive for good.
    * A failed stamp is kept and re-raised by :meth:`stop`, so the test sees it; nothing is swallowed.
    """

    def __init__(self, dsn: str, *, interval_sec: float = EXECUTE_HEARTBEAT_INTERVAL_SEC) -> None:
        self._dsn = dsn
        self._interval_sec = interval_sec
        self._written: dict[str, dict[str, Any]] = {}
        self._task: asyncio.Task[None] | None = None

    def keep(self, agent_id: str, written: dict[str, Any]) -> None:
        """Keep ``agent_id`` alive; ``written`` is the exact ``last_status`` the seeder just stored for it."""
        self._written[agent_id] = dict(written)

    @property
    def kept(self) -> frozenset[str]:
        """Ids still being kept alive (an agent a test changed is no longer in here)."""
        return frozenset(self._written)

    async def tick(self, session: AsyncSession) -> None:
        """One re-stamp pass over the kept agents."""
        for agent_id in list(self._written):
            # FOR UPDATE: the read and the write are one step. A test that changes the agent in between waits
            # for this commit, or lands before the read, where the mismatch below drops the agent.
            record = await session.get(Agent, agent_id, populate_existing=True, with_for_update=True)
            old = record.last_status if record is not None else None
            if (
                record is None
                or record.revoked_at is not None
                or not isinstance(old, dict)
                or old.get(EXECUTE_CLAIM_CAPABILITY) is not True
                or old != self._written[agent_id]
            ):
                del self._written[agent_id]
                await session.rollback()
                continue
            record.last_status = {**old, **execute_capable_status(agent_version=str(old.get("agent_version", "test")))}
            self._written[agent_id] = dict(record.last_status)
            await session.commit()

    async def _run(self) -> None:
        engine, make_session = sessionmaker_for(self._dsn)
        try:
            while True:
                await asyncio.sleep(self._interval_sec)
                async with make_session() as session:
                    await self.tick(session)
        finally:
            await engine.dispose()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop and await the task; raise whatever made it fail."""
        task, self._task = self._task, None
        if task is None:
            return
        if task.done():
            task.result()
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@asynccontextmanager
async def execute_heartbeat(dsn: str, *, interval_sec: float = EXECUTE_HEARTBEAT_INTERVAL_SEC) -> AsyncIterator[ExecuteHeartbeat]:
    """Run an :class:`ExecuteHeartbeat` for the block. Usable from any asyncio caller, pytest or a demo script.

    A demo outside pytest keeps :func:`seed_populated`'s agent alive with
    ``async with execute_heartbeat(dsn) as beat: await seed_populated(dsn, heartbeat=beat)``.
    """
    beat = ExecuteHeartbeat(dsn, interval_sec=interval_sec)
    beat.start()
    try:
        yield beat
    finally:
        await beat.stop()


def sessionmaker_for(dsn: str) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    """Build a throwaway engine + sessionmaker for ``dsn``.

    A fresh engine per test rather than a shared session-scoped one, for the same reason
    ``conftest.live_server`` is a sync fixture: under ``asyncio_mode = "auto"`` each test gets its
    own event loop, and an asyncpg pool created on one loop and awaited from another hangs rather
    than erroring. Binding the engine's lifetime to the test's loop sidesteps that entirely. The
    cost is one connection setup per test, which is noise next to launching Chromium.

    ``pool_size`` is deliberately small: this engine exists to run a handful of INSERTs, and every
    connection it holds is one the live app cannot have.
    """
    engine = create_async_engine(dsn, pool_size=1, max_overflow=1, poolclass=None)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def reset_dsn(dsn: str) -> None:
    """:func:`reset`, for a caller that only has a DSN rather than an already-open session.

    The matrix/keyboard tests seed and reset *between page navigations* against the live app's
    database from outside any fixture-held session, so they cannot use the ``seed`` fixture's
    ``Seeder``. This opens a throwaway engine, runs the same full-catalogue truncate every other
    caller gets, and disposes it -- see the module docstring for why that widened this reset's
    original ``TRUNCATE files, agents, tracklists CASCADE`` without changing any test's meaning.
    """
    engine, make_session = sessionmaker_for(dsn)
    try:
        async with make_session() as session:
            await reset(session)
    finally:
        await engine.dispose()


# Display names for :func:`seed_populated`, deliberately in the shapes the product actually
# renders: a short track, a long multi-hour set with the punctuation an operator's real names
# carry, and a name long enough to push a table cell wide (the case a matrix that only ever sees
# an empty table never reaches).
_MATRIX_TRACK_NAMES = (
    "<track-01>.mp3",
    "<track-02>.m4a",
    "<track-03>.ogg",
    "Artist - Event - <track-04> (2024) [remastered, extended club edit, side B].mp3",
)
_MATRIX_SET_NAMES = ("<set-01>.mp3", "<set-02>.mp3")

# The matrix seeds the app's OWN filesystem view (what the running uvicorn would see mounted). It is an
# ABSOLUTE, made-up path (phaze-6ink8): a bare ``<archive-mount-in-container>`` placeholder is relative, so
# every path the UI resolved against a scan root rendered the SERVER's working folder in front of it.
_MATRIX_ARCHIVE_MOUNT = ARCHIVE_MOUNT


async def seed_populated(dsn: str, *, with_failures: bool = False, heartbeat: ExecuteHeartbeat | None = None) -> None:
    """Put rows behind every rail destination the responsive/state matrix visits.

    Unlike :class:`Seeder`, which builds one deliberately-shaped row (or a small linked handful) per
    call for a test asserting one behaviour, this seeds a comprehensive "everything has data" state
    in one call -- files, metadata, analysis results, pending and executed proposals, a duplicate
    group and an approved tracklist -- for tests that walk the whole shell rather than probe one
    flow. See the module docstring for why the two entry points stay separate rather than one being
    rebuilt on top of the other.

    ``with_failures`` additionally seeds the two terminal-failure markers the Summary workspace
    turns into ``danger``-toned attention cards (``file_metadata.failed_at`` and
    ``analysis_results.failed_at``, per ``services/stage_status.failed_clause``). That is the
    product's real warning/degraded surface, which is why the matrix drives it rather than
    injecting a banner.
    """
    now = datetime.now(UTC)
    engine, make_session = sessionmaker_for(dsn)
    try:
        async with make_session() as session:
            status = execute_capable_status()
            session.add(
                Agent(
                    id=DEFAULT_AGENT_ID,
                    name="browser fileserver",
                    kind="fileserver",
                    scan_roots=[_MATRIX_ARCHIVE_MOUNT],
                    last_seen_at=now,
                    # phaze-6ink8: an execute-capable agent, like the Seeder's, so Execute is available.
                    last_status=status,
                )
            )
            await session.commit()
            if heartbeat is not None:
                heartbeat.keep(DEFAULT_AGENT_ID, status)

            def _file(name: str, *, sha: str | None = None) -> FileRecord:
                return FileRecord(
                    id=uuid.uuid4(),
                    agent_id=DEFAULT_AGENT_ID,
                    sha256_hash=sha or _sha256(),
                    original_path=f"{_MATRIX_ARCHIVE_MOUNT}/{uuid.uuid4().hex}/{name}",
                    original_filename=name,
                    current_path=f"{_MATRIX_ARCHIVE_MOUNT}/{name}",
                    file_type=name.rsplit(".", 1)[-1],
                    file_size=1024 * 1024,
                )

            tracks = [_file(name) for name in _MATRIX_TRACK_NAMES]
            sets = [_file(name) for name in _MATRIX_SET_NAMES]
            # A duplicate group: two files sharing one digest is what /s/dedupe groups on.
            shared = _sha256()
            dupes = [_file(f"<track-0{5 + i}>.mp3", sha=shared) for i in range(2)]
            session.add_all([*tracks, *sets, *dupes])
            await session.commit()

            # Metadata + analysis behind /s/metadata and /s/analyze.
            for index, file in enumerate(tracks):
                session.add(
                    FileMetadata(
                        id=uuid.uuid4(),
                        file_id=file.id,
                        artist="Synthetic Artist",
                        title=f"Synthetic Title {index + 1}",
                        album="Synthetic Album",
                        year=2024,
                        genre="Electronic",
                        track_number=index + 1,
                        duration=245.0,
                        bitrate=320000,
                    )
                )
                session.add(
                    AnalysisResult(
                        id=uuid.uuid4(),
                        file_id=file.id,
                        bpm=128.0 + index,
                        musical_key="Am",
                        mood="energetic",
                        dominant_style="techno",
                        fine_windows_analyzed=60,
                        fine_windows_total=60,
                        coarse_windows_analyzed=30,
                        coarse_windows_total=30,
                        analysis_completed_at=now,
                    )
                )

            # Pending proposals behind /s/propose and /s/rename (the Changes Review diff rows).
            pending = [
                RenameProposal(
                    id=uuid.uuid4(),
                    file_id=file.id,
                    proposed_filename=f"Synthetic Artist - Synthetic Album - {index + 1:02d} Synthetic Title.mp3",
                    proposed_path="Synthetic Artist/Synthetic Album",
                    confidence=0.94,
                    status=ProposalStatus.PENDING.value,
                )
                for index, file in enumerate(tracks)
            ]
            # One executed proposal + its execution log, so /s/audit and /s/apply have history.
            executed = RenameProposal(
                id=uuid.uuid4(),
                file_id=sets[0].id,
                proposed_filename="Artist - Event - <set-01> (2024).mp3",
                status=ProposalStatus.EXECUTED.value,
            )
            session.add_all([*pending, executed])
            await session.commit()
            session.add(
                ExecutionLog(
                    id=uuid.uuid4(),
                    proposal_id=executed.id,
                    operation="rename",
                    source_path=f"{_MATRIX_ARCHIVE_MOUNT}/{_MATRIX_SET_NAMES[0]}",
                    destination_path=f"{_MATRIX_ARCHIVE_MOUNT}/Artist - Event - <set-01> (2024).mp3",
                    sha256_verified=True,
                    status=ExecutionStatus.COMPLETED.value,
                )
            )

            # An approved tracklist on an applied file, so /s/cue and /s/tracklist render real cards
            # rather than their empty states. Its timestamps are display-only text: legacy timing
            # never qualifies as a CUE offset (ADR-0027 (retire legacy timestamp qualification)), so the cue card is a gated one.
            tracklist = Tracklist(
                id=uuid.uuid4(),
                external_id=f"ext-{uuid.uuid4().hex[:12]}",
                source_url="https://example.test/tracklist",
                file_id=sets[0].id,
                status="approved",
            )
            session.add(tracklist)
            await session.commit()
            version = TracklistVersion(id=uuid.uuid4(), tracklist_id=tracklist.id, version_number=1)
            session.add(version)
            await session.commit()
            session.add_all(
                [
                    TracklistTrack(
                        id=uuid.uuid4(),
                        version_id=version.id,
                        position=position,
                        title=f"Synthetic Title {position}",
                        artist="Synthetic Artist",
                        timestamp=f"0{position - 1}:00:00",
                    )
                    for position in (1, 2, 3)
                ]
            )
            tracklist.latest_version_id = version.id
            await session.commit()

            # A pending junk content group behind /s/junk (phaze-l1j35): two identical stamp files.
            stamp = _sha256()
            stamps = [_file(f"<set-0{index + 1}>-info.nfo", sha=stamp) for index in range(2)]
            session.add_all(stamps)
            await session.commit()
            session.add_all(
                [
                    CompanionJunkReview(
                        agent_id=DEFAULT_AGENT_ID,
                        original_path=record.original_path,
                        sha256_hash=stamp,
                        file_id=record.id,
                        file_type="nfo",
                        file_size=record.file_size,
                        reason="known_stamp",
                        content_group=stamp,
                    )
                    for record in stamps
                ]
            )
            await session.commit()

            if with_failures:
                session.add(
                    FileMetadata(
                        id=uuid.uuid4(),
                        file_id=sets[1].id,
                        failed_at=now,
                        error_message="synthetic metadata failure (browser matrix)",
                    )
                )
                session.add(
                    AnalysisResult(
                        id=uuid.uuid4(),
                        file_id=sets[1].id,
                        failed_at=now,
                        error_message="synthetic analysis failure (browser matrix)",
                    )
                )
                await session.commit()
    finally:
        await engine.dispose()
