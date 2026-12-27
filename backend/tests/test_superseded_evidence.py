"""A processed meeting's replaced lines drop their word evidence, and lose nothing.

Live transcription replaces its lines many times over, and each replaced one
held the words it was decided from. The complete final task runs here, with
only Whisper and pyannote faked, on two copies of one live meeting: one drops
that evidence as it finishes, the other keeps it as earlier releases did, and a
reprocess must leave the two alike. Names and text are made up.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pytest
import soundfile as sf
from sqlalchemy import create_engine, func
from sqlmodel import Session, col, select

from backend.core import db as core_db
from backend.core.db import driver_urls
from backend.models.pipeline import TranscriptUtterance, TranscriptUtteranceState
from backend.models.recording import Recording, RecordingStatus
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.tests.canonical_engine import _transcript
from backend.tests.postgres_setup import migrate_empty_database
from backend.tests.test_canonical_publication_fence import Database
from backend.tests.test_canonical_publication_fence import (
    publication_database as publication_database,
)
from backend.tests.test_live_settling_publication import _request
from backend.tests.test_manual_speaker_carry import SHORT_PICK_FINAL, _final
from backend.tests.test_manual_speaker_carry import final_task as final_task
from backend.tests.test_recording_tag_once_migration_postgres import _alembic
from backend.tests.test_recording_tag_once_migration_postgres import (
    scratch_database as scratch_database,
)
from backend.tests.test_reprocess_reset_postgres import _reprocess
from backend.utils.canonical_pipeline import (
    serialize_canonical_utterances,
    update_utterance_speaker,
    update_utterance_text,
)
from backend.utils.canonical_pipeline.live_settling import (
    close_live_settling,
    publish_live_settling,
)
from backend.utils.canonical_pipeline.split import SplitCommand, split_utterance
from backend.worker.tasks import pipeline
from backend.worker.tasks.superseded_evidence import clear_superseded_evidence

BEFORE = "b7c2f9d41e85"
CLEARED = "c4e7a1d95b30"


def _replaced_with_evidence(session: Session, recording_id: int) -> int:
    return session.exec(
        select(func.count())
        .select_from(TranscriptUtterance)
        .where(TranscriptUtterance.recording_id == recording_id)
        .where(TranscriptUtterance.state == TranscriptUtteranceState.SUPERSEDED)
        .where(col(TranscriptUtterance.confidence_payload).is_not(None))
    ).one()


def _capture(session: Session, name: str, audio: Path) -> int:
    """A settled live capture whose newest words were first heard wrong."""
    user = User(username=name, hashed_password="x")
    session.add(user)
    session.flush()
    recording = Recording(
        name=name,
        audio_path=str(audio),
        user_id=user.id,
        status=RecordingStatus.UPLOADING,
    )
    session.add(recording)
    session.flush()
    recording_id = recording.id
    assert recording_id is not None
    session.add(
        Transcript(
            recording_id=recording_id,
            text="",
            segments=[],
            settling_state={
                "version": 1,
                "eligible": True,
                "generation": f"capture-{name}",
                "capture_epoch": 0,
                "sealed": False,
                "phase": "live",
                "policy": {"enabled": True},
            },
        )
    )
    session.commit()
    spoken = [
        word
        for segment in _final(SHORT_PICK_FINAL, timed=True)
        for word in segment["words"]
    ]
    for step in range(16):
        end_ms = (step + 1) * 2000
        heard = [
            {
                "word": word["word"] if end_ms - at > 2000 else f"{word['word']}x",
                "start_ms": at,
                "end_ms": round(word["end"] * 1000),
            }
            for word in spoken
            if end_ms - 10000 <= (at := round(word["start"] * 1000)) < end_ms
        ]
        assert publish_live_settling(
            session,
            request=_request(session, recording_id, step, end_ms=end_ms),
            words=heard,
        ).accepted
        session.commit()
    assert close_live_settling(session, recording_id=recording_id)
    session.commit()
    return recording_id


def _edit(session: Session, recording_id: int) -> None:
    """Correct one live line, split another, and choose speakers for two."""
    first, second, *_, last = serialize_canonical_utterances(session, recording_id)
    update_utterance_text(
        session,
        recording_id=recording_id,
        utterance_public_id=first["id"],
        text="Corrected words",
    )
    _, half = split_utterance(
        session,
        SplitCommand(
            recording_id=recording_id,
            utterance_public_id=second["id"],
            before_word_id=second["words"][2]["id"],
            expected_revision=second["revision"],
        ),
    )
    for line, name in ((half.public_id, "Carol Example"), (last["id"], "Dana Example")):
        update_utterance_speaker(
            session,
            recording_id=recording_id,
            utterance_public_id=line,
            new_speaker_name=name,
        )
    session.commit()


COMPARED = (
    "start_ms",
    "end_ms",
    "text",
    "text_manually_edited",
    "speaker_manually_edited",
    "background",
)


def _shown(session: Session, recording_id: int) -> list[dict[str, Any]]:
    """Each line's times, words, speaker, locks and name, and the words it hides."""
    session.expire_all()
    names = {
        speaker.id: speaker.local_name or speaker.name or speaker.diarization_label
        for speaker in session.exec(
            select(RecordingSpeaker).where(
                RecordingSpeaker.recording_id == recording_id
            )
        )
    }
    return [
        {
            **{field: line[field] for field in COMPARED},
            "name": names.get(line["recording_speaker_id"]),
            "words": [
                (word["word"], word["start_ms"], word["end_ms"], word["locked"])
                for word in line["words"]
            ],
            "heard": (line.get("final_review") or {}).get("text"),
        }
        for line in serialize_canonical_utterances(session, recording_id)
    ]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_a_reprocess_is_the_same_without_the_replaced_lines_evidence(
    publication_database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    final_task: Any,
) -> None:
    engine, _, _ = publication_database
    monkeypatch.setattr(core_db, "sync_engine", engine)
    speech = 0.1 * np.sin(np.arange(31 * 16000) * 0.08)

    def process(session: Session, recording_id: int) -> None:
        with monkeypatch.context() as patched:
            patched.setattr(pipeline.process_recording_task, "_session", session)
            result = pipeline.process_recording_task.run(recording_id)
        assert result == {"status": "success", "recording_id": recording_id}
        # The notes it queued would refuse a reprocess until they are written.
        _transcript(session, recording_id).notes_status = "completed"
        session.commit()

    after: dict[str, list[list[dict[str, Any]]]] = {}
    for name in ("dropped", "kept"):
        with Session(engine) as session, monkeypatch.context() as patched:
            if name == "kept":
                patched.setattr(
                    pipeline, "clear_superseded_evidence_after_run", lambda *_: None
                )
            audio = tmp_path / f"{name}.wav"
            sf.write(audio, speech, 16000)
            recording_id = _capture(session, name, audio)
            _edit(session, recording_id)
            session.get_one(Recording, recording_id).status = RecordingStatus.QUEUED
            session.commit()

            process(session, recording_id)
            assert (_replaced_with_evidence(session, recording_id) == 0) == (
                name == "dropped"
            )
            published = _shown(session, recording_id)
            session.commit()

            asyncio.run(_reprocess(engine, recording_id))
            process(session, recording_id)
            after[name] = [published, _shown(session, recording_id)]

    assert after["dropped"] == after["kept"]
    lines = after["dropped"][1]
    assert lines[0]["text"] == "Corrected words"
    assert lines[0]["text_manually_edited"] is True
    assert {line["name"] for line in lines if line["speaker_manually_edited"]} == {
        "Carol Example",
        "Dana Example",
    }


# Recording status, transcript status, settling state, the states of the lines
# beside the replaced one, and whether that one keeps its evidence.
MEETINGS = {
    "processed": ("PROCESSED", "completed", {"settled": True}, ["finalized"], False),
    "without speech": ("PROCESSED", "completed", None, [], False),
    "processing": ("PROCESSING", "completed", None, ["finalized"], True),
    "failed": ("ERROR", "error", {"settled": True}, ["provisional"], True),
    "on its live lines": ("PROCESSED", "completed", None, ["provisional"], True),
    "awaiting a reprocess": (
        "PROCESSED",
        "completed",
        {"reprocess_pending": True},
        ["finalized"],
        True,
    ),
}


def _seed_meetings(conn: psycopg.Connection) -> None:
    conn.execute(
        "INSERT INTO users (id, created_at, updated_at, username, hashed_password,"
        " is_active, is_superuser, role, force_password_change)"
        " VALUES (1, now(), now(), 'alice', 'x', true, false, 'user', false)"
    )
    for number, (name, meeting) in enumerate(MEETINGS.items(), start=1):
        status, transcript_status, settling, others, _ = meeting
        conn.execute(
            "INSERT INTO recordings (id, created_at, updated_at, name, public_id,"
            " meeting_uid, audio_path, status, upload_progress, processing_progress,"
            " is_archived, is_deleted, user_id) VALUES (%s, now(), now(), %s, %s, %s,"
            " %s, %s, 0, 0, false, false, 1)",
            (number, name, name, name, f"/{number}.wav", status),
        )
        conn.execute(
            "INSERT INTO transcripts (created_at, updated_at, recording_id,"
            " segments, speaker_name_suggestions, notes_status,"
            " transcript_status, settling_state, meeting_edge_status,"
            " notes_stale_documents, analytics_status, analytics_ai_status)"
            " VALUES (now(), now(), %s, '[]'::jsonb, '[]'::jsonb, 'pending', %s, %s,"
            " 'idle', false, 'pending', 'pending')",
            (number, transcript_status, json.dumps(settling) if settling else None),
        )
        for line, state in enumerate(["superseded", *others]):
            conn.execute(
                "INSERT INTO transcript_utterances (created_at, updated_at,"
                " public_id, recording_id, sort_key, start_ms, end_ms, text, state,"
                " source_kind, revision, overlap_rank, manual_text_locked,"
                " manual_speaker_locked, speaker_assignment_source,"
                " speaker_assignment_authority, confidence_payload)"
                " VALUES ('2026-01-01', '2026-01-01', %s, %s, %s, 0, 1000, 'Hello',"
                " %s, %s, 1, 0, false, false, 'live', 'provisional', %s)",
                (
                    f"{number}-{line}",
                    number,
                    str(line),
                    state,
                    "final" if state == "finalized" else "live",
                    '{"asr_segments": []}',
                ),
            )


def _with_evidence(url: str) -> tuple[set[str], set[str]]:
    """The meetings whose replaced lines hold evidence, and whose other lines do."""
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT r.name, u.state = 'superseded'"
            " FROM transcript_utterances u JOIN recordings r ON r.id = u.recording_id"
            " WHERE u.confidence_payload IS NOT NULL"
        ).fetchall()
    return {name for name, old in rows if old}, {name for name, old in rows if not old}


def _dates(url: str) -> list[str]:
    """The days lines last changed, which clearing evidence must not move."""
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT DISTINCT updated_at::date::text FROM transcript_utterances"
        ).fetchall()
    return [day for (day,) in rows]


def test_the_upgrade_and_the_worker_clear_the_same_meetings(
    scratch_database: str,
) -> None:
    migrate_empty_database(scratch_database, BEFORE)
    with psycopg.connect(scratch_database) as conn:
        _seed_meetings(conn)
    expected = (
        {name for name, meeting in MEETINGS.items() if meeting[4]},
        {name for name, meeting in MEETINGS.items() if meeting[3]},
    )

    _alembic(scratch_database, "upgrade", CLEARED)
    assert _with_evidence(scratch_database) == expected
    assert _dates(scratch_database) == ["2026-01-01"]
    _alembic(scratch_database, "downgrade", BEFORE)
    _alembic(scratch_database, "upgrade", "head")
    assert _with_evidence(scratch_database) == expected

    with psycopg.connect(scratch_database) as conn:
        conn.execute("UPDATE transcript_utterances SET confidence_payload = '{}'")
    engine = create_engine(driver_urls(scratch_database)[1])
    try:
        with Session(engine) as session:
            for number in range(1, len(MEETINGS) + 1):
                clear_superseded_evidence(session, number)
    finally:
        engine.dispose()
    assert _with_evidence(scratch_database)[0] == expected[0]
    assert _dates(scratch_database) == ["2026-01-01"]
