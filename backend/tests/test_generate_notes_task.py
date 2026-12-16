from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

import backend.worker.tasks as tasks_module
from backend.tests.sqlite_schemas import (
    DOCUMENT_PAGES_SCHEMA,
    DOCUMENTS_SCHEMA,
    RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA,
    SPEAKER_NAME_EVENTS_SCHEMA,
    TIMELINE_NOTES_SCHEMA,
)
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import acquire_run

# Generated notes are indexed for search, which embeds them (#689).
pytestmark = pytest.mark.usefixtures("stub_text_embedding")

BASE_SCHEMA = """
CREATE TABLE invitations (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    code VARCHAR NOT NULL,
    role VARCHAR NOT NULL,
    created_by_id INTEGER,
    expires_at DATETIME,
    max_uses INTEGER,
    used_count INTEGER NOT NULL,
    is_revoked BOOLEAN NOT NULL
);

CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    username VARCHAR NOT NULL,
    hashed_password VARCHAR NOT NULL,
    is_active BOOLEAN NOT NULL,
    is_superuser BOOLEAN NOT NULL,
    force_password_change BOOLEAN NOT NULL,
    role VARCHAR NOT NULL,
    token_version INTEGER NOT NULL,
    settings JSON,
    has_seen_demo_recording BOOLEAN NOT NULL,
    invitation_id INTEGER,
    ai_analysis_daily_limit INTEGER,
    legal_accepted_at DATETIME
);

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
);

CREATE TABLE transcripts (
    change_sequence BIGINT NOT NULL DEFAULT 0,
    settling_state JSON,
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER NOT NULL UNIQUE,
    text TEXT,
    segments JSON NOT NULL,
    language_detection JSON,
    notes TEXT,
    meeting_edge_focus TEXT,
    meeting_edge_payload JSON,
    meeting_edge_status VARCHAR NOT NULL DEFAULT 'idle',
    meeting_edge_error_message TEXT,
    meeting_edge_source_signature TEXT,
    speaker_name_suggestions JSON,
    notes_template_id INTEGER,
    notes_template_sections TEXT,
    notes_status VARCHAR NOT NULL,
    notes_progress VARCHAR(255),
    notes_run_id CHAR(32),
    notes_stale_documents BOOLEAN DEFAULT 0,
    notes_stale_background BOOLEAN NOT NULL DEFAULT 0,
    transcript_status VARCHAR NOT NULL,
    error_message TEXT,
    analytics_payload JSON,
    analytics_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    analytics_ai_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    analytics_ai_error_message TEXT,
    analytics_error_message TEXT
);

CREATE TABLE recording_speakers (
    embedding_version INTEGER,
    embedding_speech_seconds FLOAT,
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    public_id VARCHAR(36) NOT NULL,
    recording_id INTEGER NOT NULL,
    global_speaker_id INTEGER,
    diarization_label VARCHAR NOT NULL,
    local_name VARCHAR,
    name VARCHAR,
    speaker_status VARCHAR NOT NULL DEFAULT 'active',
    is_background BOOLEAN NOT NULL DEFAULT 0,
    background_edit_source VARCHAR(32),
    speaker_kind VARCHAR NOT NULL DEFAULT 'automated',
    snippet_start FLOAT,
    snippet_end FLOAT,
    voice_snippet_path VARCHAR,
    embedding JSON,
    color VARCHAR,
    merged_into_id INTEGER,
    processing_run_id INTEGER,
    last_speaker_correction_event_id INTEGER,
    last_diarization_window_result_id INTEGER,
    first_seen_ms INTEGER,
    last_seen_ms INTEGER,
    identity_confidence FLOAT,
    identity_locked BOOLEAN NOT NULL DEFAULT 0,
    name_last_edit_source VARCHAR(32),
    name_source VARCHAR(16)
);

CREATE TABLE context_chunks (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_id INTEGER,
    document_id INTEGER,
    document_page_id INTEGER,
    content TEXT,
    embedding JSON,
    meta JSON,
    embedding_version INTEGER
);

""" + ";\n\n".join(
    schema.strip().rstrip(";")
    for schema in (TIMELINE_NOTES_SCHEMA, SPEAKER_NAME_EVENTS_SCHEMA)
)


def _utc_now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _create_notes_task_database(
    tmp_path: Path,
    *,
    owner_settings: dict[str, Any],
    transcript_segments: list[dict[str, Any]] | None = None,
) -> Any:
    db_path = tmp_path / "notes-task.sqlite"
    engine = create_engine(f"sqlite:///{db_path}", future=True)
    now = _utc_now_naive()
    segments = transcript_segments or [
        {"start": 0.0, "end": 1.5, "speaker": "SPEAKER_00", "text": "Hello team."}
    ]

    with engine.begin() as connection:
        for statement in BASE_SCHEMA.strip().split(";\n\n"):
            connection.execute(text(statement))
        for schema in (DOCUMENTS_SCHEMA, DOCUMENT_PAGES_SCHEMA):
            connection.execute(text(schema))

        connection.execute(
            text(
                """
                INSERT INTO users (
                    id, created_at, updated_at, username, hashed_password,
                    is_active, is_superuser, force_password_change, role,
                    token_version, settings, has_seen_demo_recording,
                    invitation_id
                ) VALUES (
                    1, :now, :now, 'owner', 'hash', 1, 1, 0, 'owner',
                    0, :settings, 0, NULL
                )
                """
            ),
            {"now": now, "settings": json.dumps(owner_settings)},
        )
        connection.execute(
            text(
                """
                INSERT INTO recordings (
                    id, created_at, updated_at, name, public_id, meeting_uid,
                    audio_path, proxy_path, celery_task_id, duration_seconds,
                    file_size_bytes, status, client_status, upload_progress,
                    processing_progress, processing_step, processing_started_at,
                    processing_completed_at, is_archived, is_deleted, user_id
                ) VALUES (
                    1, :now, :now, 'Planning', 'public-recording-1',
                    'meeting-uid-1', '/tmp/audio.wav', NULL, NULL, 10.0,
                    1024, 'PROCESSED', NULL, 100, 100, 'Completed',
                    NULL, :now, 0, 0, 1
                )
                """
            ),
            {"now": now},
        )
        connection.execute(
            text(
                """
                INSERT INTO transcripts (
                    id, created_at, updated_at, recording_id, text, segments,
                    notes, notes_status, transcript_status, error_message
                ) VALUES (
                    1, :now, :now, 1, 'SPEAKER_00: Hello team.',
                    :segments, 'Existing notes', 'pending', 'completed',
                    'Previous failure'
                )
                """
            ),
            {"now": now, "segments": json.dumps(segments)},
        )
        for note_id, kind, body, anchor_ms in (
            (1, "head", "Remember the launch date", None),
            (2, "point", "Ask about QA", 1_000),
        ):
            connection.execute(
                text(
                    "INSERT INTO timeline_notes (id, created_at, updated_at, "
                    "public_id, recording_id, created_by_user_id, kind, body, "
                    "anchor_ms, revision) VALUES (:id, :now, :now, :public_id, 1, "
                    "1, :kind, :body, :anchor_ms, 1)"
                ),
                {
                    "id": note_id,
                    "now": now,
                    "public_id": f"note-{note_id}",
                    "kind": kind,
                    "body": body,
                    "anchor_ms": anchor_ms,
                },
            )

    return engine


def _run_generate_notes_task(
    engine: Any,
    notes_template_id: int | None = None,
    requested_by_user_id: int | None = None,
) -> None:
    # Dispatch now carries the claim acquired by the API rather than allowing
    # the worker to claim again. These worker tests supply that dispatch setup.
    with Session(engine) as session:
        transcript = acquire_run(session, 1, NOTES_RUN)
        assert transcript is not None
        token = str(transcript.notes_run_id)
        session.commit()
    tasks_module.generate_notes_task._session = None
    try:
        tasks_module.generate_notes_task.run(
            1, notes_template_id, requested_by_user_id, token
        )
    finally:
        if tasks_module.generate_notes_task._session is not None:
            tasks_module.generate_notes_task._session.close()
        tasks_module.generate_notes_task._session = None
        engine.dispose()


def test_generate_notes_task_completes_with_saved_provider_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_text_embedding,
) -> None:
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    engine = _create_notes_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "anthropic",
            "anthropic_model": "claude-test",
        },
    )
    captured: dict[str, Any] = {}

    class FakeLLM:
        def generate_meeting_notes(
            self,
            transcript: str,
            speaker_mapping: dict[str, str],
            prompt_template: str | None = None,
            timeout: int = 60,
            user_notes: str | None = None,
            meeting_context=None,
            output_language_instruction: str | None = None,
            notes_context=None,
        ) -> str:
            captured["transcript"] = transcript
            captured["speaker_mapping"] = speaker_mapping
            captured["timeout"] = timeout
            captured["user_notes"] = user_notes
            captured["meeting_context"] = meeting_context
            captured["output_language_instruction"] = output_language_instruction
            return "# Meeting Notes\n\n## Summary\nGenerated notes."

    def fake_get_llm_backend(
        provider: str, api_key=None, model=None, api_url=None, **kwargs
    ):
        calls = captured.setdefault("calls", [])
        calls.append(
            {
                "provider": provider,
                "api_key": api_key,
                "model": model,
                "api_url": api_url,
                **kwargs,
            }
        )
        return FakeLLM()

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend", fake_get_llm_backend
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_generate_notes_task(engine)

        with Session(verification_engine) as session:
            row = session.exec(
                text(
                    "SELECT notes, notes_status, error_message, processing_step, processing_progress, change_sequence FROM transcripts JOIN recordings ON transcripts.recording_id = recordings.id WHERE transcripts.id = 1"
                )
            ).one()
            chunks = session.exec(
                text("SELECT content, meta FROM context_chunks ORDER BY id")
            ).all()

        # The user's own notes follow the generated ones, in timeline order.
        assert row[0] == (
            "# Meeting Notes\n\n## Summary\nGenerated notes.\n\n## User Notes\n"
            "- [User] Remember the launch date\n"
            "- [User] 00:01 Ask about QA"
        )
        assert row[1] == "completed"
        assert row[2] is None
        assert row[3] == "Completed"
        assert row[4] == 100
        # Another tab's finished-page check sees the new notes.
        assert row[5] == 1
        primary_call = captured["calls"][0]
        assert primary_call["provider"] == "anthropic"
        assert primary_call["api_key"] == "sk-ant-valid"
        assert primary_call["model"] == "claude-test"
        assert captured["timeout"] == 300
        # The point note sits in the transcript after the line in progress;
        # the head note is in the notes section beside it.
        assert captured["transcript"].splitlines() == [
            "[00:00 - 00:01] SPEAKER_00: Hello team.",
            "[Note — owner]: Ask about QA",
        ]
        assert "Remember the launch date" in captured["user_notes"]
        assert "Ask about QA" not in captured["user_notes"]
        assert "English" in captured["output_language_instruction"]
        # The generated notes, without the user's own, are indexed for search.
        generated = "# Meeting Notes\n\n## Summary\nGenerated notes."
        assert stub_text_embedding.calls == [[generated]]
        assert [(chunk[0], json.loads(chunk[1])["source"]) for chunk in chunks] == [
            (generated, "notes")
        ]
    finally:
        verification_engine.dispose()


def test_generate_notes_task_sees_a_model_saved_after_the_worker_started(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #468. A prefork child keeps the config it forked with until
    something reloads it, so a model saved in Settings after the worker started
    was missing from every child that had not run a task that reloaded."""
    from celery.signals import task_prerun

    from backend.utils.config_manager import ConfigManager, config_manager

    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    # This process plays the worker child and loads the file before the model
    # is saved. Each attribute is set first so monkeypatch restores it.
    monkeypatch.setattr(config_manager, "config_path", str(config_path))
    monkeypatch.setattr(config_manager, "config", config_manager.config)
    monkeypatch.setattr(config_manager, "_loaded_stat", config_manager._loaded_stat)
    config_manager.reload(force=True)
    assert config_manager.get("anthropic_model") is None

    # A second manager plays the API process saving the model.
    ConfigManager(config_path=str(config_path)).save_values(
        {"anthropic_model": "claude-test"}
    )

    engine = _create_notes_task_database(tmp_path, owner_settings={})
    models: list[str | None] = []

    class FakeLLM:
        def generate_meeting_notes(self, transcript, speaker_mapping, **kwargs):
            return "# Meeting Notes"

    def fake_get_llm_backend(provider: str, api_key=None, model=None, **kwargs):
        models.append(model)
        return FakeLLM()

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend", fake_get_llm_backend
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        # What the Celery tracer does in the worker before the task body runs.
        task_prerun.send(
            sender=tasks_module.generate_notes_task,
            task_id="notes-1",
            task=tasks_module.generate_notes_task,
            args=(1,),
            kwargs={},
        )
        _run_generate_notes_task(engine)

        with Session(verification_engine) as session:
            row = session.exec(
                text("SELECT notes_status, error_message FROM transcripts WHERE id = 1")
            ).one()

        assert row[0] == "completed", row[1]
        assert models[0] == "claude-test"
    finally:
        verification_engine.dispose()


def test_generate_notes_task_writes_a_meeting_too_long_for_one_call_in_parts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: {})
    engine = _create_notes_task_database(
        tmp_path,
        owner_settings={"llm_provider": "ollama", "ollama_model": "qwen3:14b"},
    )
    refusal = ContextWindowExceededError("refused", prompt_tokens=40_000, window=8192)
    captured: dict[str, Any] = {}

    class FakeLLM:
        def generate_meeting_notes(self, transcript, speaker_mapping, **kwargs):
            raise refusal

        def generate_meeting_notes_in_parts(
            self, transcript, speaker_mapping, *, overflow, timeout, **kwargs
        ):
            captured["overflow"] = overflow
            captured["timeout"] = timeout
            captured["user_notes"] = kwargs["user_notes"]
            return "## Summary\nCombined notes."

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend",
        lambda *args, **kwargs: FakeLLM(),
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_generate_notes_task(engine)

        with Session(verification_engine) as session:
            row = session.exec(
                text(
                    "SELECT notes, notes_status FROM transcripts WHERE transcripts.id = 1"
                )
            ).one()

        assert row[0].startswith("## Summary\nCombined notes.\n\n## User Notes\n")
        assert row[1] == "completed"
        assert captured["overflow"] is refusal
        assert captured["timeout"] == 300
        assert "Remember the launch date" in captured["user_notes"]
    finally:
        verification_engine.dispose()


def test_a_label_copied_into_regenerated_notes_reads_as_the_prompt_named_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_text_embedding,
) -> None:
    """The prompt's speaker table maps each label to its name, and a model can
    copy a label from it into the prose. The notes, and their search index,
    say what the transcript says instead (#1197)."""
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: {})
    engine = _create_notes_task_database(
        tmp_path,
        owner_settings={"llm_provider": "ollama", "ollama_model": "qwen3:14b"},
        transcript_segments=[
            {"start": 0.0, "end": 1.5, "speaker": "N:L0", "text": "Hello team."},
            {"start": 1.5, "end": 3.0, "speaker": "N:L1", "text": "Morning."},
        ],
    )
    with engine.begin() as connection:
        connection.execute(text(RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA))
        for speaker_id, label, local_name, name in (
            (1, "N:L0", None, "Speaker 1"),
            (2, "N:L1", "Alice Example", None),
        ):
            connection.execute(
                text(
                    "INSERT INTO recording_speakers (id, created_at, updated_at, "
                    "public_id, recording_id, diarization_label, local_name, name) "
                    "VALUES (:id, :now, :now, :public_id, 1, :label, :local, :name)"
                ),
                {
                    "id": speaker_id,
                    "now": _utc_now_naive(),
                    "public_id": f"rs-{speaker_id}",
                    "label": label,
                    "local": local_name,
                    "name": name,
                },
            )

    class FakeLLM:
        def generate_meeting_notes(self, transcript, speaker_mapping, **kwargs):
            return "## Summary\nN:L0 greeted N:L1."

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend",
        lambda *args, **kwargs: FakeLLM(),
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_generate_notes_task(engine)

        with Session(verification_engine) as session:
            notes = session.exec(
                text("SELECT notes FROM transcripts WHERE transcripts.id = 1")
            ).one()[0]

        assert notes.startswith(
            "## Summary\nSpeaker 1 greeted Alice Example.\n\n## User Notes\n"
        )
        assert stub_text_embedding.calls == [
            ["## Summary\nSpeaker 1 greeted Alice Example."]
        ]
    finally:
        verification_engine.dispose()


def test_generate_notes_task_marks_missing_model_as_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    engine = _create_notes_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "anthropic",
        },
    )

    def fail_if_called(*args, **kwargs):
        raise AssertionError(
            "LLM backend should not be created when the model is missing"
        )

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend", fail_if_called
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_generate_notes_task(engine)

        with Session(verification_engine) as session:
            row = session.exec(
                text(
                    "SELECT notes, notes_status, error_message FROM transcripts WHERE id = 1"
                )
            ).one()

        assert row[0] == "Existing notes"
        assert row[1] == "error"
        assert row[2] == "No model selected for anthropic"
    finally:
        verification_engine.dispose()


def test_generate_notes_task_uses_canonical_segments_when_projection_is_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: {})
    engine = _create_notes_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "anthropic",
            "anthropic_api_key": "sk-ant-valid",
            "anthropic_model": "claude-test",
        },
        transcript_segments=[],
    )
    captured: dict[str, Any] = {}
    canonical_segments = [
        {"start": 0.0, "end": 1.5, "speaker": "SPEAKER_00", "text": "Canonical hello."},
        {
            "start": 1.5,
            "end": 3.0,
            "speaker": "SPEAKER_00",
            "text": "Canonical follow up.",
        },
    ]

    class FakeLLM:
        def generate_meeting_notes(
            self,
            transcript: str,
            speaker_mapping: dict[str, str],
            prompt_template: str | None = None,
            timeout: int = 60,
            user_notes: str | None = None,
            meeting_context=None,
            output_language_instruction: str | None = None,
            notes_context=None,
        ) -> str:
            captured["transcript"] = transcript
            captured["speaker_mapping"] = speaker_mapping
            return "# Canonical Notes"

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(
        tasks_module,
        "build_transcript_segments_for_read",
        lambda *args, **kwargs: [dict(segment) for segment in canonical_segments],
    )
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend",
        lambda *args, **kwargs: FakeLLM(),
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_generate_notes_task(engine)

        with Session(verification_engine) as session:
            row = session.exec(
                text("SELECT notes, notes_status FROM transcripts WHERE id = 1")
            ).one()

        assert row[0].startswith("# Canonical Notes\n\n## User Notes\n")
        assert row[1] == "completed"
        assert "Canonical hello." in captured["transcript"]
        assert "Canonical follow up." in captured["transcript"]
    finally:
        verification_engine.dispose()


_ASR_FAILURE = (
    "Transcription failed: the GPU ran out of memory (CUDA out of memory) while "
    "running parakeet."
)


def _fail_the_transcription(engine: Any) -> None:
    """Leave the transcript as a failed transcription with live text on it."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE transcripts SET transcript_status = 'error', "
                "error_message = :failure WHERE recording_id = 1"
            ),
            {"failure": _ASR_FAILURE},
        )


def _transcript_status_and_error(engine: Any) -> tuple[str, str, str]:
    verification_engine = create_engine(str(engine.url), future=True)
    try:
        with Session(verification_engine) as session:
            row = session.exec(
                text(
                    "SELECT notes_status, transcript_status, error_message "
                    "FROM transcripts WHERE id = 1"
                )
            ).one()
        return tuple(row)
    finally:
        verification_engine.dispose()


def test_notes_task_skips_a_recording_whose_transcription_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The API refuses notes for a failed transcription; a task queued before
    the failure leaves the notes and the transcription failure untouched."""
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    engine = _create_notes_task_database(
        tmp_path,
        owner_settings={"llm_provider": "anthropic", "anthropic_model": "claude-test"},
    )
    _fail_the_transcription(engine)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("No LLM call for a failed transcription")

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend", fail_if_called
    )

    _run_generate_notes_task(engine)

    assert _transcript_status_and_error(engine) == ("pending", "error", _ASR_FAILURE)


def test_regenerated_notes_follow_the_recordings_language(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ "Same as transcription" follows the recording's own language over the
    owner's when notes are generated again (#671)."""
    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    engine = _create_notes_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "anthropic",
            "anthropic_model": "claude-test",
            "notes_language": "same_as_transcription",
            "transcription_language": "de",
        },
    )
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE recordings SET transcription_language = 'fr' WHERE id = 1")
        )
    captured: dict[str, Any] = {}

    class FakeLLM:
        def generate_meeting_notes(self, transcript, speaker_mapping, **kwargs) -> str:
            captured["instruction"] = kwargs["output_language_instruction"]
            return "# Notes\n\n## Résumé\nNotes."

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend",
        lambda *a, **k: FakeLLM(),
    )

    _run_generate_notes_task(engine)

    assert "in French." in captured["instruction"]


def test_notes_asked_for_by_an_editor_run_on_the_editors_ai_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_text_embedding,
) -> None:
    """A shared meeting's editor runs the notes on their own AI settings (and
    their own subscription, when they connected one), not the owner's."""
    import backend.worker.tasks.intelligence as intelligence

    monkeypatch.setattr(tasks_module.config_manager, "get_all", lambda: {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    engine = _create_notes_task_database(
        tmp_path,
        owner_settings={"llm_provider": "anthropic", "anthropic_model": "claude-test"},
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO users (
                    id, created_at, updated_at, username, hashed_password,
                    is_active, is_superuser, force_password_change, role,
                    token_version, settings, has_seen_demo_recording,
                    invitation_id
                ) VALUES (
                    2, :now, :now, 'editor', 'hash', 1, 0, 0, 'user',
                    0, :settings, 0, NULL
                )
                """
            ),
            {"now": "2026-11-26 10:00:00", "settings": json.dumps({"tone": "editor"})},
        )
    asked_for: list[tuple[int | None, dict[str, Any]]] = []
    real_resolve = intelligence.resolve_llm_config

    def recording_resolve(session, user_settings=None, *args, user_id=None, **kwargs):
        asked_for.append((user_id, dict(user_settings or {})))
        return real_resolve(session, user_settings, *args, user_id=user_id, **kwargs)

    class FakeLLM:
        def generate_meeting_notes(self, *args, **kwargs) -> str:
            return "# Notes\n\nWritten for the editor."

    monkeypatch.setattr(intelligence, "resolve_llm_config", recording_resolve)
    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(
        "backend.processing.llm_backends.factory.get_llm_backend",
        lambda *args, **kwargs: FakeLLM(),
    )

    _run_generate_notes_task(engine, None, 2)

    assert asked_for == [(2, {"tone": "editor"})]
