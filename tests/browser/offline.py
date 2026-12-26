"""Every browser-suite page runs with all non-local requests blocked (phaze-irjg4, phaze-efzqq).

phaze serves its own htmx, Alpine and fonts from ``/static/vendor/`` (``tests/shared/core/test_vendored_assets.py`` pins them),
so nothing the product needs lives on another host. This module makes the browser suite hold it to that: every request to a
host other than the app under test is aborted, in every context ``tests/browser/conftest.py`` opens. A page that started to
depend on a CDN again would stop working in every browser test, not only in the one that looks for it, and
``tests/browser/test_offline_assets.py`` names the cause.

History: phaze-irjg4 first added this routing to answer the CDN URLs from checked-in copies, because a CDN blip failed the suite
with a bare ``'htmx': 'undefined'``. Those copies are now the files the product serves, so there is nothing left to answer:
the routing only blocks. axe-core, which the suite injects and the product never loads, is read from disk by
``tests/browser/axe.py`` and never requested over the network.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit


def is_foreign(url: str, base_url: str) -> bool:
    """Whether ``url`` is an http(s) request to anything but the app under test at ``base_url``."""
    origin = urlsplit(base_url)
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and (parts.hostname, parts.port) != (origin.hostname, origin.port)


async def _abort(route: Any) -> None:
    await route.abort("blockedbyclient")


async def block_foreign_requests(context: Any, base_url: str) -> None:
    """Abort every request in ``context`` that is not to the app under test."""
    await context.route(lambda url: is_foreign(url, base_url), _abort)
