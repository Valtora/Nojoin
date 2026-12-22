from __future__ import annotations

import json

from backend.utils.speaker_name_suggestions import (
    parse_speaker_inference_response,
)


def test_parsed_signals_keep_only_strings() -> None:
    response = json.dumps(
        {
            "suggestions": [
                {
                    "diarization_label": "SPEAKER_00",
                    "suggested_name": "Alice Example",
                    "confidence": 0.9,
                    "evidence_spans": [
                        {
                            "quote": "Hi, I'm Alice Example.",
                            "reason": "Self introduction.",
                        }
                    ],
                    "signals": [
                        "self_introduction",
                        {"text": "attendee_match"},
                        3,
                        None,
                        "  ",
                        "self_introduction",
                    ],
                }
            ]
        }
    )

    result = parse_speaker_inference_response(response)

    assert result.suggestions[0].signals == ("self_introduction",)
