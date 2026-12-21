"""The upgrade names the diarisation labels left in meeting notes (#1197).

Notes written before the fix can hold an unnamed speaker's raw label after the
speaker was renamed, linked or merged. The backfill gives each label the name
the transcript shows, in the generated notes only, and agrees with the rule new
notes are written by (``backend/utils/notes_speaker_labels.py``).

Runs the real Alembic chain on a throwaway database, from the revision before
it. Skips unless NOJOIN_TEST_POSTGRES_URL names a server; CI sets it for the
backend suite.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy.engine import make_url

from backend.tests.postgres_setup import ALEMBIC_INI, migrate_empty_database
from backend.utils.notes_speaker_labels import (
    replace_in_generated_notes,
    transcript_names_by_label,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BEFORE = "e374cb9154c9"
NAME_LABELS = "b7e4c1a9d2f6"

# id, label, local name, linked person, own name, merged into
SPEAKERS = [
    (1, "SPEAKER_00", "Alice Example", None, "Speaker 1", None),
    (2, "N:L1", None, "Bob Example", None, None),
    (3, "SPEAKER_02", None, None, "Speaker 3", None),
    (4, "SPEAKER_03", None, None, "Speaker 4", 2),
    (5, "SPEAKER_04", None, None, "Speaker 5", 6),
    (6, "SPEAKER_05", None, None, "Speaker 6", 5),
    (7, "N:L0", None, None, None, None),
    (8, "SPEAKER_1", None, None, "Speaker 9", None),
    (9, "Interviewer", None, None, "Speaker 10", None),
]

NOTES = (
    "## Summary\n"
    "SPEAKER_00 opened. N:L1 and SPEAKER_03 agreed; SPEAKER_02 asked.\n"
    "SPEAKER_04, SPEAKER_05, N:L0, SPEAKER_10, C:SPEAKER_00, Interviewer and "
    "UNKNOWN stay.\n"
    "- **SPEAKER_1** left.\n\n"
    "## User Notes\n- [User] Ask SPEAKER_00 about N:L1"
)
NAMED = (
    "## Summary\n"
    "Alice Example opened. Bob Example and Bob Example agreed; Speaker 3 asked.\n"
    "SPEAKER_04, SPEAKER_05, N:L0, SPEAKER_10, C:SPEAKER_00, Interviewer and "
    "UNKNOWN stay.\n"
    "- **Speaker 9** left.\n\n"
    "## User Notes\n- [User] Ask SPEAKER_00 about N:L1"
)
# Recording 2's speakers are not recording 1's, so its labels have no names.
OTHER_NOTES = "## Summary\nSPEAKER_00 spoke."


def _alembic(database_url: str, *args: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": database_url},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout + result.stderr


@pytest.fixture
def scratch_database(postgres_test_url: str) -> Iterator[str]:
    admin_url = (
        make_url(postgres_test_url)
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    name = f"nojoin_notes_labels_{uuid4().hex[:12]}"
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
    conn.execute(
        "INSERT INTO users (id, created_at, updated_at, username, hashed_password,"
        " is_active, is_superuser, role, force_password_change)"
        " VALUES (1, now(), now(), 'alice', 'x', true, true, 'owner', false)"
    )
    for recording_id, notes in ((1, NOTES), (2, OTHER_NOTES), (3, None)):
        conn.execute(
            "INSERT INTO recordings (id, created_at, updated_at, name, public_id,"
            " meeting_uid, audio_path, status, upload_progress,"
            " processing_progress, is_archived, is_deleted, user_id)"
            " VALUES (%s, now(), now(), %s, %s, %s, %s, 'PROCESSED', 0, 0,"
            " false, false, 1)",
            (
                recording_id,
                f"Meeting {recording_id}",
                f"public-{recording_id}",
                f"uid-{recording_id}",
                f"/recordings/{recording_id}.wav",
            ),
        )
        conn.execute(
            "INSERT INTO transcripts (created_at, updated_at, recording_id,"
            " segments, speaker_name_suggestions, notes, notes_status,"
            " transcript_status, meeting_edge_status, notes_stale_documents,"
            " analytics_status, analytics_ai_status)"
            " VALUES (now(), now(), %s, '[]'::jsonb, '[]'::jsonb, %s, 'completed',"
            " 'completed', 'idle', false, 'pending', 'pending')",
            (recording_id, notes),
        )
    conn.execute(
        "INSERT INTO global_speakers (id, created_at, updated_at, name,"
        " is_voiceprint_locked, user_id)"
        " VALUES (7, now(), now(), 'Bob Example', false, 1)"
    )
    for speaker_id, label, local_name, person, name, _ in SPEAKERS:
        conn.execute(
            "INSERT INTO recording_speakers (id, created_at, updated_at, public_id,"
            " recording_id, diarization_label, local_name, global_speaker_id,"
            " name, speaker_status, speaker_kind, identity_locked)"
            " VALUES (%s, now(), now(), %s, 1, %s, %s, %s, %s, 'active',"
            " 'automated', false)",
            (
                speaker_id,
                f"rs-{speaker_id}",
                label,
                local_name,
                7 if person else None,
                name,
            ),
        )
    # Merges point at rows that exist only once every row is in.
    for speaker_id, *_, merged_into in SPEAKERS:
        if merged_into is not None:
            conn.execute(
                "UPDATE recording_speakers SET merged_into_id = %s,"
                " speaker_status = 'merged' WHERE id = %s",
                (merged_into, speaker_id),
            )


def _notes(database_url: str) -> dict[int, str | None]:
    with psycopg.connect(database_url) as conn:
        return dict(
            conn.execute(
                "SELECT recording_id, notes FROM transcripts ORDER BY recording_id"
            ).fetchall()
        )


def test_the_upgrade_names_each_label_as_the_transcript_does(
    scratch_database: str,
) -> None:
    migrate_empty_database(scratch_database, BEFORE)
    with psycopg.connect(scratch_database) as conn:
        _seed(conn)

    _alembic(scratch_database, "upgrade", NAME_LABELS)

    assert _notes(scratch_database) == {1: NAMED, 2: OTHER_NOTES, 3: None}

    # The migration's copy of the rule and the application's agree.
    speakers = [
        SimpleNamespace(
            id=speaker_id,
            diarization_label=label,
            local_name=local_name,
            global_speaker=SimpleNamespace(name=person) if person else None,
            name=name,
            merged_into_id=merged_into,
        )
        for speaker_id, label, local_name, person, name, merged_into in SPEAKERS
    ]
    names = transcript_names_by_label(speakers)
    assert replace_in_generated_notes(NOTES, names, labels=names)[0] == NAMED

    # Running it again changes nothing.
    _alembic(scratch_database, "downgrade", BEFORE)
    assert _notes(scratch_database)[1] == NAMED
    _alembic(scratch_database, "upgrade", NAME_LABELS)
    assert _notes(scratch_database) == {1: NAMED, 2: OTHER_NOTES, 3: None}
