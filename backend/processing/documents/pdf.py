"""PDF parsing: text and page images via pypdfium2, ruled tables via pdfplumber.

pypdfium2 wraps PDFium, the PDF engine in Chrome. It reads the text layer in the
order the file draws it, which for any ordinary generator is column by column,
and renders pages for the vision tier. pdfplumber, on pdfminer.six, finds tables
from their ruling lines. Tables are best-effort: a file pdfplumber cannot read
still yields PDFium's text and images.
"""

from __future__ import annotations

import contextlib
import io
import logging
from typing import Any, Iterator, List, Optional

from celery.exceptions import SoftTimeLimitExceeded

from backend.processing.engines.errors import is_task_interruption
from backend.utils.vision import VisionImage

from .limits import stopped_after
from .markdown_tables import rows_to_markdown_table
from .types import DocumentSource, PageSource
from .vision_input import MAX_EDGE_PX

logger = logging.getLogger(__name__)

# Long-edge target for a rendered page, in pixels. Vision models downscale
# anything larger, so rendering beyond this spends encode time and tokens to
# produce an image the model will shrink anyway. 1600 keeps 8pt body text
# legible on A4 without crossing that line.
RENDER_MAX_EDGE_PX = 1600

# Floor on the zoom factor. It only binds on pages whose long edge exceeds about
# 15 inches (A3 and larger), where 1600 px would leave small print illegible, so
# those render somewhat larger, up to the ceiling below.
RENDER_MIN_ZOOM = 1.5

# Hard ceiling on a rendered page's long edge, whatever the floor asks for. A
# page can be 200 inches square, and a floor-only zoom rendered that as a
# 21,600 px bitmap (1.4 GB) that ended in an out-of-memory kill. The ceiling is
# the largest long edge any supported provider uses (vision_input.MAX_EDGE_PX).
# At most 2576 x 2576, the bitmap stays under 27 MB.
RENDER_CEILING_PX = MAX_EDGE_PX

# Longest pdfplumber may look for tables on one page. It compares every ruling
# line with every other, in Python: a ruled page of 2,000 cells takes about a
# second and one of 10,000 about eight. Eight pages are read at a time, so this
# also keeps a run of such pages well inside limits.READING_SECONDS.
TABLE_SECONDS = 20

# Pillow's level 3 encodes a rendered page faster than its default 6 and, on
# text pages, into a smaller file.
PNG_COMPRESS_LEVEL = 3


def render_zoom(width: float, height: float) -> float:
    """The scale for a page of this size in points, within the ceiling."""
    longest = max(width, height) or 1
    zoom = max(RENDER_MIN_ZOOM, RENDER_MAX_EDGE_PX / longest)
    return min(zoom, RENDER_CEILING_PX / longest)


def _render_page(page: Any) -> VisionImage:
    """Rasterise one page to PNG at a size worth sending to a vision model."""
    width, height = page.get_size()
    bitmap = page.render(scale=render_zoom(width, height))
    try:
        buffer = io.BytesIO()
        bitmap.to_pil().save(buffer, format="PNG", compress_level=PNG_COMPRESS_LEVEL)
    finally:
        bitmap.close()
    return VisionImage(data=buffer.getvalue(), media_type="image/png")


def _page_text(page: Any) -> str:
    textpage = page.get_textpage()
    try:
        text = textpage.get_text_bounded()
    finally:
        textpage.close()
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _has_paths(page: Any) -> bool:
    """Whether the page draws any vector path, form XObjects included.

    A ruled table is made of paths, so a page without one has no table for
    pdfplumber to find, and skipping it halves table time on prose pages.
    """
    import pypdfium2.raw as pdfium_c

    return any(True for _ in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_PATH]))


class _TablesTooSlow(SoftTimeLimitExceeded):
    """Table finding ran out of time on one page.

    Celery's time limit exception, as ``DocumentLimitError`` is, so that no
    handler on the way out takes it for one unreadable table.
    """


@contextlib.contextmanager
def _time_limits_unwrapped() -> Iterator[None]:
    """Raise a time limit itself, which pdfplumber wraps like any other error."""
    from pdfplumber.utils.exceptions import PdfminerException

    try:
        yield
    except PdfminerException as exc:
        if exc.args and is_task_interruption(exc.args[0]):
            raise exc.args[0] from exc
        raise


class _TableReader:
    """pdfplumber over the same file, or nothing when it cannot read it."""

    def __init__(self, path: str, page_count: int) -> None:
        self._pdf: Any = None
        self._pages: List[Any] = []
        try:
            import pdfplumber

            with _time_limits_unwrapped():
                self._pdf = pdfplumber.open(path)
                self._pages = list(self._pdf.pages)
        except Exception as e:  # noqa: BLE001 -- boundary: tables are best-effort, text and images still come from PDFium
            self.close()
            if is_task_interruption(e):
                raise
            logger.warning("Table detection unavailable for %s: %s", path, e)
            return
        if len(self._pages) != page_count:
            logger.warning(
                "Table detection skipped for %s: pdfplumber read %d of %d pages.",
                path,
                len(self._pages),
                page_count,
            )
            self.close()

    def tables(self, index: int) -> Optional[List[str]]:
        """Tables on one page as Markdown, or nothing if none can be read.

        None says that finding them took longer than ``TABLE_SECONDS``.

        Emitted alongside the text layer rather than instead of it. A table's
        cells also appear in the flowed text, so this duplicates a little
        content, which is the right trade: the flowed version is unusable for
        lookups, and losing a table to an over-clever de-duplication is worse
        than repeating it.
        """
        if not self._pages:
            return []
        page = self._pages[index]
        tables: List[str] = []
        try:
            with (
                stopped_after(TABLE_SECONDS, _TablesTooSlow()),
                _time_limits_unwrapped(),
            ):
                for table in page.find_tables():
                    try:
                        rows = table.extract()
                    except Exception as e:  # noqa: BLE001 -- boundary: one unreadable table must not lose the page
                        if is_task_interruption(e):
                            raise
                        logger.debug("Table extraction failed: %s", e)
                        continue
                    markdown = rows_to_markdown_table(rows)
                    if markdown:
                        tables.append(markdown)
        except _TablesTooSlow:
            logger.warning("Finding the tables of page %d took too long.", index + 1)
            return None
        except Exception as e:  # noqa: BLE001 -- boundary: table finding is best-effort
            if is_task_interruption(e):
                raise
            logger.debug("Table detection failed on page %d: %s", index + 1, e)
        finally:
            # pdfplumber caches every character and line it parsed on the page.
            page.close()
        return tables

    def close(self) -> None:
        self._pages = []
        if self._pdf is not None:
            self._pdf.close()
            self._pdf = None


def open_pdf(path: str, *, want_images: bool) -> DocumentSource:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(path)
    page_count = len(document)

    def pages() -> Iterator[PageSource]:
        reader: Optional[_TableReader] = None
        try:
            reader = _TableReader(path, page_count)
            for index in range(page_count):
                page = document[index]
                try:
                    text = _page_text(page)
                    tables = reader.tables(index) if _has_paths(page) else []
                    if tables:
                        text = "\n\n".join([text.strip(), *tables]).strip()
                    images = [_render_page(page)] if want_images else []
                finally:
                    page.close()
                yield PageSource(
                    page_number=index + 1,
                    title=None,
                    text=text.strip(),
                    images=images,
                    tables_left_out=tables is None,
                )
        finally:
            if reader is not None:
                reader.close()
            document.close()

    return DocumentSource(page_count=page_count, pages=pages)
