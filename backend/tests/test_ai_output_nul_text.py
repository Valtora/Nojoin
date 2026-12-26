"""A NUL in a model's answer never reaches a column that cannot store it (#1142).

A model can write U+0000 as a raw character or, in a JSON answer, as the
escape ``\\u0000``. Either reached the notes, the title and gist, speaker names,
Meeting Edge, the AI analysis or a chat answer, and Postgres refused the write.
Each answer is cleaned where Nojoin reads it: the JSON contracts decode with
``json_loads_without_nul``, plain notes and long-meeting answers drop NUL, and
chat drops it from the answer it stores and from the notes its tool saves.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import select

import backend.worker.tasks as tasks_module
from backend.api.v1.endpoints.transcripts import routes_chat
from backend.api.v1.endpoints.transcripts.helpers import ChatRequest
from backend.celery_app import celery_app
from backend.models.chat import ChatMessage
from backend.processing.llm_backends.anthropic import AnthropicLLMBackend
from backend.processing.llm_backends.base import LLMBackend
from backend.processing.llm_backends.openai import OpenAILLMBackend
from backend.tests.test_chat_cli_relay_api import (
    _fake_async,
    _make_session_maker,
    _rag_and_dispatch_stubs,
)
from backend.tests.test_long_meeting_notes import (
    _budget,
    _context,
    _Model,
    _request,
    _TaggedModel,
    _transcript,
)
from backend.tests.test_meeting_analysis_contract import (
    TRANSCRIPT_LINES,
    _decision,
    _sentiment,
)
from backend.tests.test_meeting_analysis_contract import _request as _analysis_request
from backend.tests.test_meeting_chat_task import (
    _chat_rows,
    _engine,
    _FakeBackend,
    _wire,
)
from backend.utils.llm_config import ResolvedLLMConfig
from backend.utils.long_meeting_notes import (
    generate_meeting_intelligence_in_parts,
    generate_notes_in_parts,
)
from backend.utils.meeting_analysis import (
    parse_meeting_analysis_response,
    serialize_meeting_analysis_result,
)
from backend.utils.meeting_brief import parse_meeting_brief_response
from backend.utils.meeting_edge import (
    parse_meeting_edge_response,
    serialize_meeting_edge_result,
)
from backend.utils.meeting_intelligence import (
    parse_automatic_meeting_intelligence_response,
)
from backend.utils.notes_proposal import NOTES_PROPOSED, NOTES_UNFINISHED
from backend.utils.notes_structure_generator import parse_generated_notes_structure
from backend.utils.speaker_name_suggestions import parse_speaker_inference_response


def _strings(value: Any):
    """Every string in ``value``, keys included, at any depth."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _assert_no_nul(value: Any) -> None:
    found = [text for text in _strings(value) if "\x00" in text]
    assert not found, found


def _raw(answer: str) -> str:
    """The answer with each escaped NUL written as the raw character instead."""
    return answer.replace("\\u0000", "\x00")


@pytest.fixture(params=["escaped", "raw"])
def written(request) -> Any:
    """How the model wrote its NULs: as JSON escapes, or as raw characters."""
    return (lambda answer: answer) if request.param == "escaped" else _raw


# --- The JSON contracts -------------------------------------------------------


def test_meeting_notes_title_gist_and_names_are_read_without_nul(written) -> None:
    answer = json.dumps(
        {
            "speaker_mapping": {"SPEAKER_00": "Alice\x00 Example"},
            "title": "Launch\x00 review",
            "notes_markdown": "## Summary\nSPEAKER_00 moved the launch\x00 to May.",
            "gist": "The launch\x00 moves to May.",
        }
    )

    result = parse_automatic_meeting_intelligence_response(written(answer))

    assert (result.title, result.gist) == ("Launch review", "The launch moves to May.")
    assert result.speaker_mapping == {"SPEAKER_00": "Alice Example"}
    assert result.notes_markdown == "## Summary\nSPEAKER_00 moved the launch to May."


def test_the_live_title_and_gist_are_read_without_nul(written) -> None:
    answer = json.dumps({"title": "Launch\x00 review", "gist": "Launch\x00 in May."})

    assert parse_meeting_brief_response(written(answer)) == (
        "Launch review",
        "Launch in May.",
    )


def test_meeting_edge_is_read_without_nul(written) -> None:
    answer = json.dumps(
        {
            "summary": "Budget\x00 review is underway.",
            "rolling_summary": "Travel\x00 is cut by 10%.",
            "questions": ["Who owns\x00 the budget?"],
            "points": ["Flag the finance\x00 deadline."],
            "concepts": [
                {"term": "Run\x00book", "explanation": "The launch\x00 guide."}
            ],
        }
    )

    stored = serialize_meeting_edge_result(parse_meeting_edge_response(written(answer)))

    _assert_no_nul(stored)
    assert stored["summary"] == "Budget review is underway."
    assert stored["questions"] == ["Who owns the budget?"]


def test_a_wrapped_meeting_edge_item_is_read_without_nul() -> None:
    """A wrapped item's repr is read with literal_eval, which turns the escape
    \\x00 into a NUL."""
    answer = json.dumps(
        {"summary": "Budget review.", "questions": ["{'text': 'Ask Bob\\x00 Sample'}"]}
    )

    stored = serialize_meeting_edge_result(parse_meeting_edge_response(answer))

    assert stored["questions"] == ["Ask Bob Sample"]


def test_the_ai_analysis_is_read_without_nul(written) -> None:
    answer = json.dumps(
        {
            "sentiment": [
                {
                    **_sentiment("Alex Johnson", TRANSCRIPT_LINES[0]),
                    "summary": "Backed\x00 the approach.",
                }
            ],
            "decisions": [_decision(decision="Pilot\x00 with two customers.")],
        }
    )

    result = parse_meeting_analysis_response(
        written(answer), request=_analysis_request()
    )

    _assert_no_nul(serialize_meeting_analysis_result(result))
    assert result.decisions[0].decision == "Pilot with two customers."
    assert result.sentiment[0].summary == "Backed the approach."


def test_speaker_suggestions_are_read_without_nul(written) -> None:
    answer = json.dumps(
        {
            "suggestions": [
                {
                    "diarization_label": "SPEAKER_00",
                    "suggested_name": "Alice\x00 Example",
                    "confidence": 0.9,
                    "rationale": "Introduced\x00 herself.",
                    "evidence_spans": [
                        {
                            "quote": "Hi, I'm Alice\x00 Example.",
                            "reason": "Self\x00 introduction.",
                        }
                    ],
                    "signals": ["self_introduction\x00"],
                }
            ]
        }
    )

    result = parse_speaker_inference_response(written(answer))

    suggestion = result.suggestions[0]
    _assert_no_nul(asdict(suggestion))
    assert suggestion.suggested_name == "Alice Example"


def test_a_generated_notes_structure_is_read_without_nul(written) -> None:
    """The user saves it through a request, which would refuse a NUL (#1137)."""
    answer = json.dumps(
        {
            "name": "Interview\x00 notes",
            "description": "Questions\x00 and follow-ups.",
            "sections": "## Questions\x00 Asked\nEvery question put to them.",
        }
    )

    result = parse_generated_notes_structure(written(answer))

    _assert_no_nul(asdict(result))
    assert result.name == "Interview notes"


# --- Plain answers --------------------------------------------------------


def test_regenerated_notes_are_read_without_nul() -> None:
    """Every provider reads its notes answer through parse_notes."""
    notes = LLMBackend.parse_notes("# Meeting Notes\n## Summary\nShip\x00 on Friday.")

    assert notes == "# Meeting Notes\n## Summary\nShip on Friday."


def _with_nul(model):
    return lambda prompt: model(prompt).replace("e", "e\x00")


def test_a_long_meeting_reads_its_parts_as_if_they_held_no_nul() -> None:
    def run(nul: bool):
        model = _TaggedModel(
            [
                {"SPEAKER_01": "Ana"},
                {"SPEAKER_01": "Ana Lima", "SPEAKER_02": "Bo"},
                {"SPEAKER_02": "Cy"},
            ]
        )
        return generate_meeting_intelligence_in_parts(
            _request(_transcript(60)), _with_nul(model) if nul else model, _budget()
        )

    assert run(nul=True) == run(nul=False)


def test_long_meeting_notes_read_their_parts_as_if_they_held_no_nul() -> None:
    def run(nul: bool) -> str:
        model = _Model()
        return generate_notes_in_parts(
            _transcript(60), _context(), _with_nul(model) if nul else model, _budget()
        )

    assert run(nul=True) == run(nul=False)


# --- Chat -------------------------------------------------------------------


class _StreamingBackend:
    def __init__(self, chunks: list[str]) -> None:
        self.chunks = chunks

    def ask_question_streaming(self, **_kwargs):
        yield from self.chunks


def _chat_in_the_api(monkeypatch: pytest.MonkeyPatch, chunks: list[str]) -> list[str]:
    """Chat through the API's own path; returns the assistant turns stored."""

    async def _run() -> list[str]:
        engine, maker = await _make_session_maker()
        config = ResolvedLLMConfig(
            provider="anthropic",
            api_key="test-key",
            model="claude-test",
            api_url=None,
            merged_config={},
        )
        monkeypatch.setattr(
            routes_chat,
            "resolve_llm_config_async",
            lambda *a, **k: _fake_async(config),
        )
        monkeypatch.setattr(celery_app, "send_task", _rag_and_dispatch_stubs([]))
        monkeypatch.setattr(routes_chat, "async_session_maker", maker)
        monkeypatch.setattr(
            "backend.api.v1.endpoints.transcripts.get_llm_backend_with_secondary",
            lambda _config: _StreamingBackend(chunks),
        )
        async with maker() as session:
            response = await routes_chat.chat_with_meeting(
                "p1",
                ChatRequest(message="When is the launch?"),
                db=session,
                current_user=SimpleNamespace(id=1, settings={}),
            )
            frames = [frame async for frame in response.body_iterator]
        assert frames[-1] == "data: [DONE]\n\n"
        async with maker() as session:
            stored = (
                await session.execute(
                    select(ChatMessage.content).where(ChatMessage.role == "assistant")
                )
            ).scalars()
            contents = list(stored)
        await engine.dispose()
        return contents

    return asyncio.run(_run())


def test_a_chat_answer_is_stored_without_nul(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = _chat_in_the_api(monkeypatch, ["The launch\x00 is ", "in May.\x00"])

    assert stored == ["The launch is in May."]


def test_a_relayed_chat_answer_is_stored_without_nul(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CLI subscription's chat runs in the worker, which stores the answer."""
    engine = _engine()
    _wire(monkeypatch, engine, _FakeBackend(chunks=["The launch\x00 is ", "in May."]))

    tasks_module.meeting_chat_task.run(1, "When is the launch?", None)

    assert [row.content for row in _chat_rows(engine)] == ["The launch is in May."]


CHAT_NOTES = "# Notes\n- Launch moves to May"


@pytest.fixture
def mapped_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        LLMBackend,
        "get_mapped_transcript_for_llm",
        staticmethod(lambda *_args, **_kwargs: "[00:01] Alice Example: May it is."),
    )


def _proposed(replies: list[Any]) -> str:
    """The notes a chat reply proposes."""
    return replies[0]["notes_proposal"]["notes"]


def test_the_chat_notes_tool_proposes_notes_without_nul() -> None:
    """Gemini hands over the tool's arguments already decoded."""
    backend = LLMBackend().for_notes_editor()

    replies = list(
        backend._propose_chat_notes(
            1, ["# Notes\x00\n- Launch moves to May"], "# Notes\n"
        )
    )

    assert _proposed(replies) == CHAT_NOTES


def test_the_chat_notes_tool_proposes_only_the_captures_the_notes_had() -> None:
    """One it made up is dropped, one it left out stays out, one it moved moves."""
    first, second, unknown = (
        f"[[capture:00000000-0000-4000-8000-00000000000{n}]]" for n in (1, 2, 3)
    )
    before = f"# Notes\n\n{first}\n\n{second}\n\n- Launch"
    backend = LLMBackend().for_notes_editor()

    replies = list(
        backend._propose_chat_notes(
            1, [f"# Notes\n\n- Launch\n\n{second}\n\n{unknown}"], before
        )
    )

    assert _proposed(replies) == f"# Notes\n\n- Launch\n\n{second}"


class _AnthropicToolStream:
    """An Anthropic chat stream of nothing but notes tool calls."""

    def __init__(self, *calls: str) -> None:
        self.calls = calls

    def __iter__(self):
        for arguments in self.calls:
            yield SimpleNamespace(
                type="content_block_start",
                content_block=SimpleNamespace(
                    type="tool_use", name="propose_meeting_notes"
                ),
            )
            yield SimpleNamespace(
                type="content_block_delta",
                delta=SimpleNamespace(type="input_json_delta", partial_json=arguments),
            )
            yield SimpleNamespace(type="content_block_stop")

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False


def _anthropic_client(*calls: str) -> SimpleNamespace:
    return SimpleNamespace(
        messages=SimpleNamespace(stream=lambda **_kwargs: _AnthropicToolStream(*calls))
    )


def _openai_client(*calls: str) -> SimpleNamespace:
    parts = [
        SimpleNamespace(
            index=index,
            function=SimpleNamespace(name="propose_meeting_notes", arguments=arguments),
        )
        for index, arguments in enumerate(calls)
    ]
    chunk = SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=parts))]
    )
    return SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **_kwargs: iter([chunk]))
        )
    )


def _chat_replies(backend_class, client: SimpleNamespace) -> list[Any]:
    backend = object.__new__(backend_class)
    backend.model = "test-model"
    backend.client = client
    return list(
        backend.for_notes_editor().ask_question_streaming(
            user_question="Move the launch to May in the notes.",
            meeting_notes="# Notes\n",
            diarized_transcript=None,
            recording_id=1,
        )
    )


tool_streaming_backends = pytest.mark.parametrize(
    ("backend_class", "client"),
    [
        (AnthropicLLMBackend, _anthropic_client),
        (OpenAILLMBackend, _openai_client),
    ],
    ids=["anthropic", "openai"],
)


@tool_streaming_backends
def test_chat_notes_tool_arguments_are_decoded_without_nul(
    mapped_transcript, written, backend_class, client
) -> None:
    """Anthropic and OpenAI stream the tool's arguments as JSON text. A raw NUL
    in it failed the decode, so the edit was logged and lost."""
    arguments = written(json.dumps({"content": "# Notes\x00\n- Launch moves to May"}))

    replies = _chat_replies(backend_class, client(arguments))

    assert _proposed(replies) == CHAT_NOTES


@tool_streaming_backends
def test_an_answer_makes_one_proposal_and_says_when_it_was_cut_off(
    mapped_transcript, backend_class, client
) -> None:
    first, last = (json.dumps({"content": text}) for text in ("# First", CHAT_NOTES))
    cut_off = last[:-8]

    replies = _chat_replies(backend_class, client(first, last, cut_off))

    assert _proposed(replies) == CHAT_NOTES
    assert replies[1:] == [f"\n\n{NOTES_PROPOSED}"]
    assert _chat_replies(backend_class, client(cut_off)) == [f"\n\n{NOTES_UNFINISHED}"]
