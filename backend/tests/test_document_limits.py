"""What one document may make the server do, and how a parse ends past it.

The limits are lowered here, so every file made is small.
"""

from __future__ import annotations

import struct
import subprocess
import sys
import textwrap
import time
import zipfile
from pathlib import Path

import docx
import pytest
from billiard.exceptions import WorkerLostError
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import task_failure
from docx.oxml.styles import CT_Styles
from sqlalchemy import create_engine, text
from sqlmodel import Session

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
    office_package,
    open_document,
)
from backend.processing.documents.office_package import check_office_package
from backend.tests.sqlite_schemas import DOCUMENT_PAGES_SCHEMA, DOCUMENTS_SCHEMA
from backend.tests.test_reprocess import CONTEXT_CHUNKS_SCHEMA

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
    check_office_package(str(path))

    monkeypatch.setattr(office_package, "MAX_UNPACKED_BYTES", 19 * MB)
    with pytest.raises(DocumentLimitError, match="Split it into smaller files"):
        check_office_package(str(path))


def test_a_file_that_is_no_office_file_gets_a_message_for_its_user(tmp_path):
    path = tmp_path / "notes.docx"
    path.write_bytes(b"plain text under the wrong name")

    with pytest.raises(documents_task.UnsupportedDocumentError, match="It is damaged"):
        open_document(str(path), want_images=False)


def test_the_word_reader_reads_the_styles_once(tmp_path, monkeypatch):
    """``paragraph.style`` searches them all again for every paragraph."""
    document = docx.Document()
    for number in range(50):
        document.add_paragraph(f"Paragraph {number}")
    document.add_heading("Budget", level=1)
    document.save(tmp_path / "report.docx")
    searches = []
    search = CT_Styles.default_for
    monkeypatch.setattr(
        CT_Styles, "default_for", lambda *args: searches.append(args) or search(*args)
    )

    source = open_document(str(tmp_path / "report.docx"), want_images=False)

    assert [page.title for page in source.pages()] == [None, "Budget"]
    assert len(searches) <= 1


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

    def embed(self, texts):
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


def _state(engine) -> tuple:
    with engine.connect() as connection:
        query = "SELECT status, error_message, parse_stage FROM documents"
        return tuple(connection.execute(text(query)).one())


def test_a_parse_past_a_limit_fails_and_parses_when_tried_again(engine):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(limits, "DOCUMENT_SECONDS", 0)
        _parse(engine)
    assert _state(engine) == ("ERROR", limits.TOO_SLOW, None)

    _parse(engine, again=True)
    assert _state(engine) == ("READY", None, None)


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


def test_a_long_page_is_embedded_one_chunk_at_a_time(embedder, monkeypatch):
    monkeypatch.setattr(documents_task, "chunk_page_content", lambda _: ["a", "b"])
    added: list = []

    class _Recorder:
        add = staticmethod(added.append)

    page = DocumentPage(document_id=1, page_number=1, parse_mode=PageParseMode.OCR)
    stored = documents_task._index_page(_Recorder(), Document(id=1, title="t"), page)

    assert stored == len(added) == 2
    assert embedder.calls == [["a"], ["b"]]
