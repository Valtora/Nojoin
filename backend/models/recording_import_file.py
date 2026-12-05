"""The files a joined import is made from, one row per file, in order.

A batch import that joins several files into one recording (#993) declares its
files when it starts: their names, sizes, dates and how many parts each is sent
in. Every part goes through the chunked import's segment route, numbered on
from the file before, so the rows say which parts make up which file. Finalize
marks each file whose parts all arrived ``uploaded`` and the rest ``missing``;
``join_imported_files_task`` joins the uploaded ones in ``position`` order and
records where each one begins (``joined``) or why it was left out
(``skipped``).

The rows outlive the join, so an API client can read which files a recording
was made from, and go with the recording (``ON DELETE CASCADE``). Backups leave
them out: the point notes the join writes at each file's start carry the same
information on a restored recording.
"""

from datetime import datetime
from enum import Enum
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlmodel import Field

from backend.models.base import BaseDBModel


class ImportFileStatus(str, Enum):
    # Declared at init; its parts may still be arriving.
    UPLOADING = "uploading"
    # Every part arrived by finalize; waiting for the join.
    UPLOADED = "uploaded"
    # Finalize found parts missing, so the file was left out.
    MISSING = "missing"
    # In the joined recording, from ``offset_ms``.
    JOINED = "joined"
    # The join could not read it, so it was left out; ``detail`` says why.
    SKIPPED = "skipped"


# The longest file name kept. Longer names are cut, never refused: the name is
# only shown and written into the file's marker note.
IMPORT_FILENAME_MAX_LENGTH = 255
IMPORT_FILE_DETAIL_MAX_LENGTH = 255


class RecordingImportFile(BaseDBModel, table=True):
    __tablename__ = "recording_import_files"
    __table_args__ = (
        UniqueConstraint(
            "recording_id", "position", name="uq_recording_import_files_position"
        ),
    )

    recording_id: int = Field(
        sa_column=Column(
            BigInteger,
            ForeignKey("recordings.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    # 0-based place in the joined recording, the order the user chose.
    position: int = Field(sa_column=Column(Integer, nullable=False))
    filename: str = Field(
        sa_column=Column(String(IMPORT_FILENAME_MAX_LENGTH), nullable=False)
    )
    size_bytes: int = Field(sa_column=Column(BigInteger, nullable=False))
    # The file's own date as the browser read it (last modified), naive UTC.
    file_modified_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime, nullable=True)
    )
    # The segment sequence of its first part; its parts follow on from there.
    first_sequence: int = Field(sa_column=Column(BigInteger, nullable=False))
    part_count: int = Field(sa_column=Column(Integer, nullable=False))
    status: str = Field(
        default=ImportFileStatus.UPLOADING.value,
        sa_column=Column(String(16), nullable=False),
    )
    detail: Optional[str] = Field(
        default=None,
        sa_column=Column(String(IMPORT_FILE_DETAIL_MAX_LENGTH), nullable=True),
    )
    # Where the file begins in the joined audio, and how long it runs there.
    offset_ms: Optional[int] = Field(
        default=None, sa_column=Column(BigInteger, nullable=True)
    )
    duration_ms: Optional[int] = Field(
        default=None, sa_column=Column(BigInteger, nullable=True)
    )
