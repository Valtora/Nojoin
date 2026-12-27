"""Publish a user-requested split at a genuine canonical word boundary."""

from fastapi import Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user, get_db
from backend.models.recording_public import TranscriptPublicRead
from backend.models.user import User
from backend.services.recording_access import (
    Access,
    RecordingGrant,
    require_recording,
    resolve_grant,
)
from backend.utils.canonical_pipeline.split import SplitCommand, split_utterance
from backend.utils.config_manager import is_meeting_edge_enabled

from .edits import (
    AfterRevision,
    ChangesOnly,
    begin_edit,
    commit_edit,
    get_transcript_to_edit,
    run_change,
    whole_transcript,
)
from .helpers import (
    TranscriptUtteranceSplit,
    _dispatch_meeting_edge_refresh,
    _get_owned_recording,
    _require_recording_transcript_mutations_supported,
)
from .router import router


@router.post(
    "/{recording_id}/utterances/{utterance_id}/split",
    response_model=TranscriptPublicRead,
)
async def split_transcript_utterance(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    utterance_id: str,
    update: TranscriptUtteranceSplit,
    changes_only: ChangesOnly = False,
    after_revision: AfterRevision = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
) -> TranscriptPublicRead | Response:
    """Split only after the service validates every source fact under its fence."""
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    _require_recording_transcript_mutations_supported(recording)
    transcript = await get_transcript_to_edit(db, recording.id)
    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    edit = await begin_edit(db, recording, transcript, stores_every_line=True)
    await run_change(
        db,
        lambda session: split_utterance(
            session,
            SplitCommand(
                recording.id,
                utterance_id,
                update.before_word_id,
                update.expected_revision,
                current_user.id,
            ),
        ),
    )
    changes = await commit_edit(
        db, edit, changes_only=changes_only, after_revision=after_revision
    )
    await _dispatch_meeting_edge_refresh(
        recording.id,
        enabled=is_meeting_edge_enabled(getattr(current_user, "settings", None)),
    )
    return changes or await whole_transcript(db, edit)
