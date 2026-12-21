"""Tests for the explicit soundfile-based audio I/O in backend.utils.audio.

These cover the loader that replaced the global torchaudio monkey-patch when the
project moved to torch 2.11 (torchaudio now routes I/O through torchcodec and
ignores the backend argument), and the 16-bit WAV writer that replaced
silero_vad.save_audio for the same reason (#1178).
"""

import ast
import warnings
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
import torch

from backend.utils.audio import load_audio, save_wav_pcm16

BACKEND = Path(__file__).resolve().parents[1]
HALF_PCM16_STEP = 0.5 / 32768
RATE = 16000


def test_load_audio_mono_returns_channels_first(tmp_path):
    sr = 16000
    samples = (0.1 * np.sin(2 * np.pi * 220 * np.arange(sr) / sr)).astype("float32")
    path = tmp_path / "mono.wav"
    sf.write(path, samples, sr)

    wav, out_sr = load_audio(str(path))

    assert out_sr == sr
    assert isinstance(wav, torch.Tensor)
    assert wav.dtype == torch.float32
    assert wav.shape == (1, sr)  # (channels, frames)
    assert torch.allclose(wav[0], torch.from_numpy(samples), atol=1e-4)


def test_load_audio_stereo_channels_first(tmp_path):
    sr = 16000
    left = np.zeros(sr, dtype="float32")
    right = (0.2 * np.ones(sr)).astype("float32")
    stereo = np.stack([left, right], axis=1)  # soundfile expects (frames, channels)
    path = tmp_path / "stereo.wav"
    sf.write(path, stereo, sr)

    wav, out_sr = load_audio(str(path))

    assert out_sr == sr
    assert wav.shape == (2, sr)  # (channels, frames)
    assert wav.is_contiguous()
    assert torch.allclose(wav[1], torch.full((sr,), 0.2), atol=1e-4)


def test_load_audio_channels_last(tmp_path):
    sr = 8000
    stereo = np.zeros((sr, 2), dtype="float32")
    path = tmp_path / "channels_last.wav"
    sf.write(path, stereo, sr)

    wav, _ = load_audio(str(path), channels_first=False)

    assert wav.shape == (sr, 2)  # (frames, channels)


def test_safe_read_audio_resamples_to_target(tmp_path):
    """safe_read_audio should load via load_audio, mono-mix, and resample."""
    from backend.processing.vad import safe_read_audio

    src_sr = 48000
    samples = (0.05 * np.sin(2 * np.pi * 440 * np.arange(src_sr) / src_sr)).astype(
        "float32"
    )
    path = tmp_path / "resample.wav"
    sf.write(path, samples, src_sr)

    out = safe_read_audio(str(path), sampling_rate=16000)

    assert isinstance(out, torch.Tensor)
    assert out.ndim == 1  # mono, channel dimension squeezed
    # 1s at 48k resampled to 16k -> ~16000 frames
    assert abs(out.shape[0] - 16000) <= 1


def _tone(frequency: float, amplitude: float) -> np.ndarray:
    times = np.arange(RATE) / RATE
    return (amplitude * np.sin(2 * np.pi * frequency * times)).astype("float32")


STEREO = np.stack([_tone(220, 0.9), _tone(330, -0.3)])


@pytest.mark.parametrize(
    "audio",
    [
        pytest.param(torch.from_numpy(STEREO[0]), id="1-D tensor"),
        pytest.param(torch.from_numpy(STEREO[:1]), id="mono tensor"),
        pytest.param(torch.from_numpy(STEREO), id="stereo tensor"),
        pytest.param(STEREO, id="stereo array"),
    ],
)
def test_save_wav_pcm16_writes_16_bit_pcm_without_a_warning(tmp_path, audio):
    expected = np.asarray(audio).reshape(-1, RATE)  # (channels, frames)
    path = tmp_path / "out.wav"

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        save_wav_pcm16(str(path), audio, sampling_rate=RATE)

    info = sf.info(str(path))
    assert (info.format, info.subtype) == ("WAV", "PCM_16")
    assert (info.channels, info.samplerate) == (len(expected), RATE)
    written, _ = load_audio(str(path))
    assert written.shape == expected.shape
    assert np.abs(written.numpy() - expected).max() <= HALF_PCM16_STEP


def test_save_wav_pcm16_clips_out_of_range_samples(tmp_path):
    path = tmp_path / "loud.wav"

    save_wav_pcm16(
        str(path), torch.tensor([1.5, -1.5, 3.0, -3.0, 0.5]), sampling_rate=RATE
    )

    written, _ = sf.read(str(path), dtype="int16")
    assert written.tolist() == [32767, -32768, 32767, -32768, 16384]


def _writes_audio_through_torchaudio(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom):
        module = (node.module or "").split(".")[0]
        names = {alias.name for alias in node.names}
        return module in {"silero_vad", "torchaudio"} and bool(
            names & {"save_audio", "save"}
        )
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "save_audio"
    if isinstance(func, ast.Attribute):
        on_torchaudio = (
            isinstance(func.value, ast.Name) and func.value.id == "torchaudio"
        )
        return func.attr == "save_audio" or (on_torchaudio and func.attr == "save")
    return False


def test_backend_writes_wav_files_through_save_wav_pcm16():
    # torchaudio.save, which silero_vad.save_audio calls, hands bits_per_sample
    # to torchcodec's encoder, which ignores it and warns (#1178).
    offenders = []
    for path in sorted(BACKEND.rglob("*.py")):
        relative = path.relative_to(BACKEND)
        if relative.parts[0] == "tests":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(
            f"{relative}:{node.lineno}"
            for node in ast.walk(tree)
            if _writes_audio_through_torchaudio(node)
        )

    assert offenders == []
