"""Application-server entrypoint shim (D-02 / RESEARCH Pattern 2).

Invoked from the api container as ``uv run python -m phaze.entrypoint``.
Runs ``phaze.cert_bootstrap.ensure_certs_present`` BEFORE uvicorn binds,
then ``os.execvpe``-replaces this process with uvicorn so signals + PID-1
propagate cleanly (no shell, no subprocess wrapping).

Reads three env vars (all with safe defaults so dev-mode "just docker
compose up" works without any .env knobs):
    - ``PHAZE_CERTS_DIR``    -- default ``/certs`` (bind-mount target)
    - ``PHAZE_API_HOST``     -- default ``localhost`` (CN baked into the leaf)
    - ``PHAZE_API_TLS_SANS`` -- default ``localhost,127.0.0.1,api`` (SAN list)

An empty ``PHAZE_API_HOST`` or ``PHAZE_API_TLS_SANS`` (or one that is only
commas) means its default, not "no names".

The same two names are the Host allow-list (phaze-ggg10,
``phaze.web.request_security``): uvicorn is started with both set, defaults
filled in, so the Host check is always on in the container. The check is
switched on by the PRESENCE of ``PHAZE_API_TLS_SANS``; ``os.environ`` itself is
never modified, so a test calling ``main()`` cannot switch it on for the rest of
the test process.

The cert bootstrap is idempotent: containers that restart against an
existing populated ``/certs/`` skip re-generation and only ``execvpe`` the
uvicorn process. A changed SAN list re-issues the leaf from the existing CA.

IMPORT-BOUNDARY INVARIANT (inherited from cert_bootstrap):
    MUST NOT import phaze.database, phaze.tasks.session, sqlalchemy.ext.asyncio,
    or phaze.config (no settings load at this layer -- the operator env vars
    are read directly via ``os.environ.get``). Verified transitively by
    ``tests/shared/core/test_task_split.py::test_cert_bootstrap_stays_postgres_free``.
"""

from __future__ import annotations

import os
from pathlib import Path

from phaze.cert_bootstrap import ensure_certs_present


DEFAULT_API_HOST = "localhost"
DEFAULT_API_TLS_SANS = "localhost,127.0.0.1,api"


def _setting(name: str, default: str) -> str:
    """``name`` from the environment, or ``default`` when it is unset or names nothing (empty, only commas)."""
    value = os.environ.get(name, "")
    return value if value.replace(",", "").strip() else default


def main() -> None:
    """Run cert bootstrap, then ``execvpe`` uvicorn with the certificate names in its environment."""
    certs_dir = Path(os.environ.get("PHAZE_CERTS_DIR", "/certs"))
    cn = _setting("PHAZE_API_HOST", DEFAULT_API_HOST)
    sans = _setting("PHAZE_API_TLS_SANS", DEFAULT_API_TLS_SANS)

    ensure_certs_present(certs_dir, cn=cn, sans_csv=sans)
    # The Host check reads the same names; passing them explicitly is what switches it on.
    env = {**os.environ, "PHAZE_API_HOST": cn, "PHAZE_API_TLS_SANS": sans}

    # os.execvpe replaces this process with uvicorn so signals + PID-1 propagate
    # cleanly. uvicorn's ``--ssl-keyfile`` / ``--ssl-certfile`` flags require
    # the files to exist at process start; ``ensure_certs_present`` above is
    # the guarantee.
    keyfile = str(certs_dir / "phaze-server.key")
    certfile = str(certs_dir / "phaze-server.crt")
    # Intentional entrypoint exec via PATH-resolved `uv` -- this is the design.
    # The container always has `uv` on PATH; absolute pathing it would tie us to
    # the install prefix. S606 (untrusted-input-shell) is not applicable here:
    # this is a Python ``os.execvpe``, not a shell. S607 (partial-path) is the
    # explicit choice -- the alternative is fragility.
    # bind_host is hoisted to its own statement so the B104/S104 suppression sits
    # on a single line. A bandit suppression placed inside the multi-line execvpe()
    # arg list gets smeared across every sibling line, producing spurious
    # "encountered, but no failed test" warnings on the unrelated literals.
    bind_host = "0.0.0.0"  # noqa: S104  # nosec B104  # container-bound; bind-IP enforced at Docker port level
    os.execvpe(  # noqa: S606  # nosec B606 B607  # PATH-resolved `uv`; not a shell
        "uv",  # noqa: S607
        [
            "uv",
            "run",
            "uvicorn",
            "phaze.main:app",
            "--host",
            bind_host,
            "--port",
            "8000",
            "--ssl-keyfile",
            keyfile,
            "--ssl-certfile",
            certfile,
        ],
        env,
    )


if __name__ == "__main__":  # pragma: no cover  # CLI invocation guard
    main()
