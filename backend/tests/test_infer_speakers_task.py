from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

import backend.utils.llm_config as llm_config_module
import backend.worker.tasks as tasks_module
from backend.tests.sqlite_schemas import (
    RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA,
    SPEAKER_NAME_EVENTS_SCHEMA,
    TIMELINE_NOTES_SCHEMA,
    TRANSCRIPT_UTTERANCES_SCHEMA,
)
from backend.utils.meeting_notes import MeetingEventContext
from backend.utils.speaker_name_suggestions import (
    SpeakerInferenceResult,
    SpeakerInferenceSuggestion,
    SpeakerSuggestionEvidenceSpan,
    build_mapping_based_speaker_suggestions,
    detect_rule_based_speaker_suggestions,
)

BASE_SCHEMA = """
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

CREATE TABLE recording_speaker_aliases (
    id INTEGER PRIMARY KEY,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    recording_speaker_id INTEGER NOT NULL,
    alias_type VARCHAR NOT NULL,
    alias_value VARCHAR(255) NOT NULL,
    source_run_id INTEGER,
    active BOOLEAN NOT NULL DEFAULT 1,
    valid_from_ms INTEGER,
    valid_to_ms INTEGER,
    confidence FLOAT
);

""" + TIMELINE_NOTES_SCHEMA.strip().rstrip(";")


def _utc_now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _create_infer_speakers_task_database(
    tmp_path: Path,
    *,
    owner_settings: dict[str, Any],
    transcript_segments: list[dict[str, Any]] | None = None,
) -> Any:
    db_path = tmp_path / "infer-speakers-task.sqlite"
    engine = create_engine(f"sqlite:///{db_path}", future=True)
    now = _utc_now_naive()
    segments = transcript_segments or [
        {"start": 0.0, "end": 1.5, "speaker": "SPEAKER_00", "text": "Hello team."},
        {
            "start": 1.5,
            "end": 4.0,
            "speaker": "SPEAKER_01",
            "text": "The rollout is on Friday.",
        },
    ]

    with engine.begin() as connection:
        for statement in BASE_SCHEMA.strip().split(";\n\n"):
            connection.execute(text(statement))
        connection.execute(text(RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA))
        connection.execute(text(TRANSCRIPT_UTTERANCES_SCHEMA))
        connection.execute(text(SPEAKER_NAME_EVENTS_SCHEMA))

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
                    1024, 'PROCESSING', NULL, 100, 100, 'Inferring speakers...',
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
                    1, :now, :now, 1, 'Transcript text', :segments,
                    NULL, 'completed', 'completed', NULL
                )
                """
            ),
            {"now": now, "segments": json.dumps(segments)},
        )
        for note_id, kind, body, anchor_ms in (
            (1, "head", "Remember the launch date", None),
            (2, "point", "That was Alex", 1_000),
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
        connection.execute(
            text(
                """
                INSERT INTO recording_speakers (
                    id, created_at, updated_at, public_id, recording_id, global_speaker_id,
                    diarization_label, local_name, name, snippet_start,
                    snippet_end, voice_snippet_path, embedding, color,
                    merged_into_id
                ) VALUES (
                    1, :now, :now, 'recording-speaker-1', 1, NULL, 'SPEAKER_00', NULL, 'Speaker 1',
                    NULL, NULL, NULL, NULL, NULL, NULL
                )
                """
            ),
            {"now": now},
        )
        connection.execute(
            text(
                """
                INSERT INTO recording_speakers (
                    id, created_at, updated_at, public_id, recording_id, global_speaker_id,
                    diarization_label, local_name, name, snippet_start,
                    snippet_end, voice_snippet_path, embedding, color,
                    merged_into_id
                ) VALUES (
                    2, :now, :now, 'recording-speaker-2', 1, NULL, 'SPEAKER_01', NULL, 'Dana',
                    NULL, NULL, NULL, NULL, NULL, NULL
                )
                """
            ),
            {"now": now},
        )

    return engine


def _run_infer_speakers_task(engine: Any) -> None:
    tasks_module.infer_speakers_task._session = None
    try:
        tasks_module.infer_speakers_task.run(1)
    finally:
        if tasks_module.infer_speakers_task._session is not None:
            tasks_module.infer_speakers_task._session.close()
        tasks_module.infer_speakers_task._session = None
        engine.dispose()


def test_speaker_suggestion_prompt_lists_only_the_eligible_labels() -> None:
    from backend.processing.llm_services import LLMBackend

    prompt = LLMBackend.build_speaker_suggestion_prompt(
        None, "SPEAKER_00: Hello.", ["SPEAKER_01"]
    )

    assert "evidence-backed speaker name suggestions" in prompt
    # Composed, not substituted: the eligible-label block is rendered content, so
    # an unfilled placeholder can no longer reach a provider.
    assert "Only return suggestions for these diarization labels:" in prompt
    assert "- SPEAKER_01" in prompt
    assert "{" not in prompt.split("# Required JSON Schema")[0]


def test_rule_based_speaker_suggestions_ignore_non_name_this_is_phrase() -> None:
    result = detect_rule_based_speaker_suggestions(
        [
            {
                "start": 0.0,
                "end": 8.0,
                "speaker": "SPEAKER_00",
                "text": (
                    "So this is the same thing that happened with Tesla's full "
                    "self drive."
                ),
            }
        ],
        ["SPEAKER_00"],
    )

    assert result.suggestions == ()


def _rule_based_names(line: str, attendees: list[str] | None = None) -> list[str]:
    result = detect_rule_based_speaker_suggestions(
        [{"start": 0.0, "end": 4.0, "speaker": "SPEAKER_00", "text": line}],
        ["SPEAKER_00"],
        MeetingEventContext(attendees=attendees) if attendees is not None else None,
    )
    return [suggestion.suggested_name for suggestion in result.suggestions]


@pytest.mark.parametrize(
    "line",
    [
        "Okay, I'm going to share my screen now.",
        "I am not sure about that.",
        "I'm sorry, go ahead.",
        "Just here to listen today.",
        "Generally speaking, the rollout went fine.",
        "I'm here.",
        "So this is Tom's laptop.",
        "So this is Tom’s laptop.",
        "I’m going to share my screen now.",
        "I'M GOING TO SHARE MY SCREEN.",
        # A line starts with a capital in any cased transcript, so "X here" and
        # "X speaking" only count when the cue closes the clause.
        "But here's the thing.",
        "Anybody here?",
        "Click here to open it.",
        # Even when the cue closes the clause, a line-start capital cannot tell
        # a name from an imperative or an adverb, so without a linked attendee
        # to match these name no one, a real "Priya here." included.
        "Click here.",
        "Sign here.",
        "Click here, then pick the file.",
        "Broadly speaking, it went fine.",
        "Realistically speaking, no.",
        "Priya here.",
        "Tom speaking, can everyone hear me?",
        # Lowercase transcripts carry no capitalisation evidence, so the rule
        # makes no suggestion rather than guessing.
        "hi, i'm priya.",
    ],
)
def test_rule_based_speaker_suggestions_reject_non_name_introductions(
    line: str,
) -> None:
    assert _rule_based_names(line) == []


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Hi, I'm Priya.", ["Priya"]),
        ("Hi, I’m Priya.", ["Priya"]),
        ("And my name is Priya Shah.", ["Priya Shah"]),
        ("Morning, this is Tom from finance.", ["Tom"]),
        ("THIS IS TOM HERE.", ["Tom"]),
        ("This Is Priya Shah Speaking.", ["Priya Shah"]),
        ("I'm going to start, so hi, I'm Priya.", ["Priya"]),
        # Unpunctuated, the rejected capture runs on into the real introduction.
        ("I'm Sorry I'm Priya.", ["Priya"]),
        ("Hi, my name is Tom and I'm a product manager.", ["Tom"]),
        ("I'm an engineer, my name is Priya.", ["Priya"]),
        (
            "My name is Priya Shah, and I'm an engineer on the platform team.",
            ["Priya Shah"],
        ),
    ],
)
def test_rule_based_speaker_suggestions_keep_real_introductions(
    line: str, expected: list[str]
) -> None:
    assert _rule_based_names(line) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Priya here, can you hear me?", ["Priya Shah"]),
        ("Priya here.", ["Priya Shah"]),
        ("Tom speaking, can everyone hear me?", ["Tom Reed"]),
        ("Click here.", []),
        ("Broadly speaking, it went fine.", []),
    ],
)
def test_line_start_self_identification_names_only_a_linked_attendee(
    line: str, expected: list[str]
) -> None:
    assert _rule_based_names(line, ["Priya Shah", "Tom Reed"]) == expected


def test_line_start_self_identification_still_corroborates_the_models_name() -> None:
    # Without a calendar link the rule names no one from "Priya here.", but when
    # the model has already named the speaker Priya, the line is still evidence.
    result = build_mapping_based_speaker_suggestions(
        {"SPEAKER_00": "Priya"},
        segments=[
            {"start": 0.0, "end": 2.0, "speaker": "SPEAKER_00", "text": "Priya here."}
        ],
        eligible_labels=["SPEAKER_00"],
    )

    (suggestion,) = result.suggestions
    assert suggestion.suggested_name == "Priya"
    assert "self_identification" in suggestion.signals
    assert suggestion.confidence == 0.95


def test_infer_speakers_task_updates_speakers_and_restores_recording_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _create_infer_speakers_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "openai",
            "openai_api_key": "sk-openai-valid",
            "openai_model": "gpt-test",
        },
    )
    captured: dict[str, Any] = {}

    class FakeLLM:
        def infer_speaker_suggestions(
            self,
            transcript: str,
            prompt_template: str | None = None,
            timeout: int = 60,
            user_notes: str | None = None,
            meeting_context=None,
            eligible_labels=None,
        ) -> SpeakerInferenceResult:
            captured["transcript"] = transcript
            captured["timeout"] = timeout
            captured["user_notes"] = user_notes
            captured["meeting_context"] = meeting_context
            captured["eligible_labels"] = tuple(eligible_labels or ())
            return SpeakerInferenceResult(
                (
                    SpeakerInferenceSuggestion(
                        diarization_label="SPEAKER_00",
                        suggested_name="Alex",
                        confidence=0.92,
                        rationale="The speaker introduces themselves as Alex.",
                        evidence_spans=(
                            SpeakerSuggestionEvidenceSpan(
                                quote="Hello team.",
                                reason="self_introduction",
                                start_seconds=0.0,
                                end_seconds=1.5,
                            ),
                        ),
                    ),
                )
            )

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(llm_config_module.config_manager, "get_all", lambda: {})
    monkeypatch.setattr(
        tasks_module, "_llm_backend_from_config", lambda config: FakeLLM()
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_infer_speakers_task(engine)

        with Session(verification_engine) as session:
            row = session.exec(
                text(
                    "SELECT status, processing_step, processing_progress, name FROM recordings WHERE id = 1"
                )
            ).one()
            speaker_rows = session.exec(
                text(
                    "SELECT diarization_label, local_name, name, identity_confidence, identity_locked FROM recording_speakers WHERE recording_id = 1 ORDER BY diarization_label"
                )
            ).all()
            name_sources = dict(
                session.exec(
                    text(
                        "SELECT diarization_label, name_source FROM recording_speakers WHERE recording_id = 1"
                    )
                ).all()
            )
            raw_suggestions = session.exec(
                text(
                    "SELECT speaker_name_suggestions FROM transcripts WHERE recording_id = 1"
                )
            ).one()[0]
            suggestions = (
                json.loads(raw_suggestions)
                if isinstance(raw_suggestions, str)
                else raw_suggestions
            )

        assert row[0] == "PROCESSED"
        assert row[1] == "Completed"
        assert row[2] == 100
        assert {
            label: (local_name, name) for label, local_name, name, _, _ in speaker_rows
        } == {
            # Pending: the row keeps its "Speaker N" for Not {name}.
            "SPEAKER_00": ("Alex", "Speaker 1"),
            "SPEAKER_01": (None, "Dana"),
        }
        confidence_by_label = {
            label: (identity_confidence, bool(identity_locked))
            for label, _, _, identity_confidence, identity_locked in speaker_rows
        }
        # The pending name records the model confidence and never locks.
        assert confidence_by_label["SPEAKER_00"] == (0.92, False)
        assert name_sources == {"SPEAKER_00": "llm", "SPEAKER_01": None}
        assert len(suggestions) == 1
        assert suggestions[0]["diarization_label"] == "SPEAKER_00"
        assert suggestions[0]["suggested_name"] == "Alex"
        # The name shows at once but waits for the user's confirmation.
        assert suggestions[0]["status"] == "pending"
        assert suggestions[0]["resolution_reason"] is None
        assert "SPEAKER_00 - Hello team." in captured["transcript"]
        assert "SPEAKER_01 - The rollout is on Friday." in captured["transcript"]
        # This transcript carries no notes, so the section lists them all.
        assert captured["user_notes"].endswith(
            "\n\nRemember the launch date\n00:01 That was Alex"
        )
        assert captured["timeout"] == 60
        assert captured["eligible_labels"] == ("SPEAKER_00",)
    finally:
        verification_engine.dispose()


def test_infer_speakers_task_uses_llm_for_self_intro_labels_when_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _create_infer_speakers_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "openai",
            "openai_api_key": "sk-openai-valid",
            "openai_model": "gpt-test",
        },
        transcript_segments=[
            {
                "start": 0.0,
                "end": 2.2,
                "speaker": "SPEAKER_00",
                "text": "Hi everyone, I'm Alex from product.",
            },
        ],
    )
    captured: dict[str, Any] = {}

    class FakeLLM:
        def infer_speaker_suggestions(
            self,
            transcript: str,
            prompt_template: str | None = None,
            timeout: int = 60,
            user_notes: str | None = None,
            meeting_context=None,
            eligible_labels=None,
        ) -> SpeakerInferenceResult:
            captured["eligible_labels"] = tuple(eligible_labels or ())
            return SpeakerInferenceResult(
                (
                    SpeakerInferenceSuggestion(
                        diarization_label="SPEAKER_00",
                        suggested_name="Alex",
                        confidence=0.91,
                        rationale="The model identified a self-introduction.",
                        evidence_spans=(
                            SpeakerSuggestionEvidenceSpan(
                                quote="Hi everyone, I'm Alex from product.",
                                reason="self_introduction",
                                start_seconds=0.0,
                                end_seconds=2.2,
                            ),
                        ),
                        source="llm",
                    ),
                )
            )

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(llm_config_module.config_manager, "get_all", lambda: {})
    monkeypatch.setattr(
        tasks_module, "_llm_backend_from_config", lambda config: FakeLLM()
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_infer_speakers_task(engine)

        with Session(verification_engine) as session:
            raw_suggestions = session.exec(
                text(
                    "SELECT speaker_name_suggestions FROM transcripts WHERE recording_id = 1"
                )
            ).one()[0]
            suggestions = (
                json.loads(raw_suggestions)
                if isinstance(raw_suggestions, str)
                else raw_suggestions
            )

        assert captured["eligible_labels"] == ("SPEAKER_00",)
        assert len(suggestions) == 1
        assert suggestions[0]["suggested_name"] == "Alex"
        assert suggestions[0]["source"] == "llm"
        assert suggestions[0]["provider"] == "openai"
        # The name shows at once but waits for the user's confirmation.
        assert suggestions[0]["status"] == "pending"
        assert suggestions[0]["resolution_reason"] is None
    finally:
        verification_engine.dispose()


def test_infer_speakers_task_supersedes_pending_suggestion_omitted_by_llm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _create_infer_speakers_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "openai",
            "openai_api_key": "sk-openai-valid",
            "openai_model": "gpt-test",
        },
        transcript_segments=[
            {
                "start": 0.0,
                "end": 4.0,
                "speaker": "SPEAKER_00",
                "text": "So this is the same thing that happened before.",
            },
        ],
    )
    stale_suggestion = [
        {
            "id": "stale-suggestion-1",
            "diarization_label": "SPEAKER_00",
            "speaker_display_name": "Speaker 1",
            "suggested_name": "The Same Thing",
            "confidence": 0.97,
            "rationale": "Detected a self-introduction in the transcript.",
            "evidence_spans": [
                {
                    "quote": "So this is the same thing that happened before.",
                    "reason": "self_introduction",
                    "start_seconds": 0.0,
                    "end_seconds": 4.0,
                }
            ],
            "signals": ["self_introduction"],
            "source": "deterministic_rule",
            "origin": "automatic_meeting_intelligence",
            "provider": None,
            "recording_speaker_id": 1,
            "status": "pending",
            "created_at": "2026-05-26T12:01:00+00:00",
            "updated_at": "2026-05-26T12:01:00+00:00",
            "resolved_at": None,
            "resolution_reason": None,
            "resolution_actor_user_id": None,
            "suggested_global_speaker_id": None,
        }
    ]

    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE transcripts SET speaker_name_suggestions = :suggestions "
                "WHERE recording_id = 1"
            ),
            {"suggestions": json.dumps(stale_suggestion)},
        )

    class FakeLLM:
        def infer_speaker_suggestions(
            self,
            transcript: str,
            prompt_template: str | None = None,
            timeout: int = 60,
            user_notes: str | None = None,
            meeting_context=None,
            eligible_labels=None,
        ) -> SpeakerInferenceResult:
            return SpeakerInferenceResult()

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(llm_config_module.config_manager, "get_all", lambda: {})
    monkeypatch.setattr(
        tasks_module, "_llm_backend_from_config", lambda config: FakeLLM()
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_infer_speakers_task(engine)

        with Session(verification_engine) as session:
            raw_suggestions = session.exec(
                text(
                    "SELECT speaker_name_suggestions FROM transcripts WHERE recording_id = 1"
                )
            ).one()[0]
            suggestions = (
                json.loads(raw_suggestions)
                if isinstance(raw_suggestions, str)
                else raw_suggestions
            )

        assert len(suggestions) == 1
        assert suggestions[0]["suggested_name"] == "The Same Thing"
        assert suggestions[0]["status"] == "superseded"
        assert suggestions[0]["resolution_reason"] == "manual_retry_omitted_by_llm"
    finally:
        verification_engine.dispose()


def test_infer_speakers_task_skips_without_complete_llm_configuration_and_restores_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _create_infer_speakers_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "openai",
            "openai_api_key": "sk-openai-valid",
        },
    )

    def fail_if_called(_config):
        raise AssertionError(
            "LLM backend should not be created when model configuration is missing"
        )

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(llm_config_module.config_manager, "get_all", lambda: {})
    monkeypatch.setattr(tasks_module, "_llm_backend_from_config", fail_if_called)

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_infer_speakers_task(engine)

        with Session(verification_engine) as session:
            recording_row = session.exec(
                text("SELECT status, processing_step FROM recordings WHERE id = 1")
            ).one()
            speaker_rows = session.exec(
                text(
                    "SELECT diarization_label, name FROM recording_speakers WHERE recording_id = 1 ORDER BY diarization_label"
                )
            ).all()
            raw_suggestions = session.exec(
                text(
                    "SELECT speaker_name_suggestions FROM transcripts WHERE recording_id = 1"
                )
            ).one()[0]
            suggestions = (
                json.loads(raw_suggestions)
                if isinstance(raw_suggestions, str)
                else raw_suggestions
            )

        assert recording_row[0] == "PROCESSED"
        assert recording_row[1] == "Completed"
        assert dict(speaker_rows) == {
            "SPEAKER_00": "Speaker 1",
            "SPEAKER_01": "Dana",
        }
        assert suggestions in (None, [])
    finally:
        verification_engine.dispose()


def test_infer_speakers_task_leaves_a_failed_transcription_in_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retrying speaker inference must not relabel a failed ASR run as finished."""
    engine = _create_infer_speakers_task_database(tmp_path, owner_settings={})
    failure = "Transcription failed: the GPU ran out of memory (CUDA out of memory)"
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE transcripts SET transcript_status = 'error', "
                "error_message = :failure, segments = '[]', text = '' "
                "WHERE recording_id = 1"
            ),
            {"failure": failure},
        )

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(llm_config_module.config_manager, "get_all", lambda: {})

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_infer_speakers_task(engine)

        with Session(verification_engine) as session:
            recording_row = session.exec(
                text(
                    "SELECT status, processing_step, client_status "
                    "FROM recordings WHERE id = 1"
                )
            ).one()

        assert tuple(recording_row) == ("ERROR", failure, "IDLE")
    finally:
        verification_engine.dispose()


@pytest.mark.parametrize(
    ("status", "client_status"),
    [("UPLOADING", "RECORDING"), ("PAUSED", "PAUSED"), ("QUEUED", "IDLE")],
)
def test_infer_speakers_task_never_finishes_a_recording_it_does_not_hold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    client_status: str,
) -> None:
    """Issue #832: a run that found a live capture handed it back as PROCESSED,
    which ended the capture before its audio was assembled. The API holds the
    recording in PROCESSING for a run; any other status is someone else's."""
    engine = _create_infer_speakers_task_database(tmp_path, owner_settings={})
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE recordings SET status = :status, client_status = :client, "
                "processing_step = NULL WHERE id = 1"
            ),
            {"status": status, "client": client_status},
        )

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(llm_config_module.config_manager, "get_all", lambda: {})

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_infer_speakers_task(engine)

        with Session(verification_engine) as session:
            recording_row = session.exec(
                text(
                    "SELECT status, client_status, processing_step, "
                    "first_processed_at FROM recordings WHERE id = 1"
                )
            ).one()

        assert tuple(recording_row) == (status, client_status, None, None)
    finally:
        verification_engine.dispose()


def test_infer_speakers_task_persists_rule_based_self_intro_without_llm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _create_infer_speakers_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "openai",
        },
        transcript_segments=[
            {
                "start": 0.0,
                "end": 2.2,
                "speaker": "SPEAKER_00",
                "text": "Hi everyone, I'm Alex from product.",
            },
            {
                "start": 2.2,
                "end": 4.0,
                "speaker": "SPEAKER_01",
                "text": "The rollout is on Friday.",
            },
        ],
    )

    def fail_if_called(_config):
        raise AssertionError(
            "LLM backend should not be created when model configuration is missing"
        )

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(llm_config_module.config_manager, "get_all", lambda: {})
    monkeypatch.setattr(tasks_module, "_llm_backend_from_config", fail_if_called)

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_infer_speakers_task(engine)

        with Session(verification_engine) as session:
            raw_suggestions = session.exec(
                text(
                    "SELECT speaker_name_suggestions FROM transcripts WHERE recording_id = 1"
                )
            ).one()[0]
            suggestions = (
                json.loads(raw_suggestions)
                if isinstance(raw_suggestions, str)
                else raw_suggestions
            )

        assert len(suggestions) == 1
        assert suggestions[0]["diarization_label"] == "SPEAKER_00"
        assert suggestions[0]["suggested_name"] == "Alex"
        assert suggestions[0]["source"] == "deterministic_rule"
        # The name shows at once but waits for the user's confirmation.
        assert suggestions[0]["status"] == "pending"
        assert suggestions[0]["resolution_reason"] is None
        assert suggestions[0]["evidence_spans"][0]["reason"] == "self_introduction"
    finally:
        verification_engine.dispose()


def test_infer_speakers_task_uses_canonical_segments_when_projection_is_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _create_infer_speakers_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "openai",
            "openai_api_key": "sk-openai-valid",
            "openai_model": "gpt-test",
        },
        transcript_segments=[],
    )
    captured: dict[str, Any] = {}
    canonical_segments = [
        {"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00", "text": "Canonical intro."},
        {
            "start": 1.0,
            "end": 2.5,
            "speaker": "SPEAKER_01",
            "text": "Canonical rollout plan.",
        },
    ]

    class FakeLLM:
        def infer_speaker_suggestions(
            self,
            transcript: str,
            prompt_template: str | None = None,
            timeout: int = 60,
            user_notes: str | None = None,
            meeting_context=None,
            eligible_labels=None,
        ) -> SpeakerInferenceResult:
            captured["transcript"] = transcript
            return SpeakerInferenceResult(
                (
                    SpeakerInferenceSuggestion(
                        diarization_label="SPEAKER_00",
                        suggested_name="Alex",
                        confidence=0.87,
                        rationale="The canonical transcript suggests Alex.",
                        evidence_spans=(
                            SpeakerSuggestionEvidenceSpan(
                                quote="Canonical intro.",
                                reason="transcript_name_mention",
                                start_seconds=0.0,
                                end_seconds=1.0,
                            ),
                        ),
                    ),
                )
            )

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(llm_config_module.config_manager, "get_all", lambda: {})
    monkeypatch.setattr(
        tasks_module,
        "build_transcript_segments_for_read",
        lambda *args, **kwargs: [dict(segment) for segment in canonical_segments],
    )
    monkeypatch.setattr(
        tasks_module, "_llm_backend_from_config", lambda config: FakeLLM()
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_infer_speakers_task(engine)

        with Session(verification_engine) as session:
            speaker_rows = session.exec(
                text(
                    "SELECT diarization_label, local_name, name FROM recording_speakers WHERE recording_id = 1 ORDER BY diarization_label"
                )
            ).all()
            raw_suggestions = session.exec(
                text(
                    "SELECT speaker_name_suggestions FROM transcripts WHERE recording_id = 1"
                )
            ).one()[0]
            suggestions = (
                json.loads(raw_suggestions)
                if isinstance(raw_suggestions, str)
                else raw_suggestions
            )

        assert {
            label: (local_name, name) for label, local_name, name in speaker_rows
        } == {
            # Pending: the row keeps its "Speaker N" for Not {name}.
            "SPEAKER_00": ("Alex", "Speaker 1"),
            "SPEAKER_01": (None, "Dana"),
        }
        assert len(suggestions) == 1
        assert suggestions[0]["diarization_label"] == "SPEAKER_00"
        assert suggestions[0]["suggested_name"] == "Alex"
        assert "SPEAKER_00 - Canonical intro." in captured["transcript"]
        assert "SPEAKER_01 - Canonical rollout plan." in captured["transcript"]
    finally:
        verification_engine.dispose()


def test_infer_speakers_task_skips_suggestion_persistence_for_legacy_recordings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _create_infer_speakers_task_database(
        tmp_path,
        owner_settings={
            "llm_provider": "openai",
            "openai_api_key": "sk-openai-valid",
            "openai_model": "gpt-test",
        },
    )

    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE recordings SET pipeline_generation = 'legacy_reprocess_required' WHERE id = 1"
            )
        )

    class FakeLLM:
        def infer_speaker_suggestions(
            self,
            transcript: str,
            prompt_template: str | None = None,
            timeout: int = 60,
            user_notes: str | None = None,
            meeting_context=None,
            eligible_labels=None,
        ) -> SpeakerInferenceResult:
            return SpeakerInferenceResult(
                (
                    SpeakerInferenceSuggestion(
                        diarization_label="SPEAKER_00",
                        suggested_name="Alex",
                        confidence=0.92,
                        rationale="The speaker introduces themselves as Alex.",
                        evidence_spans=(
                            SpeakerSuggestionEvidenceSpan(
                                quote="Hello team.",
                                reason="self_introduction",
                                start_seconds=0.0,
                                end_seconds=1.5,
                            ),
                        ),
                    ),
                )
            )

    monkeypatch.setattr(tasks_module, "get_sync_session", lambda: Session(engine))
    monkeypatch.setattr(llm_config_module.config_manager, "get_all", lambda: {})
    monkeypatch.setattr(
        tasks_module, "_llm_backend_from_config", lambda config: FakeLLM()
    )

    verification_engine = create_engine(str(engine.url), future=True)
    try:
        _run_infer_speakers_task(engine)

        with Session(verification_engine) as session:
            speaker_rows = session.exec(
                text(
                    "SELECT diarization_label, local_name FROM recording_speakers WHERE recording_id = 1 ORDER BY diarization_label"
                )
            ).all()
            raw_suggestions = session.exec(
                text(
                    "SELECT speaker_name_suggestions FROM transcripts WHERE recording_id = 1"
                )
            ).one()[0]
            suggestions = (
                json.loads(raw_suggestions)
                if isinstance(raw_suggestions, str)
                else raw_suggestions
            )

        # Legacy recordings get neither applied names nor stranded pending
        # suggestions now that the review flow is gone.
        assert dict(speaker_rows) == {"SPEAKER_00": None, "SPEAKER_01": None}
        assert suggestions in (None, [])
    finally:
        verification_engine.dispose()
