"""Taking a recording's publication fence for an edit made through the API.

A reprocess replaces the retained lines and speakers when it publishes, so an
edit accepted once it has started would answer 200 and then vanish. It starts
under the fence, so only a check made while holding that is certain: an edit
that waited for the fence may have waited for the reprocess itself.
"""

from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from backend.models.pipeline import TranscriptUtterance
from backend.models.recording import Recording
from backend.models.speaker import RecordingSpeaker
from backend.models.transcript import Transcript
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.reprocess_publication import (
    REPROCESS_RUNNING_MESSAGE,
    reprocess_replacement_running,
)

# A first pass replaces what the capture left, but for lines changed by hand.
FINAL_WORDS_ON_THEIR_WAY = (
    "This recording is still being processed. Please try again once its final "
    "transcript is ready."
)


def refuse_while_reprocess_runs(transcript: Transcript | None) -> None:
    """Answer an edit of a transcript that a reprocess is replacing with a 409."""
    if reprocess_replacement_running(transcript):
        raise HTTPException(status_code=409, detail=REPROCESS_RUNNING_MESSAGE)


async def refuse_early_while_reprocess_runs(
    db: AsyncSession, recording_id: int
) -> None:
    """The same, without waiting for the fence or loading the lines.

    It saves the wait and nothing more: the answer can change before the edit
    holds the fence.
    """
    statement = select(Transcript.transcript_status, Transcript.settling_state).where(
        col(Transcript.recording_id) == recording_id
    )
    with db.no_autoflush:
        state: Any = (await db.execute(statement)).one_or_none()
    refuse_while_reprocess_runs(state)


async def hold_transcript_for_edit(
    db: AsyncSession, recording: Recording
) -> Transcript | None:
    """Hold the fence until the caller commits, or refuse the edit with a 409.

    The recording's status is read again under it, because whether canonical
    lines lead depends on it. Nothing the caller has changed is written before
    the fence is held, so every edit takes its locks in one order: the
    transcript, then the lines, speakers and people.
    """
    with db.no_autoflush:
        transcript = await db.run_sync(_load_transcript, recording.id, lock=True)
        refuse_while_reprocess_runs(transcript)
        if transcript is not None:
            await db.refresh(recording, attribute_names=["status"])
    return transcript


def forget_rows_read_before_the_fence(db: AsyncSession) -> None:
    """Have lines and speakers read afresh by an edit that read some earlier.

    A query leaves a row the session still holds as it was first read. Call this
    before changing any of them, as it drops changes not yet written.
    """
    for row in list(db.identity_map.values()):
        if isinstance(row, (TranscriptUtterance, RecordingSpeaker)):
            db.expire(row)
