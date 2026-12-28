from __future__ import annotations

import io
import time
import wave
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.api import deps
from backend.api.deps import get_db
from backend.tests.shared_app import shared_api_app
from backend.tests.sqlite_schemas import (
    RECORDING_AUDIO_CHUNK_CURSORS_SCHEMA,
    RECORDING_SPEAKERS_SCHEMA,
    TRANSCRIPT_UTTERANCES_SCHEMA,
)

TRUSTED_ORIGIN = "https://nojoin.example.com"
BASE_URL = TRUSTED_ORIGIN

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

RECORDING_AUDIO_CHUNKS_SCHEMA = """
CREATE TABLE recording_audio_chunks (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    sequence_no INTEGER NOT NULL,
    source_kind VARCHAR(32) NOT NULL,
    absolute_start_ms INTEGER NOT NULL,
    absolute_end_ms INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    sample_rate_hz INTEGER NOT NULL,
    channel_count INTEGER NOT NULL,
    byte_size INTEGER NOT NULL,
    sha256 VARCHAR(128) NOT NULL,
    storage_path VARCHAR(1024) NOT NULL,
    upload_status VARCHAR(32) NOT NULL,
    idempotency_key VARCHAR(255),
    received_at DATETIME NOT NULL,
    cleanup_eligible_at DATETIME,
    UNIQUE(recording_id, sequence_no),
    UNIQUE(recording_id, idempotency_key)
)
"""

RECORDING_AUDIO_WINDOW_MANIFESTS_SCHEMA = """
CREATE TABLE recording_audio_window_manifests (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    window_index INTEGER NOT NULL,
    source_kind VARCHAR(32) NOT NULL,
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


def build_test_user() -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        username="alice",
        role="user",
        is_superuser=False,
        force_password_change=False,
        # Accepted the terms of use, so a capture may start (#1004).
        legal_accepted_at=datetime(2026, 11, 1),
        is_active=True,
        token_version=0,
        settings={},
    )


def set_session_cookie(client: AsyncClient) -> None:
    client.cookies.set(
        "access_token",
        "session-token",
        domain="nojoin.example.com",
        path="/",
    )


def make_wav_bytes(
    *, duration_s: float = 0.25, sample_rate: int = 16000, channels: int = 1
) -> bytes:
    frame_count = int(duration_s * sample_rate)
    pcm_frames = b"\x00\x00" * frame_count * channels
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm_frames)
    return buffer.getvalue()


def test_ffmpeg_transcode_preserves_browser_source_channels(monkeypatch, tmp_path):
    from backend.processing import segment_transcode as segment_transcode_module
    from backend.processing.browser_live_audio import (
        BROWSER_LIVE_CHANNEL_COUNT,
        BROWSER_LIVE_SAMPLE_RATE_HZ,
    )

    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(segment_transcode_module.subprocess, "run", fake_run)

    segment_transcode_module._run_ffmpeg_transcode(
        tmp_path / "0.webm",
        tmp_path / "0.wav",
    )

    command = captured["command"]
    assert command[command.index("-ar") + 1] == str(BROWSER_LIVE_SAMPLE_RATE_HZ)
    assert command[command.index("-ac") + 1] == str(BROWSER_LIVE_CHANNEL_COUNT)


def _recording_temp_dir(root: Path, recording_id: int, *, create: bool) -> Path:
    path = root / f"upload-{recording_id}"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def live_dispatches() -> list[tuple[int, int]]:
    return []


@pytest.fixture
def transcode_dispatches() -> list[tuple[int, int]]:
    return []


@pytest.fixture
def pipeline_metrics() -> list[dict[str, object]]:
    return []


@pytest.fixture
def sqlite_urls(tmp_path):
    db_path = tmp_path / "segment-transcode.sqlite3"
    return {
        "async": f"sqlite+aiosqlite:///{db_path}",
        "sync": f"sqlite:///{db_path}",
    }


@pytest.fixture
async def test_session_maker(sqlite_urls) -> sessionmaker:
    engine = create_async_engine(sqlite_urls["async"], future=True)
    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as connection:
        await connection.execute(text(RECORDINGS_SCHEMA))
        await connection.execute(text(TRANSCRIPTS_SCHEMA))
        await connection.execute(text(RECORDING_AUDIO_CHUNKS_SCHEMA))
        await connection.execute(text(RECORDING_AUDIO_WINDOW_MANIFESTS_SCHEMA))
        await connection.execute(text(RECORDING_AUDIO_CHUNK_CURSORS_SCHEMA))
        # Stop stores the copy of the lines, and reads both to do so.
        await connection.execute(text(RECORDING_SPEAKERS_SCHEMA))
        await connection.execute(text(TRANSCRIPT_UTTERANCES_SCHEMA))

    try:
        yield session_maker
    finally:
        await engine.dispose()


@pytest.fixture
def sync_engine(sqlite_urls):
    engine = create_engine(sqlite_urls["sync"], future=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
async def api_app(
    monkeypatch,
    tmp_path,
    test_session_maker: sessionmaker,
    sync_engine,
    live_dispatches,
    transcode_dispatches,
    pipeline_metrics,
) -> FastAPI:
    monkeypatch.setenv("WEB_APP_URL", TRUSTED_ORIGIN)

    async def override_get_db():
        async with test_session_maker() as session:
            yield session

    fake_user = build_test_user()

    async def fake_get_authenticated_token_details(
        db, actual_token, *, allowed_token_types, required_scopes_by_type=None
    ):
        if actual_token == "session-token":
            return fake_user, {
                "sub": fake_user.username,
                "token_type": "session",
                "scopes": ["session:web"],
            }
        raise AssertionError(f"Unexpected token: {actual_token}")

    async def fake_get_authenticated_user_from_token(
        db, actual_token, *, allowed_token_types, required_scopes_by_type=None
    ):
        assert actual_token == "session-token"
        return fake_user

    from backend.api.v1.endpoints import recordings as recordings_module
    from backend.processing import segment_transcode as segment_transcode_module
    from backend.utils import recording_audio_sync, recording_storage

    monkeypatch.setattr(
        deps, "get_authenticated_token_details", fake_get_authenticated_token_details
    )
    monkeypatch.setattr(
        deps,
        "get_authenticated_user_from_token",
        fake_get_authenticated_user_from_token,
    )
    monkeypatch.setattr(recordings_module, "recordings_root_dir", lambda: tmp_path)
    monkeypatch.setattr(
        recordings_module,
        "recording_upload_temp_dir",
        lambda recording_id, create=False: _recording_temp_dir(
            tmp_path, recording_id, create=create
        ),
    )
    monkeypatch.setattr(
        recording_storage,
        "recordings_root_dir",
        lambda create=True: tmp_path,
    )
    monkeypatch.setattr(
        recording_storage,
        "recording_upload_temp_dir",
        lambda recording_id, create=False: _recording_temp_dir(
            tmp_path, recording_id, create=create
        ),
    )
    monkeypatch.setattr(
        recording_audio_sync,
        "recording_upload_temp_dir",
        lambda recording_id, create=False: _recording_temp_dir(
            tmp_path, recording_id, create=create
        ),
    )
    monkeypatch.setattr(
        segment_transcode_module,
        "recording_upload_temp_dir",
        lambda recording_id, create=False: _recording_temp_dir(
            tmp_path, recording_id, create=create
        ),
    )

    def fake_send_task(name, args=None, kwargs=None, **other_kwargs):
        if name == "backend.processing.live_transcribe.transcribe_segment_live_task":
            live_dispatches.append((args[0], args[1]))
        elif name == "backend.processing.segment_transcode.transcode_segment_task":
            transcode_dispatches.append((args[0], args[1]))
        return SimpleNamespace(id="task-1")

    monkeypatch.setattr(recordings_module.celery_app, "send_task", fake_send_task)
    monkeypatch.setattr(
        segment_transcode_module.transcribe_segment_live_task,
        "delay",
        lambda recording_id, sequence: live_dispatches.append((recording_id, sequence)),
    )
    monkeypatch.setattr(
        segment_transcode_module, "get_sync_session", lambda: Session(sync_engine)
    )
    monkeypatch.setattr(
        segment_transcode_module,
        "record_pipeline_metric",
        lambda *, stage, recording_id, payload, log: pipeline_metrics.append(
            {
                "stage": stage,
                "recording_id": recording_id,
                "payload": payload,
            }
        ),
    )

    app = shared_api_app()
    app.dependency_overrides[get_db] = override_get_db
    return app


@pytest.fixture
async def client(api_app: FastAPI) -> AsyncClient:
    async with AsyncClient(
        transport=ASGITransport(app=api_app),
        base_url=BASE_URL,
    ) as async_client:
        yield async_client


async def _lookup_internal_recording_id(
    session_maker: sessionmaker,
    *,
    public_id: str,
) -> int:
    async with session_maker() as session:
        row = (
            await session.execute(
                text("SELECT id FROM recordings WHERE public_id = :public_id"),
                {"public_id": public_id},
            )
        ).one()
    return int(row[0])


async def _chunk_rows_for_recording(
    session_maker: sessionmaker,
    *,
    recording_id: int,
) -> list[tuple[int, str]]:
    async with session_maker() as session:
        rows = await session.execute(
            text(
                "SELECT sequence_no, storage_path FROM recording_audio_chunks WHERE recording_id = :recording_id ORDER BY sequence_no"
            ),
            {"recording_id": recording_id},
        )
        return [
            (int(sequence_no), str(storage_path))
            for sequence_no, storage_path in rows.all()
        ]


async def _chunk_metadata_rows_for_recording(
    session_maker: sessionmaker,
    *,
    recording_id: int,
) -> list[tuple[int, int, int, str]]:
    async with session_maker() as session:
        rows = await session.execute(
            text(
                "SELECT sequence_no, sample_rate_hz, channel_count, storage_path FROM recording_audio_chunks WHERE recording_id = :recording_id ORDER BY sequence_no"
            ),
            {"recording_id": recording_id},
        )
        return [
            (
                int(sequence_no),
                int(sample_rate_hz),
                int(channel_count),
                str(storage_path),
            )
            for sequence_no, sample_rate_hz, channel_count, storage_path in rows.all()
        ]


def test_sync_recording_audio_chunks_upserts_existing_sequence(
    sync_engine, tmp_path
) -> None:
    from backend.utils.recording_audio_sync import (
        sync_recording_audio_chunks_from_directory,
    )
    from backend.utils.time import utc_now

    upload_dir = tmp_path / "upload"
    upload_dir.mkdir(parents=True, exist_ok=True)
    wav_path = upload_dir / "986.wav"
    wav_path.write_bytes(make_wav_bytes(duration_s=3.0, sample_rate=16000, channels=2))

    with sync_engine.begin() as connection:
        connection.execute(text(RECORDINGS_SCHEMA))
        connection.execute(text(RECORDING_AUDIO_CHUNKS_SCHEMA))

    now = utc_now()
    with Session(sync_engine) as session:
        session.execute(
            text(
                """
                INSERT INTO recording_audio_chunks (
                    id, created_at, updated_at, public_id, recording_id, sequence_no,
                    source_kind, absolute_start_ms, absolute_end_ms, duration_ms,
                    sample_rate_hz, channel_count, byte_size, sha256, storage_path,
                    upload_status, idempotency_key, received_at, cleanup_eligible_at
                ) VALUES (
                    1, :created_at, :updated_at, :public_id, :recording_id, :sequence_no,
                    'browser', 0, 1, 1, 1, 1, 1, :sha256, :storage_path,
                    'received', :idempotency_key, :received_at, NULL
                )
                """
            ),
            {
                "created_at": now,
                "updated_at": now,
                "public_id": "existing-chunk-public-id",
                "recording_id": 24,
                "sequence_no": 986,
                "sha256": "stale",
                "storage_path": "data/recordings/temp/24/986-stale.wav",
                "idempotency_key": "browser:986:stale",
                "received_at": now,
            },
        )

        sync_recording_audio_chunks_from_directory(
            session,
            recording_id=24,
            source_kind="browser",
            suffix=".wav",
            temp_dir=upload_dir,
        )
        session.commit()

        row = session.execute(
            text(
                """
                SELECT COUNT(*), storage_path, sample_rate_hz, channel_count, duration_ms
                FROM recording_audio_chunks
                WHERE recording_id = :recording_id AND sequence_no = :sequence_no
                GROUP BY storage_path, sample_rate_hz, channel_count, duration_ms
                """
            ),
            {"recording_id": 24, "sequence_no": 986},
        ).one()

    assert row[0] == 1
    assert row[1] == str(wav_path)
    assert row[2] == 16000
    assert row[3] == 2
    assert row[4] == 3000


def _chunk_received_at_for_recording(
    session: Session,
    *,
    recording_id: int,
) -> list[tuple[int, str]]:
    rows = session.execute(
        text(
            "SELECT sequence_no, received_at FROM recording_audio_chunks "
            "WHERE recording_id = :recording_id ORDER BY sequence_no"
        ),
        {"recording_id": recording_id},
    )
    return [
        (int(sequence_no), str(received_at)) for sequence_no, received_at in rows.all()
    ]


@pytest.mark.anyio
async def test_webm_upload_defers_live_sync_until_transcode_task(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    live_dispatches,
    transcode_dispatches,
    monkeypatch,
    tmp_path,
) -> None:
    from backend.processing.browser_live_audio import (
        BROWSER_LIVE_CHANNEL_COUNT,
        BROWSER_LIVE_SAMPLE_RATE_HZ,
    )

    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Browser meeting"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker,
        public_id=recording_public_id,
    )

    upload_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.webm", b"webm-opus-segment", "audio/webm")},
    )

    assert upload_response.status_code == 200
    assert live_dispatches == []
    assert transcode_dispatches == [(recording_id, 0)]
    assert (
        await _chunk_rows_for_recording(test_session_maker, recording_id=recording_id)
        == []
    )

    upload_dir = _recording_temp_dir(tmp_path, recording_id, create=False)

    from backend.processing import segment_transcode as segment_transcode_module

    wav_path = upload_dir / "0.wav"
    webm_path = upload_dir / "0.webm"

    def ffmpeg(input_path: Path, output_path: Path) -> None:
        output_path.write_bytes(make_wav_bytes(channels=BROWSER_LIVE_CHANNEL_COUNT))
        # The live process looks for chunks by name, so half of one has another.
        assert not list(upload_dir.glob("*.wav"))

    monkeypatch.setattr(segment_transcode_module, "_run_ffmpeg_transcode", ffmpeg)

    result = segment_transcode_module.transcode_segment_task.run(recording_id, 0)

    assert result == {"status": "received", "segment": 0}
    assert wav_path.exists()
    assert webm_path.exists()
    with wave.open(str(wav_path), "rb") as wav_file:
        assert wav_file.getframerate() == BROWSER_LIVE_SAMPLE_RATE_HZ
        assert wav_file.getnchannels() == BROWSER_LIVE_CHANNEL_COUNT
    assert live_dispatches == [(recording_id, 0)]

    chunk_rows = await _chunk_rows_for_recording(
        test_session_maker, recording_id=recording_id
    )
    assert chunk_rows == [(0, str(wav_path))]
    assert await _chunk_metadata_rows_for_recording(
        test_session_maker, recording_id=recording_id
    ) == [(0, BROWSER_LIVE_SAMPLE_RATE_HZ, BROWSER_LIVE_CHANNEL_COUNT, str(wav_path))]


@pytest.mark.anyio
async def test_m4a_upload_defers_live_sync_until_transcode_task(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    live_dispatches,
    transcode_dispatches,
    monkeypatch,
    tmp_path,
) -> None:
    from backend.processing.browser_live_audio import (
        BROWSER_LIVE_CHANNEL_COUNT,
        BROWSER_LIVE_SAMPLE_RATE_HZ,
    )

    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Mobile browser meeting"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker,
        public_id=recording_public_id,
    )

    upload_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.m4a", b"mp4-audio-segment", "audio/mp4")},
    )

    assert upload_response.status_code == 200
    assert live_dispatches == []
    assert transcode_dispatches == [(recording_id, 0)]
    assert (
        await _chunk_rows_for_recording(test_session_maker, recording_id=recording_id)
        == []
    )

    upload_dir = _recording_temp_dir(tmp_path, recording_id, create=False)

    from backend.processing import segment_transcode as segment_transcode_module

    monkeypatch.setattr(
        segment_transcode_module,
        "_run_ffmpeg_transcode",
        lambda input_path, output_path: output_path.write_bytes(
            make_wav_bytes(channels=BROWSER_LIVE_CHANNEL_COUNT)
        ),
    )

    result = segment_transcode_module.transcode_segment_task.run(recording_id, 0)

    wav_path = upload_dir / "0.wav"

    assert result == {"status": "received", "segment": 0}
    assert wav_path.exists()
    assert (upload_dir / "0.m4a").exists()
    with wave.open(str(wav_path), "rb") as wav_file:
        assert wav_file.getframerate() == BROWSER_LIVE_SAMPLE_RATE_HZ
        assert wav_file.getnchannels() == BROWSER_LIVE_CHANNEL_COUNT
    assert live_dispatches == [(recording_id, 0)]

    chunk_rows = await _chunk_rows_for_recording(
        test_session_maker, recording_id=recording_id
    )
    assert chunk_rows == [(0, str(wav_path))]


@pytest.mark.anyio
async def test_finalize_upload_transcodes_pending_browser_segments(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    transcode_dispatches,
    monkeypatch,
    tmp_path,
) -> None:
    from backend.processing.browser_live_audio import BROWSER_LIVE_CHANNEL_COUNT

    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Finalize browser meeting"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker,
        public_id=recording_public_id,
    )

    upload_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.webm", b"webm-opus-segment", "audio/webm")},
    )
    assert upload_response.status_code == 200
    assert transcode_dispatches == [(recording_id, 0)]
    assert (
        await _chunk_rows_for_recording(test_session_maker, recording_id=recording_id)
        == []
    )

    from backend.processing import segment_transcode as segment_transcode_module

    monkeypatch.setattr(
        segment_transcode_module,
        "_run_ffmpeg_transcode",
        lambda input_path, output_path: output_path.write_bytes(
            make_wav_bytes(channels=BROWSER_LIVE_CHANNEL_COUNT)
        ),
    )

    finalize_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/finalize",
        headers={"Origin": TRUSTED_ORIGIN},
    )

    upload_dir = _recording_temp_dir(tmp_path, recording_id, create=False)
    wav_path = upload_dir / "0.wav"

    assert finalize_response.status_code == 200
    assert finalize_response.json()["status"] == "QUEUED"
    assert wav_path.exists()
    assert (upload_dir / "0.webm").exists()
    assert await _chunk_rows_for_recording(
        test_session_maker, recording_id=recording_id
    ) == [(0, str(wav_path))]

    async with test_session_maker() as session:
        recording_row = (
            await session.execute(
                text(
                    "SELECT audio_path, proxy_path FROM recordings WHERE id = :recording_id"
                ),
                {"recording_id": recording_id},
            )
        ).one()

    # The master is joined from the canonical WAVs, not the uploaded WebM.
    assert recording_row[0].endswith(".flac")
    assert Path(recording_row[0]).exists()
    assert finalize_response.json()["duration_seconds"] == pytest.approx(0.25)
    assert recording_row[1] is None


@pytest.mark.anyio
async def test_finalize_upload_transcodes_pending_m4a_segments(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    transcode_dispatches,
    monkeypatch,
    tmp_path,
) -> None:
    from backend.processing.browser_live_audio import BROWSER_LIVE_CHANNEL_COUNT

    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Finalize mobile meeting"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker,
        public_id=recording_public_id,
    )

    upload_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.m4a", b"mp4-audio-segment", "audio/mp4")},
    )
    assert upload_response.status_code == 200
    assert transcode_dispatches == [(recording_id, 0)]

    from backend.processing import segment_transcode as segment_transcode_module

    monkeypatch.setattr(
        segment_transcode_module,
        "_run_ffmpeg_transcode",
        lambda input_path, output_path: output_path.write_bytes(
            make_wav_bytes(channels=BROWSER_LIVE_CHANNEL_COUNT)
        ),
    )

    finalize_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/finalize",
        headers={"Origin": TRUSTED_ORIGIN},
    )

    upload_dir = _recording_temp_dir(tmp_path, recording_id, create=False)
    wav_path = upload_dir / "0.wav"

    assert finalize_response.status_code == 200
    assert wav_path.exists()
    assert (upload_dir / "0.m4a").exists()
    assert await _chunk_rows_for_recording(
        test_session_maker, recording_id=recording_id
    ) == [(0, str(wav_path))]


def test_sync_recording_audio_chunks_recovers_when_competing_session_wins_insert_race(
    sync_engine,
    monkeypatch,
    tmp_path,
) -> None:
    from backend.models.pipeline import RecordingAudioChunk
    from backend.utils.recording_audio_sync import (
        sync_recording_audio_chunks_from_directory,
    )

    upload_dir = tmp_path / "race-upload"
    upload_dir.mkdir(parents=True, exist_ok=True)
    wav_path = upload_dir / "0.wav"
    wav_path.write_bytes(make_wav_bytes(duration_s=0.5))

    with sync_engine.begin() as connection:
        connection.execute(text(RECORDING_AUDIO_CHUNKS_SCHEMA))

    with Session(sync_engine) as schema_session:
        schema_session.execute(
            text(
                "CREATE UNIQUE INDEX uq_chunks_recording_sequence_test "
                "ON recording_audio_chunks (recording_id, sequence_no)"
            )
        )
        schema_session.commit()

    with Session(sync_engine) as session:
        original_flush = session.flush
        competing_inserted = False

        def fake_flush(*args, **kwargs):
            nonlocal competing_inserted

            pending_row = next(
                (
                    obj
                    for obj in session.new
                    if isinstance(obj, RecordingAudioChunk)
                    and int(obj.recording_id) == 101
                    and int(obj.sequence_no) == 0
                ),
                None,
            )
            if pending_row is not None and not competing_inserted:
                competing_inserted = True
                with Session(sync_engine) as competing_session:
                    competing_session.add(
                        RecordingAudioChunk(
                            recording_id=int(pending_row.recording_id),
                            sequence_no=int(pending_row.sequence_no),
                            source_kind=str(pending_row.source_kind),
                            absolute_start_ms=int(pending_row.absolute_start_ms),
                            absolute_end_ms=int(pending_row.absolute_end_ms),
                            duration_ms=int(pending_row.duration_ms),
                            sample_rate_hz=int(pending_row.sample_rate_hz),
                            channel_count=int(pending_row.channel_count),
                            byte_size=int(pending_row.byte_size),
                            sha256=str(pending_row.sha256),
                            storage_path=str(pending_row.storage_path),
                            upload_status=str(pending_row.upload_status),
                            idempotency_key=str(pending_row.idempotency_key),
                            received_at=pending_row.received_at,
                            cleanup_eligible_at=pending_row.cleanup_eligible_at,
                        )
                    )
                    competing_session.commit()
                raise IntegrityError("insert", None, Exception("duplicate key"))

            return original_flush(*args, **kwargs)

        monkeypatch.setattr(session, "flush", fake_flush)

        rows = sync_recording_audio_chunks_from_directory(
            session,
            recording_id=101,
            source_kind="browser",
            suffix=".wav",
            temp_dir=upload_dir,
        )
        session.commit()

        assert [int(row.sequence_no) for row in rows] == [0]
        persisted_rows = session.execute(
            text(
                "SELECT COUNT(*), MIN(sequence_no), MAX(sequence_no) "
                "FROM recording_audio_chunks WHERE recording_id = :recording_id"
            ),
            {"recording_id": 101},
        ).one()
        assert persisted_rows == (1, 0, 0)


def test_sync_recording_audio_chunks_preserves_received_at_on_rescan(
    sync_engine,
    tmp_path,
) -> None:
    from backend.utils.recording_audio_sync import (
        sync_recording_audio_chunks_from_directory,
    )

    upload_dir = tmp_path / "received-at-upload"
    upload_dir.mkdir(parents=True, exist_ok=True)
    wav_path = upload_dir / "0.wav"
    wav_path.write_bytes(make_wav_bytes(duration_s=0.5))

    with sync_engine.begin() as connection:
        connection.execute(text(RECORDING_AUDIO_CHUNKS_SCHEMA))

    with Session(sync_engine) as session:
        sync_recording_audio_chunks_from_directory(
            session,
            recording_id=202,
            source_kind="browser",
            suffix=".wav",
            temp_dir=upload_dir,
        )
        session.commit()
        first_rows = _chunk_received_at_for_recording(session, recording_id=202)

        sync_recording_audio_chunks_from_directory(
            session,
            recording_id=202,
            source_kind="browser",
            suffix=".wav",
            temp_dir=upload_dir,
        )
        session.commit()
        second_rows = _chunk_received_at_for_recording(session, recording_id=202)

    assert first_rows == second_rows == [(0, first_rows[0][1])]


@pytest.mark.anyio
async def test_failed_webm_transcode_quarantines_corrupt_segment_on_finalize(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    live_dispatches,
    pipeline_metrics,
    monkeypatch,
    tmp_path,
) -> None:
    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Broken browser meeting"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker,
        public_id=recording_public_id,
    )

    upload_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.webm", b"corrupted-webm", "audio/webm")},
    )
    assert upload_response.status_code == 200

    from backend.processing import segment_transcode as segment_transcode_module

    monkeypatch.setattr(
        segment_transcode_module,
        "_run_ffmpeg_transcode",
        lambda input_path, output_path: (_ for _ in ()).throw(
            RuntimeError("broken container")
        ),
    )

    result = segment_transcode_module.transcode_segment_task.run(recording_id, 0)
    upload_dir = _recording_temp_dir(tmp_path, recording_id, create=False)
    failure_marker = upload_dir / "0.transcode_failed"

    assert result == {"status": "failed", "segment": 0}
    assert failure_marker.exists()
    assert not (upload_dir / "0.wav").exists()
    assert live_dispatches == []
    assert (
        await _chunk_rows_for_recording(test_session_maker, recording_id=recording_id)
        == []
    )
    assert pipeline_metrics == [
        {
            "stage": "segment_transcode_failed",
            "recording_id": recording_id,
            "payload": {
                "sequence": 0,
                "input_path": str(upload_dir / "0.webm"),
                "output_path": str(upload_dir / "0.wav"),
                "error": "broken container",
            },
        }
    ]

    # The finalize rescue transcode also fails, so the segment is terminally
    # corrupt: it is quarantined and, with no other valid segments, finalize
    # reports a non-retriable 400 instead of the retriable 409.
    finalize_metrics: list[dict[str, object]] = []
    from backend.api.v1.endpoints import recordings as recordings_module

    monkeypatch.setattr(
        recordings_module,
        "record_pipeline_metric",
        lambda *, stage, recording_id, payload, log: finalize_metrics.append(
            {
                "stage": stage,
                "recording_id": recording_id,
                "payload": payload,
            }
        ),
    )

    finalize_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/finalize",
        headers={"Origin": TRUSTED_ORIGIN},
    )

    assert finalize_response.status_code == 400
    assert finalize_response.json()["detail"] == "No valid segments found"
    assert not (upload_dir / "0.webm").exists()
    assert not failure_marker.exists()
    corrupt_path = upload_dir / "0.corrupt"
    assert corrupt_path.exists()
    assert corrupt_path.read_bytes() == b"corrupted-webm"
    assert {
        "stage": "segment_corrupt_skipped",
        "recording_id": recording_id,
        "payload": {
            "sequence": 0,
            "quarantined_path": str(corrupt_path),
            "error": "RuntimeError: broken container",
        },
    } in finalize_metrics


@pytest.mark.anyio
async def test_finalize_skips_corrupt_middle_segment_and_accepts_gap(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    tmp_path,
) -> None:
    from backend.api.v1.endpoints import recordings as recordings_module
    from backend.processing import segment_transcode as segment_transcode_module
    from backend.processing.browser_live_audio import BROWSER_LIVE_CHANNEL_COUNT

    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Gappy browser meeting"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker,
        public_id=recording_public_id,
    )

    for sequence, body in (
        (0, b"webm-ok-0"),
        (1, b"webm-truncated"),
        (2, b"webm-ok-2"),
    ):
        upload_response = await client.post(
            f"/api/v1/recordings/{recording_public_id}/segment",
            params={"sequence": sequence},
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": (f"{sequence}.webm", body, "audio/webm")},
        )
        assert upload_response.status_code == 200

    def fake_ffmpeg_transcode(input_path, output_path):
        if input_path.name.startswith("1."):
            raise RuntimeError("truncated container")
        output_path.write_bytes(make_wav_bytes(channels=BROWSER_LIVE_CHANNEL_COUNT))

    monkeypatch.setattr(
        segment_transcode_module, "_run_ffmpeg_transcode", fake_ffmpeg_transcode
    )

    finalize_metrics: list[dict[str, object]] = []
    monkeypatch.setattr(
        recordings_module,
        "record_pipeline_metric",
        lambda *, stage, recording_id, payload, log: finalize_metrics.append(
            {
                "stage": stage,
                "recording_id": recording_id,
                "payload": payload,
            }
        ),
    )

    finalize_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/finalize",
        headers={"Origin": TRUSTED_ORIGIN},
    )

    upload_dir = _recording_temp_dir(tmp_path, recording_id, create=False)
    corrupt_path = upload_dir / "1.corrupt"

    assert finalize_response.status_code == 200
    assert finalize_response.json()["status"] == "QUEUED"
    assert corrupt_path.exists()
    assert corrupt_path.read_bytes() == b"webm-truncated"
    assert not (upload_dir / "1.webm").exists()
    assert not (upload_dir / "1.transcode_failed").exists()
    assert await _chunk_rows_for_recording(
        test_session_maker, recording_id=recording_id
    ) == [
        (0, str(upload_dir / "0.wav")),
        (2, str(upload_dir / "2.wav")),
    ]
    assert [
        metric
        for metric in finalize_metrics
        if metric["stage"] == "segment_corrupt_skipped"
    ] == [
        {
            "stage": "segment_corrupt_skipped",
            "recording_id": recording_id,
            "payload": {
                "sequence": 1,
                "quarantined_path": str(corrupt_path),
                "error": "",
            },
        }
    ]


@pytest.mark.anyio
async def test_finalize_still_reports_upload_in_progress_for_genuine_sequence_gap(
    client: AsyncClient,
    test_session_maker: sessionmaker,
) -> None:
    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Gap without corruption"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]

    for sequence in (0, 2):
        upload_response = await client.post(
            f"/api/v1/recordings/{recording_public_id}/segment",
            params={"sequence": sequence},
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": (f"{sequence}.wav", make_wav_bytes(), "audio/wav")},
        )
        assert upload_response.status_code == 200

    finalize_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/finalize",
        headers={"Origin": TRUSTED_ORIGIN},
    )

    assert finalize_response.status_code == 409
    assert finalize_response.json()["detail"] == (
        "Recording upload is still in progress; finalize after all segment uploads complete."
    )


@pytest.mark.anyio
async def test_pause_resume_finalize_transcodes_pending_browser_segments_without_sequence_conflict(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    transcode_dispatches,
    monkeypatch,
    tmp_path,
) -> None:
    from backend.processing import segment_transcode as segment_transcode_module
    from backend.processing.browser_live_audio import BROWSER_LIVE_CHANNEL_COUNT

    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Pause resume browser meeting"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker,
        public_id=recording_public_id,
    )

    first_segment = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.webm", b"webm-opus-segment-0", "audio/webm")},
    )
    assert first_segment.status_code == 200

    pause_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/pause",
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert pause_response.status_code == 200
    assert pause_response.json()["last_sequence"] == 0

    resume_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/resume",
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert resume_response.status_code == 200
    assert resume_response.json()["last_sequence"] == 0

    second_segment = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 1},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("1.webm", b"webm-opus-segment-1", "audio/webm")},
    )
    assert second_segment.status_code == 200
    assert transcode_dispatches == [(recording_id, 0), (recording_id, 1)]

    monkeypatch.setattr(
        segment_transcode_module,
        "_run_ffmpeg_transcode",
        lambda input_path, output_path: output_path.write_bytes(
            make_wav_bytes(channels=BROWSER_LIVE_CHANNEL_COUNT)
        ),
    )

    finalize_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/finalize",
        headers={"Origin": TRUSTED_ORIGIN},
    )

    upload_dir = _recording_temp_dir(tmp_path, recording_id, create=False)
    assert finalize_response.status_code == 200
    assert finalize_response.json()["status"] == "QUEUED"
    assert (upload_dir / "0.wav").exists()
    assert (upload_dir / "1.wav").exists()
    assert await _chunk_rows_for_recording(
        test_session_maker, recording_id=recording_id
    ) == [
        (0, str(upload_dir / "0.wav")),
        (1, str(upload_dir / "1.wav")),
    ]


@pytest.mark.anyio
async def test_wav_upload_keeps_existing_fast_path(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    live_dispatches,
    transcode_dispatches,
    tmp_path,
) -> None:
    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "WAV meeting"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker,
        public_id=recording_public_id,
    )

    upload_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.wav", make_wav_bytes(), "audio/wav")},
    )

    assert upload_response.status_code == 200
    assert transcode_dispatches == []
    assert live_dispatches == [(recording_id, 0)]

    upload_dir = _recording_temp_dir(tmp_path, recording_id, create=False)
    assert (upload_dir / "0.wav").exists()

    chunk_rows = await _chunk_rows_for_recording(
        test_session_maker, recording_id=recording_id
    )
    assert chunk_rows == [(0, str(upload_dir / "0.wav"))]


@pytest.mark.anyio
async def test_segment_upload_rejects_mismatched_content_type_and_suffix(
    client: AsyncClient,
    test_session_maker: sessionmaker,
) -> None:
    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Mismatch meeting"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker,
        public_id=recording_public_id,
    )

    upload_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.webm", b"mp4-audio-segment", "audio/mp4")},
    )

    assert upload_response.status_code == 415
    assert (
        await _chunk_rows_for_recording(test_session_maker, recording_id=recording_id)
        == []
    )


def test_transcode_task_registered_with_celery() -> None:
    from backend.celery_app import celery_app

    celery_app.loader.import_default_modules()

    assert (
        "backend.processing.segment_transcode.transcode_segment_task"
        in celery_app.tasks
    )


@pytest.mark.anyio
async def test_finalize_runs_concatenation_off_the_event_loop(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    transcode_dispatches,
    monkeypatch,
    tmp_path,
) -> None:
    """Joining the segments must not stall the API for the length of the recording.

    Reading every segment is blocking I/O and the API serves from one event
    loop, so an inline join freezes every other request while it runs: seconds
    on a two-hour recording, and linear in duration. This asserts both halves
    of the fix, because either alone can pass by accident: the work lands on
    another thread, and the loop keeps running while it does.
    """
    import asyncio
    import threading

    from backend.api.v1.endpoints import recordings as recordings_module
    from backend.processing.browser_live_audio import BROWSER_LIVE_CHANNEL_COUNT

    set_session_cookie(client)

    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Off-loop finalize"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    assert init_response.status_code == 200
    recording_public_id = init_response.json()["id"]

    upload_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.webm", b"webm-opus-segment", "audio/webm")},
    )
    assert upload_response.status_code == 200

    from backend.processing import segment_transcode as segment_transcode_module

    monkeypatch.setattr(
        segment_transcode_module,
        "_run_ffmpeg_transcode",
        lambda input_path, output_path: output_path.write_bytes(
            make_wav_bytes(channels=BROWSER_LIVE_CHANNEL_COUNT)
        ),
    )

    loop_thread = threading.current_thread()
    concat_thread: list[threading.Thread] = []

    def _slow_write_master(paths, destination):
        # Stands in for joining thousands of segments: blocking, and long
        # enough that an event loop stuck behind it could not tick.
        concat_thread.append(threading.current_thread())
        time.sleep(0.3)
        Path(destination).write_bytes(b"joined-browser-master")
        return 1.25

    monkeypatch.setattr(
        recordings_module, "write_browser_master_audio", _slow_write_master
    )

    ticks = 0

    async def _tick() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(_tick())
    try:
        finalize_response = await client.post(
            f"/api/v1/recordings/{recording_public_id}/finalize",
            headers={"Origin": TRUSTED_ORIGIN},
        )
    finally:
        ticker.cancel()

    assert finalize_response.status_code == 200
    assert concat_thread, "concatenation never ran"
    assert concat_thread[0] is not loop_thread, (
        "concatenation ran on the event loop thread"
    )
    assert ticks > 0, "the event loop did not run while concatenating"


@pytest.mark.anyio
@pytest.mark.parametrize("master_builds", [True, False])
async def test_finalize_removes_the_live_speaker_label_state(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    transcode_dispatches,
    monkeypatch,
    tmp_path,
    master_builds: bool,
) -> None:
    """The label state holds speaker centroids and turn embeddings, and nothing
    reads it once the capture ends. A master that cannot be built sets the
    segments aside in ``failed/`` for recovery; the label state does not go too.
    """
    from backend.api.v1.endpoints import recordings as recordings_module
    from backend.processing.browser_live_audio import BROWSER_LIVE_CHANNEL_COUNT
    from backend.processing.live_diarization.files import LIVE_LABEL_FILENAMES
    from backend.utils.browser_capture_audio import BrowserAudioFormatError

    set_session_cookie(client)
    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Labelled live meeting"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker, public_id=recording_public_id
    )
    upload_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.webm", b"webm-opus-segment", "audio/webm")},
    )
    assert upload_response.status_code == 200

    from backend.processing import segment_transcode as segment_transcode_module

    monkeypatch.setattr(
        segment_transcode_module,
        "_run_ffmpeg_transcode",
        lambda input_path, output_path: output_path.write_bytes(
            make_wav_bytes(channels=BROWSER_LIVE_CHANNEL_COUNT)
        ),
    )
    if not master_builds:

        def _unreadable_master(paths, destination):
            raise BrowserAudioFormatError("Segment 0 is not 16 kHz")

        monkeypatch.setattr(
            recordings_module, "write_browser_master_audio", _unreadable_master
        )

    live_dir = _recording_temp_dir(tmp_path, recording_id, create=True) / "live"
    live_dir.mkdir()
    (live_dir / "state.json").write_text("{}")
    for name in LIVE_LABEL_FILENAMES:
        (live_dir / name).write_bytes(b"label state")

    finalize_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/finalize",
        headers={"Origin": TRUSTED_ORIGIN},
    )

    assert finalize_response.status_code == (200 if master_builds else 400)
    if master_builds:
        kept = live_dir
    else:
        (failed_root,) = (tmp_path / "failed").iterdir()
        kept = failed_root / "live"
    assert sorted(path.name for path in kept.iterdir()) == ["state.json"]


@pytest.mark.anyio
@pytest.mark.parametrize("move", ["succeeds", "fails"])
async def test_a_master_that_cannot_be_built_keeps_the_segments(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
    tmp_path,
    move: str,
) -> None:
    """Finalize removes the partial master and keeps the segments its failed
    chunk rows name: in ``failed/`` after the move, or in ``temp/<id>/`` when
    the move raised. Passing the id to the cleanup removed ``temp/<id>/`` too,
    so a failed move lost the only copy of the meeting (#574).
    """
    from backend.api.v1.endpoints import recordings as recordings_module
    from backend.processing.browser_live_audio import BROWSER_LIVE_CHANNEL_COUNT
    from backend.utils.browser_capture_audio import BrowserAudioFormatError

    set_session_cookie(client)
    init_response = await client.post(
        "/api/v1/recordings/init",
        params={"name": "Unbuildable master"},
        headers={"Origin": TRUSTED_ORIGIN},
    )
    recording_public_id = init_response.json()["id"]
    recording_id = await _lookup_internal_recording_id(
        test_session_maker, public_id=recording_public_id
    )
    segment = make_wav_bytes(channels=BROWSER_LIVE_CHANNEL_COUNT)
    upload_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/segment",
        params={"sequence": 0},
        headers={"Origin": TRUSTED_ORIGIN},
        files={"file": ("0.wav", segment, "audio/wav")},
    )
    assert upload_response.status_code == 200

    masters: list[Path] = []

    def _partial_master(paths, destination):
        masters.append(Path(destination))
        Path(destination).write_bytes(b"partial master")
        raise BrowserAudioFormatError("the segments cannot be joined")

    monkeypatch.setattr(
        recordings_module, "write_browser_master_audio", _partial_master
    )
    if move == "fails":

        def _unwritable_failed_dir(recording_id, *, logger):
            raise OSError("failed/ is not writable")

        monkeypatch.setattr(
            recordings_module,
            "move_recording_upload_to_failed",
            _unwritable_failed_dir,
        )

    finalize_response = await client.post(
        f"/api/v1/recordings/{recording_public_id}/finalize",
        headers={"Origin": TRUSTED_ORIGIN},
    )

    assert finalize_response.status_code == 400
    assert len(masters) == 1 and not masters[0].exists()
    temp_dir = _recording_temp_dir(tmp_path, recording_id, create=False)
    if move == "succeeds":
        assert not temp_dir.exists()
        (kept_dir,) = (tmp_path / "failed").iterdir()
    else:
        kept_dir = temp_dir
    assert (kept_dir / "0.wav").read_bytes() == segment
    chunk_rows = await _chunk_rows_for_recording(
        test_session_maker, recording_id=recording_id
    )
    assert chunk_rows == [(0, str(kept_dir / "0.wav"))]
