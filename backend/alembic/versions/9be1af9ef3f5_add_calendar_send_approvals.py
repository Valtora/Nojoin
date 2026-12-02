"""Add calendar send approvals.

``calendar_send_approvals`` holds an assistant's calendar create, update or
cancel that would email someone until the user approves or declines it in the
web app: the call's arguments, the event and recipients as the user reviews
them, the connection that asked, and how it ended. A request expires 24 hours
after it was made; rows are kept 30 days. Nothing existing changes.

Revision ID: 9be1af9ef3f5
Revises: 9287d5e583ea
"""

import sqlalchemy as sa
from alembic import op

revision = "9be1af9ef3f5"
down_revision = "9287d5e583ea"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "calendar_send_approvals",
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("grant_id", sa.String(length=64), nullable=True),
        sa.Column("client_name", sa.String(length=256), nullable=True),
        sa.Column("tool", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=True),
        sa.Column("connection_id", sa.BigInteger(), nullable=True),
        sa.Column("calendar_source_id", sa.BigInteger(), nullable=True),
        sa.Column("calendar_event_id", sa.BigInteger(), nullable=True),
        sa.Column("audit_id", sa.BigInteger(), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("calendar_name", sa.String(length=255), nullable=True),
        sa.Column("sends_from", sa.String(length=320), nullable=True),
        sa.Column("event_title", sa.String(length=512), nullable=True),
        sa.Column("event_start", sa.DateTime(), nullable=True),
        sa.Column("event_revision", sa.String(length=255), nullable=True),
        sa.Column("user_zone", sa.String(length=64), nullable=False),
        sa.Column("arguments", sa.JSON(), nullable=False),
        sa.Column("preview", sa.JSON(), nullable=False),
        sa.Column("recipients", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(length=32), nullable=True),
        sa.Column("error_message", sa.String(length=1000), nullable=True),
        sa.Column("result_summary", sa.String(length=1000), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["connection_id"], ["calendar_connections.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["calendar_source_id"], ["calendar_sources.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["calendar_event_id"], ["calendar_events.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["audit_id"], ["mcp_write_audit.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_calendar_send_approvals_user_id_created_at",
        "calendar_send_approvals",
        ["user_id", "created_at"],
    )
    op.create_index(
        "ix_calendar_send_approvals_status_expires_at",
        "calendar_send_approvals",
        ["status", "expires_at"],
    )
    op.create_index(
        "uq_calendar_send_approvals_user_idempotency_key",
        "calendar_send_approvals",
        ["user_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_table("calendar_send_approvals")
