"""Reading the images on a meeting's notes in time for its generated notes.

An image added while a meeting records is switched into the notes but waits for
the recording to stop, so its user can switch a private one off before any of it
is sent to the AI provider. It is then queued here: as processing starts, or at
the notes step where the notes come from a local model, which would otherwise
compete with the transcription for the GPU.
"""

import logging
import time
from datetime import timedelta
from uuid import UUID

from sqlmodel import Session, col, select

from backend.celery_app import celery_app
from backend.models.document import Document, DocumentStatus
from backend.models.timeline_note import TimelineNote
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import run_check
from backend.utils.notes_cancellation import NotesRunCancelled
from backend.utils.time import utc_now
from backend.worker.tasks.side_runs import claim_heartbeat

logger = logging.getLogger(__name__)

# The notes go ahead once this long has passed with no file finishing.
WAIT_SECONDS = 120.0
POLL_SECONDS = 2.0
# A read this old was lost with its worker: it must not hold up every later run.
LOST_AFTER = timedelta(minutes=10)


def queue_waiting_captures(session: Session, recording_id: int) -> None:
    """Queue the read of each file on a note that waited for the recording to stop.

    Each runs on the AI settings of its note's author, who added it. Commits,
    the caller's work first. A failure is only logged: a capture left unread
    costs the notes its text, not the meeting.
    """
    session.commit()
    try:
        rows = session.exec(
            select(Document, TimelineNote.created_by_user_id)
            .join(TimelineNote, col(Document.note_id) == col(TimelineNote.id))
            .where(Document.recording_id == recording_id)
            .where(col(Document.use_in_notes).is_(True))
            .where(Document.status == DocumentStatus.PENDING)
            .where(col(Document.parse_stage).is_(None))
            .with_for_update(of=Document, skip_locked=True)
        ).all()
        if not rows:
            return
        queued = [(document.id, author_id) for document, author_id in rows]
        for document, _author_id in rows:
            document.parse_stage = "Queued"
            session.add(document)
        session.commit()
        for document_id, author_id in queued:
            celery_app.send_task(
                "backend.worker.tasks.process_document_task",
                args=[document_id, False, author_id],
            )
    except Exception:  # noqa: BLE001 -- boundary: the meeting is processed, and its notes written, without the captures
        session.rollback()
        logger.exception(
            "Could not queue the captures of recording %s to be read", recording_id
        )


def _being_read(session: Session, recording_id: int) -> set[int]:
    """The files still being read, in a transaction ended before any wait."""
    try:
        ids = session.exec(
            select(Document.id)
            .where(Document.recording_id == recording_id)
            .where(col(Document.note_id).is_not(None))
            .where(col(Document.use_in_notes).is_(True))
            .where(
                col(Document.status).in_(
                    [DocumentStatus.PENDING, DocumentStatus.PROCESSING]
                )
            )
            .where(col(Document.updated_at) > utc_now() - LOST_AFTER)
        ).all()
        session.commit()
    except Exception:  # noqa: BLE001 -- boundary: the notes go ahead without waiting
        session.rollback()
        logger.exception("Could not check the captures of recording %s", recording_id)
        return set()
    return {int(document_id) for document_id in ids if document_id is not None}


def wait_for_captures(
    session: Session, recording_id: int, notes_run_id: str | UUID | None
) -> bool:
    """Hold a notes run until the files on its notes are read. False if cancelled.

    Any not yet queued are queued first. One that is still unread when this
    gives up marks the notes out of date as it finishes, as any document read
    after them does.
    """
    queue_waiting_captures(session, recording_id)
    unread = _being_read(session, recording_id)
    if not unread:
        return True
    still_owned = run_check(session, recording_id, notes_run_id, NOTES_RUN)
    give_up_at = time.monotonic() + WAIT_SECONDS
    with claim_heartbeat(recording_id, NOTES_RUN, run_id=notes_run_id):
        while unread and time.monotonic() < give_up_at:
            time.sleep(POLL_SECONDS)
            try:
                still_owned()
            except NotesRunCancelled:
                return False
            left = _being_read(session, recording_id)
            if left != unread:
                give_up_at = time.monotonic() + WAIT_SECONDS
            unread = left
    if unread:
        logger.warning(
            "Writing the notes of recording %s without %d file(s) still being read",
            recording_id,
            len(unread),
        )
    return True
