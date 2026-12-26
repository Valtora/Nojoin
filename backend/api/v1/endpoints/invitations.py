from datetime import datetime, timedelta
from typing import Any, List, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import desc
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlmodel import select

from backend.api.deps import get_current_user, get_db
from backend.api.params import INTEGER_MAX, PageLimit, PageOffset, RowId
from backend.models.invitation import Invitation
from backend.models.user import User, UserRole
from backend.services.invitation_makers import (
    INVITATION_REVOKED_DETAIL,
    refuse_if_maker_cannot_invite,
)
from backend.utils.config_manager import get_trusted_web_origin
from backend.utils.invitation_roles import resolve_invitation_role
from backend.utils.rate_limit import enforce_rate_limit
from backend.utils.time import utc_now

router = APIRouter()

INVITATION_VALIDATE_RATE_LIMIT = 30
INVITATION_VALIDATE_WINDOW_SECONDS = 10 * 60
# A century: the settings page offers up to a year, and a few million days
# puts the expiry past the last date Python holds, which answered 500.
MAX_INVITATION_DAYS = 36_500


class InvitationCreate(BaseModel):
    role: str = "user"
    # 0 for either means no limit: an invitation that never expires, or one
    # with unlimited uses.
    expires_in_days: int = Field(default=7, ge=0, le=MAX_INVITATION_DAYS)
    max_uses: int = Field(default=1, ge=0, le=INTEGER_MAX)


class InvitationRead(BaseModel):
    id: int
    code: str
    role: str
    expires_at: datetime | None
    max_uses: int | None
    used_count: int
    is_revoked: bool
    # Null once the account that made it is deleted.
    created_by_id: int | None
    link: str
    users: List[str] = []


class InvitationValidationRead(BaseModel):
    valid: bool


def get_invite_base_url() -> str:
    return get_trusted_web_origin().rstrip("/")


@router.post("/", response_model=InvitationRead)
async def create_invitation(
    *,
    db: AsyncSession = Depends(get_db),
    invitation_in: InvitationCreate,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Create a new invitation. Only Admins and Owners can create invites.
    """
    if (
        current_user.role not in [UserRole.ADMIN, UserRole.OWNER]
        and not current_user.is_superuser
    ):
        raise HTTPException(status_code=403, detail="Not authorized")

    invitation_role = resolve_invitation_role(
        invitation_in.role,
        invalid_detail="Invalid invitation role",
        owner_detail="Owner invitations are not allowed",
    )

    expires_at = None
    if invitation_in.expires_in_days:
        expires_at = utc_now() + timedelta(days=invitation_in.expires_in_days)

    invitation = Invitation(
        role=invitation_role,
        expires_at=expires_at,
        max_uses=invitation_in.max_uses,
        created_by_id=current_user.id,
    )
    db.add(invitation)
    await db.commit()
    await db.refresh(invitation)

    web_app_url = get_invite_base_url()
    link = f"{web_app_url}/register?invite={invitation.code}"

    return InvitationRead(**invitation.model_dump(), link=link, users=[])


@router.get("/", response_model=List[InvitationRead])
async def read_invitations(
    skip: PageOffset = 0,
    limit: PageLimit = 100,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Retrieve invitations. Only Admins and Owners.
    """
    if (
        current_user.role not in [UserRole.ADMIN, UserRole.OWNER]
        and not current_user.is_superuser
    ):
        raise HTTPException(status_code=403, detail="Not authorized")

    query = (
        select(Invitation)
        .options(selectinload(cast(Any, Invitation.users)))
        .offset(skip)
        .limit(limit)
        .order_by(desc(cast(Any, Invitation.id)))
    )
    result = await db.execute(query)
    invitations = result.scalars().all()

    web_app_url = get_invite_base_url()

    res = []
    for inv in invitations:
        link = f"{web_app_url}/register?invite={inv.code}"
        usernames = [u.username for u in inv.users]
        res.append(InvitationRead(**inv.model_dump(), link=link, users=usernames))
    return res


@router.post("/{id}/revoke", response_model=InvitationRead)
async def revoke_invitation(
    *,
    db: AsyncSession = Depends(get_db),
    id: RowId,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Revoke an invitation.
    """
    if (
        current_user.role not in [UserRole.ADMIN, UserRole.OWNER]
        and not current_user.is_superuser
    ):
        raise HTTPException(status_code=403, detail="Not authorized")

    invitation = await db.get(Invitation, id)
    if not invitation:
        raise HTTPException(status_code=404, detail="Invitation not found")

    invitation.is_revoked = True
    db.add(invitation)
    await db.commit()
    await db.refresh(invitation)

    web_app_url = get_invite_base_url()
    link = f"{web_app_url}/register?invite={invitation.code}"

    return InvitationRead(**invitation.model_dump(), link=link, users=[])


@router.delete("/{id}", response_model=InvitationRead)
async def delete_invitation(
    *,
    db: AsyncSession = Depends(get_db),
    id: RowId,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Permanently delete an invitation.
    """
    if (
        current_user.role not in [UserRole.ADMIN, UserRole.OWNER]
        and not current_user.is_superuser
    ):
        raise HTTPException(status_code=403, detail="Not authorized")

    invitation = await db.get(Invitation, id)
    if not invitation:
        raise HTTPException(status_code=404, detail="Invitation not found")

    await db.delete(invitation)
    await db.commit()

    web_app_url = get_invite_base_url()
    link = f"{web_app_url}/register?invite={invitation.code}"

    return InvitationRead(**invitation.model_dump(), link=link, users=[])


@router.get("/validate/{code}", response_model=InvitationValidationRead)
async def validate_invitation(
    request: Request,
    code: str,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Check if an invitation code is valid. Public endpoint.
    """
    await enforce_rate_limit(
        request,
        namespace="invitation-validate",
        limit=INVITATION_VALIDATE_RATE_LIMIT,
        window_seconds=INVITATION_VALIDATE_WINDOW_SECONDS,
        detail="Too many invitation validation requests. Please try again later.",
    )

    query = select(Invitation).where(Invitation.code == code)
    result = await db.execute(query)
    invitation = result.scalar_one_or_none()

    if not invitation:
        raise HTTPException(status_code=404, detail="Invalid invitation code")

    if invitation.is_revoked:
        raise HTTPException(status_code=400, detail=INVITATION_REVOKED_DETAIL)

    if invitation.expires_at and invitation.expires_at < utc_now():
        raise HTTPException(status_code=400, detail="Invitation has expired")

    if invitation.max_uses and invitation.used_count >= invitation.max_uses:
        raise HTTPException(status_code=400, detail="Invitation usage limit reached")

    resolve_invitation_role(
        invitation.role,
        invalid_detail="Invitation is invalid",
        owner_detail="Invitation is invalid",
    )
    await refuse_if_maker_cannot_invite(db, invitation)

    return {"valid": True}
