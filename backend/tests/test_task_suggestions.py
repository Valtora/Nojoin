"""Task suggestions from a meeting (#1336): the prompt, the answer, the task.

The model's answer is untrusted, and its text becomes task titles and bodies,
so what becomes a suggestion is decided here: a plain, bounded, single-line
title, a named person or nobody, and a deadline only when it is a real date
the meeting could have set. A meeting the model refuses whole is asked in
parts, as for glossary suggestions.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from backend.utils.context_window import ContextWindowExceededError
from backend.utils.long_meeting_notes import PartsBudget
from backend.utils.task_suggestions import (
    MAX_TITLE_LENGTH,
    PROMPT_OPENING,
    TaskAnswerError,
    TaskFieldError,
    TaskSuggestion,
    ask_for_suggestions,
    build_prompt,
    checked_body,
    checked_title,
    default_body,
    item_key,
    read_deadline,
    read_suggestions,
)

# A Monday.
HELD_ON = date(2026, 12, 21)


def _read(*items, limit=40):
    return read_suggestions(
        [json.dumps(list(items))], meeting_date=HELD_ON, limit=limit
    )


def test_each_action_keeps_its_person_its_deadline_and_the_meetings_words() -> None:
    suggestions = _read(
        {
            "title": "Send the revised budget to finance",
            "assignee": "Alice Example",
            "due": "2026-12-25",
            "due_text": "by Friday",
            "detail": "Include the hiring figures.",
        },
        {"title": "Book a room", "assignee": None, "due": None},
        # The names a model may give the fields, and its words for nobody.
        {
            "task": "1. Chase the minutes",
            "owner": "Unassigned",
            "deadline": "2027-01-04",
        },
    )

    assert [item.as_dict() for item in suggestions] == [
        {
            "key": "send the revised budget to finance",
            "title": "Send the revised budget to finance",
            "detail": "Include the hiring figures.",
            "assignee": "Alice Example",
            "due": "2026-12-25",
            "due_text": "by Friday",
        },
        {
            "key": "book a room",
            "title": "Book a room",
            "detail": None,
            "assignee": None,
            "due": None,
            "due_text": None,
        },
        {
            "key": "chase the minutes",
            "title": "Chase the minutes",
            "detail": None,
            "assignee": None,
            "due": "2027-01-04",
            "due_text": None,
        },
    ]
    assert suggestions[0].body == (
        "Include the hiring figures.\n\nAssigned to Alice Example in the meeting."
    )
    assert suggestions[1].body == "Not assigned to anyone in the meeting."


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("2026-12-25", date(2026, 12, 25)),
        ("2026-12-21", HELD_ON),
        ("2026-12-25T17:00:00", date(2026, 12, 25)),
        ("2026-12-25T17:00:00Z", date(2026, 12, 25)),
        # Before the meeting: a model that ignored the meeting's date.
        ("2024-03-01", None),
        ("2026-12-20", None),
        # More than three years after it.
        ("2030-01-01", None),
        ("Friday", None),
        ("25/12/2026", None),
        ("2026-02-30", None),
        ("2026-12-25\n2026-12-26", None),
        ("", None),
        (20261225, None),
        (None, None),
    ],
)
def test_a_deadline_is_kept_only_as_a_date_the_meeting_could_have_set(
    given, kept
) -> None:
    assert read_deadline(given, HELD_ON) == kept


def test_an_item_with_a_line_break_or_control_character_in_its_title_is_dropped() -> (
    None
):
    breaks = ["\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028"]
    items = [{"title": f"Send{char}the agenda"} for char in breaks]
    items.append({"title": "Send the\x07 agenda"})
    items.append({"title": "Book a room", "assignee": "Alice\u2029Example"})

    suggestions = _read(*items)

    assert [(item.title, item.assignee) for item in suggestions] == [
        ("Book a room", None)
    ]


def test_every_field_is_bounded() -> None:
    long_title = " ".join(["word"] * 80)
    (suggestion,) = _read(
        {
            "title": long_title,
            "assignee": "A" * 81,
            "due_text": "x" * 81,
            "detail": " ".join(["context"] * 80),
        }
    )

    assert len(suggestion.title) <= MAX_TITLE_LENGTH
    assert suggestion.title.startswith("word word") and not suggestion.title.endswith(
        " "
    )
    assert suggestion.assignee is None
    assert suggestion.due_text is None
    assert suggestion.detail is not None and len(suggestion.detail) <= 300


def test_the_same_action_is_listed_once_and_the_list_stops_at_its_limit() -> None:
    suggestions = _read(
        {"title": "Send the agenda."},
        {"title": "send  the AGENDA"},
        {"title": "Book a room"},
        {"title": "Chase the minutes"},
        limit=2,
    )

    assert [item.title for item in suggestions] == ["Send the agenda.", "Book a room"]
    assert (
        item_key("Send the agenda.")
        == item_key("send  the AGENDA")
        == "send the agenda"
    )


def test_an_answer_with_no_list_is_refused_but_an_empty_one_is_read() -> None:
    with pytest.raises(TaskAnswerError):
        read_suggestions(["I found no tasks."], meeting_date=HELD_ON, limit=40)
    assert read_suggestions(["[]"], meeting_date=HELD_ON, limit=40) == []
    fenced = '```json\n{"tasks": [{"title": "Book a room"}]}\n```'
    assert [
        item.title
        for item in read_suggestions([fenced], meeting_date=HELD_ON, limit=40)
    ] == ["Book a room"]


def test_a_stored_item_reads_back_and_one_this_version_cannot_read_is_skipped() -> None:
    (suggestion,) = _read({"title": "Book a room", "due": "2026-12-23"})

    assert TaskSuggestion.from_stored(suggestion.as_dict()) == suggestion
    assert TaskSuggestion.from_stored({"title": ""}) is None
    assert TaskSuggestion.from_stored({"key": "x"}) is None


def test_the_prompt_gives_the_meetings_date_and_people_and_nothing_else() -> None:
    prompt = build_prompt(
        "[00:01 - 00:05] Alice Example: I will send the budget by Friday.",
        limit=40,
        title="Weekly sync",
        meeting_date=HELD_ON,
        participants=["Alice Example", "Bob Example"],
        output_language_instruction=None,
    )

    assert prompt.startswith(PROMPT_OPENING)
    assert "# Meeting Date\nMonday 21 December 2026 (2026-12-21)" in prompt
    assert "# Participants\nAlice Example\nBob Example" in prompt
    assert "# Meeting Title\nWeekly sync" in prompt
    assert "at most 40 objects" in prompt
    assert prompt.rstrip().endswith("I will send the budget by Friday.")


def test_a_meeting_the_model_refuses_whole_is_asked_in_parts() -> None:
    transcript = "\n".join(
        f"[00:{index:02d} - 00:{index:02d}] Alice Example: Item {index} " + "x" * 200
        for index in range(40)
    )
    prompts: list[str] = []

    def prompt(text, limit, part):
        return f"limit {limit}, {part or 'whole'}\n{text}"

    def complete(text: str) -> str:
        prompts.append(text)
        if len(text) > 1500:
            raise ContextWindowExceededError("refused")
        return json.dumps([{"title": f"Task {len(prompts)}"}])

    answers = ask_for_suggestions(
        transcript,
        prompt,
        complete,
        lambda overflow, refused: PartsBudget(window=1200, tokens_per_byte=1.0),
    )

    assert prompts[0].startswith("limit 40, whole")
    parts = prompts[1:]
    assert len(parts) == len(answers) >= 3
    assert all(f"of {len(parts)}" in each.splitlines()[0] for each in parts)
    # Each part is asked for at least ten, not an even share of forty.
    assert all(each.startswith("limit 1") for each in parts)
    read = read_suggestions(answers, meeting_date=HELD_ON, limit=40)
    assert len(read) == len(parts)


@pytest.mark.parametrize(
    ("title", "error"),
    [
        ("Send\nthe agenda", "Keep the task's title on one line."),
        ("Send\u2028the agenda", "Keep the task's title on one line."),
        ("   ", "Give the task a title."),
        ("Send \x07the agenda", "A task's title cannot contain control characters."),
        ("x" * (MAX_TITLE_LENGTH + 1), "Keep the task's title to 200 characters."),
    ],
)
def test_an_edited_title_must_be_one_bounded_line(title: str, error: str) -> None:
    with pytest.raises(TaskFieldError) as raised:
        checked_title(title)
    assert str(raised.value) == error


def test_an_edited_body_keeps_its_lines_and_refuses_control_characters() -> None:
    assert checked_body("  First line\r\nSecond\tline  ") == "First line\nSecond\tline"
    assert checked_body("   ") is None
    assert checked_body(None) is None
    with pytest.raises(TaskFieldError):
        checked_body("Bell \x07")
    with pytest.raises(TaskFieldError):
        checked_body("x" * 2001)


def test_the_body_says_whom_the_meeting_gave_the_task_to() -> None:
    assert (
        default_body(None, "Alice Example")
        == "Assigned to Alice Example in the meeting."
    )
    assert default_body("Context.", None) == (
        "Context.\n\nNot assigned to anyone in the meeting."
    )
