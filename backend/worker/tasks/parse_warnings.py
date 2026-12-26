"""What a document's card says about a parse that did not get everything."""

from typing import TYPE_CHECKING, List, Optional

from backend.processing.documents.limits import TOO_MUCH_MEMORY, TOO_SLOW
from backend.processing.documents.ocr import ocr_is_available

if TYPE_CHECKING:
    from .documents import _PageWriter

_NO_VISION_WARNING = (
    "Parsed without visual analysis: {reason} Charts, diagrams and scanned "
    "pages may be missing. Re-parse this document after selecting a "
    "vision-capable model."
)

# Appended when local OCR carried pages the vision tier could not. Worth saying
# separately: the text is there, so the document is genuinely usable, but what
# OCR cannot give is any description of a chart or a diagram.
_OCR_USED_NOTE = (
    " Text was recovered from the page images using local OCR, so wording is "
    "searchable, but charts and diagrams are not described."
)

# For a vision call that failed on a page, where the model could take images.
# The provider's error stays in the log: it can carry request details.
_VISION_FAILED_WARNING = (
    "Visual analysis failed on {failed} of {total} pages, so {pages} only the "
    "text Nojoin could read without it. Check the server logs for the reason."
)
_VISION_FAILED_ONE_PAGE_WARNING = (
    "Visual analysis failed, so this file holds only the text Nojoin could read "
    "without it. Check the server logs for the reason."
)
_CHECK_THE_LOGS = " Check the server logs for the reason."

# For pictures whose call failed on a page that other calls described: the
# page keeps those descriptions, so it is not counted as a failed page.
_PICTURE_FAILED_NOTE = "Visual analysis failed on 1 picture, so it is not described."
_PICTURES_FAILED_NOTE = (
    "Visual analysis failed on {count} pictures, so they are not described."
)

# For pictures Pillow cannot open, which are left out rather than sent: a
# provider that refuses one would fail the call for the pictures beside it.
_PICTURE_LEFT_OUT_NOTE = (
    "Visual analysis left out 1 picture Nojoin cannot open, such as an EMF or "
    "WMF drawing."
)
_PICTURES_LEFT_OUT_NOTE = (
    "Visual analysis left out {count} pictures Nojoin cannot open, such as EMF "
    "or WMF drawings."
)

# For what a limit left out (documents.limits). What was read is kept.
_TABLES_LEFT_OUT_NOTE = (
    "Nojoin left out the tables on {pages}, because finding them takes too long. "
    "The words in them are kept."
)
_OCR_TOO_LARGE_NOTE = "Local OCR left out {pictures} with too many pixels."
_OCR_TOO_SLOW_NOTE = "Local OCR left out {pictures} it could not read in time."
_OCR_OUT_OF_TIME_NOTE = (
    "Local OCR ran out of time before {pages}, kept with only the text Nojoin "
    "could read without it."
)
_STOPPED_NOTE = (
    "Nojoin read only {read} of {total} pages, because the rest {why}. Split the "
    "file into smaller ones, or export the part you need to PDF, to have the rest "
    "read."
)
_STOPPED_WHY = {
    TOO_SLOW: "would take too long",
    TOO_MUCH_MEMORY: "needs too much memory",
}
_INDEXED_IN_PART_NOTE = (
    "Search finds only part of this file, because indexing it takes too long. "
    "Split the file into smaller ones to have all of it searched."
)
_SMALLER_PICTURE = "Save it at a lower resolution and attach it again."


def _unreadable_image_detail(writer: "_PageWriter") -> str:
    """Why an image yielded no text, for the error shown on its card."""
    if writer.pictures_left_out and not writer.vision_failures:
        # OCR reads through Pillow too, so it could not open the file either.
        return "the file is not a picture Nojoin can open."
    vision = (
        "visual analysis by the AI model failed"
        if writer.vision_failures
        else "no vision-capable AI model was available"
    )
    if not ocr_is_available():
        return f"{vision} and local OCR is not installed on this server."
    if writer.pictures_too_large:
        return f"{vision}, and it has too many pixels for local OCR. {_SMALLER_PICTURE}"
    if writer.pictures_too_slow:
        return f"{vision}, and local OCR took too long on it. {_SMALLER_PICTURE}"
    return f"{vision}, and local OCR found no readable text in it."


def _picture_notes(writer: "_PageWriter", *, logs_named: bool) -> List[str]:
    """Sentences on pictures the model did not describe, for the warning."""
    notes: List[str] = []
    failed = writer.pictures_failed
    if failed:
        note = (
            _PICTURE_FAILED_NOTE
            if failed == 1
            else _PICTURES_FAILED_NOTE.format(count=failed)
        )
        notes.append(note if logs_named else note + _CHECK_THE_LOGS)
    left_out = writer.pictures_left_out
    if left_out:
        notes.append(
            _PICTURE_LEFT_OUT_NOTE
            if left_out == 1
            else _PICTURES_LEFT_OUT_NOTE.format(count=left_out)
        )
    return notes


def _count(number: int, thing: str) -> str:
    return f"{number} {thing}" if number == 1 else f"{number} {thing}s"


def _limit_notes(writer: "_PageWriter", page_count: Optional[int]) -> List[str]:
    """Sentences on what a limit left out, for the warning."""
    notes: List[str] = []
    if writer.pages_without_tables:
        pages = _count(writer.pages_without_tables, "page")
        notes.append(_TABLES_LEFT_OUT_NOTE.format(pages=pages))
    if writer.pictures_too_large:
        pictures = _count(writer.pictures_too_large, "picture")
        notes.append(_OCR_TOO_LARGE_NOTE.format(pictures=pictures))
    if writer.pictures_too_slow:
        pictures = _count(writer.pictures_too_slow, "picture")
        notes.append(_OCR_TOO_SLOW_NOTE.format(pictures=pictures))
    if writer.pages_without_ocr:
        pages = _count(writer.pages_without_ocr, "page")
        notes.append(_OCR_OUT_OF_TIME_NOTE.format(pages=pages))
    if writer.stopped_by:
        notes.append(
            _STOPPED_NOTE.format(
                read=writer.pages_read,
                total=page_count,
                why=_STOPPED_WHY[writer.stopped_by],
            )
        )
    if writer.indexed_in_part:
        notes.append(_INDEXED_IN_PART_NOTE)
    return notes


def _parse_warning(
    warning: Optional[str], writer: "_PageWriter", page_count: Optional[int]
) -> Optional[str]:
    """The warning shown on a parsed document's card, or None when all went well."""
    parse_warning = warning or writer.warning
    logs_named = False
    if parse_warning is None and writer.vision_failures:
        logs_named = True
        if (page_count or 1) <= 1:
            parse_warning = _VISION_FAILED_ONE_PAGE_WARNING
        else:
            parse_warning = _VISION_FAILED_WARNING.format(
                failed=writer.vision_failures,
                total=page_count,
                pages="that page holds"
                if writer.vision_failures == 1
                else "those pages hold",
            )
    sentences = [parse_warning, *_picture_notes(writer, logs_named=logs_named)]
    parse_warning = " ".join(s for s in sentences if s) or None
    if parse_warning and writer.used_ocr:
        parse_warning += _OCR_USED_NOTE
    notes = [parse_warning, *_limit_notes(writer, page_count)]
    return " ".join(note for note in notes if note) or None
