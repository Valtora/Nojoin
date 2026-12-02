"""The task link name migration on a real database (issue #1093).

Upgrades a database seeded at the revision before it and checks that every
task link gains its meeting's current name, then that the downgrade drops the
column and the upgrade runs again over the same rows.

Skips unless NOJOIN_TEST_POSTGRES_URL names a server; CI sets it.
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
BEFORE = "6e20171d1ef9"
LINK_NAME = "9287d5e583ea"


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
    admin_url = (
        make_url(postgres_test_url)
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    name = f"nojoin_task_link_name_{uuid4().hex[:12]}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield (
            make_url(admin_url).set(database=name).render_as_string(hide_password=False)
        )
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _seed(conn: psycopg.Connection) -> None:
    for user_id, username in ((1, "owner"), (2, "viewer")):
        conn.execute(
            "INSERT INTO users (id, created_at, updated_at, username,"
            " hashed_password, is_active, is_superuser, role,"
            " force_password_change)"
            " VALUES (%s, now(), now(), %s, 'x', true, false, 'user', false)",
            (user_id, username),
        )
    for recording_id, name in ((10, "Budget review"), (11, "Weekly sync")):
        conn.execute(
            "INSERT INTO recordings (id, created_at, updated_at, name, public_id,"
            " meeting_uid, audio_path, status, upload_progress,"
            " processing_progress, is_archived, is_deleted, user_id)"
            " VALUES (%s, now(), now(), %s, %s, %s, %s, 'PROCESSED', 0, 0,"
            " false, false, 1)",
            (
                recording_id,
                name,
                f"public-{recording_id}",
                f"uid-{recording_id}",
                f"/recording-{recording_id}.wav",
            ),
        )
    for task_id, user_id in ((20, 1), (21, 2)):
        conn.execute(
            "INSERT INTO user_tasks (id, created_at, updated_at, title, user_id)"
            " VALUES (%s, now(), now(), 'Follow up', %s)",
            (task_id, user_id),
        )
    for link_id, task_id, recording_id in ((30, 20, 10), (31, 21, 10), (32, 21, 11)):
        conn.execute(
            "INSERT INTO user_task_recordings (id, created_at, updated_at,"
            " task_id, recording_id) VALUES (%s, now(), now(), %s, %s)",
            (link_id, task_id, recording_id),
        )


def _columns(conn: psycopg.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_name = 'user_task_recordings'"
        ).fetchall()
    }


def test_upgrade_names_every_link_and_downgrade_drops_the_column(
    scratch_database: str,
) -> None:
    migrate_empty_database(scratch_database, BEFORE)
    with psycopg.connect(scratch_database) as conn:
        _seed(conn)

    _alembic(scratch_database, "upgrade", LINK_NAME)
    with psycopg.connect(scratch_database) as conn:
        names = dict(
            conn.execute(
                "SELECT id, recording_name FROM user_task_recordings ORDER BY id"
            ).fetchall()
        )
    assert names == {30: "Budget review", 31: "Budget review", 32: "Weekly sync"}

    _alembic(scratch_database, "downgrade", BEFORE)
    with psycopg.connect(scratch_database) as conn:
        assert "recording_name" not in _columns(conn)
        assert conn.execute("SELECT count(*) FROM user_task_recordings").fetchone() == (
            3,
        )

    _alembic(scratch_database, "upgrade", LINK_NAME)
    with psycopg.connect(scratch_database) as conn:
        assert "recording_name" in _columns(conn)
