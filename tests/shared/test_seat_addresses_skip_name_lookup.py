"""Test seats print IP literals, so connecting to one never reaches ``getaddrinfo`` (phaze-yflu8.3).

Two gate runs went red because asyncio resolved ``localhost`` through ``loop.getaddrinfo`` in the default
executor, and on a machine running two gates that lookup outran a connect timeout. asyncio's
``_ipaddr_info`` answers an IP literal at once, so the fix is the address the seats print, not a longer
timeout or a retry.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
from urllib.parse import urlparse

import pytest

from tests import db_guard


_ROOT = Path(__file__).resolve().parents[2]
_SEAT_URL = re.compile(r"(?:postgresql\+asyncpg|redis)://[^\"'\s]+")


def _printed_urls(script: str) -> list[str]:
    return _SEAT_URL.findall((_ROOT / "scripts" / script).read_text(encoding="utf-8"))


@pytest.mark.parametrize("script", ["provision-test-seat.sh", "integration-test-harness.sh"])
def test_the_scripts_print_ip_literals_never_localhost(script: str) -> None:
    urls = [u for u in _printed_urls(script) if "phaze_" in u or u.startswith("redis://")]

    assert urls, f"{script} prints no seat address; the pattern in this test is stale"
    assert all(urlparse(u.replace("${", "_").replace("}", "_")).hostname == "127.0.0.1" for u in urls), urls


def test_the_default_test_database_is_an_ip_literal() -> None:
    assert urlparse(db_guard.DEFAULT_TEST_DATABASE_URL).hostname == "127.0.0.1"


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql+asyncpg://phaze:phaze@127.0.0.1:5433/phaze_prod",
        "postgresql+asyncpg://phaze:phaze@localhost:5433/phaze_prod",
    ],
)
def test_the_guard_refuses_a_database_without_a_test_segment_in_both_spellings(dsn: str) -> None:
    with pytest.raises(db_guard.NonTestDatabaseError):
        db_guard.require_test_database(dsn, context="seat addresses")


async def _connect_to_a_local_listener(host: str, monkeypatch: pytest.MonkeyPatch) -> int:
    """Open a real TCP connection to ``host`` and return how many name lookups it cost."""
    lookups: list[object] = []
    loop = asyncio.get_running_loop()
    real = loop.getaddrinfo

    async def counting(*args: object, **kwargs: object) -> object:
        lookups.append(args)
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    async def handle(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(loop, "getaddrinfo", counting)
    try:
        _reader, writer = await asyncio.open_connection(host, port)
        writer.close()
    finally:
        server.close()
        await server.wait_closed()
    return len(lookups)


@pytest.mark.asyncio
async def test_connecting_to_the_printed_seat_address_makes_no_getaddrinfo_call(monkeypatch: pytest.MonkeyPatch) -> None:
    host = urlparse(db_guard.DEFAULT_TEST_DATABASE_URL).hostname
    assert host is not None

    assert await _connect_to_a_local_listener(host, monkeypatch) == 0


@pytest.mark.asyncio
async def test_the_hostname_spelling_does_make_the_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """The control: the assertion above has teeth only if the old spelling is seen paying for a lookup."""
    assert await _connect_to_a_local_listener("localhost", monkeypatch) >= 1
