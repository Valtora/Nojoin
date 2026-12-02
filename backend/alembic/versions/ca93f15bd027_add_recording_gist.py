"""Add recordings.gist and recordings.gist_live.

The gist is the one- or two-sentence summary shown beside a meeting's title.
``gist_live`` marks one written during capture, from the transcript so far.
Existing recordings get no gist until they are next processed. Which titles a
user chose is already held by ``title_user_edited`` (bb518dd1f469, #889).

Revision ID: ca93f15bd027
Revises: f1a6c9d2e743
"""

import sqlalchemy as sa
from alembic import op

revision = "ca93f15bd027"
down_revision = "f1a6c9d2e743"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("recordings", sa.Column("gist", sa.Text(), nullable=True))
    op.add_column(
        "recordings",
        sa.Column("gist_live", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("recordings", "gist_live")
    op.drop_column("recordings", "gist")
