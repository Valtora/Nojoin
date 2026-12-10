"""Structured extraction contracts and opt-in finalisation behaviour."""

import json

import pytest

from backend.processing.llm_backends.base import LLMBackend
from backend.utils.glossary_suggestions import (
    glossary_extraction_spec,
    parse_glossary_suggestions,
)
from backend.utils.long_meeting_notes import (
    PartsBudget,
    context_for_notes,
    generate_notes_in_parts,
)
from backend.utils.meeting_notes import NotesPromptContext


def test_parser_filters_bad_entries_and_deduplicates_by_term() -> None:
    answer = json.dumps(
        [
            "api: duplicate",
            "New: useful",
            "NEW: duplicate",
            "bare word",
            "Empty:",
            3,
            {"term": "bad"},
            "Bad\nterm: invalid",
            "Bad\u2028term: invalid",
            "Bad\u2029term: invalid",
            "Bad\u0085term: invalid",
            "* Bullet: invalid",
            "Kubernetes: duplicate correction",
            "Product: duplicate correction",
            "Grafana: duplicate correction",
            "Last: kept",
            "Over: limit",
        ]
    )
    assert (
        parse_glossary_suggestions(
            answer,
            limit=2,
            excluded='API = application interface\nKubernetes, heard as "cubanetties"\nProduct: a tool, heard as "pro duct"\n- Grafana, HEARD AS "graph anna": a correction',
        )
        == "New: useful\nLast: kept"
    )


@pytest.mark.parametrize(
    "answer",
    [
        '```json\n["SLO: service level objective"]\n```',
        'Here you go:\n["SLO: service level objective"]\nLet me know if you need more.',
        # A model can answer with a NUL, raw or escaped; it is dropped, not the entry.
        '["SL\x00O: service level objective"]',
        '["SL\\u0000O: service level objective"]',
    ],
)
def test_parser_reads_the_array_inside_a_fence_or_commentary(answer: str) -> None:
    assert (
        parse_glossary_suggestions(answer, limit=15) == "SLO: service level objective"
    )


@pytest.mark.parametrize("answer", ["not JSON", '{"terms": "none"}', "null", "] ["])
def test_parser_rejects_an_answer_without_a_list_in_plain_words(answer: str) -> None:
    with pytest.raises(ValueError, match="did not return a list of terms"):
        parse_glossary_suggestions(answer, limit=15)


def test_json_contract_survives_whole_meeting_and_parts_prompts() -> None:
    context = NotesPromptContext(
        glossary="Known: already defined",
        output_spec_override=glossary_extraction_spec(5, "Known: already defined"),
    )
    prompts = [
        LLMBackend.build_notes_prompt(None, "Transcript", {}, notes_context=context)
    ]
    long_context = context_for_notes("", None, None, None, context)

    def complete(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps([f"Term{i}: supported meaning" for i in range(8)])

    answer = generate_notes_in_parts(
        "\n".join(
            f"[00:00 - 00:01] Dana: Term{i} has a supported meaning."
            for i in range(900)
        ),
        long_context,
        complete,
        PartsBudget(window=6000, tokens_per_byte=0.3),
    )
    assert len(prompts) > 3  # Drafts and their combining call both ran.
    assert len(parse_glossary_suggestions(answer, limit=5).splitlines()) == 5
    for prompt in prompts:
        assert "Return only the JSON array" in prompt
        assert "Do not add a glossary section" not in prompt
        assert "Write Markdown" not in prompt
        assert "## Summary" not in prompt
