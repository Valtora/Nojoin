"""A revision token for a meeting's notes, from their content.

Several people may edit a shared meeting's notes. Each save sends the
revision of the notes it started from; when the stored notes no longer match
it, someone else changed them meanwhile and the save is refused with a
conflict instead of silently overwriting their edit.

The token is a hash of the text, so it needs no column and every writer
(hand edits, generation, find and replace, speaker renames) moves it without
having to remember to. Two edits that arrive at the same text compare equal,
which is no conflict: there is nothing to lose.
"""

from __future__ import annotations

import hashlib
from typing import Any, Optional

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from backend.models.transcript import Transcript
from backend.utils.transcript_change import change_sequence_bump

NOTES_CONFLICT_CODE = "notes_conflict"
_REVISION_LENGTH = 32


def notes_revision(notes: Optional[str]) -> str:
    digest = hashlib.sha256((notes or "").encode("utf-8")).hexdigest()
    return digest[:_REVISION_LENGTH]


def stored_notes_revision(notes: Any) -> ColumnElement[str]:
    """:func:`notes_revision` of a notes column, worked out by PostgreSQL."""
    text = func.convert_to(func.coalesce(notes, ""), "UTF8")
    return func.left(func.encode(func.sha256(text), "hex"), _REVISION_LENGTH)


class NotesConflict(Exception):
    """The notes changed since the revision a save started from."""

    def __init__(self, notes: Optional[str]) -> None:
        super().__init__(NOTES_CONFLICT_CODE)
        self.notes = notes
        self.revision = notes_revision(notes)


def save_notes(
    session: Session,
    recording_id: int,
    notes: str,
    base_revision: Optional[str],
) -> Optional[Transcript]:
    """Replace a meeting's notes: the save behind ``PUT /notes`` and chat's notes tool.

    The transcript row is locked so two saves from the same base cannot both
    pass the check: the second waits, then sees the first one's notes. With
    ``base_revision``, stored notes that no longer match it raise
    :class:`NotesConflict`. None when the recording has no transcript. The
    caller commits.
    """
    transcript = (
        session.execute(
            select(Transcript)
            .where(Transcript.recording_id == recording_id)
            .with_for_update()
        )
        .scalars()
        .first()
    )
    if transcript is None:
        return None
    if base_revision is not None and base_revision != notes_revision(transcript.notes):
        raise NotesConflict(transcript.notes)
    transcript.notes = notes
    session.add(transcript)
    session.execute(change_sequence_bump(recording_id))
    return transcript
