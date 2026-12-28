"""Joining a stopped capture's stored segments into its master.

Either the whole join works, or the Stop fails with the rows and the recording
as they were, and every segment's audio still stored: nothing here commits.
"""

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

import backend.api.v1.endpoints.recordings as recordings_module
from backend.api.error_handling import sanitized_http_exception
from backend.models.pipeline import RecordingAudioChunk, RecordingAudioWindowManifest
from backend.models.recording import Recording
from backend.models.transcript import Transcript
from backend.utils.capture_resume import persist_resume_boundaries
from backend.utils.recording_audio_sync import sync_recording_audio_chunks_from_entries
from backend.utils.stored_capture_segments import (
    StoredSegments,
    ready_stored_segments,
    set_aside_damaged_segments,
    stored_wav_path,
)
from backend.utils.stored_paths import require_recording_path

from .capture_audio import BROWSER_CHUNK_SOURCE_KIND
from .constants import CAPTURE_NOT_SAVED_DETAIL, NO_READABLE_AUDIO_DETAIL

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JoinedCapture:
    audio_path: str
    duration_seconds: float
    chunk_rows: list[RecordingAudioChunk]
    segments: StoredSegments


async def join_capture(
    db: AsyncSession, recording: Recording, transcript: Transcript | None
) -> JoinedCapture:
    """Join the capture's segments, leaving out what is damaged.

    Raises the HTTP answer to a Stop that cannot be made: 409 while segments
    are still uploading, 400 with no audio that can be read, and 500 when the
    server could not read or write it, as on a full disk.
    """
    public_id = recording.public_id
    try:
        segments = await _ready_segments(db, recording.id)
        chunk_rows = await _reconciled_rows(db, recording.id, segments)
        persist_resume_boundaries(transcript, chunk_rows)
        audio_path = recordings_module._browser_master_output_path(recording)
        # Finding and reading thousands of segment files is blocking I/O, and the
        # API serves from a single event loop, so it runs on a worker thread.
        duration_seconds = await asyncio.to_thread(
            _write_master, [row.storage_path for row in chunk_rows], audio_path
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 -- boundary: whatever stops the join, the capture stays as it was and the Stop can be made again
        raise sanitized_http_exception(
            logger=logger,
            status_code=500,
            client_message=CAPTURE_NOT_SAVED_DETAIL,
            log_message=f"Failed to join the segments of recording {public_id}.",
            exc=exc,
        )
    return JoinedCapture(audio_path, duration_seconds, chunk_rows, segments)


def _write_master(segment_paths: list[str], audio_path: str) -> float:
    """Join the segments into the FLAC master. Returns its exact length.

    It is built from the canonical WAVs rather than from what the browser sent,
    so it is sample-exact whatever the client uploaded: joining the WebM
    segments of older clients overlapped every boundary by 60 ms and understated
    the duration by 3% (issue #417).
    """
    return recordings_module.write_browser_master_audio(
        [require_recording_path(path) for path in segment_paths],
        require_recording_path(audio_path),
    )


async def _ready_segments(db: AsyncSession, recording_id: int) -> StoredSegments:
    registered = await db.scalars(
        select(RecordingAudioChunk.sequence_no)
        .where(RecordingAudioChunk.recording_id == recording_id)
        .where(RecordingAudioChunk.source_kind == BROWSER_CHUNK_SOURCE_KIND)
    )
    segments = await asyncio.to_thread(
        ready_stored_segments,
        recordings_module.recording_upload_temp_dir(recording_id, create=False),
        registered.all(),
    )
    if not segments.readable:
        raise HTTPException(
            status_code=400,
            detail=(
                NO_READABLE_AUDIO_DETAIL
                if segments.left_out
                else "No valid segments found"
            ),
        )
    if segments.damaged:
        await _forget_damaged(db, recording_id, segments.damaged)
    return segments


async def _forget_damaged(
    db: AsyncSession, recording_id: int, sequences: Collection[int]
) -> None:
    """Drop damaged segments' rows, and every window, which are rebuilt without them."""
    await db.execute(
        delete(RecordingAudioChunk)
        .where(RecordingAudioChunk.recording_id == recording_id)
        .where(RecordingAudioChunk.source_kind == BROWSER_CHUNK_SOURCE_KIND)
        .where(RecordingAudioChunk.sequence_no.in_(list(sequences)))
    )
    await db.execute(
        delete(RecordingAudioWindowManifest)
        .where(RecordingAudioWindowManifest.recording_id == recording_id)
        .where(RecordingAudioWindowManifest.source_kind == BROWSER_CHUNK_SOURCE_KIND)
    )


async def _reconciled_rows(
    db: AsyncSession, recording_id: int, segments: StoredSegments
) -> list[RecordingAudioChunk]:
    """The rows of the segments to join, placed end to end, with no more to come."""
    temp_dir = recordings_module.recording_upload_temp_dir(recording_id, create=False)
    await db.run_sync(
        lambda session: sync_recording_audio_chunks_from_entries(
            session,
            recording_id=recording_id,
            source_kind=BROWSER_CHUNK_SOURCE_KIND,
            disk_entries=[
                (sequence, stored_wav_path(temp_dir, sequence))
                for sequence in segments.readable
            ],
        )
    )
    await recordings_module._sync_recording_audio_window_manifests(
        db,
        recording_id=recording_id,
        source_kind=BROWSER_CHUNK_SOURCE_KIND,
        seal_tail=True,
    )
    # Live registration stops here. A segment task still queued would otherwise
    # unseal every window this rebuild just sealed and reset its progress.
    await recordings_module._seal_recording_audio_cursor(db, recording_id=recording_id)
    chunk_rows = await recordings_module._list_recording_audio_chunks(
        db,
        recording_id=recording_id,
        source_kind=BROWSER_CHUNK_SOURCE_KIND,
    )
    missing = recordings_module._find_missing_chunk_sequences(chunk_rows)
    if set(missing) - segments.left_out:
        raise HTTPException(
            status_code=409,
            detail="Recording upload is still in progress; finalize after all segment uploads complete.",
        )
    return chunk_rows


def set_damaged_segments_aside(recording_id: int, segments: StoredSegments) -> None:
    """Rename the segments a committed Stop left out, and log every damaged one."""
    set_aside_damaged_segments(
        recordings_module.recording_upload_temp_dir(recording_id, create=False),
        recording_id,
        segments.damaged,
    )
    for stage, found in (
        ("segment_corrupt_skipped", segments.damaged),
        ("segment_kept_in_part", segments.cut_short),
    ):
        for sequence, reason in found.items():
            _record_damage(recording_id, sequence, stage, reason)


def _record_damage(recording_id: int, sequence: int, stage: str, reason: str) -> None:
    try:
        recordings_module.record_pipeline_metric(
            stage=stage,
            recording_id=recording_id,
            payload={"sequence": sequence, "error": reason},
            log=logger,
        )
    except Exception as exc:  # noqa: BLE001 -- boundary: metrics must never fail a stop
        logger.warning(
            "Failed to record the damage to segment %s of recording %s: %s",
            sequence,
            recording_id,
            exc,
        )
