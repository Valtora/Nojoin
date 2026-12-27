"""A live run reads the window records it changes, not one per 5 s of meeting.

Each run marks the audio windows its audio now covers, and starts from the end
of the last one marked. Both used to load every window of the capture, twice a
run, so the live lane slowed as the meeting went on. What is marked, and where
a run starts, is what reading them all gives. Skips without
NOJOIN_TEST_POSTGRES_URL.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Engine, event
from sqlmodel import Session, select

from backend.core import db as db_module
from backend.models.pipeline import RecordingAudioWindowManifest
from backend.models.recording import RecordingStatus
from backend.models.transcript import Transcript
from backend.processing.live_persistence import (
    _load_processed_audio_reach,
    _persist_live_run,
)
from backend.tests.storage_hygiene_harness import add_recording, postgres_engine
from backend.utils.audio_windows import infer_resume_state_from_manifests

# Windows 40 and 42 to 45 are open: 40 grew after it was marked, and the run
# below has the audio of all but 45.
MARKED = {index: "live_processed" for index in range(42) if index != 40}
WINDOWS = {**MARKED, 7: "catch_up_processed"}
LAST = 45


@pytest.fixture
def capture(postgres_test_url: str) -> Iterator[tuple[Engine, int]]:
    with postgres_engine(postgres_test_url) as engine:
        recording_id = add_recording(
            engine, "segments/capture.wav", status=RecordingStatus.UPLOADING
        )
        with Session(engine) as session:
            session.add(Transcript(recording_id=recording_id, segments=[]))
            for index in range(LAST + 1):
                status = WINDOWS.get(index, "pending")
                session.add(
                    RecordingAudioWindowManifest(
                        recording_id=recording_id,
                        window_index=index,
                        target_window_ms=20_000,
                        hop_ms=5_000,
                        window_start_ms=index * 5_000,
                        window_end_ms=index * 5_000 + 20_000,
                        chunk_start_sequence=index,
                        chunk_end_sequence=index,
                        status=status,
                        asr_status=status,
                    )
                )
            session.commit()
        yield engine, recording_id


def _windows(engine: Engine, recording_id: int) -> list[RecordingAudioWindowManifest]:
    with Session(engine) as session:
        return list(
            session.exec(
                select(RecordingAudioWindowManifest)
                .where(RecordingAudioWindowManifest.recording_id == recording_id)
                .order_by(RecordingAudioWindowManifest.window_index)
            ).all()
        )


def test_a_run_marks_its_windows_and_loads_only_those(
    capture: tuple[Engine, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, recording_id = capture
    monkeypatch.setattr(db_module, "get_sync_session", lambda: Session(engine))
    loaded: list[int] = []

    def load(window: Any, _context: Any) -> None:
        loaded.append(window.window_index)

    event.listen(RecordingAudioWindowManifest, "load", load)
    try:
        result = _persist_live_run(
            recording_id=recording_id,
            sequence=LAST - 1,
            run=[LAST - 2, LAST - 1],
            new_segments=[],
            live_config={},
            live_config_hash="live-hash",
            live_model_name="live-model",
        )
    finally:
        event.remove(RecordingAudioWindowManifest, "load", load)

    assert result.accepted
    assert loaded == [7, 40, 42, 43, 44]
    assert [
        (window.status, window.asr_status) for window in _windows(engine, recording_id)
    ] == [("live_processed", "live_processed")] * LAST + [("pending", "pending")]


def test_a_run_starts_where_every_window_read_says(
    capture: tuple[Engine, int],
) -> None:
    engine, recording_id = capture
    windows = _windows(engine, recording_id)

    with Session(engine) as session:
        reach = _load_processed_audio_reach(session, recording_id)
        assert _load_processed_audio_reach(session, recording_id + 1) == []

    assert len(reach) == 2, "one row for each of the two processed statuses"
    assert (
        infer_resume_state_from_manifests(reach)
        == infer_resume_state_from_manifests(windows)
        == {"next_expected": 42, "buffer_abs_start": 225.0}
    )
