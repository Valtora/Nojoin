from __future__ import annotations

from backend.utils.capture_markers import capture_marker
from backend.utils.chat_prompt import (
    CAPTURE_LINES,
    TranscriptExcerpts,
    anthropic_cached_system,
    build_chat_context,
    build_chat_messages,
    build_chat_prompt,
)

NOTES = "# Notes\n- decided X"
TRANSCRIPT = "[00:01] Speaker A: hello\n[00:05] Speaker B: hi"
QUESTION = "What did Speaker A decide?"


def test_build_chat_prompt_is_context_plus_question_suffix() -> None:
    prompt = build_chat_prompt(QUESTION, NOTES, TRANSCRIPT)
    assert (
        prompt
        == build_chat_context(NOTES, TRANSCRIPT) + f"\nUser Question: {QUESTION}\n"
    )
    context = build_chat_context(NOTES, TRANSCRIPT)
    assert NOTES in context and TRANSCRIPT in context
    assert QUESTION not in context


def test_chat_context_states_a_missing_transcript_instead_of_quoting_one() -> None:
    context = build_chat_context(NOTES, None)

    assert "# Full Diarized Transcript:" not in context
    assert "transcript," not in context.split("\n# CRITICAL INSTRUCTION")[0]
    assert context.endswith(
        "# Transcript:\nThis meeting has no transcript. If a question needs one, "
        "say that the transcript is not available.\n"
    )
    assert build_chat_context(NOTES, TRANSCRIPT).endswith(
        f"# Full Diarized Transcript:\n{TRANSCRIPT}\n"
    )


def test_excerpts_are_labelled_as_excerpts_and_never_as_the_full_transcript() -> None:
    excerpts = TranscriptExcerpts(
        ranges=((1.0, 5.0),), text=f"[...]\n{TRANSCRIPT}\n[...]"
    )
    context = build_chat_context(NOTES, excerpts)

    assert "# Full Diarized Transcript:" not in context
    assert "excerpts from the diarized transcript" in context
    assert "# Transcript Excerpts:\nThis meeting is too long" in context
    assert context.endswith(f"[...]\n{TRANSCRIPT}\n[...]\n")


def test_no_excerpts_tells_the_model_to_answer_from_the_notes() -> None:
    context = build_chat_context(NOTES, TranscriptExcerpts(ranges=()))

    assert "# Transcript Excerpts:" not in context
    assert "no passages of it could be selected" in context
    assert "Answer from the meeting notes above" in context


def test_only_a_chat_that_can_change_the_notes_sees_where_captures_are() -> None:
    marker = capture_marker("00000000-0000-4000-8000-000000000001")
    notes = f"# Notes\n\n{marker}\n\n- decided X"
    plain = "# Notes\n\n- decided X"

    editing = build_chat_context(notes, TRANSCRIPT, notes_tool=True)

    assert notes in editing and CAPTURE_LINES in editing
    # One shown as code is written back as code, which no longer shows the image.
    assert "`" not in CAPTURE_LINES
    assert build_chat_context(notes, TRANSCRIPT) == build_chat_context(
        plain, TRANSCRIPT
    )
    for notes_tool in (False, True):
        context = build_chat_context(plain, TRANSCRIPT, notes_tool=notes_tool)
        assert "capture" not in context.lower()


def test_build_chat_messages_maps_history_roles_and_puts_question_last() -> None:
    history = [
        {"role": "user", "parts": [{"text": "earlier Q"}]},
        {"role": "model", "parts": [{"text": "earlier A"}]},
    ]
    messages = build_chat_messages(QUESTION, history)
    assert messages[0] == {"role": "user", "content": "earlier Q"}
    # Gemini-style 'model' role is normalised to 'assistant'.
    assert messages[1] == {"role": "assistant", "content": "earlier A"}
    # The volatile question is always sent last...
    assert messages[-1] == {"role": "user", "content": f"\nUser Question: {QUESTION}\n"}
    # ...and the stable context is NOT in the messages array (it goes to system).
    assert all(NOTES not in message["content"] for message in messages)


def test_build_chat_messages_without_history_is_just_the_question() -> None:
    messages = build_chat_messages(QUESTION)
    assert messages == [{"role": "user", "content": f"\nUser Question: {QUESTION}\n"}]


def test_anthropic_cached_system_marks_the_stable_prefix() -> None:
    context = build_chat_context(NOTES, TRANSCRIPT)
    system = anthropic_cached_system(context)
    assert system == [
        {"type": "text", "text": context, "cache_control": {"type": "ephemeral"}}
    ]
    # The question is never part of the cached system prefix.
    assert QUESTION not in system[0]["text"]
