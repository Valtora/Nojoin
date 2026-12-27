"""Tests for the stale-voiceprint rebuild task.

The rebuild exists to repair voiceprints left unmatchable by an extraction
method bump. Its failure mode is silence: every path that cannot do the work
used to ``continue`` without a counter or a log line, so a run that rebuilt
nothing was indistinguishable from a run that had nothing to do, and the
"needs rebuilding" prompt could never clear. These tests pin down that every
stale voiceprint leaves the run in a resolved state -- rebuilt, deliberately
cleared, or explicitly held back for retry -- and that the counts say which.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

import backend.processing.embedding_core as embedding_core
import backend.utils.embedding_audio as embedding_audio
import backend.worker.tasks as tasks_module
from backend.processing.embedding_core import (
    EMBEDDING_METHOD_VERSION,
    LEGACY_EMBEDDING_METHOD_VERSION,
)
from backend.tests.sqlite_schemas import (
    GLOBAL_SPEAKERS_SCHEMA,
    P_TAGS_SCHEMA,
    PEOPLE_TAGS_SCHEMA,
    RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA,
    RECORDING_SPEAKERS_SCHEMA,
    RECORDINGS_SCHEMA,
    TRANSCRIPT_UTTERANCES_SCHEMA,
    TRANSCRIPTS_SCHEMA,
    USERS_SCHEMA,
)

STALE_VECTOR = [1.0, 0.0, 0.0]
REBUILT_VECTOR = [0.6, 0.8, 0.0]
REBUILT_SPEECH_SECONDS = 25.0


def _rebuilt() -> Any:
    from backend.processing.embedding import RecordingVoiceprint

    return RecordingVoiceprint(list(REBUILT_VECTOR), REBUILT_SPEECH_SECONDS)


def _utc_now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _make_engine(tmp_path: Path, name: str) -> Any:
    engine = create_engine(f"sqlite:///{tmp_path / name}.sqlite", future=True)
    with engine.begin() as connection:
        for schema in (
            USERS_SCHEMA,
            RECORDINGS_SCHEMA,
            TRANSCRIPTS_SCHEMA,
            GLOBAL_SPEAKERS_SCHEMA,
            RECORDING_SPEAKERS_SCHEMA,
            RECORDING_SPEAKER_DRIFT_REFUSALS_SCHEMA,
            TRANSCRIPT_UTTERANCES_SCHEMA,
            PEOPLE_TAGS_SCHEMA,
            P_TAGS_SCHEMA,
        ):
            connection.execute(text(schema))
    return engine


def _add_user(connection, user_id: int) -> None:
    connection.execute(
        text(
            """
            INSERT INTO users (
                id, created_at, updated_at, username, hashed_password,
                is_active, is_superuser, force_password_change, role,
                token_version, settings, has_seen_demo_recording, invitation_id
            ) VALUES (
                :id, :now, :now, :username, 'hash', 1, 0, 0, 'user',
                0, '{}', 0, NULL
            )
            """
        ),
        {"id": user_id, "now": _utc_now_naive(), "username": f"user{user_id}"},
    )


def _add_recording(connection, recording_id: int, user_id: int) -> None:
    connection.execute(
        text(
            """
            INSERT INTO recordings (
                id, created_at, updated_at, name, public_id, meeting_uid,
                audio_path, proxy_path, status, upload_progress,
                processing_progress, is_archived, is_deleted, user_id
            ) VALUES (
                :id, :now, :now, :name, :public_id, :uid,
                :audio_path, NULL, 'PROCESSED', 100, 100, 0, 0, :user_id
            )
            """
        ),
        {
            "id": recording_id,
            "now": _utc_now_naive(),
            "name": f"Meeting {recording_id}",
            "public_id": f"public-recording-{recording_id}",
            "uid": f"meeting-uid-{recording_id}",
            "audio_path": f"/audio/{recording_id}.wav",
            "user_id": user_id,
        },
    )


@dataclass
class SpeakerRow:
    """A recording speaker to seed, stale by default."""

    id: int
    recording_id: int
    label: str = "SPEAKER_00"
    embedding: Any = field(default_factory=lambda: list(STALE_VECTOR))
    embedding_version: int | None = LEGACY_EMBEDDING_METHOD_VERSION
    global_speaker_id: int | None = None
    embedding_speech_seconds: float | None = None
    # The people the drift guard refused this speaker's voiceprint for.
    refused_for: tuple[int, ...] = ()
    # ``inactive`` once every line has moved to another speaker.
    status: str = "active"


def _add_speaker(connection, speaker: SpeakerRow) -> None:
    connection.execute(
        text(
            """
            INSERT INTO recording_speakers (
                id, created_at, updated_at, public_id, recording_id,
                global_speaker_id, diarization_label, embedding,
                embedding_version, embedding_speech_seconds, merged_into_id,
                speaker_status, speaker_kind, identity_locked
            ) VALUES (
                :id, :now, :now, :public_id, :recording_id,
                :global_speaker_id, :label, :embedding,
                :embedding_version, :seconds, NULL, :status, 'automated', 0
            )
            """
        ),
        {
            "id": speaker.id,
            "now": _utc_now_naive(),
            "public_id": f"recording-speaker-{speaker.id}",
            "recording_id": speaker.recording_id,
            "global_speaker_id": speaker.global_speaker_id,
            "label": speaker.label,
            "embedding": json.dumps(speaker.embedding),
            "embedding_version": speaker.embedding_version,
            "seconds": speaker.embedding_speech_seconds,
            "status": speaker.status,
        },
    )
    for person_id in speaker.refused_for:
        connection.execute(
            text(
                "INSERT INTO recording_speaker_drift_refusals "
                "(recording_speaker_id, global_speaker_id) VALUES (:id, :person)"
            ),
            {"id": speaker.id, "person": person_id},
        )


def _add_person(
    connection,
    person_id: int,
    user_id: int,
    *,
    embedding: Any = None,
    embedding_version: int | None = None,
) -> None:
    connection.execute(
        text(
            """
            INSERT INTO global_speakers (
                id, created_at, updated_at, user_id, name, embedding,
                embedding_version, is_voiceprint_locked
            ) VALUES (
                :id, :now, :now, :user_id, :name, :embedding,
                :embedding_version, 0
            )
            """
        ),
        {
            "id": person_id,
            "now": _utc_now_naive(),
            "user_id": user_id,
            "name": f"Person {person_id}",
            "embedding": json.dumps(embedding) if embedding is not None else None,
            "embedding_version": embedding_version,
        },
    )


def _add_utterance(
    connection,
    utterance_id: int,
    recording_id: int,
    speaker_id: int | None,
    span_ms: tuple[int, int] = (0, 2000),
) -> None:
    start_ms, end_ms = span_ms
    connection.execute(
        text(
            """
            INSERT INTO transcript_utterances (
                id, created_at, updated_at, public_id, recording_id, sort_key,
                start_ms, end_ms, text, speaker_label, recording_speaker_id,
                state, source_kind, revision, overlap_rank,
                manual_text_locked, manual_speaker_locked,
                speaker_assignment_source, speaker_assignment_authority
            ) VALUES (
                :id, :now, :now, :public_id, :recording_id, :sort_key,
                :start_ms, :end_ms, 'text', NULL, :speaker_id,
                'finalized', 'asr', 1, 0, 0, 0, 'diarization', 'automated'
            )
            """
        ),
        {
            "id": utterance_id,
            "now": _utc_now_naive(),
            "public_id": f"utterance-{utterance_id}",
            "recording_id": recording_id,
            "sort_key": f"{start_ms:012d}",
            "start_ms": start_ms,
            "end_ms": end_ms,
            "speaker_id": speaker_id,
        },
    )


def _set_utterance_state(connection, utterance_id: int, state: str) -> None:
    """Take a line out of the transcript, as a split or a replace does."""
    connection.execute(
        text("UPDATE transcript_utterances SET state = :state WHERE id = :id"),
        {"state": state, "id": utterance_id},
    )


def _add_transcript(connection, recording_id: int, segments: list[dict]) -> None:
    connection.execute(
        text(
            """
            INSERT INTO transcripts (
                id, created_at, updated_at, recording_id, text, segments,
                notes_status, transcript_status
            ) VALUES (
                :id, :now, :now, :recording_id, 'text', :segments,
                'completed', 'completed'
            )
            """
        ),
        {
            "id": recording_id,
            "now": _utc_now_naive(),
            "recording_id": recording_id,
            "segments": json.dumps(segments),
        },
    )


def _run_task(engine: Any, **kwargs: Any) -> dict:
    """Invoke the task against a prepared engine, bypassing Celery dispatch."""
    task = tasks_module.rebuild_voiceprints_task
    task._session = Session(engine)
    try:
        return task.run(**kwargs)
    finally:
        task._session.close()
        task._session = None
        engine.dispose()


def _speaker_rows(engine: Any) -> dict[int, tuple[Any, Any]]:
    with engine.begin() as connection:
        rows = connection.execute(
            text(
                "SELECT id, embedding, embedding_version FROM recording_speakers"
                " ORDER BY id"
            )
        ).all()
    return {row[0]: (row[1], row[2]) for row in rows}


@pytest.fixture(autouse=True)
def _audio_always_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default to audio being available so tests opt in to the missing case."""
    monkeypatch.setattr(
        embedding_audio,
        "select_recording_audio_for_embedding",
        lambda recording: getattr(recording, "audio_path", None),
    )


@pytest.fixture(autouse=True)
def _extraction_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        embedding_core,
        "extract_embedding_for_segments",
        lambda audio_path, segments, device_str="auto", hf_token=None: _rebuilt(),
    )


def test_speaker_with_no_attributable_speech_is_cleared_and_counted(
    tmp_path: Path,
) -> None:
    """A stale speaker owning no speech is unrebuildable, so it must not be skipped.

    Re-diarisation can fold a speaker's segments into another speaker while
    leaving the row and its embedding behind. There is no audio to re-extract
    from, on this run or any later one, so silently continuing made the task a
    permanent no-op that still reported success.
    """
    engine = _make_engine(tmp_path, "no-speech")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        # The transcript names a different speaker entirely.
        _add_transcript(
            connection, 10, [{"start": 0.0, "end": 2.0, "speaker": "SPEAKER_09"}]
        )

    summary = _run_task(engine, user_id=1)

    assert summary["stale_speakers_found"] == 1
    assert summary["speakers_rebuilt"] == 0
    assert summary["speakers_cleared_unrebuildable"] == 1
    assert summary["speakers_failed_retryable"] == 0

    embedding, version = _speaker_rows(engine)[100]
    assert embedding is None
    assert version is None


def test_transcript_segments_cover_a_speaker_the_utterance_table_missed(
    tmp_path: Path,
) -> None:
    """The segment fallback must apply per speaker, not per recording.

    A recording processed across a pipeline change can have utterance rows for
    some speakers and only transcript segments for the rest. An all-or-nothing
    fallback -- used only when no speaker had utterances -- left exactly those
    partially covered speakers with nothing to rebuild from.
    """
    engine = _make_engine(tmp_path, "partial-coverage")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        _add_speaker(connection, SpeakerRow(101, 10, "SPEAKER_01"))
        # Only SPEAKER_00 has a canonical utterance, so the recording is not
        # empty and the old code never consulted the transcript at all.
        _add_utterance(connection, 1, 10, 100, (0, 2000))
        _add_transcript(
            connection,
            10,
            [
                {"start": 0.0, "end": 2.0, "speaker": "SPEAKER_00"},
                {"start": 2.0, "end": 5.0, "speaker": "SPEAKER_01"},
            ],
        )

    summary = _run_task(engine, user_id=1)

    assert summary["speakers_rebuilt"] == 2
    assert summary["speakers_cleared_unrebuildable"] == 0

    rows = _speaker_rows(engine)
    for speaker_id in (100, 101):
        embedding, version = rows[speaker_id]
        assert json.loads(embedding) == REBUILT_VECTOR
        assert version == EMBEDDING_METHOD_VERSION


def test_utterance_ranges_win_over_transcript_segments(tmp_path: Path) -> None:
    """The canonical table stays authoritative where it has coverage."""
    engine = _make_engine(tmp_path, "canonical-wins")
    captured: dict[str, Any] = {}

    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        _add_utterance(connection, 1, 10, 100, (1000, 3000))
        _add_transcript(
            connection, 10, [{"start": 90.0, "end": 95.0, "speaker": "SPEAKER_00"}]
        )

    def _capture(audio_path, segments, device_str="auto", hf_token=None):
        captured["segments"] = segments
        return _rebuilt()

    embedding_core.extract_embedding_for_segments = _capture
    summary = _run_task(engine, user_id=1)

    assert summary["speakers_rebuilt"] == 1
    assert captured["segments"] == [(1.0, 3.0)]


def test_a_split_line_is_read_from_its_halves_not_the_line_they_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alice Example's 0-4 s line was split at 2 s, and its second half moved.

    The split superseded the line, which keeps her speaker, and gave both
    halves her speaker; the second half then moved to Bob Sample's. Only the
    lines the transcript shows are read, so her speech is 0-2 s alone, read
    once, and 2-4 s is his.
    """
    engine = _make_engine(tmp_path, "split-line")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        _add_speaker(connection, SpeakerRow(101, 10, "SPEAKER_01"))
        _add_utterance(connection, 1, 10, 100, (0, 4000))
        _set_utterance_state(connection, 1, "superseded")
        _add_utterance(connection, 2, 10, 100, (0, 2000))
        _add_utterance(connection, 3, 10, 101, (2000, 4000))

    extracted: list[list[tuple[float, float]]] = []

    def _capture(audio_path, segments, device_str="auto", hf_token=None):
        extracted.append(list(segments))
        return _rebuilt()

    monkeypatch.setattr(embedding_core, "extract_embedding_for_segments", _capture)
    summary = _run_task(engine, user_id=1)

    assert summary["speakers_rebuilt"] == 2
    assert sorted(extracted) == [[(0.0, 2.0)], [(2.0, 4.0)]]


@pytest.mark.parametrize("state", ["superseded", "deleted"])
def test_a_speaker_with_no_line_left_is_not_read_from_the_transcript_json(
    tmp_path: Path, state: str
) -> None:
    """The utterance table speaks for every speaker it names, in any state.

    SPEAKER_00's only line is no longer shown, while the transcript's JSON
    segments still name it. The JSON fills in only a speaker no line names at
    all, so SPEAKER_00 has no speech left and its voiceprint is cleared.
    """
    engine = _make_engine(tmp_path, f"no-line-left-{state}")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        _add_utterance(connection, 1, 10, 100, (0, 2000))
        _set_utterance_state(connection, 1, state)
        _add_transcript(
            connection, 10, [{"start": 0.0, "end": 2.0, "speaker": "SPEAKER_00"}]
        )

    summary = _run_task(engine, user_id=1)

    assert summary["speakers_rebuilt"] == 0
    assert summary["speakers_cleared_unrebuildable"] == 1
    assert _speaker_rows(engine)[100] == (None, None)


def test_missing_audio_clears_stale_voiceprints(tmp_path: Path) -> None:
    """Audio removal is permanent, so the stale voiceprints it strands are dropped."""
    engine = _make_engine(tmp_path, "no-audio")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        _add_utterance(connection, 1, 10, 100, (0, 2000))

    embedding_audio.select_recording_audio_for_embedding = lambda recording: None
    summary = _run_task(engine, user_id=1)

    assert summary["recordings_skipped_no_audio"] == 1
    assert summary["recordings_processed"] == 0
    assert summary["speakers_cleared_unrebuildable"] == 1

    embedding, version = _speaker_rows(engine)[100]
    assert embedding is None
    assert version is None


def test_transient_extraction_failure_is_held_back_for_retry(tmp_path: Path) -> None:
    """An exception may be transient, so the voiceprint must survive to be retried.

    This is the one case that must not be cleared: discarding on a decode
    hiccup would destroy a voiceprint that a later run could have rebuilt.
    """
    engine = _make_engine(tmp_path, "transient-failure")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        _add_utterance(connection, 1, 10, 100, (0, 2000))

    def _boom(audio_path, segments, device_str="auto", hf_token=None):
        raise RuntimeError("device busy")

    embedding_core.extract_embedding_for_segments = _boom
    summary = _run_task(engine, user_id=1)

    assert summary["speakers_failed_retryable"] == 1
    assert summary["speakers_cleared_unrebuildable"] == 0
    assert summary["speakers_rebuilt"] == 0

    embedding, version = _speaker_rows(engine)[100]
    assert json.loads(embedding) == STALE_VECTOR
    assert version == LEGACY_EMBEDDING_METHOD_VERSION


def test_extraction_returning_nothing_clears_the_voiceprint(tmp_path: Path) -> None:
    """No exception but no vector is deterministic for this input, so retrying cannot help."""
    engine = _make_engine(tmp_path, "empty-extraction")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        _add_utterance(connection, 1, 10, 100, (0, 2000))

    embedding_core.extract_embedding_for_segments = (
        lambda audio_path, segments, device_str="auto", hf_token=None: None
    )
    summary = _run_task(engine, user_id=1)

    assert summary["speakers_cleared_unrebuildable"] == 1
    assert summary["speakers_failed_retryable"] == 0
    assert _speaker_rows(engine)[100] == (None, None)


def test_stale_count_and_work_are_scoped_to_the_requesting_user(
    tmp_path: Path,
) -> None:
    """Another user's stale rows must not be counted, touched, or spend the limit.

    Scoping used to happen while iterating, after the run limit had already
    been sliced off the global set, so a busy neighbour could consume the whole
    budget and leave the requesting user's library untouched while the summary
    still reported nothing remaining.
    """
    engine = _make_engine(tmp_path, "user-scope")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_user(connection, 2)
        _add_recording(connection, 10, 1)
        _add_recording(connection, 20, 2)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        _add_speaker(connection, SpeakerRow(200, 20, "SPEAKER_00"))
        _add_utterance(connection, 1, 10, 100, (0, 2000))
        _add_utterance(connection, 2, 20, 200, (0, 2000))

    summary = _run_task(engine, user_id=1)

    assert summary["stale_speakers_found"] == 1
    assert summary["recordings_processed"] == 1
    assert summary["speakers_rebuilt"] == 1

    rows = _speaker_rows(engine)
    assert json.loads(rows[100][0]) == REBUILT_VECTOR
    # The neighbour's stale voiceprint is left exactly as it was.
    assert json.loads(rows[200][0]) == STALE_VECTOR
    assert rows[200][1] == LEGACY_EMBEDDING_METHOD_VERSION


def test_run_limit_is_spent_on_the_requesting_users_recordings(
    tmp_path: Path,
) -> None:
    engine = _make_engine(tmp_path, "user-scoped-limit")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_user(connection, 2)
        # The neighbour owns the lower recording ids, so an unscoped query
        # would hand them the whole single-recording budget.
        for recording_id, speaker_id in ((1, 200), (2, 201)):
            _add_recording(connection, recording_id, 2)
            _add_speaker(connection, SpeakerRow(speaker_id, recording_id, "SPEAKER_00"))
            _add_utterance(connection, speaker_id, recording_id, speaker_id, (0, 2000))
        _add_recording(connection, 30, 1)
        _add_speaker(connection, SpeakerRow(100, 30, "SPEAKER_00"))
        _add_utterance(connection, 100, 30, 100, (0, 2000))

    summary = _run_task(engine, user_id=1, limit=1)

    assert summary["recordings_processed"] == 1
    assert summary["speakers_rebuilt"] == 1
    assert summary["recordings_remaining"] == 0
    assert json.loads(_speaker_rows(engine)[100][0]) == REBUILT_VECTOR


def test_json_null_embedding_is_not_counted_as_stale(tmp_path: Path) -> None:
    """A JSON ``null`` passes SQL ``IS NOT NULL`` while carrying no vector.

    The column is JSON, so these rows survive the SQL predicate and would
    inflate the reported stale count above what the user is shown.
    """
    engine = _make_engine(tmp_path, "json-null")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "UNKNOWN", embedding=None))

    summary = _run_task(engine, user_id=1)

    assert summary["stale_speakers_found"] == 0
    assert summary["speakers_cleared_unrebuildable"] == 0


def test_person_is_recomputed_from_rebuilt_speakers(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path, "person-rebuild")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(connection, 5, 1, embedding=STALE_VECTOR, embedding_version=1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00", global_speaker_id=5))
        _add_utterance(connection, 1, 10, 100, (0, 2000))

    summary = _run_task(engine, user_id=1)

    assert summary["people_rebuilt"] == 1
    assert summary["people_cleared_unrebuildable"] == 0

    with engine.begin() as connection:
        embedding, version = connection.execute(
            text(
                "SELECT embedding, embedding_version FROM global_speakers WHERE id = 5"
            )
        ).one()
    assert version == EMBEDDING_METHOD_VERSION
    assert json.loads(embedding) == pytest.approx([0.6, 0.8, 0.0])


def test_person_with_no_current_version_speakers_is_cleared(tmp_path: Path) -> None:
    """A person whose every speaker was cleared can never be recomputed.

    The person record is kept; only the unmatchable vector goes, so the
    library converges instead of holding a voiceprint that no longer scores
    against anything.
    """
    engine = _make_engine(tmp_path, "person-cleared")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(connection, 5, 1, embedding=STALE_VECTOR, embedding_version=1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00", global_speaker_id=5))
        # No utterance and no transcript, so the speaker is cleared and the
        # person is left with nothing current-version to average.
        _add_transcript(connection, 10, [])

    summary = _run_task(engine, user_id=1)

    assert summary["speakers_cleared_unrebuildable"] == 1
    assert summary["people_rebuilt"] == 0
    assert summary["people_cleared_unrebuildable"] == 1

    with engine.begin() as connection:
        embedding, version, name = connection.execute(
            text(
                "SELECT embedding, embedding_version, name FROM global_speakers"
                " WHERE id = 5"
            )
        ).one()
    assert embedding is None
    assert version is None
    # The person survives; only their unusable voiceprint was dropped.
    assert name == "Person 5"


def test_a_second_run_has_nothing_left_to_do(tmp_path: Path) -> None:
    """The whole point of clearing: the run converges instead of repeating.

    Two identical runs reporting identical unfinished work was the original
    symptom, and it is what the prompt in the UI depends on to clear.
    """
    engine = _make_engine(tmp_path, "convergence")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        _add_speaker(connection, SpeakerRow(101, 10, "SPEAKER_01"))
        _add_utterance(connection, 1, 10, 100, (0, 2000))
        _add_transcript(connection, 10, [])

    task = tasks_module.rebuild_voiceprints_task
    task._session = Session(engine)
    try:
        first = task.run(user_id=1)
        second = task.run(user_id=1)
    finally:
        task._session.close()
        task._session = None

    assert first["stale_speakers_found"] == 2
    assert first["speakers_rebuilt"] == 1
    assert first["speakers_cleared_unrebuildable"] == 1

    assert second["stale_speakers_found"] == 0
    assert second["speakers_rebuilt"] == 0
    assert second["speakers_cleared_unrebuildable"] == 0

    engine.dispose()


def test_a_run_with_nothing_stale_never_loads_torch(tmp_path: Path) -> None:
    """It runs every six hours, and torch costs seconds and hundreds of megabytes."""
    engine = _make_engine(tmp_path, "nothing-stale")
    current = EMBEDDING_METHOD_VERSION
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_person(connection, 1, 1, embedding=STALE_VECTOR, embedding_version=current)
        _add_speaker(
            connection,
            SpeakerRow(100, 10, embedding_version=current, global_speaker_id=1),
        )
    engine.dispose()

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "from sqlalchemy import create_engine\n"
            "from sqlmodel import Session\n"
            "from backend.worker.tasks.voiceprint_rebuild import (\n"
            "    rebuild_voiceprints_task as task,\n"
            ")\n"
            "task._session = Session(create_engine(sys.argv[1]))\n"
            "stale = task.run()['stale_speakers_found']\n"
            "print(stale, 'torch' in sys.modules)\n",
            str(engine.url),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=Path(__file__).resolve().parents[2],
    )

    assert result.stdout.splitlines()[-1:] == ["0 False"], result.stderr


def test_a_rebuilt_speaker_is_measured_and_a_cleared_one_forgets_its_speech(
    tmp_path: Path,
) -> None:
    engine = _make_engine(tmp_path, "measured")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00"))
        _add_speaker(
            connection,
            SpeakerRow(101, 10, "SPEAKER_01", embedding_speech_seconds=30.0),
        )
        _add_utterance(connection, 1, 10, 100, (0, 2000))
        _add_transcript(connection, 10, [])

    _run_task(engine, user_id=1)

    with engine.begin() as connection:
        seconds = dict(
            connection.execute(
                text("SELECT id, embedding_speech_seconds FROM recording_speakers")
            ).all()
        )
    assert seconds == {100: REBUILT_SPEECH_SECONDS, 101: None}


def test_a_person_without_a_voiceprint_gets_one_only_from_enough_speech(
    tmp_path: Path,
) -> None:
    """The rebuild founds a missing voiceprint under the same floor as a rename."""
    engine = _make_engine(tmp_path, "founding")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(connection, 5, 1)
        _add_person(connection, 6, 1)
        _add_recording(connection, 10, 1)
        for speaker_id, person_id, seconds in ((100, 5, 12.0), (101, 6, 25.0)):
            _add_speaker(
                connection,
                SpeakerRow(
                    speaker_id,
                    10,
                    f"SPEAKER_{speaker_id}",
                    embedding=list(REBUILT_VECTOR),
                    embedding_version=EMBEDDING_METHOD_VERSION,
                    global_speaker_id=person_id,
                    embedding_speech_seconds=seconds,
                ),
            )

    summary = _run_task(engine, user_id=1)

    with engine.begin() as connection:
        people = dict(
            connection.execute(text("SELECT id, embedding FROM global_speakers")).all()
        )
    assert summary["people_rebuilt"] == 1
    assert people[5] is None
    assert json.loads(people[6]) == pytest.approx(REBUILT_VECTOR)


def _person_row(engine: Any, person_id: int) -> tuple[Any, Any]:
    with engine.begin() as connection:
        embedding, version = connection.execute(
            text(
                "SELECT embedding, embedding_version FROM global_speakers"
                " WHERE id = :id"
            ),
            {"id": person_id},
        ).one()
    return (json.loads(embedding) if embedding else None), version


def test_a_rebuild_keeps_out_the_speakers_a_link_could_not_fold_in(
    tmp_path: Path,
) -> None:
    """Founded from 25 s, plus a refused stranger and 2 s.

    The person's own speaker is re-extracted, which makes the run rebuild the
    person. The stranger's voiceprint is linked to them but the drift guard
    refused it when it was linked, which the link records, and the short one
    could never have founded a voiceprint, so neither may enter the rebuilt
    one. A speaker refused for someone else and since linked to this person
    is not kept out.
    """
    stranger = [0.8, -0.6, 0.0]
    short = [0.0, 0.0, 1.0]
    relinked = [0.0, 0.8, 0.6]
    engine = _make_engine(tmp_path, "probe")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(
            connection,
            5,
            1,
            embedding=REBUILT_VECTOR,
            embedding_version=EMBEDDING_METHOD_VERSION,
        )
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00", global_speaker_id=5))
        _add_utterance(connection, 1, 10, 100, (0, 25000))
        for speaker_id, vector, seconds, refused_for in (
            (101, stranger, 25.0, (5,)),
            (102, short, 2.0, ()),
            (103, relinked, 25.0, (6,)),
        ):
            _add_speaker(
                connection,
                SpeakerRow(
                    speaker_id,
                    10,
                    f"SPEAKER_{speaker_id}",
                    embedding=vector,
                    embedding_version=EMBEDDING_METHOD_VERSION,
                    global_speaker_id=5,
                    embedding_speech_seconds=seconds,
                    refused_for=refused_for,
                ),
            )

    summary = _run_task(engine, user_id=1)

    assert summary["people_rebuilt"] == 1
    embedding, version = _person_row(engine, 5)
    mean = [a + b for a, b in zip(REBUILT_VECTOR, relinked)]
    norm = sum(x * x for x in mean) ** 0.5
    assert embedding == pytest.approx([x / norm for x in mean])
    assert version == EMBEDDING_METHOD_VERSION


def test_a_segment_moved_onto_a_refused_speaker_stays_out_of_the_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard refused SPEAKER_01 for the person when it was linked.

    Moving another of its lines onto it folds more of the same voice into its
    voiceprint without offering it to anyone, so the guard judges the result
    against the person again. It is still a stranger, so the person's next
    rebuild still leaves the speaker out.
    """
    import backend.worker.tasks.embeddings as embedding_tasks
    from backend.processing.embedding import RecordingVoiceprint

    stranger = [0.8, -0.6, 0.0]
    engine = _make_engine(tmp_path, "moved")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(
            connection,
            5,
            1,
            embedding=REBUILT_VECTOR,
            embedding_version=EMBEDDING_METHOD_VERSION,
        )
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00", global_speaker_id=5))
        _add_utterance(connection, 1, 10, 100, (0, 25000))
        _add_speaker(
            connection,
            SpeakerRow(
                101,
                10,
                "SPEAKER_01",
                embedding=stranger,
                embedding_version=EMBEDDING_METHOD_VERSION,
                global_speaker_id=5,
                embedding_speech_seconds=25.0,
                refused_for=(5,),
            ),
        )
    monkeypatch.setattr(
        embedding_tasks,
        "select_recording_audio_for_embedding",
        lambda recording: recording.audio_path,
    )
    monkeypatch.setattr(
        embedding_core,
        "extract_embedding_for_segments",
        lambda *args, **kwargs: RecordingVoiceprint([0.6, -0.8, 0.0], 4.5),
    )
    move = embedding_tasks.update_speaker_embedding_task
    move._session = Session(engine)
    try:
        move.run(10, 0.0, 4.5, 101)
    finally:
        move._session.close()
        move._session = None
    monkeypatch.setattr(
        embedding_core,
        "extract_embedding_for_segments",
        lambda *args, **kwargs: _rebuilt(),
    )

    summary = _run_task(engine, user_id=1)

    assert summary["people_rebuilt"] == 1
    embedding, _ = _person_row(engine, 5)
    assert embedding == pytest.approx(REBUILT_VECTOR)


def test_a_refusal_for_someone_else_keeps_an_earlier_one(tmp_path: Path) -> None:
    """Refused for Dana, then for Eli, then back to Dana with no new verdict.

    Each refusal is kept for the person it was made for, so the one for Eli
    does not replace Dana's, and the link stays out of Dana's rebuild. The
    return to Dana is a save into her while her voiceprint is locked, which
    gives no verdict.
    """
    from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
    from backend.processing.embedding import VoiceprintStatus, offer_linked_voiceprint

    stranger = [0.8, -0.6, 0.0]
    engine = _make_engine(tmp_path, "dana-eli")
    with engine.begin() as connection:
        _add_user(connection, 1)
        for person_id, vector in ((5, REBUILT_VECTOR), (6, [0.0, 0.0, 1.0])):
            _add_person(
                connection,
                person_id,
                1,
                embedding=vector,
                embedding_version=EMBEDDING_METHOD_VERSION,
            )
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00", global_speaker_id=5))
        _add_utterance(connection, 1, 10, 100, (0, 25000))
        _add_speaker(
            connection,
            SpeakerRow(
                101,
                10,
                "SPEAKER_01",
                embedding=stranger,
                embedding_version=EMBEDDING_METHOD_VERSION,
                embedding_speech_seconds=25.0,
            ),
        )

    with Session(engine) as session:
        link = session.get(RecordingSpeaker, 101)
        dana = session.get(GlobalSpeaker, 5)
        eli = session.get(GlobalSpeaker, 6)
        outcomes = []
        for person, locked in ((dana, False), (eli, False), (dana, True)):
            link.global_speaker_id = person.id
            update = offer_linked_voiceprint(person, link, alpha=0.3, locked=locked)
            outcomes.append(update.status)
        session.add(link)
        session.commit()

    assert outcomes == [
        VoiceprintStatus.SKIPPED_DRIFT,
        VoiceprintStatus.SKIPPED_DRIFT,
        VoiceprintStatus.SKIPPED_LOCKED,
    ]
    summary = _run_task(engine, user_id=1)

    assert summary["people_rebuilt"] == 1
    embedding, _ = _person_row(engine, 5)
    assert embedding == pytest.approx(REBUILT_VECTOR)


def test_a_stale_person_is_not_rebuilt_from_speech_below_the_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replacing a stale voiceprint founds a new one, so it needs the floor.

    The stale voiceprint is kept rather than cleared: it matches nothing
    either way, and the next recording linked with enough speech replaces it.
    Only a person with no current-version speaker at all is cleared.
    """
    from backend.processing.embedding import RecordingVoiceprint

    monkeypatch.setattr(
        embedding_core,
        "extract_embedding_for_segments",
        lambda *a, **k: RecordingVoiceprint(list(REBUILT_VECTOR), 12.0),
    )
    engine = _make_engine(tmp_path, "stale-short")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(connection, 5, 1, embedding=STALE_VECTOR, embedding_version=1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00", global_speaker_id=5))
        _add_utterance(connection, 1, 10, 100, (0, 12000))

    summary = _run_task(engine, user_id=1)

    assert (summary["people_rebuilt"], summary["people_cleared_unrebuildable"]) == (
        0,
        0,
    )
    assert _person_row(engine, 5) == (pytest.approx(STALE_VECTOR), 1)


def _seconds(engine: Any) -> dict[int, Any]:
    with engine.begin() as connection:
        return dict(
            connection.execute(
                text("SELECT id, embedding_speech_seconds FROM recording_speakers")
            ).all()
        )


def _current(speaker_id: int, recording_id: int, **fields: Any) -> SpeakerRow:
    """A current-version voiceprint, unmeasured unless given seconds."""
    return SpeakerRow(
        speaker_id,
        recording_id,
        f"SPEAKER_{speaker_id}",
        embedding=list(REBUILT_VECTOR),
        embedding_version=EMBEDDING_METHOD_VERSION,
        **fields,
    )


def test_the_rebuild_leaves_unmeasured_current_voiceprints_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A voiceprint from before speech was measured is not work for this task.

    It is grandfathered past the floor, so measuring it in a sweep bought
    nothing and cost audio reads: the review's probes showed that sweep
    rewriting a locked person and recording a failed extraction as 0 s. Only
    paths that extract a voiceprint again anyway measure it.
    """

    def _never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an unmeasured current voiceprint was re-extracted")

    monkeypatch.setattr(embedding_core, "extract_embedding_for_segments", _never)
    recalibrated = [0.8, 0.6, 0.0]
    engine = _make_engine(tmp_path, "unmeasured")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(
            connection,
            5,
            1,
            embedding=recalibrated,
            embedding_version=EMBEDDING_METHOD_VERSION,
        )
        connection.execute(
            text("UPDATE global_speakers SET is_voiceprint_locked = 1 WHERE id = 5")
        )
        _add_recording(connection, 10, 1)
        _add_speaker(connection, _current(100, 10, global_speaker_id=5))
        _add_speaker(connection, _current(101, 10))
        _add_utterance(connection, 1, 10, 100, (0, 25000))
        _add_utterance(connection, 2, 10, 101, (25000, 60000))

    summary = _run_task(engine, user_id=1)

    assert (summary["stale_speakers_found"], summary["speakers_rebuilt"]) == (0, 0)
    assert "unmeasured_speakers_found" not in summary
    assert _seconds(engine) == {100: None, 101: None}
    assert _person_row(engine, 5) == (
        pytest.approx(recalibrated),
        EMBEDDING_METHOD_VERSION,
    )


def test_a_run_re_extracts_no_more_recordings_than_its_limit(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path, "limit")
    with engine.begin() as connection:
        _add_user(connection, 1)
        for recording_id, speaker_id in ((10, 100), (11, 110)):
            _add_recording(connection, recording_id, 1)
            _add_speaker(connection, SpeakerRow(speaker_id, recording_id))
            _add_utterance(connection, speaker_id, recording_id, speaker_id, (0, 2000))

    summary = _run_task(engine, user_id=1, limit=1)

    assert (summary["recordings_processed"], summary["recordings_remaining"]) == (1, 1)
    versions = sorted(version for _embedding, version in _speaker_rows(engine).values())
    assert versions == [LEGACY_EMBEDDING_METHOD_VERSION, EMBEDDING_METHOD_VERSION]


def test_a_rebuild_averages_only_current_version_voiceprints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker whose re-extraction failed stays stale and out of the person.

    Unmeasured, it passes the evidence floor, and against the mean of the two
    voiceprints both score above the drift guard, so only the version check
    keeps it out.
    """

    def _extract(audio_path, segments, device_str="auto", hf_token=None):
        if min(start for start, _end in segments) >= 30.0:
            raise RuntimeError("device busy")
        return _rebuilt()

    monkeypatch.setattr(embedding_core, "extract_embedding_for_segments", _extract)
    engine = _make_engine(tmp_path, "versions")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(connection, 5, 1, embedding=STALE_VECTOR, embedding_version=1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00", global_speaker_id=5))
        _add_speaker(
            connection,
            SpeakerRow(
                101, 10, "SPEAKER_01", embedding=[0.0, 0.0, 1.0], global_speaker_id=5
            ),
        )
        _add_utterance(connection, 1, 10, 100, (0, 25000))
        _add_utterance(connection, 2, 10, 101, (30000, 55000))

    summary = _run_task(engine, user_id=1)

    assert (summary["speakers_rebuilt"], summary["speakers_failed_retryable"]) == (1, 1)
    assert _person_row(engine, 5) == (
        pytest.approx(REBUILT_VECTOR),
        EMBEDDING_METHOD_VERSION,
    )


def _person_with_a_re_extracted_speaker(
    engine: Any, person_voiceprint: list[float], *, locked: bool
) -> None:
    """A current-version person, one stale speaker of theirs and two current ones."""
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(
            connection,
            5,
            1,
            embedding=person_voiceprint,
            embedding_version=EMBEDDING_METHOD_VERSION,
        )
        connection.execute(
            text("UPDATE global_speakers SET is_voiceprint_locked = :locked"),
            {"locked": int(locked)},
        )
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00", global_speaker_id=5))
        _add_utterance(connection, 1, 10, 100, (0, 25000))
        for speaker_id in (101, 102):
            _add_speaker(
                connection,
                _current(
                    speaker_id, 10, global_speaker_id=5, embedding_speech_seconds=60.0
                ),
            )


def test_a_rebuild_is_not_held_back_by_the_persons_own_voiceprint(
    tmp_path: Path,
) -> None:
    """A poor voiceprint never gets to refuse the person's genuine recordings.

    The review's probe: a guard against the person's voiceprint kept three
    recordings of 25-60 s out of it for good, because the voiceprint they were
    measured against was the junk. Refusals are recorded when a link is made,
    so the rebuild averages every link that wasn't refused.
    """
    engine = _make_engine(tmp_path, "junk-reference")
    _person_with_a_re_extracted_speaker(engine, STALE_VECTOR, locked=False)

    summary = _run_task(engine, user_id=1)

    assert summary["people_rebuilt"] == 1
    assert _person_row(engine, 5) == (
        pytest.approx(REBUILT_VECTOR),
        EMBEDDING_METHOD_VERSION,
    )


def test_a_locked_person_with_a_current_voiceprint_is_never_rebuilt(
    tmp_path: Path,
) -> None:
    """A recalibrated voiceprint is the user's own, and a current one needs no repair.

    One of the person's speakers is re-extracted, which made the rebuild
    recompute the person from their links, overwriting what the user locked.
    """
    recalibrated = [0.8, 0.6, 0.0]
    engine = _make_engine(tmp_path, "locked-current")
    _person_with_a_re_extracted_speaker(engine, recalibrated, locked=True)

    summary = _run_task(engine, user_id=1)

    assert (summary["speakers_rebuilt"], summary["people_rebuilt"]) == (1, 0)
    assert _person_row(engine, 5) == (
        pytest.approx(recalibrated),
        EMBEDDING_METHOD_VERSION,
    )


def test_a_locked_stale_person_is_still_rebuilt(tmp_path: Path) -> None:
    """A lock keeps a current voiceprint as the user made it, not a stale one.

    A voiceprint of another extraction version matches nothing, so leaving a
    locked one in place would take the person out of identification for good.
    """
    engine = _make_engine(tmp_path, "locked-stale")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(connection, 5, 1, embedding=STALE_VECTOR, embedding_version=1)
        connection.execute(
            text("UPDATE global_speakers SET is_voiceprint_locked = 1 WHERE id = 5")
        )
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00", global_speaker_id=5))
        _add_utterance(connection, 1, 10, 100, (0, 25000))

    summary = _run_task(engine, user_id=1)

    assert summary["people_rebuilt"] == 1
    assert _person_row(engine, 5) == (
        pytest.approx(REBUILT_VECTOR),
        EMBEDDING_METHOD_VERSION,
    )


def test_a_current_person_none_of_whose_speakers_changed_is_left_alone(
    tmp_path: Path,
) -> None:
    """Only a re-extraction gives the rebuild a reason to touch a current person."""
    own = [0.8, 0.6, 0.0]
    engine = _make_engine(tmp_path, "unaffected")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(
            connection, 5, 1, embedding=own, embedding_version=EMBEDDING_METHOD_VERSION
        )
        _add_recording(connection, 10, 1)
        _add_speaker(
            connection,
            _current(100, 10, global_speaker_id=5, embedding_speech_seconds=60.0),
        )

    summary = _run_task(engine, user_id=1)

    assert summary["people_rebuilt"] == 0
    assert _person_row(engine, 5) == (pytest.approx(own), EMBEDDING_METHOD_VERSION)


@pytest.mark.parametrize(
    "case",
    [
        # Only the confirmed link is averaged; the "Bob?" match stays out.
        pytest.param(("{}", True, "rebuilt", [[0.6, 0.8, 0.0]]), id="confirmed-only"),
        pytest.param(
            (
                '{"voiceprint_learning": "automatic"}',
                True,
                "rebuilt",
                [[0.6, 0.8, 0.0], [0.0, 0.8, 0.6]],
            ),
            id="automatic-takes-both",
        ),
        # With no confirmed link, nothing may found the voiceprint.
        pytest.param(("{}", False, "held_back", None), id="only-unconfirmed"),
    ],
)
def test_a_rebuild_averages_only_confirmed_links_by_default(
    tmp_path: Path, case
) -> None:
    from backend.models.speaker import GlobalSpeaker
    from backend.worker.tasks.voiceprint_rebuild import _rebuild_global_speaker

    settings, with_confirmed, outcome, averaged = case
    engine = _make_engine(tmp_path, "confirmed-links")
    with engine.begin() as connection:
        _add_user(connection, 1)
        connection.execute(text("UPDATE users SET settings = :s"), {"s": settings})
        _add_person(connection, 5, 1, embedding=STALE_VECTOR, embedding_version=1)
        _add_recording(connection, 10, 1)
        links = [(101, [0.0, 0.8, 0.6], "voiceprint", 0)]
        if with_confirmed:
            links.append((100, [0.6, 0.8, 0.0], "user", 1))
        for speaker_id, vector, source, locked in links:
            _add_speaker(
                connection,
                _current(
                    speaker_id,
                    10,
                    global_speaker_id=5,
                    embedding_speech_seconds=25.0,
                ),
            )
            connection.execute(
                text(
                    "UPDATE recording_speakers SET embedding = :e, name_source = :s, "
                    "identity_locked = :l WHERE id = :id"
                ),
                {"e": json.dumps(vector), "s": source, "l": locked, "id": speaker_id},
            )

    with Session(engine) as session:
        result = _rebuild_global_speaker(
            session, session.get(GlobalSpeaker, 5), EMBEDDING_METHOD_VERSION
        )
        session.commit()

    assert result.value == outcome
    embedding, _version = _person_row(engine, 5)
    if averaged is None:
        assert embedding == pytest.approx(STALE_VECTOR)
    else:
        mean = [sum(values) for values in zip(*averaged)]
        norm = sum(x * x for x in mean) ** 0.5
        assert embedding == pytest.approx([x / norm for x in mean])


def test_a_rebuild_leaves_out_a_speaker_whose_lines_all_moved_away(
    tmp_path: Path,
) -> None:
    """Alice Example's SPEAKER_01 had every line moved to Bob Sample's speaker.

    The row keeps its link to her and the voiceprint taken from those lines,
    but it is inactive: the user has said the audio is not hers. Her rebuild
    averages only the speaker whose lines are still hers.
    """
    moved_away = [0.0, 0.8, 0.6]
    engine = _make_engine(tmp_path, "moved-away")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(connection, 5, 1, embedding=STALE_VECTOR, embedding_version=1)
        _add_recording(connection, 10, 1)
        _add_speaker(connection, SpeakerRow(100, 10, "SPEAKER_00", global_speaker_id=5))
        _add_utterance(connection, 1, 10, 100, (0, 25000))
        _add_speaker(
            connection,
            _current(
                101,
                10,
                global_speaker_id=5,
                embedding_speech_seconds=25.0,
                status="inactive",
            ),
        )
        connection.execute(
            text("UPDATE recording_speakers SET embedding = :e WHERE id = 101"),
            {"e": json.dumps(moved_away)},
        )

    summary = _run_task(engine, user_id=1)

    assert summary["people_rebuilt"] == 1
    assert _person_row(engine, 5) == (
        pytest.approx(REBUILT_VECTOR),
        EMBEDDING_METHOD_VERSION,
    )


@pytest.mark.parametrize(
    ("status", "in_bin", "rebuilt"),
    [
        pytest.param("active", False, True, id="active"),
        # Every line moved to another speaker, so nothing of hers is left to
        # rebuild from and the stale voiceprint is cleared.
        pytest.param("inactive", False, False, id="lines-all-moved-away"),
        # Moving a meeting to the bin says nothing about the voice in it.
        pytest.param("active", True, True, id="meeting-in-the-bin"),
    ],
)
def test_a_stale_person_is_rebuilt_only_from_a_speaker_that_still_counts(
    tmp_path: Path, status: str, in_bin: bool, rebuilt: bool
) -> None:
    engine = _make_engine(tmp_path, "one-link")
    with engine.begin() as connection:
        _add_user(connection, 1)
        _add_person(connection, 5, 1, embedding=STALE_VECTOR, embedding_version=1)
        _add_recording(connection, 10, 1)
        connection.execute(
            text("UPDATE recordings SET is_deleted = :d WHERE id = 10"),
            {"d": int(in_bin)},
        )
        _add_speaker(
            connection,
            _current(
                100,
                10,
                global_speaker_id=5,
                embedding_speech_seconds=25.0,
                status=status,
            ),
        )

    summary = _run_task(engine, user_id=1)

    assert (summary["people_rebuilt"], summary["people_cleared_unrebuildable"]) == (
        int(rebuilt),
        int(not rebuilt),
    )
    if rebuilt:
        expected = (pytest.approx(REBUILT_VECTOR), EMBEDDING_METHOD_VERSION)
    else:
        expected = (None, None)
    assert _person_row(engine, 5) == expected
