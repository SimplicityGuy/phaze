"""Remote-lookup subject duration: where it comes from, that it is stored and shown, and that it never ranks.

Every snapshot here comes from the real TrackId and MixesDB interpreters; all data is invented.
"""

from datetime import UTC, datetime
import json
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
import pytest

from phaze.services.remote_lookup import _assessment_evidence
from phaze.services.remote_lookup_view import parse_assessment
from phaze.tracklist_providers.domain import (
    Fact,
    LoadBudget,
    ProviderCandidate,
    RecordingContext,
    Snapshot,
    SourceIdentity,
    SourceRead,
)
from phaze.tracklist_providers.matching import AssessedSubject, assess_candidates, assess_recording_match, assessed_subject, listing_extent_seconds
from phaze.tracklist_providers.mixesdb_parser import MixesDbInterpreter, mixesdb_revision
from phaze.tracklist_providers.trackid_interpreter import TrackIdInterpreter


NOW = datetime(2026, 1, 1, tzinfo=UTC)
TEMPLATES = Path(__file__).resolve().parents[3] / "src" / "phaze" / "templates"


def _known(value: str) -> Fact:
    return Fact(value=value, certainty="known")


def _recording(seconds: float | None = 7200.0) -> RecordingContext:
    return RecordingContext(
        recording_id="rec-1", artist=_known("Example Artist"), event=_known("Example Event"), date=_known("2024-06-15"), duration_seconds=seconds
    )


def _trackid_snapshot(*starts: str, native_id: str = "stream-0001") -> Snapshot:
    identity = SourceIdentity(provider_id="trackid", native_id=native_id)
    candidate = ProviderCandidate(identity=identity)
    rows = [{"artist": "Artist A", "title": f"Title {i}", "startTime": start, "endTime": "00:59:00"} for i, start in enumerate(starts)]
    document = {
        "status": 3,
        "trackCount": 0,
        "detectionProcesses": [{"id": 1, "endDate": "2026-01-01T00:00:00Z", "detectionProcessMusicTracks": rows}],
    }
    read = SourceRead(status="found", code="read", scope=native_id, text=json.dumps(document), retrieved_at=NOW)
    snapshot = TrackIdInterpreter().interpret(candidate, read, LoadBudget()).snapshot
    assert snapshot is not None
    return snapshot.model_copy(update={"artist": _known("Example Artist"), "event": _known("Example Event"), "date": _known("2024-06-15")})


def _mixesdb_snapshot(text: str, *, origin: str | None) -> Snapshot:
    candidate = ProviderCandidate(identity=SourceIdentity(provider_id="mixesdb", native_id="Example Set"))
    read = SourceRead(
        status="found", code="ok", scope="Example Set", text=text, revision=mixesdb_revision(7, "2026-01-01T00:00:00Z"), retrieved_at=NOW
    )
    snapshot = MixesDbInterpreter(offset_origin=origin).interpret(candidate, read, LoadBudget()).snapshot
    assert snapshot is not None
    return snapshot


def test_trackid_listing_reaches_its_latest_track_start_and_the_difference_is_computed() -> None:
    snapshot = _trackid_snapshot("00:02:43", "00:50:00", "00:20:00")

    result = assess_recording_match(_recording(7200.0), assessed_subject(snapshot), scope=snapshot.completeness)

    assert result.duration.subject_seconds == 3000.0
    assert result.duration.difference_seconds == 4200.0


def test_mixesdb_listing_uses_evidenced_cues_and_ignores_unusable_ones() -> None:
    cued = _mixesdb_snapshot("# [05] A - B\n# [65] C - D\n", origin="mixesdb:elapsed-from-mix-start")
    uncued = _mixesdb_snapshot("# [05] A - B\n# [65] C - D\n", origin=None)

    assert listing_extent_seconds(cued) == 3900.0
    result = assess_recording_match(_recording(7200.0), assessed_subject(cued))
    assert result.duration.difference_seconds == 3300.0
    # No evidenced origin: every cue is unusable, so no duration is claimed.
    assert listing_extent_seconds(uncued) is None
    assert assess_recording_match(_recording(7200.0), assessed_subject(uncued)).duration.difference_seconds is None


def test_a_discovery_candidate_has_no_duration() -> None:
    candidate = ProviderCandidate(identity=SourceIdentity(provider_id="trackid", native_id="stream-0001"))

    assert assessed_subject(candidate).duration_seconds is None


def test_a_recording_without_a_duration_has_no_difference_even_when_the_listing_has_one() -> None:
    result = assess_recording_match(_recording(None), assessed_subject(_trackid_snapshot("00:10:00")))

    assert result.duration.subject_seconds == 600.0 and result.duration.difference_seconds is None


def test_duration_never_changes_band_ranking_or_ties() -> None:
    near = _trackid_snapshot("01:59:00", native_id="stream-0001")
    far = _trackid_snapshot("00:01:00", native_id="stream-0002")
    wrong_artist = _trackid_snapshot("01:59:30", native_id="stream-0003").model_copy(update={"artist": _known("Somebody Else")})
    twin = _trackid_snapshot("00:30:00", native_id="stream-0004")
    snapshots = (far, wrong_artist, near, twin)

    with_durations = assess_candidates(_recording(7200.0), tuple(assessed_subject(s) for s in snapshots), recording_date_kind="performance")
    without = assess_candidates(_recording(7200.0), tuple(AssessedSubject(source=s) for s in snapshots), recording_date_kind="performance")
    recording_without = assess_candidates(_recording(None), tuple(assessed_subject(s) for s in snapshots), recording_date_kind="performance")

    def shape(result: object) -> list[tuple[object, ...]]:
        return [(a.identity, a.band, a.tied_with, a.artist, a.event, a.date, a.reasons) for a in result.ranked]  # type: ignore[attr-defined]

    assert shape(with_durations) == shape(without) == shape(recording_without)
    assert any(a.duration.difference_seconds is not None for a in with_durations.ranked)
    assert all(a.duration.difference_seconds is None for a in without.ranked)
    assert any(a.tied_with for a in with_durations.ranked)


def test_the_difference_is_stored_with_the_match_evidence_and_shown_to_the_reviewer() -> None:
    snapshot = _trackid_snapshot("00:50:00")
    assessment = assess_recording_match(_recording(7200.0), assessed_subject(snapshot), scope=snapshot.completeness)

    stored = _assessment_evidence(assessment)

    assert "assessment:duration:7200.0:3000.0:4200.0" in stored
    view = parse_assessment(stored)
    assert view is not None and view.duration_text is not None
    assert "Recording is 2:00:00; the listing reaches 0:50:00 (difference 1:10:00)" in view.duration_text
    html = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True).get_template("record/remote/_assessment.html").render(assessment=view)
    assert "data-evidence-duration" in html and "difference 1:10:00" in html
    # The band lines are unchanged by it.
    bare = assess_recording_match(_recording(7200.0), AssessedSubject(source=snapshot), scope=snapshot.completeness)
    assert assessment.band == bare.band and f'data-evidence-band="{bare.band}"' in html


@pytest.mark.parametrize("value", ["-:-:-", "7200.0:-:-", "garbage", "1:2", ""])
def test_a_missing_or_malformed_stored_duration_shows_nothing(value: str) -> None:
    view = parse_assessment(("assessment:band:plausible", f"assessment:duration:{value}"))

    assert view is not None and view.duration_text is None
