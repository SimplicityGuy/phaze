"""Guard: a forced removal of a container must also remove its anonymous volumes.

``docker rm -f <name>`` removes the container but leaves its anonymous volumes behind. Images that
declare ``VOLUME`` (``postgres:*``, the Valkey image) then leak one volume per throwaway container, and
a single night of gate runs piled up hundreds of them. ``-v`` (``--volumes``) removes them with the
container. This guard scans the tracked harness code (``tests/``, ``scripts/`` and the justfile) for a
forced removal written without ``-v``, in every shape the repo uses:

* shell: ``docker rm -f``, ``docker rm --force``, ``docker container rm -f``, ``"$docker_bin" rm -f``;
* Python: ``_docker("rm", "-f", c)`` and ``["docker", "rm", "-f", c]`` argv lists.

It also checks that any test module starting a throwaway container with ``docker run`` imports the
shared teardown helper, which records the container's volumes and asserts they are gone afterwards.
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("tests", "scripts")
SELF = Path(__file__).resolve()

_SHELL_RM = re.compile(r"""(?:\bdocker(?:\s+container)?|\$\{?docker_bin\}?"?)\s+rm\s+(?P<args>[^\n;|&<>#]*)""")
_PY_RM = re.compile(r'"rm"\s*,\s*(?P<args>[^\n)\]]*)')


def _forced_without_volumes(tokens: list[str]) -> bool:
    short: set[str] = set()
    long: set[str] = set()
    for token in tokens:
        if token.startswith("--"):
            long.add(token)
        elif token.startswith("-") and len(token) > 1:
            short.update(token[1:])
    forced = "f" in short or "--force" in long
    volumes = "v" in short or "--volumes" in long
    return forced and not volumes


def _line_violates(line: str, *, python: bool) -> bool:
    if python:
        if "docker" not in line.lower() and "_docker(" not in line:
            return False
        return any(_forced_without_volumes(re.findall(r'"(-[^"]*)"', match.group("args"))) for match in _PY_RM.finditer(line))
    return any(_forced_without_volumes([token.strip("\"'") for token in match.group("args").split()]) for match in _SHELL_RM.finditer(line))


def _scanned_files() -> list[Path]:
    files = [REPO_ROOT / "justfile"]
    for directory in SCAN_DIRS:
        files.extend(path for path in (REPO_ROOT / directory).rglob("*") if path.is_file() and path.suffix in {".py", ".sh"})
    return sorted(path for path in files if path.resolve() != SELF)


def _violations(path: Path) -> list[str]:
    python = path.suffix == ".py"
    found: list[str] = []
    text = path.read_text(encoding="utf-8", errors="ignore")
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        if _line_violates(line, python=python):
            found.append(f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}")
    return found


def test_no_forced_container_removal_leaves_its_volumes_behind() -> None:
    offenders = [hit for path in _scanned_files() for hit in _violations(path)]
    assert not offenders, "forced `docker rm` without -v leaks anonymous volumes; add -v:\n" + "\n".join(offenders)


@pytest.mark.parametrize(
    "line",
    [
        'docker rm -f "$valkey_container" >/dev/null 2>&1 || true',
        "docker rm --force phaze-test-db",
        "docker container rm -f phaze-test-db",
        '"$docker_bin" rm -f "$2" >/dev/null 2>&1 || true',
        '$docker_bin rm -f "$2"',
        '_docker("rm", "-f", container)',
        '_docker("rm", "--force", container)',
        '["docker", "rm", "-f", name]',
    ],
)
def test_the_guard_flags_every_forced_removal_shape_without_volumes(line: str) -> None:
    python = line.startswith(("_docker(", "["))
    assert _line_violates(line, python=python), line


@pytest.mark.parametrize(
    "line",
    [
        'docker rm -f -v "$valkey_container" >/dev/null 2>&1 || true',
        "docker rm --force --volumes phaze-test-db",
        "docker container rm -fv phaze-test-db",
        '"$docker_bin" rm -f -v "$2" >/dev/null 2>&1 || true',
        '_docker("rm", "-f", "-v", container)',
        '_docker("run", "-d", "--name", container, "valkey/valkey:9-alpine")',
        'assert "docker rm" not in body',
    ],
)
def test_the_guard_accepts_removals_that_take_their_volumes(line: str) -> None:
    python = line.startswith(("_docker(", "[", "assert"))
    assert not _line_violates(line, python=python), line


def test_every_module_that_starts_a_throwaway_container_uses_the_volume_checking_teardown() -> None:
    offenders = []
    for path in (REPO_ROOT / "tests").rglob("*.py"):
        if path.resolve() == SELF:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        starts_containers = re.search(r'_docker\(\s*"run"|"run", "-d"', text) is not None
        if starts_containers and "tests._throwaway_docker" not in text:
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert not offenders, f"these modules start containers without the teardown that removes their volumes: {offenders}"
