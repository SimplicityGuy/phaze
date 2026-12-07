"""Pydantic schemas for ``PUT /api/internal/agent/analysis/{file_id}``.

The endpoint idempotently upserts on ``AnalysisResult.file_id``. Optional fields preserve partial-PUT
semantics. Mood carries scores for its bounded summary. Style carries ranked genre scores,
while dominant_style carries the duration-modal label. A score dictionary remains accepted
for rolling-upgrade agents.
"""

from collections.abc import Iterable, Mapping
import logging
import math
from typing import Annotated, Any, Literal
import uuid

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator, model_validator

from phaze.schemas.wire_bounds import INT32_MAX
from phaze.services.analysis_embeddings import (
    decode_embedding,
    record_embedding_drop,
)
from phaze.services.beat_grid import stored_beat_grid
from phaze.services.grid_drops import record_grid_drop
from phaze.services.pg_text import find_pg_unsafe_json_reason
from phaze.services.set_projection import MOOD_ORDER


log = logging.getLogger(__name__)


def _reject_pg_unsafe_json(v: object, info: ValidationInfo) -> object:
    """Shared field_validator body for a dict field bound for `features`/JSONB or dict-summarized
    into a `String` column (phaze-hvve5, site 4).

    ``features`` lands straight into a JSONB column; ``mood`` is reduced to a
    bounded string and ``style`` is stored as JSONB. A NUL nested in a dict key
    or NaN/Infinity value is unsafe for those destinations.
    Neither hazard is caught by a scalar ``Field(ge=..., le=...)`` bound -- those only guard a
    top-level float, never one buried inside a dict value. REJECT (422) rather than silently drop
    the offending key/value: this is analysis data, and silently discarding part of it would make
    the persisted result disagree with what the agent actually computed.
    """
    reason = find_pg_unsafe_json_reason(v)
    if reason is not None:
        raise ValueError(f"{info.field_name} {reason}")
    return v


class AnalysisWindowPayload(BaseModel):
    """One per-window time-series row (ANL-01).

    Two tiers share this shape: fine-tier windows populate ``bpm``/``musical_key``;
    coarse-tier windows populate ``mood``/``style``/``danceability``/``features``.
    All analysis columns are optional so either tier omits the other tier's fields.
    ``tier`` is a ``Literal`` (V5 input-validation control) and the numeric ``ge``
    guards bound malformed payloads at the wire boundary.
    """

    model_config = ConfigDict(extra="forbid")  # strict body parsing

    tier: Literal["fine", "coarse"]
    # window_index has no domain narrower than "an index into a windowed analysis run" -- it maps
    # to analysis_windows.window_index Integer (int4), so the fallback column bound applies
    # (wire_bounds rule 3, phaze-01gh).
    window_index: int = Field(ge=0, le=INT32_MAX)
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(ge=0.0)
    # Fine-tier fields
    bpm: float | None = Field(default=None, ge=0.0)
    # -> analysis_windows.musical_key String(10), rule 1. Written as f"{key} {scale}" by
    # _analyze_fine_windows (services/analysis.py) from essentia's KeyExtractor(profileType="edma").
    # NOT a guess: essentia's own MusicExtractor docs (essentia.upf.edu/tutorial_extractors_
    # musicextractor.html) show tonal.key_edma/key_krumhansl/key_temperley all returning `key`
    # and `scale` as separate descriptors -- `key` is a chromatic note name (<=2 chars: the 12
    # pitch classes A..G#) and `scale` is exactly "major"/"minor" (<=5 chars), never a richer
    # MIREX-style name. Empirically ran `es.KeyExtractor(profileType="edma")` against synthetic
    # C#-major and A-minor triads on this checkout (the installed essentia-tensorflow binary) and
    # got key="C#"/scale="major" and key="A"/scale="minor", confirming the theoretical 2+1+5=8-char
    # max ("C# minor"/"A# major") is what's actually produced. The aggregate (non-window) value
    # (`aggregate_key` in services/analysis.py) picks one of the SAME per-window strings unchanged
    # (duration-weighted mode) -- it never appends the profile name or key-strength, so no richer
    # value reaches AnalysisWritePayload.musical_key via job_runner.py/tasks/functions.py either.
    # The column is tight but not too narrow for the data it actually receives (phaze-ty0o
    # investigation), so the wire is capped to match rather than the column widened.
    musical_key: str | None = Field(default=None, max_length=10)
    # Coarse-tier fields
    # -> analysis_windows.mood String(50), rule 1. derive_mood (services/analysis.py) returns one
    # of the fixed `_MOOD_SET_NAMES` values with the "mood_" prefix stripped -- all seven are
    # essentia's standard BINARY mood classifiers (mood_happy/mood_sad/etc., each a 3-variant
    # musicnn/vggish head per `_make_standard_set`), not the multi-word MIREX mood-cluster head
    # (which this codebase does not use anywhere in MODEL_SETS). Longest label is
    # "electronic"/"aggressive" at 10 chars, well inside the column.
    mood: str | None = Field(default=None, max_length=50)
    # -> analysis_windows.style String(50), rule 1. derive_style (services/analysis.py) returns the
    # top genre_discogs400 label from `GENRE_MODEL` (filename="discogs-effnet-bs64-1", the
    # discogs-effnet head -- NOT the newer discogs519 taxonomy, which would need re-checking if
    # ever swapped in), with "---" replaced by "/". MEASURED directly against the model's own class
    # list metadata (essentia.upf.edu/models/feature-extractors/discogs-effnet/discogs-effnet-
    # bs64-1.json, 400 classes): the longest raw label is "Folk, World, & Country---Canzone
    # Napoletana" at 43 characters (== 43 bytes; 11 labels are non-ASCII but none is the longest,
    # so byte width never exceeds char width here) -- after the "---"->"/" substitution (-2 chars)
    # the stored value tops out at 41 chars, comfortably inside String(50). Postgres varchar(N) and
    # Pydantic `max_length` both count characters, not encoded bytes, so the non-ASCII labels are
    # not a separate risk even before that margin.
    style: str | None = Field(default=None, max_length=50)
    danceability: float | None = Field(default=None, ge=0.0, le=1.0)
    features: dict | None = None

    _reject_pg_unsafe_features = field_validator("features", mode="after")(_reject_pg_unsafe_json)


class StyleScore(BaseModel):
    """One validated style candidate in the file-level ranked array."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=50)
    score: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)

    _reject_pg_unsafe_name = field_validator("name", mode="after")(_reject_pg_unsafe_json)


class SubwindowPayload(BaseModel):
    """One 15 s mood slice of a coarse window (``analysis_subwindow``; docs/design/0026-subwindow-mood-and-beat-grid.md).

    ``mood_scores`` is positional in ``MOOD_ORDER`` and ``None`` for a slice no patch centre falls in.
    """

    model_config = ConfigDict(extra="forbid")

    window_index: int = Field(ge=0, le=INT32_MAX)
    sub_index: int = Field(ge=0, le=INT32_MAX)
    start_sec: float = Field(ge=0.0, allow_inf_nan=False)
    end_sec: float = Field(ge=0.0, allow_inf_nan=False)
    # Finite like every other float on the wire (phaze-7hcgn.5 finding G): NaN or inf reaches the float[] column and
    # every mean the river and the segments take over it.
    mood_scores: list[Annotated[float, Field(allow_inf_nan=False)] | None] | None = Field(default=None, max_length=len(MOOD_ORDER))

    @model_validator(mode="after")
    def _span_and_vector_shape(self) -> "SubwindowPayload":
        if self.end_sec <= self.start_sec:
            raise ValueError("end_sec must be greater than start_sec")
        if self.mood_scores is not None and len(self.mood_scores) != len(MOOD_ORDER):
            raise ValueError(f"mood_scores must hold {len(MOOD_ORDER)} values (MOOD_ORDER) or be null")
        return self


# DoS bounds on work-per-request (wire_bounds rule 7), not column widths: 15 s slices of a 24 h file are 5,760;
# a 24 h file at 300 BPM is 432,000 beats.
MAX_SUBWINDOWS = 50000
MAX_BEATS = 600000
MAX_BEAT_GAPS = 50000


class BeatGridPayload(BaseModel):
    """A file's stitched beat grid (``analysis_beat_grid``). ``beat_count`` is derived server-side, never sent."""

    model_config = ConfigDict(extra="forbid")

    beats: list[float] = Field(max_length=MAX_BEATS)
    gaps: list[list[float]] = Field(default_factory=list, max_length=MAX_BEAT_GAPS)

    @field_validator("beats")
    @classmethod
    def _beats_ascending_and_stored(cls, value: list[float]) -> list[float]:
        # Raises ValueError (422) on a duplicate/backwards beat; rounding is idempotent on an agent's already-rounded values.
        # Whole-list checks in C (phaze-7hcgn.4): this runs synchronously in the request path on up to MAX_BEATS beats.
        if not all(map(math.isfinite, value)) or (value and min(value) < 0.0):
            raise ValueError("beats must be finite and non-negative")
        return stored_beat_grid(value)

    @field_validator("gaps")
    @classmethod
    def _gaps_are_spans(cls, value: list[list[float]]) -> list[list[float]]:
        for span in value:
            if len(span) != 2 or not all(math.isfinite(x) and x >= 0.0 for x in span) or span[1] <= span[0]:
                raise ValueError("each gap must be a [start_sec, end_sec] pair with end > start")
        return value


#: One embedding per COARSE window: a DoS bound on work-per-request (wire_bounds rule 7), not a storage limit. A 24 h file at
#: 180 s coarse windows is 480, so 5,000 admits ten times that; at ~3.4 kB a window the largest body is ~17 MB.
MAX_EMBEDDING_WINDOWS = 5000
#: base64 of 1280 float16 values: ceil(2560 / 3) * 4 characters. The cap refuses a longer string before it is decoded.
EMBEDDING_VECTOR_CHARS = 3416


class EmbeddingWindowPayload(BaseModel):
    """One coarse window's pooled embedding on the wire: its index and base64 little-endian float16 bytes."""

    model_config = ConfigDict(extra="forbid")

    window_index: int = Field(ge=0, le=INT32_MAX)
    vector: str = Field(max_length=EMBEDDING_VECTOR_CHARS)

    @field_validator("vector")
    @classmethod
    def _vector_decodes_to_the_fixed_shape(cls, value: str) -> str:
        decode_embedding(value)  # ValueError (422) on bad base64 or a wrong byte length, so storage can never see one
        return value


class EmbeddingsPayload(BaseModel):
    """The ``embeddings`` value of ``analyze_file``'s result, as the completion PUT carries it."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, max_length=64)  # analysis_embedding.model is String(64)
    output: str | None = Field(default=None, max_length=64)
    dim: Literal[1280] = 1280  # == EMBEDDING_DIM; pinned by test_embedding_wire_literals_match_the_codec
    format: Literal["float16le-base64"] = "float16le-base64"
    windows: list[EmbeddingWindowPayload] = Field(max_length=MAX_EMBEDDING_WINDOWS)

    @field_validator("windows")
    @classmethod
    def _window_indexes_are_unique(cls, value: list[EmbeddingWindowPayload]) -> list[EmbeddingWindowPayload]:
        if len({w.window_index for w in value}) != len(value):
            raise ValueError("embedding window indexes must be unique")
        return value


def grid_payload_fields(result: Mapping[str, Any]) -> dict[str, Any]:
    """The optional grid fields of an :class:`AnalysisWritePayload`, from an ``analyze_file`` result.

    Both producers (the worker lane's ``process_file`` and the pod lane's job runner) build their PUT body
    through this one helper (phaze-7hcgn.4). The keys are present only when the child ran with
    ``include_grids`` (phaze-ek9zf; an older child image omits both). A field is set ONLY when present: an
    unset field is dropped by ``exclude_unset``, so a run without grids sends exactly the body it always
    did (a ``null`` key would be an unknown field to a server that predates them).

    **A grid that fails validation is dropped, never fatal (phaze-7hcgn.5 finding A).** This runs after a finished,
    possibly hours-long analysis; letting a grid's ``ValidationError`` escape would abort the whole completion payload.
    So each grid is validated through :class:`AnalysisWritePayload`'s OWN field (every constraint the server applies,
    the wire caps included) in its own scope: a malformed sub-window row drops that coarse window's rows, a list over
    the wire cap drops the sub-windows, a malformed beat grid drops the beat grid -- each logged and counted on
    ``phaze.analysis.grids.dropped`` -- and the windows, bpm, key and mood go out exactly as without grids.
    """
    fields: dict[str, Any] = {}
    raw_subwindows = result.get("subwindows")
    if isinstance(raw_subwindows, list):
        subwindows = _valid_subwindows(raw_subwindows)
        if subwindows is not None:
            fields["subwindows"] = subwindows
    raw_beat_grid = result.get("beat_grid")
    if isinstance(raw_beat_grid, dict):
        try:
            fields["beat_grid"] = AnalysisWritePayload.model_validate({"beat_grid": raw_beat_grid}).beat_grid
        except ValidationError as exc:
            record_grid_drop("payload", f"the file's beat_grid failed validation ({exc.error_count()} error(s))")
    return fields


def decodable_duration_payload_fields(result: Mapping[str, Any]) -> dict[str, Any]:
    """The optional ``decodable_duration_sec`` field of an :class:`AnalysisWritePayload`, from an ``analyze_file`` result.

    ``analyze_file`` sets the key only for a file whose audio stopped decoding before its probed duration (phaze-sx6xf).
    Like the grids, the field is sent ONLY when present, so every other run sends exactly the body it always did (a
    ``null`` key would be an unknown field to a server that predates it). A value the wire would refuse is dropped and
    logged, never fatal: this runs after a finished analysis, and a 422 on the completion PUT is terminal.
    """
    raw = result.get("decodable_duration_sec")
    if raw is None:
        return {}
    try:
        value = AnalysisWritePayload.model_validate({"decodable_duration_sec": raw}).decodable_duration_sec
    except ValidationError as exc:
        log.warning("decodable_duration_sec %.50r dropped: %d wire validation error(s); the analysis is unaffected", raw, exc.error_count())
        return {}
    return {"decodable_duration_sec": value}


def embedding_payload_fields(result: Mapping[str, Any]) -> dict[str, Any]:
    """The optional ``embeddings`` field of an :class:`AnalysisWritePayload`, from an ``analyze_file`` result (phaze-qijoh).

    Present only when the child ran with ``include_embeddings`` and assembled the key. Like a grid, an embeddings
    value that fails validation is DROPPED, never fatal: it runs after a finished, possibly hours-long analysis, and
    embeddings are secondary data. The drop is logged and counted on ``phaze.analysis.embeddings.dropped``
    (``assembly``), and the windows, aggregates and grids go out exactly as without it.

    **The agent half of the window-match rule (phaze-t04h6.4).** The server refuses embeddings that name a coarse
    window the PUT does not carry, and a 422 on the completion is terminal. So only the embeddings whose coarse window
    is in the same result's ``windows`` are kept; any other is dropped here (``assembly``, counted per window) and the
    PUT always passes ``AnalysisWritePayload._embeddings_name_this_puts_coarse_windows``. ``analyze_file`` builds its
    embeddings from the coarse windows it returns, so on a healthy run nothing is dropped.
    """
    raw = result.get("embeddings")
    if not isinstance(raw, dict):
        return {}
    try:
        embeddings = EmbeddingsPayload.model_validate(raw)
    except ValidationError as exc:
        record_embedding_drop("assembly", f"the file's embeddings failed wire validation ({exc.error_count()} error(s))")
        return {}
    raw_windows = result.get("windows")
    coarse = _coarse_window_indexes(raw_windows) if isinstance(raw_windows, list) else set()
    stray = sorted(w.window_index for w in embeddings.windows if w.window_index not in coarse)
    if stray:
        record_embedding_drop("assembly", f"embeddings of coarse window(s) {stray[:10]} the result does not carry", count=len(stray))
        embeddings = embeddings.model_copy(update={"windows": [w for w in embeddings.windows if w.window_index in coarse]})
    return {"embeddings": embeddings}


def _valid_subwindows(rows: list[Any]) -> list[SubwindowPayload] | None:
    """The rows that validate, minus every row of a coarse window any of whose rows does not; ``None`` drops them all."""
    built: list[tuple[int | None, SubwindowPayload | None]] = []
    bad_windows: set[int | None] = set()
    for row in rows:
        raw_window = row.get("window_index") if isinstance(row, dict) else None
        window = raw_window if isinstance(raw_window, int) and not isinstance(raw_window, bool) else None
        try:
            built.append((window, SubwindowPayload.model_validate(row)))
        except ValidationError:
            bad_windows.add(window)
            built.append((window, None))
    if None in bad_windows:  # a row that cannot even name its window: no way to drop only that window's rows
        record_grid_drop("payload", "the file's subwindows (a row with no readable window_index)")
        return None
    if bad_windows:
        record_grid_drop("payload", f"sub-window rows of coarse window(s) {sorted(w for w in bad_windows if w is not None)}", count=len(bad_windows))
    kept = [model for window, model in built if model is not None and window not in bad_windows]
    try:
        return AnalysisWritePayload.model_validate({"subwindows": kept}).subwindows
    except ValidationError as exc:
        record_grid_drop("payload", f"the file's subwindows failed validation as a list ({exc.error_count()} error(s))")
        return None


class AnalysisWritePayload(BaseModel):
    """Audio analysis upsert body. All optional -- partial-PUT preserves unset fields."""

    model_config = ConfigDict(extra="forbid")  # D-26 -- strict body parsing

    bpm: float | None = Field(default=None, ge=0.0)
    # -> analysis_results.musical_key String(10), rule 1. Same essentia KeyExtractor provenance,
    # same empirically-confirmed 8-char max ("C# minor"/"G# major"), as AnalysisWindowPayload.musical_key
    # above -- the column is tight but sufficient for the data it actually receives (phaze-ty0o
    # investigation), so the wire is capped to match rather than the column widened.
    musical_key: str | None = Field(default=None, max_length=10)
    mood: dict[str, float] | None = None
    # New agents send duration-weighted scores plus a separate modal label. Dict/string inputs
    # remain accepted for callbacks from older agents during a rolling upgrade.
    style: list[StyleScore] | dict[str, float] | str | None = None
    dominant_style: str | None = Field(default=None, max_length=50)

    _reject_pg_unsafe_mood_style = field_validator("mood", "style", "dominant_style", mode="after")(_reject_pg_unsafe_json)

    @field_validator("style", mode="after")
    @classmethod
    def _style_label_fits_column(cls, value: list[StyleScore] | str | dict[str, float] | None) -> list[StyleScore] | str | dict[str, float] | None:
        if isinstance(value, list):
            if len({item.name for item in value}) != len(value):
                raise ValueError("style names must be unique")
            return sorted(value, key=lambda item: (-item.score, item.name))
        if isinstance(value, str):
            label = value
        elif isinstance(value, dict) and value:
            label = sorted(value.items(), key=lambda item: (-item[1], item[0]))[0][0]
        else:
            label = None
        if label is not None and len(label) > 50:
            raise ValueError("style label exceeds the 50-character storage limit")
        return value

    danceability: float | None = Field(default=None, ge=0.0, le=1.0)
    energy: float | None = Field(default=None, ge=0.0, le=1.0)
    # Windowed-analysis progress counts (the four-field contract analyze_file
    # returns; phaze-w55w1 dropped the fifth, `sampled`, with the window caps).
    # These land in dedicated `analysis` columns -- the router adds them
    # to `_ANALYSIS_COLUMN_FIELDS` so they do NOT funnel into `features` JSONB. All
    # optional so partial-PUT preserves unset counts. Bounded by the SAME
    # realistic-windows-per-file domain as `windows` below (a 24h file at 30s
    # windows is ~2,880 fine windows; 50000 is generous) rather than the wider
    # int32 column fallback -- a count can never legitimately exceed the number of
    # windows a run could produce (wire_bounds rule 3, phaze-01gh).
    fine_windows_analyzed: int | None = Field(default=None, ge=0, le=50000)
    fine_windows_total: int | None = Field(default=None, ge=0, le=50000)
    coarse_windows_analyzed: int | None = Field(default=None, ge=0, le=50000)
    coarse_windows_total: int | None = Field(default=None, ge=0, le=50000)
    # phaze-sx6xf: seconds of audio that decode, sent ONLY when the decode stopped before the probed (header-estimated)
    # duration; the counts above are then over this length. Bounded by the same windows domain: 50000 fine windows of
    # 30 s (wire_bounds rule 3). Absent on a windows-replacing PUT means "this run decoded to the end": the router clears it.
    decodable_duration_sec: float | None = Field(default=None, gt=0.0, le=1_500_000.0, allow_inf_nan=False)

    # Compatibility shim; remove only after every pre-window-cap-removal analysis has drained.
    @model_validator(mode="before")
    @classmethod
    def _drop_removed_sampled_key(cls, data: Any) -> Any:
        """Accept-and-discard the retired ``sampled`` coverage flag.

        ``sampled`` was True when a file's windows had been strided down to the  caps.
        The caps were removed under ``docs/design/0007-windowed-analysis.md`` and migration 060 dropped the column, so
        there is nothing left for the field to mean or to land in.

        **Why tolerate it instead of letting ``extra="forbid"`` reject it.** This is the
        completion PUT — the callback an agent or burst pod makes at the END of an analysis
        that may have been running for HOURS. During a rolling upgrade the control plane is new
        while in-flight agents and already-dispatched Kueue pods are still on the old image, and
        every one of them will send ``"sampled": <bool>`` when it finishes. A 422 there does not
        retry into correctness: it discards a completed multi-hour analysis, and
        ``FAILURE_IS_TERMINAL[ANALYZE]`` means the file does not simply come back around.
        Dropping the key costs a datum that is already meaningless.

        **Remove this shim when** no pre-phaze-w55w1 agent image or dispatched burst pod can
        still be running — i.e. after every agent has been restarted onto the new image and the
        longest in-flight analysis dispatched before the upgrade has drained.
        """
        if isinstance(data, dict) and "sampled" in data:
            data = {k: v for k, v in data.items() if k != "sampled"}
        return data

    # Per-window time-series. `| None` default preserves the partial-PUT
    # contract (router only replaces windows when this is not None).

    # `max_length` here is a DoS bound on work-per-request, NOT a column width and NOT a
    # storage-path limit (wire_bounds rule 7 -- do not "correct" it to either). It bounds the
    # memory and time one PUT can demand; 50000 windows is ~17 days of audio at 30s fine
    # windows, so it cannot refuse a real recording (a 24h file is ~2,880 fine windows).

    # phaze-syxv: this cap USED to be a lie. The storage path persisted every window in one
    # multi-row VALUES, which PostgreSQL's int16 Bind parameter count caps at 2,730 rows for
    # this model -- so a payload well under 50000 (and under the 2,880 cited above) died with
    # an asyncpg InterfaceError, and because FAILURE_IS_TERMINAL[ANALYZE] that discarded hours
    # of analysis permanently. The router now chunks the insert (services/bulk_insert.py), so
    # the wire cap is once again a statement about work-per-request only, and the whole range
    # this field admits is actually storable.
    windows: list[AnalysisWindowPayload] | None = Field(default=None, max_length=50000)

    # Sub-window mood and the beat grid (phaze-ek9zf, docs/design/0026-subwindow-mood-and-beat-grid.md). OPTIONAL, so an
    # agent on the previous image (which never sends them) posts a valid payload: absent = this run produced none: the
    # router deletes the stored rows whenever it replaces the windows (they belong to the run that wrote the windows); present = replace wholesale.
    subwindows: list[SubwindowPayload] | None = Field(default=None, max_length=MAX_SUBWINDOWS)
    beat_grid: BeatGridPayload | None = None
    # Per-window embeddings (phaze-qijoh). OPTIONAL: an agent on the previous image never sends them. Like the grids,
    # they belong to the run that wrote the windows: absent = this run produced none, so the router deletes the stored
    # rows whenever it replaces the windows; present = replace wholesale.
    embeddings: EmbeddingsPayload | None = None

    @model_validator(mode="after")
    def _embeddings_name_this_puts_coarse_windows(self) -> "AnalysisWritePayload":
        """Embeddings ride only with the windows they were computed over (phaze-t04h6.4).

        An embedding is one coarse window's vector, so a PUT carrying embeddings must carry its windows, and every
        embedding's ``window_index`` must be one of this PUT's coarse windows. Anything else would store a vector
        against a window the run did not produce, and is refused here, before the router writes anything. The agent
        never sends such a body: :func:`embedding_payload_fields` keeps only the embeddings whose coarse window the
        same result carries, so this refusal is the server's backstop, not a path a healthy agent can reach (a 422
        here is terminal for the completion under ``FAILURE_IS_TERMINAL``).
        """
        if self.embeddings is None:
            return self
        if self.windows is None:
            raise ValueError("embeddings require the windows they were computed over in the same PUT")
        stray = sorted({w.window_index for w in self.embeddings.windows} - _coarse_window_indexes(self.windows))
        if stray:
            raise ValueError(f"embeddings name coarse window(s) this PUT does not carry: {stray[:10]}")
        return self


def _coarse_window_indexes(windows: Iterable[Any]) -> set[int]:
    """The ``window_index`` of every coarse-tier window in ``windows`` (payload models or the result's plain dicts)."""
    indexes: set[int] = set()
    for window in windows:
        tier = window.get("tier") if isinstance(window, Mapping) else getattr(window, "tier", None)
        index = window.get("window_index") if isinstance(window, Mapping) else getattr(window, "window_index", None)
        if tier == "coarse" and isinstance(index, int) and not isinstance(index, bool):
            indexes.add(index)
    return indexes


class AnalysisWriteResponse(BaseModel):
    """Minimal echo response confirming the upsert."""

    # Minimal echo response confirming the upsert (D-26 success body).

    agent_id: str
    file_id: uuid.UUID


class AnalysisProgressPayload(BaseModel):
    """Counter-only mid-flight progress body."""

    # Counter-only mid-flight progress body (D-01/D-02; widened phaze-bp9kz).
    #
    #     Carries the window counts that advance during an in-flight analysis run. The two fine
    #     fields are REQUIRED (no ``| None``, no default) -- a progress POST always carries both
    #     (the START call sends ``fine_windows_analyzed=0, fine_windows_total=N``; bumps send
    #     ``fine_windows_analyzed=k, fine_windows_total=N``). ``extra='forbid'`` rejects any
    #     attempt to ride an ``agent_id``/``file_id`` along in the body (AUTH-01, T-57.1-02 -> 422
    #     at the route); the ``ge=0``/``le=50000`` bound malformed counts at the wire boundary --
    #     same realistic-windows-per-file domain as ``AnalysisWritePayload.fine_windows_analyzed``/
    #     ``.fine_windows_total`` (wire_bounds rule 3, phaze-01gh): these land in the same
    #     ``analysis_results`` int4 counter columns, so an out-of-range value would otherwise
    #     raise Postgres ``NumericValueOutOfRange`` unhandled, and here the abort happens BEFORE
    #     the ledger clear, re-queuing the file.
    #
    #     **phaze-bp9kz supersedes the prior fine-only scope cut (WORK-04).** That cut
    #     left the coarse tier -- 50.7 to 94.69% of wall clock, duration-dependent, phaze-zaf2l §3b
    #     / phaze-bg115 -- invisible on this channel, so the in-flight bar read a false 100% for
    #     the rest of every run. ``coarse_windows_analyzed``/``coarse_windows_total`` are ADDITIVE
    #     fields, ``int | None`` with a ``None`` default rather than required: a job pod running an
    #     older image during a rolling upgrade (the same tolerance ``AnalysisWritePayload``'s
    #     ``sampled``-drop shim documents) sends only the two fine fields, which still validates,
    #     and the router leaves the coarse columns untouched on that POST rather than clobbering
    #     them with a false ``0``. A fully-upgraded pod always sends both (real counts, ``0``
    #     before the coarse tier begins) -- see ``job_runner._make_progress_cb`` /
    #     ``tasks.functions._run_analysis_with_progress``.
    #

    model_config = ConfigDict(extra="forbid")  # strict body parsing -- forged agent_id/file_id -> 422

    fine_windows_analyzed: int = Field(ge=0, le=50000)
    fine_windows_total: int = Field(ge=0, le=50000)
    coarse_windows_analyzed: int | None = Field(default=None, ge=0, le=50000)
    coarse_windows_total: int | None = Field(default=None, ge=0, le=50000)
    coarse_work_percent: int | None = Field(default=None, ge=0, le=99)
    # The coarse_work heartbeat's done/total behind coarse_work_percent (phaze-s03fz); additive, an older agent sends neither.
    coarse_work_done: int | None = Field(default=None, ge=0, le=1000000)
    coarse_work_total: int | None = Field(default=None, ge=0, le=1000000)


class AnalysisProgressResponse(BaseModel):
    """Minimal echo confirming the counter-only progress upsert.

    Mirrors ``AnalysisWriteResponse`` verbatim: ``agent_id`` comes from the auth
    dep (NEVER the body) and ``file_id`` is the PATH value.
    """

    agent_id: str
    file_id: uuid.UUID


class AnalysisFailurePayload(BaseModel):
    """Terminal analysis-failure report body."""

    # Terminal analysis-failure report body.
    #
    #     The Postgres-free worker POSTs this to ``/analysis/{file_id}/failed`` when
    #     windowed analysis terminally fails (timeout / crash / error). ``reason`` is a
    #     ``Literal`` so the wire can only carry the three classifications; ``error`` is
    #     a bounded free-text detail string (``max_length`` caps the DoS-via-huge-string
    #     threat, T-43-06). ``extra='forbid'`` rejects any attempt to smuggle an
    #     ``agent_id``/``file_id`` in the body (AUTH-01).

    model_config = ConfigDict(extra="forbid")

    attempt_enqueued_at: AwareDatetime | None = None
    reason: Literal["timeout", "crashed", "error"]
    error: str | None = Field(default=None, max_length=2000)


class AnalysisFailureResponse(BaseModel):
    """Minimal echo confirming the terminal-failure report."""

    agent_id: str
    file_id: uuid.UUID


class PresignDownloadMetadata(BaseModel):
    """Optional display-metadata block threaded through ``PresignDownloadResponse``."""

    # Optional display-metadata block threaded through ``PresignDownloadResponse`` (phaze-sfbx.1).
    #
    #     The Postgres-less one-shot pod (``job_runner.py``) knows only ``PHAZE_JOB_FILE_ID`` and the
    #     presign response -- it has no human-readable identity to print in its startup banner
    #     (phaze-sfbx.3 consumes this block for that banner, OBS-02). Populated SERVER-side by the
    #     presign-download handler from the ``FileRecord`` + ``CloudJob`` rows it ALREADY loads for the
    #     existing readiness gating (design decision 1, epic phaze-sfbx), plus one narrow extra select
    #     against ``FileMetadata.duration`` (a separate 1:1-with-files table the handler otherwise
    #     never touches) -- neither of which changes the auth gating or the 404/409 readiness paths,
    #     which are both fully resolved before either query runs.
    #
    #     Every field is individually optional so a partially-populated control-plane row degrades
    #     field-by-field instead of omitting the whole block: a ``CloudJob`` with no ``backend_id``
    #     stamped yet (D-06 shipped it with no backfill) yields ``backend_id=None``, and a
    #     file with no ``FileMetadata`` row yet (extraction is operator-triggered, MANUAL-META --
    #     D-06) yields ``duration_sec=None``. The pod tolerates unknown additive keys
    #     (``extra='ignore'``) for the same rolling-deploy forward-compat reason as the parent response.
    #

    model_config = ConfigDict(extra="ignore")

    # Human-readable filename (FileRecord.original_filename).
    original_filename: str | None = None
    # Source path/origin on the owning agent's filesystem (FileRecord.current_path).
    current_path: str | None = None
    # Source agent/fileserver identity that owns the file (FileRecord.agent_id).
    source_agent_id: str | None = None
    # Track/clip duration in seconds (FileMetadata.duration). None until metadata extraction has
    # run for this file (MANUAL-META, operator-triggered) or if no metadata row exists at all.
    duration_sec: float | None = None
    # File size in bytes (FileRecord.file_size).
    file_size: int | None = None
    # Registry bucket id the object was staged into (CloudJob.staging_bucket) -- the same value
    # the presign handler resolves via `s3_staging.resolve_bucket_config`.
    staging_bucket: str | None = None
    # Config-derived backend/cluster registry id stamped at dispatch (CloudJob.backend_id,
    # D-06). NULLABLE with no backfill -- rows written before  never got one.
    backend_id: str | None = None


class PresignDownloadResponse(BaseModel):
    """Presign-download response consumed by the DB-less one-shot pod."""

    # Presign-download response consumed by the DB-less one-shot pod (KJOB-02).

    # Presign-download response consumed by the DB-less one-shot pod (KJOB-02).
    #
    #     The control plane mints a short-TTL presigned GET URL for a file's bytes and
    #     returns it alongside ``expected_sha256`` -- the ONLY hash a Postgres-free pod
    #     can integrity-verify the download against (Pitfall 3). ``expected_sha256`` is
    #     sourced server-side from ``FileRecord.sha256_hash``, exactly as
    #     ``ProcessFilePayload.expected_sha256`` is pinned in v5.0. ``expected_sha256`` is
    #     required so a response missing the integrity hash fails validation rather than
    #     silently disabling the verify step.
    #
    #     NOTE: the SERVER side (POST /api/internal/agent/files/{file_id}/presign-download)
    #     ships in  (KSTAGE-03).  defines and unit-tests the CLIENT-consumed
    #     shape only.
    #
    #     Forward-compat (cloud-analyze-empty-no-ext specialist review): this is a
    #     RESPONSE-only model the pod TRUSTS from the control plane -- NOT an attacker-facing
    #     request body -- so it must use ``extra='ignore'`` (Pydantic's default), NOT
    #     ``extra='forbid'``. During a rolling deploy the control plane may ship a NEWER
    #     schema first (e.g. an additive ``audio_ext`` key) while an OLDER Kueue Job pod
    #     still runs the previous image. With ``extra='forbid'`` that additive-but-backward-
    #     compatible field would raise ``ValidationError`` on ``model_validate`` -> the pod's
    #     presign call fails -> EXIT_DOWNLOAD (10, fail-fast, no retry), permanently failing
    #     every file for the rollout window. Tolerating unknown additive fields keeps old
    #     pods forward-compatible. (The request-body models KEEP ``extra='forbid'`` -- there
    #     it guards against smuggled ``agent_id``/``file_id``.)
    #
    #     phaze-sfbx.1: ``metadata`` is a further OPTIONAL, ADDITIVE block (see
    #     ``PresignDownloadMetadata``) carrying human-readable display identity for the pod's console
    #     banner (phaze-sfbx.3). It defaults to ``None`` so an older pod build that doesn't know the
    #     field simply never reads it, and a newer pod against an older control plane that never sends
    #     it degrades to a UUID-only banner rather than failing.
    #

    model_config = ConfigDict(extra="ignore")  # forward-compat: tolerate additive fields from a newer control plane (rollout skew)

    download_url: str
    # Constrain to a 64-char lowercase-hex sha256 digest. ``compute_sha256``
    # returns lowercase hex and ``FileRecord.sha256_hash`` is stored lowercase,
    # so a server-side format skew (uppercase/prefixed/short) fails validation
    # at the wire boundary rather than silently tripping every download as an
    # integrity mismatch (exit 11) with no diagnostic (IN-02).
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # The file's real audio extension WITHOUT a leading dot (e.g. ``"mp3"``,
    # ``"m4a"``, ``"ogg"``), sourced server-side from ``FileRecord.file_type``.
    # The Postgres-less pod names its downloaded temp file ``<file_id>.<audio_ext>``
    # so essentia's EXTENSION-BASED format detection (``es.MetadataReader``) can
    # decode it. The staged S3 key carries no extension, so without this the pod
    # would fall back to ``.audio`` — undecodable by essentia → duration 0 → 0
    # windows → a silent EMPTY-but-"successful" analysis (cloud-analyze-empty-no-ext).
    # Optional (default None) so an older control plane that omits it degrades to
    # the URL-suffix fallback rather than failing response validation on rollout.
    audio_ext: str | None = Field(default=None, max_length=10)
    # phaze-sfbx.1: optional display-identity block for the pod's console banner.
    # Absent (None) against an older control plane -- the pod (AgentClient.request_download_url)
    # must degrade to a UUID-only banner without error, never fail response validation.
    metadata: PresignDownloadMetadata | None = Field(default=None)
