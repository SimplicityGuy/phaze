"""The words the Duplicates page uses for what resolving a group does to the other copies (phaze-8p487, phaze-lolyg).

Every visible "set aside" on the Duplicates page reads from :data:`DEDUPE_WORDS`, so renaming the action
is a one-line edit here. The word is the operator's (2026-12-26, bead phaze-lolyg comment: the button says
"Set aside"); it replaced "archive", which suggested a file is moved somewhere, and nothing is.
:func:`dedupe_effect_sentences` says plainly what does happen.

What resolving does, read from the code (``services/dedup.py`` ``resolve_group``): it inserts one
``dedup_resolution`` row per other copy and touches no file. Those rows remove the copies from the
Duplicates list (``_select_capped_group_members``), from the tag-extraction and analysis queues
(``services/pipeline/pending.py``), from Propose (``services/pipeline/proposals.py``
``_proposal_pending_clauses``) and from Execute: approve, the Execute claim and the agent's claim check
all refuse a set-aside copy (phaze-lolyg). A proposal a copy already had keeps its row and its decision,
and Changes Review lists it as set aside. Undo (``undo_resolve``) deletes the rows, and those proposals
are eligible again exactly as they were. One case is deliberately left alone: a move the agent had
already begun when the copy was set aside finishes and reports normally.

``tests/review/capabilities/dedupe/test_effect_sentence.py`` checks each of those claims against the
real queries, so a change to any of them fails there until these sentences are updated to match.

Pure data and string formatting: no Jinja, no I/O. ``phaze.web.template_globals`` registers it on every
template environment.
"""

from __future__ import annotations


DEDUPE_WORDS: dict[str, str] = {
    # The action, as a verb: "Set aside 2 copies".
    "verb": "set aside",
    # Past participle, for results and lists: "2 copies set aside".
    "past": "set aside",
    # The per-copy badge on a group card before review.
    "pending_badge": "will be set aside",
}


def dedupe_effect_sentences() -> str:
    """What happens to the other copies when a group is resolved, in the page's current words."""
    return (
        f"No file is moved or deleted. The copies you {DEDUPE_WORDS['verb']} leave this list, phaze stops reading their tags "
        "and analysing them, and it does not propose new names for them or move them. Undo puts them back."
    )


__all__ = ["DEDUPE_WORDS", "dedupe_effect_sentences"]
