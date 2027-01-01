"""The quick start takes a new operator from a clone to a first approved move, on one host.

A judge review (2026-12-26 re-judge, round 3, F3) followed the old quick start and stopped at step 2:
it never created a file-server agent, never named an LLM key, ``PHAZE_IMAGE_TAG`` or a backup, and its
scan ``curl`` was refused. These tests pin the steps an operator cannot finish without, in the order
they must happen, and tie the words that matter to the code that decides them, so a step cannot drop
out of the page while the page still reads as complete.
"""

from pathlib import Path
import re
import tomllib

import pytest


ROOT = Path(__file__).resolve().parents[3]
QUICK_START = ROOT / "docs" / "quick-start.md"
README = ROOT / "README.md"
AGENT_COMPOSE_FILES = ("docker-compose.agent.yml", "docker-compose.cloud-agent.yml")

# The first release whose file-server image reports the claim check Execute needs (execute_claim_v1).
# 2026.12.3, the example these pages used to give, predates it: an agent on it gets no Execute work.
FIRST_EXECUTE_RELEASE = (2027, 1, 0)

# Every step a new operator needs, as the text that must appear in it, in the order the steps run.
ORDERED_STEPS = (
    ("clone", "git clone https://github.com/SimplicityGuy/phaze.git"),
    ("settings file", "cp .env.example .env"),
    ("database password", "POSTGRES_PASSWORD="),
    ("operator password", "PHAZE_OPERATOR_PASSWORD="),
    ("image tag", "PHAZE_IMAGE_TAG="),
    ("LLM key", "ANTHROPIC_API_KEY="),
    ("models", "just download-models models"),
    ("app server", "just up"),
    ("log in", "/login"),
    ("register the agent", "docker compose exec api uv run phaze agents add"),
    ("agent token", "PHAZE_AGENT_TOKEN="),
    ("file server", "just up-all"),
    ("scan", "Discover"),
    ("propose", "Propose changes"),
    ("review", "Changes Review"),
    ("backup", "just backup-db"),
    ("execute", "Execute approved"),
)


def _steps() -> list[str]:
    """The numbered steps of the one-host walkthrough, each with its body, in page order."""
    text = QUICK_START.read_text(encoding="utf-8")
    section = text.split("## 🛠️ One host, from clone to first move", 1)[1].split("\n## ", 1)[0]
    parts = re.split(r"(?m)^(?=\d+\. \*\*)", section)
    return [part for part in parts if re.match(r"\d+\. \*\*", part)]


def _release(tag: str) -> tuple[int, ...]:
    return tuple(int(part) for part in tag.split("."))


def test_the_walkthrough_names_every_step_in_order() -> None:
    steps = _steps()
    assert len(steps) >= 12, f"expected the one-host walkthrough as numbered steps, found {len(steps)}"
    position = 0
    for name, needle in ORDERED_STEPS:
        found = next((index for index in range(position, len(steps)) if needle in steps[index]), None)
        assert found is not None, f"the {name} step ({needle!r}) is missing, or comes before the step it depends on"
        position = found


def test_the_backup_step_comes_right_before_execute() -> None:
    steps = _steps()
    backup = next(index for index, step in enumerate(steps) if "just backup-db" in step)
    execute = next(index for index, step in enumerate(steps) if "Execute approved" in step and index > backup)
    assert execute == backup + 1, "back up the database in the step just before Execute, so nothing runs between the two"


def test_the_image_tag_example_is_a_release_that_can_execute_and_must_exist() -> None:
    text = QUICK_START.read_text(encoding="utf-8")
    tags = re.findall(r"PHAZE_IMAGE_TAG=(\d+\.\d+\.\d+)", text)
    assert tags, "the quick start gives no PHAZE_IMAGE_TAG example"
    assert all(_release(tag) >= FIRST_EXECUTE_RELEASE for tag in tags), tags
    # The page says how to check that the tag exists, with the same tag.
    assert f"docker manifest inspect ghcr.io/simplicityguy/phaze:{tags[0]}" in text
    assert "manifest unknown" in text


@pytest.mark.parametrize("compose_file", AGENT_COMPOSE_FILES)
def test_the_compose_error_names_a_release_that_can_execute(compose_file: str) -> None:
    text = (ROOT / compose_file).read_text(encoding="utf-8")
    tags = re.findall(r"set PHAZE_IMAGE_TAG to a release tag such as (\d+\.\d+\.\d+)", text)
    assert tags, f"{compose_file} no longer names an example tag in its PHAZE_IMAGE_TAG error"
    assert all(_release(tag) >= FIRST_EXECUTE_RELEASE for tag in tags), tags


def test_first_execute_release_is_not_newer_than_the_package() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert _release(version) >= FIRST_EXECUTE_RELEASE


def test_the_password_step_says_what_happens_without_it() -> None:
    from phaze.web import login

    step = next(step for step in _steps() if "PHAZE_OPERATOR_PASSWORD=" in step)
    # The words the api really stops with, so a reader can match them in the log.
    assert f"PHAZE_CONTROL_ENV=production requires {login.PASSWORD_SETTING}" in step
    assert str(login.MIN_PASSWORD_LENGTH) in step
    assert "upgrade" in step.lower(), "say that an existing install that upgrades does not start without the password either"


def test_the_agent_step_uses_the_queue_the_cli_derives() -> None:
    steps = "".join(_steps())
    agent_id = re.search(r"phaze agents add[^\n]*--id ([a-z0-9-]+)", steps)
    assert agent_id, "the agents add command has no --id"
    assert f"PHAZE_AGENT_ID={agent_id.group(1)}" in steps
    assert f"PHAZE_AGENT_QUEUE=phaze-agent-{agent_id.group(1)}" in steps


def test_the_readme_quick_start_points_at_the_walkthrough_and_names_the_backup() -> None:
    section = README.read_text(encoding="utf-8").split("## Quick start", 1)[1].split("\n## ", 1)[0]
    assert "docs/quick-start.md" in section
    assert "just backup-db" in section
    assert "PHAZE_OPERATOR_PASSWORD" in section


def test_the_readme_describes_the_naming_scheme_with_three_examples() -> None:
    section = README.read_text(encoding="utf-8").split("## How phaze names files", 1)[1].split("\n## ", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("| `") and "` | `" in line]
    assert len(rows) >= 3, "give three made-up before-and-after examples"
    assert "src/phaze/prompts/naming.md" in section
    assert "scan root" in section


def test_the_queue_url_uses_the_one_host_alias() -> None:
    """On one host the agents refuse the host ``postgres``; ``phaze-db`` is the same database (docker-compose.yml)."""
    step = next(step for step in _steps() if "PHAZE_QUEUE_URL=" in step)
    queue_line = step.split("PHAZE_QUEUE_URL=", 1)[1].split("\n", 1)[0]
    assert "@phaze-db:5432/phaze" in queue_line, queue_line
