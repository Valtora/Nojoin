"""A meeting whose processing failed after its transcript was published (#1281).

The pipeline then reads it as PROCESSED, since its transcript is complete, and
nothing but its step says that the run failed. Every recording read reports the
failed stage as ``failed_after_transcription``, so the page and the recordings
list's notifications can say so to everyone who can open the meeting. Retry
Speaker Inference holds the meeting under a step of its own and hands back the
one that says so, since only a full run that finishes ends the failure.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Session, select

from backend.api.v1.endpoints.recordings import routes_actions
from backend.core.exceptions import AudioProcessingError
from backend.models.notes_public import PROCESSING_FAILED_LINE
from backend.models.recording import (
    SPEAKER_INFERENCE_STEP,
    Recording,
    RecordingStatus,
)
from backend.models.recording_public import serialize_recording
from backend.models.recording_share import RecordingShare
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.tests.sso_sharing_support import build_harness
from backend.tests.test_canonical_publication_fence import SCHEMA, Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_speaker_stage_failure_postgres import (
    _capture,
    _failing_after_merging,
    _process,
)
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.generation_claim import GENERATION_CLAIM_EXPIRY
from backend.utils.held_processing_step import HELD_STEP_KEY
from backend.utils.time import utc_now
from backend.worker.tasks import final_publication, intelligence, pipeline, side_runs


def _speaker_stage_step(monkeypatch: pytest.MonkeyPatch) -> str:
    """The step a run leaves when its speaker stage fails, as the pipeline writes it."""
    monkeypatch.setattr(
        final_publication, "_publish_without_identification", lambda ctx, words: None
    )
    ctx = cast(Any, SimpleNamespace(failed_stage=None))
    failure = RuntimeError("voiceprints failed")
    with pytest.raises(RuntimeError):
        with final_publication.final_words_outlive_failure(ctx, [], staged=False):
            raise failure
    return final_publication.failure_step(ctx, failure)


def _later_step(failure: Exception) -> str:
    """The step a run leaves when a step after the speaker stage fails."""
    return final_publication.failure_step(
        cast(Any, SimpleNamespace(failed_stage=None)), failure
    )


def _recording(
    status: RecordingStatus, step: str | None, *, completed: bool = False
) -> Recording:
    return Recording(
        name="Weekly sync",
        audio_path="/tmp/weekly-sync.wav",
        status=status,
        processing_step=step,
        processing_completed_at=utc_now() if completed else None,
    )


def _reported(recording: Recording) -> str | None:
    """The field as a client reads it: absent when there is nothing to report."""
    read = serialize_recording(recording).model_dump(mode="json")
    return read.get("failed_after_transcription")


@pytest.mark.parametrize(
    ("status", "step", "completed", "expected"),
    [
        pytest.param(
            RecordingStatus.PROCESSED, "speakers", False, "speakers", id="speakers"
        ),
        pytest.param(
            RecordingStatus.PROCESSED, "system", False, "other", id="later-step"
        ),
        pytest.param(
            RecordingStatus.PROCESSED, "audio", False, "other", id="later-audio-step"
        ),
        pytest.param(RecordingStatus.PROCESSED, "Completed", True, None, id="finished"),
        pytest.param(
            RecordingStatus.PROCESSED,
            "Completed (No speech detected)",
            True,
            None,
            id="no-speech",
        ),
        # Retry Speaker Inference hands a meeting back with this step whatever
        # it held, and leaves processing_completed_at as it found it.
        pytest.param(
            RecordingStatus.PROCESSED, "Completed", False, None, id="handed-back"
        ),
        # Recordings from before processing_completed_at, and the demo's.
        pytest.param(RecordingStatus.PROCESSED, None, False, None, id="legacy"),
        # A stopped speaker stage ends in ERROR, which reports its own failure.
        pytest.param(RecordingStatus.ERROR, "speakers", False, None, id="stopped"),
        pytest.param(RecordingStatus.ERROR, "system", False, None, id="error"),
        pytest.param(
            RecordingStatus.PROCESSING,
            SPEAKER_INFERENCE_STEP,
            False,
            None,
            id="speaker-inference",
        ),
        pytest.param(RecordingStatus.QUEUED, "Queued", False, None, id="retried"),
    ],
)
def test_the_field_names_the_stage_only_when_a_processed_run_failed(
    monkeypatch: pytest.MonkeyPatch,
    status: RecordingStatus,
    step: str | None,
    completed: bool,
    expected: str | None,
) -> None:
    steps = {
        "speakers": _speaker_stage_step(monkeypatch),
        "system": _later_step(RuntimeError("calendar link failed")),
        "audio": _later_step(AudioProcessingError("audio went missing")),
    }
    recording = _recording(status, steps.get(step or "", step), completed=completed)

    assert _reported(recording) == expected


@pytest.fixture
async def harness():
    async for built in build_harness():
        yield built


@pytest.fixture
async def people(harness):
    return {
        "owner": await harness.add_user("owner"),
        "edit": await harness.add_user("editor"),
        "view": await harness.add_user("viewer"),
    }


async def _shared_meeting(
    harness, people, *, step: str, completed: bool, **transcript_fields: Any
):
    """A processed meeting shared to edit and to view."""
    recording = await harness.add_recording(
        people["owner"], name=transcript_fields.pop("name", "Weekly sync")
    )
    async with harness.session_maker() as session:
        stored = await session.get(Recording, recording.id)
        stored.processing_step = step
        stored.processing_completed_at = utc_now() if completed else None
        transcript = (
            await session.execute(
                select(Transcript).where(Transcript.recording_id == recording.id)
            )
        ).scalar_one()
        for name, value in transcript_fields.items():
            setattr(transcript, name, value)
        for level in ("edit", "view"):
            session.add(
                RecordingShare(
                    recording_id=recording.id, user_id=people[level].id, level=level
                )
            )
        await session.commit()
    return recording


async def _reads(harness, user, recording) -> tuple[dict, dict]:
    """The recording as its page and as the recordings list read it."""
    async with harness.client(user) as client:
        detail = await client.get(f"/api/v1/recordings/{recording.public_id}")
        listed = await client.get("/api/v1/recordings/")
    assert detail.status_code == 200, detail.text
    assert listed.status_code == 200, listed.text
    row = next(read for read in listed.json() if read["id"] == recording.public_id)
    return detail.json(), row


@pytest.mark.anyio
@pytest.mark.parametrize("level", ["owner", "edit", "view"])
async def test_everyone_who_can_open_the_meeting_learns_the_run_failed(
    harness, people, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    failed = await _shared_meeting(
        harness, people, step=_speaker_stage_step(monkeypatch), completed=False
    )

    detail, row = await _reads(harness, people[level], failed)

    assert detail["status"] == row["status"] == RecordingStatus.PROCESSED.value
    assert detail["failed_after_transcription"] == "speakers"
    assert row["failed_after_transcription"] == "speakers"
    # The stored step can carry an exception's text: a viewer reads a fixed
    # line in its place, as for a recording in error.
    step = (
        PROCESSING_FAILED_LINE
        if level == "view"
        else "Speaker identification failed: voiceprints failed"
    )
    assert detail["processing_step"] == row["processing_step"] == step


@pytest.mark.anyio
@pytest.mark.parametrize("level", ["owner", "edit", "view"])
async def test_the_list_carries_the_transcript_and_notes_status(
    harness, people, level: str
) -> None:
    """Its notifications read them, since its rows carry no transcript."""
    written = await _shared_meeting(
        harness,
        people,
        step="Completed",
        completed=True,
        transcript_status="completed",
        notes_status="completed",
    )
    lost = await _shared_meeting(
        harness,
        people,
        step="Completed",
        completed=True,
        name="Planning call",
        transcript_status="completed",
        notes_status="generating",
        updated_at=utc_now() - GENERATION_CLAIM_EXPIRY - timedelta(minutes=1),
    )

    reads = [
        await _reads(harness, people[level], meeting) for meeting in (written, lost)
    ]

    assert [
        (row.get("transcript_status"), row.get("notes_status")) for _, row in reads
    ] == [("completed", "completed"), ("completed", "error")]
    assert all(
        "transcript_status" not in detail and "notes_status" not in detail
        for detail, _ in reads
    )


@pytest.mark.anyio
@pytest.mark.parametrize("level", ["owner", "edit", "view"])
async def test_a_meeting_that_finished_reads_as_before(
    harness, people, level: str
) -> None:
    finished = await _shared_meeting(harness, people, step="Completed", completed=True)

    detail, row = await _reads(harness, people[level], finished)

    assert "failed_after_transcription" not in detail
    assert "failed_after_transcription" not in row


def test_the_pipeline_s_own_ends_read_as_they_should(
    publication_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The steps the real task leaves, so a change to their wording fails here."""
    engine, _, _ = publication_database

    def link_fails(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("calendar link failed")

    with Session(engine) as session:
        succeeded, speakers, later = (_capture(session) for _ in range(3))
        session.commit()
        assert _process(monkeypatch, session, succeeded) is not None
        stage = _failing_after_merging(RuntimeError("voiceprints failed"))
        assert _process(monkeypatch, session, speakers, stage) is None
        with monkeypatch.context() as patch:
            patch.setattr(pipeline, "auto_link_recording", link_fails)
            assert _process(monkeypatch, session, later) is None

    with Session(engine) as reader:
        reads = {
            recording_id: (
                reader.get(Recording, recording_id).status,
                _reported(reader.get(Recording, recording_id)),
            )
            for recording_id in (succeeded, speakers, later)
        }
    assert reads == {
        succeeded: (RecordingStatus.PROCESSED, None),
        speakers: (RecordingStatus.PROCESSED, "speakers"),
        later: (RecordingStatus.PROCESSED, "other"),
    }


async def _infer_speakers(engine: Engine, recording_id: int) -> None:
    """Retry Speaker Inference, as the route starts it, up to the queued task."""
    async_engine = create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": SCHEMA}},
    )
    try:
        async with AsyncSession(async_engine, expire_on_commit=False) as session:
            recording = await session.get(Recording, recording_id)
            owner = User(
                id=recording.user_id, username="fence-owner", hashed_password="x"
            )
            await routes_actions.infer_speakers_for_recording(
                recording.public_id, db=session, current_user=owner
            )
    finally:
        await async_engine.dispose()


def _hand_back_when_the_run_ends(session: Session, recording_id: int) -> None:
    intelligence._complete_speaker_inference_task(
        session, session.get(Recording, recording_id)
    )


def _hand_back_when_the_run_was_lost(session: Session, recording_id: int) -> None:
    side_runs.release_stranded_holds(
        session, side_runs.side_run_holds(session), live_task_ids=set()
    )


@pytest.mark.parametrize(
    "hand_back",
    [_hand_back_when_the_run_ends, _hand_back_when_the_run_was_lost],
    ids=["run-ends", "run-lost"],
)
def test_retry_speaker_inference_leaves_the_failure_until_a_full_run(
    publication_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    hand_back: Callable[[Session, int], None],
) -> None:
    """Its hold shows its own step, and hands back the one that said the run failed."""
    engine, _, _ = publication_database

    async def queued(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(id=f"inference-{uuid4()}")

    monkeypatch.setattr(routes_actions, "dispatch_task", queued)
    with Session(engine) as session:
        succeeded, failed = _capture(session), _capture(session)
        session.commit()
        assert _process(monkeypatch, session, succeeded) is not None
        stage = _failing_after_merging(RuntimeError("voiceprints failed"))
        assert _process(monkeypatch, session, failed, stage) is None
    held = {}
    for recording_id in (succeeded, failed):
        asyncio.run(_infer_speakers(engine, recording_id))
        with Session(engine) as reader:
            recording = reader.get(Recording, recording_id)
            held[recording_id] = (recording.processing_step, _reported(recording))
        with Session(engine) as session:
            hand_back(session, recording_id)
            session.commit()

    with Session(engine) as reader:
        ended = {
            recording_id: (
                reader.get(Recording, recording_id).processing_step,
                _reported(reader.get(Recording, recording_id)),
                HELD_STEP_KEY
                in (_load_transcript(reader, recording_id).settling_state or {}),
            )
            for recording_id in (succeeded, failed)
        }
    assert held == {
        succeeded: (SPEAKER_INFERENCE_STEP, None),
        failed: (SPEAKER_INFERENCE_STEP, None),
    }
    assert ended == {
        succeeded: ("Completed", None, False),
        failed: (
            "Speaker identification failed: voiceprints failed",
            "speakers",
            False,
        ),
    }
