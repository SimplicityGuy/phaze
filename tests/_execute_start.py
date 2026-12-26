"""POST /execution/start the way the Execute confirm dialog does (phaze-np6nr).

The dialog posts the version of the selection it lists, and the claim refuses any other version or
none (``phaze.services.execution_dispatch.claim_listed_selection``). A test that wants a dispatch to
run therefore posts the CURRENT selection's version, read through the same session the app's
``get_session`` override shares:

    response = await post_execute_start(client, session)

Extra keyword arguments (``headers=...``) go to ``client.post``. Pass ``listed_total`` to also send
the count the dialog's button showed.

A test ABOUT a refusal (a stale list, no version, a repeat click) must NOT use this helper: it always
posts the version that is current at the moment of the call, so it cannot post a stale one. Read the
version from the rendered dialog instead, as ``tests/review/routers/test_execute_listed_claim.py`` does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from phaze.services.execution_dispatch import get_approved_dispatch_selection


if TYPE_CHECKING:
    from httpx import AsyncClient, Response
    from sqlalchemy.ext.asyncio import AsyncSession


async def current_selection_version(session: AsyncSession) -> str:
    """The version the Execute page would render for the selection as it stands now."""
    return (await get_approved_dispatch_selection(session)).version


async def post_execute_start(client: AsyncClient, session: AsyncSession, *, listed_total: int | None = None, **kwargs: Any) -> Response:
    """POST /execution/start with the current selection's version, as the confirm dialog does."""
    data = {"selection_version": await current_selection_version(session)}
    if listed_total is not None:
        data["listed_total"] = str(listed_total)
    return await client.post("/execution/start", data=data, **kwargs)
