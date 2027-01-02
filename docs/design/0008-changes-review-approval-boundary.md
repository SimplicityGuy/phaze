# ADR 0008: Changes Review Approval Boundary

**Status:** Accepted

## Decision

Changes Review is the only UI workspace that authorizes filename, destination, and tag changes.

Filename and destination are one atomic decision. Both values are persisted on one
`RenameProposal`, governed by one `status`, one optimistic-concurrency token, and one execution/audit
chain. Approving that row authorizes both dimensions, including a rename-in-place when
`proposed_path` is null. No approval control may hide either value.

Tag changes remain an independent decision in the same workspace. They cannot share the proposal
approval without inventing persisted state: proposed tags are computed after an executed move, and
the first durable authorization record is the append-only `TagWriteLog` created when the operator
dispatches the write. That log stores before/after snapshots, verification discrepancies, and the
undo boundary. A rename approval therefore never authorizes tags, and a tag approval never changes
the proposal status.

The canonical operator vocabulary is:

| UI state | Persisted proposal state | Tag-write meaning |
| --- | --- | --- |
| Needs Review | `pending` | computed change has not been dispatched |
| Approved | `approved` | files waiting to be moved; the count the Execute page shows (amended, phaze-mt925) |
| Moving or moved | `executing` or `executed` | files a running batch has claimed, or already moved; completed writes are retained in the audit log (phaze-mt925) |
| Blocked | `failed` | failed, verification-failed, or discrepant write |
| Rejected | `rejected` | not applicable; tags have no persisted rejection state |

`All` is the union of those states. Every persisted status sits under exactly one non-All tab. The UI mapping does not migrate or collapse persisted statuses;
`approved` and `executed` must remain distinct for dispatch and audit.

### Amendment (phaze-te2g3): presentation may carry `executed` as its own count

The table above maps one operator state onto two persisted statuses, and that mapping is correct
for Changes Review, which is a decision surface: an operator asking "what have I authorized" wants
`approved` and `executed` together. It is wrong for a surface whose question is "what is still to
dispatch", and Execute is exactly that surface.

So a count set built from proposal statuses may present `executed` as its OWN number alongside
`approved`, rather than summing the two into Approved. `ProposalStats`
(`services/proposal_queries.py`) does this: `approved` counts persisted `approved` only, and
`executed` is a separate term in the same aggregate. `ChangesReviewStats`
(`services/review.py`) kept the union when this was written; the phaze-mt925 amendment below superseded that.

This is not a divergence from the decision, it is the reason the decision insists the two statuses
stay distinct. The defect that prompted the amendment was the opposite of a collapse: `executed`
was counted by the total and by no visible status, so an executed proposal inflated Total while
appearing under none of Needs Review / Approved / Rejected, and the numbers on the Execute card
silently failed to account for every row they claimed to summarize. A surface that shows this count
set must show every term of it.

Presentation only. No status is migrated, collapsed, or rewritten; `approved` and `executed` remain
distinct in the persisted data for dispatch and audit exactly as stated above.

### Amendment (phaze-mt925, 2026-12-26): Approved holds only approved; Moving or moved is its own tab

The 2026-12-14 judge review found Changes Review's Approved tab reading 65 while the Execute page read 58,
because the union above counted `executing` and `executed` rows into Approved. Operator decision, asked in
the dispatch session on 2026-12-25 (epic phaze-id72r), question as put: "On Changes Review, the 'Approved'
tab also counts files being moved and files already moved, so it disagrees with the Execute page (65 against
58 in the review). A design decision (ADR 0008 [docs/design/0008-changes-review-approval-boundary.md]) defines it that way on purpose. Change it?" Answer as
given (selected option label): "Split into two tabs (Recommended)". Durable record: the epic phaze-id72r
description.

So Approved now counts persisted `approved` only, and a second tab,
"Moving or moved" (`status=executed` in the address), holds `executing` and `executed` rows, which gives a
running batch's rows a visible home. The phaze-te2g3 amendment above still stands: `ChangesReviewStats`
now carries `executed` as its own term, so the tab counts sum to All. A link with `status=approved` still
works; it now shows only the files waiting to be moved. No status is migrated or rewritten.

Correction (phaze-dwkiq, 2026-12-31). This amendment said Approved is "equal to Execute's approved count". That stopped
being true when Summary and Execute began counting only what can be sent (phaze-yic78): their number is now "Ready to
execute", the approved rows an agent can take now (Execute's own count, the rule the rail and the preflight
share). Approved rows held by a file server that is stopped or too old to run Execute stay Approved and are
left out of it, and Summary says how many (its words: "of <N> approved; the rest cannot be sent now"). So Changes
Review's Approved tab equals Ready to execute only when every approved row can be sent. Both are counts of
persisted `approved` rows; nothing here changes a status.

### Amendment (phaze-5wxqa, 2027-01-01): "Approve this folder" may approve files below 90%

Operator decision, 2026-12-27, epic phaze-68agn. Question as put, in the dispatcher's update of 06:51: "3. Let
"Approve this folder" include names below 90% confidence? phaze would list every file and ask you once." Answer as
given, verbatim: "yes to all". (The answer covered every numbered question of that update at once.) Durable record: the
epic phaze-68agn description.

Everything else in this amendment is the implementer's decision, not the operator's.

A folder heading in the grouped list (Needs Review and All tabs) has "Approve this folder". It opens phaze's own dialog,
which lists every pending file of that folder under the list's search, across pages: the old and new name, the full new
path, the confidence, and the files below 90% marked and counted in the heading. It then lists the files it leaves out,
each with its reason. One press approves exactly the listed files. This is the only place a file below 90% is approved
with others. The 90% bulk path below is unchanged: hand-ticked rows below 90% are still refused there, and its message
now says how to approve them instead of asking for a threshold that cannot go lower.

- **Bound to the list.** The dialog's Approve sends one signed list (`services/folder_approval.py`): a purpose label,
  the folder's stored text, the search, the time of issue, and per file its id, its version and a seal over its review
  digest and the full new path shown. The signature is HMAC-SHA256 with a key made when the process starts, over the
  login session too. A list that phaze did not make for this session, one older than 30 minutes, or one for another
  folder is refused with a sentence and writes nothing; after a restart or a new login the operator opens the folder
  again.
- **Checked under lock.** The write locks the listed rows (`FOR UPDATE`, in id order), checks status, folder, version,
  seal, collisions and the name rules, and updates in the same transaction. The UPDATE repeats the set-aside guard,
  because a Duplicates resolve writes another table that the row lock does not hold. Every listed file ends as
  approved, already approved, not approved (changed, collides now, or set aside now, each named with that reason) or
  no longer waiting. A file added to the folder after the list is not approved: it is named when it could have been,
  and counted when it is itself left out. A result that leaves any file unapproved stays on screen until it is
  dismissed. A second press approves nothing more.
- **A lock conflict approves nothing.** The bulk approve, its content-change lock (below) and the batch undo take
  rows in their own orders, so Postgres may abort a folder approval to break a deadlock. The whole transaction rolls back and the operator gets a
  409 that says nothing was approved and to press Approve again, as the Execute claim does.
- **The new path is Execute's.** It is computed with `display_destination`, the function the Execute preflight and
  dialog use, and computed again inside the approving transaction.
- **Left out, with the reason shown:** a failed move, a copy set aside on the Duplicates page, a new path that collides
  with any pending, approved or moving row (inside or outside the folder), a name or folder that breaks a rule, and a
  file with no confidence score. A file with no score is left out because the decision covers names below 90%, and a
  file with no score is not below 90%.
- **Limits.** At most 500 files are listed and approved at once; the dialog says how many more wait. The folder is its
  exact stored text, so a folder whose name only starts the same, or differs in case or Unicode form, is another
  folder. The rename-in-place group is not a folder and has no folder action. Rows outside the folder are not
  locked, so a row outside it that starts to collide after the check can still be saved, as with a single Approve;
  Execute checks collisions again before it moves anything and refuses the batch.

### Amendment (phaze-qo9bp, 2027-01-01): an approval is refused when the file's content changed since it was shown

Operator decision, 2027-01-01, bead phaze-qo9bp. Question as put, relayed by the dispatcher: "Should phaze refuse an
approval if the file's content changed after the proposal was shown?" Answer as given: "yes". It covers approval only
(single, bulk and folder). Durable record: the comments of phaze-qo9bp. The rest of this amendment is the
implementer's decision.

An in-place rescan (`src/phaze/routers/agent_files.py`) rewrites a file's hash, size and type and never writes its proposal, so
neither `updated_at` nor the review digest noticed. The digest now also covers `files.sha256_hash` (not the size: an
unchanged hash stays approvable, and a rescan that found the same bytes changes nothing). "Shown" is the render of
the row, page or dialog: every token is made there. No migration.

- **Single.** A new approval must send the digest its button carries; without it the answer is 400. A changed digest
  is a 409 ("content or name changed"; the digest cannot tell which), the row stays pending, and Reload this row shows
  it as it is now. Approving the reloaded row works.
- **Bulk and folder.** Bulk skips the row and its message gives a count, not names: "In N of them the file's content
  or name changed after it was shown". N counts the skipped rows whose file changed, whatever else also kept them out
  (a collision, say). Folder names each file, as for any changed row. An approval repeated on a row that is already
  approved is never "not approved": a single repeat says it is already approved and, when its digest differs, that the
  proposal or its file changed; a repeat with no digest says only that it is already approved. Folder names the file
  and points to the Approved tab, without blaming the file, because another tab may have edited and approved it. Each
  changes nothing (status after a rescan is phaze-ys1oo).
- **Atomic with a rescan.** A single or bulk approval locks the still-pending proposal rows it names (`FOR UPDATE`, id
  order; never approved rows, which Execute's claim locks in another order). A folder approval locks every listed row,
  as it always has. Each then reads the
  file, as a new statement: under READ COMMITTED a statement that waited on the lock reads other tables from the
  snapshot it took before waiting. No `files` lock, so no new lock order with the execution PATCH or the scan
  deletion. A rescan that commits after that read is ordered after the approval. A bulk approval that Postgres
  aborts to break a deadlock answers 409, nothing approved, as a folder approval does.
- **Not covered here.** Execute reads the hash at dispatch, so a rescan between approval and dispatch is not seen.
  Undo and the repeat of an approval already made do not approve anything new. (phaze-ys1oo, below, covers the rescan
  between approval and dispatch.)
- **Corrected by phaze-ys1oo.** The code comment behind "no new lock order" said the execution PATCH locks a proposal
  and then only reads its file. It does not: on a reported move it also locks the file rows
  (`file_path_locks.point_row_at_current_path`), after the proposal. The conclusion stands, for the other reason the
  comment gave: the scan-deletion cascade locks files and then proposals, so a files lock after a proposal lock would
  close a cycle with it.

### Amendment (phaze-ys1oo, 2027-01-01): Execute does not move a file whose approved content it cannot confirm

Operator decision, 2027-01-01, bead phaze-ys1oo. Question as put: "should Execute also refuse a file whose content
changed after you approved it, and send it back to review? I recommend yes, as a separate bead. It doesn't affect this
deploy." Answer as given: "yes". Durable record: the description of phaze-ys1oo.

Two more operator decisions, 2027-01-01 (AskUserQuestion, relayed by the dispatcher; durable record: the comments of
phaze-ys1oo; only the selected option labels are the operator's words):

- Question as put: "phaze will soon check at Execute that a file still has the content you approved. For files you
  approved BEFORE this upgrade, phaze has no record of that content. What should happen to them?" Answer (selected
  option label): "Keep the approvals (Recommended)".
- Question as put: "phaze's own tag writes also change a file's content. If a file has an approved move and phaze then
  writes its tags, what should Execute do? This should almost never happen, because phaze writes tags only after a file
  was moved." Answer (selected option label): "Back to review (Recommended)".

The dispatcher's decision, not the operator's: the send-back happens at the Execute click, inside the claim's
transaction, and the confirm dialog names the files first. The rest of this amendment is the implementer's decision
unless it says otherwise.

- **What is stored.** `proposals.approved_sha256` (migration 108) is the file hash the approval was checked against. The
  approving UPDATE writes it, in the same statement, from the hash the reviewed digest was compared with (single, bulk
  and folder), never from a later read. Undo, review again, reject and Execute's send-back clear it. A release back to
  `approved` (unsent rows, a cancelled batch) keeps it: the same approval of the same content stands. `executed` and
  `failed` rows keep it as the record of what the move was approved for.
- **The rule.** Execute moves an approved row only while `approved_sha256 = files.sha256_hash`
  (`execution_dispatch.back_to_review_clause`). Every reader that decides what Execute sends uses that one clause: the
  dialog's selection, the claim's UPDATE, the send-back, the ready count and Summary's unsendable-agents count. The row
  is part of the selection version with its reason, so a change between the dialog and the click refuses the click.
- **Send-back.** The click sends every such row the dialog listed back to `pending` (the Undo edge), in the claim's
  transaction and after it, and stores the reason in `proposals.sent_back_reason`. The review row shows it as a note
  until the next approval, edit, rejection, undo or new proposal text clears it. If only such rows are selected, the
  click moves nothing: the Execute page's button reads "SEND N BACK TO REVIEW" (its accessible name, "Send N back to
  review", starts with that text), and so does the confirm dialog's button ("Send N back to review"). The dialog then
  shows no backup advice, since nothing moves.
- **Held rows.** A file holds at most one pending proposal (`uq_proposals_file_id_pending`). A row that would go back
  while its file already has a pending proposal, or while a newer approved proposal of the same file goes back in the
  same click, is its own outcome in the selection (`held`, `execution_dispatch.held_reason_expr`), with its reason in the
  selection version. It stays approved, is neither moved nor sent back, and is not counted in "Send N". The dialog lists
  it under "Will not move, stays approved" with "Another proposal for this file is waiting in Needs review. Decide that
  one first." (or the newer-proposal variant). If only held rows remain, Execute is off and says why, so no button does
  nothing. Once the other proposal is decided, the row goes back at the next click. The send-back's UPDATE keeps the
  same two guards for the race: a pending proposal committed after the locked read leaves the row approved, fewer rows
  go back than the dialog listed, and the click is refused with nothing claimed; one still uncommitted when the
  send-back runs makes it wait and then fail with 23505 once that one commits, which also refuses the click.
- **Reasons.** `content_changed`: the file's hash is not the approved one. `approval_unrecorded`: no approved hash is
  stored. Migration 108 fills it for every row approved or executing at the upgrade, so this is an approval written
  without it afterwards, e.g. by a controller still on the old image during the upgrade. Its text says phaze has no
  record of what was approved, never that the content changed. Sending these rows back is the implementer's and the
  dispatcher's rule, not the operator's: the operator decided only the rows approved before the upgrade (2027-01-01, phaze-ys1oo).
- **Before the upgrade (the operator's "Keep the approvals", 2027-01-01, phaze-ys1oo).** Migration 108 stores each approved or executing row's
  current file hash. The accepted gap: a rescan that changed a file between its approval and the upgrade is not
  detected, and that approval moves as before.
- **phaze's own tag write (the operator's "Back to review", 2027-01-01, phaze-ys1oo).** The tag-write callback stores the new hash on the file
  (phaze-2zeu0), and no hash is carried forward to an approved proposal of the same file, so Execute sends it back with
  `content_changed`.
- **Locks.** No new row-lock order: the claim locks the approved proposals (agent, created_at, id) and reads files; its
  UPDATE and the send-back's UPDATE join files without locking them, each in a new snapshot, so a rescan committed after
  the locked read is still seen. A row that changed before the claim's UPDATE is left out of the claim, and the click is
  refused as changed; a row listed for send-back whose file changed back meanwhile is not sent back, and the click is
  refused. The send-back does take one new kind of wait: setting a row `pending` inserts into
  `uq_proposals_file_id_pending`, which waits for an uncommitted transaction that inserted a pending proposal for the
  same file (`store_proposals`) and then fails with 23505 if that one commits (see Held rows).
- **What this does not catch.** The check runs at the click, against the hash phaze has recorded. Three cases get
  past it, and the agent's own hash check then refuses the move ("sha256 mismatch for move source", `src/phaze/tasks/execution.py`),
  so the row ends `failed`, not sent back to review: a change phaze has not recorded yet; a rescan that commits after the
  claim; and a file that was already moved and whose rescan was kept on its old hash on purpose (`content_held` in
  `src/phaze/routers/agent_files.py`, a row with reviewed state). Separately, the agent hashes the source and then moves it: on one
  filesystem the move links the same file it hashed, with no second hash, so a write between the hash and the link
  moves the new content; across filesystems the published copy is hashed again (`src/phaze/tasks/execution_filesystem.py`), which
  refuses it.

## Consequences

- Propose remains generation and inspection only.
- The former destination and tag-write pages are compatibility aliases to Changes Review, not
  separate approval surfaces.
- Filename and destination are always rendered in full before proposal approval.
- Tag before/after values, discrepancies, and reversibility are shown in the same workspace, but
  only after execution makes a tag write eligible.
- Bulk proposal approval is limited to selected rows that are still `pending` and still at or above
  90% confidence when the server executes the update. Missing and low confidence remain individually
  reviewable. Disabled and excluded reasons are visible text, never tooltip-only. The one exception is
  "Approve this folder" (the phaze-5wxqa amendment above), which approves files below 90% after listing
  every one of them, and still never a file with no confidence score.
- Existing proposal state, tag audit rows, execution logs, and undo snapshots require no migration.
