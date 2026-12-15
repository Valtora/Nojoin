"""The model ids each transcription engine knows, and the engine override check."""

import logging
from collections.abc import Mapping
from typing import Any

from backend.utils.config_manager import (
    TRANSCRIPTION_BACKENDS,
    WHISPER_MODEL_SIZES,
    current_transcription_backend,
)
from backend.utils.transcription_endpoint import ENDPOINT_ENGINES

logger = logging.getLogger(__name__)

# The model ids the onnx-asr engine knows, mapped to the id onnx-asr loads.
# ParakeetEngine takes its map from here.
PARAKEET_MODEL_IDS = {"parakeet-tdt-0.6b-v3": "nemo-parakeet-tdt-0.6b-v3"}

# Shared with engine declarations without importing worker inference libraries.
# The transcription endpoint's providers count as without: their answers may
# have no words, and the forced aligner then times only the segments that lack
# them.
_NATIVE_WORD_TIMESTAMPS = {
    "whisper": True,
    "parakeet": True,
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
}


def known_engine_override(override: Mapping[str, Any] | None) -> dict[str, str]:
    """The entries of an engine override that name a known engine or model.

    Any other key, and any value outside :data:`ENGINE_OVERRIDE_CHOICES`, is left
    out with a warning. An engine this release no longer has, which a reprocess
    queued before the upgrade may still name, is replaced first
    (``RETIRED_TRANSCRIPTION_BACKENDS``).
    """
    if not override:
        return {}
    entries = dict(override)
    if "transcription_backend" in entries:
        entries["transcription_backend"] = current_transcription_backend(
            entries["transcription_backend"]
        )
    known = {
        key: value
        for key, value in entries.items()
        if key in ENGINE_OVERRIDE_CHOICES
        and isinstance(value, str)
        and value in ENGINE_OVERRIDE_CHOICES[key]
    }
    ignored = sorted(set(entries) - set(known))
    if ignored:
        logger.warning("Engine override entries ignored as unknown: %s", ignored)
    logger.info("Engine override applied: %s", known)
    return known
