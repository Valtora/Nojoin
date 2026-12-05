"""The ``live_speaker_labels`` setting, readable without the label engine.

The live task reads it before importing ``step``, so with labels explicitly
off a live run imports none of the engine, its state code or SciPy. The
shipped ``auto`` default runs labels only when the step finds CUDA.
"""

from __future__ import annotations

from backend.utils.config_defaults import (
    LIVE_SPEAKER_LABELS_KEEP_NEMOTRON_DEFAULT,
    LIVE_SPEAKER_LABELS_KEEP_NEMOTRON_KEY,
)
from backend.utils.config_manager import config_manager

LIVE_SPEAKER_LABELS_KEY = "live_speaker_labels"
LIVE_SPEAKER_LABELS_AUTO = "auto"


def live_speaker_labels_requested() -> bool:
    """Whether ``live_speaker_labels`` is ``auto``. Any other value is off."""
    mode = str(config_manager.get(LIVE_SPEAKER_LABELS_KEY, "off") or "off")
    return mode.strip().lower() == LIVE_SPEAKER_LABELS_AUTO


def keep_nemotron_past_cap() -> bool:
    """Whether a capture starting now keeps Nemotron running past eight voices.

    ``live_speaker_labels_keep_nemotron`` set to True keeps it running (#888);
    False, the shipped default, hands the capture to clustering at the channel
    cap. Any value other than a boolean reads as the default.
    """
    value = config_manager.get(
        LIVE_SPEAKER_LABELS_KEEP_NEMOTRON_KEY, LIVE_SPEAKER_LABELS_KEEP_NEMOTRON_DEFAULT
    )
    return (
        value if isinstance(value, bool) else LIVE_SPEAKER_LABELS_KEEP_NEMOTRON_DEFAULT
    )
