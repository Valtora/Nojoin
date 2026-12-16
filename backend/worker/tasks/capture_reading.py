"""Reading the images on a meeting's notes in time for its generated notes.

An image added while a meeting records is switched into the notes but waits for
the recording to stop, so its user can switch a private one off before any of it
is sent to the AI provider. It is then queued here: as processing starts, or at
the notes step where the notes come from a local model, which would otherwise
compete with the transcription for the GPU. Processing that ends without a notes
step queues it on its way out.
"""

import logging
import time
from datetime import timedelta
from uuid import UUID

from sqlalchemy import and_, or_
from sqlmodel import Session, col, select

from backend.celery_app import celery_app
from backend.models.document import Document, DocumentStatus
from backend.models.timeline_note import TimelineNote
from backend.utils.generation_claim import NOTES_RUN
from backend.utils.generation_run import run_check
from backend.utils.note_attachments import feeds_notes_clause
from backend.utils.time import utc_now
from backend.worker.tasks.side_runs import claim_heartbeat

logger = logging.getLogger(__name__)

# The notes go ahead once this long has passed with no file finishing.
WAIT_SECONDS = 120.0
POLL_SECONDS = 2.0
# A read this old was lost with its worker: no run waits for it, and the next
# one queues it again.
LOST_AFTER = timedelta(minutes=10)

_UNREAD = (DocumentStatus.PENDING, DocumentStatus.PROCESSING)


def queue_waiting_captures(session: Session, recording_id: int) -> None:
    """Queue the read of each file on a note that nobody is reading.

    One that waited for the recording to stop, or whose read was lost. Each runs
    on the AI settings of its note's author, who added it. Commits, the caller's
    work included. A failure is only logged, and leaves the file waiting for the
    next call: a capture left unread costs the notes its text, not the meeting.
    """
    try:
        waiting = and_(
            col(Document.status) == DocumentStatus.PENDING,
            col(Document.parse_stage).is_(None),
        )
        lost = and_(
            col(Document.status).in_(_UNREAD),
            col(Document.updated_at) < utc_now() - LOST_AFTER,
        )
        rows = session.exec(
            select(Document, TimelineNote.created_by_user_id)
            .join(TimelineNote, col(Document.note_id) == col(TimelineNote.id))
            .where(Document.recording_id == recording_id)
            .where(col(Document.use_in_notes).is_(True))
            .where(or_(waiting, lost))
            .with_for_update(of=Document, skip_locked=True)
        ).all()
        unsent = []
        for document, author_id in rows:
            # A lost read may have stored its page, which a resumed one skips
            # and then reports as an image with nothing in it.
            again = document.parse_stage is not None
            unsent.append((document.id, [document.id, again, author_id]))
            document.status = DocumentStatus.PENDING
            document.parse_stage = "Queued"
            document.updated_at = utc_now()
            session.add(document)
        session.commit()
    except Exception:  # noqa: BLE001 -- boundary: the meeting is processed, and its notes written, without the captures
        session.rollback()
        logger.exception("Could not queue the captures of recording %s", recording_id)
        return
    try:
        while unsent:
            celery_app.send_task(
                "backend.worker.tasks.process_document_task", args=unsent[0][1]
            )
            unsent.pop(0)
    except Exception:  # noqa: BLE001 -- boundary: as above, with the files put back to waiting
        logger.exception("Could not send the captures of recording %s", recording_id)
        _put_back(session, [document_id for document_id, _args in unsent])


def _put_back(session: Session, document_ids: list[int]) -> None:
    try:
        for document in session.exec(
            select(Document).where(col(Document.id).in_(document_ids))
        ).all():
            document.parse_stage = None
            session.add(document)
        session.commit()
    except Exception:  # noqa: BLE001 -- boundary: a file left queued is taken for lost later
        session.rollback()
        logger.exception("Could not put documents %s back to waiting", document_ids)


def _being_read(session: Session, recording_id: int) -> set[int]:
    """The files still being read, in a transaction ended before any wait."""
    ids = session.exec(
        select(Document.id)
        .where(Document.recording_id == recording_id)
        .where(col(Document.note_id).is_not(None))
        .where(col(Document.use_in_notes).is_(True))
        .where(col(Document.status).in_(_UNREAD))
        .where(col(Document.updated_at) > utc_now() - LOST_AFTER)
    ).all()
    session.commit()
    return {int(document_id) for document_id in ids if document_id is not None}


def files_notes_read(session: Session, recording_id: int) -> set[int]:
    """The files notes generated now would read.

    Compared under the run's lock as the notes are published, this says whether
    one was read, switched or deleted while the model was writing them.
    """
    ids = session.exec(
        select(Document.id)
        .where(Document.recording_id == recording_id)
        .where(Document.status == DocumentStatus.READY)
        .where(feeds_notes_clause())
    ).all()
    return {int(document_id) for document_id in ids if document_id is not None}


def wait_for_captures(
    session: Session, recording_id: int, notes_run_id: str | UUID | None
) -> set[int]:
    """Hold a notes run until the files on its notes are read, and return
    ``files_notes_read``.

    Any not yet queued are queued first. Commits, which expires what the caller
    loaded. Raises ``NotesRunCancelled`` when the run is cancelled meanwhile.
    """
    queue_waiting_captures(session, recording_id)
    unread = _being_read(session, recording_id)
    if unread:
        still_owned = run_check(session, recording_id, notes_run_id, NOTES_RUN)
        give_up_at = time.monotonic() + WAIT_SECONDS
        with claim_heartbeat(recording_id, NOTES_RUN, run_id=notes_run_id):
            while unread and time.monotonic() < give_up_at:
                time.sleep(POLL_SECONDS)
                still_owned()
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
    return files_notes_read(session, recording_id)
