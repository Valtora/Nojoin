"""Tests for the Nojoin MCP tools.

Read tools (get_speakers, list_people, get_documents, get_person) and write
tools (import_people, set_speaker_name, append_meeting_notes) are called
directly as the plain coroutines registered on the MCPServer instance, with
the authenticated user and granted scopes injected through the same
contextvars the auth middleware sets.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

import pytest
from fastapi import HTTPException
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlmodel import select

from backend.api.v1.api import api_router  # noqa: F401 - registers all model mappers
from backend.core.security import MCP_READ_SCOPE, MCP_WRITE_SCOPE
from backend.mcp_server import server as mcp_server
from backend.mcp_server.auth import current_mcp_scopes, current_mcp_user
from backend.mcp_server.server import (
    append_meeting_notes,
    get_documents,
    get_meeting_notes,
    get_transcript_utterances,
    list_recordings,
    list_tags,
)
from backend.mcp_server.tools_calendar import list_calendar_events
from backend.mcp_server.tools_manage import (
    archive_recording,
    attach_document,
    correct_utterance_text,
    link_calendar_event,
    rename_recording,
    restore_recording,
    tag_recording,
    trash_recording,
    untag_recording,
)
from backend.mcp_server.tools_people import (
    PersonImportEntry,
    get_person,
    get_speakers,
    import_people,
    list_people,
    set_speaker_name,
)
from backend.mcp_server.tools_search import search_context
from backend.mcp_server.tools_tasks import (
    create_task,
    list_tasks,
    update_task,
)
from backend.models.people_tag import PeopleTag, PeopleTagLink
from backend.models.pipeline import (
    TranscriptUtterance,
    TranscriptUtteranceEvent,
    TranscriptUtteranceState,
)
from backend.models.speaker import GlobalSpeaker
from backend.models.timeline_note import TimelineNote
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.tests.sqlite_schemas import (
    RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA,
    SHARING_SCHEMAS,
    SPEAKER_NAME_EVENTS_SCHEMA,
    TIMELINE_NOTES_SCHEMA,
)
from backend.utils.capture_markers import capture_marker

TEST_TIMESTAMP = datetime(2026, 6, 1, 12, 0, 0)

SCHEMA_STATEMENTS = [
    """
    CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        username VARCHAR(255) NOT NULL,
        hashed_password VARCHAR(255) NOT NULL DEFAULT '',
        is_active BOOLEAN NOT NULL DEFAULT 1,
        is_superuser BOOLEAN NOT NULL DEFAULT 0,
        force_password_change BOOLEAN NOT NULL DEFAULT 0,
        role VARCHAR(32) NOT NULL DEFAULT 'user',
        token_version INTEGER NOT NULL DEFAULT 0,
        settings JSON,
        has_seen_demo_recording BOOLEAN NOT NULL DEFAULT 0,
        invitation_id INTEGER,
    ai_analysis_daily_limit INTEGER,
    legal_accepted_at DATETIME
    )
    """,
    """
    CREATE TABLE global_speakers (
        embedding_version INTEGER,
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        name VARCHAR(255) NOT NULL,
        embedding BLOB,
        user_id INTEGER,
        color VARCHAR(64),
        title VARCHAR(255),
        company VARCHAR(255),
        email VARCHAR(255),
        phone_number VARCHAR(64),
        notes TEXT,
        is_voiceprint_locked BOOLEAN NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE p_tags (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        name VARCHAR(255) NOT NULL,
        color VARCHAR(64),
        user_id INTEGER,
        parent_id INTEGER
    )
    """,
    """
    CREATE TABLE people_tags (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        global_speaker_id INTEGER NOT NULL,
        tag_id INTEGER NOT NULL,
        UNIQUE(global_speaker_id, tag_id)
    )
    """,
    """
    CREATE TABLE recordings (
        gist TEXT,
        gist_live BOOLEAN NOT NULL DEFAULT 0,
        max_speakers INTEGER,
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        name VARCHAR(255) NOT NULL,
        title_user_edited BOOLEAN NOT NULL DEFAULT 0,
        public_id VARCHAR(36) NOT NULL,
        meeting_uid VARCHAR(36),
        audio_path VARCHAR(1024) NOT NULL,
        proxy_path VARCHAR(1024),
        celery_task_id VARCHAR(255),
        duration_seconds FLOAT,
        file_size_bytes INTEGER,
        status VARCHAR(32) NOT NULL,
        client_status VARCHAR(32),
        upload_progress INTEGER NOT NULL,
        processing_progress INTEGER NOT NULL,
        processing_step VARCHAR(255),
        processing_started_at DATETIME,
        processing_completed_at DATETIME,
        first_processed_at DATETIME,
        pipeline_generation VARCHAR(32) DEFAULT 'unified',
        is_archived BOOLEAN NOT NULL,
        is_deleted BOOLEAN NOT NULL,
        last_activity_at DATETIME,
        capture_epoch INTEGER NOT NULL DEFAULT 0,
        capture_provenance JSON,
        transcription_language VARCHAR(16),
        user_id INTEGER,
        calendar_event_id INTEGER
    )
    """,
    """
    CREATE TABLE recording_speakers (
        embedding_version INTEGER,
        embedding_speech_seconds FLOAT,
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        public_id VARCHAR(36),
        recording_id INTEGER NOT NULL,
        global_speaker_id INTEGER,
        diarization_label VARCHAR(255) NOT NULL,
        name VARCHAR(255),
        local_name VARCHAR(255),
        speaker_status VARCHAR(32) NOT NULL DEFAULT 'active',
        is_background BOOLEAN NOT NULL DEFAULT 0,
        background_edit_source VARCHAR(32),
        speaker_kind VARCHAR(32) NOT NULL DEFAULT 'automated',
        processing_run_id INTEGER,
        last_speaker_correction_event_id INTEGER,
        last_diarization_window_result_id INTEGER,
        first_seen_ms INTEGER,
        last_seen_ms INTEGER,
        identity_confidence FLOAT,
        identity_locked BOOLEAN NOT NULL DEFAULT 0,
        name_last_edit_source VARCHAR(32),
        name_source VARCHAR(16),
        voice_snippet_path VARCHAR(1024),
        snippet_start FLOAT,
        snippet_end FLOAT,
        embedding BLOB,
        color VARCHAR(64),
        merged_into_id INTEGER,
        FOREIGN KEY(recording_id) REFERENCES recordings(id),
        FOREIGN KEY(global_speaker_id) REFERENCES global_speakers(id)
    )
    """,
    """
    CREATE TABLE transcripts (
        change_sequence BIGINT NOT NULL DEFAULT 0,
        settling_state JSON,
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        recording_id INTEGER UNIQUE,
        text TEXT,
        segments JSON,
        language_detection JSON,
        notes TEXT,
        meeting_edge_focus TEXT,
        meeting_edge_payload JSON,
        meeting_edge_status VARCHAR DEFAULT 'idle',
        meeting_edge_error_message TEXT,
        meeting_edge_source_signature TEXT,
        speaker_name_suggestions JSON,
        notes_template_id INTEGER,
        notes_template_sections TEXT,
        notes_status VARCHAR,
        notes_progress VARCHAR(255),
        notes_run_id CHAR(32),
        notes_stale_documents BOOLEAN DEFAULT 0,
        notes_stale_background BOOLEAN NOT NULL DEFAULT 0,
        transcript_status VARCHAR,
        error_message TEXT,
        analytics_payload JSON,
        analytics_status VARCHAR(32) NOT NULL DEFAULT 'pending',
        analytics_ai_status VARCHAR(32) NOT NULL DEFAULT 'pending',
        analytics_ai_error_message TEXT,
        analytics_error_message TEXT
    )
    """,
    TIMELINE_NOTES_SCHEMA,
    """
    CREATE TABLE documents (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        recording_id INTEGER NOT NULL,
        title VARCHAR(255) NOT NULL,
        file_path VARCHAR(1024) NOT NULL,
        file_type VARCHAR(128) NOT NULL DEFAULT 'text/plain',
        file_size_bytes INTEGER,
        status VARCHAR(32) NOT NULL DEFAULT 'READY',
        error_message TEXT,
        parse_mode VARCHAR(32) NOT NULL DEFAULT 'VISUAL',
        parse_warning TEXT,
        page_count INTEGER,
        pages_parsed INTEGER NOT NULL DEFAULT 0,
        parse_stage VARCHAR(64),
        note_id INTEGER,
        use_in_notes BOOLEAN NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE document_pages (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        document_id INTEGER NOT NULL,
        page_number INTEGER NOT NULL,
        title VARCHAR(512),
        content TEXT NOT NULL DEFAULT '',
        parse_mode VARCHAR(32) NOT NULL DEFAULT 'STRUCTURAL',
        error_message TEXT
    )
    """,
    """
    CREATE TABLE context_chunks (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        recording_id INTEGER NOT NULL,
        document_id INTEGER,
        document_page_id INTEGER,
        content TEXT NOT NULL,
        embedding BLOB,
        meta JSON,
        embedding_version INTEGER
    )
    """,
    """
    CREATE TABLE tags (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        name VARCHAR(255) NOT NULL,
        color VARCHAR(64),
        user_id INTEGER,
        parent_id INTEGER
    )
    """,
    """
    CREATE TABLE recording_tags (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        recording_id INTEGER NOT NULL,
        tag_id INTEGER NOT NULL,
        UNIQUE (recording_id, tag_id)
    )
    """,
    """
    CREATE TABLE transcript_utterances (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        public_id VARCHAR(36) NOT NULL,
        recording_id INTEGER NOT NULL,
        sort_key VARCHAR(64) NOT NULL,
        start_ms INTEGER NOT NULL,
        end_ms INTEGER NOT NULL,
        text TEXT NOT NULL,
        speaker_label VARCHAR(255),
        recording_speaker_id INTEGER,
        diarization_label VARCHAR(255),
        state VARCHAR(32) NOT NULL,
        source_kind VARCHAR(255) NOT NULL,
        processing_run_id INTEGER,
        last_utterance_event_id INTEGER,
        last_diarization_window_result_id INTEGER,
        revision INTEGER NOT NULL,
        overlap_group_id VARCHAR(64),
        overlap_rank INTEGER NOT NULL,
        manual_text_locked BOOLEAN NOT NULL,
        manual_speaker_locked BOOLEAN NOT NULL,
        background_override BOOLEAN,
        background_edit_source VARCHAR(32),
        text_last_edit_source VARCHAR(32),
        speaker_last_edit_source VARCHAR(32),
        speaker_assignment_source VARCHAR(32) NOT NULL,
        speaker_assignment_authority VARCHAR(32) NOT NULL,
        text_confidence FLOAT,
        speaker_confidence FLOAT,
        confidence_payload JSON
    )
    """,
    """
    CREATE TABLE transcript_utterance_events (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        recording_id INTEGER NOT NULL,
        utterance_id INTEGER NOT NULL,
        processing_run_id INTEGER,
        actor_user_id INTEGER,
        event_type VARCHAR(64) NOT NULL,
        source VARCHAR(64) NOT NULL,
        old_values JSON,
        new_values JSON,
        resulting_revision INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE chat_messages (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        recording_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        role VARCHAR(32) NOT NULL,
        content TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE user_tasks (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        title VARCHAR(255) NOT NULL,
        body TEXT,
        due_at DATETIME,
        completed_at DATETIME,
        archived_at DATETIME,
        user_id INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE user_task_tags (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        task_id INTEGER NOT NULL,
        tag_id INTEGER NOT NULL,
        UNIQUE(task_id, tag_id)
    )
    """,
    """
    CREATE TABLE user_task_recordings (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        task_id INTEGER NOT NULL,
        recording_id INTEGER NOT NULL,
        recording_name VARCHAR,
        UNIQUE(task_id, recording_id)
    )
    """,
    """
    CREATE TABLE calendar_connections (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        user_id INTEGER NOT NULL,
        provider VARCHAR(32) NOT NULL,
        provider_account_id VARCHAR(255) NOT NULL,
        email VARCHAR(320),
        display_name VARCHAR(255),
        access_token_encrypted TEXT,
        refresh_token_encrypted TEXT,
        granted_scopes JSON NOT NULL DEFAULT '[]',
        token_expires_at DATETIME,
        sync_status VARCHAR(32) NOT NULL DEFAULT 'idle',
        sync_error VARCHAR(512),
        last_sync_started_at DATETIME,
        last_sync_completed_at DATETIME,
        last_synced_at DATETIME,
        provider_secrets_encrypted TEXT,
        sync_progress_done INTEGER,
        sync_progress_total INTEGER
    )
    """,
    """
    CREATE TABLE calendar_sources (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        connection_id INTEGER NOT NULL,
        provider_calendar_id VARCHAR(512) NOT NULL,
        name VARCHAR(255) NOT NULL,
        description TEXT,
        time_zone VARCHAR(128),
        colour VARCHAR(32),
        user_colour VARCHAR(32),
        is_primary BOOLEAN NOT NULL DEFAULT 0,
        is_read_only BOOLEAN NOT NULL DEFAULT 0,
        is_selected BOOLEAN NOT NULL DEFAULT 0,
        sync_cursor TEXT,
        last_synced_at DATETIME,
        sync_window_start DATETIME,
        sync_window_end DATETIME,
        sender_email VARCHAR(320)
    )
    """,
    """
    CREATE TABLE calendar_events (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        calendar_id INTEGER NOT NULL,
        provider_event_id VARCHAR(512) NOT NULL,
        title VARCHAR(512) NOT NULL,
        status VARCHAR(32) NOT NULL DEFAULT 'confirmed',
        is_all_day BOOLEAN NOT NULL DEFAULT 0,
        starts_at DATETIME,
        ends_at DATETIME,
        start_date DATE,
        end_date DATE,
        location_text TEXT,
        description TEXT,
        attendees JSON,
        meeting_url VARCHAR(2048),
        source_url VARCHAR(2048),
        external_updated_at DATETIME,
        start_time_zone VARCHAR(64),
        end_time_zone VARCHAR(64),
        range_start DATETIME,
        range_end DATETIME,
        show_as VARCHAR(16) NOT NULL DEFAULT 'busy',
        organiser JSON,
        is_organiser BOOLEAN,
        my_response VARCHAR(16),
        series_key VARCHAR(512),
        original_start DATETIME,
        original_start_date DATE,
        occurrence_type VARCHAR(16) NOT NULL DEFAULT 'single',
        recurrence_rule TEXT,
        provider_revision VARCHAR(255),
        provider_data JSON,
        UNIQUE(calendar_id, provider_event_id)
    )
    """,
    """
    CREATE TABLE ai_analysis_runs (
        id INTEGER PRIMARY KEY,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        user_id INTEGER NOT NULL,
        recording_id INTEGER,
        source VARCHAR(16) NOT NULL
    )
    """,
]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def session_maker():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    async with engine.begin() as conn:
        for stmt in SCHEMA_STATEMENTS:
            await conn.execute(text(stmt))
        for stmt in SHARING_SCHEMAS:
            await conn.execute(text(stmt))
        await conn.execute(text(RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA))
        await conn.execute(text(SPEAKER_NAME_EVENTS_SCHEMA))
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
async def test_user(session_maker) -> User:
    async with session_maker() as session:
        user = User(
            username="alice",
            hashed_password="hashed",
            role="user",
            is_active=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


@pytest.fixture
def mcp_context(monkeypatch, session_maker):
    """Point the tools' lazily imported session maker at the test database."""
    import backend.core.db as core_db

    monkeypatch.setattr(core_db, "async_session_maker", session_maker)


def bind_mcp_identity(
    user: User,
    scopes: frozenset[str] = frozenset({MCP_READ_SCOPE, MCP_WRITE_SCOPE}),
) -> None:
    """Set the request contextvars the auth middleware would set.

    Must be called inside the async test itself: the anyio runner copies the
    context when it starts, so values set in a synchronous fixture would not
    be visible to the test coroutine.
    """
    current_mcp_user.set(user)
    current_mcp_scopes.set(scopes)


async def seed_person(
    session_maker, *, person_id: int, name: str, user_id: int, **fields: str
) -> None:
    """Insert a GlobalSpeaker row; extra CRM fields (title, notes, ...) pass through."""
    async with session_maker() as session:
        session.add(GlobalSpeaker(id=person_id, name=name, user_id=user_id, **fields))
        await session.commit()


async def seed_recording_with_speakers(session_maker, *, user_id: int) -> str:
    """A recording with one linked, one local-named, and one merged speaker."""
    public_id = "11111111-2222-3333-4444-555555555555"
    async with session_maker() as session:
        await session.execute(
            text(
                """
                INSERT INTO recordings (
                    id, created_at, updated_at, name, public_id, meeting_uid,
                    audio_path, status, upload_progress, processing_progress,
                    is_archived, is_deleted, user_id
                ) VALUES (
                    1, :ts, :ts, 'Weekly sync', :public_id, 'uid-1',
                    '/tmp/a.wav', 'PROCESSED', 100, 100, 0, 0, :user_id
                )
                """
            ),
            {"ts": TEST_TIMESTAMP, "public_id": public_id, "user_id": user_id},
        )
        for row in (
            # Linked to the seeded person (id 11).
            "(1, :ts, :ts, 'rs-1', 1, 11, 'SPEAKER_00', NULL, NULL, NULL)",
            # Local-only name.
            "(2, :ts, :ts, 'rs-2', 1, NULL, 'SPEAKER_01', NULL, 'Guest', NULL)",
            # Merged away: must not appear in results.
            "(3, :ts, :ts, 'rs-3', 1, NULL, 'SPEAKER_02', NULL, NULL, 1)",
        ):
            await session.execute(
                text(
                    """
                    INSERT INTO recording_speakers (
                        id, created_at, updated_at, public_id, recording_id,
                        global_speaker_id, diarization_label, name, local_name,
                        merged_into_id
                    ) VALUES
                    """
                    + row
                ),
                {"ts": TEST_TIMESTAMP},
            )
        await session.commit()
    return public_id


@pytest.mark.anyio
async def test_list_people_returns_only_own_library(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(
        session_maker,
        person_id=11,
        name="Dana",
        user_id=test_user.id,
        title="CTO",
    )
    await seed_person(session_maker, person_id=12, name="Ben", user_id=test_user.id)
    await seed_person(session_maker, person_id=13, name="Zoe", user_id=999)

    people = await list_people()

    assert [person["name"] for person in people] == ["Ben", "Dana"]
    dana = people[1]
    assert dana["id"] == 11
    assert dana["title"] == "CTO"
    assert dana["recording_count"] == 0
    assert dana["has_voiceprint"] is False
    assert dana["tags"] == []


@pytest.mark.anyio
async def test_list_people_query_filter(session_maker, test_user: User, mcp_context):
    bind_mcp_identity(test_user)
    await seed_person(
        session_maker,
        person_id=11,
        name="Dana",
        user_id=test_user.id,
        notes="Acme procurement contact",
    )
    await seed_person(session_maker, person_id=12, name="Ben", user_id=test_user.id)

    people = await list_people(query="acme")

    assert [person["name"] for person in people] == ["Dana"]


@pytest.mark.anyio
async def test_list_people_includes_person_tags(
    session_maker, test_user: User, mcp_context
):
    """Guard the analogue of the list_recordings tag bug: list_people must
    surface a person's People-library tags, not an empty list."""
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    async with session_maker() as session:
        session.add(PeopleTag(id=1, name="VIP", user_id=test_user.id))
        session.add(PeopleTagLink(global_speaker_id=11, tag_id=1))
        await session.commit()

    people = await list_people()

    assert people[0]["tags"] == ["VIP"]


@pytest.mark.anyio
async def test_list_tags_returns_all_beyond_one_page(
    session_maker, test_user: User, mcp_context
):
    """list_tags must page through read_tags rather than silently returning
    only the first page for a user with many tags."""
    bind_mcp_identity(test_user)
    total = mcp_server._TAG_PAGE_SIZE + 25
    async with session_maker() as session:
        for index in range(total):
            await session.execute(
                text(
                    """
                    INSERT INTO tags (id, created_at, updated_at, name, user_id)
                    VALUES (:id, :ts, :ts, :name, :uid)
                    """
                ),
                {
                    "id": index + 1,
                    "ts": TEST_TIMESTAMP,
                    "name": f"tag-{index:03d}",
                    "uid": test_user.id,
                },
            )
        await session.commit()

    tags = await list_tags()

    assert len(tags) == total


async def seed_recording_tag(
    session_maker, *, tag_id: int, recording_id: int, name: str, user_id: int
) -> None:
    async with session_maker() as session:
        await session.execute(
            text(
                """
                INSERT INTO tags (id, created_at, updated_at, name, user_id)
                VALUES (:id, :ts, :ts, :name, :user_id)
                """
            ),
            {"id": tag_id, "ts": TEST_TIMESTAMP, "name": name, "user_id": user_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO recording_tags (created_at, updated_at, recording_id, tag_id)
                VALUES (:ts, :ts, :rec, :tag)
                """
            ),
            {"ts": TEST_TIMESTAMP, "rec": recording_id, "tag": tag_id},
        )
        await session.commit()


@pytest.mark.anyio
async def test_list_recordings_includes_tags_and_speakers(
    session_maker, test_user: User, mcp_context
):
    """Regression: list_recordings must report a recording's tags and speakers,
    not the always-empty projection the web list serializer returns."""
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_recording_tag(
        session_maker,
        tag_id=1,
        recording_id=1,
        name="Dealflow",
        user_id=test_user.id,
    )

    recordings = await list_recordings()

    assert len(recordings) == 1
    recording = recordings[0]
    assert recording["id"] == public_id
    assert recording["tags"] == ["Dealflow"]
    assert recording["is_archived"] is False
    assert recording["is_deleted"] is False
    # Linked person name resolves; the merged speaker is excluded.
    assert set(recording["speakers"]) == {"Dana", "Guest"}


async def seed_bare_recording(
    session_maker, *, recording_id: int, public_id: str, user_id: int, state: str
) -> None:
    """Seed a recording in one of: active, archived, deleted."""
    async with session_maker() as session:
        await session.execute(
            text(
                """
                INSERT INTO recordings (
                    id, created_at, updated_at, name, public_id, meeting_uid,
                    audio_path, status, upload_progress, processing_progress,
                    is_archived, is_deleted, user_id
                ) VALUES (
                    :id, :ts, :ts, :name, :public_id, :uid,
                    '/tmp/a.wav', 'PROCESSED', 100, 100,
                    :archived, :deleted, :user_id
                )
                """
            ),
            {
                "id": recording_id,
                "ts": TEST_TIMESTAMP,
                "name": f"Recording {recording_id}",
                "public_id": public_id,
                "uid": f"uid-{recording_id}",
                "archived": 1 if state == "archived" else 0,
                "deleted": 1 if state == "deleted" else 0,
                "user_id": user_id,
            },
        )
        await session.commit()


@pytest.mark.anyio
async def test_list_recordings_covers_archived_and_deleted(
    session_maker, test_user: User, mcp_context
):
    """Search must reach archived and soft-deleted meetings, tagging each
    result with its state so the caller can distinguish them."""
    bind_mcp_identity(test_user)
    for recording_id, public_id, state in (
        (1, "rec-active", "active"),
        (2, "rec-archived", "archived"),
        (3, "rec-deleted", "deleted"),
    ):
        await seed_bare_recording(
            session_maker,
            recording_id=recording_id,
            public_id=public_id,
            user_id=test_user.id,
            state=state,
        )

    everything = await list_recordings()

    assert {r["id"] for r in everything} == {
        "rec-active",
        "rec-archived",
        "rec-deleted",
    }
    states = {r["id"]: (r["is_archived"], r["is_deleted"]) for r in everything}
    assert states["rec-active"] == (False, False)
    assert states["rec-archived"] == (True, False)
    assert states["rec-deleted"] == (False, True)


async def seed_canonical_transcript(session_maker, *, recording_id: int = 1) -> None:
    """A transcript with two active canonical utterances and one superseded.

    Events 1 and 2 create u-1 and u-2; event 3 supersedes u-3, leaving the
    recording's revision cursor at 3.
    """
    async with session_maker() as session:
        session.add(
            Transcript(
                recording_id=recording_id,
                segments=[],
                notes_status="completed",
                transcript_status="completed",
            )
        )
        session.add_all(
            [
                TranscriptUtterance(
                    id=1,
                    public_id="u-1",
                    recording_id=recording_id,
                    sort_key="0001",
                    start_ms=0,
                    end_ms=1500,
                    text="Hello everyone.",
                    speaker_label="SPEAKER_00",
                    recording_speaker_id=1,
                    state=TranscriptUtteranceState.STABLE,
                    source_kind="final",
                ),
                TranscriptUtterance(
                    id=2,
                    public_id="u-2",
                    recording_id=recording_id,
                    sort_key="0002",
                    start_ms=1500,
                    end_ms=4000,
                    text="Morning.",
                    speaker_label="SPEAKER_01",
                    recording_speaker_id=2,
                    state=TranscriptUtteranceState.STABLE,
                    source_kind="final",
                ),
                TranscriptUtterance(
                    id=3,
                    public_id="u-3",
                    recording_id=recording_id,
                    sort_key="0003",
                    start_ms=4000,
                    end_ms=6000,
                    text="Replaced line.",
                    speaker_label="SPEAKER_01",
                    recording_speaker_id=2,
                    state=TranscriptUtteranceState.SUPERSEDED,
                    source_kind="final",
                ),
            ]
        )
        session.add_all(
            [
                TranscriptUtteranceEvent(
                    id=1,
                    recording_id=recording_id,
                    utterance_id=1,
                    event_type="create",
                ),
                TranscriptUtteranceEvent(
                    id=2,
                    recording_id=recording_id,
                    utterance_id=2,
                    event_type="create",
                ),
                TranscriptUtteranceEvent(
                    id=3,
                    recording_id=recording_id,
                    utterance_id=3,
                    event_type="supersede",
                ),
            ]
        )
        await session.commit()


@pytest.mark.anyio
async def test_list_recordings_reports_sync_fields(
    session_maker, test_user: User, mcp_context
):
    """A polling client must be able to see processing state and the
    canonical revision cursor without fetching any transcript."""
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_canonical_transcript(session_maker)

    recordings = await list_recordings()

    assert len(recordings) == 1
    recording = recordings[0]
    assert recording["status"] == "PROCESSED"
    assert recording["transcript_status"] == "completed"
    assert recording["notes_status"] == "completed"
    assert recording["transcript_revision"] == 3
    assert recording["updated_at"] == TEST_TIMESTAMP.isoformat()


@pytest.mark.anyio
async def test_list_recordings_sync_fields_without_transcript(
    session_maker, test_user: User, mcp_context
):
    """A recording with no transcript row reports null statuses and a zero
    cursor rather than failing."""
    bind_mcp_identity(test_user)
    await seed_bare_recording(
        session_maker,
        recording_id=1,
        public_id="rec-bare",
        user_id=test_user.id,
        state="active",
    )

    recordings = await list_recordings()

    assert recordings[0]["transcript_status"] is None
    assert recordings[0]["notes_status"] is None
    assert recordings[0]["transcript_revision"] == 0


@pytest.mark.anyio
async def test_get_transcript_utterances_full_snapshot(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_canonical_transcript(session_maker)

    result = await get_transcript_utterances(public_id)

    assert result["recording_id"] == public_id
    assert result["revision"] == 3
    # Only active utterances appear in a snapshot; the superseded one does not.
    assert [u["id"] for u in result["utterances"]] == ["u-1", "u-2"]
    first = result["utterances"][0]
    assert first["start_ms"] == 0
    assert first["end_ms"] == 1500
    assert first["text"] == "Hello everyone."
    assert first["state"] == "stable"
    assert first["text_manually_edited"] is False
    assert result["tombstones"] == []
    assert result["total_utterances"] == 2
    assert result["next_offset"] is None
    assert {s["diarization_label"] for s in result["speakers"]} == {
        "SPEAKER_00",
        "SPEAKER_01",
    }


@pytest.mark.anyio
async def test_get_transcript_utterances_pages_with_limit_and_offset(
    session_maker, test_user: User, mcp_context
):
    """Long transcripts page: each page slices utterances only, while the
    revision, tombstones, and speakers stay complete on every page."""
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_canonical_transcript(session_maker)

    first_page = await get_transcript_utterances(public_id, limit=1)
    assert [u["id"] for u in first_page["utterances"]] == ["u-1"]
    assert first_page["total_utterances"] == 2
    assert first_page["next_offset"] == 1
    assert first_page["revision"] == 3
    assert len(first_page["speakers"]) == 2

    second_page = await get_transcript_utterances(
        public_id, limit=1, offset=first_page["next_offset"]
    )
    assert [u["id"] for u in second_page["utterances"]] == ["u-2"]
    assert second_page["next_offset"] is None
    assert second_page["revision"] == 3
    assert len(second_page["speakers"]) == 2

    # Out-of-range offset yields an empty page, not an error.
    past_end = await get_transcript_utterances(public_id, offset=10)
    assert past_end["utterances"] == []
    assert past_end["total_utterances"] == 2
    assert past_end["next_offset"] is None


@pytest.mark.anyio
async def test_get_transcript_utterances_delta_returns_tombstones(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_canonical_transcript(session_maker)

    result = await get_transcript_utterances(public_id, after_revision=2)

    assert result["revision"] == 3
    assert result["utterances"] == []
    assert result["tombstones"] == ["u-3"]


@pytest.mark.anyio
async def test_get_transcript_utterances_current_cursor_is_empty_delta(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_canonical_transcript(session_maker)

    result = await get_transcript_utterances(public_id, after_revision=3)

    assert result["revision"] == 3
    assert result["utterances"] == []
    assert result["tombstones"] == []


@pytest.mark.anyio
async def test_get_transcript_utterances_rejects_bad_cursor_and_foreign_recording(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=999)
    public_id = await seed_recording_with_speakers(session_maker, user_id=999)
    await seed_canonical_transcript(session_maker)

    with pytest.raises(ToolError):
        await get_transcript_utterances(public_id, after_revision=-1)

    with pytest.raises(ToolError, match="^Recording not found$"):
        await get_transcript_utterances(public_id)


@pytest.mark.anyio
async def test_get_speakers_resolves_names_and_person_links(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(
        session_maker,
        person_id=11,
        name="Dana",
        user_id=test_user.id,
        title="CTO",
    )
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)

    result = await get_speakers(public_id)

    assert result["recording_id"] == public_id
    assert result["name"] == "Weekly sync"
    by_label = {s["diarization_label"]: s for s in result["speakers"]}
    # The merged speaker (SPEAKER_02) is excluded.
    assert set(by_label) == {"SPEAKER_00", "SPEAKER_01"}
    assert by_label["SPEAKER_00"]["display_name"] == "Dana"
    assert by_label["SPEAKER_00"]["person"] == {
        "id": 11,
        "name": "Dana",
        "title": "CTO",
        "company": None,
    }
    assert by_label["SPEAKER_01"]["display_name"] == "Guest"
    assert by_label["SPEAKER_01"]["person"] is None


@pytest.mark.anyio
async def test_get_speakers_says_which_names_await_confirmation(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    async with session_maker() as session:
        await session.execute(
            text(
                "UPDATE recording_speakers SET name_source = 'llm', "
                "identity_locked = 0 WHERE diarization_label = 'SPEAKER_01'"
            )
        )
        await session.commit()

    result = await get_speakers(public_id)

    by_label = {s["diarization_label"]: s for s in result["speakers"]}
    assert by_label["SPEAKER_00"]["name_pending"] is False
    assert by_label["SPEAKER_01"]["name_pending"] is True


@pytest.mark.anyio
async def test_get_speakers_rejects_other_users_recording(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=999)
    public_id = await seed_recording_with_speakers(session_maker, user_id=999)

    with pytest.raises(ToolError, match="^Recording not found$"):
        await get_speakers(public_id)


@pytest.mark.anyio
async def test_import_people_creates_people_with_tags(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    result = await import_people(
        [
            PersonImportEntry(
                name="Dana",
                title="CTO",
                company="Acme",
                email="dana@acme.test",
                tags=["Customer", "VIP"],
            ),
            PersonImportEntry(name="Ben", tags=["Customer"]),
        ]
    )

    assert result["summary"] == {"created": 2, "updated": 0, "skipped": 0, "error": 0}
    assert {entry["action"] for entry in result["results"]} == {"created"}

    async with session_maker() as session:
        people = (
            (
                await session.execute(
                    select(GlobalSpeaker).where(GlobalSpeaker.user_id == test_user.id)
                )
            )
            .scalars()
            .all()
        )
        assert {person.name for person in people} == {"Dana", "Ben"}
        tags = (await session.execute(select(PeopleTag))).scalars().all()
        # "Customer" is created once and reused across entries.
        assert sorted(tag.name for tag in tags) == ["Customer", "VIP"]
        links = (await session.execute(select(PeopleTagLink))).scalars().all()
        assert len(links) == 3


@pytest.mark.anyio
async def test_import_people_updates_and_skips_existing(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(
        session_maker,
        person_id=11,
        name="Dana",
        user_id=test_user.id,
        title="Engineer",
        notes="Met at conference",
    )

    skipped = await import_people(
        [PersonImportEntry(name="Dana", title="CTO")], on_conflict="skip"
    )
    assert skipped["summary"]["skipped"] == 1

    updated = await import_people([PersonImportEntry(name="Dana", title="CTO")])
    assert updated["summary"]["updated"] == 1

    async with session_maker() as session:
        dana = (
            await session.execute(select(GlobalSpeaker).where(GlobalSpeaker.id == 11))
        ).scalar_one()
        assert dana.title == "CTO"
        # Fields not supplied by the import are left untouched.
        assert dana.notes == "Met at conference"


@pytest.mark.anyio
async def test_import_people_isolates_bad_entries(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    result = await import_people(
        [
            PersonImportEntry(name="   "),
            PersonImportEntry(name="Ben"),
        ]
    )

    assert result["summary"]["created"] == 1
    assert result["summary"]["error"] == 1
    async with session_maker() as session:
        people = (await session.execute(select(GlobalSpeaker))).scalars().all()
        assert [person.name for person in people] == ["Ben"]


@pytest.mark.anyio
async def test_import_people_requires_write_scope(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user, scopes=frozenset({MCP_READ_SCOPE}))
    with pytest.raises(ToolError, match="read-only"):
        await import_people([PersonImportEntry(name="Dana")])

    async with session_maker() as session:
        people = (await session.execute(select(GlobalSpeaker))).scalars().all()
        assert people == []


@pytest.mark.anyio
async def test_import_people_rejects_empty_and_oversized_batches(
    test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    with pytest.raises(ToolError, match="at least one"):
        await import_people([])
    with pytest.raises(ToolError, match="At most"):
        await import_people([PersonImportEntry(name=f"Person {i}") for i in range(201)])


# --- get_documents ---------------------------------------------------------


async def seed_document(  # noqa: PLR0913 - one argument per seeded column
    session_maker,
    *,
    document_id: int,
    recording_id: int,
    title: str,
    pages: list[str],
    page_titles: list[str] | None = None,
) -> None:
    async with session_maker() as session:
        await session.execute(
            text(
                """
                INSERT INTO documents (
                    id, created_at, updated_at, recording_id, title,
                    file_path, file_type, status, parse_mode, pages_parsed,
                    page_count
                ) VALUES (
                    :id, :ts, :ts, :rec, :title,
                    :path, 'text/plain', 'READY', 'VISUAL', :count, :count
                )
                """
            ),
            {
                "id": document_id,
                "ts": TEST_TIMESTAMP,
                "rec": recording_id,
                "title": title,
                "path": f"/data/documents/{document_id}.txt",
                "count": len(pages),
            },
        )
        for index, content in enumerate(pages):
            await session.execute(
                text(
                    """
                    INSERT INTO document_pages (
                        created_at, updated_at, document_id, page_number,
                        title, content, parse_mode
                    ) VALUES (
                        :ts, :ts, :doc, :page, :page_title, :content, 'STRUCTURAL'
                    )
                    """
                ),
                {
                    "ts": TEST_TIMESTAMP,
                    "doc": document_id,
                    "page": index + 1,
                    "page_title": (page_titles or [None] * len(pages))[index],
                    "content": content,
                },
            )
        await session.commit()


@pytest.mark.anyio
async def test_get_documents_assembles_text_from_pages(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_document(
        session_maker,
        document_id=5,
        recording_id=1,
        title="Agenda",
        pages=["Part one.", "Part two."],
        page_titles=[None, "Budget"],
    )

    docs = await get_documents(public_id)

    assert len(docs) == 1
    assert docs[0]["title"] == "Agenda"
    # Pages are labelled and joined in order. The old implementation
    # concatenated overlapping chunks, which repeated text at every boundary.
    assert docs[0]["text"] == "[Page 1]\nPart one.\n\n[Page 2: Budget]\nPart two."
    assert docs[0]["page_count"] == 2
    assert docs[0]["text_truncated"] is False


@pytest.mark.anyio
async def test_get_documents_skips_pages_with_no_content(
    session_maker, test_user: User, mcp_context
):
    """A blank slide is normal and must not leave an empty labelled section."""
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_document(
        session_maker,
        document_id=6,
        recording_id=1,
        title="Deck",
        pages=["Real content.", "   ", "More content."],
    )

    docs = await get_documents(public_id)

    assert docs[0]["text"] == "[Page 1]\nReal content.\n\n[Page 3]\nMore content."


@pytest.mark.anyio
async def test_get_documents_truncates_long_text(
    session_maker, test_user: User, mcp_context, monkeypatch
):
    bind_mcp_identity(test_user)
    monkeypatch.setattr(mcp_server, "_DOCUMENT_TEXT_CHAR_LIMIT", 18)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_document(
        session_maker,
        document_id=5,
        recording_id=1,
        title="Long",
        pages=["0123456789ABCDEF"],
    )

    docs = await get_documents(public_id)

    # "[Page 1]\n" is 9 characters, so an 18-character budget keeps the label
    # and the first nine characters of the body.
    assert docs[0]["text"] == "[Page 1]\n012345678"
    assert docs[0]["text_truncated"] is True


@pytest.mark.anyio
async def test_a_notes_file_is_listed_with_its_note_and_read_only_when_on(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    async with session_maker() as session:
        note = TimelineNote(
            recording_id=1,
            created_by_user_id=test_user.id,
            kind="point",
            body="Screen capture",
            anchor_ms=65_400,
        )
        session.add(note)
        await session.commit()
        await session.refresh(note)
        note_pk, note_public_id = note.id, note.public_id
    await seed_document(
        session_maker, document_id=5, recording_id=1, title="Agenda", pages=["One."]
    )
    await seed_document(
        session_maker,
        document_id=6,
        recording_id=1,
        title="capture.png",
        pages=["Quarterly plan, Alice Example"],
    )
    async with session_maker() as session:
        await session.execute(
            text("UPDATE documents SET note_id = :note WHERE id = 6"), {"note": note_pk}
        )
        await session.commit()

    off = {doc["title"]: doc for doc in await get_documents(public_id)}
    async with session_maker() as session:
        await session.execute(
            text("UPDATE documents SET use_in_notes = 1 WHERE id = 6")
        )
        await session.commit()
    on = {doc["title"]: doc for doc in await get_documents(public_id)}
    notes = await get_meeting_notes(public_id)

    assert (off["Agenda"]["note_id"], off["Agenda"]["use_in_notes"]) == (None, True)
    assert off["capture.png"]["note_id"] == note_public_id
    assert (off["capture.png"]["use_in_notes"], off["capture.png"]["text"]) == (
        False,
        "",
    )
    assert on["capture.png"]["text"] == "[Page 1]\nQuarterly plan, Alice Example"
    assert notes["timeline_notes"][0]["attachment"] == {
        "document_id": 6,
        "title": "capture.png",
        "use_in_notes": True,
    }


@pytest.mark.anyio
async def test_get_documents_rejects_other_users_recording(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=999)

    with pytest.raises(ToolError, match="^Recording not found$"):
        await get_documents(public_id)


# --- get_person ------------------------------------------------------------


@pytest.mark.anyio
async def test_get_person_includes_profile_tags_and_meetings(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(
        session_maker,
        person_id=11,
        name="Dana",
        user_id=test_user.id,
        title="CTO",
        company="Acme",
    )
    # Tag the person.
    async with session_maker() as session:
        session.add(PeopleTag(id=1, name="VIP", user_id=test_user.id))
        session.add(PeopleTagLink(global_speaker_id=11, tag_id=1))
        await session.commit()
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)

    person = await get_person(11)

    assert person["id"] == 11
    assert person["name"] == "Dana"
    assert person["title"] == "CTO"
    assert person["company"] == "Acme"
    assert person["tags"] == ["VIP"]
    # Dana is linked to the recording via SPEAKER_00 (not the merged speaker).
    assert [m["id"] for m in person["meetings"]] == [public_id]
    assert person["meetings"][0]["name"] == "Weekly sync"


@pytest.mark.anyio
async def test_get_person_rejects_missing_or_foreign_person(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Zoe", user_id=999)

    with pytest.raises(ToolError, match="No person with id"):
        await get_person(11)  # belongs to another user
    with pytest.raises(ToolError, match="No person with id"):
        await get_person(999)  # does not exist


# --- set_speaker_name ------------------------------------------------------


@pytest.mark.anyio
async def test_set_speaker_name_maps_to_global_speaker_name_field(
    session_maker, test_user: User, mcp_context, monkeypatch
):
    """The tool must pass the name as SpeakerUpdate.global_speaker_name and
    surface the linked person from the delegated call."""
    from types import SimpleNamespace

    captured: dict = {}

    async def fake_update(recording_id, update, *, db, current_user, source="api"):
        captured["recording_id"] = recording_id
        captured["update"] = update
        captured["user"] = current_user
        captured["source"] = source
        return [
            SimpleNamespace(
                diarization_label=update.diarization_label,
                global_speaker=SimpleNamespace(name=update.global_speaker_name),
                library_voiceprint=None,
            )
        ]

    monkeypatch.setattr(
        "backend.api.v1.endpoints.speakers.routes_recording.apply_recording_speaker_update",
        fake_update,
    )
    bind_mcp_identity(test_user)

    result = await set_speaker_name("rec-1", "SPEAKER_00", "Dana")

    assert captured["recording_id"] == "rec-1"
    assert captured["update"].diarization_label == "SPEAKER_00"
    assert captured["update"].global_speaker_name == "Dana"
    assert captured["user"].id == test_user.id
    # A rename relabels every line the speaker holds, so mislabelling its
    # surface is the widest false attribution the connector could make.
    assert captured["source"] == "mcp"
    assert result["linked_person"] == "Dana"
    assert result["diarization_label"] == "SPEAKER_00"


@pytest.mark.anyio
async def test_set_speaker_name_requires_write_scope(
    session_maker, test_user: User, mcp_context, monkeypatch
):
    called = False

    async def fake_update(*args, **kwargs):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(
        "backend.api.v1.endpoints.speakers.routes_recording.apply_recording_speaker_update",
        fake_update,
    )
    bind_mcp_identity(test_user, scopes=frozenset({MCP_READ_SCOPE}))

    with pytest.raises(ToolError, match="read-only"):
        await set_speaker_name("rec-1", "SPEAKER_00", "Dana")
    assert called is False


# --- append_meeting_notes --------------------------------------------------


async def seed_head_note(session_maker, *, recording_id: int, body: str) -> None:
    async with session_maker() as session:
        session.add(
            TimelineNote(
                recording_id=recording_id,
                created_by_user_id=1,
                kind="head",
                body=body,
            )
        )
        await session.commit()


async def stored_notes(session_maker) -> list[tuple[str, str]]:
    async with session_maker() as session:
        notes = (
            await session.execute(select(TimelineNote).order_by(TimelineNote.id))
        ).scalars()
        return [(note.kind, note.body) for note in notes]


@pytest.fixture
def no_meeting_edge_dispatch(stub_meeting_edge_dispatch):
    """Stop the delegated notes update from dispatching a Meeting Edge refresh.

    Irrelevant to the append logic here. Delegates to the shared fixture, which
    patches every module that binds the dispatcher rather than only this one.
    """
    return stub_meeting_edge_dispatch


@pytest.mark.anyio
async def test_append_meeting_notes_preserves_existing(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_head_note(session_maker, recording_id=1, body="First line.")

    first = await append_meeting_notes(public_id, "  Second line.  ")
    second = await append_meeting_notes(public_id, "Third line.")

    # Each call is a tail note of its own; the user's head note is untouched.
    assert first["note"]["kind"] == "tail"
    assert first["note"]["body"] == "Second line."
    assert first["note"]["id"] != second["note"]["id"]
    assert await stored_notes(session_maker) == [
        ("head", "First line."),
        ("tail", "Second line."),
        ("tail", "Third line."),
    ]


@pytest.mark.anyio
async def test_append_meeting_notes_at_a_moment_adds_a_point_note(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)

    result = await append_meeting_notes(
        public_id, "Decision made here.", at_seconds=754.9996
    )

    assert result["note"] | {"id": None} == {
        "id": None,
        "kind": "point",
        "body": "Decision made here.",
        "at_ms": 755_000,
        "at": "12:35",
    }
    async with session_maker() as session:
        note = (await session.execute(select(TimelineNote))).scalars().one()
    assert (note.kind, note.anchor_ms, note.public_id) == (
        "point",
        755_000,
        result["note"]["id"],
    )
    # get_meeting_notes reads it back at that moment.
    listed = (await get_meeting_notes(public_id))["timeline_notes"]
    assert [(item["kind"], item["at"]) for item in listed] == [("point", "12:35")]


@pytest.mark.anyio
async def test_append_meeting_notes_without_a_moment_still_adds_a_tail_note(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)

    result = await append_meeting_notes(public_id, "Afterwards.")

    assert (result["note"]["kind"], result["note"]["at_ms"], result["note"]["at"]) == (
        "tail",
        None,
        None,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("at_seconds", [-0.5, float("nan"), float("inf"), 1e300])
async def test_append_meeting_notes_refuses_a_moment_outside_the_recording(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch, at_seconds
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)

    with pytest.raises(ToolError, match="at_seconds must be a time in the recording"):
        await append_meeting_notes(public_id, "Too early.", at_seconds=at_seconds)

    assert await stored_notes(session_maker) == []


@pytest.mark.anyio
async def test_append_meeting_notes_refuses_a_moment_past_the_end(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    async with session_maker() as session:
        await session.execute(
            text("UPDATE recordings SET duration_seconds = 600.4 WHERE id = 1")
        )
        await session.commit()

    # Milliseconds passed as seconds, say.
    with pytest.raises(ToolError, match=r"past the end of the recording \(10:00\)"):
        await append_meeting_notes(public_id, "Too late.", at_seconds=754_000)
    assert await stored_notes(session_maker) == []

    # The last whole second still counts as in the recording.
    result = await append_meeting_notes(public_id, "At the end.", at_seconds=601)
    assert (result["note"]["kind"], result["note"]["at"]) == ("point", "10:01")


@pytest.mark.anyio
async def test_append_meeting_notes_at_zero_is_the_recording_start(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)

    result = await append_meeting_notes(public_id, "At the start.", at_seconds=0)

    assert (result["note"]["kind"], result["note"]["at_ms"]) == ("point", 0)


@pytest.mark.anyio
async def test_get_meeting_notes_lists_the_notes_in_timeline_order(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await append_meeting_notes(public_id, "Appended.")
    async with session_maker() as session:
        session.add(
            TimelineNote(
                recording_id=1,
                created_by_user_id=test_user.id,
                kind="point",
                body="At the demo.",
                anchor_ms=754_000,
            )
        )
        await session.commit()
    await seed_head_note(session_maker, recording_id=1, body="Agenda.")

    result = await get_meeting_notes(public_id)

    assert [
        (note["kind"], note["body"], note["at"]) for note in result["timeline_notes"]
    ] == [
        ("head", "Agenda.", None),
        ("point", "At the demo.", "12:34"),
        ("tail", "Appended.", None),
    ]
    assert result["timeline_notes"][1]["at_ms"] == 754_000
    assert result["timeline_notes"][1]["author"] == test_user.username
    assert "user_notes" not in result


@pytest.mark.anyio
async def test_get_meeting_notes_returns_a_captures_marker_as_it_is_stored(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch
):
    """An assistant matches it to the timeline note that holds the image."""
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    note = (await append_meeting_notes(public_id, "Budget slide."))["note"]
    notes = f"## Summary\n\nText.\n\n{capture_marker(note['id'])}"
    async with session_maker() as session:
        session.add(Transcript(recording_id=1, notes=notes))
        await session.commit()

    result = await get_meeting_notes(public_id)

    assert result["notes"] == notes
    assert result["timeline_notes"][0]["id"] == note["id"]


@pytest.mark.anyio
async def test_append_meeting_notes_is_refused_on_another_users_recording(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch
):
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    stranger = User(
        id=test_user.id + 1, username="stranger", hashed_password="x", settings={}
    )
    bind_mcp_identity(stranger)

    # The route's refusal reaches the assistant as its message alone.
    with pytest.raises(ToolError) as exc_info:
        await append_meeting_notes(public_id, "Not yours.")

    assert str(exc_info.value) == "Recording not found"
    assert await stored_notes(session_maker) == []


@pytest.mark.anyio
async def test_append_meeting_notes_rejects_empty_text_and_read_only(
    session_maker, test_user: User, mcp_context
):
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)

    bind_mcp_identity(test_user)
    with pytest.raises(ToolError, match="must not be empty"):
        await append_meeting_notes(public_id, "   ")

    bind_mcp_identity(test_user, scopes=frozenset({MCP_READ_SCOPE}))
    with pytest.raises(ToolError, match="read-only"):
        await append_meeting_notes(public_id, "blocked")


# --- tool-call logging -----------------------------------------------------

MCP_LOGGER = "backend.mcp_server.tool_logging"


@pytest.mark.anyio
async def test_tool_logging_records_success(
    session_maker, test_user: User, mcp_context, caplog
):
    bind_mcp_identity(test_user)
    with caplog.at_level(logging.INFO, logger=MCP_LOGGER):
        await list_people()

    records = [r for r in caplog.records if r.name == MCP_LOGGER]
    assert any(
        r.levelno == logging.INFO
        and "mcp tool list_people ok" in r.getMessage()
        and f"user={test_user.id}" in r.getMessage()
        for r in records
    )


@pytest.mark.anyio
async def test_tool_logging_redacts_free_text(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch, caplog
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    secret = "CONFIDENTIAL-NOTE-BODY-9137"

    with caplog.at_level(logging.INFO, logger=MCP_LOGGER):
        await append_meeting_notes(public_id, secret)

    messages = "\n".join(r.getMessage() for r in caplog.records if r.name == MCP_LOGGER)
    # The note body must never reach the log; only its length is recorded.
    assert secret not in messages
    assert "text=<str:" in messages
    assert "append_meeting_notes ok" in messages


@pytest.mark.anyio
async def test_tool_logging_warns_on_rejection(
    session_maker, test_user: User, mcp_context, caplog
):
    bind_mcp_identity(test_user, scopes=frozenset({MCP_READ_SCOPE}))
    with caplog.at_level(logging.INFO, logger=MCP_LOGGER):
        with pytest.raises(ToolError):
            await import_people([PersonImportEntry(name="Dana")])

    assert any(
        r.levelno == logging.WARNING and "import_people rejected" in r.getMessage()
        for r in caplog.records
        if r.name == MCP_LOGGER
    )


@pytest.mark.anyio
async def test_a_route_refusal_reaches_the_assistant_with_its_reason(
    session_maker, test_user: User, mcp_context, caplog
):
    """Called through the server, as a client's request is (issue #853). A
    route's HTTPException used to reach the assistant as "Error executing tool
    get_speakers" alone, and was logged as a crash with a traceback."""
    from mcp.server.mcpserver.exceptions import UnexpectedToolError

    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=999)

    with caplog.at_level(logging.INFO, logger=MCP_LOGGER):
        with pytest.raises(ToolError) as refused:
            await mcp_server.mcp.call_tool("get_speakers", {"recording_id": public_id})

    assert not isinstance(refused.value, UnexpectedToolError)
    assert (
        str(refused.value) == "Error executing tool get_speakers: Recording not found"
    )
    records = [r for r in caplog.records if r.name == MCP_LOGGER]
    assert [(r.levelno, r.exc_info) for r in records] == [(logging.WARNING, None)]
    assert "get_speakers rejected" in records[0].getMessage()
    assert "404 Recording not found" in records[0].getMessage()


def _refusing_tool(error: Exception):
    from backend.mcp_server.tool_logging import logged_tool

    async def refuse(recording_id: str) -> None:
        raise error

    return logged_tool(refuse)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("detail", "reason"),
    [
        ("Recording not found", "Recording not found"),
        ({"code": "past_end", "message": "Past the end."}, "Past the end."),
        # Structure built for another client never reaches the assistant.
        ({"code": "conflict", "field": "anchor_ms"}, "Conflict"),
        ([{"loc": ["body"], "msg": "bad"}], "Conflict"),
    ],
    ids=["text", "message", "dict-without-message", "list"],
)
async def test_logged_tool_gives_only_the_routes_detail(
    test_user: User, detail, reason: str
):
    bind_mcp_identity(test_user)
    tool = _refusing_tool(HTTPException(status_code=409, detail=detail))

    with pytest.raises(ToolError) as refused:
        await tool("rec-1")

    assert str(refused.value) == reason
    assert isinstance(refused.value.__cause__, HTTPException)


@pytest.mark.anyio
async def test_logged_tool_logs_a_server_fault_but_hands_on_only_its_detail(
    test_user: User, caplog
):
    """A 5xx is a fault, so it keeps its traceback in the log. The assistant
    gets the detail the route wrote for its client and nothing behind it."""
    bind_mcp_identity(test_user)
    try:
        raise RuntimeError("broker at redis://internal:6379 refused")
    except RuntimeError as cause:
        error = HTTPException(
            status_code=503, detail="Analysis could not be queued right now"
        )
        error.__cause__ = cause
    tool = _refusing_tool(error)

    with caplog.at_level(logging.INFO, logger=MCP_LOGGER):
        with pytest.raises(ToolError) as refused:
            await tool("rec-1")

    assert str(refused.value) == "Analysis could not be queued right now"
    records = [r for r in caplog.records if r.name == MCP_LOGGER]
    assert [r.levelno for r in records] == [logging.ERROR]
    assert records[0].exc_info is not None
    assert "refuse failed" in records[0].getMessage()


# --- Agentic surface: management, tasks, calendar, search ---


@pytest.mark.anyio
async def test_recording_lifecycle_tools_roundtrip(
    session_maker, test_user: User, mcp_context
):
    """Rename, tag, archive, bin, and restore through the MCP tools, each
    delegating to the same endpoint coroutine the web client uses."""
    bind_mcp_identity(test_user)
    await seed_bare_recording(
        session_maker,
        recording_id=1,
        public_id="rec-1",
        user_id=test_user.id,
        state="active",
    )

    renamed = await rename_recording("rec-1", "Quarterly planning")
    assert renamed["id"] == "rec-1"
    assert renamed["name"] == "Quarterly planning"
    # Mutation responses are self-verifying: updated_at moves, the
    # transcript cursor does not.
    assert renamed["updated_at"]
    assert renamed["transcript_revision"] == 0
    # A rename through the connector is the user's choice too, so the AI
    # title will not replace it (#837).
    async with session_maker() as session:
        chosen = (
            await session.execute(
                text("SELECT title_user_edited FROM recordings WHERE id = 1")
            )
        ).scalar_one()
    assert bool(chosen) is True

    tagged = await tag_recording("rec-1", "Planning")
    assert tagged["tag"]["name"] == "Planning"
    listed = await list_recordings()
    assert listed[0]["tags"] == ["Planning"]

    removed = await untag_recording("rec-1", "Planning")
    assert removed == {"recording_id": "rec-1", "removed_tag": "Planning"}

    archived = await archive_recording("rec-1")
    assert archived["is_archived"] is True
    restored = await restore_recording("rec-1")
    assert restored["is_archived"] is False

    binned = await trash_recording("rec-1")
    assert binned["is_deleted"] is True
    restored_again = await restore_recording("rec-1")
    assert restored_again["is_deleted"] is False


@pytest.mark.anyio
async def test_write_tools_reject_read_only_grant(
    session_maker, test_user: User, mcp_context
):
    """Every mutating tool refuses a grant that only carries mcp:read."""
    bind_mcp_identity(test_user, scopes=frozenset({MCP_READ_SCOPE}))
    await seed_bare_recording(
        session_maker,
        recording_id=1,
        public_id="rec-1",
        user_id=test_user.id,
        state="active",
    )

    with pytest.raises(ToolError):
        await rename_recording("rec-1", "New name")
    with pytest.raises(ToolError):
        await create_task("Follow up")
    with pytest.raises(ToolError):
        await attach_document("rec-1", "Brief", "content")


@pytest.mark.anyio
async def test_permanent_deletion_is_absent_from_the_mcp_surface():
    """The connector's strongest deletion verb is the bin: no registered
    tool can permanently delete anything, by design."""
    from backend.mcp_server.server import mcp

    tool_names = {tool.name for tool in await mcp.list_tools()}
    assert "destroy_recording" not in tool_names
    assert "delete_task" not in tool_names
    assert "trash_recording" in tool_names


@pytest.mark.anyio
async def test_permanent_delete_endpoint_refuses_active_recordings(
    session_maker, test_user: User, mcp_context
):
    """The REST endpoint enforces bin-first itself, so every surface is
    covered even if a caller bypasses the MCP tool's own check."""
    from backend.api.v1.endpoints.recordings.routes_actions import (
        permanently_delete_recording,
    )

    await seed_bare_recording(
        session_maker,
        recording_id=1,
        public_id="rec-1",
        user_id=test_user.id,
        state="active",
    )

    async with session_maker() as session:
        with pytest.raises(HTTPException) as exc_info:
            await permanently_delete_recording(
                "rec-1", db=session, current_user=test_user
            )
    assert exc_info.value.status_code == 409
    assert "bin" in exc_info.value.detail.lower()


@pytest.mark.anyio
async def test_task_tools_roundtrip(session_maker, test_user: User, mcp_context):
    bind_mcp_identity(test_user)
    await seed_bare_recording(
        session_maker,
        recording_id=1,
        public_id="rec-1",
        user_id=test_user.id,
        state="active",
    )

    created = await create_task(
        "Follow up with Dana",
        body="Send the revised deck.",
        due_at="2026-08-15T12:00:00",
        recording_ids=["rec-1"],
    )
    assert created["title"] == "Follow up with Dana"
    assert created["completed_at"] is None
    assert [linked["id"] for linked in created["recordings"]] == ["rec-1"]

    listed = await list_tasks()
    assert [task["id"] for task in listed] == [created["id"]]

    completed = await update_task(created["id"], completed=True)
    assert completed["completed_at"] is not None

    # Archiving is the strongest task verb the connector offers; the task
    # survives, off the active list, and remains restorable.
    archived = await update_task(created["id"], archived=True)
    assert archived["archived_at"] is not None
    assert all(task["id"] != created["id"] for task in await list_tasks())
    assert any(
        task["id"] == created["id"] for task in await list_tasks(status="archived")
    )

    # An archived task keeps its completion until it is restored (#973), and
    # the assistant reads the route's reason.
    with pytest.raises(ToolError, match="^An archived task cannot be completed"):
        await update_task(created["id"], completed=False)
    reopened = await update_task(created["id"], completed=False, archived=False)
    assert reopened["completed_at"] is None
    assert reopened["archived_at"] is None


@pytest.mark.anyio
async def test_attach_document_creates_document_and_dispatches_parse(  # noqa: PLR0913 - fixtures
    session_maker,
    test_user: User,
    mcp_context,
    stub_celery_dispatch,
    tmp_path,
    monkeypatch,
):
    import backend.api.v1.endpoints.documents as documents_module

    monkeypatch.setattr(documents_module, "DOCUMENTS_DIR", str(tmp_path))
    bind_mcp_identity(test_user)
    await seed_bare_recording(
        session_maker,
        recording_id=1,
        public_id="rec-1",
        user_id=test_user.id,
        state="active",
    )

    result = await attach_document("rec-1", "Meeting brief", "# Brief\n\nAgenda.")

    assert result["recording_id"] == "rec-1"
    assert result["title"] == "Meeting brief"
    assert result["status"] == "PENDING"
    assert [name for name, _, _ in stub_celery_dispatch] == [
        "backend.worker.tasks.process_document_task"
    ]
    async with session_maker() as session:
        row = (
            await session.execute(
                text("SELECT title, file_type, parse_mode FROM documents")
            )
        ).one()
    assert row == ("Meeting brief", "text/markdown", "STRUCTURAL")
    written = list(tmp_path.iterdir())
    assert len(written) == 1
    assert written[0].read_text().startswith("# Brief")


@pytest.mark.anyio
async def test_correct_utterance_text_stamps_mcp_source(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch
):
    """An MCP correction lands like a web edit but is attributed to the
    connector in the event log."""
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_canonical_transcript(session_maker)

    result = await correct_utterance_text(public_id, "u-1", "Hello, corrected.")

    assert result["recording_id"] == public_id
    assert result["utterance_id"] == "u-1"
    # The edit appends an update_text event plus a manual-lock event, so the
    # cursor advances from the seeded 3 to 5.
    assert result["revision"] == 5

    async with session_maker() as session:
        utterance = (
            await session.execute(
                text(
                    "SELECT text, manual_text_locked, revision, "
                    "text_last_edit_source, speaker_last_edit_source "
                    "FROM transcript_utterances WHERE public_id = 'u-1'"
                )
            )
        ).one()
        assert utterance[0] == "Hello, corrected."
        assert bool(utterance[1]) is True
        # Denormalised onto the row so the read model can label the line
        # without joining the event log on every transcript open.
        assert utterance[3] == "mcp"
        # A text correction says nothing about who assigned the speaker.
        assert utterance[4] is None
        events = (
            await session.execute(
                text(
                    "SELECT event_type, source, actor_user_id "
                    "FROM transcript_utterance_events WHERE id > 3 ORDER BY id"
                )
            )
        ).all()
    assert [event[1] for event in events] == ["mcp"] * len(events)
    assert {event[2] for event in events} == {test_user.id}


async def seed_calendar_event(
    session_maker, *, event_id: int, user_id: int, title: str
) -> None:
    """One connection, one source, one event for the given user."""
    from backend.models.calendar import (
        CalendarConnection,
        CalendarEvent,
        CalendarSource,
    )

    async with session_maker() as session:
        connection = CalendarConnection(
            id=event_id * 10,
            user_id=user_id,
            provider="google",
            provider_account_id=f"acct-{user_id}-{event_id}",
            sync_status="idle",
        )
        session.add(connection)
        await session.flush()
        source = CalendarSource(
            id=event_id * 10,
            connection_id=connection.id,
            provider_calendar_id=f"cal-{event_id}",
            name="Work",
            is_selected=True,
        )
        session.add(source)
        await session.flush()
        session.add(
            CalendarEvent(
                id=event_id,
                calendar_id=source.id,
                provider_event_id=f"evt-{event_id}",
                title=title,
                starts_at=datetime(2026, 8, 5, 10, 0, 0),
                ends_at=datetime(2026, 8, 5, 11, 0, 0),
            )
        )
        await session.commit()


@pytest.mark.anyio
async def test_calendar_event_tools_scope_to_owner(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    await seed_bare_recording(
        session_maker,
        recording_id=1,
        public_id="rec-1",
        user_id=test_user.id,
        state="active",
    )
    await seed_calendar_event(
        session_maker, event_id=1, user_id=test_user.id, title="Planning sync"
    )
    await seed_calendar_event(
        session_maker, event_id=2, user_id=999, title="Someone else's standup"
    )

    events = await list_calendar_events()
    assert [event["id"] for event in events] == [1]
    assert events[0]["title"] == "Planning sync"

    linked = await link_calendar_event("rec-1", 1)
    assert linked["linked"] is True
    async with session_maker() as session:
        stored = await session.execute(
            text("SELECT calendar_event_id FROM recordings WHERE id = 1")
        )
        assert stored.scalar() == 1

    # Another user's event id must be invisible, not linkable.
    with pytest.raises(ToolError, match="^Calendar event not found$"):
        await link_calendar_event("rec-1", 2)

    unlinked = await link_calendar_event("rec-1")
    assert unlinked["linked"] is False


@pytest.mark.anyio
async def test_searchable_recording_ids_scopes_to_owner(
    session_maker, test_user: User, mcp_context
):
    """The search widening subquery never leaves the caller's own,
    non-deleted recordings."""
    from backend.services.context_search import searchable_recording_ids

    await seed_bare_recording(
        session_maker,
        recording_id=1,
        public_id="rec-own",
        user_id=test_user.id,
        state="active",
    )
    await seed_bare_recording(
        session_maker,
        recording_id=2,
        public_id="rec-foreign",
        user_id=999,
        state="active",
    )
    await seed_bare_recording(
        session_maker,
        recording_id=3,
        public_id="rec-binned",
        user_id=test_user.id,
        state="deleted",
    )

    async with session_maker() as session:
        result = await session.execute(searchable_recording_ids(test_user))
        assert result.scalars().all() == [1]


@pytest.mark.anyio
async def test_search_context_resolves_speakers_and_provenance(
    session_maker, test_user: User, mcp_context, monkeypatch
):
    """The tool shapes chunk hits into provenance-carrying results and
    resolves diarization labels to display names."""
    import backend.core.task_dispatch as task_dispatch_module
    import backend.services.context_search as context_search_module
    from backend.models.context_chunk import ContextChunk

    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    await seed_recording_with_speakers(session_maker, user_id=test_user.id)

    class _FakeEmbeddingTask:
        def get(self, timeout=None):
            return [[0.0] * 512]

    async def fake_dispatch(name, args=None, **kwargs):
        assert name == "backend.worker.tasks.get_text_embedding_task"
        return _FakeEmbeddingTask()

    transcript_chunk = ContextChunk(
        recording_id=1,
        content=(
            "SPEAKER_00: we agreed to ship the context layer in Q3.\n"
            "UNKNOWN: The literal UNKNOWN: stays in the spoken text."
        ),
        meta={"source": "transcript", "start": 61.0, "end": 74.5},
    )
    document_chunk = ContextChunk(
        recording_id=1,
        document_id=5,
        content="UNKNOWN: Q3 roadmap: context layer, evaluation harness.",
        meta={"document_title": "Roadmap", "page_number": 2, "page_title": "Q3"},
    )
    notes_chunk = ContextChunk(
        recording_id=1,
        content="**Key Decisions** DEC-001 ship the context layer in Q3.",
        meta={"source": "notes"},
    )

    async def fake_search(db, **kwargs):
        assert kwargs["user"].id == test_user.id
        return [
            (transcript_chunk, 0.12),
            (document_chunk, 0.31),
            (notes_chunk, 0.35),
        ]

    monkeypatch.setattr(task_dispatch_module, "dispatch_task", fake_dispatch)
    monkeypatch.setattr(context_search_module, "search_context_chunks", fake_search)

    result = await search_context("what did we agree about the context layer?")

    first, second, third = result["results"]
    assert first["source"] == "transcript"
    assert first["content"].startswith("Dana: we agreed")
    assert (
        "\nUnidentified speaker: The literal UNKNOWN: stays in the spoken text."
        in first["content"]
    )
    assert first["start"] == 61.0
    assert first["recording_id"] == "11111111-2222-3333-4444-555555555555"
    assert first["distance"] == 0.12
    assert second["source"] == "document"
    assert (
        second["content"] == "UNKNOWN: Q3 roadmap: context layer, evaluation harness."
    )
    assert second["document_title"] == "Roadmap"
    assert second["page_number"] == 2
    # Notes chunks are labelled honestly, never passed off as transcript
    # prose, and carry no fabricated timestamp provenance.
    assert third["source"] == "notes"
    assert "start" not in third
    assert "document_title" not in third


@pytest.mark.anyio
async def test_rename_expected_name_guard(session_maker, test_user: User, mcp_context):
    """The optional compare-and-swap refuses a rename when the name moved
    under the caller, instead of clobbering it."""
    bind_mcp_identity(test_user)
    await seed_bare_recording(
        session_maker,
        recording_id=1,
        public_id="rec-1",
        user_id=test_user.id,
        state="active",
    )

    with pytest.raises(ToolError) as exc_info:
        await rename_recording("rec-1", "New name", expected_name="Stale name")
    assert "conflict" in str(exc_info.value).lower()

    renamed = await rename_recording("rec-1", "New name", expected_name="Recording 1")
    assert renamed["name"] == "New name"


@pytest.mark.anyio
async def test_lifecycle_payloads_are_self_verifying(
    session_maker, test_user: User, mcp_context
):
    """Archive and restore echo updated_at and the transcript cursor, so
    the write response alone proves no transcript disturbance."""
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_canonical_transcript(session_maker)

    archived = await archive_recording(public_id)
    assert archived["is_archived"] is True
    assert archived["updated_at"]
    assert archived["transcript_revision"] == 3

    restored = await restore_recording(public_id)
    assert restored["is_archived"] is False
    assert restored["transcript_revision"] == 3


@pytest.mark.anyio
async def test_list_recordings_match_field_hint(
    session_maker, test_user: User, mcp_context
):
    """With a query, each result carries the best-effort match_field hint;
    without one, the key is absent."""
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_recording_tag(
        session_maker,
        tag_id=1,
        recording_id=1,
        name="Dealflow",
        user_id=test_user.id,
    )
    async with session_maker() as session:
        await session.execute(
            text(
                "INSERT INTO transcripts (id, created_at, updated_at, recording_id, "
                "text, segments, notes_status, transcript_status) VALUES "
                "(1, :ts, :ts, 1, 'we reviewed the quarterly figures', '[]', "
                "'completed', 'completed')"
            ),
            {"ts": TEST_TIMESTAMP},
        )
        # The endpoint's search matches RecordingSpeaker.name; the compact
        # payload prefers local_name, so set both to the same value.
        await session.execute(
            text("UPDATE recording_speakers SET name = 'Guest' WHERE id = 2")
        )
        await session.commit()

    by_query = {}
    for query in ("Weekly", "Dealflow", "Guest", "quarterly", " weekly\t sync\n"):
        results = await list_recordings(query=query)
        assert [r["id"] for r in results] == [public_id], query
        by_query[query] = results[0]["match_field"]

    assert by_query == {
        "Weekly": "name",  # "Weekly sync" title
        "Dealflow": "tag",
        "Guest": "speaker",  # display name carries the searched value
        "quarterly": "content",  # only the transcript text contains it
        # The search collapses whitespace runs, and the hint tests that term.
        " weekly\t sync\n": "name",
    }

    unqueried = await list_recordings()
    assert "match_field" not in unqueried[0]
    # A blank query searches nothing, so there is nothing to hint at.
    blank = await list_recordings(query="  \t ")
    assert "match_field" not in blank[0]


@pytest.mark.anyio
async def test_list_recordings_deduplicates_speaker_names(
    session_maker, test_user: User, mcp_context
):
    """Two diarised labels resolved to the same person appear once in the
    compact speaker list."""
    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    async with session_maker() as session:
        await session.execute(
            text(
                "INSERT INTO recording_speakers (id, created_at, updated_at, "
                "public_id, recording_id, global_speaker_id, diarization_label) "
                "VALUES (4, :ts, :ts, 'rs-4', 1, 11, 'SPEAKER_03')"
            ),
            {"ts": TEST_TIMESTAMP},
        )
        await session.commit()

    recordings = await list_recordings()

    assert recordings[0]["speakers"] == ["Dana", "Guest"]


@pytest.mark.anyio
async def test_unlock_utterance_clears_locks_and_keeps_audit_trail(
    session_maker, test_user: User, mcp_context, no_meeting_edge_dispatch
):
    """After a correction locks an utterance, unlock_utterance releases
    both manual locks without touching content, and the clearing is its
    own mcp-attributed event."""
    from backend.mcp_server.tools_manage import unlock_utterance

    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_canonical_transcript(session_maker)

    corrected = await correct_utterance_text(public_id, "u-1", "Hello, corrected.")

    result = await unlock_utterance(public_id, "u-1")
    assert result["unlocked"] is True
    assert result["revision"] > corrected["revision"]

    async with session_maker() as session:
        row = (
            await session.execute(
                text(
                    "SELECT text, manual_text_locked, manual_speaker_locked "
                    "FROM transcript_utterances WHERE public_id = 'u-1'"
                )
            )
        ).one()
        assert row[0] == "Hello, corrected."  # content untouched
        assert bool(row[1]) is False
        assert bool(row[2]) is False
        event = (
            await session.execute(
                text(
                    "SELECT event_type, source FROM transcript_utterance_events "
                    "ORDER BY id DESC LIMIT 1"
                )
            )
        ).one()
    assert event[0] == "clear_manual_locks"
    assert event[1] == "mcp"


@pytest.mark.anyio
async def test_unlock_utterance_requires_write_scope(
    session_maker, test_user: User, mcp_context
):
    from backend.mcp_server.tools_manage import unlock_utterance

    bind_mcp_identity(test_user, scopes=frozenset({MCP_READ_SCOPE}))
    with pytest.raises(ToolError):
        await unlock_utterance("any-id", "u-1")


async def seed_analytics_transcript(session_maker, *, recording_id: int = 1) -> None:
    """A transcript whose timings exercise every analytics figure.

    Dana holds the floor for 40s across two turns, Guest for 10s across two,
    and Guest cuts across Dana once. The numbers are chosen so every assertion
    below can be checked by hand from these rows alone.
    """
    async with session_maker() as session:
        session.add(
            Transcript(
                recording_id=recording_id,
                segments=[],
                notes_status="completed",
                transcript_status="completed",
            )
        )
        session.add_all(
            [
                # Dana, 30s.
                TranscriptUtterance(
                    id=1,
                    public_id="a-1",
                    recording_id=recording_id,
                    sort_key="0001",
                    start_ms=0,
                    end_ms=30_000,
                    text="Long opening.",
                    speaker_label="SPEAKER_00",
                    recording_speaker_id=1,
                    state=TranscriptUtteranceState.STABLE,
                    source_kind="final",
                ),
                # Guest cuts in 5s before Dana finishes, for 5s.
                TranscriptUtterance(
                    id=2,
                    public_id="a-2",
                    recording_id=recording_id,
                    sort_key="0002",
                    start_ms=25_000,
                    end_ms=30_000,
                    text="Sorry, quick point.",
                    speaker_label="SPEAKER_01",
                    recording_speaker_id=2,
                    state=TranscriptUtteranceState.STABLE,
                    source_kind="final",
                ),
                # Dana again after a clean gap, 10s.
                TranscriptUtterance(
                    id=3,
                    public_id="a-3",
                    recording_id=recording_id,
                    sort_key="0003",
                    start_ms=40_000,
                    end_ms=50_000,
                    text="As I was saying.",
                    speaker_label="SPEAKER_00",
                    recording_speaker_id=1,
                    state=TranscriptUtteranceState.STABLE,
                    source_kind="final",
                ),
                # Guest replies after a 5s pause, 5s.
                TranscriptUtterance(
                    id=4,
                    public_id="a-4",
                    recording_id=recording_id,
                    sort_key="0004",
                    start_ms=55_000,
                    end_ms=60_000,
                    text="Understood.",
                    speaker_label="SPEAKER_01",
                    recording_speaker_id=2,
                    state=TranscriptUtteranceState.STABLE,
                    source_kind="final",
                ),
                # Superseded rows must not reach any figure.
                TranscriptUtterance(
                    id=5,
                    public_id="a-5",
                    recording_id=recording_id,
                    sort_key="0005",
                    start_ms=0,
                    end_ms=60_000,
                    text="Replaced.",
                    speaker_label="SPEAKER_00",
                    recording_speaker_id=1,
                    state=TranscriptUtteranceState.SUPERSEDED,
                    source_kind="final",
                ),
            ]
        )
        session.add(
            TranscriptUtteranceEvent(
                id=1,
                recording_id=recording_id,
                utterance_id=1,
                event_type="create",
            )
        )
        await session.commit()


@pytest.mark.anyio
async def test_get_meeting_analytics_reports_measured_figures(
    session_maker, test_user: User, mcp_context
):
    """The tool answers "who spoke, for how long, and how did it move"."""
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)

    result = await get_meeting_analytics(public_id)

    by_name = {speaker["name"]: speaker for speaker in result["speakers"]}
    assert set(by_name) == {"Dana", "Guest"}

    # Dana: 30s + 10s. Guest: 5s + 5s. Shares are of total speech (50s).
    assert by_name["Dana"]["speaking_seconds"] == 40.0
    assert by_name["Guest"]["speaking_seconds"] == 10.0
    assert by_name["Dana"]["share_of_speech"] == 0.8
    assert by_name["Guest"]["share_of_speech"] == 0.2

    # No interruption counts are reported: transcript-derived interruption
    # figures are zero by construction on real recordings, and per-event
    # attribution from a single audio channel is not defensible. Overlap is
    # reported as its own measured block instead.
    assert "interruptions_made" not in by_name["Guest"]
    assert "interruptions_received" not in by_name["Dana"]
    assert "overlap" in result

    assert by_name["Dana"]["longest_turn_seconds"] == 30.0
    assert by_name["Dana"]["longest_turn_at_seconds"] == 0.0

    # Superseded utterances are excluded: including a-5 would double Dana.
    assert result["utterance_count"] == 4


@pytest.mark.anyio
async def test_get_meeting_analytics_names_speakers_rather_than_ids(
    session_maker, test_user: User, mcp_context
):
    """An assistant must never have to join two collections to read a figure."""
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)

    result = await get_meeting_analytics(public_id)

    transitions = result["conversation"]["transitions"]
    assert transitions
    for transition in transitions:
        assert transition["from_speaker"] in {"Dana", "Guest"}
        assert transition["to_speaker"] in {"Dana", "Guest"}
    for bucket in result["timeline"]:
        assert set(bucket["speaking_seconds"]) <= {"Dana", "Guest"}


@pytest.mark.anyio
async def test_get_meeting_analytics_discloses_unnamed_speakers(
    session_maker, test_user: User, mcp_context
):
    """An unnamed speaker is a caveat the assistant has to be able to relay.

    No person is seeded here, so SPEAKER_00's person link dangles and the
    speaker resolves back to its diarisation label. That is the case that
    proves the flag follows the resolved name rather than the link.
    """
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)

    result = await get_meeting_analytics(public_id)

    codes = {reason["code"] for reason in result["attribution_warnings"]}
    assert "unnamed_speakers" in codes


@pytest.mark.anyio
async def test_get_meeting_analytics_rejects_other_users_recording(
    session_maker, test_user: User, mcp_context
):
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=999)
    await seed_analytics_transcript(session_maker)

    with pytest.raises(ToolError, match="^Recording not found$"):
        await get_meeting_analytics(public_id)


@pytest.mark.anyio
async def test_get_meeting_analytics_explains_a_recording_with_no_transcript(
    session_maker, test_user: User, mcp_context
):
    """Still processing is a normal state, not a tool failure to paper over."""
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)

    with pytest.raises(ToolError, match="no transcript"):
        await get_meeting_analytics(public_id)


@pytest.mark.anyio
async def test_get_meeting_analytics_reports_unmeasured_delivery_as_a_status(
    session_maker, test_user: User, mcp_context
):
    """Not measured must be distinguishable from measured-and-featureless."""
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)

    result = await get_meeting_analytics(public_id)

    assert result["delivery"]["status"] == "pending"
    assert result["delivery"]["speakers"] == {}


@pytest.mark.anyio
async def test_get_meeting_analytics_returns_measured_delivery_by_name(
    session_maker, test_user: User, mcp_context
):
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)

    async with session_maker() as session:
        transcript = (
            await session.execute(
                select(Transcript).where(Transcript.recording_id == 1)
            )
        ).scalar_one()
        transcript.analytics_status = "completed"
        transcript.analytics_payload = {
            "method_version": 1,
            "event_watermark": 1,
            "delivery": {
                "cross_speaker_loudness_comparable": False,
                "speakers": {
                    "rs:1": {
                        "words_per_minute": 168,
                        "median_f0_hz": 112,
                        "pitch_spread_semitones": 3.4,
                        "median_loudness_dbfs": -22.5,
                        "loudness_range_db": 6.1,
                        "pause_count": 12,
                        "median_pause_ms": 620,
                        "analysed_utterances": 40,
                    }
                },
            },
        }
        session.add(transcript)
        await session.commit()

    result = await get_meeting_analytics(public_id)

    delivery = result["delivery"]
    assert delivery["status"] == "completed"
    assert delivery["speakers"]["Dana"]["words_per_minute"] == 168
    assert delivery["speakers"]["Dana"]["pitch_variation_semitones"] == 3.4
    # The caveat has to travel with the figures, not be inferred from them.
    assert delivery["cross_speaker_loudness_comparable"] is False
    assert "rs:1" not in delivery["speakers"]


@pytest.mark.anyio
async def test_get_meeting_analytics_leaves_out_delivery_of_a_speaker_merged_away(
    session_maker, test_user: User, mcp_context
):
    """Figures measured before a merge, for a speaker with no lines now (#1205)."""
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)

    async with session_maker() as session:
        transcript = (
            await session.execute(
                select(Transcript).where(Transcript.recording_id == 1)
            )
        ).scalar_one()
        transcript.analytics_status = "completed"
        transcript.analytics_payload = {
            "method_version": 1,
            "event_watermark": 1,
            "delivery": {
                "speakers": {
                    "rs:1": {"words_per_minute": 150},
                    # SPEAKER_02, merged into SPEAKER_00 after the measurement.
                    "rs:3": {"words_per_minute": 134},
                },
            },
        }
        session.add(transcript)
        await session.commit()

    speakers = (await get_meeting_analytics(public_id))["delivery"]["speakers"]

    assert len(speakers) == 1
    assert [figures["words_per_minute"] for figures in speakers.values()] == [150]
    assert "rs:3" not in speakers


AI_ANALYSIS_BLOCK = {
    "method_version": 1,
    "computed_at": "2026-08-10T09:00:00Z",
    "event_watermark": 1,
    "transcript_truncated": False,
    "analysed_through_ms": 60_000,
    "topics": [
        {
            "title": "Rollout",
            "start_ms": 0,
            "end_ms": 30_000,
            "summary": "How widely to ship.",
            "led_by": "rs:1",
            "contested": False,
            "leadership_basis": "Introduced it.",
        },
        {
            "title": "Timeline",
            "start_ms": 30_000,
            "end_ms": 60_000,
            "summary": "Whether March holds.",
            "led_by": None,
            "contested": True,
            "leadership_basis": None,
        },
    ],
    "sentiment": [
        {
            "speaker_key": "rs:1",
            "tone": "mixed",
            "summary": "Backed it, doubted the date.",
            "citations": [
                {"quote": "Not by March.", "start_ms": 12_000, "speaker_key": "rs:1"}
            ],
        }
    ],
    "questions": [
        {
            "question": "Who owns the migration?",
            "asked_by": "rs:1",
            "asked_at_ms": 20_000,
            "answered_by": None,
            "answered_at_ms": None,
            "answer_summary": None,
        }
    ],
    "decisions": [
        {
            "decision": "Pilot with two customers.",
            "proposed_by": "rs:1",
            "agreed_by": [],
            "objected_by": [],
            "consensus": "assumed",
            "citations": [
                {"quote": "Two first.", "start_ms": 4_000, "speaker_key": "rs:1"}
            ],
        }
    ],
    "excluded": {"uncited_sentiment": 2, "unverifiable_citations": 3},
}


async def _store_ai_analysis(session_maker, status: str = "completed") -> None:
    async with session_maker() as session:
        transcript = (
            await session.execute(
                select(Transcript).where(Transcript.recording_id == 1)
            )
        ).scalar_one()
        transcript.analytics_ai_status = status
        transcript.analytics_payload = {"ai": AI_ANALYSIS_BLOCK}
        session.add(transcript)
        await session.commit()


@pytest.mark.anyio
async def test_get_meeting_analytics_reports_unanalysed_ai_as_a_status(
    session_maker, test_user: User, mcp_context
):
    """Never analysed must not read as a meeting with no decisions."""
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)

    result = await get_meeting_analytics(public_id)

    assert result["ai_analysis"]["status"] == "pending"
    assert result["ai_analysis"]["decisions"] == []


@pytest.mark.anyio
async def test_get_meeting_analytics_returns_ai_analysis_by_name(
    session_maker, test_user: User, mcp_context
):
    from backend.mcp_server.tools_analytics import get_meeting_analytics

    bind_mcp_identity(test_user)
    await seed_person(session_maker, person_id=11, name="Dana", user_id=test_user.id)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)
    await _store_ai_analysis(session_maker)

    analysis = (await get_meeting_analytics(public_id))["ai_analysis"]

    assert analysis["status"] == "completed"
    assert analysis["topics"][0]["led_by"] == "Dana"
    # A topic nobody owned says so rather than naming somebody.
    assert analysis["topics"][1]["led_by"] == "contested"
    assert analysis["sentiment"][0]["speaker"] == "Dana"
    # The evidence has to reach the assistant, not just the app.
    assert analysis["sentiment"][0]["citations"][0]["quote"] == "Not by March."
    assert analysis["sentiment"][0]["citations"][0]["at_seconds"] == 12.0
    assert analysis["questions"][0]["answered_by"] is None
    # Silence is not agreement, and the wire format has to keep saying so.
    assert analysis["decisions"][0]["consensus"] == "assumed"
    assert analysis["decisions"][0]["agreed_by"] == []
    # What was discarded travels with the result, so a thin answer is
    # distinguishable from a quiet meeting.
    assert analysis["excluded"]["uncited_sentiment"] == 2
    assert "rs:1" not in str(analysis["topics"])


@pytest.mark.anyio
async def test_analyse_meeting_requires_the_write_scope(
    session_maker, test_user: User, mcp_context
):
    """A grant issued before this tool existed is told to reconnect rather than
    failing opaquely."""
    from backend.mcp_server.tools_analytics import analyse_meeting

    bind_mcp_identity(test_user, scopes=frozenset({MCP_READ_SCOPE}))
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)

    with pytest.raises(ToolError, match="read-only"):
        await analyse_meeting(public_id)


@pytest.mark.anyio
async def test_analyse_meeting_queues_the_analysis(
    session_maker, test_user: User, mcp_context, stub_celery_dispatch
):
    from backend.mcp_server.tools_analytics import analyse_meeting

    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)

    result = await analyse_meeting(public_id)

    assert result["ai_status"] == "generating"
    assert any(
        call[0] == "backend.worker.tasks.compute_meeting_analysis_task"
        for call in stub_celery_dispatch
    )


@pytest.mark.anyio
async def test_analyse_meeting_refuses_a_run_already_in_flight(
    session_maker, test_user: User, mcp_context, stub_celery_dispatch
):
    """A second call would spend the user's quota twice for one answer."""
    from backend.mcp_server.tools_analytics import analyse_meeting

    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_analytics_transcript(session_maker)
    await _store_ai_analysis(session_maker, status="generating")

    with pytest.raises(ToolError, match="already being analysed"):
        await analyse_meeting(public_id)


@pytest.mark.anyio
async def test_get_transcript_utterances_names_a_live_label_as_the_panel_does(
    session_maker, test_user: User, mcp_context
):
    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_canonical_transcript(session_maker)
    async with session_maker() as session:
        await session.execute(
            text(
                "UPDATE transcript_utterances SET speaker_label = 'LIVE_PROVISIONAL_4', "
                "recording_speaker_id = NULL WHERE public_id = 'u-2'"
            )
        )
        await session.commit()

    result = await get_transcript_utterances(public_id)

    speakers = {u["id"]: u["speaker"] for u in result["utterances"]}
    assert speakers == {"u-1": "SPEAKER_00", "u-2": "Speaker 4"}


@pytest.mark.anyio
async def test_both_transcript_tools_show_the_name_a_live_label_was_given(
    session_maker, test_user: User, mcp_context
):
    from backend.mcp_server.server import get_transcript

    bind_mcp_identity(test_user)
    public_id = await seed_recording_with_speakers(session_maker, user_id=test_user.id)
    await seed_canonical_transcript(session_maker)
    async with session_maker() as session:
        await session.execute(
            text(
                "UPDATE transcript_utterances SET speaker_label = 'LIVE_PROVISIONAL_4', "
                "recording_speaker_id = NULL WHERE public_id = 'u-2'"
            )
        )
        # As naming the live speaker during capture records it.
        await session.execute(
            text(
                "INSERT INTO speaker_name_events (created_at, updated_at, public_id, "
                "recording_id, kind, name, source, authority, surface, "
                "anchor_start_ms, anchor_end_ms, anchor_label) VALUES (:now, :now, "
                "'ev-live', 1, 'name', 'Alex', 'user', 40, 'live', 1500, 3000, "
                "'LIVE_PROVISIONAL_4')"
            ),
            {"now": TEST_TIMESTAMP},
        )
        await session.commit()

    utterances = await get_transcript_utterances(public_id)
    transcript = await get_transcript(public_id)

    speakers = {u["id"]: u["speaker"] for u in utterances["utterances"]}
    assert speakers == {"u-1": "SPEAKER_00", "u-2": "Alex"}
    # No raw live label reaches the assistant, in the names map or anywhere.
    assert "LIVE_PROVISIONAL" not in json.dumps(utterances, default=str)
    assert "Alex:" in transcript["transcript"]
    assert "Speaker 4" not in transcript["transcript"]


async def _share_with(
    session_maker, recording_id: int, user_id: int, level: str
) -> None:
    from backend.models.recording_share import RecordingShare

    async with session_maker() as session:
        session.add(
            RecordingShare(recording_id=recording_id, user_id=user_id, level=level)
        )
        await session.commit()


async def _another_user(session_maker, username: str) -> User:
    async with session_maker() as session:
        user = User(
            username=username, hashed_password="hashed", role="user", is_active=True
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


@pytest.mark.anyio
async def test_mcp_tools_reach_meetings_shared_with_the_user(
    session_maker, test_user: User, mcp_context
):
    """An assistant gets the user's access: shared meetings are listed and
    readable, an edit share can be changed, a view share cannot, and a
    stranger's meeting stays not found."""
    bind_mcp_identity(test_user)
    owner = await _another_user(session_maker, "bob")
    for recording_id, public_id in (
        (1, "rec-view"),
        (2, "rec-edit"),
        (3, "rec-stranger"),
    ):
        await seed_bare_recording(
            session_maker,
            recording_id=recording_id,
            public_id=public_id,
            user_id=owner.id,
            state="active",
        )
    await _share_with(session_maker, 1, test_user.id, "view")
    await _share_with(session_maker, 2, test_user.id, "edit")

    listed = {r["id"]: r for r in await list_recordings()}
    assert set(listed) == {"rec-view", "rec-edit"}
    assert listed["rec-view"]["access"] == "view"
    assert listed["rec-edit"]["access"] == "edit"
    assert listed["rec-edit"]["owner"] == "bob"

    assert (await get_meeting_notes("rec-view"))["name"] == "Recording 1"
    with pytest.raises(ToolError, match="view only"):
        await rename_recording("rec-view", "Renamed")
    renamed = await rename_recording("rec-edit", "Renamed by an editor")
    assert renamed["name"] == "Renamed by an editor"
    with pytest.raises(ToolError, match="Recording not found"):
        await get_meeting_notes("rec-stranger")
