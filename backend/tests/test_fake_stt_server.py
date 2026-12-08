"""scripts/dev/fake_stt_server.py stands in for a speech-to-text API (#1086).

Each test runs Nojoin's real endpoint engine against the fake server on
loopback, so an answer the engine misreads, or a request the server would
refuse, fails here before it fails an end-to-end run.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest
import soundfile

from backend.processing.engines.endpoint_engine import probe_endpoint
from backend.processing.engines.errors import TranscriptionError
from backend.processing.engines.openai_compatible_engine import OpenAICompatibleEngine
from backend.utils.transcription_endpoint import API_KEY_ENV, MODEL_KEY, URL_KEY

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "dev"
KEY = "fake-stt-key-0123456789"
RATE = 16000


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(
        f"nojoin_{name}", SCRIPTS / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fake = _load_script("fake_stt_server")


@contextmanager
def _serving(**options):
    server = fake.build_server("127.0.0.1", 0, **options)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def fake_stt_url(monkeypatch):
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    with _serving(retry_after=0) as url:
        yield url


def _wav(tmp_path: Path, seconds: float) -> str:
    rng = np.random.default_rng(3)
    audio = rng.uniform(-0.05, 0.05, int(seconds * RATE)).astype(np.float32)
    path = tmp_path / "meeting.wav"
    soundfile.write(path, audio, RATE, subtype="PCM_16")
    return str(path)


def _transcribe(url: str, path: str, model: str, sleeps: list | None = None) -> dict:
    engine = OpenAICompatibleEngine(sleep=(sleeps if sleeps is not None else []).append)
    return engine.transcribe(
        path, {URL_KEY: url, MODEL_KEY: model, "transcription_language": "auto"}
    )


def test_openai_shaped_words_come_back_punctuated(fake_stt_url, tmp_path):
    result = _transcribe(fake_stt_url, _wav(tmp_path, 12), "fake-stt")

    assert result["language"] == "en"
    assert [s["start"] for s in result["segments"]] == pytest.approx([0.2, 5.2, 10.2])
    words = result["segments"][1]["words"]
    assert words[0]["word"] == " It"
    assert words[-1]["word"] == " same."
    assert all(w["start"] is not None for w in words)


def test_faster_whisper_shaped_words_come_back_too(fake_stt_url, tmp_path):
    result = _transcribe(fake_stt_url, _wav(tmp_path, 5), "fake-stt-segment-words")

    (segment,) = result["segments"]
    assert segment["words"][-1]["word"] == " server."


def test_a_refused_granularity_leaves_the_words_to_the_aligner(fake_stt_url, tmp_path):
    result = _transcribe(fake_stt_url, _wav(tmp_path, 5), "fake-stt-no-granularities")

    (segment,) = result["segments"]
    assert "words" not in segment
    assert segment["text"].strip().startswith("This transcript")


def test_a_text_only_answer_fails_the_recording(fake_stt_url, tmp_path):
    with pytest.raises(TranscriptionError, match="verbose_json"):
        _transcribe(fake_stt_url, _wav(tmp_path, 5), "fake-stt-text")


def test_a_rate_limit_that_never_lifts_fails_after_four_attempts(
    fake_stt_url, tmp_path
):
    sleeps: list[float] = []

    with pytest.raises(TranscriptionError, match="rate limiting requests"):
        _transcribe(fake_stt_url, _wav(tmp_path, 5), "fake-stt-429", sleeps)

    assert sleeps == [0.0, 0.0, 0.0]


def test_an_unknown_model_is_named_as_such(fake_stt_url, tmp_path):
    with pytest.raises(TranscriptionError, match="HTTP 404"):
        _transcribe(fake_stt_url, _wav(tmp_path, 5), "no-such-model")


def test_the_key_is_checked_when_the_server_has_one(monkeypatch, tmp_path):
    path = _wav(tmp_path, 5)
    with _serving(api_key=KEY) as url:
        monkeypatch.delenv(API_KEY_ENV, raising=False)
        with pytest.raises(TranscriptionError, match="HTTP 401"):
            _transcribe(url, path, "fake-stt")

        monkeypatch.setenv(API_KEY_ENV, KEY)
        assert _transcribe(url, path, "fake-stt")["segments"]


def test_an_upload_over_the_limit_is_refused(fake_stt_url, tmp_path, monkeypatch):
    monkeypatch.setattr(fake, "MAX_UPLOAD_BYTES", 1000)

    with pytest.raises(TranscriptionError, match="too large"):
        _transcribe(fake_stt_url, _wav(tmp_path, 5), "fake-stt")


def test_test_connection_gets_no_speech_from_silence(fake_stt_url):
    result = probe_endpoint({URL_KEY: fake_stt_url, MODEL_KEY: "fake-stt"})

    assert result == {
        "ok": True,
        "message": "The endpoint answered with word timings.",
        "word_timestamps": True,
    }


def test_the_models_are_listed(fake_stt_url):
    with urllib.request.urlopen(f"{fake_stt_url}/models", timeout=5) as response:
        listed = json.loads(response.read())

    assert [model["id"] for model in listed["data"]] == list(fake.MODELS)


def test_the_answer_is_the_same_every_time():
    first = fake.transcription("fake-stt", 30.0, False, None)

    assert first == fake.transcription("fake-stt", 30.0, False, None)
    assert len(first["segments"]) == 6
    assert fake.transcription("fake-stt", 30.0, True, None)["segments"] == []


def test_the_provider_check_reports_the_answer_but_never_the_key(
    monkeypatch, tmp_path, capsys
):
    check = _load_script("check_transcription_provider")
    # 48 kHz stereo, so the check's own resampling to 16 kHz mono runs too.
    rng = np.random.default_rng(5)
    path = tmp_path / "clip.wav"
    soundfile.write(
        path, rng.uniform(-0.05, 0.05, (12 * 48000, 2)), 48000, subtype="PCM_16"
    )
    monkeypatch.setenv(API_KEY_ENV, KEY)
    with _serving(api_key=KEY) as url:
        code = check.main(
            ["--provider", "openai_compatible", "--url", url, "--model", "fake-stt"]
            + ["--audio", str(path)]
        )

    out = capsys.readouterr()
    assert code == 0, out.err
    assert "segments: 3" in out.out
    assert "words: 0" not in out.out
    assert KEY not in out.out + out.err


def test_the_provider_check_sends_a_clip_as_live_captions_would(
    monkeypatch, tmp_path, capsys
):
    check = _load_script("check_transcription_provider")
    path = tmp_path / "clip.wav"
    soundfile.write(
        path, np.random.default_rng(6).uniform(-0.05, 0.05, 12 * RATE), RATE
    )
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    with _serving() as url:
        code = check.main(
            ["--provider", "openai_compatible", "--url", url, "--model", "fake-stt"]
            + ["--audio", str(path), "--live"]
        )

    out = capsys.readouterr()
    assert code == 0, out.err
    # A request for each 2 s of the 12 s clip, each with up to 5 s before it.
    assert "requests: 6" in out.out
    assert "answers with word timings: 6 of 6" in out.out
    assert "audio sent per second of clip: 2.75" in out.out
