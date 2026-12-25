"""AnalysisResult model - audio analysis results."""

from datetime import datetime
import uuid

from sqlalchemy import REAL, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, String, Text, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from phaze.models.base import Base, TimestampMixin
from phaze.services.set_projection import camelot_code


class AnalysisResult(TimestampMixin, Base):
    """Audio analysis results for a file (1:1 with files)."""

    __tablename__ = "analysis"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    file_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("files.id"), unique=True, nullable=False)
    bpm: Mapped[float | None] = mapped_column(Float, nullable=True)
    musical_key: Mapped[str | None] = mapped_column(String(10), nullable=True)
    mood: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Queryable ranked file-level genre scores. Entries have {name, score} wire shape.
    style: Mapped[list[dict[str, str | float]] | None] = mapped_column(JSONB, nullable=True)
    # Duration-modal top label from coarse windows; grouping/similarity use this discrete category.
    dominant_style: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    features: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Windowed-analysis progress counts (migration 021; `sampled` dropped by migration 060,
    # phaze-w55w1). All nullable: pre-43 rows and empty-body PUTs leave them NULL. These are
    # dedicated columns so the counts from analyze_file never funnel into `features`. Since
    # analysis is exhaustive they express PROGRESS, not a coverage gap: `analyzed` equals `total`
    # on a healthy file and falls short only where individual windows failed to decode.
    fine_windows_analyzed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fine_windows_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    coarse_windows_analyzed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    coarse_windows_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # phaze-sx6xf, migration 101: seconds of audio that actually decode, set ONLY when the decode stopped before the
    # probed (header-estimated) duration -- an mp3 whose stream turns undecodable part-way. The window totals above are
    # then counted over THIS length. NULL for every file that decodes to its end. metadata.duration keeps the estimate.
    # Re-analysis routing and remote lookup read this first (phaze-d164i).
    decodable_duration_sec: Mapped[float | None] = mapped_column(Float, nullable=True)
    # In-flight model-sweep/assembly progress, separate from successfully analyzed windows.
    coarse_work_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The "coarse_work" heartbeat's done/total that coarse_work_percent is computed from (migration 094,
    # phaze-s03fz); NULL for rows written before it or by an agent that does not send them.
    coarse_work_done: Mapped[int | None] = mapped_column(Integer, nullable=True)
    coarse_work_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # NULL while a partial in-flight
    # row exists (D-03 upserts one at analysis START); stamped via func.now() ONLY in the
    # put_analysis completion branch that flips FileState.ANALYZED. The proposal convergence
    # gate requires this IS NOT NULL so a partial row can never leak in with NULL aggregates.
    analysis_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Nullable analyze-stage failure markers stay on the 1:1 output table
    # (NOT a generic stage_failure table -- preserves the <=1-row-per-file invariant). Stamped by the
    # go-forward writer + backfilled from FileState.ANALYSIS_FAILED; analysis_completed_at stays NULL
    # for a failed row so the future done-over-failed precedence holds.
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Partial indexes mirror the migration with
    # byte-identical names + normalized IS-NOT-NULL predicate text -- the ORM half of the
    # empty-autogenerate-diff contract. AnalysisResult had no __table_args__ before this phase.
    # The analyze stage is done XOR failed, never both. Mirrored
    # here with the BARE name -- the ck_%(table_name)s_%(constraint_name)s convention renders it as
    # ck_analysis_analysis_completed_xor_failed, matching what migration 033 creates (the ORM half of
    # the empty-autogenerate-diff contract).
    # A partial btree ON THE VALUE of ``analysis_completed_at`` (not just
    # ``ix_analysis_completed``'s existence-only file_id index above) so the lane cards' rolling-24h
    # PROCESSED count (``analysis_completed_at >= :cutoff``) and the lifetime count (both gated
    # ``IS NOT NULL`` first) get an efficient range scan instead of a sequential one as the table grows
    # (acceptance rule 7; see the bead's COST design note). Byte-identical name + predicate text to what
    # migration 058 creates -- the ORM half of the empty-autogenerate-diff contract, same convention as
    # the two indexes above.
    __table_args__ = (
        Index("ix_analysis_style_gin", "style", postgresql_using="gin", postgresql_ops={"style": "jsonb_path_ops"}),
        Index("ix_analysis_completed", "file_id", postgresql_where=text("analysis_completed_at IS NOT NULL")),
        Index("ix_analysis_failed", "file_id", postgresql_where=text("failed_at IS NOT NULL")),
        Index("ix_analysis_completed_at_when", "analysis_completed_at", postgresql_where=text("analysis_completed_at IS NOT NULL")),
        CheckConstraint("NOT (analysis_completed_at IS NOT NULL AND failed_at IS NOT NULL)", name="analysis_completed_xor_failed"),
    )


class AnalysisWindow(TimestampMixin, Base):
    """Per-window time-series analysis row for a file (1:many with files).

    Unlike the 1:1 :class:`AnalysisResult` aggregate, a single file owns many
    window rows, so ``file_id`` is indexed but NOT unique. It carries
    ``ON DELETE CASCADE`` (the only CASCADE FK in this module) so deleting a file
    removes its windows without leaving orphans. Migration 018 creates this table
    additively and leaves ``AnalysisResult``/``analysis`` structurally unchanged.

    Fine-tier windows populate ``bpm``/``musical_key``; coarse-tier windows
    populate ``mood``/``style``/``danceability``/``features``. All analysis
    columns are nullable so either tier can omit the other tier's fields.

    ``energy`` and ``mood_scores`` are a narrow projection of what ``features`` already holds,
    not new measurement: reading a ~5 KB JSONB per row does not scale to the 4 million window
    rows the 200 000-file target implies, so every viewer surface queries these columns instead.
    The projection writer fills them at analysis completion and can backfill existing rows from
    stored JSONB without re-analysis.

    ``camelot`` is NOT one of these persisted columns (migration 066 dropped it, phaze-6r3eh):
    unlike ``energy``/``mood_scores``, it is a pure lookup of ``musical_key`` on this same row
    rather than a projection of the separate ``features`` JSONB, so the JSONB-scale argument
    above does not apply to it. It is a read-time :func:`property` below, computed from
    ``musical_key`` via :func:`phaze.services.set_projection.camelot_code` on every access.

    ``mood_scores`` keys are the 11 fixed names in the single fixed archive-wide
    order declared in :data:`phaze.services.set_projection.MOOD_ORDER` -- the same
    order ``SetProfile.mean_vector`` is positional in, and the same order the mood
    river, its legend and the tracklist mood dots share. See that constant for why
    the order is pinned as a literal rather than derived from ``MODEL_SETS``.
    """

    __tablename__ = "analysis_window"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # No single-column index on file_id: ix_analysis_window_file_tier_idx below leads with it, and the
    # planner uses that index for every file_id lookup, ordered read and delete (EXPLAIN evidence on
    # bead phaze-soj2l). The ORM used to declare ix_analysis_window_file_id, which no migration ever made.
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("files.id", ondelete="CASCADE"),
        nullable=False,
    )
    tier: Mapped[str] = mapped_column(String, nullable=False)
    window_index: Mapped[int] = mapped_column(Integer, nullable=False)
    start_sec: Mapped[float] = mapped_column(Float, nullable=False)
    end_sec: Mapped[float] = mapped_column(Float, nullable=False)
    # Fine-tier fields
    bpm: Mapped[float | None] = mapped_column(Float, nullable=True)
    musical_key: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # Coarse-tier fields
    mood: Mapped[str | None] = mapped_column(String(50), nullable=True)
    style: Mapped[str | None] = mapped_column(String(50), nullable=True)
    danceability: Mapped[float | None] = mapped_column(Float, nullable=True)
    features: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Set-projection columns are nullable; see the class docstring.
    # The energy scalar in [0, 1], one per COARSE window (phaze-x1qr3.2 defines the weighted sum
    # over danceability/party/aggressive/relaxed/sad and the file-local BPM z-score). The range is a
    # writer contract rather than a CHECK constraint because validating millions of rows would require
    # an avoidable table scan.
    energy: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The 11 positive-class means for this COARSE window, averaged over the 3 model variants, keyed
    # and ordered by `services.set_projection.MOOD_ORDER`. A flat {name: float} object, ~200 bytes
    # against `features`' ~5 KB -- which is the entire reason this column exists.
    mood_scores: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # All five created by migration 039 and, until phaze-soj2l, declared by no model.
    __table_args__ = (
        Index("ix_analysis_window_file_tier_idx", "file_id", "tier", "window_index"),
        Index("ix_analysis_window_bpm_fine", "bpm", postgresql_where=text("tier = 'fine'")),
        Index("ix_analysis_window_dance_coarse", "danceability", postgresql_where=text("tier = 'coarse'")),
        Index("ix_analysis_window_mood", "mood"),
        Index("ix_analysis_window_style", "style"),
    )

    @property
    def is_silent(self) -> bool:
        """True for a coarse window the analysis measured as silence (no analysable signal).

        Stored as the pair ``energy == 0.0`` with ``mood_scores`` NULL, and that pair identifies silence
        uniquely: the projection writer gives a window a NULL ``mood_scores`` only when it has no
        measurement at all (``energy`` NULL too) or when it is measured silence (``energy`` exactly
        ``SILENT_ENERGY``). A quiet but audible window always carries a mood dict. Read-time, like
        ``camelot``: it is derived from two sibling columns of the same row, so there is nothing to
        persist and nothing to backfill beyond the projection itself.
        """
        return self.tier == "coarse" and self.mood_scores is None and self.energy == 0.0

    @property
    def camelot(self) -> str | None:
        """Camelot wheel position of this window's key -- "8A", "12B", at most 3 characters.

        Read-time projection of ``musical_key`` (FINE tier -- that is the tier carrying
        ``musical_key``) through the 24-entry conversion table, which also accepts Essentia's
        sharp/flat spellings. NOT a persisted column since migration 066 (phaze-6r3eh, operator
        decision 2026-09-16, docs/design/0018-set-projection-and-file-viewer.md): unlike
        ``energy``/``mood_scores``, this is a pure lookup of a sibling column on the SAME row, so
        the JSONB-scale argument that justifies persisting those two does not apply, and a stored
        copy would go stale against any fix to ``CAMELOT_TABLE`` until a full rewrite. A plain
        ``@property`` rather than a SQLAlchemy ``hybrid_property`` -- nothing filters, orders, or
        indexes on this in SQL, so there is nothing for a hybrid expression to serve.
        """
        return camelot_code(self.musical_key)


class AnalysisSubwindow(Base):
    """Mood for one fixed sub-window of one COARSE window (1:many with files; phaze-f6eeb).

    The coarse ``analysis_window.mood_scores`` is one vector per 180 s; every mood graph already
    returns a ``[patches, classes]`` matrix at a hop of a second or two, and the pipeline averaged it
    away. A row here is that matrix pooled into one ``SUBWINDOW_SEC`` slice
    (:func:`phaze.services.analysis_windows.iter_subwindows`): ``window_index`` is the coarse window's
    own ``analysis_window.window_index``, ``sub_index`` counts the slices inside it from 0, and
    ``start_sec`` / ``end_sec`` are file seconds, stored so no reader re-derives them.
    docs/design/0026-subwindow-mood-and-beat-grid.md records the measured patch hops, why 15 s, how a
    patch is attributed, and the alternatives that lost.

    ``mood_scores`` is ``float8[]`` positional in :data:`phaze.services.set_projection.MOOD_ORDER`,
    derived exactly like the coarse vector (the positive class by label, averaged across each set's
    variants), so a sub-window vector and a coarse vector mean the same thing. It is NULL for a
    sub-window no patch centre falls in (the trailing few seconds of a short trailing coarse window):
    a recorded gap, never an invented vector. Postgres does not enforce the array length, so "11" is a
    writer contract carried by ``MOOD_ORDER``'s own length, as on ``set_profile.mean_vector``.

    A child TABLE rather than an array on the coarse row, so a track segment selects its sub-windows by
    time in SQL and the coarse row stays narrow. No surrogate id: the composite key is the identity,
    and the rows are written once and replaced wholesale with the file's windows, never updated, so
    they carry no timestamps either. Not an FK to ``analysis_window``: that table's ``id`` changes on
    every re-analysis (``_replace_analysis_windows`` deletes and re-inserts), so the link is the
    ``(file_id, window_index)`` pair. ``ON DELETE CASCADE`` to ``files`` so this table never blocks a
    file or scan deletion.
    """

    __tablename__ = "analysis_subwindow"

    file_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), primary_key=True)
    window_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    sub_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    start_sec: Mapped[float] = mapped_column(Float, nullable=False)
    end_sec: Mapped[float] = mapped_column(Float, nullable=False)
    mood_scores: Mapped[list[float | None] | None] = mapped_column(ARRAY(Float), nullable=True)

    # BARE constraint names: the ck naming convention adds the table prefix (phaze-x8tof).
    __table_args__ = (
        CheckConstraint("window_index >= 0 AND sub_index >= 0", name="indexes_nonneg"),
        CheckConstraint("end_sec > start_sec", name="positive_span"),
    )


class AnalysisBeatGrid(TimestampMixin, Base):
    """One file's continuous beat grid, 1:1 with files (phaze-f6eeb).

    ``beats`` is every beat position in file-relative seconds, stitched across the fine-window seams,
    strictly ascending, as ``real[]`` (float4). :func:`phaze.services.beat_grid.stored_beat_grid` is
    the writer's one rounding step, and its module docstring carries the measurement that makes float32
    lossless at the resolution essentia's ticks have. ``beat_count`` is stored beside it so a page can
    show the count without detoasting the array, and the CHECK keeps the two from disagreeing. ``gaps`` is the list of ``[start_sec, end_sec]`` spans the
    stitcher RECORDED rather than filled (a silent or failed fine window): a reader draws them as gaps
    and never interpolates beats into them.

    Its own table rather than a column on ``analysis``: every query that loads whole
    ``AnalysisResult`` entities (``select(AnalysisResult)``, eager loads of the file's analysis) would
    read a blob of up to ~370 KB (a 12 h set at 128 BPM) it never uses. ``ON DELETE CASCADE`` to ``files``, ``file_id`` as the key (the ``set_profile``
    precedent).
    """

    __tablename__ = "analysis_beat_grid"

    file_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), primary_key=True)
    beats: Mapped[list[float]] = mapped_column(ARRAY(REAL), nullable=False)
    beat_count: Mapped[int] = mapped_column(Integer, nullable=False)
    gaps: Mapped[list[list[float]]] = mapped_column(JSONB, nullable=False, server_default="[]")

    __table_args__ = (
        CheckConstraint("beat_count >= 0", name="beat_count_nonneg"),
        CheckConstraint("cardinality(beats) = beat_count", name="beats_match_count"),
    )


class AnalysisEmbedding(Base):
    """One pooled Discogs-EffNet embedding of one COARSE window (1:many with files; phaze-g79ea).

    ``vector`` is the 1280-d pooled embedding as little-endian float16 bytes (2,560 B), byte for byte what
    :func:`phaze.services.analysis_embeddings.decode_embedding` returns and what
    :func:`~phaze.services.analysis_embeddings.encode_embedding` base64-wraps on the wire, so storage is a
    base64 decode and nothing else and the float16 round trip is exact. ``model`` names the graph that
    produced it (vectors from different graphs are not comparable) and ``dim`` is stored beside the bytes so
    a reader never infers the shape from a length; the CHECK keeps ``octet_length(vector) = dim * 2``.
    ``window_index`` is the coarse window's own ``analysis_window.window_index`` -- not an FK to that table,
    whose ``id`` changes on every re-analysis -- so the link is the ``(file_id, window_index)`` pair, exactly
    as on ``analysis_subwindow``. The composite key ``(file_id, model, window_index)`` is the identity: a
    re-analysis REPLACES a file's rows, never appends: a windows-replacing analysis PUT deletes every model's rows for
    the file, since all were computed over the windows it replaces, and then writes the payload's
    (:func:`phaze.services.analysis_embedding_store.replace_embeddings`). ``ON DELETE CASCADE`` to ``files`` so this table never blocks a file or scan deletion.
    No pgvector: nothing here is indexed for similarity search.
    """

    __tablename__ = "analysis_embedding"

    file_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), primary_key=True)
    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    dim: Mapped[int] = mapped_column(Integer, nullable=False)
    vector: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    # BARE constraint names: the ck naming convention adds the table prefix (phaze-x8tof).
    __table_args__ = (
        CheckConstraint("window_index >= 0 AND dim > 0", name="indexes_positive"),
        CheckConstraint("octet_length(vector) = dim * 2", name="vector_is_float16"),
    )
