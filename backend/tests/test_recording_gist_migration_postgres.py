"""The gist migration adds an empty gist and leaves names and their ownership alone.

Walks the real Alembic revision up, down, and up on a disposable PostgreSQL
database. Skips when NOJOIN_TEST_POSTGRES_URL is not set.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy.engine import make_url

from backend.tests.postgres_setup import ALEMBIC_INI, migrate_empty_database

REPO_ROOT = Path(__file__).resolve().parents[2]
BEFORE = "f1a6c9d2e743"
GIST = "ca93f15bd027"
OLD_NAMES = {1: "Alice's launch review", 2: "Réunion — planning"}
# #889's title_user_edited predates the gist; the migration must not touch it.
USER_CHOSEN = {1: True, 2: False}


def _alembic(database_url: str, *args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": database_url},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def scratch_database(postgres_test_url: str) -> Iterator[str]:
    """Keep migration rollback independent from other tests and their schemas."""
    admin_url = make_url(postgres_test_url).set(drivername="postgresql")
    name = f"nojoin_recording_gist_{uuid4().hex[:12]}"
    with psycopg.connect(
        admin_url.render_as_string(hide_password=False), autocommit=True
    ) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield admin_url.set(database=name).render_as_string(hide_password=False)
    finally:
        with psycopg.connect(
            admin_url.render_as_string(hide_password=False), autocommit=True
        ) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _insert_recording(conn: psycopg.Connection, recording_id: int, name: str) -> None:
    conn.execute(
        "INSERT INTO recordings (id, created_at, updated_at, name, public_id,"
        " meeting_uid, audio_path, status, upload_progress, processing_progress,"
        " is_archived, is_deleted, title_user_edited) VALUES (%s, now(), now(), %s,"
        " %s, %s, %s, 'PROCESSED', 0, 100, false, false, %s)",
        (
            recording_id,
            name,
            f"pub-{recording_id}",
            f"uid-{recording_id}",
            f"/r{recording_id}.wav",
            USER_CHOSEN[recording_id],
        ),
    )


def _rows(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT id, name, title_user_edited FROM recordings ORDER BY id"
    ).fetchall()


def _gist_rows(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT id, gist, gist_live FROM recordings ORDER BY id"
    ).fetchall()


def _columns(conn: psycopg.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_name = 'recordings'"
        ).fetchall()
    }


EXPECTED = [(row_id, name, USER_CHOSEN[row_id]) for row_id, name in OLD_NAMES.items()]


def test_gist_columns_round_trip_and_keep_names_and_their_ownership(
    scratch_database: str,
) -> None:
    migrate_empty_database(scratch_database, BEFORE)
    with psycopg.connect(scratch_database) as conn:
        for recording_id, name in OLD_NAMES.items():
            _insert_recording(conn, recording_id, name)

    _alembic(scratch_database, "upgrade", GIST)
    with psycopg.connect(scratch_database) as conn:
        assert _rows(conn) == EXPECTED
        assert _gist_rows(conn) == [(1, None, False), (2, None, False)]
        conn.execute(
            "UPDATE recordings SET gist = 'The team reviewed the launch.',"
            " gist_live = true WHERE id = 1"
        )

    _alembic(scratch_database, "downgrade", BEFORE)
    with psycopg.connect(scratch_database) as conn:
        assert not {"gist", "gist_live"} & _columns(conn)
        assert _rows(conn) == EXPECTED

    _alembic(scratch_database, "upgrade", GIST)
    with psycopg.connect(scratch_database) as conn:
        assert _rows(conn) == EXPECTED
        assert _gist_rows(conn) == [(1, None, False), (2, None, False)]
