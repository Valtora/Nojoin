"""The model ids each transcription engine knows, and the engine override check."""

import logging
from collections.abc import Mapping
from typing import Any

from backend.utils.config_manager import TRANSCRIPTION_BACKENDS, WHISPER_MODEL_SIZES
from backend.utils.transcription_endpoint import ENDPOINT_ENGINES

logger = logging.getLogger(__name__)

# The model ids the onnx-asr engines know, mapped to the id onnx-asr loads.
# ParakeetEngine and CanaryEngine take their maps from here.
PARAKEET_MODEL_IDS = {"parakeet-tdt-0.6b-v3": "nemo-parakeet-tdt-0.6b-v3"}
CANARY_MODEL_IDS = {"nemo-canary-1b-v2": "nemo-canary-1b-v2"}

# Shared with engine declarations without importing worker inference libraries.
# The transcription endpoint's providers count as without: their answers may
# have no words, and the forced aligner then times only the segments that lack
# them.
_NATIVE_WORD_TIMESTAMPS = {
    "whisper": True,
    "parakeet": True,
    "canary": False,
    **dict.fromkeys(ENDPOINT_ENGINES, False),
}


def engine_has_native_word_timestamps(engine: str) -> bool:
    """Return an engine's declared timing capability, refusing unknown engines."""
    try:
        return _NATIVE_WORD_TIMESTAMPS[engine]
    except KeyError as exc:
        raise ValueError(f"Unknown transcription backend: {engine}") from exc


# The values a recording's engine override may hold, by key. A reprocess picks
# from these and nothing else; the endpoint only while it is turned on, by its
# provider's name.
ENGINE_OVERRIDE_CHOICES: dict[str, tuple[str, ...]] = {
    "transcription_backend": (*TRANSCRIPTION_BACKENDS, *ENDPOINT_ENGINES),
    "whisper_model_size": tuple(WHISPER_MODEL_SIZES),
    "parakeet_model": tuple(PARAKEET_MODEL_IDS),
    "canary_model": tuple(CANARY_MODEL_IDS),
}


def known_engine_override(override: Mapping[str, Any] | None) -> dict[str, str]:
    """The entries of an engine override that name a known engine or model.

    Any other key, and any value outside :data:`ENGINE_OVERRIDE_CHOICES`, is left
    out with a warning.
    """
    if not override:
        return {}
    known = {
        key: value
        for key, value in override.items()
        if key in ENGINE_OVERRIDE_CHOICES
        and isinstance(value, str)
        and value in ENGINE_OVERRIDE_CHOICES[key]
    }
    ignored = sorted(set(override) - set(known))
    if ignored:
        logger.warning("Engine override entries ignored as unknown: %s", ignored)
    logger.info("Engine override applied: %s", known)
    return known
