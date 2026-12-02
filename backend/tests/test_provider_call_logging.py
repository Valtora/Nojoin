"""A failed provider call is logged once, by its caller (#1047).

A provider module raises one error for a failed call and writes no line of its
own. The error's text is the provider's reason with no key, URL or server
address in it, so the line its caller writes carries none either: the live
calls' backoff during a capture, and the task the call was for afterwards.
With a secondary provider, the primary's failure is logged by the fallback
only when the secondary answers; when both fail, the fallback logs the
secondary's and the caller the primary's.

The provider cases go through each backend's real method and the installed
SDK, with only the HTTP transport replaced. Nothing leaves the process.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
import requests

from backend.processing import live_ai_backoff
from backend.processing.live_ai_backoff import LiveAIUnavailable, live_ai_chain
from backend.processing.llm_backends.base import LLMBackend
from backend.processing.llm_backends.factory import SecondaryLLMBackend
from backend.processing.llm_backends.failures import classify_failure
from backend.processing.llm_backends.ollama import OllamaLLMBackend
from backend.processing.llm_backends.provider_errors import provider_call_error
from backend.tests.test_llm_live_call_deadlines import (
    CALLS,
    _backend,
    _http_lib_of,
    _meeting_edge,
    _ollama,
)
from backend.tests.test_meeting_chat_task import _engine, _FakePublisher, _wire

LABELS = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "gemini": "Gemini",
    "ollama": "Ollama",
}
OLLAMA_HOST = "10.0.0.5"
# Built from pieces at runtime, so no credential-shaped literal sits in the repo.
STORED_KEY = "-".join(["the", "stored", "key", "42"])


def _provider_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """What the provider modules logged at warning or above.

    OpenAI's note that it is sending the request again without JSON mode is
    left out: it records a second request, not the call's failure.
    """
    return [
        record
        for record in caplog.records
        if record.name.startswith("backend.processing.llm_backends.")
        and record.name != "backend.processing.llm_backends.factory"
        and record.levelno >= logging.WARNING
        and not record.getMessage().startswith("OpenAI JSON mode failed")
    ]


def _failure_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


class UnreachableOllama:
    """Stands in for ``requests``: the server at OLLAMA_HOST refuses connections.

    The text is what requests 2.34 and urllib3 2.8 raise for a refused
    connection, address included.
    """

    def __init__(self, host: str = OLLAMA_HOST) -> None:
        self.host = host

    def post(self, url: str, json: Any = None, **kwargs: Any) -> requests.Response:
        if url.endswith("/api/show"):
            # The model's facts, read before the chat; not the call under test.
            response = requests.Response()
            response.status_code = 200
            response._content = b'{"model_info": {}, "capabilities": ["completion"]}'
            return response
        raise requests.ConnectionError(
            f"HTTPConnectionPool(host='{self.host}', port=11434): Max retries "
            "exceeded with url: /api/chat (Caused by NewConnectionError("
            f"\"HTTPConnection(host='{self.host}', port=11434): Failed to "
            'establish a new connection: [Errno 111] Connection refused"))'
        )


def _unreachable_ollama(host: str = OLLAMA_HOST) -> OllamaLLMBackend:
    backend = OllamaLLMBackend(
        api_url=f"http://{host}:11434",
        model="llama-test",
        context_window=8192,
        allow_private_api_url=True,
        think=False,
    )
    backend.requests = UnreachableOllama(host)
    return backend


@pytest.mark.parametrize("call", ["meeting_edge", "speaker_suggestions"])
@pytest.mark.parametrize("provider", list(LABELS))
def test_a_failed_call_is_raised_and_not_logged_by_its_provider(
    provider, call, monkeypatch, caplog
):
    outcome = "500" if provider == "ollama" else "quick-500"
    backend, _ = _backend(provider, outcome, monkeypatch)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError) as raised:
            CALLS[call](backend)

    assert _provider_lines(caplog) == []
    assert str(raised.value).startswith(f"{LABELS[provider]} API error (")
    # The provider's own error is the cause, where the classifier reads it.
    assert raised.value.__cause__ is not None
    assert classify_failure(raised.value).kind == "unavailable"


def test_an_unreachable_ollama_is_raised_without_its_address(caplog):
    backend = _unreachable_ollama()

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError) as raised:
            backend.infer_speaker_suggestions(
                "[00:01] SPEAKER_00: I'm Alex.", eligible_labels=["SPEAKER_00"]
            )

    message = str(raised.value)
    assert message.startswith(
        "Ollama API error (speaker suggestions): HTTPConnectionPool([address]): "
    )
    assert OLLAMA_HOST not in message and "11434" not in message
    assert _provider_lines(caplog) == []
    assert classify_failure(raised.value).kind == "unreachable"


def test_a_provider_that_repeats_the_key_does_not_pass_it_on(caplog):
    import anthropic

    from backend.processing.llm_backends.anthropic import AnthropicLLMBackend

    http_lib = _http_lib_of(anthropic.Anthropic(api_key="not-used")._client)

    def refuse(request: Any) -> Any:
        return http_lib.Response(
            401,
            json={
                "type": "error",
                "error": {
                    "type": "authentication_error",
                    "message": f"invalid x-api-key {STORED_KEY}",
                },
            },
        )

    backend = object.__new__(AnthropicLLMBackend)
    backend.api_key = STORED_KEY
    backend.model = "claude-test"
    backend.client = anthropic.Anthropic(
        api_key=STORED_KEY,
        base_url="https://anthropic.example.test",
        http_client=http_lib.Client(transport=http_lib.MockTransport(refuse)),
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError) as raised:
            _meeting_edge(backend)

    assert STORED_KEY not in str(raised.value)
    assert "invalid x-api-key [redacted]" in str(raised.value)
    assert _provider_lines(caplog) == []
    assert classify_failure(raised.value).kind == "auth"


def test_the_raised_reason_carries_no_key_url_or_address():
    inner = RuntimeError(
        "401 for https://user:hunter2@example.test/v1?key=abc with "
        f"{STORED_KEY} from HTTPConnectionPool(host='{OLLAMA_HOST}', port=11434)"
    )

    error = provider_call_error("Gemini", "meeting notes", inner, [STORED_KEY])

    assert str(error) == (
        "Gemini API error (meeting notes): 401 for [url] with [redacted] from "
        "HTTPConnectionPool([address])"
    )


def test_an_error_with_no_text_gives_its_kind():
    error = provider_call_error("Gemini", "meeting notes", TimeoutError())

    assert str(error) == "Gemini API error (meeting notes): TimeoutError"


def test_a_live_failure_is_logged_once_by_the_backoff(caplog):
    backend = _unreachable_ollama()

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(LiveAIUnavailable):
            _meeting_edge(live_ai_chain(backend, 1))

    (line,) = _failure_lines(caplog)
    assert line.name == live_ai_backoff.__name__
    assert "(unreachable)" in line.getMessage()
    assert OLLAMA_HOST not in line.getMessage()


def test_a_chat_after_processing_is_logged_once_by_its_task(monkeypatch, caplog):
    import backend.worker.tasks as tasks_module

    backend = _unreachable_ollama()
    monkeypatch.setattr(
        OllamaLLMBackend,
        "get_mapped_transcript_for_llm",
        lambda self, recording_id: "[00:01] Alice Example: Hello.",
    )
    _wire(monkeypatch, _engine(), backend)

    with caplog.at_level(logging.DEBUG):
        tasks_module.meeting_chat_task.run(1, "What happened?", None)

    (line,) = _failure_lines(caplog)
    assert "meeting_chat_task failed for recording 1" in line.getMessage()
    assert "Ollama API error (streaming chat)" in line.getMessage()
    assert OLLAMA_HOST not in line.getMessage()
    assert any(event[0] == "err" for event in _FakePublisher.instances[0].events)


# -- a primary with a secondary: one line for each provider that failed -------

CALLER = logging.getLogger("backend.tests.caller")
SECONDARY_REFUSAL = "provider said no"


class Answering(LLMBackend):
    """A secondary that answers, or breaks part-way through a streamed answer."""

    provider_id = "openai"
    model = "answering-model"

    def __init__(self, breaks_after_first_chunk: bool = False) -> None:
        self.breaks_after_first_chunk = breaks_after_first_chunk

    def generate_text(self, prompt: str, timeout: Any = None, max_tokens: int = 0):
        return "An answer."

    def ask_question_streaming(self, *args: Any, **kwargs: Any):
        yield "An "
        if self.breaks_after_first_chunk:
            raise RuntimeError("OpenAI API error (streaming chat): the stream broke")
        yield "answer."


def _refusing_ollama() -> Any:
    """An Ollama secondary that answers 500, with a reason of its own."""
    backend, _ = _ollama("500")
    return backend


def _generate_text_as_a_caller_does(chain: SecondaryLLMBackend) -> str | None:
    """What every caller does with a failed call: one line, with the error.

    As the notes structure task does (``generate_notes_structure_task``).
    """
    try:
        return chain.generate_text("Draft a notes structure.")
    except Exception as exc:  # noqa: BLE001 -- boundary: the stand-in caller logs every failure, as the tasks do
        CALLER.error("Notes structure generation failed for job job-1: %s", exc)
        return None


def _chat(monkeypatch: pytest.MonkeyPatch, chain: SecondaryLLMBackend) -> list:
    """Run the real chat task on ``chain``; what it published."""
    import backend.worker.tasks as tasks_module

    monkeypatch.setattr(
        OllamaLLMBackend,
        "get_mapped_transcript_for_llm",
        lambda self, recording_id: "[00:01] Alice Example: Hello.",
    )
    _wire(monkeypatch, _engine(), chain)
    tasks_module.meeting_chat_task.run(1, "What happened?", None)
    return _FakePublisher.instances[0].events


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in _failure_lines(caplog)]


def test_a_primary_the_secondary_covers_for_is_logged_once(caplog):
    chain = SecondaryLLMBackend(_unreachable_ollama(), Answering())

    with caplog.at_level(logging.DEBUG):
        answer = _generate_text_as_a_caller_does(chain)

    assert answer == "An answer."
    (line,) = _messages(caplog)
    assert line.startswith(
        "Primary LLM (llama-test) failed on generate_text: Ollama API error "
        "(text generation): HTTPConnectionPool([address]): "
    )
    assert line.endswith("The secondary (answering-model) was asked instead.")


def test_when_both_fail_each_failure_is_logged_once(caplog):
    chain = SecondaryLLMBackend(_unreachable_ollama(), _refusing_ollama())

    with caplog.at_level(logging.DEBUG):
        answer = _generate_text_as_a_caller_does(chain)

    assert answer is None
    secondary, primary = _messages(caplog)
    assert secondary.startswith(
        "Secondary LLM (llama-test) also failed on generate_text: Ollama API error "
        "(text generation): 500 Server Error"
    )
    assert SECONDARY_REFUSAL in secondary
    # The caller is given the primary's failure, and logs it.
    assert primary.startswith(
        "Notes structure generation failed for job job-1: Ollama API error "
        "(text generation): HTTPConnectionPool([address]): "
    )
    assert OLLAMA_HOST not in secondary + primary


def test_a_streamed_chat_the_secondary_covers_for_is_logged_once(monkeypatch, caplog):
    chain = SecondaryLLMBackend(_unreachable_ollama(), Answering())

    with caplog.at_level(logging.DEBUG):
        events = _chat(monkeypatch, chain)

    assert [text for kind, text in events if kind == "tok"] == ["An ", "answer."]
    (line,) = _messages(caplog)
    assert line.startswith(
        "Primary LLM (llama-test) failed on streaming ask_question_streaming: "
        "Ollama API error (streaming chat): HTTPConnectionPool([address]): "
    )


def test_when_both_fail_a_streamed_chat_logs_each_failure_once(monkeypatch, caplog):
    chain = SecondaryLLMBackend(_unreachable_ollama(), _refusing_ollama())

    with caplog.at_level(logging.DEBUG):
        events = _chat(monkeypatch, chain)

    assert any(kind == "err" for kind, _ in events)
    secondary, primary = _messages(caplog)
    assert secondary.startswith(
        "Secondary LLM (llama-test) also failed on streaming ask_question_streaming: "
        "Ollama API error (streaming chat): 500 Server Error"
    )
    assert primary.startswith(
        "meeting_chat_task failed for recording 1: Ollama API error "
        "(streaming chat): HTTPConnectionPool([address]): "
    )


def test_a_secondary_that_breaks_mid_answer_is_logged_by_the_caller(
    monkeypatch, caplog
):
    chain = SecondaryLLMBackend(
        _unreachable_ollama(), Answering(breaks_after_first_chunk=True)
    )

    with caplog.at_level(logging.DEBUG):
        events = _chat(monkeypatch, chain)

    assert ("tok", "An ") in events and any(kind == "err" for kind, _ in events)
    primary, secondary = _messages(caplog)
    assert primary.startswith("Primary LLM (llama-test) failed on streaming")
    assert secondary == (
        "meeting_chat_task failed for recording 1: OpenAI API error "
        "(streaming chat): the stream broke"
    )
