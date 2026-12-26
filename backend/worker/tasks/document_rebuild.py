"""Indexing documents again after an embedding model change.

An embedding model change is a hard cutover: the migration empties
context_chunks, because vectors from two models are not comparable. Search and
meeting chat therefore return nothing until each recording is re-indexed,
which is what these two tasks do.

Re-embedding is free local inference and never re-parses. A document whose
pages are already stored is re-embedded straight from them; only a document
predating document_pages -- whose text exists solely as old chunks that the
migration deleted -- has to be parsed again, and then only structurally, so no
provider quota is spent without the user asking.
"""

import logging

from sqlalchemy import func, or_
from sqlmodel import select

from backend.models.context_chunk import ContextChunk
from backend.models.document import Document, DocumentParseMode, DocumentStatus
from backend.models.document_page import DocumentPage
from backend.processing.text_embedding_version import TEXT_EMBEDDING_VERSION
from backend.utils.note_attachments import feeds_notes, feeds_notes_clause

from .constants import *  # noqa: F403 - shared task imports, matching sibling modules
from .documents import _index_page

logger = logging.getLogger(__name__)

# Recordings dispatched per sweep tick. The parse lane is isolated, but a large
# library should still converge over several ticks rather than flooding the
# queue in one.
REBUILD_BATCH_LIMIT = 50


@celery_app.task(  # noqa: F405
    name="backend.worker.tasks.rebuild_recording_index_task",
    base=DatabaseTask,  # noqa: F405
    bind=True,
)
def rebuild_recording_index_task(self, recording_id: int):
    """Re-embed one recording's transcript and documents at the current version."""
    session = self.session

    celery_app.send_task(  # noqa: F405
        "backend.worker.tasks.index_transcript_task", args=[recording_id]
    )

    documents = session.exec(
        select(Document).where(Document.recording_id == recording_id)  # noqa: F405
    ).all()
    for document in documents:
        if document.status in (DocumentStatus.PENDING, DocumentStatus.PROCESSING):
            # Its own parse, waiting or under way, indexes it.
            continue
        pages = session.exec(
            select(DocumentPage)  # noqa: F405
            .where(DocumentPage.document_id == document.id)
            .order_by(DocumentPage.page_number)
        ).all()

        if not pages:
            if not feeds_notes(document) or (
                document.note_id and document.status == DocumentStatus.ERROR
            ):
                # One switched off was never parsed: nothing to embed. One that
                # failed is read again by its switch, visual analysis included.
                continue
            # Parsed before pages were stored, so there is no text to re-embed.
            # Structural only: a silent re-run of visual parsing on upgrade
            # would spend the user's provider quota without being asked.
            document.parse_mode = DocumentParseMode.STRUCTURAL
            _queue_parse(session, document)
            continue

        for chunk in session.exec(
            select(ContextChunk).where(  # noqa: F405
                ContextChunk.document_id == document.id
            )
        ).all():
            session.delete(chunk)
        session.commit()
        if document.status == DocumentStatus.ERROR:
            # Pages of a parse that failed: search holds none of that file.
            continue

        for page in pages:
            _index_page(session, document, page)
        session.commit()

    logger.info("Rebuilt RAG index for recording %s", recording_id)


def _queue_parse(session, document: Document) -> None:
    """Queue a full parse, which takes only a document that waits for one."""
    before = document.status
    document.status = DocumentStatus.PENDING
    document.parse_stage = "Queued"
    session.add(document)
    session.commit()
    try:
        celery_app.send_task(  # noqa: F405
            "backend.worker.tasks.process_document_task",
            args=[document.id, True],
        )
    except Exception:
        # Put back, so that the next sweep finds it again.
        document.status = before
        document.parse_stage = None
        session.add(document)
        session.commit()
        raise


def recordings_with_outdated_documents():
    """Recordings with a parsed document that search holds no current vectors of."""
    current = (
        select(ContextChunk.id)
        .where(ContextChunk.document_id == Document.id)
        .where(ContextChunk.embedding_version == TEXT_EMBEDDING_VERSION)
        .exists()
    )
    pages = select(DocumentPage.id).where(DocumentPage.document_id == Document.id)
    with_text = pages.where(
        func.length(func.btrim(func.coalesce(DocumentPage.content, ""))) > 0
    )
    return (
        select(Document.recording_id)
        .where(Document.status == DocumentStatus.READY)
        .where(
            or_(
                with_text.exists() & ~current,
                # Parsed before pages were stored: parsed again structurally.
                ~pages.exists() & feeds_notes_clause(),
            )
        )
    )


@celery_app.task(  # noqa: F405
    name="backend.worker.tasks.rebuild_text_embeddings_task",
    base=DatabaseTask,  # noqa: F405
    bind=True,
)
def rebuild_text_embeddings_task(self):
    """Re-index the documents left without current-version vectors.

    Each corpus is judged on its own (#1316). A recording counts while one of
    its parsed documents has text but no chunk at ``TEXT_EMBEDDING_VERSION``,
    or was parsed before pages were stored, whatever its transcript and notes
    already hold: their own sweeps (``index_missing_transcripts_task``,
    ``index_outdated_notes_task``) can index those first after a model change.
    Only parsed documents count, and one whose rebuild finds no text leaves the
    list, so repeated ticks converge and a partial sweep resumes where it left
    off. ``rebuild_recording_index_task`` queues the transcript too.
    """
    session = self.session

    pending = session.exec(
        select(Recording.id)  # noqa: F405
        .where(Recording.id.in_(recordings_with_outdated_documents()))  # noqa: F405
        .order_by(Recording.id)  # noqa: F405
        .limit(REBUILD_BATCH_LIMIT)
    ).all()

    for recording_id in pending:
        celery_app.send_task(  # noqa: F405
            "backend.worker.tasks.rebuild_recording_index_task", args=[recording_id]
        )

    logger.info(
        "Text embedding rebuild: dispatched %s recording(s)%s",
        len(pending),
        " (more remain)" if len(pending) == REBUILD_BATCH_LIMIT else "",
    )
    return len(pending)
