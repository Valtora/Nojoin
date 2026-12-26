"""The search index's copy of a meeting's AI notes.

``index_notes`` is the one writer: it replaces a meeting's notes chunks with
the notes as they are now, and stamps each with the revision it was cut from
(``backend.utils.notes_revision``). It runs as soon as notes are generated and
once a processing pass ends. Every other change, a hand edit, find and replace,
a chat proposal accepted, a rename, a restore, is caught by the sweep, which compares
the stamps with the stored notes (#1316). So is every meeting indexed before
the stamps existed, and nobody typing in the notes editor waits on an embedding
per save.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, func, or_, tuple_
from sqlmodel import Session, col, select

from backend.celery_app import celery_app
from backend.core.single_flight import claim, release_claim
from backend.models.context_chunk import ContextChunk
from backend.models.recording import Recording, RecordingStatus
from backend.models.transcript import Transcript
from backend.processing.engines.errors import is_task_interruption
from backend.processing.text_embedding_version import TEXT_EMBEDDING_VERSION
from backend.utils.capture_markers import without_capture_markers
from backend.utils.meeting_notes import split_user_notes_section
from backend.utils.notes_revision import notes_revision, stored_notes_revision

from .constants import DatabaseTask

logger = logging.getLogger(__name__)

NOTES_SOURCE = "notes"
PASSAGE_CHARS = 1000
PASSAGE_OVERLAP = 100
# Notes edited while they were embedded are read and embedded again this often
# before they are left to the next sweep.
MAX_READS = 3
# A meeting the sweep could not index waits this long before it is tried again,
# unless its notes change first.
RETRY_AFTER_SECONDS = 6 * 3600
# The sweep reads its list a page of this many meetings at a time.
SWEEP_PAGE = 50
# The version of the row that stands for notes with nothing to index: only
# markers, a user's section or blank lines. It holds no vector, and every
# search asks for the current version, so no reader ever returns it.
NOTHING_TO_INDEX_VERSION = 0


def notes_passages(notes: str | None) -> list[str]:
    """The AI notes in overlapping passages, as search holds them.

    Without the markers that place captures, and without the ``## User Notes``
    section, which quotes the user's own notes.
    """
    generated, _ = split_user_notes_section(notes or "")
    text = without_capture_markers(generated).strip()
    if not text:
        return []
    # The last passage starts where the one before it has not reached the end.
    starts = range(
        0, max(len(text) - PASSAGE_OVERLAP, 1), PASSAGE_CHARS - PASSAGE_OVERLAP
    )
    return [text[start : start + PASSAGE_CHARS] for start in starts]


def _is_notes_chunk() -> ColumnElement[bool]:
    return and_(
        col(ContextChunk.document_id).is_(None),
        col(ContextChunk.meta).op("->>")("source") == NOTES_SOURCE,
    )


def _vectors(session: Session, recording_id: int, passages: list[str]) -> dict:
    """A vector per passage: the stored one where the passage is not new."""
    from backend.processing.text_embedding import get_text_embedding_service

    held = session.exec(
        select(ContextChunk.content, ContextChunk.embedding)
        .where(ContextChunk.recording_id == recording_id)
        .where(ContextChunk.embedding_version == TEXT_EMBEDDING_VERSION)
        .where(_is_notes_chunk())
    ).all()
    known = {content: embedding for content, embedding in held}
    vectors = {text: known[text] for text in passages if text in known}
    missing = list(dict.fromkeys(text for text in passages if text not in known))
    # Only read so far: no transaction stays open while the model runs.
    session.commit()
    if missing:
        embedded = get_text_embedding_service().embed(missing)
        vectors.update(zip(missing, embedded))
    return vectors


def _store(
    session: Session, recording_id: int, notes: str | None, vectors: dict[str, list]
) -> bool:
    """Replace the notes chunks, unless the notes moved on from ``notes``.

    The transcript's row lock, which every writer of notes takes, is held from
    the check to the commit: text older than the stored notes is never written
    over newer, and two runs for one meeting follow each other.
    """
    current = session.exec(
        select(Transcript.notes)
        .where(Transcript.recording_id == recording_id)
        .with_for_update()
    ).first()
    if current != notes:
        session.rollback()
        return False
    session.execute(
        delete(ContextChunk)
        .where(col(ContextChunk.recording_id) == recording_id)
        .where(_is_notes_chunk())
        .execution_options(synchronize_session=False)
    )
    revision = notes_revision(notes)
    passages = notes_passages(notes)
    if notes and not passages:
        # Recorded, so the sweep sees these notes as indexed (#1316).
        session.add(
            ContextChunk(
                recording_id=recording_id,
                content="",
                embedding=None,
                embedding_version=NOTHING_TO_INDEX_VERSION,
                meta={"source": NOTES_SOURCE, "notes_revision": revision},
            )
        )
    for index, text in enumerate(passages):
        session.add(
            ContextChunk(
                recording_id=recording_id,
                content=text,
                embedding=vectors[text],
                meta={
                    "chunk_index": index,
                    "source": NOTES_SOURCE,
                    "notes_revision": revision,
                },
            )
        )
    session.commit()
    return True


def index_notes(session: Session, recording_id: int) -> int | None:
    """Bring a meeting's notes chunks up to date with its stored notes.

    Notes that were cleared lose theirs. Returns how many passages search now
    holds, or None when they could not be written: the chunks there were then
    stay, and the sweep tries again. The caller has committed its own work.
    """
    try:
        for _ in range(MAX_READS):
            notes = session.exec(
                select(Transcript.notes).where(Transcript.recording_id == recording_id)
            ).first()
            passages = notes_passages(notes)
            vectors = _vectors(session, recording_id, passages)
            if not vectors.keys() >= set(passages):
                # The embedding service has logged why.
                logger.warning("AI notes of %s could not be embedded", recording_id)
                return None
            if _store(session, recording_id, notes, vectors):
                logger.info(
                    "Indexed %s passages of the AI notes of %s",
                    len(passages),
                    recording_id,
                )
                return len(passages)
        logger.info("The notes of %s keep changing; left to the sweep", recording_id)
    except Exception as exc:  # noqa: BLE001 -- boundary: search never fails the notes or the meeting; the sweep retries
        if is_task_interruption(exc):
            raise
        session.rollback()
        logger.error(
            "Failed to index the AI notes of %s: %s", recording_id, exc, exc_info=True
        )
    return None


@celery_app.task(
    name="backend.worker.tasks.index_notes_task", base=DatabaseTask, bind=True
)
def index_notes_task(self, recording_id: int) -> None:
    """Index a meeting's AI notes as they are now."""
    index_notes(self.session, recording_id)


def outdated_notes_indexes(
    session: Session, *, limit: int, after: tuple[Any, int] | None = None
) -> list[tuple[int, str, tuple[Any, int]]]:
    """Finished meetings whose notes search does not hold as they are, newest first.

    Up to ``limit``, from after the ``after`` position of the page before. Each
    with the revision of its notes and its position. Notes with nothing to
    index count as held once ``index_notes`` has recorded them, and cleared
    notes are here while chunks of them are left. Meetings in the bin are not
    searched, and are picked up here once restored.

    The revision is a hash of every finished meeting's notes, worked out by
    PostgreSQL on each call. That costs about 0.15 ms a meeting, so a second
    and a half for ten thousand.
    """
    revision = stored_notes_revision(Transcript.notes)
    has_notes = func.length(func.coalesce(Transcript.notes, "")) > 0
    chunks = (
        select(ContextChunk.id)
        .where(ContextChunk.recording_id == Recording.id)
        .where(_is_notes_chunk())
    )
    current = chunks.where(
        col(ContextChunk.embedding_version).in_(
            (TEXT_EMBEDDING_VERSION, NOTHING_TO_INDEX_VERSION)
        )
    ).where(col(ContextChunk.meta).op("->>")("notes_revision") == revision)
    statement = (
        select(Recording.id, revision, Recording.created_at)
        .join(Transcript, col(Transcript.recording_id) == col(Recording.id))
        .where(Recording.status == RecordingStatus.PROCESSED)
        .where(col(Recording.is_deleted).is_(False))
        .where(or_(has_notes & ~current.exists(), ~has_notes & chunks.exists()))
        .order_by(col(Recording.created_at).desc(), col(Recording.id).desc())
        .limit(limit)
    )
    if after is not None:
        statement = statement.where(
            tuple_(col(Recording.created_at), col(Recording.id)) < tuple_(*after)
        )
    return [
        (int(row[0]), str(row[1]), (row[2], int(row[0])))
        for row in session.execute(statement).all()
    ]


@celery_app.task(
    name="backend.worker.tasks.index_outdated_notes_task",
    base=DatabaseTask,
    bind=True,
)
def index_outdated_notes_task(self, batch_size: int = 10) -> None:
    """Sweep: index the AI notes that changed, or never were, a few at a time.

    One after another in this task rather than one task each, so one child of
    the io lane loads the model and the others stay free for chat.

    Every meeting it indexes leaves ``outdated_notes_indexes``, notes with
    nothing to index included, so the sweep settles without Redis. Redis only
    spaces out retries of a meeting that fails: a claim per meeting and
    revision is taken before each try, given back when it succeeds, and kept
    for ``RETRY_AFTER_SECONDS`` when it fails, so the pages after it are
    reached. A failure also ends this tick, since the embedding service is the
    likely cause.
    """
    session = self.session
    tried = 0
    after = None
    while tried < batch_size:
        page = outdated_notes_indexes(session, limit=SWEEP_PAGE, after=after)
        for recording_id, revision, position in page:
            after = position
            attempt = f"notes-index:{recording_id}:{revision}"
            token = claim(attempt, ttl_seconds=RETRY_AFTER_SECONDS)
            if token is None:
                continue
            tried += 1
            if index_notes(session, recording_id) is None:
                return
            release_claim(attempt, token)
            if tried == batch_size:
                return
        if len(page) < SWEEP_PAGE:
            return


__all__ = [
    "index_notes",
    "index_notes_task",
    "index_outdated_notes_task",
    "outdated_notes_indexes",
]
