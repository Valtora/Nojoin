"""Add glossary suggestions and their dismissals.

``glossary_suggestion_lists`` holds one list of suggested glossary terms per
meeting, shared by everyone who can open it, with the claim of the run that
writes it. ``glossary_suggestion_dismissals`` holds the terms each person
dismissed on a meeting, keyed by the term's glossary key. Both go with their
meeting, and a dismissal with its person.

New tables only, so there is nothing to backfill. Downgrade drops both, and
every list and dismissal with them.

Revision ID: a6997c008715
Revises: 97d96e9424cf
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "a6997c008715"
down_revision = "97d96e9424cf"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "glossary_suggestion_lists",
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
            "recording_id", name="uq_glossary_suggestion_lists_recording_id"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "glossary_suggestion_dismissals",
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("recording_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("term_key", sa.String(length=255), nullable=False),
        sa.ForeignKeyConstraint(
            ["recording_id"], ["recordings.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.UniqueConstraint(
            "user_id",
            "recording_id",
            "term_key",
            name="uq_glossary_suggestion_dismissals_user_recording_term",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_glossary_suggestion_dismissals_recording_id",
        "glossary_suggestion_dismissals",
        ["recording_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_glossary_suggestion_dismissals_recording_id",
        table_name="glossary_suggestion_dismissals",
    )
    op.drop_table("glossary_suggestion_dismissals")
    op.drop_table("glossary_suggestion_lists")
