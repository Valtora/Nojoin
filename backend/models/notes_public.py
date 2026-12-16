"""The canonical lifecycle returned by notes mutations, without another read."""

from uuid import UUID

from pydantic import BaseModel

from backend.models.transcript import Transcript
from backend.utils.generation_claim import (
    GENERATING,
    reported_generation_error,
    reported_generation_status,
)
from backend.utils.notes_revision import notes_revision

# What someone viewing a shared meeting reads in place of the stored reason.
NOTES_FAILED_LINE = "Meeting notes could not be generated."


class NotesRunPublicRead(BaseModel):
    status: str = "success"
    notes_status: str
    notes_run_id: UUID | None = None
    notes_progress: str | None = None
    notes: str | None = None
    # The revision of ``notes`` (backend.utils.notes_revision), so a page that
    # takes the notes from this response saves its next edit from them.
    notes_revision: str | None = None
    error_message: str | None = None


class GenerateNotesResponse(NotesRunPublicRead):
    message: str = "Note generation started"


class CancelNotesRequest(BaseModel):
    notes_run_id: UUID


def reported_error_message(transcript: Transcript) -> str | None:
    """``error_message`` as the caller may read it, for every transcript read.

    A failed transcription's message stays its own. Otherwise it says why the
    notes failed, which :func:`ai_failure_for_caller` keeps from a viewer.
    """
    from backend.services.recording_access import ai_failure_for_caller

    if transcript.transcription_failed():
        return transcript.error_message
    status, updated_at = transcript.notes_status, transcript.updated_at
    return ai_failure_for_caller(
        reported_generation_status(status, updated_at),
        reported_generation_error(status, updated_at, transcript.error_message),
        NOTES_FAILED_LINE,
    )


def notes_run_state(transcript: Transcript) -> NotesRunPublicRead:
    """Hide the identity and step of an expired or terminal run on every response."""
    status = reported_generation_status(transcript.notes_status, transcript.updated_at)
    return NotesRunPublicRead(
        notes_status=status,
        notes_run_id=transcript.notes_run_id if status == GENERATING else None,
        notes_progress=transcript.notes_progress if status == GENERATING else None,
        notes=transcript.notes,
        notes_revision=notes_revision(transcript.notes),
        error_message=reported_error_message(transcript),
    )
