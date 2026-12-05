"""The transcription endpoint engine against a fake HTTP transport (#1086).

No request leaves the process: every test hands the engine an
``httpx.MockTransport`` that answers as an OpenAI-compatible server would, and
a sleep that records its waits instead of taking them.
"""

from __future__ import annotations

import io
import json
import logging
import socket
from email.parser import BytesParser
from email.policy import HTTP
from pathlib import Path

import httpx
import numpy as np
import pytest
import soundfile

from backend.processing import transcribe as transcribe_module
from backend.processing.engines import openai_compatible_engine as engine_module
from backend.processing.engines.endpoint_engine import MAX_ATTEMPTS, probe_endpoint
from backend.processing.engines.errors import TranscriptionError
from backend.processing.engines.openai_compatible_engine import (
    OpenAICompatibleEngine,
)
from backend.utils.transcription_endpoint import (
    API_KEY_ENV,
    ENDPOINT_ENGINE,
    MODEL_KEY,
    OVH,
    OVH_BASE_URL,
    OVH_KEY_ENV,
    OVH_MODEL_KEY,
    PROVIDER_KEY,
    URL_KEY,
)

# A documentation address: the mock transport answers it, nothing resolves it.
BASE = "http://192.0.2.10/v1"
KEY = "sk-endpoint-test-0123456789"
RATE = 4000

CONFIG = {
    URL_KEY: BASE,
    MODEL_KEY: "whisper-1",
    "transcription_language": "auto",
    "transcription_backend": ENDPOINT_ENGINE,
}

SEGMENT = {"start": 1.0, "end": 2.0, "text": " Hello there."}
WORDS = [
    {"word": "Hello", "start": 1.0, "end": 1.4},
    {"word": "there", "start": 1.5, "end": 1.9},
]


@pytest.fixture(autouse=True)
def _no_key(monkeypatch):
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    monkeypatch.delenv(OVH_KEY_ENV, raising=False)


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


class _Endpoint:
    """Records each request and answers with the next queued response."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = request.read()
        message = BytesParser(policy=HTTP).parsebytes(
            b"Content-Type: "
            + request.headers["content-type"].encode()
            + b"\r\n\r\n"
            + body
        )
        fields: dict[str, list[str]] = {}
        duration = None
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True) or b""
            if name == "file":
                info = soundfile.info(io.BytesIO(payload))
                duration = info.frames / info.samplerate
            else:
                fields.setdefault(name, []).append(payload.decode())
        self.requests.append(
            {
                "url": str(request.url),
                "authorization": request.headers.get("authorization"),
                "fields": fields,
                "duration": duration,
            }
        )
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)


def _engine(endpoint: _Endpoint, sleeps: list[float] | None = None):
    waits = sleeps if sleeps is not None else []
    return OpenAICompatibleEngine(
        transport=httpx.MockTransport(endpoint), sleep=waits.append
    )


def _answer(language: str = "english", words: bool = True) -> dict:
    answer = {"language": language, "text": "Hello there.", "segments": [SEGMENT]}
    if words:
        answer["words"] = WORDS
    return answer


# --- windows -------------------------------------------------------------------


def test_long_audio_goes_in_windows_cut_at_pauses_with_their_offsets(tmp_path):
    path = _wav(
        tmp_path,
        [
            (0, 250, True),
            (250, 251, False),
            (251, 480, True),
            (480, 481, False),
            (481, 700, True),
        ],
    )
    endpoint = _Endpoint(_answer())

    result = _engine(endpoint).transcribe(path, CONFIG)

    assert len(endpoint.requests) == 3
    assert all(r["duration"] <= engine_module.WINDOW_S for r in endpoint.requests)
    # Each window opens half a second before its first sound: 0, 250.5, 480.5.
    starts = [segment["start"] for segment in result["segments"]]
    assert starts == pytest.approx([1.0, 251.5, 481.5])
    words = [segment["words"] for segment in result["segments"]]
    assert [w["start"] for w in words[2]] == pytest.approx([481.5, 482.0])
    # The words carry the text's punctuation, which OpenAI's word list drops.
    assert [w["word"] for w in words[0]] == [" Hello", " there."]
    assert result["text"] == "Hello there. Hello there. Hello there."


def test_a_silent_window_is_not_sent(tmp_path):
    path = _wav(tmp_path, [(0, 100, True), (100, 350, False)])
    endpoint = _Endpoint(_answer())

    result = _engine(endpoint).transcribe(path, CONFIG)

    assert len(endpoint.requests) == 1
    # Trimmed to the sound and half a second after it.
    assert endpoint.requests[0]["duration"] == pytest.approx(100.5)
    assert len(result["segments"]) == 1


def test_a_recording_of_silence_sends_nothing(tmp_path):
    path = _wav(tmp_path, [(0, 30, False)])
    endpoint = _Endpoint(_answer())

    result = _engine(endpoint).transcribe(path, CONFIG)

    assert endpoint.requests == []
    assert result == {"text": "", "language": None, "segments": []}


# --- the request -------------------------------------------------------------------


def test_every_request_asks_for_verbose_json_with_both_granularities(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(API_KEY_ENV, KEY)
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(_answer())

    _engine(endpoint).transcribe(path, {**CONFIG, "transcription_language": "fr"})

    request = endpoint.requests[0]
    assert request["url"] == f"{BASE}/audio/transcriptions"
    assert request["authorization"] == f"Bearer {KEY}"
    assert request["fields"] == {
        "model": ["whisper-1"],
        "response_format": ["verbose_json"],
        "timestamp_granularities[]": ["segment", "word"],
        "language": ["fr"],
    }


def test_a_keyless_server_gets_no_authorization_header(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(_answer())

    _engine(endpoint).transcribe(path, CONFIG)

    assert endpoint.requests[0]["authorization"] is None
    assert "language" not in endpoint.requests[0]["fields"]


def test_the_first_language_heard_is_kept_for_the_other_windows(tmp_path):
    path = _wav(tmp_path, [(0, 250, True), (250, 251, False), (251, 400, True)])
    endpoint = _Endpoint(_answer(language="french"), _answer(language="german"))

    result = _engine(endpoint).transcribe(path, CONFIG)

    assert "language" not in endpoint.requests[0]["fields"]
    assert endpoint.requests[1]["fields"]["language"] == ["fr"]
    assert result["language"] == "fr"


def test_an_endpoint_that_refuses_the_granularities_is_asked_once_without(
    tmp_path,
):
    path = _wav(tmp_path, [(0, 250, True), (250, 251, False), (251, 400, True)])
    refused = httpx.Response(
        400, json={"error": {"message": "Unrecognized request argument"}}
    )
    endpoint = _Endpoint(refused, _answer(words=False))

    result = _engine(endpoint).transcribe(path, CONFIG)

    sent = [r["fields"].get("timestamp_granularities[]") for r in endpoint.requests]
    assert sent == [["segment", "word"], None, None]
    # No words came back, so the dispatcher's forced aligner times them.
    assert all("words" not in segment for segment in result["segments"])


# --- retries and failures -------------------------------------------------------------


def test_a_rate_limit_is_retried_after_the_wait_it_asks_for(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    limited = httpx.Response(429, headers={"Retry-After": "7"}, json={})
    endpoint = _Endpoint(limited, _answer())
    sleeps: list[float] = []

    result = _engine(endpoint, sleeps).transcribe(path, CONFIG)

    assert sleeps == [7.0]
    assert len(result["segments"]) == 1


def test_server_errors_back_off_then_fail_the_recording_clearly(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(httpx.Response(503, json={}))
    sleeps: list[float] = []

    with pytest.raises(TranscriptionError) as caught:
        _engine(endpoint, sleeps).transcribe(path, CONFIG)

    assert sleeps == [2.0, 10.0, 30.0]
    assert len(endpoint.requests) == MAX_ATTEMPTS
    assert str(caught.value) == (
        "Transcription failed (OpenAI-compatible service): the endpoint failed "
        "(4 attempts) (HTTP 503) (window 1 of 1). Retry processing later."
    )


@pytest.mark.parametrize("status", [408, 500, 502, 504, 507, 520, 522, 524, 599])
def test_every_passing_server_failure_is_retried(tmp_path, status):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(httpx.Response(status, json={}), _answer())
    sleeps: list[float] = []

    result = _engine(endpoint, sleeps).transcribe(path, CONFIG)

    assert sleeps == [2.0]
    assert len(result["segments"]) == 1


@pytest.mark.parametrize("status", [501, 505, 511])
def test_a_server_status_a_wait_will_not_change_fails_at_once(tmp_path, status):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(httpx.Response(status, json={"error": "Not supported"}))
    sleeps: list[float] = []

    with pytest.raises(
        TranscriptionError,
        match=rf"refused the request \(HTTP {status}\): Not supported",
    ):
        _engine(endpoint, sleeps).transcribe(path, CONFIG)

    assert sleeps == []
    assert len(endpoint.requests) == 1


def test_a_proxy_that_gets_no_answer_is_named_with_its_time_limit(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(httpx.Response(524, text="A timeout occurred"))

    with pytest.raises(TranscriptionError) as caught:
        _engine(endpoint).transcribe(path, CONFIG)

    assert len(endpoint.requests) == MAX_ATTEMPTS
    assert str(caught.value) == (
        "Transcription failed (OpenAI-compatible service): a proxy in front of "
        "the endpoint got no answer from it (4 attempts) (HTTP 524) (window 1 of "
        "1). Check that the server is running and that it answers a five-minute "
        "window within the proxy's time limit, 100 s on Cloudflare."
    )


def test_a_lost_connection_is_retried_then_named(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(httpx.ConnectError("refused"))

    with pytest.raises(
        TranscriptionError,
        match=r"could not reach the endpoint \(4 attempts\) \(ConnectError\)",
    ):
        _engine(endpoint).transcribe(path, CONFIG)


def test_a_timeout_says_how_long_it_waited(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(httpx.ReadTimeout("slow"))

    with pytest.raises(
        TranscriptionError, match=r"did not answer within 300 s \(4 attempts\)"
    ):
        _engine(endpoint).transcribe(path, CONFIG)


def test_a_refused_key_names_the_setting_and_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, KEY)
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(httpx.Response(401, json={"error": {"message": KEY}}))

    with pytest.raises(TranscriptionError) as caught:
        _engine(endpoint).transcribe(path, CONFIG)

    assert len(endpoint.requests) == 1
    assert "the endpoint refused the API key (HTTP 401)" in str(caught.value)
    assert f"Check {API_KEY_ENV} in .env." in str(caught.value)
    assert KEY not in str(caught.value)


def test_an_error_answer_is_quoted_without_the_key(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv(API_KEY_ENV, KEY)
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(
        httpx.Response(400, json={"error": {"message": f"bad   request {KEY}"}})
    )

    with caplog.at_level(logging.DEBUG), pytest.raises(TranscriptionError) as caught:
        _engine(endpoint).transcribe(path, CONFIG)

    assert "refused the request (HTTP 400): bad request ***" in str(caught.value)
    assert KEY not in str(caught.value)
    assert KEY not in caplog.text
    assert "Hello" not in caplog.text


def test_a_too_large_upload_says_so(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(httpx.Response(413, text="too big"))

    with pytest.raises(
        TranscriptionError, match=r"refused a 0\.\d MB upload as too large \(HTTP 413\)"
    ):
        _engine(endpoint).transcribe(path, CONFIG)


def test_an_answer_that_is_not_json_fails_clearly(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(httpx.Response(200, text="<html>login</html>"))

    with pytest.raises(TranscriptionError, match="answer is not JSON"):
        _engine(endpoint).transcribe(path, CONFIG)


def test_an_answer_without_timestamps_fails_clearly(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint({"text": "Hello there."})

    with pytest.raises(TranscriptionError, match="verbose_json"):
        _engine(endpoint).transcribe(path, CONFIG)


def test_missing_settings_fail_before_any_request(tmp_path):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(_answer())

    with pytest.raises(TranscriptionError, match="no address or no model"):
        _engine(endpoint).transcribe(path, {**CONFIG, MODEL_KEY: ""})

    assert endpoint.requests == []


# --- the dispatcher -------------------------------------------------------------------


def test_the_dispatcher_runs_the_endpoint_and_aligns_only_wordless_segments(
    tmp_path, monkeypatch
):
    from backend.processing import forced_alignment

    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(
        {
            "language": "en",
            "text": "Hello there. Bye.",
            "segments": [SEGMENT, {"start": 3.0, "end": 4.0, "text": " Bye."}],
            "words": WORDS,
        }
    )
    monkeypatch.setitem(
        transcribe_module._ENGINE_REGISTRY, ENDPOINT_ENGINE, _engine(endpoint)
    )
    aligned: list[str] = []

    def fake_aligned_segment(segment, audio_file, language):
        aligned.append(segment["text"])
        return {**segment, "words": []}

    monkeypatch.setattr(forced_alignment, "_aligned_segment", fake_aligned_segment)

    result = transcribe_module.transcribe_audio(path, CONFIG)

    assert aligned == [" Bye."]
    assert [w["word"] for w in result["segments"][0]["words"]] == [" Hello", " there."]


# --- Test connection -------------------------------------------------------------------


def _probe(endpoint: _Endpoint, config: dict | None = None) -> dict:
    return probe_endpoint(config or CONFIG, transport=httpx.MockTransport(endpoint))


def test_the_probe_sends_one_second_of_silence_and_reports_word_timings():
    endpoint = _Endpoint({"text": "", "segments": [], "words": []})

    result = _probe(endpoint)

    assert result == {
        "ok": True,
        "message": "The endpoint answered with word timings.",
        "word_timestamps": True,
    }
    assert endpoint.requests[0]["duration"] == pytest.approx(1.0)


def test_the_probe_reports_an_endpoint_that_refuses_word_timings():
    endpoint = _Endpoint(
        httpx.Response(422, json={"detail": "no"}), {"text": "", "segments": []}
    )

    result = _probe(endpoint)

    assert result["ok"] is True
    assert result["word_timestamps"] is False
    assert "forced aligner" in result["message"]


def test_the_probe_makes_one_attempt_and_says_what_failed():
    endpoint = _Endpoint(httpx.Response(503, json={}))

    result = _probe(endpoint)

    assert len(endpoint.requests) == 1
    assert result == {
        "ok": False,
        "message": "The endpoint failed (HTTP 503). Try again later.",
        "word_timestamps": None,
    }


def test_the_probe_names_the_key_setting_on_a_refused_key():
    result = _probe(_Endpoint(httpx.Response(401, json={})))

    assert result["ok"] is False
    assert result["message"] == (
        f"The endpoint refused the API key (HTTP 401). Check {API_KEY_ENV} in .env."
    )


def test_the_probe_needs_the_saved_settings():
    endpoint = _Endpoint(_answer())

    result = _probe(endpoint, {URL_KEY: "", MODEL_KEY: ""})

    assert result["ok"] is False
    assert "no address or no model" in result["message"]
    assert endpoint.requests == []


def test_the_probe_refuses_an_answer_that_is_not_a_transcription():
    result = _probe(_Endpoint({"object": "list", "data": []}))

    assert result["ok"] is False
    assert "not with a transcription" in result["message"]


def test_nothing_is_logged_that_holds_the_text(tmp_path, caplog):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(_answer())

    with caplog.at_level(logging.DEBUG):
        _engine(endpoint).transcribe(path, CONFIG)

    assert "Hello" not in caplog.text
    assert json.dumps(WORDS) not in caplog.text


# --- OVHcloud AI Endpoints (#1150) -----------------------------------------------

OVH_CONFIG = {
    PROVIDER_KEY: OVH,
    OVH_MODEL_KEY: "whisper-large-v3-turbo",
    # The generic provider's address, left from before: OVHcloud never uses it.
    URL_KEY: BASE,
    "transcription_language": "auto",
}


@pytest.fixture
def _public_resolver(monkeypatch):
    """OVHcloud's fixed host resolves to a public address; nothing is looked up."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("51.68.1.10", 0))
        ],
    )


def _ovh(endpoint: _Endpoint) -> OpenAICompatibleEngine:
    return OpenAICompatibleEngine(
        OVH, transport=httpx.MockTransport(endpoint), sleep=lambda _: None
    )


def test_ovh_goes_to_its_fixed_address_with_its_own_key(
    tmp_path, monkeypatch, _public_resolver
):
    monkeypatch.setenv(OVH_KEY_ENV, KEY)
    monkeypatch.setenv(API_KEY_ENV, "sk-generic-key")
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(_answer())

    result = _ovh(endpoint).transcribe(path, OVH_CONFIG)

    request = endpoint.requests[0]
    assert request["url"] == f"{OVH_BASE_URL}/audio/transcriptions"
    assert request["authorization"] == f"Bearer {KEY}"
    assert request["fields"]["model"] == ["whisper-large-v3-turbo"]
    assert len(result["segments"]) == 1


def test_ovh_without_its_key_fails_before_any_request(tmp_path, _public_resolver):
    path = _wav(tmp_path, [(0, 10, True)])
    endpoint = _Endpoint(_answer())

    with pytest.raises(TranscriptionError) as caught:
        _ovh(endpoint).transcribe(path, OVH_CONFIG)

    assert str(caught.value) == (
        "Transcription failed (OVHcloud AI Endpoints): OVH_AI_ENDPOINTS_TOKEN is "
        "not set. Put the OVHcloud AI Endpoints token in .env and run "
        "docker compose up -d."
    )
    assert endpoint.requests == []
    assert _probe(endpoint, OVH_CONFIG)["message"].startswith(
        "OVH_AI_ENDPOINTS_TOKEN is not set."
    )


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "OVHcloud refused the API key (HTTP 401). Check OVH_AI_ENDPOINTS_TOKEN"),
        (404, "OVHcloud does not know the model (HTTP 404). Check the model in"),
    ],
)
def test_ovh_failures_name_what_to_check(monkeypatch, _public_resolver, status, reason):
    monkeypatch.setenv(OVH_KEY_ENV, KEY)

    result = _probe(_Endpoint(httpx.Response(status, json={})), OVH_CONFIG)

    assert result["ok"] is False
    assert result["message"].startswith(reason)
