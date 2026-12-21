"""The image captures of a recording, for placing them in its notes (#1242).

A capture here is any PNG or JPEG a timeline note holds, a still of the shared
screen or a picture added to the note, whatever its **Use in notes** switch
says. Only the note's id, time and text are read: what an image shows reaches
a prompt through ``load_attached_documents`` alone, which reads the switch.
"""

from __future__ import annotations

import logging
from typing import Sequence

from sqlmodel import Session, col, select

from backend.models.document import Document
from backend.models.timeline_note import TimelineNote
from backend.processing.engines.errors import is_task_interruption
from backend.utils.capture_placement import (
    MeetingCapture,
    place_captures,
    vouched_captures,
)
from backend.utils.meeting_notes import split_user_notes_section
from backend.utils.note_attachments import is_image
from backend.utils.timeline_notes import place_timeline_notes

logger = logging.getLogger(__name__)


def load_meeting_captures(session: Session, recording_id: int) -> list[MeetingCapture]:
    """Every image capture of a recording, numbered in timeline order."""
    rows = session.exec(
        select(TimelineNote, Document)
        .join(Document, col(Document.note_id) == col(TimelineNote.id))
        .where(TimelineNote.recording_id == recording_id)
    ).all()
    notes = [note for note, document in rows if is_image(document)]
    return [
        MeetingCapture(
            number=number,
            note_id=placement.note.public_id,
            at_ms=placement.at_ms,
            caption=placement.note.body,
        )
        for number, placement in enumerate(place_timeline_notes((), notes), start=1)
    ]


def place_generated_captures(
    session: Session,
    recording_id: int,
    notes: str,
    numbered: Sequence[MeetingCapture],
) -> str:
    """Notes a model just wrote, with each of the recording's captures in them.

    ``numbered`` are the captures its prompt listed. The recording's captures
    are read again here, so one added or deleted while the model wrote counts;
    the caller holds the transcript row locked. The user's own notes, if
    already appended, are left as they are, and so is an answer with no notes
    in it, which a list of captures would make look like one.

    A failure never costs the generated notes: they are saved with the markers
    that are certain to be right.
    """
    written, user_notes = split_user_notes_section(notes)
    if not written.strip():
        return notes
    try:
        with session.begin_nested():
            current = load_meeting_captures(session, recording_id)
        placed = place_captures(written, numbered, current)
    except Exception as exc:  # noqa: BLE001 -- boundary: notes already generated are saved whatever the placement does
        if is_task_interruption(exc):
            raise
        logger.exception(
            "Could not place the captures of recording %s in its notes; saving "
            "them with the markers the model wrote",
            recording_id,
        )
        placed = vouched_captures(written, numbered)
    if placed == written:
        return notes
    return "\n\n".join(filter(None, [placed.rstrip(), user_notes]))
