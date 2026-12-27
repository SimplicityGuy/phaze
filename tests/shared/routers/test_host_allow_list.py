"""The Host allow-list helpers: which names phaze answers to, and how a Host header is read (phaze-ggg10).

The middleware half (a refused Host gets 400 before any handler runs) is
``tests/shared/web/test_request_host_check.py``; the real app is
``tests/integration/test_host_check_real_app.py``.
"""

import pytest

import phaze.entrypoint as entrypoint
from phaze.routers.request_guards import (
    ALWAYS_ALLOWED_HOSTS,
    API_NAMES_SETTING,
    DEFAULT_API_TLS_SANS,
    allowed_api_hosts,
    host_is_allowed,
    parse_host_header,
)


ALWAYS = {"localhost", "127.0.0.1", "::1", "api"}


def test_the_setting_is_the_certificate_san_list() -> None:
    assert API_NAMES_SETTING == "PHAZE_API_TLS_SANS"
    assert set(ALWAYS_ALLOWED_HOSTS) == ALWAYS


def test_the_empty_setting_default_is_the_entrypoints_certificate_default() -> None:
    """An empty setting means the same names to the Host check as to the certificate."""
    assert DEFAULT_API_TLS_SANS == entrypoint.DEFAULT_API_TLS_SANS


def test_an_absent_setting_switches_the_check_off() -> None:
    assert allowed_api_hosts({}) is None
    assert allowed_api_hosts({"PHAZE_API_HOST": "phaze.lan"}) is None


@pytest.mark.parametrize("value", ["", " ", ",", " , ,, ", "\t"])
def test_a_present_but_empty_setting_means_the_default_names_never_no_check(value: str) -> None:
    assert allowed_api_hosts({API_NAMES_SETTING: value}) == frozenset(ALWAYS)


def test_configured_names_the_certificate_name_and_the_fixed_names_are_all_allowed() -> None:
    allowed = allowed_api_hosts({API_NAMES_SETTING: " phaze.lan , 10.0.0.5,[FD00::5], Media.Example. ", "PHAZE_API_HOST": "Phaze-Host"})
    assert allowed == frozenset({*ALWAYS, "phaze.lan", "10.0.0.5", "fd00::5", "media.example", "phaze-host"})


def test_an_entry_that_is_not_a_name_is_dropped_not_matched() -> None:
    allowed = allowed_api_hosts({API_NAMES_SETTING: "phaze.lan,not a name,ex/ample,*.", "PHAZE_API_HOST": " "})
    assert allowed == frozenset({*ALWAYS, "phaze.lan"})


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("localhost", "localhost"),
        ("localhost:8000", "localhost"),
        ("LocalHost.:8000", "localhost"),
        ("127.0.0.1:443", "127.0.0.1"),
        ("[::1]", "::1"),
        ("[::1]:8000", "::1"),
        ("[0:0:0:0:0:0:0:1]:8000", "::1"),
        ("api:8000", "api"),
        ("phaze_api.lan:65535", "phaze_api.lan"),
        ("phaze.lan:1", "phaze.lan"),
    ],
)
def test_a_host_header_is_read_without_its_port(header: str, expected: str) -> None:
    assert parse_host_header(header) == expected


@pytest.mark.parametrize(
    "header",
    [
        "",
        ":8000",
        "phaze.lan:",
        "phaze.lan:0",
        "phaze.lan:65536",
        "phaze.lan:80a",
        "phaze.lan:8000:1",
        "user@phaze.lan",
        "phaze.lan/path",
        "phaze..lan",
        "::1",
        "[::1",
        "[::1]8000",
        "[not-an-ip]:8000",
        "phaze lan",
        "phaze.lan\x00",
        "phaze.lan\t",
        "pházé.lan",
        "a" * 301,
    ],
)
def test_a_malformed_host_header_is_none(header: str) -> None:
    assert parse_host_header(header) is None


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("phaze.lan", True),
        ("a.media.lan", True),
        ("media.lan", False),
        ("a.b.media.lan", False),
        ("evil.example", False),
        ("lan", False),
        ("::1", True),
    ],
)
def test_host_is_allowed_matches_exact_names_and_one_label_wildcards(host: str, allowed: bool) -> None:
    names = allowed_api_hosts({API_NAMES_SETTING: "phaze.lan,*.media.lan"})
    assert names is not None
    assert host_is_allowed(host, names) is allowed
