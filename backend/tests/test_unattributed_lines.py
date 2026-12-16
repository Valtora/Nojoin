"""Lines the diariser missed take the speaker they run on from (#1205).

The merge leaves a word ``UNKNOWN`` when no diarisation turn lies within
``GAP_WORD_TURN_TOLERANCE_S`` of it. On a long, crowded meeting the diariser
missed whole sentences in the middle of one person's speech, and the transcript
view hides finalised ``UNKNOWN`` lines, so minutes of speech had no speaker.
"""

from __future__ import annotations

from typing import Any

import pytest

from backend.processing.unattributed_lines import (
    LineVoices,
    place_unattributed_lines,
)
from backend.tests.test_transcript_utils import FakeDiarization
from backend.worker.tasks import final_segments as final_segments_module
from backend.worker.tasks.final_segments import combine_and_consolidate_segments

PAUSE_S = 1.0


def _line(start: float, end: float, speaker: str = "UNKNOWN") -> dict[str, Any]:
    return {"start": start, "end": end, "speaker": speaker, "text": "words"}


def _speakers(segments: list[dict[str, Any]]) -> list[str]:
    return [segment["speaker"] for segment in segments]


def _place(segments, *, cuts_ms=(), voices=None):
    return place_unattributed_lines(
        segments,
        line_break_pause_s=PAUSE_S,
        resume_boundaries_ms=cuts_ms,
        voices=voices,
    )


def _speech(start: float, end: float, step: float = 0.4) -> list[tuple]:
    """Back-to-back words from ``start`` to ``end``, as continuous speech."""
    words = []
    at = start
    while at < end - 1e-9:
        words.append((round(at, 2), round(min(at + step, end), 2), " word"))
        at += step
    return words


def _merge(words: list[tuple], turns: list[tuple], **config) -> list[dict[str, Any]]:
    return combine_and_consolidate_segments(
        {
            "segments": [
                {
                    "start": words[0][0],
                    "end": words[-1][1],
                    "text": "".join(token for _, _, token in words),
                    "words": [{"start": s, "end": e, "word": w} for s, e, w in words],
                }
            ]
        },
        FakeDiarization(turns),
        enable_diarization=True,
        recording_id=1,
        config=config,
    )


def _placements(metrics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m["payload"] for m in metrics if m["stage"] == "final_unattributed_lines"]


@pytest.fixture
def metrics(monkeypatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        final_segments_module,
        "record_pipeline_metric",
        lambda **kwargs: recorded.append(kwargs),
    )
    return recorded


def test_speech_the_diariser_missed_inside_one_speech_takes_its_speaker(metrics):
    # One person talks from 0 s to 30 s without a pause; the diariser heard
    # 0-10 s and 16.5-30 s. The words past 10.5 s overlap no turn and lie more
    # than GAP_WORD_TURN_TOLERANCE_S from one, so the merge left them UNKNOWN.
    result = _merge(_speech(0.0, 30.0), [(0.0, 10.0, "A"), (16.5, 30.0, "A")])

    assert set(_speakers(result)) == {"A"}
    assert all(segment["diarization_label"] == "A" for segment in result)
    # 10.8 s to 15.6 s: the words within the tolerance of a turn were A's.
    assert _placements(metrics) == [
        {
            "bridged_lines": 1,
            "run_on_lines": 0,
            "voice_lines": 0,
            "left_lines": 0,
            "placed_s": pytest.approx(4.8),
            "left_s": 0.0,
        }
    ]


def test_speech_running_on_from_one_speaker_into_silence_takes_their_speaker():
    result = _merge(_speech(0.0, 20.0), [(0.0, 8.0, "A")])

    assert set(_speakers(result)) == {"A"}


def test_speech_apart_from_every_line_stays_unknown(metrics):
    # Two seconds of silence either side: nothing runs on into it.
    words = _speech(0.0, 5.0) + _speech(7.0, 12.0) + _speech(14.0, 18.0)
    result = _merge(words, [(0.0, 5.0, "A"), (14.0, 18.0, "B")])

    assert _speakers(result) == ["A", "UNKNOWN", "B"]
    assert "diarization_label" not in result[1]
    assert [payload["left_lines"] for payload in _placements(metrics)] == [1]


def test_a_recording_without_diarisation_is_left_alone(metrics):
    result = combine_and_consolidate_segments(
        {"segments": [{"start": 0.0, "end": 2.0, "text": "hello there"}]},
        None,
        enable_diarization=False,
        recording_id=1,
    )

    assert _speakers(result) == ["UNKNOWN"]
    assert _placements(metrics) == []


def test_a_stretch_between_two_lines_of_one_speaker_takes_that_speaker():
    segments = [_line(0.0, 5.0, "A"), _line(5.0, 9.0), _line(9.5, 12.0, "A")]

    summary = _place(segments)

    assert _speakers(segments) == ["A", "A", "A"]
    assert (summary.bridged_lines, summary.run_on_lines) == (1, 0)


def test_a_stretch_joined_on_one_side_takes_that_side():
    segments = [
        _line(0.0, 5.0, "A"),
        _line(5.2, 9.0),
        _line(9.4, 30.0),
        _line(40.0, 45.0, "B"),
    ]

    _place(segments)

    assert _speakers(segments) == ["A", "A", "A", "B"]


def test_lines_of_a_stretch_joined_to_two_speakers_take_the_nearer_side():
    segments = [
        _line(0.0, 5.0, "A"),
        _line(5.0, 20.0),
        _line(20.5, 40.0),
        _line(40.3, 45.0, "B"),
    ]

    _place(segments)

    assert _speakers(segments) == ["A", "A", "B", "B"]


def test_a_line_as_near_both_sides_takes_the_earlier():
    segments = [_line(0.0, 5.0, "A"), _line(5.0, 8.0), _line(8.0, 12.0, "B")]

    _place(segments)

    assert _speakers(segments) == ["A", "A", "B"]


def test_a_pause_longer_than_a_line_break_parts_a_stretch_from_its_neighbour():
    segments = [
        _line(0.0, 5.0, "A"),
        _line(6.5, 9.0),
        _line(10.5, 12.0, "A"),
    ]

    summary = _place(segments)

    assert _speakers(segments) == ["A", "UNKNOWN", "A"]
    assert summary.left_lines == 1
    assert summary.left_s == pytest.approx(2.5)


def test_a_resume_cut_parts_a_stretch_from_the_line_before_it():
    segments = [_line(0.0, 5.0, "A"), _line(5.0, 8.0), _line(20.0, 25.0, "B")]

    _place(segments, cuts_ms=[5000])

    assert _speakers(segments) == ["A", "UNKNOWN", "B"]


def test_a_resume_cut_parts_one_stretch_into_two():
    segments = [
        _line(0.0, 5.0, "A"),
        _line(5.0, 8.0),
        _line(8.0, 11.0),
        _line(11.0, 15.0, "B"),
    ]

    _place(segments, cuts_ms=[8000])

    assert _speakers(segments) == ["A", "A", "B", "B"]


def test_the_line_ending_last_is_the_neighbour_before_when_lines_overlap():
    # B starts after A but ends long before it; A runs into the stretch.
    segments = [
        _line(0.0, 10.0, "A"),
        _line(2.0, 3.0, "B"),
        _line(10.2, 14.0),
        _line(30.0, 35.0, "B"),
    ]

    _place(segments)

    assert _speakers(segments) == ["A", "B", "A", "B"]


def test_segments_out_of_time_order_are_placed_by_time():
    segments = [_line(9.5, 12.0, "B"), _line(5.0, 9.0), _line(0.0, 5.0, "B")]

    _place(segments)

    assert _speakers(segments) == ["B", "B", "B"]


@pytest.mark.parametrize("labels", [["A", "B"], ["UNKNOWN", "UNKNOWN"]])
def test_nothing_changes_without_both_kinds_of_line(labels):
    segments = [_line(0.0, 5.0, labels[0]), _line(5.0, 9.0, labels[1])]

    summary = _place(segments)

    assert _speakers(segments) == labels
    assert summary.as_payload() == {
        "bridged_lines": 0,
        "run_on_lines": 0,
        "voice_lines": 0,
        "left_lines": 0,
        "placed_s": 0.0,
        "left_s": 0.0,
    }


# --- voice decides first (#1206) ---------------------------------------------

# Unit voiceprints, one axis each, so a line's cosine with each is a coordinate.
_PRINTS = {"A": [1.0, 0.0, 0.0], "B": [0.0, 1.0, 0.0], "C": [0.0, 0.0, 1.0]}


class _Voices:
    """Line embeddings by line start, as a stubbed embedding model would give."""

    def __init__(self, by_start: dict[float, list[float] | None]):
        self.by_start = by_start
        self.calls: list[list[tuple[float, float]]] = []

    def embed(self, spans):
        self.calls.append(list(spans))
        return [self.by_start.get(start) for start, _ in spans]

    def voices(self) -> LineVoices:
        return LineVoices(voiceprints=_PRINTS, embed=self.embed)


def _voice(summary, category: str) -> dict[str, Any]:
    return summary.as_payload()["voice"]["categories"][category]


def test_a_line_whose_voice_matches_another_speaker_takes_them_on_every_side():
    # Between two lines of A, but the voice is C's: 0.8 against C, 0.6 against A.
    voices = _Voices({5.0: [0.6, 0.0, 0.8]})
    segments = [_line(0.0, 5.0, "A"), _line(5.0, 9.0), _line(9.5, 12.0, "A")]

    summary = _place(segments, voices=voices.voices())

    assert _speakers(segments) == ["A", "C", "A"]
    assert (summary.voice_lines, summary.bridged_lines) == (1, 0)
    assert summary.placed_s == pytest.approx(4.0)
    assert _voice(summary, "same_both_sides") == {
        "moved": 1,
        "kept": 0,
        "below_floor": 0,
        "too_short": 0,
        "unembedded": 0,
        "moved_cosines": [[0.8, 0.6]],
    }


def test_an_isolated_line_takes_the_speaker_its_voice_matches():
    voices = _Voices({7.0: [0.0, 0.9, 0.1]})
    segments = [_line(0.0, 5.0, "A"), _line(7.0, 12.0), _line(14.0, 18.0, "B")]

    summary = _place(segments, voices=voices.voices())

    assert _speakers(segments) == ["A", "B", "B"]
    assert summary.left_lines == 0
    assert _voice(summary, "isolated")["moved"] == 1


def test_a_voice_that_names_the_timing_speaker_keeps_the_timing_rule():
    voices = _Voices({5.0: [0.9, 0.1, 0.0]})
    segments = [_line(0.0, 5.0, "A"), _line(5.0, 9.0), _line(30.0, 35.0, "B")]

    summary = _place(segments, voices=voices.voices())

    assert _speakers(segments) == ["A", "A", "B"]
    assert (summary.run_on_lines, summary.voice_lines) == (1, 0)
    assert _voice(summary, "one_side")["kept"] == 1
    assert _voice(summary, "one_side")["moved_cosines"] == []


def test_a_voice_below_the_floor_leaves_the_line_to_timing():
    # Its best cosine, 0.58 against A and B alike, is under VOICE_FLOOR.
    below = [0.58, 0.58, 0.572]
    voices = _Voices({5.0: below, 20.0: below})
    segments = [
        _line(0.0, 5.0, "A"),
        _line(5.0, 9.0),
        _line(20.0, 24.0),
        _line(40.0, 45.0, "A"),
    ]

    summary = _place(segments, voices=voices.voices())

    assert _speakers(segments) == ["A", "A", "UNKNOWN", "A"]
    assert _voice(summary, "one_side")["below_floor"] == 1
    assert _voice(summary, "isolated")["below_floor"] == 1


def test_a_line_shorter_than_a_second_is_left_to_timing_and_not_embedded():
    voices = _Voices({5.0: [0.0, 0.0, 1.0], 6.0: [0.0, 0.0, 1.0]})
    segments = [
        _line(0.0, 5.0, "A"),
        _line(5.0, 5.9),
        _line(6.0, 7.0),
        _line(7.5, 12.0, "A"),
    ]

    summary = _place(segments, voices=voices.voices())

    # The 0.9 s line keeps A; the line of exactly a second is long enough.
    assert _speakers(segments) == ["A", "A", "C", "A"]
    assert voices.calls == [[(6.0, 7.0)]]
    assert _voice(summary, "same_both_sides")["too_short"] == 1
    assert _voice(summary, "same_both_sides")["moved"] == 1


def test_lines_are_embedded_in_one_call():
    voices = _Voices({})
    segments = [
        _line(0.0, 5.0, "A"),
        _line(5.0, 9.0),
        _line(20.0, 24.0),
        _line(40.0, 45.0, "B"),
        _line(45.5, 50.0),
    ]

    _place(segments, voices=voices.voices())

    assert voices.calls == [[(5.0, 9.0), (20.0, 24.0), (45.5, 50.0)]]


def test_a_line_that_could_not_be_embedded_is_left_to_timing():
    voices = _Voices({5.0: None, 20.0: [0.0, 0.0, 0.0]})
    segments = [
        _line(0.0, 5.0, "A"),
        _line(5.0, 9.0),
        _line(20.0, 24.0),
        _line(40.0, 45.0, "B"),
    ]

    summary = _place(segments, voices=voices.voices())

    assert _speakers(segments) == ["A", "A", "UNKNOWN", "B"]
    assert _voice(summary, "one_side")["unembedded"] == 1
    assert _voice(summary, "isolated")["unembedded"] == 1


def test_lines_between_two_speakers_are_counted_as_such():
    voices = _Voices({5.0: [0.0, 0.0, 1.0]})
    segments = [_line(0.0, 5.0, "A"), _line(5.0, 9.0), _line(9.0, 12.0, "B")]

    summary = _place(segments, voices=voices.voices())

    assert _speakers(segments) == ["A", "C", "B"]
    assert _voice(summary, "different_sides")["moved_cosines"] == [[1.0, 0.0]]


def test_with_one_voiceprint_a_moved_line_has_no_runner_up():
    voices = _Voices({7.0: [1.0, 0.0, 0.0]})
    segments = [_line(0.0, 5.0, "B"), _line(7.0, 12.0)]

    summary = _place(
        segments,
        voices=LineVoices(voiceprints={"A": _PRINTS["A"]}, embed=voices.embed),
    )

    assert _speakers(segments) == ["B", "A"]
    assert _voice(summary, "isolated")["moved_cosines"] == [[1.0, None]]


def test_without_voices_the_payload_has_no_voice_section(metrics):
    _merge(_speech(0.0, 30.0), [(0.0, 10.0, "A"), (16.5, 30.0, "A")])

    assert "voice" not in _placements(metrics)[0]


def test_the_merge_hands_its_lines_to_the_voices(metrics):
    # The words from 10.8 s to 15.6 s are nobody's in the merge; their voice is B's.
    spans: list[list[tuple[float, float]]] = []

    def embed(found):
        spans.append(list(found))
        return [[0.0, 1.0, 0.0]] * len(found)

    result = combine_and_consolidate_segments(
        {
            "segments": [
                {
                    "start": 0.0,
                    "end": 30.0,
                    "text": "words",
                    "words": [
                        {"start": s, "end": e, "word": w}
                        for s, e, w in _speech(0.0, 30.0)
                    ],
                }
            ]
        },
        FakeDiarization([(0.0, 10.0, "A"), (16.5, 30.0, "A")]),
        enable_diarization=True,
        recording_id=1,
        config={},
        line_voices=LineVoices(voiceprints=_PRINTS, embed=embed),
    )

    assert _speakers(result) == ["A", "B", "A"]
    assert result[1]["diarization_label"] == "B"
    assert spans == [[(pytest.approx(10.8), pytest.approx(15.6))]]
    [payload] = _placements(metrics)
    assert payload["voice_lines"] == 1
    assert payload["voice"]["categories"]["same_both_sides"]["moved_cosines"] == [
        [1.0, 0.0]
    ]
