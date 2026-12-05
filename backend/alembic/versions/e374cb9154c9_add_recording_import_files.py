"""Add recording_import_files.

The files a joined batch import is made from (#993): one row per file, with
its place in the joined recording, its name, size and date, the parts it is
uploaded in, and once joined where it begins or why it was left out. Rows go
with their recording. Nothing existing changes.

Revision ID: e374cb9154c9
Revises: ca93f15bd027
"""

import sqlalchemy as sa
from alembic import op

revision = "e374cb9154c9"
down_revision = "ca93f15bd027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "recording_import_files",
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("recording_id", sa.BigInteger(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("file_modified_at", sa.DateTime(), nullable=True),
        sa.Column("first_sequence", sa.BigInteger(), nullable=False),
        sa.Column("part_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("detail", sa.String(length=255), nullable=True),
        sa.Column("offset_ms", sa.BigInteger(), nullable=True),
        sa.Column("duration_ms", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(
            ["recording_id"], ["recordings.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "recording_id", "position", name="uq_recording_import_files_position"
        ),
    )
    op.create_index(
        op.f("ix_recording_import_files_recording_id"),
        "recording_import_files",
        ["recording_id"],
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_recording_import_files_recording_id"),
        table_name="recording_import_files",
    )
    op.drop_table("recording_import_files")
