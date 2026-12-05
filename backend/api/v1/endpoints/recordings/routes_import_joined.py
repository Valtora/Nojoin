"""Import several files joined, in order, into one recording (#993).

``POST /import/joined/init`` declares the files: their names, sizes, dates
and how many parts each is sent in. It creates one ``UPLOADING`` recording
with a ``recording_import_files`` row per file, and answers with the segment
sequence each file's parts start at. The parts go through the chunked import's
own segment route, numbered on from one file to the next.
``POST /import/joined/finalize`` checks each file's parts on disk, marks a file
whose parts did not all arrive as left out, and queues
``join_imported_files_task`` on the CPU lane, which joins the rest. Nothing
here decodes or copies audio. ``GET /{id}/import-files`` reads the files back.

Making one recording per file needs no route of its own: the web app sends
each file through the ordinary chunked import.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

import backend.api.v1.endpoints.recordings as recordings_module
from backend.api.deps import enforce_legal_acceptance, get_current_user, get_db
from backend.api.error_handling import sanitized_http_exception
from backend.core.task_dispatch import dispatch_task
from backend.models.pipeline import RecordingAudioChunk
from backend.models.recording import ClientStatus, Recording, RecordingStatus
from backend.models.recording_import_file import (
    IMPORT_FILENAME_MAX_LENGTH,
    ImportFileStatus,
    RecordingImportFile,
)
from backend.models.recording_public import RecordingPublicRead, serialize_recording
from backend.models.user import User
from backend.processing.speaker_cap import normalize_speaker_cap
from backend.utils.import_batch import (
    FILE_NOT_UPLOADED_DETAIL,
    JOINING_FILES_STEP,
    MAX_IMPORT_BATCH_BYTES,
    MAX_IMPORT_BATCH_FILES,
    MAX_IMPORT_FILE_PARTS,
    part_file_name,
)
from backend.utils.time import utc_now
from backend.utils.timezones import get_user_timezone_name
from backend.utils.upload_limit import ensure_disk_headroom

from .helpers import (
    _get_owned_recording,
    _recording_has_proxy,
    generate_default_meeting_name,
)
from .import_batch_helpers import link_import_tags, load_import_files
from .router import router
from .routes_import_upload import SUPPORTED_AUDIO_FORMATS, ImportOptions

logger = logging.getLogger(__name__)

JOIN_TASK = "backend.worker.tasks.join_imported_files_task"
# What the join writes: Opus in WebM, as import re-encodes any codec it does
# not keep as it is (backend.utils.import_join).
JOINED_AUDIO_SUFFIX = ".webm"
NOTHING_ARRIVED = "None of the files finished uploading, so there is nothing to join."


class JoinedImportFile(BaseModel):
    filename: str = Field(min_length=1, max_length=1024)
    size_bytes: int = Field(ge=1, le=MAX_IMPORT_BATCH_BYTES)
    part_count: int = Field(ge=1, le=MAX_IMPORT_FILE_PARTS)
    # The file's own date, such as the browser's last-modified time.
    modified_at: Optional[datetime] = None


class JoinedImportInit(BaseModel):
    """The files to join, in the order they are joined."""

    files: list[JoinedImportFile] = Field(
        min_length=2, max_length=MAX_IMPORT_BATCH_FILES
    )


class ImportFileRead(BaseModel):
    position: int
    filename: str
    size_bytes: int
    file_modified_at: Optional[datetime] = None
    first_sequence: int
    part_count: int
    status: ImportFileStatus
    detail: Optional[str] = None
    offset_ms: Optional[int] = None
    duration_ms: Optional[int] = None


class JoinedImportRead(BaseModel):
    recording: RecordingPublicRead
    files: list[ImportFileRead]


def _naive_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _file_reads(rows: list[RecordingImportFile]) -> list[ImportFileRead]:
    return [
        ImportFileRead(
            position=row.position,
            filename=row.filename,
            size_bytes=row.size_bytes,
            file_modified_at=row.file_modified_at,
            first_sequence=row.first_sequence,
            part_count=row.part_count,
            status=ImportFileStatus(row.status),
            detail=row.detail,
            offset_ms=row.offset_ms,
            duration_ms=row.duration_ms,
        )
        for row in rows
    ]


def _joined_read(
    recording: Recording, rows: list[RecordingImportFile]
) -> JoinedImportRead:
    return JoinedImportRead(
        recording=serialize_recording(
            recording, has_proxy=_recording_has_proxy(recording)
        ),
        files=_file_reads(rows),
    )


def _check_files(files: list[JoinedImportFile]) -> int:
    """Refuse a format import does not take, a part count no file could have,
    or a batch past the size limit; return the batch's size."""
    for item in files:
        file_ext = os.path.splitext(item.filename)[1].lower()
        if file_ext not in SUPPORTED_AUDIO_FORMATS:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unsupported audio format '{file_ext}' ({item.filename}). "
                    f"Supported formats: {', '.join(sorted(SUPPORTED_AUDIO_FORMATS))}"
                ),
            )
        if item.part_count > item.size_bytes:
            raise HTTPException(
                status_code=422,
                detail=f"{item.filename} cannot be sent in more parts than it has bytes.",
            )
    total = sum(item.size_bytes for item in files)
    if total > MAX_IMPORT_BATCH_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"These files come to {total // (1024 * 1024)} MB. A batch can be "
                f"at most {MAX_IMPORT_BATCH_BYTES // (1024 * 1024 * 1024)} GB in total."
            ),
        )
    return total


def _joined_name_and_date(
    payload: JoinedImportInit, options: ImportOptions, current_user: User
) -> tuple[str, Optional[datetime]]:
    """The name given, else the first file's; and the date given, else the
    earliest of the files' own: the meeting began with its first part,
    whatever order the files are joined in."""
    name = (
        options.name
        or os.path.splitext(payload.files[0].filename)[0][:IMPORT_FILENAME_MAX_LENGTH]
    )
    if not name:
        name = generate_default_meeting_name(
            get_user_timezone_name(current_user.settings)
        )
    file_dates = [_naive_utc(item.modified_at) for item in payload.files]
    recorded_at = _naive_utc(options.recorded_at) or min(
        (date for date in file_dates if date is not None), default=None
    )
    return name, recorded_at


def _import_file_rows(
    recording_id: int, files: list[JoinedImportFile]
) -> list[RecordingImportFile]:
    """One row per file; the web app numbers import parts from 1."""
    rows: list[RecordingImportFile] = []
    sequence = 1
    for position, item in enumerate(files):
        rows.append(
            RecordingImportFile(
                recording_id=recording_id,
                position=position,
                filename=item.filename[:IMPORT_FILENAME_MAX_LENGTH],
                size_bytes=item.size_bytes,
                file_modified_at=_naive_utc(item.modified_at),
                first_sequence=sequence,
                part_count=item.part_count,
                status=ImportFileStatus.UPLOADING.value,
            )
        )
        sequence += item.part_count
    return rows


@router.post("/import/joined/init", response_model=JoinedImportRead)
async def init_joined_import(
    payload: JoinedImportInit,
    options: ImportOptions = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Start an import that joins 2 to 20 files, in the order given, into one
    recording. Send each file's parts to ``/import/chunked/segment`` from its
    ``first_sequence``, then call ``/import/joined/finalize``."""
    enforce_legal_acceptance(current_user)
    total = _check_files(payload.files)
    recordings_dir = recordings_module.recordings_root_dir()
    # The parts, the files put back together and the joined audio all land in
    # the recordings volume.
    ensure_disk_headroom(str(recordings_dir), total, what="batch of recordings")

    name, recorded_at = _joined_name_and_date(payload, options, current_user)
    recording = Recording(
        name=name,
        title_user_edited=options.name is not None,
        audio_path=str(recordings_dir / f"{uuid4()}{JOINED_AUDIO_SUFFIX}"),
        status=RecordingStatus.UPLOADING,
        max_speakers=normalize_speaker_cap(options.max_speakers),
        transcription_language=options.transcription_language,
        user_id=current_user.id,
        last_activity_at=utc_now(),
    )
    if recorded_at is not None:
        recording.created_at = recorded_at
    db.add(recording)
    await db.flush()
    rows = _import_file_rows(recording.id, payload.files)
    db.add_all(rows)
    await link_import_tags(db, recording.id, current_user.id, options.tags or [])
    await db.commit()
    await db.refresh(recording)

    try:
        recordings_module.recording_upload_temp_dir(recording.id, create=True)
    except OSError as e:
        # As chunked init: no row that can never receive a part (issue #153).
        await db.delete(recording)
        await db.commit()
        raise sanitized_http_exception(
            logger=logger,
            status_code=503,
            client_message=(
                "Recording storage is not writable, so the import could not be "
                "started. An administrator should check the ownership of the "
                "directory bound to /app/data."
            ),
            log_message=(
                "Failed to create the joined import temp directory for recording "
                f"{recording.id}; the recordings storage is not writable."
            ),
            exc=e,
        )

    return _joined_read(recording, await load_import_files(db, recording.id))


def _files_arrived(temp_dir: Path, layout: list[tuple[int, int, int]]) -> list[bool]:
    """For each ``(first_sequence, part_count, size_bytes)``: every part is on
    disk, and together they are the file's size."""

    def arrived(first_sequence: int, part_count: int, size_bytes: int) -> bool:
        total = 0
        for sequence in range(first_sequence, first_sequence + part_count):
            try:
                total += (temp_dir / part_file_name(sequence)).stat().st_size
            except OSError:
                return False
        return total == size_bytes

    return [arrived(*item) for item in layout]


@router.post("/import/joined/finalize", response_model=JoinedImportRead)
async def finalize_joined_import(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Queue the join of every file whose parts all arrived. A file with parts
    missing is left out; with none complete, nothing is queued (400)."""
    recording = await _get_owned_recording(db, recording_id, current_user.id)
    if recording.status != RecordingStatus.UPLOADING:
        raise HTTPException(
            status_code=400, detail="Recording is not in uploading state"
        )
    rows = await load_import_files(db, recording.id)
    if not rows:
        raise HTTPException(
            status_code=409,
            detail="This import is not a join: finalize it with /import/chunked/finalize.",
        )

    temp_dir = recordings_module.recording_upload_temp_dir(recording.id)
    layout = [(row.first_sequence, row.part_count, row.size_bytes) for row in rows]
    # A stat per part: off the event loop, as a batch may hold hundreds.
    arrived = await asyncio.to_thread(_files_arrived, temp_dir, layout)
    if not any(arrived):
        raise HTTPException(status_code=400, detail=NOTHING_ARRIVED)
    for row, complete in zip(rows, arrived):
        row.status = (
            ImportFileStatus.UPLOADED.value
            if complete
            else ImportFileStatus.MISSING.value
        )
        row.detail = None if complete else FILE_NOT_UPLOADED_DETAIL
        db.add(row)

    # The join reads the parts by name; their rows would only hand them to
    # the chunk sweep meanwhile.
    await db.execute(
        delete(RecordingAudioChunk)
        .where(RecordingAudioChunk.recording_id == recording.id)
        .where(RecordingAudioChunk.source_kind == "import_part")
    )
    recording.status = RecordingStatus.QUEUED
    recording.client_status = ClientStatus.IDLE
    recording.processing_step = JOINING_FILES_STEP
    recording.file_size_bytes = sum(
        row.size_bytes for row, complete in zip(rows, arrived) if complete
    )
    db.add(recording)
    await db.commit()

    task = await dispatch_task(JOIN_TASK, args=[recording.id])
    recording.celery_task_id = task.id
    db.add(recording)
    await db.commit()
    from backend.models.task import register_task_ownership

    await register_task_ownership(db, task.id, recording.user_id)
    await db.refresh(recording)
    return _joined_read(recording, await load_import_files(db, recording.id))


@router.get("/{recording_id}/import-files", response_model=list[ImportFileRead])
async def list_import_files(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The files a joined import was made from, in order, with where each
    begins or why it was left out. Empty for any other recording."""
    recording = await _get_owned_recording(db, recording_id, current_user.id)
    return _file_reads(await load_import_files(db, recording.id))
