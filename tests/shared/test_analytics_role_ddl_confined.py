"""Role DDL on ``analytics_ro`` lives in ``tests/analytics_role.py`` and nowhere else under ``tests/``.

The role is cluster-global, so a bare ``ALTER ROLE`` in any fixture races every other seat's gate (``tuple concurrently
updated``). ``tests/analytics_role.py`` serializes its writers on a cluster-wide lock; this fails any other test file that
issues ``ALTER`` / ``CREATE`` / ``DROP ROLE`` (or ``GRANT ... ROLE``) naming ``analytics_ro``.
"""

from pathlib import Path
import re


_TESTS = Path(__file__).resolve().parents[1]
_ALLOWED = {
    _TESTS / "analytics_role.py",
    Path(__file__).resolve(),
    # The control that issues bare ALTER ROLEs on purpose, to show the race the lock prevents.
    _TESTS / "integration" / "test_migrations" / "test_analytics_role_concurrency.py",
    # Fixture strings for the migration role-DDL scanner: text it must flag, never executed.
    _TESTS / "shared" / "test_migrations_issue_no_role_ddl.py",
}
_DDL = re.compile(
    r"\b(?:ALTER|CREATE|DROP)\s+ROLE\b|\bGRANT\b[^\n]*\bTO\s+(?:analytics_ro|\{)|\bGRANT\s+(?:analytics_ro|\{\w*ROLE\w*\})\s+TO\b", re.IGNORECASE
)
_NAMES_ROLE = re.compile(r"analytics_ro\b|ANALYTICS_ROLE|\{_ROLE\}")


def _offending() -> list[str]:
    found: list[str] = []
    for path in sorted(_TESTS.rglob("*.py")):
        if path in _ALLOWED:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if _DDL.search(line) and _NAMES_ROLE.search(line):
                found.append(f"{path.relative_to(_TESTS.parent)}:{number}: {line.strip()}")
    return found


def test_no_analytics_ro_role_ddl_outside_the_harness_module() -> None:
    assert not _offending(), "role DDL on analytics_ro must go through tests/analytics_role.py:\n" + "\n".join(_offending())


def test_the_guard_flags_a_bare_alter_role() -> None:
    assert _DDL.search("await conn.execute(text(\"ALTER ROLE analytics_ro PASSWORD 'x'\"))")
    assert _NAMES_ROLE.search("ALTER ROLE {_ROLE} PASSWORD")
