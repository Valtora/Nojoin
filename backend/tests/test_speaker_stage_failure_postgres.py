"""A failed speaker stage still replaces the live lines with the final words (#1264).

Covers a first pass without word settling. One with settled words keeps its
previous view instead (``test_pipeline_notes_publication_parity.py``), and so
does a reprocess (``test_reprocess_worker_retention.py``).
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from concurrent.futures import CancelledError
from copy import deepcopy
from typing import Any
from uuid import uuid4

import pytest
from billiard.exceptions import Terminated
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import Engine, event
from sqlmodel import Session, select

from backend.api.v1.endpoints.recordings import routes_actions
from backend.core.exceptions import AudioProcessingError
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.processing import embedding
from backend.tests.live_naming_fixtures import ONE, THREE, TWO, seed_live_lines
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_pipeline_stages import _install_happy_path_modules, _run_task
from backend.tests.test_reprocess_reset_postgres import _reprocess
from backend.utils.canonical_pipeline import (
    build_transcript_segments_for_read,
    serialize_canonical_utterances,
    update_utterance_speaker,
    update_utterance_text,
)
from backend.utils.config_manager import config_manager
from backend.utils.speaker_names.events import UserNameAct
from backend.utils.speaker_names.live import SURFACE_LIVE, record_live_speaker_name
from backend.utils.status_manager import update_recording_status
from backend.worker import tasks
from backend.worker.tasks import followups, pipeline, speaker_assignment

LIVE = [
    (0.0, 10.0, ONE, True),
    (12.0, 14.0, TWO, True),
    (15.0, 17.0, TWO, True),
    (20.0, 24.0, THREE, True),
]
# The speaker labels a final pass with both diarisers gives its lines.
FINAL = [
    {"start": 0.2, "end": 10.3, "speaker": "N:L0", "text": "Final first."},
    {"start": 11.9, "end": 17.2, "speaker": "N:L1", "text": "Final second."},
    {"start": 19.8, "end": 24.1, "speaker": "N:L2", "text": "Final third."},
]
FINAL_TEXTS = [segment["text"] for segment in FINAL]


def _capture(session: Session) -> int:
    """A stopped capture without word settling, its live lines labelled."""
    owner_id = session.exec(select(Recording.user_id)).first()
    recording = Recording(
        name="Weekly planning",
        audio_path=f"/tmp/capture-{uuid4()}.wav",
        duration_seconds=60,
        user_id=owner_id,
        status=RecordingStatus.QUEUED,
    )
    session.add(recording)
    session.flush()
    recording_id = int(recording.id)
    session.add(Transcript(recording_id=recording_id, text="", segments=[]))
    session.flush()
    seed_live_lines(session, recording_id, LIVE)
    return recording_id


def _work_on_live_lines(session: Session, recording_id: int) -> None:
    """Correct the first line, name a live speaker, choose the last line's speaker."""
    lines = serialize_canonical_utterances(session, recording_id)
    update_utterance_text(
        session,
        recording_id=recording_id,
        utterance_public_id=lines[0]["id"],
        text="Corrected first.",
    )
    record_live_speaker_name(
        session,
        recording_id,
        TWO,
        UserNameAct("Alice Example", None, None, SURFACE_LIVE),
    )
    update_utterance_speaker(
        session,
        recording_id=recording_id,
        utterance_public_id=lines[3]["id"],
        new_speaker_name="Bob Example",
    )
    session.commit()


def _process(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    recording_id: int,
    speaker_stage: Callable[..., None] | None = None,
) -> Any:
    """The whole final task with its models stubbed, and the real speaker stage."""
    with monkeypatch.context() as patch:
        _install_happy_path_modules(patch, segments=FINAL)
        patch.setitem(sys.modules, "backend.processing.embedding", embedding)
        patch.setattr(config_manager, "get", lambda key, default=None: default)
        patch.setattr(
            pipeline,
            "combine_and_consolidate_segments",
            lambda *a, **k: deepcopy(FINAL),
        )
        patch.setattr(tasks, "update_recording_status", update_recording_status)
        patch.setattr(followups, "dispatch_post_processing_followups", lambda _: None)
        if speaker_stage is not None:
            patch.setattr(pipeline, "assign_and_identify_speakers", speaker_stage)
        return _run_task(patch, session, recording_id=recording_id)


def _failing_after_merging(failure: BaseException) -> Callable[..., None]:
    """The stage did its work, then failed: its merges must go with its rows."""

    def stage(
        ctx: Any, recording: Recording, final_segments: list[dict], diarization: Any
    ) -> None:
        speaker_assignment.assign_and_identify_speakers(
            ctx, recording, final_segments, diarization
        )
        for segment in final_segments:
            segment["speaker"] = "N:L2"
        raise failure

    return stage


def _transcript_view(engine: Engine, recording_id: int) -> dict[str, Any]:
    """What a page, notes, chat, an export or MCP reads, and what search stores."""
    with Session(engine) as reader:
        transcript = reader.exec(
            select(Transcript).where(Transcript.recording_id == recording_id)
        ).one()
        names = {
            speaker.diarization_label: speaker.local_name or speaker.name
            for speaker in reader.exec(
                select(RecordingSpeaker).where(
                    RecordingSpeaker.recording_id == recording_id
                )
            ).all()
        }
        lines = serialize_canonical_utterances(
            reader, recording_id, include_confidence_payload=True
        )
        read = build_transcript_segments_for_read(reader, recording_id)
        return {
            "status": transcript.transcript_status,
            "read": [line["text"] for line in read],
            "stored": [segment["text"] for segment in transcript.segments],
            "text": transcript.text,
            "lines": [
                {
                    "text": line["text"],
                    "bounds": (line["start_ms"], line["end_ms"]),
                    "speaker": names.get(line["speaker"], line["speaker"]),
                    "state": line["state"],
                    "text_edited": line["text_manually_edited"],
                    "speaker_edited": line["speaker_manually_edited"],
                    "review": (line.get("confidence_payload") or {}).get(
                        "final_review"
                    ),
                }
                for line in lines
            ],
        }


def _assert_every_read_shows(
    engine: Engine, recording_id: int, expected: list[str]
) -> None:
    view = _transcript_view(engine, recording_id)
    assert {
        "lines": [line["text"] for line in view["lines"]],
        "read": view["read"],
        "stored": view["stored"],
    } == dict.fromkeys(("lines", "read", "stored"), expected)


def test_the_lines_match_a_successful_run(
    publication_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final words, with the work done during the meeting carried as ever."""
    engine, _, _ = publication_database
    with Session(engine) as session:
        succeeded, failed = _capture(session), _capture(session)
        for recording_id in (succeeded, failed):
            _work_on_live_lines(session, recording_id)
        before = session.exec(
            select(Transcript.change_sequence).where(Transcript.recording_id == failed)
        ).one()
        assert _process(monkeypatch, session, succeeded) is not None
        failure = RuntimeError("voiceprints failed")
        result = _process(monkeypatch, session, failed, _failing_after_merging(failure))
        assert result is None
    _assert_every_read_shows(
        engine, failed, ["Corrected first.", "Final second.", "Final third."]
    )
    view = _transcript_view(engine, failed)
    assert view == _transcript_view(engine, succeeded)
    assert [
        (line["text"], line["speaker"], line["speaker_edited"])
        for line in view["lines"]
    ] == [
        ("Corrected first.", "Speaker 1", False),
        ("Final second.", "Alice Example", False),
        ("Final third.", "Bob Example", True),
    ]
    assert view["lines"][0]["review"]["text"] == "Final first."
    with Session(engine) as reader:
        recording = reader.get(Recording, failed)
        assert recording.status == RecordingStatus.PROCESSED
        assert recording.processing_completed_at is None
        assert (
            recording.processing_step
            == "Speaker identification failed: voiceprints failed"
        )
        # An open page learns that its lines were replaced.
        after = reader.exec(
            select(Transcript.change_sequence).where(Transcript.recording_id == failed)
        ).one()
        assert after > before


def test_the_words_are_published_when_no_speaker_can_be_assigned(
    publication_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each voice the final pass heard still gets a speaker, named by its order."""
    engine, _, _ = publication_database
    statements: list[str] = []

    def observe(connection: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("speaker assignment failed")

    monkeypatch.setattr(speaker_assignment, "assign_and_identify_speakers", fail)
    with Session(engine) as session:
        recording_id = _capture(session)
        event.listen(engine, "before_cursor_execute", observe)
        event.listen(engine, "rollback", lambda _: statements.append("ROLLBACK"))
        _process(monkeypatch, session, recording_id, fail)
    _assert_every_read_shows(engine, recording_id, FINAL_TEXTS)
    assert [
        line["speaker"] for line in _transcript_view(engine, recording_id)["lines"]
    ] == ["Speaker 1", "Speaker 2", "Speaker 3"]

    # A speaker row locks its recording, and a delete takes Transcript first (#816).
    written = next(
        index
        for index, statement in enumerate(statements)
        if statement.startswith("INSERT INTO recording_speakers")
    )
    begun = max(i for i, s in enumerate(statements[:written]) if s == "ROLLBACK")
    assert any(
        "FROM transcripts" in statement and "FOR UPDATE" in statement
        for statement in statements[begun:written]
    )


@pytest.mark.parametrize(
    "failure",
    [
        AudioProcessingError("voiceprints failed"),
        SoftTimeLimitExceeded("time limit"),
        Terminated("stopped"),
        CancelledError("cancelled"),
    ],
    ids=lambda failure: type(failure).__name__,
)
def test_every_way_the_stage_ends_early_publishes_the_words(
    publication_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    """A stopped task still reaches Celery as it was raised."""
    engine, _, _ = publication_database
    stopped = not isinstance(failure, AudioProcessingError)
    with Session(engine) as session:
        recording_id = _capture(session)
        stage = _failing_after_merging(failure)
        if stopped:
            with pytest.raises(type(failure)) as raised:
                _process(monkeypatch, session, recording_id, stage)
            assert raised.value is failure
        else:
            _process(monkeypatch, session, recording_id, stage)
    _assert_every_read_shows(engine, recording_id, FINAL_TEXTS)
    with Session(engine) as reader:
        assert reader.get(Recording, recording_id).status == (
            RecordingStatus.ERROR if stopped else RecordingStatus.PROCESSED
        )


def test_a_stop_while_publishing_the_words_reaches_celery(
    publication_database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, _ = publication_database
    stop = SoftTimeLimitExceeded("time limit")

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("voiceprints failed")

    def interrupt(*args: Any, **kwargs: Any) -> None:
        raise stop

    monkeypatch.setattr(speaker_assignment, "assign_and_identify_speakers", interrupt)
    with Session(engine) as session:
        recording_id = _capture(session)
        with pytest.raises(SoftTimeLimitExceeded) as raised:
            _process(monkeypatch, session, recording_id, fail)
        assert raised.value is stop
    with Session(engine) as reader:
        assert reader.get(Recording, recording_id).status == RecordingStatus.ERROR


def test_retry_processing_replaces_the_lines_of_a_failed_speaker_stage(
    publication_database: Database,
    stub_celery_dispatch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same words come back from the retry, which must publish them again."""
    engine, _, _ = publication_database
    with Session(engine) as session:
        recording_id = _capture(session)
        _process(
            monkeypatch,
            session,
            recording_id,
            _failing_after_merging(RuntimeError("voiceprints failed")),
        )
    _assert_every_read_shows(engine, recording_id, FINAL_TEXTS)
    first_run = _transcript_view(engine, recording_id)
    monkeypatch.setattr(routes_actions, "_recording_has_audio", lambda recording: True)
    asyncio.run(_reprocess(engine, recording_id))
    # The failed run's words stay readable until the retry replaces them.
    _assert_every_read_shows(engine, recording_id, FINAL_TEXTS)
    with Session(engine) as session:
        assert _process(monkeypatch, session, recording_id) is not None
    assert _transcript_view(engine, recording_id) == first_run
    with Session(engine) as reader:
        recording = reader.get(Recording, recording_id)
        assert recording.status == RecordingStatus.PROCESSED
        assert recording.processing_step == "Completed"
