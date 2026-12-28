"""CUDA waveform preparation around the pinned upstream Torch STFT/mel code.

Imports remain lazy so importing the runtime never imports Transformers.
The offline processor and the CPU streaming reference own separate extractors.
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np

from backend.processing.nemotron_types import NemotronGeometry, NemotronStateError

logger = logging.getLogger(__name__)

# One minute of audio.
PART_FRAMES = 6_000
# Whether parts give what the processor gives, by the threads torch computes with.
_same_in_parts: dict[int, bool] = {}
# Why the log has said that parts are not used, so that it says each only once.
_logged: set[str] = set()


def offline_inputs(processor: Any, audio: np.ndarray) -> Any:
    """The processor's answer for a whole recording, in a fifth of the memory.

    The processor takes 45 MiB for each minute. The speakers must not change with
    the way the features are made, so parts are used only where they give the same
    bits, which is tried once on noise. Elsewhere the processor makes them.
    """
    part = PART_FRAMES * NemotronGeometry().hop_length
    if len(audio) > part and _parts_match(processor):
        return _in_parts(processor.feature_extractor, audio)
    return _whole(processor, audio)


def _whole(processor: Any, audio: np.ndarray) -> Any:
    return processor(
        audio, sampling_rate=16000, is_streaming=False, return_tensors="pt"
    )


def _parts_match(processor: Any) -> bool:
    import torch

    from backend.processing.engines.errors import is_task_interruption

    threads = torch.get_num_threads()
    if threads not in _same_in_parts:
        try:
            _same_in_parts[threads] = _try_parts(processor)
        except Exception as exc:  # noqa: BLE001 -- boundary: the processor's own way needs no check
            if is_task_interruption(exc):
                raise
            # No answer: memory that is short now may be there for the next one.
            _log_once("the check failed and is tried again at the next one", exc)
            return False
    if not _same_in_parts[threads]:
        _log_once("they would not be the same on this processor")
    return _same_in_parts[threads]


def _try_parts(processor: Any) -> bool:
    # Three minutes that leave one frame over, and a little less that does not
    # divide by what a processor or its threads take at a time.
    noise = np.random.default_rng(710).standard_normal(
        3 * PART_FRAMES * NemotronGeometry().hop_length, dtype=np.float32
    ) * np.float32(0.1)
    return all(
        _same(_whole(processor, part), _in_parts(processor.feature_extractor, part))
        for part in (noise, noise[: len(noise) * 10 // 11])
    )


def _log_once(why: str, exc: Exception | None = None) -> None:
    if why not in _logged:
        _logged.add(why)
        logger.warning(
            "The final speaker model's features are made for a long recording at "
            "once, which takes 45 MB of memory a minute, and not in parts: %s.%s",
            why,
            f" {exc}" if exc else "",
        )


def _same(one: Any, other: Any) -> bool:
    import torch

    return set(one) == set(other) and all(torch.equal(one[k], other[k]) for k in one)


def _in_parts(extractor: Any, audio: np.ndarray) -> Any:
    """As the pinned processor does it, but for the Fourier step a part at a time.

    A frame's spectrum is its own. The filters are applied to all frames at once,
    because how that product rounds can depend on how many there are.
    """
    import torch
    from transformers.feature_extraction_utils import BatchFeature
    from transformers.models.nemotron_asr_streaming.feature_extraction_nemotron_asr_streaming import (
        LOG_ZERO_GUARD_VALUE,
    )

    hop, half = extractor.hop_length, extractor.n_fft // 2
    frames = len(audio) // hop + 1
    window = torch.hann_window(extractor.win_length, periodic=False)
    power = torch.empty((1, half + 1, frames))
    for start in range(0, frames, PART_FRAMES):
        end = min(start + PART_FRAMES, frames)
        first, last = start * hop - half, (end - 1) * hop + half
        part = torch.tensor(audio[max(first, 0) : last])
        # A part's first sample lacks the one before it, and the window is nought
        # there: it covers 400 of the 512 samples.
        part = torch.cat((part[:1], part[1:] - extractor.preemphasis * part[:-1]))
        before = max(-first, 0)
        part = torch.nn.functional.pad(
            part, (before, last - first - before - len(part))
        )
        spectrum = torch.stft(
            part[None],
            extractor.n_fft,
            hop_length=hop,
            win_length=extractor.win_length,
            window=window,
            return_complex=True,
            center=False,
        )
        magnitudes = torch.sqrt(torch.view_as_real(spectrum).pow(2).sum(-1))
        power[:, :, start:end] = magnitudes.pow(2)
    features = extractor.mel_filters @ power
    del power
    features = torch.log(features + LOG_ZERO_GUARD_VALUE).permute(0, 2, 1)
    mask = torch.arange(frames)[None, :] < frames - 1
    features *= mask.unsqueeze(-1)
    return BatchFeature({"input_features": features, "attention_mask": mask})


class CudaFrontend:
    """Move pre-emphasis, EOF padding, filters and masks to the chosen CUDA device."""

    def __init__(self, base: Any, *, device: str) -> None:
        self.base = base
        self.device = device
        self.base.mel_filters = base.mel_filters.to(device)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.base, name)

    def __call__(
        self,
        raw_speech: list[np.ndarray],
        sampling_rate: int,
        center: bool = True,
        is_last_audio_chunk: bool = False,
        **kwargs: Any,
    ) -> Any:
        import torch
        from transformers.feature_extraction_utils import BatchFeature

        if sampling_rate != 16000 or len(raw_speech) != 1:
            raise NemotronStateError(
                "Nemotron CUDA frontend requires one mono 16000 Hz waveform"
            )
        waveform = torch.as_tensor(
            np.stack(raw_speech), dtype=torch.float32, device=self.device
        )
        length = waveform.shape[1]
        if self.base.preemphasis is not None:
            waveform = torch.cat(
                (
                    waveform[:, :1],
                    waveform[:, 1:] - self.base.preemphasis * waveform[:, :-1],
                ),
                dim=1,
            )
        if is_last_audio_chunk and not center:
            padding = self.base.n_fft // 2 - self.base.hop_length
            waveform = torch.nn.functional.pad(waveform, (0, padding))
            length += padding
        features = self.base._torch_extract_fbank_features(
            waveform, device=self.device, center=center
        )
        valid = length // self.base.hop_length
        if not center:
            valid = (length - self.base.n_fft) // self.base.hop_length + 1
        mask = torch.arange(features.shape[1], device=self.device)[None, :] < valid
        features *= mask.unsqueeze(-1)
        return BatchFeature(
            {"input_features": features, "attention_mask": mask}, tensor_type="pt"
        )


def check_feature_equivalence(reference: Any, actual: Any) -> None:
    """Reject feature/mask drift at load acceptance and in fixture regression tests."""
    import torch

    expected_features = reference["input_features"]
    actual_features = actual["input_features"].cpu()
    if expected_features.shape != actual_features.shape:
        raise NemotronStateError("Nemotron CPU/CUDA feature shapes differ")
    if not torch.equal(reference["attention_mask"], actual["attention_mask"].cpu()):
        raise NemotronStateError("Nemotron CPU/CUDA attention masks differ")
    if not torch.allclose(expected_features, actual_features, atol=2e-4, rtol=1e-5):
        raise NemotronStateError(
            "Nemotron CPU/CUDA features exceed atol=2e-4, rtol=1e-5"
        )


def check_streaming_frontend(reference: Any, actual: Any, *, device: str) -> None:
    """Accept one loaded frontend on fixed first, regular and both EOF paths.

    Local deterministic noise exercises nonzero features without fixture I/O or
    model/cache mutation. Include unaligned EOF and the shortest first EOF that
    emits a frame. This bounded check never runs on serving windows.
    """
    import torch

    geometry = NemotronGeometry()
    windows = (
        (geometry.num_samples_first_audio_chunk, True, False),
        (geometry.num_samples_per_audio_chunk, False, False),
        (5921, False, True),
        (560, False, True),
        (800, True, True),
        (160, True, True),
    )
    audio = np.random.default_rng(710).standard_normal(
        geometry.num_samples_per_audio_chunk
    ).astype(np.float32) * np.float32(0.1)
    with (
        torch.inference_mode(),
        torch.autocast(device_type=device.split(":")[0], enabled=False),
    ):
        for samples, first, last in windows:
            options = dict(
                sampling_rate=16000,
                is_streaming=True,
                is_first_audio_chunk=first,
                is_last_audio_chunk=last,
                return_tensors="pt",
            )
            check_feature_equivalence(
                reference(audio[:samples], **options),
                actual(audio[:samples], **options),
            )
