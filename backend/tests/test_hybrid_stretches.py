"""Past eight voices: Nemotron keeps finding the turns, clustering names them (#888)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from backend.processing.live_diarization import native_state, state
from backend.processing.live_diarization.evidence import available_speaker_evidence
from backend.processing.live_diarization.hybrid import HybridLiveState
from backend.processing.live_diarization.hybrid_lines import prepare_label_line
from backend.processing.live_diarization.hybrid_state import load_hybrid, save_hybrid
from backend.processing.live_diarization.hybrid_stretches import (
    StretchTracker,
    StretchView,
    stretch_line,
)
from backend.processing.live_diarization.lines import LabelTimeline
from backend.processing.live_diarization.nemotron import NemotronStream
from backend.processing.live_diarization.step import CONFIG
from backend.processing.nemotron_types import (
    NativeWindowResult,
    NemotronGeometry,
    validate_cache,
)
from backend.tests.live_label_fakes import SpeakerTrackModel, speaker_audio
from backend.tests.nemotron_fakes import ObservedRuntime, cache_with_token
from backend.tests.test_install_wide_transcription_settings import (
    _call_settings,
    _config_file,
)
from backend.tests.test_install_wide_transcription_settings import (
    install_config as install_config,
)
from backend.utils.config_defaults import LIVE_SPEAKER_LABELS_KEEP_NEMOTRON_DEFAULT
from backend.utils.config_manager import ConfigManager

# Speakers 1-8 found channels 0-7, six seconds each: long enough for two
# turn units, so re-clustering keeps every voice. Speaker 9 arrives on
# speaker 3's channel, as Nemotron does once its channels are full.
CHANNEL_OF = {**{k: k - 1 for k in range(1, 9)}, 9: 2}
EIGHT = [(6 * k, 6 * k + 6, k + 1) for k in range(8)]
# After the cap: speaker 9, then speaker 1, then speaker 3 on speaker 9's channel.
MEETING = [*EIGHT, (48, 60, 9), (60, 66, 1), (66, 74, 3)]
TOTAL = 76
SPEAKER_9, MISHEARD, SPEAKER_1, SPEAKER_3 = (50, 51), (52.2, 52.8), (61, 62), (70, 71)


class TrackRuntime(ObservedRuntime):
    """Nemotron's output read from the speaker ids the fake audio carries."""

    asset_fingerprint = "track-assets"
    runtime_fingerprint = "track-runtime"

    def infer_window(
        self, audio_window: np.ndarray, **kwargs: Any
    ) -> NativeWindowResult:
        result = super().infer_window(audio_window, **kwargs)
        offset = 0 if kwargs["is_first"] else NemotronGeometry().n_fft // 2
        probabilities = np.full_like(result.probabilities, 0.01)
        for frame in range(len(probabilities)):
            sample = min(len(audio_window) - 1, offset + frame * 160 + 80)
            speaker = int(round(float(audio_window[sample])))
            if speaker:
                probabilities[frame, CHANNEL_OF[speaker]] = 0.9
        return NativeWindowResult(probabilities, result.speaker_cache)


class SwapModel(SpeakerTrackModel):
    """Clustering that hears speaker 1 for speaker 9 in the steps labelling 52-53 s.

    Each step labels the half-second ``emit_delay_s`` inside its window's edge.
    """

    def __init__(self) -> None:
        super().__init__()
        self.end_s = 0.0

    def __call__(self, windows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        windows = windows.copy()
        for index in range(len(windows)):
            self.end_s += 0.5
            if 52.0 < self.end_s - CONFIG.emit_delay_s <= 53.0:
                windows[index][windows[index] == 9] = 1
        return super().__call__(windows)


def engine_for(
    path: Path, keep_native: bool, runtime: TrackRuntime | None = None
) -> HybridLiveState:
    path.mkdir(exist_ok=True)
    engine = HybridLiveState(
        state.new_engine(path, CONFIG),
        NemotronStream(runtime or TrackRuntime()),
        fingerprints=("track-assets", "track-runtime"),
    )
    engine.keep_native = keep_native
    engine.recording_id = 7
    return engine


def run(path: Path, keep_native: bool, turns=MEETING, total=TOTAL) -> HybridLiveState:
    engine = engine_for(path, keep_native)
    audio = speaker_audio(turns, total)
    model = SwapModel()
    for start in range(0, len(audio), 32000):
        engine.feed(audio[start : start + 32000], start, model)
    return engine


def lines(engine: HybridLiveState, spans: list[tuple[float, float]]) -> list[str]:
    decide = prepare_label_line(engine)
    return [decide(start, end).speaker for start, end in spans]


def test_stretches_keep_nemotrons_turns_and_take_clusterings_names(
    tmp_path: Path,
) -> None:
    kept = run(tmp_path / "kept", keep_native=True)
    handed = run(tmp_path / "handed", keep_native=False)
    assert kept.route == "stretches" and kept.reason == "channel_cap"
    assert kept.stream is not None
    assert handed.route == "clustering" and handed.stream is None
    # Both switch at the same output event and translate the same voices.
    assert kept.switch_emitted_at_n == handed.switch_emitted_at_n
    assert kept.native_complete_frame == handed.native_complete_frame
    # The native stream kept running for every packet after the cap.
    assert kept.stretches is not None
    assert kept.stretches.complete_frame > kept.native_complete_frame + 1400
    first, nine, misheard, one, three = lines(
        kept, [(1, 2), SPEAKER_9, MISHEARD, SPEAKER_1, SPEAKER_3]
    )
    assert first == "LIVE_PROVISIONAL_1"  # Nemotron's own channel, before the cap
    handed_nine, handed_misheard, handed_one, handed_three = lines(
        handed, [SPEAKER_9, MISHEARD, SPEAKER_1, SPEAKER_3]
    )
    # After the cap the stretches take clustering's names for each voice.
    assert (nine, one, three) == (handed_nine, handed_one, handed_three)
    assert len({nine, one, three} - {"UNKNOWN"}) == 3
    # Nemotron put speaker 9 on speaker 3's channel, yet their stretch is
    # named as its own voice, and outvotes the second clustering misheard.
    assert misheard == nine
    # The hand-back gives that misheard second to speaker 1.
    assert handed_misheard == handed_one


def test_below_the_cap_keeping_nemotron_changes_nothing(tmp_path: Path) -> None:
    turns = [(0, 6, 1), (6, 12, 2), (12, 20, 3), (20, 26, 1)]
    kept = run(tmp_path / "kept", True, turns, 28)
    handed = run(tmp_path / "handed", False, turns, 28)
    assert kept.route == handed.route == "nemotron"
    np.testing.assert_array_equal(kept.posteriors, handed.posteriors)
    spans = [(start, start + 1.5) for start in np.arange(0, 26, 1.5)]
    assert [kept.label_line(*s) for s in spans] == [
        handed.label_line(*s) for s in spans
    ]
    assert kept.stretches is None and kept.translation == handed.translation


def test_lines_settle_by_todays_lock_and_wait_for_both_lanes(tmp_path: Path) -> None:
    engine = run(tmp_path, keep_native=True)
    view = prepare_label_line(engine)
    # Past both lanes' output a line waits, unlabelled.
    late = view(TOTAL - 0.5, TOTAL + 0.5)
    assert late.speaker == "UNKNOWN" and late.diarisation_pending
    # A line locks exactly when the clustering pieces under it lock today.
    timeline = LabelTimeline.from_engine(engine.shadow)
    for span in [SPEAKER_9, SPEAKER_1, SPEAKER_3]:
        assert view(*span).locked == timeline.label_line(*span).locked
    engine.units.locked = [True] * engine.units.count
    assert prepare_label_line(engine)(*SPEAKER_3).locked


def test_saved_evidence_decides_the_same_as_the_label_step(tmp_path: Path) -> None:
    engine = run(tmp_path, keep_native=True)
    save_hybrid(tmp_path, engine)
    evidence = available_speaker_evidence(tmp_path, recording_id=7)
    assert evidence is not None and evidence.stretches is not None
    decide = prepare_label_line(engine)
    for start in np.arange(48, TOTAL, 0.7):
        start_ms, end_ms = round(start * 1000), round(start * 1000) + 600
        assert evidence.decide(start_ms, end_ms) == decide(
            start_ms / 1000, end_ms / 1000
        )


def test_a_failure_after_the_cap_hands_back_with_the_same_names(
    tmp_path: Path,
) -> None:
    engine = run(tmp_path, keep_native=True)
    translation = dict(engine.translation)
    nine = engine.label_line(*SPEAKER_9).speaker
    engine.fallback("audio_gap", engine.consumed_n)
    assert engine.route == "clustering" and engine.reason == "audio_gap"
    assert engine.stream is None and engine.stretches is None
    assert engine.translation == translation
    assert engine.label_line(*SPEAKER_9).speaker == nine


# --- The tracker ---------------------------------------------------------------
def frames(*runs: tuple[int, int | None, float]) -> np.ndarray:
    """(count, channel or None, probability) runs of model output."""
    rows = []
    for count, channel, probability in runs:
        block = np.full((count, 8), 0.01, np.float32)
        if channel is not None:
            block[:, channel] = probability
        rows.append(block)
    return np.concatenate(rows)


def tracker() -> StretchTracker:
    return StretchTracker.at_cap(
        np.zeros((0, 8), np.float32), 0, np.full(8, 300), np.full(8, -1)
    )


def test_owners_carry_through_silence_and_hold_while_active() -> None:
    track = tracker()
    block = frames((100, 0, 0.9), (50, None, 0), (50, 1, 0.9))
    overlap = np.full((10, 8), 0.01, np.float32)
    overlap[:, 0], overlap[:, 1] = 0.95, 0.6
    block = np.concatenate((block, overlap, frames((40, 0, 0.9))))
    track.accept(0, block)
    assert track.slot.tolist() == [0, 1, 0]
    assert track.start.tolist() == [0, 150, 210]
    assert track.end.tolist() == [150, 210, 250]
    assert track.closed.tolist() == [True, True, False]
    # Silence stays with the speaker before it; the current owner holds an
    # overlap even where another channel is louder.
    assert (track.owner[100:150] == 0).all() and not track.active[100:150].any()
    assert (track.owner[200:210] == 1).all()
    with pytest.raises(ValueError):
        track.accept(0, block)


class ForgetStream:
    def __init__(self, result: bool = True) -> None:
        self.forgotten: list[int] = []
        self.result = result

    def forget_channel(self, channel: int) -> bool:
        self.forgotten.append(channel)
        return self.result


def test_the_quietest_full_slot_is_freed_and_the_next_voice_takes_it() -> None:
    track = tracker()
    stream = ForgetStream()
    track.accept(0, frames((5000, 3, 0.9), (1500, 5, 0.9)))
    # Every slot holds a voice, but none has been quiet for 60 s yet.
    track.slot_last[:] = 6000
    track.slot_last[3] = 4999
    assert track.free_quiet_slot(stream) is None
    track.accept(6500, frames((5000, 5, 0.9)))
    assert track.free_quiet_slot(stream) == 3 and stream.forgotten == [3]
    assert track.channel_slot.tolist() == [0, 1, 2, 4, 5, 6, 7, 3]
    assert track.slot_frames[3] == 0
    # Nothing is freed again until the freed slot holds a voice.
    assert track.free_quiet_slot(stream) is None
    # Voices after the removed channel moved up one; a new voice arrives on 7.
    track.accept(11500, frames((300, 7, 0.9), (100, 4, 0.9)))
    assert track.slot[-2:].tolist() == [3, 5]
    assert track.slot_frames[3] == 300


def test_a_cache_that_cannot_forget_frees_nothing() -> None:
    track = tracker()
    track.accept(0, frames((7000, 2, 0.9)))
    stream = ForgetStream(result=False)
    assert track.free_quiet_slot(stream) is None
    assert stream.forgotten == [0]
    assert track.channel_slot.tolist() == list(range(8))


def test_an_unnamed_line_waits_until_its_stretch_closes() -> None:
    track = tracker()
    track.accept(0, frames((300, 0, 0.9)))
    empty = np.zeros(0)
    # Clustering heard nothing there, so today's rule would lock the line.
    timeline = LabelTimeline(empty, empty, empty.astype(np.int64), empty > 0, 10.0)
    decision = stretch_line(StretchView(track, np.array([-1]), timeline, {}), 1, 2)
    assert decision.speaker == "UNKNOWN" and not decision.locked
    track.accept(300, frames((100, 1, 0.9)))
    names = np.array([-1, -1])
    assert stretch_line(StretchView(track, names, timeline, {}), 1, 2).locked


def test_pruning_keeps_the_whole_stretch_an_open_line_can_need() -> None:
    track = tracker()
    track.accept(0, frames((300, 0, 0.9), (500, 1, 0.9), (200, 0, 0.9)))
    assert track.keep_from_frame(600) == 300
    track.prune(track.keep_from_frame(600))
    assert track.first_frame == 300 and track.first_id == 1
    assert track.slot.tolist() == [1, 0] and len(track.owner) == 700
    track.prune(5000)
    # The open stretch stays, so the next frames still extend it.
    assert track.first_id == 2 and track.slot.tolist() == [0]
    track.accept(1000, frames((10, 0, 0.9)))
    assert track.end.tolist() == [1010]


# --- Forgetting a channel in Nemotron's cache ------------------------------------
def compressed_cache(kind: str = "numpy") -> Any:
    cache = cache_with_token(0)
    cache.is_compressed = True
    rows = []
    for channel in range(8):
        for _ in range(channel % 3 + 1):
            row = np.full(8, 0.05, np.float32)
            row[channel] = 0.9
            rows.append(row)
        rows.append(np.zeros(8, np.float32))  # the group's silence frame
    rows += [np.zeros(8, np.float32)] * 2
    count = len(rows)
    cache.probs[0, :count] = np.stack(rows)
    cache.embeds[0, :count, 0] = np.arange(count)
    cache.num_cache_frames = count
    if kind == "torch":
        import torch

        cache.embeds = torch.from_numpy(cache.embeds)
        cache.probs = torch.from_numpy(cache.probs)
    return cache


@pytest.mark.parametrize("kind", ["numpy", "torch"])
def test_forgetting_a_channel_moves_the_later_voices_up(kind: str) -> None:
    stream = NemotronStream(ObservedRuntime())
    stream.speaker_cache = compressed_cache(kind)
    assert stream.forget_channel(2)
    cache = stream.speaker_cache
    assert type(cache.probs) is type(compressed_cache(kind).probs)
    validate_cache(cache, NemotronGeometry())
    count = cache.num_cache_frames
    rows = np.asarray(cache.embeds)[0, :count, 0].astype(int).tolist()
    probs = np.asarray(cache.probs)[0, :count]
    # Channel 2's voice frames (rows 5-7) go, and its silence frame (row 8)
    # closes an empty last channel ahead of the two spare silence frames.
    assert rows == [*range(5), *range(9, 23), 8, 23, 24]
    # Each voice keeps its probabilities, on the channel it now has.
    voiced = probs[probs.any(axis=1)]
    assert np.argmax(voiced, axis=1).tolist() == [0, 1, 1, 2, 3, 3, 4, 4, 4, 5, 6, 6]
    assert not probs[:, 7].any()


def test_an_uncompressed_cache_is_left_alone() -> None:
    stream = NemotronStream(ObservedRuntime())
    stream.speaker_cache = cache_with_token(4)
    before = stream.speaker_cache.embeds.copy()
    assert not stream.forget_channel(1)
    np.testing.assert_array_equal(stream.speaker_cache.embeds, before)


# --- Saved state -------------------------------------------------------------------
@pytest.fixture
def numpy_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    original = native_state.restore_stream

    def restore(meta: dict[str, Any], arrays: dict[str, np.ndarray]) -> NemotronStream:
        return original(
            meta, arrays, cache_factory=lambda geometry: cache_with_token(0)
        )

    monkeypatch.setattr(native_state, "restore_stream", restore)


def test_a_restart_past_the_cap_resumes_the_same_stretches(
    tmp_path: Path, numpy_decode: None
) -> None:
    whole = run(tmp_path / "whole", keep_native=True)
    audio = speaker_audio(MEETING, TOTAL)
    runtime = TrackRuntime()
    engine = engine_for(tmp_path / "cut", keep_native=True, runtime=runtime)
    model = SwapModel()
    cut = 56 * 16000
    for start in range(0, cut, 32000):
        engine.feed(audio[start : start + 32000], start, model)
    save_hybrid(tmp_path / "cut", engine)
    restored = load_hybrid(tmp_path / "cut", CONFIG, recording_id=7)
    assert restored is not None and restored.route == "stretches"
    assert restored.stream is not None and restored.keep_native
    restored.stream.bind_runtime(runtime)
    for start in range(cut, len(audio), 32000):
        restored.feed(audio[start : start + 32000], start, model)
    assert restored.stretches is not None and whole.stretches is not None
    for name in ("owner", "active", "slot", "start", "end", "closed"):
        np.testing.assert_array_equal(
            getattr(restored.stretches, name), getattr(whole.stretches, name)
        )
    spans = [SPEAKER_9, MISHEARD, SPEAKER_1, SPEAKER_3]
    assert lines(restored, spans) == lines(whole, spans)


def _as_saved_by_3_1(live_dir: Path) -> None:
    """Rewrite a saved state in the format 3.1.0 writes: version 2, no
    past-the-cap selection, channel activity or stretches."""
    meta, arrays = state.read_snapshot(live_dir, CONFIG)
    hybrid = meta["hybrid"]
    assert hybrid.pop("stretches") is None
    hybrid.pop("keep_native")
    hybrid["version"] = 2
    arrays.pop("hybrid_channel_last_active")
    state.write_snapshot(live_dir, meta, arrays)


@pytest.mark.parametrize("before_cap", [True, False], ids=["native", "handed-back"])
def test_state_saved_by_the_last_release_still_loads_and_hands_back(
    tmp_path: Path, numpy_decode: None, before_cap: bool
) -> None:
    turns = MEETING[:7] if before_cap else MEETING
    runtime = TrackRuntime()
    engine = engine_for(tmp_path, keep_native=False, runtime=runtime)
    audio = speaker_audio(turns, 42 if before_cap else TOTAL)
    model = SwapModel()
    for start in range(0, len(audio), 32000):
        engine.feed(audio[start : start + 32000], start, model)
    save_hybrid(tmp_path, engine)
    _as_saved_by_3_1(tmp_path)
    restored = load_hybrid(tmp_path, CONFIG, recording_id=7)
    assert restored is not None and not restored.keep_native
    assert restored.route == ("nemotron" if before_cap else "clustering")
    if before_cap:
        assert restored.stream is not None
        restored.stream.bind_runtime(runtime)
        rest = speaker_audio(MEETING, TOTAL)
        for start in range(len(audio), len(rest), 32000):
            restored.feed(rest[start : start + 32000], start, model)
        assert restored.route == "clustering" and restored.reason == "channel_cap"
    save_hybrid(tmp_path, restored)
    assert load_hybrid(tmp_path, CONFIG, recording_id=7) is not None


def test_damaged_stretches_are_refused(tmp_path: Path) -> None:
    engine = run(tmp_path, keep_native=True)
    save_hybrid(tmp_path, engine)
    meta, arrays = state.read_snapshot(tmp_path, CONFIG)
    arrays["stretch_channel_slot"] = np.zeros(8, np.int64)
    state.write_snapshot(tmp_path, meta, arrays)
    with pytest.raises(state.LiveLabelStateError):
        load_hybrid(tmp_path, CONFIG, recording_id=7)


def test_the_selection_is_frozen_when_the_capture_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.processing import nemotron_model
    from backend.processing.live_diarization import hybrid_runtime
    from backend.utils import nemotron_model_utils as assets
    from backend.utils.config_manager import config_manager

    runtime = TrackRuntime()
    monkeypatch.setattr(
        assets, "inspect_nemotron_model", lambda: SimpleNamespace(state="verified")
    )
    monkeypatch.setattr(nemotron_model, "load_nemotron_model", lambda **kwargs: runtime)
    monkeypatch.setitem(config_manager.config, "speaker_engine", "auto")
    seen = []
    for value in (None, False, True, "yes"):
        if value is None:
            monkeypatch.delitem(
                config_manager.config,
                "live_speaker_labels_keep_nemotron",
                raising=False,
            )
        else:
            monkeypatch.setitem(
                config_manager.config, "live_speaker_labels_keep_nemotron", value
            )
        capture = tmp_path / str(value)
        capture.mkdir()
        engine = hybrid_runtime.start_capture(
            capture, CONFIG, device="cuda", recording_id=7
        )
        seen.append(engine.keep_native)
    default = LIVE_SPEAKER_LABELS_KEEP_NEMOTRON_DEFAULT
    assert seen == [default, False, True, default]


def test_the_setting_is_install_wide_admin_only_and_boolean(
    install_config: ConfigManager,
) -> None:
    key = "live_speaker_labels_keep_nemotron"
    status, body, _ = asyncio.run(_call_settings("admin", {}, "GET"))
    assert status == 200 and body[key] is LIVE_SPEAKER_LABELS_KEEP_NEMOTRON_DEFAULT
    flipped = not LIVE_SPEAKER_LABELS_KEEP_NEMOTRON_DEFAULT
    status, body, row = asyncio.run(_call_settings("admin", {}, "POST", {key: flipped}))
    assert status == 200 and body[key] is flipped
    assert _config_file(install_config)[key] is flipped and key not in row
    status, body, row = asyncio.run(
        _call_settings("user", {}, "POST", {key: not flipped})
    )
    assert status == 200 and body[key] is flipped and key not in row
