"""What one document may make the server do, and how a parse ends past it.

The limits are lowered here, so every file made is small.
"""

from __future__ import annotations

import contextlib
import signal
import struct
import subprocess
import sys
import textwrap
import time
import zipfile
from pathlib import Path
from typing import Callable

import docx
import pytest
from billiard.exceptions import WorkerLostError
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import task_failure
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.oxml.styles import CT_Styles
from lxml import etree
from pdfminer.pdfinterp import PDFPageInterpreter
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

import backend.worker.tasks.document_rebuild as document_rebuild
import backend.worker.tasks.documents as documents_task
import backend.worker.tasks.lost_parses as lost_parses
from backend.models.document import Document, DocumentParseMode, DocumentStatus
from backend.models.document_page import DocumentPage, PageParseMode
from backend.processing import text_embedding
from backend.processing.documents import (
    WORKER_LOST,
    DocumentLimitError,
    DocumentLimits,
    limits,
    ocr,
    office_package,
    open_document,
    pdf,
)
from backend.processing.documents.limits import stopped_after
from backend.processing.documents.types import DocumentSource, PageSource
from backend.processing.documents.vision import PageTranscription
from backend.tests.sqlite_schemas import DOCUMENT_PAGES_SCHEMA, DOCUMENTS_SCHEMA
from backend.tests.test_document_parsing import _pdf_canvas
from backend.tests.test_reprocess import CONTEXT_CHUNKS_SCHEMA
from backend.utils.vision import VisionImage

MB = 1024 * 1024


def _package(path: Path, parts: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as package:
        for name, data in parts.items():
            package.writestr(name, data)
    return path


def _declare_every_part_tiny(path: Path) -> None:
    """Rewrite the sizes the ZIP's directory gives, not the parts themselves."""
    data = bytearray(path.read_bytes())
    entry = data.find(b"PK\x01\x02")
    while entry != -1:
        struct.pack_into("<I", data, entry + 24, 10)
        entry = data.find(b"PK\x01\x02", entry + 4)
    path.write_bytes(data)


# --- Office files -----------------------------------------------------------------


@pytest.mark.parametrize("declared", ["as it is", "tiny"])
@pytest.mark.parametrize("extension", [".docx", ".pptx", ".xlsx"])
def test_an_office_file_that_unpacks_too_far_is_refused(tmp_path, extension, declared):
    path = _package(tmp_path / f"big{extension}", {"part.xml": b"<a>" + b" " * 20 * MB})
    if declared == "tiny":
        _declare_every_part_tiny(path)

    with pytest.raises(DocumentLimitError, match="save a new copy, or export it"):
        open_document(str(path), want_images=False)


def test_pictures_count_towards_the_whole_and_not_the_xml(tmp_path, monkeypatch):
    drawing = b"BM" + b"\x00" * 20 * MB
    path = _package(tmp_path / "deck.pptx", {"a.xml": b"<a/>", "media/1.bmp": drawing})
    with office_package.office_package(str(path)):
        pass

    monkeypatch.setattr(office_package, "MAX_UNPACKED_BYTES", 19 * MB)
    with pytest.raises(DocumentLimitError, match="Split it into smaller files"):
        with office_package.office_package(str(path)):
            pytest.fail("opened")


def test_a_file_that_is_no_office_file_gets_a_message_for_its_user(tmp_path):
    path = tmp_path / "notes.docx"
    path.write_bytes(b"plain text under the wrong name")

    with pytest.raises(documents_task.UnsupportedDocumentError, match="It is damaged"):
        open_document(str(path), want_images=False)


def test_a_damaged_part_the_readers_do_not_open_is_passed_over(tmp_path):
    path = tmp_path / "report.docx"
    document = docx.Document()
    document.add_paragraph("Ship on Friday.")
    document.save(path)
    with zipfile.ZipFile(path, "a", zipfile.ZIP_STORED) as package:
        package.writestr("extra/thumbnail.bin", b"a part no reader opens")
    path.write_bytes(path.read_bytes().replace(b"no reader opens", b"no reader 0pens"))

    source = open_document(str(path), want_images=False)

    assert [page.text for page in source.pages()] == ["Ship on Friday."]


_STYLES = """
    <w:style w:styleId="Untyped"><w:name w:val="heading 1"/></w:style>
    <w:style w:type="paragraph" w:styleId="Unnamed"/>
    <w:style w:type="paragraph" w:styleId="Twice"><w:name w:val="heading 2"/></w:style>
    <w:style w:type="paragraph" w:styleId="Twice"><w:name w:val="Quote"/></w:style>
    <w:style w:type="character" w:styleId="Mixed"><w:name w:val="Strong"/></w:style>
    <w:style w:type="paragraph" w:styleId="Mixed"><w:name w:val="heading 1"/></w:style>
"""


@pytest.mark.parametrize(
    ("default", "sections"),
    [
        (
            None,
            [
                ("Chapter", "Plain\n\nUntyped\n\nUnnamed"),
                ("Twice", "Mixed\n\nMissing"),
            ],
        ),
        (
            "heading 1",
            [
                ("Chapter", ""),
                ("Plain", ""),
                ("Untyped", "Unnamed"),
                ("Twice", ""),
                ("Mixed", ""),
                ("Missing", ""),
            ],
        ),
    ],
)
def test_word_styles_are_read_as_python_docx_reads_them(
    tmp_path, monkeypatch, default, sections
):
    """``sections`` is what ``paragraph.style.name`` makes of the document.

    Each paragraph is named for its style. python-docx searches every style
    again for every paragraph, so here they are read once.
    """
    document = docx.Document()
    styles = document.styles.element
    for style in styles.style_lst:
        style.attrib.pop(qn("w:default"), None)
    for style in list(parse_xml(f"<w:styles {nsdecls('w')}>{_STYLES}</w:styles>")):
        styles.append(style)
    if default:
        last = f'<w:style {nsdecls("w")} w:type="paragraph" w:default="1">'
        styles.append(parse_xml(f'{last}<w:name w:val="{default}"/></w:style>'))
    document.add_heading("Chapter", level=1)
    for name in ("Plain", "Untyped", "Unnamed", "Twice", "Mixed", "Missing"):
        paragraph = document.add_paragraph(name)
        if name != "Plain":
            paragraph._p.style = name
    document.save(tmp_path / "report.docx")
    monkeypatch.setattr(CT_Styles, "default_for", lambda *_: pytest.fail("searched"))

    source = open_document(str(tmp_path / "report.docx"), want_images=False)

    assert [(page.title, page.text) for page in source.pages()] == sections


# --- Time and memory --------------------------------------------------------------


def test_reading_stops_at_its_time_limit(monkeypatch):
    monkeypatch.setattr(limits, "READING_SECONDS", 0.05)

    with pytest.raises(DocumentLimitError, match="takes too long to read"):
        with DocumentLimits().reading():
            time.sleep(10)


def test_reading_stops_at_its_memory_limit(monkeypatch):
    monkeypatch.setattr(limits, "READING_BYTES", 64 * MB)

    with pytest.raises(DocumentLimitError, match="too much memory"):
        with DocumentLimits().reading():
            bytearray(256 * MB)
    assert len(bytearray(256 * MB)) == 256 * MB


def test_a_failed_allocation_in_lxml_gets_the_memory_message():
    """lxml calls it a syntax error, which a broken file raises as well."""
    out_of_memory = etree.XMLSyntaxError(
        "unknown error", etree.ErrorTypes.ERR_NO_MEMORY, 0, 0
    )
    with pytest.raises(DocumentLimitError, match="too much memory"):
        with DocumentLimits().reading():
            raise out_of_memory

    with pytest.raises(etree.XMLSyntaxError, match="mismatch"):
        with DocumentLimits().reading():
            etree.fromstring("<a><b></a>")


def test_a_limit_within_another_leaves_the_outer_one_its_time():
    class Inner(Exception):
        pass

    class Outer(Exception):
        pass

    with pytest.raises(Outer):
        with stopped_after(0.3, Outer()):
            with pytest.raises(Inner):
                with stopped_after(0.05, Inner()):
                    time.sleep(10)
            with stopped_after(10, Inner()):
                time.sleep(10)
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0


def test_a_limit_reached_as_its_block_ends_leaves_no_timer():
    """The signal is delivered as the block's ``__exit__`` begins."""

    class Late(Exception):
        pass

    def deliver(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "__exit__":
            sys.setprofile(None)
            signal.getsignal(signal.SIGALRM)(signal.SIGALRM, frame)

    handler = signal.getsignal(signal.SIGALRM)
    try:
        with contextlib.suppress(Late), stopped_after(60, Late()):
            sys.setprofile(deliver)
        after = signal.getitimer(signal.ITIMER_REAL)[0]
        assert (after, signal.getsignal(signal.SIGALRM)) == (0, handler)
    finally:
        sys.setprofile(None)
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, handler)


@pytest.fixture
def slow_first_page(tmp_path, monkeypatch) -> str:
    """A PDF with a table on each of two pages, the first never laid out."""
    path = tmp_path / "tables.pdf"
    canvas = _pdf_canvas(path)
    for words in ("Figures", "Total"):
        canvas.drawString(60, 705, words)
        canvas.grid([50, 200, 350], [700, 720, 740])
        canvas.showPage()
    canvas.save()

    lay_out = PDFPageInterpreter.process_page

    def never_the_first(self, page):
        if self.device.pageno == 1:
            time.sleep(30)
        lay_out(self, page)

    monkeypatch.setattr(PDFPageInterpreter, "process_page", never_the_first)
    return str(path)


def test_a_page_whose_tables_take_too_long_keeps_its_text(slow_first_page, monkeypatch):
    monkeypatch.setattr(pdf, "TABLE_SECONDS", 0.5)

    with DocumentLimits().reading():
        pages = list(open_document(slow_first_page, want_images=True).pages())

    assert [page.tables_left_out for page in pages] == [True, False]
    assert pages[0].text == "Figures"
    assert "| Total |" in pages[1].text
    assert all(page.images for page in pages)


def test_the_time_for_reading_can_end_while_tables_are_found(
    slow_first_page, monkeypatch
):
    monkeypatch.setattr(limits, "READING_SECONDS", 0.5)

    with pytest.raises(DocumentLimitError, match="takes too long to read"):
        with DocumentLimits().reading():
            list(open_document(slow_first_page, want_images=False).pages())


def test_work_is_counted_across_the_document_even_when_it_fails(monkeypatch):
    monkeypatch.setattr(limits, "DOCUMENT_SECONDS", 0.05)
    spent = DocumentLimits()
    with pytest.raises(ValueError), spent.working():
        time.sleep(0.06)
        raise ValueError("an unreadable picture")

    with pytest.raises(DocumentLimitError), spent.working():
        pytest.fail("worked past the limit")


def test_a_native_call_that_does_not_return_ends_the_process():
    """With the signal blocked the interpreter never sees it, as in native code."""
    script = """
        import signal, time
        from backend.processing.documents import DocumentLimits, limits
        limits.READING_SECONDS = limits.HARD_STOP_GRACE_SECONDS = 0.1
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        with DocumentLimits().reading():
            time.sleep(30)
    """
    started = time.monotonic()
    ended = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)], capture_output=True, timeout=60
    )

    assert ended.returncode == 1
    assert b"Timeout" in ended.stderr
    assert time.monotonic() - started < 25


# --- The task ---------------------------------------------------------------------


class _Embedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.before_each: Callable[[], object] = lambda: None

    def embed(self, texts):
        self.before_each()
        self.calls.append(list(texts))
        return [[0.0]] * len(texts)


@pytest.fixture
def embedder(monkeypatch) -> _Embedder:
    service = _Embedder()
    monkeypatch.setattr(text_embedding, "get_text_embedding_service", lambda: service)
    return service


@pytest.fixture
def engine(tmp_path, monkeypatch, embedder):
    """One Markdown file waiting to be parsed, on SQLite."""
    engine = create_engine(f"sqlite:///{tmp_path / 'documents.sqlite'}")
    with engine.begin() as connection:
        for schema in (DOCUMENTS_SCHEMA, DOCUMENT_PAGES_SCHEMA, CONTEXT_CHUNKS_SCHEMA):
            connection.execute(text(schema))
    path = tmp_path / "agenda.md"
    path.write_text("# Agenda\n\nShip the release on Friday.\n", encoding="utf-8")
    with Session(engine) as session:
        session.add(
            Document(
                id=1,
                recording_id=10,
                title="agenda.md",
                file_path=str(path),
                file_type="text/markdown",
                status=DocumentStatus.PENDING,
                parse_mode=DocumentParseMode.STRUCTURAL,
            )
        )
        session.commit()
    monkeypatch.setattr(documents_task, "confined_document_path", lambda stored: stored)
    monkeypatch.setattr(documents_task, "_flag_notes_stale", lambda *_: None)
    yield engine
    engine.dispose()


def _parse(engine, *, again: bool = False) -> None:
    task = documents_task.process_document_task
    task._session = Session(engine)
    try:
        task.run(1, force_reparse=again)
    finally:
        task._session.close()
        task._session = None


def _rebuild_index(engine) -> None:
    task = document_rebuild.rebuild_recording_index_task
    task._session = Session(engine)
    try:
        task.run(10)
    finally:
        task._session.close()
        task._session = None


def _set_status(engine, status: str) -> None:
    with engine.begin() as connection:
        connection.execute(text("UPDATE documents SET status = :s"), {"s": status})


def _state(engine) -> tuple:
    with engine.connect() as connection:
        query = "SELECT status, error_message, parse_stage FROM documents"
        return tuple(connection.execute(text(query)).one())


def _rows(engine, query: str) -> list[tuple]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(text(query))]


def _outcome(engine) -> tuple:
    (row,) = _rows(engine, "SELECT status, parse_warning FROM documents")
    return row


def _scan(monkeypatch, page_count: int, *, stuck_on: int | None = None) -> None:
    """Make the document one of ``page_count`` scanned pages."""

    def pages():
        for number in range(1, page_count + 1):
            if number == stuck_on:
                time.sleep(30)
            image = VisionImage(data=b"scan", media_type="image/png")
            yield PageSource(page_number=number, text=f"text {number}", images=[image])

    source = DocumentSource(page_count=page_count, pages=pages)
    monkeypatch.setattr(documents_task, "open_document", lambda *_, **__: source)


def test_a_parse_with_no_page_read_fails_and_parses_when_tried_again(engine):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(limits, "DOCUMENT_SECONDS", 0)
        _parse(engine)
    assert _state(engine) == ("ERROR", limits.TOO_SLOW, None)

    _set_status(engine, "PENDING")
    _parse(engine, again=True)
    assert _state(engine) == ("READY", None, None)


def test_an_older_message_reads_the_whole_file_again(engine, embedder):
    """A Parse again leaves the document waiting, and any message may take it."""
    _parse(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE document_pages SET content = 'Old text'"))
    _set_status(engine, "PENDING")

    _parse(engine, again=False)

    ((page,),) = _rows(engine, "SELECT content FROM document_pages")
    ((chunk,),) = _rows(engine, "SELECT content FROM context_chunks")
    assert "Ship the release" in page and "Ship the release" in chunk


def test_a_document_that_fails_leaves_nothing_in_search(
    engine, embedder, monkeypatch, stub_celery_dispatch
):
    """The first page is indexed and stored when the second one fails."""
    monkeypatch.setattr(documents_task, "KEEP_ALIVE_SECONDS", 0)
    _scan(monkeypatch, 2)
    indexed: list = []

    def fail_on_the_second_page():
        indexed.extend(_rows(engine, "SELECT count(*) FROM context_chunks"))
        if len(indexed) == 2:
            raise RuntimeError("no text model")

    embedder.before_each = fail_on_the_second_page
    _parse(engine)

    assert indexed == [(0,), (1,)]
    assert _state(engine)[0] == "ERROR"
    assert _rows(engine, "SELECT count(*) FROM context_chunks") == [(0,)]

    embedder.before_each = lambda: None
    _rebuild_index(engine)
    assert _rows(engine, "SELECT count(*) FROM document_pages") == [(2,)]
    assert _rows(engine, "SELECT count(*) FROM context_chunks") == [(0,)]


def test_a_document_that_fails_is_locked_before_its_chunks(engine):
    """The order in which deleting it locks them, or the two could deadlock."""
    written: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def note(_connection, _cursor, statement, *_):
        if statement.startswith(("UPDATE documents", "DELETE FROM context_chunks")):
            written.append(statement.split()[0])

    with Session(engine) as session:
        document = session.get(Document, 1)
        documents_task._fail(session, document, "Could not be read.")

    assert written == ["UPDATE", "DELETE"]
    assert _state(engine)[0] == "ERROR"


def test_a_document_that_was_read_stays_read_if_the_notes_cannot_be_marked(
    engine, embedder, monkeypatch
):
    def fail(*_):
        raise OperationalError("UPDATE transcripts", {}, Exception("lock timeout"))

    monkeypatch.setattr(documents_task, "_flag_notes_stale", fail)
    _parse(engine)

    assert _state(engine) == ("READY", None, None)
    assert _rows(engine, "SELECT count(*) FROM context_chunks") == [(1,)]


def test_a_long_wait_for_the_model_does_not_look_stalled(engine, monkeypatch):
    monkeypatch.setattr(documents_task, "KEEP_ALIVE_SECONDS", 0.05)
    monkeypatch.setattr(
        documents_task, "_resolve_vision", lambda *_: (object(), True, None)
    )
    written_meanwhile: list[bool] = []

    def slow_model(*_, **__):
        query = "SELECT updated_at FROM documents"
        before, give_up_at = _rows(engine, query), time.monotonic() + 5
        while _rows(engine, query) == before and time.monotonic() < give_up_at:
            time.sleep(0.01)
        written_meanwhile.append(_rows(engine, query) != before)
        return PageTranscription(text="A chart of sales.")

    monkeypatch.setattr(documents_task, "transcribe_page", slow_model)
    _scan(monkeypatch, 1)

    _parse(engine)

    assert written_meanwhile == [True]


def test_only_a_page_that_keeps_its_own_text_misses_its_tables(engine, monkeypatch):
    """The model's text, tables included, takes the place of page 1."""
    image = VisionImage(data=b"page", media_type="image/png")
    pages = [
        PageSource(number, text="Total 12", images=[image], tables_left_out=True)
        for number in (1, 2)
    ]
    source = DocumentSource(page_count=2, pages=lambda: iter(pages))
    monkeypatch.setattr(documents_task, "is_rendered_page_format", lambda _: True)
    monkeypatch.setattr(documents_task, "open_document", lambda *_, **__: source)
    monkeypatch.setattr(
        documents_task, "_resolve_vision", lambda *_: (object(), True, None)
    )
    monkeypatch.setattr(
        documents_task, "_transcribe_batch", lambda *_, **__: {1: "| Total | 12 |"}
    )

    _parse(engine)

    assert "left out the tables on 1 page," in _outcome(engine)[1]


def test_pages_read_before_a_limit_are_kept_and_indexed(engine, embedder, monkeypatch):
    monkeypatch.setattr(limits, "READING_SECONDS", 0.5)
    _scan(monkeypatch, 40, stuck_on=11)

    _parse(engine)

    assert _outcome(engine) == (
        "READY",
        "Nojoin read only 10 of 40 pages, because the rest would take too long. "
        "Split the file into smaller ones, or export the part you need to PDF, to "
        "have the rest read.",
    )
    assert _rows(engine, "SELECT count(*) FROM document_pages") == [(10,)]
    assert len(embedder.calls) == 10


def test_ocr_out_of_time_keeps_what_the_model_described(engine, monkeypatch):
    """Page 1 falls back to OCR after the model has described page 2."""
    limits_used: list[DocumentLimits] = []
    start = DocumentLimits.__init__

    def describe_page_2(*_, **__):
        # The model's own time is not counted, so spend the document's here.
        with limits_used[0].working():
            time.sleep(0.5)
        return {2: "A chart of sales."}

    monkeypatch.setattr(
        DocumentLimits, "__init__", lambda self: limits_used.append(self) or start(self)
    )
    monkeypatch.setattr(limits, "DOCUMENT_SECONDS", 0.4)
    monkeypatch.setattr(ocr, "ocr_is_available", lambda: True)
    monkeypatch.setattr(
        documents_task, "_resolve_vision", lambda *_: (object(), True, None)
    )
    monkeypatch.setattr(documents_task, "_transcribe_batch", describe_page_2)
    _scan(monkeypatch, 2)

    _parse(engine)

    pages = "SELECT parse_mode, content FROM document_pages ORDER BY page_number"
    assert _rows(engine, pages) == [
        ("STRUCTURAL", "text 1"),
        ("VISUAL", "text 2\n\nA chart of sales."),
    ]
    assert _outcome(engine) == (
        "READY",
        "Local OCR ran out of time before 1 page, kept with only the text Nojoin "
        "could read without it.",
    )


def test_a_file_that_takes_too_long_to_index_is_indexed_in_part(
    engine, embedder, monkeypatch
):
    monkeypatch.setattr(limits, "INDEXING_SECONDS", 0.5)
    monkeypatch.setattr(documents_task, "chunk_page_content", lambda _: ["a", "b", "c"])
    embedder.before_each = lambda: time.sleep(0.3)

    _parse(engine)

    status, warning = _outcome(engine)
    assert status == "READY"
    assert warning.startswith("Search finds only part of this file")
    assert _rows(engine, "SELECT content FROM context_chunks") == [("a",), ("b",)]


def test_a_long_indexing_run_does_not_look_stalled(engine, embedder, monkeypatch):
    monkeypatch.setattr(documents_task, "KEEP_ALIVE_SECONDS", 0)
    monkeypatch.setattr(documents_task, "chunk_page_content", lambda _: ["a", "b"])
    last_writes: list = []
    embedder.before_each = lambda: last_writes.extend(
        _rows(engine, "SELECT updated_at FROM documents")
    )

    _parse(engine)

    first, second = last_writes
    assert first < second


@pytest.mark.parametrize(
    ("status", "messages", "after"),
    [("PROCESSING", 0, ("PROCESSING", None)), ("READY", 1, ("PENDING", "Queued"))],
)
def test_the_index_rebuild_queues_a_parse_as_the_api_does(
    engine, stub_celery_dispatch, status, messages, after
):
    """The parse takes only a document that waits for it, and one being read is
    indexed by its own parse."""
    _set_status(engine, status)
    _rebuild_index(engine)

    parses = [name for name, *_ in stub_celery_dispatch if "document" in name]
    assert len(parses) == messages
    assert _rows(engine, "SELECT status, parse_stage FROM documents") == [after]


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        ("PROCESSING", WorkerLostError("exitcode 1"), ("ERROR", WORKER_LOST, None)),
        ("READY", WorkerLostError("exitcode 1"), ("READY", None, "Reading pages")),
        ("PROCESSING", SoftTimeLimitExceeded(), ("PROCESSING", None, "Reading pages")),
    ],
)
def test_a_document_whose_worker_ended_is_marked_failed(
    engine, monkeypatch, status, error, expected
):
    monkeypatch.setattr(lost_parses, "sync_engine", engine)
    _parse(engine)
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE documents SET status = :s, parse_stage = 'Reading pages'"),
            {"s": status},
        )

    task_failure.send(
        sender=documents_task.process_document_task,
        exception=error,
        args=[1],
        kwargs={},
    )

    assert _state(engine) == expected
    left_in_search = 0 if expected[0] == "ERROR" else 1
    assert _rows(engine, "SELECT count(*) FROM context_chunks") == [(left_in_search,)]


def test_a_long_page_is_embedded_one_chunk_at_a_time(embedder, monkeypatch):
    monkeypatch.setattr(documents_task, "chunk_page_content", lambda _: ["a", "b"])
    added: list = []

    class _Recorder:
        add = staticmethod(added.append)

    page = DocumentPage(document_id=1, page_number=1, parse_mode=PageParseMode.OCR)
    stored = documents_task._index_page(_Recorder(), Document(id=1, title="t"), page)

    assert stored == len(added) == 2
    assert embedder.calls == [["a"], ["b"]]
