"""Final processing lets waiting live captures run between its stages (#1201).

The GPU worker runs one task at a time. While it processed one recording, a
capture recording at the same time got no live transcript until the whole run
ended. Final processing now drains such a capture at each stage boundary,
through the same locked drain its queued live tasks take, with every cached
model released before and after so the card never holds both.
"""

from __future__ import annotations

import types
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Any

import pytest

# Before any test patches os.path.exists, which torch reads on import.
import torch  # noqa: F401
from billiard.exceptions import Terminated
from celery.exceptions import SoftTimeLimitExceeded, TimeLimitExceeded
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from backend.core import db as core_db
from backend.models.recording import RecordingStatus
from backend.processing import live_transcribe as lt
from backend.processing.live_drain_lock import recording_live_drain_lock
from backend.processing.live_gap import LIVE_GAP_SKIP_CHUNKS
from backend.processing.live_state import read_live_state, write_live_state
from backend.tests.sqlite_schemas import (
    RECORDING_AUDIO_CHUNKS_SCHEMA,
    RECORDINGS_SCHEMA,
)
from backend.tests.test_live_transcription import (
    _FakeRecording as _LiveRecording,
)
from backend.tests.test_live_transcription import (
    _FakeSession as _LiveSession,
)
from backend.tests.test_live_transcription import (
    _FakeTranscript as _LiveTranscript,
)
from backend.tests.test_live_transcription import (
    _make_segment_wav,
    _patch_live_deps,
    _run_live_task,
)
from backend.tests.test_pipeline_stages import (
    _FakeRecording,
    _FakeSession,
    _FakeTranscript,
    _install,
    _install_happy_path_modules,
    _run_task,
)
from backend.utils.config_manager import config_manager
from backend.utils.recording_storage import recording_upload_temp_dir
from backend.worker import tasks as tasks_module
from backend.worker.tasks import live_between_stages, live_handover

PROCESSING = 701
CAPTURE = 7
CHUNK_MS = 2_000
STAGES = ["normalise", "vad", "diarise", "transcribe", "merge", "notes"]


@pytest.fixture(autouse=True)
def recordings_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path))
    return tmp_path / "temp"


def _live_setting(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    """Live transcription on or off, over whatever get the test runs with."""
    read = config_manager.get

    def get(key: str, default: Any = None) -> Any:
        if key == "enable_live_transcription":
            return enabled
        return read(key, default)

    monkeypatch.setattr(config_manager, "get", get)


def _upload_chunks(recording_id: int, sequences: range) -> Path:
    """Chunk files as the upload route leaves them; the content is never read."""
    folder = recording_upload_temp_dir(recording_id, create=True)
    for sequence in sequences:
        (folder / f"{sequence}.wav").write_bytes(b"")
    return folder


def _lane_read_through(recording_id: int, sequence: int) -> None:
    live_dir = recording_upload_temp_dir(recording_id, create=True) / "live"
    live_dir.mkdir(exist_ok=True)
    write_live_state(live_dir, {"next_expected": sequence + 1})


def _database(monkeypatch: pytest.MonkeyPatch) -> Engine:
    """Recordings and their chunk rows, for the live lane's own sessions."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        connection.execute(text(RECORDINGS_SCHEMA))
        connection.execute(text(RECORDING_AUDIO_CHUNKS_SCHEMA))
    monkeypatch.setattr(core_db, "get_sync_session", lambda: Session(engine))
    return engine


def _recording(
    engine: Engine, recording_id: int, status: str, client_status: str | None
) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO recordings (id, created_at, updated_at, name, public_id,"
                " meeting_uid, audio_path, status, client_status, upload_progress,"
                " processing_progress, is_archived, is_deleted) VALUES (:id,"
                " '2026-12-14 10:00:00', '2026-12-14 10:00:00', 'Capture',"
                " :public_id, :public_id, '/tmp/capture.wav', :status,"
                " :client_status, 0, 0, 0, 0)"
            ),
            {
                "id": recording_id,
                "public_id": f"{recording_id:036d}",
                "status": status,
                "client_status": client_status,
            },
        )


def _chunk_rows(engine: Engine, recording_id: int, sequences: range) -> None:
    with engine.begin() as connection:
        for sequence in sequences:
            connection.execute(
                text(
                    "INSERT INTO recording_audio_chunks (created_at, updated_at,"
                    " public_id, recording_id, sequence_no, source_kind,"
                    " absolute_start_ms, absolute_end_ms, duration_ms,"
                    " sample_rate_hz, channel_count, byte_size, sha256,"
                    " storage_path, upload_status, received_at) VALUES"
                    " ('2026-12-14 10:00:00', '2026-12-14 10:00:00', :public_id,"
                    " :recording_id, :sequence, 'browser', :start, :end, :duration,"
                    " 16000, 2, 64000, :sha, :path, 'received',"
                    " '2026-12-14 10:00:00')"
                ),
                {
                    "public_id": f"{recording_id:018d}{sequence:018d}",
                    "recording_id": recording_id,
                    "sequence": sequence,
                    "start": sequence * CHUNK_MS,
                    "end": (sequence + 1) * CHUNK_MS,
                    "duration": CHUNK_MS,
                    "sha": f"{sequence:064x}",
                    "path": f"/tmp/{sequence}.wav",
                },
            )


def _capture_behind(monkeypatch: pytest.MonkeyPatch, *, chunks: int = 15) -> Engine:
    """A capture recording 30 s ahead of its live transcript, by default."""
    engine = _database(monkeypatch)
    _recording(engine, CAPTURE, "UPLOADING", "RECORDING")
    _chunk_rows(engine, CAPTURE, range(chunks))
    _upload_chunks(CAPTURE, range(chunks))
    return engine


class _LlmConfig:
    """Ollama writes the notes inline, a long stage after publication; a
    cloud provider's are handed to the IO lane."""

    merged_config = {
        "transcription_backend": "whisper",
        "whisper_model_size": "base",
        "enable_vad": True,
        "enable_diarization": True,
        "enable_auto_voiceprints": False,
        "prefer_short_titles": True,
    }

    def __init__(self, provider: str) -> None:
        self.provider = provider

    def missing_configuration_message(self) -> None:
        return None


def _record_stages(monkeypatch: pytest.MonkeyPatch, order: list) -> None:
    """The happy-path stubs, each noting when its stage ran."""

    def stage(name: str, result: Any) -> Any:
        def run(*args: Any, **kwargs: Any) -> Any:
            order.append(name)
            return result(*args) if callable(result) else result

        return run

    _install(
        monkeypatch,
        "backend.processing.audio_preprocessing",
        cleanup_temp_file=lambda *a, **k: None,
        preprocess_audio_for_vad=stage("normalise", "/tmp/recording_vad.wav"),
        repair_audio_file=lambda *a, **k: None,
        validate_audio_file=lambda *a, **k: None,
    )
    _install(
        monkeypatch,
        "backend.processing.vad",
        mute_non_speech_segments=stage("vad", (True, 30.0)),
    )
    _install(
        monkeypatch,
        "backend.processing.diarize",
        diarize_audio=stage("diarise", None),
        release_pipeline_cache=lambda: None,
    )
    _install(
        monkeypatch,
        "backend.processing.transcribe",
        transcribe_audio=stage(
            "transcribe",
            {
                "text": "hello world",
                "language": "en",
                "segments": [{"start": 0.0, "end": 1.0, "text": "hello world"}],
            },
        ),
        release_model_cache=lambda: None,
    )
    _install(
        monkeypatch,
        "backend.utils.transcript_utils",
        combine_transcription_diarization=lambda *a, **k: [],
        consolidate_diarized_transcript=stage(
            "merge", lambda segments, *_: list(segments)
        ),
    )
    monkeypatch.setattr(
        tasks_module, "_run_automatic_meeting_intelligence_stage", stage("notes", None)
    )
    monkeypatch.setattr(
        tasks_module.pipeline,
        "_release_pipeline_vram",
        lambda: order.append("release"),
    )


def _process(
    monkeypatch: pytest.MonkeyPatch,
    order: list,
    live_run: Any,
    *,
    live: bool = True,
    provider: str = "ollama",
) -> Any:
    """Run final processing of another recording, noting stages and live runs."""
    recording = _FakeRecording(PROCESSING)
    transcript = _FakeTranscript(PROCESSING)
    _install_happy_path_modules(monkeypatch)
    _record_stages(monkeypatch, order)
    _live_setting(monkeypatch, live)
    monkeypatch.setattr(lt, "_transcribe_segment_live", live_run)
    result = _run_task(
        monkeypatch,
        _FakeSession(recording, transcript),
        recording_id=PROCESSING,
        llm_config=_LlmConfig(provider),
    )
    return result, recording


def _with_live_between(stages: list[str], live: Any) -> list:
    """Each stage, then the live run, released before and after, between them."""
    expected: list = ["release"]
    for index, name in enumerate(stages):
        expected.append(name)
        if index < len(stages) - 1:
            expected += ["release", live, "release"]
    return expected + ["release"]


def test_a_capture_behind_runs_between_every_stage_of_final_processing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list = []
    _capture_behind(monkeypatch)

    def live_run(recording_id: int, sequence: int) -> None:
        order.append(("live", recording_id, sequence))

    result, recording = _process(monkeypatch, order, live_run)

    assert result == {"status": "success", "recording_id": PROCESSING}
    assert recording.processing_step == "Completed"
    # Nothing is consumed here, so the capture is still behind at every stage.
    assert order == _with_live_between(STAGES, ("live", CAPTURE, 14))


def test_notes_a_cloud_provider_writes_on_the_io_lane_get_no_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list = []
    _capture_behind(monkeypatch)

    def live_run(recording_id: int, sequence: int) -> None:
        order.append("live")

    _process(monkeypatch, order, live_run, provider="openai")

    # The stub transcript is empty, so the notes stage still runs here.
    assert order[-4:] == ["release", "merge", "notes", "release"]
    assert order.count("live") == len(STAGES) - 2


@pytest.mark.parametrize(
    "case",
    ["nothing uploaded", "its own chunks", "lane caught up", "under 20 s", "live off"],
)
def test_final_processing_is_unchanged_when_no_live_work_waits(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    order: list = []
    if case == "nothing uploaded":
        _database(monkeypatch)
    elif case == "its own chunks":
        # Its own capture stopped while its live lane was behind.
        _database(monkeypatch)
        _upload_chunks(PROCESSING, range(15))
    elif case == "lane caught up":
        _capture_behind(monkeypatch)
        _lane_read_through(CAPTURE, 14)
    else:
        _capture_behind(monkeypatch, chunks=9 if case == "under 20 s" else 15)
    looked_up: list = []
    check = live_between_stages.captures_to_drain
    monkeypatch.setattr(
        live_between_stages,
        "captures_to_drain",
        lambda ids: looked_up.append(ids) or check(ids),
    )

    def live_run(recording_id: int, sequence: int) -> None:
        raise AssertionError("no live run was due")

    result, _ = _process(monkeypatch, order, live_run, live=case != "live off")

    assert result == {"status": "success", "recording_id": PROCESSING}
    assert order == ["release", *STAGES, "release"]
    # Only a capture with a chunk waiting is looked up, once per boundary.
    waiting = [[CAPTURE]] * (len(STAGES) - 1) if case == "under 20 s" else []
    assert looked_up == waiting


def test_final_processing_leaves_live_work_to_its_own_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list = []
    _capture_behind(monkeypatch)
    monkeypatch.setattr(
        live_between_stages, "live_process_owns_live_work", lambda: True
    )
    process = types.SimpleNamespace(
        begin_pass=lambda _config, final, _seconds: order.append(("needs", final)),
        end_pass=lambda: order.append("over"),
        board=types.SimpleNamespace(loaded=True),
    )
    monkeypatch.setattr(live_handover, "live_process", lambda: process)

    def live_run(recording_id: int, sequence: int) -> None:
        raise AssertionError("the live process does this capture's live work")

    result, _ = _process(monkeypatch, order, live_run)

    assert result == {"status": "success", "recording_id": PROCESSING}
    # Its memory is settled with its models off the card, before the first stage.
    engine = ("whisper", "base")
    assert order == ["release", ("needs", engine), *STAGES, "release", "over"]


def test_a_failing_live_run_leaves_final_processing_to_finish(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    order: list = []
    _capture_behind(monkeypatch)

    def live_run(recording_id: int, sequence: int) -> None:
        order.append("live")
        raise RuntimeError("live engine fell over")

    result, recording = _process(monkeypatch, order, live_run)

    assert result == {"status": "success", "recording_id": PROCESSING}
    assert recording.processing_step == "Completed"
    assert order == _with_live_between(STAGES, "live")
    assert "live engine fell over" in caplog.text


@pytest.mark.parametrize(
    "failure_type",
    [SoftTimeLimitExceeded, TimeLimitExceeded, Terminated, CancelledError],
)
def test_a_task_interruption_during_live_work_stops_final_processing(
    monkeypatch: pytest.MonkeyPatch, failure_type: type[BaseException]
) -> None:
    order: list = []
    _capture_behind(monkeypatch)
    failure = failure_type("worker interrupted")

    def live_run(recording_id: int, sequence: int) -> None:
        order.append("live")
        raise failure

    with pytest.raises(failure_type) as raised:
        _process(monkeypatch, order, live_run)

    assert raised.value is failure
    assert order == ["release", "normalise", "release", "live", "release", "release"]


def _ctx() -> Any:
    return types.SimpleNamespace(recording_id=PROCESSING)


def test_a_capture_another_worker_is_draining_is_left_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture_behind(monkeypatch)
    _live_setting(monkeypatch, True)
    releases: list = []
    monkeypatch.setattr(
        tasks_module.pipeline, "_release_pipeline_vram", lambda: releases.append(1)
    )
    monkeypatch.setattr(
        lt,
        "_transcribe_segment_live",
        lambda *a: pytest.fail("the lock holder drains this capture"),
    )
    metrics: list = []
    monkeypatch.setattr(
        live_between_stages,
        "record_pipeline_metric",
        lambda **metric: metrics.append(metric),
    )

    with recording_live_drain_lock(recording_upload_temp_dir(CAPTURE)) as held:
        assert held
        live_between_stages.run_waiting_live_work(_ctx(), "vad")

    assert metrics[0]["payload"] == {"before": "vad", "captures": {"7": "busy"}}
    assert len(releases) == 2


def test_captures_are_drained_once_one_live_capture_is_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _database(monkeypatch)
    rows = {
        7: ("UPLOADING", "RECORDING", 15),  # 30 s behind
        8: ("PAUSED", "PAUSED", 1),  # its tail, 2 s
        9: ("UPLOADING", "UPLOADING", 15),  # stopped, its last uploads arriving
        10: ("UPLOADING", None, 15),  # a file import
        11: ("PROCESSING", "RECORDING", 15),  # stopped and queued
    }
    for recording_id, (status, client_status, chunks) in rows.items():
        _recording(engine, recording_id, status, client_status)
        _chunk_rows(engine, recording_id, range(chunks))

    assert live_between_stages.captures_to_drain([7, 8, 9, 10, 11]) == [7, 8]
    assert live_between_stages.captures_to_drain([8, 9, 10, 11]) == []
    _lane_read_through(7, 4)  # 20 s still waiting
    assert live_between_stages.captures_to_drain([7]) == [7]
    _lane_read_through(7, 5)
    assert live_between_stages.captures_to_drain([7]) == []


@pytest.mark.parametrize(
    ("on_disk", "read_through", "newest"),
    [
        ([], None, None),
        ([0, 1, 2], 2, None),
        ([0, 1, 2], None, 2),
        ([3, 4, 5, 6], 2, 6),
        # A missing head waits for its chunk, or for five later ones.
        ([4, 5], 2, None),
        (list(range(4, 4 + LIVE_GAP_SKIP_CHUNKS)), 2, 3 + LIVE_GAP_SKIP_CHUNKS),
    ],
)
def test_the_newest_waiting_chunk_follows_the_drains_own_gate(
    on_disk: list[int], read_through: int | None, newest: int | None
) -> None:
    folder = recording_upload_temp_dir(CAPTURE, create=True)
    for sequence in on_disk:
        (folder / f"{sequence}.wav").write_bytes(b"")
    (folder / "0.flac").write_bytes(b"")
    if read_through is not None:
        _lane_read_through(CAPTURE, read_through)

    assert live_between_stages.newest_waiting_chunk(folder) == newest


def _live_lane(monkeypatch: pytest.MonkeyPatch, recording_id: int, audio: Any) -> Any:
    for sequence in range(3):
        _make_segment_wav(
            recording_upload_temp_dir(recording_id, create=True), sequence, 2.0, audio
        )
    transcript = _LiveTranscript()
    return transcript, _LiveSession(
        _LiveRecording(RecordingStatus.UPLOADING, transcript)
    )


def _without_id(line: dict) -> dict:
    return {key: value for key, value in line.items() if key != "id"}


def test_a_drain_between_stages_matches_a_queued_task_and_later_tasks_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.orm import attributes

    _live_setting(monkeypatch, True)
    audio = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    monkeypatch.setattr(attributes, "flag_modified", lambda obj, key: None)
    monkeypatch.setattr(tasks_module.pipeline, "_release_pipeline_vram", lambda: None)
    monkeypatch.setattr(live_between_stages, "captures_to_drain", sorted)
    between, between_session = _live_lane(monkeypatch, 31, audio)
    queued, queued_session = _live_lane(monkeypatch, 32, audio)

    # Capture 31 drains between final processing's stages, capture 32 from
    # the task its newest chunk queued.
    monkeypatch.setattr(core_db, "get_sync_session", lambda: between_session)
    monkeypatch.setattr(
        live_between_stages,
        "uploads_with_waiting_chunks",
        lambda processing_id: {31: 2},
    )
    live_between_stages.run_waiting_live_work(_ctx(), "diarisation")
    _run_live_task(monkeypatch, 32, 2, queued_session)

    # Utterance ids are made from the recording id; all else is the same.
    assert len(between.segments) == 1
    assert [_without_id(line) for line in between.segments] == [
        _without_id(line) for line in queued.segments
    ]
    state = read_live_state(recording_upload_temp_dir(31) / "live")
    assert state == read_live_state(recording_upload_temp_dir(32) / "live")
    assert state["next_expected"] == 3

    # The tasks the three chunks queued arrive once final processing is done.
    for sequence in range(3):
        _run_live_task(monkeypatch, 31, sequence, between_session)
    assert len(between.segments) == 1
    outcomes = read_live_state(recording_upload_temp_dir(31) / "live")[
        "sequence_outcomes"
    ]
    assert {outcomes[str(n)]["reason"] for n in range(3)} == {"already_consumed"}
