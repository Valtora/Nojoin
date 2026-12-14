"""Move speakers and lines to the background, and back (#1204).

Nothing is deleted: a background line leaves the transcript view, notes,
chat, exports, analytics, search and People until it is restored. Neither
change regenerates the notes. Both mark them out of date, and the notes panel
offers to regenerate them, so several changes cost one run.
"""

from typing import Callable, List, Optional

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from backend.api.deps import get_current_user, get_db
from backend.api.params import RevisionCursor
from backend.core.task_dispatch import dispatch_task_best_effort
from backend.models.recording import Recording
from backend.models.recording_public import TranscriptPublicRead, serialize_transcript
from backend.models.transcript import Transcript
from backend.models.user import User
from backend.services.recording_access import (
    Access,
    RecordingGrant,
    require_recording,
    resolve_grant,
)
from backend.utils.canonical_pipeline import (
    ensure_canonical_backfill,
    list_active_utterances,
)
from backend.utils.canonical_pipeline.background import (
    SETTLED_RECORDING_REQUIRED,
    BackgroundActor,
    BackgroundChange,
    LineChoice,
    recording_takes_background_choices,
    set_speakers_background,
    set_utterance_background,
)
from backend.utils.canonical_pipeline.guards import settling_required
from backend.utils.config_manager import is_meeting_edge_enabled

from .helpers import (
    _canonical_transcript_writes_enabled,
    _dispatch_meeting_edge_refresh,
    _get_owned_recording,
    _get_recording_transcript,
    _refuse_while_reprocess_runs,
    _require_recording_transcript_mutations_supported,
)
from .router import router


class SpeakersBackgroundUpdate(BaseModel):
    """Move one or more of the recording's speakers in or out of the background."""

    diarization_labels: List[str] = Field(min_length=1, max_length=200)
    background: bool


class UtteranceBackgroundUpdate(BaseModel):
    """Move one line in or out of the background, whatever its speaker."""

    background: bool
    expected_revision: Optional[RevisionCursor] = None


async def _apply_background_change(
    db: AsyncSession,
    *,
    recording: Recording,
    current_user: User,
    change: Callable[[Session], BackgroundChange],
) -> TranscriptPublicRead:
    _require_recording_transcript_mutations_supported(recording)
    transcript: Transcript | None = await _get_recording_transcript(db, recording.id)
    if transcript is None:
        raise HTTPException(status_code=404, detail="Transcript not found")
    _refuse_while_reprocess_runs(transcript)
    if not recording_takes_background_choices(recording):
        raise HTTPException(status_code=409, detail=SETTLED_RECORDING_REQUIRED)
    if not _canonical_transcript_writes_enabled() and not settling_required(transcript):
        raise HTTPException(
            status_code=409,
            detail="Background speakers are not available: this deployment has "
            "canonical transcript writes disabled.",
        )
    await db.run_sync(lambda session: ensure_canonical_backfill(session, recording.id))
    if not await db.run_sync(
        lambda session: bool(list_active_utterances(session, recording.id))
    ):
        raise HTTPException(
            status_code=409,
            detail="Canonical utterances are not available for this recording",
        )

    try:
        result = await db.run_sync(change)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RuntimeError, PermissionError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    await db.commit()
    await db.refresh(transcript)
    if result.lines:
        # Search context is rebuilt from the lines now in the transcript.
        await dispatch_task_best_effort(
            "backend.worker.tasks.index_transcript_task",
            args=[recording.id],
            context=f"recording {recording.id}",
        )
        await _dispatch_meeting_edge_refresh(
            recording.id,
            enabled=is_meeting_edge_enabled(getattr(current_user, "settings", None)),
        )
    return serialize_transcript(transcript, recording_public_id=recording.public_id)


@router.post(
    "/{recording_id}/speakers/background",
    response_model=TranscriptPublicRead,
)
async def set_recording_speakers_background(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    update: SpeakersBackgroundUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
) -> TranscriptPublicRead:
    """Move speakers, and the lines that follow them, in or out of the background.

    A line moved on its own stays where it was put.
    """
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    return await _apply_background_change(
        db,
        recording=recording,
        current_user=current_user,
        change=lambda session: set_speakers_background(
            session,
            recording_id=recording.id,
            diarization_labels=update.diarization_labels,
            background=update.background,
            actor=BackgroundActor(user_id=current_user.id),
        ),
    )


@router.patch(
    "/{recording_id}/utterances/{utterance_id}/background",
    response_model=TranscriptPublicRead,
)
async def set_transcript_utterance_background(  # noqa: PLR0913 - FastAPI dependencies are parameters
    recording_id: str,
    utterance_id: str,
    update: UtteranceBackgroundUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    grant: RecordingGrant = Depends(require_recording(Access.EDIT)),
) -> TranscriptPublicRead:
    """Move one line in or out of the background, whatever its speaker."""
    grant = await resolve_grant(
        grant, db, recording_id, current_user, owned=_get_owned_recording
    )
    recording = grant.recording
    return await _apply_background_change(
        db,
        recording=recording,
        current_user=current_user,
        change=lambda session: set_utterance_background(
            session,
            recording_id=recording.id,
            choice=LineChoice(
                public_id=utterance_id,
                background=update.background,
                expected_revision=update.expected_revision,
            ),
            actor=BackgroundActor(user_id=current_user.id),
        ),
    )
