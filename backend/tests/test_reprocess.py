"""Tests for the reprocess endpoint and per-reprocess engine override."""

from __future__ import annotations

from pathlib import Path

import pytest

# Here, not on first use: torch loads once per process, and a test below swaps
# modules in and out of sys.modules around the code that would import it.
import torch  # noqa: F401
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.deps import get_current_user, get_db
from backend.tests.shared_app import shared_api_app
from backend.tests.sqlite_schemas import (
    SPEAKER_NAME_EVENTS_SCHEMA,
    TIMELINE_NOTES_SCHEMA,
)

RECORDINGS_SCHEMA = """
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
    meeting_uid VARCHAR(36) NOT NULL,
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
"""

TRANSCRIPTS_SCHEMA = """
CREATE TABLE transcripts (
    change_sequence BIGINT NOT NULL DEFAULT 0,
    settling_state JSON,
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL UNIQUE,
    text TEXT,
    segments JSON,
    language_detection JSON,
    notes TEXT,
    meeting_edge_focus TEXT,
    meeting_edge_payload JSON,
    meeting_edge_status VARCHAR(32) NOT NULL DEFAULT 'idle',
    meeting_edge_error_message TEXT,
    meeting_edge_source_signature TEXT,
    speaker_name_suggestions JSON,
    notes_template_id INTEGER,
    notes_template_sections TEXT,
    notes_status VARCHAR(32) NOT NULL,
    notes_progress VARCHAR(255),
    notes_run_id CHAR(32),
    notes_stale_documents BOOLEAN DEFAULT 0,
    notes_stale_background BOOLEAN NOT NULL DEFAULT 0,
    transcript_status VARCHAR(32) NOT NULL,
    error_message TEXT,
    analytics_payload JSON,
    analytics_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    analytics_ai_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    analytics_ai_error_message TEXT,
    analytics_error_message TEXT
)
"""

CHAT_MESSAGES_SCHEMA = """
CREATE TABLE chat_messages (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL,
    user_id INTEGER,
    role VARCHAR(32) NOT NULL,
    content TEXT,
    notes_proposal JSON
)
"""

CONTEXT_CHUNKS_SCHEMA = """
CREATE TABLE context_chunks (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL,
    document_id INTEGER,
    document_page_id INTEGER,
    content TEXT,
    embedding JSON,
    meta JSON,
    embedding_version INTEGER
)
"""

RECORDING_SPEAKERS_SCHEMA = """
CREATE TABLE recording_speakers (
    embedding_version INTEGER,
    embedding_speech_seconds FLOAT,
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    global_speaker_id INTEGER,
    diarization_label VARCHAR(255),
    local_name VARCHAR(255),
    name VARCHAR(255),
    snippet_start FLOAT,
    snippet_end FLOAT,
    voice_snippet_path VARCHAR(1024),
    embedding JSON,
    color VARCHAR(32),
    merged_into_id INTEGER,
    speaker_status VARCHAR(32) NOT NULL,
    is_background BOOLEAN NOT NULL DEFAULT 0,
    background_edit_source VARCHAR(32),
    speaker_kind VARCHAR(32) NOT NULL,
    processing_run_id INTEGER,
    last_speaker_correction_event_id INTEGER,
    last_diarization_window_result_id INTEGER,
    first_seen_ms INTEGER,
    last_seen_ms INTEGER,
    identity_confidence FLOAT,
    identity_locked BOOLEAN NOT NULL,
    name_last_edit_source VARCHAR(32),
    name_source VARCHAR(16)
)
"""

RECORDING_AUDIO_CHUNKS_SCHEMA = """
CREATE TABLE recording_audio_chunks (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36),
    recording_id INTEGER NOT NULL,
    sequence_no INTEGER NOT NULL,
    source_kind VARCHAR(64) NOT NULL,
    absolute_start_ms INTEGER NOT NULL,
    absolute_end_ms INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    sample_rate_hz INTEGER NOT NULL,
    channel_count INTEGER NOT NULL,
    byte_size INTEGER NOT NULL,
    sha256 VARCHAR(128) NOT NULL,
    storage_path TEXT NOT NULL,
    upload_status VARCHAR(32),
    idempotency_key VARCHAR(255),
    received_at DATETIME,
    cleanup_eligible_at DATETIME
)
"""

RECORDING_AUDIO_WINDOW_MANIFESTS_SCHEMA = """
CREATE TABLE recording_audio_window_manifests (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36),
    recording_id INTEGER NOT NULL,
    window_index INTEGER NOT NULL,
    source_kind VARCHAR(64) NOT NULL,
    target_window_ms INTEGER NOT NULL,
    hop_ms INTEGER NOT NULL,
    window_start_ms INTEGER NOT NULL,
    window_end_ms INTEGER NOT NULL,
    chunk_start_sequence INTEGER NOT NULL,
    chunk_end_sequence INTEGER NOT NULL,
    status VARCHAR(32) NOT NULL,
    asr_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    asr_processing_run_id INTEGER,
    asr_last_error TEXT,
    diarization_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    diarization_processing_run_id INTEGER,
    diarization_config_hash VARCHAR(255),
    diarization_window_result_id INTEGER,
    diarization_last_error TEXT,
    is_partial BOOLEAN NOT NULL,
    is_sealed BOOLEAN NOT NULL,
    processing_run_id INTEGER,
    last_error TEXT,
    UNIQUE(recording_id, window_index)
)
"""

GLOBAL_SPEAKERS_SCHEMA = """
CREATE TABLE global_speakers (
    embedding_version INTEGER,
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    user_id INTEGER,
    name VARCHAR(255),
    embedding JSON,
    is_voiceprint_locked BOOLEAN NOT NULL DEFAULT 0,
    color VARCHAR(32),
    title VARCHAR(255),
    company VARCHAR(255),
    email VARCHAR(255),
    phone_number VARCHAR(255),
    notes TEXT,
    description TEXT
)
"""

PROCESSING_RUNS_SCHEMA = """
CREATE TABLE processing_runs (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    parent_run_id INTEGER,
    run_kind VARCHAR(32) NOT NULL,
    trigger_source VARCHAR(32) NOT NULL,
    requested_by_user_id INTEGER,
    status VARCHAR(32) NOT NULL,
    config_hash VARCHAR(255),
    transcription_backend VARCHAR(255),
    diarization_backend VARCHAR(255),
    model_metadata JSON,
    span_start_ms INTEGER,
    span_end_ms INTEGER,
    reused_live_asr BOOLEAN NOT NULL,
    idempotency_key VARCHAR(255),
    metrics JSON,
    error_summary TEXT,
    started_at DATETIME,
    completed_at DATETIME
)
"""

DIARIZATION_WINDOW_RESULTS_SCHEMA = """
CREATE TABLE diarization_window_results (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    processing_run_id INTEGER,
    window_index INTEGER NOT NULL,
    window_start_ms INTEGER NOT NULL,
    window_end_ms INTEGER NOT NULL,
    chunk_start_sequence INTEGER,
    chunk_end_sequence INTEGER,
    model_name VARCHAR(255),
    model_version VARCHAR(255),
    device VARCHAR(255),
    config_hash VARCHAR(255),
    status VARCHAR(32) NOT NULL,
    raw_payload JSON
)
"""

TRANSCRIPT_UTTERANCES_SCHEMA = """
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
"""

TRANSCRIPT_UTTERANCE_EVENTS_SCHEMA = """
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
"""

RECORDING_SPEAKER_ALIASES_SCHEMA = """
CREATE TABLE recording_speaker_aliases (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_speaker_id INTEGER NOT NULL,
    alias_type VARCHAR(32) NOT NULL,
    alias_value VARCHAR(255) NOT NULL,
    source_run_id INTEGER,
    active BOOLEAN NOT NULL,
    valid_from_ms INTEGER,
    valid_to_ms INTEGER,
    confidence FLOAT
)
"""

SPEAKER_CORRECTION_EVENTS_SCHEMA = """
CREATE TABLE speaker_correction_events (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    actor_user_id INTEGER,
    utterance_id INTEGER,
    source_recording_speaker_id INTEGER,
    target_recording_speaker_id INTEGER,
    target_global_speaker_id INTEGER,
    event_type VARCHAR(64) NOT NULL,
    scope VARCHAR(64) NOT NULL,
    effective_from_ms INTEGER,
    payload JSON
)
"""


def build_test_user(user_id: int = 1, username: str = "alice"):
    from datetime import datetime
    from types import SimpleNamespace

    return SimpleNamespace(
        id=user_id,
        username=username,
        force_password_change=False,
        is_superuser=False,
        # Accepted the terms of use, so an import may start (#1004).
        legal_accepted_at=datetime(2026, 11, 1),
    )


@pytest.fixture
async def test_session_maker() -> sessionmaker:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as connection:
        await connection.execute(text(RECORDINGS_SCHEMA))
        await connection.execute(text(TRANSCRIPTS_SCHEMA))
        await connection.execute(text(CHAT_MESSAGES_SCHEMA))
        await connection.execute(text(CONTEXT_CHUNKS_SCHEMA))
        await connection.execute(text(GLOBAL_SPEAKERS_SCHEMA))
        await connection.execute(text(RECORDING_SPEAKERS_SCHEMA))
        await connection.execute(text(RECORDING_AUDIO_CHUNKS_SCHEMA))
        await connection.execute(text(RECORDING_AUDIO_WINDOW_MANIFESTS_SCHEMA))
        await connection.execute(text(PROCESSING_RUNS_SCHEMA))
        await connection.execute(text(DIARIZATION_WINDOW_RESULTS_SCHEMA))
        await connection.execute(text(TRANSCRIPT_UTTERANCES_SCHEMA))
        await connection.execute(text(TRANSCRIPT_UTTERANCE_EVENTS_SCHEMA))
        await connection.execute(text(RECORDING_SPEAKER_ALIASES_SCHEMA))
        await connection.execute(text(SPEAKER_CORRECTION_EVENTS_SCHEMA))
        await connection.execute(text(SPEAKER_NAME_EVENTS_SCHEMA))
        await connection.execute(text(TIMELINE_NOTES_SCHEMA))

    try:
        yield session_maker
    finally:
        await engine.dispose()


@pytest.fixture
async def api_app() -> FastAPI:
    app = shared_api_app()
    return app


@pytest.fixture
async def client(api_app: FastAPI, test_session_maker: sessionmaker) -> AsyncClient:
    async def override_get_db():
        async with test_session_maker() as session:
            yield session

    api_app.dependency_overrides[get_db] = override_get_db
    api_app.dependency_overrides[get_current_user] = lambda: build_test_user()

    transport = ASGITransport(app=api_app)
    async with AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as async_client:
        yield async_client

    api_app.dependency_overrides.clear()


async def _insert_recording(
    session_maker: sessionmaker,
    *,
    recording_id: int = 201,
    public_id: str = "reprocess-rec-public-id",
    user_id: int = 1,
    status: str = "PROCESSED",
    client_status: str | None = None,
    pipeline_generation: str = "unified",
) -> None:
    """Insert a single recording row into the test DB."""
    async with session_maker() as session:
        await session.execute(
            text(
                """
                INSERT INTO recordings (
                    id, created_at, updated_at, name, public_id, meeting_uid,
                    audio_path, status, client_status, upload_progress,
                    processing_progress, pipeline_generation, is_archived,
                    is_deleted, user_id
                ) VALUES (
                    :id, :now, :now, :name, :public_id, :meeting_uid,
                    :audio_path, :status, :client_status, 0, 100,
                    :pipeline_generation, 0, 0, :user_id
                )
                """
            ),
            {
                "id": recording_id,
                "now": "2026-05-16 00:00:00",
                "name": "Processed meeting",
                "public_id": public_id,
                "meeting_uid": f"meeting-uid-{recording_id}",
                "audio_path": "/tmp/recording.wav",
                "status": status,
                "client_status": client_status,
                "pipeline_generation": pipeline_generation,
                "user_id": user_id,
            },
        )
        await session.commit()


def _patch_delay(
    monkeypatch, task: str = "backend.worker.tasks.process_recording_task"
):
    """Patch celery_app.send_task; return the captured calls of ``task``."""
    from backend.api.v1.endpoints import recordings as recordings_module

    calls: list = []

    class _FakeTask:
        id = "fake-task-id"

    def fake_send_task(name, args=None, kwargs=None, **other_kwargs):
        if name == task:
            calls.append((tuple(args or []), kwargs or {}))
        return _FakeTask()

    monkeypatch.setattr(recordings_module.celery_app, "send_task", fake_send_task)
    return calls


# Import routes queue this in place of processing; it queues processing itself.
_KEEP_AUDIO_TASK = "backend.worker.tasks.keep_imported_audio_task"


# --- endpoint tests ---------------------------------------------------------


@pytest.mark.anyio
async def test_reprocess_processed_recording_queues_with_override(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    """POST /reprocess on a PROCESSED recording queues it with an engine override."""
    await _insert_recording(test_session_maker, recording_id=201)
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/reprocess-rec-public-id/reprocess",
        json={"transcription_backend": "parakeet"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "QUEUED"
    assert len(calls) == 1
    assert calls[0][0] == (201, True, {"transcription_backend": "parakeet"})


@pytest.mark.anyio
async def test_discard_cannot_delete_a_finished_meeting_being_reprocessed(
    client: AsyncClient,
    api_app: FastAPI,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    """Issue #833: a reprocess queues a finished meeting, and Discard used to
    delete it outright, retained transcript and all."""
    from backend.api.deps import get_current_recording_client_user
    from backend.models.recording import Recording, RecordingStatus

    await _insert_recording(
        test_session_maker, recording_id=208, public_id="rec-208", status="PROCESSING"
    )
    # The pipeline's last write, through the ORM as every writer's is.
    async with test_session_maker() as session:
        recording = await session.get(Recording, 208)
        recording.status = RecordingStatus.PROCESSED
        await session.commit()
    _patch_delay(monkeypatch)
    api_app.dependency_overrides[get_current_recording_client_user] = lambda: (
        build_test_user()
    )

    queued = await client.post(
        "/api/v1/recordings/rec-208/reprocess",
        json={"transcription_backend": "whisper"},
    )
    assert queued.status_code == 200
    assert queued.json()["status"] == "QUEUED"
    assert queued.json()["discardable"] is False

    response = await client.post("/api/v1/recordings/rec-208/discard")

    assert response.status_code == 409
    async with test_session_maker() as session:
        status = (
            await session.execute(text("SELECT status FROM recordings WHERE id = 208"))
        ).scalar_one()
    assert status == "QUEUED"


@pytest.mark.anyio
async def test_reprocess_invalid_backend_rejected(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    """An unknown transcription_backend is rejected with 400."""
    await _insert_recording(test_session_maker, recording_id=202, public_id="rec-202")
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-202/reprocess",
        json={"transcription_backend": "foobar"},
    )

    assert response.status_code == 400
    assert calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["UPLOADING", "QUEUED", "PROCESSING"])
async def test_reprocess_in_progress_recording_rejected(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    status: str,
) -> None:
    """Reprocessing a recording that is already in progress is rejected with 400."""
    await _insert_recording(
        test_session_maker,
        recording_id=203,
        public_id="rec-203",
        status=status,
    )
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-203/reprocess",
        json={"transcription_backend": "whisper"},
    )

    assert response.status_code == 400
    assert calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("client_status", ["PAUSED", None])
async def test_reprocess_refuses_a_paused_capture(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    client_status: str | None,
) -> None:
    """Issue #851: a paused capture was requeued, ending it before its segments
    were joined into audio. A capture paused before captures recorded a client
    status has none."""
    await _insert_recording(
        test_session_maker,
        recording_id=209,
        public_id="rec-209",
        status="PAUSED",
        client_status=client_status,
    )
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-209/reprocess",
        json={"transcription_backend": "whisper"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "This recording is paused, not finished. Stop it before reprocessing."
    )
    assert calls == []
    async with test_session_maker() as session:
        row = (
            await session.execute(
                text("SELECT status, client_status FROM recordings WHERE id = 209")
            )
        ).one()
    assert tuple(row) == ("PAUSED", client_status)


@pytest.mark.anyio
async def test_reprocess_other_users_recording_rejected(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    """Reprocessing a recording owned by another user is rejected (404)."""
    await _insert_recording(
        test_session_maker,
        recording_id=204,
        public_id="rec-204",
        user_id=999,
    )
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-204/reprocess",
        json={"transcription_backend": "whisper"},
    )

    assert response.status_code == 404
    assert calls == []


@pytest.mark.anyio
async def test_reprocess_optional_model_keys_only_when_provided(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    """whisper_model_size / parakeet_model land in the override only when provided."""
    await _insert_recording(test_session_maker, recording_id=205, public_id="rec-205")
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-205/reprocess",
        json={
            "transcription_backend": "whisper",
            "whisper_model_size": "large",
        },
    )

    assert response.status_code == 200
    assert len(calls) == 1
    override = calls[0][0][2]
    assert override == {
        "transcription_backend": "whisper",
        "whisper_model_size": "large",
    }
    assert "parakeet_model" not in override


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("whisper_model_size", "large-v9"),
        ("whisper_model_size", "models/whisper/custom.pt"),
        ("parakeet_model", "parakeet-other"),
        ("parakeet_model", "/models/parakeet"),
    ],
)
async def test_reprocess_rejects_a_model_it_does_not_know(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    key: str,
    value: str,
) -> None:
    """Only the model ids the install offers are accepted, with 400 otherwise."""
    await _insert_recording(test_session_maker, recording_id=206, public_id="rec-206")
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-206/reprocess",
        json={"transcription_backend": "whisper", key: value},
    )

    assert response.status_code == 400
    assert key in response.json()["detail"]
    assert calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("backend", "key", "value"),
    [
        ("whisper", "whisper_model_size", "turbo"),
        ("parakeet", "parakeet_model", "parakeet-tdt-0.6b-v3"),
    ],
)
async def test_reprocess_accepts_each_engines_model(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    backend: str,
    key: str,
    value: str,
) -> None:
    await _insert_recording(test_session_maker, recording_id=208, public_id="rec-208")
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-208/reprocess",
        json={"transcription_backend": backend, key: value},
    )

    assert response.status_code == 200
    assert calls[0][0][2] == {"transcription_backend": backend, key: value}


@pytest.mark.anyio
async def test_reprocess_refuses_canary_like_any_unknown_engine(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    """Canary was removed (#1210). A request still naming it, from an older
    page or an MCP client, is refused, and a Canary model sent beside another
    engine is ignored."""
    await _insert_recording(test_session_maker, recording_id=209, public_id="rec-209")
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-209/reprocess",
        json={"transcription_backend": "canary", "canary_model": "nemo-canary-1b-v2"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Unknown transcription backend: canary"
    assert calls == []

    response = await client.post(
        "/api/v1/recordings/rec-209/reprocess",
        json={"transcription_backend": "parakeet", "canary_model": "nemo-canary-1b-v2"},
    )

    assert response.status_code == 200
    assert calls[0][0][2] == {"transcription_backend": "parakeet"}


@pytest.mark.anyio
async def test_reprocess_promotes_legacy_recording_to_unified(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    await _insert_recording(
        test_session_maker,
        recording_id=207,
        public_id="rec-207",
        pipeline_generation="legacy_backfilled",
    )
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-207/reprocess",
        json={"transcription_backend": "whisper"},
    )

    assert response.status_code == 200
    assert len(calls) == 1

    async with test_session_maker() as session:
        generation = (
            await session.execute(
                text("SELECT pipeline_generation FROM recordings WHERE id = 207")
            )
        ).scalar_one()

    assert generation == "unified"


# --- the recording's language (#671) ----------------------------------------


async def _set_language(session_maker, recording_id: int, language: str | None):
    async with session_maker() as session:
        await session.execute(
            text("UPDATE recordings SET transcription_language = :lang WHERE id = :id"),
            {"lang": language, "id": recording_id},
        )
        await session.commit()


async def _language(session_maker, recording_id: int) -> str | None:
    async with session_maker() as session:
        return (
            await session.execute(
                text("SELECT transcription_language FROM recordings WHERE id = :id"),
                {"id": recording_id},
            )
        ).scalar_one()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({}, "de"),  # absent keeps the recording's language
        ({"transcription_language": None}, None),  # null: the owner's setting
        ({"transcription_language": "FR"}, "fr"),  # a listed code sets it
        ({"transcription_language": "auto"}, "auto"),
    ],
)
async def test_reprocess_sets_the_recordings_language_in_three_states(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    body: dict,
    expected: str | None,
) -> None:
    await _insert_recording(test_session_maker, recording_id=210, public_id="rec-210")
    await _set_language(test_session_maker, 210, "de")
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-210/reprocess",
        json={"transcription_backend": "whisper", **body},
    )

    assert response.status_code == 200
    assert response.json()["transcription_language"] == expected
    assert await _language(test_session_maker, 210) == expected
    # Stored on the recording, not sent as an engine override, so later runs
    # keep it.
    assert calls[0][0][2] == {"transcription_backend": "whisper"}


@pytest.mark.anyio
async def test_reprocess_refuses_an_unlisted_language(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    await _insert_recording(test_session_maker, recording_id=211, public_id="rec-211")
    await _set_language(test_session_maker, 211, "de")
    calls = _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-211/reprocess",
        json={"transcription_backend": "whisper", "transcription_language": "he"},
    )

    assert response.status_code == 422
    assert calls == []
    assert await _language(test_session_maker, 211) == "de"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"name": "Renamed"}, "de"),  # a rename leaves the language alone
        ({"transcription_language": None}, None),
        ({"transcription_language": "en"}, "en"),
    ],
)
async def test_patch_sets_the_recordings_language(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    body: dict,
    expected: str | None,
) -> None:
    await _insert_recording(test_session_maker, recording_id=212, public_id="rec-212")
    await _set_language(test_session_maker, 212, "de")

    response = await client.patch("/api/v1/recordings/rec-212", json=body)

    assert response.status_code == 200
    assert response.json()["transcription_language"] == expected
    assert await _language(test_session_maker, 212) == expected


@pytest.mark.anyio
async def test_patch_refuses_an_unlisted_language(
    client: AsyncClient,
    test_session_maker: sessionmaker,
) -> None:
    await _insert_recording(test_session_maker, recording_id=213, public_id="rec-213")

    response = await client.patch(
        "/api/v1/recordings/rec-213", json={"transcription_language": "he"}
    )

    assert response.status_code == 422
    assert await _language(test_session_maker, 213) is None


# --- task unit test ---------------------------------------------------------


def _transcription_config(
    monkeypatch,
    engine_override: dict | None,
    *,
    recording_language: str | None = None,
    owner_language: str = "auto",
) -> dict:
    """The config transcribe_audio sees when process_recording_task runs with
    ``engine_override``, for a recording and owner with these languages."""
    from types import SimpleNamespace
    from typing import Any

    from sqlmodel import select

    from backend.models.recording import RecordingStatus
    from backend.models.transcript import Transcript
    from backend.worker import tasks as tasks_module

    captured: dict = {}

    # Stop the pipeline right after the transcription stage by raising from a
    # later mocked call; we only need to observe what transcribe_audio saw.
    class _StopPipeline(BaseException):
        pass

    def fake_transcribe_audio(path, config=None):
        captured["config"] = dict(config or {})
        raise _StopPipeline()

    base_config = {
        "transcription_backend": "whisper",
        "whisper_model_size": "base",
        "enable_vad": False,
        "enable_diarization": False,
        "transcription_language": owner_language,
    }

    class _FakeLlmConfig:
        merged_config = dict(base_config)
        provider = "openai"

    monkeypatch.setattr(
        tasks_module, "resolve_llm_config", lambda *a, **k: _FakeLlmConfig()
    )

    class _FakeRecording:
        id = 301
        status = RecordingStatus.PROCESSED
        user_id = None
        audio_path = "/tmp/recording.wav"
        proxy_path = None
        duration_seconds = 60.0
        processing_started_at = None
        processing_completed_at = None
        processing_progress = 0
        processing_step = ""
        transcription_language = recording_language

    class _FakeSession:
        def __init__(self) -> None:
            self._provenance_query_seen: bool = False

        def get(self, model, recording_id):
            return _FakeRecording()

        def add(self, obj):
            pass

        def commit(self):
            pass

        def refresh(self, obj):
            pass

        def exec(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
            # This recording has no settled provenance. Preserve the stop
            # sentinel for every query after the task's initial contract check.
            provenance_query = select(Transcript).where(Transcript.recording_id == 301)
            if not self._provenance_query_seen and statement.compare(provenance_query):
                self._provenance_query_seen = True
                return SimpleNamespace(first=lambda: None)
            raise _StopPipeline()

        def close(self):
            pass

    monkeypatch.setattr(tasks_module.pipeline, "_release_pipeline_vram", lambda: None)
    # Its query comes before transcription, where this session stops the task.
    monkeypatch.setattr(
        tasks_module.pipeline, "queue_waiting_captures", lambda *a: None
    )

    fake_session = _FakeSession()

    # Patch the heavy processing imports the task pulls in lazily.
    import sys
    import types

    def _install(module_name: str, **attrs):
        mod = types.ModuleType(module_name)
        for name, value in attrs.items():
            setattr(mod, name, value)
        monkeypatch.setitem(sys.modules, module_name, mod)

    def _ok_preprocess(path):
        return "/tmp/recording_vad.wav"

    _install(
        "backend.processing.vad",
        mute_non_speech_segments=lambda *a, **k: (True, 10.0),
    )
    _install(
        "backend.processing.audio_preprocessing",
        preprocess_audio_for_vad=_ok_preprocess,
        validate_audio_file=lambda *a, **k: None,
        cleanup_temp_file=lambda *a, **k: None,
        repair_audio_file=lambda *a, **k: None,
    )
    _install("backend.processing.transcribe", transcribe_audio=fake_transcribe_audio)
    _install("backend.processing.diarize", diarize_audio=lambda *a, **k: None)
    _install(
        "backend.processing.embedding_core",
        extract_embeddings=lambda *a, **k: None,
        EMBEDDING_METHOD_VERSION=2,
    )
    _install(
        "backend.processing.embedding",
        cosine_similarity=lambda *a, **k: 0.0,
        merge_embeddings=lambda *a, **k: None,
        find_matching_global_speaker=lambda *a, **k: None,
        embedding_version_of=lambda *a, **k: 2,
        AUTO_UPDATE_THRESHOLD=0.8,
        IDENTIFICATION_THRESHOLD=0.75,
        MARGIN_OF_VICTORY=0.05,
        rank_global_speakers=lambda *a, **k: [],
    )
    _install(
        "backend.utils.transcript_utils",
        combine_transcription_diarization=lambda *a, **k: [],
        consolidate_diarized_transcript=lambda *a, **k: [],
    )
    _install(
        "backend.utils.audio",
        get_audio_duration=lambda *a, **k: 60.0,
        convert_to_mp3=lambda *a, **k: None,
        convert_to_proxy_mp3=lambda *a, **k: None,
    )
    _install("backend.processing.llm_services", get_llm_backend=lambda *a, **k: None)

    monkeypatch.setattr("os.path.exists", lambda path: True)

    # process_recording_task is a bound Celery task: task.run carries `self`
    # implicitly. Inject the fake DB session and stub the progress callback.
    task = tasks_module.process_recording_task
    monkeypatch.setattr(task, "_session", fake_session, raising=False)
    monkeypatch.setattr(task, "update_state", lambda *a, **k: None, raising=False)

    with pytest.raises(_StopPipeline):
        task.run(301, False, engine_override)

    return captured["config"]


def test_process_recording_task_applies_engine_override(monkeypatch):
    """process_recording_task merges engine_override into merged_config before
    the transcription stage, so the engine keys reach transcribe_audio."""
    config = _transcription_config(
        monkeypatch,
        {"transcription_backend": "parakeet", "parakeet_model": "parakeet-tdt-0.6b-v3"},
    )

    assert config["transcription_backend"] == "parakeet"
    assert config["parakeet_model"] == "parakeet-tdt-0.6b-v3"


def test_process_recording_task_ignores_unknown_engine_override_entries(monkeypatch):
    """An override's unknown model ids and keys are left out of the config; its
    known entries still apply."""
    config = _transcription_config(
        monkeypatch,
        {
            "transcription_backend": "parakeet",
            "parakeet_model": "/models/parakeet",
            "whisper_model_size": "models/whisper/custom.pt",
            "processing_device": "cuda",
        },
    )

    assert config["transcription_backend"] == "parakeet"
    assert "parakeet_model" not in config
    assert config["whisper_model_size"] == "base"
    assert "processing_device" not in config


@pytest.mark.parametrize(
    ("recording_language", "expected"), [("fr", "fr"), ("auto", "auto"), (None, "de")]
)
def test_final_asr_gets_the_recordings_language_over_the_owners(
    monkeypatch, recording_language, expected
):
    config = _transcription_config(
        monkeypatch,
        None,
        recording_language=recording_language,
        owner_language="de",
    )

    assert config["transcription_language"] == expected


def test_process_recording_task_rolls_back_before_persisting_error_state(monkeypatch):
    from backend.models.recording import RecordingStatus
    from backend.worker import tasks as tasks_module

    base_config = {
        "transcription_backend": "whisper",
        "whisper_model_size": "base",
        "enable_vad": False,
        "enable_diarization": False,
    }

    class _FakeLlmConfig:
        merged_config = dict(base_config)
        provider = "openai"

    monkeypatch.setattr(
        tasks_module, "resolve_llm_config", lambda *a, **k: _FakeLlmConfig()
    )

    class _FakeTranscript:
        def __init__(self):
            self.recording_id = 601
            self.text = ""
            self.segments = []
            self.transcript_status = "pending"
            self.error_message = None
            self.notes_status = "pending"

    class _ExecResult:
        def first(self):
            return None

        def all(self):
            return []

    class _FakeRecording:
        id = 601
        status = RecordingStatus.PROCESSED
        user_id = None
        audio_path = "/tmp/recording.wav"
        proxy_path = None
        duration_seconds = 60.0
        processing_started_at = None
        processing_completed_at = None
        processing_progress = 0
        processing_step = ""

    class _FakeSession:
        def __init__(self):
            self.recording = _FakeRecording()
            self.rollback_called = False
            self.needs_rollback = False
            self.transcript = _FakeTranscript()

        def get(self, model, recording_id):
            return self.recording

        def add(self, obj):
            pass

        def commit(self):
            if self.needs_rollback and not self.rollback_called:
                raise RuntimeError("session still needs rollback")

        def rollback(self):
            self.rollback_called = True
            self.needs_rollback = False

        def refresh(self, obj):
            pass

        def flush(self):
            pass

        def exec(self, *a, **k):
            return _ExecResult()

        def close(self):
            pass

    monkeypatch.setattr(
        tasks_module.config_manager, "get", lambda key, default=None: default
    )
    monkeypatch.setattr(tasks_module.pipeline, "_release_pipeline_vram", lambda: None)

    fake_session = _FakeSession()

    import sys
    import types

    def _install(module_name: str, **attrs):
        mod = types.ModuleType(module_name)
        for name, value in attrs.items():
            setattr(mod, name, value)
        monkeypatch.setitem(sys.modules, module_name, mod)

    _install(
        "backend.processing.vad",
        mute_non_speech_segments=lambda *a, **k: (True, 10.0),
    )
    _install(
        "backend.processing.audio_preprocessing",
        preprocess_audio_for_vad=lambda path: "/tmp/recording_vad.wav",
        validate_audio_file=lambda *a, **k: None,
        cleanup_temp_file=lambda *a, **k: None,
        repair_audio_file=lambda *a, **k: None,
    )
    _install(
        "backend.processing.transcribe",
        transcribe_audio=lambda *a, **k: {
            "text": "hello world",
            "segments": [{"start": 0.0, "end": 1.0, "text": "hello world"}],
        },
        release_model_cache=lambda: None,
    )
    _install(
        "backend.processing.diarize",
        diarize_audio=lambda *a, **k: None,
        release_pipeline_cache=lambda: None,
    )
    _install(
        "backend.processing.embedding_core",
        extract_embeddings=lambda *a, **k: {},
        EMBEDDING_METHOD_VERSION=2,
    )
    _install(
        "backend.processing.embedding",
        cosine_similarity=lambda *a, **k: 0.0,
        merge_embeddings=lambda *a, **k: None,
        find_matching_global_speaker=lambda *a, **k: (None, 0.0),
        embedding_version_of=lambda *a, **k: 2,
        AUTO_UPDATE_THRESHOLD=0.8,
        IDENTIFICATION_THRESHOLD=0.75,
        MARGIN_OF_VICTORY=0.05,
        rank_global_speakers=lambda *a, **k: [],
    )
    _install(
        "backend.utils.transcript_utils",
        combine_transcription_diarization=lambda *a, **k: [],
        consolidate_diarized_transcript=lambda *a, **k: [
            {
                "start": 0.0,
                "end": 1.0,
                "speaker": "UNKNOWN",
                "text": "hello world",
                "segment_source": "finalize",
            }
        ],
    )
    _install(
        "backend.utils.audio",
        get_audio_duration=lambda *a, **k: 60.0,
        convert_to_mp3=lambda *a, **k: None,
        convert_to_proxy_mp3=lambda *a, **k: None,
    )
    _install("backend.processing.llm_services", get_llm_backend=lambda *a, **k: None)
    _install("backend.processing.text_embedding", release_embedding_model=lambda: None)

    monkeypatch.setattr("os.path.exists", lambda path: True)
    monkeypatch.setattr(
        tasks_module, "_run_automatic_meeting_intelligence_stage", lambda *a, **k: None
    )
    monkeypatch.setattr(
        tasks_module,
        "mark_recording_audio_chunks_ready_for_cleanup",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(tasks_module, "auto_link_recording", lambda *a, **k: None)
    monkeypatch.setattr(tasks_module, "update_recording_status", lambda *a, **k: None)
    monkeypatch.setattr(tasks_module, "build_recording_speaker_map", lambda *a, **k: {})
    monkeypatch.setattr(
        tasks_module, "get_speakers_eligible_for_llm_renaming", lambda *a, **k: []
    )
    monkeypatch.setattr(
        tasks_module,
        "_build_automatic_meeting_intelligence_transcript",
        lambda *a, **k: "",
    )

    def _explode_finalize(session, *args, **kwargs):
        session.needs_rollback = True
        raise RuntimeError("finalize exploded")

    monkeypatch.setattr(
        tasks_module, "finalize_utterances_from_segments", _explode_finalize
    )

    task = tasks_module.process_recording_task
    monkeypatch.setattr(task, "_session", fake_session, raising=False)
    monkeypatch.setattr(task, "update_state", lambda *a, **k: None, raising=False)

    result = task.run(601, False, None)

    assert result is None
    assert fake_session.rollback_called is True
    assert fake_session.recording.status == RecordingStatus.ERROR
    assert fake_session.recording.processing_step == "System Error: finalize exploded"


def test_collect_ordered_final_speaker_labels_keeps_unknown_unresolved():
    from backend.worker import tasks as tasks_module

    labels = tasks_module._collect_ordered_final_speaker_labels(
        [
            {"speaker": "UNKNOWN", "overlapping_speakers": ["LIVE_01"]},
            {"speaker": "LIVE_02", "overlapping_speakers": ["UNKNOWN", "LIVE_01"]},
            {"speaker": "", "overlapping_speakers": []},
        ]
    )

    assert labels == ["LIVE_01", "LIVE_02"]


@pytest.mark.anyio
async def test_import_audio_bootstraps_durable_import_chunk_and_window(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    tmp_path: Path,
) -> None:
    from backend.api.v1.endpoints import recordings as recordings_module
    from backend.utils import recording_audio_sync as sync_module

    calls = _patch_delay(monkeypatch, _KEEP_AUDIO_TASK)
    monkeypatch.setattr(recordings_module, "get_audio_duration", lambda *a, **k: 12.0)
    monkeypatch.setattr(sync_module, "get_audio_duration", lambda *a, **k: 12.0)
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path))

    response = await client.post(
        "/api/v1/recordings/import",
        files={"file": ("import.wav", b"RIFF....fakewavdata", "audio/wav")},
    )

    assert response.status_code == 200
    assert len(calls) == 1

    async with test_session_maker() as session:
        chunk_rows = (
            await session.execute(
                text(
                    "SELECT sequence_no, source_kind, absolute_start_ms, absolute_end_ms, storage_path FROM recording_audio_chunks"
                )
            )
        ).all()
        manifest_rows = (
            await session.execute(
                text(
                    "SELECT source_kind, window_start_ms, window_end_ms, chunk_start_sequence, chunk_end_sequence FROM recording_audio_window_manifests"
                )
            )
        ).all()

    assert len(chunk_rows) == 1
    assert chunk_rows[0][0] == 0
    assert chunk_rows[0][1] == "import"
    assert chunk_rows[0][2] == 0
    assert chunk_rows[0][3] == 12000
    assert Path(chunk_rows[0][4]).exists()
    assert manifest_rows == [("import", 0, 12000, 0, 0)]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("query", "expected"), [("&transcription_language=fr", "fr"), ("", None)]
)
async def test_a_chunked_import_records_its_language(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    tmp_path: Path,
    query: str,
    expected: str | None,
) -> None:
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path))

    response = await client.post(
        f"/api/v1/recordings/import/chunked/init?filename=meeting.wav{query}"
    )

    assert response.status_code == 200
    assert response.json()["transcription_language"] == expected
    async with test_session_maker() as session:
        stored = (
            await session.execute(text("SELECT transcription_language FROM recordings"))
        ).scalar_one()
    assert stored == expected


@pytest.mark.anyio
@pytest.mark.parametrize("chunked", [False, True])
async def test_an_import_in_an_unlisted_language_is_refused_before_saving(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    tmp_path: Path,
    chunked: bool,
) -> None:
    calls = _patch_delay(monkeypatch, _KEEP_AUDIO_TASK)
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path))
    await _insert_recording(test_session_maker, recording_id=214, public_id="rec-214")
    patch = await client.patch(
        "/api/v1/recordings/rec-214", json={"transcription_language": "he"}
    )

    if chunked:
        response = await client.post(
            "/api/v1/recordings/import/chunked/init?filename=a.wav"
            "&transcription_language=he"
        )
    else:
        response = await client.post(
            "/api/v1/recordings/import?transcription_language=he",
            files={"file": ("import.wav", b"RIFF....fakewavdata", "audio/wav")},
        )

    assert response.status_code == 422
    # The same body as PATCH's refusal, bar where the value came from.
    [error] = response.json()["detail"]
    [patch_error] = patch.json()["detail"]
    assert error["loc"] == ["query", "transcription_language"]
    assert {**error, "loc": None} == {**patch_error, "loc": None}
    assert calls == []
    assert not any(tmp_path.rglob("*.wav"))
    async with test_session_maker() as session:
        count = (
            await session.execute(text("SELECT count(*) FROM recordings"))
        ).scalar_one()
    assert count == 1  # only the one PATCH refused to change


@pytest.mark.anyio
async def test_import_low_bitrate_audio_succeeds(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    tmp_path: Path,
) -> None:
    from backend.api.v1.endpoints import recordings as recordings_module
    from backend.utils import recording_audio_sync as sync_module

    calls = _patch_delay(monkeypatch, _KEEP_AUDIO_TASK)
    monkeypatch.setattr(recordings_module, "get_audio_duration", lambda *a, **k: 15.0)
    monkeypatch.setattr(sync_module, "get_audio_duration", lambda *a, **k: 15.0)
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path))

    # Send a request to import a low-bitrate .mp3 file
    response = await client.post(
        "/api/v1/recordings/import",
        files={"file": ("low_quality.mp3", b"fake-mp3-data", "audio/mp3")},
    )

    assert response.status_code == 200
    assert len(calls) == 1

    async with test_session_maker() as session:
        chunk_rows = (
            await session.execute(
                text(
                    "SELECT sequence_no, source_kind, absolute_start_ms, absolute_end_ms, storage_path FROM recording_audio_chunks"
                )
            )
        ).all()
        manifest_rows = (
            await session.execute(
                text(
                    "SELECT source_kind, window_start_ms, window_end_ms, chunk_start_sequence, chunk_end_sequence FROM recording_audio_window_manifests"
                )
            )
        ).all()

    assert len(chunk_rows) == 1
    assert chunk_rows[0][1] == "import"
    assert chunk_rows[0][3] == 15000
    assert manifest_rows == [("import", 0, 15000, 0, 0)]


@pytest.mark.anyio
async def test_reprocess_retains_published_pipeline_state_until_success(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    """#749 defers the old destructive reset until a successful replacement."""
    from backend.models.chat import ChatMessage
    from backend.models.context_chunk import ContextChunk
    from backend.models.pipeline import (
        DiarizationWindowResult,
        ProcessingRun,
        ProcessingRunKind,
        ProcessingRunStatus,
        SpeakerCorrectionEvent,
        SpeakerCorrectionEventType,
        SpeakerCorrectionScope,
        TranscriptUtterance,
        TranscriptUtteranceState,
    )
    from backend.models.speaker import RecordingSpeaker
    from backend.models.speaker_name_event import SpeakerNameEvent
    from backend.models.timeline_note import TimelineNote
    from backend.models.transcript import Transcript

    # 1. Setup a processed recording with pipeline metadata
    await _insert_recording(test_session_maker, recording_id=201, public_id="rec-201")

    # 2. Insert ChatMessage, ContextChunk, RecordingSpeaker, ProcessingRun, TranscriptUtterance,
    # SpeakerCorrectionEvent, DiarizationWindowResult
    async with test_session_maker() as session:
        session.add(
            Transcript(
                recording_id=201,
                text="test",
                segments=[],
                transcript_status="completed",
            )
        )
        session.add(
            ChatMessage(recording_id=201, role="user", content="hello", user_id=1)
        )
        session.add(ContextChunk(recording_id=201, text="text"))
        session.add(
            RecordingSpeaker(
                id=2010,
                recording_id=201,
                diarization_label="SPEAKER_00",
                name="Speaker 1",
                speaker_status="active",
            )
        )
        session.add(
            ProcessingRun(
                id=20100,
                recording_id=201,
                run_kind=ProcessingRunKind.FINALIZE,
                status=ProcessingRunStatus.COMPLETED,
                idempotency_key="finalize:key",
            )
        )
        session.add(
            TranscriptUtterance(
                id=201000,
                public_id="utt-1",
                recording_id=201,
                sort_key="a",
                start_ms=0,
                end_ms=1000,
                text="hello",
                state=TranscriptUtteranceState.FINALIZED,
                recording_speaker_id=2010,
            )
        )
        session.add(
            SpeakerCorrectionEvent(
                public_id="corr-1",
                recording_id=201,
                event_type=SpeakerCorrectionEventType.ASSIGN_UTTERANCE,
                scope=SpeakerCorrectionScope.UTTERANCE_ONLY,
            )
        )
        session.add(
            SpeakerNameEvent(
                recording_id=201,
                kind="name",
                name="Alex",
                source="user",
                authority=40,
                anchor_start_ms=0,
                anchor_end_ms=1000,
                recording_speaker_id=2010,
            )
        )
        session.add(
            DiarizationWindowResult(
                id=2010000,
                public_id="diar-1",
                recording_id=201,
                window_start_ms=0,
                window_end_ms=1000,
                status="completed",
            )
        )
        session.add(
            TimelineNote(
                public_id="note-head",
                recording_id=201,
                kind="head",
                body="Agenda first.",
            )
        )
        session.add(
            TimelineNote(
                public_id="note-point",
                recording_id=201,
                kind="point",
                body="Ask about QA.",
                anchor_ms=750,
                revision=3,
            )
        )
        await session.commit()

    # 3. Call reprocess endpoint
    _patch_delay(monkeypatch)

    response = await client.post(
        "/api/v1/recordings/rec-201/reprocess",
        json={"transcription_backend": "whisper"},
    )

    assert response.status_code == 200

    # Previously these were cleared at queue time. A candidate can fail, so the
    # previous publication and its dependent state must survive until cutover.
    assert response.json()["previous_publication_available"] is True
    async with test_session_maker() as session:
        res = await session.execute(
            text("SELECT COUNT(*) FROM chat_messages WHERE recording_id = 201")
        )
        assert res.scalar() == 1

        res = await session.execute(
            text("SELECT COUNT(*) FROM context_chunks WHERE recording_id = 201")
        )
        assert res.scalar() == 1

        res = await session.execute(
            text("SELECT COUNT(*) FROM recording_speakers WHERE recording_id = 201")
        )
        assert res.scalar() == 1

        res = await session.execute(
            text("SELECT COUNT(*) FROM processing_runs WHERE recording_id = 201")
        )
        assert res.scalar() == 1

        res = await session.execute(
            text("SELECT COUNT(*) FROM transcript_utterances WHERE recording_id = 201")
        )
        assert res.scalar() == 1

        res = await session.execute(
            text(
                "SELECT COUNT(*) FROM speaker_correction_events WHERE recording_id = 201"
            )
        )
        assert res.scalar() == 1

        res = await session.execute(
            text(
                "SELECT COUNT(*) FROM diarization_window_results WHERE recording_id = 201"
            )
        )
        assert res.scalar() == 1

        # Names still describe the retained speakers until publication succeeds.
        res = await session.execute(
            text("SELECT COUNT(*) FROM speaker_name_events WHERE recording_id = 201")
        )
        assert res.scalar() == 1

        # The user's notes hang off the recording, not the transcript, so they
        # come through the reset exactly as they were.
        notes = (
            await session.execute(
                text(
                    "SELECT public_id, kind, body, anchor_ms, revision "
                    "FROM timeline_notes WHERE recording_id = 201 ORDER BY id"
                )
            )
        ).all()
        assert notes == [
            ("note-head", "head", "Agenda first.", None, 1),
            ("note-point", "point", "Ask about QA.", 750, 3),
        ]


# --- the transcription endpoint (#1086) ------------------------------------------


def _install_endpoint(monkeypatch, enabled: bool) -> None:
    from backend.utils.config_manager import config_manager
    from backend.utils.transcription_endpoint import (
        ENABLED_KEY,
        MODEL_KEY,
        URL_KEY,
    )

    install = {
        **config_manager.get_all(),
        ENABLED_KEY: enabled,
        URL_KEY: "http://192.0.2.10/v1",
        MODEL_KEY: "whisper-1",
    }
    monkeypatch.setattr(config_manager, "get_all", lambda: dict(install))
    monkeypatch.setattr(config_manager, "reload", lambda *a, **k: None)


@pytest.mark.anyio
async def test_reprocess_refuses_the_endpoint_while_it_is_off(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    await _insert_recording(test_session_maker, recording_id=231, public_id="rec-231")
    calls = _patch_delay(monkeypatch)
    _install_endpoint(monkeypatch, enabled=False)

    response = await client.post(
        "/api/v1/recordings/rec-231/reprocess",
        json={"transcription_backend": "openai_compatible"},
    )

    assert response.status_code == 400
    assert response.json() == {
        "detail": "The transcription endpoint is not turned on for this installation."
    }
    assert calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["openai_compatible", "cloudflare"])
async def test_reprocess_queues_the_endpoint_while_it_is_on(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    provider: str,
) -> None:
    await _insert_recording(test_session_maker, recording_id=232, public_id="rec-232")
    calls = _patch_delay(monkeypatch)
    _install_endpoint(monkeypatch, enabled=True)

    # Any provider's name asks for the endpoint; the saved provider runs it.
    response = await client.post(
        "/api/v1/recordings/rec-232/reprocess",
        json={"transcription_backend": provider},
    )

    assert response.status_code == 200
    assert calls[0][0][2] == {"transcription_backend": provider}
    assert response.json()["processing_step"] == (
        "Queued for reprocessing with the transcription endpoint..."
    )


def test_the_final_pass_goes_to_the_endpoint_while_it_is_on(monkeypatch):
    _install_endpoint(monkeypatch, enabled=True)

    config = _transcription_config(monkeypatch, None)

    assert config["transcription_backend"] == "openai_compatible"
    assert config["transcription_endpoint_url"] == "http://192.0.2.10/v1"
    assert config["transcription_endpoint_model"] == "whisper-1"


def test_a_local_engine_override_wins_over_the_endpoint(monkeypatch):
    _install_endpoint(monkeypatch, enabled=True)

    config = _transcription_config(monkeypatch, {"transcription_backend": "parakeet"})

    assert config["transcription_backend"] == "parakeet"
