"""The schema objects ``alembic check`` must not compare, named one by one (phaze-soj2l).

``alembic/env.py`` passes :func:`include_object` to both its online and offline ``context.configure``
calls, and ``tests/integration/test_migrations/test_baseline_schema.py`` drives the real ``alembic
check`` through that same env.py, so the gate and the CLI cannot disagree about what is filtered.

Every object here exists in the migrated database on purpose and has no ORM declaration:

* ``files_state_archive`` -- the forensic ``files.state`` snapshot migration 039 keeps so its
  downgrade can restore the column verbatim. No model, by design.
* ``saq_*`` tables -- created by SAQ's own ``PostgresQueue.init_db`` at worker start (``saq_jobs``,
  ``saq_stats``, ``saq_versions`` and their indexes). SAQ owns their shape and upgrades it itself.
  This is the ONE prefix rule; everything else is an exact name.
* the three generated ``search_vector`` tsvector columns and the seven GIN / trigram / full-text
  indexes migration 039 creates in raw SQL. No model declares them and no ORM query reads the
  columns (``services/search_queries.py`` builds its tsvectors inline with ``to_tsvector``).

Two conditions keep the filter from hiding real drift later:

1. It only ever skips an object that is in the DATABASE and absent from the models
   (``reflected and compare_to is None``). If a model ever declares one of these names, the pair is
   compared like any other object.
2. Names are exact ``(table, name)`` pairs, and a filtered column must also be a generated column. A
   new index or column with any other name, on any table, still fails ``alembic check``;
   ``test_alembic_check_still_fails_on_undeclared_drift`` proves that against a real database.
"""

from __future__ import annotations


SAQ_TABLE_PREFIX = "saq_"

BY_DESIGN_TABLES: frozenset[str] = frozenset({"files_state_archive"})

BY_DESIGN_GENERATED_COLUMNS: frozenset[tuple[str, str]] = frozenset(
    {
        ("files", "search_vector"),
        ("metadata", "search_vector"),
        ("tracklists", "search_vector"),
    }
)

BY_DESIGN_INDEXES: frozenset[tuple[str, str]] = frozenset(
    {
        ("discogs_links", "ix_discogs_links_fts"),
        ("files", "ix_files_filename_trgm"),
        ("files", "ix_files_search_vector"),
        ("metadata", "ix_metadata_artist_trgm"),
        ("metadata", "ix_metadata_search_vector"),
        ("tracklists", "ix_tracklists_artist_trgm"),
        ("tracklists", "ix_tracklists_search_vector"),
    }
)


def _table_name(obj: object) -> str | None:
    """The owning table's name of a reflected column or index, or None when it has none."""
    table = getattr(obj, "table", None)
    name = getattr(table, "name", None)
    return name if isinstance(name, str) else None


def is_by_design(obj: object, name: str | None, type_: str) -> bool:
    """True when ``obj`` is one of the named database-only objects listed in this module."""
    if name is None:
        return False
    if type_ == "table":
        return name in BY_DESIGN_TABLES or name.startswith(SAQ_TABLE_PREFIX)
    if type_ == "column":
        return (_table_name(obj), name) in BY_DESIGN_GENERATED_COLUMNS and getattr(obj, "computed", None) is not None
    if type_ == "index":
        return (_table_name(obj), name) in BY_DESIGN_INDEXES
    return False


def include_object(obj: object, name: str | None, type_: str, reflected: bool, compare_to: object) -> bool:
    """Alembic ``include_object`` hook: compare everything except the database-only objects above.

    Alembic calls this with a fixed five-argument signature. An object the models declare
    (``compare_to`` set) or one that exists only in the models (``reflected`` false) is always compared.
    """
    if not reflected or compare_to is not None:
        return True
    return not is_by_design(obj, name, type_)
