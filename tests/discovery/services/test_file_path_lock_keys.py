"""phaze-9sftf.4: path-lock keys are per-agent buckets -- stable, int4, and at most FILE_PATH_LOCK_BUCKETS per agent."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

from phaze.services.file_path_locks import FILE_PATH_LOCK_BUCKETS, FILE_PATH_LOCK_CLASS, lock_file_paths, path_lock_key


_PATHS = [f"/music/scan/{n:05d}.mp3" for n in range(10_000)]


def test_one_path_always_gets_one_key() -> None:
    """The guarantee rests on this: two writers of the same path compute the same lock."""
    assert path_lock_key("fileserver-a", "/music/a.mp3") == path_lock_key("fileserver-a", "/music/a.mp3")


def test_an_agent_has_exactly_the_bucket_count_of_keys_however_many_paths() -> None:
    assert len({path_lock_key("fileserver-a", path) for path in _PATHS}) == FILE_PATH_LOCK_BUCKETS


def test_two_agents_do_not_share_keys() -> None:
    a = {path_lock_key("fileserver-a", path) for path in _PATHS}
    b = {path_lock_key("fileserver-b", path) for path in _PATHS}
    assert a.isdisjoint(b)


def test_keys_fit_postgres_int4() -> None:
    keys = {path_lock_key(agent, path) for agent in ("fileserver-a", "fileserver-b", "x", "") for path in _PATHS[:100]}
    assert all(-(2**31) <= key < 2**31 for key in keys)
    assert any(key < 0 for key in keys), "an agent whose CRC-32 has the top bit set maps below zero, not past 2**31"


def test_a_path_the_wire_could_not_encode_still_gets_a_key() -> None:
    """A lone surrogate never raises here; whatever rejects it, it is not the lock."""
    assert isinstance(path_lock_key("fileserver-a", "/music/\udcff.mp3"), int)


async def test_lock_file_paths_sends_each_bucket_once_in_ascending_order() -> None:
    session: Any = AsyncMock()
    await lock_file_paths(session, [("fileserver-a", path) for path in reversed(_PATHS[:1000])])
    (_statement, params), _kwargs = session.execute.call_args
    assert params["lock_class"] == FILE_PATH_LOCK_CLASS
    assert params["keys"] == sorted(set(params["keys"]))
    assert len(params["keys"]) == FILE_PATH_LOCK_BUCKETS
