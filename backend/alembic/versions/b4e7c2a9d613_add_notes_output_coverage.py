"""Persist the transcript coverage of extra notes sets.

Revision ID: b4e7c2a9d613
Revises: a8d3e6b1c942
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b4e7c2a9d613"
down_revision = "a8d3e6b1c942"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "notes_outputs",
        sa.Column(
            "notes_coverage",
            sa.JSON().with_variant(JSONB(), "postgresql"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("notes_outputs", "notes_coverage")
