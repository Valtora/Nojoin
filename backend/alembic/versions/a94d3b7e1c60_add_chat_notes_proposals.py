"""Add the notes a chat answer proposes to chat messages.

``chat_messages.notes_proposal`` holds the meeting notes an answer proposed,
the revision of the notes they were written from and what would change, until
the person who asked accepts or dismisses them. NULL for every other message.

One nullable column, so there is nothing to backfill. Downgrade drops it, and
every proposal nobody decided on with it. The meetings' notes stay as they are.

Revision ID: a94d3b7e1c60
Revises: c81f5e0a9d24
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "a94d3b7e1c60"
down_revision = "c81f5e0a9d24"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_messages",
        sa.Column(
            "notes_proposal",
            sa.JSON(none_as_null=True).with_variant(
                JSONB(none_as_null=True), "postgresql"
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("chat_messages", "notes_proposal")
