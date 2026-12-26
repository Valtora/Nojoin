"""Marking a document failed when the worker process reading it has ended."""

import logging

from celery.exceptions import WorkerLostError
from celery.signals import task_failure
from sqlalchemy import delete, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.core.db import sync_engine
from backend.models.context_chunk import ContextChunk
from backend.models.document import Document, DocumentStatus
from backend.processing.documents import WORKER_LOST

logger = logging.getLogger(__name__)

_PARSE_TASK = "backend.worker.tasks.process_document_task"


@task_failure.connect
def fail_document_of_lost_worker(
    sender=None, exception=None, args=None, kwargs=None, **_
) -> None:
    """Mark a document failed when the process reading it ended.

    That process can end itself when a limit is passed (``documents.limits``),
    or be ended by the system for want of memory, so the pool's parent process,
    where Celery sends this signal, writes the failure.
    """
    if getattr(sender, "name", None) != _PARSE_TASK or not isinstance(
        exception, WorkerLostError
    ):
        return
    document_id = args[0] if args else (kwargs or {}).get("document_id")
    logger.error("The worker reading document %s ended: %s", document_id, exception)
    session = Session(sync_engine)
    try:
        failed = session.execute(
            update(Document)
            .where(Document.id == document_id)
            .where(Document.status == DocumentStatus.PROCESSING)
            .values(
                status=DocumentStatus.ERROR,
                error_message=WORKER_LOST,
                parse_stage=None,
            )
        )
        if failed.rowcount:
            # Search holds none of a file that failed.
            session.execute(
                delete(ContextChunk).where(ContextChunk.document_id == document_id)
            )
        session.commit()
    except SQLAlchemyError:
        # Left in progress: it can be parsed again once it looks stalled.
        logger.exception("Could not mark document %s failed", document_id)
    finally:
        session.close()
        # The parent forks the pool's processes, which must not share its
        # connections.
        sync_engine.dispose()
