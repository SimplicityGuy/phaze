"""The words the Duplicates page uses for what resolving a group does to the other copies (phaze-8p487).

Every visible "archive" on the Duplicates page reads from :data:`DEDUPE_WORDS`, so renaming the action
is a one-line edit here. "Archive" is the current word, kept on the dispatcher's instruction until the
operator decides on a replacement ("set aside" was proposed, 2026-12-26); it is a poor fit, because
nothing is moved anywhere. That is why :func:`dedupe_effect_sentences` says plainly what does happen.

What resolving does, read from the code (``services/dedup.py`` ``resolve_group``): it inserts one
``dedup_resolution`` row per other copy and touches no file. Those rows remove the copies from the
Duplicates list (``_select_capped_group_members``) and from the tag-extraction and analysis queues
(``services/pipeline/pending.py``). They do NOT remove a copy from Propose: the Propose gate
(``services/pipeline/proposals.py`` ``_proposal_pending_clauses``) has no duplicate clause, so a copy
whose tags and analysis were already done can still be proposed. Whether it should be is an open
operator question, tracked separately. Undo (``undo_resolve``) deletes the rows.

``tests/review/capabilities/dedupe/test_effect_sentence.py`` checks each of those claims against the
real queries, so a change to any of them fails there until these sentences are updated to match.

Pure data and string formatting: no Jinja, no I/O. ``phaze.web.template_globals`` registers it on every
template environment.
"""

from __future__ import annotations


DEDUPE_WORDS: dict[str, str] = {
    # The action, as a verb: "Archive 2 copies".
    "verb": "archive",
    # Past tense, for results and lists: "2 copies archived".
    "past": "archived",
    # The per-copy badge on a group card before review.
    "pending_badge": "will archive",
}


def dedupe_effect_sentences() -> str:
    """What happens to the other copies when a group is resolved, in the page's current words."""
    past = DEDUPE_WORDS["past"]
    return (
        f"No file is moved or deleted: phaze hides the {past} copies from this list and stops reading their tags and analysing them, "
        "and Undo puts them back. "
        "A copy whose tags and analysis were already done can still get a rename proposal in Propose changes."
    )


__all__ = ["DEDUPE_WORDS", "dedupe_effect_sentences"]
