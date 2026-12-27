"""Drop the word evidence of the lines a finished meeting no longer shows.

A live meeting supersedes its lines many times over, and each keeps the words,
probabilities and speaker votes it was decided from: about 20 MB an hour. Those
decide the next live pass and the final one. Once the final transcript stands,
only a line it shows is ever read for them, so the rest are cleared. The rows
and their events stay, for incremental sync and the voiceprint checks.

Revision c4e7a1d95b30 clears the meetings processed before this, on the same
conditions.
"""

import logging

from sqlalchemy import null, update
from sqlmodel import Session, col

from backend.models.pipeline import TranscriptUtterance, TranscriptUtteranceState
from backend.models.recording import Recording, RecordingStatus
from backend.utils.canonical_pipeline.constants import _load_transcript
from backend.utils.reprocess_publication import (
    holds_unpublished_live_lines,
    reprocess_publication_pending,
)

from .final_publication import roll_back_failed_run, stops_the_task

logger = logging.getLogger(__name__)


def clear_superseded_evidence(session: Session, recording_id: int) -> int:
    """Clear the evidence of a processed meeting's superseded lines, and commit.

    A meeting whose pass failed keeps it, and so does one shown on its live
    lines or waiting for a reprocess to replace the lines it retained. The next
    pass that succeeds clears theirs. Returns the number of lines cleared.
    """
    # The fence every writer of the lines takes, so none of this can change
    # before the commit.
    transcript = _load_transcript(session, recording_id, lock=True)
    recording = session.get(Recording, recording_id, populate_existing=True)
    if (
        transcript is None
        or recording is None
        or recording.status != RecordingStatus.PROCESSED
        or transcript.transcript_status != "completed"
        or reprocess_publication_pending(transcript)
        or holds_unpublished_live_lines(session, recording_id)
    ):
        session.rollback()
        return 0
    cleared = session.execute(
        update(TranscriptUtterance)
        .where(
            col(TranscriptUtterance.recording_id) == recording_id,
            col(TranscriptUtterance.state) == TranscriptUtteranceState.SUPERSEDED,
            col(TranscriptUtterance.confidence_payload).is_not(None),
        )
        .values(
            # None would be stored as a JSON null, which is a value.
            confidence_payload=null(),
            # The line has not changed, so its date stays, as in the migration.
            updated_at=col(TranscriptUtterance.updated_at),
        )
    ).rowcount
    session.commit()
    return cleared


def clear_superseded_evidence_after_run(session: Session, recording_id: int) -> None:
    """Clear it as a run ends. A failure costs disk space only, so none is raised."""
    try:
        clear_superseded_evidence(session, recording_id)
    except Exception as exc:
        if stops_the_task(exc):
            raise
        roll_back_failed_run(session, recording_id)
        logger.warning(
            "Could not clear the superseded lines' evidence of recording %s: %s",
            recording_id,
            exc,
        )
