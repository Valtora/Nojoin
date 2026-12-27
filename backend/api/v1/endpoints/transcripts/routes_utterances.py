import logging
from typing import Optional

from fastapi import Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user, get_db
from backend.api.params import RevisionCursor
from backend.models.recording_public import TranscriptPublicRead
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
    clear_utterance_manual_locks as clear_canonical_utterance_manual_locks,
)
from backend.utils.canonical_pipeline import (
    update_utterance_speaker as update_canonical_utterance_speaker,
)
from backend.utils.canonical_pipeline import (
    update_utterance_text as update_canonical_utterance_text,
)
from backend.utils.config_manager import is_meeting_edge_enabled

from .edits import (
    AfterRevision,
    ChangesOnly,
    begin_edit,
    commit_edit,
    edit_utterance,
    get_transcript_to_edit,
    whole_transcript,
)
from .helpers import (
    TranscriptUtteranceListRead,
    TranscriptUtteranceSpeakerPatch,
    TranscriptUtteranceTextPatch,
    _dispatch_meeting_edge_refresh,
    _get_owned_recording,
    _get_recording_transcript,
    _require_recording_transcript_mutations_supported,
)
from .router import router
from .utterance_reads import read_utterances

logger = logging.getLogger(__name__)


@router.get("/{recording_id}/utterances", response_model=TranscriptUtteranceListRead)
async def get_transcript_utterances(
    recording_id: str,
    after_revision: Optional[RevisionCursor] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.VIEW)),
):
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    transcript = await _get_recording_transcript(db, recording.id)

    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    response = TranscriptUtteranceListRead(
        **await read_utterances(
            db, recording, transcript, after_revision=after_revision
        )
    )
    # Backfill can write, under the fence it takes itself; commit what it wrote.
    await db.commit()
    return response


@router.patch(
    "/{recording_id}/utterances/{utterance_id}/text",
    response_model=TranscriptPublicRead,
)
async def update_transcript_utterance_text(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    utterance_id: str,
    update: TranscriptUtteranceTextPatch,
    changes_only: ChangesOnly = False,
    after_revision: AfterRevision = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    transcript = await get_transcript_to_edit(db, recording.id)

    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")

    _require_recording_transcript_mutations_supported(recording)

    return await apply_canonical_utterance_text_update(
        db,
        recording=recording,
        transcript=transcript,
        utterance_id=utterance_id,
        update=update,
        actor_user_id=current_user.id,
        meeting_edge_enabled=is_meeting_edge_enabled(
            getattr(current_user, "settings", None)
        ),
        changes_only=changes_only,
        after_revision=after_revision,
    )


async def apply_canonical_utterance_text_update(  # noqa: PLR0913 - one keyword per side effect the surfaces share
    db: AsyncSession,
    *,
    recording,
    transcript,
    utterance_id: str,
    update: TranscriptUtteranceTextPatch,
    actor_user_id: int,
    meeting_edge_enabled: bool,
    source: str = "api",
    changes_only: bool = False,
    after_revision: int | None = None,
) -> TranscriptPublicRead | Response:
    """Apply a canonical utterance text edit and its side effects.

    Shared by the REST handler (source="api") and the MCP correction tool
    (source="mcp"), so the event log records which surface authored the
    edit while everything else stays identical.
    """
    edit = await begin_edit(db, recording, transcript)
    await edit_utterance(
        db,
        edit,
        lambda sync_session: update_canonical_utterance_text(
            sync_session,
            recording_id=recording.id,
            utterance_public_id=utterance_id,
            text=update.text,
            actor_user_id=actor_user_id,
            expected_revision=update.expected_revision,
            source=source,
        ),
    )
    changes = await commit_edit(
        db, edit, changes_only=changes_only, after_revision=after_revision
    )
    record_pipeline_metric(
        stage="transcript_text_correction_applied",
        recording_id=recording.id,
        payload={
            "utterance_id": utterance_id,
            "text_chars": len(update.text),
            "source": source,
        },
        log=logger,
    )
    await _dispatch_meeting_edge_refresh(
        recording.id,
        enabled=meeting_edge_enabled,
    )
    return changes or await whole_transcript(db, edit)


@router.patch(
    "/{recording_id}/utterances/{utterance_id}/speaker",
    response_model=TranscriptPublicRead,
)
async def update_transcript_utterance_speaker(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    utterance_id: str,
    update: TranscriptUtteranceSpeakerPatch,
    changes_only: ChangesOnly = False,
    after_revision: AfterRevision = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    transcript = await get_transcript_to_edit(db, recording.id)

    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    if not update.new_speaker_name.strip():
        raise HTTPException(status_code=400, detail="Speaker name cannot be empty")

    _require_recording_transcript_mutations_supported(recording)

    return await apply_canonical_utterance_speaker_update(
        db,
        recording=recording,
        transcript=transcript,
        utterance_id=utterance_id,
        update=update,
        actor_user_id=current_user.id,
        meeting_edge_enabled=is_meeting_edge_enabled(
            getattr(current_user, "settings", None)
        ),
        changes_only=changes_only,
        after_revision=after_revision,
    )


async def apply_canonical_utterance_speaker_update(  # noqa: PLR0913 - one keyword per side effect the surfaces share
    db: AsyncSession,
    *,
    recording,
    transcript,
    utterance_id: str,
    update: TranscriptUtteranceSpeakerPatch,
    actor_user_id: int,
    meeting_edge_enabled: bool,
    source: str = "api",
    changes_only: bool = False,
    after_revision: int | None = None,
) -> TranscriptPublicRead | Response:
    """Apply a canonical utterance speaker edit and its side effects.

    Shared by the REST handler (source="api") and the MCP correction tool
    (source="mcp"), so the event log records which surface authored the
    edit while everything else stays identical.
    """
    await require_person_in_reach(
        db, recording, actor_user_id, update.global_speaker_id
    )
    edit = await begin_edit(db, recording, transcript)
    utterance, _ = await edit_utterance(
        db,
        edit,
        lambda sync_session: update_canonical_utterance_speaker(
            sync_session,
            recording_id=recording.id,
            utterance_public_id=utterance_id,
            new_speaker_name=update.new_speaker_name.strip(),
            global_speaker_id=update.global_speaker_id,
            diarization_label=update.diarization_label,
            scope=update.scope,
            actor_user_id=actor_user_id,
            expected_revision=update.expected_revision,
            source=source,
        ),
    )
    changes = await commit_edit(
        db, edit, changes_only=changes_only, after_revision=after_revision
    )
    record_pipeline_metric(
        stage="speaker_correction_applied",
        recording_id=recording.id,
        payload={
            "correction_kind": "utterance_speaker",
            "utterance_id": utterance_id,
            "scope": update.scope.value,
            "new_label": utterance.speaker_label,
            "source": source,
        },
        log=logger,
    )
    await _dispatch_meeting_edge_refresh(
        recording.id,
        enabled=meeting_edge_enabled,
    )
    return changes or await whole_transcript(db, edit)


@router.delete(
    "/{recording_id}/utterances/{utterance_id}/locks",
    response_model=TranscriptPublicRead,
)
async def clear_utterance_locks(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    utterance_id: str,
    expected_revision: Optional[int] = Query(default=None, ge=0),
    changes_only: ChangesOnly = False,
    after_revision: AfterRevision = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
):
    """Release an utterance's manual-edit locks.

    A manual correction locks the utterance against being overwritten by
    reprocessing. Clearing the locks lets reprocessing own the utterance
    again; the clearing itself is recorded in the edit log, so the audit
    trail of the original edit survives.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    transcript = await get_transcript_to_edit(db, recording.id)

    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")

    _require_recording_transcript_mutations_supported(recording)

    return await apply_canonical_utterance_lock_clear(
        db,
        recording=recording,
        transcript=transcript,
        utterance_id=utterance_id,
        expected_revision=expected_revision,
        actor_user_id=current_user.id,
        changes_only=changes_only,
        after_revision=after_revision,
    )


async def apply_canonical_utterance_lock_clear(  # noqa: PLR0913 - one keyword per side effect the surfaces share
    db: AsyncSession,
    *,
    recording,
    transcript,
    utterance_id: str,
    expected_revision: Optional[int],
    actor_user_id: int,
    source: str = "api",
    changes_only: bool = False,
    after_revision: int | None = None,
) -> TranscriptPublicRead | Response:
    """Apply a manual-lock clear and its side effects.

    Shared by the REST handler (source="api") and the MCP unlock tool
    (source="mcp"), so the event log records which surface released the
    lock.
    """
    edit = await begin_edit(db, recording, transcript)
    await edit_utterance(
        db,
        edit,
        lambda sync_session: clear_canonical_utterance_manual_locks(
            sync_session,
            recording_id=recording.id,
            utterance_public_id=utterance_id,
            actor_user_id=actor_user_id,
            expected_revision=expected_revision,
            source=source,
        ),
    )
    changes = await commit_edit(
        db, edit, changes_only=changes_only, after_revision=after_revision
    )
    record_pipeline_metric(
        stage="transcript_locks_cleared",
        recording_id=recording.id,
        payload={"utterance_id": utterance_id, "source": source},
        log=logger,
    )
    return changes or await whole_transcript(db, edit)
