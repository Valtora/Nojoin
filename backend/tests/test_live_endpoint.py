"""Live captions through the transcription endpoint (#1143).

The engine's live request runs against ``httpx.MockTransport``; the lane's
route, backoff and notices run against a fake engine. No request leaves the
process, and no model is loaded or downloaded.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest
import torch

from backend.processing import live_endpoint, live_transcribe, transcribe
from backend.processing.engines.base import CAPTURE_LANGUAGE
from backend.processing.engines.cloudflare_engine import CloudflareEngine
from backend.processing.engines.endpoint_engine import EndpointFailure
from backend.processing.engines.openai_compatible_engine import (
    OpenAICompatibleEngine,
)
from backend.processing.live_endpoint import (
    ENDPOINT_CAPTURE,
    STATE_KEY,
    caption_notice,
    plan_live_captions,
    settings_fingerprint,
)
from backend.processing.live_state import read_live_state, write_live_state
from backend.tests.test_cloudflare_engine import (
    ACCOUNT,
    MODEL,
    TOKEN,
    _Cloudflare,
    _envelope,
    _error,
    _resolve_to,
)
from backend.tests.test_openai_compatible_engine import _Endpoint
from backend.utils.transcription_endpoint import (
    API_KEY_ENV,
    CLOUDFLARE,
    CLOUDFLARE_ACCOUNT_KEY,
    CLOUDFLARE_KEY_ENV,
    CLOUDFLARE_MODEL_KEY,
    ENABLED_KEY,
    LIVE_ENABLED_KEY,
    MODEL_KEY,
    OPENAI_COMPATIBLE,
    PROVIDER_KEY,
    URL_KEY,
)

RATE = 16000
BASE = "http://192.0.2.10/v1"

INSTALL = {
    ENABLED_KEY: False,
    LIVE_ENABLED_KEY: True,
    PROVIDER_KEY: OPENAI_COMPATIBLE,
    URL_KEY: BASE,
    MODEL_KEY: "whisper-1",
}

ANSWER = {
    "language": "english",
    "text": "Hello there.",
    "segments": [{"start": 0.2, "end": 1.0, "text": " Hello there."}],
    "words": [
        {"word": "Hello", "start": 0.2, "end": 0.5},
        {"word": "there", "start": 0.6, "end": 0.9},
    ],
}


@pytest.fixture(autouse=True)
def _no_key(monkeypatch):
    monkeypatch.delenv(API_KEY_ENV, raising=False)


def _noise(seconds: float) -> np.ndarray:
    rng = np.random.default_rng(3)
    return rng.uniform(-0.05, 0.05, int(seconds * RATE)).astype(np.float32)


def _openai(endpoint: _Endpoint, sleeps: list[float] | None = None):
    waits = sleeps if sleeps is not None else []
    return OpenAICompatibleEngine(
        transport=httpx.MockTransport(endpoint), sleep=waits.append
    )


def _live_config(**extra: Any) -> dict:
    return {**INSTALL, "transcription_language": "auto", **extra}


# --- the engine's live request ---------------------------------------------------


def test_a_live_clip_goes_in_one_request_and_comes_back_in_clip_time():
    endpoint = _Endpoint(ANSWER)
    audio = np.concatenate([np.zeros(2 * RATE, np.float32), _noise(3)])

    result = _openai(endpoint).transcribe_live(audio, RATE, _live_config())

    (request,) = endpoint.requests
    # Trimmed to the sound, with half a second before it.
    assert request["duration"] == pytest.approx(3.5)
    assert request["fields"]["model"] == ["whisper-1"]
    assert "language" not in request["fields"]
    assert result["text"] == "Hello there."
    assert result["language"] == "en"
    (segment,) = result["segments"]
    assert segment["start"] == pytest.approx(1.7)
    assert [w["start"] for w in segment["words"]] == pytest.approx([1.7, 2.1])


def test_a_live_request_makes_one_attempt_and_keeps_its_connection():
    endpoint = _Endpoint(httpx.Response(503), ANSWER)
    sleeps: list[float] = []
    engine = _openai(endpoint, sleeps)

    with pytest.raises(EndpointFailure) as caught:
        engine.transcribe_live(_noise(2), RATE, _live_config())
    client = engine._live[1]
    engine.transcribe_live(_noise(2), RATE, _live_config())

    assert caught.value.kind == "unavailable" and not caught.value.stop
    assert len(endpoint.requests) == 2 and sleeps == []
    assert engine._live[1] is client
    # New settings open a new client; release closes it.
    engine.transcribe_live(_noise(2), RATE, _live_config(**{MODEL_KEY: "w-2"}))
    assert engine._live[1] is not client
    engine.release()
    assert engine._live is None


def test_a_rate_limit_carries_the_wait_it_asked_for():
    endpoint = _Endpoint(httpx.Response(429, headers={"Retry-After": "40"}))

    with pytest.raises(EndpointFailure) as caught:
        _openai(endpoint).transcribe_live(_noise(2), RATE, _live_config())

    assert caught.value.kind == "rate_limit"
    assert caught.value.retry_after_s == pytest.approx(40)


def test_a_set_language_is_sent_and_otherwise_the_pinned_one():
    endpoint = _Endpoint(ANSWER)
    engine = _openai(endpoint)

    engine.transcribe_live(_noise(2), RATE, _live_config(**{CAPTURE_LANGUAGE: "de"}))
    engine.transcribe_live(
        _noise(2),
        RATE,
        _live_config(**{CAPTURE_LANGUAGE: "de", "transcription_language": "fr"}),
    )

    assert [r["fields"]["language"] for r in endpoint.requests] == [["de"], ["fr"]]


def test_a_silent_clip_is_not_sent():
    endpoint = _Endpoint(ANSWER)

    result = _openai(endpoint).transcribe_live(
        np.zeros(RATE, np.float32), RATE, _live_config()
    )

    assert endpoint.requests == []
    assert result == {"text": "", "language": None, "segments": []}


CLOUDFLARE_CONFIG = {
    PROVIDER_KEY: CLOUDFLARE,
    CLOUDFLARE_ACCOUNT_KEY: ACCOUNT,
    CLOUDFLARE_MODEL_KEY: MODEL,
    "transcription_language": "auto",
}


@pytest.mark.parametrize(
    ("answer", "kind", "stop"),
    [
        (_error(401, 10000, "Authentication error"), "auth", True),
        (
            _error(403, 5035, "This model requires a Workers Paid plan"),
            "paid_plan",
            True,
        ),
        (
            _error(429, 3036, "You have used up your daily free allocation"),
            "allowance",
            True,
        ),
        (_error(404, 7003, "Could not route"), "unknown_model", True),
        (_error(400, 5007, "No such model"), "refused", False),
        (httpx.Response(200, text="<html>"), "bad_response", True),
        ({"result": {"text": "Hi."}}, "bad_response", True),
        (_error(429, 3040, "Out of capacity"), "rate_limit", False),
        (httpx.Response(500), "unavailable", False),
    ],
    ids=[
        "auth",
        "paid-plan",
        "allowance",
        "model",
        "refused",
        "not-json",
        "no-segments",
        "capacity",
        "server-error",
    ],
)
def test_each_failure_says_whether_waiting_can_change_it(
    monkeypatch, answer, kind, stop
):
    monkeypatch.setenv(CLOUDFLARE_KEY_ENV, TOKEN)
    _resolve_to(monkeypatch, "104.16.132.229")
    cloudflare = _Cloudflare(answer)
    engine = CloudflareEngine(
        transport=httpx.MockTransport(cloudflare), sleep=[].append
    )

    with pytest.raises(EndpointFailure) as caught:
        engine.transcribe_live(_noise(2), RATE, CLOUDFLARE_CONFIG)

    assert (caught.value.kind, caught.value.stop) == (kind, stop)
    assert len(cloudflare.requests) == 1


def test_a_missing_token_or_a_private_address_stops_before_any_audio(monkeypatch):
    cloudflare = _Cloudflare(_envelope())
    engine = CloudflareEngine(transport=httpx.MockTransport(cloudflare))
    monkeypatch.delenv(CLOUDFLARE_KEY_ENV, raising=False)

    with pytest.raises(EndpointFailure) as missing:
        engine.transcribe_live(_noise(2), RATE, CLOUDFLARE_CONFIG)
    monkeypatch.setenv(CLOUDFLARE_KEY_ENV, TOKEN)
    _resolve_to(monkeypatch, "10.0.0.5")
    with pytest.raises(EndpointFailure) as private:
        engine.transcribe_live(_noise(2), RATE, CLOUDFLARE_CONFIG)

    assert missing.value.kind == private.value.kind == "config"
    assert cloudflare.requests == []


# --- the lane's route ----------------------------------------------------------------


class _FakeEngine:
    """Answers or fails each live request in turn; records what it was sent."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[dict] = []

    def transcribe_live(self, audio, rate, config) -> dict:
        self.calls.append({"seconds": len(audio) / rate, "config": dict(config)})
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def lane(monkeypatch):
    """The install's settings, the fake engine and whether a model is on disk."""
    world = SimpleNamespace(
        install=dict(INSTALL), engine=_FakeEngine(ANSWER_IN_CLIP), on_disk=True
    )
    monkeypatch.setattr(
        live_endpoint, "config_manager", SimpleNamespace(get_all=lambda: world.install)
    )
    monkeypatch.setattr(transcribe, "transcription_engine", lambda name: world.engine)
    monkeypatch.setattr(
        live_endpoint, "local_model_on_disk", lambda config: world.on_disk
    )
    return world


# Two regions, 0.5-2.0 s and 3.0-5.0 s of the run, with no run-up: in the clip
# they are 0.0-1.5 s and 2.5-4.5 s.
REGIONS = [{"start": 0.5, "end": 2.0}, {"start": 3.0, "end": 5.0}]


def _word(text: str, start: float, end: float, at: int) -> dict:
    return {
        "word": text,
        "start": start,
        "end": end,
        "source_start": at,
        "source_end": at + len(text),
        "source_id": "x",
    }


ANSWER_IN_CLIP = {
    "text": "Good morning. Shall we?",
    "language": "en",
    "segments": [
        {
            "start": 0.2,
            "end": 3.9,
            "text": " Good morning. Shall we?",
            "words": [
                _word(" Good", 0.2, 0.5, 0),
                _word(" morning.", 0.6, 1.2, 5),
                _word(" Shall", 2.7, 3.1, 14),
                _word(" we?", 3.2, 3.9, 20),
            ],
        }
    ],
}


def _plan(state: dict, **config: Any):
    live_config = {
        "transcription_backend": "whisper",
        "transcription_language": "auto",
        "max_segment_s": 45.0,
        **config,
    }
    return plan_live_captions(7, 3, state, live_config), live_config


def _send(captions) -> dict:
    audio = torch.from_numpy(_noise(6))
    return captions.send(REGIONS, audio, torch.zeros(0), 0)


def test_a_capture_decides_at_its_first_run_and_keeps_it(lane):
    state: dict = {}
    captions, live_config = _plan(state)

    assert captions is not None and captions.route == "endpoint"
    assert state[STATE_KEY]["on"] is True and state[STATE_KEY]["token"]
    # Settling stays off, and no region is longer than one clip.
    assert live_config[ENDPOINT_CAPTURE] is True
    assert live_config["max_segment_s"] == 30.0

    local: dict = {}
    lane.install[LIVE_ENABLED_KEY] = False
    assert _plan(local)[0] is None
    lane.install[LIVE_ENABLED_KEY] = True
    # A capture that began on the local engine keeps it.
    assert _plan(local)[0] is None
    assert local[STATE_KEY] == {"on": False}


def test_a_capture_already_under_way_keeps_the_local_engine(lane):
    state = {"sequence_outcomes": {"0": {"outcome": "consumed"}}}

    assert _plan(state)[0] is None


def test_a_run_s_regions_go_in_one_request_and_come_back_one_each(lane):
    captions, _ = _plan({})

    results = _send(captions)

    (call,) = lane.engine.calls
    assert call["seconds"] == pytest.approx(4.5)
    assert call["config"][URL_KEY] == BASE
    assert [results[i]["text"] for i in (0, 1)] == ["Good morning.", "Shall we?"]
    assert results[1]["segments"][0]["start"] == pytest.approx(0.2)


def test_the_endpoint_settings_come_only_from_the_install(lane):
    captions, _ = _plan({}, **{URL_KEY: "http://owner.example.test/v1"})

    _send(captions)

    assert lane.engine.calls[0]["config"][URL_KEY] == BASE


def test_turning_the_switch_off_sends_nothing_from_the_next_run(lane):
    state: dict = {}
    _plan(state)
    lane.install[LIVE_ENABLED_KEY] = False

    captions, live_config = _plan(state)

    assert captions.route == "local"
    assert _send(captions) == {}
    assert lane.engine.calls == []
    # Still an endpoint capture: settling stays off.
    assert live_config[ENDPOINT_CAPTURE] is True
    # No notice while this server's engine writes them; one while they pause.
    assert (
        caption_notice(
            state[STATE_KEY], lane.install, viewer_is_admin=True, now=time.time()
        )
        is None
    )
    lane.on_disk = False
    _plan(state)
    notice = caption_notice(
        state[STATE_KEY], lane.install, viewer_is_admin=False, now=time.time()
    )
    assert notice["action"] == "stopped"
    assert notice["message"] == (
        "Live captions have stopped: the transcription endpoint was turned off "
        "for them, and this server has no transcription model downloaded to "
        "write them instead."
    )
    # Turned back on, the capture uses it again.
    lane.install[LIVE_ENABLED_KEY] = True
    assert _plan(state)[0].route == "endpoint"


def test_a_failure_backs_off_while_the_local_engine_stands_in(lane, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(live_endpoint.time, "time", lambda: now[0])
    lane.engine = _FakeEngine(
        EndpointFailure("down", kind="unavailable"),
        EndpointFailure("down", kind="unavailable"),
        EndpointFailure("slow down", kind="rate_limit", retry_after_s=200),
        ANSWER_IN_CLIP,
    )
    state: dict = {}

    captions, _ = _plan(state)
    assert _send(captions) == {}
    assert captions.route == "local"
    entry = state[STATE_KEY]
    assert (entry["failures"], entry["until"], entry["fallback"]) == (
        1,
        1030.0,
        "local",
    )

    now[0] = 1029.0
    captions, _ = _plan(state)
    assert captions.route == "local" and _send(captions) == {}
    assert len(lane.engine.calls) == 1

    now[0] = 1031.0
    _send(_plan(state)[0])
    assert state[STATE_KEY]["until"] == 1091.0  # 60 s after the second

    now[0] = 1092.0
    _send(_plan(state)[0])
    assert state[STATE_KEY]["until"] == 1292.0  # it asked for 200 s

    now[0] = 1293.0
    results = _send(_plan(state)[0])
    assert results[0]["text"] == "Good morning."
    assert set(state[STATE_KEY]) == {"on", "token", "provider", "model", "language"}


def test_a_stop_holds_until_the_settings_change_or_the_worker_restarts(
    lane, monkeypatch
):
    lane.engine = _FakeEngine(EndpointFailure("no key", kind="auth"), ANSWER_IN_CLIP)
    state: dict = {}
    _send(_plan(state)[0])
    assert state[STATE_KEY]["stopped"] is True

    lane.install = {**lane.install, MODEL_KEY: "whisper-1"}
    assert _plan(state)[0].route == "local"
    monkeypatch.setattr(live_endpoint, "_BOOT", "restarted")
    assert _plan(state)[0].route == "endpoint"

    _send(_plan(state)[0])
    lane.engine = _FakeEngine(EndpointFailure("gone", kind="unknown_model"))
    _send(_plan(state)[0])
    assert _plan(state)[0].route == "local"
    lane.install = {**lane.install, MODEL_KEY: "whisper-2"}
    assert _plan(state)[0].route == "endpoint"


def test_without_a_model_on_disk_captions_pause_and_nothing_loads(
    lane, monkeypatch, tmp_path
):
    lane.on_disk = False
    lane.engine = _FakeEngine(EndpointFailure("down", kind="unavailable"))
    local_calls: list[str] = []
    monkeypatch.setattr(
        transcribe,
        "transcribe_audio",
        lambda path, config=None: local_calls.append(path),
    )
    captions, live_config = _plan({})

    lines = _regions(captions, live_config, tmp_path)

    assert captions.paused and lines == [] and local_calls == []


def test_the_capture_s_language_is_pinned_after_three_answers(lane):
    state: dict = {}
    for _ in range(3):
        captions, _ = _plan(state)
        assert CAPTURE_LANGUAGE not in captions.config
        _send(captions)

    captions, _ = _plan(state)
    assert captions.config[CAPTURE_LANGUAGE] == "en"
    assert state[STATE_KEY]["language"] == {"code": "en", "count": 3, "pinned": True}

    # A set language is never observed.
    pinned_by_user: dict = {}
    _send(_plan(pinned_by_user, transcription_language="fr")[0])
    assert "language" not in pinned_by_user[STATE_KEY]


# --- the whole-line lane --------------------------------------------------------------


def _regions(captions, live_config: dict, tmp_path: Path) -> list[dict]:
    audio = torch.from_numpy(_noise(6))
    return live_transcribe._transcribe_live_regions(
        recording_id=7,
        sequence=3,
        complete=REGIONS,
        combined=audio,
        combined_channels=audio.unsqueeze(0),
        combined_abs_start=100.0,
        prev_context=torch.zeros(0),
        context_window_samples=0,
        live_dir=tmp_path,
        live_config=live_config,
        source_channel_labels={},
        state={},
        captions=captions,
    )


def test_the_lane_writes_one_line_per_region_from_one_request(
    lane, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        transcribe,
        "transcribe_audio",
        lambda *_a, **_k: pytest.fail("the local engine ran"),
    )
    captions, live_config = _plan({})

    lines = _regions(captions, live_config, tmp_path)

    assert len(lane.engine.calls) == 1
    assert [line["text"] for line in lines] == ["Good morning.", "Shall we?"]
    assert [(line["start"], line["end"]) for line in lines] == [
        (100.5, 102.0),
        (103.0, 105.0),
    ]
    assert all(line["segment_source"] == "live" for line in lines)
    assert "_settling_device" not in live_config


def test_a_failed_request_hands_the_run_to_the_local_engine(
    lane, monkeypatch, tmp_path
):

    lane.engine = _FakeEngine(EndpointFailure("down", kind="timeout"))
    monkeypatch.setattr("backend.utils.audio.save_wav_pcm16", lambda *_a, **_k: None)
    monkeypatch.setattr(
        transcribe,
        "transcribe_audio",
        lambda path, config=None: {
            "text": "local",
            "segments": [{"start": 0.0, "end": 9.0, "text": "local"}],
        },
    )
    captions, live_config = _plan({})

    lines = _regions(captions, live_config, tmp_path)

    assert [line["text"] for line in lines] == ["local", "local"]


# --- the notice ---------------------------------------------------------------------


def _entry(**fields: Any) -> dict:
    return {
        "on": True,
        "token": "0123456789abcdef",
        "provider": CLOUDFLARE,
        "model": MODEL,
        **fields,
    }


def test_a_backoff_notice_says_who_stands_in_and_when_it_tries_again():
    notice = caption_notice(
        _entry(kind="rate_limit", until=1060.0, failures=1, fallback="local"),
        INSTALL,
        viewer_is_admin=False,
        now=1000.0,
    )

    assert notice["action"] == "retrying" and notice["purposes"] == ["live_captions"]
    assert notice["provider"] == "Cloudflare Workers AI"
    assert notice["settings"] is None and notice["fixable_by"] == "admin"
    assert notice["message"] == (
        "Live captions: Cloudflare Workers AI is rate limiting requests, so this "
        "server's engine writes them until Nojoin tries the endpoint again in 60 "
        "seconds."
    )
    paused = caption_notice(
        _entry(kind="timeout", until=1030.0, fallback="paused"),
        INSTALL,
        viewer_is_admin=False,
        now=1000.0,
    )
    assert paused["message"] == (
        "Live captions are paused: Cloudflare Workers AI did not answer in time, "
        "and this server has no transcription model downloaded to write them "
        "instead. Nojoin will try the endpoint again in 30 seconds."
    )
    assert paused["id"] != notice["id"]
    # Once the wait is over the next run tries again, and the notice goes.
    assert (
        caption_notice(
            _entry(kind="timeout", until=1030.0),
            INSTALL,
            viewer_is_admin=True,
            now=1031.0,
        )
        is None
    )


def test_a_stop_notice_sends_an_administrator_to_the_transcription_settings():
    entry = _entry(
        kind="paid_plan",
        stopped=True,
        fallback="local",
        settings=settings_fingerprint(INSTALL),
    )

    admin = caption_notice(entry, INSTALL, viewer_is_admin=True, now=0.0)
    member = caption_notice(entry, INSTALL, viewer_is_admin=False, now=0.0)

    assert admin["settings"] == "transcription" and admin["fixable_by"] == "you"
    assert admin["retry_at"] is None and admin["id"] == member["id"]
    assert admin["message"] == (
        f"Live captions: {MODEL} needs a paid Cloudflare Workers AI plan, so this "
        "server's engine writes them instead. Nojoin will try the endpoint again "
        "once its settings change."
    )
    assert member["message"].endswith(
        "Ask your administrator to check the transcription endpoint settings."
    )
    # Changed settings retire it before the next run does.
    assert (
        caption_notice(
            entry, {**INSTALL, MODEL_KEY: "w-2"}, viewer_is_admin=True, now=0.0
        )
        is None
    )


def test_the_state_file_keeps_the_entry_and_drops_what_it_does_not_know(tmp_path):
    entry = _entry(
        kind="auth",
        stopped=True,
        fallback="paused",
        failures=2,
        boot="b",
        settings="s",
        language={"code": "en", "count": 2, "pinned": False},
    )
    write_live_state(tmp_path, {STATE_KEY: {**entry, "secret": "x", "until": "soon"}})

    assert read_live_state(tmp_path)[STATE_KEY] == entry
    write_live_state(tmp_path, {STATE_KEY: "nonsense"})
    assert STATE_KEY not in read_live_state(tmp_path)


def test_a_local_model_counts_only_when_it_is_on_disk(monkeypatch):
    from backend.utils import model_utils, onnx_asr_cache

    monkeypatch.setattr(
        model_utils, "is_whisper_model_downloaded", lambda size: size == "turbo"
    )
    found: list[str] = []
    monkeypatch.setattr(
        onnx_asr_cache,
        "find_cached_onnx_asr_model",
        lambda model: found.append(model.onnx_asr_id) or None,
    )

    on_disk = live_endpoint.local_model_on_disk
    assert on_disk({"transcription_backend": "whisper"})
    assert not on_disk(
        {"transcription_backend": "whisper", "whisper_model_size": "large"}
    )
    assert not on_disk({"transcription_backend": "parakeet"})
    # Canary, removed in #1210, has no model to find.
    assert not on_disk({"transcription_backend": "canary"})
    assert found == ["nemo-parakeet-tdt-0.6b-v3"]


# --- the live task --------------------------------------------------------------------


class _ClipEndpoint:
    """Says one line over the last second of every clip it is sent."""

    def __init__(self) -> None:
        self.calls = 0

    def transcribe_live(self, audio, rate, config) -> dict:
        self.calls += 1
        end = len(audio) / rate
        segment = {"start": end - 0.9, "end": end - 0.1, "text": " From the endpoint."}
        return {"text": "From the endpoint.", "language": "en", "segments": [segment]}


def test_an_endpoint_capture_s_runs_write_its_lines_until_the_switch_goes_off(
    lane, monkeypatch, tmp_path
):
    from backend.models.recording import RecordingStatus
    from backend.tests.test_live_transcription import (
        _FakeRecording,
        _FakeSession,
        _FakeTranscript,
        _make_segment_wav,
        _patch_live_deps,
        _run_live_task,
    )

    temp_dir = tmp_path / "42"
    temp_dir.mkdir()
    monkeypatch.setattr(
        live_transcribe, "recording_upload_temp_dir", lambda rid, create=False: temp_dir
    )
    store = _patch_live_deps(
        monkeypatch, speech_map=lambda audio: [{"start": 0.0, "end": 1.0}]
    )
    lane.engine = _ClipEndpoint()
    transcript = _FakeTranscript()
    session = _FakeSession(_FakeRecording(RecordingStatus.UPLOADING, transcript))

    for sequence in (0, 1):
        _make_segment_wav(temp_dir, sequence, 2.0, store)
        _run_live_task(monkeypatch, 42, sequence, session)
    lane.install[LIVE_ENABLED_KEY] = False
    _make_segment_wav(temp_dir, 2, 2.0, store)
    _run_live_task(monkeypatch, 42, 2, session)

    assert lane.engine.calls == 2
    assert [s["text"] for s in transcript.segments] == [
        "From the endpoint.",
        "From the endpoint.",
        "hello",
    ]
    entry = read_live_state(temp_dir / "live")[STATE_KEY]
    assert entry["on"] is True and entry["kind"] == "off"
