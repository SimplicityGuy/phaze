"""The destination shown to the operator names the same scan root the agent will join the folder onto (phaze-9sftf.5)."""

from pathlib import Path

import pytest

from phaze.services.destination_display import display_destination, owning_scan_root
from phaze.tasks.execution_filesystem import LocalFilesystemPrimitives


NESTED = ["/archive-mount/music", "/archive-mount/music/live", "/archive-mount"]


@pytest.mark.parametrize(
    ("source", "roots"),
    [
        ("/archive-mount/music/live/set.flac", NESTED),
        ("/archive-mount/music/live/set.flac", list(reversed(NESTED))),
        ("/archive-mount/music/album/a.mp3", NESTED),
        ("/archive-mount/other/a.mp3", NESTED),
        ("/archive-mount/music/live/set.flac", ["/archive-mount/music/live", "/archive-mount/music"]),
    ],
)
def test_the_controller_picks_the_same_root_as_the_agent_including_nested_roots(source: str, roots: list[str]) -> None:
    _, agent_root = LocalFilesystemPrimitives().resolve_containment(source, roots)
    assert owning_scan_root(source, roots) == agent_root


def test_the_first_listed_root_wins_when_roots_are_nested() -> None:
    assert owning_scan_root("/archive-mount/music/live/set.flac", NESTED) == Path("/archive-mount/music")
    assert owning_scan_root("/archive-mount/music/live/set.flac", ["/archive-mount/music/live", "/archive-mount/music"]) == Path(
        "/archive-mount/music/live"
    )


def test_a_move_shows_the_owning_root_the_folder_and_the_name() -> None:
    shown = display_destination("/archive-mount/incoming/a.mp3", "Reviewed/Event", "b.mp3", ["/archive-mount/incoming"])
    assert shown == "/archive-mount/incoming/Reviewed/Event/b.mp3"


def test_an_in_place_rename_keeps_the_source_directory() -> None:
    assert display_destination("/archive-mount/incoming/sub/a.mp3", "", "b.mp3", ["/archive-mount/incoming"]) == "/archive-mount/incoming/sub/b.mp3"


def test_an_unknown_root_falls_back_to_the_relative_form_and_never_guesses_one() -> None:
    assert owning_scan_root("/elsewhere/a.mp3", ["/archive-mount/incoming"]) is None
    assert display_destination("/elsewhere/a.mp3", "Reviewed/Event", "b.mp3", ["/archive-mount/incoming"]) == "Reviewed/Event/b.mp3"
    assert display_destination("/archive-mount/incoming/a.mp3", "Reviewed/Event", "b.mp3", []) == "Reviewed/Event/b.mp3"
