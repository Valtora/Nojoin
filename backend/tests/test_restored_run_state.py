"""A restored meeting keeps what its last processing run left it with.

A failed or interrupted reprocess keeps the transcript it would have replaced,
and a retry here keeps it as a retry on the original would (#1317). A meeting
whose run failed after transcription still says so, Retry Speaker Inference's
hold or not (#1311).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

from backend.api.v1.endpoints.recordings import helpers, routes_actions
from backend.core.backup.format import (
    RESTORED_RECORDING_INTERRUPTED_MESSAGE,
    RESTORED_REPROCESS_INTERRUPTED_MESSAGE,
)
from backend.core.backup.restore.run_state import kept_run_state
from backend.models.pipeline import TranscriptUtterance, TranscriptUtteranceState
from backend.models.recording import SPEAKER_INFERENCE_STEP, Recording, RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.tests.test_backup_settling_state_postgres import engine as engine
from backend.tests.test_restored_reprocess_notes import (
    _back_up_and_restore,
    _fail_transcription,
    _page,
    _published_meeting,
    _retry,
    _with_api,
)
from backend.tests.test_settled_reprocess_notes import _run_pass
from backend.utils.canonical_pipeline import (
    build_transcript_segments_for_read,
    update_utterance_speaker,
    update_utterance_text,
)
from backend.utils.canonical_pipeline.background_carry import background_choices
from backend.utils.canonical_pipeline.queries import list_active_utterances
from backend.utils.held_processing_step import HELD_STEP_KEY
from backend.utils.reprocess_publication import reprocess_replacement_running
from backend.worker.tasks import final_publication, pipeline

CORRECTED = "We launch in June."
FAILED_STEP = "Speaker identification failed: voiceprints failed"


@pytest.fixture(autouse=True)
def recordings_have_audio(monkeypatch: pytest.MonkeyPatch, stub_celery_dispatch: Any):
    monkeypatch.setattr(helpers, "_recording_has_audio", lambda recording: True)


@contextmanager
def _edit(engine: Engine, recording_id: int) -> Iterator[tuple[Recording, Transcript]]:
    with Session(engine) as session:
        recording = session.get(Recording, recording_id)
        assert recording is not None
        transcript = session.exec(select(Transcript)).one()
        yield recording, transcript
        session.add(recording)
        session.add(transcript)
        session.commit()


def _worked_on_meeting(engine: Engine) -> int:
    """A processed meeting whose line was corrected and speaker named by hand."""
    recording_id = _published_meeting(engine)
    with Session(engine) as session:
        [line] = session.exec(select(TranscriptUtterance)).all()
        update_utterance_text(
            session,
            recording_id=recording_id,
            utterance_public_id=line.public_id,
            text=CORRECTED,
        )
        update_utterance_speaker(
            session,
            recording_id=recording_id,
            utterance_public_id=line.public_id,
            new_speaker_name="Alice Example",
        )
        session.commit()
    return recording_id


def _transcript_shown(engine: Engine, recording_id: int) -> list[tuple[Any, ...]]:
    """Each line as the page, notes, chat and exports read it, with its speaker."""
    with Session(engine) as session:
        names = {
            speaker.diarization_label: speaker.local_name or speaker.name
            for speaker in session.exec(select(RecordingSpeaker)).all()
        }
        return [
            (
                line["text"],
                names.get(line["speaker"]),
                line["text_manually_edited"],
                line["speaker_manually_edited"],
            )
            for line in build_transcript_segments_for_read(session, recording_id)
        ]


def _state(engine: Engine) -> dict[str, Any]:
    with Session(engine) as session:
        recording = session.exec(select(Recording)).one()
        transcript = session.exec(select(Transcript)).one()
        return {
            "status": recording.status,
            "step": recording.processing_step,
            "transcript": transcript.transcript_status,
            "error": transcript.error_message,
            "markers": transcript.settling_state,
            "running": reprocess_replacement_running(transcript),
        }


WORK = [(CORRECTED, "Alice Example", True, True)]


# A large restore can take long enough to finalise that a retry comes first.
@pytest.mark.parametrize("finalised", [True, False])
@pytest.mark.parametrize("backed_up", ["after it failed", "while it ran"])
def test_a_retry_here_keeps_the_transcript_the_reprocess_retained(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, backed_up: str, finalised: bool
) -> None:
    original_id = _worked_on_meeting(engine)
    assert _transcript_shown(engine, original_id) == WORK
    _retry(engine, original_id)
    if backed_up == "after it failed":
        _fail_transcription(monkeypatch, engine, original_id)

    recording_id = _back_up_and_restore(engine, monkeypatch, finalised=finalised)

    assert _transcript_shown(engine, recording_id) == WORK
    # A retry can fail as well, so the transcript has to outlive more than one.
    for _ in range(2):
        _retry(engine, recording_id)
        assert _page(engine, recording_id).previous_publication_available
        assert _state(engine)["running"]
        assert _transcript_shown(engine, recording_id) == WORK

        _fail_transcription(monkeypatch, engine, recording_id)
        assert _state(engine)["status"] == RecordingStatus.ERROR
        assert _transcript_shown(engine, recording_id) == WORK

    _retry(engine, recording_id)
    _run_pass(monkeypatch, engine, recording_id, provider="none")
    state = _state(engine)
    assert (state["status"], state["markers"]) == (RecordingStatus.PROCESSED, None)
    shown = _transcript_shown(engine, recording_id)
    assert shown and not {line[0] for line in shown} & {CORRECTED}
    assert "Alice Example" not in {line[1] for line in shown}


def test_a_background_choice_outlives_a_retry_that_comes_before_the_rebuild(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass that replaces the lines takes the choices from them (#1207)."""
    original_id = _published_meeting(engine)
    with Session(engine) as session:
        speaker = session.exec(select(RecordingSpeaker)).one()
        speaker.is_background = True
        session.add(speaker)
        session.commit()
    _retry(engine, original_id)
    _fail_transcription(monkeypatch, engine, original_id)

    recording_id = _back_up_and_restore(engine, monkeypatch, finalised=False)
    _retry(engine, recording_id)

    with Session(engine) as session:
        lines = list_active_utterances(session, recording_id)
        [choice] = background_choices(session, recording_id, lines).speakers
        assert choice.speech == ((0, 1000),)


def test_a_failed_reprocess_restores_as_it_read(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_id = _published_meeting(engine)
    _retry(engine, original_id)
    _fail_transcription(monkeypatch, engine, original_id)
    before = _state(engine)
    assert before["markers"] == {"reprocess_pending": True}
    assert "engine crashed" in before["error"]

    _back_up_and_restore(engine, monkeypatch)

    assert _state(engine) == before


def test_a_reprocess_caught_running_hands_the_transcript_back(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing here will finish it, so it must not go on refusing edits and notes."""
    original_id = _published_meeting(engine)
    _retry(engine, original_id)
    assert _state(engine)["running"]

    recording_id = _back_up_and_restore(engine, monkeypatch)

    assert _state(engine) == {
        "status": RecordingStatus.ERROR,
        "step": RESTORED_REPROCESS_INTERRUPTED_MESSAGE,
        "transcript": "completed",
        "error": None,
        "markers": None,
        "running": False,
    }
    page = _page(engine, recording_id)
    assert page.processing_step == RESTORED_REPROCESS_INTERRUPTED_MESSAGE
    assert page.transcript is not None
    assert [line["text"] for line in page.transcript.segments] == ["We launch."]


def test_a_reprocess_failing_as_the_backup_was_taken_keeps_its_reason(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The transcription's failure commits before the recording's."""
    original_id = _published_meeting(engine)
    _retry(engine, original_id)
    _fail_transcription(monkeypatch, engine, original_id)
    with _edit(engine, original_id) as (recording, transcript):
        recording.status = RecordingStatus.PROCESSING
        error = transcript.error_message

    _back_up_and_restore(engine, monkeypatch)

    state = _state(engine)
    assert (state["status"], state["error"]) == (RecordingStatus.ERROR, error)
    assert state["markers"] == {"reprocess_pending": True}


def test_a_reprocess_that_had_published_restores_as_processed(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_id = _published_meeting(engine)
    with _edit(engine, original_id) as (recording, transcript):
        recording.status = RecordingStatus.PROCESSING
        recording.processing_step = "Generating notes..."
        transcript.settling_state = {"reprocess_published": True}

    _back_up_and_restore(engine, monkeypatch)

    state = _state(engine)
    assert (state["status"], state["step"]) == (RecordingStatus.PROCESSED, None)
    assert state["markers"] is None


def test_a_failed_first_pass_still_keeps_its_live_lines(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_id = _published_meeting(engine)
    with Session(engine) as session:
        line = session.exec(select(TranscriptUtterance)).one()
        line.state = TranscriptUtteranceState.PROVISIONAL
        line.source_kind = "live"
        session.add(line)
        session.commit()
    with _edit(engine, original_id) as (recording, transcript):
        recording.status = RecordingStatus.ERROR
        transcript.fail_transcription("Transcription failed: engine crashed")
        transcript.segments = [
            {**segment, "provisional": True, "segment_source": "live"}
            for segment in transcript.segments
        ]
        # No pass sets it here, and it must not come across if one had.
        transcript.settling_state = {"reprocess_pending": True}

    recording_id = _back_up_and_restore(engine, monkeypatch)

    assert _state(engine)["markers"] is None
    shown = _transcript_shown(engine, recording_id)
    _retry(engine, recording_id)
    assert not _state(engine)["running"]
    assert _transcript_shown(engine, recording_id) == shown != []


PUBLISHED = {"text": "We launch.", "provisional": False, "segment_source": "finalize"}
LIVE = {"text": "We launch.", "provisional": True, "segment_source": "live"}


@pytest.mark.parametrize(
    ("state", "segments", "kept"),
    [
        ({}, [PUBLISHED], {"reprocess_pending": True}),
        # A corrected line keeps its live source, and an older one names none.
        ({}, [{**LIVE, "provisional": False}], {"reprocess_pending": True}),
        ({}, [{"text": "We launch."}], {"reprocess_pending": True}),
        ({}, [LIVE, PUBLISHED], {"reprocess_pending": True}),
        ({}, [LIVE], None),
        ({}, [], None),
        ({}, None, None),
        ({"settled": True}, [PUBLISHED], {"settled": True}),
        (
            {"eligible": True, "epoch": 4, "resume_boundaries_ms": [5]},
            [PUBLISHED],
            {"resume_boundaries_ms": [5], "reprocess_pending": True},
        ),
    ],
)
def test_the_marker_is_kept_only_over_published_lines(
    state: dict[str, Any], segments: Any, kept: dict[str, Any] | None
) -> None:
    archived = {**state, "reprocess_pending": True, "reprocess_published": True}
    row = {"settling_state": archived, "segments": segments}
    assert kept_run_state(row) == kept


def _fail_after_transcription(engine: Engine, recording_id: int) -> None:
    with _edit(engine, recording_id) as (recording, _):
        recording.processing_completed_at = None
        recording.processing_step = FAILED_STEP


def _hold_for_speaker_inference(engine: Engine, recording_id: int) -> None:
    asyncio.run(
        _with_api(
            engine,
            recording_id,
            lambda session, public_id, owner: (
                routes_actions.infer_speakers_for_recording(
                    public_id, db=session, current_user=owner
                )
            ),
        )
    )
    state = _state(engine)
    assert state["step"] == SPEAKER_INFERENCE_STEP
    assert state["markers"] == {HELD_STEP_KEY: FAILED_STEP}


@pytest.mark.parametrize("held", [False, True])
def test_a_failure_after_transcription_is_still_reported(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    original_id = _published_meeting(engine)
    _fail_after_transcription(engine, original_id)
    before = _page(engine, original_id)
    assert before.failed_after_transcription == "speakers"
    if held:
        _hold_for_speaker_inference(engine, original_id)

    recording_id = _back_up_and_restore(engine, monkeypatch)

    after = _page(engine, recording_id)
    assert after.status == RecordingStatus.PROCESSED
    assert after.failed_after_transcription == "speakers"
    assert after.processing_step == FAILED_STEP
    assert _state(engine)["markers"] is None


def test_a_held_meeting_from_before_the_hold_kept_its_step_reads_as_finished(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_id = _published_meeting(engine)
    _fail_after_transcription(engine, original_id)
    _hold_for_speaker_inference(engine, original_id)
    with _edit(engine, original_id) as (_, transcript):
        transcript.settling_state = None

    recording_id = _back_up_and_restore(engine, monkeypatch)

    after = _page(engine, recording_id)
    assert (after.status, after.processing_step) == (RecordingStatus.PROCESSED, None)


def test_a_run_that_failed_before_transcription_keeps_its_reason(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such a reprocess hands its transcript back, so only the step says why."""

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("diarisation crashed")

    original_id = _published_meeting(engine)
    _retry(engine, original_id)
    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_run_final_diarization_stage", fail)
        _run_pass(monkeypatch, engine, original_id, provider="none")
    before = _state(engine)
    assert before["step"] == final_publication.failure_step(
        None, RuntimeError("diarisation crashed")
    )
    assert before["transcript"] == "completed"

    _back_up_and_restore(engine, monkeypatch)

    assert _state(engine) == before


def test_an_interrupted_first_pass_still_asks_to_be_reprocessed(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_id = _published_meeting(engine)
    with _edit(engine, original_id) as (recording, transcript):
        recording.status = RecordingStatus.PROCESSING
        recording.processing_step = "Transcribing audio..."
        transcript.transcript_status = "pending"

    _back_up_and_restore(engine, monkeypatch)

    state = _state(engine)
    assert (state["status"], state["step"]) == (RecordingStatus.ERROR, None)
    assert state["transcript"] == "error"
    assert state["error"] == RESTORED_RECORDING_INTERRUPTED_MESSAGE
