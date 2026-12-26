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

from sqlalchemy import ColumnElement, func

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
