"""The 16 kHz mono file the final pass reads keeps the recording's level.

ffmpeg's ``loudnorm`` used to run over it before VAD; without it, speaker
separation measured better on AMI (#1233).
"""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from backend.processing.audio_preprocessing import preprocess_audio_for_vad

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"
)


@needs_ffmpeg
def test_vad_input_is_16k_mono_at_the_recording_s_own_level(tmp_path: Path) -> None:
    rate = 48_000
    times = np.arange(rate * 3) / rate
    quiet_tone = 0.05 * np.sin(2 * np.pi * 440.0 * times)
    source = tmp_path / "quiet.wav"
    sf.write(source, quiet_tone.astype(np.float32), rate, subtype="PCM_16")

    processed = preprocess_audio_for_vad(str(source))
    assert processed is not None
    try:
        audio, processed_rate = sf.read(processed, dtype="float32")
        info = sf.info(processed)
    finally:
        Path(processed).unlink()

    assert (info.channels, processed_rate) == (1, 16_000)
    assert info.duration == pytest.approx(3.0, abs=0.05)
    rms = float(np.sqrt(np.mean(np.square(audio))))
    assert rms == pytest.approx(0.05 / np.sqrt(2), rel=0.05)
