"""The one destination validator (phaze-vecbf): one case per rule.

Review R1 F6 and R5 F3 list the names and folders that got through: a changed or missing
extension, a slash, a 300-character name, a 270-byte CJK name, a leading dot, SMB-illegal
characters, ``.phaze-quarantine/x`` and an absolute folder. Each has a case here, plus the
alias pairs and the case-only extension change the operator's "Match or alias" decision allows.
"""

from __future__ import annotations

import pytest

from phaze.constants import QUARANTINE_DIRNAME
from phaze.services.destination_validation import (
    EXTENSION_ALIASES,
    NAME_MAX_BYTES,
    SMB_ILLEGAL_CHARS,
    InvalidDestinationError,
    describe_violations,
    extensions_match,
    file_extension,
    require_valid_destination,
    source_name_of,
    validate_proposed_destination,
    validate_proposed_filename,
    validate_proposed_path,
)


def _codes(violations: object) -> list[str]:
    return [violation.code for violation in violations]  # type: ignore[attr-defined]


# --- extension ---------------------------------------------------------------------------------


def test_a_name_keeping_the_extension_is_valid() -> None:
    assert validate_proposed_filename("Artist - Live Set.flac", "live_set.flac") == []


def test_a_case_only_extension_change_is_allowed() -> None:
    assert validate_proposed_filename("Artist - Live Set.flac", "LIVE_SET.FLAC") == []
    assert validate_proposed_filename("Artist - Live Set.MP3", "live_set.mp3") == []


def test_a_changed_extension_is_refused() -> None:
    """Review R1 F6: the real task moved live_set.flac to "Artist - Live Set.mp3"."""
    violations = validate_proposed_filename("Artist - Live Set.mp3", "live_set.flac")
    assert _codes(violations) == ["filename.extension_changed"]
    assert ".flac" in violations[0].message


def test_an_executable_extension_is_refused() -> None:
    assert _codes(validate_proposed_filename("Artist - Set.exe", "set.mp3")) == ["filename.extension_changed"]


def test_a_missing_extension_is_refused() -> None:
    """Review R5 F3: ``Artist - Set`` with no extension was accepted."""
    assert _codes(validate_proposed_filename("Artist - Set", "set.mp3")) == ["filename.extension_missing"]


def test_a_date_tail_is_not_mistaken_for_the_extension() -> None:
    assert _codes(validate_proposed_filename("Artist - 2014.05.06", "set.mp3")) == ["filename.extension_changed"]
    assert validate_proposed_filename("Artist - 2014.05.06.mp3", "set.mp3") == []


@pytest.mark.parametrize("aliases", [sorted(group) for group in EXTENSION_ALIASES], ids=lambda pair: "/".join(pair))
def test_each_alias_pair_is_allowed_both_ways(aliases: list[str]) -> None:
    first, second = aliases
    assert validate_proposed_filename(f"Cover{second}", f"cover{first}") == []
    assert validate_proposed_filename(f"Cover{first.upper()}", f"cover{second}") == []


def test_the_operator_named_alias_pairs_are_in_the_table() -> None:
    for first, second in ((".jpeg", ".jpg"), (".mpeg", ".mpg"), (".tif", ".tiff")):
        assert extensions_match(first, second)
        assert extensions_match(second, first)


def test_aliases_of_different_formats_do_not_match() -> None:
    assert not extensions_match(".jpg", ".tif")
    assert _codes(validate_proposed_filename("Cover.tiff", "cover.jpeg")) == ["filename.extension_changed"]


def test_a_source_with_no_extension_needs_a_name_with_none() -> None:
    assert validate_proposed_filename("Artist - Set", "SET") == []
    violations = validate_proposed_filename("Artist - Set.mp3", "SET")
    assert _codes(violations) == ["filename.extension_changed"]
    assert "no extension" in violations[0].message


def test_an_unknown_source_skips_only_the_extension_rule() -> None:
    assert validate_proposed_filename("Artist - Set.exe", None) == []
    assert _codes(validate_proposed_filename(".hidden.exe", None)) == ["filename.leading_dot"]


def test_file_extension_reads_the_last_dotted_part() -> None:
    assert file_extension("a.b.FLAC") == ".flac"
    assert file_extension(".hidden") == ""
    assert file_extension("trailing.") == ""
    assert file_extension("plain") == ""


# --- file name characters, bytes, shape --------------------------------------------------------


def test_an_empty_name_is_refused() -> None:
    assert _codes(validate_proposed_filename("", "set.mp3")) == ["filename.empty"]


@pytest.mark.parametrize("name", ["sub/dir/Artist - Other.ogg", "sub\\Artist - Other.ogg"])
def test_a_separator_in_the_name_is_refused(name: str) -> None:
    """Review R1 F6: other.ogg was moved to "sub/dir/Artist - Other"."""
    assert "filename.separator" in _codes(validate_proposed_filename(name, "other.ogg"))


@pytest.mark.parametrize("char", ["\x00", "\x01", "\t", "\n", "\x1f", "\x7f"], ids=repr)
def test_a_control_character_or_nul_is_refused(char: str) -> None:
    assert _codes(validate_proposed_filename(f"Artist{char}Set.mp3", "set.mp3")) == ["filename.control_char"]


def test_a_leading_dot_is_refused() -> None:
    assert _codes(validate_proposed_filename(".Artist - Set.mp3", "set.mp3")) == ["filename.leading_dot"]


@pytest.mark.parametrize("name", ["Artist - Set.mp3.", "Artist - Set.mp3 "], ids=["dot", "space"])
def test_a_trailing_dot_or_space_is_refused(name: str) -> None:
    assert "filename.trailing_dot_or_space" in _codes(validate_proposed_filename(name, "set.mp3"))


@pytest.mark.parametrize("char", sorted(SMB_ILLEGAL_CHARS))
def test_each_smb_illegal_character_is_refused(char: str) -> None:
    violations = validate_proposed_filename(f"Artist {char} Set.mp3", "set.mp3")
    assert _codes(violations) == ["filename.illegal_char"]
    assert char in violations[0].message


def test_the_review_r5_smb_name_names_every_illegal_character() -> None:
    violations = validate_proposed_filename('Artist: Set? "Live" <1>|*.mp3', "set.mp3")
    assert _codes(violations) == ["filename.illegal_char"]
    for char in ':?"<>|*':
        assert char in violations[0].message


@pytest.mark.parametrize("name", ["CON.mp3", "con.mp3", "PRN.mp3", "AUX.flac", "NUL.mp3", "COM1.mp3", "lpt9.mp3", "CON .mp3"])
def test_a_windows_device_name_is_refused(name: str) -> None:
    assert "filename.device_name" in _codes(validate_proposed_filename(name, f"x{file_extension(name)}"))


def test_a_name_that_only_starts_like_a_device_is_fine() -> None:
    assert validate_proposed_filename("Console Live.mp3", "set.mp3") == []
    assert validate_proposed_filename("COM10.mp3", "set.mp3") == []


def test_a_300_character_name_is_refused() -> None:
    """Review R5 F3: a 300-character name was accepted, and the move then failed with ENAMETOOLONG."""
    violations = validate_proposed_filename("a" * 296 + ".mp3", "set.mp3")
    assert _codes(violations) == ["filename.too_long"]
    assert "300 bytes" in violations[0].message


def test_a_cjk_name_over_the_byte_budget_is_refused() -> None:
    """Review R5 F3: 88 CJK characters (270 bytes in UTF-8) were accepted. Bytes count, not characters."""
    name = "音" * 88 + ".mp3"
    assert len(name) < NAME_MAX_BYTES
    violations = validate_proposed_filename(name, "set.mp3")
    assert _codes(violations) == ["filename.too_long"]
    assert "268 bytes" in violations[0].message


def test_a_name_exactly_at_the_byte_budget_is_fine() -> None:
    assert validate_proposed_filename("a" * (NAME_MAX_BYTES - 4) + ".mp3", "set.mp3") == []


# --- folder ------------------------------------------------------------------------------------


def test_no_folder_means_rename_in_place() -> None:
    assert validate_proposed_path(None) == []
    assert validate_proposed_path("") == []


def test_a_relative_folder_is_valid() -> None:
    assert validate_proposed_path("performances/artists/Example Artist") == []


@pytest.mark.parametrize("path", ["/etc/cron.d", "\\server\\share"])
def test_an_absolute_folder_is_refused(path: str) -> None:
    """Review R5 F3: folder ``/etc/cron.d`` was stored as a relative folder with no notice."""
    assert _codes(validate_proposed_path(path)) == ["path.absolute"]


@pytest.mark.parametrize("path", ["..", "../other-root/x", "music/../../x"])
def test_a_parent_component_is_refused(path: str) -> None:
    assert _codes(validate_proposed_path(path)) == ["path.parent_component"]


def test_a_dotted_name_that_is_not_a_parent_component_is_fine() -> None:
    assert validate_proposed_path("music/...And More/Album") == []


@pytest.mark.parametrize("path", [f"{QUARANTINE_DIRNAME}/x", f"music/{QUARANTINE_DIRNAME}", ".phaze-future/x"])
def test_a_reserved_folder_is_refused(path: str) -> None:
    """Review R5 F3: folder ``.phaze-quarantine/x`` was accepted -- a move into phaze's own quarantine."""
    assert _codes(validate_proposed_path(path)) == ["path.reserved_folder"]


@pytest.mark.parametrize("path", ["a//b", "a/./b", "a/b/"])
def test_an_empty_or_dot_component_is_refused(path: str) -> None:
    assert _codes(validate_proposed_path(path)) == ["path.empty_component"]


def test_an_empty_component_is_reported_once() -> None:
    assert _codes(validate_proposed_path("a//b//c")) == ["path.empty_component"]


def test_a_folder_segment_over_the_byte_budget_is_refused() -> None:
    violations = validate_proposed_path("music/" + "é" * 128)
    assert _codes(violations) == ["path.too_long"]
    assert "256 bytes" in violations[0].message


def test_a_folder_segment_with_an_smb_illegal_character_is_refused() -> None:
    assert _codes(validate_proposed_path("music/Artist: Live")) == ["path.illegal_char"]


def test_a_folder_segment_with_a_backslash_is_refused() -> None:
    assert _codes(validate_proposed_path("music\\Artist")) == ["path.separator"]


def test_a_folder_segment_with_a_control_character_is_refused() -> None:
    assert _codes(validate_proposed_path("music/Art\x00ist")) == ["path.control_char"]


def test_a_folder_segment_with_a_trailing_dot_or_a_device_name_is_refused() -> None:
    assert _codes(validate_proposed_path("music/Vol.")) == ["path.trailing_dot_or_space"]
    assert _codes(validate_proposed_path("music/aux")) == ["path.device_name"]


# --- the combined entry points -----------------------------------------------------------------


def test_the_destination_reports_name_then_folder() -> None:
    violations = validate_proposed_destination(".x.mp3", "../y", "set.flac")
    assert _codes(violations) == ["filename.leading_dot", "filename.extension_changed", "path.parent_component"]


def test_a_valid_destination_has_no_violations() -> None:
    assert validate_proposed_destination("Artist - Set.flac", "performances/artists/Artist", "set.flac") == ()
    require_valid_destination("Artist - Set.flac", "performances/artists/Artist", "set.flac")


def test_require_valid_destination_names_every_rule() -> None:
    with pytest.raises(InvalidDestinationError) as caught:
        require_valid_destination("Artist - Set.mp3", "/etc", "set.flac")
    assert _codes(caught.value.violations) == ["filename.extension_changed", "path.absolute"]
    assert str(caught.value) == f"invalid destination: {describe_violations(caught.value.violations)}"


def test_a_long_value_is_shortened_in_the_message() -> None:
    violations = validate_proposed_path("/" + "x" * 100)
    assert "…" in violations[0].message


def test_source_name_of_takes_the_last_path_part() -> None:
    assert source_name_of("/archive-mount/incoming/set.flac") == "set.flac"
