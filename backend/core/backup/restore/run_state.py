"""What a restored meeting keeps of its last processing run (#1317, #1311).

Most of a run's state names a task or a capture on the installation the backup
came from, and is dropped. Two facts describe the meeting, and change what it
reads as here and what a retry does to it:

- ``reprocess_pending``: the transcript is an earlier run's, retained while its
  replacement is computed. A retry of a failed replacement keeps it until the
  new one publishes; without the marker the retry deletes it first.
- the step Retry Speaker Inference's hold replaced, which can be the only
  record that the meeting's last run failed after transcription.

``kept_run_state`` carries both on the transcript row, and
``settle_restored_run`` uses them once the meeting's rows are in.
"""

from typing import Any

from backend.core.backup.format import (
    RESTORED_RECORDING_INTERRUPTED_STATUS,
    RESTORED_REPROCESS_INTERRUPTED_MESSAGE,
    TRANSIENT_RECORDING_STATUSES,
)
from backend.models.recording import Recording
from backend.models.transcript import Transcript
from backend.utils.held_processing_step import HELD_STEP_KEY, take_held_processing_step
from backend.utils.reprocess_publication import (
    REPROCESS_PENDING_KEY,
    hand_back_retained_publication,
    reprocess_replacement_running,
    segments_hold_published_lines,
)
from backend.utils.transcript_settling import durable_settling_state


def kept_run_state(archived_row: dict[str, Any]) -> dict[str, Any] | None:
    """The ``settling_state`` a transcript row of an archive is restored with.

    The reprocess marker comes across only onto published lines: on a first
    pass's live lines, or on none, a retry would keep them as a publication
    they never were. A recording with settled words keeps its lines through a
    retry by its own mark, and never holds this one.
    """
    archived = archived_row.get("settling_state")
    if not isinstance(archived, dict):
        return None
    kept = durable_settling_state(archived) or {}
    if (
        archived.get(REPROCESS_PENDING_KEY) is True
        and kept.get("settled") is not True
        and segments_hold_published_lines(archived_row.get("segments"))
    ):
        kept[REPROCESS_PENDING_KEY] = True
    if archived.get(HELD_STEP_KEY):
        kept[HELD_STEP_KEY] = archived[HELD_STEP_KEY]
    return kept or None


def holds_run_state(settling_state: dict[str, Any]) -> bool:
    """Whether ``settle_restored_run`` has anything to settle."""
    return REPROCESS_PENDING_KEY in settling_state or HELD_STEP_KEY in settling_state


def settle_restored_run(recording: Recording, transcript: Transcript) -> None:
    """End a run the backup caught, which no task here will finish, uncommitted.

    A reprocess still running hands the meeting back the transcript it
    retained, as a stopped one does, and ends in error with the reason. Left
    pending under its marker, the meeting would refuse edits, notes and
    speaker inference for good. A failed one keeps its error and its marker,
    so a retry retains the transcript again.

    A meeting Retry Speaker Inference held gets back the step the hold kept,
    as ``hand_back_side_run_hold`` does. The caller settles its status.
    """
    if reprocess_replacement_running(transcript):
        hand_back_retained_publication(transcript)
        recording.status = RESTORED_RECORDING_INTERRUPTED_STATUS
        recording.processing_step = RESTORED_REPROCESS_INTERRUPTED_MESSAGE
    held_step = take_held_processing_step(transcript)
    if (
        held_step
        and recording.processing_completed_at is None
        and recording.status in TRANSIENT_RECORDING_STATUSES
    ):
        recording.processing_step = held_step
