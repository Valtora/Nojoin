import logging
from dataclasses import dataclass
from typing import Any, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from backend.api.deps import (
    get_current_active_superuser,
    get_current_session_id,
    get_current_user,
    get_db,
)
from backend.api.error_handling import sanitized_http_exception
from backend.api.params import PageLimit, PageOffset, RowId
from backend.core.oidc_config import PasswordLoginPolicy, get_password_login_policy
from backend.core.security import hash_user_password, verify_password
from backend.models.invitation import Invitation
from backend.models.recording import Recording
from backend.models.user import (
    User,
    UserCreate,
    UserList,
    UserPasswordUpdate,
    UserRead,
    UserRole,
    UserUpdate,
)
from backend.models.user_identity import UserIdentity
from backend.seed_demo import seed_demo_data
from backend.services.invitation_makers import (
    INVITATION_REVOKED_DETAIL,
    may_invite,
    refuse_if_maker_cannot_invite,
    revoke_open_invitations,
)
from backend.services.jwt_revocation_service import bump_user_token_version
from backend.services.restore_requests import withdraw_every_ask_of
from backend.services.user_identities import (
    display_names,
    groups_of,
    has_no_password,
    identity_of,
)
from backend.services.usernames import claim_username, lock_usernames
from backend.utils.document_storage import (
    delete_document_files,
    recording_document_paths,
)
from backend.utils.invitation_roles import resolve_invitation_role
from backend.utils.rate_limit import enforce_rate_limit
from backend.utils.recording_storage import (
    delete_recording_artifacts_after_commit,
    recording_artifacts,
)
from backend.utils.time import utc_now

router = APIRouter()
logger = logging.getLogger(__name__)

SSO_ACCOUNT_PASSWORD_DETAIL = "sso_account_has_no_password"

REGISTER_RATE_LIMIT = 10
REGISTER_RATE_LIMIT_WINDOW_SECONDS = 60 * 60

# As many wrong current passwords as sign-in allows wrong passwords.
PASSWORD_CHANGE_RATE_LIMIT = 10
PASSWORD_CHANGE_RATE_LIMIT_WINDOW_SECONDS = 10 * 60


def resolve_created_user_privileges(
    current_user: User,
    user_in: UserCreate,
) -> tuple[str, bool]:
    requested_role = user_in.role or UserRole.USER
    valid_roles = {UserRole.ADMIN, UserRole.OWNER, UserRole.USER}
    if requested_role not in valid_roles:
        raise HTTPException(status_code=400, detail="Invalid role")

    if requested_role == UserRole.OWNER and current_user.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="Cannot create owner accounts")

    if user_in.is_superuser and not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Cannot create superuser accounts")

    return requested_role, bool(user_in.is_superuser and current_user.is_superuser)


LAST_OWNER_DETAIL = (
    "Nojoin needs at least one active Owner. Make another account an Owner "
    "before changing or removing this one."
)
LAST_SUPERUSER_DETAIL = (
    "No other active account has superuser rights, so this one cannot be "
    "deactivated, deleted or lose them."
)


@dataclass(frozen=True)
class PrivilegedAccounts:
    """The active Owners and superusers, as locked by ``lock_privileged_accounts``."""

    owner_ids: frozenset[int] = frozenset()
    superuser_ids: frozenset[int] = frozenset()


async def lock_privileged_accounts(db: AsyncSession) -> PrivilegedAccounts:
    """Lock every active Owner's and superuser's row and return their ids.

    Every change that can take the Owner role, superuser rights or an active
    account from one of them takes these locks before it reads its target, so
    two such changes run one after the other and the second counts what the
    first left: two accounts demoting or deleting each other at once cannot
    both succeed. One statement in id order, so every route takes the locks in
    the same order. FOR NO KEY UPDATE, so an insert that references one of
    these accounts, such as a new recording, does not wait on it.
    """
    rows = (
        await db.execute(
            select(User.id, User.role, User.is_superuser)
            .where(
                or_(User.role == UserRole.OWNER, User.is_superuser == True),
                User.is_active == True,
            )
            .order_by(User.id)
            .with_for_update(key_share=True)
        )
    ).all()
    return PrivilegedAccounts(
        owner_ids=frozenset(row.id for row in rows if row.role == UserRole.OWNER),
        superuser_ids=frozenset(row.id for row in rows if row.is_superuser),
    )


def refuse_removing_last_owner(owner_ids: frozenset[int], user_id: int) -> None:
    """Refuse a change that would leave the installation without an Owner.

    Granting the Owner role takes an Owner, so once none is left only a
    database edit could bring the role back.
    """
    if owner_ids == {user_id}:
        raise HTTPException(status_code=409, detail=LAST_OWNER_DETAIL)


def refuse_removing_last_superuser(superuser_ids: frozenset[int], user: User) -> None:
    """Refuse a change that would leave no active superuser.

    Backup and restore, the logs and editing users need superuser rights, and
    only a superuser can grant them, so once none is active only a database
    edit could bring them back.
    """
    if user.is_superuser and not superuser_ids - {user.id}:
        raise HTTPException(status_code=409, detail=LAST_SUPERUSER_DETAIL)


def _update_removes_access(user_in: UserUpdate) -> bool:
    return (
        user_in.is_active is False
        or user_in.is_superuser is False
        or (user_in.role is not None and user_in.role != UserRole.OWNER)
    )


def refuse_update_removing_access(
    accounts: PrivilegedAccounts, current_user: User, user: User, user_in: UserUpdate
) -> None:
    """Refuse an edit that would lock everyone out of a role or of superuser rights."""
    deactivates = user_in.is_active is False
    if deactivates and user.id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot deactivate yourself")
    if deactivates or user_in.is_superuser is False:
        refuse_removing_last_superuser(accounts.superuser_ids, user)
    if deactivates or (user_in.role is not None and user_in.role != UserRole.OWNER):
        refuse_removing_last_owner(accounts.owner_ids, user.id)


def authorize_role_change(current_user: User, user: User, role: str) -> None:
    # Authorization: only an owner may change an owner's role.
    if user.role == UserRole.OWNER and current_user.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="Cannot modify the owner")
    # Authorization: only an owner may promote a user to the owner role.
    if role == UserRole.OWNER and current_user.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="Cannot promote to owner")


@router.post("/register", response_model=UserRead)
async def register_user(
    *,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user_in: UserCreate,
) -> Any:
    """
    Register a new user with an invitation code.
    """
    if get_password_login_policy() is not PasswordLoginPolicy.ENABLED:
        # Accounts come from the identity provider; a password account made
        # here could not sign in anyway.
        raise HTTPException(status_code=403, detail="registration_disabled")
    await enforce_rate_limit(
        request,
        namespace="register",
        limit=REGISTER_RATE_LIMIT,
        window_seconds=REGISTER_RATE_LIMIT_WINDOW_SECONDS,
        detail="Too many registration attempts. Please try again later.",
    )

    if not user_in.invite_code:
        raise HTTPException(status_code=400, detail="Invitation code required")

    # Before the invitation's row, the order an administrator's edit takes them in.
    await lock_usernames(db)
    query = (
        select(Invitation)
        .where(Invitation.code == user_in.invite_code)
        .with_for_update()
    )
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

    invitation_role = resolve_invitation_role(
        invitation.role,
        invalid_detail="Invitation is invalid",
        owner_detail="Invitation is invalid",
    )
    await refuse_if_maker_cannot_invite(db, invitation)

    username = await claim_username(db, user_in.username)

    user = User(
        username=username,
        hashed_password=hash_user_password(user_in.password),
        role=invitation_role,
        invitation_id=invitation.id,
        is_superuser=False,
        force_password_change=False,
    )
    db.add(user)

    invitation.used_count += 1
    db.add(invitation)

    await db.commit()
    await db.refresh(user)

    try:
        await seed_demo_data(user.id)
    except Exception as e:  # noqa: BLE001 -- boundary: a failed demo seed must not fail the registration
        logger.warning(f"Failed to seed demo data: {e}")

    return user


class DirectoryUserRead(BaseModel):
    id: int
    username: str
    display_name: Optional[str] = None


class DirectoryGroupRead(BaseModel):
    name: str
    member_count: int


@router.get("/directory", response_model=List[DirectoryUserRead])
async def read_user_directory(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Active users other than the caller, for picking whom to share with.

    Any signed-in user may read it: sharing a meeting needs to know who else
    is on the install. It carries names only, never roles, emails or groups.
    """
    rows = (
        await db.execute(
            select(User.id, User.username)
            .where(User.is_active == True, User.id != current_user.id)  # noqa: E712
            .order_by(User.username)
        )
    ).all()
    names = await display_names(db, [user_id for user_id, _ in rows])
    return [
        DirectoryUserRead(
            id=user_id, username=username, display_name=names.get(user_id)
        )
        for user_id, username in rows
    ]


@router.get("/directory/groups", response_model=List[DirectoryGroupRead])
async def read_group_directory(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """The identity-provider groups the caller belongs to, with member counts.

    Only the caller's own groups: sharing with a group one is not in would
    reveal meetings to people the sharer cannot see, and listing every group
    would show the provider's group structure to anyone signed in.
    """
    own_groups = sorted(set(await groups_of(db, current_user)))
    if not own_groups:
        return []
    rows = await db.execute(
        select(UserIdentity.groups)
        .join(User, col(User.id) == col(UserIdentity.user_id))
        .where(User.is_active == True)  # noqa: E712
    )
    counts = dict.fromkeys(own_groups, 0)
    for (groups,) in rows.all():
        for group in set(groups or []):
            if group in counts:
                counts[group] += 1
    return [
        DirectoryGroupRead(name=name, member_count=counts[name]) for name in own_groups
    ]


@router.get("", response_model=UserList)
async def read_users_root(
    skip: PageOffset = 0,
    limit: PageLimit = 100,
    search: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Retrieve users (root path). Only for admins and owners.
    """
    if (
        current_user.role not in [UserRole.ADMIN, UserRole.OWNER]
        and not current_user.is_superuser
    ):
        raise HTTPException(status_code=403, detail="Not authorized")
    return await read_users(
        skip=skip, limit=limit, search=search, current_user=current_user, db=db
    )


@router.get("/", response_model=UserList)
async def read_users(
    skip: PageOffset = 0,
    limit: PageLimit = 100,
    search: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Retrieve users. Only for admins and owners.
    """
    if (
        current_user.role not in [UserRole.ADMIN, UserRole.OWNER]
        and not current_user.is_superuser
    ):
        raise HTTPException(status_code=403, detail="Not authorized")

    query = select(User)
    if search:
        query = query.where(User.username.ilike(f"%{search}%"))

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar_one()

    query = query.offset(skip).limit(limit).order_by(User.id)
    result = await db.execute(query)
    users = result.scalars().all()

    return UserList(items=users, total=total)


@router.post("/", response_model=UserRead)
async def create_user(
    *,
    db: AsyncSession = Depends(get_db),
    user_in: UserCreate,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Create new user manually. Only for admins and owners.
    """
    if (
        current_user.role not in [UserRole.ADMIN, UserRole.OWNER]
        and not current_user.is_superuser
    ):
        raise HTTPException(status_code=403, detail="Not authorized")

    username = await claim_username(db, user_in.username)

    role, is_superuser = resolve_created_user_privileges(current_user, user_in)

    user = User(
        username=username,
        hashed_password=hash_user_password(user_in.password),
        is_superuser=is_superuser,
        role=role,
        force_password_change=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    try:
        await seed_demo_data(user.id)
    except Exception as e:  # noqa: BLE001 -- boundary: a failed demo seed must not fail user creation
        logger.warning(f"Failed to seed demo data: {e}")

    return user


@router.delete("/{user_id}", response_model=UserRead)
async def delete_user(
    *,
    db: AsyncSession = Depends(get_db),
    user_id: RowId,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Delete a user. Only Admins and Owners.
    """
    if (
        current_user.role not in [UserRole.ADMIN, UserRole.OWNER]
        and not current_user.is_superuser
    ):
        raise HTTPException(status_code=403, detail="Not authorized")

    # These first, as in every change that can remove an Owner or a superuser.
    accounts = await lock_privileged_accounts(db)

    # Locked, as delete_recording locks its recording, before the document
    # paths are read below. An upload creating a recording for this user waits
    # on the lock, so no recording, nor any document of one, can be added that
    # the read misses and the cascade deletes, leaving its file behind. Locked
    # in the read itself, so a user deleted meanwhile is a 404.
    user = await db.get(User, user_id, with_for_update=True, populate_existing=True)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if user.id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot delete yourself")

    # Authorization: only an owner may delete an owner account.
    if user.role == UserRole.OWNER and current_user.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="Cannot delete the owner")

    refuse_removing_last_owner(accounts.owner_ids, user.id)
    refuse_removing_last_superuser(accounts.superuser_ids, user)

    # The recordings are locked too, in id order: a document insert waits on
    # its recording's lock, so none can commit a row the read misses either.
    recordings_result = await db.execute(
        select(Recording)
        .where(Recording.user_id == user_id)
        .order_by(Recording.id)
        .with_for_update()
    )
    recordings = recordings_result.scalars().all()

    # The user's recordings, and their documents, go by FK cascade. Their
    # files are removed once the delete has committed, so the locks are not
    # held while files are unlinked, and a failed commit keeps them.
    artifacts = [
        artifact
        for recording in recordings
        for artifact in recording_artifacts(recording)
    ]
    document_paths = await recording_document_paths(
        db, [recording.id for recording in recordings]
    )

    try:
        logger.info(f"User {current_user.id} deleting user {user_id}")
        # Their shares go by cascade, so an ask they made to bring back a
        # meeting is withdrawn as when they lose access any other way (#1093).
        await withdraw_every_ask_of(db, user)
        await revoke_open_invitations(db, user_id)
        await db.delete(user)
        await db.commit()
        logger.info(f"Successfully deleted user {user_id}")
    except Exception as e:  # noqa: BLE001 -- boundary: the delete is rolled back and becomes one sanitised 500
        await db.rollback()
        raise sanitized_http_exception(
            logger=logger,
            status_code=500,
            client_message="Failed to delete user.",
            log_message=f"Failed to delete user {user_id}.",
            exc=e,
        )

    # The delete has committed, so no cleanup failure may turn it into an
    # error. Neither call raises, so the document files still go.
    delete_recording_artifacts_after_commit(artifacts, logger=logger)
    await delete_document_files(document_paths, logger=logger)
    return user


@router.patch("/{user_id}/role", response_model=UserRead)
async def update_user_role(
    *,
    db: AsyncSession = Depends(get_db),
    user_id: RowId,
    role: str = Body(..., embed=True),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Update user role. Only Admins and Owners.
    """
    if (
        current_user.role not in [UserRole.ADMIN, UserRole.OWNER]
        and not current_user.is_superuser
    ):
        raise HTTPException(status_code=403, detail="Not authorized")

    if role not in [UserRole.ADMIN, UserRole.USER, UserRole.OWNER]:
        raise HTTPException(status_code=400, detail="Invalid role")

    removes_owner = role != UserRole.OWNER
    accounts = (
        await lock_privileged_accounts(db) if removes_owner else PrivilegedAccounts()
    )

    # Read after the lock, so a change another request just committed counts.
    user = await db.get(User, user_id, populate_existing=True)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    authorize_role_change(current_user, user, role)
    if removes_owner:
        refuse_removing_last_owner(accounts.owner_ids, user.id)

    could_invite = may_invite(user)
    user.role = role
    db.add(user)
    if could_invite and not may_invite(user):
        await revoke_open_invitations(db, user_id)
    await db.commit()
    await db.refresh(user)
    return user


class UserMeRead(UserRead):
    """The signed-in user, with how they relate to the identity provider."""

    auth_source: str = "local"
    oidc_linked: bool = False
    display_name: Optional[str] = None
    email: Optional[str] = None
    oidc_groups: List[str] = []


@router.get("/me", response_model=UserMeRead)
async def read_user_me(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Get current user.
    """
    assert current_user.id is not None
    identity = await identity_of(db, current_user.id)
    base = UserRead.model_validate(current_user).model_dump(
        exclude={"legal_acceptance_required"}
    )
    if identity is None:
        return UserMeRead(**base)
    return UserMeRead(
        **base,
        auth_source="oidc" if identity.created_account else "local",
        oidc_linked=True,
        display_name=identity.display_name,
        email=identity.email,
        oidc_groups=list(identity.groups or []),
    )


async def _apply_username(
    db: AsyncSession, user: User, username: Optional[str]
) -> bool:
    """Give ``user`` the username asked for, if any; True when it changed.

    The name the account already has passes unchecked, so an account whose name
    is older than the rules can still be edited.

    The caller bumps the account's ``token_version`` on a change. Tokens find
    their account by id and would outlive a rename, so the bump makes a new
    username a clean break: no session or connected app opened under the old
    name carries on under the new one.
    """
    if not username or username == user.username:
        return False
    claimed = await claim_username(db, username, user_id=user.id)
    changed = claimed != user.username
    user.username = claimed
    return changed


@router.put("/me", response_model=UserRead)
async def update_user_me(
    *,
    db: AsyncSession = Depends(get_db),
    user_in: UserUpdate,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Update own user.

    A new username signs the account out everywhere, as a password change does.
    """
    renamed = await _apply_username(db, current_user, user_in.username)

    db.add(current_user)
    if renamed:
        await bump_user_token_version(db, current_user, commit=False)
    await db.commit()
    await db.refresh(current_user)
    return current_user


LEGAL_ACCEPTANCE_SESSION_ONLY_DETAIL = (
    "Accept the terms of use in the Nojoin web app, which shows them."
)


@router.post("/me/legal-acceptance", response_model=UserRead)
async def accept_legal_terms(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    session_id: Optional[str] = Depends(get_current_session_id),
) -> Any:
    """
    Record that the signed-in user accepted the legal disclaimer (#1004).

    For the caller alone: no route accepts for someone else, and no user update
    sets or clears the time. Only a browser session may accept, from the page
    that shows the terms; an API token gets 403. The time comes from the
    server's clock, in UTC, and is written once. Accepting again changes nothing
    and answers as the first time did.
    """
    if session_id is None:
        raise HTTPException(
            status_code=403, detail=LEGAL_ACCEPTANCE_SESSION_ONLY_DETAIL
        )

    if current_user.legal_accepted_at is None:
        # Conditional on the time still being empty, so two tabs accepting at
        # once cannot overwrite each other's time.
        await db.execute(
            update(User)
            .where(
                col(User.id) == current_user.id,
                col(User.legal_accepted_at).is_(None),
            )
            .values(legal_accepted_at=utc_now())
        )
        await db.commit()
        await db.refresh(current_user)
    return current_user


@router.put("/me/password", response_model=Any)
async def update_password_me(
    *,
    request: Request,
    db: AsyncSession = Depends(get_db),
    body: UserPasswordUpdate,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Update own password.
    """
    assert current_user.id is not None
    if await has_no_password(db, current_user.id):
        raise HTTPException(status_code=403, detail=SSO_ACCOUNT_PASSWORD_DETAIL)
    await enforce_rate_limit(
        request,
        namespace="password-change",
        limit=PASSWORD_CHANGE_RATE_LIMIT,
        window_seconds=PASSWORD_CHANGE_RATE_LIMIT_WINDOW_SECONDS,
        discriminator=str(current_user.id),
        detail="Too many password change attempts. Please try again later.",
    )
    if not verify_password(body.current_password, current_user.hashed_password):
        raise HTTPException(status_code=400, detail="Incorrect password")

    current_user.hashed_password = hash_user_password(body.new_password)
    current_user.force_password_change = False
    db.add(current_user)
    await bump_user_token_version(db, current_user, commit=False)
    await db.commit()
    return {"message": "Password updated successfully"}


@router.patch("/{user_id}", response_model=UserRead)
async def update_user(
    *,
    db: AsyncSession = Depends(get_db),
    user_id: RowId,
    user_in: UserUpdate,
    current_user: User = Depends(get_current_active_superuser),
) -> Any:
    """
    Update a user. Only for superusers.
    """
    if user_in.username:
        await lock_usernames(db)
    accounts = (
        await lock_privileged_accounts(db)
        if _update_removes_access(user_in)
        else PrivilegedAccounts()
    )

    # Read after the lock, so a change another request just committed counts.
    user = await db.get(User, user_id, populate_existing=True)
    if not user:
        raise HTTPException(
            status_code=404,
            detail="The user with this id does not exist in the system",
        )
    if user_in.role is not None:
        authorize_role_change(current_user, user, user_in.role)
    refuse_update_removing_access(accounts, current_user, user, user_in)
    could_invite = may_invite(user)

    bump_required = await _apply_username(db, user, user_in.username)

    if user_in.password and await has_no_password(db, user_id):
        raise HTTPException(status_code=400, detail=SSO_ACCOUNT_PASSWORD_DETAIL)
    if user_in.password:
        user.hashed_password = hash_user_password(user_in.password)
        user.force_password_change = True
        bump_required = True

    if user_in.is_active is not None:
        if user.is_active and not user_in.is_active:
            bump_required = True
        user.is_active = user_in.is_active
    if user_in.is_superuser is not None:
        user.is_superuser = user_in.is_superuser
    if "ai_analysis_daily_limit" in user_in.model_fields_set:
        # Explicit null clears the override back to the install default.
        user.ai_analysis_daily_limit = user_in.ai_analysis_daily_limit
    if user_in.role is not None:
        user.role = user_in.role

    db.add(user)
    if could_invite and not may_invite(user):
        await revoke_open_invitations(db, user_id)
    if bump_required:
        await bump_user_token_version(db, user, commit=False)
    await db.commit()
    await db.refresh(user)
    return user


@router.post("/me/sessions/revoke-all")
async def revoke_my_sessions(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Invalidate every existing session, API token and MCP connector grant for
    the current user.

    The next request from any other browser, device, or API client will be
    rejected with 401 and the user will need to sign in again. The current
    request itself completes normally; the new ``token_version`` will only
    apply to subsequently presented tokens.
    """
    new_version = await bump_user_token_version(db, current_user)
    return {
        "revoked": True,
        "token_version": new_version,
    }


@router.post("/{user_id}/sessions/revoke-all")
async def revoke_user_sessions(
    *,
    db: AsyncSession = Depends(get_db),
    user_id: RowId,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Admin/Owner action to invalidate every session, API token and MCP connector
    grant for a target user. Useful when an account is suspected of being
    compromised.
    """
    if (
        current_user.role not in [UserRole.ADMIN, UserRole.OWNER]
        and not current_user.is_superuser
    ):
        raise HTTPException(status_code=403, detail="Not authorized")

    target = await db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    if target.role == UserRole.OWNER and current_user.role != UserRole.OWNER:
        raise HTTPException(
            status_code=403,
            detail="Only the owner can revoke owner sessions",
        )

    new_version = await bump_user_token_version(db, target)
    return {
        "revoked": True,
        "user_id": target.id,
        "token_version": new_version,
    }
