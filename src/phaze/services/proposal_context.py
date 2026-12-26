"""Prompt, file, and companion context loading for filename proposals."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
import structlog

from phaze.models.file import FileRecord
from phaze.models.file_companion import FileCompanion
from phaze.schemas.agent_tasks import CompanionReadItem, ReadCompanionFilesPayload
from phaze.services.date_convention import CONTEXT_KEY as DATE_CONVENTION_CONTEXT_KEY
from phaze.services.enqueue_router import lane_for_task
from phaze.services.pg_text import sanitize_pg_text
from phaze.services.raw_tag_filter import strip_picture_tags
from phaze.services.text_repair import repair_mojibake


if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

    from phaze.models.analysis import AnalysisResult
    from phaze.models.metadata import FileMetadata
    from phaze.services.agent_task_router import AgentTaskRouter


# Preserve the facade's historical logger name so operational event routing is unchanged.
logger = structlog.get_logger("phaze.services.proposal")

MAX_COMPANION_CHARS = 3000
_COMPANION_READ_TIMEOUT_S = 30.0
_COMPANION_CHUNK = 200
_PROMPTS_DIR = Path(__file__).parent.parent / "prompts"
# Box drawing (U+2500-257F), block elements (U+2580-259F, the shade/solid blocks CP437 ANSI art
# uses for fills) and geometric shapes (U+25A0-25FF, arrows/triangles used as rule ornaments) --
# added alongside the original ASCII separator set now that phaze-j9b3z decodes CP437 .nfo/.txt
# companions for real instead of replacing them with U+FFFD, which is what made this regex's
# ASCII-only reach look sufficient before (phaze-j9b3z).
_ASCII_ART_RE = re.compile(r"^[\s\-=_*#~|/\\─-╿▀-▟■-◿]{10,}$")

_DATE_CONVENTION_PLACEHOLDER = "{date_convention_guidance}\n"
_DATE_CONVENTION_GUIDANCE = (
    "- `date_convention`: Present only when an `NN-NN-YYYY` scene date token was resolved, from the filename or "
    "(only when the filename carries no such token at all) from its parent directory name. `date` is that date as "
    "ISO `YYYY-MM-DD` and `raw` is the token it came from; `origin` is `filename` or `folder`. `source` is "
    "`filename` when the token could only be read one way, or `release_group_convention` when the token was "
    "genuinely ambiguous and was resolved from the release group's learned date-order convention -- in which case "
    "`scope_value`, `convention_value`, `supporting_count` and `contradicting_count` are the evidence behind it. "
    "Prefer this `date` over your own reading of that token: it is either a fact about the string or an inference "
    "backed by counted evidence. It is absent for every other date shape, and for an ambiguous token that failed to "
    "resolve -- see the Ambiguous day/month order rule above for those.\n"
)


def load_prompt_template(name: str = "naming") -> str:
    """Load a prompt template from the package prompts directory."""
    path = _PROMPTS_DIR / f"{name}.md"
    if not path.exists():
        msg = f"Prompt template not found: {path}"
        raise FileNotFoundError(msg)
    return path.read_text(encoding="utf-8")


def clean_companion_content(text: str, max_chars: int = MAX_COMPANION_CHARS) -> str:
    """Remove ASCII-art separators and truncate companion text for an LLM prompt."""
    lines = text.splitlines()
    cleaned = [line for line in lines if not _ASCII_ART_RE.match(line)]
    result = "\n".join(cleaned).strip()
    if len(result) > max_chars:
        result = result[:max_chars] + "\n[...truncated]"
    return result


# phaze-qe6dp: what the Propose page tells the operator is sent to the LLM provider. Each entry is
# (plain-words label, the prompt keys it covers, as dotted paths for nested ones). The disclosure test
# compares these paths with the keys ``build_file_context`` and the proposal task really put in the
# prompt, so a new field fails the build until the page names it.
SENT_FIELD_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("File name", ("original_filename",)),
    ("Full path on the file server", ("original_path",)),
    ("File type and position in the batch", ("file_type", "index")),
    ("Analysis results (BPM, key, mood, style)", ("analysis.bpm", "analysis.musical_key", "analysis.mood", "analysis.style", "analysis.features")),
    (
        "Tags: artist, title, album, year, genre, and every other embedded text tag, comments and lyrics included",
        ("tags.artist", "tags.title", "tags.album", "tags.year", "tags.genre", "tags.raw_tags"),
    ),
    ("Linked companion files (.nfo, .txt): each file's name and its text, cut to a length limit", ("companions.filename", "companions.content")),
    (
        "The tracklist or release you selected: its artist, title, album, genre and year",
        (
            "reviewed_source_tags.artist",
            "reviewed_source_tags.title",
            "reviewed_source_tags.album",
            "reviewed_source_tags.genre",
            "reviewed_source_tags.year",
        ),
    ),
    (
        "The record of that selection: ids, file checksums (SHA-256), agent ids, parser version and revisions",
        (
            "reviewed_source_evidence.availability",
            "reviewed_source_evidence.embedded_revision",
            "reviewed_source_evidence.kind",
            "reviewed_source_evidence.media_agent_id",
            "reviewed_source_evidence.media_sha256",
            "reviewed_source_evidence.observation_id",
            "reviewed_source_evidence.parser_version",
            "reviewed_source_evidence.revision",
            "reviewed_source_evidence.selection_token",
            "reviewed_source_evidence.source_agent_id",
            "reviewed_source_evidence.source_sha256",
            "reviewed_source_evidence.target_mapping.cue_file_ordinal",
            "reviewed_source_evidence.target_mapping.media_id",
            "reviewed_source_evidence.target_mapping.media_sha256",
            "reviewed_source_evidence.target_mapping.source_revision",
            "reviewed_source_evidence.target_mapping.source_sha256",
        ),
    ),
    (
        "The Discogs match you accepted: its id, artist, title and year",
        ("reviewed_discogs_evidence.id", "reviewed_discogs_evidence.artist", "reviewed_discogs_evidence.title", "reviewed_discogs_evidence.year"),
    ),
    (
        "A date read from the file name, with how it was resolved: the raw text, order, scope and the counts behind a learned convention",
        (
            "date_convention.ambiguous_count",
            "date_convention.computed_at",
            "date_convention.confidence",
            "date_convention.contradicting_count",
            "date_convention.convention_id",
            "date_convention.convention_kind",
            "date_convention.convention_value",
            "date_convention.date",
            "date_convention.date_order",
            "date_convention.origin",
            "date_convention.raw",
            "date_convention.scope",
            "date_convention.scope_value",
            "date_convention.source",
            "date_convention.supporting_count",
        ),
    ),
)
SENT_FIELDS_OPTIONAL_IN_A_RUN: frozenset[str] = frozenset({"reviewed_source_tags.album", "reviewed_source_tags.genre"})
"""Listed paths the disclosure test's seeded run may not produce: services/selected_tag_sources.py adds album and genre only
when the selected source's facts carry them, and the seeded cue sheet has neither."""


def llm_provider_name(model: str) -> str | None:
    """The provider LiteLLM maps ``model`` to, resolved locally with no network call; ``None`` when it cannot be."""
    from litellm import get_llm_provider  # noqa: PLC0415 -- litellm is slow to import; only the Propose page needs it

    # LiteLLM prints a provider list to stdout when it rejects a model name; keep that out of the app's output.
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return str(get_llm_provider(model)[1]) or None
    except Exception:
        return None


def build_file_context(
    file_record: FileRecord,
    analysis: AnalysisResult | None,
    companion_contents: list[dict[str, str]],
    metadata: FileMetadata | None = None,
) -> dict[str, object]:
    """Assemble the stable per-file dictionary sent to the provider."""
    analysis_dict: dict[str, object] | None = None
    if analysis is not None:
        analysis_dict = {
            "bpm": analysis.bpm,
            "musical_key": analysis.musical_key,
            "mood": analysis.mood,
            "style": analysis.dominant_style,
            "features": analysis.features,
        }

    tags_dict: dict[str, object] | None = None
    if metadata is not None:
        tags_dict = {
            "artist": metadata.artist,
            "title": metadata.title,
            "album": metadata.album,
            "year": metadata.year,
            "genre": metadata.genre,
            "raw_tags": strip_picture_tags(metadata.raw_tags),
        }

    return {
        "index": 0,
        "original_filename": repair_mojibake(file_record.original_filename),
        "original_path": file_record.original_path,
        "file_type": file_record.file_type,
        "analysis": analysis_dict,
        "tags": tags_dict,
        "companions": companion_contents,
    }


def _date_convention_guidance(files_context: list[dict[str, Any]]) -> str:
    """Return date guidance only when at least one context carries provenance."""
    if any(DATE_CONVENTION_CONTEXT_KEY in context for context in files_context):
        return _DATE_CONVENTION_GUIDANCE
    return ""


async def load_companion_targets(
    session: AsyncSession,
    media_file_id: uuid.UUID,
    task_router: AgentTaskRouter | None = None,
) -> dict[str, list[CompanionReadItem]]:
    """Resolve companion targets by owning agent using database reads only."""
    if task_router is None:
        logger.debug("companion_read_skipped_no_task_router", media_file_id=str(media_file_id))
        return {}

    result = await session.execute(select(FileCompanion).where(FileCompanion.media_id == media_file_id))
    companions = result.scalars().all()
    if not companions:
        return {}

    companion_ids = [comp.companion_id for comp in companions]
    records_result = await session.execute(select(FileRecord).where(FileRecord.id.in_(companion_ids)))
    records_by_id = {rec.id: rec for rec in records_result.scalars().all()}

    by_agent: dict[str, list[CompanionReadItem]] = {}
    for comp in companions:
        rec = records_by_id.get(comp.companion_id)
        if rec is None:
            continue
        by_agent.setdefault(rec.agent_id, []).append(CompanionReadItem(filename=rec.original_filename, path=rec.current_path))

    return by_agent


async def _read_companion_chunk(
    task_router: AgentTaskRouter,
    agent_id: str,
    chunk: list[CompanionReadItem],
    max_chars: int,
    media_file_id: uuid.UUID,
) -> list[dict[str, str]]:
    """Read one wire-bounded companion chunk, degrading a failed read to no context."""
    try:
        queue = task_router.queue_for(agent_id, lane_for_task("read_companion_files"))
        await queue.connect()
        payload = ReadCompanionFilesPayload(agent_id=agent_id, companions=chunk, max_chars=max_chars)
        job_result = await queue.apply("read_companion_files", timeout=_COMPANION_READ_TIMEOUT_S, **payload.model_dump(mode="json"))
    except Exception:
        logger.warning("companion_read_unavailable", agent_id=agent_id, media_file_id=str(media_file_id), exc_info=True)
        return []

    contents: list[dict[str, str]] = []
    for entry in (job_result or {}).get("contents", []):
        cleaned = sanitize_pg_text(clean_companion_content(entry["content"], max_chars))
        contents.append({"filename": sanitize_pg_text(entry["filename"]), "content": cleaned})
    return contents


async def fetch_companion_contents(
    by_agent: dict[str, list[CompanionReadItem]],
    max_chars: int,
    task_router: AgentTaskRouter | None,
    media_file_id: uuid.UUID,
) -> list[dict[str, str]]:
    """Fetch companion text after the caller has released its database session."""
    if task_router is None or not by_agent:
        return []

    contents: list[dict[str, str]] = []
    for agent_id, items in by_agent.items():
        for start in range(0, len(items), _COMPANION_CHUNK):
            chunk = items[start : start + _COMPANION_CHUNK]
            contents.extend(await _read_companion_chunk(task_router, agent_id, chunk, max_chars, media_file_id))

    return contents


async def load_companion_contents(
    session: AsyncSession,
    media_file_id: uuid.UUID,
    max_chars: int,
    task_router: AgentTaskRouter | None = None,
) -> list[dict[str, str]]:
    """Convenience composition of target loading and agent-side companion reads."""
    by_agent = await load_companion_targets(session, media_file_id, task_router=task_router)
    return await fetch_companion_contents(by_agent, max_chars, task_router, media_file_id)
