"""A drained run longer than the settling window is decoded all through (#1200).

When the solo GPU worker is busy, live segments wait and the next live task
drains them as one run. Settling used to decode only the run's last window, so
everything before it never reached the live transcript.
"""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
import soundfile as sf
import torch
from sqlalchemy import Engine
from sqlmodel import Session, select

from backend.models.recording import RecordingStatus
from backend.models.transcript import Transcript
from backend.processing import live_settling as worker
from backend.processing import live_transcribe, transcribe
from backend.processing.live_diarization import step as labels_worker
from backend.processing.live_settling_audio import settling_step_ends
from backend.tests.test_live_settling_publication import _active
from backend.tests.test_live_settling_publication import (
    settling_engine as settling_engine,
)
from backend.tests.test_live_settling_worker_postgres import worker_db as worker_db
from backend.tests.test_live_transcription import (
    _FakeRecording,
    _FakeSession,
    _make_segment_wav,
    _patch_live_deps,
    _run_live_task,
)
from backend.utils.canonical_pipeline.live_settling_projection import (
    SETTLING_KEY,
    row_words,
)
from backend.utils.transcript_settling import CapturePublicationToken

WINDOW_MS = 10_000


def _chunks(count: int, *, start_ms: int = 0, size_ms: int = 2000) -> list:
    return [(index, start_ms + (index + 1) * size_ms) for index in range(count)]


def test_a_run_inside_the_window_takes_one_step_at_its_latest_chunk() -> None:
    assert settling_step_ends(_chunks(5), 0, WINDOW_MS) == [(4, 10_000)]
    assert settling_step_ends(_chunks(4), 0, WINDOW_MS) == [(3, 8_000)]
    assert settling_step_ends([(6, 14_000)], 0, WINDOW_MS) == [(6, 14_000)]


def test_a_backlog_steps_through_from_its_start_half_a_window_apart() -> None:
    # The run a live capture on 14 Dec drained: segments 0 to 61, 124 s.
    steps = settling_step_ends(_chunks(62), 0, WINDOW_MS)
    assert steps[0] == (4, 10_000)
    assert steps[1] == (6, 14_000)
    assert steps[-1] == (61, 124_000)
    assert len(steps) == 30


@pytest.mark.parametrize("window_ms", [2000, 3000, 10_000, 30_000])
@pytest.mark.parametrize("count", [6, 62, 300])
@pytest.mark.parametrize("start_ms", [0, 1_234_000])
def test_backlog_steps_cover_the_run_in_bounded_overlapping_windows(
    window_ms: int, count: int, start_ms: int
) -> None:
    """Every step ends on a chunk, reaches the previous one, and they are few."""
    chunks = _chunks(count, start_ms=start_ms)
    # A pause uploads a short last segment.
    chunks[-1] = (count - 1, chunks[-1][1] - 1400)
    steps = settling_step_ends(chunks, start_ms, window_ms)
    assert steps[-1] == chunks[-1]
    assert all(step in chunks for step in steps)
    assert steps[0][1] - window_ms <= start_ms or steps[0] == chunks[0]
    for previous, current in zip(steps, steps[1:], strict=False):
        assert previous[1] < current[1]
        assert current[1] - window_ms <= previous[1]
    # Ten minutes of backlog at a 10 s window is about 150 decodes of 10 s.
    stride_ms = max(2000, window_ms // 2 // 2000 * 2000)
    assert len(steps) <= (chunks[-1][1] - start_ms) // stride_ms + 2


def _live_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int, speech: list
) -> SimpleNamespace:
    """Queue ``count`` two-second segments and fake ASR, around the real lane."""
    store = _patch_live_deps(monkeypatch, speech_map=lambda _: speech)
    for sequence in range(count):
        path = _make_segment_wav(tmp_path, sequence, 2, store)
        store.save_audio(str(path), torch.ones(32000) * 0.1)
    monkeypatch.setattr(
        live_transcribe, "recording_upload_temp_dir", lambda *_a, **_k: tmp_path
    )
    monkeypatch.setattr(
        live_transcribe, "_resolve_live_engine_config", lambda *_a, **_k: {}
    )
    monkeypatch.setattr(live_transcribe, "live_speaker_labels_requested", lambda: False)
    monkeypatch.setattr(labels_worker, "run_live_speaker_labels", lambda _run: None)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(transcribe, "loaded_transcription_device", lambda _: "cuda")
    monkeypatch.setattr(worker, "_speaker_evidence", lambda _: None)
    snapshot = worker.EpisodeSnapshot({"enabled": True, "window_s": 10, "k": 3}, [])
    monkeypatch.setattr(worker, "_episode_snapshot", lambda _: snapshot)
    lane = SimpleNamespace(decodes=[], published=[], devices=[])

    def decode(step: worker.SettlingStep, _config: Any, audio: Any, start: int) -> Any:
        lane.decodes.append((step.sequence, start, audio.numel()))
        return {"asr_segments": []}, lane.devices.pop(0) if lane.devices else "cuda"

    def publish(step: worker.SettlingStep, _snap: Any, payload: Any, _ev: Any) -> Any:
        lane.published.append((step.sequence, payload is not None))
        return worker.SettlingStepResult(True)

    monkeypatch.setattr(worker, "_decode_words", decode)
    monkeypatch.setattr(worker, "_publish_step", publish)
    transcript = SimpleNamespace(
        segments=[], settling_state={"eligible": True, "policy": snapshot.policy}
    )
    lane.session = _FakeSession(_FakeRecording(RecordingStatus.UPLOADING, transcript))
    return lane


def test_a_sixty_segment_run_decodes_the_speech_at_its_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Speech in the first and last seconds of a 120 s run both get decoded."""
    speech = [{"start": 0.2, "end": 5.8}, {"start": 112.2, "end": 119.0}]
    lane = _live_backlog(tmp_path, monkeypatch, 60, speech)
    _run_live_task(monkeypatch, 42, 0, lane.session)
    assert live_transcribe.read_live_state(tmp_path / "live")["next_expected"] == 60
    # Main decoded the last window alone, (59, 110000), and lost the opening.
    assert [(sequence, start) for sequence, start, _ in lane.decodes] == [
        (4, 0),
        (6, 4000),
        (56, 104_000),
        (58, 108_000),
        (59, 110_000),
    ]
    assert all(samples == 160_000 for *_, samples in lane.decodes)
    planned = settling_step_ends(_chunks(60), 0, WINDOW_MS)
    assert [sequence for sequence, _ in lane.published] == [s for s, _ in planned]


def test_a_cpu_fallback_partway_leaves_the_legacy_lane_only_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Words the earlier steps published are not transcribed a second time."""
    speech = [
        {"start": 0.2, "end": 5.0},
        {"start": 6.0, "end": 12.0},
        {"start": 13.0, "end": 20.0},
        {"start": 21.0, "end": 28.0},
    ]
    lane = _live_backlog(tmp_path, monkeypatch, 15, speech)
    lane.devices.extend(["cuda", "cuda", "cpu"])
    disabled: list[int] = []
    monkeypatch.setattr(
        worker, "_disable_cpu_episode", lambda step: disabled.append(step.sequence)
    )
    regions: list[list[dict[str, Any]]] = []

    def legacy(**kwargs: Any) -> list[dict[str, Any]]:
        regions.append(kwargs["complete"])
        return []

    monkeypatch.setattr(live_transcribe, "_transcribe_live_regions", legacy)
    _run_live_task(monkeypatch, 42, 0, lane.session)
    # Steps end at 10, 14 and 18 s; the third found the engine on the CPU.
    assert [sequence for sequence, *_ in lane.decodes] == [4, 6, 8]
    assert disabled == [8]
    assert regions == [
        [{"start": 14.0, "end": 20.0}, {"start": 21.0, "end": 28.0}],
    ]


def _write_chunks(directory: Path, count: int) -> None:
    for sequence in range(count):
        sf.write(
            directory / f"{sequence}.wav", np.ones((32000, 2), np.float32) * 0.1, 16000
        )


def _rolling_step(
    tmp_path: Path, sequence: int, first_sequence: int | None
) -> worker.SettlingStep:
    live_dir = tmp_path / "live"
    live_dir.mkdir(exist_ok=True)
    _write_chunks(tmp_path, sequence + 1)
    return worker.SettlingStep(
        42,
        sequence,
        tmp_path,
        live_dir,
        (sequence + 1) * 2000,
        0,
        [{"start": 0.0, "end": (sequence + 1) * 2.0}],
        CapturePublicationToken(1, "episode"),
        # Left out when unset, as callers made the step before #1200.
        **({} if first_sequence is None else {"first_sequence": first_sequence}),
    )


@pytest.fixture
def scripted_lane(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    snapshot = worker.EpisodeSnapshot({"enabled": True, "window_s": 10, "k": 3}, [])
    monkeypatch.setattr(worker, "_episode_snapshot", lambda _step: snapshot)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(transcribe, "loaded_transcription_device", lambda _: "cuda")
    monkeypatch.setattr(worker, "_speaker_evidence", lambda _step: None)
    lane = SimpleNamespace(decodes=[], outcomes={})

    def decode(step: worker.SettlingStep, _config: Any, audio: Any, start: int) -> Any:
        lane.decodes.append((step.sequence, start, audio.numel()))
        return {"asr_segments": []}, "cuda"

    def publish(step: worker.SettlingStep, *_args: Any) -> Any:
        return lane.outcomes.get(step.sequence, worker.SettlingStepResult(True))

    monkeypatch.setattr(worker, "_decode_words", decode)
    monkeypatch.setattr(worker, "_publish_step", publish)
    return lane


@pytest.mark.parametrize("first_sequence", [None, 0, 4])
def test_a_run_that_fits_the_window_decodes_exactly_as_before(
    tmp_path: Path, scripted_lane: SimpleNamespace, first_sequence: int | None
) -> None:
    step = _rolling_step(tmp_path, 4, first_sequence)
    result = worker.run_settling_step(step, {})
    assert result == worker.SettlingStepResult(True)
    assert scripted_lane.decodes == [(4, 0, 160_000)]


def test_backlog_steps_stop_when_the_episode_ends_and_carry_pause_and_change(
    tmp_path: Path, scripted_lane: SimpleNamespace
) -> None:
    step = _rolling_step(tmp_path, 14, 0)
    scripted_lane.outcomes[6] = worker.SettlingStepResult(True, public_changed=True)
    scripted_lane.outcomes[8] = worker.SettlingStepResult(True, paused=True)
    result = worker.run_settling_step(step, {})
    assert result == worker.SettlingStepResult(True, paused=True, public_changed=True)
    assert [sequence for sequence, *_ in scripted_lane.decodes] == [4, 6, 8, 10, 12, 14]
    # A Resume or Stop under the fence rejects a step: the run goes no further.
    scripted_lane.decodes.clear()
    scripted_lane.outcomes[8] = worker.SettlingStepResult(True, False)
    assert not worker.run_settling_step(step, {}).accepted
    assert [sequence for sequence, *_ in scripted_lane.decodes] == [4, 6, 8]


def _scripted_words(seconds: list[int]) -> Any:
    """ASR that hears one word in each listed second the decode covers."""

    def decode(step: worker.SettlingStep, _config: Any, audio: Any, start: int) -> Any:
        assert audio.numel() <= WINDOW_MS * 16
        words = [
            {"word": f"word{second}", "start_ms": second * 1000 + 100}
            for second in seconds
            if start <= second * 1000 + 100 and second * 1000 + 600 <= step.audio_end_ms
        ]
        for word in words:
            word["end_ms"] = word["start_ms"] + 500
        return {"asr_segments": [{"words": words}]}, "cuda"

    return decode


def test_backlog_words_publish_once_each_and_lock_on_postgres(
    worker_db: Any, settling_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 60-segment run reaches the transcript whole, through real publication."""
    for sequence in range(60):
        last = worker_db.step(sequence)
    spoken = [*range(0, 20), *range(112, 120)]
    step = replace(
        last,
        first_sequence=0,
        vad_regions=[{"start": 0.0, "end": 20.0}, {"start": 112.0, "end": 120.0}],
    )
    calls: list[int] = []
    scripted = _scripted_words(spoken)

    def decode(current: worker.SettlingStep, *args: Any) -> Any:
        calls.append(current.sequence)
        return scripted(current, *args)

    monkeypatch.setattr(worker, "_decode_words", decode)
    result = worker.run_settling_step(step, {})
    assert result.handled and result.accepted
    with Session(settling_engine) as session:
        rows = _active(session, worker_db.recording_id)
        words = [word for row in rows for word in row_words(row)]
        assert [word["word"] for word in words] == [f"word{s}" for s in spoken]
        # The opening left the window during the run: its words lock as heard.
        opening = [word for word in words if word["start_ms"] < 110_000]
        assert {word.get("lock_reason") for word in opening} == {"expiry"}
        assert not any(word["locked"] for word in words if word not in opening)
        # The opening's trailing silence closed its line within the run.
        assert rows[0].confidence_payload[SETTLING_KEY]["line_locked"] is True
        assert rows[0].text.split() == [f"word{s}" for s in range(20)]
        transcript = session.exec(
            select(Transcript).where(Transcript.recording_id == worker_db.recording_id)
        ).one()
        assert transcript.settling_state["last_step_index"] == 59
    # The run again is a duplicate step: nothing is decoded or published twice.
    decoded = len(calls)
    assert worker.run_settling_step(step, {}).accepted
    assert len(calls) == decoded
    with Session(settling_engine) as session:
        again = [
            word
            for row in _active(session, worker_db.recording_id)
            for word in row_words(row)
        ]
        assert again == words
