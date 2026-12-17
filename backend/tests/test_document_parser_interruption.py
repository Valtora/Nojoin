"""Celery stopping a document parse must get out of the parsers, OCR and the
vision calls (#1308).

Each of their handlers gives up one table, picture, title or image so that the
rest of the document is still read. A time limit that landed in one was taken
for a file that could not be read, and the parse went on.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from billiard.exceptions import Terminated
from celery.exceptions import SoftTimeLimitExceeded

from backend.processing.documents import ocr, office, pdf
from backend.processing.documents.types import PageSource
from backend.processing.documents.vision import transcribe_page
from backend.utils.vision import VisionImage

STOPS = pytest.mark.parametrize("stop", [SoftTimeLimitExceeded, Terminated])
PICTURE = VisionImage(data=b"picture", media_type="image/png")


def _raising(error: Exception):
    def fail(*args, **kwargs):
        raise error

    return fail


class _Stopped:
    """An object whose attribute ``name`` raises ``error`` when read."""

    def __init__(self, name: str, error: Exception, **attributes) -> None:
        self.__dict__.update(attributes)
        self._name = name
        self._error = error

    def __getattr__(self, name: str):
        if name == self._name:
            raise self._error
        raise AttributeError(name)


def _chart_title(stop: Exception):
    series = SimpleNamespace(name="Sales", values=[1])
    plot = SimpleNamespace(categories=["Q1"])
    return office._chart_to_markdown(
        _Stopped("has_title", stop, plots=[plot], series=[series])
    )


OFFICE_STEPS = {
    "chart data": lambda stop: office._chart_to_markdown(_Stopped("plots", stop)),
    "chart title": _chart_title,
    "slide picture": lambda stop: office._picture_image(_Stopped("image", stop)),
    "shape order": lambda stop: list(office._iter_shapes([_Stopped("top", stop)])),
    "speaker notes": lambda stop: office._slide_notes(
        _Stopped("has_notes_slide", stop)
    ),
    "slide title": lambda stop: office._slide_title(_Stopped("shapes", stop)),
    "Word pictures": lambda stop: office._docx_images(
        _Stopped("part", stop), want_images=True
    ),
}


@STOPS
@pytest.mark.parametrize("step", OFFICE_STEPS)
def test_a_stop_while_an_office_file_is_read_is_raised(step, stop):
    with pytest.raises(stop):
        OFFICE_STEPS[step](stop())


@STOPS
def test_a_stop_while_pdfplumber_opens_a_file_closes_it(monkeypatch, stop):
    import pdfplumber

    closed: list[bool] = []
    document = _Stopped("pages", stop(), close=lambda: closed.append(True))
    monkeypatch.setattr(pdfplumber, "open", lambda path: document)

    with pytest.raises(stop):
        pdf._TableReader("minutes.pdf", page_count=1)

    assert closed == [True]


@STOPS
@pytest.mark.parametrize("step", ["finding the tables", "reading one table"])
def test_a_stop_while_a_pages_tables_are_read_is_raised(monkeypatch, step, stop):
    import pdfplumber

    closed: list[bool] = []
    error = stop()
    table = SimpleNamespace(extract=_raising(error))
    page = SimpleNamespace(
        find_tables=_raising(error)
        if step == "finding the tables"
        else lambda: [table],
        close=lambda: closed.append(True),
    )
    document = SimpleNamespace(pages=[page], close=lambda: None)
    monkeypatch.setattr(pdfplumber, "open", lambda path: document)

    with pytest.raises(stop):
        pdf._TableReader("minutes.pdf", page_count=1).tables(0)

    assert closed == [True]


@STOPS
def test_a_stop_in_ocr_reads_no_further_image(monkeypatch, stop):
    read: list[VisionImage] = []

    def read_one(image: VisionImage) -> str:
        read.append(image)
        raise stop()

    monkeypatch.setattr(ocr, "ocr_is_available", lambda: True)
    monkeypatch.setattr(ocr, "_ocr_one", read_one)

    with pytest.raises(stop):
        ocr.ocr_images([PICTURE, PICTURE])

    assert len(read) == 1


@STOPS
def test_a_stop_in_a_vision_call_is_not_a_failed_picture(stop):
    backend = SimpleNamespace(generate_text_from_images=_raising(stop()))

    with pytest.raises(stop):
        transcribe_page(
            backend,
            PageSource(page_number=1, text="", images=[_png()]),
            is_rendered_page=True,
        )


def _png() -> VisionImage:
    """A picture Pillow can open, since the vision pass leaves out any other."""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(buffer, format="PNG")
    return VisionImage(data=buffer.getvalue(), media_type="image/png")
