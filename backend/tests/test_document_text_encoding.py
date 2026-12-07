"""Text and CSV documents are read in the encoding they were saved in (#1147).

Both were read as UTF-8, so a file saved as UTF-16, as Notepad's Unicode option
and Excel's Unicode text export write, lost every letter outside ASCII, and the
UTF-8 byte order mark Excel's CSV UTF-8 writes became part of the first heading.
A file in Windows-1252, as Excel's plain CSV format writes on English and
Western European Windows, lost its accented letters the same way (#1152).
"""

from __future__ import annotations

import codecs
from pathlib import Path

import pytest

from backend.processing.documents import open_document
from backend.processing.documents.text_encoding import SNIFF_BYTES
from backend.utils.nul_chars import strip_nul

# How the file was saved: the codec its text is in, and the byte order mark
# written before it, if any.
SAVED_AS = [
    pytest.param("utf-8", b"", id="utf-8"),
    pytest.param("utf-8", codecs.BOM_UTF8, id="utf-8 with mark"),
    pytest.param("utf-16-le", codecs.BOM_UTF16_LE, id="utf-16-le with mark"),
    pytest.param("utf-16-be", codecs.BOM_UTF16_BE, id="utf-16-be with mark"),
    pytest.param("utf-16-le", b"", id="utf-16-le"),
    pytest.param("utf-16-be", b"", id="utf-16-be"),
    pytest.param("utf-32-le", codecs.BOM_UTF32_LE, id="utf-32-le with mark"),
    pytest.param("utf-32-be", codecs.BOM_UTF32_BE, id="utf-32-be with mark"),
    pytest.param("cp1252", b"", id="windows-1252"),
]

# Windows line endings, Latin-1 letters, and two characters past U+00FF, whose
# UTF-16 high byte is not NUL and which Windows-1252 also holds.
AGENDA = "Agenda for Friday\r\nOwner: José Example\r\nBudget: €1,200 for Zoë’s team"


def _page_text(path: Path) -> str:
    source = open_document(str(path), want_images=False)
    [page] = list(source.pages())
    return page.text


@pytest.mark.parametrize(("codec", "mark"), SAVED_AS)
def test_a_text_file_reads_in_the_encoding_it_was_saved_in(
    tmp_path: Path, codec: str, mark: bytes
) -> None:
    path = tmp_path / "agenda.txt"
    path.write_bytes(mark + AGENDA.encode(codec))

    assert _page_text(path) == AGENDA.replace("\r\n", "\n")


@pytest.mark.parametrize("delimiter", [",", "\t"])
@pytest.mark.parametrize(("codec", "mark"), SAVED_AS)
def test_a_csv_reads_in_the_encoding_it_was_saved_in(
    tmp_path: Path, codec: str, mark: bytes, delimiter: str
) -> None:
    """Tab-separated is Excel's Unicode text export, which only a dialect
    sniffed from the decoded text splits into columns."""
    rows = [["Name", "Role"], ["José Example", "Owner"], ["Zoë Sample", "Reviewer"]]
    text = "".join(delimiter.join(row) + "\r\n" for row in rows)
    path = tmp_path / "owners.csv"
    path.write_bytes(mark + text.encode(codec))

    # The first heading is "Name" alone, with no byte order mark before it.
    assert _page_text(path).splitlines() == [
        "| Name | Role |",
        "| --- | --- |",
        "| José Example | Owner |",
        "| Zoë Sample | Reviewer |",
    ]


def test_a_stray_nul_does_not_make_utf8_read_as_utf16(tmp_path: Path) -> None:
    """UTF-16 with no mark needs NUL in half of one side of the byte pairs. A
    NUL or two in UTF-8 text, which #1142 met, keeps it UTF-8, and the NUL is
    dropped when the page is stored."""
    path = tmp_path / "agenda.txt"
    # 22 bytes with one NUL, at offset 20: every NUL is on one side of the
    # pairs, but far fewer than half of them.
    path.write_bytes("Owner: José Example".encode("utf-8") + b"\x00\n")

    assert strip_nul(_page_text(path)) == "Owner: José Example"


def test_utf8_split_at_the_end_of_the_sniffed_bytes_stays_utf8(tmp_path: Path) -> None:
    """Validity is judged on the whole file, so a character whose bytes run
    past the first SNIFF_BYTES is not taken for a byte that is not UTF-8."""
    text = "x" * (SNIFF_BYTES - 1) + "€1,200 for Zoë Sample"
    path = tmp_path / "budget.txt"
    path.write_bytes(text.encode("utf-8"))

    assert _page_text(path) == text


def test_windows_1252_past_the_sniffed_bytes_is_still_found(tmp_path: Path) -> None:
    """The first letter outside ASCII may come long after the first
    SNIFF_BYTES, and it still decides the encoding of the whole file."""
    text = "Agenda item\n" * (SNIFF_BYTES // 6) + "Owner: José Example"
    path = tmp_path / "agenda.txt"
    path.write_bytes(text.encode("cp1252"))

    assert _page_text(path) == text


def test_bytes_windows_1252_leaves_undefined_become_replacement_marks(
    tmp_path: Path,
) -> None:
    """Five bytes have no character in Python's cp1252. They read as U+FFFD
    rather than failing the document."""
    path = tmp_path / "agenda.txt"
    path.write_bytes(b"Owner: Jos\xe9 Example\nCode: \x81\x8d\x8f\x90\x9d")

    assert _page_text(path) == "Owner: José Example\nCode: " + "\ufffd" * 5
