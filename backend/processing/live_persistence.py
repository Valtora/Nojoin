"""Database queries and provisional transcript writes for live transcription."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlmodel import col, func, select

from backend.models.pipeline import (
    ProcessingRunKind,
    RecordingAudioChunk,
    RecordingAudioWindowManifest,
    TranscriptUtteranceState,
)
from backend.models.transcript import Transcript
from backend.processing.pipeline_metrics import record_pipeline_metric
from backend.utils.audio_windows import (
    PROCESSED_ASR_WINDOW_STATUSES,
    WINDOW_ASR_STATUS_LIVE_PROCESSED,
    WINDOW_STATUS_LIVE_PROCESSED,
    mark_audio_windows_processed,
)
from backend.utils.canonical_pipeline import append_utterances_from_segments
from backend.utils.canonical_pipeline.live_compatibility import store_missing_lines
from backend.utils.capture_resume import load_resume_boundaries, mark_capture_intervals
from backend.utils.config_manager import is_meeting_edge_enabled
from backend.utils.meeting_brief import get_live_title_delay_minutes
from backend.utils.recording_audio_sync import lock_recording_audio
from backend.utils.speaker_names.live_suggestions import has_unnamed_live_labels
from backend.utils.speaker_names.preferences import (
    live_name_suggestions_enabled,
    owner_settings,
)
from backend.utils.transcript_settling import (
    CapturePublicationToken,
    load_capture_publication,
    publication_is_current,
    resolve_capture_settling_policy,
)

logger = logging.getLogger("backend.processing.live_transcribe")


@dataclass(frozen=True)
class LivePublicationResult:
    """Separate rejected work from accepted work that needs no follow-up."""

    accepted: bool
    dispatch_meeting_edge: bool = False
    queue_live_naming: bool = False
    # The owner's live title delay while the recording still has no gist, else 0.
    live_title_delay_minutes: int = 0


def _load_open_audio_windows(
    session, recording_id: int, up_to_sequence: int
) -> Sequence[RecordingAudioWindowManifest]:
    """The windows ending by ``up_to_sequence`` that the lane has not marked.

    A capture has a window for every few seconds of it, and all but the last
    few were marked by earlier runs. One that grew since is open again.
    """
    if not hasattr(session, "exec"):
        return []

    window = RecordingAudioWindowManifest
    try:
        return session.exec(
            select(window)
            .where(window.recording_id == recording_id)
            .where(window.asr_status != WINDOW_ASR_STATUS_LIVE_PROCESSED)
            .where(window.chunk_end_sequence <= up_to_sequence)
            .order_by(col(window.window_index))
        ).all()
    except Exception:  # noqa: BLE001 -- boundary: the live lane must keep transcribing when the manifest table is unreadable
        return []


def _load_processed_audio_reach(session, recording_id: int) -> Sequence[Any]:
    """How far the processed windows go: one row for each processed status.

    The database takes the furthest chunk and end, so a run does not load every
    window of the capture to find them.
    """
    if not hasattr(session, "exec"):
        return []

    window = RecordingAudioWindowManifest
    try:
        return session.exec(
            select(
                window.asr_status,
                func.max(window.chunk_end_sequence).label("chunk_end_sequence"),
                func.max(window.window_end_ms).label("window_end_ms"),
            )
            .where(window.recording_id == recording_id)
            .where(col(window.asr_status).in_(PROCESSED_ASR_WINDOW_STATUSES))
            .group_by(col(window.asr_status))
        ).all()
    except Exception:  # noqa: BLE001 -- boundary: the live lane must keep transcribing when the manifest table is unreadable
        return []


def _load_recording_audio_chunks(
    session, recording_id: int
) -> list[RecordingAudioChunk]:
    if not hasattr(session, "exec"):
        return []

    try:
        return session.exec(
            select(RecordingAudioChunk)
            .where(RecordingAudioChunk.recording_id == recording_id)
            .order_by(RecordingAudioChunk.sequence_no)
        ).all()
    except Exception:  # noqa: BLE001 -- boundary: the live lane must keep transcribing when the chunk table is unreadable
        return []


def _resolve_settling_policy(
    session: Any, transcript: Transcript | None, live_config: dict, *, stored: bool
) -> None:
    """Say how the episode's words are transcribed, and keep a copy if it needs one.

    A capture that settled its words before a pause and transcribes whole lines
    after it has none yet.
    """
    resolve_capture_settling_policy(
        transcript, device=live_config.get("_settling_device")
    )
    if stored and transcript is not None:
        store_missing_lines(session, transcript)


def _persist_live_run(
    *,
    recording_id: int,
    sequence: int,
    run: list[int],
    new_segments: list[dict],
    live_config: dict,
    live_config_hash: str,
    live_model_name: str,
    expected_token: CapturePublicationToken | None = None,
) -> LivePublicationResult:
    """Persist provisional live utterances and manifest coverage.

    Takes the audio lock and then the Transcript fence, the order Stop, pause and
    resume use; finalize holds both to its commit. Writes only while the capture is
    UPLOADING/PAUSED, so a late status flip rejects the result without advancing
    the obsolete lane checkpoint. Returns acceptance, whether to refresh
    Meeting Edge, whether a live naming check should be queued, and the owner's
    live title delay while the recording has no gist.
    """
    from backend.core.db import get_sync_session

    should_dispatch_meeting_edge = False
    should_queue_live_naming = False
    live_title_delay_minutes = 0
    session = get_sync_session()
    try:
        lock_recording_audio(session, recording_id)
        transcript, recording = load_capture_publication(session, recording_id)
        if publication_is_current(recording, transcript, expected_token):
            # A database session writes canonical lines. The lightweight stand-in
            # sessions some tests pass have no canonical store, so their lines
            # go to the projection.
            use_canonical_live_writes = hasattr(session, "exec") and hasattr(
                session, "execute"
            )
            _resolve_settling_policy(
                session, transcript, live_config, stored=use_canonical_live_writes
            )
            if new_segments:
                mark_capture_intervals(
                    new_segments, load_resume_boundaries(session, transcript)
                )
                _mark_pending_speakers(new_segments, live_config)
                if use_canonical_live_writes:
                    append_utterances_from_segments(
                        session,
                        recording_id=recording_id,
                        segments=new_segments,
                        run_kind=ProcessingRunKind.LIVE,
                        source="live",
                        state_override=TranscriptUtteranceState.PROVISIONAL,
                        trigger_source="worker",
                        config_hash=live_config_hash,
                        transcription_backend=str(
                            live_config.get("transcription_backend") or "whisper"
                        ),
                        model_metadata={
                            "model_name": live_model_name,
                            "chunk_start_sequence": run[0],
                            "chunk_end_sequence": run[-1],
                            "trigger_sequence": sequence,
                        },
                    )
                else:
                    from sqlalchemy.orm.attributes import flag_modified

                    transcript = recording.transcript
                    if transcript is not None:
                        transcript.segments = (transcript.segments or []) + new_segments
                        flag_modified(transcript, "segments")
                        session.add(transcript)

            if new_segments or live_config.get("_settling_public_changed"):
                user_settings = getattr(
                    getattr(recording, "user", None),
                    "settings",
                    None,
                )
                if user_settings is None and getattr(recording, "user_id", None):
                    from backend.models.user import User

                    user = session.get(User, recording.user_id)
                    user_settings = getattr(user, "settings", None) if user else None

                should_dispatch_meeting_edge = is_meeting_edge_enabled(user_settings)
                # Live labels exist only on canonical utterances.
                should_queue_live_naming = (
                    use_canonical_live_writes
                    and transcript is not None
                    and live_name_suggestions_enabled(user_settings)
                    and has_unnamed_live_labels(session, transcript)
                )
                if recording.gist is None:
                    live_title_delay_minutes = get_live_title_delay_minutes(
                        user_settings
                    )

            updated_manifest_rows = mark_audio_windows_processed(
                _load_open_audio_windows(session, recording_id, run[-1]),
                up_to_sequence=run[-1],
                status=WINDOW_STATUS_LIVE_PROCESSED,
            )
            for manifest_row in updated_manifest_rows:
                session.add(manifest_row)

            session.commit()

            if new_segments:
                record_pipeline_metric(
                    stage="live_segments_persisted",
                    recording_id=recording_id,
                    payload={
                        "sequence": sequence,
                        "segment_count": len(new_segments),
                        "first_segment_start_s": round(
                            min(segment["start"] for segment in new_segments),
                            3,
                        ),
                        "last_segment_end_s": round(
                            max(segment["end"] for segment in new_segments),
                            3,
                        ),
                    },
                    log=logger,
                )
            return LivePublicationResult(
                True,
                should_dispatch_meeting_edge,
                should_queue_live_naming,
                live_title_delay_minutes,
            )
    finally:
        session.close()
    return LivePublicationResult(False)


def live_naming_wanted_after_labels(recording_id: int) -> bool:
    """Whether a label write that changed lines leaves a label open to a name.

    A first introduction is usually published before its line has a label, so
    its publication finds nothing to name; the label write that follows is the
    first point a naming check can act on it.
    """
    from backend.core.db import get_sync_session

    session = get_sync_session()
    try:
        transcript, recording = load_capture_publication(
            session, recording_id, lock=False
        )
        return (
            transcript is not None
            and publication_is_current(recording, transcript, None)
            and live_name_suggestions_enabled(
                owner_settings(session, recording.user_id)
            )
            and has_unnamed_live_labels(session, transcript)
        )
    finally:
        session.close()


def _mark_pending_speakers(segments: list[dict], config: dict) -> None:
    """Mark whole-line CUDA text before its independent label step can cover it."""
    from backend.processing.live_diarization.setting import (
        live_speaker_labels_requested,
    )

    device = str(config.get("_settling_device") or "")
    if not device.startswith("cuda") or not live_speaker_labels_requested():
        return
    for segment in segments:
        if segment.get("speaker") != "UNKNOWN" or segment.get(
            "speaker_manually_edited"
        ):
            continue
        payload = dict(segment.get("confidence_payload") or {})
        payload["live_speaker_label"] = {
            "locked": False,
            "share": None,
            "diarisation_pending": True,
        }
        segment["confidence_payload"] = payload
