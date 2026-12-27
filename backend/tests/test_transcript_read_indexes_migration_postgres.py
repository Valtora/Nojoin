"""The migration that indexes transcript reads builds what the models declare.

Tests make their tables from the models and an install makes them from the
migrations, so an index in only one of them would pass here and be missing
there. Runs the real Alembic chain on a throwaway database that already holds a
meeting. Skips unless NOJOIN_TEST_POSTGRES_URL names a server.
"""

from __future__ import annotations

import psycopg
from sqlalchemy import create_engine, text

from backend.core.db import driver_urls
from backend.tests.postgres_setup import fresh_schema, migrate_empty_database
from backend.tests.test_recording_tag_once_migration_postgres import _alembic
from backend.tests.test_recording_tag_once_migration_postgres import (
    scratch_database as scratch_database,
)

BEFORE = "a94d3b7e1c60"
INDEXED = "b7c2f9d41e85"
MODELS = "transcript_read_indexes_test"
REPLACED = "ix_transcript_utterance_events_recording_id"
ADDED = {
    "ix_recording_speakers_recording_id",
    "ix_transcript_utterance_events_recording_id_id",
    "ix_transcript_utterances_active",
    "ix_transcript_utterances_background",
}


def _seed(conn: psycopg.Connection) -> None:
    conn.execute(
        "INSERT INTO users (id, created_at, updated_at, username, hashed_password,"
        " is_active, is_superuser, role, force_password_change)"
        " VALUES (1, now(), now(), 'alice', 'x', true, false, 'user', false)"
    )
    conn.execute(
        "INSERT INTO recordings (id, created_at, updated_at, name, public_id,"
        " meeting_uid, audio_path, status, upload_progress, processing_progress,"
        " is_archived, is_deleted, user_id) VALUES (10, now(), now(), 'm', 'pub',"
        " 'uid', '/m.wav', 'PROCESSED', 0, 0, false, false, 1)"
    )
    conn.execute(
        "INSERT INTO recording_speakers (created_at, updated_at, public_id,"
        " recording_id, diarization_label, speaker_status, speaker_kind,"
        " identity_locked)"
        " VALUES (now(), now(), 'rs-1', 10, 'SPEAKER_00', 'active', 'automated',"
        " false)"
    )
    for line, state in enumerate(("provisional", "superseded", "finalized"), start=1):
        conn.execute(
            "INSERT INTO transcript_utterances (id, created_at, updated_at,"
            " public_id, recording_id, sort_key, start_ms, end_ms, text, state,"
            " source_kind, revision, overlap_rank, manual_text_locked,"
            " manual_speaker_locked, speaker_assignment_source,"
            " speaker_assignment_authority, background_override)"
            " VALUES (%s, now(), now(), %s, 10, %s, 0, 1000, 'Hello', %s, 'live',"
            " 1, 0, false, false, 'live', 'provisional', %s)",
            (line, f"line-{line}", str(line), state, line == 3),
        )
        conn.execute(
            "INSERT INTO transcript_utterance_events (created_at, updated_at,"
            " recording_id, utterance_id, event_type, source, resulting_revision)"
            " VALUES (now(), now(), 10, %s, 'insert', 'live', 1)",
            (line,),
        )


def _indexes(url: str, schema: str = "public") -> dict[str, str]:
    """The three tables' indexes, as PostgreSQL would write each one again."""
    with psycopg.connect(url) as conn:
        return {
            name: definition.replace(f"{schema}.", "")
            for name, definition in conn.execute(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = %s"
                " AND tablename IN ('recording_speakers',"
                " 'transcript_utterance_events', 'transcript_utterances')",
                (schema,),
            )
        }


def test_a_migrated_database_has_the_models_indexes(
    scratch_database: str, postgres_test_url: str
) -> None:
    migrate_empty_database(scratch_database, BEFORE)
    with psycopg.connect(scratch_database) as conn:
        _seed(conn)
    before = _indexes(scratch_database)

    _alembic(scratch_database, "upgrade", INDEXED)
    upgraded = _indexes(scratch_database)
    assert upgraded.keys() == (before.keys() | ADDED) - {REPLACED}

    engine = create_engine(
        driver_urls(postgres_test_url)[1],
        connect_args={"options": f"-csearch_path={MODELS},public"},
    )
    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    fresh_schema(engine, MODELS)
    engine.dispose()
    assert upgraded == _indexes(postgres_test_url, MODELS)

    _alembic(scratch_database, "downgrade", BEFORE)
    assert _indexes(scratch_database) == before
