"""The release number: where it lives, how the next one is chosen, and the check a release tag must pass.

Releases use CalVer ``YYYY.M.REVISION`` with a bare tag (no ``v``) and a no-leading-zero month. REVISION counts
that month's releases from zero (docs/deployment.md, "Release version scheme"). The number is static: it lives in
``pyproject.toml`` and in the ``phaze`` entry of ``uv.lock``, and ``set`` writes both, so the installed package
metadata (the header, the agent heartbeat and ``scripts/report-deployments.py`` all read it) names the release.

    release_version.py next                 print the next number, from the existing tags and today's date
    release_version.py set [VERSION]        write VERSION (default: ``next``) into pyproject.toml and uv.lock
    release_version.py check                fail unless pyproject.toml and uv.lock carry the same, well-formed number
    release_version.py check-tag TAG        as ``check``, and fail unless TAG is exactly that number
"""

import argparse
from collections.abc import Iterable
import datetime
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
VERSION_RE = re.compile(r"(?P<year>\d{4})\.(?P<month>[1-9]|1[0-2])\.(?P<revision>0|[1-9]\d*)")
_PYPROJECT_RE = re.compile(r'(?m)^(version = ")([^"]*)(")$')
_LOCK_RE = re.compile(r'(?m)^(name = "phaze"\nversion = ")([^"]*)(")$')


def next_version(tags: Iterable[str], today: datetime.date) -> str:
    """The next release number for ``today``: this month's highest REVISION in ``tags``, plus one (zero when none)."""
    highest = -1
    for tag in tags:
        match = VERSION_RE.fullmatch(tag)
        if match and int(match["year"]) == today.year and int(match["month"]) == today.month:
            highest = max(highest, int(match["revision"]))
    return f"{today.year}.{today.month}.{highest + 1}"


def _read(path: Path, pattern: re.Pattern[str], what: str) -> str:
    matches = pattern.findall(path.read_text(encoding="utf-8"))
    if len(matches) != 1:
        raise SystemExit(f"❌ expected exactly one {what} in {path}, found {len(matches)}")
    return str(matches[0][1])


def read_versions(root: Path) -> tuple[str, str]:
    """The number in ``pyproject.toml`` and the one in ``uv.lock``."""
    return _read(root / "pyproject.toml", _PYPROJECT_RE, "project version"), _read(root / "uv.lock", _LOCK_RE, "phaze package entry")


def set_version(root: Path, version: str) -> None:
    """Write ``version`` into ``pyproject.toml`` and ``uv.lock`` together."""
    if not VERSION_RE.fullmatch(version):
        raise SystemExit(f"❌ {version!r} is not CalVer YYYY.M.REVISION (no leading zero on the month)")
    for name, pattern in (("pyproject.toml", _PYPROJECT_RE), ("uv.lock", _LOCK_RE)):
        path = root / name
        path.write_text(pattern.sub(rf"\g<1>{version}\g<3>", path.read_text(encoding="utf-8"), count=1), encoding="utf-8")


def check(root: Path, tag: str | None = None) -> str:
    """Return the release number, or exit with the reason it cannot be one (and, given ``tag``, that ``tag`` is not it)."""
    project, lock = read_versions(root)
    if project != lock:
        raise SystemExit(f"❌ pyproject.toml says {project} but uv.lock says {lock}: run `just set-release-version` to write both")
    if not VERSION_RE.fullmatch(project):
        raise SystemExit(f"❌ {project} is not CalVer YYYY.M.REVISION")
    if tag is not None and tag != project:
        raise SystemExit(
            f"❌ release tag {tag} does not match the version this commit builds ({project}). "
            f"Run `just set-release-version {tag}`, merge it, and tag that commit."
        )
    return project


def _git_tags() -> list[str]:
    done = subprocess.run(["git", "tag", "--list"], cwd=ROOT, capture_output=True, text=True, check=True)  # noqa: S607
    return done.stdout.split()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("next")
    sub.add_parser("set").add_argument("version", nargs="?")
    sub.add_parser("check")
    sub.add_parser("check-tag").add_argument("tag")
    args = parser.parse_args(argv)
    if args.command == "next":
        print(next_version(_git_tags(), datetime.datetime.now(datetime.UTC).date()))  # noqa: T201
    elif args.command == "set":
        version = args.version or next_version(_git_tags(), datetime.datetime.now(datetime.UTC).date())
        set_version(ROOT, version)
        print(f"✅ release number set to {version} in pyproject.toml and uv.lock")  # noqa: T201
    elif args.command == "check":
        print(f"✅ {check(ROOT)}")  # noqa: T201
    else:
        print(f"✅ tag {args.tag} matches {check(ROOT, args.tag)}")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
