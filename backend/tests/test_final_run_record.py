"""A final run keeps its speaker turns and decisions for replay (#1216)."""

from __future__ import annotations

import asyncio
import json
import types
from collections.abc import Iterator
from typing import Any

import numpy as np
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from pyannote.core import Annotation, Segment
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Session, select

from backend.api.v1.endpoints.recordings import helpers
from backend.core.db import driver_urls
from backend.models.pipeline import (
    ProcessingRun,
    ProcessingRunKind,
    TranscriptUtterance,
    TranscriptUtteranceState,
)
from backend.models.recording import Recording, RecordingStatus
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing import final_diarization as final
from backend.processing import final_run_record as record
from backend.processing.pipeline_metrics import record_pipeline_metric
from backend.tests.postgres_setup import fresh_schema
from backend.tests.test_final_diarization import _run as run_final_speakers
from backend.tests.test_final_diarization import fill_slots
from backend.tests.test_final_diarization import lane as lane
from backend.tests.test_pipeline_stages import (
    _FakeRecording,
    _FakeSession,
    _FakeTranscript,
    _install,
    _install_happy_path_modules,
    _run_task,
)
from backend.utils.canonical_pipeline import finalize_utterances_from_segments
from backend.utils.final_run_records import (
    keep_latest_final_run,
    load_final_run_record,
    load_final_run_records,
)
from backend.utils.reprocess_publication import clear_previous_reprocess_state
from backend.worker import tasks as tasks_module
from backend.worker.tasks.final_segments import combine_and_consolidate_segments

pytestmark = pytest.mark.usefixtures("stub_celery_dispatch")


def _turns(*rows: tuple[float, float, str]) -> Annotation:
    annotation = Annotation(uri="meeting")
    for start, end, label in rows:
        annotation[Segment(start, end)] = label
    return annotation


# --- What is kept -----------------------------------------------------------


def test_only_this_recordings_decisions_are_kept() -> None:
    with record.collecting(5):
        record_pipeline_metric(
            stage="speaker_merge_pass", recording_id=5, payload={"threshold": 0.7}
        )
        # Live work drained between stages logs for other recordings.
        record_pipeline_metric(
            stage="speaker_merge_pass", recording_id=6, payload={"threshold": 0.1}
        )
        record_pipeline_metric(stage="live_run_started", recording_id=5, payload={})
        row = record.final_run_row()
    assert row is not None
    assert row.metrics["events"] == {
        "speaker_merge_pass": [{"status": "ok", "payload": {"threshold": 0.7}}]
    }
    assert record.final_run_row() is None


def test_names_paths_and_error_text_never_reach_the_record() -> None:
    with record.collecting(5):
        record_pipeline_metric(
            stage="speaker_identification",
            recording_id=5,
            payload={
                "label": "SPEAKER_00",
                "matched_global_speaker_id": 7,
                "matched_name": "Alice Example",
                "score": 0.91,
                "candidates": [
                    {"global_speaker_id": 7, "name": "Alice Example", "cosine": 0.91}
                ],
            },
        )
        record_pipeline_metric(
            stage="speaker_merge_pass",
            recording_id=5,
            payload={
                "pairs": [
                    {
                        "a_label": "SPEAKER_00",
                        "b_label": "SPEAKER_01",
                        "cosine": 0.8,
                        "identified_global_speaker_id": 7,
                        "identified_name": "Alice Example",
                    }
                ],
                "library_voiceprints": [
                    {"global_speaker_id": 7, "name": "Alice Example", "available": True}
                ],
            },
        )
        record_pipeline_metric(
            stage="speaker_merge_pass",
            recording_id=5,
            payload={"reason": "merge_pass_failed", "error": "Alice Example"},
            status="error",
        )
        record_pipeline_metric(
            stage="final_asr_invocation",
            recording_id=5,
            payload={"engine": "parakeet", "input_path": "/data/recordings/a.wav"},
        )
        metrics = record.final_run_row().metrics
    stored = json.dumps(metrics)
    assert "Alice" not in stored
    assert "/data/" not in stored
    identification = metrics["events"]["speaker_identification"][0]["payload"]
    assert identification["matched_global_speaker_id"] == 7
    assert identification["candidates"] == [{"global_speaker_id": 7, "cosine": 0.91}]
    merge, failed = metrics["events"]["speaker_merge_pass"]
    assert merge["payload"]["pairs"][0]["identified_global_speaker_id"] == 7
    assert failed == {"status": "error", "payload": {"reason": "merge_pass_failed"}}


def test_caps_keep_the_record_bounded_and_say_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(record, "MAX_EVENTS_PER_STAGE", 2)
    monkeypatch.setattr(record, "MAX_LIST_ITEMS", 3)
    monkeypatch.setattr(record, "MAX_TURNS_PER_STAGE", 2)
    turns = _turns(*((i, i + 0.5, f"SPEAKER_0{i % 2}") for i in range(5)))
    with record.collecting(5):
        for _ in range(4):
            record_pipeline_metric(
                stage="speaker_identification",
                recording_id=5,
                payload={
                    "candidates": list(range(10)),
                    "score": float("nan"),
                    "label": "SPEAKER\x00_00",
                },
            )
        record.note_final_turns("community", turns)
        metrics = record.final_run_row().metrics
    kept = metrics["events"]["speaker_identification"]
    assert len(kept) == 2
    assert metrics["events_left_out"] == {"speaker_identification": 2}
    # Postgres JSONB refuses NaN and NUL, so neither may reach the row.
    assert kept[0]["payload"] == {
        "candidates": [0, 1, 2],
        "score": None,
        "label": "SPEAKER_00",
    }
    assert kept[0]["truncated"] is True
    assert metrics["turns"]["community"] == {
        "status": "recorded",
        "count": 5,
        "truncated": True,
        "labels": ["SPEAKER_00", "SPEAKER_01"],
        "turns": [[0, 500, 0], [1000, 1500, 1]],
    }
    assert metrics["truncated"] is True


def test_a_record_past_its_ceiling_leaves_out_turns_then_decisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = _turns(*((i, i + 0.5, "SPEAKER_00") for i in range(200)))
    with record.collecting(5):
        record.note_final_turns("final", turns)
        record_pipeline_metric(
            stage="final_segments_built", recording_id=5, payload={"segment_count": 3}
        )
        monkeypatch.setattr(record, "MAX_RECORD_BYTES", 1_500)
        trimmed = record.final_run_row().metrics
        monkeypatch.setattr(record, "MAX_RECORD_BYTES", 100)
        bare = record.final_run_row().metrics
    assert trimmed["left_out"] == ["turns"]
    assert trimmed["turns"]["final"]["count"] == 200
    assert "turns" not in trimmed["turns"]["final"]
    assert trimmed["events"]["final_segments_built"]
    assert bare["left_out"] == ["turns", "events"]
    assert bare["events"] == {}
    assert bare["truncated"] is True


def test_turn_stages_say_what_did_not_run_and_a_failure_stays_inside() -> None:
    calls: list[int] = []
    record.note_final_turns("nemotron", build=lambda: calls.append(1))
    assert calls == [], "turns are built only while a final run is collected"

    def unreadable() -> Annotation:
        raise RuntimeError("unreadable")

    with record.collecting(5):
        record.note_final_turns("community", None)
        record.note_final_turns("nemotron", build=unreadable)
        metrics = record.final_run_row().metrics
    assert metrics["turns"] == {
        "community": {"status": "empty"},
        "community_capped": {"status": "not_run"},
        "nemotron": {"status": "failed"},
        "union": {"status": "not_run"},
        "final": {"status": "not_run"},
    }


def test_an_interruption_still_stops_the_task() -> None:
    def time_limit() -> Annotation:
        raise SoftTimeLimitExceeded()

    with record.collecting(5), pytest.raises(SoftTimeLimitExceeded):
        record.note_final_turns("community", build=time_limit)


def test_a_record_that_cannot_build_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(self: Any) -> dict:
        raise RuntimeError("no record today")

    monkeypatch.setattr(record._Collector, "build", broken)
    with record.collecting(5):
        row = record.final_run_row()
    assert row is not None
    assert row.metrics == {"version": record.RECORD_VERSION, "error": "build_failed"}


def test_asr_details_and_the_backstop_tally_are_kept() -> None:
    from backend.processing.engines.onnx_asr_backstop import Tally

    with record.collecting(5):
        record.note_asr_backstop(Tally(retried=2, recovered_words=5), 16000)
        record.note_final_asr({"transcription_backend": "parakeet"})
        row = record.final_run_row()
    asr = row.metrics["asr"]
    assert asr["engine"] == "parakeet"
    assert {"model", "precision", "device", "provider", "window_s"} <= asr.keys()
    assert asr["backstop"]["retried"] == 2
    assert asr["backstop"]["recovered_words"] == 5
    assert asr["backstop"]["sample_rate"] == 16000
    assert row.transcription_backend == "parakeet"
    assert row.model_metadata is not None and "backstop" not in row.model_metadata


def test_onnx_engine_describes_the_precision_it_loaded() -> None:
    from backend.processing.engines.parakeet_engine import ParakeetEngine

    engine = ParakeetEngine()
    onnx_id = engine._onnx_id_for({})
    assert engine.describe({})["precision"] is None
    engine._model_precision[onnx_id] = "int8"
    described = engine.describe({})
    assert described["model"] == onnx_id
    assert described["precision"] == "int8"
    assert described["window_s"] == 30.0


# --- Turns from each diariser -------------------------------------------------


def test_union_route_keeps_each_diarisers_turns(lane: types.SimpleNamespace) -> None:
    lane.probabilities[:5, 2] = 0.9
    with record.collecting(5):
        run_final_speakers(lane)
        turns = record.final_run_row().metrics["turns"]
    assert turns["community"]["labels"] == ["SPEAKER_00"]
    assert turns["community"]["turns"] == [[0, 1000, 0]]
    assert turns["nemotron"]["status"] == "recorded"
    assert turns["nemotron"]["labels"] == ["L2"]
    assert turns["union"]["labels"] == ["N:L2"]
    assert turns["community_capped"] == {"status": "not_run"}


def test_channel_7_keeps_nemotrons_turns_without_a_union(
    lane: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    fill_slots(lane, monkeypatch, [final.FULL_SLOT_SECONDS] * 8)
    with record.collecting(5):
        _result, status = run_final_speakers(lane)
        turns = record.final_run_row().metrics["turns"]
    assert status["route"] == "community_channel_7"
    assert turns["nemotron"]["status"] == "recorded"
    assert turns["union"] == {"status": "not_run"}


def test_a_capped_rerun_keeps_its_own_turns(lane: types.SimpleNamespace) -> None:
    two = _turns((0, 1, "SPEAKER_00"), (1, 2, "SPEAKER_01"))
    with record.collecting(5):
        final.choose_capped_speakers(
            "meeting.wav", {}, 1, two, two, {"route": "failed"}
        )
        turns = record.final_run_row().metrics["turns"]
    assert turns["community_capped"]["labels"] == ["SPEAKER_00"]


def test_a_union_merged_down_to_the_cap_keeps_its_steps() -> None:
    steps = [{"merged": "N:L2", "into": "N:L1", "seconds": 0.5, "by": "centroid"}]
    with record.collecting(5):
        record.note_final_turns("final", _turns((0, 1, "N:L1")))
        record_pipeline_metric(
            stage="final_diarization_invocation",
            recording_id=5,
            payload={
                "speaker_pass": {
                    "route": "union_merged",
                    "reason": "union_over_cap",
                    "merge_steps": steps,
                }
            },
        )
        row = record.final_run_row()
    assert row is not None
    assert row.diarization_backend == "community-1+nemotron"
    route = row.metrics["events"]["final_diarization_invocation"][0]["payload"]
    assert route["speaker_pass"]["merge_steps"] == steps


# --- Word-to-speaker pass counts --------------------------------------------


def _word(start: float, end: float, text: str) -> dict[str, Any]:
    return {"start": start, "end": end, "word": text}


def test_merge_counts_what_each_pass_changed() -> None:
    diarization = _turns(
        (0.0, 1.97, "SPEAKER_00"),
        (1.97, 2.18, "SPEAKER_01"),
        (2.18, 5.0, "SPEAKER_00"),
        (5.5, 8.0, "SPEAKER_01"),
    )
    words = [
        _word(1.6, 1.95, "so"),
        _word(2.0, 2.15, "we"),  # a brief flip inside one speaker's run
        _word(2.25, 2.6, "agree"),
        _word(5.05, 5.25, "then"),  # between turns: a gap word
        _word(5.6, 6.0, "fine"),
    ]
    transcription = {
        "text": "so we agree then fine",
        "segments": [{"start": 1.6, "end": 6.0, "text": "", "words": words}],
    }
    with record.collecting(9):
        segments = combine_and_consolidate_segments(
            transcription, diarization, enable_diarization=True, recording_id=9
        )
        events = record.final_run_row().metrics["events"]
    assert segments
    (passes,) = events["final_word_speaker_passes"]
    counts = passes["payload"]
    assert counts["word_level"] is True
    assert counts["gap_words"] == 1
    assert counts["flip_smoothing"] == 1
    assert counts["unattributed_lines"] is not None
    assert {"sentence_start", "short_segments", "short_segment_fold"} <= counts.keys()


def test_nothing_is_counted_outside_the_final_merge() -> None:
    assignments = [{"speaker": "SPEAKER_00"}]
    assert record.speakers_before(assignments) is None
    record.count_word_pass("short_segment_fold", 3)
    counts: dict[str, int] = {}
    with record.counting_word_passes(counts):
        before = record.speakers_before(assignments)
        assignments[0]["speaker"] = "SPEAKER_01"
        record.count_speaker_changes("gap_words", assignments, before)
    assert counts == {"gap_words": 1}


# --- Through the task ---------------------------------------------------------


def test_the_task_stores_its_record_with_the_final_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recording = _FakeRecording(707)
    session = _FakeSession(recording, _FakeTranscript(707))
    diarization = _turns((0.0, 1.0, "SPEAKER_00"), (1.0, 2.0, "SPEAKER_01"))
    consolidated = [
        {"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00", "text": "a"},
        {"start": 1.0, "end": 2.0, "speaker": "SPEAKER_01", "text": "b"},
    ]
    _install_happy_path_modules(
        monkeypatch, diarization_result=diarization, segments=consolidated
    )
    _install(
        monkeypatch,
        "backend.processing.phantom_filter",
        filter_phantom_speakers=lambda diar, *a, **k: diar,
    )
    _install(
        monkeypatch,
        "backend.processing.speaker_merge",
        merge_duplicate_speakers=lambda *a, **k: [],
    )
    person = types.SimpleNamespace(
        id=7, name="Alice Example", embedding=[0.1, 0.2], is_voiceprint_locked=True
    )
    _install(
        monkeypatch,
        "backend.processing.embedding",
        cosine_similarity=lambda *a, **k: 0.0,
        merge_embeddings=lambda *a, **k: None,
        find_matching_global_speaker=lambda *a, **k: (person, 0.93),
        embedding_version_of=lambda *a, **k: 2,
        AUTO_UPDATE_THRESHOLD=0.8,
        IDENTIFICATION_THRESHOLD=0.75,
        MARGIN_OF_VICTORY=0.05,
        rank_global_speakers=lambda *a, **k: [(person, 0.93)],
    )
    _install(
        monkeypatch,
        "backend.processing.embedding_core",
        extract_embeddings=lambda *a, **k: {
            label: types.SimpleNamespace(embedding=[0.1, 0.2], speech_seconds=30.0)
            for label in ("SPEAKER_00", "SPEAKER_01")
        },
        EMBEDDING_METHOD_VERSION=2,
        release_embedding_model_cache=lambda: None,
    )
    stored: list[Any] = []
    publish = tasks_module.finalize_utterances_from_segments

    def finalize(session: Any, **kwargs: Any) -> Any:
        stored.append(kwargs.get("run_record"))
        return publish(session, **kwargs)

    monkeypatch.setattr(tasks_module, "finalize_utterances_from_segments", finalize)

    class _Config:
        merged_config = {
            "transcription_backend": "whisper",
            "whisper_model_size": "base",
            "enable_vad": True,
            "enable_diarization": True,
            "enable_auto_voiceprints": True,
            "prefer_short_titles": True,
        }
        provider = "openai"

        def missing_configuration_message(self) -> None:
            return None

    result = _run_task(monkeypatch, session, recording_id=707, llm_config=_Config())

    assert result == {"status": "success", "recording_id": 707}
    (row,) = stored
    metrics = row.metrics
    assert json.dumps(metrics, allow_nan=False)
    assert "Alice" not in json.dumps(metrics)
    assert metrics["turns"]["community"]["labels"] == ["SPEAKER_00", "SPEAKER_01"]
    assert metrics["turns"]["final"]["turns"] == [[0, 1000, 0], [1000, 2000, 1]]
    route = metrics["events"]["final_diarization_invocation"][0]["payload"]
    assert route["speaker_pass"]["route"] == "ineligible"
    assert "input_path" not in route
    assert metrics["events"]["final_asr_invocation"][0]["payload"]["engine"] == (
        "whisper"
    )
    identified = metrics["events"]["speaker_identification"]
    assert {event["payload"]["matched_global_speaker_id"] for event in identified} == {
        7
    }
    assert metrics["asr"]["engine"] == "whisper"
    assert row.transcription_backend == "whisper"
    assert row.diarization_backend == "community-1"
    assert record.final_run_row() is None, "the task ended its collection"


# --- Storing, keeping two, and loading ---------------------------------------

SCHEMA = "final_run_record_test"


@pytest.fixture
def database(postgres_test_url: str) -> Iterator[tuple[Engine, int]]:
    engine = create_engine(
        driver_urls(postgres_test_url)[1],
        connect_args={"options": f"-csearch_path={SCHEMA},public"},
    )
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        fresh_schema(engine, SCHEMA)
        with Session(engine) as session:
            owner = User(username="record-owner", hashed_password="x")
            session.add(owner)
            session.flush()
            recording = Recording(
                name="Weekly sync",
                audio_path="sync.wav",
                user_id=owner.id,
                status=RecordingStatus.PROCESSING,
            )
            session.add(recording)
            session.flush()
            session.add(Transcript(recording_id=recording.id, text="", segments=[]))
            session.commit()
            recording_id = int(recording.id)
        yield engine, recording_id
    finally:
        engine.dispose()


SEGMENTS = [
    {"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00", "text": "Hello there."},
    {"start": 1.0, "end": 2.0, "speaker": "SPEAKER_01", "text": "Hi."},
]


def _final_pass(engine: Engine, recording_id: int, label: str) -> None:
    """One final pass's publication, with a record naming the pass."""
    with record.collecting(recording_id):
        record.note_final_turns("final", _turns((0, 1, label)))
        row = record.final_run_row()
    with Session(engine) as session:
        finalize_utterances_from_segments(
            session,
            recording_id=recording_id,
            segments=[dict(segment) for segment in SEGMENTS],
            run_record=row,
        )
        session.commit()


def _reprocess(engine: Engine, recording_id: int) -> None:
    with Session(engine) as session:
        clear_previous_reprocess_state(session, recording_id)
        session.commit()


def _finals(engine: Engine, recording_id: int) -> list[tuple[str, str | None]]:
    with Session(engine) as session:
        return [
            (record_.turns_of("final")[0].label, run.idempotency_key)
            for record_, run in zip(
                load_final_run_records(session, recording_id),
                session.exec(
                    select(ProcessingRun)
                    .where(ProcessingRun.run_kind == ProcessingRunKind.FINALIZE)
                    .order_by(ProcessingRun.id.desc())
                ).all(),
            )
        ]


def _active_lines(engine: Engine, recording_id: int) -> int:
    with Session(engine) as session:
        return len(
            session.exec(
                select(TranscriptUtterance)
                .where(TranscriptUtterance.recording_id == recording_id)
                .where(TranscriptUtterance.state == TranscriptUtteranceState.FINALIZED)
            ).all()
        )


def test_a_reprocess_keeps_the_last_two_final_runs(
    database: tuple[Engine, int],
) -> None:
    engine, recording_id = database
    _final_pass(engine, recording_id, "FIRST")
    _reprocess(engine, recording_id)
    # The same segments again: the kept run must not stand in for this one.
    _final_pass(engine, recording_id, "SECOND")
    assert _active_lines(engine, recording_id) == len(SEGMENTS)
    finals = _finals(engine, recording_id)
    assert [label for label, _ in finals] == ["SECOND", "FIRST"]
    assert finals[0][1] is not None and finals[1][1] is None

    _reprocess(engine, recording_id)
    _final_pass(engine, recording_id, "THIRD")
    assert [label for label, _ in _finals(engine, recording_id)] == ["THIRD", "SECOND"]
    assert _active_lines(engine, recording_id) == len(SEGMENTS)

    with Session(engine) as session:
        session.execute(
            text("DELETE FROM recordings WHERE id = :id"), {"id": recording_id}
        )
        session.commit()
        assert session.exec(select(ProcessingRun)).all() == []


def test_a_requeue_keeps_the_latest_final_run(database: tuple[Engine, int]) -> None:
    engine, recording_id = database
    _final_pass(engine, recording_id, "FIRST")
    with Session(engine) as session:
        session.add(ProcessingRun(recording_id=recording_id, idempotency_key="other"))
        # A failed recording's Retry: its runs are cleared at requeue.
        transcript = session.exec(select(Transcript)).one()
        transcript.transcript_status = "error"
        session.add(transcript)
        session.commit()

    async def requeue() -> None:
        async_engine = create_async_engine(
            engine.url.set(drivername="postgresql+asyncpg"),
            connect_args={"server_settings": {"search_path": f"{SCHEMA},public"}},
        )
        try:
            async with AsyncSession(async_engine, expire_on_commit=False) as session:
                await helpers._reset_generated_recording_state(session, recording_id)
                await session.commit()
        finally:
            await async_engine.dispose()

    asyncio.run(requeue())
    assert _finals(engine, recording_id) == [("FIRST", None)]
    with Session(engine) as session:
        assert len(session.exec(select(ProcessingRun)).all()) == 1
    _final_pass(engine, recording_id, "SECOND")
    assert [label for label, _ in _finals(engine, recording_id)] == ["SECOND", "FIRST"]


def test_the_loader_returns_the_latest_record_in_its_typed_shape(
    database: tuple[Engine, int],
) -> None:
    engine, recording_id = database
    with Session(engine) as session:
        assert load_final_run_record(session, recording_id) is None
        # A run from before the record existed loads as one without it.
        session.add(
            ProcessingRun(
                recording_id=recording_id,
                run_kind=ProcessingRunKind.FINALIZE,
                idempotency_key="before-1216",
            )
        )
        session.commit()
        older = load_final_run_record(session, recording_id)
    assert older is not None and older.stored is False
    assert older.error == "not_recorded"
    assert older.turns_of("final") == []
    assert older.speaker_route is None

    with record.collecting(recording_id):
        record.note_final_turns("final", _turns((0.25, 1.5, "SPEAKER_03")))
        record_pipeline_metric(
            stage="final_diarization_invocation",
            recording_id=recording_id,
            payload={
                "speaker_pass": {"route": "union", "reason": "channel_7_inactive"}
            },
        )
        record.note_final_asr({"transcription_backend": "parakeet"})
        row = record.final_run_row()
    with Session(engine) as session:
        keep_latest_final_run(session, recording_id)
        finalize_utterances_from_segments(
            session,
            recording_id=recording_id,
            segments=[dict(segment) for segment in SEGMENTS],
            run_record=row,
        )
        session.commit()
        latest = load_final_run_record(session, recording_id)
        both = load_final_run_records(session, recording_id)

    assert latest is not None and latest.stored is True
    assert latest.version == record.RECORD_VERSION
    assert latest.error is None
    assert latest.turns_of("final")[0] == (250, 1500, "SPEAKER_03")
    assert latest.speaker_route == {"route": "union", "reason": "channel_7_inactive"}
    assert latest.asr["engine"] == "parakeet"
    assert latest.transcription_backend == "parakeet"
    assert latest.diarization_backend == "community-1+nemotron"
    assert [entry.stored for entry in both] == [True, False]


def test_a_long_meetings_record_keeps_every_turn_well_under_the_ceiling() -> None:
    """90 minutes at 3,000 turns a stage, the top of the expected range."""
    rng = np.random.default_rng(1216)
    starts = np.cumsum(rng.exponential(1.8, size=3_000))
    starts = starts * (5_400.0 / starts[-1])
    turns = _turns(
        *(
            (float(start), float(start) + float(rng.uniform(0.4, 6.0)), f"S{i % 12}")
            for i, start in enumerate(starts)
        )
    )
    with record.collecting(5):
        for stage in ("community", "nemotron", "union", "final"):
            record.note_final_turns(stage, turns)
        metrics = record.final_run_row().metrics
    assert "left_out" not in metrics
    assert metrics["turns"]["final"]["count"] == 3_000
    size = len(json.dumps(metrics, separators=(",", ":")))
    assert size < record.MAX_RECORD_BYTES // 4, size
