from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from backend.celery_app import celery_app
from backend.core.db import get_sync_session
from backend.processing.browser_live_audio import (
    BROWSER_LIVE_CHANNEL_COUNT,
    BROWSER_LIVE_MICROPHONE_CHANNEL_INDEX,
    BROWSER_LIVE_SAMPLE_RATE_HZ,
    BROWSER_LIVE_SYSTEM_CHANNEL_INDEX,
)
from backend.processing.live_transcribe import transcribe_segment_live_task
from backend.processing.pipeline_metrics import record_pipeline_metric
from backend.utils.browser_capture_audio import (
    BROWSER_FLAC_SEGMENT_SUFFIX,
    MAX_SEGMENT_SECONDS,
    PCM_SAMPLE_WIDTH_BYTES,
    BrowserAudioFormatError,
    decode_browser_flac_segment,
    partial_path,
)
from backend.utils.config_manager import config_manager
from backend.utils.media_commands import FFMPEG
from backend.utils.recording_audio_registration import (
    ChunkStream,
    advance_recording_audio_cursor,
    register_recording_audio_chunk,
)
from backend.utils.recording_audio_sync import (
    STAGED_BROWSER_SEGMENT_SUFFIXES,
    TRANSCODE_FAILED_SUFFIX,
    build_recording_audio_chunk_fields,
)
from backend.utils.recording_storage import recording_upload_temp_dir

BROWSER_SOURCE_KIND = "browser"

logger = logging.getLogger(__name__)


# Neither creates the capture's folder: a transcode queued before a Discard
# would bring a discarded folder back (issue #869).
def _transcode_failed_marker_path(recording_id: int, sequence: int) -> Path:
    return (
        recording_upload_temp_dir(recording_id, create=False)
        / f"{sequence}{TRANSCODE_FAILED_SUFFIX}"
    )


def _wav_segment_path(recording_id: int, sequence: int) -> Path:
    return recording_upload_temp_dir(recording_id, create=False) / f"{sequence}.wav"


def _recording_exists(recording_id: int) -> bool:
    """Whether the recording is still there. Discard deletes it, then its folder.

    A database error counts as the recording being there, so a genuine failure
    is still recorded.
    """
    from backend.models.recording import Recording

    session = get_sync_session()
    try:
        return session.get(Recording, recording_id) is not None
    except SQLAlchemyError:
        return True
    finally:
        session.close()


def _skip_discarded(recording_id: int, sequence: int) -> dict:
    logger.info(
        "Segment transcode for recording %s segment %s stopped: the recording "
        "was discarded",
        recording_id,
        sequence,
    )
    return {"status": "skipped", "segment": sequence}


def _locate_staged_browser_segment(recording_id: int, sequence: int) -> Path | None:
    temp_dir = recording_upload_temp_dir(recording_id, create=False)
    if not temp_dir.exists():
        return None

    for suffix in sorted(STAGED_BROWSER_SEGMENT_SUFFIXES):
        candidate = temp_dir / f"{sequence}{suffix}"
        if candidate.exists():
            return candidate
    return None


def _run_ffmpeg_transcode(input_path: Path, output_path: Path) -> None:
    """Transcode browser WebM/Ogg into canonical stereo live-capture WAV."""
    command = [
        *FFMPEG,
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(input_path),
        "-ar",
        str(BROWSER_LIVE_SAMPLE_RATE_HZ),
        "-ac",
        str(BROWSER_LIVE_CHANNEL_COUNT),
        # A second past the limit, so _refuse_long_segment can tell.
        "-t",
        str(MAX_SEGMENT_SECONDS + 1),
        "-f",
        "wav",
        "-y",
        str(output_path),
    ]
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode == 0:
        return

    error_output = completed.stderr.strip() or completed.stdout.strip()
    if not error_output:
        error_output = f"ffmpeg exited with status {completed.returncode}"
    raise RuntimeError(error_output)


def _refuse_long_segment(wav_path: Path) -> None:
    """Raise on a transcoded segment longer than a segment may be."""
    second = BROWSER_LIVE_SAMPLE_RATE_HZ * BROWSER_LIVE_CHANNEL_COUNT
    second *= PCM_SAMPLE_WIDTH_BYTES
    # Half a second of allowance covers the WAV header.
    if wav_path.stat().st_size > (MAX_SEGMENT_SECONDS + 0.5) * second:
        raise BrowserAudioFormatError(
            f"The segment holds more than {MAX_SEGMENT_SECONDS} seconds of audio."
        )


def transcode_staged_browser_segment(recording_id: int, sequence: int) -> Path:
    failure_marker = _transcode_failed_marker_path(recording_id, sequence)
    wav_path = _wav_segment_path(recording_id, sequence)
    raw_segment_path = _locate_staged_browser_segment(recording_id, sequence)

    if raw_segment_path is None:
        if wav_path.exists():
            return wav_path
        raise FileNotFoundError(
            f"No staged browser segment found for recording {recording_id} sequence {sequence}"
        )

    if raw_segment_path.suffix == BROWSER_FLAC_SEGMENT_SUFFIX:
        decode_browser_flac_segment(raw_segment_path, wav_path)
        raw_segment_path.unlink(missing_ok=True)
    else:
        # Renamed when it is whole: the live process looks for chunks by name.
        partial = partial_path(wav_path)
        try:
            _run_ffmpeg_transcode(raw_segment_path, partial)
            _refuse_long_segment(partial)
            partial.replace(wav_path)
        finally:
            partial.unlink(missing_ok=True)
    try:
        failure_marker.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning(
            "Failed to remove transcode marker %s: %s",
            failure_marker,
            exc,
        )

    return wav_path


def _advance_past_failed_segment(recording_id: int, temp_dir: Path) -> None:
    """Let chunks that arrived after a failed segment reach the live lane."""
    session = get_sync_session()
    try:
        advance_recording_audio_cursor(
            session, ChunkStream(recording_id, BROWSER_SOURCE_KIND, temp_dir)
        )
        session.commit()
    except Exception as exc:  # noqa: BLE001 -- boundary: the failure is already recorded, and finalize's rebuild places every chunk regardless
        session.rollback()
        logger.warning(
            "Failed to advance the chunk cursor past failed segment for recording %s: %s",
            recording_id,
            exc,
        )
    finally:
        session.close()


def _record_transcode_failure(
    recording_id: int, sequence: int, exc: Exception, raw_segment_path: Path | None
) -> dict:
    """Mark a failed transcode, so the cursor and finalize can pass its sequence."""
    failure_marker = _transcode_failed_marker_path(recording_id, sequence)
    wav_path = _wav_segment_path(recording_id, sequence)
    try:
        failure_marker.parent.mkdir(parents=True, exist_ok=True)
        failure_marker.write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
    except OSError as marker_error:
        logger.warning(
            "Failed to write transcode failure marker %s: %s",
            failure_marker,
            marker_error,
        )

    try:
        record_pipeline_metric(
            stage="segment_transcode_failed",
            recording_id=recording_id,
            payload={
                "sequence": sequence,
                "input_path": str(raw_segment_path)
                if raw_segment_path is not None
                else None,
                "output_path": str(wav_path),
                "error": str(exc),
            },
            log=logger,
        )
    except Exception as metric_error:  # noqa: BLE001 -- boundary: metrics must never mask the transcode failure being recorded
        logger.warning(
            "Failed to record transcode failure metric for recording %s segment %s: %s",
            recording_id,
            sequence,
            metric_error,
        )

    logger.warning(
        "Segment transcode failed for recording %s segment %s: %s",
        recording_id,
        sequence,
        exc,
    )
    _advance_past_failed_segment(recording_id, failure_marker.parent)
    return {"status": "failed", "segment": sequence}


@celery_app.task
def transcode_segment_task(recording_id: int, sequence: int):
    if not _recording_exists(recording_id):
        return _skip_discarded(recording_id, sequence)
    wav_path = _wav_segment_path(recording_id, sequence)
    raw_segment_path = _locate_staged_browser_segment(recording_id, sequence)

    try:
        transcode_staged_browser_segment(recording_id, sequence)
        logger.info(
            (
                "Browser segment transcoded for recording %s segment %s: "
                "sample_rate_hz=%s channel_count=%s system_channel=%s microphone_channel=%s"
            ),
            recording_id,
            sequence,
            BROWSER_LIVE_SAMPLE_RATE_HZ,
            BROWSER_LIVE_CHANNEL_COUNT,
            BROWSER_LIVE_SYSTEM_CHANNEL_INDEX,
            BROWSER_LIVE_MICROPHONE_CHANNEL_INDEX,
        )

        fields = build_recording_audio_chunk_fields(
            sequence=sequence,
            source_kind=BROWSER_SOURCE_KIND,
            storage_path=wav_path,
        )
        session = get_sync_session()
        try:
            registered = register_recording_audio_chunk(
                session,
                ChunkStream(recording_id, BROWSER_SOURCE_KIND, wav_path.parent),
                sequence=sequence,
                storage_path=wav_path,
                fields=fields,
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        if registered is not None and config_manager.get("enable_live_transcription"):
            try:
                transcribe_segment_live_task.delay(recording_id, sequence)
            except Exception as exc:  # noqa: BLE001 -- boundary: live transcription is best-effort; the transcoded segment is still stored
                logger.warning(
                    "Failed to dispatch live transcription after transcode for recording %s segment %s: %s",
                    recording_id,
                    sequence,
                    exc,
                )

        return {"status": "received", "segment": sequence}
    except Exception as exc:  # noqa: BLE001 -- boundary: any transcode failure is cleaned up, marked and answered as failed
        try:
            if wav_path.exists():
                wav_path.unlink()
        except OSError as cleanup_error:
            logger.warning(
                "Failed to remove partial WAV segment %s after transcode failure: %s",
                wav_path,
                cleanup_error,
            )

        if not _recording_exists(recording_id):
            # Discarded mid-transcode: no marker, and no folder written back.
            return _skip_discarded(recording_id, sequence)
        return _record_transcode_failure(recording_id, sequence, exc, raw_segment_path)
