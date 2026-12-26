"""Document parsing: structural extraction, optional visual analysis, indexing.

Runs on its own Celery lane. There is no page cap and no limit on the time spent
waiting for an AI provider, so a large document can occupy a worker slot for a
long time, and putting that on the shared io lane would starve Meeting Edge and
meeting chat during a live recording.

Three properties make so long a parse survivable:

* What the server does itself, reading, local OCR and indexing, is limited in
  time and memory (``documents.limits``). A document past a limit keeps the
  pages read so far, with a warning that says what to do. It fails only when
  there are none.
* Pages are persisted as they complete, so progress is real and a document
  whose worker died shows as stalled, for its user to have parsed again.
* Vision calls fan out a few at a time, which cuts wall-clock on a long document
  without tripping provider rate limits or burning a subscription window.
"""

import concurrent.futures
import contextlib
import itertools
import logging
import os
import time
from typing import Callable, ContextManager, Iterable, Iterator, List, Optional

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError
from sqlmodel import select

from backend.models.context_chunk import ContextChunk
from backend.models.document import Document, DocumentParseMode, DocumentStatus
from backend.models.document_page import DocumentPage, PageParseMode
from backend.processing.documents import (
    DocumentLimitError,
    DocumentLimits,
    UnsupportedDocumentError,
    chunk_page_content,
    is_rendered_page_format,
    is_vision_only_format,
    open_document,
)
from backend.processing.documents.ocr import PictureTooLarge, ocr_images
from backend.processing.documents.vision import (
    PageTranscription,
    merge_page_content,
    transcribe_page,
)
from backend.processing.engines.errors import is_task_interruption
from backend.processing.text_embedding_version import TEXT_EMBEDDING_VERSION
from backend.utils.note_attachments import feeds_notes
from backend.utils.nul_chars import strip_nul, without_nul
from backend.utils.time import utc_now
from backend.utils.vision import VisionUnsupportedError

from .constants import *  # noqa: F403 - shared task imports, matching sibling modules
from .parse_warnings import (
    _NO_VISION_WARNING,
    _parse_warning,
    _unreadable_image_detail,
)

logger = logging.getLogger(__name__)

# Concurrent vision calls within one document. Small on purpose: roughly a 3x
# wall-clock win on a long document, while staying well clear of provider rate
# limits and of a CLI OAuth subscription's usage window.
VISION_FAN_OUT = 3

# Pages held in memory before flushing to the database. Bounds peak memory on a
# document with hundreds of pages while keeping the write count sane.
PAGE_FLUSH_BATCH = 8

# How often a long step writes to the document. One that has not been written to
# for ten minutes (STALLED_PARSE_AFTER) may be parsed again by its user.
KEEP_ALIVE_SECONDS = 60

# Stage labels, rendered verbatim in the UI. Kept short and in progress order.
STAGE_READING = "Reading pages"
STAGE_ANALYSING = "Analysing pages with AI"
STAGE_INDEXING = "Indexing for search"

# Shown on the document in place of a database error's own text.
DATABASE_FAILURE_DETAIL = (
    "The server failed while storing this document. Parse it again to retry."
)

# A page whose own text layer is at least this long is left alone by OCR. OCR
# transcribes glyphs and is strictly worse than a real text layer, so it is only
# worth running where that layer is thin or absent -- a scanned page, or a slide
# that is one big screenshot.
OCR_TEXT_LAYER_THRESHOLD = 200


def _resolve_backend_for_document(
    session, document: Document, requested_by_user_id: Optional[int] = None
):
    """``(backend, reason)`` for whoever asked for the parse.

    That is ``requested_by_user_id``: the person who uploaded or reparsed the
    document, an editor of a shared meeting included, so it runs on their AI
    settings and never on the owner's. ``None`` (automatic runs, older queued
    tasks) falls back to the meeting's owner.

    ``backend`` is None when visual analysis cannot run, and ``reason`` says
    why, in the user's terms. The two are returned together because the reason
    is shown on the document card: reporting "no AI provider is configured" for
    an internal fault sends the user to fix settings that were never wrong.
    """
    recording = session.get(Recording, document.recording_id)  # noqa: F405
    if recording is None or recording.user_id is None:
        return None, "this document is not linked to a user account."

    ai_user_id = requested_by_user_id or recording.user_id
    user = session.get(User, ai_user_id)  # noqa: F405
    user_settings = (user.settings if user else None) or {}
    llm_config = resolve_llm_config(  # noqa: F405
        session, user_settings, user_id=ai_user_id
    )
    missing = llm_config.missing_configuration_message()
    if missing:
        return None, "no AI provider is configured for this account."

    # Imported explicitly: `constants` imports this factory inside a function,
    # so it never enters the star namespace.
    from backend.processing.llm_services import get_llm_backend_with_secondary

    try:
        return (
            get_llm_backend_with_secondary(llm_config, purpose="document_parsing"),
            None,
        )
    except Exception as e:  # noqa: BLE001 -- boundary: a bad config must not fail the parse
        if is_task_interruption(e):
            raise
        logger.warning(
            "Could not build an LLM backend for document parsing: %s", e, exc_info=True
        )
        return None, "the AI provider could not be reached. Check the server logs."


def _existing_page_numbers(session, document_id: int) -> set[int]:
    """Page numbers already stored, so a resumed parse skips them."""
    rows = session.exec(
        select(DocumentPage.page_number).where(  # noqa: F405
            DocumentPage.document_id == document_id
        )
    ).all()
    return set(rows)


def _transcribe_batch(  # noqa: PLR0913 - one callback per thing the writer counts
    backend,
    pages,
    *,
    is_rendered: bool,
    on_page_done=None,
    on_page_failed=None,
    on_pictures_missed=None,
    while_waiting: Callable[[], None] = lambda: None,
) -> dict[int, str]:
    """Vision-transcribe a batch of pages concurrently.

    Returns page number to Markdown for the ones that succeeded. A page that
    fails is absent, falls back to OCR or its structural text, and is reported
    to ``on_page_failed`` so the document can say so --
    ``VisionUnsupportedError`` is re-raised because it condemns every remaining
    page, not just this one. ``on_pictures_missed`` gets each page's pictures
    left out as unreadable, and those lost to a failed call on a page whose
    other calls succeeded.

    ``on_page_done`` is called with each page's number as its call settles,
    successfully or not, which is what makes progress granular: pages are
    persisted in batches, so without this the counter would jump from 0 to the
    whole batch at once.
    It is invoked from the loop that waits for the calls, which runs in the
    calling thread, so a callback may safely touch the database session -- the
    worker threads never do. So is ``while_waiting``, at least once in
    ``KEEP_ALIVE_SECONDS``.
    """
    results: dict[int, str] = {}
    if not pages:
        return results

    with concurrent.futures.ThreadPoolExecutor(max_workers=VISION_FAN_OUT) as pool:
        try:
            futures = {
                pool.submit(
                    transcribe_page, backend, page, is_rendered_page=is_rendered
                ): page
                for page in pages
            }
            unsupported = _settle_pages(
                _as_settled(futures, while_waiting),
                results,
                on_page_done,
                on_page_failed,
                on_pictures_missed,
            )
        except Exception as e:
            if is_task_interruption(e):
                # Leaving the pool would still run every page queued: drop
                # them. Calls already running may finish; nothing new starts.
                pool.shutdown(wait=False, cancel_futures=True)
            raise

    if unsupported is not None:
        raise unsupported
    return results


def _as_settled(futures: dict, while_waiting: Callable[[], None]) -> Iterator[tuple]:
    """Each future and its page as the future settles."""
    waiting = set(futures)
    while waiting:
        settled, waiting = concurrent.futures.wait(
            waiting,
            timeout=KEEP_ALIVE_SECONDS,
            return_when=concurrent.futures.FIRST_COMPLETED,
        )
        while_waiting()
        for future in settled:
            yield future, futures[future]


def _settle_pages(
    settled: Iterable[tuple],
    results,
    on_page_done,
    on_page_failed,
    on_pictures_missed,
) -> Optional[VisionUnsupportedError]:
    """File each page of ``_transcribe_batch`` as its call settles.

    Returns a ``VisionUnsupportedError`` a page raised, if any, for the caller
    to raise once every call has settled.
    """
    unsupported: Optional[VisionUnsupportedError] = None
    for future, page in settled:
        try:
            transcription = future.result()
        except VisionUnsupportedError as exc:
            unsupported = exc
            continue
        except Exception as e:  # noqa: BLE001 -- boundary: one page failing is survivable
            if is_task_interruption(e):
                raise
            logger.warning(
                "Vision transcription failed for page %s: %s", page.page_number, e
            )
            if on_page_failed is not None:
                on_page_failed(page.page_number)
            continue
        finally:
            if on_page_done is not None:
                on_page_done(page.page_number)
        _record_transcription(
            page.page_number,
            transcription,
            results,
            on_page_failed,
            on_pictures_missed,
        )
    return unsupported


def _record_transcription(
    page_number: int,
    transcription: PageTranscription,
    results: dict[int, str],
    on_page_failed,
    on_pictures_missed,
) -> None:
    """File one page's text, and report what its calls did not describe."""
    if transcription.text:
        results[page_number] = transcription.text
    elif transcription.page_failed and on_page_failed is not None:
        on_page_failed(page_number)
    if on_pictures_missed is not None:
        # A failed page's pictures are counted with the page instead.
        failed = 0 if transcription.page_failed else transcription.failed
        on_pictures_missed(transcription.left_out, failed)


def _index_page(
    session,
    document: Document,
    page: DocumentPage,
    working: Callable[[], ContextManager[None]] = contextlib.nullcontext,
) -> int:
    """Embed and store the chunks for one page. Returns the chunk count.

    ``working`` is entered around each chunk, to count the time against the
    document's limit (``DocumentLimits.indexing``). Past it the chunks embedded
    so far are stored and ``DocumentLimitError`` is raised.
    """
    chunks = chunk_page_content(page.content)
    if not chunks:
        return 0

    from backend.processing.text_embedding import get_text_embedding_service

    # One at a time: a chunk can fill the model's context, and the memory a
    # batch needs is that of its longest chunk times its size. Only a page too
    # long for one chunk has more than one.
    service = get_text_embedding_service()
    vectors: List = []
    out_of_time: Optional[DocumentLimitError] = None
    for done, chunk in enumerate(chunks):
        try:
            with working():
                vectors.extend(service.embed([chunk]) or [])
        except DocumentLimitError as exc:
            out_of_time, chunks = exc, chunks[:done]
            break
    if len(vectors) != len(chunks):
        logger.warning(
            "Embedding returned %s vectors for %s chunks on page %s",
            len(vectors),
            len(chunks),
            page.page_number,
        )
        return 0

    for index, (content, vector) in enumerate(zip(chunks, vectors)):
        session.add(
            ContextChunk(
                recording_id=document.recording_id,
                document_id=document.id,
                document_page_id=page.id,
                content=content,
                embedding=vector,
                embedding_version=TEXT_EMBEDDING_VERSION,
                meta={
                    "source": "document",
                    "chunk_index": index,
                    "page_number": page.page_number,
                    "page_title": page.title,
                    "document_title": document.title,
                    # Provenance, so downstream prompts can say how the text was
                    # produced. Without it a model reading a VLM transcription
                    # reports the document as "text extraction only", because
                    # all it ever receives is text.
                    "parse_mode": page.parse_mode.value
                    if hasattr(page.parse_mode, "value")
                    else str(page.parse_mode),
                },
            )
        )
    if out_of_time is not None:
        raise out_of_time
    return len(chunks)


def _index_stored_pages(session, document: Document, writer: "_PageWriter") -> int:
    """Index the pages just read, as far as the time for it goes."""
    total_chunks = 0
    for page in writer.stored:
        try:
            total_chunks += _index_page(session, document, page, writer.indexing)
        except DocumentLimitError:
            logger.warning("Document %s was indexed in part.", document.id)
            writer.indexed_in_part = True
            break
    session.commit()
    return total_chunks


def _clear_previous_parse(session, document: Document) -> None:
    """Drop pages and chunks from an earlier parse of the same document.

    Used by an explicit re-parse. A resumed parse must NOT call this: the whole
    point of persisting pages incrementally is that they survive a restart.
    """
    for chunk in session.exec(
        select(ContextChunk).where(ContextChunk.document_id == document.id)  # noqa: F405
    ).all():
        session.delete(chunk)
    for page in session.exec(
        select(DocumentPage).where(DocumentPage.document_id == document.id)  # noqa: F405
    ).all():
        session.delete(page)
    document.pages_parsed = 0
    session.commit()


def _claim_read(session, document_id: int) -> bool:
    """Whether this task is the one that takes the document from PENDING.

    Whoever queues a parse sets PENDING first, so a second message for the same
    request finds nothing to do. Redis delivers one again when it has waited an
    hour behind other documents.
    """
    claimed = session.execute(
        update(Document)
        .where(Document.id == document_id)
        .where(Document.status == DocumentStatus.PENDING)
        .values(status=DocumentStatus.PROCESSING)
    )
    session.commit()
    return claimed.rowcount == 1


@celery_app.task(  # noqa: F405
    name="backend.worker.tasks.process_document_task",
    base=DatabaseTask,  # noqa: F405
    bind=True,
)
def process_document_task(
    self,
    document_id: int,
    force_reparse: bool = False,
    requested_by_user_id: Optional[int] = None,
):
    """Parse an uploaded document into pages, then embed those pages.

    ``force_reparse`` discards any previous result first. The task reads only a
    document still waiting for it, so a second message for one file, as from its
    switch turned off and on while it was queued, does nothing: two reads at once
    would each fail on the other's pages. Visual analysis runs on the AI settings
    of ``requested_by_user_id``, who uploaded or reparsed it.
    """
    session = self.session
    document = session.get(Document, document_id)
    if not document:
        logger.error("Document %s not found.", document_id)
        return
    if not feeds_notes(document):
        # A note's file switched off before its parse began: nothing reads it,
        # so no vision call is spent on it. Switching it on queues it again.
        document.parse_stage = None
        session.add(document)
        session.commit()
        return
    if not _claim_read(session, document_id):
        logger.info("Document %s is already read or being read.", document_id)
        return

    try:
        document.status = DocumentStatus.PROCESSING
        document.error_message = None
        document.parse_warning = None
        session.add(document)
        session.commit()

        if force_reparse:
            _clear_previous_parse(session, document)

        file_path = confined_document_path(document.file_path)
        if not file_path or not os.path.exists(file_path):
            raise FileNotFoundError("The uploaded file is no longer on disk.")

        _parse_document(session, document, file_path, requested_by_user_id)

    except Exception as e:  # noqa: BLE001 -- boundary: any parse failure marks the document
        if is_task_interruption(e) and not isinstance(e, DocumentLimitError):
            # Not a parse failure: left PROCESSING, as a lost worker leaves it.
            raise
        _record_parse_failure(session, document, document_id, e)


def _record_parse_failure(
    session, document: Document, document_id: int, error: Exception
) -> None:
    """Mark the document failed, or stop quietly if it was deleted meanwhile.

    The failure may have aborted the session's transaction, as a failed insert
    does, so it is rolled back before the session is used again. Whatever the
    parse wrote and had not committed goes with it; a resumed parse redoes it.
    """
    try:
        session.rollback()
        still_exists = (
            session.exec(select(Document.id).where(Document.id == document_id)).first()
            is not None
        )
    except Exception:
        logger.error(
            "Failed to process document %s: %s", document_id, error, exc_info=error
        )
        logger.exception(
            "Could not check whether document %s still exists", document_id
        )
        return

    if not still_exists:
        # Deleted mid-parse, with its recording or on its own.
        logger.info("Document %s was deleted while parsing; stopped.", document_id)
        return
    if isinstance(error, (DocumentLimitError, UnsupportedDocumentError)):
        logger.warning("Document %s was not read: %s", document_id, error)
    else:
        logger.error(
            "Failed to process document %s: %s", document_id, error, exc_info=error
        )
    # The message is shown to the user. A database error's text carries SQL,
    # parameters and a link, so it stays in the log above.
    message = (
        DATABASE_FAILURE_DETAIL if isinstance(error, SQLAlchemyError) else str(error)
    )
    try:
        _fail(session, document, message)
    except (ObjectDeletedError, StaleDataError):
        # Deleted between the check above and this write: the reload for the
        # write finds no row, or the UPDATE matches none.
        session.rollback()
        logger.info("Document %s was deleted while parsing; stopped.", document_id)


def _fail(session, document: Document, message: str) -> None:
    document.status = DocumentStatus.ERROR
    document.error_message = message
    document.parse_stage = None
    session.add(document)
    session.commit()


class _PageWriter:
    """Batches page sources through the vision pass and into the database.

    A class rather than a closure because the vision state is genuinely
    mutable: the first ``VisionUnsupportedError`` switches the rest of the
    document to structural and records why, and pages transcribed before that
    point keep their richer content.
    """

    def __init__(  # noqa: PLR0913 - one argument per piece of parse state
        self,
        session,
        document: Document,
        *,
        backend,
        use_vision: bool,
        is_rendered: bool,
        already_parsed: int,
        limits: Optional[DocumentLimits] = None,
    ) -> None:
        self._session = session
        self._document = document
        self._backend = backend
        self._is_rendered = is_rendered
        self._already_parsed = already_parsed
        self._limits = limits or DocumentLimits()
        self.use_vision = use_vision
        self.warning: Optional[str] = None
        self.used_ocr = False
        # Pages whose vision call failed, which the document's warning counts.
        self.vision_failures = 0
        # Pictures left out as unreadable, and pictures lost to a failed call
        # on a page that other calls described. The warning counts both.
        self.pictures_left_out = 0
        self.pictures_failed = 0
        # What a limit left out. ``stopped_by`` is the message of the limit that
        # ended the reading before the last page.
        self.pages_without_tables = 0
        self.pages_without_ocr = 0
        self.pictures_too_large = 0
        self.pictures_too_slow = 0
        self.stopped_by: Optional[str] = None
        self.indexed_in_part = False
        self._last_write = time.monotonic()
        self.stored: List[DocumentPage] = []
        # Progress within the batch in flight, counted against a baseline taken
        # before the batch begins. A set of page numbers rather than a tally:
        # a page reports either from the vision callback or at persist time, and
        # counting it against `stored` as well would double it.
        self._batch_base = already_parsed
        self._settled: set[int] = set()

    @property
    def pages_read(self) -> int:
        return self._already_parsed + len(self.stored)

    def keep_alive(self) -> None:
        """Show that the parse is running, at most once in ``KEEP_ALIVE_SECONDS``.

        ``parse_looks_stalled`` goes by ``updated_at``.
        """
        if time.monotonic() - self._last_write < KEEP_ALIVE_SECONDS:
            return
        self._document.updated_at = utc_now()
        self._session.add(self._document)
        self._session.commit()
        self._last_write = time.monotonic()

    def _working(self) -> ContextManager[None]:
        """Entered around the OCR of each picture."""
        self.keep_alive()
        return self._limits.working()

    def indexing(self) -> ContextManager[None]:
        """Entered around the indexing of each chunk."""
        self.keep_alive()
        return self._limits.indexing()

    def read(self, pages: Iterator) -> None:
        """Read and store every page, or those before a limit is reached."""
        while self.stopped_by is None:
            batch: List = []
            try:
                with self._limits.reading():
                    # One by one, so that a limit keeps the pages before it.
                    for page in itertools.islice(pages, PAGE_FLUSH_BATCH):
                        batch.append(page)
            except DocumentLimitError as exc:
                self.stopped_by = str(exc)
            if not batch:
                break
            self.flush(batch)

    def _report_progress(self) -> None:
        """Publish the page count reached so far.

        Assigned from a baseline plus a set of settled page numbers, both exact,
        so a page cannot be counted twice and a retried batch cannot drift the
        total. Committing per page is affordable: the row update is trivial next
        to the vision call it is reporting on.
        """
        self._document.pages_parsed = self._batch_base + len(self._settled)
        self._session.add(self._document)
        self._session.commit()

    def _page_settled(self, page_number: int) -> None:
        # Idempotent, and silent on a repeat: a page already reported by the
        # vision callback passes through the persist loop as well, and writing
        # the same figure again would double the commits for no new information.
        if page_number in self._settled:
            return
        self._settled.add(page_number)
        self._report_progress()

    def _page_failed(self, page_number: int) -> None:
        self.vision_failures += 1

    def _ocr_passed_over(self, reason: Exception) -> None:
        if isinstance(reason, PictureTooLarge):
            self.pictures_too_large += 1
        else:
            self.pictures_too_slow += 1

    def _pictures_missed(self, left_out: int, failed: int) -> None:
        self.pictures_left_out += left_out
        self.pictures_failed += failed

    def _transcriptions(self, batch: List) -> dict[int, str]:
        if not self.use_vision:
            return {}
        submitted = [page for page in batch if page.images]
        try:
            return _transcribe_batch(
                self._backend,
                submitted,
                is_rendered=self._is_rendered,
                on_page_done=self._page_settled,
                on_page_failed=self._page_failed,
                on_pictures_missed=self._pictures_missed,
                while_waiting=self.keep_alive,
            )
        except VisionUnsupportedError as exc:
            self.use_vision = False
            self.warning = _NO_VISION_WARNING.format(reason=f"{exc}")
            logger.info(
                "Vision unavailable for document %s: %s", self._document.id, exc
            )
            return {}

    def _ocr_fallback(self, page_source) -> Optional[str]:
        """Local OCR for a page the vision tier did not produce text for.

        Only worth running when the page has images and its own text layer is
        thin: OCR transcribes glyphs, so on a page that already has a good text
        layer it can only be worse. This is what makes a scanned document
        readable with no AI provider configured at all.
        """
        if not page_source.images:
            return None
        if len((page_source.text or "").strip()) >= OCR_TEXT_LAYER_THRESHOLD:
            return None
        try:
            return ocr_images(page_source.images, self._working, self._ocr_passed_over)
        except DocumentLimitError:
            # The page keeps its own text, and the pages after it in the batch
            # what the vision tier already made of them.
            self.pages_without_ocr += 1
            return None

    def flush(self, batch: List) -> None:
        if not batch:
            return
        self._batch_base = self._already_parsed + len(self.stored)
        self._settled = set()
        self.keep_alive()
        # Every parser's text passes here, and any of them can yield a NUL,
        # which Postgres cannot store (#1142). Dropped before the vision prompt
        # quotes the text layer, so the model reads what the page will hold.
        for page_source in batch:
            page_source.text = strip_nul(page_source.text or "")
            page_source.title = without_nul(page_source.title)
            self.pages_without_tables += page_source.tables_left_out
        transcriptions = self._transcriptions(batch)

        for page_source in batch:
            vision_text = transcriptions.get(page_source.page_number)
            mode = PageParseMode.STRUCTURAL

            if vision_text:
                mode = PageParseMode.VISUAL
                content = merge_page_content(
                    page_source, vision_text, is_rendered_page=self._is_rendered
                )
            else:
                # Tier two. Reached when vision is off, unavailable, or declined
                # this page; a page that OCR also cannot read keeps whatever
                # structural text the format gave it.
                ocr_text = self._ocr_fallback(page_source)
                if ocr_text:
                    mode = PageParseMode.OCR
                    self.used_ocr = True
                content = merge_page_content(
                    page_source,
                    ocr_text,
                    # Never let OCR replace a text layer: it is strictly worse
                    # at text, and only ever additive.
                    is_rendered_page=False,
                )

            page = DocumentPage(
                document_id=self._document.id,
                page_number=page_source.page_number,
                title=page_source.title,
                # The model's or OCR's text, which can carry a NUL as well.
                content=strip_nul(content),
                parse_mode=mode,
            )
            self._session.add(page)
            self.stored.append(page)

            # A page already settled by the vision callback is a no-op here,
            # since the set makes the report idempotent. OCR pages report for
            # the first time at this point, which matters: OCR runs in this loop
            # and can take seconds per page.
            self._page_settled(page_source.page_number)


def _flag_notes_stale(session, document: Document) -> None:
    """Mark existing notes as not reflecting this document.

    Only when notes already exist, and only for a document notes generation
    reads. One that finishes parsing afterwards leaves the notes incomplete --
    but regenerating spends the user's quota and overwrites their edits, so
    this raises a prompt rather than acting.
    """
    # Read again: a note's file may have been switched off while it parsed.
    session.refresh(document)
    if not feeds_notes(document):
        return
    # Locked, so notes being published now are waited for and flagged: those
    # published after this saw the document as they were (``files_notes_read``).
    transcript = session.exec(
        select(Transcript)  # noqa: F405
        .where(Transcript.recording_id == document.recording_id)  # noqa: F405
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    if transcript is None or transcript.notes_status != "completed":
        session.rollback()
        return
    if not (transcript.notes or "").strip():
        session.rollback()
        return
    transcript.notes_stale_documents = True
    session.add(transcript)
    session.commit()


def _resolve_vision(
    session, document: Document, requested_by_user_id: Optional[int] = None
):
    """(backend, use_vision, warning) for this document's requested parse mode."""
    if document.parse_mode != DocumentParseMode.VISUAL:
        return None, False, None
    backend, reason = _resolve_backend_for_document(
        session, document, requested_by_user_id
    )
    if backend is None:
        return None, False, _NO_VISION_WARNING.format(reason=reason)
    return backend, True, None


def _parse_document(
    session,
    document: Document,
    file_path: str,
    requested_by_user_id: Optional[int] = None,
) -> None:
    """Read ``file_path`` page by page, persist each page, then index it."""
    backend, use_vision, warning = _resolve_vision(
        session, document, requested_by_user_id
    )

    limits = DocumentLimits()
    with limits.reading():
        source = open_document(file_path, want_images=use_vision)
    is_rendered = is_rendered_page_format(file_path)

    document.page_count = source.page_count
    document.parse_stage = STAGE_ANALYSING if use_vision else STAGE_READING
    session.add(document)
    session.commit()

    already_parsed = _existing_page_numbers(session, document.id)
    writer = _PageWriter(
        session,
        document,
        backend=backend,
        use_vision=use_vision,
        is_rendered=is_rendered,
        already_parsed=len(already_parsed),
        limits=limits,
    )

    writer.read(
        page for page in source.pages() if page.page_number not in already_parsed
    )
    if writer.stopped_by is not None:
        if not writer.pages_read:
            raise DocumentLimitError(writer.stopped_by)
        if writer.pages_read >= source.page_count:
            # The time ran out on the last page, which is stored.
            writer.stopped_by = None
        else:
            logger.warning(
                "Document %s was read in part, %s of %s pages: %s",
                document.id,
                writer.pages_read,
                source.page_count,
                writer.stopped_by,
            )

    # An image upload has no text layer at all, so a structural fallback
    # produces nothing. That is an error, not an empty success.
    if is_vision_only_format(file_path) and not any(
        (page.content or "").strip() for page in writer.stored
    ):
        raise RuntimeError(
            f"This image could not be read: {_unreadable_image_detail(writer)}"
        )

    document.parse_stage = STAGE_INDEXING
    session.add(document)
    session.commit()

    total_chunks = _index_stored_pages(session, document, writer)

    document.status = DocumentStatus.READY
    document.parse_warning = _parse_warning(warning, writer, document.page_count)
    document.parse_stage = None
    session.add(document)
    session.commit()

    _flag_notes_stale(session, document)

    logger.info(
        "Parsed document %s: %s pages, %s chunks%s",
        document.id,
        document.pages_parsed,
        total_chunks,
        " (with a warning)" if document.parse_warning else "",
    )
