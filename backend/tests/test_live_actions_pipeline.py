"""Final publication has one visible cutover and terminal failure statuses."""

import asyncio
import sys
from concurrent.futures import CancelledError
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import Engine, event
from sqlmodel import Session, col, select

from backend.core.exceptions import AudioProcessingError
from backend.models.pipeline import (
    ProcessingRunKind,
    TranscriptUtterance,
    TranscriptUtteranceState,
)
from backend.models.recording import Recording, RecordingStatus
from backend.models.recording_public import serialize_transcript
from backend.models.speaker import RecordingSpeaker
from backend.processing.live_asr_payload import _build_live_confidence_payload
from backend.tests.canonical_engine import _recording, _transcript
from backend.tests.canonical_engine import (
    publication_engine as publication_engine,
)
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_live_actions_preservation import _endpoint_client
from backend.tests.test_live_settling_finalisation import _closed_line, _final_segment
from backend.tests.test_pipeline_stages import (
    _FakeRecording,
    _FakeSession,
    _FakeTranscript,
    _install_happy_path_modules,
    _run_task,
)
from backend.utils.canonical_pipeline import (
    append_utterances_from_segments,
    build_transcript_segments_for_read,
    refresh_transcript_projection_from_canonical,
    serialize_canonical_utterances,
    update_utterance_speaker,
    update_utterance_text,
)
from backend.utils.canonical_pipeline.constants import ACTIVE_UTTERANCE_STATES
from backend.utils.canonical_pipeline.split import SplitCommand, split_utterance
from backend.utils.config_manager import config_manager
from backend.utils.final_run_records import load_final_run_record
from backend.utils.status_manager import update_recording_status
from backend.worker import tasks
from backend.worker.tasks import pipeline


@pytest.mark.parametrize(
    ("stage", "component_states", "failure"),
    [
        ("configuration", ("pending", "pending"), RuntimeError),
        ("configuration", ("processing", "generating"), AudioProcessingError),
        ("configuration", ("completed", "pending"), SoftTimeLimitExceeded),
        ("configuration", ("pending", "generating"), CancelledError),
        ("speakers", ("processing", "pending"), RuntimeError),
        ("speakers", ("completed", "generating"), AudioProcessingError),
        ("speakers", ("pending", "generating"), SoftTimeLimitExceeded),
        ("speakers", ("completed", "pending"), CancelledError),
    ],
)
def test_speaker_stage_failure_keeps_previous_view_and_terminal_error(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    component_states: tuple[str, str],
    failure: type[Exception],
) -> None:
    component_status, notes_status = component_states
    recording = _FakeRecording(740)
    transcript = _FakeTranscript(740)
    transcript.text = "Previous accepted view"
    transcript.segments = [{"text": transcript.text}]
    transcript.transcript_status = component_status
    transcript.notes_status = notes_status
    transcript.settling_state = {"settled": True}
    session = _FakeSession(recording, transcript)
    _install_happy_path_modules(monkeypatch)
    monkeypatch.setattr(tasks, "update_recording_status", update_recording_status)

    def fail_after_asr(*args: Any, **kwargs: Any) -> None:
        assert transcript.text == "Previous accepted view"
        assert transcript.segments == [{"text": "Previous accepted view"}]
        raise failure("speaker stage failed")

    monkeypatch.setattr(pipeline, "assign_and_identify_speakers", fail_after_asr)

    class BrokenConfiguration:
        @property
        def merged_config(self) -> Any:
            fail_after_asr()

    configuration = BrokenConfiguration() if stage == "configuration" else None
    if failure in {SoftTimeLimitExceeded, CancelledError}:
        with pytest.raises(failure):
            _run_task(monkeypatch, session, recording_id=740, llm_config=configuration)
    else:
        _run_task(monkeypatch, session, recording_id=740, llm_config=configuration)
    assert transcript.text == "Previous accepted view"
    assert transcript.segments == [{"text": "Previous accepted view"}]
    assert transcript.transcript_status == component_status
    assert recording.status == RecordingStatus.ERROR
    assert recording.processing_completed_at is None


def _context(session: Session, recording_id: int) -> Any:
    return SimpleNamespace(
        session=session,
        task=SimpleNamespace(update_state=lambda **kwargs: None),
        recording_id=recording_id,
        device_suffix="",
        temp_files=[],
        merged_config={},
    )


@pytest.mark.parametrize("canonical_failure", [False, True])
def test_final_result_is_published_only_with_canonical_projection(
    publication_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    canonical_failure: bool,
) -> None:
    monkeypatch.setattr(config_manager, "get", lambda key, default=None: default)
    with Session(publication_engine) as session:
        recording_id, _ = _closed_line(session)
        transcript = _transcript(session, recording_id)
        transcript.transcript_status = "processing"
        session.add(transcript)
        speaker = RecordingSpeaker(
            recording_id=recording_id,
            diarization_label="SPEAKER_00",
            local_name="Previous name",
        )
        session.add(speaker)
        session.commit()
        speaker.local_name = "Final name"
        session.add(speaker)
        commits: list[str] = []

        def observe_commit(committing: Session) -> None:
            with Session(publication_engine) as reader:
                commits.append(_transcript(reader, recording_id).text or "")

        event.listen(session, "after_commit", observe_commit)

        def fail_canonical(*args: Any, **kwargs: Any) -> None:
            assert transcript.text == "Hello world"
            assert transcript.segments[0]["text"] == "Hello world"
            raise RuntimeError("canonical failed")

        def after_publication(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("notes context failed")

        if canonical_failure:
            monkeypatch.setattr(
                pipeline, "finalize_utterances_from_segments", fail_canonical
            )
        monkeypatch.setattr(
            pipeline,
            "_build_automatic_meeting_intelligence_transcript",
            after_publication,
        )
        recording = session.get(Recording, recording_id)
        with pytest.raises(RuntimeError, match="failed"):
            pipeline._finalize_transcript_and_notes(
                _context(session, recording_id),
                recording,
                transcript,
                [_final_segment("whisper")],
                SimpleNamespace(provider=None),
                {"text": "Goodbye world", "language": "en"},
            )
        session.rollback()
        expected = "Hello world" if canonical_failure else "Goodbye world"
        assert _transcript(session, recording_id).text == expected
        assert [
            line["text"]
            for line in serialize_canonical_utterances(session, recording_id)
        ] == [expected]
        assert commits == ([] if canonical_failure else ["Goodbye world"])
        assert session.get(RecordingSpeaker, speaker.id).local_name == (
            "Previous name" if canonical_failure else "Final name"
        )
        assert _transcript(session, recording_id).transcript_status == (
            "processing" if canonical_failure else "completed"
        )


@pytest.mark.parametrize(
    "failure_type",
    [RuntimeError, AudioProcessingError, SoftTimeLimitExceeded, CancelledError],
)
def test_unmarked_preparation_failure_keeps_head_exception_and_state(
    monkeypatch: pytest.MonkeyPatch, failure_type: type[Exception]
) -> None:
    recording = _FakeRecording(741)
    transcript = _FakeTranscript(741)
    session = _FakeSession(recording, transcript)
    _install_happy_path_modules(monkeypatch)
    failure = failure_type("configuration failed")

    class BrokenConfiguration:
        @property
        def merged_config(self) -> Any:
            raise failure

    with pytest.raises(failure_type) as raised:
        _run_task(
            monkeypatch, session, recording_id=741, llm_config=BrokenConfiguration()
        )
    assert raised.value is failure
    assert recording.status == RecordingStatus.PROCESSED
    assert session.committed == 0
    assert transcript.transcript_status == "pending"


@pytest.mark.parametrize("failure_stage", [None, "speakers", "canonical"])
def test_unmarked_pipeline_publishes_asr_before_speakers(
    publication_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str | None,
) -> None:
    _install_happy_path_modules(
        monkeypatch,
        segments=[
            {"start": 0.0, "end": 1.0, "speaker": "UNKNOWN", "text": "hello world"}
        ],
    )
    monkeypatch.setattr(config_manager, "get", lambda key, default=None: default)
    monkeypatch.setattr(tasks, "update_recording_status", update_recording_status)
    from backend.worker.tasks import followups

    monkeypatch.setattr(
        followups, "dispatch_meeting_analysis_if_opted_in", lambda recording_id: False
    )
    with Session(publication_engine) as session:
        recording_id, _ = _closed_line(session)
        transcript = _transcript(session, recording_id)
        transcript.settling_state = None
        transcript.transcript_status = "processing"
        recording = session.get(Recording, recording_id)
        recording.audio_path = "/tmp/recording.wav"
        recording.duration_seconds = 60.0
        session.add(transcript)
        session.add(recording)
        session.commit()
        seen: list[str] = []

        def speakers(*args: Any, **kwargs: Any) -> None:
            with Session(publication_engine) as reader:
                visible = _transcript(reader, recording_id)
                assert visible.transcript_status == "completed"
                assert visible.text == "hello world"
                seen.append(visible.text)
            if failure_stage == "speakers":
                raise RuntimeError("speaker failed")

        def fail_canonical(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("canonical failed")

        monkeypatch.setattr(pipeline, "assign_and_identify_speakers", speakers)
        if failure_stage == "canonical":
            monkeypatch.setattr(
                pipeline, "finalize_utterances_from_segments", fail_canonical
            )
        result = _run_task(monkeypatch, session, recording_id=recording_id)
        session.expire_all()
        assert seen == ["hello world"]
        assert _transcript(session, recording_id).text == "hello world"
        assert _transcript(session, recording_id).transcript_status == "completed"
        assert session.get(Recording, recording_id).status == RecordingStatus.PROCESSED
        assert result == (
            {"status": "success", "recording_id": recording_id}
            if failure_stage is None
            else None
        )


# What each kind of work on line 1 of a capture leaves after a pass without words.
LIVE_WORK = {
    "untouched": [],
    "corrected": ["Accepted correction"],
    "corrected, speaker chosen": ["Accepted correction"],
    # A chosen speaker protects no wording, and there are no final words for it.
    "speaker chosen": [],
    "split": ["spoken", "line 1"],
}


def _captured(session: Session, settling_state: dict[str, Any] | None) -> int:
    """A stopped capture whose live lane published three whole lines."""
    recording_id = _recording(session)
    recording = session.get(Recording, recording_id)
    assert recording is not None
    recording.status = RecordingStatus.QUEUED
    recording.duration_seconds = 60.0
    transcript = _transcript(session, recording_id)
    transcript.transcript_status = "processing"
    transcript.settling_state = settling_state
    segments = [
        {
            "start": index * 2.0,
            "end": index * 2.0 + 2.0,
            "text": f"spoken line {index}",
            "speaker": "LIVE_00",
        }
        for index in range(3)
    ]
    for segment in segments:
        start_ms = round(segment["start"] * 1000)
        words = [
            {"word": word, "start": at * 0.5, "end": at * 0.5 + 0.4}
            for at, word in enumerate(segment["text"].split())
        ]
        segment["confidence_payload"] = _build_live_confidence_payload(
            region_segment_payloads=[
                {"start": 0.0, "end": 2.0, "text": segment["text"], "words": words}
            ],
            region_start_ms=start_ms,
            region_end_ms=start_ms + 2000,
        )
    append_utterances_from_segments(
        session,
        recording_id=recording_id,
        segments=segments,
        run_kind=ProcessingRunKind.LIVE,
        source="live",
        state_override=TranscriptUtteranceState.STABLE,
    )
    refresh_transcript_projection_from_canonical(session, recording_id)
    session.commit()
    return recording_id


def _work_on_line_1(session: Session, recording_id: int, work: str) -> None:
    line = serialize_canonical_utterances(session, recording_id)[1]
    target = {"recording_id": recording_id, "utterance_public_id": line["id"]}
    if "speaker chosen" in work:
        update_utterance_speaker(session, new_speaker_name="Alice Example", **target)
    if "corrected" in work:
        update_utterance_text(session, text="Accepted correction", **target)
    if work == "split":
        # Only settled words have the ids a split names, so give a whole line's
        # words some: the boundary is protected however the line came by it.
        row = session.exec(
            select(TranscriptUtterance).where(
                TranscriptUtterance.public_id == line["id"]
            )
        ).one()
        payload = deepcopy(row.confidence_payload or {})
        words = payload["asr_segments"][0]["words"]
        for order, word in enumerate(words):
            word.update(id=str(uuid4()), order=order, locked=False)
        row.confidence_payload = payload
        session.add(row)
        split_utterance(
            session,
            SplitCommand(recording_id, line["id"], words[1]["id"], line["revision"]),
        )
    session.commit()


def _run_without_words(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    recording_id: int,
    ending: str,
) -> None:
    """The whole final task over audio that yields no words. No model loads."""
    _install_happy_path_modules(monkeypatch)
    monkeypatch.setattr(tasks, "update_recording_status", update_recording_status)
    if ending == "no speech":
        monkeypatch.setattr(
            sys.modules["backend.processing.vad"],
            "mute_non_speech_segments",
            lambda *args, **kwargs: (True, 0.0),
        )

    def transcribe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert ending == "no words", "ASR must not run when VAD hears no speech"
        return {"text": "", "segments": []}

    monkeypatch.setattr(
        sys.modules["backend.processing.transcribe"], "transcribe_audio", transcribe
    )
    _run_task(monkeypatch, session, recording_id=recording_id)
    session.expire_all()


def _assert_every_read_shows(
    session: Session, recording_id: int, expected: list[str]
) -> None:
    """The rows and the stored projection agree.

    The recording page, notes, chat, exports and MCP read the rows; search and
    backups read the projection.
    """
    transcript = _transcript(session, recording_id)
    active = session.exec(
        select(TranscriptUtterance)
        .where(TranscriptUtterance.recording_id == recording_id)
        .where(col(TranscriptUtterance.state).in_(ACTIVE_UTTERANCE_STATES))
        .order_by(col(TranscriptUtterance.start_ms))
    ).all()
    stored = serialize_transcript(transcript, recording_public_id="recording")
    read = build_transcript_segments_for_read(session, recording_id)
    assert {
        "rows": [row.text for row in active],
        "read": [line["text"] for line in read],
        "stored": [line["text"] for line in stored.segments],
        "stored text": transcript.text,
    } == {
        "rows": expected,
        "read": expected,
        "stored": expected,
        "stored text": " ".join(expected),
    }
    assert all(row.state == TranscriptUtteranceState.FINALIZED for row in active)
    assert transcript.transcript_status == "completed"
    recording = session.get(Recording, recording_id)
    assert recording is not None and recording.status == RecordingStatus.PROCESSED


@pytest.mark.parametrize("ending", ["no speech", "no words"])
@pytest.mark.parametrize("settling_state", [{"settled": True}, None])
@pytest.mark.parametrize("work", LIVE_WORK)
def test_a_pass_without_words_keeps_protected_work_and_retires_the_rest(
    publication_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    work: str,
    settling_state: dict[str, Any] | None,
    ending: str,
) -> None:
    """A whole-line capture is reconciled as a settled one is (#1255)."""
    with Session(publication_engine) as session:
        recording_id = _captured(session, settling_state)
        _work_on_line_1(session, recording_id, work)
        _run_without_words(monkeypatch, session, recording_id, ending)
        _assert_every_read_shows(session, recording_id, LIVE_WORK[work])
        kept = serialize_canonical_utterances(session, recording_id)
        # No live label outlives the pass; a speaker a person chose does.
        assert all(
            (line["speaker_manually_edited"], line["speaker"] == "UNKNOWN")
            == ("chosen" in work, "chosen" not in work)
            for line in kept
        )
        assert not any("final_review" in line for line in kept)
        assert _transcript(session, recording_id).notes_status == "pending"


@pytest.mark.parametrize("source", ["import", "capture"])
def test_a_pass_without_speech_keeps_its_record_with_nothing_to_reconcile(
    publication_engine: Engine, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """An import has no transcript before its first pass; a capture may have no lines."""
    with Session(publication_engine) as session:
        recording_id = _recording(session)
        if source == "import":
            session.delete(_transcript(session, recording_id))
            session.commit()
        _run_without_words(monkeypatch, session, recording_id, "no speech")
        _assert_every_read_shows(session, recording_id, [])
        record = load_final_run_record(session, recording_id)
        assert record is not None and record.stored


@pytest.mark.parametrize("corrected", [False, True])
def test_the_page_of_a_silent_meeting_shows_only_corrected_lines(
    publication_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    corrected: bool,
) -> None:
    """Through the routes the recording page reads, on a whole-line capture."""
    engine, recording_id, lines = publication_database
    with Session(engine) as session:
        recording = session.get(Recording, recording_id)
        assert recording is not None
        recording.audio_path = "/tmp/recording.wav"
        recording.duration_seconds = 60.0
        session.add(recording)
        if corrected:
            update_utterance_text(
                session,
                recording_id=recording_id,
                utterance_public_id=lines[1]["id"],
                text="Accepted correction",
            )
        session.commit()
        _run_without_words(monkeypatch, session, recording_id, "no speech")

    async def read() -> tuple[dict[str, Any], dict[str, Any]]:
        async with _endpoint_client(engine, recording_id) as (client, url):
            detail = (await client.get(url)).json()
            feed = await client.get(f"/transcripts/{detail['id']}/utterances")
            return detail, feed.json()

    detail, feed = asyncio.run(read())
    expected = ["Accepted correction"] if corrected else []
    assert detail["status"] == "PROCESSED"
    assert detail["transcript"]["transcript_status"] == "completed"
    assert [line["text"] for line in detail["transcript"]["segments"]] == expected
    assert [line["text"] for line in feed["utterances"]] == expected


def test_settled_final_keeps_an_accepted_correction_past_a_later_failure(
    publication_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(publication_engine) as session:
        recording_id, line = _closed_line(session)
        transcript = _transcript(session, recording_id)
        update_utterance_text(
            session,
            recording_id=recording_id,
            utterance_public_id=line["id"],
            text="Accepted correction",
        )
        session.commit()
        monkeypatch.setattr(config_manager, "get", lambda key, default=None: default)

        def stop_after_commit(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("notes context failed")

        monkeypatch.setattr(
            pipeline,
            "_build_automatic_meeting_intelligence_transcript",
            stop_after_commit,
        )
        with pytest.raises(RuntimeError, match="notes context failed"):
            pipeline._finalize_transcript_and_notes(
                _context(session, recording_id),
                session.get(Recording, recording_id),
                transcript,
                [_final_segment("whisper")],
                SimpleNamespace(provider=None),
                {"text": "Goodbye world"},
            )
        session.rollback()
        assert _transcript(session, recording_id).text == "Accepted correction"
        assert (
            _transcript(session, recording_id).segments[0]["text"]
            == "Accepted correction"
        )
        assert (
            serialize_canonical_utterances(session, recording_id)[0]["text"]
            == "Accepted correction"
        )
