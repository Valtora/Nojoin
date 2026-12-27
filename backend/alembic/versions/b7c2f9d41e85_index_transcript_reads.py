"""Index what opening, polling and searching a transcript reads.

``transcript_utterance_events (recording_id, id)`` replaces the index on
``recording_id`` alone. A transcript's revision is its newest event's id, and a
poll reads the events past the one it holds: both walked every event of the
meeting, or of the table, before.

``recording_speakers (recording_id)`` had no index, so each search and each
opened meeting read every speaker in the library.

Two partial indexes on ``transcript_utterances (recording_id)``: the lines a
transcript shows now, without the ones a live meeting replaced, and the lines a
user moved to the background, which a search looks for in every meeting.

No row changes. Each index is built under a lock that lets reads through and
holds writes to its table until the revision commits. Downgrade puts the old
index back and drops the new ones.

Revision ID: b7c2f9d41e85
Revises: a94d3b7e1c60
"""

import sqlalchemy as sa
from alembic import op

revision = "b7c2f9d41e85"
down_revision = "a94d3b7e1c60"
branch_labels = None
depends_on = None

EVENTS = "transcript_utterance_events"
EVENTS_BY_RECORDING = "ix_transcript_utterance_events_recording_id"
EVENTS_BY_RECORDING_AND_ID = "ix_transcript_utterance_events_recording_id_id"
SPEAKERS = "recording_speakers"
SPEAKERS_BY_RECORDING = "ix_recording_speakers_recording_id"
LINES = "transcript_utterances"
ACTIVE_LINES = "ix_transcript_utterances_active"
BACKGROUND_LINES = "ix_transcript_utterances_background"


def upgrade() -> None:
    op.create_index(EVENTS_BY_RECORDING_AND_ID, EVENTS, ["recording_id", "id"])
    op.create_index(SPEAKERS_BY_RECORDING, SPEAKERS, ["recording_id"])
    op.create_index(
        ACTIVE_LINES,
        LINES,
        ["recording_id"],
        postgresql_where=sa.text("state IN ('provisional', 'stable', 'finalized')"),
    )
    op.create_index(
        BACKGROUND_LINES,
        LINES,
        ["recording_id"],
        postgresql_where=sa.text("background_override IS TRUE"),
    )
    # Last, because dropping an index holds reads as well.
    op.drop_index(EVENTS_BY_RECORDING, table_name=EVENTS)


def downgrade() -> None:
    op.create_index(EVENTS_BY_RECORDING, EVENTS, ["recording_id"])
    op.drop_index(BACKGROUND_LINES, table_name=LINES)
    op.drop_index(ACTIVE_LINES, table_name=LINES)
    op.drop_index(SPEAKERS_BY_RECORDING, table_name=SPEAKERS)
    op.drop_index(EVENTS_BY_RECORDING_AND_ID, table_name=EVENTS)
