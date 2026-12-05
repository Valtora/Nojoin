"""A NUL in a document's text no longer fails the document (#1142).

Postgres cannot store U+0000 in a text column, so one NUL anywhere in a page
failed the whole document. The orchestrator drops it from every parser's text,
and from what the vision model or OCR wrote, at the one place a page is built
(``_PageWriter.flush``). These run the real orchestrator on SQLite, which does
store a NUL, so they check what is stored. test_nul_text_stored_postgres.py
parses a file on Postgres itself.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlmodel import Session, create_engine, select

import backend.worker.tasks.documents as documents_task
from backend.models.document import Document, DocumentStatus
from backend.models.document_page import DocumentPage, PageParseMode
from backend.processing.documents.types import DocumentSource, PageSource
from backend.tests.sqlite_schemas import DOCUMENT_PAGES_SCHEMA, DOCUMENTS_SCHEMA
from backend.utils.vision import VisionImage

Parse = Callable[..., tuple[Document, list[DocumentPage]]]


def _png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), (40, 120, 200)).save(buffer, format="PNG")
    return buffer.getvalue()


class _VisionModel:
    """Answers every vision call with ``answer`` and keeps the prompts."""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.prompts: list[str] = []

    def generate_text_from_images(self, prompt, images, timeout=120, max_tokens=8192):
        self.prompts.append(prompt)
        return self.answer


@pytest.fixture
def parse(monkeypatch: pytest.MonkeyPatch) -> Iterator[Parse]:
    """``parse(path, backend=None, ocr=None)`` runs the orchestrator on SQLite.

    With no backend the parse is structural; ``ocr`` is what local OCR reads.
    """
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        for schema in (DOCUMENTS_SCHEMA, DOCUMENT_PAGES_SCHEMA):
            connection.execute(text(schema))
    session = Session(engine)
    monkeypatch.setattr(documents_task, "_index_page", lambda *_args: 0)
    monkeypatch.setattr(documents_task, "_flag_notes_stale", lambda *_args: None)
    monkeypatch.setattr(documents_task, "ocr_is_available", lambda: True)

    def run(path: Path, backend=None, ocr: str | None = None):
        monkeypatch.setattr(
            documents_task,
            "_resolve_vision",
            lambda *_args: (backend, backend is not None, None),
        )
        monkeypatch.setattr(documents_task, "ocr_images", lambda _images: ocr)
        document = Document(
            id=1,
            recording_id=10,
            title=path.name,
            file_path=str(path),
            file_type="application/octet-stream",
            status=DocumentStatus.PROCESSING,
        )
        session.add(document)
        session.commit()
        documents_task._parse_document(session, document, str(path))
        pages = session.exec(
            select(DocumentPage).order_by(DocumentPage.page_number)
        ).all()
        return document, list(pages)

    yield run
    session.close()


def test_a_text_file_holding_a_nul_byte_parses(parse: Parse, tmp_path: Path) -> None:
    path = tmp_path / "agenda.txt"
    path.write_bytes(b"Agenda\x00 for Friday\n\x00Budget review\x00")

    document, pages = parse(path)

    assert document.status == DocumentStatus.READY
    assert [page.content for page in pages] == ["Agenda for Friday\nBudget review"]


def test_a_csv_holding_a_nul_byte_parses(parse: Parse, tmp_path: Path) -> None:
    path = tmp_path / "owners.csv"
    path.write_bytes(b"Item,Owner\nBudget\x00,Alice Example\nLaunch,Bob\x00 Sample\n")

    document, pages = parse(path)

    assert document.status == DocumentStatus.READY
    assert "\x00" not in pages[0].content
    assert "| Budget | Alice Example |" in pages[0].content
    assert "| Launch | Bob Sample |" in pages[0].content


def test_a_utf16_text_file_keeps_its_words(parse: Parse, tmp_path: Path) -> None:
    """Read as UTF-8, every other byte of UTF-16 is a NUL. Dropping them,
    rather than marking each with U+FFFD, leaves the words searchable."""
    path = tmp_path / "plan.txt"
    path.write_bytes("Quarterly plan".encode("utf-16"))

    document, pages = parse(path)

    assert document.status == DocumentStatus.READY
    assert "Quarterly plan" in pages[0].content


@pytest.mark.parametrize(
    ("file_name", "stored"),
    [
        # A slide's picture is described beside the slide's own text.
        ("deck.pptx", "Revenue grew\n\nChart of revenue"),
        # A rendered page's transcription replaces its text layer.
        ("report.pdf", "Chart of revenue"),
    ],
)
def test_any_parser_text_and_the_model_answer_are_stored_without_nul(
    parse: Parse,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    file_name: str,
    stored: str,
) -> None:
    """The text a PDF, Word or PowerPoint parser gives, its page title, and the
    vision model's answer, as one source standing in for every parser."""
    path = tmp_path / file_name
    path.write_bytes(b"")

    def pages() -> Iterator[PageSource]:
        yield PageSource(
            page_number=1,
            title="Slide\x00 one",
            text="Revenue\x00 grew",
            images=[VisionImage(data=_png(), media_type="image/png")],
        )

    monkeypatch.setattr(
        documents_task,
        "open_document",
        lambda *_args, **_kwargs: DocumentSource(page_count=1, pages=pages),
    )
    model = _VisionModel("Chart\x00 of revenue")

    document, stored_pages = parse(path, backend=model)

    assert document.status == DocumentStatus.READY
    assert [(page.title, page.content) for page in stored_pages] == [
        ("Slide one", stored)
    ]
    assert stored_pages[0].parse_mode == PageParseMode.VISUAL
    # The prompt quotes the text layer or the title, as the page will hold it.
    assert len(model.prompts) == 1
    assert "\x00" not in model.prompts[0]


def test_text_read_by_ocr_is_stored_without_nul(parse: Parse, tmp_path: Path) -> None:
    path = tmp_path / "whiteboard.png"
    path.write_bytes(_png())

    document, pages = parse(path, ocr="Whiteboard\x00 notes")

    assert document.status == DocumentStatus.READY
    assert [(page.content, page.parse_mode) for page in pages] == [
        ("Whiteboard notes", PageParseMode.OCR)
    ]
