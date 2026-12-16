"""Teardown helpers for the throwaway containers the test suite starts.

A throwaway container's anonymous volumes outlive it unless the removal asks for them: ``docker rm -f``
leaves them behind, and the images that declare ``VOLUME`` (``postgres:*``) then leak one volume per
test run. Every removal of a container started here goes through :func:`remove_container_with_volumes`,
which records the container's own volume names first and returns them, so the caller can assert that
exactly those names are gone afterwards. The check is per container, never a global dangling count:
other seats create and remove volumes at the same time.
"""

from __future__ import annotations

import subprocess


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    """One docker invocation: fixed argv, never a shell."""
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False)  # noqa: S603, S607 - literal argv


def volume_names(container: str) -> list[str]:
    """The names of the volumes mounted into ``container``, read before it is removed."""
    result = docker("inspect", "-f", '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}}{{"\\n"}}{{end}}{{end}}', container)
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.splitlines() if line]


def remove_container_with_volumes(container: str) -> list[str]:
    """Remove ``container`` together with its anonymous volumes; return the volume names it had."""
    names = volume_names(container)
    docker("rm", "-f", "-v", container)
    return names


def volumes_still_present(names: list[str]) -> list[str]:
    """The subset of ``names`` that still exists after a removal. Empty means no leak."""
    return [name for name in names if docker("volume", "inspect", name).returncode == 0]
