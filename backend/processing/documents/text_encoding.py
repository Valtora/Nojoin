"""Which Unicode encoding a text, Markdown or CSV upload is saved in (#1147).

Windows saves UTF-16 for Notepad's Unicode option and Excel's Unicode text
export, among others. Read as UTF-8, such a file put a NUL after every ASCII
letter and turned every other letter into U+FFFD. The encoding is told from the
file's first bytes:

1. A byte order mark names it: UTF-8, or UTF-16 or UTF-32 in either byte
   order. The mark is not part of the text.
2. With no mark, NUL in at least half of one side of the byte pairs and in none
   of the other is UTF-16, little-endian when the NULs are the second byte of
   each pair. UTF-8 text holds no NUL, and UTF-16 gives every character up to
   U+00FF, ASCII and the Latin-1 accents, a NUL high byte. Text mostly in
   another script, with no mark, is not recognised and reads as UTF-8.
3. Anything else is UTF-8, as before.

Bytes that do not decode become U+FFFD whichever encoding is chosen. A NUL left
in the text is dropped where the page is stored (``backend/utils/nul_chars.py``).
"""

from __future__ import annotations

import codecs
from typing import Optional, TextIO

# The UTF-32 little-endian mark begins with the UTF-16 one, so it comes first.
# The "utf-16" and "utf-32" codecs read the mark for the byte order and drop it,
# and "utf-8-sig" drops the UTF-8 one.
_BYTE_ORDER_MARKS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)

# How much of the file the encoding is told from.
SNIFF_BYTES = 512


def detect_encoding(head: bytes) -> str:
    """The codec for a file that starts with ``head``."""
    for mark, encoding in _BYTE_ORDER_MARKS:
        if head.startswith(mark):
            return encoding
    return _unmarked_utf16(head) or "utf-8"


def _unmarked_utf16(head: bytes) -> Optional[str]:
    pairs = len(head) // 2
    first_nuls = head[0 : pairs * 2 : 2].count(0)
    second_nuls = head[1 : pairs * 2 : 2].count(0)
    if second_nuls and not first_nuls and second_nuls * 2 >= pairs:
        return "utf-16-le"
    if first_nuls and not second_nuls and first_nuls * 2 >= pairs:
        return "utf-16-be"
    return None


def open_text_file(path: str, *, newline: Optional[str] = None) -> TextIO:
    """``path`` opened for reading as text, in the encoding its first bytes show.

    ``newline`` is passed to ``open``; the csv module wants ``""``.
    """
    with open(path, "rb") as raw:
        head = raw.read(SNIFF_BYTES)
    return open(
        path, "r", encoding=detect_encoding(head), errors="replace", newline=newline
    )
