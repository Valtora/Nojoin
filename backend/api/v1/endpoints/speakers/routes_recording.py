import logging
import re
import uuid
from typing import List, Optional

from fastapi import Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified
from sqlmodel import select

import backend.api.v1.endpoints.speakers as speakers_module
from backend.api.deps import get_current_user, get_db
from backend.models.pipeline import SpeakerCorrectionEventType, SpeakerCorrectionScope
from backend.models.recording import Recording
from backend.models.recording_public import (
    RecordingPublicRead,
    RecordingSpeakerPublicRead,
    serialize_recording,
    serialize_recording_speaker,
)
from backend.models.speaker import GlobalSpeaker, RecordingSpeaker
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.processing.embedding import (
    LibraryVoiceprintUpdate,
    judge_drift,
    lock_blocks_user_link,
    offer_linked_voiceprint,
)
from backend.services.recording_access import (
    Access,
    RecordingGrant,
    get_recording_for,
    people_in_reach,
    require_recording,
    resolve_grant,
    viewer_owns_library,
)
from backend.utils.canonical_pipeline import (
    list_merged_recording_speakers,
    record_recording_speaker_corrections,
    unmerge_recording_speaker,
    update_recording_speaker_identity,
)
from backend.utils.canonical_pipeline.guards import settling_required
from backend.utils.canonical_pipeline.notes_propagation import (
    propagate_speaker_rename_to_notes,
)
from backend.utils.speaker_name_suggestions import (
    supersede_pending_transcript_speaker_suggestions,
)
from backend.utils.speaker_names.events import (
    UserNameAct,
    record_user_link,
    record_user_name_events,
)
from backend.utils.speaker_names.placeholder import is_placeholder_speaker_name
from backend.utils.speaker_names.sources import SOURCE_USER
from backend.utils.transcript_change import change_sequence_bump

from .helpers import (
    MergedRecordingSpeakerRead,
    MergeRequestLabels,
    SpeakerColorUpdate,
    SpeakerSplitRequest,
    SpeakerUpdate,
    _canonical_transcript_writes_enabled,
    _flag_notes_if_lines_cross_background,
    _get_owned_recording,
    _load_segments_for_speaker_work,
    _mark_pending_speaker_suggestions_superseded,
    _merge_local_speakers,
    _persist_segments_for_speaker_work,
    _recording_transcript,
    _require_recording_speaker_mutations_supported,
    _serialize_recording_speakers,
    _speaker_is_background,
)
from .router import router

logger = logging.getLogger(__name__)

BACKGROUND_PROMOTE_DETAIL = "Restore this speaker before adding it to People."


@router.put(
    "/recordings/{recording_id}", response_model=List[RecordingSpeakerPublicRead]
)
async def update_recording_speaker(
    recording_id: str,
    update: SpeakerUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    """Rename a recording's speaker from the web app."""
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    return await apply_recording_speaker_update(
        recording_id,
        update,
        db=db,
        current_user=current_user,
        source="api",
        recording=grant.recording,
    )


async def apply_recording_speaker_update(  # noqa: PLR0913 - one keyword per caller
    recording_id: str,
    update: SpeakerUpdate,
    *,
    db: AsyncSession,
    current_user: User,
    source: str = "api",
    recording: Recording | None = None,
):
    """
    Update a speaker label in a recording with a name.

    ``recording`` is the one the caller already resolved access to (the REST
    route and name review). Without it, as from the MCP naming tool, the
    caller must be able to edit the recording. Names link to the recording owner's people
    library, whoever edits; for an editor only to the people already in the
    meeting (:func:`people_in_reach`). Only the owner's link offers the
    speaker's voiceprint to the person: an editor's leaves it as it is.

    Shared by the REST handler (source="api") and the MCP naming tool
    (source="mcp"). `source` is deliberately not a request field: exposing it
    on the route would let any client claim an edit came from somewhere it did
    not, and the whole point of recording it is that it can be trusted.

    - If the name matches an existing Global Speaker, link to it
    - Otherwise, set as local_name (local to this recording only)
    - Does NOT auto-create global speakers
    """
    logger.info(f"Updating speaker for recording {recording_id}: {update}")

    if recording is None:
        recording, level = await get_recording_for(
            db, recording_id, current_user, Access.EDIT
        )
        viewer_owns_library.set(level is Access.OWNER)
    if not recording:
        logger.error(f"Recording {recording_id} not found")
        raise HTTPException(status_code=404, detail="Recording not found")

    await _require_recording_speaker_mutations_supported(db, recording)
    owns_library = recording.user_id == current_user.id

    # An editor's name links only to someone already in the meeting; any other
    # name stays local to it rather than reaching into the owner's library.
    statement = select(GlobalSpeaker).where(
        GlobalSpeaker.name == update.global_speaker_name,
        people_in_reach(recording, current_user.id),
    )
    result = await db.execute(statement)
    global_speaker = result.scalar_one_or_none()

    action_transcript = await _recording_transcript(db, recording.id)
    # A background speaker's voice teaches nobody (#1204).
    teaches = not await _speaker_is_background(
        db, recording.id, update.diarization_label
    )

    if settling_required(action_transcript) or (
        _canonical_transcript_writes_enabled()
        and speakers_module.recording_ready_for_canonical_backfill(recording.status)
    ):
        try:
            library_updates = await db.run_sync(
                lambda sync_session: update_recording_speaker_identity(
                    sync_session,
                    recording_id=recording.id,
                    diarization_label=update.diarization_label,
                    new_speaker_name=update.global_speaker_name,
                    target_global_speaker_id=(
                        global_speaker.id if global_speaker is not None else None
                    ),
                    actor_user_id=current_user.id,
                    merge_global_embedding_alpha=(
                        0.3 if global_speaker is not None and teaches else None
                    ),
                    source=source,
                )
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        superseded_suggestion_count = (
            await _mark_pending_speaker_suggestions_superseded(
                db,
                recording_id=recording.id,
                diarization_labels=[update.diarization_label],
                actor_user_id=current_user.id,
                reason="manual_name_change",
            )
        )
        await db.commit()
        refreshed_result = await db.execute(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording.id)
            .where(RecordingSpeaker.diarization_label == update.diarization_label)
            .options(selectinload(RecordingSpeaker.global_speaker))
        )
        refreshed_speakers = refreshed_result.scalars().all()

        speakers_module.record_pipeline_metric(
            stage="speaker_correction_applied",
            recording_id=recording.id,
            payload={
                "correction_kind": "recording_speaker_rename",
                "diarization_label": update.diarization_label,
                "new_name": update.global_speaker_name,
                "matched_global_speaker": global_speaker is not None,
                "segments_repaired": True,
                "superseded_suggestion_count": superseded_suggestion_count,
            },
            log=logger,
        )

        return _serialize_recording_speakers(
            refreshed_speakers,
            recording_public_id=recording.public_id,
            library_updates=library_updates,
        )

    stmt = select(RecordingSpeaker).where(
        RecordingSpeaker.recording_id == recording.id,
        RecordingSpeaker.diarization_label == update.diarization_label,
    )
    result = await db.execute(stmt)
    recording_speakers = result.scalars().all()

    if not recording_speakers:
        raise HTTPException(
            status_code=404,
            detail=f"No speakers found with label {update.diarization_label} in this recording",
        )

    old_display_names = {
        rs.id: (rs.local_name or rs.name or rs.diarization_label)
        for rs in recording_speakers
    }

    old_names = set()
    for rs in recording_speakers:
        if rs.local_name:
            old_names.add(rs.local_name)
        if rs.name:
            old_names.add(rs.name)
        live_match = re.match(r"^LIVE_(\d+)$", rs.diarization_label or "")
        if live_match:
            old_names.add(f"Speaker {int(live_match.group(1))}")
        old_names.add(update.global_speaker_name)

    legacy_library_updates: dict[int, LibraryVoiceprintUpdate] = {}
    for rs in recording_speakers:
        if global_speaker:
            rs.global_speaker_id = global_speaker.id
            rs.local_name = None
            rs.name = None

            if not owns_library:
                # The owner's voiceprint stays theirs; the link is still judged.
                judge_drift(rs, global_speaker)
            elif rs.embedding and not rs.is_background:
                library_update = offer_linked_voiceprint(
                    global_speaker,
                    rs,
                    alpha=0.3,
                    locked=lock_blocks_user_link(global_speaker),
                )
                if rs.id is not None:
                    legacy_library_updates[rs.id] = library_update
                if library_update.changed:
                    db.add(global_speaker)
        else:
            rs.local_name = update.global_speaker_name
            rs.global_speaker_id = None
            rs.name = None

        rs.name_last_edit_source = source
        rs.name_source = SOURCE_USER
        rs.identity_locked = True
        db.add(rs)

    stmt = select(Transcript).where(Transcript.recording_id == recording.id)
    result = await db.execute(stmt)
    transcript = result.scalar_one_or_none()

    segments_updated = False
    if transcript:
        transcript_segments = await _load_segments_for_speaker_work(
            db,
            recording=recording,
            transcript=transcript,
        )
        if transcript_segments:
            new_segments = []
            for segment in transcript_segments:
                segment_copy = dict(segment)
                current_speaker = segment_copy.get("speaker")

                if current_speaker in old_names:
                    segment_copy["speaker"] = update.diarization_label
                    segments_updated = True

                new_segments.append(segment_copy)

            if segments_updated:
                await _persist_segments_for_speaker_work(
                    db,
                    recording=recording,
                    transcript=transcript,
                    segments=new_segments,
                )

        superseded_suggestion_count = len(
            supersede_pending_transcript_speaker_suggestions(
                transcript,
                diarization_labels=[update.diarization_label],
                reason="manual_name_change",
                actor_user_id=current_user.id,
            )
        )
        if superseded_suggestion_count:
            flag_modified(transcript, "speaker_name_suggestions")
            db.add(transcript)
    else:
        superseded_suggestion_count = 0

    segments_repaired = segments_updated

    # The legacy path repairs segments itself, so the notes need the same
    # carry-over the canonical path gets inside update_recording_speaker_identity.
    await db.run_sync(
        lambda sync_session: propagate_speaker_rename_to_notes(
            sync_session,
            recording_id=recording.id,
            old_names=list(old_display_names.values()),
            new_name=update.global_speaker_name,
            labels=[rs.diarization_label for rs in recording_speakers],
        )
    )

    if (
        _canonical_transcript_writes_enabled()
        and speakers_module.recording_ready_for_canonical_backfill(recording.status)
    ):
        event_type = (
            SpeakerCorrectionEventType.LINK_GLOBAL_SPEAKER
            if global_speaker is not None
            else SpeakerCorrectionEventType.RENAME
        )
        await db.run_sync(
            lambda sync_session: record_recording_speaker_corrections(
                sync_session,
                recording_id=recording.id,
                target_recording_speaker_ids=[rs.id for rs in recording_speakers],
                actor_user_id=current_user.id,
                event_type=event_type,
                scope=SpeakerCorrectionScope.SPEAKER_EVERYWHERE_IN_RECORDING,
                target_global_speaker_id=global_speaker.id
                if global_speaker is not None
                else None,
                payload_by_speaker_id={
                    rs.id: {
                        "old_name": old_display_names.get(rs.id),
                        "new_name": update.global_speaker_name,
                        "matched_global_speaker": global_speaker is not None,
                        "segments_repaired": segments_repaired,
                        "source": source,
                    }
                    for rs in recording_speakers
                },
            )
        )

    await db.run_sync(
        lambda sync_session: record_user_name_events(
            sync_session,
            recording.id,
            recording_speakers,
            UserNameAct(
                update.global_speaker_name,
                global_speaker.id if global_speaker else None,
                current_user.id,
                source,
            ),
        )
    )
    await db.execute(change_sequence_bump(recording.id))
    await db.commit()
    speakers_module.record_pipeline_metric(
        stage="speaker_correction_applied",
        recording_id=recording.id,
        payload={
            "correction_kind": "recording_speaker_rename",
            "diarization_label": update.diarization_label,
            "new_name": update.global_speaker_name,
            "matched_global_speaker": global_speaker is not None,
            "segments_repaired": segments_repaired,
            "superseded_suggestion_count": superseded_suggestion_count,
        },
        log=logger,
    )

    return _serialize_recording_speakers(
        recording_speakers,
        recording_public_id=recording.public_id,
        library_updates=legacy_library_updates,
    )


class SpeakerCandidateRead(BaseModel):
    id: int
    name: str
    color: Optional[str] = None


@router.get(
    "/recordings/{recording_id}/speaker-candidates",
    response_model=List[SpeakerCandidateRead],
)
async def get_speaker_candidates(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
):
    """People an editor may pick for this meeting's speakers.

    The meeting's speakers belong to its owner's people library. The owner
    picks from the whole library (``GET /speakers``); anyone the meeting is
    shared with is offered only the people already linked in this meeting, so
    sharing a meeting never reveals the rest of the owner's contacts. Typing
    a new name still works for them: it stays a name local to the meeting.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    query = select(GlobalSpeaker).where(people_in_reach(recording, current_user.id))
    rows = (await db.execute(query.order_by(GlobalSpeaker.name))).scalars().all()
    return [
        SpeakerCandidateRead(id=row.id, name=row.name, color=row.color) for row in rows
    ]


@router.post(
    "/recordings/{recording_id}/speakers/{diarization_label}/promote",
    response_model=RecordingSpeakerPublicRead,
)
async def promote_speaker_to_global(
    recording_id: str,
    diarization_label: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.OWNER)),
):
    """
    Promote a recording speaker to the global speaker library.

    The owner's only: it adds a person to the owner's People library.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    await _require_recording_speaker_mutations_supported(db, recording)

    statement = select(RecordingSpeaker).where(
        RecordingSpeaker.recording_id == recording.id,
        RecordingSpeaker.diarization_label == diarization_label,
    )
    result = await db.execute(statement)
    recording_speaker = result.scalar_one_or_none()

    if not recording_speaker:
        raise HTTPException(
            status_code=404, detail="Speaker not found in this recording"
        )
    if recording_speaker.is_background:
        raise HTTPException(status_code=409, detail=BACKGROUND_PROMOTE_DETAIL)

    action_transcript = await _recording_transcript(db, recording.id)

    speaker_name = (
        recording_speaker.local_name
        or recording_speaker.name
        or recording_speaker.diarization_label
    )

    if is_placeholder_speaker_name(speaker_name):
        raise HTTPException(
            status_code=400,
            detail="Cannot promote a speaker with a placeholder name. Please rename them first.",
        )

    statement = select(GlobalSpeaker).where(
        GlobalSpeaker.name == speaker_name, GlobalSpeaker.user_id == recording.user_id
    )
    result = await db.execute(statement)
    existing_global = result.scalar_one_or_none()

    created_library_update: LibraryVoiceprintUpdate | None = None
    if existing_global:
        target_global_speaker_id = existing_global.id
    else:
        global_speaker = GlobalSpeaker(name=speaker_name, user_id=recording.user_id)
        if recording_speaker.embedding:
            created_library_update = offer_linked_voiceprint(
                global_speaker, recording_speaker, alpha=0.5
            )
        db.add(global_speaker)
        await db.flush()
        target_global_speaker_id = global_speaker.id

    if settling_required(action_transcript) or (
        _canonical_transcript_writes_enabled()
        and speakers_module.recording_ready_for_canonical_backfill(recording.status)
    ):
        try:
            library_updates = await db.run_sync(
                lambda sync_session: update_recording_speaker_identity(
                    sync_session,
                    recording_id=recording.id,
                    diarization_label=diarization_label,
                    new_speaker_name=speaker_name,
                    target_global_speaker_id=target_global_speaker_id,
                    actor_user_id=current_user.id,
                    merge_global_embedding_alpha=(
                        0.5 if existing_global is not None else None
                    ),
                    event_type=(
                        SpeakerCorrectionEventType.LINK_GLOBAL_SPEAKER
                        if existing_global is not None
                        else SpeakerCorrectionEventType.PROMOTE_GLOBAL_SPEAKER
                    ),
                    source="api",
                )
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        await _mark_pending_speaker_suggestions_superseded(
            db,
            recording_id=recording.id,
            diarization_labels=[diarization_label],
            actor_user_id=current_user.id,
            reason="speaker_promoted_to_global",
        )
        await db.commit()
        refreshed_result = await db.execute(
            select(RecordingSpeaker)
            .where(RecordingSpeaker.recording_id == recording.id)
            .where(RecordingSpeaker.diarization_label == diarization_label)
            .options(selectinload(RecordingSpeaker.global_speaker))
        )
        refreshed_recording_speaker = refreshed_result.scalar_one_or_none()
        if refreshed_recording_speaker is None:
            raise HTTPException(
                status_code=404, detail="Speaker not found in this recording"
            )

        return serialize_recording_speaker(
            refreshed_recording_speaker,
            recording_public_id=recording.public_id,
            library_update=(
                created_library_update
                or library_updates.get(refreshed_recording_speaker.id)
            ),
        )

    recording_speaker.global_speaker_id = target_global_speaker_id
    recording_speaker.name = None
    act = UserNameAct(speaker_name, target_global_speaker_id, current_user.id, "api")
    await db.run_sync(lambda session: record_user_link(session, recording_speaker, act))

    transcript = (
        await db.execute(
            select(Transcript).where(Transcript.recording_id == recording.id)
        )
    ).scalar_one_or_none()
    if transcript is not None:
        changed = supersede_pending_transcript_speaker_suggestions(
            transcript,
            diarization_labels=[diarization_label],
            reason="speaker_promoted_to_global",
            actor_user_id=current_user.id,
        )
        if changed:
            flag_modified(transcript, "speaker_name_suggestions")
            db.add(transcript)

    await db.execute(change_sequence_bump(recording.id))
    await db.commit()
    await db.refresh(recording_speaker)

    return serialize_recording_speaker(
        recording_speaker,
        recording_public_id=recording.public_id,
        library_update=created_library_update,
    )


@router.post("/recordings/{recording_id}/merge", response_model=RecordingPublicRead)
async def merge_recording_speakers(
    recording_id: str,
    merge_data: MergeRequestLabels,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    """
    Merge two speakers in a recording.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    await _require_recording_speaker_mutations_supported(db, recording)

    if merge_data.source_speaker_label == merge_data.target_speaker_label:
        raise HTTPException(status_code=400, detail="Cannot merge speaker into itself")

    statement = select(RecordingSpeaker).where(
        RecordingSpeaker.recording_id == recording.id,
        RecordingSpeaker.diarization_label == merge_data.source_speaker_label,
    )
    result = await db.execute(statement)
    source_speaker = result.scalar_one_or_none()

    statement = select(RecordingSpeaker).where(
        RecordingSpeaker.recording_id == recording.id,
        RecordingSpeaker.diarization_label == merge_data.target_speaker_label,
    )
    result = await db.execute(statement)
    target_speaker = result.scalar_one_or_none()

    if not source_speaker:
        raise HTTPException(
            status_code=404,
            detail=f"Source speaker '{merge_data.source_speaker_label}' not found",
        )

    if not target_speaker:
        raise HTTPException(
            status_code=404,
            detail=f"Target speaker '{merge_data.target_speaker_label}' not found",
        )

    labels = [merge_data.source_speaker_label, merge_data.target_speaker_label]
    await _flag_notes_if_lines_cross_background(db, recording.id, labels)
    await _merge_local_speakers(
        db,
        recording.id,
        merge_data.source_speaker_label,
        merge_data.target_speaker_label,
        actor_user_id=current_user.id,
    )

    await _mark_pending_speaker_suggestions_superseded(
        db,
        recording_id=recording.id,
        diarization_labels=[
            merge_data.source_speaker_label,
            merge_data.target_speaker_label,
        ],
        actor_user_id=current_user.id,
        reason="manual_speaker_merge",
    )

    await db.execute(change_sequence_bump(recording.id))
    await db.flush()
    await db.commit()

    await db.refresh(recording)
    return serialize_recording(recording)


@router.get(
    "/recordings/{recording_id}/merged-speakers",
    response_model=List[MergedRecordingSpeakerRead],
)
async def get_merged_recording_speakers(
    recording_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
):
    """
    List the clusters processing merged into other speakers, with how many
    lines an unmerge would give back to each.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    if not (
        _canonical_transcript_writes_enabled()
        and speakers_module.recording_ready_for_canonical_backfill(recording.status)
    ):
        return []

    rows = await db.run_sync(
        lambda sync_session: list_merged_recording_speakers(sync_session, recording.id)
    )
    return [MergedRecordingSpeakerRead(**row) for row in rows]


@router.post(
    "/recordings/{recording_id}/speakers/{diarization_label}/unmerge",
    response_model=RecordingPublicRead,
)
async def unmerge_merged_recording_speaker(
    recording_id: str,
    diarization_label: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    """
    Give a merged cluster back its lines as a speaker of its own. Lines
    assigned by hand stay where they are.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    await _require_recording_speaker_mutations_supported(db, recording)
    if not (
        _canonical_transcript_writes_enabled()
        and speakers_module.recording_ready_for_canonical_backfill(recording.status)
    ):
        raise HTTPException(
            status_code=409,
            detail="Canonical utterances are not available for this recording",
        )

    await _flag_notes_if_lines_cross_background(db, recording.id, [diarization_label])
    try:
        await db.run_sync(
            lambda sync_session: unmerge_recording_speaker(
                sync_session,
                recording_id=recording.id,
                diarization_label=diarization_label,
                actor_user_id=current_user.id,
                source="api",
            )
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    await db.commit()
    await db.refresh(recording)
    return serialize_recording(recording)


@router.delete("/recordings/{recording_id}/speakers/{diarization_label}")
async def delete_recording_speaker(
    recording_id: str,
    diarization_label: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    """
    Remove a speaker from a recording.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    await _require_recording_speaker_mutations_supported(db, recording)

    statement = select(Transcript).where(Transcript.recording_id == recording.id)
    result = await db.execute(statement)
    transcript = result.scalar_one_or_none()

    if transcript is not None:
        transcript_segments = await _load_segments_for_speaker_work(
            db,
            recording=recording,
            transcript=transcript,
        )
        if transcript_segments:
            updated_segments = []
            changed = False
            for segment in transcript_segments:
                segment_copy = dict(segment)
                if segment_copy.get("speaker") == diarization_label:
                    segment_copy["speaker"] = "UNKNOWN"
                    changed = True
                updated_segments.append(segment_copy)

            if changed:
                await _persist_segments_for_speaker_work(
                    db,
                    recording=recording,
                    transcript=transcript,
                    segments=updated_segments,
                )

        suggestion_changes = supersede_pending_transcript_speaker_suggestions(
            transcript,
            diarization_labels=[diarization_label],
            reason="speaker_deleted",
            actor_user_id=current_user.id,
        )
        if suggestion_changes:
            flag_modified(transcript, "speaker_name_suggestions")
            db.add(transcript)

    statement = select(RecordingSpeaker).where(
        RecordingSpeaker.recording_id == recording.id,
        RecordingSpeaker.diarization_label == diarization_label,
    )
    result = await db.execute(statement)
    speaker_entry = result.scalar_one_or_none()

    if speaker_entry:
        await db.delete(speaker_entry)
    else:
        raise HTTPException(status_code=404, detail="Speaker not found in recording")

    await db.execute(change_sequence_bump(recording.id))
    await db.commit()
    return {"ok": True}


@router.put("/recordings/{recording_id}/speakers/{label}/color", response_model=dict)
async def update_speaker_color(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    label: str,
    update: SpeakerColorUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    """
    Update the color for a speaker within a single recording.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    await _require_recording_speaker_mutations_supported(db, recording)

    stmt = select(RecordingSpeaker).where(
        RecordingSpeaker.recording_id == recording.id,
        RecordingSpeaker.diarization_label == label,
    )
    result = await db.execute(stmt)
    recording_speaker = result.scalar_one_or_none()

    if not recording_speaker:
        raise HTTPException(
            status_code=404, detail=f"Speaker {label} not found in recording"
        )

    recording_speaker.color = update.color
    db.add(recording_speaker)
    await db.execute(change_sequence_bump(recording.id))
    await db.commit()

    return {"status": "success", "color": update.color}


@router.post(
    "/recordings/{recording_id}/speakers/{diarization_label}/split",
    response_model=List[RecordingSpeakerPublicRead],
)
async def split_local_speaker(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    diarization_label: str,
    request: SpeakerSplitRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    """
    Split a LOCAL speaker in a specific recording.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    await _require_recording_speaker_mutations_supported(db, recording)

    stmt = select(RecordingSpeaker).where(
        RecordingSpeaker.recording_id == recording.id,
        RecordingSpeaker.diarization_label == diarization_label,
    )
    result = await db.execute(stmt)
    source_speaker = result.scalar_one_or_none()
    if not source_speaker:
        raise HTTPException(status_code=404, detail="Source speaker not found")

    if not request.segments:
        raise HTTPException(status_code=400, detail="No segments provided")

    target_label = None
    stmt = select(RecordingSpeaker).where(RecordingSpeaker.recording_id == recording.id)
    result = await db.execute(stmt)
    all_rec_speakers = result.scalars().all()

    for rs in all_rec_speakers:
        if (
            rs.local_name == request.new_speaker_name
            or rs.name == request.new_speaker_name
            or rs.diarization_label == request.new_speaker_name
        ):
            target_label = rs.diarization_label
            break

    if not target_label:
        target_label = f"SPLIT_{uuid.uuid4().hex[:8]}"
        new_rs = RecordingSpeaker(
            recording_id=recording.id,
            diarization_label=target_label,
            local_name=request.new_speaker_name,
        )
        db.add(new_rs)
        await db.flush()

    stmt = select(Transcript).where(Transcript.recording_id == recording.id)
    result = await db.execute(stmt)
    transcript = result.scalar_one_or_none()

    transcript_segments = await _load_segments_for_speaker_work(
        db,
        recording=recording,
        transcript=transcript,
    )
    if transcript and transcript_segments:
        segments_to_move = set()
        for s in request.segments:
            segments_to_move.add((s.recording_id, s.start, s.end))

        new_segments = []
        segments_updated = False

        for segment in transcript_segments:
            seg_copy = dict(segment)
            matches = False
            for r_id, start, end in segments_to_move:
                if (
                    r_id == recording.public_id
                    and abs(segment["start"] - start) < 0.01
                    and abs(segment["end"] - end) < 0.01
                ):
                    matches = True
                    break

            if matches:
                seg_copy["speaker"] = target_label
                segments_updated = True

            new_segments.append(seg_copy)

        if segments_updated:
            await _persist_segments_for_speaker_work(
                db,
                recording=recording,
                transcript=transcript,
                segments=new_segments,
            )

    await db.execute(change_sequence_bump(recording.id))
    await db.commit()

    stmt = select(RecordingSpeaker).where(RecordingSpeaker.recording_id == recording.id)
    result = await db.execute(stmt)
    return _serialize_recording_speakers(
        result.scalars().all(),
        recording_public_id=recording.public_id,
    )
