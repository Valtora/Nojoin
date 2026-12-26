"""Revoke open invitations whose maker may no longer invite.

An invitation now stops working when the account that made it loses the
administrator role, is deactivated or is deleted. This brings the invitations
from before that rule in line, so the list in Settings shows them as revoked. A
missing maker is a deleted one: every invitation is stored with its maker, and
no backup holds invitations. An invitation already used up or expired keeps its
state.

Downgrade changes nothing: which invitations were open before is not kept, and
a revoked one is replaced by making another.

Revision ID: c81f5e0a9d24
Revises: edb027025874
"""

from alembic import op

revision = "c81f5e0a9d24"
down_revision = "edb027025874"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE invitations
        SET is_revoked = true
        WHERE NOT is_revoked
          AND (expires_at IS NULL OR expires_at >= timezone('utc', now()))
          AND (coalesce(max_uses, 0) = 0 OR used_count < max_uses)
          AND NOT EXISTS (
              SELECT 1
              FROM users
              WHERE users.id = invitations.created_by_id
                AND users.is_active
                AND (users.is_superuser OR users.role IN ('admin', 'owner'))
          )
        """
    )


def downgrade() -> None:
    pass
