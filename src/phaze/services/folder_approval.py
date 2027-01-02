"""Approve this folder (phaze-5wxqa): every pending file of one folder, whatever its confidence, after one look at the list.

Operator decision 2026-12-27, epic phaze-68agn (quoted in full in
``docs/design/0008-changes-review-approval-boundary.md``): "Approve this folder" may include names below 90%
confidence, because phaze lists every file and asks once. This module is the whole of that exception. The 90%
bulk path (:mod:`phaze.services.proposal_queries`) is unchanged, and nothing here is reachable from it.

What the operator approves is exactly the list the dialog showed, and nothing else:

* **The list is sealed.** :func:`preview_folder` lists the rows; :func:`seal_manifest` turns that list into one
  signed value: a purpose label, the folder's exact stored text, the search, the time of issue, and for each row
  its id, its version (``updated_at``) and a seal over the review digest (:func:`proposal_review_digest`: both
  names, both folders, the confidence) and the full new path the dialog showed. The signature is HMAC-SHA256 with
  a random key made when the process starts, over the login session too when there is one. So a client can only
  send back a list phaze itself made for this session, less than 30 minutes ago. After a restart every open
  dialog is refused with "open the folder again"; nothing is approved.
* **The write checks it again, under lock.** :func:`approve_folder` locks the listed rows (``FOR UPDATE``, in id
  order), then checks each one's status, folder, version, seal, collisions and name rules, then updates them in the
  same transaction. Every listed row ends in exactly one of: approved, already approved, not approved (changed,
  collides now, or set aside now, each named with its reason) and no longer waiting. A row added to the folder
  after the list is not approved either (it was not listed): the result names it when it could have been
  approved, and counts it when it is itself left out (a colliding path, set aside, a rule).
* **A lock conflict approves nothing.** Two folder approvals lock in the same order and never deadlock each other,
  but the 90% bulk approve and the batch undo update rows without an order, so Postgres may abort this side
  (``40P01``, or ``40001``). That rolls back the whole transaction and answers 409 :data:`LOCK_CONFLICT`, as
  :func:`phaze.services.execution_dispatch.claim_listed_selection` does; the operator presses Approve again.
* **The new path is Execute's.** The path in the seal is :func:`display_destination` with the agent's scan
  roots, the function the Execute preflight and dialog use, read again inside the approving transaction.

Rows never listed as approvable, each with the reason the dialog prints: a failed move, a copy set aside on the
Duplicates page, a new path that collides with any pending, approved or moving row (inside or outside the folder:
:func:`get_review_collision_ids`), a name or folder that breaks a rule, and a missing confidence score. The last
is the implementer's decision, not the operator's: the decision covers names *below* 90%, and a row with no score
is not below 90%.

Folder identity is byte equality on ``coalesce(proposed_path, '')`` (:data:`FOLDER_KEY`), in the read and in the
UPDATE's WHERE: a folder whose name starts with another's, or differs only in case or Unicode form, is another
folder. The rename-in-place group (no folder) has no folder action.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import math
import re
import secrets
import time
from typing import TYPE_CHECKING, Any, Final
import uuid

from sqlalchemy import DateTime, String, func, literal, select, update, values
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import selectinload
from sqlalchemy.sql import column
import structlog

from phaze.models.agent import Agent
from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from phaze.services.collision import get_review_collision_ids
from phaze.services.destination_display import display_destination
from phaze.services.destination_validation import describe_violations, source_name_of, validate_proposed_destination
from phaze.services.proposal_queries import ProposalReviewToken, changes_search_clause, proposal_review_digest
from phaze.services.review_changes import FOLDER_KEY, GROUP_DIGEST_LENGTH, group_digest
from phaze.services.stage_status import set_aside_proposal_clause


logger = structlog.get_logger(__name__)


if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession


FOLDER_APPROVAL_CAP: Final[int] = 500
"""The most rows one folder approval lists, and so the most it can approve. The rest wait for the next one."""
LOW_CONFIDENCE: Final[float] = 0.9
"""Below this a row is marked in the dialog: the bulk path's own floor, which this action alone may go under."""
MANIFEST_PURPOSE: Final[str] = "phaze/changes-review/approve-folder/v1"
MANIFEST_MAX_AGE_SECONDS: Final[int] = 30 * 60
MANIFEST_MAX_LENGTH: Final[int] = 100_000
"""The longest manifest the route reads: 500 rows of about 95 characters, in base64, with room to spare."""
_SEAL_LENGTH: Final[int] = 32
_KEY: Final[bytes] = secrets.token_bytes(32)
_DIGEST_PATTERN: Final[re.Pattern[str]] = re.compile(rf"[0-9a-f]{{{GROUP_DIGEST_LENGTH}}}")
_NAMES_SHOWN: Final[int] = 5

NOT_CHECKED: Final[str] = "This list could not be checked, so nothing was approved. Open the folder again."
EXPIRED: Final[str] = "This list was opened more than 30 minutes ago, so nothing was approved. Open the folder again."
OTHER_FOLDER: Final[str] = "This list is for another folder, so nothing was approved. Open the folder again."
NO_FOLDER: Final[str] = "No folder was named, so nothing was listed. Reload the list and try again."
LOCK_CONFLICT: Final[str] = "Another change to these files happened at the same moment, so nothing was approved. Press Approve again."
LOCK_CONFLICT_SQLSTATES: Final[frozenset[str]] = frozenset({"40P01", "40001"})
"""deadlock_detected and serialization_failure: Postgres aborted this side of a lock conflict, and nothing it did survives."""


class FolderApprovalRefused(Exception):
    """A folder request phaze refuses before it writes anything: ``status`` and one plain sentence for the operator."""

    def __init__(self, status: int, sentence: str) -> None:
        super().__init__(sentence)
        self.status = status
        self.sentence = sentence


@dataclass(frozen=True, slots=True)
class FolderRow:
    """One file of the folder as the dialog lists it: the row, the full new path, and why it is left out (None: included)."""

    proposal: RenameProposal
    destination: str
    reason: str | None = None

    @property
    def low(self) -> bool:
        """Below 90%: marked in the dialog and counted in its heading."""
        return self.proposal.confidence is not None and self.proposal.confidence < LOW_CONFIDENCE

    @property
    def percent(self) -> int | None:
        """The confidence in whole percent, rounded DOWN, so the number and the "below 90%" mark never disagree (0.896 is 89%).

        ``round(..., 6)`` first, so a value a float cannot hold exactly (0.57 is 56.99999999999999 times 100) is not floored one low.
        """
        confidence = self.proposal.confidence
        return None if confidence is None else math.floor(round(confidence * 100, 6))


@dataclass
class FolderPreview:
    """What the dialog shows: the rows it will approve (at most 500), the ones it leaves out and why, and what it cannot show."""

    folder: str
    search: str
    listed: list[FolderRow] = field(default_factory=list)
    excluded: list[FolderRow] = field(default_factory=list)
    excluded_more: int = 0
    more: int = 0
    hidden_by_search: int = 0

    @property
    def low_count(self) -> int:
        return sum(1 for row in self.listed if row.low)


@dataclass(frozen=True, slots=True)
class Manifest:
    """A checked manifest: the folder, the search, and ``{id: (version, seal)}`` of every listed row."""

    folder: str
    search: str
    rows: dict[uuid.UUID, tuple[int, bytes]]
    seen: frozenset[uuid.UUID] = frozenset()
    """The rows the dialog showed as left out, with their reason: not counted again as left out in the result."""


@dataclass
class FolderApprovalResult:
    """What the write did: the approved versions (for the batch undo), and the names of the rows it did not approve.

    Every listed row is in exactly one of ``approved``, ``already``, ``changed``, ``collides``, ``set_aside`` and
    ``gone``, so they add up to ``listed`` (:attr:`accounted`). ``added`` names rows not listed that could have been
    approved; ``added_left_out`` counts rows not listed that are themselves left out.
    """

    approved: list[ProposalReviewToken]
    changed: list[str]
    gone: int
    added: list[str]
    listed: int
    already: int = 0
    approved_changed: list[str] = field(default_factory=list)
    collides: list[str] = field(default_factory=list)
    set_aside: list[str] = field(default_factory=list)
    added_left_out: int = 0

    @property
    def accounted(self) -> int:
        return (
            len(self.approved) + self.already + len(self.approved_changed) + len(self.changed) + len(self.collides) + len(self.set_aside) + self.gone
        )

    @property
    def complete(self) -> bool:
        """Nothing listed or added was left unapproved: the result sentence may then go away by itself."""
        return not (self.changed or self.approved_changed or self.collides or self.set_aside or self.added or self.added_left_out or self.gone)


def _version(proposal: RenameProposal) -> int:
    """The row's ``updated_at`` in whole microseconds since 1970: exact, and short on the wire."""
    stamp = proposal.updated_at
    return int(stamp.timestamp()) * 1_000_000 + stamp.microsecond


def row_seal(proposal: RenameProposal, destination: str) -> str:
    """The review digest and the full new path, as one short value: what the dialog showed for this row."""
    encoded = json.dumps([proposal_review_digest(proposal), destination], ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:_SEAL_LENGTH]


def _session_binding(login_session: str | None) -> bytes:
    """The login session as the MAC sees it: a hash, so the cookie itself is in no form, no log and no page."""
    return hashlib.sha256(login_session.encode("utf-8", "surrogatepass")).digest() if login_session else b""


def _mac(payload: bytes, login_session: str | None) -> bytes:
    return hmac.new(_KEY, MANIFEST_PURPOSE.encode() + b"\0" + _session_binding(login_session) + b"\0" + payload, hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def seal_manifest(preview: FolderPreview, *, login_session: str | None, now: float | None = None) -> str:
    """The signed list the dialog's Approve sends back. Never logged: it names every listed row."""
    payload = json.dumps(
        {
            "p": MANIFEST_PURPOSE,
            "f": preview.folder,
            "q": preview.search,
            "t": int(time.time() if now is None else now),
            "r": [[row.proposal.id.hex, _version(row.proposal), row_seal(row.proposal, row.destination)] for row in preview.listed],
            "x": [row.proposal.id.hex for row in preview.excluded],
        },
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode()
    return f"{_b64(payload)}.{_b64(_mac(payload, login_session))}"


def open_manifest(value: str, *, folder_digest: str, login_session: str | None, now: float | None = None) -> Manifest:
    """Check a manifest before anything is read: signature (constant time), purpose, age and folder. Refuse with a sentence.

    Every comparison is of bytes: ``hmac.compare_digest`` raises ``TypeError`` on a ``str`` holding anything but ASCII.
    """
    if not _DIGEST_PATTERN.fullmatch(folder_digest):
        raise FolderApprovalRefused(400, NO_FOLDER)
    try:
        encoded, signature = value.split(".", 1)
        payload = _unb64(encoded)
        mac = _unb64(signature)
    except ValueError as exc:
        raise FolderApprovalRefused(400, NOT_CHECKED) from exc
    if not hmac.compare_digest(mac, _mac(payload, login_session)):
        raise FolderApprovalRefused(400, NOT_CHECKED)
    try:
        data = json.loads(payload)
        folder, search, issued = str(data["f"]), str(data["q"]), int(data["t"])
        if data["p"] != MANIFEST_PURPOSE:
            raise ValueError(data["p"])
        rows = {uuid.UUID(hex=raw_id): (int(version), str(seal).encode("ascii")) for raw_id, version, seal in data["r"]}
        seen = frozenset(uuid.UUID(hex=raw_id) for raw_id in data["x"])
    except (KeyError, TypeError, ValueError) as exc:  # a signed payload phaze did not write: treat it like a forgery
        raise FolderApprovalRefused(400, NOT_CHECKED) from exc
    current = time.time() if now is None else now
    if not 0 <= current - issued <= MANIFEST_MAX_AGE_SECONDS:
        raise FolderApprovalRefused(409, EXPIRED)
    if not hmac.compare_digest(group_digest(folder).encode(), folder_digest.encode("utf-8", "surrogatepass")):
        raise FolderApprovalRefused(400, OTHER_FOLDER)
    return Manifest(folder=folder, search=search, rows=rows, seen=seen)


async def resolve_folder(session: AsyncSession, digest: str) -> str:
    """The stored folder text behind a heading's short digest. A folder name is never put in a URL; the digest is."""
    if not _DIGEST_PATTERN.fullmatch(digest):
        raise FolderApprovalRefused(400, NO_FOLDER)
    keys = (
        (
            await session.execute(
                select(FOLDER_KEY).where(func.substr(func.md5(FOLDER_KEY), 1, GROUP_DIGEST_LENGTH) == digest, FOLDER_KEY != "").distinct().limit(2)
            )
        )
        .scalars()
        .all()
    )
    if not keys:
        raise FolderApprovalRefused(404, "This folder has no files any more. Reload the list to see it as it is now.")
    if len(keys) > 1:  # pragma: no cover - a 48-bit digest collision between two stored folders
        raise FolderApprovalRefused(
            409, "Two folders share this short name, so this one cannot be approved as a whole. Approve its files one at a time."
        )
    return str(keys[0])


def _in_folder(folder: str) -> ColumnElement[bool]:
    """Byte equality with the stored folder text: never a prefix, a pattern, a case fold or a Unicode normal form."""
    return FOLDER_KEY == literal(folder)  # noqa: SIM300 - FOLDER_KEY is a column expression, not a constant


def _search_where(search: str) -> tuple[ColumnElement[bool], ...]:
    clause = changes_search_clause(search)
    return () if clause is None else (clause,)


async def _agent_roots(session: AsyncSession, proposals: Sequence[RenameProposal]) -> dict[str, list[str]]:
    agent_ids = {proposal.file.agent_id for proposal in proposals}
    if not agent_ids:
        return {}
    rows = (await session.execute(select(Agent.id, Agent.scan_roots).where(Agent.id.in_(agent_ids)))).all()
    return {row.id: list(row.scan_roots or []) for row in rows}


def _destination(proposal: RenameProposal, roots: dict[str, list[str]]) -> str:
    return display_destination(proposal.file.current_path, proposal.proposed_path, proposal.proposed_filename, roots.get(proposal.file.agent_id, ()))


def _reason(proposal: RenameProposal, *, set_aside: bool, collision_ids: set[str]) -> str | None:
    """Why a row of the folder is left out of the approval, in the dialog's words; None when it is included."""
    if proposal.status == ProposalStatus.FAILED.value:
        return "A move of this file failed. Review it on its own."
    if set_aside:
        return "Set aside on the Duplicates page as a copy of another file."
    if str(proposal.id) in collision_ids:
        return "Its new path is the same as another file's. Change one of them first."
    violations = validate_proposed_destination(proposal.proposed_filename, proposal.proposed_path, source_name_of(proposal.file.current_path))
    if violations:
        return f"{describe_violations(violations)} Edit it first."
    if proposal.confidence is None:
        return "No confidence score. Approve it on its own."
    return None


async def _folder_rows(
    session: AsyncSession, folder: str, search: str, *, statuses: tuple[str, ...], exclude_ids: Sequence[uuid.UUID] = ()
) -> list[tuple[RenameProposal, bool]]:
    """The folder's rows in ``statuses`` matching ``search``, by current name, each with its set-aside flag."""
    stmt = (
        select(RenameProposal, set_aside_proposal_clause().label("set_aside"))
        .join(FileRecord, RenameProposal.file_id == FileRecord.id)
        .options(selectinload(RenameProposal.file))
        .where(_in_folder(folder), RenameProposal.status.in_(statuses), *_search_where(search))
        .order_by(FileRecord.original_filename, RenameProposal.id)
    )
    if exclude_ids:
        stmt = stmt.where(RenameProposal.id.not_in(list(exclude_ids)))
    return [(row[0], bool(row[1])) for row in (await session.execute(stmt)).all()]


async def preview_folder(session: AsyncSession, folder: str, search: str) -> FolderPreview:
    """Everything the dialog lists for one folder under the list's search. Reads only; approves nothing."""
    preview = FolderPreview(folder=folder, search=search)
    rows = await _folder_rows(session, folder, search, statuses=(ProposalStatus.PENDING.value, ProposalStatus.FAILED.value))
    collision_ids = await get_review_collision_ids(session)
    roots = await _agent_roots(session, [proposal for proposal, _ in rows])
    approvable: list[FolderRow] = []
    for proposal, set_aside in rows:
        row = FolderRow(proposal, _destination(proposal, roots), _reason(proposal, set_aside=set_aside, collision_ids=collision_ids))
        (preview.excluded if row.reason else approvable).append(row)
    preview.excluded_more = max(0, len(preview.excluded) - FOLDER_APPROVAL_CAP)
    del preview.excluded[FOLDER_APPROVAL_CAP:]
    preview.listed = approvable[:FOLDER_APPROVAL_CAP]
    preview.more = len(approvable) - len(preview.listed)
    if changes_search_clause(search) is not None:
        everyone = (
            await session.execute(
                select(func.count()).select_from(RenameProposal).where(_in_folder(folder), RenameProposal.status == ProposalStatus.PENDING.value)
            )
        ).scalar_one()
        preview.hidden_by_search = everyone - sum(1 for proposal, _ in rows if proposal.status == ProposalStatus.PENDING.value)
    return preview


async def approve_folder(session: AsyncSession, manifest: Manifest) -> FolderApprovalResult:
    """Approve the listed rows that are still exactly as listed: lock, check, write, in one transaction, one commit.

    The lock comes first (``FOR UPDATE OF proposals``, ids in order), so no write to a listed ROW can land between the
    checks below and the UPDATE. What the lock cannot hold is another table: a Duplicates resolve that sets a listed
    row's file aside commits a ``dedup_resolution`` row, not a write to the proposal. So the UPDATE carries the
    status, version, folder, set-aside and search guards in its WHERE, as every approval write in phaze does, and a
    checked row the UPDATE did not give back is named too (set aside now, or changed). There is no confidence guard:
    that is the one rule this action does not apply (operator decision 2026-12-27, epic phaze-68agn, quoted in
    docs/design/0008-changes-review-approval-boundary.md).

    A lock conflict Postgres breaks by aborting this side (:data:`LOCK_CONFLICT_SQLSTATES`) rolls everything back and
    is refused with :data:`LOCK_CONFLICT`, a 409: nothing was approved, and pressing Approve again is safe.
    """
    try:
        result = await _approve_listed(session, manifest)
    except DBAPIError as exc:
        sqlstate = getattr(exc.orig, "sqlstate", None)
        if sqlstate not in LOCK_CONFLICT_SQLSTATES:
            raise
        await session.rollback()
        logger.warning("folder approval: lost a lock conflict; nothing was approved", sqlstate=sqlstate, listed=len(manifest.rows))
        raise FolderApprovalRefused(409, LOCK_CONFLICT) from exc
    await session.commit()
    return result


_APPROVED_AS_LISTED = frozenset({ProposalStatus.APPROVED.value, ProposalStatus.EXECUTING.value, ProposalStatus.EXECUTED.value})


async def _approve_listed(session: AsyncSession, manifest: Manifest) -> FolderApprovalResult:
    """:func:`approve_folder`'s transaction, up to the commit."""
    ids = sorted(manifest.rows)
    locked = (
        (
            await session.execute(
                select(RenameProposal, set_aside_proposal_clause().label("set_aside"))
                .options(selectinload(RenameProposal.file))
                .where(RenameProposal.id.in_(ids))
                .order_by(RenameProposal.id)
                .with_for_update(of=RenameProposal)
            )
        ).all()
        if ids
        else []
    )
    found = {row[0].id: (row[0], bool(row[1])) for row in locked}
    collision_ids = await get_review_collision_ids(session)
    roots = await _agent_roots(session, [proposal for proposal, _ in found.values()])
    matching = set(found)
    if ids and changes_search_clause(manifest.search) is not None:
        matching = set(
            (await session.execute(select(RenameProposal.id).where(RenameProposal.id.in_(ids), *_search_where(manifest.search)))).scalars().all()
        )
    result = FolderApprovalResult(approved=[], changed=[], gone=len(ids) - len(found), added=[], listed=len(ids))
    still: list[RenameProposal] = []
    for proposal_id in ids:
        if proposal_id not in found:
            continue
        proposal, set_aside = found[proposal_id]
        version, seal = manifest.rows[proposal_id]
        name = proposal.file.original_filename
        as_listed = (
            (proposal.proposed_path or "") == manifest.folder
            and proposal_id in matching
            and hmac.compare_digest(row_seal(proposal, _destination(proposal, roots)).encode("ascii"), seal)
        )
        if as_listed and proposal.status in _APPROVED_AS_LISTED:
            # A second press of the same Approve, or the row was approved on its own, or it was approved as listed and is already moving or
            # moved (executing, executed): nothing to do, and it is NOT a change after the list was seen.
            result.already += 1
        elif not as_listed and proposal.status in _APPROVED_AS_LISTED:
            # Approved already, and what the list showed is no longer true: the proposal was edited and approved in another tab, or its
            # file changed since. Nothing is changed here and it is never reported as "not approved": it is approved (phaze-ys1oo).
            result.approved_changed.append(name)
        elif not as_listed or proposal.status != ProposalStatus.PENDING.value or _version(proposal) != version:
            result.changed.append(name)
        elif set_aside:
            result.set_aside.append(name)
        elif str(proposal.id) in collision_ids:
            result.collides.append(name)
        elif _reason(proposal, set_aside=set_aside, collision_ids=collision_ids) is not None:
            result.changed.append(name)  # a list phaze did not make this way (a row the dialog left out): never approved
        else:
            still.append(proposal)
    if still:
        # phaze-ys1oo: the file hash read under the row lock above, the one the seal was checked against, is stored as the approved content.
        pairs = values(
            column("id", PGUUID(as_uuid=True)), column("updated_at", DateTime(timezone=True)), column("file_sha256", String(64)), name="folder_token"
        ).data([(proposal.id, proposal.updated_at, proposal.file.sha256_hash) for proposal in still])
        written = await session.execute(
            update(RenameProposal)
            .where(
                RenameProposal.id == pairs.c.id,
                RenameProposal.updated_at == pairs.c.updated_at,
                RenameProposal.status == ProposalStatus.PENDING.value,
                _in_folder(manifest.folder),
                ~set_aside_proposal_clause(),
                *_search_where(manifest.search),
            )
            .values(status=ProposalStatus.APPROVED.value, approved_sha256=pairs.c.file_sha256, sent_back_reason=None)
            .returning(RenameProposal.id, RenameProposal.updated_at)
        )
        digests = {proposal.id: proposal_review_digest(proposal) for proposal in still}
        # nosemgrep: python.sqlalchemy.performance.performance-improvements.len-all-count
        result.approved = [ProposalReviewToken(proposal_id, updated_at, digests[proposal_id]) for proposal_id, updated_at in written.all()]
        written_ids = {token.proposal_id for token in result.approved}
        await _name_the_skipped(session, result, [proposal for proposal in still if proposal.id not in written_ids])
    result.added, result.added_left_out = await _added_since(session, manifest, ids)
    return result


async def _name_the_skipped(session: AsyncSession, result: FolderApprovalResult, skipped: Sequence[RenameProposal]) -> None:
    """A checked row the UPDATE did not write changed where the row lock does not reach: set aside since, or its file renamed out of the search."""
    if not skipped:
        return
    now_set_aside = set(
        (
            await session.execute(
                select(RenameProposal.id).where(RenameProposal.id.in_([proposal.id for proposal in skipped]), set_aside_proposal_clause())
            )
        )
        .scalars()
        .all()
    )
    for proposal in skipped:
        (result.set_aside if proposal.id in now_set_aside else result.changed).append(proposal.file.original_filename)


async def _added_since(session: AsyncSession, manifest: Manifest, listed: Sequence[uuid.UUID]) -> tuple[list[str], int]:
    """The folder's pending rows that were not on the list (added since, or past the first 500).

    Returns the names of those that could be approved now, and how many of the rest are left out (a colliding path,
    set aside, a rule, no score) that the dialog did not show as left out: counted, not named; opening the folder
    again names each with its reason. A row the dialog showed as left out is not counted again.
    """
    rows = await _folder_rows(session, manifest.folder, manifest.search, statuses=(ProposalStatus.PENDING.value,), exclude_ids=listed)
    if not rows:
        return [], 0
    collision_ids = await get_review_collision_ids(session)
    names = [
        proposal.file.original_filename for proposal, set_aside in rows if _reason(proposal, set_aside=set_aside, collision_ids=collision_ids) is None
    ]
    left_out = sum(
        1
        for proposal, set_aside in rows
        if proposal.id not in manifest.seen and _reason(proposal, set_aside=set_aside, collision_ids=collision_ids) is not None
    )
    return names, left_out


def _names(names: Sequence[str]) -> str:
    shown = ", ".join(names[:_NAMES_SHOWN])
    return shown if len(names) <= _NAMES_SHOWN else f"{shown} and {len(names) - _NAMES_SHOWN} more"


def _files(count: int) -> str:
    return f"{count} {'file' if count == 1 else 'files'}"


def folder_result_sentence(result: FolderApprovalResult, folder: str) -> str:
    """The sentence under the Bulk approval button after a folder approval: what was approved, and every row that was not, with why."""
    parts = [f"Approved {_files(len(result.approved))} in {folder}."]
    if result.already:
        parts.append(f"{result.already} listed {'file was' if result.already == 1 else 'files were'} already approved.")
    if result.approved_changed:
        parts.append(
            "Already approved, but the proposal or its file changed after you saw the list, and nothing was changed here. "
            f"Check it on the Approved tab (or Moving or moved): {_names(result.approved_changed)}."
        )
    if result.changed:
        parts.append(f"Not approved, because they changed after you saw the list: {_names(result.changed)}.")
    if result.collides:
        parts.append(f"Not approved, because their new path is now the same as another file's: {_names(result.collides)}.")
    if result.set_aside:
        parts.append(f"Not approved, because they were set aside on the Duplicates page since: {_names(result.set_aside)}.")
    if result.gone:
        parts.append(f"{result.gone} listed {'file is' if result.gone == 1 else 'files are'} no longer waiting for review.")
    if result.added:
        parts.append(f"Not approved, because they were not on the list you approved: {_names(result.added)}.")
    if result.added_left_out:
        one = result.added_left_out == 1
        parts.append(
            f"{_files(result.added_left_out)} of this folder not on the list {'is' if one else 'are'} left out"
            f" (a colliding path, set aside, no confidence score, or a rule) and {'was' if one else 'were'} not approved."
        )
    if result.changed or result.collides or result.set_aside or result.added or result.added_left_out:
        parts.append("Open the folder again to see them.")
    return " ".join(parts)


def login_session_of(scope_state: dict[str, Any], cookies: dict[str, str]) -> str | None:
    """The login session a manifest is bound to, or None when phaze runs with login off."""
    from phaze.web.login import SESSION_COOKIE  # noqa: PLC0415 - keep the service importable without the web layer

    return cookies.get(SESSION_COOKIE) or None if scope_state.get("phaze_logged_in") else None
