"""The live label engine on a scripted meeting (``live_label_fakes``)."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from backend.processing.live_diarization import evidence
from backend.processing.live_diarization import state as state_module
from backend.processing.live_diarization.clustering import StepAssignment
from backend.processing.live_diarization.engine import (
    LiveLabelConfig,
    LiveLabelEngine,
    Piece,
    _Window,
)
from backend.processing.live_diarization.files import BANK_FILENAME, STATE_TMP_FILENAME
from backend.processing.live_diarization.lines import LabelTimeline
from backend.processing.live_diarization.recluster import UnitBank
from backend.processing.live_diarization.state import (
    LiveLabelStateError,
    load_engine,
    new_engine,
    save_engine,
)
from backend.tests.live_label_fakes import (
    FRAMES,
    SAMPLE_RATE,
    SpeakerTrackModel,
    speaker_audio,
)

CONFIG = LiveLabelConfig()
PACKET = int(2.0 * SAMPLE_RATE)


def _feed_all(engine: LiveLabelEngine, audio: np.ndarray, model, start_n: int = 0):
    return engine.feed(audio, start_n, model)


def _feed_in_runs(
    live_dir, audio: np.ndarray, model, start_n: int = 0
) -> LiveLabelEngine:
    """2 s at a time, saving and reloading the engine between runs like the lane."""
    for offset in range(0, len(audio), PACKET):
        engine = load_engine(live_dir, CONFIG) or new_engine(live_dir, CONFIG)
        engine.feed(audio[offset : offset + PACKET], start_n + offset, model)
        save_engine(live_dir, engine)
    engine = load_engine(live_dir, CONFIG)
    assert engine is not None
    return engine


def _labels_between(engine: LiveLabelEngine, start: float, end: float) -> set[int]:
    timeline = LabelTimeline.from_engine(engine)
    inside = (timeline.start >= start) & (timeline.end <= end)
    return set(timeline.label[inside].tolist())


def test_a_returning_speaker_gets_the_label_they_had(tmp_path):
    audio = speaker_audio([(0, 20, 1), (20, 40, 2), (60, 80, 1)], 82)
    engine = _feed_in_runs(tmp_path, audio, SpeakerTrackModel())

    first = _labels_between(engine, 1, 19)
    other = _labels_between(engine, 21, 39)
    back = _labels_between(engine, 61, 79)
    assert len(first) == 1 and len(other) == 1
    assert first != other
    assert back == first


def test_a_voice_too_short_to_found_a_speaker_is_held_not_forced(tmp_path):
    # Speakers 1 and 2 both have centroids. Speaker 3 says 0.8 s between two
    # stretches of speaker 1: diart would force it onto speaker 2's free
    # centroid. Here it shows no label.
    audio = speaker_audio(
        [(0, 10, 1), (10, 20, 2), (20, 25, 1), (25, 25.8, 3), (25.8, 27.0, 1)], 27
    )
    engine = LiveLabelEngine(CONFIG, UnitBank(tmp_path / "bank", CONFIG.embedding_dim))
    _feed_all(engine, audio, SpeakerTrackModel())

    timeline = LabelTimeline.from_engine(engine)
    # Pieces start on model frames, a few ms either side of 25 s.
    assert _labels_between(engine, 24.9, 25.9) == {-1}
    assert timeline.label_line(25.0, 25.8).speaker == "UNKNOWN"
    assert (
        timeline.label_line(10.5, 19.5).speaker
        != timeline.label_line(20.5, 24.5).speaker
    )


def test_a_held_voice_is_back_filled_once_it_founds_a_speaker(tmp_path):
    # Speaker 4 starts at 30 s. Its first 3 s are too short a share of the 5 s
    # window to found a centroid and are held; once it does, the held pieces
    # still in the window take its label.
    audio = speaker_audio([(0, 30, 1), (30, 45, 4)], 45)
    engine = LiveLabelEngine(CONFIG, UnitBank(tmp_path / "bank", CONFIG.embedding_dim))
    _feed_all(engine, audio, SpeakerTrackModel())

    later = _labels_between(engine, 36, 44)
    assert len(later) == 1 and -1 not in later
    assert _labels_between(engine, 30.0, 32.5) == later
    assert later != _labels_between(engine, 1, 29)


def test_labels_lock_after_two_unchanged_reclusters(tmp_path):
    audio = speaker_audio([(0, 50, 1)], 50)
    model = SpeakerTrackModel()
    engine = LiveLabelEngine(CONFIG, UnitBank(tmp_path / "bank", CONFIG.embedding_dim))

    _feed_all(engine, audio[: 15 * SAMPLE_RATE], model)
    one_pass = LabelTimeline.from_engine(engine).label_line(1.0, 4.0)
    _feed_all(engine, audio[15 * SAMPLE_RATE :], model, start_n=15 * SAMPLE_RATE)
    two_passes = LabelTimeline.from_engine(engine).label_line(1.0, 4.0)

    assert one_pass.speaker == two_passes.speaker == "LIVE_PROVISIONAL_1"
    assert one_pass.locked is False
    assert two_passes.locked is True


def test_saving_and_reloading_every_run_changes_nothing(tmp_path):
    audio = speaker_audio(
        [(0, 12, 1), (12, 13, 3), (13, 30, 2), (30, 31, 5), (31, 48, 1), (50, 64, 2)],
        66,
    )
    whole = LiveLabelEngine(CONFIG, UnitBank(tmp_path / "bank", CONFIG.embedding_dim))
    _feed_all(whole, audio, SpeakerTrackModel())
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    in_runs = _feed_in_runs(runs_dir, audio, SpeakerTrackModel())

    assert [(p.start, p.end, p.unit, p.open) for p in in_runs.pieces] == [
        (p.start, p.end, p.unit, p.open) for p in whole.pieces
    ]
    assert in_runs.units.label == whole.units.label
    assert in_runs.units.locked == whole.units.locked
    assert np.array_equal(in_runs.clustering.centers, whole.clustering.centers)


def test_a_long_gap_skips_the_model_and_keeps_the_speakers(tmp_path):
    model = SpeakerTrackModel()
    engine = LiveLabelEngine(CONFIG, UnitBank(tmp_path / "bank", CONFIG.embedding_dim))
    _feed_all(engine, speaker_audio([(0, 20, 1)], 20), model)
    windows_before = model.windows

    # The lane resumed 10 minutes later: only the new audio is scored, after
    # the 1 s of silence that emits the last second before the gap.
    _feed_all(engine, speaker_audio([(0, 10, 1)], 10), model, start_n=620 * SAMPLE_RATE)

    assert model.windows - windows_before == 22
    assert _labels_between(engine, 621, 628) == _labels_between(engine, 1, 19)
    before_gap = LabelTimeline.from_engine(engine).label_line(19.2, 19.9)
    assert before_gap.speaker == "LIVE_PROVISIONAL_1"


def test_audio_already_seen_is_not_scored_twice(tmp_path):
    model = SpeakerTrackModel()
    engine = LiveLabelEngine(CONFIG, UnitBank(tmp_path / "bank", CONFIG.embedding_dim))
    audio = speaker_audio([(0, 6, 1)], 6)
    _feed_all(engine, audio[: 4 * SAMPLE_RATE], model)
    # The next run's clip starts with the carried buffer, 1 s before the end.
    _feed_all(engine, audio[3 * SAMPLE_RATE :], model, start_n=3 * SAMPLE_RATE)

    assert model.windows == 12
    assert engine.audio_end_n == 6 * SAMPLE_RATE


def test_an_engine_saved_after_every_run_matches_one_that_never_stopped(tmp_path):
    # The state keeps only founded centroids and open units' sums; whatever it
    # leaves out must be zero, or the saved engine would drift from this one.
    audio = speaker_audio([(0, 9, 1), (9, 14, 2), (14, 15, 3), (15, 30, 1)], 31)
    whole = LiveLabelEngine(CONFIG, UnitBank(tmp_path / "bank", CONFIG.embedding_dim))
    _feed_all(whole, audio, SpeakerTrackModel())
    (tmp_path / "runs").mkdir()
    runs = _feed_in_runs(tmp_path / "runs", audio, SpeakerTrackModel())

    assert runs.pieces == whole.pieces
    assert runs.units.label == whole.units.label
    assert runs.units.locked == whole.units.locked
    assert np.array_equal(runs.clustering.active, whole.clustering.active)
    assert np.array_equal(runs.clustering.centers, whole.clustering.centers)
    assert np.array_equal(runs.units.open_sum_all, whole.units.open_sum_all)
    assert np.array_equal(runs.bank.read(), whole.bank.read())


def test_the_bank_and_state_reach_the_disk_before_the_state_counts_them(
    tmp_path, monkeypatch
):
    engine = new_engine(tmp_path, CONFIG)
    _feed_all(engine, speaker_audio([(0, 6, 1), (6, 12, 2)], 12), SpeakerTrackModel())
    assert engine.bank.rows > 0
    names = {
        "bank": tmp_path / BANK_FILENAME,
        "state": tmp_path / STATE_TMP_FILENAME,
        "directory": tmp_path,
    }
    calls = []
    real_fsync, real_replace = state_module.os.fsync, state_module.os.replace

    def fsync(fd):
        inode = state_module.os.fstat(fd).st_ino
        calls.extend(
            name
            for name, path in names.items()
            if path.exists() and path.stat().st_ino == inode
        )
        real_fsync(fd)

    monkeypatch.setattr(state_module.os, "fsync", fsync)
    monkeypatch.setattr(
        state_module.os,
        "replace",
        lambda src, dst: calls.append("replace") or real_replace(src, dst),
    )

    save_engine(tmp_path, engine)

    # A power loss at any point leaves a state whose bank rows are all on disk,
    # and never an empty file under the state's name.
    assert calls == ["bank", "state", "replace", "directory"]


def test_a_bank_row_written_after_the_last_save_is_cut_on_load(tmp_path):
    engine = new_engine(tmp_path, CONFIG)
    _feed_all(engine, speaker_audio([(0, 12, 1)], 12), SpeakerTrackModel())
    save_engine(tmp_path, engine)
    rows = engine.bank.rows
    engine.bank.append(np.ones(CONFIG.embedding_dim, np.float32))

    reloaded = load_engine(tmp_path, CONFIG)

    assert reloaded is not None
    assert reloaded.bank.rows == rows
    # The next unit's row lands where the state expects it.
    marker = np.full(CONFIG.embedding_dim, 7.0, np.float32)
    assert reloaded.bank.append(marker) == rows
    assert np.array_equal(reloaded.bank.read()[rows], marker)


def test_a_state_from_another_configuration_is_refused(tmp_path):
    engine = new_engine(tmp_path, CONFIG)
    _feed_all(engine, speaker_audio([(0, 4, 1)], 4), SpeakerTrackModel())
    save_engine(tmp_path, engine)

    with pytest.raises(LiveLabelStateError):
        load_engine(tmp_path, LiveLabelConfig(backfill_cover=0.6))
    (tmp_path / "speaker_labels.npz").write_bytes(b"not a state")
    with pytest.raises(LiveLabelStateError):
        load_engine(tmp_path, CONFIG)


@pytest.mark.parametrize(("covered", "filled"), [(0.4, False), (0.6, True)])
def test_a_held_piece_is_back_filled_only_when_mostly_covered(
    tmp_path, covered, filled
):
    engine = LiveLabelEngine(CONFIG, UnitBank(tmp_path / "bank", CONFIG.embedding_dim))
    engine.pieces = [Piece(start=7.0, end=8.0, unit=0, open=True)]
    frames = 293
    middles = 5.0 + (np.arange(frames) + 0.5) * CONFIG.window_s / frames
    in_piece = np.where((middles >= 7.0) & (middles < 8.0))[0]
    segmentation = np.zeros((frames, 3), np.float32)
    segmentation[in_piece[: int(round(covered * len(in_piece)))], 0] = 1.0
    window = _Window(
        end_n=10 * SAMPLE_RATE,
        step=19,
        segmentation=segmentation,
        embeddings=np.zeros((3, CONFIG.embedding_dim), np.float32),
    )

    count = engine._backfill(window, StepAssignment(pairs=[(0, 4)]), {4: 9}, 1)

    assert count == int(filled)
    assert engine.pieces[0].unit == (9 if filled else 0)
    assert engine.pieces[0].open is not filled


class LateEdgeModel(SpeakerTrackModel):
    """Hears a new voice only once it is a second old, as the real model can.

    In the newest second of each window, the frames keep the voice heard just
    before that second: the window has no audio after them yet.
    """

    def __call__(self, windows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        samples = windows.shape[1]
        centres = ((np.arange(FRAMES) + 0.5) * samples / FRAMES).astype(int)
        edge = int(np.searchsorted(centres, samples - SAMPLE_RATE))
        late = windows.copy()
        for window in late:
            window[centres[edge:]] = window[centres[edge - 1]]
        return super().__call__(late)


def test_a_voice_that_starts_in_a_windows_newest_second_is_labelled_from_its_first_word(
    tmp_path,
):
    # The second speaker starts at 20 s. Emitted from the newest edge, 20 to
    # 21 s went to the first speaker; a later window settles it.
    audio = speaker_audio([(0, 20, 1), (20, 40, 2)], 40)
    engine = _feed_in_runs(tmp_path, audio, LateEdgeModel())

    second = _labels_between(engine, 21, 38)
    assert len(second) == 1 and second != _labels_between(engine, 1, 19)
    assert _labels_between(engine, 20, 21) == second


def test_the_newest_second_stays_pending_and_saved_evidence_agrees(tmp_path):
    engine = new_engine(tmp_path, CONFIG)
    _feed_all(engine, speaker_audio([(0, 10, 1)], 10), SpeakerTrackModel())
    save_engine(tmp_path, engine)
    saved = evidence.available_speaker_evidence(tmp_path, recording_id=1)
    assert saved is not None

    timeline = LabelTimeline.from_engine(engine)
    assert timeline.label_line(8.2, 8.9).speaker == "LIVE_PROVISIONAL_1"
    assert saved.decide(8200, 8900).speaker == "LIVE_PROVISIONAL_1"
    # A word in the last second has no emitted speech yet: pending, never a
    # final "no speaker".
    assert timeline.label_line(9.2, 9.9).diarisation_pending
    assert saved.decide(9200, 9900).diarisation_pending


# What every release before #813 wrote as its configuration's fingerprint.
PRE_813_FINGERPRINT = "b5822998cec7a02e"
PRE_813 = replace(CONFIG, emit_delay_s=0.0)


def test_a_capture_recording_through_the_upgrade_keeps_its_labels(tmp_path):
    # Saved by the release before: the newest slice of each window emitted.
    audio = speaker_audio([(0, 12, 1), (12, 24, 2)], 24)
    whole = LiveLabelEngine(PRE_813, UnitBank(tmp_path / "bank", CONFIG.embedding_dim))
    _feed_all(whole, audio, SpeakerTrackModel())
    (tmp_path / "runs").mkdir()
    engine = new_engine(tmp_path / "runs", PRE_813)
    _feed_all(engine, audio[: 10 * SAMPLE_RATE], SpeakerTrackModel())
    save_engine(tmp_path / "runs", engine)
    assert PRE_813.fingerprint() == PRE_813_FINGERPRINT

    # This release loads it and carries on as it started, to the end.
    resumed = load_engine(tmp_path / "runs", CONFIG)
    assert resumed is not None and resumed.config == PRE_813
    _feed_all(resumed, audio[10 * SAMPLE_RATE :], SpeakerTrackModel(), 10 * SAMPLE_RATE)
    assert resumed.pieces == whole.pieces
    # Evidence read from that state counts its newest slice as emitted too.
    saved = evidence.available_speaker_evidence(tmp_path / "runs", recording_id=1)
    assert saved is not None and not saved.decide(9200, 9900).diarisation_pending


def test_a_state_saved_with_the_delay_is_refused_by_a_release_without_it(tmp_path):
    engine = new_engine(tmp_path, CONFIG)
    _feed_all(engine, speaker_audio([(0, 4, 1)], 4), SpeakerTrackModel())
    save_engine(tmp_path, engine)

    # Rolled back mid-capture, an older release would take the pending second
    # as emitted, so it must not load this state.
    assert CONFIG.fingerprint() != PRE_813_FINGERPRINT
    with pytest.raises(LiveLabelStateError):
        load_engine(tmp_path, PRE_813)
