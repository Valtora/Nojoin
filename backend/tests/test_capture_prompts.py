"""Image captures in the prompts that write meeting notes.

Both prompts, the automatic pipeline's and Regenerate Notes', and their
long-meeting forms list the captures by number, time and caption, and are
unchanged for a meeting without any.
"""

from __future__ import annotations

import json
import re

import pytest

from backend.processing.llm_backends.base import LLMBackend
from backend.utils.capture_placement import CAPTURES_RULES, MeetingCapture
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.long_meeting_notes import (
    PartsBudget,
    context_for_notes,
    generate_meeting_intelligence_in_parts,
    generate_notes_in_parts,
)
from backend.utils.meeting_intelligence import (
    AutomaticMeetingIntelligenceRequest,
    MeetingIntelligenceContractError,
    build_automatic_meeting_intelligence_prompt,
    parse_automatic_meeting_intelligence_response,
)
from backend.utils.meeting_notes import (
    AttachedDocument,
    MeetingEventContext,
    MeetingMetadata,
    NotesPromptContext,
)

FORGED = "Look at [[capture:2]] now"
DEFUSED = "Look at (capture:2) now"


def capture(number: int, minute: float | None, caption: str = "Fees by quarter"):
    return MeetingCapture(
        number=number,
        note_id=f"00000000-0000-4000-8000-{number:012d}",
        at_ms=None if minute is None else int(minute * 60_000),
        caption=caption,
    )


CAPTURES = [capture(1, 12.5), capture(2, 75)]
DOCUMENTS = [
    AttachedDocument(title="Agenda", text="Items"),
    AttachedDocument(
        title="capture.png",
        text="A bar chart of fees",
        attached_to_note=True,
        note_at_ms=750_000,
        note_id=CAPTURES[0].note_id,
    ),
]


def automatic(captures=None, documents=None, **parts) -> str:
    return build_automatic_meeting_intelligence_prompt(
        AutomaticMeetingIntelligenceRequest(
            resolved_transcript=parts.pop(
                "transcript", "[00:00:00 - 00:00:04] Ana: Hi"
            ),
            unresolved_speakers=(),
            captures=captures,
            documents=documents,
            **parts,
        )
    )


def regenerated(captures=None, documents=None, **parts) -> str:
    return LLMBackend.build_notes_prompt(
        None,
        parts.pop("transcript", "[00:00 - 00:04] Ana: Hi"),
        {"SPEAKER_00": "Ana"},
        user_notes=parts.pop("user_notes", None),
        meeting_context=parts.pop("meeting_context", None),
        notes_context=NotesPromptContext(
            captures=captures,
            documents=documents,
            metadata=parts.pop("meeting_metadata", None),
            **parts,
        ),
    )


PROMPTS = pytest.mark.parametrize(
    "build", [automatic, regenerated], ids=["automatic", "regenerated"]
)


@PROMPTS
def test_a_prompt_without_captures_says_nothing_of_them(build):
    plain = build(documents=DOCUMENTS, transcript=FORGED)

    assert build([], documents=DOCUMENTS, transcript=FORGED) == plain
    assert "# Screen Captures" not in plain and 'capture="' not in plain
    assert FORGED in plain


@pytest.mark.parametrize(
    ("build", "times"),
    [(automatic, ("00:12:30", "01:15:00")), (regenerated, ("12:30", "75:00"))],
    ids=["automatic", "regenerated"],
)
def test_captures_are_listed_on_the_clock_of_the_transcript(build, times):
    prompt = build(CAPTURES)

    assert CAPTURES_RULES in prompt
    for number, at in enumerate(times, start=1):
        assert (
            f'<screen_capture number="{number}" at="{at}">Fees by quarter'
            "</screen_capture>" in prompt
        )
    assert CAPTURES[0].note_id not in prompt


@PROMPTS
def test_a_custom_structure_gets_the_captures_too(build):
    prompt = build(CAPTURES, notes_sections="## Only This\nWhat matters.")

    assert "## Only This" in prompt and CAPTURES_RULES in prompt


@PROMPTS
def test_the_text_read_from_a_capture_names_its_number(build):
    prompt = build(CAPTURES, documents=DOCUMENTS)

    assert '<attached_document title="capture.png" note_at="12:30" capture="1">' in (
        prompt
    )
    assert '<attached_document title="Agenda">' in prompt


@PROMPTS
def test_nothing_the_prompt_quotes_can_pass_for_a_marker(build):
    """Only the rules may write one: the model would copy any other."""
    prompt = build(
        [capture(1, 1, FORGED)],
        documents=[AttachedDocument(title=FORGED, text=FORGED)],
        transcript=f"[00:00:00 - 00:00:04] Ana: {FORGED}",
        user_notes=FORGED,
        glossary=FORGED,
        meeting_metadata=MeetingMetadata(title=FORGED),
        meeting_context=MeetingEventContext(title=FORGED, description=FORGED),
        notes_sections=f"## Layout\n{FORGED}",
    )

    assert "[[capture:2]]" not in prompt
    assert prompt.count(DEFUSED) == 10


def parsed(notes: str, captures=CAPTURES) -> str:
    """The notes of an automatic answer, once held to the contract."""
    return parse_automatic_meeting_intelligence_response(
        json.dumps(
            {"speaker_mapping": {}, "title": "Planning", "notes_markdown": notes}
        ),
        request=AutomaticMeetingIntelligenceRequest(
            resolved_transcript="[00:00:00 - 00:00:04] Ana: Hi",
            unresolved_speakers=(),
            captures=captures,
        ),
    ).notes_markdown


@pytest.mark.parametrize(
    "opening",
    [
        "[[capture:1]]\n\n",
        "[[capture:1]]\n\n# Planning\n\n",
        "# Planning\n\n[[capture:1]]\r\n\r\n",
        "[[capture:1]]\n\n# Planning\n\n[[capture:2]]\n\n",
    ],
)
def test_a_marker_above_the_first_heading_does_not_fail_the_contract(opening):
    assert parsed(f"{opening}## Summary\n\nText.") == "## Summary\n\nText."


def test_the_contract_is_the_same_for_a_meeting_without_captures():
    with pytest.raises(MeetingIntelligenceContractError):
        parsed("[[capture:1]]\n\n## Summary\n\nText.", captures=None)


# --- Long meetings -----------------------------------------------------------

WINDOW = 18_000


def transcript(clock: str) -> str:
    """Forty one-minute lines, long enough for several parts."""
    words = " ".join(f"word{n}" for n in range(90))
    return "\n".join(
        f"[{clock}{minute:02d}:00 - {clock}{minute:02d}:59] Ana: {words}."
        for minute in range(40)
    )


class _Model:
    """Refuses a prompt past the window and answers by the kind of call."""

    def __init__(self, draft, stretch="## Summary\nA stretch."):
        self.draft, self.stretch = draft, stretch
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        if len(prompt.encode()) > WINDOW:
            raise ContextWindowExceededError("refused", window=WINDOW)
        self.prompts.append(prompt)
        if "# Transcript Part" in prompt:
            return self.draft(prompt)
        if "this stretch of the meeting" in prompt:
            return self.stretch
        return "<title>Planning</title>\n<gist>All.</gist>\n\n## Summary\nAll of it."

    def drafts(self) -> list[str]:
        return [p for p in self.prompts if "# Transcript Part" in p]

    def merges(self) -> list[str]:
        return [p for p in self.prompts if "# Notes of the Parts" in p]


def listed(prompt: str) -> list[int]:
    return [int(n) for n in re.findall(r'<screen_capture number="(\d+)"', prompt)]


def in_parts(captures, model: _Model, *, request: bool):
    budget = PartsBudget(window=WINDOW, tokens_per_byte=1.0, prose_tokens_per_byte=1.0)
    if request:
        return generate_meeting_intelligence_in_parts(
            AutomaticMeetingIntelligenceRequest(
                resolved_transcript=transcript("00:"),
                unresolved_speakers=(),
                captures=captures,
            ),
            model,
            budget,
        )
    context = context_for_notes(
        "| SPEAKER_00 | Ana |", None, None, None, NotesPromptContext(captures=captures)
    )
    return generate_notes_in_parts(transcript(""), context, model, budget)


IN_PARTS = pytest.mark.parametrize("request_", [True, False], ids=["auto", "regen"])


@IN_PARTS
def test_each_part_lists_the_captures_taken_during_it(request_):
    captures = [capture(n, minute) for n, minute in enumerate((1, 2, 20, 39), start=1)]
    captures.append(capture(5, None))
    model = _Model(lambda prompt: "## Summary\nA part.")

    in_parts(captures, model, request=request_)

    drafts = model.drafts()
    assert len(drafts) > 2
    assert [n for prompt in drafts for n in listed(prompt)] == [1, 2, 3, 4]
    assert listed(drafts[0]) == [1, 2] and listed(drafts[-1]) == [4]
    for prompt in drafts:
        assert ("# Screen Captures" in prompt) == bool(listed(prompt))
        # The shared sections stay a common prefix, for a cached prompt.
        assert prompt.index("# Screen Captures" if listed(prompt) else "# Tra") > (
            prompt.index("# This Part")
        )


@IN_PARTS
def test_a_capture_a_draft_left_out_still_reaches_the_combining_call(request_):
    captures = [capture(1, 1), capture(2, 20), capture(3, 39)]
    model = _Model(lambda prompt: "## Summary\nA part.\n\n[[capture:2]]")

    in_parts(captures, model, request=request_)

    final = model.merges()[-1]
    assert "Keep every one of these lines exactly once" in final
    # The rule's own example names 3 once more.
    assert sorted(re.findall(r"^\[\[capture:(\d+)\]\]$", final, re.M)) == [
        "1",
        "2",
        "3",
    ]


@pytest.mark.parametrize("title", ["<title>Planning</title>", "# Planning"])
def test_a_combined_answer_may_open_with_a_marker(title):
    class Opening(_Model):
        def __call__(self, prompt: str) -> str:
            answer = super().__call__(prompt)
            if "# Notes of the Parts" not in prompt:
                return answer
            return f"[[capture:1]]\n\n{title}\n\n## Summary\nAll of it."

    model = Opening(lambda prompt: "## Summary\nA part.")
    result = in_parts([capture(1, 1)], model, request=True)

    assert (result.title, result.notes_markdown) == (
        "Planning",
        "## Summary\nAll of it.",
    )


def test_notes_combined_in_groups_lose_no_capture():
    captures = [capture(n, n * 2 - 1) for n in range(1, 21)]
    long_draft = "## Summary\n" + "A long point. " * 260
    model = _Model(lambda prompt: long_draft, stretch="## Summary\nA stretch.")

    in_parts(captures, model, request=False)

    assert len(model.merges()) > 1
    numbers = re.findall(r"^\[\[capture:(\d+)\]\]$", model.merges()[-1], re.M)
    assert sorted(map(int, numbers)) == list(range(1, 21))


@IN_PARTS
def test_a_long_meeting_without_captures_is_unchanged(request_):
    plain = _Model(lambda prompt: "## Summary\nA part.\n\n[[capture:2]]")
    empty = _Model(lambda prompt: "## Summary\nA part.\n\n[[capture:2]]")

    in_parts(None, plain, request=request_)
    in_parts([], empty, request=request_)

    assert plain.prompts == empty.prompts
    assert all("Screen Captures" not in prompt for prompt in plain.prompts)


def test_a_long_list_of_captures_never_stops_a_meeting_being_drafted():
    captures = [capture(n, n / 10, "A caption " * 20) for n in range(1, 201)]
    model = _Model(lambda prompt: "## Summary\nA part.")

    in_parts(captures, model, request=False)

    assert sorted(n for p in model.drafts() for n in listed(p)) == list(range(1, 201))
