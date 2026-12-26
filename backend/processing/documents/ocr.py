"""Local OCR, the middle tier between a vision model and plain structural text.

Exists so a scanned page is readable with no AI provider at all. It runs on the
worker, costs nothing, sends nothing anywhere, and needs no configuration.

What it is not: a replacement for visual analysis. OCR transcribes glyphs. It
cannot say what a chart shows, describe a diagram's flow, or read a photograph,
so it sits *below* the vision tier and is only consulted when that tier is
unavailable or declined the page.

Tesseract is driven through the system binary rather than an ONNX OCR package on
purpose: every Python OCR library worth using depends on ``onnxruntime``, and
the worker image deliberately replaces that with ``onnxruntime-gpu`` (see
docker/Dockerfile.worker). Reintroducing the CPU build alongside it is the exact
conflict that pin exists to prevent.
"""

from __future__ import annotations

import contextlib
import functools
import io
import logging
import shutil
from typing import Callable, ContextManager, List, Optional, Sequence

from backend.processing.engines.errors import is_task_interruption
from backend.utils.vision import VisionImage

logger = logging.getLogger(__name__)

# Page segmentation mode 3: fully automatic, no orientation detection. The right
# default for a document page, which is what every caller passes.
_TESSERACT_CONFIG = "--psm 3"

# Below this many characters, a page's OCR result is treated as noise rather
# than content. Tesseract emits stray punctuation for a blank or purely
# decorative page, and indexing that is worse than indexing nothing.
MIN_USEFUL_OCR_CHARS = 24

# Longest Tesseract may spend on one picture before it is stopped and the
# picture passed over. A page takes about three seconds, and a 64 megapixel one
# full of text took 17.
OCR_TIMEOUT_SECONDS = 120

# Memory one picture may take, decoded and converted for Tesseract. Scans set it:
# an A3 sheet at 600 dpi is 70 megapixels, which is 140 MB in black and white,
# 280 MB in colour and 560 MB with transparency. Pillow opens nothing over 178
# megapixels, and up to there black and white and greyscale always fit.
MAX_OCR_BYTES = 600_000_000

# Bytes a pixel by Pillow's mode, decoded and then converted by _ocr_one.
_BYTES_A_PIXEL = {"1": 1 + 1, "L": 1, "P": 1 + 4, "RGB": 4}
_BYTES_A_PIXEL_OTHERWISE = 4 + 4


class PictureTooLarge(RuntimeError):
    """The picture has more pixels than OCR reads."""


class OcrTooSlow(RuntimeError):
    """Tesseract did not finish the picture within ``OCR_TIMEOUT_SECONDS``."""


@functools.lru_cache(maxsize=1)
def ocr_is_available() -> bool:
    """Whether the tesseract binary and its Python wrapper are both present.

    Cached: this is consulted once per page and the answer cannot change within
    a worker's lifetime. Absence is not an error -- OCR is an optional tier, and
    a deployment without it simply falls through to structural text.
    """
    if shutil.which("tesseract") is None:
        logger.info("OCR unavailable: the tesseract binary is not installed.")
        return False
    try:
        import pytesseract  # noqa: F401
    except ImportError:
        logger.info("OCR unavailable: pytesseract is not installed.")
        return False
    return True


def _ocr_one(image: VisionImage) -> str:
    import pytesseract
    from PIL import Image

    try:
        handle: Image.Image = Image.open(io.BytesIO(image.data))
    except Image.DecompressionBombError as exc:
        raise PictureTooLarge(str(exc)) from exc
    with handle:
        if _bytes_needed(handle) > MAX_OCR_BYTES:
            # Decodes a large JPEG at half its size. Other formats ignore it.
            handle.draft(None, (handle.width // 2, handle.height // 2))
        if _bytes_needed(handle) > MAX_OCR_BYTES:
            raise PictureTooLarge(f"{handle.width} x {handle.height} {handle.mode}")
        # Tesseract wants no alpha channel, and a page render may carry one.
        if handle.mode == "1":
            handle = handle.convert("L")
        elif handle.mode not in ("L", "RGB"):
            handle = handle.convert("RGB")
        try:
            return pytesseract.image_to_string(
                handle, config=_TESSERACT_CONFIG, timeout=OCR_TIMEOUT_SECONDS
            )
        except pytesseract.TesseractError:
            raise
        except RuntimeError as exc:
            # How pytesseract reports its timeout.
            raise OcrTooSlow(str(exc)) from exc


def _bytes_needed(handle) -> int:
    each = _BYTES_A_PIXEL.get(handle.mode, _BYTES_A_PIXEL_OTHERWISE)
    return handle.width * handle.height * each


def ocr_images(
    images: Sequence[VisionImage],
    working: Callable[[], ContextManager[None]] = contextlib.nullcontext,
    on_passed_over: Callable[[Exception], None] = lambda reason: None,
) -> Optional[str]:
    """Transcribe one page's images, or None when nothing useful came back.

    Returns None rather than an empty string so the caller can distinguish "OCR
    found nothing" from "OCR was never run", which decide different things: the
    first leaves the page on its structural text, the second may still be worth
    warning about. ``working`` is entered around each picture, to count the time
    against the document's limit (``DocumentLimits.working``).
    ``on_passed_over`` gets the ``PictureTooLarge`` or ``OcrTooSlow`` of each
    picture left out for its size or its time.
    """
    if not images or not ocr_is_available():
        return None

    fragments: List[str] = []
    for index, image in enumerate(images):
        try:
            with working():
                text = _ocr_one(image)
        except Exception as e:  # noqa: BLE001 -- boundary: one unreadable image is survivable
            if is_task_interruption(e):
                raise
            logger.warning("OCR failed on image %s: %s", index, e)
            if isinstance(e, (PictureTooLarge, OcrTooSlow)):
                on_passed_over(e)
            continue
        cleaned = (text or "").strip()
        if cleaned:
            fragments.append(cleaned)

    combined = "\n\n".join(fragments).strip()
    if len(combined) < MIN_USEFUL_OCR_CHARS:
        return None
    return combined
