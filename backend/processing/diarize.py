import logging
import os
import warnings
from concurrent.futures import CancelledError

import huggingface_hub
import torch
from pyannote.audio import Pipeline
from pyannote.core import Annotation

from backend.processing.engines.errors import is_task_interruption
from backend.processing.second_listen import FirstListen, listen_again
from backend.processing.speaker_cap import normalize_speaker_cap
from backend.utils.config_manager import config_manager
from backend.utils.model_receipts import loading
from backend.utils.pyannote_model_utils import resolve_local_pyannote_model

# Add safe globals for Pyannote
try:
    from pyannote.audio.core.task import Problem, Resolution, Specifications

    torch.serialization.add_safe_globals([Specifications, Problem, Resolution])
except ImportError:
    pass

logger = logging.getLogger(__name__)

# Suppress specific warnings
warnings.filterwarnings("ignore", message="TensorFloat-32")
warnings.filterwarnings("ignore", message="std(): degrees of freedom is <= 0")

DEFAULT_PIPELINE = "pyannote/speaker-diarization-community-1"

# Cache for loaded pipelines
_pipeline_cache = {}


def release_pipeline_cache():
    """Releases all loaded Pyannote pipelines from memory and clears CUDA cache."""
    global _pipeline_cache
    if _pipeline_cache:
        logger.info(
            "Releasing %s from Pyannote pipeline cache.", _pipeline_cache.keys()
        )
        _pipeline_cache.clear()

    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def _filter_short_segments(
    annotation: Annotation, min_duration_s: float = 0.1
) -> Annotation:
    """
    Filters out segments shorter than a minimum duration from a pyannote Annotation.

    Args:
        annotation: The input annotation object.
        min_duration_s: The minimum duration in seconds for a segment to be kept.

    Returns:
        A new annotation object with short segments removed.
    """
    if not isinstance(annotation, Annotation):
        logger.warning(
            f"Cannot filter segments, input is not a pyannote.core.Annotation: {type(annotation)}"
        )
        return annotation

    filtered_annotation = Annotation(uri=annotation.uri)
    for segment, track, label in annotation.itertracks(yield_label=True):
        if (segment.end - segment.start) >= min_duration_s:
            filtered_annotation[segment, track] = label

    original_segments_count = len(list(annotation.itersegments()))
    filtered_segments_count = len(list(filtered_annotation.itersegments()))
    if original_segments_count > filtered_segments_count:
        logger.info(
            f"Filtered {original_segments_count - filtered_segments_count} segments shorter than {min_duration_s:.2f}s. "
            f"({filtered_segments_count} of {original_segments_count} segments remain)."
        )

    return filtered_annotation


def load_diarization_pipeline(device_str: str, hf_token: str = None):
    """Load pyannote diarization pipeline from Hugging Face and move to device."""
    try:
        resolved_model = resolve_local_pyannote_model(DEFAULT_PIPELINE)

        if resolved_model.source == "remote":
            if not hf_token:
                hf_token = config_manager.get("hf_token")

            if not hf_token:
                raise ValueError(
                    "Hugging Face token (hf_token) not found and no local Pyannote model is available."
                )

            # Login to Hugging Face to ensure internal calls (like Inference) have access
            huggingface_hub.login(token=hf_token)
            pipeline = Pipeline.from_pretrained(resolved_model.load_ref, token=hf_token)
        else:
            logger.info(
                "Loading diarization pipeline from %s model path: %s",
                resolved_model.source,
                resolved_model.load_ref,
            )
            with loading(DEFAULT_PIPELINE):
                pipeline = Pipeline.from_pretrained(resolved_model.load_ref)
        pipeline.to(torch.device(device_str))
        return pipeline
    except OSError as e:
        error_msg = str(e)
        if "403" in error_msg or "forbidden" in error_msg.lower():
            logger.error("Permission denied for Pyannote model: %s", e)
            raise RuntimeError(
                "Permission denied for Pyannote model. "
                "Please ensure you have accepted the terms of use on the Hugging Face model page "
                "and that your token has the correct permissions."
            ) from e
        else:
            logger.error(
                f"Failed to load diarization pipeline (OSError): {e}", exc_info=True
            )
            raise RuntimeError(f"Could not load diarization pipeline: {e}") from e
    except Exception as e:
        if is_task_interruption(e):
            raise
        logger.error("Failed to load diarization pipeline: %s", e, exc_info=True)
        raise RuntimeError(
            "Could not load diarization pipeline. Please check your HF token, local bundled assets, or network access."
        ) from e


def _resolve_speaker_cap(max_speakers: int | None, audio_path: str) -> int | None:
    """Validate a requested speaker cap, degrading a bad value to auto-detect.

    A capture has already happened by the time this runs, so an unusable cap
    must not fail the recording.
    """
    speaker_cap = normalize_speaker_cap(max_speakers)
    if max_speakers is not None and speaker_cap is None:
        logger.warning(
            "Ignoring out-of-range max_speakers=%r for %s; falling back to auto-detect.",
            max_speakers,
            audio_path,
        )
    return speaker_cap


def _log_audio_file_info(audio_path: str) -> None:
    """Log the rate, channels and length of the file diarisation will read."""
    try:
        import soundfile as sf

        with sf.SoundFile(audio_path) as f:
            logger.info(
                f"Audio file info - samplerate: {f.samplerate}, channels: {f.channels}, duration: {len(f) / f.samplerate:.2f}s"
            )
    except Exception as e:  # noqa: BLE001 -- boundary: the file info is logged only
        if is_task_interruption(e):
            raise
        logger.warning("Could not read audio file info for logging: %s", e)


def _device_and_token(config: dict | None) -> tuple[str, str | None]:
    get_config = config.get if config else config_manager.get
    device_str = get_config("processing_device", "auto")
    if device_str == "auto":
        device_str = "cuda" if torch.cuda.is_available() else "cpu"
    return device_str, get_config("hf_token")


def _loaded_pipeline(device_str: str, hf_token: str | None):
    """The pipeline kept for ``device_str``, loaded when there is none."""
    cache_key = f"{DEFAULT_PIPELINE}_{device_str}"
    if cache_key not in _pipeline_cache:
        _pipeline_cache[cache_key] = load_diarization_pipeline(device_str, hf_token)
    return _pipeline_cache[cache_key]


def _speaker_turns(output) -> Annotation:
    """The turns of what the pipeline returned, an Annotation or a DiarizeOutput."""
    if hasattr(output, "speaker_diarization"):
        logger.info(
            "Detected DiarizeOutput object, extracting 'speaker_diarization' annotation."
        )
        output = output.speaker_diarization

    num_segments = len(list(output.itersegments()))
    num_speakers = len(output.labels())
    logger.info(
        f"Diarization complete. Found {num_segments} segments and {num_speakers} speakers."
    )

    if num_segments == 0:
        logger.warning(
            "Diarization returned 0 segments! This explains why speakers are UNKNOWN."
        )

    return _filter_short_segments(output, min_duration_s=0.1)


def diarize_audio(
    audio_path: str,
    config: dict = None,
    max_speakers: int | None = None,
    first_listen: FirstListen | None = None,
) -> Annotation | None:
    """Performs speaker diarization on the given audio file using pyannote.audio.

    Args:
        audio_path: Path to the audio file (e.g., MP3).
        config: Optional configuration dictionary to override defaults.
        max_speakers: Optional upper bound on the number of speakers. ``None``
            (the default) leaves the pipeline free to determine the count
            itself, which is the unmodified auto-detect path.
        first_listen: Given what this run heard, for ``diarize_again``.

    Returns:
        A pyannote.core.Annotation object containing speaker segments, or None on failure.
    """
    if not os.path.exists(audio_path):
        logger.error("Audio file not found for diarization: %s", audio_path)
        return None

    if not audio_path.lower().endswith(".wav"):
        logger.warning(
            f"Diarization input {audio_path} is not a WAV file. Compressed formats like MP3 can cause sample count mismatches."
        )

    device_str, hf_token = _device_and_token(config)

    speaker_cap = _resolve_speaker_cap(max_speakers, audio_path)

    logger.info(
        f"Starting diarization for {audio_path} using pipeline: {DEFAULT_PIPELINE}, "
        f"device: {device_str}, max_speakers: {speaker_cap or 'auto'}"
    )
    try:
        pipeline = _loaded_pipeline(device_str, hf_token)

        _log_audio_file_info(audio_path)

        # The auto-detect path passes no speaker kwargs, so pyannote estimates
        # the speaker count itself.
        logger.info("Running diarization inference...")
        pipeline_kwargs = {"max_speakers": speaker_cap} if speaker_cap else {}
        if first_listen is not None:
            pipeline_kwargs["hook"] = first_listen.hook
        return _speaker_turns(pipeline(audio_path, **pipeline_kwargs))

    except Exception as e:
        if is_task_interruption(e):
            raise
        logger.error("Diarization failed with error: %s", e, exc_info=True)
        return None


def diarize_again(
    audio_path: str, config: dict | None, first_listen: FirstListen
) -> tuple[Annotation | None, dict[str, int]]:
    """``diarize_audio``'s turns with the speech it gave to nobody heard again
    (#1268), or None where there is none or this fails, and what was found."""
    try:
        pipeline = _loaded_pipeline(*_device_and_token(config))
        output, counts = listen_again(pipeline, audio_path, first_listen)
        return (None if output is None else _speaker_turns(output)), counts
    except Exception as e:  # noqa: BLE001 -- boundary: the first listen stands without the second
        if is_task_interruption(e) or isinstance(e, CancelledError):
            raise
        logger.error("The second listen failed; keeping the first: %s", e)
        return None, {}
