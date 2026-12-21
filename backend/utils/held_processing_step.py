"""The step Retry Speaker Inference's hold replaces, kept until it hands back (#1281).

The hold shows ``SPEAKER_INFERENCE_STEP`` while it runs, and on a meeting whose
last full run did not finish that step is the only mark of the hold
(``models.recording.is_side_run_hold``). The step it replaces can be the only
record that the run failed after transcription
(``models.recording_public.failed_after_transcription``), so the hold keeps it
on the transcript, beside the reprocess markers there, and the hand-back puts
it back.
"""

from __future__ import annotations

from backend.models.recording import Recording
from backend.models.transcript import Transcript

HELD_STEP_KEY = "held_processing_step"


def hold_processing_step(transcript: Transcript | None, recording: Recording) -> None:
    """Keep ``recording``'s step while its last full run has not finished.

    A run that finished stamps ``processing_completed_at``, and the hand-back
    writes "Completed" for it as before.
    """
    if transcript is None:
        return
    state = dict(transcript.settling_state or {})
    held = state.pop(HELD_STEP_KEY, None)
    step = recording.processing_step
    if recording.processing_completed_at is None and step:
        state[HELD_STEP_KEY] = step
    elif held is None:
        return
    transcript.settling_state = state or None


def take_held_processing_step(transcript: Transcript | None) -> str | None:
    """The step the hold kept, removed from the transcript; None if it kept none."""
    state = dict(getattr(transcript, "settling_state", None) or {})
    if transcript is None or HELD_STEP_KEY not in state:
        return None
    held = state.pop(HELD_STEP_KEY)
    transcript.settling_state = state or None
    return held if isinstance(held, str) and held else None
