from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from uuid import uuid4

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
    put_in_place,
    read_wav_format,
)
from backend.utils.config_manager import config_manager
from backend.utils.import_audio_probe import (
    ffmpeg_failed_on_the_server,
    read_through,
)
from backend.utils.media_commands import FFMPEG
from backend.utils.recording_audio_registration import (
    ChunkStream,
    advance_recording_audio_cursor,
    register_recording_audio_chunk,
)
from backend.utils.recording_audio_sync import (
    STAGED_BROWSER_SEGMENT_SUFFIXES,
    STAGED_WAV_SUFFIX,
    TRANSCODE_FAILED_SUFFIX,
    build_recording_audio_chunk_fields,
)
from backend.utils.recording_storage import recording_upload_temp_dir

BROWSER_SOURCE_KIND = "browser"
# The least audio data a WAV holds for a second of speech, that of a telephone
# line: 8 kHz, one channel, 8 bits.
LEANEST_WAV_BYTES_PER_SECOND = 8_000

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


def _longest_segment_seconds(source: Path) -> float:
    """How much audio a segment may hold: ten minutes, or all a WAV has room for.

    The limit is there because compressed audio packs silence so tightly that a
    small upload can hold hours. A WAV cannot, whatever rate its header states.
    """
    if source.suffix not in {".wav", STAGED_WAV_SUFFIX}:
        return MAX_SEGMENT_SECONDS
    return max(
        MAX_SEGMENT_SECONDS, source.stat().st_size / LEANEST_WAV_BYTES_PER_SECOND
    )


def _run_ffmpeg_transcode(input_path: Path, output_path: Path) -> None:
    """Transcode a segment into the canonical stereo live-capture WAV.

    Raises ``BrowserAudioFormatError`` when ffmpeg cannot read the segment, and
    ``RuntimeError`` or ``OSError`` when the server stopped it, as a full disk
    does: the segment may be fine then.
    """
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
        # A second past the limit, so _refuse_unusable_segment can tell.
        "-t",
        str(int(_longest_segment_seconds(input_path)) + 1),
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
    if ffmpeg_failed_on_the_server(completed.returncode, error_output, [input_path]):
        raise RuntimeError(error_output)
    raise BrowserAudioFormatError(error_output)


def _refuse_unusable_segment(source: Path, wav_path: Path) -> None:
    """Raise on a transcoded segment with no audio, or more than one may hold."""
    # ffmpeg is content with a file that has headers and nothing else.
    read_wav_format(wav_path)
    second = BROWSER_LIVE_SAMPLE_RATE_HZ * BROWSER_LIVE_CHANNEL_COUNT
    second *= PCM_SAMPLE_WIDTH_BYTES
    limit = _longest_segment_seconds(source)
    # Half a second of allowance covers the WAV header.
    if wav_path.stat().st_size > (limit + 0.5) * second:
        raise BrowserAudioFormatError(
            f"The segment holds more than {limit:.0f} seconds of audio."
        )


def convert_segment(source: Path, wav_path: Path) -> None:
    """Write ``source`` as the canonical WAV ``wav_path``, which it may itself be.

    ``source`` is kept, as ``<sequence>.wave`` when ``wav_path`` takes its name.
    A FLAC is not: its WAV is sample for sample the same.

    Raises ``BrowserAudioFormatError`` when the audio cannot be read, whoever
    tries. Any other error leaves both files as they were, to be tried again.
    """
    if source.suffix == BROWSER_FLAC_SEGMENT_SUFFIX:
        decode_browser_flac_segment(source, wav_path)
        source.unlink(missing_ok=True)
        return
    # Renamed when it is whole: the live process looks for chunks by name. Each
    # conversion writes a file of its own, for Stop converts a segment the
    # worker may be converting at that moment.
    partial = partial_path(wav_path.with_name(f"{wav_path.name}.{uuid4().hex}"))
    kept = source.with_suffix(STAGED_WAV_SUFFIX) if source == wav_path else None
    # When a disk fails to deliver the rest of a file, ffmpeg converts what it
    # has and reports success. So the server reads it through first.
    read_through(source)
    try:
        _run_ffmpeg_transcode(source, partial)
        _refuse_unusable_segment(source, partial)
        put_in_place(partial, wav_path, keep_old_as=kept)
    finally:
        partial.unlink(missing_ok=True)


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

    convert_segment(raw_segment_path, wav_path)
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
