"""A failed reprocess restored from a backup keeps its meeting notes on a retry.

The notes stay until new ones are written (#1309), and so does the previous
transcript with everything generated from it (#1317).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi import Response
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Session, select

from backend.api.v1.endpoints.recordings import helpers, routes_actions, routes_query
from backend.core.backup import BackupManager, runtime
from backend.models.chat import ChatMessage
from backend.models.context_chunk import ContextChunk
from backend.models.notes_template import NotesTemplate
from backend.models.pipeline import TranscriptUtterance
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_public import RecordingPublicRead
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing.text_embedding_version import TEXT_EMBEDDING_DIMENSIONS
from backend.tests.test_backup_settling_state_postgres import SCHEMA
from backend.tests.test_backup_settling_state_postgres import engine as engine
from backend.tests.test_settled_reprocess_notes import (
    NEW_NOTES,
    PREVIOUS_NOTES,
    _notes,
    _run_pass,
)
from backend.utils.canonical_pipeline import finalize_utterances_from_segments
from backend.worker.tasks import finalize_restored_recording_task

GENERATED = (TranscriptUtterance, RecordingSpeaker, ChatMessage, ContextChunk)


def _published_meeting(engine: Engine) -> int:
    """A processed import with a transcript, a speaker, a chat and notes."""
    with Session(engine) as session:
        owner = User(username="alice", hashed_password="x")
        session.add(owner)
        session.flush()
        template = NotesTemplate(
            name="Weekly sync", sections="Decisions", user_id=owner.id
        )
        session.add(template)
        recording = Recording(
            name="Launch review",
            audio_path=str(runtime.PathManager().recordings_directory / "launch.wav"),
            user_id=owner.id,
            status=RecordingStatus.PROCESSED,
            duration_seconds=60,
        )
        session.add(recording)
        session.flush()
        assert recording.id is not None
        transcript = Transcript(
            recording_id=recording.id,
            notes=PREVIOUS_NOTES,
            notes_status="completed",
            notes_template_id=template.id,
            notes_template_sections=template.sections,
            notes_stale_documents=True,
        )
        session.add(transcript)
        session.add(
            ChatMessage(
                recording_id=recording.id,
                user_id=owner.id,
                role="user",
                content="When is the launch?",
            )
        )
        finalize_utterances_from_segments(
            session,
            recording_id=recording.id,
            segments=[
                {"start": 0, "end": 1, "text": "We launch.", "speaker": "SPEAKER_00"}
            ],
        )
        transcript.complete_transcription()
        session.commit()
        return recording.id


async def _with_api(engine: Engine, recording_id: int, call: Any) -> Any:
    async_engine = create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": f"{SCHEMA},public"}},
    )
    try:
        async with AsyncSession(async_engine, expire_on_commit=False) as session:
            recording = await session.get(Recording, recording_id)
            assert recording is not None
            owner = await session.get(User, recording.user_id)
            return await call(session, recording.public_id, owner)
    finally:
        await async_engine.dispose()


def _retry(engine: Engine, recording_id: int) -> None:
    """Retry processing, or Reprocess at higher quality, through the endpoint."""
    asyncio.run(
        _with_api(
            engine,
            recording_id,
            lambda session, public_id, owner: routes_actions.reprocess_recording(
                public_id,
                routes_actions.ReprocessRequest(transcription_backend="whisper"),
                db=session,
                current_user=owner,
            ),
        )
    )


def _page(engine: Engine, recording_id: int) -> RecordingPublicRead:
    """The recording as its page reads it."""
    return asyncio.run(
        _with_api(
            engine,
            recording_id,
            lambda session, public_id, owner: routes_query.get_recording(
                public_id,
                Response(),
                if_none_match=None,
                db=session,
                current_user=owner,
            ),
        )
    )


def _fail_transcription(
    monkeypatch: pytest.MonkeyPatch, engine: Engine, recording_id: int
) -> None:
    def transcribe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("engine crashed")

    _run_pass(monkeypatch, engine, recording_id, provider="none", transcribe=transcribe)


def _back_up_and_restore(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, *, finalised: bool = True
) -> int:
    archive_path, _ = BackupManager.create_backup_blocking(include_audio=False)
    try:
        result = BackupManager.restore_backup_blocking(
            "failed-reprocess", archive_path, clear_existing=True
        )
    finally:
        Path(archive_path).unlink(missing_ok=True)
    assert result["status"] == "completed", result
    with Session(engine) as session, monkeypatch.context() as patch:
        recording_id = session.exec(select(Recording.id)).one()
        assert recording_id is not None
        if not finalised:
            return recording_id
        patch.setattr(
            finalize_restored_recording_task, "_session", session, raising=False
        )
        finalize_restored_recording_task.run(recording_id, needs_proxy=False)
        # The index the restore queued, which the fake dispatch never ran.
        for source in ("transcript", "notes"):
            session.add(
                ContextChunk(
                    recording_id=recording_id,
                    content="We launch.",
                    embedding=[0.0] * TEXT_EMBEDDING_DIMENSIONS,
                    meta={"source": source},
                )
            )
        session.commit()
    return recording_id


def _generated_rows(engine: Engine) -> list[int]:
    with Session(engine) as session:
        return [len(session.exec(select(model)).all()) for model in GENERATED]


@pytest.mark.parametrize("provider", ["ollama", "none"])
@pytest.mark.parametrize("backed_up", ["after it failed", "while it ran"])
def test_a_restored_failed_reprocess_keeps_its_notes_through_retries(
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    stub_celery_dispatch: list[tuple[str, Any, Any]],
    backed_up: str,
    provider: str,
) -> None:
    monkeypatch.setattr(helpers, "_recording_has_audio", lambda recording: True)
    original_id = _published_meeting(engine)
    _retry(engine, original_id)
    if backed_up == "after it failed":
        _fail_transcription(monkeypatch, engine, original_id)
    assert _notes(engine, original_id)["notes"] == PREVIOUS_NOTES

    recording_id = _back_up_and_restore(engine, monkeypatch)
    restored = _notes(engine, recording_id)
    failed_before = backed_up == "after it failed"
    assert restored["transcript_status"] == ("error" if failed_before else "completed")
    assert restored["notes"] == PREVIOUS_NOTES
    with Session(engine) as session:
        assert session.exec(select(Transcript)).one().settling_state == (
            {"reprocess_pending": True} if failed_before else None
        )
        template_id = session.exec(select(NotesTemplate.id)).one()
    assert _generated_rows(engine) == [1, 1, 1, 2]

    kept = {
        "notes": PREVIOUS_NOTES,
        "revision": restored["revision"],
        "notes_status": "completed",
        "template_id": template_id,
        "template_sections": "Decisions",
        "stale_documents": True,
    }
    # The retry can fail as well, so the notes have to outlive more than one.
    for _ in range(2):
        _retry(engine, recording_id)
        assert _notes(engine, recording_id) == {**kept, "transcript_status": "pending"}
        assert _generated_rows(engine) == [1, 1, 1, 2]
        running = _page(engine, recording_id)
        assert running.status == RecordingStatus.QUEUED
        assert running.transcript is not None
        assert running.transcript.notes == PREVIOUS_NOTES
        assert running.transcript.notes_status == "completed"
        assert running.transcript.notes_run_id is None
        assert running.transcript.error_message is None

        _fail_transcription(monkeypatch, engine, recording_id)
        assert _notes(engine, recording_id) == {**kept, "transcript_status": "error"}
        failed = _page(engine, recording_id)
        assert failed.status == RecordingStatus.ERROR
        assert failed.transcript is not None
        assert failed.transcript.notes == PREVIOUS_NOTES
        assert "engine crashed" in (failed.transcript.error_message or "")

    _retry(engine, recording_id)
    _run_pass(monkeypatch, engine, recording_id, provider=provider)
    after = _notes(engine, recording_id)
    assert after["transcript_status"] == "completed"
    if provider == "ollama":
        assert after["notes"] == NEW_NOTES
        assert after["notes_status"] == "completed"
        assert after["stale_documents"] is False
    else:
        # Nothing writes new notes, so the old ones are the meeting's notes.
        assert after == {**kept, "transcript_status": "completed"}
    assert _page(engine, recording_id).status == RecordingStatus.PROCESSED
