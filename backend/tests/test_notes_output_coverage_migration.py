"""Extra-set coverage migrates without inventing provenance for old content."""

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from backend.core.db import driver_urls


@pytest.fixture(params=["sqlite", "postgresql"])
def coverage_engine(request: pytest.FixtureRequest) -> Iterator[sa.Engine]:
    schema = None
    if request.param == "sqlite":
        engine = sa.create_engine("sqlite://")
    else:
        schema = f"notes_coverage_{uuid4().hex[:12]}"
        url = request.getfixturevalue("postgres_test_url")
        engine = sa.create_engine(
            driver_urls(url)[1],
            connect_args={"options": f"-csearch_path={schema},public"},
        )
    try:
        with engine.begin() as connection:
            if schema:
                connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(
                sa.text(
                    "CREATE TABLE notes_outputs (id INTEGER PRIMARY KEY, notes TEXT)"
                )
            )
            connection.execute(
                sa.text("INSERT INTO notes_outputs VALUES (1, 'Existing notes')")
            )
        yield engine
    finally:
        if schema:
            with engine.begin() as connection:
                connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


def test_coverage_revision_preserves_content_and_unknown_history(
    coverage_engine: sa.Engine,
) -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/b4e7c2a9d613_add_notes_output_coverage.py"
    )
    spec = importlib.util.spec_from_file_location("notes_coverage_revision", path)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    coverage = {"event_watermark": 2**40, "generated_through_ms": 34000}
    with coverage_engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            revision.upgrade()
        table = sa.Table("notes_outputs", sa.MetaData(), autoload_with=connection)
        assert connection.execute(sa.select(table)).one().notes_coverage is None
        connection.execute(table.update().values(notes_coverage=coverage))
    with coverage_engine.begin() as connection:
        row = connection.execute(sa.select(table)).one()
        assert row.notes == "Existing notes"
        assert row.notes_coverage == coverage
        if coverage_engine.dialect.name == "postgresql":
            assert (
                connection.execute(
                    sa.text("SELECT pg_typeof(notes_coverage)::text FROM notes_outputs")
                ).scalar_one()
                == "jsonb"
            )
        with Operations.context(MigrationContext.configure(connection)):
            revision.downgrade()
        assert (
            connection.execute(sa.text("SELECT notes FROM notes_outputs")).scalar_one()
            == "Existing notes"
        )
        assert {
            column["name"]
            for column in sa.inspect(connection).get_columns("notes_outputs")
        } == {"id", "notes"}
