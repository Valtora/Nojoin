"""A check on what an Office file unpacks to, before a library opens it.

A DOCX, PPTX or XLSX is a ZIP of XML parts and pictures, and the libraries that
read them hold a part in memory, or parse all of it, whatever its size.
"""

from __future__ import annotations

import contextlib
import copy
import zipfile
import zlib
from typing import Iterator

from .limits import DocumentLimitError
from .types import UnsupportedDocumentError

_MB = 1024 * 1024

# Everything in the file. Pictures, sound and video are compressed already, so
# a real file grows little: this is four times the largest upload
# (UPLOAD_LIMIT_DOCUMENT, 250 MB).
MAX_UNPACKED_BYTES = 1024 * _MB

# The XML alone, which is parsed rather than copied. A long report or a big
# deck holds a few MB of it. A sheet holds about 40 bytes a cell, so this is ten
# columns of figures down every row Excel has.
MAX_XML_BYTES = 400 * _MB

# How far the XML as a whole may expand. Documents run at 5 to 20 times and a
# sheet of repeated values can pass 50. Under XML_RATIO_FLOOR_BYTES the ratio
# is not looked at: a small file of blank formatted cells can go higher, and
# that little XML is quick to read.
MAX_XML_RATIO = 100
XML_RATIO_FLOOR_BYTES = 10 * _MB

_READ_BYTES = _MB
# What may come before the "<" that starts XML: a byte order mark, white space,
# and the zero bytes of UTF-16.
_BEFORE_XML = b"\xef\xbb\xbf\xff\xfe\x00 \t\r\n"

_TOO_MUCH = (
    "This file holds more than Nojoin reads from one document. Split it into "
    "smaller files, or export the part you need to PDF."
)
_UNPACKS_TOO_FAR = (
    "This file unpacks to far more than a document of its size should hold, so "
    "Nojoin did not read it. Open it in the app that made it and save a new "
    "copy, or export it to PDF."
)
_NOT_READABLE = (
    "Nojoin cannot open this file. It is damaged, protected by a password, or "
    "not the type of file its name says. Open it in the app that made it and "
    "save a new copy without a password."
)


@contextlib.contextmanager
def office_package(path: str) -> Iterator[None]:
    """Open the Office file at ``path`` in the block, once it is within the limits.

    Every part is unpacked and counted first, since the size a ZIP's directory
    gives can be wrong. Nothing is kept, and the count stops at the first limit
    passed.
    """
    try:
        with zipfile.ZipFile(path) as package:
            _check_parts(package)
        yield
    except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
        raise UnsupportedDocumentError(_NOT_READABLE) from exc


def _check_parts(package: zipfile.ZipFile) -> None:
    unpacked = xml_unpacked = xml_packed = 0
    for part in package.infolist():
        # Office files hold no other method, and zipfile gives no way to
        # unpack the others a little at a time.
        if part.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise zipfile.BadZipFile(f"{part.filename}: not an Office part")
        is_xml = None
        for chunk in _unpack(package, part):
            unpacked += len(chunk)
            if is_xml is None:
                is_xml = chunk.lstrip(_BEFORE_XML)[:1] in (b"<", b"")
                xml_packed += part.compress_size if is_xml else 0
            if is_xml:
                xml_unpacked += len(chunk)
            _refuse_if_past_a_limit(unpacked, xml_unpacked, xml_packed)


def _unpack(package: zipfile.ZipFile, part: zipfile.ZipInfo) -> Iterator[bytes]:
    """What ``part`` holds, past the size it declares if there is more.

    A damaged part ends where it cannot be unpacked any further. That is for the
    library to report, since it does not open every part.
    """
    whole = copy.copy(part)
    whole.file_size = MAX_UNPACKED_BYTES + _READ_BYTES
    # Without a checksum here, zipfile does not compare one.
    del whole.CRC
    try:
        with package.open(whole) as stream:
            while chunk := stream.read(_READ_BYTES):
                yield chunk
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, ValueError):
        return


def _refuse_if_past_a_limit(unpacked: int, xml_unpacked: int, xml_packed: int) -> None:
    if unpacked > MAX_UNPACKED_BYTES or xml_unpacked > MAX_XML_BYTES:
        raise DocumentLimitError(_TOO_MUCH)
    if (
        xml_unpacked > XML_RATIO_FLOOR_BYTES
        and xml_unpacked > MAX_XML_RATIO * xml_packed
    ):
        raise DocumentLimitError(_UNPACKS_TOO_FAR)
