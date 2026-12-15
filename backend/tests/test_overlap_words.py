"""Contested words: neighbours first, then Nemotron, then the greatest overlap (#1235)."""

from __future__ import annotations

import numpy as np
import pytest
from pyannote.core import Annotation, Segment

from backend.processing.final_run_record import counting_word_passes
from backend.processing.overlap_words import NativeVotes, relabels_between
from backend.tests.test_transcript_utils import FakeDiarization
from backend.utils.transcript_utils import combine_transcription_diarization
from backend.worker.tasks.final_segments import combine_and_consolidate_segments


def _words(*rows: tuple[float, float, str]) -> dict:
    words = [{"start": s, "end": e, "word": f" {w}"} for s, e, w in rows]
    return {
        "segments": [
            {
                "start": words[0]["start"],
                "end": words[-1]["end"],
                "text": " ".join(w for _, _, w in rows),
                "words": words,
            }
        ]
    }


def _speakers(segments: list[dict]) -> list[tuple[str, str]]:
    return [
        (word["word"].strip(), segment["speaker"])
        for segment in segments
        for word in segment["words"]
    ]


def _votes(frames: int, loud: dict[int, tuple[int, int, float]], labels) -> NativeVotes:
    """Probabilities per channel: ``loud`` maps a channel to its start frame,
    end frame and value; every other frame is 0."""
    probabilities = np.zeros((frames, 8), dtype=np.float32)
    for channel, (start, end, value) in loud.items():
        probabilities[start:end, channel] = value
    return NativeVotes.for_union(probabilities, labels)


# A's long turn holds B's short one, and B's turn covers more of the contested
# word "yes" (2.0-2.4 s) than A's does.
TURNS = [(0.0, 2.2, "N:L0"), (2.0, 3.0, "N:L1"), (2.9, 5.0, "N:L0")]


def test_neighbours_who_agree_take_a_contested_word() -> None:
    result = combine_transcription_diarization(
        _words((1.0, 1.4, "so"), (2.0, 2.4, "yes"), (3.2, 3.6, "then")),
        FakeDiarization(TURNS),
    )
    assert ("yes", "N:L0") in _speakers(result)


def test_without_agreeing_neighbours_nemotron_picks_the_louder_voice() -> None:
    words = _words((1.0, 1.4, "so"), (2.0, 2.4, "yes"), (2.6, 2.8, "right"))
    turns = FakeDiarization([(0.0, 2.2, "N:L0"), (2.0, 3.0, "N:L1")])
    # Without votes, the greatest overlap: B.
    assert ("yes", "N:L1") in _speakers(combine_transcription_diarization(words, turns))
    votes = _votes(300, {0: (0, 240, 0.9), 1: (200, 300, 0.6)}, ["N:L0", "N:L1"])
    result = combine_transcription_diarization(words, turns, None, votes)
    assert ("yes", "N:L0") in _speakers(result)


def test_a_speaker_without_a_channel_leaves_the_greatest_overlap() -> None:
    words = _words((1.0, 1.4, "so"), (2.0, 2.4, "yes"), (2.6, 2.8, "right"))
    turns = FakeDiarization([(0.0, 2.2, "N:L0"), (2.0, 3.0, "C:SPEAKER_03")])
    votes = _votes(300, {0: (0, 220, 0.9)}, ["N:L0", "C:SPEAKER_03"])
    assert votes.channels["C:SPEAKER_03"] == ()
    result = combine_transcription_diarization(words, turns, None, votes)
    assert ("yes", "C:SPEAKER_03") in _speakers(result)


def test_a_word_one_turn_covers_keeps_its_speaker() -> None:
    # Neighbours agree on A, but "mm" is B's alone: it is not contested.
    result = combine_transcription_diarization(
        _words((1.0, 1.4, "so"), (2.3, 2.5, "mm"), (3.2, 3.6, "then")),
        FakeDiarization([(0.0, 2.0, "N:L0"), (2.2, 2.6, "N:L1"), (3.0, 5.0, "N:L0")]),
    )
    assert ("mm", "N:L1") in _speakers(result)


def test_an_overlap_under_the_merges_limits_contests_nothing() -> None:
    # B overlaps "yes" by 40 ms, under 50 ms: the lookup's speaker stands even
    # though Nemotron hears B louder.
    words = _words((1.0, 1.4, "so"), (2.0, 2.4, "yes"), (2.6, 2.8, "right"))
    turns = FakeDiarization([(0.0, 2.4, "N:L0"), (2.36, 3.0, "N:L1")])
    votes = _votes(300, {0: (0, 240, 0.1), 1: (200, 300, 0.9)}, ["N:L0", "N:L1"])
    result = combine_transcription_diarization(words, turns, None, votes)
    assert ("yes", "N:L0") in _speakers(result)


def test_the_word_pass_metric_counts_each_step() -> None:
    counts: dict[str, int] = {}
    words = _words((1.0, 1.4, "so"), (2.0, 2.4, "yes"), (2.6, 2.8, "right"))
    turns = FakeDiarization([(0.0, 2.2, "N:L0"), (2.0, 3.0, "N:L1")])
    votes = _votes(300, {0: (0, 240, 0.9), 1: (200, 300, 0.6)}, ["N:L0", "N:L1"])
    with counting_word_passes(counts):
        combine_transcription_diarization(words, turns, None, votes)
    assert counts["overlap_neighbours"] == 0
    assert counts["overlap_nemotron"] == 1
    counts.clear()
    with counting_word_passes(counts):
        combine_transcription_diarization(
            _words((1.0, 1.4, "so"), (2.0, 2.4, "yes"), (3.2, 3.6, "then")),
            FakeDiarization(TURNS),
        )
    assert counts["overlap_neighbours"] == 1
    assert counts["overlap_nemotron"] == 0


def test_the_final_merge_records_both_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.worker.tasks import final_segments

    recorded: list[dict] = []
    monkeypatch.setattr(
        final_segments,
        "record_pipeline_metric",
        lambda **kwargs: recorded.append(kwargs),
    )
    combine_and_consolidate_segments(
        _words((1.0, 1.4, "so"), (2.0, 2.4, "yes"), (3.2, 3.6, "then")),
        FakeDiarization(TURNS),
        enable_diarization=True,
        recording_id=7,
    )
    (passes,) = [m for m in recorded if m["stage"] == "final_word_speaker_passes"]
    assert passes["payload"]["overlap_neighbours"] == 1
    assert passes["payload"]["overlap_nemotron"] == 0


def test_loudness_reads_the_words_frames_and_a_merged_speakers_loudest_channel() -> (
    None
):
    probabilities = np.zeros((100, 8), dtype=np.float32)
    probabilities[29:35, 2] = 0.8
    probabilities[29:32, 5] = 0.2
    probabilities[32:35, 5] = 1.0
    votes = NativeVotes.for_union(probabilities, ["N:L2", "N:L5"]).relabelled(
        {"N:L5": "N:L2"}
    )
    assert votes.channels == {"N:L2": (2, 5)}
    # 0.29 s to 0.35 s is frames 29 to 34, whatever the float rounding.
    assert votes.loudness("N:L2", 0.29, 0.35) == pytest.approx(0.9)
    assert votes.loudness("N:L9", 0.29, 0.35) is None
    # A word shorter than a frame reads the frame it starts in.
    assert votes.loudness("N:L2", 0.291, 0.292) == pytest.approx(0.8)


def test_merges_chain_and_a_community_speaker_can_take_a_channel() -> None:
    votes = NativeVotes.for_union(
        np.zeros((10, 8), np.float32), ["N:L0", "N:L1", "N:L4", "C:SPEAKER_02"]
    )
    merged = votes.relabelled({"N:L4": "N:L1", "N:L1": "C:SPEAKER_02"})
    assert merged.channels == {"N:L0": (0,), "C:SPEAKER_02": (1, 4)}


def test_relabels_between_reads_the_phantom_filters_reassignments() -> None:
    before = Annotation()
    before[Segment(0, 1), "a"] = "N:L0"
    before[Segment(1, 2), "b"] = "N:L3"
    after = before.rename_labels({"N:L3": "N:L0"})
    assert relabels_between(before, after) == {"N:L3": "N:L0"}
    assert relabels_between(before, before) == {}
