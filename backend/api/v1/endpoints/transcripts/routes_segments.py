import logging
from collections.abc import Collection

from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user, get_db
from backend.core.task_dispatch import dispatch_task
from backend.models.pipeline import SpeakerCorrectionScope
from backend.models.recording_public import TranscriptPublicRead
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing.pipeline_metrics import record_pipeline_metric
from backend.services.recording_access import (
    Access,
    RecordingGrant,
    require_person_in_reach,
    require_recording,
    resolve_grant,
)
from backend.utils.canonical_pipeline import (
    apply_compatibility_segment_replace,
    ensure_canonical_backfill,
    has_active_utterances,
)
from backend.utils.canonical_pipeline import (
    update_utterance_speaker as update_canonical_utterance_speaker,
)
from backend.utils.canonical_pipeline import (
    update_utterance_text as update_canonical_utterance_text,
)
from backend.utils.canonical_pipeline.guards import settling_required
from backend.utils.canonical_pipeline.live_compatibility import compatibility_segments
from backend.utils.canonical_pipeline.public_ids import SegmentIdConflictError
from backend.utils.config_manager import is_meeting_edge_enabled
from backend.utils.notes_save import notes_run_under_way
from backend.utils.transcript_change import change_sequence_bump

from ..edit_fence import FINAL_WORDS_ON_THEIR_WAY
from .edits import (
    AfterRevision,
    ChangesOnly,
    begin_edit,
    commit_edit,
    get_transcript_to_edit,
    require_lines_to_edit,
    run_change,
    whole_transcript,
)
from .helpers import (
    FindReplaceRequest,
    TranscriptSegmentSpeakerUpdate,
    TranscriptSegmentsUpdate,
    TranscriptSegmentTextUpdate,
    _apply_find_replace,
    _dispatch_meeting_edge_refresh,
    _get_owned_recording,
    _notes_busy_error,
    _require_recording_transcript_mutations_supported,
)
from .router import router

logger = logging.getLogger(__name__)


async def _apply_segment_replace(
    db: AsyncSession,
    *,
    recording_id: int,
    segments: list[dict],
    text_edit_ids: Collection[str] = (),
) -> None:
    """Replace the canonical segments; reused utterance ids are a 409."""
    try:
        await db.run_sync(
            lambda sync_session: apply_compatibility_segment_replace(
                sync_session,
                recording_id=recording_id,
                segments=segments,
                text_edit_ids=text_edit_ids,
            )
        )
    except SegmentIdConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _segment_learning_kwargs(grant: RecordingGrant) -> dict[str, bool] | None:
    """A moved line teaches the person's voiceprint only when the owner moved it.

    The meeting's speaker still learns from it. The owner's call stays as it
    was, with no keyword, so a worker older than this API still accepts it.
    """
    return None if grant.is_owner else {"teach_person": False}


@router.put("/{recording_id}/segments/{segment_index}")
async def update_segment_speaker(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    segment_index: int,
    update: TranscriptSegmentSpeakerUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    """
    Update the speaker for a specific transcript segment.
    Also updates the speaker embedding associations using the audio from this segment.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    await require_person_in_reach(
        db, recording, current_user.id, update.global_speaker_id
    )

    transcript = await get_transcript_to_edit(db, recording.id)

    if not transcript:
        raise HTTPException(status_code=404, detail="Transcript not found")

    _require_recording_transcript_mutations_supported(recording)

    edit = await begin_edit(db, recording, transcript)
    segments = await db.run_sync(compatibility_segments, transcript)

    if segment_index < 0 or segment_index >= len(segments):
        raise HTTPException(status_code=400, detail="Invalid segment index")

    await require_lines_to_edit(db, edit, segments)
    await db.run_sync(ensure_canonical_backfill, recording.id)
    if not edit.live:
        # Lines just built for an older transcript carry their identity here.
        segments = transcript.segments

    canonical_segment = dict(segments[segment_index])
    utterance_id = canonical_segment.get("id")
    if not utterance_id:
        raise HTTPException(
            status_code=409, detail="Canonical utterance identifier is unavailable"
        )

    new_speaker_name = update.new_speaker_name.strip()
    if not new_speaker_name:
        raise HTTPException(status_code=400, detail="Speaker name cannot be empty")

    utterance, _ = await run_change(
        db,
        lambda sync_session: update_canonical_utterance_speaker(
            sync_session,
            recording_id=recording.id,
            utterance_public_id=str(utterance_id),
            new_speaker_name=new_speaker_name,
            global_speaker_id=update.global_speaker_id,
            diarization_label=update.diarization_label,
            scope=SpeakerCorrectionScope.UTTERANCE_ONLY,
            actor_user_id=current_user.id,
        ),
    )
    await db.commit()
    start, end = utterance.start_ms / 1000.0, utterance.end_ms / 1000.0
    record_pipeline_metric(
        stage="speaker_correction_applied",
        recording_id=recording.id,
        payload={
            "correction_kind": "segment_speaker",
            "segment_index": segment_index,
            "utterance_id": utterance_id,
            "old_label": canonical_segment.get("speaker"),
            "new_label": utterance.speaker_label,
            "duration_s": round(end - start, 3),
        },
        log=logger,
    )
    await _dispatch_meeting_edge_refresh(
        recording.id,
        enabled=is_meeting_edge_enabled(getattr(current_user, "settings", None)),
    )

    try:
        target_speaker_id = utterance.recording_speaker_id
        if target_speaker_id is not None and end - start > 0.5:
            await dispatch_task(
                "backend.worker.tasks.update_speaker_embedding_task",
                args=[recording.id, start, end, target_speaker_id],
                kwargs=_segment_learning_kwargs(grant),
            )
    except Exception as e:  # noqa: BLE001 -- boundary: the embedding update is a courtesy; the speaker change was saved
        logger.error(f"Failed to dispatch embedding update task: {e}")

    return {"status": "success", "speaker": utterance.speaker_label}


@router.put(
    "/{recording_id}/segments/{segment_index}/text", response_model=TranscriptPublicRead
)
async def update_transcript_segment_text(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    segment_index: int,
    update: TranscriptSegmentTextUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    """
    Update the text content of a specific transcript segment.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording

    transcript = await get_transcript_to_edit(db, recording.id)

    if not transcript:
        raise HTTPException(status_code=404, detail="Transcript not found")

    _require_recording_transcript_mutations_supported(recording)

    edit = await begin_edit(db, recording, transcript)
    segments = await db.run_sync(compatibility_segments, transcript)

    if segment_index < 0 or segment_index >= len(segments):
        raise HTTPException(status_code=400, detail="Invalid segment index")

    await require_lines_to_edit(db, edit, segments)
    await db.run_sync(ensure_canonical_backfill, recording.id)
    if not edit.live:
        # Lines just built for an older transcript carry their identity here.
        segments = transcript.segments

    utterance_id = segments[segment_index].get("id")
    if not utterance_id:
        raise HTTPException(
            status_code=409, detail="Canonical utterance identifier is unavailable"
        )

    await run_change(
        db,
        lambda sync_session: update_canonical_utterance_text(
            sync_session,
            recording_id=recording.id,
            utterance_public_id=str(utterance_id),
            text=update.text,
            actor_user_id=current_user.id,
        ),
    )
    await commit_edit(db, edit)
    record_pipeline_metric(
        stage="transcript_text_correction_applied",
        recording_id=recording.id,
        payload={
            "segment_index": segment_index,
            "utterance_id": utterance_id,
            "text_chars": len(update.text),
        },
        log=logger,
    )
    await _dispatch_meeting_edge_refresh(
        recording.id,
        enabled=is_meeting_edge_enabled(getattr(current_user, "settings", None)),
    )
    return await whole_transcript(db, edit)


@router.post(
    "/{recording_id}/replace",
    response_model=TranscriptPublicRead,
)
async def find_and_replace(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    replace_request: FindReplaceRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
    changes_only: ChangesOnly = False,
    after_revision: AfterRevision = None,
):
    """
    Find and replace text across the entire transcript AND meeting notes.
    This ensures consistency between the diarized transcript and generated notes.

    A replacement that would change the notes is refused whole with 409
    ``notes_busy`` while a run is still to write them.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording

    transcript = await get_transcript_to_edit(db, recording.id)

    if not transcript:
        raise HTTPException(status_code=404, detail="Transcript not found")

    _require_recording_transcript_mutations_supported(recording)

    edit = await begin_edit(db, recording, transcript)

    find_text = replace_request.find_text
    replace_text = replace_request.replace_text
    case_sensitive = replace_request.case_sensitive
    use_regex = replace_request.use_regex

    if not find_text:
        raise HTTPException(status_code=400, detail="Find text cannot be empty")

    settling = settling_required(transcript)
    await require_lines_to_edit(db, edit, transcript.segments)
    # Replaced on a copy, so the stored lines are written once, with the rows.
    # A transcript whose lines are still to be built is replaced as it stands,
    # and they are built from the result.
    staged = transcript
    if settling or await db.run_sync(has_active_utterances, recording.id):
        segments = await db.run_sync(compatibility_segments, transcript)
        staged = Transcript(
            segments=[dict(segment) for segment in segments], notes=transcript.notes
        )
    before = [segment.get("text") for segment in staged.segments or []]
    notes_before = transcript.notes
    _apply_find_replace(staged, find_text, replace_text, case_sensitive, use_regex)
    if staged.notes != notes_before and await db.run_sync(
        notes_run_under_way, recording.id, transcript
    ):
        raise _notes_busy_error()
    # The lines this changed are the person's own edit, so they go through the
    # lock an earlier edit or replace left on them (issue #842).
    replaced_ids = {
        str(segment["id"])
        for segment, text in zip(staged.segments or [], before)
        if segment.get("id") and segment.get("text") != text
    }

    await db.run_sync(ensure_canonical_backfill, recording.id)
    await _apply_segment_replace(
        db,
        recording_id=recording.id,
        segments=[dict(segment) for segment in (staged.segments or [])],
        text_edit_ids=replaced_ids,
    )

    if staged is not transcript:
        transcript.notes = staged.notes

    db.add(transcript)
    await db.execute(change_sequence_bump(recording.id))
    changes = await commit_edit(
        db, edit, changes_only=changes_only, after_revision=after_revision
    )
    await _dispatch_meeting_edge_refresh(
        recording.id,
        enabled=is_meeting_edge_enabled(getattr(current_user, "settings", None)),
    )

    return changes or await whole_transcript(db, edit)


@router.put("/{recording_id}/segments", response_model=TranscriptPublicRead)
async def update_transcript_segments(
    recording_id: str,
    update: TranscriptSegmentsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    """
    Bulk update all segments of a transcript.
    Useful for Undo/Redo operations involving multiple segments.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording

    transcript = await get_transcript_to_edit(db, recording.id)

    if not transcript:
        raise HTTPException(status_code=404, detail="Transcript not found")

    _require_recording_transcript_mutations_supported(recording)

    edit = await begin_edit(db, recording, transcript)

    await require_lines_to_edit(db, edit, transcript.segments)
    await db.run_sync(ensure_canonical_backfill, recording.id)

    canonical_segments = [dict(segment) for segment in update.segments]
    current = await db.run_sync(compatibility_segments, transcript)
    if len(canonical_segments) == len(current) and not any(
        segment.get("id") for segment in canonical_segments
    ):
        for segment, line in zip(canonical_segments, current):
            segment["id"] = line.get("id")
    # Until then the final words keep a line changed by hand, and no other list.
    if (
        edit.in_processing
        and transcript.transcript_status != "completed"
        and {segment.get("id") for segment in canonical_segments}
        != {line.get("id") for line in current}
    ):
        raise HTTPException(status_code=409, detail=FINAL_WORDS_ON_THEIR_WAY)

    await _apply_segment_replace(
        db, recording_id=recording.id, segments=canonical_segments
    )

    await commit_edit(db, edit)
    await _dispatch_meeting_edge_refresh(
        recording.id,
        enabled=is_meeting_edge_enabled(getattr(current_user, "settings", None)),
    )

    return await whole_transcript(db, edit)
