"""Hear again the speech community-1's segmentation model gives to nobody (#1268).

The segmentation model can score clear, loud speech as nobody's for up to a
minute at a time. On one meeting of 18 speakers that left 28 gaps of 5 s or more
in the turns, 396 s in all, in the voices of five people it heard elsewhere in
the same meeting. Voice activity detection, Nemotron and transcription all heard
them, and so does the same model when the audio is played faster.

Where Nemotron is in the union it covers such gaps, so only a meeting with too
many voices for it, which keeps community-1 alone, listens again
(``final_diarization.diarize_final_audio``). Where every frame of a stretch of
``MIN_STRETCH_S`` or more is nobody's, the windows that reach into it are scored
once more from audio played ``SPEED`` times faster. A stretch where that finds at
least ``MIN_HEARD_S`` of speech takes the new scores, whole windows at a time,
because each window numbers its speakers for itself, so up to 10 s on either
side is scored again too. A stretch of real silence is silent in both listens and
is not taken.

The first run's scores and voice embeddings are kept (``FirstListen``), so the
second run embeds only the windows it scored again. It clusters all of them
afresh, and the new turns get their speakers the way every turn does.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from pyannote.core import SlidingWindowFeature

logger = logging.getLogger(__name__)

# Pitch and tempo rise together. On that meeting 1.05 times found 48% of the
# missed speech, 1.10 89%, and every speed from 1.15 to 1.40 98% or more, with
# silence as silent as before. 5/4 is well inside that range.
SPEED_UP, SPEED_DOWN = 5, 4
SPEED = SPEED_UP / SPEED_DOWN
MIN_STRETCH_S = 5.0
MIN_HEARD_S = 2.0


@dataclass
class FirstListen:
    """What a community-1 run heard, in host memory, for a second to start from."""

    scores: Any = None
    embeddings: np.ndarray | None = None

    def hook(self, step: str, artefact: Any, completed: Any = None, **_: Any) -> None:
        """pyannote's hook: a step's result comes without ``completed``."""
        if completed is None and step == "segmentation":
            self.scores = artefact
        elif completed is None and step == "embeddings":
            self.embeddings = artefact


def unheard_stretches(count: np.ndarray, frame_s: float) -> list[tuple[int, int]]:
    """Frame ranges ``[first, last)`` of ``MIN_STRETCH_S`` or more with no speaker."""
    nobody = np.r_[0, (np.asarray(count) == 0).astype(np.int8), 0]
    edges = np.flatnonzero(np.diff(nobody))
    return [
        (int(first), int(last))
        for first, last in zip(edges[::2], edges[1::2], strict=True)
        if (last - first) * frame_s >= MIN_STRETCH_S
    ]


def _speakers_per_frame(pipeline: Any, scores: SlidingWindowFeature) -> np.ndarray:
    """Speakers in each frame of the file, as the pipeline itself counts them."""
    field = pipeline._segmentation.model.receptive_field
    return pipeline.speaker_count(scores, field, warm_up=(0.0, 0.0)).data[:, 0]


def _score_faster(
    pipeline: Any, file: Any, starts: list[float], frames: int
) -> np.ndarray:
    """Scores for the windows at ``starts`` (seconds), from audio played ``SPEED``
    times faster, on each window's own ``frames``.

    The model still reads its usual length, so it reads ``SPEED`` times as much
    audio, centred on the window.
    """
    import torch
    from pyannote.core import Segment
    from scipy.signal import resample_poly

    inference = pipeline._segmentation
    length_s = inference.duration
    margin_s = length_s * (SPEED - 1) / 2
    samples = round(length_s * pipeline._audio.sample_rate)
    field = inference.model.receptive_field
    first_frame_s = field.start + field.duration / 2
    # Where each of the window's frames falls among the frames of the fast copy.
    times_s = first_frame_s + np.arange(frames) * field.step
    fast_frame = ((times_s + margin_s) / SPEED - first_frame_s) / field.step
    lookup = np.clip(np.rint(fast_frame), 0, frames - 1).astype(int)

    scored = []
    for at in range(0, len(starts), inference.batch_size):
        batch = []
        for start in starts[at : at + inference.batch_size]:
            around = Segment(start - margin_s, start + length_s + margin_s)
            waveform, _ = pipeline._audio.crop(file, around, mode="pad")
            fast = resample_poly(waveform.numpy(), SPEED_DOWN, SPEED_UP, axis=1)
            batch.append(torch.from_numpy(fast[:, :samples].copy()))
        scored.append(inference.infer(torch.stack(batch))[:, lookup])
    return np.concatenate(scored)


def rescore(
    pipeline: Any, file: Any, scores: SlidingWindowFeature
) -> tuple[SlidingWindowFeature, np.ndarray, dict[str, int]]:
    """``scores`` with the windows of unheard speech scored again, which windows
    those are, and how many stretches had no speaker and how many held speech."""
    from pyannote.core import SlidingWindowFeature

    frame_s = pipeline._segmentation.model.receptive_field.step
    stretches = unheard_stretches(_speakers_per_frame(pipeline, scores), frame_s)
    counts = {"stretches": len(stretches), "heard": 0}
    if not stretches:
        return scores, np.zeros(0, dtype=int), counts

    window = scores.sliding_window
    starts = window.start + np.arange(len(scores.data)) * window.step
    reaching = [
        np.flatnonzero(
            (starts + window.duration > first * frame_s) & (starts < last * frame_s)
        )
        for first, last in stretches
    ]
    wanted = np.unique(np.concatenate(reaching))
    second = scores.data.copy()
    second[wanted] = _score_faster(
        pipeline, file, [float(starts[i]) for i in wanted], second.shape[1]
    )
    speech = _speakers_per_frame(pipeline, SlidingWindowFeature(second, window)) > 0

    merged = scores.data.copy()
    taken = np.zeros(len(merged), dtype=bool)
    for (first, last), windows in zip(stretches, reaching, strict=True):
        if speech[first:last].sum() * frame_s >= MIN_HEARD_S:
            merged[windows] = second[windows]
            taken[windows] = True
            counts["heard"] += 1
    return SlidingWindowFeature(merged, window), np.flatnonzero(taken), counts


def listen_again(
    pipeline: Any, audio_path: str, first: FirstListen
) -> tuple[Any, dict[str, int]]:
    """Community-1's output with the unheard speech in it, or None where there is
    none, and ``rescore``'s counts."""
    import soundfile as sf
    import torch
    from pyannote.core import SlidingWindow, SlidingWindowFeature

    if first.scores is None or first.embeddings is None:
        return None, {"stretches": 0, "heard": 0}
    # Read once: given a path, pyannote opens the file again for every window.
    audio, sample_rate = sf.read(audio_path, dtype="float32", always_2d=True)
    file: dict[str, Any] = {
        "waveform": torch.from_numpy(audio.T),
        "sample_rate": sample_rate,
        "uri": Path(audio_path).stem,
    }
    scores, taken, counts = rescore(pipeline, file, first.scores)
    if not taken.size:
        return None, counts

    window = scores.sliding_window
    embeddings = first.embeddings.copy()
    for run in np.split(taken, np.flatnonzero(np.diff(taken) > 1) + 1):
        start = window.start + run[0] * window.step
        embeddings[run] = pipeline.get_embeddings(
            file,
            SlidingWindowFeature(
                scores.data[run],
                SlidingWindow(start=start, duration=window.duration, step=window.step),
            ),
            exclude_overlap=pipeline.embedding_exclude_overlap,
        )

    # In training mode pyannote takes both from the file and runs neither model.
    file[pipeline.CACHED_SEGMENTATION] = scores
    file["training_cache/embeddings"] = {"embeddings": embeddings}
    pipeline.training = True
    try:
        return pipeline(file), counts
    finally:
        pipeline.training = False
