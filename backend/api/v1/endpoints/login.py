from datetime import timedelta
from typing import Any

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.api.deps import (
    enforce_trusted_browser_origin,
    get_db,
    resolve_token_user,
)
from backend.core import security
from backend.core.oidc_config import PasswordLoginPolicy, get_password_login_policy
from backend.models.user import User, UserRole, needs_legal_acceptance
from backend.services.jwt_revocation_service import revoke_jwt_by_payload
from backend.services.usernames import stored_form
from backend.utils.rate_limit import enforce_rate_limit

router = APIRouter()

LOGIN_RATE_LIMIT = 10
LOGIN_RATE_LIMIT_WINDOW_SECONDS = 10 * 60


def _build_login_metadata(user: User) -> dict[str, Any]:
    return {
        "force_password_change": user.force_password_change,
        "is_superuser": user.is_superuser,
        "username": user.username,
        # Tells an API client up front that a new capture or import will be
        # refused until the terms are accepted in the web app (#1004).
        "legal_acceptance_required": needs_legal_acceptance(
            is_superuser=user.is_superuser,
            legal_accepted_at=user.legal_accepted_at,
        ),
    }


PASSWORD_LOGIN_DISABLED_DETAIL = "password_login_disabled"


def password_login_refusal() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=PASSWORD_LOGIN_DISABLED_DETAIL,
    )


def password_login_allowed_for(user: User) -> bool:
    """Whether NOJOIN_PASSWORD_LOGIN lets ``user`` sign in with a password."""
    policy = get_password_login_policy()
    if policy is PasswordLoginPolicy.DISABLED:
        return False
    if policy is PasswordLoginPolicy.OWNER_ONLY:
        return user.role == UserRole.OWNER
    return True


async def _account_named(db: AsyncSession, typed: str) -> User | None:
    """The account with this username, matched as stored, capitals included.

    A name found nowhere as typed is tried once more as a new one is stored. A
    password manager keeps what was typed at registration, a trailing space
    included, and registration drops it. The name as typed goes first, so an
    account stored with that space is still the one found.
    """
    for username in dict.fromkeys((typed, stored_form(typed))):
        result = await db.execute(select(User).where(User.username == username))
        user = result.scalar_one_or_none()
        if user is not None:
            return user
    return None


async def _authenticate_user_credentials(
    db: AsyncSession,
    form_data: OAuth2PasswordRequestForm,
) -> User:
    if get_password_login_policy() is PasswordLoginPolicy.DISABLED:
        raise password_login_refusal()

    user = await _account_named(db, form_data.username)

    # An unknown username costs a password check too, so the answer's timing
    # does not tell which accounts exist.
    password_matches = security.verify_sign_in_password(
        form_data.password, user.hashed_password if user else None
    )
    if user is None or not password_matches:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Incorrect username or password",
        )
    if not user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    # Checked after the password, so the refusal tells nobody without the
    # password which accounts exist or what role they have.
    if not password_login_allowed_for(user):
        raise password_login_refusal()

    return user


def issue_browser_session(response: Response, user: User) -> dict[str, Any]:
    """Set the HttpOnly session cookie for ``user`` and return UI metadata.

    Shared by password and SSO sign-in so both produce the same session.
    """
    session_expires = timedelta(minutes=security.SESSION_TOKEN_EXPIRE_MINUTES)
    token = security.create_access_token(
        user.username,
        token_type=security.SESSION_TOKEN_TYPE,
        scopes=[security.WEB_SESSION_SCOPE],
        expires_delta=session_expires,
        token_version=user.token_version,
        user_id=user.id,
    )

    response.set_cookie(
        key="access_token",
        value=token,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=security.SESSION_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )
    return _build_login_metadata(user)


@router.post("/login/access-token")
async def login_access_token(
    request: Request,
    db: AsyncSession = Depends(get_db),
    form_data: OAuth2PasswordRequestForm = Depends(),
) -> Any:
    """
    OAuth2-compatible bearer token login for explicit API clients.
    """
    await enforce_rate_limit(
        request,
        namespace="login",
        limit=LOGIN_RATE_LIMIT,
        window_seconds=LOGIN_RATE_LIMIT_WINDOW_SECONDS,
        detail="Too many login attempts. Please try again later.",
    )

    user = await _authenticate_user_credentials(db, form_data)

    access_token_expires = timedelta(minutes=security.API_TOKEN_EXPIRE_MINUTES)
    token = security.create_access_token(
        user.username,
        token_type=security.API_TOKEN_TYPE,
        scopes=[security.API_ACCESS_SCOPE],
        expires_delta=access_token_expires,
        token_version=user.token_version,
        user_id=user.id,
    )

    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": security.API_TOKEN_EXPIRE_MINUTES * 60,
        **_build_login_metadata(user),
    }


@router.post("/login/session")
async def login_session(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    form_data: OAuth2PasswordRequestForm = Depends(),
) -> Any:
    """
    Browser session login. Sets a secure HttpOnly cookie and returns UI metadata only.
    """
    enforce_trusted_browser_origin(request)

    await enforce_rate_limit(
        request,
        namespace="login",
        limit=LOGIN_RATE_LIMIT,
        window_seconds=LOGIN_RATE_LIMIT_WINDOW_SECONDS,
        detail="Too many login attempts. Please try again later.",
    )

    user = await _authenticate_user_credentials(db, form_data)
    return issue_browser_session(response, user)


@router.post("/login/logout")
async def logout_user(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Endpoint to clear the HttpOnly access token on logout.

    The captured JWT itself is added to the revocation denylist so that any
    copy outside the browser cookie also stops verifying immediately. The web
    app then sends ``/login/clear-cache``.
    """
    enforce_trusted_browser_origin(request)

    cookie_token = request.cookies.get("access_token")
    if cookie_token:
        try:
            payload = security.decode_access_token(cookie_token)
        except jwt.PyJWTError:
            payload = None
        if payload and payload.get("token_type") == security.SESSION_TOKEN_TYPE:
            user = await resolve_token_user(db, payload)
            if user is not None:
                await revoke_jwt_by_payload(
                    db,
                    payload,
                    user,
                    reason="logout",
                )

    response.delete_cookie(
        key="access_token",
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )
    return {"message": "Logged out successfully"}


@router.post("/login/clear-cache", status_code=status.HTTP_204_NO_CONTENT)
async def clear_browser_cache(request: Request) -> Response:
    """
    Tell the browser to drop its HTTP cache, which holds the recordings and
    images opened while signed in.

    Apart from the logout, because a browser may hold this answer while it goes
    through its whole cache. It needs no session: a browser asks once its own
    has ended. Storage stays: recorded audio still to be uploaded is kept
    there, for its owner alone.
    """
    enforce_trusted_browser_origin(request)
    return Response(
        status_code=status.HTTP_204_NO_CONTENT,
        headers={"Clear-Site-Data": '"cache"'},
    )
