"""A reprocess of a recording with word settling keeps its meeting notes.

They stay readable until the reprocess's own notes run writes new ones, as an
ordinary reprocess keeps them (`test_reprocess_retention_api.py`), so a
reprocess with no AI provider leaves them in place.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

import backend.worker.tasks as tasks_module
from backend.models.notes_template import NotesTemplate
from backend.models.recording import Recording, RecordingStatus
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_pipeline_notes_publication_parity import _configure_pipeline
from backend.tests.test_pipeline_stages import _run_task
from backend.tests.test_reprocess_reset_postgres import _reset
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.llm_config import ResolvedLLMConfig
from backend.utils.meeting_intelligence import AutomaticMeetingIntelligenceResult
from backend.utils.notes_revision import notes_revision
from backend.worker.tasks import pipeline

PREVIOUS_NOTES = "## Summary\nAlice Example agreed the launch date."
NEW_NOTES = "## Summary\nBob Example moved the launch a week."
RUN_SETTINGS = {
    "transcription_backend": "whisper",
    "whisper_model_size": "base",
    "enable_vad": True,
    "enable_diarization": True,
    "enable_auto_voiceprints": False,
    "prefer_short_titles": True,
}


def _settled_meeting_with_notes(engine: Engine, recording_id: int) -> int:
    """A processed recording made with word settling, its notes edited by hand."""
    with Session(engine) as session:
        template = NotesTemplate(name="Weekly sync", sections="Decisions")
        session.add(template)
        session.flush()
        recording = session.get(Recording, recording_id)
        assert recording is not None
        recording.status = RecordingStatus.PROCESSED
        recording.audio_path = f"/tmp/recording-{recording_id}.wav"
        recording.duration_seconds = 60
        session.add(recording)
        transcript = _load_transcript(session, recording_id, lock=True)
        assert transcript is not None
        transcript.settling_state = {"settled": True}
        transcript.complete_transcription()
        transcript.notes = PREVIOUS_NOTES
        transcript.notes_status = "completed"
        transcript.notes_template_id = template.id
        transcript.notes_template_sections = template.sections
        transcript.notes_stale_documents = True
        session.add(transcript)
        session.commit()
        assert template.id is not None
        return template.id


def _notes(engine: Engine, recording_id: int) -> dict[str, Any]:
    with Session(engine) as session:
        transcript = _load_transcript(session, recording_id)
        assert transcript is not None
        return {
            "notes": transcript.notes,
            "revision": notes_revision(transcript.notes),
            "notes_status": transcript.notes_status,
            "template_id": transcript.notes_template_id,
            "template_sections": transcript.notes_template_sections,
            "stale_documents": transcript.notes_stale_documents,
            "transcript_status": transcript.transcript_status,
        }


def _llm_config(provider: str) -> ResolvedLLMConfig:
    if provider == "none":
        # What an installation with no AI provider set up resolves to.
        return ResolvedLLMConfig(
            provider="openai",
            api_key=None,
            model=None,
            api_url=None,
            merged_config=RUN_SETTINGS,
        )
    return ResolvedLLMConfig(
        provider=provider,
        api_key=None if provider == "ollama" else "sk-test",
        model="example-model",
        api_url=None,
        merged_config=RUN_SETTINGS,
    )


def _run_pass(
    monkeypatch: pytest.MonkeyPatch,
    engine: Engine,
    recording_id: int,
    *,
    provider: str,
    transcribe: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Run the queued pass with its real notes stage; return what the model saw.

    ``transcribe`` stands in for the engine, under the real transcription stage.
    """
    seen_by_the_model: list[dict[str, Any]] = []

    class FakeLLM:
        def generate_meeting_intelligence(self, request: Any, timeout: int = 60):
            seen_by_the_model.append(_notes(engine, recording_id))
            return AutomaticMeetingIntelligenceResult(
                speaker_mapping={},
                title="Launch review",
                notes_markdown=NEW_NOTES,
            )

    # The pipeline harness stubs the notes stage and the status recompute out,
    # and both are what these tests are about.
    real = {
        name: getattr(tasks_module, name)
        for name in (
            "_run_automatic_meeting_intelligence_stage",
            "_build_automatic_meeting_intelligence_transcript",
            "update_recording_status",
        )
    }
    transcription_stage = pipeline._run_final_asr_stage
    with monkeypatch.context() as patch, Session(engine) as session:
        _configure_pipeline(patch)
        for name, function in real.items():
            patch.setattr(tasks_module, name, function)
        patch.setattr(tasks_module, "_llm_backend_from_config", lambda _: FakeLLM())
        if transcribe is not None:
            patch.setattr(pipeline, "_run_final_asr_stage", transcription_stage)
            engine_module = sys.modules["backend.processing.transcribe"]
            patch.setattr(engine_module, "transcribe_audio", transcribe)
        recording = session.get(Recording, recording_id)
        assert recording is not None
        recording.status = RecordingStatus.QUEUED
        session.add(recording)
        session.commit()
        _run_task(
            patch,
            session,
            recording_id=recording_id,
            llm_config=_llm_config(provider),
        )
    return seen_by_the_model


@pytest.mark.parametrize("provider", ["ollama", "openai", "none"])
def test_a_settled_reprocess_keeps_the_notes_until_new_ones_are_written(
    publication_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
    provider: str,
) -> None:
    engine, recording_id, _ = publication_database
    template_id = _settled_meeting_with_notes(engine, recording_id)
    before = _notes(engine, recording_id)

    asyncio.run(_reset(engine, recording_id))

    # Queued: the notes read as they were, neither generating nor pending, and
    # the revision an open editor holds still matches them.
    assert _notes(engine, recording_id) == {
        "notes": PREVIOUS_NOTES,
        "revision": before["revision"],
        "notes_status": "completed",
        "template_id": template_id,
        "template_sections": "Decisions",
        "stale_documents": True,
        "transcript_status": "pending",
    }

    seen_by_the_model = _run_pass(monkeypatch, engine, recording_id, provider=provider)

    after = _notes(engine, recording_id)
    assert after["transcript_status"] == "completed"
    with Session(engine) as session:
        status = session.exec(
            select(Recording.status).where(Recording.id == recording_id)
        ).one()
    assert status == RecordingStatus.PROCESSED
    if provider == "ollama":
        # The new transcript has published and the notes run has claimed the
        # notes, which still read as the old ones until it writes its own.
        [during] = seen_by_the_model
        assert during["notes"] == PREVIOUS_NOTES
        assert during["notes_status"] == "generating"
        assert during["transcript_status"] == "completed"
        assert after["notes"] == NEW_NOTES
        assert after["notes_status"] == "completed"
        assert after["stale_documents"] is False
    elif provider == "openai":
        # A cloud provider writes them on the IO lane: until then the old
        # notes stay, generating.
        dispatched = [name for name, _, _ in stub_celery_dispatch]
        assert "backend.worker.tasks.generate_meeting_intelligence_task" in dispatched
        assert after["notes"] == PREVIOUS_NOTES
        assert after["notes_status"] == "generating"
    else:
        # Nothing writes new notes, so the old ones are the meeting's notes.
        assert seen_by_the_model == []
        assert after["notes"] == PREVIOUS_NOTES
        assert after["revision"] == before["revision"]
        assert after["notes_status"] == "completed"
        assert after["template_sections"] == "Decisions"
