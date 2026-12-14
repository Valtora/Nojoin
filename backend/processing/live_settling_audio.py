"""Bounded rolling audio and speech gates on the original capture clock."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from backend.processing.live_audio_buffer import LIVE_SAMPLE_RATE


def chunk_ends_ms(
    temp_dir: Path, first_sequence: int, last_sequence: int, audio_end_ms: int
) -> list[tuple[int, int]]:
    """Each drained chunk's sequence and capture-clock end, oldest first.

    Counted back from the run's end with the reader ``rolling_audio_tail``
    uses, so a tail read from a chunk ends exactly where it says.
    """
    from backend.processing.live_audio_buffer import _read_live_audio_channels

    ends = [(last_sequence, audio_end_ms)]
    samples = 0
    for sequence in range(last_sequence, first_sequence, -1):
        audio = _read_live_audio_channels(str(temp_dir / f"{sequence}.wav"))
        samples += int(audio.size(-1))
        ends.append(
            (sequence - 1, audio_end_ms - round(samples * 1000 / LIVE_SAMPLE_RATE))
        )
    return ends[::-1]


def settling_step_ends(
    chunks: Sequence[tuple[int, int]], start_ms: int, window_ms: int
) -> list[tuple[int, int]]:
    """The (sequence, audio end) of each settling step a drained run takes.

    A run that fits in the window takes one step, its last chunk, as when the
    lane keeps up. A longer one, drained after the worker fell behind (#1200),
    steps from ``start_ms`` at chunk boundaries about half a window apart, so
    every stretch of it is decoded, no decode is longer than the window, and a
    word cut off at one decode's end is decoded whole by the next.
    """
    *earlier, final = chunks
    steps: list[tuple[int, int]] = []
    reach = start_ms
    index = 0
    while index < len(earlier) and final[1] - window_ms > reach:
        # The newest chunk whose window still reaches back to ``reach``; a chunk
        # longer than half the window is taken anyway, so the steps advance.
        while index + 1 < len(earlier) and earlier[index + 1][1] - window_ms <= reach:
            index += 1
        steps.append(earlier[index])
        reach = earlier[index][1] - window_ms // 2
        index += 1
    return [*steps, final]


def rolling_audio_tail(
    temp_dir: Path, latest_sequence: int, window_s: float
) -> tuple[Any, float]:
    """Read a bounded mono tail without changing capture or diariser checkpoints."""
    from backend.processing.live_audio_buffer import _mix_live_audio_channels

    channels, duration = rolling_channel_tail(temp_dir, latest_sequence, window_s)
    return _mix_live_audio_channels(channels), duration


def rolling_channel_tail(
    temp_dir: Path, latest_sequence: int, window_s: float
) -> tuple[Any, float]:
    """Read recent original source channels, keeping the total input cap."""
    import torch

    from backend.processing.live_audio_buffer import (
        _concat_live_audio_channels,
        _read_live_audio_channels,
    )

    remaining = int(window_s * LIVE_SAMPLE_RATE)
    parts = []
    sequence = latest_sequence
    latest_duration_s = 0.0
    while remaining > 0 and sequence >= 0:
        path = temp_dir / f"{sequence}.wav"
        if not path.exists():
            break
        audio = _read_live_audio_channels(str(path))
        if sequence == latest_sequence:
            latest_duration_s = audio.size(-1) / LIVE_SAMPLE_RATE
        selected = audio[:, -remaining:]
        parts.append(selected)
        remaining -= selected.size(-1)
        sequence -= 1
    tail = (
        _concat_live_audio_channels(list(reversed(parts)))
        if parts
        else torch.zeros((1, 0))
    )
    return tail, latest_duration_s


def chunk_has_speech(
    *,
    audio: Any,
    audio_start_s: float,
    chunk_bounds_s: tuple[float, float],
    vad_spans: list[tuple[float, float]],
    diariser_spans: list[tuple[float, float]],
) -> bool:
    """Open for VAD OR available diariser speech after masking muted samples."""
    chunk_start_s, chunk_end_s = chunk_bounds_s
    for start, end in [*vad_spans, *diariser_spans]:
        left = max(start, audio_start_s, chunk_start_s)
        right = min(end, chunk_end_s)
        if right <= left:
            continue
        first = max(0, int(round((left - audio_start_s) * LIVE_SAMPLE_RATE)))
        stop = max(first, int(round((right - audio_start_s) * LIVE_SAMPLE_RATE)))
        if bool((audio[first:stop].abs() > 1e-7).any()):
            return True
    return False
