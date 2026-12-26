"""New meeting notes that Meeting Chat proposes, saved only once the asker accepts.

Chat's notes tool writes nothing to the notes. What the model sends becomes a
proposal on the answer it came with (``ChatMessage.notes_proposal``), so it is
still there after a reload or in another tab, is the asker's alone, and goes
when they clear the chat. While it waits it holds the notes it would save, the
revision of the notes it was written from, and what would change between the
two. Once it is decided only the decision is kept.

The asker saves what they are shown, so characters that show nothing are left
out of what the model wrote, and nothing is saved while a run that will write
the notes itself is under way.
"""

from __future__ import annotations

from difflib import SequenceMatcher
from typing import Any

from sqlalchemy.orm import Session
from sqlmodel import col, select

from backend.models.chat import ChatMessage
from backend.utils.capture_placement import keep_known_captures
from backend.utils.generation_run import lock_transcript
from backend.utils.hidden_chars import without_hidden
from backend.utils.notes_revision import notes_revision
from backend.utils.notes_save import save_notes

PENDING = "pending"
ACCEPTED = "accepted"
DISMISSED = "dismissed"

# What chat's answer says beside a proposal, whatever else the model wrote. It
# is part of the stored answer, so later turns read that nothing was saved.
NOTES_PROPOSED = (
    "I have proposed new meeting notes. They are saved only if you accept them."
)
NOTES_UNCHANGED = "The meeting notes already read that way, so I propose no change."
# The model's call of the tool ended before the notes did.
NOTES_UNFINISHED = (
    "The new notes were cut off before the end, so I propose no change. Ask for "
    "a smaller one."
)

# Unchanged lines shown either side of a change.
_CONTEXT_LINES = 2


def _without_hidden_characters(notes: str, meeting_notes: str) -> str:
    """The model's ``notes`` without the characters nobody would see in them.

    A line the meeting's notes already hold is no change, so it stays as it is.
    """
    held = set(meeting_notes.split("\n"))
    return "\n".join(
        line if line in held else without_hidden(line) for line in notes.split("\n")
    )


def _read_line(line: str) -> str:
    """A line as Markdown reads it: two spaces at its end break the line, and
    any other spacing there means nothing."""
    text = line.rstrip()
    return f"{text}  " if text and line.endswith("  ") else text


def _lines(notes: str) -> list[str]:
    text = notes.strip()
    return [_read_line(line) for line in text.split("\n")] if text else []


def notes_changes(before: str, after: str) -> list[list[dict[str, str]]]:
    """What turns ``before`` into ``after``, line by line.

    One list per place that changes, each line ``removed``, ``added``, or
    ``same`` for the few around it. A line keeps the two spaces that break it in
    Markdown. Empty when nothing Markdown reads differs.
    """
    old, new = _lines(before), _lines(after)
    changes = []
    for group in SequenceMatcher(a=old, b=new).get_grouped_opcodes(_CONTEXT_LINES):
        lines = []
        for tag, old_start, old_end, new_start, new_end in group:
            if tag == "equal":
                kept = old[old_start:old_end]
                lines += [{"kind": "same", "text": text} for text in kept]
                continue
            removed, added = old[old_start:old_end], new[new_start:new_end]
            lines += [{"kind": "removed", "text": text} for text in removed]
            lines += [{"kind": "added", "text": text} for text in added]
        changes.append(lines)
    return changes


def propose_notes(new_notes: str, meeting_notes: str) -> dict[str, Any] | None:
    """The proposal to turn ``meeting_notes`` into ``new_notes``, None for no change.

    ``new_notes`` is the model's: the asker cannot see a hidden character in it,
    nor Postgres store a NUL, and a capture it made up is none of this meeting's.
    """
    notes = _without_hidden_characters(new_notes, meeting_notes)
    notes = keep_known_captures(notes, meeting_notes)
    changes = notes_changes(meeting_notes, notes)
    if not changes:
        return None
    return {
        "status": PENDING,
        "notes": notes,
        "base_revision": notes_revision(meeting_notes),
        "changes": changes,
    }


def _own_proposal(
    session: Session, recording_id: int, message_id: int, user_id: int
) -> ChatMessage | None:
    """The user's own answer that proposed notes, locked and freshly read."""
    message = session.scalars(
        select(ChatMessage)
        .where(
            col(ChatMessage.id) == message_id,
            col(ChatMessage.recording_id) == recording_id,
            col(ChatMessage.user_id) == user_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    return message if message is not None and message.notes_proposal else None


def accept_proposal(
    session: Session, recording_id: int, message_id: int, user_id: int
) -> ChatMessage | None:
    """Save the notes an answer proposed, with ``save_notes`` as ``PUT /notes`` does.

    Raises ``NotesConflict``, saving nothing, when the notes are no longer
    those the proposal was written from, and ``NotesBusy`` while a run is still
    to write them; the proposal waits either way. An answer already decided
    comes back as it stands. None when the user has no such answer. The caller
    checks the user may edit the notes, and commits.
    """
    # The transcript's lock before the answer's, in the order a reprocess takes
    # them when it clears the chat.
    lock_transcript(session, recording_id)
    message = _own_proposal(session, recording_id, message_id, user_id)
    proposal = message.notes_proposal if message is not None else None
    if message is None or proposal is None or proposal["status"] != PENDING:
        return message
    notes, base_revision = proposal["notes"], proposal["base_revision"]
    if save_notes(session, recording_id, notes, base_revision) is None:
        return None
    message.notes_proposal = {"status": ACCEPTED}
    session.add(message)
    return message


def dismiss_proposal(
    session: Session, recording_id: int, message_id: int, user_id: int
) -> ChatMessage | None:
    """Drop the notes an answer proposed; the notes stay as they are.

    An answer already decided comes back as it stands, and None means the user
    has no such answer. The caller commits.
    """
    message = _own_proposal(session, recording_id, message_id, user_id)
    if message is not None and (message.notes_proposal or {})["status"] == PENDING:
        message.notes_proposal = {"status": DISMISSED}
        session.add(message)
    return message
