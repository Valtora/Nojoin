"""Retrying a failed recording resets generated transcript products in place.

The meeting notes stay until the retry writes new ones (#1309).

A completed recording's reprocess retains its publication instead
(`test_reprocess_retention_api.py`).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Session, select

from backend.api.v1.endpoints.recordings import helpers, routes_actions
from backend.models.notes_template import NotesTemplate
from backend.models.pipeline import TranscriptUtterance, TranscriptUtteranceState
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.models.speaker_name_event import SpeakerNameEvent
from backend.models.user import User
from backend.tests.test_canonical_publication_fence import (
    SCHEMA,
    Database,
)
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.utils.canonical_pipeline import (
    finalize_utterances_from_segments,
    serialize_canonical_utterances,
    update_utterance_speaker,
    update_utterance_text,
)
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.generation_claim import (
    GENERATION_CLAIM_EXPIRY,
    NOTES_RUN,
    claim_generation,
)
from backend.utils.time import utc_now
from backend.worker.tasks.final_asr import mark_transcript_failed


async def _reset(engine: Engine, recording_id: int) -> None:
    """Run the generated-state reset on its own committed transaction."""
    async_engine = create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": SCHEMA}},
    )
    try:
        async with AsyncSession(async_engine, expire_on_commit=False) as session:
            await helpers._reset_generated_recording_state(session, recording_id)
            await session.commit()
    finally:
        await async_engine.dispose()


async def _reprocess(engine: Engine, recording_id: int) -> None:
    async_engine = create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": SCHEMA}},
    )
    try:
        async with AsyncSession(async_engine, expire_on_commit=False) as session:
            recording = await session.get(Recording, recording_id)
            assert recording is not None
            await routes_actions.reprocess_recording(
                recording.public_id,
                routes_actions.ReprocessRequest(transcription_backend="whisper"),
                db=session,
                current_user=User(
                    id=recording.user_id, username="fence-owner", hashed_password="x"
                ),
            )
    finally:
        await async_engine.dispose()


def _seed_generated_products(
    engine: Engine, recording_id: int, status: RecordingStatus
) -> int:
    with Session(engine) as session:
        recording = session.get(Recording, recording_id)
        assert recording is not None
        recording.status = status
        session.add(recording)
        template = NotesTemplate(name="Previous template", sections="Previous sections")
        session.add(template)
        session.flush()
        transcript = _load_transcript(session, recording_id, lock=True)
        assert transcript is not None and transcript.id is not None
        transcript.notes_template_id = template.id
        for field in (
            "notes",
            "notes_template_sections",
            "meeting_edge_focus",
            "meeting_edge_error_message",
            "meeting_edge_source_signature",
            "error_message",
            "analytics_error_message",
            "analytics_ai_error_message",
        ):
            setattr(transcript, field, "old generated result")
        for field in (
            "language_detection",
            "meeting_edge_payload",
            "analytics_payload",
        ):
            setattr(transcript, field, {"old": True})
        for field in (
            "notes_status",
            "meeting_edge_status",
            "analytics_status",
            "analytics_ai_status",
        ):
            setattr(transcript, field, "completed")
        transcript.speaker_name_suggestions = [{"old": True}]
        transcript.settling_state = {"eligible": True, "epoch": 4}
        transcript.notes_stale_documents = True
        transcript.transcript_status = (
            "error" if status == RecordingStatus.ERROR else "completed"
        )
        session.add(transcript)
        session.commit()
        return transcript.id


def test_retry_resets_generated_products_in_place(
    publication_database: Database,
    stub_celery_dispatch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, recording_id, _ = publication_database
    transcript_id = _seed_generated_products(
        engine, recording_id, RecordingStatus.ERROR
    )
    monkeypatch.setattr(routes_actions, "_recording_has_audio", lambda recording: True)
    asyncio.run(_reprocess(engine, recording_id))
    with Session(engine) as session:
        transcript = _load_transcript(session, recording_id)
        assert transcript is not None and transcript.id == transcript_id
        # The first pass never published, so the live lines are all there is.
        assert len(transcript.segments) == len(
            session.exec(select(TranscriptUtterance)).all()
        )
        assert transcript.segments
        assert transcript.transcript_status == "pending"
        assert transcript.meeting_edge_status == "idle"
        assert (
            transcript.analytics_status == transcript.analytics_ai_status == "pending"
        )
        assert transcript.speaker_name_suggestions == []
        for field in (
            "meeting_edge_error_message",
            "meeting_edge_source_signature",
            "error_message",
            "analytics_error_message",
            "analytics_ai_error_message",
            "language_detection",
            "analytics_payload",
            "settling_state",
        ):
            assert getattr(transcript, field) is None, field
        # The last Meeting Edge guidance and its focus stay readable on a retry.
        assert transcript.meeting_edge_focus == "old generated result"
        assert transcript.meeting_edge_payload == {"old": True}
        # So do the meeting notes, with everything that describes them.
        assert transcript.notes == "old generated result"
        assert transcript.notes_status == "completed"
        assert transcript.notes_template_sections == "old generated result"
        template = session.exec(select(NotesTemplate)).one()
        assert transcript.notes_template_id == template.id
        assert transcript.notes_stale_documents is True
    assert len(stub_celery_dispatch) == 1


@pytest.mark.parametrize("notes", ["Typed by Alice Example", None])
@pytest.mark.parametrize("ended", ["lost", "failed"])
def test_a_retry_ends_the_last_notes_run_and_keeps_only_its_notes(
    publication_database: Database,
    stub_celery_dispatch: Any,
    monkeypatch: pytest.MonkeyPatch,
    ended: str,
    notes: str | None,
) -> None:
    """Notes on a first pass that failed short of publishing, its run lost with
    its worker or failed: nothing still reads as generating or as failed."""
    engine, recording_id, _ = publication_database
    with Session(engine) as session:
        recording = session.get(Recording, recording_id)
        assert recording is not None
        recording.status = RecordingStatus.ERROR
        session.add(recording)
        transcript = _load_transcript(session, recording_id, lock=True)
        assert transcript is not None
        transcript.notes = notes
        if ended == "lost":
            claim_generation(transcript, NOTES_RUN)
            transcript.notes_progress = "Drafting notes, part 2 of 5"
            transcript.updated_at = (
                utc_now() - GENERATION_CLAIM_EXPIRY - timedelta(minutes=1)
            )
        else:
            transcript.notes_status = "error"
            transcript.set_notes_error_message("The AI provider did not answer.")
        session.add(transcript)
        session.commit()
    monkeypatch.setattr(routes_actions, "_recording_has_audio", lambda recording: True)
    asyncio.run(_reprocess(engine, recording_id))
    with Session(engine) as session:
        transcript = _load_transcript(session, recording_id)
        assert transcript is not None
        assert transcript.notes == notes
        assert transcript.notes_status == ("completed" if notes else "pending")
        assert transcript.notes_run_id is None
        assert transcript.notes_progress is None
        assert transcript.error_message is None


# A published line keeps its live source when it was corrected or its final line
# matched it exactly, which can be all of them.
@pytest.mark.parametrize(
    "live_source", [{"fence-a"}, {"fence-a", "fence-b", "fence-c"}]
)
def test_retrying_a_restored_failed_reprocess_starts_from_no_speakers(
    publication_database: Database,
    stub_celery_dispatch: Any,
    monkeypatch: pytest.MonkeyPatch,
    live_source: set[str],
) -> None:
    """A restore by 4.1.1 or earlier kept a failed reprocess's error and dropped
    its marker, so only the lines still say that an earlier run published them."""
    engine, recording_id, _ = publication_database
    _seed_generated_products(engine, recording_id, RecordingStatus.ERROR)
    with Session(engine) as session:
        update_utterance_speaker(
            session,
            recording_id=recording_id,
            utterance_public_id="fence-a",
            new_speaker_name="Ada",
        )
        for line in session.exec(select(TranscriptUtterance)).all():
            line.state = TranscriptUtteranceState.STABLE
            line.source_kind = "live" if line.public_id in live_source else "finalize"
            session.add(line)
        session.commit()
        assert session.exec(select(RecordingSpeaker)).first() is not None
    monkeypatch.setattr(routes_actions, "_recording_has_audio", lambda recording: True)
    asyncio.run(_reprocess(engine, recording_id))
    with Session(engine) as session:
        transcript = _load_transcript(session, recording_id)
        assert transcript is not None
        assert transcript.text is None and transcript.segments == []
        for model in (TranscriptUtterance, RecordingSpeaker):
            assert session.exec(select(model)).first() is None


def _fail_first_pass(engine: Engine, recording_id: int) -> None:
    with Session(engine) as session:
        mark_transcript_failed(session, recording_id, "Transcription failed")
        recording = session.get(Recording, recording_id)
        assert recording is not None
        recording.status = RecordingStatus.ERROR
        session.add(recording)
        session.commit()


# None is a recording made without Refine live words (#1263).
@pytest.mark.parametrize("settling_state", [None, {"settled": True}])
def test_retrying_a_failed_first_pass_keeps_the_work_done_on_live_lines(
    publication_database: Database,
    stub_celery_dispatch: Any,
    monkeypatch: pytest.MonkeyPatch,
    settling_state: dict[str, Any] | None,
) -> None:
    engine, recording_id, _ = publication_database
    with Session(engine) as session:
        transcript = _load_transcript(session, recording_id, lock=True)
        assert transcript is not None
        transcript.settling_state = settling_state
        session.add(transcript)
        update_utterance_text(
            session,
            recording_id=recording_id,
            utterance_public_id="fence-b",
            text="corrected",
        )
        update_utterance_speaker(
            session,
            recording_id=recording_id,
            utterance_public_id="fence-c",
            new_speaker_name="Ada",
        )
        session.add(
            SpeakerNameEvent(
                recording_id=recording_id,
                kind="name",
                name="Alex",
                source="user",
                authority=100,
                surface="live",
                anchor_start_ms=20000,
                anchor_end_ms=29000,
                anchor_label="LIVE_01",
            )
        )
        session.commit()
        before = serialize_canonical_utterances(session, recording_id)
        speakers = set(session.exec(select(RecordingSpeaker.id)).all())
    texts = [line["text"] for line in before]
    assert set(texts) == {"corrected", "middle", "last"}
    assert speakers

    monkeypatch.setattr(routes_actions, "_recording_has_audio", lambda recording: True)
    # The retry can fail too, so the work has to outlive more than one.
    for _ in range(2):
        _fail_first_pass(engine, recording_id)
        asyncio.run(_reprocess(engine, recording_id))
        with Session(engine) as session:
            transcript = _load_transcript(session, recording_id)
            assert transcript is not None
            assert transcript.transcript_status == "pending"
            assert transcript.error_message is None
            assert serialize_canonical_utterances(session, recording_id) == before
            assert [line["text"] for line in transcript.segments] == texts
            assert set(session.exec(select(RecordingSpeaker.id)).all()) == speakers
            assert "Alex" in session.exec(select(SpeakerNameEvent.name)).all()

    with Session(engine) as session:
        finalize_utterances_from_segments(
            session,
            recording_id=recording_id,
            segments=[
                {"start": 1.2, "end": 9.1, "text": "final first"},
                {"start": 10.1, "end": 14.2, "text": "final middle"},
                {"start": 20.1, "end": 29.3, "text": "final last"},
            ],
        )
        session.commit()
        after = serialize_canonical_utterances(
            session, recording_id, include_confidence_payload=True
        )
    # Only the corrected line outlives the pass, with the final wording offered.
    assert [line["text"] for line in after] == [
        "corrected",
        "final middle",
        "final last",
    ]
    assert after[0]["confidence_payload"]["final_review"]["text"] == "final first"
