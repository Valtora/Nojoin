"""CPU-only test caches and window observations for the real packet scheduler."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any

import numpy as np

from backend.processing.nemotron_types import NativeWindowResult, NemotronGeometry


def cache_with_token(token: int) -> Any:
    cache = SimpleNamespace(
        embeds=np.zeros((1, 264, 512), np.float32),
        probs=np.zeros((1, 264, 8), np.float32),
        fifo=np.zeros((1, 264, 512), np.float32),
        num_cache_frames=0,
        num_fifo_frames=0,
        is_initialized=True,
        is_compressed=False,
        speaker_cache_length=264,
        fifo_length=264,
        speaker_cache_update_period=222,
        num_speakers=8,
        subsampling_factor=8,
    )
    cache.embeds[0, 0, 0] = token
    return cache


class ObservedRuntime:
    geometry: NemotronGeometry
    calls: list[tuple[str, int, bool, bool]]

    def __init__(self) -> None:
        self.geometry = NemotronGeometry()
        self.calls = []

    def infer_window(
        self,
        audio_window: np.ndarray,
        *,
        is_first: bool,
        is_last: bool,
        speaker_cache: Any | None,
    ) -> NativeWindowResult:
        previous = 0 if speaker_cache is None else int(speaker_cache.embeds[0, 0, 0])
        assert previous == len(self.calls), (
            "cache token did not follow the window sequence"
        )
        self.calls.append(
            (
                hashlib.sha256(audio_window.tobytes()).hexdigest(),
                len(audio_window),
                is_first,
                is_last,
            )
        )
        frames = self.geometry.output_frames(
            len(audio_window), first=is_first, last=is_last
        )
        probabilities = np.full((frames, 8), 0.125, np.float32)
        return NativeWindowResult(probabilities, cache_with_token(previous + 1))


# Speakers 1-8 found channels 0-7, six seconds each, which fills all eight by
# 48 s. A ninth voice arrives on speaker 3's channel, as Nemotron puts one once
# its channels are full.
CHANNEL_OF = {**{k: k - 1 for k in range(1, 9)}, 9: 2}
EIGHT = [(6 * k, 6 * k + 6, k + 1) for k in range(8)]


class TrackRuntime(ObservedRuntime):
    """Nemotron's output read from the speaker ids the fake audio carries.

    The audio is ``live_label_fakes.speaker_audio``: each sample holds the id of
    the speaker talking, so each 10 ms frame is active on that speaker's channel.
    """

    asset_fingerprint = "track-assets"
    runtime_fingerprint = "track-runtime"

    def infer_window(
        self, audio_window: np.ndarray, **kwargs: Any
    ) -> NativeWindowResult:
        result = super().infer_window(audio_window, **kwargs)
        offset = 0 if kwargs["is_first"] else NemotronGeometry().n_fft // 2
        probabilities = np.full_like(result.probabilities, 0.01)
        for frame in range(len(probabilities)):
            sample = min(len(audio_window) - 1, offset + frame * 160 + 80)
            speaker = int(round(float(audio_window[sample])))
            if speaker:
                probabilities[frame, CHANNEL_OF[speaker]] = 0.9
        return NativeWindowResult(probabilities, result.speaker_cache)
