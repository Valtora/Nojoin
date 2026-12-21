"""Glossary suggestions from a meeting (#795): the prompt, the answer, the lines.

The model's answer is untrusted, so what becomes a suggestion is decided here:
terms of the four kinds asked for, never a person, never a term either glossary
already defines, in the glossary's own ``Term: meaning`` form. A meeting the
model refuses whole is asked in parts.
"""

from __future__ import annotations

import json

import pytest

from backend.utils.context_window import ContextWindowExceededError
from backend.utils.glossary_suggestions import (
    _LINE_BREAK,
    PROMPT_OPENING,
    GlossaryAnswerError,
    GlossaryLineError,
    append_lines,
    ask_for_suggestions,
    build_prompt,
    checked_line,
    entry_key,
    glossary_keys,
    name_keys,
    participant_names,
    read_suggestions,
)
from backend.utils.long_meeting_notes import PartsBudget

SLO = {"term": "SLO", "kind": "acronym", "meaning": "service level objective"}


def _read(*items, exclude=frozenset(), names=frozenset(), limit=20):
    return read_suggestions(
        [json.dumps(list(items))], exclude=set(exclude), names=set(names), limit=limit
    )


def test_suggestions_become_glossary_lines_keyed_on_the_correct_spelling() -> None:
    suggestions = _read(
        {"term": "ARR", "kind": "acronym", "meaning": "annual recurring revenue"},
        {
            "term": "Kubernetes",
            "kind": "product",
            "meaning": "container platform",
            "heard_as": "cubanetties",
        },
        {"term": "Larkspur", "kind": "Project", "heard_as": 'lark "spur"'},
    )

    assert [(item.kind, item.line) for item in suggestions] == [
        ("acronym", "ARR: annual recurring revenue"),
        ("product", 'Kubernetes: container platform; heard as "cubanetties"'),
        ("project", "Larkspur: heard as \"lark 'spur'\""),
    ]
    assert [entry_key(item.line) for item in suggestions] == [
        "arr",
        "kubernetes",
        "larkspur",
    ]


def test_people_and_anything_but_the_four_kinds_are_never_suggested() -> None:
    names = name_keys(["Alice Example", "SPEAKER_01", "bob@example.com", "Bob Sample"])

    suggestions = _read(
        {"term": "Alice Example", "kind": "jargon", "meaning": "the lead"},
        {"term": "alice", "kind": "project", "meaning": "a first name"},
        {"term": "Sample", "kind": "product", "meaning": "a surname"},
        {"term": "Carol", "kind": "person", "meaning": "someone mentioned"},
        {"term": "Example Ltd", "kind": "organisation", "meaning": "a company"},
        SLO,
        names=names,
    )

    assert [item.term for item in suggestions] == ["SLO"]
    assert "speaker_01" not in names and "bob@example.com" not in names


@pytest.mark.parametrize(
    "item",
    [
        {"term": "Ratio: x", "kind": "jargon", "meaning": "a colon in the term"},
        {"term": "A = b", "kind": "jargon", "meaning": "an equals sign"},
        {"term": "T" * 81, "kind": "jargon", "meaning": "too long"},
        {"term": "- Bullet", "kind": "jargon", "meaning": "a list marker"},
        {"term": "Bare", "kind": "jargon"},
        {"term": "Same", "kind": "product", "heard_as": "same"},
        {"term": "Bell\x07", "kind": "jargon", "meaning": "a control character"},
        {"term": "Line\u2028break", "kind": "jargon", "meaning": "a line separator"},
        {"term": "Paragraph", "kind": "jargon", "meaning": "a break\u2029inside"},
        {"term": "Next", "kind": "jargon", "meaning": "a C1 next line\x85here"},
        {"term": "Tab", "kind": "jargon", "heard_as": "vertical\x0btab"},
        {"term": "Feed\x0c", "kind": "jargon", "meaning": "a form feed"},
        3,
        None,
        ["a", "list"],
    ],
)
def test_an_item_that_is_not_a_plain_glossary_term_is_dropped(item) -> None:
    assert _read(item, SLO) == _read(SLO)


def test_terms_either_glossary_defines_and_repeats_are_dropped_before_the_cap() -> None:
    exclude = glossary_keys(
        'API = application interface\nKubernetes, heard as "cubanetties"',
        "- Grafana: dashboards",
    )

    suggestions = _read(
        {"term": "api", "kind": "acronym", "meaning": "again"},
        {"term": "KUBERNETES", "kind": "product", "meaning": "again"},
        {"term": "grafana", "kind": "product", "meaning": "again"},
        {"term": "New", "kind": "jargon", "meaning": "kept"},
        {"term": "NEW", "kind": "jargon", "meaning": "a repeat"},
        {"term": "Last", "kind": "jargon", "meaning": "kept"},
        {"term": "Over", "kind": "jargon", "meaning": "past the cap"},
        exclude=exclude,
        limit=2,
    )

    assert [item.line for item in suggestions] == ["New: kept", "Last: kept"]


@pytest.mark.parametrize(
    "answer",
    [
        "```json\n" + json.dumps([SLO]) + "\n```",
        "Here you go:\n" + json.dumps([SLO]) + "\nLet me know.",
        json.dumps({"suggestions": [SLO]}),
        # A NUL, raw or escaped, is dropped rather than the entry.
        json.dumps([SLO]).replace("SLO", "SL\x00O", 1),
        json.dumps([SLO]).replace("SLO", "SL\\u0000O", 1),
    ],
)
def test_the_list_is_read_inside_a_fence_prose_or_an_object(answer: str) -> None:
    (suggestion,) = read_suggestions([answer], exclude=set(), names=set(), limit=20)

    assert suggestion.line == "SLO: service level objective"


@pytest.mark.parametrize("answer", ["not JSON", '{"terms": "none"}', "null", "] ["])
def test_an_answer_without_a_list_is_refused(answer: str) -> None:
    with pytest.raises(GlossaryAnswerError, match="did not answer with a list"):
        read_suggestions([answer], exclude=set(), names=set(), limit=20)


def test_the_prompt_carries_the_glossary_title_and_people_as_data() -> None:
    prompt = build_prompt(
        "[00:00 - 00:04] Alice Example: The SLO slipped.",
        limit=20,
        title="Weekly sync",
        participants=participant_names(
            ["Alice Example", "SPEAKER_00", "alice example"]
        ),
        shared_glossary="ARR: annual recurring revenue",
        output_language_instruction=None,
    )

    assert prompt.startswith(PROMPT_OPENING)
    assert "Never a person's name" in prompt
    assert "at most 20 objects" in prompt
    assert "# Shared Glossary\nARR: annual recurring revenue" in prompt
    assert "# Participants\nAlice Example\n\n" in prompt
    assert "# Meeting Title\nWeekly sync" in prompt
    assert prompt.endswith(
        "# Transcript\n[00:00 - 00:04] Alice Example: The SLO slipped."
    )


def test_a_meeting_refused_whole_is_asked_in_parts_and_read_in_order() -> None:
    transcript = "\n".join(
        f"[00:{index:02d} - 00:{index:02d}] Alice Example: We used Term{index} today."
        for index in range(60)
    )
    prompts: list[str] = []

    def prompt(text: str, limit: int, part: str | None) -> str:
        return f"limit {limit}, {part or 'whole'}\n{text}"

    def complete(text: str) -> str:
        prompts.append(text)
        if len(text) > 1200:
            raise ContextWindowExceededError("refused", prompt_tokens=900, window=1200)
        terms = [line.split("used ")[1].split(" ")[0] for line in text.splitlines()[1:]]
        return json.dumps(
            [{"term": term, "kind": "jargon", "meaning": "a term"} for term in terms]
        )

    answers = ask_for_suggestions(
        transcript,
        prompt,
        complete,
        lambda overflow, refused: PartsBudget(window=1200, tokens_per_byte=1.0),
    )

    assert prompts[0].startswith("limit 20, whole")
    parts = prompts[1:]
    assert len(parts) == len(answers) >= 3
    assert all(f"of {len(parts)}" in each.splitlines()[0] for each in parts)
    suggestions = read_suggestions(answers, exclude=set(), names=set(), limit=20)
    assert [item.term for item in suggestions[:3]] == ["Term0", "Term1", "Term2"]


def test_a_backend_with_no_window_to_measure_raises_the_refusal() -> None:
    refusal = ContextWindowExceededError("refused")

    def complete(_text: str) -> str:
        raise refusal

    def no_budget(overflow, _refused):
        raise overflow

    with pytest.raises(ContextWindowExceededError) as raised:
        ask_for_suggestions("[00:00] A: B", lambda t, n, p: t, complete, no_budget)
    assert raised.value is refusal


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("no separator here", "Write the entry as Term: meaning."),
        ("Term:", "Write the entry as Term: meaning."),
        ("Term: one\nTwo: three", "Keep each glossary entry on one line."),
        ("Term: one\u2028Two: three", "Keep each glossary entry on one line."),
        ("Term: one\u2029Two: three", "Keep each glossary entry on one line."),
        ("Term: one\x85Two: three", "Keep each glossary entry on one line."),
        ("Term: one\x0bTwo: three", "Keep each glossary entry on one line."),
        ("Term: one\x0cTwo: three", "Keep each glossary entry on one line."),
        ("Bell\x07: ring", "cannot contain control characters"),
        ("T" * 81 + ": meaning", "Keep the term to 80 characters."),
        ("Term: " + "m" * 500, "500 characters"),
    ],
)
def test_a_line_that_is_not_a_glossary_entry_is_refused(line: str, message) -> None:
    with pytest.raises(GlossaryLineError, match=message):
        checked_line(line)


def test_every_line_break_a_glossary_splits_at_is_refused() -> None:
    """The glossary is read with str.splitlines, so an entry holds none of its breaks."""
    characters = [chr(code) for code in range(0x110000)]
    breaks = {char for char in characters if len(f"a{char}b".splitlines()) > 1}

    assert {char for char in characters if _LINE_BREAK.search(char)} == breaks


def test_adding_keeps_a_persons_own_definition_and_appends_the_rest() -> None:
    result = append_lines(
        "ARR: our own definition\n",
        ["arr: another", "SLO: service level objective", "slo: a repeat"],
    )

    assert result.glossary == "ARR: our own definition\nSLO: service level objective"
    assert result.added == ["SLO: service level objective"]
    assert result.already == ["arr: another", "slo: a repeat"]


def test_adding_past_the_glossary_limit_changes_nothing() -> None:
    with pytest.raises(GlossaryLineError, match="8,000-character limit"):
        append_lines("A: " + "x" * 7990, ["SLO: service level objective"])
