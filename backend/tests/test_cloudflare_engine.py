"""The Cloudflare Workers AI provider against a fake HTTP transport (#1150).

No request leaves the process: every test hands the engine an
``httpx.MockTransport`` that answers as Workers AI's REST API does, a resolver
that gives Cloudflare's host a public address, and a sleep that records its
waits instead of taking them.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import socket
from pathlib import Path

import httpx
import numpy as np
import pytest
import soundfile

from backend.processing import transcribe as transcribe_module
from backend.processing.engines import cloudflare_engine
from backend.processing.engines.cloudflare_engine import CloudflareEngine
from backend.processing.engines.endpoint_engine import probe_endpoint
from backend.processing.engines.errors import TranscriptionError
from backend.utils.transcription_endpoint import (
    CLOUDFLARE,
    CLOUDFLARE_ACCOUNT_KEY,
    CLOUDFLARE_KEY_ENV,
    CLOUDFLARE_MODEL_KEY,
    PROVIDER_KEY,
)
from backend.utils.transcription_models import engine_has_native_word_timestamps

ACCOUNT = "0123456789abcdef0123456789abcdef"
MODEL = "@cf/openai/whisper-large-v3-turbo"
RUN_URL = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/ai/run/{MODEL}"
TOKEN = "cf-token-test-0123456789"
RATE = 4000

CONFIG = {
    PROVIDER_KEY: CLOUDFLARE,
    CLOUDFLARE_ACCOUNT_KEY: ACCOUNT,
    CLOUDFLARE_MODEL_KEY: MODEL,
    "transcription_language": "auto",
    "transcription_backend": CLOUDFLARE,
}

# Workers AI's Whisper answer: words inside segments, with their spacing and
# punctuation, timed in the window.
RESULT = {
    "text": "Hello there.",
    "word_count": 2,
    "transcription_info": {"language": "en", "language_probability": 0.98},
    "segments": [
        {
            "start": 1.0,
            "end": 2.0,
            "text": " Hello there.",
            "words": [
                {"word": " Hello", "start": 1.0, "end": 1.4},
                {"word": " there.", "start": 1.5, "end": 1.9},
            ],
        }
    ],
    "vtt": "WEBVTT",
}


def _envelope(result=RESULT) -> dict:
    return {"result": result, "success": True, "errors": [], "messages": []}


def _error(status: int, code: int, message: str, **headers) -> httpx.Response:
    body = {
        "result": None,
        "success": False,
        "errors": [{"code": code, "message": message}],
        "messages": [],
    }
    return httpx.Response(status, json=body, headers=headers)


def _resolve_to(monkeypatch, address: str) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
        ],
    )


@pytest.fixture(autouse=True)
def _token_and_resolver(monkeypatch):
    monkeypatch.setenv(CLOUDFLARE_KEY_ENV, TOKEN)
    _resolve_to(monkeypatch, "104.16.132.229")


def _wav(tmp_path: Path, spans: list[tuple[float, float, bool]]) -> str:
    """A mono WAV of ``(start, end, loud)`` spans: quiet noise, or exact zeros."""
    total = max(end for _, end, _ in spans)
    audio = np.zeros(int(total * RATE), dtype=np.float32)
    rng = np.random.default_rng(7)
    for start, end, loud in spans:
        if loud:
            first, last = int(start * RATE), int(end * RATE)
            audio[first:last] = rng.uniform(-0.05, 0.05, last - first)
    path = tmp_path / "meeting.wav"
    soundfile.write(path, audio, RATE, subtype="PCM_16")
    return str(path)


class _Cloudflare:
    """Records each request and answers with the next queued response."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        audio = base64.b64decode(body.pop("audio"))
        info = soundfile.info(io.BytesIO(audio))
        self.requests.append(
            {
                "url": str(request.url),
                "authorization": request.headers.get("authorization"),
                "content_type": request.headers.get("content-type"),
                "fields": body,
                "duration": info.frames / info.samplerate,
            }
        )
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)


def _engine(cloudflare: _Cloudflare, sleeps: list[float] | None = None):
    waits = sleeps if sleeps is not None else []
    return CloudflareEngine(
        transport=httpx.MockTransport(cloudflare), sleep=waits.append
    )


def _probe(cloudflare: _Cloudflare, config: dict | None = None) -> dict:
    return probe_endpoint(config or CONFIG, transport=httpx.MockTransport(cloudflare))


# --- the request and the answer ---------------------------------------------------


def test_each_window_goes_to_the_model_as_base64_json_with_the_token(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    cloudflare = _Cloudflare(_envelope())

    _engine(cloudflare).transcribe(path, {**CONFIG, "transcription_language": "fr"})

    request = cloudflare.requests[0]
    assert request["url"] == RUN_URL
    assert request["authorization"] == f"Bearer {TOKEN}"
    assert request["content_type"] == "application/json"
    # The language and nothing else: the decoding settings stay the model's.
    assert request["fields"] == {"language": "fr"}


def test_windows_are_at_most_30_s_and_words_move_by_their_offset(tmp_path):
    path = _wav(tmp_path, [(0, 25, True), (25, 26, False), (26, 50, True)])
    cloudflare = _Cloudflare(_envelope())

    result = _engine(cloudflare).transcribe(path, CONFIG)

    assert len(cloudflare.requests) == 2
    assert all(r["duration"] <= cloudflare_engine.WINDOW_S for r in cloudflare.requests)
    # Each window opens half a second before its first sound: 0 and 25.5.
    words = [segment["words"] for segment in result["segments"]]
    assert [w["start"] for w in words[1]] == pytest.approx([26.5, 27.0])
    assert [w["word"] for w in words[0]] == [" Hello", " there."]
    assert result["language"] == "en"
    # On automatic, the first language heard goes with the later windows.
    assert "language" not in cloudflare.requests[0]["fields"]
    assert cloudflare.requests[1]["fields"] == {"language": "en"}


def test_a_bare_answer_without_the_envelope_is_read_too(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])

    result = _engine(_Cloudflare(RESULT)).transcribe(path, CONFIG)

    assert result["text"] == "Hello there."


def test_the_dispatcher_runs_cloudflare_and_aligns_only_wordless_segments(
    tmp_path, monkeypatch
):
    from backend.processing import forced_alignment

    path = _wav(tmp_path, [(0, 10, True)])
    wordless = {"start": 3.0, "end": 4.0, "text": " Bye."}
    cloudflare = _Cloudflare(
        _envelope({**RESULT, "segments": [*RESULT["segments"], wordless]})
    )
    monkeypatch.setitem(
        transcribe_module._ENGINE_REGISTRY, CLOUDFLARE, _engine(cloudflare)
    )
    aligned: list[str] = []

    def fake_aligned_segment(segment, audio_file, language):
        aligned.append(segment["text"])
        return {**segment, "words": []}

    monkeypatch.setattr(forced_alignment, "_aligned_segment", fake_aligned_segment)

    result = transcribe_module.transcribe_audio(path, CONFIG)

    assert engine_has_native_word_timestamps(CLOUDFLARE) is False
    assert aligned == [" Bye."]
    assert [w["word"] for w in result["segments"][0]["words"]] == [" Hello", " there."]


# --- failures ---------------------------------------------------------------------


def test_running_out_of_capacity_is_retried_after_the_wait_it_asks_for(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    busy = _error(429, 3040, "Capacity temporarily exceeded", **{"Retry-After": "4"})
    cloudflare = _Cloudflare(busy, _envelope())
    sleeps: list[float] = []

    result = _engine(cloudflare, sleeps).transcribe(path, CONFIG)

    assert sleeps == [4.0]
    assert len(result["segments"]) == 1


def test_a_used_up_daily_allowance_fails_at_once_and_says_when_it_resets(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    cloudflare = _Cloudflare(
        _error(429, 3036, "You have used up your daily free allocation")
    )
    sleeps: list[float] = []

    with pytest.raises(TranscriptionError) as caught:
        _engine(cloudflare, sleeps).transcribe(path, CONFIG)

    assert sleeps == []
    assert len(cloudflare.requests) == 1
    assert str(caught.value) == (
        "Transcription failed (Cloudflare Workers AI): the free daily Workers AI "
        "allowance is used up (HTTP 429) (window 1 of 1). It resets at 00:00 UTC. "
        "Retry processing then, or move the Cloudflare account to the Workers "
        "Paid plan."
    )


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (
            _error(401, 10000, f"Authentication error {TOKEN}"),
            "Cloudflare refused the request (HTTP 401): Authentication error *** "
            "(code 10000) (window 1 of 1). Check CF_WORKERS_AI_TOKEN in .env",
        ),
        (
            _error(403, 5035, "This model requires a Workers Paid plan"),
            "Cloudflare runs this model on the Workers Paid plan only (HTTP 403, "
            "code 5035) (window 1 of 1). Move the Cloudflare account to the "
            "Workers Paid plan, or choose another model",
        ),
        (
            _error(404, 7003, "Could not route to /accounts"),
            "Cloudflare does not know the account or the model (HTTP 404): Could "
            "not route to /accounts (code 7003) (window 1 of 1). Check the "
            "account ID and model",
        ),
        (
            _error(400, 5007, "No such model"),
            "Cloudflare refused the request (HTTP 400): No such model (code 5007)",
        ),
        (
            {
                "result": None,
                "success": False,
                "errors": [{"code": 3010, "message": "Invalid input"}],
            },
            "Cloudflare could not transcribe the audio: Invalid input (code 3010)",
        ),
        (httpx.Response(413, text="too big"), "refused a 0.1 MB request as too large"),
        ({"result": {"text": "Hello there."}}, "the answer has no segments"),
        (httpx.Response(200, text="<html>"), "Cloudflare's answer is not JSON"),
    ],
    ids=[
        "token",
        "paid-plan-model",
        "account",
        "model",
        "envelope",
        "too-large",
        "no-segments",
        "not-json",
    ],
)
def test_a_refused_window_fails_the_recording_with_cloudflares_reason(
    tmp_path, caplog, answer, expected
):
    path = _wav(tmp_path, [(0, 10, True)])
    cloudflare = _Cloudflare(answer)

    with caplog.at_level(logging.DEBUG), pytest.raises(TranscriptionError) as caught:
        _engine(cloudflare).transcribe(path, CONFIG)

    assert len(cloudflare.requests) == 1
    assert expected in str(caught.value)
    assert TOKEN not in str(caught.value)
    assert TOKEN not in caplog.text
    assert "Hello" not in caplog.text


def test_without_the_token_nothing_is_sent(tmp_path, monkeypatch):
    monkeypatch.delenv(CLOUDFLARE_KEY_ENV)
    path = _wav(tmp_path, [(0, 10, True)])
    cloudflare = _Cloudflare(_envelope())

    with pytest.raises(TranscriptionError, match="CF_WORKERS_AI_TOKEN is not set"):
        _engine(cloudflare).transcribe(path, CONFIG)

    assert cloudflare.requests == []


def test_a_host_that_resolves_to_a_private_address_gets_no_audio(tmp_path, monkeypatch):
    _resolve_to(monkeypatch, "10.0.0.5")
    path = _wav(tmp_path, [(0, 10, True)])
    cloudflare = _Cloudflare(_envelope())

    with pytest.raises(TranscriptionError, match="Private or reserved"):
        _engine(cloudflare).transcribe(path, CONFIG)

    assert cloudflare.requests == []


# --- Test connection ------------------------------------------------------------------


def test_the_probe_sends_a_second_of_silence_once():
    cloudflare = _Cloudflare(_envelope({"text": "", "segments": [], "vtt": "WEBVTT"}))

    result = _probe(cloudflare)

    assert result["ok"] is True
    assert result["message"].startswith("Cloudflare Workers AI answered.")
    assert cloudflare.requests[0]["duration"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            httpx.Response(503, json={}),
            "Cloudflare failed (HTTP 503). Try again later.",
        ),
        (
            {"result": {"response": "Hi"}, "success": True},
            "Cloudflare Workers AI answered, but the answer is not a transcription.",
        ),
        (
            # @cf/openai/whisper and whisper-tiny-en: words, but no segments.
            _envelope({"text": "", "word_count": 0, "words": [], "vtt": "WEBVTT"}),
            "Cloudflare Workers AI answered, but the answer has no segments; choose "
            "a Whisper model that gives them, such as "
            "@cf/openai/whisper-large-v3-turbo.",
        ),
    ],
    ids=["server-error", "not-a-transcription", "words-without-segments"],
)
def test_the_probe_makes_one_attempt_and_says_what_failed(answer, message):
    cloudflare = _Cloudflare(answer)

    result = _probe(cloudflare)

    assert len(cloudflare.requests) == 1
    assert result == {"ok": False, "message": message, "word_timestamps": None}


def test_the_probe_names_the_missing_token_and_the_missing_account(monkeypatch):
    cloudflare = _Cloudflare(_envelope())

    assert (
        "account ID"
        in _probe(cloudflare, {**CONFIG, CLOUDFLARE_ACCOUNT_KEY: ""})["message"]
    )
    monkeypatch.delenv(CLOUDFLARE_KEY_ENV)
    assert _probe(cloudflare)["message"] == (
        "CF_WORKERS_AI_TOKEN is not set. Put the Cloudflare Workers AI token in "
        ".env and run docker compose up -d."
    )
    assert cloudflare.requests == []
