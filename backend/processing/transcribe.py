# Thin dispatcher: selects a pluggable transcription engine. The Whisper engine
# logic lives in backend/processing/engines/whisper_engine.py.

import logging
from typing import Literal

from ..utils.config_manager import config_manager
from ..utils.transcription_endpoint import ENDPOINT_ENGINES
from ..utils.transcription_models import engine_has_native_word_timestamps
from .engines.errors import (
    TranscriptionError,
    is_task_interruption,
    transcription_error_from,
)

logger = logging.getLogger(__name__)

_ENGINE_REGISTRY = {}  # name -> TranscriptionEngine instance


def loaded_transcription_device(config: dict) -> Literal["cpu", "cuda"] | None:
    """Read actual cached ASR placement without creating or loading an engine."""
    engine = _ENGINE_REGISTRY.get(config.get("transcription_backend", "whisper"))
    loaded_device = getattr(engine, "loaded_device", None)
    return loaded_device(config) if loaded_device is not None else None


def _get_engine(name: str):
    """Return (creating once, lazily) the engine instance for the given name.

    Heavy engine modules are imported lazily so this dispatcher carries no
    heavy module-level imports.
    """
    if name in _ENGINE_REGISTRY:
        return _ENGINE_REGISTRY[name]
    if name == "whisper":
        from .engines.whisper_engine import WhisperEngine

        engine = WhisperEngine()
    elif name == "parakeet":
        from .engines.parakeet_engine import ParakeetEngine

        engine = ParakeetEngine()
    elif name in ENDPOINT_ENGINES:
        from .engines.endpoint_engine import endpoint_engine

        engine = endpoint_engine(name)
    else:
        raise ValueError(f"Unknown transcription backend: {name}")
    _ENGINE_REGISTRY[name] = engine
    return engine


def describe_transcription(config: dict) -> dict:
    """What the configured engine ran with, for a final run's record (#1216).

    ``engine``, and the cached engine's ``model``, ``precision``, ``device``,
    endpoint ``provider`` and ``window_s`` (its longest window), each None
    where the engine does not know it. Reads the cache only: an engine that
    has not run is not created or loaded.
    """
    backend = config.get("transcription_backend", "whisper")
    details: dict = {
        "engine": backend,
        "model": None,
        "precision": None,
        "device": None,
        "provider": None,
        "window_s": None,
    }
    engine = _ENGINE_REGISTRY.get(backend)
    if engine is not None:
        details.update(engine.describe(config))
    return details


def transcription_engine(name: str):
    """The shared engine instance for ``name``, created on first use."""
    return _get_engine(name)


def transcribe_audio(audio_path: str, config: dict | None = None) -> dict:
    """Transcribe an audio file with the engine selected in config.

    Reads config['transcription_backend'] (default 'whisper'). Returns the
    canonical transcription dict; empty text means the audio held no speech.

    Raises:
        TranscriptionError: The backend is unknown or unavailable, or the engine
            failed. Anything else an engine lets escape is wrapped too, so this
            is the only exception callers need to treat as a lost transcription.
    """
    get_config = config.get if config else config_manager.get
    backend = get_config("transcription_backend", "whisper")
    try:
        engine = _get_engine(backend)
    except (ValueError, ImportError) as e:
        logger.error(f"Transcription backend '{backend}' unavailable: {e}")
        raise TranscriptionError(
            f"Transcription failed: the '{backend}' transcription backend is "
            f"unavailable ({e}).",
            engine=str(backend),
        ) from e
    try:
        result = engine.transcribe(audio_path, config or {})
        if not engine_has_native_word_timestamps(str(backend)):
            from .forced_alignment import align_transcription

            result = align_transcription(result, audio_path, config or {})
        return result
    except TranscriptionError:
        raise
    except Exception as e:
        if is_task_interruption(e):
            raise
        logger.error(f"Transcription backend '{backend}' failed: {e}", exc_info=True)
        # Engines catch their own model errors and attribute out-of-memory to
        # the device they ran on. What escapes them never ran on a GPU.
        raise transcription_error_from(e, engine=str(backend), on_gpu=False) from e


def release_model_cache() -> None:
    """Release cached models of every instantiated engine."""
    from .forced_aligner_model import release_forced_aligner_model_cache

    release_forced_aligner_model_cache()
    for engine in _ENGINE_REGISTRY.values():
        try:
            engine.release()
        except Exception as e:  # noqa: BLE001 -- boundary: one engine failing to release must not stop the others
            logger.warning(f"Error releasing engine '{engine.name}': {e}")
