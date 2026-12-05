"""The look-ahead that labels the newest audio before Pause locks it.

``HybridLiveState.look_ahead`` decides everything fed so far as if the capture
ended there, on every route, and ``seal_decisions`` runs it on engines loaded
afresh from the saved state, which it never changes.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from backend.processing.live_diarization import state, step
from backend.processing.live_diarization.files import BANK_FILENAME, STATE_FILENAME
from backend.processing.live_diarization.hybrid import HybridLiveState
from backend.processing.live_diarization.hybrid_lines import prepare_label_line
from backend.processing.live_diarization.hybrid_state import load_hybrid, save_hybrid
from backend.processing.live_diarization.hybrid_stretches import (
    FULL_FRAMES,
    QUIET_FRAMES,
)
from backend.processing.live_diarization.nemotron import NemotronStream
from backend.processing.live_diarization.recluster import MemoryBank, UnitBank
from backend.processing.live_diarization.step import CONFIG
from backend.tests.live_label_fakes import SAMPLE_RATE, SpeakerTrackModel, speaker_audio
from backend.tests.test_hybrid_stretches import EIGHT, TrackRuntime, engine_for
from backend.utils.canonical_pipeline.live_labels import LiveLabelDecision

PENDING = LiveLabelDecision("UNKNOWN", False, None, True)
# Speaker 2 talks up to the pause; speaker 1 answers in its last second.
CLASSIC = [(0.0, 10.0, 1), (10.0, 28.2, 2), (28.4, 28.9, 1)]
REPLY = (28.45, 28.85)


def _classic(
    path: Path, config=CONFIG, turns=CLASSIC, end_s: float = 29.2
) -> HybridLiveState:
    engine = HybridLiveState(state.new_engine(path, config), None)
    audio = speaker_audio(turns, end_s)
    model = SpeakerTrackModel()
    for start in range(0, len(audio), 2 * SAMPLE_RATE):
        engine.feed(audio[start : start + 2 * SAMPLE_RATE], start, model)
    save_hybrid(path, engine)
    return engine


def _files(path: Path) -> dict[str, bytes]:
    return {
        name: (path / name).read_bytes() for name in (STATE_FILENAME, BANK_FILENAME)
    }


def test_the_look_ahead_labels_the_held_second_and_saves_nothing(
    tmp_path: Path,
) -> None:
    engine = _classic(tmp_path)
    saved = _files(tmp_path)
    assert prepare_label_line(engine)(*REPLY) == PENDING

    copy = load_hybrid(tmp_path, CONFIG, recording_id=0)
    assert copy is not None
    model = SpeakerTrackModel()
    copy.look_ahead(model)
    decide = prepare_label_line(copy)

    assert decide(*REPLY).speaker == "LIVE_PROVISIONAL_1"
    assert decide(27.55, 27.95).speaker == "LIVE_PROVISIONAL_2"
    # Windows ending 29.5, 30 and 30.5 s: the last emits 29.5 s onwards.
    assert model.windows == 3
    assert copy.shadow.processed_until_s == 29.5
    assert _files(tmp_path) == saved
    # The capture's own engine still ends where its audio does.
    assert engine.shadow.audio_end_n == round(29.2 * SAMPLE_RATE)


def test_a_capture_saved_before_the_delay_looks_ahead_over_its_last_part_step(
    tmp_path: Path,
) -> None:
    """A capture recording through the #813 upgrade keeps emitting the newest slice."""
    turns = [(0.0, 10.0, 1), (10.0, 28.9, 2), (28.95, 29.2, 1)]
    _classic(tmp_path, replace(CONFIG, emit_delay_s=0.0), turns)
    copy = load_hybrid(tmp_path, CONFIG, recording_id=0)
    assert copy is not None and copy.config.emit_delay_s == 0.0
    assert prepare_label_line(copy)(28.95, 29.15) == PENDING
    assert prepare_label_line(copy)(28.45, 28.85).speaker == "LIVE_PROVISIONAL_2"
    model = SpeakerTrackModel()
    copy.look_ahead(model)
    # Only the step the audio ends inside: no delay to step past.
    assert model.windows == 1
    assert prepare_label_line(copy)(28.95, 29.15).speaker == "LIVE_PROVISIONAL_1"


def test_the_memory_bank_reads_the_file_and_keeps_new_rows_to_itself(
    tmp_path: Path,
) -> None:
    bank = UnitBank(tmp_path / BANK_FILENAME, 4)
    bank.append(np.ones(4, np.float32))
    memory = MemoryBank(bank)
    open_sum = np.full(4, 2.0, np.float32)
    assert memory.append(open_sum) == 1
    open_sum[:] = 0  # the unit table resets the sums it passed
    assert memory.read().tolist() == [[1.0] * 4, [2.0] * 4]
    assert (tmp_path / BANK_FILENAME).stat().st_size == 16
    assert bank.rows == 1


# Eight voices fill Nemotron's channels by 48 s. After the cap speaker 1 talks
# up to the pause and speaker 3 answers inside the partial last packet.
PAST_CAP = [*EIGHT, (48.0, 60.0, 9), (60.0, 66.2, 1), (66.4, 66.9, 3)]
PAST_CAP_END = 67.2
NATIVE = [(0.0, 6.0, 1), (6.0, 13.6, 2), (13.6, 14.1, 1)]
NATIVE_END = 14.2


@pytest.mark.parametrize("route", ["nemotron", "clustering", "stretches"])
def test_every_route_decides_the_partial_packet_and_the_held_second(
    tmp_path: Path, route: str
) -> None:
    if route == "nemotron":
        turns, end_s, reply, earlier = NATIVE, NATIVE_END, (13.65, 14.05), (1, 2)
    else:
        turns, end_s, reply, earlier = PAST_CAP, PAST_CAP_END, (66.45, 66.85), (13, 14)
    runtime = TrackRuntime()
    engine = engine_for(tmp_path, route == "stretches", runtime)
    audio = speaker_audio(turns, end_s)
    model = SpeakerTrackModel()
    for start in range(0, len(audio), 32000):
        engine.feed(audio[start : start + 32000], start, model)
    assert engine.route == route
    assert len(engine.pending) == round((end_s % 2) * SAMPLE_RATE)
    assert prepare_label_line(engine)(*reply) == PENDING
    native, calls = engine.stream is not None, len(runtime.calls)
    bank = (tmp_path / BANK_FILENAME).read_bytes()

    engine.look_ahead(model)

    decide = prepare_label_line(engine)
    assert decide(*reply).speaker != "UNKNOWN"
    assert decide(*reply).speaker == decide(*earlier).speaker
    if native:
        # Nemotron finished as at the end of a capture.
        assert len(runtime.calls) > calls and runtime.calls[-1][3] is True
    assert (tmp_path / BANK_FILENAME).read_bytes() == bank


# Speaker 1 last spoke at 6 s and speaker 9 talks on, so speaker 1's slot
# reaches 60 s of quiet at 66 s. A pause at 66.2 s puts that mark inside the
# frames only the end of stream emits.
QUIET_MARK = [*EIGHT, (48.0, 70.0, 9)]


def _quiet_mark(
    path: Path, end_s: float, model: SpeakerTrackModel, monkeypatch: pytest.MonkeyPatch
) -> tuple[HybridLiveState, list[bool]]:
    """The capture fed to ``end_s``; each free asked of the stream, by whether
    the stream had finished."""
    asked: list[bool] = []
    forget = NemotronStream.forget_channel

    def spy(stream: NemotronStream, channel: int) -> bool:
        asked.append(stream.finished)
        return forget(stream, channel)

    monkeypatch.setattr(NemotronStream, "forget_channel", spy)
    engine = engine_for(path, True)
    audio = speaker_audio(QUIET_MARK, end_s)
    for start in range(0, len(audio), 32000):
        engine.feed(audio[start : start + 32000], start, model)
    assert engine.route == "stretches" and engine.stretches is not None
    assert (engine.stretches.slot_frames >= FULL_FRAMES).all()
    return engine, asked


def test_a_slot_due_for_freeing_at_the_end_of_stream_keeps_the_stretches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = SpeakerTrackModel()
    engine, asked = _quiet_mark(tmp_path / "paused", 66.2, model, monkeypatch)
    tracker = engine.stretches
    assert tracker is not None
    assert (tracker.complete_frame - tracker.slot_last).max() < QUIET_FRAMES
    reply, earlier = (65.6, 66.1), (50.0, 51.0)
    assert prepare_label_line(engine)(*reply) == PENDING

    engine.look_ahead(model)

    # The finished stream is not asked to free the slot, and the seal still
    # reads the stretches rather than handing them to clustering.
    assert (tracker.complete_frame - tracker.slot_last).max() >= QUIET_FRAMES
    assert asked == []
    assert engine.route == "stretches" and engine.reason == "channel_cap"
    assert engine.stream is not None and engine.stream.finished
    decide = prepare_label_line(engine)
    assert decide(*reply).speaker == decide(*earlier).speaker != "UNKNOWN"

    # Without the pause, the packets past the mark still ask the open stream.
    _, asked = _quiet_mark(tmp_path / "running", 70.0, SpeakerTrackModel(), monkeypatch)
    assert asked and not any(asked)


def test_seal_decisions_are_none_when_labels_are_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _classic(tmp_path)
    monkeypatch.setattr(step, "live_speaker_labels_device", lambda: None)
    assert step.seal_decisions(0, tmp_path) is None
