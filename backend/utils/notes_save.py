"""Saving a meeting's notes for someone: a hand edit, or notes chat proposed.

Both go through :func:`save_notes`, under the transcript's row lock, so a save
is never lost: neither to somebody else's edit made meanwhile, nor to a run
that will write the notes itself when it ends. Find and replace, which changes
the lines and the notes together, asks :func:`notes_run_under_way` itself.
"""

from __future__ import annotations

from sqlalchemy.orm import Session
from sqlmodel import col, select

from backend.models.recording import IN_FLIGHT_TRANSCRIPT_STATUSES, Recording
from backend.models.transcript import Transcript
from backend.utils.generation_claim import generation_active
from backend.utils.generation_run import lock_transcript
from backend.utils.notes_revision import NotesConflict, notes_revision
from backend.utils.reprocess_publication import reprocess_replacement_running
from backend.utils.transcript_change import change_sequence_bump

NOTES_BUSY_CODE = "notes_busy"
NOTES_BUSY_MESSAGE = (
    "The meeting is being processed or its notes are being generated. Try again "
    "once that has finished."
)


class NotesBusy(Exception):
    """A run under way will write the notes, over anything saved now."""


def notes_run_under_way(
    session: Session, recording_id: int, transcript: Transcript
) -> bool:
    """Whether a run will still write the notes, ``transcript`` being locked.

    A run claims the notes under that lock, so none can start before the caller
    commits. A recording in flight counts throughout, as the notes are read-only
    on its page: the pass claims them only at its end.
    """
    if generation_active(
        transcript.notes_status, transcript.updated_at
    ) or reprocess_replacement_running(transcript):
        return True
    status = session.scalar(
        select(Recording.status).where(col(Recording.id) == recording_id)
    )
    return status in IN_FLIGHT_TRANSCRIPT_STATUSES


def save_notes(
    session: Session,
    recording_id: int,
    notes: str,
    base_revision: str | None,
) -> Transcript | None:
    """Replace a meeting's notes: the save behind ``PUT /notes`` and a chat proposal.

    Raises :class:`NotesBusy`, saving nothing, while a run is still to write
    the notes. The transcript row is locked so two saves from the same base
    cannot both pass the check: the second waits, then sees the first one's
    notes. With ``base_revision``, stored notes that no longer match it raise
    :class:`NotesConflict`. None when the recording has no transcript. The
    caller commits.
    """
    transcript = lock_transcript(session, recording_id)
    if transcript is None:
        return None
    if notes_run_under_way(session, recording_id, transcript):
        raise NotesBusy
    if base_revision is not None and base_revision != notes_revision(transcript.notes):
        raise NotesConflict(transcript.notes)
    transcript.notes = notes
    session.add(transcript)
    session.execute(change_sequence_bump(recording_id))
    return transcript
