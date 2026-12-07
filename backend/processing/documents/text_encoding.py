"""Which encoding a text, Markdown or CSV upload is saved in (#1147, #1152).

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
   another script, with no mark, is not recognised and is read as step 3 says.
3. Anything else is UTF-8 when the whole file decodes as UTF-8, and Windows-1252
   when it does not. Excel's plain CSV format and Notepad's ANSI option save in
   the Windows code page, which is Windows-1252 for English and the Western
   European languages. Python's ``cp1252`` leaves five bytes undefined (0x81,
   0x8D, 0x8F, 0x90 and 0x9D), and those become U+FFFD.

Step 3 is judged on the whole file, read once more before it is opened, so a
UTF-8 character split at the end of the first 512 bytes does not count against
it. The fallback has two costs. A file in another code page, such as Cyrillic
Windows-1251 or Shift-JIS, reads as wrong letters where it read as replacement
marks. And one byte that is not UTF-8 in an otherwise UTF-8 file switches the
whole file to Windows-1252, so each of its accented letters reads as two or
three wrong ones (é as Ã©).

Bytes that do not decode become U+FFFD whichever encoding is chosen. A NUL left
in the text is dropped where the page is stored (``backend/utils/nul_chars.py``).
"""

from __future__ import annotations

import codecs
from typing import BinaryIO, Optional, TextIO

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

# What a file with no mark and no UTF-16 is read as when it is not valid UTF-8.
LEGACY_ENCODING = "cp1252"

# How much of the file the UTF-8 check reads at a time.
_CHECK_CHUNK_BYTES = 1024 * 1024


def detect_encoding(head: bytes) -> str:
    """The codec for a file that starts with ``head``.

    "utf-8" here is provisional: ``open_text_file`` reads the whole file to
    decide between it and ``LEGACY_ENCODING``.
    """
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


def _is_utf8(raw: BinaryIO) -> bool:
    """Whether the rest of ``raw`` decodes as UTF-8, read in chunks.

    The incremental decoder carries a character split between two chunks into
    the next one, and ``final`` makes a character cut short at the end count.
    """
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        while chunk := raw.read(_CHECK_CHUNK_BYTES):
            decoder.decode(chunk)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def open_text_file(path: str, *, newline: Optional[str] = None) -> TextIO:
    """``path`` opened for reading as text, in the encoding it was saved in.

    ``newline`` is passed to ``open``; the csv module wants ``""``.
    """
    with open(path, "rb") as raw:
        encoding = detect_encoding(raw.read(SNIFF_BYTES))
        if encoding == "utf-8":
            raw.seek(0)
            if not _is_utf8(raw):
                encoding = LEGACY_ENCODING
    return open(path, "r", encoding=encoding, errors="replace", newline=newline)
