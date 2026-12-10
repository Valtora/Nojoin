import logging
import os
import threading
from collections.abc import Mapping
from typing import Any, Dict, Tuple

import numpy as np
import torch
import torchaudio

from backend.processing.processing_tuning import (
    TUNING_SPECS,
    VAD_THRESHOLD_KEY,
    normalise_tuning_value,
)
from backend.processing.vad_muting import VAD_EDGE_MUTE_MS
from backend.utils.audio import load_audio

# silero_vad calls torch.set_num_threads(1) when it is first imported, which
# would leave every later torch CPU op in the worker process, CPU diarisation
# included, on one thread (#435). Import it here and nowhere else in backend/,
# and put the count back.
_torch_threads = torch.get_num_threads()
import silero_vad  # noqa: E402

torch.set_num_threads(_torch_threads)
del _torch_threads

logger = logging.getLogger(__name__)

# One Silero model per device, loaded on first use and kept for the life of the
# worker process (#776). The live lane runs VAD on every 2 s chunk, and loading
# the model took longer than running it there. get_speech_timestamps resets the
# model's state before each input, so a reused model finds the same speech.
_VAD_MODELS: dict[str, Any] = {}
# The model carries recurrent state from one 32 ms window to the next, so two
# threads must never run it at once. The lock covers the first load as well.
_VAD_LOCK = threading.Lock()


def _cached_vad_model(device: torch.device) -> Any:
    """The model on ``device``, loading it once. A failed load caches nothing."""
    key = str(device)
    model = _VAD_MODELS.get(key)
    if model is None:
        model = silero_vad.load_silero_vad()
        if hasattr(model, "to"):
            model.to(device)
        _VAD_MODELS[key] = model
        logger.info(f"[VAD] Model loaded successfully on {device}")
    return model


def _vad_model(device: torch.device) -> tuple[Any, torch.device]:
    """The model to run and the device it runs on. Hold ``_VAD_LOCK``.

    A GPU load that fails falls back to the CPU for this call only, and the
    next call tries the GPU again, as a load on every call used to.
    """
    try:
        return _cached_vad_model(device), device
    except Exception as e:
        logger.error(f"[VAD] Failed to load model on {device}: {e}")
        if device.type != "cuda":
            raise
        logger.warning("[VAD] Attempting fallback to CPU")
        cpu = torch.device("cpu")
        return _cached_vad_model(cpu), cpu


def safe_read_audio(
    path: str, sampling_rate: int = 16000, preserve_channels: bool = False
):
    """
    Reads audio into a (channels, frames) tensor and resamples to ``sampling_rate``.

    Uses the explicit soundfile loader (backend.utils.audio.load_audio) instead of
    torchaudio.load: torchaudio 2.11 ignores the backend argument and routes I/O
    through torchcodec. Replicates silero_vad.read_audio functionality.
    """

    wav, sr = load_audio(path)

    if wav.ndim == 1:
        wav = wav.unsqueeze(0)

    if not preserve_channels and wav.size(0) > 1:
        wav = wav.mean(dim=0, keepdim=True)

    if sr != sampling_rate:
        transform = torchaudio.transforms.Resample(orig_freq=sr, new_freq=sampling_rate)
        wav = transform(wav)

    if preserve_channels:
        return wav

    return wav.squeeze(0)


def mute_non_speech_segments(
    input_wav_path: str,
    output_wav_path: str,
    sampling_rate: int = 16000,
    threshold: float | None = None,
    window_size_samples: int = 512,
    min_speech_duration_ms: int | None = None,
    min_silence_duration_ms: int | None = None,
    fade_duration_ms: int | None = None,
    silence_method: str | None = None,  # "mute" or "fade"
    start_mute_ms: int = VAD_EDGE_MUTE_MS,  # Mute first X ms: recording artifacts
    end_mute_ms: int = VAD_EDGE_MUTE_MS,  # Mute last X ms: recording artifacts
    config: Mapping[str, Any] | None = None,
) -> Tuple[bool, float]:
    """
    Uses Silero VAD to mute non-speech segments in a WAV file with enhanced metrics and quality improvements.

    Args:
        input_wav_path: Path to input WAV file
        output_wav_path: Path to output WAV file
        sampling_rate: Audio sampling rate (default: 16000)
        threshold: VAD threshold for speech detection (default: 0.5)
        window_size_samples: Window size for VAD processing (default: 512)
        min_speech_duration_ms: Minimum speech segment duration to keep (default: 300ms)
        min_silence_duration_ms: Minimum silence gap to preserve (default: 100ms)
        fade_duration_ms: Fade duration for smooth transitions (default: 50ms)
        silence_method: Method for handling non-speech ("mute" or "fade")
        start_mute_ms: Duration in ms to forcibly mute at the start (default:
            VAD_EDGE_MUTE_MS, 1000 ms)
        end_mute_ms: Duration in ms to forcibly mute at the end (default:
            VAD_EDGE_MUTE_MS, 1000 ms)
        config: The recording owner's merged settings; a valid ``vad_threshold``
            there overrides the install's VAD threshold.

    Returns:
        Tuple (success: bool, speech_duration_seconds: float)

    Any of threshold, min_speech_duration_ms, min_silence_duration_ms,
    fade_duration_ms, and silence_method left as None default from the user's
    VAD settings (get_vad_config_from_settings), matching the live path.
    """
    vad_config = get_vad_config_from_settings(config)
    if threshold is None:
        threshold = vad_config["threshold"]
    if min_speech_duration_ms is None:
        min_speech_duration_ms = vad_config["min_speech_duration_ms"]
    if min_silence_duration_ms is None:
        min_silence_duration_ms = vad_config["min_silence_duration_ms"]
    if fade_duration_ms is None:
        fade_duration_ms = vad_config["fade_duration_ms"]
    if silence_method is None:
        silence_method = vad_config["silence_method"]

    try:
        logger.info("[VAD] Starting VAD processing...")
        logger.info(f"[VAD] Input: {input_wav_path}")
        logger.info(f"[VAD] Output: {output_wav_path}")
        logger.info(
            f"[VAD] Parameters: threshold={threshold}, min_speech={min_speech_duration_ms}ms, "
            f"min_silence={min_silence_duration_ms}ms, fade={fade_duration_ms}ms, method={silence_method}, "
            f"start_mute={start_mute_ms}ms, end_mute={end_mute_ms}ms"
        )

        if not os.path.exists(input_wav_path):
            logger.error(f"[VAD] Input file does not exist: {input_wav_path}")
            return False, 0.0

        input_file_size = os.path.getsize(input_wav_path)
        logger.info(f"[VAD] Input file size: {input_file_size:,} bytes")

        # Load audio using safe_read_audio to avoid torchcodec issues
        wav = safe_read_audio(input_wav_path, sampling_rate=sampling_rate)
        logger.info(f"[VAD] Loaded audio shape: {wav.shape}, dtype: {wav.dtype}")

        wav_np = wav.cpu().numpy() if hasattr(wav, "cpu") else np.array(wav)
        total_samples = len(wav_np)
        total_duration_s = total_samples / sampling_rate
        logger.info(
            f"[VAD] Audio duration: {total_duration_s:.2f}s ({total_samples:,} samples at {sampling_rate}Hz)"
        )

        from backend.utils.config_manager import config_manager

        device_str = config_manager.get("processing_device", "auto")
        device = torch.device("cpu")

        if device_str == "auto":
            if torch.cuda.is_available():
                device = torch.device("cuda")
                logger.info("[VAD] Auto-detected GPU available, using CUDA")
            else:
                logger.info("[VAD] Auto-detected GPU unavailable, using CPU")
        elif device_str == "cuda":
            if torch.cuda.is_available():
                device = torch.device("cuda")
                logger.info("[VAD] Configured for CUDA, using GPU")
            else:
                logger.warning(
                    "[VAD] Configured for CUDA but not available, falling back to CPU"
                )

        with _VAD_LOCK:
            model, device = _vad_model(device)

            logger.info("[VAD] Running speech detection...")

            wav_tensor = torch.from_numpy(wav_np).to(device)

            speech_timestamps = silero_vad.get_speech_timestamps(
                wav_tensor,
                model,
                sampling_rate=sampling_rate,
                threshold=threshold,
                window_size_samples=window_size_samples,
                min_speech_duration_ms=min_speech_duration_ms,
                min_silence_duration_ms=min_silence_duration_ms,
            )

        vad_metrics = _calculate_vad_metrics(
            speech_timestamps, total_duration_s, sampling_rate
        )
        _log_vad_metrics(vad_metrics, input_wav_path)

        processed_audio = _apply_vad_processing(
            wav_np,
            speech_timestamps,
            sampling_rate,
            fade_duration_ms,
            silence_method,
            start_mute_ms,
            end_mute_ms,
        )

        processed_audio_tensor = torch.from_numpy(processed_audio.astype(np.float32))

        # Saved as [channels, samples].
        if processed_audio_tensor.ndim == 1:
            processed_audio_tensor = processed_audio_tensor.unsqueeze(0)

        from backend.utils.audio import save_wav_pcm16

        save_wav_pcm16(
            output_wav_path, processed_audio_tensor, sampling_rate=sampling_rate
        )

        output_file_size = os.path.getsize(output_wav_path)
        logger.info(f"[VAD] Output file size: {output_file_size:,} bytes")
        logger.info("[VAD] VAD processing completed successfully")

        return True, vad_metrics["speech_duration_s"]

    except AssertionError as ae:
        logger.error(f"[VAD] Assertion failed: {ae}", exc_info=True)
        return False, 0.0
    except Exception as e:
        logger.error(
            f"[VAD] Processing failed for {input_wav_path}: {e}", exc_info=True
        )
        return False, 0.0


def _calculate_vad_metrics(
    speech_timestamps: list, total_duration_s: float, sampling_rate: int
) -> Dict[str, Any]:
    """Calculate detailed VAD metrics for logging."""
    if not speech_timestamps:
        return {
            "total_duration_s": total_duration_s,
            "speech_duration_s": 0.0,
            "silence_duration_s": total_duration_s,
            "speech_percentage": 0.0,
            "silence_percentage": 100.0,
            "num_speech_segments": 0,
            "avg_speech_segment_duration_s": 0.0,
            "longest_speech_segment_s": 0.0,
            "longest_silence_gap_s": total_duration_s,
        }

    speech_duration_s = sum(
        (seg["end"] - seg["start"]) / sampling_rate for seg in speech_timestamps
    )
    silence_duration_s = total_duration_s - speech_duration_s

    speech_percentage = (speech_duration_s / total_duration_s) * 100
    silence_percentage = 100 - speech_percentage

    num_segments = len(speech_timestamps)
    segment_durations = [
        (seg["end"] - seg["start"]) / sampling_rate for seg in speech_timestamps
    ]
    avg_segment_duration_s = (
        sum(segment_durations) / num_segments if num_segments > 0 else 0.0
    )
    longest_segment_s = max(segment_durations) if segment_durations else 0.0

    longest_silence_gap_s = 0.0
    if num_segments > 1:
        for i in range(1, num_segments):
            gap_duration = (
                speech_timestamps[i]["start"] - speech_timestamps[i - 1]["end"]
            ) / sampling_rate
            longest_silence_gap_s = max(longest_silence_gap_s, gap_duration)

        # Check silence at beginning and end
        if speech_timestamps[0]["start"] > 0:
            longest_silence_gap_s = max(
                longest_silence_gap_s, speech_timestamps[0]["start"] / sampling_rate
            )

        last_end = speech_timestamps[-1]["end"] / sampling_rate
        if last_end < total_duration_s:
            longest_silence_gap_s = max(
                longest_silence_gap_s, total_duration_s - last_end
            )

    return {
        "total_duration_s": total_duration_s,
        "speech_duration_s": speech_duration_s,
        "silence_duration_s": silence_duration_s,
        "speech_percentage": speech_percentage,
        "silence_percentage": silence_percentage,
        "num_speech_segments": num_segments,
        "avg_speech_segment_duration_s": avg_segment_duration_s,
        "longest_speech_segment_s": longest_segment_s,
        "longest_silence_gap_s": longest_silence_gap_s,
    }


def _log_vad_metrics(metrics: Dict[str, Any], input_path: str) -> None:
    """Log detailed VAD metrics at INFO level."""
    logger.info("[VAD] ═══ VAD PROCESSING METRICS ═══")
    logger.info(f"[VAD] File: {os.path.basename(input_path)}")
    logger.info(f"[VAD] Total Duration: {metrics['total_duration_s']:.2f}s")
    logger.info(
        f"[VAD] Speech Duration: {metrics['speech_duration_s']:.2f}s ({metrics['speech_percentage']:.1f}%)"
    )
    logger.info(
        f"[VAD] Silence Duration: {metrics['silence_duration_s']:.2f}s ({metrics['silence_percentage']:.1f}%)"
    )
    logger.info(f"[VAD] Speech Segments: {metrics['num_speech_segments']}")

    if metrics["num_speech_segments"] > 0:
        logger.info(
            f"[VAD] Average Speech Segment: {metrics['avg_speech_segment_duration_s']:.2f}s"
        )
        logger.info(
            f"[VAD] Longest Speech Segment: {metrics['longest_speech_segment_s']:.2f}s"
        )
        logger.info(
            f"[VAD] Longest Silence Gap: {metrics['longest_silence_gap_s']:.2f}s"
        )

    # Quality assessment
    if metrics["speech_percentage"] < 10:
        logger.warning(
            f"[VAD] Low speech content detected ({metrics['speech_percentage']:.1f}%) - consider reviewing recording quality"
        )
    elif metrics["speech_percentage"] > 90:
        logger.info(
            f"[VAD] High speech content detected ({metrics['speech_percentage']:.1f}%) - minimal silence removal"
        )
    else:
        logger.info(
            f"[VAD] Normal speech/silence ratio detected ({metrics['speech_percentage']:.1f}% speech)"
        )

    logger.info("[VAD] ═══ END VAD METRICS ═══")


def _apply_vad_processing(
    wav_np: np.ndarray,
    speech_timestamps: list,
    sampling_rate: int,
    fade_duration_ms: int,
    silence_method: str,
    start_mute_ms: int = 0,
    end_mute_ms: int = 0,
) -> np.ndarray:
    """Apply VAD processing with improved quality handling."""
    if not speech_timestamps:
        logger.warning("[VAD] No speech detected - returning silence")
        return np.zeros_like(wav_np)

    processed_audio = np.zeros_like(wav_np)
    fade_samples = int((fade_duration_ms / 1000.0) * sampling_rate)
    start_mute_samples = int((start_mute_ms / 1000.0) * sampling_rate)
    end_mute_samples = int((end_mute_ms / 1000.0) * sampling_rate)
    total_samples = len(wav_np)

    for i, seg in enumerate(speech_timestamps):
        start_sample = seg["start"]
        end_sample = seg["end"]

        # Apply start/end mute constraints
        # If a segment overlaps with the mute zone, trim it
        original_start = start_sample
        original_end = end_sample

        start_sample = max(start_sample, start_mute_samples)
        end_sample = min(end_sample, total_samples - end_mute_samples)

        if start_sample >= end_sample:
            logger.debug(
                f"[VAD] Segment {i + 1} fully muted by start/end padding ({original_start}-{original_end})"
            )
            continue

        start_sample = max(0, start_sample)
        end_sample = min(len(wav_np), end_sample)

        if start_sample >= end_sample:
            continue

        segment_audio = wav_np[start_sample:end_sample].copy()

        # Apply fade-in/fade-out for smoother transitions
        if silence_method == "fade" and fade_samples > 0:
            segment_len = len(segment_audio)

            if segment_len > fade_samples:
                fade_in = np.linspace(0, 1, fade_samples)
                segment_audio[:fade_samples] *= fade_in

            if segment_len > fade_samples:
                fade_out = np.linspace(1, 0, fade_samples)
                segment_audio[-fade_samples:] *= fade_out

        processed_audio[start_sample:end_sample] = segment_audio

        logger.debug(
            f"[VAD] Preserved speech segment {i + 1}/{len(speech_timestamps)}: "
            f"{start_sample / sampling_rate:.2f}s - {end_sample / sampling_rate:.2f}s"
        )

    return processed_audio


def detect_speech_segments(
    audio,
    sample_rate: int = 16000,
    min_silence_duration_ms: int | None = None,
    speech_pad_ms: int | None = None,
    config: Mapping[str, Any] | None = None,
) -> list:
    """Return speech-region boundaries for a 16 kHz mono audio buffer.

    audio: either a 1-D torch tensor of 16 kHz mono samples, OR a path to a WAV file.
    min_silence_duration_ms: optional override for the minimum silence gap (ms).
        When not None, it overrides the value from get_vad_config_from_settings();
        when None, the config/default value is used (behaviour unchanged).
    speech_pad_ms: optional override for the per-region padding (ms) applied by
        silero VAD. When not None, it overrides the value from
        get_vad_config_from_settings(); when None, the config/default value is
        used (behaviour unchanged for the batch path).
    config: the recording owner's merged settings; a valid ``vad_threshold``
        there overrides the install's VAD threshold.
    Returns: list[dict] of {"start": float_seconds, "end": float_seconds}.
    """
    from pathlib import Path

    from backend.utils.config_manager import config_manager

    device_str = config_manager.get("processing_device", "auto")
    device = torch.device("cpu")

    if device_str == "auto":
        if torch.cuda.is_available():
            device = torch.device("cuda")
            logger.info("[VAD] Auto-detected GPU available, using CUDA")
        else:
            logger.info("[VAD] Auto-detected GPU unavailable, using CPU")
    elif device_str == "cuda":
        if torch.cuda.is_available():
            device = torch.device("cuda")
            logger.info("[VAD] Configured for CUDA, using GPU")
        else:
            logger.warning(
                "[VAD] Configured for CUDA but not available, falling back to CPU"
            )

    if isinstance(audio, (str, Path)):
        tensor = safe_read_audio(str(audio), sampling_rate=sample_rate)
    else:
        tensor = audio

    if not isinstance(tensor, torch.Tensor):
        tensor = torch.from_numpy(np.array(tensor))

    # Merge VAD parameters from settings, falling back to sensible defaults.
    vad_config = get_vad_config_from_settings(config)
    threshold = vad_config.get("threshold", 0.5)
    min_speech_duration_ms = vad_config.get("min_speech_duration_ms", 250)
    if min_silence_duration_ms is None:
        min_silence_duration_ms = vad_config.get("min_silence_duration_ms", 2000)
    if speech_pad_ms is None:
        speech_pad_ms = vad_config.get("speech_pad_ms", 30)

    with _VAD_LOCK:
        model, device = _vad_model(device)
        timestamps = silero_vad.get_speech_timestamps(
            tensor.to(device),
            model,
            sampling_rate=sample_rate,
            return_seconds=True,
            threshold=threshold,
            min_speech_duration_ms=min_speech_duration_ms,
            min_silence_duration_ms=min_silence_duration_ms,
            speech_pad_ms=speech_pad_ms,
        )

    # Normalise the dict shape and coerce to float seconds.
    return [
        {"start": float(seg["start"]), "end": float(seg["end"])} for seg in timestamps
    ]


def get_vad_config_from_settings(
    overrides: Mapping[str, Any] | None = None,
) -> Dict[str, Any]:
    """Get VAD configuration from application settings.

    The install's ``vad_parameters`` apply over the shipped defaults. A valid
    ``vad_threshold`` in ``overrides`` (the recording owner's merged settings)
    then replaces the threshold; an invalid one is logged and ignored.
    """
    from backend.utils.config_manager import config_manager

    defaults = {
        "threshold": TUNING_SPECS[VAD_THRESHOLD_KEY].default,
        "min_speech_duration_ms": 250,
        "min_silence_duration_ms": 100,
        "fade_duration_ms": 50,
        "silence_method": "mute",
    }

    config = config_manager.get("vad_parameters", {})

    final_config = defaults.copy()
    final_config.update(config)

    requested = overrides.get(VAD_THRESHOLD_KEY) if overrides else None
    if requested is not None:
        threshold = normalise_tuning_value(VAD_THRESHOLD_KEY, requested)
        if threshold is None:
            logger.warning(
                "[VAD] Ignoring invalid %s=%r; using %s.",
                VAD_THRESHOLD_KEY,
                requested,
                final_config["threshold"],
            )
        else:
            final_config["threshold"] = threshold

    return final_config
