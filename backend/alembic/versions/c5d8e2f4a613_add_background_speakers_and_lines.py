"""Let a user move speakers and lines to the background (#1204).

``recording_speakers.is_background`` marks a speaker the user demoted to
background noise, and ``transcript_utterances.background_override`` records a
line's own choice: true moves the line to the background whatever its speaker,
false keeps it in the transcript though its speaker is in the background, and
NULL follows the speaker. Each carries the surface that last set it.
``transcripts.notes_stale_background`` tells the notes they no longer reflect
which lines are in the background.

Every existing row starts in the foreground, so nothing changes until a user
demotes something. Downgrade drops the columns and with them every demotion.

Revision ID: c5d8e2f4a613
Revises: b7e4c1a9d2f6
"""

import sqlalchemy as sa
from alembic import op

revision = "c5d8e2f4a613"
down_revision = "b7e4c1a9d2f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "recording_speakers",
        sa.Column(
            "is_background", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "recording_speakers",
        sa.Column("background_edit_source", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "transcript_utterances",
        sa.Column("background_override", sa.Boolean(), nullable=True),
    )
    op.add_column(
        "transcript_utterances",
        sa.Column("background_edit_source", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "transcripts",
        sa.Column(
            "notes_stale_background",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("transcripts", "notes_stale_background")
    op.drop_column("transcript_utterances", "background_edit_source")
    op.drop_column("transcript_utterances", "background_override")
    op.drop_column("recording_speakers", "background_edit_source")
    op.drop_column("recording_speakers", "is_background")
