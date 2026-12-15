"""Record how each browser capture was captured (#1215).

``recordings.capture_provenance`` holds the capture mode, each channel's source
and the processing the browser granted, and every later change of source with
its place on the audio timeline (``backend/utils/capture_provenance.py``).

Every existing recording, and every import, has none: the browser's reports
were only ever logged. Downgrade drops the column and every record with it.

Revision ID: 97d96e9424cf
Revises: c5d8e2f4a613
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "97d96e9424cf"
down_revision = "c5d8e2f4a613"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "recordings",
        sa.Column(
            "capture_provenance",
            sa.JSON(none_as_null=True).with_variant(
                JSONB(none_as_null=True), "postgresql"
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("recordings", "capture_provenance")
