"""Tests for live transcription config keys and early Transcript creation."""

from __future__ import annotations

import hashlib
import io
import json
import wave
from pathlib import Path

import pytest
from billiard.exceptions import Terminated
from celery.exceptions import SoftTimeLimitExceeded
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.deps import get_current_recording_client_user, get_current_user, get_db
from backend.api.v1.api import api_router
from backend.processing import live_persistence
from backend.processing.live_state import _STATE_FILENAME
from backend.tests.sqlite_schemas import RECORDING_AUDIO_CHUNK_CURSORS_SCHEMA
from backend.utils.config_defaults import DEFAULT_SYSTEM_CONFIG
from backend.utils.config_manager import (
    ConfigManager,
    config_manager,
    get_default_user_settings,
)

validate_config_value = config_manager.validate_config_value


# --- Config key tests -------------------------------------------------------


def test_config_default_live_transcription_keys_present():
    """Live transcription is enabled and uses the shared transcription backend."""
    assert DEFAULT_SYSTEM_CONFIG["enable_live_transcription"] is True
    assert DEFAULT_SYSTEM_CONFIG["transcription_backend"] == "whisper"
    assert DEFAULT_SYSTEM_CONFIG["live_max_segment_s"] == 30.0


def test_live_transcription_keys_survive_reload(tmp_path):
    """Persisted live transcription enablement survives a config_manager reload."""
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "enable_live_transcription": False,
                "transcription_backend": "parakeet",
                "live_max_segment_s": 12.0,
            }
        ),
        encoding="utf-8",
    )

    manager = ConfigManager(config_path=str(config_path))
    assert manager.get("enable_live_transcription") is False
    assert manager.get("transcription_backend") == "parakeet"
    assert manager.get("live_max_segment_s") == 12.0

    manager.reload()
    assert manager.get("enable_live_transcription") is False
    assert manager.get("transcription_backend") == "parakeet"
    assert manager.get("live_max_segment_s") == 12.0


def test_validate_config_value_enable_live_transcription():
    """enable_live_transcription is validated as a boolean."""
    assert validate_config_value("enable_live_transcription", True) is True
    assert validate_config_value("enable_live_transcription", False) is True
    assert validate_config_value("enable_live_transcription", "yes") is False


def test_default_user_settings_enable_meeting_edge_by_default():
    """Meeting Edge defaults to enabled for new users."""
    assert get_default_user_settings()["enable_meeting_edge"] is True
    assert get_default_user_settings()["meeting_edge_context_level"] == 2


def test_validate_config_value_enable_meeting_edge():
    """enable_meeting_edge is validated as a boolean."""
    assert validate_config_value("enable_meeting_edge", True) is True
    assert validate_config_value("enable_meeting_edge", False) is True
    assert validate_config_value("enable_meeting_edge", "no") is False


def test_validate_config_value_meeting_edge_context_level():
    """Meeting Edge context level must be an integer in range."""
    assert validate_config_value("meeting_edge_context_level", 1) is True
    assert validate_config_value("meeting_edge_context_level", 5) is True
    assert validate_config_value("meeting_edge_context_level", 0) is False
    assert validate_config_value("meeting_edge_context_level", 6) is False
    assert validate_config_value("meeting_edge_context_level", True) is False


def test_validate_config_value_live_max_segment_s():
    """live_max_segment_s must be a positive number."""
    assert validate_config_value("live_max_segment_s", 20) is True
    assert validate_config_value("live_max_segment_s", 7.5) is True
    assert validate_config_value("live_max_segment_s", 0) is False
    assert validate_config_value("live_max_segment_s", -1) is False


# --- init endpoint Transcript creation test ---------------------------------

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


def build_test_user(
    user_id: int = 1, username: str = "alice", settings: dict | None = None
):
    from datetime import datetime
    from types import SimpleNamespace

    return SimpleNamespace(
        id=user_id,
        username=username,
        force_password_change=False,
        settings=settings or {},
        is_superuser=False,
        # Accepted the terms of use, so a capture may start (#1004).
        legal_accepted_at=datetime(2026, 11, 1),
    )


def _make_wav_bytes(*, duration_s: float = 0.5, sample_rate: int = 16000) -> bytes:
    frame_count = int(duration_s * sample_rate)
    pcm_frames = b"\x00\x00" * frame_count
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm_frames)
    return buffer.getvalue()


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
        await connection.execute(text(RECORDING_AUDIO_CHUNKS_SCHEMA))
        await connection.execute(text(RECORDING_AUDIO_WINDOW_MANIFESTS_SCHEMA))
        await connection.execute(text(RECORDING_AUDIO_CHUNK_CURSORS_SCHEMA))

    try:
        yield session_maker
    finally:
        await engine.dispose()


@pytest.fixture
async def api_app() -> FastAPI:
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    return app


@pytest.fixture
async def client(
    api_app: FastAPI, test_session_maker: sessionmaker, monkeypatch
) -> AsyncClient:
    async def override_get_db():
        async with test_session_maker() as session:
            yield session

    api_app.dependency_overrides[get_db] = override_get_db
    api_app.dependency_overrides[get_current_recording_client_user] = lambda: (
        build_test_user()
    )
    api_app.dependency_overrides[get_current_user] = lambda: build_test_user()

    transport = ASGITransport(app=api_app)
    async with AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as async_client:
        yield async_client

    api_app.dependency_overrides.clear()


@pytest.mark.anyio
async def test_init_endpoint_creates_processing_transcript(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    tmp_path,
    monkeypatch,
) -> None:
    """POST /recordings/init creates a Transcript row in 'processing' status."""
    from backend.api.v1.endpoints import recordings as recordings_module

    monkeypatch.setattr(recordings_module, "recordings_root_dir", lambda: tmp_path)
    monkeypatch.setattr(
        recordings_module, "recording_upload_temp_dir", lambda *a, **k: tmp_path
    )

    response = await client.post(
        "/api/v1/recordings/init", params={"name": "Live meeting"}
    )

    assert response.status_code == 200

    async with test_session_maker() as session:
        result = await session.execute(
            text("SELECT recording_id, transcript_status FROM transcripts")
        )
        rows = result.all()

    assert len(rows) == 1
    assert rows[0][1] == "processing"


@pytest.mark.anyio
async def test_meeting_edge_focus_endpoint_persists_focus_and_dispatches_refresh(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    """PUT /transcripts/{id}/meeting-edge-focus saves focus text and queues a refresh."""
    from backend.api.v1.endpoints import transcripts as transcripts_module

    dispatched: list[tuple[str, list[int]]] = []

    def fake_send_task(
        task_name: str, args: list[int] | None = None, **_: object
    ) -> None:
        dispatched.append((task_name, list(args or [])))

    monkeypatch.setattr(transcripts_module.celery_app, "send_task", fake_send_task)

    async with test_session_maker() as session:
        await session.execute(
            text(
                """
                INSERT INTO recordings (
                    id, created_at, updated_at, name, public_id, meeting_uid,
                    audio_path, proxy_path, celery_task_id, duration_seconds,
                    file_size_bytes, status, client_status,
                    upload_progress, processing_progress, processing_step,
                    processing_started_at,
                    processing_completed_at, is_archived, is_deleted,
                    user_id, calendar_event_id
                ) VALUES (
                    1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'Live meeting',
                    'rec-public', 'meeting-public', '/tmp/audio.wav', NULL,
                    NULL, 120.0, NULL, 'UPLOADING', 'RECORDING', 0, 0, NULL,
                    NULL, NULL, 0, 0, 1, NULL
                )
                """
            )
        )
        await session.commit()

    response = await client.put(
        "/api/v1/transcripts/rec-public/meeting-edge-focus",
        json={"meeting_edge_focus": "Flag missing owners and timeline risk."},
    )

    assert response.status_code == 200
    assert (
        response.json()["meeting_edge_focus"]
        == "Flag missing owners and timeline risk."
    )
    assert dispatched == [("backend.worker.tasks.refresh_meeting_edge_task", [1])]

    async with test_session_maker() as session:
        result = await session.execute(
            text(
                "SELECT meeting_edge_focus, meeting_edge_status FROM transcripts WHERE recording_id = 1"
            )
        )
        row = result.one()

    assert row[0] == "Flag missing owners and timeline risk."
    assert row[1] == "idle"


@pytest.mark.anyio
async def test_meeting_edge_focus_endpoint_skips_refresh_when_feature_disabled(
    client: AsyncClient,
    api_app: FastAPI,
    test_session_maker: sessionmaker,
    monkeypatch,
) -> None:
    """PUT /transcripts/{id}/meeting-edge-focus saves focus text without queuing refresh when disabled."""
    from backend.api.v1.endpoints import transcripts as transcripts_module

    dispatched: list[tuple[str, list[int]]] = []

    def fake_send_task(
        task_name: str, args: list[int] | None = None, **_: object
    ) -> None:
        dispatched.append((task_name, list(args or [])))

    monkeypatch.setattr(transcripts_module.celery_app, "send_task", fake_send_task)
    api_app.dependency_overrides[get_current_user] = lambda: build_test_user(
        settings={"enable_meeting_edge": False}
    )

    async with test_session_maker() as session:
        await session.execute(
            text(
                """
                INSERT INTO recordings (
                    id, created_at, updated_at, name, public_id, meeting_uid,
                    audio_path, proxy_path, celery_task_id, duration_seconds,
                    file_size_bytes, status, client_status,
                    upload_progress, processing_progress, processing_step,
                    processing_started_at,
                    processing_completed_at, is_archived, is_deleted,
                    user_id, calendar_event_id
                ) VALUES (
                    2, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'Live meeting',
                    'rec-public-disabled', 'meeting-public-disabled', '/tmp/audio.wav', NULL,
                    NULL, 120.0, NULL, 'UPLOADING', 'RECORDING', 0, 0, NULL,
                    NULL, NULL, 0, 0, 1, NULL
                )
                """
            )
        )
        await session.commit()

    response = await client.put(
        "/api/v1/transcripts/rec-public-disabled/meeting-edge-focus",
        json={"meeting_edge_focus": "Keep this saved but do not refresh."},
    )

    assert response.status_code == 200
    assert (
        response.json()["meeting_edge_focus"] == "Keep this saved but do not refresh."
    )
    assert dispatched == []


# --- detect_speech_segments VAD helper tests --------------------------------


def test_detect_speech_segments_normalises_tensor_input(monkeypatch):
    """detect_speech_segments returns clean {start, end} float dicts for a tensor."""
    import torch

    from backend.processing import vad as vad_module

    # Synthetic 16 kHz mono buffer: silence + noise burst + silence (3 seconds).
    sample_rate = 16000
    buffer = torch.zeros(3 * sample_rate)
    buffer[sample_rate : 2 * sample_rate] = torch.randn(sample_rate) * 0.5

    fake_timestamps = [{"start": 1.0, "end": 2.0}]

    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: object()
    )
    monkeypatch.setattr(
        vad_module.silero_vad,
        "get_speech_timestamps",
        lambda *a, **k: fake_timestamps,
    )

    result = vad_module.detect_speech_segments(buffer, sample_rate=sample_rate)

    assert isinstance(result, list)
    assert len(result) == 1
    segment = result[0]
    assert set(segment.keys()) == {"start", "end"}
    assert isinstance(segment["start"], float)
    assert isinstance(segment["end"], float)
    assert segment["start"] < segment["end"]
    assert 0.0 <= segment["start"]
    assert segment["end"] <= 3.0


def test_detect_speech_segments_path_input(monkeypatch):
    """detect_speech_segments loads a WAV path via safe_read_audio."""
    import torch

    from backend.processing import vad as vad_module

    dummy_tensor = torch.zeros(16000)
    calls = {}

    def fake_safe_read_audio(path, sampling_rate=16000):
        calls["path"] = path
        calls["sampling_rate"] = sampling_rate
        return dummy_tensor

    monkeypatch.setattr(vad_module, "safe_read_audio", fake_safe_read_audio)
    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: object()
    )
    monkeypatch.setattr(
        vad_module.silero_vad,
        "get_speech_timestamps",
        lambda *a, **k: [{"start": 0.25, "end": 0.75}],
    )

    result = vad_module.detect_speech_segments("/tmp/sample.wav", sample_rate=16000)

    assert calls["path"] == "/tmp/sample.wav"
    assert calls["sampling_rate"] == 16000
    assert result == [{"start": 0.25, "end": 0.75}]


def test_detect_speech_segments_min_silence_override(monkeypatch):
    """An explicit min_silence_duration_ms overrides the config value."""
    import torch

    from backend.processing import vad as vad_module

    captured = {}

    def fake_get_speech_timestamps(*a, **k):
        captured.update(k)
        return []

    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: object()
    )
    monkeypatch.setattr(
        vad_module.silero_vad, "get_speech_timestamps", fake_get_speech_timestamps
    )

    vad_module.detect_speech_segments(
        torch.zeros(16000), sample_rate=16000, min_silence_duration_ms=700
    )

    assert captured["min_silence_duration_ms"] == 700


def test_detect_speech_segments_speech_pad_override(monkeypatch):
    """An explicit speech_pad_ms overrides the config value."""
    import torch

    from backend.processing import vad as vad_module

    captured = {}

    def fake_get_speech_timestamps(*a, **k):
        captured.update(k)
        return []

    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: object()
    )
    monkeypatch.setattr(
        vad_module.silero_vad, "get_speech_timestamps", fake_get_speech_timestamps
    )

    vad_module.detect_speech_segments(
        torch.zeros(16000), sample_rate=16000, speech_pad_ms=300
    )

    assert captured["speech_pad_ms"] == 300


def test_detect_speech_segments_speech_pad_default(monkeypatch):
    """Without an override, the config/default speech_pad value (30 ms) is used.

    Guards the batch path: an unpadded call must behave exactly as before.
    """
    import torch

    from backend.processing import vad as vad_module

    captured = {}

    def fake_get_speech_timestamps(*a, **k):
        captured.update(k)
        return []

    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: object()
    )
    monkeypatch.setattr(
        vad_module.silero_vad, "get_speech_timestamps", fake_get_speech_timestamps
    )

    vad_module.detect_speech_segments(torch.zeros(16000), sample_rate=16000)

    assert captured["speech_pad_ms"] == 30


def test_detect_speech_segments_min_silence_default(monkeypatch):
    """Without an override, the config/default min_silence value is used."""
    import torch

    from backend.processing import vad as vad_module

    captured = {}

    def fake_get_speech_timestamps(*a, **k):
        captured.update(k)
        return []

    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: object()
    )
    monkeypatch.setattr(
        vad_module.silero_vad, "get_speech_timestamps", fake_get_speech_timestamps
    )

    vad_module.detect_speech_segments(torch.zeros(16000), sample_rate=16000)

    # get_vad_config_from_settings ships the batch-tuned default of 100 ms.
    assert captured["min_silence_duration_ms"] == 100


def test_detect_speech_segments_silence_returns_empty(monkeypatch):
    """detect_speech_segments returns [] when no speech is detected."""
    import torch

    from backend.processing import vad as vad_module

    silence = torch.zeros(2 * 16000)

    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: object()
    )
    monkeypatch.setattr(
        vad_module.silero_vad, "get_speech_timestamps", lambda *a, **k: []
    )

    result = vad_module.detect_speech_segments(silence, sample_rate=16000)

    assert result == []


def test_detect_speech_segments_device_cpu(monkeypatch):
    """detect_speech_segments uses CPU device when explicitly configured."""
    import torch

    from backend.processing import vad as vad_module

    # Configured for "cpu"
    monkeypatch.setattr(
        config_manager,
        "get",
        lambda key, default=None: "cpu" if key == "processing_device" else default,
    )

    to_calls = []

    class MockModel:
        def to(self, device):
            to_calls.append(("model", device))
            return self

    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: MockModel()
    )

    get_speech_timestamps_calls = []

    def fake_get_speech_timestamps(tensor, model, **kwargs):
        get_speech_timestamps_calls.append(tensor.device)
        return [{"start": 0, "end": 16000}]

    monkeypatch.setattr(
        vad_module.silero_vad, "get_speech_timestamps", fake_get_speech_timestamps
    )

    buffer = torch.zeros(16000)
    vad_module.detect_speech_segments(buffer, sample_rate=16000)

    assert len(to_calls) == 1
    assert to_calls[0] == ("model", torch.device("cpu"))
    assert len(get_speech_timestamps_calls) == 1
    assert get_speech_timestamps_calls[0] == torch.device("cpu")


def test_detect_speech_segments_device_cuda_fallback_to_cpu(monkeypatch):
    """detect_speech_segments falls back to CPU when CUDA is configured but unavailable."""
    import torch

    from backend.processing import vad as vad_module

    # Configured for "cuda" but unavailable
    monkeypatch.setattr(
        config_manager,
        "get",
        lambda key, default=None: "cuda" if key == "processing_device" else default,
    )
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)

    to_calls = []

    class MockModel:
        def to(self, device):
            to_calls.append(("model", device))
            return self

    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: MockModel()
    )

    get_speech_timestamps_calls = []

    def fake_get_speech_timestamps(tensor, model, **kwargs):
        get_speech_timestamps_calls.append(tensor.device)
        return [{"start": 0, "end": 16000}]

    monkeypatch.setattr(
        vad_module.silero_vad, "get_speech_timestamps", fake_get_speech_timestamps
    )

    buffer = torch.zeros(16000)
    vad_module.detect_speech_segments(buffer, sample_rate=16000)

    assert len(to_calls) == 1
    assert to_calls[0] == ("model", torch.device("cpu"))
    assert len(get_speech_timestamps_calls) == 1
    assert get_speech_timestamps_calls[0] == torch.device("cpu")


def test_detect_speech_segments_device_cuda_migration_failure_fallback(
    monkeypatch,
):
    """detect_speech_segments falls back to CPU when model.to(cuda) raises an exception."""
    import torch

    from backend.processing import vad as vad_module

    # Configured for "cuda"
    monkeypatch.setattr(
        config_manager,
        "get",
        lambda key, default=None: "cuda" if key == "processing_device" else default,
    )
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)

    to_calls = []

    class MockModel:
        def to(self, device):
            to_calls.append(("model", device))
            if device.type == "cuda":
                raise RuntimeError("Mock CUDA migration failure")
            return self

    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: MockModel()
    )

    get_speech_timestamps_calls = []

    def fake_get_speech_timestamps(tensor, model, **kwargs):
        get_speech_timestamps_calls.append(tensor.device)
        return [{"start": 0, "end": 16000}]

    monkeypatch.setattr(
        vad_module.silero_vad, "get_speech_timestamps", fake_get_speech_timestamps
    )

    buffer = torch.zeros(16000)

    original_to = torch.Tensor.to

    def fake_tensor_to(self, device, *args, **kwargs):
        return original_to(self, device, *args, **kwargs)

    monkeypatch.setattr(torch.Tensor, "to", fake_tensor_to)

    vad_module.detect_speech_segments(buffer, sample_rate=16000)

    # Should attempt model.to(cuda), fail, then fallback to model.to(cpu)
    assert len(to_calls) == 2
    assert to_calls[0] == ("model", torch.device("cuda"))
    assert to_calls[1] == ("model", torch.device("cpu"))
    assert len(get_speech_timestamps_calls) == 1
    assert get_speech_timestamps_calls[0] == torch.device("cpu")


# --- live_transcribe helper + task tests -----------------------------------


class _FakeAudioStore:
    def __init__(self):
        self._audio_by_file: dict[int, object] = {}

    def save_audio(self, path: str, tensor, sampling_rate: int = 16000) -> None:

        normalized = tensor.detach().clone()
        if normalized.ndim > 1:
            normalized = normalized.squeeze(0)
        file_path = Path(path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(b"audio")
        self._audio_by_file[file_path.stat().st_ino] = normalized

    def read_audio(
        self, path: str, sampling_rate: int = 16000, preserve_channels: bool = False
    ):
        tensor = self._audio_by_file.get(Path(path).stat().st_ino)
        if tensor is None:
            raise FileNotFoundError(path)
        cloned = tensor.detach().clone()
        if preserve_channels and cloned.ndim == 1:
            return cloned.unsqueeze(0)
        if not preserve_channels and cloned.ndim > 1:
            return cloned.mean(dim=0)
        return cloned

    def make_segment(self, temp_dir, sequence: int, seconds: float):
        import torch

        from backend.processing.live_transcribe import LIVE_SAMPLE_RATE

        samples = int(seconds * LIVE_SAMPLE_RATE)
        tensor = torch.zeros(samples)
        path = temp_dir / f"{sequence}.wav"
        self.save_audio(str(path), tensor, sampling_rate=LIVE_SAMPLE_RATE)
        return path


def _make_segment_wav(
    temp_dir, sequence: int, seconds: float, audio_store: _FakeAudioStore
):
    """Register a synthetic mono segment without invoking torchaudio."""
    return audio_store.make_segment(temp_dir, sequence, seconds)


def test_classify_speech_empty():
    """Empty speech drops the silent buffer; cut point is the whole buffer."""
    from backend.processing.live_transcribe import classify_speech

    complete, cut = classify_speech([], 5.0)
    assert complete == []
    assert cut == 5.0


def test_classify_speech_trailing_incomplete_carries():
    """A region touching the buffer end is carried from its start."""
    from backend.processing.live_transcribe import classify_speech

    speech = [{"start": 0.0, "end": 1.0}, {"start": 3.0, "end": 5.0}]
    complete, cut = classify_speech(speech, 5.0)
    assert complete == [{"start": 0.0, "end": 1.0}]
    assert cut == 3.0


def test_classify_speech_last_ends_with_silence():
    """A region ending before the buffer end is complete; cut at its end."""
    from backend.processing.live_transcribe import classify_speech

    speech = [{"start": 0.0, "end": 1.0}, {"start": 2.0, "end": 3.0}]
    complete, cut = classify_speech(speech, 5.0)
    assert complete == speech
    assert cut == 3.0


def test_classify_speech_forced_cut():
    """A trailing region longer than the default forced max is complete."""
    from backend.processing.live_transcribe import classify_speech

    speech = [{"start": 0.0, "end": 8.1}]
    complete, cut = classify_speech(speech, 8.1)
    assert complete == speech
    assert cut == 8.1


@pytest.mark.parametrize(
    ("speech", "combined_len", "complete", "cut"),
    [
        # Ends exactly TRAIL_EPS before the buffer end: 2.1 - 0.2 is
        # 1.9000000000000001 in float seconds, which missed it (#881).
        ([{"start": 0.5, "end": 1.9}], 2.1, [], 0.5),
        # Exactly the forced limit long: 8.7 - 0.7 is 7.999999999999999.
        ([{"start": 0.7, "end": 8.7}], 8.7, [{"start": 0.7, "end": 8.7}], 8.7),
    ],
)
def test_classify_speech_meets_an_exact_limit_wherever_the_region_falls(
    speech, combined_len, complete, cut
):
    from backend.processing.live_transcribe import classify_speech

    assert classify_speech(speech, combined_len) == (complete, cut)


def test_classify_speech_splits_long_complete_region():
    """A long complete region is split into hard-capped emitted segments."""
    from backend.processing.live_transcribe import classify_speech

    speech = [{"start": 0.0, "end": 45.0}]
    complete, cut = classify_speech(speech, 50.0, max_segment_s=20.0)

    assert complete == [
        {"start": 0.0, "end": 20.0},
        {"start": 20.0, "end": 40.0},
        {"start": 40.0, "end": 45.0},
    ]
    assert cut == 45.0


def test_classify_speech_splits_long_forced_trailing_region():
    """A forced trailing flush is still subdivided into smaller provisional chunks."""
    from backend.processing.live_transcribe import classify_speech

    speech = [{"start": 0.0, "end": 31.0}]
    complete, cut = classify_speech(speech, 31.0, max_segment_s=20.0)

    assert complete == [
        {"start": 0.0, "end": 20.0},
        {"start": 20.0, "end": 31.0},
    ]
    assert cut == 31.0


def test_live_state_reads_a_file_with_retired_label_keys(tmp_path):
    """A capture in flight across an upgrade may hold a state.json an older
    release wrote with label keys nothing reads now; it still reads, and the
    keys are dropped."""
    from backend.processing.live_transcribe import read_live_state, write_live_state

    live_dir = tmp_path / "live"
    live_dir.mkdir()
    (live_dir / _STATE_FILENAME).write_text(
        json.dumps(
            {
                "next_expected": 3,
                "buffer_abs_start": 4.5,
                "last_speaker_label": "LIVE_02",
                "source_channel_labels": {"microphone": "LIVE_01"},
            }
        ),
        encoding="utf-8",
    )

    state = read_live_state(live_dir)

    assert state["next_expected"] == 3
    assert state["buffer_abs_start"] == 4.5
    assert "last_speaker_label" not in state
    assert "source_channel_labels" not in state
    write_live_state(live_dir, state)
    assert read_live_state(live_dir) == state


def test_live_state_persists_sequence_outcomes(tmp_path):
    """Live sequence outcomes survive a state round trip."""
    from backend.processing.live_transcribe import read_live_state, write_live_state

    live_dir = tmp_path / "live"
    live_dir.mkdir()

    write_live_state(
        live_dir,
        {
            "next_expected": 4,
            "buffer_abs_start": 6.25,
            "sequence_outcomes": {
                "2": {
                    "outcome": "consumed",
                    "reason": "live_run_completed",
                    "run": [2, 3],
                },
                "3": {
                    "outcome": "failed",
                    "reason": "live_run_failed",
                    "error": "boom",
                },
                "bad": {"outcome": "consumed"},
            },
        },
    )

    state = read_live_state(live_dir)

    assert state["sequence_outcomes"] == {
        "2": {"outcome": "consumed", "reason": "live_run_completed", "run": [2, 3]},
        "3": {"outcome": "failed", "reason": "live_run_failed", "error": "boom"},
    }


def test_live_state_defaults_to_sequence_zero(tmp_path):
    """A new browser live lane consumes the first uploaded segment, sequence 0."""
    from backend.processing import live_transcribe as lt

    live_dir = tmp_path / "live"
    live_dir.mkdir()

    assert lt.read_live_state(live_dir)["next_expected"] == 0

    (live_dir / _STATE_FILENAME).write_text(
        json.dumps({"buffer_abs_start": 2.5}),
        encoding="utf-8",
    )

    state = lt.read_live_state(live_dir)

    assert state["next_expected"] == 0
    assert state["buffer_abs_start"] == 2.5
    assert state["sequence_outcomes"] == {}


def test_live_state_corrupt_file_falls_back_to_sequence_zero(tmp_path):
    from backend.processing import live_transcribe as lt

    live_dir = tmp_path / "live"
    live_dir.mkdir()
    (live_dir / _STATE_FILENAME).write_text("{not-json", encoding="utf-8")

    state = lt.read_live_state(live_dir)

    assert state["next_expected"] == 0
    assert state["buffer_abs_start"] == 0.0
    assert state["sequence_outcomes"] == {}


def test_analyze_live_source_channels_detects_browser_channel_dominance():
    import torch

    from backend.processing.browser_live_audio import (
        BROWSER_LIVE_CHANNEL_COUNT,
        BROWSER_LIVE_MICROPHONE_CHANNEL_INDEX,
        BROWSER_LIVE_MICROPHONE_SOURCE,
        BROWSER_LIVE_SYSTEM_CHANNEL_INDEX,
        BROWSER_LIVE_SYSTEM_SOURCE,
    )
    from backend.processing.live_transcribe import _analyze_live_source_channels

    audio = torch.zeros((BROWSER_LIVE_CHANNEL_COUNT, 1600))
    audio[BROWSER_LIVE_SYSTEM_CHANNEL_INDEX].fill_(0.1)
    audio[BROWSER_LIVE_MICROPHONE_CHANNEL_INDEX].fill_(0.8)

    microphone_activity = _analyze_live_source_channels(audio)

    assert microphone_activity["channel_count"] == BROWSER_LIVE_CHANNEL_COUNT
    assert (
        microphone_activity["primary_channel"] == BROWSER_LIVE_MICROPHONE_CHANNEL_INDEX
    )
    assert microphone_activity["primary_source"] == BROWSER_LIVE_MICROPHONE_SOURCE
    assert microphone_activity["dominant_source"] == BROWSER_LIVE_MICROPHONE_SOURCE
    assert microphone_activity["source_overlap"] is False

    audio[BROWSER_LIVE_SYSTEM_CHANNEL_INDEX].fill_(0.9)
    audio[BROWSER_LIVE_MICROPHONE_CHANNEL_INDEX].fill_(0.1)

    system_activity = _analyze_live_source_channels(audio)

    assert system_activity["channel_count"] == BROWSER_LIVE_CHANNEL_COUNT
    assert system_activity["primary_channel"] == BROWSER_LIVE_SYSTEM_CHANNEL_INDEX
    assert system_activity["primary_source"] == BROWSER_LIVE_SYSTEM_SOURCE
    assert system_activity["dominant_source"] == BROWSER_LIVE_SYSTEM_SOURCE
    assert system_activity["source_overlap"] is False


def test_build_audio_window_specs_tracks_overlap_independent_of_chunk_cadence():
    from types import SimpleNamespace

    from backend.utils.audio_windows import build_audio_window_specs

    chunk_rows = [
        SimpleNamespace(
            sequence_no=1,
            source_kind="browser",
            absolute_start_ms=0,
            absolute_end_ms=1000,
        ),
        SimpleNamespace(
            sequence_no=2,
            source_kind="browser",
            absolute_start_ms=1000,
            absolute_end_ms=2300,
        ),
        SimpleNamespace(
            sequence_no=3,
            source_kind="browser",
            absolute_start_ms=2300,
            absolute_end_ms=3600,
        ),
    ]

    specs = build_audio_window_specs(
        chunk_rows,
        target_window_ms=2000,
        hop_ms=1000,
        seal_tail=True,
    )

    assert [
        (spec.window_start_ms, spec.window_end_ms, spec.is_partial) for spec in specs
    ] == [
        (0, 2000, False),
        (1000, 3000, False),
        (2000, 3600, True),
    ]
    assert [(spec.chunk_start_sequence, spec.chunk_end_sequence) for spec in specs] == [
        (1, 2),
        (2, 3),
        (2, 3),
    ]


def test_infer_resume_state_from_manifest_rows():
    from types import SimpleNamespace

    from backend.utils.audio_windows import infer_resume_state_from_manifests

    resumed_state = infer_resume_state_from_manifests(
        [
            SimpleNamespace(chunk_end_sequence=2, window_end_ms=3000, status="pending"),
            SimpleNamespace(
                chunk_end_sequence=4,
                window_end_ms=5500,
                status="failed",
                asr_status="live_processed",
                diarization_status="failed",
            ),
        ]
    )

    assert resumed_state == {"next_expected": 5, "buffer_abs_start": 5.5}


def _patch_live_deps(
    monkeypatch,
    *,
    speech_map,
    transcribe_text="hello",
    speaker_label="LIVE_01",
):
    """Patch torch-free fakes for vad / transcribe / DB used by the live task.

    speech_map: callable(combined_tensor) -> list[{"start", "end"}].
    """

    from backend.processing import transcribe as transcribe_module
    from backend.processing import vad as vad_module

    audio_store = _FakeAudioStore()

    monkeypatch.setattr(
        vad_module, "detect_speech_segments", lambda audio, *a, **k: speech_map(audio)
    )
    monkeypatch.setattr(vad_module, "safe_read_audio", audio_store.read_audio)
    monkeypatch.setattr("backend.utils.audio.save_wav_pcm16", audio_store.save_audio)
    monkeypatch.setattr(
        live_persistence, "is_meeting_edge_enabled", lambda user_settings=None: False
    )

    def fake_transcribe_audio(path, config=None):
        # A single segment spanning the whole clip: with no `words`, the
        # midpoint heuristic in _extract_region_text keeps it for any
        # prefix_s, so context-window runs still emit text.
        return {
            "text": transcribe_text,
            "language": None,
            "segments": [{"start": 0.0, "end": 1.0e9, "text": transcribe_text}],
        }

    monkeypatch.setattr(transcribe_module, "transcribe_audio", fake_transcribe_audio)
    return audio_store


class _FakeTranscript:
    def __init__(self, segments=None):
        self.segments = segments if segments is not None else []


class _FakeRecording:
    def __init__(self, status, transcript):
        self.status = status
        self.transcript = transcript
        self.gist = None


class _FakeSession:
    def __init__(self, recording):
        self._recording = recording
        self.committed = False

    def get(self, model, recording_id):
        return self._recording

    def get_bind(self):
        # No database, so lock_recording_audio takes no lock, as on SQLite.
        return None

    def add(self, obj):
        pass

    def commit(self):
        self.committed = True

    def close(self):
        pass


def _run_live_task(monkeypatch, recording_id, sequence, fake_session):
    """Invoke the live task with the DB session and flag_modified stubbed."""
    from sqlalchemy.orm import attributes

    from backend.core import db as db_module
    from backend.processing.live_transcribe import transcribe_segment_live_task

    monkeypatch.setattr(db_module, "get_sync_session", lambda: fake_session)
    monkeypatch.setattr(attributes, "flag_modified", lambda obj, key: None)
    transcribe_segment_live_task.run(recording_id, sequence)


def test_live_in_order_run(monkeypatch, tmp_path):
    """Segments 0,1,2 dispatched in order append provisional segments in order."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "42"
    temp_dir.mkdir()

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    # Each single-segment run yields one speech region ending in silence.
    def speech_map(audio):
        return [{"start": 0.0, "end": 1.0}]

    audio_store = _patch_live_deps(monkeypatch, speech_map=speech_map)

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    session = _FakeSession(recording)

    # Create each segment just-in-time so each run drains a single segment.
    for seq in (0, 1, 2):
        _make_segment_wav(temp_dir, seq, 2.0, audio_store)
        _run_live_task(monkeypatch, 42, seq, session)

    assert len(transcript.segments) == 3
    starts = [s["start"] for s in transcript.segments]
    # buffer_abs_start advances by cut_point (1.0) each run.
    assert starts == [0.0, 1.0, 2.0]
    assert all(s["provisional"] is True for s in transcript.segments)
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 3


def test_live_task_passes_the_owners_vad_threshold_to_vad(monkeypatch, tmp_path):
    """Each run hands the engine config, with the owner's threshold, to VAD."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt
    from backend.processing import vad as vad_module

    temp_dir = tmp_path / "42"
    temp_dir.mkdir()
    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    vad_configs: list = []
    warned: list = []

    def _detect(audio, *args, config=None, **kwargs):
        vad_configs.append(config)
        return [{"start": 0.0, "end": 1.0}]

    def _resolve(recording_id, live_config, *, warn_unusable):
        warned.append(warn_unusable)
        live_config["vad_threshold"] = 0.3
        return live_config

    monkeypatch.setattr(vad_module, "detect_speech_segments", _detect)
    monkeypatch.setattr(lt, "_resolve_live_engine_config", _resolve)
    session = _FakeSession(_FakeRecording(RecordingStatus.UPLOADING, _FakeTranscript()))

    for sequence in (0, 1):
        _make_segment_wav(temp_dir, sequence, 2.0, audio_store)
        _run_live_task(monkeypatch, 42, sequence, session)

    assert [config["vad_threshold"] for config in vad_configs] == [0.3, 0.3]
    # Once a run has completed, later runs stop warning about unusable values.
    assert warned == [True, False]


def test_live_task_keeps_warning_until_a_run_completes(monkeypatch, tmp_path):
    """A first run that fails before it loads the config must not use up the
    one warning about an unusable tuning value."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "42"
    temp_dir.mkdir()
    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    real_build = lt._build_live_combined_buffer
    builds: list = []

    def _build_failing_first(**kwargs):
        builds.append(kwargs["run"])
        if len(builds) == 1:
            raise RuntimeError("corrupt first segment")
        return real_build(**kwargs)

    warned: list = []

    def _resolve(recording_id, live_config, *, warn_unusable):
        warned.append(warn_unusable)
        return live_config

    monkeypatch.setattr(lt, "_build_live_combined_buffer", _build_failing_first)
    monkeypatch.setattr(lt, "_resolve_live_engine_config", _resolve)
    session = _FakeSession(_FakeRecording(RecordingStatus.UPLOADING, _FakeTranscript()))

    for sequence in (0, 1, 2):
        _make_segment_wav(temp_dir, sequence, 2.0, audio_store)
        _run_live_task(monkeypatch, 42, sequence, session)

    # Run 0 failed before resolving the config; run 1 is the first to resolve
    # it and still warns; run 2 follows a completed run and does not.
    assert builds == [[0], [1], [2]]
    assert warned == [True, False]


def test_live_out_of_order_arrival(monkeypatch, tmp_path):
    """seq=1 first returns without advancing; seq=0 drains the run [0,1]."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "7"
    temp_dir.mkdir()

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    def speech_map(audio):
        return [{"start": 0.0, "end": 1.0}]

    audio_store = _patch_live_deps(monkeypatch, speech_map=speech_map)

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    session = _FakeSession(recording)

    # seq=1 arrives first; only its file exists.
    _make_segment_wav(temp_dir, 1, 2.0, audio_store)
    _run_live_task(monkeypatch, 7, 1, session)
    assert transcript.segments == []
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 0
    assert state["sequence_outcomes"]["1"] == {
        "outcome": "deferred",
        "reason": "waiting_for_gap",
    }

    # seq=0 arrives; both files now present -> drains [0, 1].
    _make_segment_wav(temp_dir, 0, 2.0, audio_store)
    _run_live_task(monkeypatch, 7, 0, session)

    assert len(transcript.segments) == 1
    assert transcript.segments[0]["start"] == 0.0
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 2
    assert state["sequence_outcomes"]["0"]["outcome"] == "consumed"
    assert state["sequence_outcomes"]["1"]["outcome"] == "consumed"


def _gap_lane(monkeypatch, tmp_path, recording_id, sequences):
    """A live lane whose upload directory already holds ``sequences``."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / str(recording_id)
    temp_dir.mkdir()
    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    for sequence in sequences:
        _make_segment_wav(temp_dir, sequence, 2.0, audio_store)
    transcript = _FakeTranscript()
    session = _FakeSession(_FakeRecording(RecordingStatus.UPLOADING, transcript))
    return temp_dir, audio_store, transcript, session


def test_live_later_task_drains_a_head_whose_task_was_lost(monkeypatch, tmp_path):
    """A lost task's chunk on disk is drained by the next task, not waited for."""
    from backend.processing import live_transcribe as lt

    _, _, transcript, session = _gap_lane(monkeypatch, tmp_path, 31, (0, 1, 2))

    # Tasks 0 and 1 were lost with a worker; only task 2 runs.
    _run_live_task(monkeypatch, 31, 2, session)

    assert len(transcript.segments) == 1
    state = lt.read_live_state(tmp_path / "31" / "live")
    assert state["next_expected"] == 3
    assert state["sequence_outcomes"]["0"]["outcome"] == "consumed"

    # If the lost task is redelivered, it finds its chunk already drained.
    _run_live_task(monkeypatch, 31, 0, session)
    assert len(transcript.segments) == 1
    state = lt.read_live_state(tmp_path / "31" / "live")
    assert state["sequence_outcomes"]["0"]["reason"] == "already_consumed"


def test_live_missing_head_waits_while_few_later_chunks_arrived(monkeypatch, tmp_path):
    """Four later chunks (8 s) are not enough to give up on a missing one."""
    from backend.processing import live_transcribe as lt

    _, _, transcript, session = _gap_lane(monkeypatch, tmp_path, 32, (1, 2, 3, 4))

    _run_live_task(monkeypatch, 32, 4, session)

    assert transcript.segments == []
    state = lt.read_live_state(tmp_path / "32" / "live")
    assert state["next_expected"] == 0
    assert state["sequence_outcomes"]["4"]["reason"] == "waiting_for_gap"


def test_live_missing_head_is_skipped_once_five_later_chunks_wait(
    monkeypatch, tmp_path
):
    """Five later chunks skip the missing one; its late arrival is ignored."""
    from backend.processing import live_transcribe as lt

    temp_dir, audio_store, transcript, session = _gap_lane(
        monkeypatch, tmp_path, 33, (1, 2, 3, 4, 5)
    )

    _run_live_task(monkeypatch, 33, 5, session)

    assert len(transcript.segments) == 1
    state = lt.read_live_state(temp_dir / "live")
    # The skipped chunk takes no time on the live timeline.
    assert transcript.segments[0]["start"] == 0.0
    assert state["buffer_abs_start"] + state["buffer_len_s"] == pytest.approx(10.0)
    assert state["next_expected"] == 6
    assert state["sequence_outcomes"]["0"] == {
        "outcome": "skipped",
        "reason": "gap_skipped",
    }
    assert state["sequence_outcomes"]["1"]["run"] == [1, 2, 3, 4, 5]

    _make_segment_wav(temp_dir, 0, 2.0, audio_store)
    _run_live_task(monkeypatch, 33, 0, session)

    assert len(transcript.segments) == 1
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 6
    assert state["sequence_outcomes"]["0"]["reason"] == "already_consumed"


def test_live_carry_over_across_seam(monkeypatch, tmp_path):
    """A region touching the buffer end is carried and completed by a later run."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "9"
    temp_dir.mkdir()

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    # Run 1 (3 s buffer): speech runs to the end -> incomplete, carried.
    # Run 2 (carry ~1 s + 3 s = ~4 s): one region ending in silence -> complete.
    calls = {"n": 0}

    def speech_map(audio):
        calls["n"] += 1
        if calls["n"] == 1:
            return [{"start": 2.0, "end": 3.0}]
        return [{"start": 0.0, "end": 1.5}]

    audio_store = _patch_live_deps(monkeypatch, speech_map=speech_map)

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    session = _FakeSession(recording)

    _make_segment_wav(temp_dir, 0, 3.0, audio_store)
    _run_live_task(monkeypatch, 9, 0, session)
    # Run 1 carried the trailing utterance: no completed segment yet.
    assert transcript.segments == []
    assert (temp_dir / "live" / "buffer.wav").exists()

    _make_segment_wav(temp_dir, 1, 3.0, audio_store)
    _run_live_task(monkeypatch, 9, 1, session)
    # Run 2 completes exactly one provisional segment.
    assert len(transcript.segments) == 1
    assert transcript.segments[0]["provisional"] is True


def test_a_speech_region_ends_on_the_sample_the_buffer_is_cut_at(monkeypatch, tmp_path):
    """No sample falls in neither the region sent to the engine nor the carry.

    Speech runs for 32,001 samples of a 3 s buffer. Truncating the region's end
    (``int(32001 / 16000 * 16000)`` is 32000) dropped the 32,001st sample from
    the region while the carry started after it.
    """
    import torch

    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "13"
    temp_dir.mkdir()
    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    speech_samples = 32001
    audio_store = _patch_live_deps(
        monkeypatch,
        speech_map=lambda audio: [{"start": 0.0, "end": speech_samples / 16000}],
    )
    saved_lengths: dict[str, int] = {}
    save_audio = audio_store.save_audio

    def recording_save_audio(path, tensor, sampling_rate=16000):
        saved_lengths[Path(path).name] = tensor.shape[-1]
        save_audio(path, tensor, sampling_rate=sampling_rate)

    monkeypatch.setattr("backend.utils.audio.save_wav_pcm16", recording_save_audio)
    audio_store.save_audio(str(temp_dir / "0.wav"), torch.zeros(3 * 16000))
    session = _FakeSession(_FakeRecording(RecordingStatus.UPLOADING, _FakeTranscript()))

    _run_live_task(monkeypatch, 13, 0, session)

    clip = next(n for n in saved_lengths if n.startswith("nojoin-live-"))
    assert saved_lengths[clip] == speech_samples
    assert saved_lengths["buffer.wav"] == 3 * 16000 - speech_samples


def test_live_forced_cut(monkeypatch, tmp_path):
    """A >30 s continuous speech region is emitted as hard-capped provisional chunks."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "11"
    temp_dir.mkdir()
    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 31.0}]
    )
    _make_segment_wav(temp_dir, 0, 31.0, audio_store)

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    session = _FakeSession(recording)

    _run_live_task(monkeypatch, 11, 0, session)

    assert len(transcript.segments) == 2
    assert transcript.segments[0]["start"] == 0.0
    assert transcript.segments[0]["end"] == 30.0
    assert transcript.segments[1]["start"] == 30.0
    assert transcript.segments[1]["end"] == 31.0


def test_live_task_skips_meeting_edge_dispatch_when_disabled(monkeypatch, tmp_path):
    """Live provisional transcript writes do not enqueue Meeting Edge when disabled."""
    from types import SimpleNamespace

    import backend.worker.tasks as tasks_module
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "15"
    temp_dir.mkdir()

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    def speech_map(audio):
        return [{"start": 0.0, "end": 1.0}]

    audio_store = _patch_live_deps(monkeypatch, speech_map=speech_map)

    dispatched: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(
        tasks_module,
        "refresh_meeting_edge_task",
        SimpleNamespace(
            delay=lambda *args, **kwargs: dispatched.append((args, kwargs))
        ),
    )

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    recording.user = SimpleNamespace(settings={"enable_meeting_edge": False})
    session = _FakeSession(recording)

    _make_segment_wav(temp_dir, 0, 2.0, audio_store)
    _run_live_task(monkeypatch, 15, 0, session)

    assert len(transcript.segments) == 1
    assert dispatched == []


def test_live_entry_guard_bails_when_not_uploading(monkeypatch, tmp_path):
    """A task whose recording is no longer UPLOADING stops at entry: no DB
    write, no work, and no orphan live dir recreated after finalize()."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "13"
    temp_dir.mkdir()
    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    _make_segment_wav(temp_dir, 0, 2.0, audio_store)

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.PROCESSING, transcript)
    session = _FakeSession(recording)

    _run_live_task(monkeypatch, 13, 0, session)

    assert transcript.segments == []
    assert session.committed is False
    # Entry guard ran before any file work: no live dir was created.
    assert not (temp_dir / "live").exists()


def test_live_entry_guard_accepts_paused_recording_tail(monkeypatch, tmp_path):
    """A paused recording still drains already-uploaded tail audio."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "15"
    temp_dir.mkdir()
    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    _make_segment_wav(temp_dir, 0, 2.0, audio_store)

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.PAUSED, transcript)
    session = _FakeSession(recording)

    _run_live_task(monkeypatch, 15, 0, session)

    assert len(transcript.segments) == 1
    assert session.committed is True
    assert lt.read_live_state(temp_dir / "live")["next_expected"] == 1


def test_live_race_guard_skips_db_write_on_late_status_flip(monkeypatch, tmp_path):
    """finalize() landing mid-run (UPLOADING at entry, PROCESSING at the DB
    write) rejects the result without advancing the obsolete lane."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "14"
    temp_dir.mkdir()
    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    _make_segment_wav(temp_dir, 0, 2.0, audio_store)

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    class _FlipToProcessingRecording:
        """UPLOADING on the first status read, PROCESSING thereafter."""

        def __init__(self, transcript):
            self.transcript = transcript
            self._reads = 0

        @property
        def status(self):
            self._reads += 1
            return (
                RecordingStatus.UPLOADING
                if self._reads == 1
                else RecordingStatus.PROCESSING
            )

    transcript = _FakeTranscript()
    recording = _FlipToProcessingRecording(transcript)
    session = _FakeSession(recording)

    _run_live_task(monkeypatch, 14, 0, session)

    assert transcript.segments == []
    # Rejected inference must not overwrite the accepted episode's checkpoint.
    assert lt.read_live_state(temp_dir / "live")["next_expected"] == 0


def test_live_failure_path_records_recoverable_outcome(monkeypatch, tmp_path):
    """transcribe_audio raising is logged and recorded as a failed run."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt
    from backend.processing import transcribe as transcribe_module
    from backend.processing import vad as vad_module

    temp_dir = tmp_path / "15"
    temp_dir.mkdir()
    audio_store = _FakeAudioStore()
    _make_segment_wav(temp_dir, 0, 2.0, audio_store)

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    monkeypatch.setattr(
        vad_module,
        "detect_speech_segments",
        lambda audio, *a, **k: [{"start": 0.0, "end": 1.0}],
    )

    monkeypatch.setattr(vad_module, "safe_read_audio", audio_store.read_audio)
    monkeypatch.setattr("backend.utils.audio.save_wav_pcm16", audio_store.save_audio)

    def boom(path, config=None):
        raise RuntimeError("engine exploded")

    monkeypatch.setattr(transcribe_module, "transcribe_audio", boom)

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    session = _FakeSession(recording)

    # Must not raise.
    _run_live_task(monkeypatch, 15, 0, session)

    assert transcript.segments == []
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 1
    assert state["sequence_outcomes"]["0"]["outcome"] == "failed"
    assert state["sequence_outcomes"]["0"]["reason"] == "live_run_failed"
    assert state["sequence_outcomes"]["0"]["run"] == [0]


STOPS = pytest.mark.parametrize("stop", [SoftTimeLimitExceeded, Terminated])


@STOPS
def test_a_stop_in_a_live_run_ends_the_task_without_failing_the_run(
    monkeypatch, tmp_path, stop
):
    """A time limit or a termination reaches Celery (#1288). It is not a failed
    run, so the sequence is neither marked failed nor passed over."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt
    from backend.processing import transcribe as transcribe_module

    temp_dir = tmp_path / "15"
    temp_dir.mkdir()
    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    _make_segment_wav(temp_dir, 0, 2.0, audio_store)

    def stopped(path, config=None):
        raise stop()

    monkeypatch.setattr(transcribe_module, "transcribe_audio", stopped)
    session = _FakeSession(_FakeRecording(RecordingStatus.UPLOADING, _FakeTranscript()))

    with pytest.raises(stop):
        _run_live_task(monkeypatch, 15, 0, session)

    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 0
    assert "0" not in state.get("sequence_outcomes", {})


def _labels_raising(error: Exception):
    def labels(run):
        raise error

    return labels


def _label_a_live_run(monkeypatch, tmp_path, labels) -> dict:
    """Run one live sequence with speaker labels on, ``labels`` standing in for
    the label pass; returns the lane's state."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt
    from backend.processing.live_diarization import step as live_labels

    temp_dir = tmp_path / "42"
    temp_dir.mkdir()
    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    monkeypatch.setattr(lt, "live_speaker_labels_requested", lambda: True)
    monkeypatch.setattr(live_labels, "run_live_speaker_labels", labels)
    _make_segment_wav(temp_dir, 0, 2.0, audio_store)
    session = _FakeSession(_FakeRecording(RecordingStatus.UPLOADING, _FakeTranscript()))

    _run_live_task(monkeypatch, 42, 0, session)
    return lt.read_live_state(temp_dir / "live")


@STOPS
def test_a_stop_in_live_speaker_labels_ends_the_task(monkeypatch, tmp_path, stop):
    with pytest.raises(stop):
        _label_a_live_run(monkeypatch, tmp_path, _labels_raising(stop()))


def test_failed_live_speaker_labels_leave_the_run_published(
    monkeypatch, tmp_path, caplog
):
    labels = _labels_raising(ValueError("no model"))
    state = _label_a_live_run(monkeypatch, tmp_path, labels)

    assert state["next_expected"] == 1
    assert "Live speaker labels failed for 42" in caplog.text


def _fail_once_published(monkeypatch, error: Exception) -> list:
    """Make ``error`` land once the run is published, where the label pass
    would run next. Returns a list to keep the label passes in."""
    from backend.processing import live_transcribe as lt

    record_outcome = lt._record_live_sequence_outcome_metric

    def fail(**metric):
        if metric.get("outcome") == "consumed":
            raise error
        return record_outcome(**metric)

    monkeypatch.setattr(lt, "_record_live_sequence_outcome_metric", fail)
    return []


@STOPS
def test_a_stopped_live_run_does_no_label_pass(monkeypatch, tmp_path, stop):
    """A stopped task does no further model work (#1288)."""
    passes = _fail_once_published(monkeypatch, stop())

    with pytest.raises(stop):
        _label_a_live_run(monkeypatch, tmp_path, passes.append)
    assert passes == []


def test_a_live_run_failing_once_published_still_runs_its_labels(monkeypatch, tmp_path):
    passes = _fail_once_published(monkeypatch, ValueError("lost row"))

    _label_a_live_run(monkeypatch, tmp_path, passes.append)

    assert len(passes) == 1


class _PausedTail:
    """A live run into a paused episode. Each error given is raised at its
    step: ``run`` once the run is published, ``labels`` in the label pass and
    ``look_ahead`` in the tail's look-ahead. ``calls`` keeps the model calls
    made, in order, and ``locks`` the look-ahead decision each lock of the
    tail took (None for a lock without one)."""

    LOOK_AHEAD = object()

    def __init__(self, *, run=None, labels=None, look_ahead=None) -> None:
        self.run, self.labels, self.look_ahead = run, labels, look_ahead
        self.calls: list[str] = []
        self.locks: list = []


def _run_into_a_paused_episode(monkeypatch, tmp_path, tail: _PausedTail) -> None:
    """Run one live sequence into a paused episode, speaker labels on."""
    from types import SimpleNamespace

    from backend.processing import live_settling
    from backend.processing import live_transcribe as lt
    from backend.processing.live_diarization import setting
    from backend.processing.live_diarization import step as live_labels
    from backend.utils.canonical_pipeline import live_settling as canonical_settling

    def label_pass(label_run):
        tail.calls.append("labels")
        if tail.labels is not None:
            raise tail.labels

    def seal_decisions(recording_id, live_dir):
        tail.calls.append("look-ahead")
        if tail.look_ahead is not None:
            raise tail.look_ahead
        return _PausedTail.LOOK_AHEAD

    def lock(session, *, recording_id, decide):
        tail.locks.append(decide)

    monkeypatch.setattr(
        lt,
        "run_settling_step",
        lambda step, config: live_settling.SettlingStepResult(
            handled=True, paused=True
        ),
    )
    monkeypatch.setattr(setting, "live_speaker_labels_requested", lambda: True)
    monkeypatch.setattr(live_labels, "seal_decisions", seal_decisions)
    monkeypatch.setattr(
        live_settling,
        "load_capture_publication",
        lambda session, recording_id: (
            SimpleNamespace(settling_state={"phase": "paused"}),
            SimpleNamespace(),
        ),
    )
    monkeypatch.setattr(live_settling, "publication_is_current", lambda *a: True)
    monkeypatch.setattr(canonical_settling, "close_live_settling", lock)
    if tail.run is not None:
        _fail_once_published(monkeypatch, tail.run)

    _label_a_live_run(monkeypatch, tmp_path, label_pass)


@STOPS
@pytest.mark.parametrize(
    ("step", "calls"),
    [
        ("run", []),
        ("labels", ["labels"]),
        ("look_ahead", ["labels", "look-ahead"]),
    ],
)
def test_a_stopped_live_run_still_locks_its_paused_tail(
    monkeypatch, tmp_path, stop, step, calls
):
    """A stop reaches Celery once the paused tail is locked, as an ordinary
    failure leaves it locked. No model call follows the stop, so the tail
    locks without the labels' look-ahead (#1288)."""
    tail = _PausedTail(**{step: stop()})

    with pytest.raises(stop):
        _run_into_a_paused_episode(monkeypatch, tmp_path, tail)

    assert tail.calls == calls
    assert tail.locks == [None]


def test_a_failed_label_pass_still_locks_the_paused_tail_with_the_look_ahead(
    monkeypatch, tmp_path
):
    tail = _PausedTail(labels=ValueError("no model"))

    _run_into_a_paused_episode(monkeypatch, tmp_path, tail)

    assert tail.calls == ["labels", "look-ahead"]
    assert tail.locks == [_PausedTail.LOOK_AHEAD]


def test_live_engine_failure_loses_only_that_region(monkeypatch, tmp_path):
    """A TranscriptionError on one chunk drops that chunk's text only: the lane
    keeps draining in order and later chunks keep their real timestamps."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt
    from backend.processing import transcribe as transcribe_module
    from backend.processing.engines.errors import TranscriptionError

    temp_dir = tmp_path / "16"
    temp_dir.mkdir()
    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )

    calls = {"n": 0}

    def transcribe_failing_second_chunk(path, config=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise TranscriptionError(
                "Transcription failed: the GPU ran out of memory (CUDA out of memory)",
                engine="parakeet",
                gpu_out_of_memory=True,
            )
        text = f"chunk {calls['n']}"
        return {"text": text, "segments": [{"start": 0.0, "end": 1.0e9, "text": text}]}

    monkeypatch.setattr(
        transcribe_module, "transcribe_audio", transcribe_failing_second_chunk
    )

    transcript = _FakeTranscript()
    session = _FakeSession(_FakeRecording(RecordingStatus.UPLOADING, transcript))
    for seq in (0, 1, 2):
        _make_segment_wav(temp_dir, seq, 2.0, audio_store)
        _run_live_task(monkeypatch, 16, seq, session)

    assert [(s["start"], s["text"]) for s in transcript.segments] == [
        (0.0, "chunk 1"),
        (2.0, "chunk 3"),
    ]
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 3
    assert {o["outcome"] for o in state["sequence_outcomes"].values()} == {"consumed"}


# --- _extract_region_text unit tests ----------------------------------------


def test_extract_region_text_drops_pure_context_segment():
    """A segment entirely within the prefix run-up is dropped."""
    from backend.processing.live_asr_payload import _extract_region_text

    result = {
        "segments": [
            {"start": 0.0, "end": 1.5, "text": "context only"},
            {"start": 2.1, "end": 3.0, "text": "region words"},
        ]
    }
    assert _extract_region_text(result, prefix_s=2.0) == "region words"


def test_extract_region_text_keeps_region_segment():
    """A segment entirely after the prefix is kept whole."""
    from backend.processing.live_asr_payload import _extract_region_text

    result = {"segments": [{"start": 2.5, "end": 4.0, "text": "the region"}]}
    assert _extract_region_text(result, prefix_s=2.0) == "the region"


def test_extract_region_text_straddle_with_words():
    """A boundary-straddling segment with words keeps only post-prefix words."""
    from backend.processing.live_asr_payload import _extract_region_text

    result = {
        "segments": [
            {
                "start": 1.0,
                "end": 3.0,
                "text": "before before after after",
                "words": [
                    {"start": 1.0, "end": 1.5, "word": "before"},
                    {"start": 1.5, "end": 2.0, "word": "before"},
                    {"start": 2.2, "end": 2.6, "word": "after"},
                    {"start": 2.6, "end": 3.0, "word": "after"},
                ],
            }
        ]
    }
    assert _extract_region_text(result, prefix_s=2.0) == "after after"


def test_a_capped_parakeet_context_word_stays_out_of_the_region():
    """The live clip is left context then the region, and a Parakeet word
    ends at the next word's start or its start plus the 0.4 s cap.

    A context word 0.45 s before the boundary now ends 0.05 s before it and is
    trimmed with the context. Ending at the next word's start, as before the
    cap, it reached 0.3 s into the region and was kept.
    """
    from backend.processing.engines.onnx_asr_engine import (
        _Recognition,
        map_onnx_asr_recognition,
    )
    from backend.processing.live_asr_payload import _extract_region_segment_payloads

    clip = map_onnx_asr_recognition(
        _Recognition(
            " so then region words",
            [" so", " then", " region", " words"],
            [1.0, 1.55, 2.3, 2.7],
        ),
        audio_duration=3.5,
    )

    region = _extract_region_segment_payloads(clip, prefix_s=2.0)

    assert [segment["text"] for segment in region] == ["region words"]
    assert region[0]["words"] == [
        {"start": pytest.approx(0.3), "end": pytest.approx(0.7), "word": "region"},
        {"start": pytest.approx(0.7), "end": pytest.approx(1.1), "word": "words"},
    ]

    then = clip["segments"][0]["words"][1]
    then["end"] = 2.3
    assert _extract_region_segment_payloads(clip, prefix_s=2.0)[0]["text"] == (
        "then region words"
    )


def _context_ties():
    """(prefix_s, frame, cap_s) where a word on that 80 ms frame, capped at
    cap_s, ends exactly at the 0.1 s trim allowance past the context, for left
    contexts of 1 to 10 s in 0.1 s steps and caps in 0.01 s steps."""
    for prefix_cs in range(100, 1001, 10):
        for cap_cs in range(20, 46):
            frame, rest = divmod(prefix_cs + 10 - cap_cs, 8)
            if rest == 0:
                yield prefix_cs / 100, frame, cap_cs / 100


def _region_text(prefix_s, starts, cap_s) -> list[str]:
    from backend.processing.engines.onnx_asr_engine import (
        _Recognition,
        map_onnx_asr_recognition,
    )
    from backend.processing.live_asr_payload import _extract_region_segment_payloads

    tokens = [f" w{index}" for index in range(len(starts))]
    clip = map_onnx_asr_recognition(
        _Recognition("".join(tokens), tokens, starts),
        audio_duration=prefix_s + 5.0,
        word_length_cap_s=cap_s,
    )
    return [
        word["word"]
        for segment in _extract_region_segment_payloads(clip, prefix_s)
        for word in segment.get("words", [])
    ]


def test_a_context_word_ending_exactly_at_the_trim_allowance_is_trimmed():
    kept = [
        (prefix_s, frame, cap_s)
        for prefix_s, frame, cap_s in _context_ties()
        if _region_text(prefix_s, [(frame + step) * 0.08 for step in (-6, 0, 8)], cap_s)
        != ["w2"]
    ]

    assert kept == []


@pytest.mark.parametrize(
    "steps",
    [(-20, 0, 20), (-20, 0, 5)],
    ids=["alone_in_its_segment", "leading_its_segment"],
)
def test_a_tied_context_word_is_trimmed_when_its_segment_starts_with_it(steps):
    # At a 0.2 s cap the tied word starts exactly 0.1 s before the context
    # ends, so its segment's start and end both sit on the segment-level
    # allowances, and the word is never shared with an earlier context word.
    kept = [
        prefix_s
        for prefix_s, frame, cap_s in _context_ties()
        if cap_s == 0.2
        and _region_text(prefix_s, [(frame + step) * 0.08 for step in steps], cap_s)
        != ["w2"]
    ]

    assert kept == []


def test_extract_region_segment_payloads_and_confidence_payload_keep_word_timestamps():
    from backend.processing.live_asr_payload import (
        _build_live_confidence_payload,
        _extract_region_segment_payloads,
    )

    result = {
        "segments": [
            {
                "start": 1.0,
                "end": 3.0,
                "text": "before before after after",
                "words": [
                    {"start": 1.0, "end": 1.5, "word": "before"},
                    {"start": 1.5, "end": 2.0, "word": "before"},
                    {"start": 2.2, "end": 2.6, "word": "after"},
                    {"start": 2.6, "end": 3.0, "word": "after"},
                ],
            },
            {
                "start": 3.2,
                "end": 4.0,
                "text": "tail",
                "words": [
                    {"start": 3.2, "end": 3.5, "word": "tail"},
                ],
            },
        ]
    }

    region_segments = _extract_region_segment_payloads(result, prefix_s=2.0)

    assert len(region_segments) == 2
    assert region_segments[0]["text"] == "after after"
    assert region_segments[0]["start"] == pytest.approx(0.2)
    assert region_segments[0]["end"] == pytest.approx(1.0)
    assert region_segments[0]["words"] == [
        {"start": pytest.approx(0.2), "end": pytest.approx(0.6), "word": "after"},
        {"start": pytest.approx(0.6), "end": pytest.approx(1.0), "word": "after"},
    ]
    assert region_segments[1]["text"] == "tail"
    assert region_segments[1]["start"] == pytest.approx(1.2)
    assert region_segments[1]["end"] == pytest.approx(2.0)
    assert region_segments[1]["words"] == [
        {"start": pytest.approx(1.2), "end": pytest.approx(1.5), "word": "tail"},
    ]

    confidence_payload = _build_live_confidence_payload(
        region_segment_payloads=region_segments,
        region_start_ms=5_000,
        region_end_ms=7_000,
    )

    assert confidence_payload == {
        "utterance_start_ms": 5_000,
        "utterance_end_ms": 7_000,
        "asr_segments": [
            {
                "start_ms": 5_200,
                "end_ms": 6_000,
                "text": "after after",
                "words": [
                    {"start_ms": 5_200, "end_ms": 5_600, "word": "after"},
                    {"start_ms": 5_600, "end_ms": 6_000, "word": "after"},
                ],
            },
            {
                "start_ms": 6_200,
                "end_ms": 7_000,
                "text": "tail",
                "words": [
                    {"start_ms": 6_200, "end_ms": 6_500, "word": "tail"},
                ],
            },
        ],
        "asr_word_timestamps_available": True,
    }


def test_live_source_channel_analysis_detects_microphone_dominance():
    import torch

    from backend.processing.live_audio_buffer import (
        _analyze_live_source_channels,
        _source_channel_speaker_confidence,
    )

    audio = torch.stack(
        [
            torch.full((1600,), 0.05),
            torch.full((1600,), 0.8),
        ]
    )

    payload = _analyze_live_source_channels(audio)

    assert payload["channel_count"] == 2
    assert payload["primary_channel"] == 1
    assert payload["primary_source"] == "microphone"
    assert payload["dominant_source"] == "microphone"
    assert payload["source_overlap"] is False
    assert _source_channel_speaker_confidence(payload) >= 0.65


def test_live_source_channel_analysis_marks_unclear_overlap_low_confidence():
    import torch

    from backend.processing.live_audio_buffer import (
        _analyze_live_source_channels,
        _source_channel_speaker_confidence,
    )

    audio = torch.stack(
        [
            torch.full((1600,), 0.6),
            torch.full((1600,), 0.5),
        ]
    )

    payload = _analyze_live_source_channels(audio)

    assert payload["dominant_source"] is None
    assert payload["source_overlap"] is True
    assert _source_channel_speaker_confidence(payload) is None


def test_live_source_channel_evidence_overlap_reduces_authority():
    from backend.processing.browser_live_audio import LIVE_SOURCE_AUTHORITY_OVERLAP
    from backend.processing.live_asr_payload import _build_live_confidence_payload
    from backend.processing.live_audio_buffer import _build_live_source_channel_evidence

    source_activity = {
        "dominant_source": "microphone",
        "primary_source": "microphone",
        "primary_share": 0.74,
        "secondary_share": 0.26,
        "source_overlap": True,
    }
    evidence = _build_live_source_channel_evidence(source_activity)
    payload = _build_live_confidence_payload(
        region_segment_payloads=[],
        region_start_ms=100,
        region_end_ms=800,
        source_activity=source_activity,
        source_channel_evidence=evidence,
    )

    assert evidence.authority == LIVE_SOURCE_AUTHORITY_OVERLAP
    assert evidence.speaker_confidence <= 0.54
    assert (
        payload["source_channel_evidence"]["authority"] == LIVE_SOURCE_AUTHORITY_OVERLAP
    )


def _live_confidence_payload_for(source_activity: dict):
    """Build a real persisted confidence payload for a given channel reading."""
    from backend.processing.live_transcribe import (
        _build_live_confidence_payload,
        _build_live_source_channel_evidence,
    )

    return _build_live_confidence_payload(
        region_segment_payloads=[],
        region_start_ms=100,
        region_end_ms=800,
        source_activity=source_activity,
        source_channel_evidence=_build_live_source_channel_evidence(source_activity),
    )


def test_source_channel_reports_microphone_when_evidence_is_clear():
    from backend.processing.browser_live_audio import (
        source_channel_from_confidence_payload,
    )

    payload = _live_confidence_payload_for(
        {
            "dominant_source": "microphone",
            "primary_source": "microphone",
            "primary_share": 0.94,
            "secondary_share": 0.06,
            "source_overlap": False,
        }
    )

    assert source_channel_from_confidence_payload(payload) == "microphone"


def test_source_channel_reports_system_when_evidence_is_clear():
    from backend.processing.browser_live_audio import (
        source_channel_from_confidence_payload,
    )

    payload = _live_confidence_payload_for(
        {
            "dominant_source": "system",
            "primary_source": "system",
            "primary_share": 0.91,
            "secondary_share": 0.09,
            "source_overlap": False,
        }
    )

    assert source_channel_from_confidence_payload(payload) == "system"


def test_source_channel_is_none_when_sources_overlap():
    """Crosstalk is exactly when a confident label would mislead most."""
    from backend.processing.browser_live_audio import (
        source_channel_from_confidence_payload,
    )

    payload = _live_confidence_payload_for(
        {
            "dominant_source": "microphone",
            "primary_source": "microphone",
            "primary_share": 0.74,
            "secondary_share": 0.26,
            "source_overlap": True,
        }
    )

    assert source_channel_from_confidence_payload(payload) is None


def test_source_channel_is_none_without_clear_dominance():
    from backend.processing.browser_live_audio import (
        source_channel_from_confidence_payload,
    )

    payload = _live_confidence_payload_for(
        {
            "dominant_source": None,
            "primary_source": "microphone",
            "primary_share": 0.55,
            "secondary_share": 0.45,
            "source_overlap": False,
        }
    )

    assert source_channel_from_confidence_payload(payload) is None


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"source_channel_evidence": None},
        {"source_channel_evidence": {}},
        {"source_channel_evidence": {"authority": "clear"}},
        {"source_channel_evidence": {"authority": "clear", "dominant_source": "x"}},
        "not-a-dict",
    ],
)
def test_source_channel_tolerates_missing_or_malformed_payloads(payload):
    """Serialisation runs on every utterance read, so it must never raise."""
    from backend.processing.browser_live_audio import (
        source_channel_from_confidence_payload,
    )

    assert source_channel_from_confidence_payload(payload) is None


def test_microphone_only_capture_attributes_the_channel_not_the_person():
    """A capture with no shared audio still carries the whole room on the mic.

    Browser capture always produces two channels; declining to share tab audio
    leaves channel 0 as digital silence, which reads as *clear* microphone
    dominance rather than as missing evidence. The label must therefore describe
    the channel ("microphone"), never the speaker, or every voice in an in-person
    meeting would be attributed to the person holding the laptop.
    """
    import torch

    from backend.processing.browser_live_audio import (
        source_channel_from_confidence_payload,
    )
    from backend.processing.live_transcribe import _analyze_live_source_channels

    silent_system_channel = torch.zeros(1600)
    microphone_channel = torch.full((1600,), 0.4)
    audio = torch.stack([silent_system_channel, microphone_channel])

    source_activity = _analyze_live_source_channels(audio)

    assert source_activity["dominant_source"] == "microphone"
    assert source_activity["source_overlap"] is False
    assert (
        source_channel_from_confidence_payload(
            _live_confidence_payload_for(source_activity)
        )
        == "microphone"
    )


def test_extract_region_text_straddle_without_words_midpoint():
    """A boundary-straddling segment without words uses the midpoint heuristic."""
    from backend.processing.live_asr_payload import _extract_region_text

    # Midpoint 2.5 >= prefix 2.0 -> kept.
    kept = {"segments": [{"start": 1.0, "end": 4.0, "text": "kept"}]}
    assert _extract_region_text(kept, prefix_s=2.0) == "kept"

    # Midpoint 1.5 < prefix 2.0 -> dropped.
    dropped = {"segments": [{"start": 1.0, "end": 2.0, "text": "dropped"}]}
    assert _extract_region_text(dropped, prefix_s=2.0) == ""


def test_extract_region_text_prefix_zero_keeps_all():
    """With prefix_s == 0, all segments belong to the region."""
    from backend.processing.live_asr_payload import _extract_region_text

    result = {
        "segments": [
            {"start": 0.0, "end": 1.0, "text": "one"},
            {"start": 1.0, "end": 2.0, "text": "two"},
        ]
    }
    assert _extract_region_text(result, prefix_s=0.0) == "one two"


def test_extract_region_text_no_segments_falls_back_to_text():
    """Without segments, the top-level text is used only when prefix_s <= 0."""
    from backend.processing.live_asr_payload import _extract_region_text

    assert _extract_region_text({"text": "plain"}, prefix_s=0.0) == "plain"
    assert _extract_region_text({"text": "plain"}, prefix_s=1.5) == ""


# --- _strip_repetition unit tests --------------------------------------------


def test_strip_repetition_collapses_consecutive_words():
    """Three or more identical consecutive words collapse to one."""
    from backend.processing.live_asr_payload import _strip_repetition

    assert _strip_repetition("yes yes yes please") == "yes please"


def test_strip_repetition_collapses_repeated_phrase():
    """A short phrase repeated three or more times collapses to one."""
    from backend.processing.live_asr_payload import _strip_repetition

    assert _strip_repetition("thank you thank you thank you bye") == "thank you bye"


def test_strip_repetition_leaves_legitimate_text_untouched():
    """Ordinary text, including a single doubled word, is preserved."""
    from backend.processing.live_asr_payload import _strip_repetition

    text = "the meeting starts at noon and we will review the budget"
    assert _strip_repetition(text) == text
    # A word repeated only twice is not collapsed.
    assert _strip_repetition("very very good") == "very very good"


# --- context.wav lifecycle test ---------------------------------------------


def test_live_writes_context_wav_and_excludes_prefix_text(monkeypatch, tmp_path):
    """A run writes live/context.wav, and a region's left-context prefix text
    is excluded from the emitted provisional segment."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt
    from backend.processing import transcribe as transcribe_module
    from backend.processing import vad as vad_module

    temp_dir = tmp_path / "21"
    temp_dir.mkdir()

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    monkeypatch.setattr(
        vad_module,
        "detect_speech_segments",
        lambda audio, *a, **k: [{"start": 1.0, "end": 2.0}],
    )

    # The clip handed to the engine is `left_context ++ region`. A 1.0 s
    # context.wav plus the 1.0 s of `combined` preceding the region gives
    # prefix_s == 2.0. The fake result carries a context-prefixed segment
    # (PREFIX, ending inside the prefix) and a region segment (REGION); only
    # the region text must survive _extract_region_text.
    def fake_transcribe_audio(path, config=None):
        return {
            "text": "PREFIX REGION",
            "language": None,
            "segments": [
                {"start": 0.0, "end": 0.5, "text": "PREFIX"},
                {"start": 1.5, "end": 2.5, "text": "REGION"},
            ],
        }

    monkeypatch.setattr(transcribe_module, "transcribe_audio", fake_transcribe_audio)

    audio_store = _FakeAudioStore()
    _make_segment_wav(temp_dir, 0, 3.0, audio_store)

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    session = _FakeSession(recording)

    # Seed a 1.0 s context.wav so prefix_s is non-zero (2.0 s) and prefix
    # exclusion is actually exercised.
    import torch

    ctx = torch.zeros(1, int(1.0 * lt.LIVE_SAMPLE_RATE))
    (temp_dir / "live").mkdir(parents=True, exist_ok=True)
    audio_store.save_audio(
        str(temp_dir / "live" / "context.wav"), ctx, sampling_rate=lt.LIVE_SAMPLE_RATE
    )

    monkeypatch.setattr(vad_module, "safe_read_audio", audio_store.read_audio)

    monkeypatch.setattr("backend.utils.audio.save_wav_pcm16", audio_store.save_audio)
    monkeypatch.setattr(
        live_persistence, "is_meeting_edge_enabled", lambda user_settings=None: False
    )

    _run_live_task(monkeypatch, 21, 0, session)

    # context.wav was rewritten with the consumed audio's tail.
    assert (temp_dir / "live" / "context.wav").exists()
    # One provisional segment emitted; the PREFIX segment (end 0.5 <= prefix
    # 1.0+EPS) is dropped, only REGION survives.
    assert len(transcript.segments) == 1
    assert transcript.segments[0]["text"] == "REGION"
    assert transcript.segments[0]["provisional"] is True


# --- segment endpoint live-task dispatch tests ------------------------------


async def _insert_uploading_recording(
    session_maker: sessionmaker,
    *,
    recording_id: int = 101,
    public_id: str = "live-rec-public-id",
    user_id: int = 1,
    audio_path: str = "/tmp/live.wav",
) -> None:
    """Insert a single recording row in UPLOADING status into the test DB."""
    async with session_maker() as session:
        await session.execute(
            text(
                """
                INSERT INTO recordings (
                    id, created_at, updated_at, name, public_id, meeting_uid,
                    audio_path, status, upload_progress, processing_progress,
                    is_archived, is_deleted, user_id
                ) VALUES (
                    :id, :now, :now, :name, :public_id, :meeting_uid,
                    :audio_path, :status, 0, 0, 0, 0, :user_id
                )
                """
            ),
            {
                "id": recording_id,
                "now": "2026-05-16 00:00:00",
                "name": "Live meeting",
                "public_id": public_id,
                "meeting_uid": "live-meeting-uid",
                "audio_path": audio_path,
                "status": "UPLOADING",
                "user_id": user_id,
            },
        )
        await session.commit()


@pytest.mark.anyio
async def test_segment_upload_dispatches_live_task_when_enabled(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    tmp_path,
    monkeypatch,
) -> None:
    """When enable_live_transcription is true, a segment upload enqueues the task."""
    from backend.api.v1.endpoints import recordings as recordings_module

    await _insert_uploading_recording(test_session_maker, recording_id=101)

    monkeypatch.setattr(
        recordings_module, "recording_upload_temp_dir", lambda *a, **k: tmp_path
    )
    monkeypatch.setattr(
        recordings_module.config_manager,
        "get",
        lambda key, default=None: (
            True if key == "enable_live_transcription" else default
        ),
    )

    calls = []

    def fake_send_task(name, args=None, kwargs=None, **other_kwargs):
        from types import SimpleNamespace

        if name == "backend.processing.live_transcribe.transcribe_segment_live_task":
            calls.append((tuple(args or []), kwargs or {}))
        return SimpleNamespace(id="fake-task-id")

    monkeypatch.setattr(recordings_module.celery_app, "send_task", fake_send_task)

    response = await client.post(
        "/api/v1/recordings/live-rec-public-id/segment",
        params={"sequence": 0},
        files={"file": ("0.wav", b"fake-wav-bytes", "audio/wav")},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "received", "segment": 0}
    assert len(calls) == 1
    assert calls[0][0] == (101, 0)

    async with test_session_maker() as session:
        chunk_row = (
            await session.execute(
                text(
                    "SELECT sequence_no, upload_status, byte_size, storage_path FROM recording_audio_chunks WHERE recording_id = 101"
                )
            )
        ).one()
        assert chunk_row[0] == 0
        assert chunk_row[1] == "received"
        assert chunk_row[2] == len(b"fake-wav-bytes")
        assert chunk_row[3] == str(tmp_path / "0.wav")


@pytest.mark.anyio
async def test_segment_upload_skips_live_task_when_disabled(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    tmp_path,
    monkeypatch,
) -> None:
    """When enable_live_transcription is false, no task is enqueued."""
    from backend.api.v1.endpoints import recordings as recordings_module

    await _insert_uploading_recording(test_session_maker, recording_id=101)

    monkeypatch.setattr(
        recordings_module, "recording_upload_temp_dir", lambda *a, **k: tmp_path
    )
    monkeypatch.setattr(
        recordings_module.config_manager,
        "get",
        lambda key, default=None: (
            False if key == "enable_live_transcription" else default
        ),
    )

    calls = []

    def fake_send_task(name, args=None, kwargs=None, **other_kwargs):
        from types import SimpleNamespace

        if name == "backend.processing.live_transcribe.transcribe_segment_live_task":
            calls.append((tuple(args or []), kwargs or {}))
        return SimpleNamespace(id="fake-task-id")

    monkeypatch.setattr(recordings_module.celery_app, "send_task", fake_send_task)

    response = await client.post(
        "/api/v1/recordings/live-rec-public-id/segment",
        params={"sequence": 0},
        files={"file": ("0.wav", b"fake-wav-bytes", "audio/wav")},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "received", "segment": 0}
    assert calls == []


@pytest.mark.anyio
async def test_segment_upload_swallows_live_task_dispatch_failure(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    tmp_path,
    monkeypatch,
) -> None:
    """A failing .delay() is logged and the segment upload still succeeds."""
    from backend.api.v1.endpoints import recordings as recordings_module

    await _insert_uploading_recording(test_session_maker, recording_id=101)

    monkeypatch.setattr(
        recordings_module, "recording_upload_temp_dir", lambda *a, **k: tmp_path
    )
    monkeypatch.setattr(
        recordings_module.config_manager,
        "get",
        lambda key, default=None: (
            True if key == "enable_live_transcription" else default
        ),
    )

    def boom(*args, **kwargs):
        raise RuntimeError("broker unreachable")

    monkeypatch.setattr(recordings_module.celery_app, "send_task", boom)

    response = await client.post(
        "/api/v1/recordings/live-rec-public-id/segment",
        params={"sequence": 5},
        files={"file": ("5.wav", b"fake-wav-bytes", "audio/wav")},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "received", "segment": 5}


@pytest.mark.anyio
async def test_segment_upload_swallows_metric_failure_after_commit(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    tmp_path,
    monkeypatch,
) -> None:
    """A metrics failure after commit must not roll back or delete a successful upload."""
    from backend.api.v1.endpoints import recordings as recordings_module

    await _insert_uploading_recording(test_session_maker, recording_id=101)

    monkeypatch.setattr(
        recordings_module, "recording_upload_temp_dir", lambda *a, **k: tmp_path
    )
    monkeypatch.setattr(
        recordings_module.config_manager,
        "get",
        lambda key, default=None: (
            False if key == "enable_live_transcription" else default
        ),
    )

    def boom(*args, **kwargs):
        raise RuntimeError("metrics unavailable")

    monkeypatch.setattr(recordings_module, "record_pipeline_metric", boom)

    response = await client.post(
        "/api/v1/recordings/live-rec-public-id/segment",
        params={"sequence": 7},
        files={"file": ("7.wav", b"fake-wav-bytes", "audio/wav")},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "received", "segment": 7}
    assert (tmp_path / "7.wav").exists()

    async with test_session_maker() as session:
        chunk_row = (
            await session.execute(
                text(
                    "SELECT sequence_no, upload_status, storage_path FROM recording_audio_chunks WHERE recording_id = 101"
                )
            )
        ).one()

        assert chunk_row[0] == 7
        assert chunk_row[1] == "received"
        assert chunk_row[2] == str(tmp_path / "7.wav")


@pytest.mark.anyio
async def test_segment_upload_retry_reuses_existing_chunk_row(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    tmp_path,
    monkeypatch,
) -> None:
    from backend.api.v1.endpoints import recordings as recordings_module

    await _insert_uploading_recording(test_session_maker, recording_id=101)

    monkeypatch.setattr(
        recordings_module, "recording_upload_temp_dir", lambda *a, **k: tmp_path
    )
    monkeypatch.setattr(
        recordings_module.config_manager,
        "get",
        lambda key, default=None: (
            False if key == "enable_live_transcription" else default
        ),
    )

    first_response = await client.post(
        "/api/v1/recordings/live-rec-public-id/segment",
        params={"sequence": 3},
        files={"file": ("3.wav", b"fake-wav-bytes", "audio/wav")},
    )
    second_response = await client.post(
        "/api/v1/recordings/live-rec-public-id/segment",
        params={"sequence": 3},
        files={"file": ("3.wav", b"fake-wav-bytes", "audio/wav")},
    )

    assert first_response.status_code == 200
    assert second_response.status_code == 200

    async with test_session_maker() as session:
        row = (
            await session.execute(
                text(
                    "SELECT COUNT(*), MIN(sequence_no), MAX(sequence_no) FROM recording_audio_chunks WHERE recording_id = 101"
                )
            )
        ).one()

        assert row[0] == 1
        assert row[1] == 3
        assert row[2] == 3


@pytest.mark.anyio
async def test_segment_upload_persists_chunk_metadata_and_finalize_seals_window_manifest_and_defers_cleanup(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    tmp_path,
    monkeypatch,
) -> None:

    from backend.api.v1.endpoints import recordings as recordings_module

    final_audio_path = tmp_path / "final.wav"
    upload_dir = tmp_path / "upload"
    upload_dir.mkdir(parents=True, exist_ok=True)
    await _insert_uploading_recording(
        test_session_maker,
        recording_id=101,
        audio_path=str(final_audio_path),
    )

    monkeypatch.setattr(
        recordings_module, "recording_upload_temp_dir", lambda *a, **k: upload_dir
    )
    monkeypatch.setattr(
        recordings_module.config_manager,
        "get",
        lambda key, default=None: (
            False if key == "enable_live_transcription" else default
        ),
    )

    concatenated_paths: list[list[str]] = []

    def fake_write_master(paths: list[str], destination: str) -> float:
        concatenated_paths.append(list(paths))
        Path(destination).write_bytes(b"joined-audio")
        return 1.25

    monkeypatch.setattr(
        recordings_module, "write_browser_master_audio", fake_write_master
    )

    def fake_send_task(name, args=None, kwargs=None, **other_kwargs):
        from types import SimpleNamespace

        if name == "backend.worker.tasks.process_recording_task":
            recording_id = args[0]
            return SimpleNamespace(id=f"task-{recording_id}")
        return SimpleNamespace(id="fake-task-id")

    monkeypatch.setattr(recordings_module.celery_app, "send_task", fake_send_task)

    wav_bytes = _make_wav_bytes(duration_s=0.5, sample_rate=16000)
    upload_response = await client.post(
        "/api/v1/recordings/live-rec-public-id/segment",
        params={"sequence": 0},
        files={"file": ("0.wav", wav_bytes, "audio/wav")},
    )

    assert upload_response.status_code == 200

    finalize_response = await client.post(
        "/api/v1/recordings/live-rec-public-id/finalize"
    )

    assert finalize_response.status_code == 200
    assert concatenated_paths == [[str(upload_dir / "0.wav")]]
    assert upload_dir.exists()
    assert (upload_dir / "0.wav").exists()

    async with test_session_maker() as session:
        chunk_row = (
            await session.execute(
                text(
                    "SELECT sample_rate_hz, channel_count, duration_ms, sha256, upload_status, cleanup_eligible_at "
                    "FROM recording_audio_chunks WHERE recording_id = 101 AND sequence_no = 0"
                )
            )
        ).one()
        manifest_row = (
            await session.execute(
                text(
                    "SELECT window_index, window_start_ms, window_end_ms, status, is_partial, is_sealed "
                    "FROM recording_audio_window_manifests WHERE recording_id = 101 ORDER BY window_index"
                )
            )
        ).one()
        recording_row = (
            await session.execute(
                text(
                    "SELECT status, file_size_bytes, celery_task_id FROM recordings WHERE id = 101"
                )
            )
        ).one()

    assert chunk_row[0] == 16000
    assert chunk_row[1] == 1
    assert chunk_row[2] == 500
    assert chunk_row[3] == hashlib.sha256(wav_bytes).hexdigest()
    assert chunk_row[4] == "received"
    assert chunk_row[5] is None
    assert manifest_row == (0, 0, 500, "pending", 1, 1)
    assert recording_row[0] == "QUEUED"
    assert recording_row[1] == len(b"joined-audio")
    assert recording_row[2] == "task-101"


@pytest.mark.anyio
async def test_finalize_upload_rejects_missing_chunk_sequences(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    tmp_path,
    monkeypatch,
) -> None:
    from backend.api.v1.endpoints import recordings as recordings_module

    final_audio_path = tmp_path / "final.wav"
    upload_dir = tmp_path / "upload"
    upload_dir.mkdir(parents=True, exist_ok=True)
    await _insert_uploading_recording(
        test_session_maker,
        recording_id=101,
        audio_path=str(final_audio_path),
    )

    monkeypatch.setattr(
        recordings_module, "recording_upload_temp_dir", lambda *a, **k: upload_dir
    )
    monkeypatch.setattr(
        recordings_module.config_manager,
        "get",
        lambda key, default=None: (
            False if key == "enable_live_transcription" else default
        ),
    )

    first_response = await client.post(
        "/api/v1/recordings/live-rec-public-id/segment",
        params={"sequence": 0},
        files={"file": ("0.wav", _make_wav_bytes(duration_s=0.5), "audio/wav")},
    )
    second_response = await client.post(
        "/api/v1/recordings/live-rec-public-id/segment",
        params={"sequence": 2},
        files={"file": ("2.wav", _make_wav_bytes(duration_s=0.5), "audio/wav")},
    )
    finalize_response = await client.post(
        "/api/v1/recordings/live-rec-public-id/finalize"
    )

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert finalize_response.status_code == 409
    assert finalize_response.json()["detail"] == (
        "Recording upload is still in progress; finalize after all segment uploads complete."
    )


@pytest.mark.anyio
async def test_finalize_upload_stops_when_recording_is_cancelled_mid_finalize(
    client: AsyncClient,
    test_session_maker: sessionmaker,
    tmp_path,
    monkeypatch,
) -> None:
    from backend.api.v1.endpoints import recordings as recordings_module

    final_audio_path = tmp_path / "final.wav"
    upload_dir = tmp_path / "upload"
    upload_dir.mkdir(parents=True, exist_ok=True)
    await _insert_uploading_recording(
        test_session_maker,
        recording_id=101,
        audio_path=str(final_audio_path),
    )

    monkeypatch.setattr(
        recordings_module, "recording_upload_temp_dir", lambda *a, **k: upload_dir
    )
    monkeypatch.setattr(
        recordings_module.config_manager,
        "get",
        lambda key, default=None: (
            False if key == "enable_live_transcription" else default
        ),
    )

    concatenated_paths: list[list[str]] = []
    queued_recordings: list[int] = []
    cancel_during_finalize = False

    def fake_write_master(paths: list[str], destination: str) -> float:
        concatenated_paths.append(list(paths))
        Path(destination).write_bytes(b"joined-audio")
        return 1.25

    real_list_recording_audio_chunks = recordings_module._list_recording_audio_chunks

    async def fake_list_recording_audio_chunks(*args, **kwargs):
        db = args[0]
        rows = await real_list_recording_audio_chunks(*args, **kwargs)
        if not cancel_during_finalize:
            return rows
        await db.execute(
            text(
                "UPDATE recordings SET status = 'CANCELLED', processing_step = 'Cancelled by user' WHERE id = :recording_id"
            ),
            {
                "recording_id": (
                    kwargs["recording_id"] if "recording_id" in kwargs else args[1]
                )
            },
        )
        await db.commit()
        return rows

    monkeypatch.setattr(
        recordings_module, "write_browser_master_audio", fake_write_master
    )
    monkeypatch.setattr(
        recordings_module,
        "_list_recording_audio_chunks",
        fake_list_recording_audio_chunks,
    )

    def fake_send_task(name, args=None, kwargs=None, **other_kwargs):
        from types import SimpleNamespace

        if name == "backend.worker.tasks.process_recording_task":
            queued_recordings.append(args[0])
        return SimpleNamespace(id="fake-task-id")

    monkeypatch.setattr(recordings_module.celery_app, "send_task", fake_send_task)

    wav_bytes = _make_wav_bytes(duration_s=0.5, sample_rate=16000)
    upload_response = await client.post(
        "/api/v1/recordings/live-rec-public-id/segment",
        params={"sequence": 0},
        files={"file": ("0.wav", wav_bytes, "audio/wav")},
    )
    cancel_during_finalize = True
    finalize_response = await client.post(
        "/api/v1/recordings/live-rec-public-id/finalize"
    )

    assert upload_response.status_code == 200
    assert finalize_response.status_code == 409
    assert finalize_response.json()["detail"] == (
        "Recording is no longer accepting capture uploads"
    )
    assert queued_recordings == []
    assert concatenated_paths == [[str(upload_dir / "0.wav")]]

    async with test_session_maker() as session:
        recording_row = (
            await session.execute(
                text(
                    "SELECT status, file_size_bytes, celery_task_id FROM recordings WHERE id = 101"
                )
            )
        ).one()

    assert recording_row[0] == "CANCELLED"
    assert recording_row[1] == len(b"joined-audio")
    assert recording_row[2] is None


# --- Celery registration test ----------------------------------------------


def test_live_task_registered_with_celery():
    """The live task module is wired into the Celery app and the task registers.

    Without backend.processing.live_transcribe in the Celery include list the
    worker would never import the module, so transcribe_segment_live_task.delay
    would fail at runtime with a NotRegistered error.
    """
    from backend.celery_app import celery_app

    celery_app.loader.import_default_modules()

    assert (
        "backend.processing.live_transcribe.transcribe_segment_live_task"
        in celery_app.tasks
    )


def test_mute_non_speech_segments_uses_configured_vad_parameters(tmp_path, monkeypatch):
    """Batch VAD muting must honour the user's configured vad_parameters.

    Regression guard: mute_non_speech_segments previously used hardcoded
    argument defaults and ignored the vad_parameters setting entirely, while
    the live path honoured it. Both paths now resolve via
    get_vad_config_from_settings().
    """
    import numpy as np
    import soundfile as sf

    from backend.processing import vad as vad_module

    custom = {
        "threshold": 0.8,
        "min_speech_duration_ms": 123,
        "min_silence_duration_ms": 456,
    }
    monkeypatch.setattr(
        config_manager,
        "get",
        lambda key, default=None: custom if key == "vad_parameters" else default,
    )

    input_path = tmp_path / "in.wav"
    sf.write(input_path, np.zeros(16000, dtype="float32"), 16000)
    output_path = tmp_path / "out.wav"

    class MockModel:
        def to(self, device):
            return self

    monkeypatch.setattr(
        vad_module.silero_vad, "load_silero_vad", lambda *a, **k: MockModel()
    )

    def fake_save_audio(path, tensor, sampling_rate=16000):
        sf.write(path, np.zeros(16000, dtype="float32"), sampling_rate)

    monkeypatch.setattr("backend.utils.audio.save_wav_pcm16", fake_save_audio)

    captured = {}

    def fake_get_speech_timestamps(*a, **k):
        captured.update(k)
        return [{"start": 0, "end": 16000}]

    monkeypatch.setattr(
        vad_module.silero_vad, "get_speech_timestamps", fake_get_speech_timestamps
    )

    success, _ = vad_module.mute_non_speech_segments(str(input_path), str(output_path))

    assert success is True
    assert captured["threshold"] == 0.8
    assert captured["min_speech_duration_ms"] == 123
    assert captured["min_silence_duration_ms"] == 456


# --- Live transcription characterization tests -------------------------------
# These pin the CURRENT observable behaviour of the seams about to be extracted
# from transcribe_segment_live_task: sequence gating accept/skip, audio
# buffering/concat, ASR result handling, persistence, diarisation (Meeting Edge)
# dispatch, and best-effort failure paths that must not crash the task.


def test_live_skips_when_upload_buffer_missing(monkeypatch, tmp_path):
    """A missing upload temp dir short-circuits with a skipped outcome metric.

    Sequence-gating seam: the task must bail before touching the live dir when
    the upload buffer is gone, recording a 'skipped'/'upload_buffer_missing'
    outcome rather than crashing or writing state.
    """
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    missing_dir = tmp_path / "nope"

    outcomes: list[dict] = []
    monkeypatch.setattr(
        lt,
        "_record_live_sequence_outcome_metric",
        lambda **kwargs: outcomes.append(kwargs),
    )
    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: missing_dir
    )

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    session = _FakeSession(recording)

    _run_live_task(monkeypatch, 99, 0, session)

    assert transcript.segments == []
    assert not missing_dir.exists()
    assert outcomes
    assert outcomes[-1]["outcome"] == "skipped"
    assert outcomes[-1]["reason"] == "upload_buffer_missing"


def test_live_already_consumed_sequence_is_skipped(monkeypatch, tmp_path):
    """A sequence below next_expected is recorded as skipped/already_consumed.

    Sequence-gating seam (sequence < next_expected): the late duplicate must
    not re-drain; it records the outcome in state and advances nothing.
    """
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "21"
    temp_dir.mkdir()
    live_dir = temp_dir / "live"
    live_dir.mkdir()
    lt.write_live_state(live_dir, {"next_expected": 5, "buffer_abs_start": 0.0})

    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    _make_segment_wav(temp_dir, 2, 2.0, audio_store)

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    session = _FakeSession(recording)

    _run_live_task(monkeypatch, 21, 2, session)

    assert transcript.segments == []
    state = lt.read_live_state(live_dir)
    assert state["next_expected"] == 5
    assert state["sequence_outcomes"]["2"] == {
        "outcome": "skipped",
        "reason": "already_consumed",
    }


def test_live_triggering_segment_missing_is_skipped(monkeypatch, tmp_path):
    """When the triggering segment file is absent the run drains nothing.

    Sequence-gating seam (sequence == next_expected but no file on disk): the
    defensive empty-run branch records skipped/triggering_segment_missing.
    """
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "22"
    temp_dir.mkdir()

    _patch_live_deps(monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}])
    # Deliberately do NOT create 0.wav: next_expected==0 but nothing on disk.

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    session = _FakeSession(recording)

    _run_live_task(monkeypatch, 22, 0, session)

    assert transcript.segments == []
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 0
    assert state["sequence_outcomes"]["0"] == {
        "outcome": "skipped",
        "reason": "triggering_segment_missing",
    }


def test_concat_live_audio_channels_appends_along_time(monkeypatch):
    """Audio-buffering seam: concat joins parts along the sample (time) axis."""
    import torch

    from backend.processing.live_audio_buffer import _concat_live_audio_channels

    part_a = torch.zeros((1, 3))
    part_b = torch.ones((1, 2))

    combined = _concat_live_audio_channels([part_a, part_b])

    assert combined.shape == (1, 5)
    assert combined[0].tolist() == [0.0, 0.0, 0.0, 1.0, 1.0]


def test_concat_live_audio_channels_expands_mono_to_match_channels():
    """Audio-buffering seam: a mono part is expanded to the max channel count."""
    import torch

    from backend.processing.live_audio_buffer import _concat_live_audio_channels

    mono = torch.zeros((1, 2))
    stereo = torch.ones((2, 2))

    combined = _concat_live_audio_channels([mono, stereo])

    assert combined.shape == (2, 4)


def test_mix_live_audio_channels_averages_channels():
    """Audio-buffering seam: mixing collapses channels to a mono mean."""
    import torch

    from backend.processing.live_transcribe import _mix_live_audio_channels

    stereo = torch.tensor([[0.0, 2.0], [2.0, 0.0]])

    mixed = _mix_live_audio_channels(stereo)

    assert mixed.tolist() == [1.0, 1.0]


def test_live_empty_asr_result_emits_no_segment(monkeypatch, tmp_path):
    """ASR-result seam: an empty engine result (nothing recognised) yields no
    provisional segment but still advances the lane cleanly (no crash)."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt
    from backend.processing import transcribe as transcribe_module

    temp_dir = tmp_path / "23"
    temp_dir.mkdir()

    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    _make_segment_wav(temp_dir, 0, 2.0, audio_store)

    # Engine returns an empty dict: no text, so no segment is emitted.
    monkeypatch.setattr(
        transcribe_module, "transcribe_audio", lambda path, config=None: {}
    )
    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    session = _FakeSession(recording)

    _run_live_task(monkeypatch, 23, 0, session)

    assert transcript.segments == []
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 1
    assert state["sequence_outcomes"]["0"]["outcome"] == "consumed"


def test_live_meeting_edge_dispatch_failure_is_best_effort(monkeypatch, tmp_path):
    """Diarisation-dispatch seam: a raising Meeting Edge dispatch must not crash
    the task, and the run must still complete and advance the lane."""
    from types import SimpleNamespace

    import backend.worker.tasks as tasks_module
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt

    temp_dir = tmp_path / "24"
    temp_dir.mkdir()

    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )

    audio_store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    # _patch_live_deps disables Meeting Edge; re-enable dispatch for this case so
    # the best-effort failure path is actually exercised.
    monkeypatch.setattr(
        live_persistence, "is_meeting_edge_enabled", lambda user_settings=None: True
    )

    def boom_delay(*args, **kwargs):
        raise RuntimeError("broker down")

    monkeypatch.setattr(
        tasks_module,
        "refresh_meeting_edge_task",
        SimpleNamespace(delay=boom_delay),
    )

    transcript = _FakeTranscript()
    recording = _FakeRecording(RecordingStatus.UPLOADING, transcript)
    recording.user = SimpleNamespace(settings={"enable_meeting_edge": True})
    session = _FakeSession(recording)

    _make_segment_wav(temp_dir, 0, 2.0, audio_store)

    # Must not raise even though dispatch fails.
    _run_live_task(monkeypatch, 24, 0, session)

    assert len(transcript.segments) == 1
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 1
    assert state["sequence_outcomes"]["0"]["outcome"] == "consumed"


# --- a live run that fails outright -------------------------------------------


def _three_chunk_lane(
    monkeypatch, tmp_path, recording_id, *, vad_fails_on=None, session_cls=None
):
    """Drive chunks 0-2 (2 s each, one 1 s speech region per run) through the
    live task. Each recognised region is labelled with the run that produced it
    and the number of samples the engine was handed. ``run_chunk(seq,
    readable=False)`` lands a chunk file whose audio cannot be read."""
    from backend.models.recording import RecordingStatus
    from backend.processing import live_transcribe as lt
    from backend.processing import transcribe as transcribe_module

    temp_dir = tmp_path / str(recording_id)
    temp_dir.mkdir()
    monkeypatch.setattr(
        lt, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    vad_calls = {"n": 0}

    def speech_map(audio):
        vad_calls["n"] += 1
        if vad_calls["n"] == vad_fails_on:
            raise RuntimeError("VAD crashed")
        return [{"start": 0.0, "end": 1.0}]

    audio_store = _patch_live_deps(monkeypatch, speech_map=speech_map)
    clip_samples: list[int] = []

    def transcribe(path, config=None):
        clip_samples.append(int(audio_store.read_audio(path).shape[-1]))
        text = f"run {vad_calls['n']}"
        return {"text": text, "segments": [{"start": 0.0, "end": 1.0e9, "text": text}]}

    monkeypatch.setattr(transcribe_module, "transcribe_audio", transcribe)

    transcript = _FakeTranscript()
    session = (session_cls or _FakeSession)(
        _FakeRecording(RecordingStatus.UPLOADING, transcript)
    )

    def run_chunk(seq, readable=True):
        if readable:
            _make_segment_wav(temp_dir, seq, 2.0, audio_store)
        else:
            (temp_dir / f"{seq}.wav").write_bytes(b"not audio")
        _run_live_task(monkeypatch, recording_id, seq, session)

    return transcript, temp_dir, run_chunk, clip_samples


def test_live_failed_run_keeps_later_timestamps_correct(monkeypatch, tmp_path):
    """A run that fails outright spends its audio: the carried buffer is not
    transcribed again, and the next chunk is stamped at its real time."""
    from backend.processing import live_transcribe as lt

    transcript, temp_dir, run_chunk, clip_samples = _three_chunk_lane(
        monkeypatch, tmp_path, 31, vad_fails_on=2
    )
    for seq in (0, 1, 2):
        run_chunk(seq)

    # Run 1 cuts at 1.0 s and carries chunk 0's last second. Run 2 fails after
    # combining that second with chunk 1 (3 s from 1.0 s), so chunk 2 begins at
    # 4.0 s. Advancing only next_expected stamped it 1.0 s, behind the replayed
    # buffer.
    assert [(s["start"], s["text"]) for s in transcript.segments] == [
        (0.0, "run 1"),
        (4.0, "run 3"),
    ]
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 3
    assert state["sequence_outcomes"]["1"]["outcome"] == "failed"
    # Run 3 got its 1 s region alone: no stale buffer, and no run-up, since the
    # failed run's audio no longer precedes it.
    assert clip_samples[1] == lt.LIVE_SAMPLE_RATE


def test_stale_epoch_keeps_carried_audio_and_retry_timestamps(monkeypatch, tmp_path):
    """A takeover rejects inference without moving its accepted carry or context."""
    import torch

    from backend.processing import live_transcribe as lt

    sessions = []

    class EpochSession(_FakeSession):
        def __init__(self, recording):
            super().__init__(recording)
            recording.capture_epoch = 0
            sessions.append(self)

    transcript, temp_dir, run_chunk, _ = _three_chunk_lane(
        monkeypatch, tmp_path, 34, session_cls=EpochSession
    )
    run_chunk(0)
    live_dir = temp_dir / "live"
    before_state = lt.read_live_state(live_dir)
    before_buffer = lt._read_live_audio_channels(str(live_dir / "buffer.wav"))
    before_context = lt._read_live_audio_channels(str(live_dir / "context.wav"))
    assert before_buffer.shape[-1] == lt.LIVE_SAMPLE_RATE
    persist = lt._persist_live_run
    superseded = False

    def resume_before_publication(**kwargs):
        nonlocal superseded
        if kwargs["sequence"] == 1 and not superseded:
            sessions[0]._recording.capture_epoch += 1
            superseded = True
        return persist(**kwargs)

    monkeypatch.setattr(lt, "_persist_live_run", resume_before_publication)
    run_chunk(1)
    assert len(transcript.segments) == 1
    assert lt.read_live_state(live_dir) == before_state
    assert torch.equal(
        lt._read_live_audio_channels(str(live_dir / "buffer.wav")), before_buffer
    )
    assert torch.equal(
        lt._read_live_audio_channels(str(live_dir / "context.wav")), before_context
    )
    assert not list(live_dir.glob(".carry-*"))

    run_chunk(1)
    run_chunk(2)
    assert [(row["start"], row["text"]) for row in transcript.segments] == [
        (0.0, "run 1"),
        (1.0, "run 3"),
        (2.0, "run 4"),
    ]
    state = lt.read_live_state(live_dir)
    assert state["next_expected"] == 3
    assert state["buffer_abs_start"] == 3.0
    assert state["buffer_len_s"] == 3.0
    assert (
        lt._read_live_audio_channels(str(live_dir / "buffer.wav")).shape[-1]
        == 3 * lt.LIVE_SAMPLE_RATE
    )


def test_live_failure_after_carry_over_keeps_the_carried_tail(monkeypatch, tmp_path):
    """A run that fails after carrying its tail into the next buffer (here while
    persisting utterances) keeps that buffer, so its audio is transcribed by the
    next run at the time it was spoken."""
    from backend.processing import live_transcribe as lt

    transcript, temp_dir, run_chunk, _ = _three_chunk_lane(monkeypatch, tmp_path, 32)
    persist = lt._persist_live_run
    persist_calls = {"n": 0}

    def persist_failing_second_run(**kwargs):
        persist_calls["n"] += 1
        if persist_calls["n"] == 2:
            raise RuntimeError("database went away")
        return persist(**kwargs)

    monkeypatch.setattr(lt, "_persist_live_run", persist_failing_second_run)

    run_chunk(0)
    run_chunk(1)
    # Run 2 combined chunk 0's last second with chunk 1 from 1.0 s, cut at 1.0 s
    # and carried the remaining 2 s (chunk 1) into the buffer from 2.0 s.
    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 2
    assert state["buffer_abs_start"] == 2.0
    assert (temp_dir / "live" / "buffer.wav").exists()

    run_chunk(2)

    assert [(s["start"], s["text"]) for s in transcript.segments] == [
        (0.0, "run 1"),
        (2.0, "run 3"),
    ]


def test_live_failure_keeps_the_lane_moving_when_the_timeline_cannot(
    monkeypatch, tmp_path
):
    """Moving the timeline touches files and the database; if that fails the
    advance of next_expected is already saved and the task still returns."""
    from backend.processing import live_run_failure
    from backend.processing import live_transcribe as lt

    _, temp_dir, run_chunk, _ = _three_chunk_lane(
        monkeypatch, tmp_path, 33, vad_fails_on=2
    )

    def disk_gone(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(live_run_failure, "end_of_failed_run", disk_gone)

    run_chunk(0)
    run_chunk(1)

    state = lt.read_live_state(temp_dir / "live")
    assert state["next_expected"] == 2
    assert state["sequence_outcomes"]["1"]["outcome"] == "failed"


def test_end_of_failed_run_reads_lengths_when_the_run_never_combined(tmp_path):
    """A run that failed while reading its audio takes its length from the WAV
    headers; an unreadable buffer falls back to the length saved with it, and an
    unreadable chunk to the duration the upload recorded."""
    import numpy as np
    import soundfile

    from backend.processing.live_run_failure import LiveRun, end_of_failed_run

    live_dir = tmp_path / "live"
    live_dir.mkdir()
    live_run = LiveRun(
        recording_id=1,
        sequence=3,
        run=[3, 4],
        temp_dir=tmp_path,
        live_dir=live_dir,
        buffer_path=str(live_dir / "buffer.wav"),
        context_path=str(live_dir / "context.wav"),
    )
    Path(live_run.buffer_path).write_bytes(b"not audio")
    soundfile.write(str(tmp_path / "3.wav"), np.zeros(32000), 16000)
    (tmp_path / "4.wav").write_bytes(b"not audio")
    state = {"buffer_abs_start": 10.0, "buffer_len_s": 0.5}

    next_start, next_buffer_len = end_of_failed_run(live_run, state, {3: 1990, 4: 1980})

    # 0.5 s saved for the buffer + 2.0 s from chunk 3's header + 1.98 s recorded
    # for chunk 4; the next run starts with no buffer.
    assert next_start == pytest.approx(14.48)
    assert next_buffer_len == 0.0


def test_live_run_failing_while_reading_audio_uses_saved_lengths(monkeypatch, tmp_path):
    """Driven through the task: run 2 cannot read chunk 1, so neither its audio
    nor its WAV header says how long it was, and the carried buffer's header is
    unreadable too. The lane uses the buffer length it saved at carry-over and
    the chunk duration recorded at upload, and chunk 2 lands at its real time."""
    from types import SimpleNamespace

    from backend.processing import live_transcribe as lt

    chunk_rows = [SimpleNamespace(sequence_no=n, duration_ms=2000) for n in (0, 1, 2)]

    class _SessionWithChunkRows(_FakeSession):
        def exec(self, statement, *args, **kwargs):
            rows = chunk_rows if "recording_audio_chunks" in str(statement) else []
            return SimpleNamespace(all=lambda: rows, first=lambda: None)

    transcript, temp_dir, run_chunk, _ = _three_chunk_lane(
        monkeypatch, tmp_path, 34, session_cls=_SessionWithChunkRows
    )

    run_chunk(0)
    assert lt.read_live_state(temp_dir / "live")["buffer_len_s"] == 1.0
    run_chunk(1, readable=False)
    state = lt.read_live_state(temp_dir / "live")
    # 1.0 s carried buffer + 2.0 s recorded for chunk 1, from 1.0 s.
    assert state["buffer_abs_start"] == 4.0
    assert state["sequence_outcomes"]["1"]["outcome"] == "failed"
    run_chunk(2)

    assert [s["start"] for s in transcript.segments] == [0.0, 4.0]


def test_live_failed_run_keeps_its_audio_when_the_state_cannot_be_saved(
    monkeypatch, tmp_path
):
    """The new state is written before the spent buffer is removed. If that
    write fails, the buffer stays, consistent with the state left on disk."""
    from backend.processing import live_transcribe as lt

    _, temp_dir, run_chunk, _ = _three_chunk_lane(
        monkeypatch, tmp_path, 35, vad_fails_on=2
    )
    run_chunk(0)
    saved = lt.read_live_state(temp_dir / "live")

    def disk_full(live_dir, state):
        raise OSError("no space left on device")

    monkeypatch.setattr(lt, "write_live_state", disk_full)
    run_chunk(1)

    assert (temp_dir / "live" / "buffer.wav").exists()
    assert lt.read_live_state(temp_dir / "live") == saved
