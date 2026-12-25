"""``phaze.models.autogenerate_filter`` hides only named database-only objects (phaze-soj2l).

DB-free: these build the reflected objects alembic would hand the hook. The real-database half -- the
real ``alembic check`` staying clean, and failing on undeclared drift -- is in
``tests/integration/test_migrations/test_baseline_schema.py``.
"""

from sqlalchemy import Column, Computed, Index, Integer, MetaData, Table, Text

import phaze.models  # noqa: F401  -- registers every table on Base.metadata
from phaze.models.autogenerate_filter import BY_DESIGN_GENERATED_COLUMNS, BY_DESIGN_INDEXES, BY_DESIGN_TABLES, include_object, is_by_design
from phaze.models.base import Base


def _reflected_table(name: str, *columns: Column[object]) -> Table:
    return Table(name, MetaData(), Column("id", Integer, primary_key=True), *columns)


def test_by_design_tables_and_saq_tables_are_skipped_only_when_they_exist_only_in_the_database() -> None:
    for name in ("files_state_archive", "saq_jobs", "saq_stats", "saq_versions"):
        table = _reflected_table(name)
        assert include_object(table, name, "table", True, None) is False
        # A model of the same name is always compared.
        assert include_object(table, name, "table", True, table) is True
    assert include_object(_reflected_table("files_state_archive_probe"), "files_state_archive_probe", "table", True, None) is True
    assert include_object(_reflected_table("queue_saq_jobs"), "queue_saq_jobs", "table", True, None) is True


def test_a_search_vector_column_is_skipped_only_on_its_three_tables_and_only_when_generated() -> None:
    for table_name, column_name in BY_DESIGN_GENERATED_COLUMNS:
        generated = Column(column_name, Text, Computed("to_tsvector('simple', '')", persisted=True))
        _reflected_table(table_name, generated)
        assert include_object(generated, column_name, "column", True, None) is False
        plain = Column(column_name, Text)
        _reflected_table(table_name, plain)
        assert include_object(plain, column_name, "column", True, None) is True, "a plain column of that name is real drift"
    elsewhere = Column("search_vector", Text, Computed("to_tsvector('simple', '')", persisted=True))
    _reflected_table("agents", elsewhere)
    assert include_object(elsewhere, "search_vector", "column", True, None) is True


def test_only_the_seven_named_indexes_are_skipped() -> None:
    assert len(BY_DESIGN_INDEXES) == 7
    for table_name, index_name in BY_DESIGN_INDEXES:
        table = _reflected_table(table_name, Column("body", Text))
        index = Index(index_name, table.c.body)
        assert include_object(index, index_name, "index", True, None) is False
        on_another_table = Index(index_name, _reflected_table("agents", Column("body", Text)).c.body)
        assert include_object(on_another_table, index_name, "index", True, None) is True
    table = _reflected_table("files", Column("body", Text))
    near_miss = Index("ix_files_search_vector_probe", table.c.body)
    assert include_object(near_miss, "ix_files_search_vector_probe", "index", True, None) is True


def test_model_side_objects_and_other_kinds_are_always_compared() -> None:
    table = _reflected_table("files_state_archive")
    assert include_object(table, "files_state_archive", "table", False, None) is True
    assert is_by_design(table, None, "table") is False
    assert is_by_design(table, "files_state_archive", "foreign_key_constraint") is False
    assert is_by_design(object(), "search_vector", "column") is False


def test_no_filtered_name_is_declared_by_a_model() -> None:
    """If a model ever declares one of these, the filter entry is stale: remove it so the pair is compared plainly."""
    tables = Base.metadata.tables
    assert not BY_DESIGN_TABLES & set(tables)
    assert not any(name.startswith("saq_") for name in tables)
    for table_name, column_name in BY_DESIGN_GENERATED_COLUMNS:
        assert column_name not in tables[table_name].c
    for table_name, index_name in BY_DESIGN_INDEXES:
        assert index_name not in {index.name for index in tables[table_name].indexes}
