"""Add the address each calendar sends from.

``calendar_sources.sender_email`` holds the address a calendar's
invitations, updates, cancellations and replies go out from: for Proton the
calendar member's own address, which can differ from the address the account
signs in with, and for Google the account on calendars it owns. The calendar
tools show it as ``sends_from``. No backfill: every sync refreshes each
calendar's row from the provider's calendar list, so existing calendars gain
the address at their account's next sync.

Revision ID: 6e20171d1ef9
Revises: 1af393a1ca36
"""

import sqlalchemy as sa
from alembic import op

revision = "6e20171d1ef9"
down_revision = "1af393a1ca36"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "calendar_sources",
        sa.Column("sender_email", sa.String(length=320), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("calendar_sources", "sender_email")
