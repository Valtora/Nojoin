"""Celery stopping a task must get out of an AI provider call unchanged (#1308).

A provider module wraps every failure in one error, and the fallback asks the
secondary provider after any failure, so a time limit that landed in a model
call started another one. Here the stop lands in each provider's public calls,
through the installed SDK, in the middle of a stream, in the provider chains,
and in a subscription CLI's turn.

In the first test the stop arrives while the SDK looks its server up, inside
the request. A new public call on the backends belongs in ``CALLS``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import sys
import time
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from billiard.exceptions import Terminated
from celery.exceptions import SoftTimeLimitExceeded, TimeLimitExceeded

from backend.processing import live_ai_backoff
from backend.processing.cli import codex_driver, codex_login
from backend.processing.cli import manager as cli_manager
from backend.processing.cli.manager import CliConversationManager, _TurnUsage
from backend.processing.live_ai_backoff import BackoffStore, live_ai_chain
from backend.processing.llm_backends import factory, ollama_model_facts
from backend.processing.llm_backends.anthropic import AnthropicLLMBackend
from backend.processing.llm_backends.factory import (
    SecondaryLLMBackend,
    get_llm_backend_with_secondary,
)
from backend.processing.llm_backends.failures import classify_failure
from backend.processing.llm_backends.gemini import GeminiLLMBackend
from backend.processing.llm_backends.model_probe import probe_one
from backend.processing.llm_backends.ollama import OllamaLLMBackend
from backend.processing.llm_backends.openai import OpenAILLMBackend
from backend.services.cli_oauth import persistence
from backend.tests.test_live_ai_backoff import Provider, _states
from backend.tests.test_llm_live_call_deadlines import Transport, _backend
from backend.utils.context_window import ContextWindowExceededError
from backend.utils.llm_config import ResolvedLLMConfig
from backend.utils.meeting_analysis import (
    MeetingAnalysisRequest,
    build_quote_index,
    build_speaker_allowlist,
)
from backend.utils.meeting_edge import MeetingEdgeRequest
from backend.utils.meeting_intelligence import AutomaticMeetingIntelligenceRequest
from backend.utils.vision import VisionImage

STOPS = pytest.mark.parametrize(
    "stop", [SoftTimeLimitExceeded, TimeLimitExceeded, Terminated]
)
PROVIDERS = ["anthropic", "openai", "gemini", "ollama"]
LINE = "[00:01] SPEAKER_00: We agreed the budget."
OLLAMA_URL = "http://10.0.0.5:11434"
INTELLIGENCE = AutomaticMeetingIntelligenceRequest(
    resolved_transcript=LINE, unresolved_speakers=()
)
ANALYSIS = MeetingAnalysisRequest(
    transcript=LINE,
    allowlist=build_speaker_allowlist(
        [{"speaker_key": "rs:1", "name": "Alice Example"}]
    ),
    quotes=build_quote_index([], duration_seconds=60.0),
)
TOO_LONG = ContextWindowExceededError("too long", window=8192)
PICTURE = VisionImage(data=b"picture", media_type="image/png")

CALLS: dict[str, Any] = {
    "speaker suggestions": lambda b: b.infer_speaker_suggestions(LINE),
    "notes": lambda b: b.generate_meeting_notes(LINE, {}),
    "intelligence": lambda b: b.generate_meeting_intelligence(INTELLIGENCE),
    "text": lambda b: b.generate_text("Describe the topic."),
    "images": lambda b: b.generate_text_from_images("Read this.", [PICTURE]),
    "Meeting Edge": lambda b: b.generate_meeting_edge(
        MeetingEdgeRequest(recent_transcript=LINE)
    ),
    "analysis": lambda b: b.generate_meeting_analysis(ANALYSIS),
    "chat": lambda b: b.ask_question_about_meeting("When?", "Notes", LINE),
    "streamed chat": lambda b: list(b.ask_question_streaming("When?", "Notes", LINE)),
    "title": lambda b: b.infer_meeting_title(LINE),
    "model list": lambda b: b.list_models(),
    "key check": lambda b: b.validate_api_key(),
}
# The other backends' probes wrap nothing; Anthropic's SDK does it by itself.
ANTHROPIC_CALLS: dict[str, Any] = {
    "probe": lambda b: b.probe_model("Say ok.", timeout=5, max_output_tokens=10),
}
OLLAMA_CALLS: dict[str, Any] = {
    "notes in parts": lambda b: b.generate_meeting_notes_in_parts(
        LINE, {}, overflow=TOO_LONG
    ),
    "intelligence in parts": lambda b: b.generate_meeting_intelligence_in_parts(
        INTELLIGENCE, overflow=TOO_LONG
    ),
}


def _real_backend(provider: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The backend as the factory builds it, its SDK client included."""
    if provider == "anthropic":
        return AnthropicLLMBackend(api_key="not-used", model="claude-test")
    if provider == "openai":
        return OpenAILLMBackend(api_key="not-used", model="gpt-test")
    if provider == "gemini":
        return GeminiLLMBackend(api_key="not-used", model="gemini-test")
    # The model's facts are read before the request under test.
    facts = {"context_length": 8192, "capabilities": ["completion", "vision"]}
    monkeypatch.setitem(
        ollama_model_facts._model_facts_cache,
        (OLLAMA_URL, "llama-test"),
        (time.monotonic(), facts),
    )
    return OllamaLLMBackend(
        api_url=OLLAMA_URL,
        model="llama-test",
        context_window=8192,
        allow_private_api_url=True,
        think=False,
    )


def _stop_at_lookup(monkeypatch: pytest.MonkeyPatch, error: Exception) -> list:
    """Raise ``error`` as a request looks its server up; returns the lookups."""
    lookups: list = []

    def getaddrinfo(host, *args, **kwargs):
        lookups.append(host)
        raise error

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return lookups


@pytest.mark.parametrize(
    ("provider", "call"),
    [(provider, call) for provider in PROVIDERS for call in CALLS]
    + [("anthropic", call) for call in ANTHROPIC_CALLS]
    + [("ollama", call) for call in OLLAMA_CALLS],
)
def test_a_stop_inside_a_provider_call_is_raised_as_it_is(monkeypatch, provider, call):
    """Not wrapped, not retried without JSON mode, and not sent again by an SDK."""
    backend = _real_backend(provider, monkeypatch)
    stop = SoftTimeLimitExceeded()
    lookups = _stop_at_lookup(monkeypatch, stop)

    with pytest.raises(SoftTimeLimitExceeded) as raised:
        {**CALLS, **ANTHROPIC_CALLS, **OLLAMA_CALLS}[call](backend)

    assert raised.value is stop
    assert len(lookups) == 1


@STOPS
@pytest.mark.parametrize("provider", PROVIDERS)
def test_every_kind_of_stop_gets_out_of_a_provider(monkeypatch, provider, stop):
    backend = _real_backend(provider, monkeypatch)
    _stop_at_lookup(monkeypatch, stop())

    with pytest.raises(stop):
        backend.generate_text("Describe the topic.")


def test_a_stop_while_ollama_is_asked_what_its_model_can_do_is_raised(monkeypatch):
    backend = _real_backend("ollama", monkeypatch)
    monkeypatch.setattr(ollama_model_facts, "_model_facts_cache", {})
    _stop_at_lookup(monkeypatch, SoftTimeLimitExceeded())

    with pytest.raises(SoftTimeLimitExceeded):
        backend.supports_vision()


# --- Streams ----------------------------------------------------------------------


def _first_event(provider: str) -> bytes:
    """What each provider streams for the first words of an answer."""
    if provider == "anthropic":
        event = {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "In May"},
        }
        start = {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-test",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        }
        block = {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        }
        return b"".join(
            f"event: {each['type']}\ndata: {json.dumps(each)}\n\n".encode()
            for each in (start, block, event)
        )
    if provider == "ollama":
        return json.dumps({"message": {"content": "In May"}}).encode()
    chunk: dict = {"candidates": [{"content": {"parts": [{"text": "In May"}]}}]}
    if provider == "openai":
        chunk = {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "gpt-test",
            "choices": [
                {"index": 0, "delta": {"content": "In May"}, "finish_reason": None}
            ],
        }
    return f"data: {json.dumps(chunk)}\n\n".encode()


def _streaming_backend(provider: str, monkeypatch, error: Exception) -> Any:
    """A backend whose stream gives its first words, then raises ``error``."""

    def body():
        yield _first_event(provider)
        raise error

    def respond(self: Transport, request: Any) -> Any:
        return self.http_lib.Response(
            200, headers={"content-type": "text/event-stream"}, content=body()
        )

    monkeypatch.setattr(Transport, "__call__", respond)
    backend, _ = _backend(provider, "ok", monkeypatch)
    if provider == "ollama":
        response = SimpleNamespace(
            status_code=200, raise_for_status=lambda: None, iter_lines=body
        )
        monkeypatch.setattr(backend, "_post_chat", lambda *a, **k: response)
    return backend


@pytest.mark.parametrize("in_a_chain", [False, True], ids=["alone", "with-fallback"])
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_stop_in_the_middle_of_a_stream_is_raised_as_it_is(
    monkeypatch, provider, in_a_chain
):
    stop = SoftTimeLimitExceeded()
    backend = _streaming_backend(provider, monkeypatch, stop)
    if in_a_chain:
        backend = SecondaryLLMBackend(backend, _Asked())
    chunks = backend.ask_question_streaming("When?", "Notes", LINE)

    assert next(chunks) == "In May"
    with pytest.raises(SoftTimeLimitExceeded) as raised:
        next(chunks)
    assert raised.value is stop


def test_a_stop_while_a_gemini_chunk_is_read_is_not_taken_for_an_empty_one():
    class Chunk:
        function_calls = None

        @property
        def candidates(self):
            raise SoftTimeLimitExceeded()

    backend = GeminiLLMBackend(api_key="not-used", model="gemini-test")
    backend.client = SimpleNamespace(
        models=SimpleNamespace(generate_content_stream=lambda **_: iter([Chunk()]))
    )

    with pytest.raises(SoftTimeLimitExceeded):
        list(backend.ask_question_streaming("When?", "Notes", LINE))


# --- The fallback provider ----------------------------------------------------------


class _Asked:
    """A provider that counts what it is asked, and raises ``error`` if given."""

    model = "fallback-test"

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0

    def _answer(self, *args, **kwargs) -> str:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return "answer"

    generate_text = list_models = validate_api_key = _answer

    def ask_question_streaming(self, *args, **kwargs):
        yield self._answer()


FALLBACK_CALLS = ["text", "streamed chat", "model list", "key check"]


@STOPS
@pytest.mark.parametrize("call", FALLBACK_CALLS)
def test_a_stop_in_the_primary_does_not_ask_the_secondary(call, stop):
    primary, secondary = _Asked(stop()), _Asked()

    with pytest.raises(stop):
        CALLS[call](SecondaryLLMBackend(primary, secondary))

    assert (primary.calls, secondary.calls) == (1, 0)


@pytest.mark.parametrize("call", ["text", "streamed chat"])
def test_a_stop_in_the_secondary_replaces_the_primarys_error(call, caplog):
    """The caller never sees the primary's failure, so it still gets its line."""
    chain = SecondaryLLMBackend(
        _Asked(RuntimeError("primary is down")), _Asked(SoftTimeLimitExceeded())
    )

    with caplog.at_level(logging.WARNING), pytest.raises(SoftTimeLimitExceeded):
        CALLS[call](chain)

    [line] = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]
    assert "primary is down. The secondary (fallback-test) was asked" in line


def test_a_stop_while_the_secondary_is_built_is_raised(monkeypatch):
    built: list[str] = []

    def build(provider, **kwargs):
        built.append(provider)
        if len(built) == 2:
            raise SoftTimeLimitExceeded()
        return _Asked()

    monkeypatch.setattr(factory, "get_llm_backend", build)
    config = ResolvedLLMConfig(
        provider="openai",
        api_key="key",
        model="gpt-test",
        api_url=None,
        merged_config={},
        secondary_provider="gemini",
        secondary_api_key="key",
        secondary_model="gemini-test",
    )

    with pytest.raises(SoftTimeLimitExceeded):
        get_llm_backend_with_secondary(config)

    assert built == ["openai", "gemini"]


# --- The live calls' backoff ----------------------------------------------------------


def test_a_stop_in_a_live_call_asks_no_other_tier_and_sets_no_backoff(
    fake_live_ai_redis,
):
    primary = Provider("anthropic", "claude-test", SoftTimeLimitExceeded())
    fallback = Provider("ollama", "llama-test")
    chain = live_ai_chain(SecondaryLLMBackend(primary, fallback), 1)

    with pytest.raises(SoftTimeLimitExceeded):
        chain.generate_meeting_edge("request", timeout=90)

    assert (primary.calls, fallback.calls) == (1, 0)
    assert _states(fake_live_ai_redis) == {}


@pytest.mark.parametrize(
    "use",
    [
        lambda store: store.load(),
        lambda store: store.read_all({}),
        lambda store: store.read("primary", None),
        lambda store: store.clear("primary"),
    ],
    ids=["load", "read_all", "read", "write"],
)
def test_a_stop_while_the_backoff_reaches_redis_is_raised(monkeypatch, use):
    """Taken for Redis being down, it would let the model call go ahead."""

    class Client:
        def close(self) -> None:
            pass

        def __getattr__(self, name):
            raise SoftTimeLimitExceeded()

    monkeypatch.setattr(live_ai_backoff, "_open_client", Client)

    with pytest.raises(SoftTimeLimitExceeded):
        use(BackoffStore(1))


# --- The model probe and the failure classifier -----------------------------------------


def test_a_stop_in_a_model_probe_is_not_a_failed_probe():
    def build(model: str):
        raise SoftTimeLimitExceeded()

    with pytest.raises(SoftTimeLimitExceeded):
        probe_one(build, "openai", "gpt-test", "main", include_detail=False)


def test_a_stop_while_a_failure_is_classified_is_raised():
    class Headers:
        def get(self, name):
            raise SoftTimeLimitExceeded()

    error = RuntimeError("busy")
    error.response = SimpleNamespace(status_code=503, headers=Headers())

    with pytest.raises(SoftTimeLimitExceeded):
        classify_failure(error)


# --- Subscription CLIs --------------------------------------------------------------


def test_a_stop_while_the_claude_cli_starts_is_raised_as_it_is(monkeypatch, tmp_path):
    """The Claude Agent SDK wraps anything that stops it starting its CLI."""
    stop = SoftTimeLimitExceeded()
    sdk = ModuleType("claude_agent_sdk")
    for name in ("AssistantMessage", "RateLimitEvent", "ResultMessage", "TextBlock"):
        setattr(sdk, name, type(name, (), {}))
    sdk.ClaudeSDKError = type("ClaudeSDKError", (Exception,), {})
    sdk.ClaudeAgentOptions = SimpleNamespace

    async def query(*, prompt, options):
        raise sdk.ClaudeSDKError("Failed to start Claude Code") from stop
        yield

    sdk.query = query
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk)
    manager = CliConversationManager()
    monkeypatch.setattr(manager, "_resolve_access_token", lambda user_id: "token")
    monkeypatch.setattr(cli_manager, "user_cli_dir", lambda user_id: tmp_path)

    with pytest.raises(SoftTimeLimitExceeded) as raised:
        manager.run_single_turn(1, "prompt")

    assert raised.value is stop


def _raising(error: Exception):
    def fail(*args, **kwargs):
        raise error

    return fail


def test_a_stop_while_a_cli_turn_is_accounted_for_is_raised(monkeypatch):
    monkeypatch.setattr(
        cli_manager, "get_sync_session", _raising(SoftTimeLimitExceeded())
    )

    with pytest.raises(SoftTimeLimitExceeded):
        CliConversationManager()._record_usage(1, _TurnUsage(usage={"input_tokens": 1}))


def test_a_stop_while_codex_auth_is_kept_is_raised_once_it_is_wiped(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(codex_login, "codex_home_for", lambda user_id: tmp_path)
    monkeypatch.setattr(
        persistence, "store_codex_auth_blob_sync", _raising(SoftTimeLimitExceeded())
    )
    auth = tmp_path / "auth.json"
    auth.write_text('{"tokens": "refreshed"}')

    with pytest.raises(SoftTimeLimitExceeded):
        CliConversationManager(provider="codex")._finalize_codex_auth(1, "{}")

    assert not auth.exists()


SIGN_IN_CODE = "echo https://auth.openai.com/codex/device\necho ABCD-EFGHJ\n"


@pytest.fixture
def sign_in(monkeypatch, tmp_path):
    """Run the ChatGPT sign-in with a shell script for the Codex CLI. Its pid is
    in ``run.pid()`` once the script has started."""
    pid_file = tmp_path / "codex.pid"
    codex = tmp_path / "codex"
    monkeypatch.setattr(codex_login, "CODEX_PATH", str(codex))
    monkeypatch.setattr(codex_login, "codex_home_for", lambda user_id: tmp_path)

    def run(script: str, on_code=lambda url, code: None, timeout: int = 30) -> str:
        # Ignoring the hang-up keeps the script alive once its terminal closes.
        codex.write_text(f"#!/bin/sh\ntrap '' HUP\necho $$ > {pid_file}\n{script}\n")
        codex.chmod(0o755)
        return codex_login.run_device_login(1, on_code, timeout)

    run.pid = lambda: int(pid_file.read_text().strip() or 0) if pid_file.exists() else 0
    return run


def _assert_ended_and_reaped(pid: int) -> None:
    assert pid
    with pytest.raises(ProcessLookupError):  # a zombie would still be found
        os.kill(pid, 0)


def _stop_in_on_code(monkeypatch, run) -> None:
    run(SIGN_IN_CODE + "exec sleep 60", _raising(SoftTimeLimitExceeded()))


def _stop_while_waiting_for_approval(monkeypatch, run) -> None:
    """As Celery sends it: a signal to the main thread, once the code is out."""

    def deliver(signum, frame):
        raise SoftTimeLimitExceeded()

    def published(url: str, code: str) -> None:
        signal.setitimer(signal.ITIMER_REAL, 0.2)

    previous = signal.signal(signal.SIGALRM, deliver)
    try:
        run(SIGN_IN_CODE + "exec sleep 60", published)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _stop_in_the_closing_wait(monkeypatch, run) -> None:
    """The CLI has let go of its terminal and has yet to exit."""
    waitpid = os.waitpid

    def stop_the_blocking_wait(pid: int, options: int):
        if options == 0:
            raise SoftTimeLimitExceeded()
        return waitpid(pid, options)

    monkeypatch.setattr(os, "waitpid", stop_the_blocking_wait)
    run("exec sleep 60 < /dev/null > /dev/null 2>&1")


@pytest.mark.parametrize(
    "stopped",
    [_stop_in_on_code, _stop_while_waiting_for_approval, _stop_in_the_closing_wait],
)
def test_a_stopped_sign_in_ends_and_reaps_the_codex_cli(monkeypatch, sign_in, stopped):
    """Left running, it could still write the credentials its caller wipes."""
    with pytest.raises(SoftTimeLimitExceeded):
        stopped(monkeypatch, sign_in)

    _assert_ended_and_reaped(sign_in.pid())


def test_ending_the_codex_cli_never_signals_a_pid_already_reaped(monkeypatch):
    """A stop can land just after the child was reaped, when its pid is free."""
    pid = os.posix_spawn("/bin/true", ["true"], {})
    os.waitpid(pid, 0)
    signalled: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signalled.append(pid))

    codex_login._terminate(pid)

    assert signalled == []


def test_an_approved_sign_in_returns_its_credentials(sign_in):
    published: list[tuple[str, str]] = []

    credentials = sign_in(
        SIGN_IN_CODE + "printf made-up > $CODEX_HOME/auth.json",
        lambda url, code: published.append((url, code)),
    )

    assert credentials == "made-up"
    assert published == [("https://auth.openai.com/codex/device", "ABCD-EFGHJ")]
    _assert_ended_and_reaped(sign_in.pid())


def test_a_declined_sign_in_reports_the_exit_code(sign_in):
    with pytest.raises(codex_login.CodexLoginError, match=r"\(exit 3\)"):
        sign_in(SIGN_IN_CODE + "exit 3")

    _assert_ended_and_reaped(sign_in.pid())


def test_a_sign_in_that_times_out_ends_the_codex_cli(monkeypatch, sign_in):
    monkeypatch.setattr(codex_login, "_SELECT_TIMEOUT", 0.1)

    with pytest.raises(codex_login.CodexLoginError, match="timed out"):
        sign_in(SIGN_IN_CODE + "exec sleep 60", timeout=1)

    _assert_ended_and_reaped(sign_in.pid())


def test_a_stop_ends_the_codex_process_with_its_task(monkeypatch, tmp_path):
    """Left running, Codex would go on using the model for a task that is gone.

    The stop arrives as Celery's soft time limit does, as a signal to the main
    thread while it waits on the process.
    """
    pid_file = tmp_path / "codex.pid"
    codex = tmp_path / "codex"
    codex.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec /bin/sleep 60\n")
    codex.chmod(0o755)

    def deliver(signum, frame):
        if not pid_file.exists() or not pid_file.read_text().strip():
            signal.setitimer(signal.ITIMER_REAL, 0.05)
            return
        raise SoftTimeLimitExceeded()

    previous = signal.signal(signal.SIGALRM, deliver)
    signal.setitimer(signal.ITIMER_REAL, 0.05)
    try:
        with pytest.raises(SoftTimeLimitExceeded):
            asyncio.run(
                codex_driver.CodexExecDriver("codex")._run(
                    [str(codex)], "prompt", dict(os.environ), 30
                )
            )
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)

    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
