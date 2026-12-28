"""Tests for the pluggable transcription engine (config + dispatch + engine schema)."""

import logging
import warnings
import weakref
from types import SimpleNamespace

import pytest
from onnx_asr.asr import _AsrWithDecoding

from backend.processing import transcribe
from backend.processing.engines.errors import TranscriptionError

# validate_config_value is a method on the ConfigManager singleton, not a
# module-level function, so it is accessed via the exported config_manager instance.
from backend.utils.config_defaults import DEFAULT_SYSTEM_CONFIG
from backend.utils.config_manager import config_manager

validate_config_value = config_manager.validate_config_value


def test_config_default_transcription_backend():
    """The default config selects the whisper backend and the v3 parakeet model."""
    assert DEFAULT_SYSTEM_CONFIG["transcription_backend"] == "whisper"
    assert DEFAULT_SYSTEM_CONFIG["parakeet_model"] == "parakeet-tdt-0.6b-v3"


def test_canary_is_no_longer_a_transcription_backend():
    """Canary was removed (#1210): it is refused, and has no model setting."""
    assert validate_config_value("transcription_backend", "canary") is False
    assert "canary_model" not in DEFAULT_SYSTEM_CONFIG


@pytest.fixture(autouse=True)
def _clean_engine_registry():
    """Keep the dispatcher engine registry isolated between tests."""
    transcribe._ENGINE_REGISTRY.clear()
    yield
    transcribe._ENGINE_REGISTRY.clear()


class _FakeEngine:
    """Minimal stand-in for a TranscriptionEngine used by dispatcher tests."""

    def __init__(self, name="whisper"):
        self.name = name
        self.transcribe_called_with = None
        self.released = False

    def transcribe(self, audio_path, config):
        self.transcribe_called_with = (audio_path, config)
        return {"text": "fake", "language": "en", "segments": []}

    def release(self):
        self.released = True


@pytest.mark.parametrize("backend", ["bogus", "canary"])
def test_dispatcher_unknown_backend_raises_transcription_error(backend):
    """An unknown backend is a failure, never a result the caller could save.
    Canary, removed in #1210, is one."""
    with pytest.raises(TranscriptionError) as caught:
        transcribe.transcribe_audio("x.wav", {"transcription_backend": backend})
    assert f"'{backend}' transcription backend is unavailable" in str(caught.value)
    assert caught.value.gpu_out_of_memory is False


def test_dispatcher_wraps_unexpected_engine_exceptions(monkeypatch):
    """Whatever an engine lets escape reaches callers as a TranscriptionError."""

    class _CrashingEngine(_FakeEngine):
        def transcribe(self, audio_path, config):
            raise ValueError("ffmpeg not found")

    transcribe._ENGINE_REGISTRY["whisper"] = _CrashingEngine()

    with pytest.raises(TranscriptionError) as caught:
        transcribe.transcribe_audio("x.wav", {"transcription_backend": "whisper"})

    assert str(caught.value) == (
        "Transcription failed (whisper): ValueError: ffmpeg not found"
    )
    assert isinstance(caught.value.__cause__, ValueError)


def test_whisper_engine_seeds_fallback_sampling_without_leaking_it(monkeypatch):
    """Each transcription samples the same values, and the caller's RNG is untouched."""
    import torch

    from backend.processing.engines import whisper_engine
    from backend.processing.engines.whisper_engine import WhisperEngine

    drawn = []

    class _FakeModel:
        def transcribe(self, audio_path, **kwargs):
            # Stands in for Whisper's temperature-fallback sampling.
            drawn.append(torch.rand(3))
            return {"text": "", "language": "en", "segments": []}

    monkeypatch.setattr(
        whisper_engine.whisper, "load_model", lambda *a, **k: _FakeModel()
    )
    monkeypatch.setattr(whisper_engine.os.path, "exists", lambda p: True)
    monkeypatch.setattr(whisper_engine, "_model_cache", {})

    torch.manual_seed(1234)
    expected_next = torch.rand(1)
    torch.manual_seed(1234)

    engine = WhisperEngine()
    engine.transcribe("meeting.wav", {"processing_device": "cpu"})
    engine.transcribe("meeting.wav", {"processing_device": "cpu"})

    assert torch.equal(drawn[0], drawn[1])
    assert torch.equal(torch.rand(1), expected_next)


def _whisper_fallback_records(caplog, whisper_engine):
    return [
        record
        for record in caplog.records
        if record.name == whisper_engine.logger.name
        and record.levelno == logging.WARNING
        and "Triton" in record.getMessage()
    ]


def test_whisper_engine_logs_one_warning_when_triton_falls_back(monkeypatch, caplog):
    """Whisper's per-window Triton fallback warnings become one WARNING line.

    One per process, because live settling transcribes every few seconds.
    """
    from backend.processing.engines import whisper_engine
    from backend.processing.engines.whisper_engine import WhisperEngine

    class _FakeModel:
        def transcribe(self, audio_path, **kwargs):
            # Stands in for whisper.timing, which warns from two kernels in
            # every 30-second window when Triton cannot launch.
            for kernel in ("median kernel", "DTW", "median kernel", "DTW"):
                warnings.warn(
                    "Failed to launch Triton kernels, likely due to missing CUDA "
                    f"toolkit; falling back to a slower {kernel} implementation..."
                )
            warnings.warn("an unrelated warning")
            return {"text": "", "language": "en", "segments": []}

    monkeypatch.setattr(
        whisper_engine.whisper, "load_model", lambda *a, **k: _FakeModel()
    )
    monkeypatch.setattr(whisper_engine.os.path, "exists", lambda p: True)
    monkeypatch.setattr(whisper_engine, "_model_cache", {})
    monkeypatch.setattr(whisper_engine, "_triton_fallback_logged", False)

    with warnings.catch_warnings(record=True) as shown:
        warnings.simplefilter("always")
        # What model preparation leaves behind in the same worker process.
        warnings.filterwarnings(
            "ignore",
            message=r".*Failed to launch Triton kernels.*",
            category=UserWarning,
        )
        with caplog.at_level(logging.WARNING, logger=whisper_engine.logger.name):
            engine = WhisperEngine()
            engine.transcribe("meeting.wav", {"processing_device": "cpu"})
            engine.transcribe("standup.wav", {"processing_device": "cpu"})

    records = _whisper_fallback_records(caplog, whisper_engine)
    assert len(records) == 1
    assert "meeting.wav" in records[0].getMessage()
    assert [str(warning.message) for warning in shown] == ["an unrelated warning"] * 2


def test_whisper_engine_logs_nothing_when_triton_runs(monkeypatch, caplog):
    from backend.processing.engines import whisper_engine
    from backend.processing.engines.whisper_engine import WhisperEngine

    class _FakeModel:
        def transcribe(self, audio_path, **kwargs):
            return {"text": "", "language": "en", "segments": []}

    monkeypatch.setattr(
        whisper_engine.whisper, "load_model", lambda *a, **k: _FakeModel()
    )
    monkeypatch.setattr(whisper_engine.os.path, "exists", lambda p: True)
    monkeypatch.setattr(whisper_engine, "_model_cache", {})
    monkeypatch.setattr(whisper_engine, "_triton_fallback_logged", False)

    with caplog.at_level(logging.WARNING, logger=whisper_engine.logger.name):
        WhisperEngine().transcribe("meeting.wav", {"processing_device": "cpu"})

    assert _whisper_fallback_records(caplog, whisper_engine) == []


def test_release_model_cache_calls_engines():
    """release_model_cache delegates to every instantiated engine."""
    fake = _FakeEngine("whisper")
    transcribe._ENGINE_REGISTRY["whisper"] = fake
    transcribe.release_model_cache()
    assert fake.released is True


# --- Parakeet mapper tests (pure function, no onnx / no mocks needed) ---

from backend.processing.engines.onnx_asr_engine import (
    _join_tokens,
)
from backend.processing.engines.onnx_asr_engine import (
    map_onnx_asr_result as map_parakeet_result,
)


def test_parakeet_mapping_segment_split_on_pause():
    """A gap larger than the pause threshold splits words into two segments."""
    result = map_parakeet_result(
        text="hello world",
        tokens=[" hello", " world"],
        timestamps=[0.0, 2.0],
        audio_duration=3.0,
    )
    assert len(result["segments"]) == 2
    # A word followed by a pause lasts the default 0.4 s word length cap.
    assert result["segments"][0]["words"][0]["end"] == 0.4


def test_parakeet_mapping_word_leading_space():
    """Every word in every segment carries a leading space."""
    result = map_parakeet_result(
        text="one two three four",
        tokens=[" one", " two", " three", " four"],
        timestamps=[0.0, 1.5, 3.0, 4.5],
        audio_duration=5.0,
    )
    for segment in result["segments"]:
        for word in segment["words"]:
            assert word["word"].startswith(" ")


@pytest.mark.parametrize(
    ("tokens", "text"),
    [
        ([" it", " costs", " \u00a3", "5", "."], "it costs \u00a35."),
        ([" she", " said", " '", "yes", "'."], "she said 'yes'."),
        (["so", ",", " Alice"], "so, Alice"),
    ],
)
def test_joined_tokens_are_spaced_as_onnx_asr_spaces_its_own(tokens, text):
    """A window whose skipped speech was heard again is joined here, not there."""
    decoder = SimpleNamespace(
        _vocab=dict(enumerate(tokens)), window_step=0.01, _subsampling_factor=8
    )

    decoded = _AsrWithDecoding._decode_tokens(decoder, range(len(tokens)), *[None] * 3)

    assert _join_tokens(tokens) == decoded.text == text


def test_parakeet_mapping_fallback_no_timestamps():
    """Missing timestamps yield a single fallback segment with no words."""
    result = map_parakeet_result(text="some text", tokens=None, timestamps=None)
    assert len(result["segments"]) == 1
    assert result["segments"][0]["text"] == "some text"
    assert "words" not in result["segments"][0] or not result["segments"][0]["words"]


class _Timed:
    """An onnx-asr result with one single-token word per start time."""

    def __init__(self, *starts):
        self.tokens = [f" w{index}" for index in range(len(starts))]
        self.timestamps = list(starts)
        self.text = "".join(self.tokens).strip()


def _word_ends(recognized, audio_duration=None):
    from backend.processing.engines.onnx_asr_engine import map_onnx_asr_recognition

    result = map_onnx_asr_recognition(recognized, audio_duration)
    return [word["end"] for s in result["segments"] for word in s["words"]]


@pytest.mark.parametrize(
    ("starts", "audio_duration", "first_end"),
    [
        pytest.param((0.0, 0.3), 5.0, 0.3, id="next-word-start"),
        pytest.param((0.0,), 0.25, 0.25, id="window-end"),
        # A token stamped past the reported end: the window end still bounds
        # the word before it.
        pytest.param((0.0, 0.5), 0.3, 0.3, id="window-end-before-next-word"),
        pytest.param((0.0, 1.0), 5.0, 0.4, id="start-plus-cap"),
    ],
)
def test_a_word_ends_at_the_earliest_of_its_three_bounds(
    starts, audio_duration, first_end
):
    ends = _word_ends(_Timed(*starts), audio_duration)

    assert ends[0] == pytest.approx(first_end)


def test_a_word_never_ends_before_it_starts():
    # Two words decoded on one frame, then a timestamp past the reported end.
    ends = _word_ends(_Timed(0.0, 0.0, 0.5), audio_duration=0.4)

    assert ends == [0.0, 0.4, 0.5]


@pytest.mark.parametrize("offset_s", [0.0, 60.0])
def test_a_pause_equal_to_the_segment_threshold_does_not_split(offset_s):
    """Starts 15 of onnx-asr's 80 ms frames apart, 1.2 s, leave 0.8 s after a
    word capped at 0.4 s: the threshold itself, which a split must exceed. The
    mapper splits on window times, so a window's offset cannot change it."""
    from backend.processing.engines.onnx_asr_engine import _shift_segment

    split = []
    for frame in range(375 - 15):
        starts = (frame * 0.08, (frame + 15) * 0.08)
        result = map_parakeet_result(
            "w0 w1", [" w0", " w1"], list(starts), audio_duration=30.0
        )
        segments = [_shift_segment(s, offset_s) for s in result["segments"]]
        if len(segments) != 1:
            split.append(frame)

    assert split == []


# --- onnx-asr long-audio chunking (shared OnnxAsrEngine base) ---


class _FakeRecognized:
    """A fixed onnx-asr recognize() result with one timestamped token."""

    text = "chunk"
    tokens = [" chunk"]
    timestamps = [0.0]


def _fake_onnx_model(calls, recognized=None):
    """Build a fake onnx-asr model whose recognize() records each call's path."""

    class _Recognizer:
        def recognize(self, path, **kwargs):
            calls.append(path)
            return recognized or _FakeRecognized()

    class _Model:
        def with_timestamps(self):
            return _Recognizer()

    return _Model()


def _write_tone(path, seconds, sample_rate=16000):
    import numpy as np
    import soundfile

    tone = np.sin(np.arange(seconds * sample_rate) * 0.1).astype(np.float32) * 0.1
    soundfile.write(path, tone, sample_rate)


def _write_silence(path, seconds, sample_rate=16000):
    """Write `seconds` of 16kHz mono silence to `path`."""
    import numpy as np
    import soundfile

    soundfile.write(
        str(path), np.zeros(int(seconds * sample_rate), dtype="float32"), sample_rate
    )


def _write_signal(path, seconds, silent=(), sample_rate=16000):
    """Write `seconds` of a steady signal, silent over each (start, end) in `silent`.

    A constant level, so every 0.2 s span outside the silences is equally quiet
    and window boundaries are exact.
    """
    import numpy as np
    import soundfile

    audio = np.full(int(seconds * sample_rate), 0.1, dtype="float32")
    for start, end in silent:
        audio[int(start * sample_rate) : int(end * sample_rate)] = 0.0
    soundfile.write(str(path), audio, sample_rate)


def test_onnx_asr_chunks_long_audio(tmp_path, monkeypatch):
    """Audio beyond the limit is split into windows and merged into absolute time."""
    from backend.processing.engines import onnx_asr_engine
    from backend.processing.engines.parakeet_engine import ParakeetEngine

    # Shrink the window so the fixture audio stays tiny: 4 s windows, 10 s audio.
    # With no quieter point, each window closes at its midpoint, 2 s in.
    monkeypatch.setattr(onnx_asr_engine, "MAX_CHUNK_DURATION_S", 4.0)

    audio_path = tmp_path / "long.wav"
    _write_signal(audio_path, 10)

    calls = []
    engine = ParakeetEngine()
    monkeypatch.setattr(engine, "_get_model", lambda config: _fake_onnx_model(calls))

    result = engine.transcribe(str(audio_path), {})

    # recognize() ran once per window, on temp files, never on the source path.
    assert len(calls) == 4
    assert str(audio_path) not in calls
    # Per-window transcripts and segments are concatenated.
    assert result["text"] == "chunk chunk chunk chunk"
    # Window segments are shifted into absolute, strictly increasing time.
    starts = [segment["start"] for segment in result["segments"]]
    assert starts == [0.0, 2.0, 4.0, 6.0]


def _transcribe_returning(monkeypatch, engine, audio_path, recognized):
    """Run engine.transcribe with every recognize() call returning `recognized`."""
    model = _fake_onnx_model([], recognized)
    monkeypatch.setattr(engine, "_get_model", lambda config: model)
    return engine.transcribe(str(audio_path), {})


def test_results_without_token_timings_keep_their_window(tmp_path, monkeypatch):
    """A result without word timings gives the word length cap no word to end,
    so its window stays whole, however much of it VAD muted."""
    from backend.processing.engines.parakeet_engine import ParakeetEngine

    class _Untimed:
        text = "bonjour tout le monde"
        tokens = None
        timestamps = None

    audio_path = tmp_path / "untimed.wav"
    _write_signal(audio_path, 3, silent=[(0.5, 2.5)])

    result = _transcribe_returning(
        monkeypatch, ParakeetEngine(), audio_path, _Untimed()
    )

    assert result["segments"] == [
        {"start": 0.0, "end": 3.0, "text": "bonjour tout le monde"}
    ]


def _signal_with_pauses(seconds, pauses, sample_rate=100):
    import numpy as np

    audio = np.full(int(seconds * sample_rate), 0.5, dtype="float32")
    for start, end in pauses:
        audio[int(start * sample_rate) : int(end * sample_rate)] = 0.0
    return audio


def test_a_long_pause_is_not_cut_into_slivers():
    """A window used to be able to close 2 s after it opened, so a long muted
    stretch became a run of 2 s silent windows."""
    from backend.processing.engines import onnx_asr_engine as e

    sr = 100
    audio = _signal_with_pauses(150, [(10, 140)], sr)

    lengths = [(end - start) / sr for start, end in e._chunk_boundaries(audio, sr)]

    assert min(lengths) >= e.MAX_CHUNK_DURATION_S / 2
    assert max(lengths) <= e.MAX_CHUNK_DURATION_S


@pytest.mark.parametrize("seconds", [30.1, 30.2])
def test_audio_just_over_the_cap_is_cut_at_its_pause(seconds):
    """Too short for two windows of half the cap, it used to be cut at the cap,
    wherever that fell."""
    from backend.processing.engines import onnx_asr_engine as e

    sr = 100
    audio = _signal_with_pauses(seconds, [(10, 11)], sr)

    boundaries = e._chunk_boundaries(audio, sr)

    assert boundaries == [(0, 10 * sr), (10 * sr, len(audio))]


def test_windows_tile_the_signal_within_their_bounds():
    import numpy as np

    from backend.processing.engines import onnx_asr_engine as e

    sr = 100
    audio = np.random.default_rng(0).normal(0, 0.1, 600 * sr).astype("float32")

    boundaries = e._chunk_boundaries(audio, sr)

    assert boundaries[0][0] == 0 and boundaries[-1][1] == len(audio)
    assert all(a[1] == b[0] for a, b in zip(boundaries, boundaries[1:]))
    lengths = [(end - start) / sr for start, end in boundaries]
    assert all(
        e.MAX_CHUNK_DURATION_S / 2 <= length <= e.MAX_CHUNK_DURATION_S
        for length in lengths
    )


# --- failure contract: raise TranscriptionError, never return None ---


def _raising_onnx_model(error):
    """A fake onnx-asr model whose recognize() raises ``error``."""

    class _Recognizer:
        def recognize(self, path, **kwargs):
            raise error

    class _Model:
        def with_timestamps(self):
            return _Recognizer()

    return _Model()


def _parakeet_with_model(monkeypatch, model, *, on_gpu):
    from backend.processing.engines import onnx_asr_engine
    from backend.processing.engines.parakeet_engine import ParakeetEngine

    monkeypatch.setattr(onnx_asr_engine, "gpu_is_present", lambda: on_gpu)
    engine = ParakeetEngine()
    monkeypatch.setattr(engine, "_get_model", lambda config: model)
    return engine


def test_onnx_asr_engine_error_raises_with_readable_message(tmp_path, monkeypatch):
    audio_path = tmp_path / "meeting.wav"
    _write_silence(audio_path, 1)
    engine = _parakeet_with_model(
        monkeypatch,
        _raising_onnx_model(RuntimeError("Invalid input shape\nstack frame 1")),
        on_gpu=True,
    )

    with pytest.raises(TranscriptionError) as caught:
        engine.transcribe(str(audio_path), {})

    assert str(caught.value) == (
        "Transcription failed (parakeet): RuntimeError: Invalid input shape"
    )
    assert caught.value.engine == "parakeet"
    assert caught.value.gpu_out_of_memory is False


def test_onnx_asr_engine_cuda_oom_is_reported_as_gpu_out_of_memory(
    tmp_path, monkeypatch
):
    audio_path = tmp_path / "meeting.wav"
    _write_silence(audio_path, 1)
    ort_cuda_oom = RuntimeError(
        "[ONNXRuntimeError] : 6 : RUNTIME_EXCEPTION : Non-zero status code returned "
        "while running MatMul node. CUDA failure 2: out of memory ; GPU=0"
    )
    engine = _parakeet_with_model(
        monkeypatch, _raising_onnx_model(ort_cuda_oom), on_gpu=True
    )

    with pytest.raises(TranscriptionError) as caught:
        engine.transcribe(str(audio_path), {})

    assert caught.value.gpu_out_of_memory is True
    assert "GPU ran out of memory (CUDA out of memory)" in str(caught.value)
    assert "parakeet" in str(caught.value)


def test_onnx_asr_silence_is_a_successful_empty_result(tmp_path, monkeypatch):
    """No speech recognised is a result, not a failure."""

    class _Silent:
        text = ""
        tokens: list[str] = []
        timestamps: list[float] = []

    class _Recognizer:
        def recognize(self, path, **kwargs):
            return _Silent()

    class _Model:
        def with_timestamps(self):
            return _Recognizer()

    audio_path = tmp_path / "silence.wav"
    _write_silence(audio_path, 1)
    engine = _parakeet_with_model(monkeypatch, _Model(), on_gpu=False)

    result = engine.transcribe(str(audio_path), {})

    assert result == {"text": "", "language": None, "segments": []}


def test_onnx_asr_missing_audio_raises(tmp_path, monkeypatch):
    engine = _parakeet_with_model(
        monkeypatch, _raising_onnx_model(AssertionError("unreachable")), on_gpu=False
    )

    with pytest.raises(TranscriptionError, match="audio file is missing"):
        engine.transcribe(str(tmp_path / "gone.wav"), {})


def _onnx_engine_loading(monkeypatch, recognize_outcomes, *, sessions_on_cuda=True):
    """A real ParakeetEngine whose onnx-asr loader hands out one fake model per
    load on a GPU host. Each recognize() call takes the next outcome: an
    exception is raised, anything else is returned. ``sessions_on_cuda`` is
    whether the loaded sessions report running on CUDA. Returns the engine and
    the list of loads."""
    import onnx_asr

    from backend.processing.engines import onnx_asr_engine
    from backend.processing.engines.parakeet_engine import ParakeetEngine

    pending = list(recognize_outcomes)
    loads: list[str] = []

    class _Recognizer:
        def recognize(self, path, **kwargs):
            outcome = pending.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    class _Model:
        def recognize(self, waveform):
            """The silent window of the longest length."""

        def with_timestamps(self):
            return _Recognizer()

    def _load_model(model_id, **kwargs):
        loads.append(model_id)
        return _Model()

    monkeypatch.setattr(onnx_asr, "load_model", _load_model)
    monkeypatch.setattr(onnx_asr_engine, "verify_gpu_providers", lambda *a, **k: True)
    monkeypatch.setattr(
        onnx_asr_engine, "sessions_use_cuda", lambda *a, **k: sessions_on_cuda
    )
    monkeypatch.setattr(onnx_asr_engine, "gpu_is_present", lambda: True)
    return ParakeetEngine(), loads


def test_onnx_asr_gpu_oom_drops_the_cached_session(tmp_path, monkeypatch):
    """After an OOM the next call loads a fresh session instead of reusing the
    one whose arena ran out, so a single OOM does not repeat on every call (the
    live lane calls the engine once per speech region and never retries)."""
    audio_path = tmp_path / "meeting.wav"
    _write_silence(audio_path, 1)
    oom = RuntimeError("CUDA failure 2: out of memory ; GPU=0")
    engine, loads = _onnx_engine_loading(monkeypatch, [oom, _FakeRecognized()])

    with pytest.raises(TranscriptionError):
        engine.transcribe(str(audio_path), {})
    assert engine._model_cache == {}

    result = engine.transcribe(str(audio_path), {})

    assert result["text"] == "chunk"
    assert len(loads) == 2


def test_onnx_asr_other_errors_keep_the_cached_session(tmp_path, monkeypatch):
    audio_path = tmp_path / "meeting.wav"
    _write_silence(audio_path, 1)
    bad_input = RuntimeError("Invalid input shape")
    engine, loads = _onnx_engine_loading(monkeypatch, [bad_input, _FakeRecognized()])

    with pytest.raises(TranscriptionError):
        engine.transcribe(str(audio_path), {})
    engine.transcribe(str(audio_path), {})

    assert len(loads) == 1


def test_onnx_asr_oom_on_a_cpu_fallback_session_is_not_a_gpu_oom(tmp_path, monkeypatch):
    """A GPU host whose CUDA provider failed to load runs on CPU: an arena
    failure there is the server's memory, and is not retried as a GPU OOM."""
    audio_path = tmp_path / "meeting.wav"
    _write_silence(audio_path, 1)
    arena_error = RuntimeError(
        "BFCArena::AllocateRawInternal Failed to allocate memory for requested "
        "buffer of size 1073741824"
    )
    engine, _ = _onnx_engine_loading(monkeypatch, [arena_error], sessions_on_cuda=False)

    with pytest.raises(TranscriptionError) as caught:
        engine.transcribe(str(audio_path), {})

    assert caught.value.gpu_out_of_memory is False
    assert "the server ran out of memory" in str(caught.value)


def test_whisper_cuda_oom_raises_and_drops_the_cached_model(monkeypatch):
    import torch

    from backend.processing.engines import whisper_engine
    from backend.processing.engines.whisper_engine import WhisperEngine

    class _OomModel:
        def transcribe(self, audio_path, **kwargs):
            raise torch.cuda.OutOfMemoryError(
                "CUDA out of memory. Tried to allocate 2.00 GiB"
            )

    model_cache: dict = {}
    monkeypatch.setattr(whisper_engine, "_model_cache", model_cache)
    monkeypatch.setattr(whisper_engine, "_load_model", lambda *a: _OomModel())
    monkeypatch.setattr(whisper_engine.os.path, "exists", lambda p: True)
    monkeypatch.setattr(whisper_engine.torch.cuda, "empty_cache", lambda: None)

    with pytest.raises(TranscriptionError) as caught:
        WhisperEngine().transcribe(
            "meeting.wav",
            {"whisper_model_size": "turbo", "processing_device": "cuda"},
        )

    assert caught.value.gpu_out_of_memory is True
    assert "CUDA out of memory" in str(caught.value)
    # The failed model is dropped so the next attempt reloads from scratch.
    assert model_cache == {}


@pytest.mark.parametrize(
    ("size", "device", "in_half"),
    [("turbo", "cuda", True), ("turbo", "cpu", False), ("/my.pt", "cuda", False)],
    ids=["GPU", "CPU", "a file of one's own"],
)
def test_whisper_keeps_half_precision_on_a_gpu_and_computes_the_same(
    monkeypatch, size, device, in_half
):
    """whisper.load_model leaves turbo's weights on the GPU in full precision, and
    its layers cast them to half at every use. They are half from the start here."""
    import torch
    from whisper.model import ModelDimensions, Whisper

    from backend.processing.engines import whisper_engine

    def built() -> Whisper:
        return Whisper(ModelDimensions(80, 8, 16, 2, 1, 32, 8, 16, 2, 1))

    torch.manual_seed(0)
    reference = built()
    # Whisper publishes them in half. One's own may be in full.
    in_file = torch.float32 if size == "/my.pt" else torch.half
    checkpoint = {
        name: torch.randn_like(value).to(in_file)
        for name, value in reference.state_dict().items()
    }
    reference.load_state_dict(checkpoint)
    asked: list[str] = []
    in_full: set[str] = set()
    placed: list[str] = []

    def load_model(_size, device, download_root):
        asked.append(device)
        # Reading a file builds tensors that name their type.
        assert torch.empty(1, dtype=torch.float32).dtype == torch.float32
        model = built()
        in_full.update(n for n, p in model.named_parameters() if p.dtype != torch.half)
        model.load_state_dict(checkpoint)
        return model

    monkeypatch.setattr(whisper_engine.whisper, "load_model", load_model)
    monkeypatch.setattr(Whisper, "to", lambda m, device: placed.append(device) or m)
    model = whisper_engine._load_model(size, device)

    mel = torch.randn(1, 80, 16).half() if in_half else torch.randn(1, 80, 16)
    tokens = torch.tensor([[1, 2, 3]])
    with torch.inference_mode():
        assert torch.equal(model(mel, tokens), reference(mel, tokens))
    half = {n for n, p in model.named_parameters() if p.dtype == torch.half}
    mask = model.decoder.mask
    assert mask.dtype == torch.float32 and torch.equal(mask, reference.decoder.mask)
    if not in_half:
        assert (asked, placed, half) == ([device], [], set())
        return

    assert (asked, placed) == (["cpu"], ["cuda"])
    assert not in_full, "a full-precision copy was held beside the file's"
    # Whisper itself uses the norms and embeddings in full precision.
    assert half == {
        f"{name}.{own}"
        for name, module in model.named_modules()
        if isinstance(module, torch.nn.Linear | torch.nn.Conv1d)
        for own, _ in module.named_parameters()
    }


def test_whisper_missing_audio_raises():
    from backend.processing.engines.whisper_engine import WhisperEngine

    with pytest.raises(TranscriptionError, match="audio file is missing"):
        WhisperEngine().transcribe("/nonexistent/meeting.wav", {})


@pytest.mark.parametrize(
    ("card", "steps", "done"),
    [
        ("room", [2, 3, 4], "load file longest file file"),
        ("room", [40], "load longest file file"),
        ("room", ["load", 2, 3], "load longest file file"),
        ("none", ["load", 2, 3], "load file file"),
        ("full", [2, 3, 4], "load file longest load file file"),
        # Tried again after a release for a long file only.
        ("full", [40, "release", 2, 3], "load longest load file file load file file"),
        (
            "full",
            ["load", "release", 40],
            "load longest load load longest load file file",
        ),
    ],
    ids=[
        "words-wait",
        "long-file",
        "loaded-ahead",
        "on-the-cpu",
        "no-room",
        "no-room-and-loaded-again",
        "no-room-and-a-long-file",
    ],
)
def test_onnx_asr_takes_memory_for_the_longest_window_once(
    card, steps, done, tmp_path, monkeypatch
):
    """The GPU's memory grows with each window longer than all before it, so a
    silent one of the longest length goes early. A meeting's first words do not
    wait for it, and none are lost where the card has no room for it."""
    import onnx_asr

    from backend.processing.engines import onnx_asr_engine
    from backend.processing.engines.parakeet_engine import ParakeetEngine

    order: list[str] = []

    class _Recognizer:
        def recognize(self, audio, **kwargs):
            order.append("file")
            return _FakeRecognized()

    class _Model:
        def recognize(self, audio):
            assert len(audio) == 30 * 16_000 and not audio.any()
            order.append("longest")
            if card == "full":
                raise RuntimeError("Failed to allocate memory for requested buffer")

        def with_timestamps(self):
            return _Recognizer()

    def _load_model(*_args, **_kwargs):
        # What a failed window took of the card has gone with its model.
        assert not [m for m in models if m() is not None]
        order.append("load")
        model = _Model()
        models.append(weakref.ref(model))
        return model

    models: list = []
    monkeypatch.setattr(onnx_asr, "load_model", _load_model)
    monkeypatch.setattr(onnx_asr_engine, "verify_gpu_providers", lambda *a, **k: True)
    monkeypatch.setattr(
        onnx_asr_engine, "sessions_use_cuda", lambda *a, **k: card != "none"
    )
    monkeypatch.setattr(onnx_asr_engine, "gpu_is_present", lambda: True)
    engine = ParakeetEngine()
    for step in steps:
        if step == "load":
            engine.load({})
        elif step == "release":
            engine.release()
        else:
            path = tmp_path / f"{step}.wav"
            _write_tone(path, step)
            assert engine.transcribe(str(path), {})["text"]
    assert order == done.split()


@pytest.mark.parametrize(
    "message",
    [
        "CUDA failure 2: out of memory ; GPU=0",
        "CUBLAS failure 3: the resource allocation failed ; GPU=0",
    ],
)
def test_onnx_asr_oom_frees_the_session(message, tmp_path, monkeypatch):
    """After an OOM nothing keeps the session alive: not the engine's cache, not
    the engine's locals, and not the frames the raised error's traceback holds."""
    import weakref

    import onnx_asr

    from backend.processing.engines import onnx_asr_engine
    from backend.processing.engines.parakeet_engine import ParakeetEngine

    class _Session:
        pass

    class _Recognizer:
        def __init__(self, model):
            self.model = model

        def recognize(self, path, **kwargs):
            def recognize_batches():  # as in onnx-asr, a function over the model
                raise RuntimeError(self.model and message)

            recognize_batches()

    class _Model:
        def __init__(self):
            self.session = _Session()

        def with_timestamps(self):
            return _Recognizer(self)

    sessions = []

    def _load_model(model_id, **kwargs):
        model = _Model()
        sessions.append(weakref.ref(model.session))
        return model

    monkeypatch.setattr(onnx_asr, "load_model", _load_model)
    monkeypatch.setattr(onnx_asr_engine, "verify_gpu_providers", lambda *a, **k: True)
    monkeypatch.setattr(onnx_asr_engine, "sessions_use_cuda", lambda *a, **k: True)
    monkeypatch.setattr(onnx_asr_engine, "gpu_is_present", lambda: True)
    # pytest keeps every log record, and with it the traceback.
    monkeypatch.setattr(onnx_asr_engine.logger, "error", lambda *a, **k: None)
    audio_path = tmp_path / "meeting.wav"
    _write_silence(audio_path, 1)

    with pytest.raises(TranscriptionError) as caught:
        ParakeetEngine().transcribe(str(audio_path), {})

    assert caught.value.gpu_out_of_memory is True
    assert sessions[0]() is None


@pytest.mark.parametrize("while_loading", [False, True])
def test_whisper_oom_frees_the_model(monkeypatch, while_loading):
    import weakref

    import torch

    from backend.processing.engines import whisper_engine
    from backend.processing.engines.whisper_engine import WhisperEngine

    class _OomModel:
        def transcribe(self, audio_path, **kwargs):
            def decode_with_fallback():  # as in Whisper, a function over the model
                raise torch.cuda.OutOfMemoryError(self and "CUDA out of memory.")

            decode_with_fallback()

    models = []

    def _load_model(*args, **kwargs):
        model = _OomModel()
        models.append(weakref.ref(model))
        if while_loading:  # with part of it on the card
            raise torch.cuda.OutOfMemoryError("CUDA out of memory.")
        return model

    monkeypatch.setattr(whisper_engine, "_model_cache", {})
    monkeypatch.setattr(whisper_engine, "_load_model", _load_model)
    monkeypatch.setattr(whisper_engine.os.path, "exists", lambda p: True)
    monkeypatch.setattr(whisper_engine.torch.cuda, "empty_cache", lambda: None)
    # pytest keeps every log record, and with it the traceback.
    monkeypatch.setattr(whisper_engine.logger, "error", lambda *a, **k: None)

    # The retry runs while the first failure is still at hand.
    with pytest.raises(TranscriptionError) as failure:
        WhisperEngine().transcribe("meeting.wav", {"processing_device": "cuda"})

    assert models[0]() is None and failure.value.gpu_out_of_memory


def test_task_interruptions_pass_through_engine_and_dispatcher(tmp_path, monkeypatch):
    """A Celery time limit is the task being stopped, not a failed transcription."""
    from celery.exceptions import SoftTimeLimitExceeded

    audio_path = tmp_path / "meeting.wav"
    _write_silence(audio_path, 1)
    engine = _parakeet_with_model(
        monkeypatch, _raising_onnx_model(SoftTimeLimitExceeded()), on_gpu=False
    )
    transcribe._ENGINE_REGISTRY["parakeet"] = engine

    with pytest.raises(SoftTimeLimitExceeded):
        transcribe.transcribe_audio(
            str(audio_path), {"transcription_backend": "parakeet"}
        )


class _FakeSession:
    def __init__(self, providers):
        self._providers = providers

    def get_providers(self):
        return self._providers


def test_sessions_use_cuda_when_any_session_is_on_the_gpu(monkeypatch):
    from backend.processing import onnx_providers

    monkeypatch.setattr(
        onnx_providers,
        "iter_inference_sessions",
        lambda model: iter(
            [
                _FakeSession(["CUDAExecutionProvider", "CPUExecutionProvider"]),
                _FakeSession(["CPUExecutionProvider"]),
            ]
        ),
    )
    requested = ["CUDAExecutionProvider", "CPUExecutionProvider"]

    assert onnx_providers.sessions_use_cuda(object(), requested=requested) is True
    assert (
        onnx_providers.sessions_use_cuda(object(), requested=["CPUExecutionProvider"])
        is False
    )


@pytest.mark.parametrize("gpu_present", [True, False])
def test_sessions_use_cuda_falls_back_to_the_device_when_uninspectable(
    monkeypatch, gpu_present
):
    from backend.processing import onnx_providers

    def _uninspectable(model):
        raise RuntimeError("session refuses to report providers")

    monkeypatch.setattr(onnx_providers, "gpu_is_present", lambda: gpu_present)
    requested = ["CUDAExecutionProvider", "CPUExecutionProvider"]

    monkeypatch.setattr(onnx_providers, "iter_inference_sessions", _uninspectable)
    assert (
        onnx_providers.sessions_use_cuda(object(), requested=requested) is gpu_present
    )

    monkeypatch.setattr(
        onnx_providers, "iter_inference_sessions", lambda model: iter([])
    )
    assert (
        onnx_providers.sessions_use_cuda(object(), requested=requested) is gpu_present
    )
