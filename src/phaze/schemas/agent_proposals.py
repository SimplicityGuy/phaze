"""Pydantic schemas for PATCH /api/internal/agent/proposals/{id}/state (D-28).

Per D-28: joint Proposal + FileRecord state transition in one transaction
with server-side state-machine validation. Allowed transitions:
- ProposalStatus.EXECUTING -> EXECUTED  (file_state is optional; typically MOVED)
- ProposalStatus.EXECUTING -> FAILED    (file_state is optional; typically UNCHANGED or omitted)
- ProposalStatus.APPROVED -> EXECUTED / FAILED, for a job queued before dispatch claimed rows
  as EXECUTING (phaze-jm3z5)
- Same-state PATCH (e.g., EXECUTED -> EXECUTED) is 200 idempotent no-op.
- Any other transition (e.g., EXECUTED -> FAILED, REJECTED -> EXECUTED) is 409.

file_state is never required by proposal_state: the schema only requires current_path
when file_state == "moved" (see the validator below), regardless of proposal_state.

The `_require_path_when_moved` validator enforces the conditional that
CONTEXT.md flags as Claude's discretion: current_path MUST be set when
file_state == "moved" (the new file location); not required when "unchanged".
"""

from typing import Literal
import unicodedata
import uuid

from pydantic import BaseModel, ConfigDict, field_validator, model_validator


class ProposalStatePatch(BaseModel):
    """PATCH body for /proposals/{id}/state."""

    model_config = ConfigDict(extra="forbid")  # D-28 -- strict body parsing

    proposal_state: Literal["executed", "failed"]
    file_state: Literal["moved", "unchanged"] | None = None
    current_path: str | None = None
    error_message: str | None = None
    batch_id: uuid.UUID | None = None
    """The Execute batch whose job sends this report (phaze-d3m3b). The controller refuses a ``failed`` report from a
    batch that no longer holds the row, and lets a late ``executed`` correct a FAILED row only with proof that the move
    happened (``routers/agent_proposals.patch_proposal_state``). ``None``: an agent older than this field, whose
    reports are handled as before it existed. Sent only when set (the client dumps with ``exclude_unset``), so such an
    agent's body is unchanged; a controller older than the field answers 422 to it, so the controller deploys first."""
    execution_log_id: uuid.UUID | None = None
    """The audit row of the attempt this report is about (phaze-d3m3b), sent with a ``failed`` report. When the report is
    refused (a batch that no longer holds the row), the controller ends that row FAILED with the report's error if it
    is still open, so a lost audit-log report never leaves the attempt IN_PROGRESS."""

    @field_validator("current_path", mode="after")
    @classmethod
    def _nfc_normalize_current_path(cls, v: str | None) -> str | None:
        """phaze-sy8z3: NFC-normalize the post-move path, the way every OTHER path writer does.

        ``current_path`` sinks into ``FileRecord.current_path`` -- the same column
        ``tasks/scan.py`` ("Pitfall 3: NFC-normalize EVERY path field"),
        ``agent_watcher/poster.py``, ``routers/agent_files.py`` ("Pitfall 7: NFC-normalize
        defensively") and ``routers/scan.py`` all normalize before writing. The execute path was
        the one writer that did not: ``tasks/execution.py``'s ``_report_success`` sends
        ``str(proposed)``, built from ``proposed_filename``, which arrives from LLM JSON via
        ``sanitize_pg_text`` -- and sanitize_pg_text strips NULs and lone surrogates without
        touching normalization form. So an NFD emission landed verbatim in a column every other
        writer keeps NFC.

        WHY THE SCHEMA AND NOT THE ROUTER OR THE TASK. This model is shared by both ends of the
        wire: ``services/agent_client.py::patch_proposal_state`` constructs it on the AGENT, and
        the FastAPI route parses the body back into it on the CONTROLLER. One validator therefore
        covers the producer and the receiver at once -- the same double coverage the ingest path
        gets from two separate call sites, without the second site to drift. It also covers any
        future client of this endpoint, which a fix at ``tasks/execution.py`` alone would not.
        Sanitize-on-write in a wire schema is the established idiom here
        (``schemas/wire_mixins.py::SanitizedErrorMessageMixin``).

        Normalizing rather than REJECTING is deliberate and is the narrower of the two options: an
        NFC and an NFD spelling of a filename denote the same name, so folding them loses nothing,
        whereas a 4xx here would strand a file whose move has ALREADY committed on disk (see
        ``_report_success``'s step 6b comment) with no path back to a consistent row.

        WHOSE CHOICE THIS IS. The operator decision of 2026-08-24 recorded on phaze-i6lzt selected
        the label "Split the defect-shaped rows now (C5, D2, E3+E4)" and settled nothing about how
        to fix any of them; phaze-sy8z3 carries the mechanism as an open question with the four
        candidates named above. The choice made here is the implementing seat's, argued on its
        merits and open to review.
        """
        return unicodedata.normalize("NFC", v) if v is not None else v

    @model_validator(mode="after")
    def _require_path_when_moved(self) -> "ProposalStatePatch":
        """Per CONTEXT.md discretion: current_path is required when file_state=='moved'.

        Logically: a "moved" file MUST have a new path. An "unchanged" file
        has no new path (it stayed put). Caller that omits this gets a
        clear ValidationError before any DB work begins.
        """
        if self.file_state == "moved" and self.current_path is None:
            raise ValueError("current_path is required when file_state='moved'")
        return self


class ProposalStateResponse(BaseModel):
    """Success body of PATCH /proposals/{id}/state."""

    # Success body of PATCH /proposals/{id}/state (D-28).

    proposal_id: uuid.UUID
    proposal_state: str
    file_state: str | None = None
    current_path: str | None = None
    # phaze-g6is1: rows a scan or watcher had already admitted at the new current path. Retired when the
    # same file with nothing reviewed on it; otherwise kept beside the moved row (the controller log says
    # why). Both default to 0 so an agent reading an older controller's reply still parses it.
    duplicates_retired: int = 0
    duplicates_kept: int = 0


class ProposalExecutionClaim(BaseModel):
    """Body of the agent's pre-move check: the batch and reviewed destination one queued execute job carries."""

    # phaze-hbfms (review R1 F1). The execute job's payload is frozen at dispatch (D-23: the agent
    # reads no state back mid-job), so before the agent touches a file it asks the controller whether
    # the proposal is STILL claimed for this batch with this destination. The controller answers 204
    # only when the row is ``executing``, its ``exec_batch_id`` is ``batch_id``, and its reviewed
    # ``proposed_filename`` and ``proposed_path`` equal what the job is about to write; anything else
    # is 409, and the agent moves nothing for that proposal.
    #
    # ``proposed_path`` is sent exactly as the job carries it: dispatch folds a NULL column to ``""``
    # (``execution_dispatch.get_approved_proposals_grouped_by_agent``), and the controller folds the
    # same way before comparing.
    #
    # Neither string carries a ``max_length``: both are compared with unbounded ``Text`` columns
    # (wire-bounds rule 2), and a cap would turn one over-long stored name into a 422 that fails the
    # whole job closed, where today that name fails only its own proposal at step ``copy``
    # (``check_destination_name_fits``).

    model_config = ConfigDict(extra="forbid")

    batch_id: uuid.UUID
    proposed_path: str
    proposed_filename: str


ALREADY_EXECUTED_BY_THIS_BATCH = "proposal is already executed by this batch"
"""The claim check's 409 detail for a proposal this same batch already moved and reported (phaze-7c4gr, review R1 F4).

A second delivery of a finished job asks again for every proposal. The agent compares the detail with this
constant and skips such a proposal: nothing moved, nothing counted, no audit row. Any other 409 is a refusal.
"""

MISSING_SOURCE_PHRASE = "the source is missing"
"""Words every agent failure for a proposal whose source was already gone carries (``tasks/execution._settle_missing_source``).

The controller reads them (``services.proposal_review_again.attempt_evidence``) to tell the operator, on a row reviewed
again, that the file may already be at its destination. One constant, so the two sides cannot drift apart.
"""

RECOVERED_MOVE_OPERATION = "move (recovered)"
"""``ExecutionLog.operation`` of a row the CONTROLLER wrote from an agent's commit flag (phaze-7c4gr).

The agent writes ``moved:<proposal_id>`` into its job's metadata right after a move commits on disk. When the
job died before its reports landed, ``services.execution_evidence`` copies that flag into the audit log under
this operation, so the row is told apart from one the agent reported, without an error message (the audit page
shows ``error_message`` as a failure).
"""


def destination_display(proposed_path: str, proposed_filename: str) -> str:
    """The destination as an audit row records it: the relative folder and the file name (``""`` folder: the name alone)."""
    return f"{proposed_path.rstrip('/')}/{proposed_filename}" if proposed_path else proposed_filename


class PriorMove(BaseModel):
    """A finished move of this proposal from the file's current path, as the controller's audit log records it."""

    # ``extra="ignore"``: a newer controller may say more; the agent reads only these.
    model_config = ConfigDict(extra="ignore")

    execution_log_id: uuid.UUID
    destination_path: str  # ``destination_display`` of the destination that move wrote
    recovered: bool = False  # the row was written by the controller from the job's commit flag


class ProposalClaimAnswer(BaseModel):
    """The claim check's 200 body (phaze-7c4gr): yes, and an earlier attempt of this proposal already finished a move.

    The route answers a bare 204 when there is no such record, exactly as before. An agent built before this
    bead reads only the status code, so it ignores this body and behaves as it always did.
    """

    model_config = ConfigDict(extra="ignore")

    prior_move: PriorMove | None = None
