"""Mechanical enforcement of the wire-bounds contract (phaze-btlu).

``src/phaze/schemas/wire_bounds.py`` states the contract in prose. This module makes it FAIL THE
SUITE, so the eighth instance of the defect class cannot land the way the first seven did.

Two tiers, because the two entry shapes admit different levels of automation:

TIER 1 -- BODY FIELDS, AUTO-DERIVED (:data:`SCHEMA_BINDINGS`).
    A wire schema declares its destination MODEL once. Every ``str``/``int`` field whose name
    matches a mapped column is then checked against the LIVE SQLAlchemy column: ``String(N)``
    demands ``max_length == N`` (rule 1), ``Text`` demands no cap (rule 2), ``Integer`` demands a
    bound inside int4 (rule 3). Nothing is copied by hand, so a later migration that widens a
    column and forgets the schema is caught. A field of a bound schema that matches NO column must
    be named in :data:`UNMAPPED_BODY_FIELDS` with a reason -- so ADDING a field to a bound schema
    fails until someone classifies it.

TIER 2 -- PATH / QUERY / FORM PARAMS, REGISTERED (:data:`PARAM_CLASSIFICATIONS`).
    These have no declarative link to a column, so each governed param is classified by hand. The
    gate is that EVERY governed param must be classified: a new unclassified route param fails.

Both tiers share :data:`KNOWN_GAPS` -- the seven sibling beads of this defect class, recorded as
strict-xfail. A known gap must STILL BE VIOLATING; when a sibling lands its fix, the entry stops
matching and this test fails, telling that developer to delete the entry. The registry is therefore
a live checklist that empties itself rather than a suppression list that rots.
"""

from __future__ import annotations

from datetime import date, datetime
import typing
import uuid

from annotated_types import Ge, Le, MaxLen, MinLen
from pydantic import BaseModel
import pytest
from sqlalchemy import BigInteger, Integer, SmallInteger, String, Text
from sqlalchemy.inspection import inspect as sa_inspect

from phaze.main import create_app
from phaze.models import (
    Agent,
    AnalysisResult,
    AnalysisWindow,
    CompanionContentFeatures,
    ExecutionLog,
    FileMetadata,
    FileRecord,
    RenameProposal,
    ScanBatch,
)
from phaze.schemas.agent_analysis import AnalysisWindowPayload, AnalysisWritePayload
from phaze.schemas.agent_companion_features import CompanionFeaturesRecord
from phaze.schemas.agent_execution import ExecutionLogCreate, ExecutionLogPatch
from phaze.schemas.agent_files import FileUpsertRecord
from phaze.schemas.agent_heartbeat import HeartbeatRequest
from phaze.schemas.agent_metadata import MetadataWriteRequest
from phaze.schemas.agent_proposals import ProposalStatePatch
from phaze.schemas.agent_scan_batches import ScanBatchPatch
from phaze.schemas.wire_bounds import INT16_MAX, INT16_MIN, INT32_MAX, INT32_MIN, INT64_MAX, INT64_MIN
from tests._route_introspection import iter_effective_routes


# TIER 1 registry: wire schema -> the model whose columns it writes.
SCHEMA_BINDINGS: dict[type[BaseModel], type] = {
    FileUpsertRecord: FileRecord,
    MetadataWriteRequest: FileMetadata,
    ExecutionLogCreate: ExecutionLog,
    ExecutionLogPatch: ExecutionLog,
    HeartbeatRequest: Agent,
    AnalysisWritePayload: AnalysisResult,
    AnalysisWindowPayload: AnalysisWindow,
    ProposalStatePatch: RenameProposal,
    ScanBatchPatch: ScanBatch,
    CompanionFeaturesRecord: CompanionContentFeatures,
}

# Fields of a bound schema that intentionally match no column of that schema's model.
# Adding a field to a bound schema fails the suite until it appears here or matches a column.
UNMAPPED_BODY_FIELDS: dict[type[BaseModel], dict[str, str]] = {
    HeartbeatRequest: {
        # The whole heartbeat lands in Agent.last_status JSONB (agent_heartbeat.py), never in a
        # scalar column -- so none of these match a live column and rule 1/3's column-derived check
        # cannot run automatically. That does NOT mean queue_depth is actually unbounded: see its
        # inline comment in schemas/agent_heartbeat.py (phaze-s4r0) -- _LANE_MERGE_SQL sums it via
        # `::bigint`, so it carries a real Field(ge=0, le=QUEUE_DEPTH_MAX) domain bound even though
        # this test has no column to check it against.
        "agent_version": "-> Agent.last_status JSONB, no scalar column",
        "worker_pid": "-> Agent.last_status JSONB, no scalar column; bounded ge=1/le=INT32_MAX as a "
        "sane pid domain (defense-in-depth -- never reaches a numeric cast, unlike queue_depth)",
        "queue_depth": "-> Agent.last_status['lanes'][lane] JSONB, no scalar column -- but "
        "_LANE_MERGE_SQL sums every lane via `::bigint` (routers/agent_heartbeat.py), so its "
        "effective domain is int8 headroom-capped: Field(ge=0, le=QUEUE_DEPTH_MAX) in "
        "schemas/agent_heartbeat.py (phaze-s4r0), not 'no width to match'",
        "lane": "-> Agent.last_status['lanes'] JSONB key, no scalar column",
    },
    CompanionFeaturesRecord: {
        # phaze-osy6j: the resolution key, matched against FileRecord.original_path (Text) for the
        # authenticated agent and never stored on companion_content_features -- unbounded (rule 2).
        "original_path": "-> resolves FileRecord.original_path Text, not stored on this model; unbounded (rule 2)",
    },
    ProposalStatePatch: {
        # This schema patches a proposal but writes these two ACROSS models -- to unbounded columns
        # (Text, and a JSONB entry), so rule 2 applies and neither needs a cap.
        "current_path": "-> FileRecord.current_path Text (agent_proposals.py:116), unbounded (rule 2)",
        "error_message": "-> RenameProposal.context_used JSONB, its execution_failure entry (phaze-gj5rw), unbounded (rule 2)",
    },
}


# KNOWN GAPS -- the sibling beads of this defect class. Strict xfail: each MUST still be violating.
# When your bead lands, DELETE your entry; leaving it fails the suite.
KNOWN_GAPS: dict[tuple[str, str], str] = {}

# Gaps this check FOUND that have no bead yet. Same defect class, same strict-xfail semantics; kept
# separate so the set awaiting triage is obvious rather than buried among the filed beads. Move an
# entry into KNOWN_GAPS once it is filed, and delete it once it is fixed.
UNFILED_GAPS: dict[tuple[str, str], str] = {}

ALL_GAPS: dict[tuple[str, str], str] = {**KNOWN_GAPS, **UNFILED_GAPS}


# TIER 2 registry: every governed path/query/form param, classified.
_PAGING = "paging param -- bounded by the pagination contract (wire_bounds rule 8)"
_WHITELIST = "validated against an in-route whitelist/enum before any column use"
_TEXT = "lands in a Text column -- unbounded, no cap needed (rule 2)"
_NOT_STORED = "never reaches a column; consumed as a control value in-route"
# phaze-qiwc: distinct from _TEXT -- these never land in ANY column. They are predicate operands
# (tsquery text, ILIKE pattern) bound straight into a WHERE clause, so the unstorable-character
# obligation (rule 4) applies without a width cap (rule 2 still forbids one -- there is no column
# to size against). The handler sanitizes with ``sanitize_pg_text`` before either reaches a bind.
_PREDICATE_OPERAND = "predicate operand (tsquery/ILIKE), never persisted -- sanitized before bind (phaze-qiwc)"

PARAM_CLASSIFICATIONS: dict[tuple[str, str], str] = {
    # phaze-ijym2: Save sends the name and the folder together, plus the version the row was loaded at
    # (parsed, and only compared in the UPDATE's WHERE clause, like Approve's token below).
    ("/proposals/{proposal_id}/edit", "proposed_filename"): _TEXT,
    ("/proposals/{proposal_id}/edit", "proposed_path"): _TEXT,
    ("/proposals/{proposal_id}/edit", "expected_updated_at"): _NOT_STORED,
    ("/proposals/bulk", "action"): _WHITELIST,
    # phaze-exivg: the APPROVE button's optimistic-concurrency token (the row render's own
    # ``updated_at``, round-tripped via hx-vals). ``_parse_updated_at_token`` parses it before it
    # goes anywhere near SQL -- malformed collapses to None, same as absent -- and the parsed
    # datetime is only ever COMPARED in the conditional UPDATE's WHERE clause, never written to a
    # column. A length bound would police a value FastAPI hands to ``datetime.fromisoformat``, not
    # a value Postgres stores.
    ("/proposals/{proposal_id}/approve", "expected_updated_at"): _NOT_STORED,
    ("/proposals/{proposal_id}/approve", "content_digest"): _NOT_STORED,
    # phaze-np6nr: the Execute confirm dialog's selection version is only compared with the version the
    # claim recomputes (any other value refuses, nothing claimed), and listed_total is the count its button
    # showed, parsed as at most nine digits for the refusal notice and otherwise dropped. Neither is stored;
    # a length cap would turn a stale or odd value into a 422 instead of the refusal that shows the new list.
    ("/execution/start", "selection_version"): _NOT_STORED,
    ("/execution/start", "listed_total"): _NOT_STORED,
    # Skip and Undo use the same parsed, predicate-only optimistic-concurrency token.
    ("/proposals/{proposal_id}/reject", "expected_updated_at"): _NOT_STORED,
    ("/proposals/{proposal_id}/undo", "expected_updated_at"): _NOT_STORED,
    ("/proposals/{proposal_id}/review-again", "expected_updated_at"): _NOT_STORED,
    # phaze-y4s6: ``GET /proposals/`` (status/q/sort/order) and the matching four params on
    # ``PATCH /proposals/bulk`` were removed along with the legacy ``#proposal-list-container``
    # surface (``proposal_list.html``/``proposal_table.html``/``pagination.html``/
    # ``bulk_actions.html``/``bulk_response.html``) they fed -- ``_proposal_list_context``, their
    # shared helper, went with them. ``GET /proposals/`` is now a bare SHELL-05 redirect with no
    # query params at all, and ``bulk_action`` serves only the v7 propose workspace's bulk bar,
    # whose view state rides in the query string (``ListViewState.from_request``, no
    # ``_param_cases()`` entry needed -- see the note below) rather than these now-deleted Form
    # fields.
    #
    # The v7 ``/s/propose`` workspace sorts the same table but has NO entry here, deliberately: it
    # reads its display state off ``request.query_params`` via ``ListViewState.from_request`` rather
    # than declaring FastAPI ``Query`` params, so it produces no ``_param_cases()`` rows and an entry
    # for it would be rejected as stale by ``test_registries_have_no_stale_entries``. Its bound comes
    # from the same ``PROPOSE_SORT`` whitelist, asserted directly in
    # tests/shared/core/test_propose_workspace_sorting.py.
    # phaze-c3j0: /execution/progress/{batch_id} and /execution/agents-table used to declare
    # batch_id as a free-form str and were classified _NOT_STORED here (a Redis hash KEY suffix,
    # never a column). They are now typed uuid.UUID, so they are no longer string params at all
    # and _param_cases() stops emitting them -- the bound is the type. Entries removed rather
    # than reclassified; leaving them would fail the stale-entry check.
    ("/audit/", "status"): _WHITELIST,
    # (phaze-ur8o3 removed the /duplicates/{group_hash}/compare entry with the route itself --
    # leaving it would fail test_registries_have_no_stale_entries, same as the phaze-c3j0 note above.)
    ("/duplicates/{group_hash}/review", "group_hash"): _NOT_STORED,
    ("/duplicates/{group_hash}/resolve", "group_hash"): _NOT_STORED,
    ("/duplicates/{group_hash}/undo", "group_hash"): _NOT_STORED,
    ("/duplicates/{group_hash}/undo", "file_states"): _NOT_STORED,
    ("/duplicates/undo-all", "file_states"): _NOT_STORED,
    # phaze-dpc5: the group hashes bulk resolve deleted cards for, echoed back so undo can restore
    # them. Same posture as `file_states` beside it -- a control value, never a column write. It is
    # a READ key only: find_duplicate_groups_by_hashes binds it into a parameterised
    # `sha256_hash IN (...)`, and an unknown hash simply selects no rows.
    ("/duplicates/undo-all", "group_hashes"): _NOT_STORED,
    ("/pipeline/stats", "lane"): _WHITELIST,
    ("/pipeline/lanes/{backend_id}", "backend_id"): _WHITELIST,
    ("/pipeline/files", "stage"): _WHITELIST,
    ("/pipeline/files", "bucket"): _WHITELIST,
    ("/pipeline/analyze-files", "status"): _WHITELIST,
    ("/pipeline/pending-files", "stage"): _WHITELIST,
    # phaze-a6hm.1 sortable-column contract (src/phaze/routers/column_sort.py). These are the
    # STRONGEST form of _WHITELIST in the repo: the allowlist is not a set of accepted NAMES that a
    # later line turns into a column, it is a mapping straight TO already-constructed SQLAlchemy
    # column objects. SortContract.resolve() matches the wire value against those keys by equality
    # and discards anything else, so an unwhitelisted value has no column to reach by construction --
    # never getattr, never text() interpolation. See tests/shared/routers/test_column_sort.py.
    ("/pipeline/pending-files", "sort"): _WHITELIST,
    ("/pipeline/pending-files", "order"): _WHITELIST,
    ("/pipeline/tracklist-sets", "sort"): _WHITELIST,
    ("/pipeline/tracklist-sets", "order"): _WHITELIST,
    # phaze-a6hm.4 wired the same contract into the /admin/agents table (AGENTS_SORT). Identical
    # posture: the route resolves through SortContract.resolve() before any column is reached, and
    # it is polled every 5s -- which is exactly why it degrades an unknown value to the default
    # rather than 422-ing (contract rule 3). A 422 here would blank the operator's page on a tick.
    # phaze-uvmcr.4: GET /admin/agents itself (the bare, un-suffixed page route) no longer declares
    # sort/order/agent/clane as typed Query() params at all -- it is now an unconditional redirect to
    # /s/agents, which reads them off request.query_params directly (mirroring the existing ?lane=
    # idiom on the "analyze" stage) rather than minting a second FastAPI-param classification for
    # GET /s/{stage}. Only /admin/agents/_table (the unchanged 5s poll target) still declares them.
    ("/admin/agents/_table", "sort"): _WHITELIST,
    ("/admin/agents/_table", "order"): _WHITELIST,
    # phaze-a6hm.6 extends that same contract to the Recent Scans table: RECENT_SCANS_SORT in
    # routers/pipeline_scans.py is a SortContract, so these four resolve through the identical
    # equality-match-then-discard path as the six above -- same helper, same structural guarantee,
    # same classification. DELETE /pipeline/scans/{batch_id} carries them for the same reason its
    # poll does: it re-renders the whole #recent-scans section, so it must not reset the operator's
    # chosen order (column_sort contract rule 4a).
    ("/pipeline/scans/recent", "sort"): _WHITELIST,
    ("/pipeline/scans/recent", "order"): _WHITELIST,
    ("/pipeline/scans/{batch_id}", "sort"): _WHITELIST,
    ("/pipeline/scans/{batch_id}", "order"): _WHITELIST,
    # phaze-8f9j: `poll` rides the same two routes as those four and for a related reason -- the
    # Discover workspace mounts recent_scans_table.html poll-free (WORK-05: one chrome poll), and
    # the flag has to survive a re-sort or a delete or the loop returns one interaction later. It is
    # a pure render toggle: the ONLY thing either route does with it is `poll != "0"`, a boolean the
    # template branches on. It reaches no column, no query, no ORDER BY and no template path.
    ("/pipeline/scans/recent", "poll"): _NOT_STORED,
    ("/pipeline/scans/{batch_id}", "poll"): _NOT_STORED,
    # phaze-a6hm.3: same FILES_SORT contract wiring as the four pairs above (src/phaze/routers/pipeline.py).
    ("/pipeline/files", "sort"): _WHITELIST,
    ("/pipeline/files", "order"): _WHITELIST,
    # phaze-a6hm.5: the audit log's own AUDIT_SORT contract (routers/execution.py). Same
    # STRUCTURAL guarantee as the pipeline six above -- see the comment there.
    ("/audit/", "sort"): _WHITELIST,
    ("/audit/", "order"): _WHITELIST,
    # phaze-y4s6: the tag review list's TAGS_SORT contract (phaze-a6hm.7) was removed along with
    # GET /tags/'s dead fragment branch and the tag_list.html it fed -- the live tagwrite workspace
    # has no list-level sort control (see routers/tags.py's module docstring).
    # phaze-a6hm.8: same EXEC_AGENTS_SORT contract, adapted for a table with no backing SQL SELECT
    # (execution.py's per-agent rollup is a Redis hash projection) -- the whitelist->accessor mapping
    # is itemgetter, not a SQLAlchemy column, but the equality-only resolve() gate is identical.
    ("/execution/agents-table", "sort"): _WHITELIST,
    ("/execution/agents-table", "order"): _WHITELIST,
    ("/pipeline/files/{file_id}/skip/{stage}", "stage"): _WHITELIST,
    ("/pipeline/files/{file_id}/skip/{stage}", "reason"): _TEXT,
    ("/pipeline/files/{file_id}/trace/{stage}", "stage"): _WHITELIST,
    ("/s/{stage}", "stage"): _WHITELIST,
    ("/pipeline/stages/{stage}/priority", "stage"): _WHITELIST,
    ("/pipeline/stages/{stage}/priority", "delta"): _NOT_STORED,
    ("/pipeline/stages/{stage}/pause", "stage"): _WHITELIST,
    ("/pipeline/stages/{stage}/resume", "stage"): _WHITELIST,
    ("/search/", "q"): _PREDICATE_OPERAND,
    ("/search/", "artist"): _PREDICATE_OPERAND,
    ("/search/", "genre"): _PREDICATE_OPERAND,
    # Bulk-action id lists: FastAPI reports the ELEMENT type for a ``list[str] = Form(...)``, so they
    # surface here as ``str``. Each element is parsed to a UUID / compared to a known hash in-route.
    ("/proposals/bulk", "proposal_ids"): "list[str] Form; each element parsed to UUID in-route",
    ("/duplicates/review-all", "group_hashes"): "list[str] Form; each element matched against known group hashes",
    # phaze-l1j35: each element is a junk-review token -- length-capped in-route, decoded and matched
    # against the group's live rows before any write; never stored.
    ("/junk-review/bulk", "review_tokens"): "list[str] Form; each element length-capped, decoded and validated against live rows in-route",
    # Trigger-scan form: validated server-side against the selected agent's ``scan_roots`` (D-06 /
    # WR-05) before any use, and never stored raw.
    # phaze-oldp: ``agent_id`` no longer needs an entry here -- it now carries an explicit
    # ``pattern=``/``max_length=128`` bound (mirroring ``/pipeline/agent-roots``' identically-bound
    # ``agent_id``, which likewise has no registry entry), so it satisfies rule 1 via the bound
    # itself rather than a classification.
    ("/pipeline/scans", "scan_root"): "must be literal member of agent.scan_roots (WR-05)",
    ("/pipeline/scans", "subpath"): "NFC-normalized + prefix-validated against agent.scan_roots (D-06)",
    # phaze-uvmcr.4: bare GET /admin/agents no longer declares ?agent=/?clane= as typed Query()
    # params (see the sort/order comment above) -- only /admin/agents/_table still does.
    ("/admin/agents/_table", "agent"): "selector resolved against the loaded agent list, not stored",
    ("/admin/agents/{agent_id}/_activity", "agent_id"): "lookup key only; a miss renders the empty state",
    # phaze-2u8v.5: the burst-lane workload drill-down's ?clane= selector, resolved by
    # lookup-in-known-set against derive_compute_lane_identities() the same way ?agent= is resolved
    # against the loaded agent list above -- never stored raw.
    ("/admin/agents/_table", "clane"): "selector resolved against the derived compute-lane list, not stored",
    ("/admin/agents/compute-lanes/{backend_id}", "backend_id"): "lookup key only; an unknown id renders the offline empty state",
}


# helpers
def _unwrap(annotation: object) -> object:
    """Strip ``| None`` so ``str | None`` is governed exactly like ``str``."""
    args = [a for a in typing.get_args(annotation) if a is not type(None)]
    return args[0] if len(args) == 1 else annotation


def _is_governed(annotation: object) -> bool:
    """True for the scalar wire types this contract bounds (``str``/``int``, not ``bool``)."""
    inner = _unwrap(annotation)
    if inner in (uuid.UUID, bool, date, datetime):
        return False
    if typing.get_origin(inner) is not None:  # Literal[...], list[...], dict[...] -- self-bounding
        return False
    return inner in (str, int)


def _constraint(metadata: list[object], kind: type) -> object | None:
    for m in metadata:
        if isinstance(m, kind):
            return m
    return None


def _bounds(metadata: list[object]) -> tuple[int | None, int | None, int | None, int | None]:
    """Return ``(max_length, min_length, ge, le)`` from a field's constraint metadata."""
    max_len = _constraint(metadata, MaxLen)
    min_len = _constraint(metadata, MinLen)
    ge = _constraint(metadata, Ge)
    le = _constraint(metadata, Le)
    return (
        max_len.max_length if max_len else None,  # type: ignore[union-attr]
        min_len.min_length if min_len else None,  # type: ignore[union-attr]
        ge.ge if ge else None,  # type: ignore[union-attr]
        le.le if le else None,  # type: ignore[union-attr]
    )


def _int_range(col_type: Integer) -> tuple[int, int, str]:
    """Return ``(min, max, label)`` for a concrete SQLAlchemy integer column type."""
    if isinstance(col_type, BigInteger):
        return INT64_MIN, INT64_MAX, "int8"
    if isinstance(col_type, SmallInteger):
        return INT16_MIN, INT16_MAX, "int2"
    return INT32_MIN, INT32_MAX, "int4"


def _violation(annotation: object, metadata: list[object], column: object) -> str | None:
    """Return a contract violation message for a field against its column, or ``None`` if compliant."""
    inner = _unwrap(annotation)
    max_len, _min_len, ge, le = _bounds(metadata)
    col_type = column.type  # type: ignore[attr-defined]

    if inner is str:
        if isinstance(col_type, String) and not isinstance(col_type, Text) and col_type.length:
            if max_len != col_type.length:
                return f"rule 1: max_length={max_len} but column is String({col_type.length}); they must be equal"
        elif isinstance(col_type, Text) and max_len is not None:
            return f"rule 2: max_length={max_len} on a Text column; Text is unbounded, drop the cap"
    elif inner is int and isinstance(col_type, Integer):
        # BigInteger/SmallInteger subclass Integer, so widen/narrow by the CONCRETE type -- an int8
        # column must not be judged against the int4 bound.
        low, high, width = _int_range(col_type)
        if le is None:
            return f"rule 3: no upper bound (le=) vs an {width} column; use a domain bound or le={high}"
        if le > high:
            return f"rule 3: le={le} exceeds {width} max {high}"
        if ge is not None and ge < low:
            return f"rule 3: ge={ge} below {width} min {low}"
    return None


def _body_cases() -> list[tuple[type[BaseModel], str, object, list[object], object | None]]:
    cases = []
    for schema, model in SCHEMA_BINDINGS.items():
        columns = {c.key: c for c in sa_inspect(model).columns}
        for name, field in schema.model_fields.items():
            if not _is_governed(field.annotation):
                continue
            cases.append((schema, name, field.annotation, list(field.metadata), columns.get(name)))
    return cases


def _param_cases() -> list[tuple[str, str, object, list[object]]]:
    app = create_app()
    cases = []
    for route in iter_effective_routes(app):
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        params = list(dependant.path_params) + list(dependant.query_params) + list(dependant.body_params)
        for param in params:
            info = param.field_info
            annotation = info.annotation
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                continue  # a body model -- tier 1 owns it
            if not _is_governed(annotation):
                continue
            cases.append((route.path, param.name, annotation, list(getattr(info, "metadata", []))))
    return cases


# TIER 1
@pytest.mark.parametrize(
    ("schema", "name", "annotation", "metadata", "column"),
    _body_cases(),
    ids=lambda v: v.__name__ if isinstance(v, type) else (v if isinstance(v, str) else ""),
)
def test_body_field_is_bounded_to_its_column(
    schema: type[BaseModel],
    name: str,
    annotation: object,
    metadata: list[object],
    column: object | None,
) -> None:
    """Every governed body field either matches its column's bound or is a classified exception."""
    key = (schema.__name__, name)

    if column is None:
        reason = UNMAPPED_BODY_FIELDS.get(schema, {}).get(name)
        assert reason, (
            f"{schema.__name__}.{name} maps to no column of {SCHEMA_BINDINGS[schema].__name__} and is unclassified. "
            f"Add it to UNMAPPED_BODY_FIELDS with a reason, or bind it to the column it writes. "
            f"See src/phaze/schemas/wire_bounds.py."
        )
        return

    violation = _violation(annotation, metadata, column)

    if key in ALL_GAPS:
        assert violation is not None, (
            f"{schema.__name__}.{name} is listed as a known gap ({ALL_GAPS[key]}) but now COMPLIES. "
            f"The fix has landed -- delete its KNOWN_GAPS/UNFILED_GAPS entry."
        )
        pytest.xfail(ALL_GAPS[key])

    assert violation is None, f"{schema.__name__}.{name} violates the wire-bounds contract -- {violation}"


# TIER 2
@pytest.mark.parametrize("path", ["/proposals/bulk", "/proposals/bulk/preview", "/proposals/bulk/undo"])
def test_bulk_review_selection_has_500_token_wire_bound(path: str) -> None:
    route = next(route for route in iter_effective_routes(create_app()) if route.path == path)
    field = next(param for param in route.dependant.body_params if param.name == "review_tokens")
    assert _bounds(list(field.field_info.metadata))[0] == 500


@pytest.mark.parametrize(("path", "name", "annotation", "metadata"), _param_cases(), ids=lambda v: v if isinstance(v, str) else "")
def test_path_query_form_param_is_classified(path: str, name: str, annotation: object, metadata: list[object]) -> None:
    """Every governed path/query/form param is bounded, paging-owned, or explicitly classified."""
    key = (path, name)

    if key in ALL_GAPS:
        max_len, _min_len, _ge, le = _bounds(metadata)
        still_open = max_len is None and le is None
        assert still_open, (
            f"{path} :: {name} is listed as a known gap ({ALL_GAPS[key]}) but now carries a bound. "
            f"The fix has landed -- delete its KNOWN_GAPS/UNFILED_GAPS entry."
        )
        pytest.xfail(ALL_GAPS[key])

    if name in ("page", "page_size"):
        _max_len, _min_len, ge, _le = _bounds(metadata)
        assert ge is not None, f"{path} :: {name} is a paging param with no ge= guard (wire_bounds rule 8)"
        return

    max_len, _min_len, _ge, le = _bounds(metadata)
    if max_len is not None or le is not None:
        return  # carries an explicit bound

    assert key in PARAM_CLASSIFICATIONS, (
        f"{path} :: {name} crosses the HTTP boundary unbounded and unclassified. "
        f"Give it a bound matching the column it reaches (wire_bounds rules 1/3/5), or classify it in "
        f"PARAM_CLASSIFICATIONS with the reason it needs none. See src/phaze/schemas/wire_bounds.py."
    )


def test_known_gaps_reference_a_bead() -> None:
    """Every KNOWN_GAPS entry names the bead that owns it, so the checklist stays traceable."""
    for key, reason in KNOWN_GAPS.items():
        assert reason.startswith("phaze-"), f"KNOWN_GAPS{key} must start with the owning bead id, got {reason!r}"


def test_registries_have_no_stale_entries() -> None:
    """Classifications must still describe a real field/param, so the registries cannot rot.

    Without this, a field renamed or deleted leaves behind an entry that silently pre-approves a
    FUTURE field of the same name -- exactly how a suppression list turns into a blind spot.
    """
    live_body = {(schema.__name__, name) for schema, name, _a, _m, _c in _body_cases()}
    live_params = {(path, name) for path, name, _a, _m in _param_cases()}

    for schema, fields in UNMAPPED_BODY_FIELDS.items():
        columns = {c.key for c in sa_inspect(SCHEMA_BINDINGS[schema]).columns}
        for name in fields:
            assert (schema.__name__, name) in live_body, f"UNMAPPED_BODY_FIELDS[{schema.__name__}][{name!r}] names no live field"
            assert name not in columns, (
                f"UNMAPPED_BODY_FIELDS[{schema.__name__}][{name!r}] is stale -- {name} now maps to a real column, "
                f"so it is checked directly; delete the entry."
            )

    stale_params = PARAM_CLASSIFICATIONS.keys() - live_params
    assert not stale_params, f"PARAM_CLASSIFICATIONS entries name no live route param: {sorted(stale_params)}"

    stale_gaps = ALL_GAPS.keys() - live_body - live_params
    assert not stale_gaps, f"gap entries name no live field/param: {sorted(stale_gaps)}"


def test_unfiled_gaps_are_described_and_not_double_listed() -> None:
    """UNFILED_GAPS entries carry a reason and never shadow a filed bead's entry."""
    for key, reason in UNFILED_GAPS.items():
        assert reason and not reason.startswith("phaze-"), f"UNFILED_GAPS{key} names a bead ({reason!r}) -- it is filed now, move it to KNOWN_GAPS"
    overlap = KNOWN_GAPS.keys() & UNFILED_GAPS.keys()
    assert not overlap, f"listed in both KNOWN_GAPS and UNFILED_GAPS: {sorted(overlap)}"
