"""Mapping an OpenAI-compatible verbose_json answer into canonical segments (#1086)."""

from __future__ import annotations

import pytest

from backend.processing.engines.openai_compatible_response import (
    EndpointResponseError,
    language_code,
    map_window,
)


def _openai(segments, words, language="english"):
    return {
        "language": language,
        "text": " ".join(s["text"].strip() for s in segments),
        "segments": segments,
        "words": words,
    }


def test_openai_words_get_the_texts_punctuation_and_the_windows_offset():
    payload = _openai(
        [{"start": 0.5, "end": 2.0, "text": " Hello, Alice Example."}],
        [
            {"word": "Hello", "start": 0.5, "end": 0.9},
            {"word": "Alice", "start": 1.0, "end": 1.4},
            {"word": "Example", "start": 1.5, "end": 1.9},
        ],
    )

    result = map_window(payload, offset_s=60.0, duration_s=30.0)

    assert result.language == "en"
    assert result.words_from_endpoint is True
    (segment,) = result.segments
    assert (segment["start"], segment["end"]) == (60.5, 62.0)
    assert [w["word"] for w in segment["words"]] == [" Hello,", " Alice", " Example."]
    assert [w["start"] for w in segment["words"]] == [60.5, 61.0, 61.5]
    text = segment["text"]
    assert [text[w["source_start"] : w["source_end"]] for w in segment["words"]] == [
        " Hello,",
        " Alice",
        " Example.",
    ]


def test_faster_whisper_words_inside_segments_are_used():
    payload = {
        "language": "en",
        "text": "One. Two three.",
        "segments": [
            {
                "start": 0.0,
                "end": 1.0,
                "text": " One.",
                "words": [{"word": " One.", "start": 0.1, "end": 0.6}],
            },
            {
                "start": 2.0,
                "end": 3.0,
                "text": " Two three.",
                "words": [
                    {"word": " Two", "start": 2.1, "end": 2.4},
                    {"word": " three.", "start": 2.5, "end": 2.9},
                ],
            },
        ],
    }

    result = map_window(payload, offset_s=0.0, duration_s=10.0)

    assert [len(s["words"]) for s in result.segments] == [1, 2]
    assert result.segments[1]["words"][1]["word"] == " three."
    assert "raw_words" not in result.segments[0]


def test_a_word_timed_across_a_segment_boundary_stays_with_its_text():
    payload = _openai(
        [
            {"start": 0.0, "end": 1.0, "text": " Yes."},
            {"start": 1.0, "end": 2.0, "text": " Agreed."},
        ],
        [
            {"word": "Yes", "start": 0.2, "end": 0.6},
            # Timed past the first segment's end, but it is the first's word.
            {"word": "Agreed", "start": 0.9, "end": 1.6},
        ],
    )

    result = map_window(payload, offset_s=0.0, duration_s=10.0)

    assert [[w["word"] for w in s["words"]] for s in result.segments] == [
        [" Yes."],
        [" Agreed."],
    ]


def test_a_segment_whose_words_do_not_match_keeps_its_text_for_the_aligner():
    payload = _openai(
        [
            {"start": 0.0, "end": 1.0, "text": " Hello."},
            {"start": 2.0, "end": 3.0, "text": " Goodbye."},
        ],
        [
            {"word": "Hello", "start": 0.1, "end": 0.5},
            {"word": "Farewell", "start": 2.1, "end": 2.6},
        ],
    )

    result = map_window(payload, offset_s=0.0, duration_s=10.0)

    assert [w["word"] for w in result.segments[0]["words"]] == [" Hello."]
    assert "words" not in result.segments[1]
    assert result.segments[1]["text"] == " Goodbye."


def test_an_answer_without_words_leaves_every_segment_to_the_aligner():
    payload = {
        "language": "en",
        "text": "Hello.",
        "segments": [{"start": 0.0, "end": 1.0, "text": " Hello."}],
    }

    result = map_window(payload, offset_s=5.0, duration_s=10.0)

    assert result.words_from_endpoint is False
    assert result.segments == [{"start": 5.0, "end": 6.0, "text": " Hello."}]


def test_words_without_segments_are_split_into_segments_at_pauses():
    payload = {
        "language": "en",
        "text": "Good morning. Shall we start?",
        "words": [
            {"word": "Good", "start": 0.0, "end": 0.3},
            {"word": "morning", "start": 0.4, "end": 0.8},
            {"word": "Shall", "start": 3.0, "end": 3.2},
            {"word": "we", "start": 3.3, "end": 3.4},
            {"word": "start", "start": 3.5, "end": 3.9},
        ],
    }

    result = map_window(payload, offset_s=10.0, duration_s=10.0)

    assert [s["text"] for s in result.segments] == ["Good morning.", " Shall we start?"]
    assert [(s["start"], s["end"]) for s in result.segments] == [
        (10.0, 10.8),
        (13.0, 13.9),
    ]


def test_times_past_the_window_are_clamped_to_it():
    payload = _openai(
        [{"start": 0.0, "end": 12.0, "text": " Over."}],
        [{"word": "Over", "start": 0.5, "end": 11.0}],
    )

    result = map_window(payload, offset_s=0.0, duration_s=10.0)

    (segment,) = result.segments
    assert segment["end"] == 10.0
    assert segment["words"][0]["end"] == 10.0


def test_an_empty_answer_is_no_speech():
    result = map_window(
        {"text": "", "segments": [], "words": []}, offset_s=0.0, duration_s=1.0
    )

    assert (result.text, result.segments) == ("", [])


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"text": "Hello there."}, "no timestamps"),
        ([], "not a JSON object"),
        ({"segments": "nope"}, "not a list"),
        ({"segments": [{"text": " Hi.", "start": None, "end": 1}]}, "no timestamps"),
        (
            {"text": "Hi there.", "words": [{"word": "Bye", "start": 0, "end": 1}]},
            "do not match",
        ),
    ],
)
def test_an_unusable_answer_is_refused_with_its_reason(payload, reason):
    with pytest.raises(EndpointResponseError, match=reason):
        map_window(payload, offset_s=0.0, duration_s=10.0)


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("english", "en"),
        ("English", "en"),
        ("en", "en"),
        ("french", "fr"),
        ("klingon", None),
        ("", None),
        (None, None),
    ],
)
def test_the_language_is_read_as_a_code(value, code):
    assert language_code(value) == code
