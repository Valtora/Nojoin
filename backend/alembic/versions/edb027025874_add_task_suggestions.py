"""Add task suggestions and each person's choices about them.

``task_suggestion_lists`` holds one list of suggested tasks per meeting, shared
by everyone who can open it, with the claim of the run that writes it.
``task_suggestion_choices`` holds the suggestions each person dismissed or
added on a meeting, keyed by the suggestion's key. Both go with their meeting,
and a choice with its person.

New tables only, so there is nothing to backfill. Downgrade drops both, and
every list and choice with them. Tasks already added stay.

Revision ID: edb027025874
Revises: a6997c008715
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "edb027025874"
down_revision = "a6997c008715"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "task_suggestion_lists",
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("recording_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "suggestions",
            sa.JSON().with_variant(JSONB(), "postgresql"),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column("requested_by_user_id", sa.BigInteger(), nullable=True),
        sa.Column("generated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["recording_id"], ["recordings.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["requested_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.UniqueConstraint(
            "recording_id", name="uq_task_suggestion_lists_recording_id"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "task_suggestion_choices",
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("recording_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("item_key", sa.String(length=255), nullable=False),
        sa.Column("choice", sa.String(length=16), nullable=False),
        sa.ForeignKeyConstraint(
            ["recording_id"], ["recordings.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.UniqueConstraint(
            "user_id",
            "recording_id",
            "item_key",
            name="uq_task_suggestion_choices_user_recording_item",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_task_suggestion_choices_recording_id",
        "task_suggestion_choices",
        ["recording_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_task_suggestion_choices_recording_id",
        table_name="task_suggestion_choices",
    )
    op.drop_table("task_suggestion_choices")
    op.drop_table("task_suggestion_lists")
