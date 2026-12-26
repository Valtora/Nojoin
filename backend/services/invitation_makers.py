"""Invitations count only while the account that made them may still invite.

When an account loses the right to invite, by a role change, a deactivation or
a deletion, its open invitations are revoked in the same transaction. The link
checks its maker again when someone opens it or registers with it, which
covers one made at the same moment as the change.
"""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from backend.models.invitation import Invitation
from backend.models.user import User, UserRole
from backend.utils.time import utc_now

INVITATION_REVOKED_DETAIL = "Invitation has been revoked"


def may_invite(user: User) -> bool:
    """Whether ``user`` may make invitations, and so whether theirs work."""
    return user.is_active and (
        user.is_superuser or user.role in (UserRole.ADMIN, UserRole.OWNER)
    )


async def revoke_open_invitations(db: AsyncSession, user_id: int) -> None:
    """Revoke the invitations of ``user_id`` that someone could still use.

    One already used up or expired keeps its state, so the list still says
    what became of it. The caller commits.
    """
    await db.execute(
        update(Invitation)
        .where(
            col(Invitation.created_by_id) == user_id,
            col(Invitation.is_revoked).is_(False),
            or_(
                col(Invitation.expires_at).is_(None),
                col(Invitation.expires_at) >= utc_now(),
            ),
            # Null and 0 both mean no limit on uses.
            or_(
                col(Invitation.max_uses).is_(None),
                col(Invitation.max_uses) == 0,
                col(Invitation.used_count) < col(Invitation.max_uses),
            ),
        )
        .values(is_revoked=True)
        .execution_options(synchronize_session=False)
    )


async def refuse_if_maker_cannot_invite(
    db: AsyncSession, invitation: Invitation
) -> None:
    """Refuse an invitation whose maker is gone or may no longer invite.

    Every invitation is stored with its maker, and only deleting that account
    clears it: backups leave invitations out and a restore keeps every
    account. So an invitation without a maker is one whose maker was deleted.
    """
    maker = (
        await db.get(User, invitation.created_by_id)
        if invitation.created_by_id is not None
        else None
    )
    if maker is None or not may_invite(maker):
        raise HTTPException(status_code=400, detail=INVITATION_REVOKED_DETAIL)
