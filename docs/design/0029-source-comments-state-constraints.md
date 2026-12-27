# ADR-0029: Source comments state constraints; history lives in git, beads and decision records

Date: 2026-12-26. Status: accepted for `src/phaze/tasks/` (the pilot). Bead: phaze-qozs9. Epic: phaze-hlvrl.
Block list: `docs/design/source-comments-pilot-blocks.md`.

## Context

The code-size review grouped its last findings as "Group I": the source tree is large, and much of it is
comments. The operator was asked how far this round should go.

- **Question as put** (AskUserQuestion, in the dispatch session): "Group I is about code size (104,631 lines, 38% comments). The review left its scope to you. How far
  should this round go?"
- **Answer as given** (selected option label, verbatim): "Also cut old comments".
- **Date:** 2026-12-25. **Durable record:** the comment on bead phaze-qozs9.

The option's description ("The small fixes, plus moving incident history out of the source into decision
records. Several days of work across many files, with a high risk of conflicts.") was the assistant's
wording, not the operator's. The operator chose the label, on 2026-12-25 (phaze-qozs9).

That answer decides THAT old comments are cut. It does not decide WHAT counts as old, what must stay, or how
the cut is proved safe. **Every rule below about what to cut, keep or move is the implementer's decision
(phaze-qozs9), not the operator's**, and is open to review on those terms.

The review's 38% is matched by this ADR's way of counting. Counting every bare string statement as a
docstring (module, class and function docstrings, and the attribute docstrings written after an
assignment), `src/phaze` at base `b2e3c32c` is 109,782 lines, of which 10,467 are comment lines and 30,946
docstring lines: 37.72% of all lines, 44.33% of non-blank lines.

## Decision

A comment or docstring in `src/phaze` goes into one of three bins. **When in doubt, it stays.**

### 1. STAYS: a constraint the code cannot show

Written in the present tense, it says what must hold, gives the reason in a sentence, and says what breaks
if it is ignored. Memory, liveness, locking, ordering, idempotency, wire-contract and "never do X here"
rules are in this bin. They stay in place, verbatim or tightened, never weakened.

These always stay, or move with a pointer left behind:

- the D-07, D-08 and D-09 decision records (`services/analysis.py`, `services/analysis_exec.py`);
- "never add a wall-clock bound" on any analysis lane (`docs/design/0007-windowed-analysis.md` §7);
- every citation of an operator's decision with its four parts (question as put, answer as given, date, durable
  record), and every label saying a decision is the implementer's;
- a docstring that is read at runtime (`__doc__`, `inspect.getdoc`, CLI help, an OpenAPI description). That
  docstring is code. None exists under `src/phaze/tasks/`: nothing in `src/phaze` reads `__doc__`, `getdoc`
  or `getsource`.

**One bead id beside a rule is a useful pointer and stays. A chain of bead ids is history and goes.**

The test for every cut: **could a developer who reads only the new comment still make the mistake the old
one warned about?** If yes, the cut went too far.

### 2. MOVES to a decision record

When the reasoning behind a constraint is too long for its site, the source keeps the present-tense rule
and a pointer by filename (`docs/design/NNNN-name.md §x`). The reasoning goes into the ADR that owns the
subject, in one short dated section titled "Moved from source comments (phaze-<bead>)", without changing
what that ADR decided.

Before cutting any number, check that the document the comment cites really holds it. If it does not, the
number moves (or stays) rather than being deleted.

### 3. DELETED: what git, the bead or a docs page already holds, after checking that it does

- Incident stories ("previously this was X, so Y happened, until Z"). The bead the story names carries it,
  and the base commit still shows the old text.
- Bead-id chains and phase/plan provenance ("Phase 26 D-01..D-04", "Plan 13", "RESEARCH Pitfall 4",
  "quick-260707-…"). `git log` and `git blame` carry them.
- Restatements of the code beside them, or of a docstring a few lines away.
- Stale cross-references: a line number, a plan number, a file or note that has moved or gone.

"The bead has it" is not enough on its own. For each deleted block over 5 lines, the block list names the
base commit (`b2e3c32c`, file and lines) that still shows the old text, and the bead or document that holds
its content.

### Reconciling with CLAUDE.md rule 5

Rule 5 asks that a lesson recorded at one site states its general form, or says why it has none. Cutting
the story around a lesson must not cut the lesson. So:

- the present-tense rule left in the source **is** the lesson's general form at that site ("both sets derive
  from EXTENSION_MAP so they cannot drift", "a pause bounce must never consume retry budget");
- when the reasoning moves, the destination ADR keeps or gains the general form, and the source pointer is
  what keeps it findable;
- what is deleted is only the narrative of how the lesson was learned, which rule 5 does not ask to keep in
  the source.

### What this rule does not cover

Templates (`src/phaze/templates/`), tests (`tests/`), and Alembic migrations (`alembic/`) are out of scope.
Test names and docstrings carry lessons of their own (see CLAUDE.md, "A test's name can carry a lesson its
assertions do not check"); migrations are history by design. Each needs its own rule if it is ever cut.

## Five examples (before and after, all from `src/phaze/tasks/`)

### 1. A liveness rule STAYS, tightened (`functions.py`, base lines 229-238)

Before (10 lines):

```python
# The SAQ liveness touch gets its OWN cadence, deliberately NOT the UI progress throttle
# (phaze-w55w1). `analysis_progress_interval_sec` is a DISPLAY knob -- an operator raising it
# to quieten the progress bar has no reason to expect it to affect broker liveness, but under
# a shared throttle it would: set it above the job's heartbeat deadline and every healthy
# analysis stops touching in time and gets swept. Coupling a correctness bound to a cosmetic
# knob is a trap regardless of the default, so the touch cadence is capped at a third of the
# deadline (>=3 touches per window, so two may be dropped -- the touch is best-effort -- and
# the job still stays live) and only tightened, never loosened, by the display knob. The
# deadline is the LIVE one this job's watchdog was armed against (phaze-mvq8z.21): a
# start-time cadence would miss a live-cut deadline outright.
```

After (6 lines). The reason the deadline must be the LIVE one stays:

```python
# The SAQ liveness touch has its own cadence, never the UI progress throttle (phaze-w55w1):
# `analysis_progress_interval_sec` is a display knob, and set above the heartbeat deadline it
# would stop every healthy analysis touching in time, so SAQ sweeps it. The cadence is a third of
# the deadline (>=3 touches, so two may drop) and the display knob may only tighten it. It uses
# the LIVE deadline this job's watchdog was armed with, because a cadence fixed at start would
# miss a deadline cut later (phaze-mvq8z.21).
```

### 2. A race rule STAYS; its story is DELETED (`controller.py`, base lines 91-111)

Before (21 lines over two comments): the compose `depends_on` ordering, the two boot reconciles by name, why
they are one-shot and swallow their failure (D-05), "hitting the race was TERMINAL for the process lifetime
... until an operator happened to restart the worker", and why only `DBAPIError` is retried.

After (6 lines):

```python
# Compose can boot this worker before the api lifespan's `alembic upgrade head` lands (phaze-sekvl).
# The cron jobs retry themselves out of a pre-head schema, but the boot reconciles in `startup` are
# one-shot and swallow their failure (D-05: a reconcile never aborts controller boot), so without a
# retry a pre-head schema skips them for the whole process lifetime and orphaned work is never
# reconciled until the next restart. The retry is bounded so a persistent failure is still swallowed
# rather than hanging boot.
```

The why-only-`DBAPIError` half stays beside `_RETRYABLE_BOOT_RECONCILE_EXCEPTIONS`, tightened. The race
narrative is bead phaze-sekvl and `git show b2e3c32c:src/phaze/tasks/controller.py`.

### 3. An incident story is DELETED; every consequence stays (`functions.py`, base lines 93-100)

Before (8 lines):

```python
# phaze-p0l9: the worker's accepted set MUST agree with the control-plane analyze pending set
# (services/pipeline.MUSIC_VIDEO_TYPES), which is derived from the SAME EXTENSION_MAP and includes BOTH
# music AND video. essentia decodes video containers via ffmpeg, so concert videos (the project's core
# use case) are analyzed like audio. Previously this gate was music-ONLY, so every video was enqueued,
# skipped without crossing any HTTP boundary, and left its process_file:<id> scheduling-ledger row
# uncleared -- the analyze stage never converged, recovery re-enqueued it forever, and a cloud-pushed
# video permanently jammed the bounded cloud window and leaked its scratch copy. Sourcing from
# EXTENSION_MAP keeps the two sets from ever drifting again.
```

After (5 lines). "Previously this gate was music-only" goes; "recovery re-enqueues the file forever" stays,
because without it a reader could think a skipped type is harmless:

```python
# Must equal the control plane's analyze pending set (services/pipeline.MUSIC_VIDEO_TYPES): music AND
# video, since essentia decodes video containers via ffmpeg. A type enqueued there but skipped here never
# clears its process_file:<id> scheduling-ledger row, so the analyze stage never converges, recovery
# re-enqueues the file forever, and a cloud-pushed file jams the bounded cloud window (phaze-p0l9). Both
# sets derive from EXTENSION_MAP so they cannot drift.
```

### 4. A bead-id chain becomes one pointer; its number stays with its source (`functions.py`, base lines 190-194)

Before:

```text
Phase 101: the shared driver (``run_analysis_subprocess``) execs the analysis child
and invokes ``_progress`` ON the event loop per fine OR coarse window (phaze-bp9kz
widened this from fine-only; WORK-04's original scope cut left the coarse tier -- 50.7
to 94.69% of wall clock, duration-dependent, phaze-zaf2l §3b / phaze-bg115 -- invisible
on this channel) — the Manager-queue drainer this replaced is gone.
```

After. The 50.7%-94.69% figure stays, because it is why both tiers must report, and the document it cites
was checked to hold it:

```text
The shared driver (``run_analysis_subprocess``) execs the analysis child and invokes
``_progress`` ON the event loop per fine OR coarse window (phaze-bp9kz). Both tiers report
because the coarse tier is most of the run (50.7% to 94.69% of wall clock depending on
duration, docs/spikes/phaze-zaf2l-where-phaze-spends-time.md §3b).
```

### 5. A restatement of the code is DELETED (`controller.py`, base lines 150-151)

Before:

```python
        except Exception:
            # Boot resilience still applies (never abort controller boot) -- but this is not the
            # race the retry budget exists for, so don't spend it: log once and stop.
            logger.exception(f"{description} failed")
            break
```

After:

```python
        except Exception:
            logger.exception(f"{description} failed")
            break
```

The enclosing docstring already says that any other exception is logged once and not retried.

## How the pilot was proved safe

Two scripts, kept verbatim in the appendix below so the next package can reuse them.

- **`prove.py <base-ref> <root>`**, for every changed `.py` file:
  1. the parsed tree is equal (`ast.dump`) after removing every bare string statement;
  2. the token stream is equal after dropping comments, `NL`/`NEWLINE`/`INDENT`/`DEDENT`, and the docstring
     string tokens (so every other string, including log messages and f-strings, must be byte-identical);
  3. the directive comments (`noqa`, `type: ignore`, `pragma`, `fmt:`, `mypy:`, `pyright:`, `nosec`,
     `isort:`, `ruff:`) are an equal multiset, keyed by the code text each sits on.

  Result on `src/phaze/tasks/` against `b2e3c32c`: **33 files changed, `FILES_WITH_CODE_DIFF=0`**, and no
  directive comment changed. Negative controls, run on hand-made pairs: a changed constant fails checks 1
  and 2; a changed log string fails check 2; a dropped `# noqa` fails check 3; an edited comment, docstring
  or attribute docstring passes all three.
- **`measure.py <root>`** classifies each line with `tokenize` and `ast`: BLANK, COMMENT (a comment is its
  only token), DOCSTRING (inside a bare string statement), else CODE. Bead references are counted with
  `\bphaze-[0-9a-z]{3,6}(?:\.\d+)*\b` over the whole file.
- **Tests that read source text.** 46 test files reference `phaze.tasks` and read source (`read_text`,
  `inspect.getsource`, `ast`, `tokenize`, `__doc__`), and 60 more walk `src/` as a whole. Their positive
  assertions are on code (imports, call order, string constants); their negative ones ("X is not in the
  source") only get easier as comments go. One guard reads comment text across the tree,
  `tests/shared/test_operator_attribution_citations.py`; it is in the run listed in the bead comment.

## Measured, before and after (`src/phaze/tasks/`, base `b2e3c32c`)

| | files | lines | comment lines | docstring lines | comment + docstring, % of non-blank | bead-id refs |
|---|---|---|---|---|---|---|
| before | 54 | 12,968 | 1,812 | 3,806 | 50.97% | 511 |
| after | 54 | 12,375 | 1,514 | 3,511 | 48.10% | 430 |
| change | | −593 (−4.6%) | −298 (−16.4%) | −295 (−7.8%) | −2.87 points | −81 (−15.9%) |

The cut is uneven. The first five files (`controller.py`, `functions.py`, `push.py`, `s3_upload.py`,
`heartbeat.py`, 2,393 lines) lost 10.5% of their lines and 20.8% of their comment and docstring lines. The
other 20 files whose counts changed lost 4.6% and 9.7%. Many files were already written to this rule
(`execution_filesystem.py` took two small edits), and most of the remaining comment and docstring lines are
present-tense constraints that the rule keeps.

Time: the bead started at 12:36:20 and the last source edit landed at about 13:01, about 25 minutes for
12,968 lines, about 1.9 minutes per 1,000 lines of agent time. That excludes the gate, the review and this
record.

## Go or stop for the rest of `src/phaze`

**Recommendation: stop the sweep; keep the rule.**

What a reader gains is real but small. Comment lines fell 16.4% and bead-id references 15.9%, which makes
the remaining comments easier to read, but the package is only 4.6% shorter and its comment share fell by
under 3 points. The 38% in the review is mostly docstrings that state constraints, and this rule keeps
those.

What the rest would cost (96,814 lines outside `tasks/`):

- **Agent time:** at 1.9 minutes per 1,000 lines, about 3 hours of editing.
- **Review effort, the larger cost.** The pilot's diff is 892 insertions and 1,485 deletions for 12,968
  lines; scaled, the rest is about 18,000 diff lines of prose that a reader has to check line by line
  against the old text (the proof shows no code changed, not that no rule was weakened). Split by package
  (`services/` about 46,000 lines, `routers/` about 20,000, `schemas/` and `models/` about 6,400, the rest
  about 24,000), that is about 8 to 10 beads, each needing its own reader and its own gate run.
- **A reader per package is measured, not assumed.** After `prove.py` reported no code change, an
  independent reader compared old and new text in 30 of the pilot's 33 files. It found no lost lock,
  ordering, retry, timeout, liveness, memory or security rule, but it found 3 new sentences that were wrong
  (who repairs an unwritten or uncleared ledger row, which bead holds a rationale, whether a reaper is the
  only one) and 1 lost number (the ~5 s lower bound on the aborting-reaper slack). All four were fixed before
  the gate. The proof shows the code did not change; only a reader shows the prose did not get worse.
- **Conflicts.** Every file is touched, so each bead conflicts with any sibling bead open on the same file.
- **Highest risk:** `services/analysis*.py` (`services/analysis.py` alone is 2,360 lines, 1,101 of them
  comment or docstring, and holds D-07 and D-09) and `services/stage_status.py` (974 lines, 621 comment
  or docstring, 64%): the densest prose sits on the paths where a weakened rule costs most.

So: apply the rule to **new** comments in review, and to a file **when a bead already touches it for
another reason**, where the reader and the gate are already paid for. Re-open a sweep only for a named
file whose comments are mostly history (measure it with `measure.py` first). This recommendation is the
implementer's (phaze-qozs9); whether to do the rest is the operator's call.

### Operator decision, 2026-12-26 (phaze-qozs9): stop

- **Question as put** (dispatch session, in the 15:55 dispatch update): "Stop the comment cut now that the
  pilot is done? I recommend yes."
- **Answer as given**, verbatim: "1. yes"
- **Date:** 2026-12-26.
- **Durable record:** the bead comment on `phaze-qozs9` (2026-12-26), repeated on the epic `phaze-hlvrl`.

Effect: no further packages get a comment-cut pass, and the pilot's changes in `src/phaze/tasks/` stay.

The operator answered only that question. Two things around it are not the operator's words: the context
given in earlier updates the same day (the code got only 4.6% shorter, and the rest would need a lot of
careful reading) is the dispatcher's, and the reading that the comment rule still applies to new comments
and to files a bead already touches is the dispatcher's and this ADR's recommendation above, not part of
the decision.

## Appendix: the scripts

### `measure.py`

```python
"""Measure comment/docstring share and bead-id references for a set of Python files.

Usage: python measure.py <root> [--json out.json]
A line counts as COMMENT if its only token is a comment, DOCSTRING if it lies inside a bare string
expression statement, BLANK if empty, otherwise CODE (a code line with a trailing comment counts as
CODE, and its comment is counted separately as trailing).
"""

import ast
import io
import json
from pathlib import Path
import re
import sys
import tokenize


BEAD = re.compile(r"\bphaze-[0-9a-z]{3,6}(?:\.\d+)*\b")


def docstring_lines(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            b = getattr(node, field, None)
            if not isinstance(b, list):
                continue
            for e in b:
                if isinstance(e, ast.Expr) and isinstance(e.value, ast.Constant) and isinstance(e.value.value, str):
                    out.update(range(e.lineno, (e.end_lineno or e.lineno) + 1))
    return out


def measure(p: Path) -> dict[str, int]:
    src = p.read_text()
    lines = src.splitlines()
    tree = ast.parse(src)
    doc = docstring_lines(tree)
    comment_only: set[int] = set()
    trailing = 0
    code_lines: set[int] = set()
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type == tokenize.COMMENT:
            if lines[tok.start[0] - 1].strip().startswith("#"):
                comment_only.add(tok.start[0])
            else:
                trailing += 1
        elif tok.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER, tokenize.ENCODING):
            for ln in range(tok.start[0], tok.end[0] + 1):
                code_lines.add(ln)
    code_lines -= doc
    blank = sum(1 for ln in lines if not ln.strip())
    return {
        "lines": len(lines),
        "blank": blank,
        "comment": len(comment_only),
        "docstring": len(doc),
        "code": len(code_lines - comment_only),
        "trailing_comments": trailing,
        "bead_refs": len(BEAD.findall(src)),
    }


def main() -> None:
    root = Path(sys.argv[1])
    files = sorted(root.rglob("*.py")) if root.is_dir() else [root]
    per = {str(f): measure(f) for f in files}
    tot = {k: sum(v[k] for v in per.values()) for k in next(iter(per.values()))}
    nonblank = tot["lines"] - tot["blank"]
    tot["comment_share_of_nonblank"] = round(100 * tot["comment"] / nonblank, 2)
    tot["docstring_share_of_nonblank"] = round(100 * tot["docstring"] / nonblank, 2)
    tot["comment_plus_docstring_share_of_nonblank"] = round(100 * (tot["comment"] + tot["docstring"]) / nonblank, 2)
    tot["comment_plus_docstring_share_of_all"] = round(100 * (tot["comment"] + tot["docstring"]) / tot["lines"], 2)
    tot["files"] = len(per)
    print(json.dumps(tot, indent=2))
    if "--json" in sys.argv:
        Path(sys.argv[sys.argv.index("--json") + 1]).write_text(json.dumps({"total": tot, "files": per}, indent=2))


if __name__ == "__main__":
    main()
```

### `prove.py`

```python
"""Prove code is unchanged between a git ref and the working tree for every .py under a root.

1. AST without docstrings: ast.dump() after removing every bare string-expression statement.
2. Token stream without comments: tokenize, drop COMMENT/NL/NEWLINE/INDENT/DEDENT and the
   docstring STRING tokens (identified by position from the AST). The rest must match exactly.
3. Directive comments are compared per file as a multiset of (attached-code-line-text, directive).

Usage: python prove.py <git-ref> <root>
"""

import ast
from collections import Counter
import io
from pathlib import Path
import re
import subprocess
import sys
import tokenize


DIRECTIVE = re.compile(r"(noqa|type:\s*ignore|pragma|fmt:|mypy:|pyright:|nosec|isort:|ruff:)", re.I)


def strip_docstrings(tree: ast.AST) -> tuple[ast.AST, set[tuple[int, int]]]:
    positions: set[tuple[int, int]] = set()
    # Every bare string-expression statement, in ANY statement list: a docstring (first statement)
    # or an attribute docstring (after an assignment). The compiler discards both; neither runs.
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            b = getattr(node, field, None)
            if not isinstance(b, list) or not b or not isinstance(b[0], ast.stmt):
                continue
            kept = []
            for st in b:
                if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
                    positions.add((st.lineno, st.col_offset))
                else:
                    kept.append(st)
            setattr(node, field, kept or [ast.Pass()])
    return tree, positions


def tokens(src: str, doc_pos: set[tuple[int, int]]) -> list[tuple[int, str]]:
    out = []
    for t in tokenize.generate_tokens(io.StringIO(src).readline):
        if t.type in (tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE):
            continue
        if t.type == tokenize.STRING and t.start in doc_pos:
            continue
        out.append((t.type, t.string))
    return out


def directives(src: str) -> Counter[tuple[str, str]]:
    lines = src.splitlines()
    c: Counter[tuple[str, str]] = Counter()
    for t in tokenize.generate_tokens(io.StringIO(src).readline):
        if t.type == tokenize.COMMENT and DIRECTIVE.search(t.string):
            code = lines[t.start[0] - 1][: t.start[1]].strip()
            c[(code, t.string.strip())] += 1
    return c


def main() -> None:
    ref, root = sys.argv[1], sys.argv[2]
    files = subprocess.run(["git", "ls-tree", "-r", "--name-only", ref, root], capture_output=True, text=True, check=True).stdout.split()
    files = sorted(set(files) | {str(p) for p in Path(root).rglob("*.py")})
    bad = 0
    for f in files:
        if not f.endswith(".py"):
            continue
        old = subprocess.run(["git", "show", f"{ref}:{f}"], capture_output=True, text=True).stdout
        new = Path(f).read_text() if Path(f).exists() else ""
        if old == new:
            continue
        ot, op = strip_docstrings(ast.parse(old))
        nt, np_ = strip_docstrings(ast.parse(new))
        a = ast.dump(ot) == ast.dump(nt)
        t = tokens(old, op) == tokens(new, np_)
        do, dn = directives(old), directives(new)
        d = do == dn
        status = "OK" if (a and t and d) else "DIFF"
        if status == "DIFF":
            bad += 1
        print(f"{status} ast={a} tokens={t} directives={d} {f}")
        if not d:
            print("   removed:", dict(do - dn))
            print("   added:  ", dict(dn - do))
    print(f"FILES_WITH_CODE_DIFF={bad}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
```
