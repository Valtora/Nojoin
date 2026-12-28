import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Optional
from uuid import uuid4

from fastapi import Depends, File, HTTPException, Query, Request, UploadFile
from pydantic import AfterValidator
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

import backend.api.v1.endpoints.recordings as recordings_module
from backend.api.deps import enforce_legal_acceptance, get_current_user, get_db
from backend.api.error_handling import sanitized_http_exception
from backend.core.task_dispatch import dispatch_task
from backend.models.pipeline import RecordingAudioChunk, RecordingAudioWindowManifest
from backend.models.recording import (
    ClientStatus,
    Recording,
    RecordingStatus,
    chosen_recording_name,
)
from backend.models.recording_public import RecordingPublicRead, serialize_recording
from backend.models.user import User
from backend.processing.speaker_cap import (
    MAX_SPEAKER_CAP,
    MIN_SPEAKER_CAP,
    normalize_speaker_cap,
)
from backend.utils.audio import concatenate_binary_files, get_audio_duration
from backend.utils.import_audio import KEEPING_AUDIO_STEP, MEDIA_CONTAINER_SUFFIXES
from backend.utils.import_batch import MAX_UPLOAD_PART_BYTES, normalize_import_tags
from backend.utils.languages import validate_transcription_language
from backend.utils.rate_limit import enforce_upload_concurrency
from backend.utils.recording_storage import RECORDING_UPLOAD_RETENTION_HOURS
from backend.utils.stored_paths import require_recording_path
from backend.utils.time import utc_now
from backend.utils.timezones import get_user_timezone_name
from backend.utils.upload_limit import (
    UPLOAD_LIMIT_LEGACY_RECORDING,
    ensure_disk_headroom,
    request_content_length,
    stream_and_validate_upload,
)

from .capture_queries import SegmentSequence
from .helpers import (
    _bootstrap_import_audio_windows,
    _find_missing_chunk_sequences,
    _get_owned_recording,
    _mark_recording_audio_chunks_failed,
    _mark_recording_upload_error,
    _recording_has_proxy,
    _sync_recording_audio_chunks_from_directory,
    generate_default_meeting_name,
    get_initial_proxy_path,
)
from .import_batch_helpers import (
    ensure_declared_part,
    ensure_single_file_upload,
    link_import_tags,
)
from .router import router

logger = logging.getLogger(__name__)

FINALIZE_FAILED_DETAIL = (
    "Nojoin could not put the uploaded file together, so import it again. The "
    f"server keeps the uploaded parts for {RECORDING_UPLOAD_RETENTION_HOURS} hours."
)

SUPPORTED_AUDIO_FORMATS = {
    ".wav",
    ".mp3",
    ".m4a",
    ".aac",
    ".webm",
    ".ogg",
    ".flac",
    ".mp4",
    ".wma",
    ".opus",
    *MEDIA_CONTAINER_SUFFIXES,
}


async def _queue_imported_audio(db: AsyncSession, recording: Recording) -> None:
    """Queue ``keep_imported_audio_task`` for a stored upload.

    The task keeps only the upload's audio, then queues processing and the
    playback proxy itself.
    """
    task = await dispatch_task(
        "backend.worker.tasks.keep_imported_audio_task", args=[recording.id]
    )
    recording.celery_task_id = task.id
    db.add(recording)
    await db.commit()
    from backend.models.task import register_task_ownership

    await register_task_ownership(db, task.id, recording.user_id)


def _optional_transcription_language(value: Optional[str]) -> Optional[str]:
    return None if value is None else validate_transcription_language(value)


@dataclass
class ImportOptions:
    """Shared query parameters for the import routes.

    Bundled into one dependency so both handlers stay within the argument
    limit and so a new import-time option only has to be added in one place.
    """

    # Trimmed, and None when blank. A name given here is the user's choice, so
    # the AI title does not replace it (issue #837). Omit it to name the
    # recording after the file, which the AI title then replaces.
    name: Annotated[
        Optional[str],
        Query(description="Custom name for the recording"),
        AfterValidator(chosen_recording_name),
    ] = None
    recorded_at: Optional[datetime] = Query(
        None, description="Original recording timestamp"
    )
    max_speakers: Optional[int] = Query(
        None,
        ge=MIN_SPEAKER_CAP,
        le=MAX_SPEAKER_CAP,
        description=(
            "Optional upper bound on the number of speakers. Omit for "
            "auto-detect, which is the default."
        ),
    )
    # Validated like PATCH and reprocess, so a refusal is the same 422.
    transcription_language: Annotated[
        Optional[str],
        Query(
            description=(
                "The language to transcribe in: auto or a listed code. Omit to "
                "follow the owner's setting, which is the default."
            ),
        ),
        AfterValidator(_optional_transcription_language),
    ] = None
    # Repeated: ?tag=Weekly&tag=Sales. Each is the user's tag of that name,
    # created when they have none (#993).
    tags: Annotated[
        Optional[list[str]],
        Query(
            alias="tag",
            description=(
                "Tags to put on the recording, by name. A name you have no tag "
                "for creates one. At most 20."
            ),
        ),
        AfterValidator(normalize_import_tags),
    ] = None


@router.post("/import", response_model=RecordingPublicRead)
async def import_audio(
    request: Request,
    file: UploadFile = File(...),
    options: ImportOptions = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Import an external audio recording (e.g., from Zoom, Teams, Google Meet).
    Supports: WAV, MP3, M4A, AAC, WebM, OGG, FLAC, MP4, WMA, Opus, and the audio
    track of MKV, MKA, MOV, AVI, M4V, TS, MTS, MPG, MPEG and 3GP files. Only the
    audio is stored (``keep_imported_audio_task``).
    """
    enforce_legal_acceptance(current_user)
    file_ext = os.path.splitext(file.filename)[1].lower() if file.filename else ""
    if file_ext not in SUPPORTED_AUDIO_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported audio format '{file_ext}'. Supported formats: {', '.join(sorted(SUPPORTED_AUDIO_FORMATS))}",
        )

    recordings_dir = recordings_module.recordings_root_dir()
    unique_filename = f"{uuid4()}{file_ext}"
    file_path = str(recordings_dir / unique_filename)

    # The limits /upload has: a refusal before writing when the volume would be
    # left nearly full, at most two single-request uploads at once per user
    # (one count across both routes), and a size cap. Larger files go through
    # the chunked import, as the web app's do.
    ensure_disk_headroom(
        str(recordings_dir), request_content_length(request), what="recording"
    )
    async with enforce_upload_concurrency(
        request, "upload_recording", str(current_user.id), 2
    ):
        try:
            await stream_and_validate_upload(
                file=file,
                dest_path=file_path,
                max_size=UPLOAD_LIMIT_LEGACY_RECORDING,
            )
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: the partial file is removed by the stream helper and the failure becomes one sanitised 500
            raise sanitized_http_exception(
                logger=logger,
                status_code=500,
                client_message="Failed to save the uploaded recording.",
                log_message=f"Failed to persist imported audio '{file.filename}'.",
                exc=e,
            )

    file_stats = os.stat(file_path)

    duration = 0.0
    try:
        duration = get_audio_duration(file_path)
    except Exception as e:  # noqa: BLE001 -- boundary: the duration is cosmetic; ffprobe failures must not fail the import
        logger.warning(f"Failed to get duration: {e}")

    if options.name:
        recording_name = options.name
    else:
        recording_name = os.path.splitext(file.filename)[0] if file.filename else ""
        if not recording_name or recording_name == "blob":
            recording_name = generate_default_meeting_name(
                get_user_timezone_name(current_user.settings)
            )

    recording = Recording(
        name=recording_name,
        title_user_edited=options.name is not None,
        proxy_path=get_initial_proxy_path(file_path),
        audio_path=file_path,
        file_size_bytes=file_stats.st_size,
        duration_seconds=duration,
        status=RecordingStatus.QUEUED,
        processing_step=KEEPING_AUDIO_STEP,
        max_speakers=normalize_speaker_cap(options.max_speakers),
        transcription_language=options.transcription_language,
        user_id=current_user.id,
    )

    recorded_at = options.recorded_at
    if recorded_at:
        # Ensure naive UTC datetime for database compatibility
        if recorded_at.tzinfo is not None:
            recorded_at = recorded_at.astimezone(timezone.utc).replace(tzinfo=None)
        recording.created_at = recorded_at

    db.add(recording)
    await db.flush()
    await link_import_tags(db, recording.id, current_user.id, options.tags or [])
    await db.commit()
    await db.refresh(recording)

    await _bootstrap_import_audio_windows(
        db,
        recording_id=recording.id,
        audio_path=file_path,
    )
    await db.commit()

    await _queue_imported_audio(db, recording)

    return serialize_recording(recording, has_proxy=_recording_has_proxy(recording))


@router.post("/import/chunked/init", response_model=RecordingPublicRead)
async def init_chunked_import(
    filename: str = Query(..., description="Original filename with extension"),
    options: ImportOptions = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Initialize a chunked import for large files.

    Only this step needs the terms accepted (#1004): an import already started
    sends its parts and finalizes as before.
    """
    enforce_legal_acceptance(current_user)
    file_ext = os.path.splitext(filename)[1].lower()
    if file_ext not in SUPPORTED_AUDIO_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported audio format '{file_ext}'. Supported formats: {', '.join(sorted(SUPPORTED_AUDIO_FORMATS))}",
        )

    unique_filename = f"{uuid4()}{file_ext}"
    file_path = str(recordings_module.recordings_root_dir() / unique_filename)

    if options.name:
        recording_name = options.name
    else:
        recording_name = os.path.splitext(filename)[0]
        if not recording_name:
            recording_name = generate_default_meeting_name(
                get_user_timezone_name(current_user.settings)
            )

    recording = Recording(
        name=recording_name,
        title_user_edited=options.name is not None,
        proxy_path=get_initial_proxy_path(file_path),
        audio_path=file_path,
        status=RecordingStatus.UPLOADING,
        max_speakers=normalize_speaker_cap(options.max_speakers),
        transcription_language=options.transcription_language,
        user_id=current_user.id,
        # Moved on by every part, so an import whose page went away can be told
        # from one still uploading (import_looks_stalled, issue #569).
        last_activity_at=utc_now(),
    )

    recorded_at = options.recorded_at
    if recorded_at:
        if recorded_at.tzinfo is not None:
            recorded_at = recorded_at.astimezone(timezone.utc).replace(tzinfo=None)
        recording.created_at = recorded_at

    db.add(recording)
    await db.flush()
    await link_import_tags(db, recording.id, current_user.id, options.tags or [])
    await db.commit()
    await db.refresh(recording)

    # The row is already committed, so a filesystem failure here would otherwise
    # leave a permanent UPLOADING record that never receives a byte -- one per
    # retry (issue #153). Roll it back and report the cause instead.
    try:
        recordings_module.recording_upload_temp_dir(recording.id, create=True)
    except OSError as e:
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
                "Failed to create the chunked import temp directory for recording "
                f"{recording.id}; the recordings storage is not writable."
            ),
            exc=e,
        )

    return serialize_recording(recording, has_proxy=_recording_has_proxy(recording))


@router.post("/import/chunked/segment")
async def upload_chunked_segment(  # noqa: PLR0913 - FastAPI dependencies are parameters
    request: Request,
    recording_id: str,
    sequence: SegmentSequence,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Upload one part of a chunked import, at most 15 MB. A part sent again
    replaces the first.
    """
    recording = await _get_owned_recording(db, recording_id, current_user.id)

    if recording.status != RecordingStatus.UPLOADING:
        raise HTTPException(
            status_code=400, detail="Recording is not in uploading state"
        )

    await ensure_declared_part(db, recording, sequence)

    recording_temp_dir = recordings_module.recording_upload_temp_dir(
        recording.id, create=True
    )
    ensure_disk_headroom(
        str(recording_temp_dir), request_content_length(request), what="recording"
    )

    filename = os.path.basename(f"{int(sequence)}.part")
    segment_path = recording_temp_dir / filename

    # The web app sends one part at a time. A few at once lets another client,
    # or a second tab importing another file, overlap.
    async with enforce_upload_concurrency(
        request, "import_part", str(current_user.id), 5
    ):
        try:
            # A part that is refused or cut short leaves an earlier copy of it.
            await stream_and_validate_upload(
                file=file,
                dest_path=str(segment_path),
                max_size=MAX_UPLOAD_PART_BYTES,
            )
            await _sync_recording_audio_chunks_from_directory(
                db,
                recording_id=recording.id,
                source_kind="import_part",
                suffix=".part",
            )
            recording.last_activity_at = utc_now()
            db.add(recording)
            await db.commit()
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: a part that did not arrive or was not recorded becomes one sanitised 500, and the client sends it again
            raise sanitized_http_exception(
                logger=logger,
                status_code=500,
                client_message="Failed to save the uploaded segment.",
                log_message=f"Failed to save chunked import segment {sequence} for recording {recording_id}.",
                exc=e,
            )

    return {"status": "received", "segment": sequence}


@router.post("/import/chunked/finalize", response_model=RecordingPublicRead)
async def finalize_chunked_import(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Finalize a chunked import, reassemble the file, and trigger processing.
    """
    recording = await _get_owned_recording(db, recording_id, current_user.id)
    await ensure_single_file_upload(db, recording)

    await _sync_recording_audio_chunks_from_directory(
        db,
        recording_id=recording.id,
        source_kind="import_part",
        suffix=".part",
    )
    chunk_rows = await recordings_module._list_recording_audio_chunks(
        db,
        recording_id=recording.id,
        source_kind="import_part",
    )
    if not chunk_rows:
        raise HTTPException(status_code=400, detail="No valid segments found")

    missing_sequences = _find_missing_chunk_sequences(chunk_rows)
    if missing_sequences:
        raise HTTPException(
            status_code=409,
            detail="Recording upload is still in progress; finalize after all segment uploads complete.",
        )

    # Read before anything can fail: after a failed flush the session has to be
    # rolled back, and that expires every attribute of the recording.
    recording_pk = recording.id
    assembled_path = recording.audio_path
    try:
        segment_paths = [require_recording_path(row.storage_path) for row in chunk_rows]
        # A worker thread copies the parts: a video import runs to gigabytes,
        # and every other request waits while the event loop is copying.
        await asyncio.to_thread(
            concatenate_binary_files,
            segment_paths,
            require_recording_path(recording.audio_path),
        )

        file_stats = os.stat(recording.audio_path)
        recording.file_size_bytes = file_stats.st_size

        try:
            recording.duration_seconds = await asyncio.to_thread(
                get_audio_duration, recording.audio_path
            )
        except Exception as e:  # noqa: BLE001 -- boundary: the duration is cosmetic; ffprobe failures must not fail the import
            logger.warning(f"Failed to get duration: {e}")

        await db.execute(
            delete(RecordingAudioChunk)
            .where(RecordingAudioChunk.recording_id == recording.id)
            .where(RecordingAudioChunk.source_kind == "import_part")
        )
        await db.execute(
            delete(RecordingAudioWindowManifest)
            .where(RecordingAudioWindowManifest.recording_id == recording.id)
            .where(RecordingAudioWindowManifest.source_kind == "import_part")
        )
        await _bootstrap_import_audio_windows(
            db,
            recording_id=recording.id,
            audio_path=recording.audio_path,
        )
    except HTTPException as exc:
        # Marked failed before its files go, as in the branch below, so a
        # commit that fails keeps the parts its chunk rows still name.
        await _mark_recording_upload_error(db, recording, str(exc.detail))
        recordings_module.delete_recording_artifacts(
            recording_id=recording_pk,
            audio_path=assembled_path,
            proxy_path=None,
            logger=logger,
        )
        raise
    except Exception as e:  # noqa: BLE001 -- boundary: any failure to assemble the upload is recorded on the recording and reported
        await db.rollback()
        failed_root: Path | None = None
        try:
            failed_root = recordings_module.move_recording_upload_to_failed(
                recording_pk, logger=logger
            )
        except Exception as move_error:  # noqa: BLE001 -- boundary: the move is cleanup; the original error is what the client needs
            logger.error(
                f"Failed to move failed chunked upload to failed dir: {move_error}"
            )

        await _mark_recording_audio_chunks_failed(
            db,
            recording_id=recording_pk,
            failed_root=failed_root,
        )
        await db.commit()

        # Remove only the partial master; the segments stay behind (in
        # failed/ after a successful move, or in temp/<id>/ if the move
        # failed) for the 24-hour chunk sweep the rows above rely on.
        recordings_module.delete_recording_artifacts(
            recording_id=None,
            audio_path=assembled_path,
            proxy_path=None,
            logger=logger,
        )
        await db.refresh(recording)
        await _mark_recording_upload_error(db, recording, FINALIZE_FAILED_DETAIL)

        raise sanitized_http_exception(
            logger=logger,
            status_code=500,
            client_message=FINALIZE_FAILED_DETAIL,
            log_message=f"Failed to finalize chunked import for recording {recording_id}.",
            exc=e,
        )

    recording.status = RecordingStatus.QUEUED
    recording.client_status = ClientStatus.IDLE
    recording.processing_step = KEEPING_AUDIO_STEP

    db.add(recording)
    await db.commit()
    await db.refresh(recording)

    await _queue_imported_audio(db, recording)

    return serialize_recording(recording, has_proxy=_recording_has_proxy(recording))


@router.post("/upload", response_model=RecordingPublicRead)
async def upload_recording(
    request: Request,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Upload a new audio recording.
    """
    enforce_legal_acceptance(current_user)
    file_ext = os.path.splitext(file.filename)[1].lower() if file.filename else ""
    if not file_ext:
        file_ext = ".wav"

    if file_ext not in SUPPORTED_AUDIO_FORMATS and file_ext != ".wav":
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported audio format '{file_ext}'. Supported formats: {', '.join(sorted(SUPPORTED_AUDIO_FORMATS))}",
        )

    recordings_dir = recordings_module.recordings_root_dir()
    unique_filename = f"{uuid4()}{file_ext}"
    file_path = str(recordings_dir / unique_filename)

    ensure_disk_headroom(
        str(recordings_dir), request_content_length(request), what="recording"
    )
    async with enforce_upload_concurrency(
        request, "upload_recording", str(current_user.id), 2
    ):
        try:
            await stream_and_validate_upload(
                file=file,
                dest_path=file_path,
                max_size=UPLOAD_LIMIT_LEGACY_RECORDING,
            )
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001 -- boundary: any failure to store the file becomes one sanitised 500
            raise sanitized_http_exception(
                logger=logger,
                status_code=500,
                client_message="Failed to save the uploaded recording.",
                log_message=f"Failed to persist uploaded recording '{file.filename}'.",
                exc=e,
            )

    try:
        recordings_module._enforce_lossy_audio_bitrate_floor(file_path)
    except HTTPException:
        if os.path.exists(file_path):
            os.remove(file_path)
        raise

    file_stats = os.stat(file_path)

    duration = 0.0
    try:
        duration = recordings_module.get_audio_duration(file_path)
    except Exception as e:  # noqa: BLE001 -- boundary: the duration is cosmetic; ffprobe failures must not fail the upload
        logger.warning(f"Failed to get duration: {e}")

    name = os.path.splitext(file.filename)[0]
    if name == "blob":  # Common default name from blobs
        name = generate_default_meeting_name(
            get_user_timezone_name(current_user.settings)
        )

    recording = Recording(
        name=name,
        proxy_path=get_initial_proxy_path(file_path),
        audio_path=file_path,
        file_size_bytes=file_stats.st_size,
        duration_seconds=duration,
        status=RecordingStatus.QUEUED,
        processing_step=KEEPING_AUDIO_STEP,
        user_id=current_user.id,
    )

    db.add(recording)
    await db.commit()
    await db.refresh(recording)

    await _queue_imported_audio(db, recording)

    return serialize_recording(recording, has_proxy=_recording_has_proxy(recording))
