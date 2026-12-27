"""Clear the word evidence of lines a processed meeting has replaced.

``transcript_utterances.confidence_payload`` holds the words, probabilities and
speaker votes a line was decided from. A live meeting replaces its lines many
times, and each replaced one kept its evidence, about 20 MB an hour, though
nothing reads it once the final transcript stands. Processing clears it from
now on (``backend/worker/tasks/superseded_evidence.py``); this clears it for the
meetings already processed, on the same conditions: a meeting still being
processed, one whose processing failed, one shown on its live lines and one
waiting for a reprocess all keep theirs. No row is deleted.

Works through the meetings a few at a time and commits each batch, so an
interrupted upgrade carries on where it stopped. A batch locks only the replaced
lines it clears; reads and every other write go on. PostgreSQL reuses the space
freed, and docs/releases/next.md says how to return it to the disk.

Downgrade changes nothing, because the evidence cannot be brought back. Earlier
versions read a replaced line without it.

Revision ID: c4e7a1d95b30
Revises: b7c2f9d41e85
"""

import logging

import sqlalchemy as sa
from alembic import op

revision = "c4e7a1d95b30"
down_revision = "b7c2f9d41e85"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

MEETINGS_PER_BATCH = 10

MEETINGS = sa.text(
    """
    SELECT DISTINCT recording_id
      FROM transcript_utterances
     WHERE state = 'superseded' AND confidence_payload IS NOT NULL
     ORDER BY recording_id
    """
)

# Active lines that are all the capture's own mean no final pass has published
# (``holds_unpublished_live_lines``). updated_at stays: the line's content is
# unchanged, and backups compare it.
CLEAR = sa.text(
    """
    UPDATE transcript_utterances AS line
       SET confidence_payload = NULL
      FROM recordings AS recording
      JOIN transcripts AS transcript ON transcript.recording_id = recording.id
     WHERE recording.id = ANY(:meetings)
       AND line.recording_id = recording.id
       AND line.state = 'superseded'
       AND line.confidence_payload IS NOT NULL
       AND recording.status = 'PROCESSED'
       AND transcript.transcript_status = 'completed'
       AND (transcript.settling_state ->> 'reprocess_pending') IS DISTINCT FROM 'true'
       AND NOT (
           EXISTS (
               SELECT 1 FROM transcript_utterances AS shown
                WHERE shown.recording_id = recording.id
                  AND shown.state IN ('provisional', 'stable', 'finalized')
           )
           AND NOT EXISTS (
               SELECT 1 FROM transcript_utterances AS shown
                WHERE shown.recording_id = recording.id
                  AND shown.state IN ('provisional', 'stable', 'finalized')
                  AND (shown.source_kind <> 'live' OR shown.state <> 'provisional')
           )
       )
    """
)


def upgrade() -> None:
    # Outside the upgrade's transaction, each statement commits as it ends.
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        meetings = list(connection.execute(MEETINGS).scalars())
        cleared = 0
        for start in range(0, len(meetings), MEETINGS_PER_BATCH):
            batch = meetings[start : start + MEETINGS_PER_BATCH]
            cleared += connection.execute(CLEAR, {"meetings": batch}).rowcount
            if start and start % (10 * MEETINGS_PER_BATCH) == 0:
                logger.info(
                    "Cleared replaced lines of %d of %d meetings", start, len(meetings)
                )
        if cleared:
            logger.info("Cleared the evidence of %d replaced lines", cleared)


def downgrade() -> None:
    pass
