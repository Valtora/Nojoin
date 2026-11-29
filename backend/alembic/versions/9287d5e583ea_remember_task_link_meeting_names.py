"""Remember the meeting name on each task link.

``user_task_recordings.recording_name`` holds the linked meeting's name as the
task's user last had it. It is set when the link is made and again when their
access to a meeting shared with them ends, so the task keeps the name the
meeting had then and later renames no longer reach a former sharee. The owner
and the people it is still shared with see the live name (issue #1093).

Backfilled with each linked meeting's current name, the nearest to the name
at the end of a share that ended before this revision.

Revision ID: 9287d5e583ea
Revises: 6e20171d1ef9
"""

import sqlalchemy as sa
from alembic import op

revision = "9287d5e583ea"
down_revision = "6e20171d1ef9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_task_recordings",
        sa.Column("recording_name", sa.String(), nullable=True),
    )
    op.execute(
        "UPDATE user_task_recordings SET recording_name = ("
        "SELECT recordings.name FROM recordings"
        " WHERE recordings.id = user_task_recordings.recording_id)"
    )


def downgrade() -> None:
    op.drop_column("user_task_recordings", "recording_name")
