"""Live word settling boundaries taken by the capture lifecycle routes."""

from fastapi import HTTPException
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

import backend.api.v1.endpoints.recordings as recordings_module
from backend.models.recording import Recording
from backend.models.transcript import Transcript
from backend.utils.canonical_pipeline import (
    refresh_transcript_projection_from_canonical,
)
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.canonical_pipeline.live_compatibility import (
    has_deferred_live_projection,
)
from backend.utils.capture_resume import move_capture_resume
from backend.utils.transcript_settling import update_capture_settling_state


async def lock_capture_publication(
    db: AsyncSession, recording: Recording
) -> Transcript | None:
    """Take the audio lock, then Transcript: the order Stop takes them in."""
    try:
        await recordings_module._lock_capture(db, recording)
    except InvalidRequestError as exc:
        raise HTTPException(status_code=404, detail="Recording not found") from exc
    return await db.run_sync(
        lambda session: _load_transcript(session, recording.id, lock=True)
    )


async def close_live_words(
    db: AsyncSession,
    transcript: Transcript | None,
    recording_id: int,
    *,
    hold_pending: bool = False,
) -> None:
    """Lock the last accepted hypothesis inside the lifecycle transaction.

    ``hold_pending`` is Pause's: the newest words the live labels have not
    reached stay pending on an open line, and the paused tail's live run
    labels them before it locks them. The API runs no model to label them.
    """
    state = getattr(transcript, "settling_state", None) or {}
    if transcript is None or state.get("phase") != "live":
        return
    if not state.get("last_decode_id"):
        # Nothing was heard since the last Resume, so there is nothing to lock.
        return
    from backend.utils.canonical_pipeline.live_settling import close_live_settling

    await db.run_sync(
        lambda session: close_live_settling(
            session, recording_id=recording_id, hold_pending=hold_pending
        )
    )


async def seal_live_settling(
    db: AsyncSession, recording: Recording
) -> Transcript | None:
    """End the live episode under the Transcript fence, so nothing publishes after.

    Stop calls this under the audio lock it already holds, before it touches
    the chunk and window rows. Publishers hold Transcript only for their short
    publication, so the wait is brief. The copy of the lines, which a capture
    under way keeps in the rows alone, is stored here. Returns the locked
    transcript.
    """
    transcript = await db.run_sync(
        lambda session: _load_transcript(session, recording.id, lock=True)
    )
    await close_live_words(db, transcript, recording.id)
    if transcript is not None and has_deferred_live_projection(transcript):
        await db.run_sync(refresh_transcript_projection_from_canonical, recording.id)
    update_capture_settling_state(
        transcript,
        capture_epoch=recording.capture_epoch,
        sealed=True,
        phase="sealed",
    )
    return transcript


async def move_resume_break(
    db: AsyncSession, recording: Recording, from_sequence: int, to_sequence: int
) -> None:
    """Move a resume's break to the first segment of new audio after it.

    Sent by a tab that resumed with audio restored from before the pause, under
    the audio lock and then the Transcript fence, the order Resume takes (#815).
    """
    transcript = await lock_capture_publication(db, recording)
    move_capture_resume(transcript, from_sequence, to_sequence)
