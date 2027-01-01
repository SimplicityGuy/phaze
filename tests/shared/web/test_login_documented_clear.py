"""The attempt-counter clear command in docs/deployment.md works as written (phaze-64ozp).

When an attempt counter in Valkey is locked or unreadable, the login's message sends the operator to
``docs/deployment.md`` ("Locked out by the attempt limit"). This module runs the ``python -c`` from
that section, as written, against this seat's Valkey (the api container runs it against its own),
and checks that afterwards the login goes through. It reads prose, so it is in ``tests/docs_floor.txt``.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING

from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
import pytest
import redis.asyncio as redis_async

from phaze.main import create_app
from phaze.web import login as login_module
from phaze.web.login import LoginStore, build_login_state
from tests._child_process_budget import CHILD_PROCESS_HANG_GUARD_SEC


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastapi import FastAPI


REDIS_URL = os.environ.get("PHAZE_REDIS_URL", "redis://localhost:6380/0")
PASSWORD = "test-only-operator-password"  # test-only, never a real password
_DOC = Path(__file__).resolve().parents[3] / "docs" / "deployment.md"
_SECTION = "Locked out by the attempt limit"


async def _sweep() -> None:
    client = redis_async.Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        keys = [key async for key in client.scan_iter(match="phaze:login:*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


@pytest.fixture
async def login_app() -> AsyncIterator[FastAPI]:
    await _sweep()
    app = create_app()
    app.state.login = build_login_state(
        SimpleNamespace(operator_password=SecretStr(PASSWORD), control_env="dev", redis_url=REDIS_URL, model_fields_set={"control_env"})
    )
    try:
        yield app
    finally:
        await app.state.login.aclose()
        await _sweep()


def _documented_clear_command() -> str:
    text = _DOC.read_text(encoding="utf-8")
    assert f"**{_SECTION}**" in text, f"docs/deployment.md lost its '{_SECTION}' section"
    found = re.search(r"docker compose exec api uv run python -c '([^']+)'", text.split(f"**{_SECTION}**", 1)[1])
    assert found, f"no 'docker compose exec api uv run python -c' command under '{_SECTION}'"
    return found.group(1)


def test_the_unreadable_counter_message_names_the_section_that_holds_the_clear_command() -> None:
    assert "docs/deployment.md" in login_module.COUNTER_UNREADABLE_MESSAGE
    assert _SECTION in login_module.COUNTER_UNREADABLE_MESSAGE
    assert _DOC.is_file()
    _documented_clear_command()


@pytest.mark.parametrize("shape", ["wrong-type", "not-a-number", "locked-out"])
async def test_the_documented_clear_command_lets_the_login_through_again(login_app: FastAPI, shape: str) -> None:
    store = login_app.state.login.store
    key = LoginStore.attempt_key("addr:10.4.0.1")
    if shape == "wrong-type":
        await store.redis.rpush(key, "x")
    elif shape == "not-a-number":
        await store.redis.set(key, "not-a-count")
    else:
        await store.redis.set(key, login_module.MAX_ATTEMPTS + 3, ex=600)
    client = AsyncClient(transport=ASGITransport(app=login_app, client=("10.4.0.1", 1)), base_url="http://test", headers={"Origin": "http://test"})
    async with client:
        assert (await client.post("/login", data={"password": PASSWORD})).status_code in (429, 503)
        cleared = subprocess.run(  # noqa: S603 -- this interpreter, a fixed command read from the repo's own docs
            [sys.executable, "-c", _documented_clear_command()],
            capture_output=True,
            text=True,
            timeout=CHILD_PROCESS_HANG_GUARD_SEC,
            check=False,
            env=os.environ.copy(),
        )
        assert cleared.returncode == 0, cleared.stderr
        assert re.search(r"cleared [1-9]\d* attempt counter", cleared.stdout), cleared.stdout
        assert (await client.post("/login", data={"password": PASSWORD})).status_code == 303
