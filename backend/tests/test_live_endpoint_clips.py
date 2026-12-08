"""A live run's regions in endpoint clips, and the answers split back (#1143).

Pure functions: no audio, no engine, no network.
"""

from __future__ import annotations

import pytest

from backend.processing.live_endpoint_clips import plan_clips, split_answer

RATE = 100  # samples a second, so sample counts read as hundredths


def _word(text: str, start: float, end: float, source: tuple[int, int]) -> dict:
    return {
        "word": text,
        "start": start,
        "end": end,
        "source_start": source[0],
        "source_end": source[1],
        "source_id": "answer",
    }


def test_a_run_s_regions_go_in_one_clip_with_the_run_up_before_the_first():
    (clip,) = plan_clips(
        [(200, 400), (500, 900)], before=1000, run_up=500, limit=3000, rate=RATE
    )

    assert clip.indexes == (0, 1)
    assert (clip.first, clip.last, clip.run_up) == (200, 900, 500)
    assert [edge for span in clip.spans for edge in span] == pytest.approx(
        [5.0, 7.0, 8.0, 12.0]
    )


def test_the_run_up_is_what_there_is_and_what_fits():
    # Nothing kept from before, so the run-up stops at the buffer's start.
    (short,) = plan_clips([(100, 300)], before=0, run_up=500, limit=3000, rate=RATE)
    assert short.run_up == 100
    # A clip near the limit keeps only the run-up that still fits.
    (tight,) = plan_clips([(1000, 3800)], before=0, run_up=500, limit=3000, rate=RATE)
    assert tight.run_up == 200


def test_a_run_holding_more_than_a_clip_sends_one_clip_per_limit():
    clips = plan_clips(
        [(0, 1000), (1100, 2500), (2600, 3500), (3600, 3900)],
        before=0,
        run_up=0,
        limit=3000,
        rate=RATE,
    )

    assert [clip.indexes for clip in clips] == [(0, 1), (2, 3)]
    assert all(clip.last - clip.first <= 3000 for clip in clips)


def test_a_region_longer_than_a_clip_goes_alone_without_run_up():
    clips = plan_clips(
        [(0, 100), (200, 3500)], before=500, run_up=500, limit=3000, rate=RATE
    )

    assert [clip.indexes for clip in clips] == [(0,), (1,)]
    assert clips[1].run_up == 0


def test_words_go_to_the_region_their_midpoint_is_in_and_the_run_up_s_are_dropped():
    # Run-up 0-5 s, regions 5-7 s and 8-12 s: the cut between them is 7.5 s.
    (clip,) = plan_clips(
        [(200, 400), (500, 900)], before=1000, run_up=500, limit=3000, rate=RATE
    )
    text = " said before. Hello there. How are you?"
    segment = {
        "start": 4.0,
        "end": 11.0,
        "text": text,
        "words": [
            _word(" said", 4.0, 4.4, (0, 5)),
            _word(" before.", 4.5, 4.9, (5, 13)),
            _word(" Hello", 5.1, 5.6, (13, 19)),
            _word(" there.", 5.7, 6.2, (19, 26)),
            _word(" How", 8.1, 8.4, (26, 30)),
            _word(" are", 8.5, 8.8, (30, 34)),
            _word(" you?", 8.9, 9.4, (34, 39)),
        ],
    }

    first, second = split_answer(
        {"text": text, "language": "en", "segments": [segment]}, clip
    )

    assert first["text"] == "Hello there."
    assert second["text"] == "How are you?"
    assert first["language"] == second["language"] == "en"
    (one,) = first["segments"]
    (two,) = second["segments"]
    # Each in its region's own time.
    assert (one["start"], one["end"]) == pytest.approx((0.1, 1.2))
    assert (two["start"], two["end"]) == pytest.approx((0.1, 1.4))
    assert [w["start"] for w in two["words"]] == pytest.approx([0.1, 0.5, 0.9])
    # Each piece's spans index its own text, under an id of its own.
    for piece in (one, two):
        assert {w["source_id"] for w in piece["words"]} != {"answer"}
        assert len({w["source_id"] for w in piece["words"]}) == 1
        assert [
            piece["text"][w["source_start"] : w["source_end"]] for w in piece["words"]
        ] == [w["word"] for w in piece["words"]]


def test_a_word_heard_just_before_its_region_starts_with_it():
    (clip,) = plan_clips(
        [(0, 200), (500, 900)], before=0, run_up=0, limit=3000, rate=RATE
    )
    segment = {
        "start": 4.6,
        "end": 5.5,
        "text": " Right",
        "words": [_word(" Right", 4.6, 5.5, (0, 6))],
    }

    _first, second = split_answer({"text": " Right", "segments": [segment]}, clip)

    (piece,) = second["segments"]
    assert piece["start"] == 0.0 and piece["words"][0]["start"] == 0.0
    assert piece["end"] == pytest.approx(0.5)


def test_a_segment_without_words_goes_whole_to_the_region_of_its_midpoint():
    (clip,) = plan_clips(
        [(0, 200), (500, 900)], before=0, run_up=0, limit=3000, rate=RATE
    )
    segments = [
        {"start": 0.2, "end": 1.6, "text": " Good morning."},
        {"start": 5.5, "end": 8.0, "text": " Shall we start?"},
        {"start": 1.0, "end": 1.2, "text": "  "},
    ]

    first, second = split_answer({"text": "", "segments": segments}, clip)

    assert first["text"] == "Good morning."
    assert second["text"] == "Shall we start?"
    # Clamped to its region.
    assert second["segments"][0]["end"] == pytest.approx(3.0)


def test_an_untimed_word_stays_with_the_timed_word_before_it():
    (clip,) = plan_clips(
        [(0, 200), (500, 900)], before=0, run_up=0, limit=3000, rate=RATE
    )
    untimed = {**_word(" um", 0.0, 0.0, (4, 7)), "start": None, "end": None}
    segment = {
        "start": 0.5,
        "end": 6.0,
        "text": " Yes um no",
        "words": [
            _word(" Yes", 0.5, 0.9, (0, 4)),
            untimed,
            _word(" no", 5.5, 6.0, (7, 10)),
        ],
    }

    first, second = split_answer({"text": "", "segments": [segment]}, clip)

    assert first["text"] == "Yes um"
    assert first["segments"][0]["words"][1]["start"] is None
    assert second["text"] == "no"
