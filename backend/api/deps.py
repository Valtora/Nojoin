from datetime import UTC, datetime
from typing import Any, AsyncGenerator, Optional
from urllib.parse import urlparse

import jwt
from fastapi import Depends, HTTPException, Request, WebSocket, status
from fastapi.security import OAuth2PasswordBearer
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select
from starlette.requests import HTTPConnection

from backend.core.db import get_session
from backend.core.security import (
    API_ACCESS_SCOPE,
    API_TOKEN_TYPE,
    MCP_TOKEN_TYPE,
    SESSION_TOKEN_TYPE,
    USER_ID_CLAIM,
    WEB_SESSION_SCOPE,
    decode_access_token,
)
from backend.models.revoked_jwt import RevokedJwt
from backend.models.user import User, needs_legal_acceptance
from backend.utils.config_manager import LOCAL_WEB_ORIGINS, get_trusted_web_origin

reusable_oauth2 = OAuth2PasswordBearer(
    tokenUrl="/api/v1/login/access-token", auto_error=False
)

STANDARD_USER_TOKEN_TYPES = {SESSION_TOKEN_TYPE, API_TOKEN_TYPE}
# MCP connector tokens are deliberately NOT standard user tokens: they only
# authenticate the /mcp mount, never the general API. They are revocable so
# token_version bumps and the jti denylist contain them like sessions.
REVOCABLE_TOKEN_TYPES = {SESSION_TOKEN_TYPE, API_TOKEN_TYPE, MCP_TOKEN_TYPE}
STANDARD_USER_SCOPE_REQUIREMENTS = {
    SESSION_TOKEN_TYPE: {WEB_SESSION_SCOPE},
    API_TOKEN_TYPE: {API_ACCESS_SCOPE},
}
RECORDING_CLIENT_TOKEN_TYPES = STANDARD_USER_TOKEN_TYPES
RECORDING_CLIENT_INIT_SCOPE_REQUIREMENTS = STANDARD_USER_SCOPE_REQUIREMENTS
RECORDING_CLIENT_OPERATION_SCOPE_REQUIREMENTS = STANDARD_USER_SCOPE_REQUIREMENTS
PASSWORD_CHANGE_EXEMPT_ROUTES = {
    ("/api/v1/users/me", "GET"),
    ("/api/v1/users/me/password", "PUT"),
    ("/api/v1/login/logout", "POST"),
}
BROWSER_SESSION_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
BROWSER_SESSION_TRUST_ERROR_DETAIL = (
    "Browser session requests must originate from the trusted Nojoin web origin."
)
LOCAL_BROWSER_SESSION_HOSTNAMES = {
    "localhost",
    "127.0.0.1",
    "::1",
    "test",
    "testserver",
}


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async for session in get_session():
        yield session


def _get_bearer_token(authorization_header: Optional[str]) -> Optional[str]:
    if not authorization_header:
        return None

    scheme, _, token = authorization_header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None

    return token.strip()


def _extract_token_scopes(raw_scopes: object) -> set[str]:
    if isinstance(raw_scopes, str):
        return {raw_scopes}
    if isinstance(raw_scopes, (list, tuple, set)):
        return {scope for scope in raw_scopes if isinstance(scope, str)}
    return set()


def _normalise_request_origin(value: Optional[str]) -> Optional[str]:
    if not value:
        return None

    parsed = urlparse(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None

    default_port = 443 if parsed.scheme == "https" else 80
    if parsed.port and parsed.port != default_port:
        return f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
    return f"{parsed.scheme}://{parsed.hostname}"


def _get_browser_session_trusted_origins() -> set[str]:
    configured_origin = get_trusted_web_origin()
    trusted_origins = {configured_origin}
    configured_host = urlparse(configured_origin).hostname

    if configured_host and configured_host.lower() in LOCAL_BROWSER_SESSION_HOSTNAMES:
        for origin in LOCAL_WEB_ORIGINS:
            normalised = _normalise_request_origin(origin)
            if normalised:
                trusted_origins.add(normalised)

    return trusted_origins


def _get_request_source_origin(connection: HTTPConnection) -> Optional[str]:
    origin = _normalise_request_origin(connection.headers.get("origin"))
    if origin:
        return origin

    return _normalise_request_origin(connection.headers.get("referer"))


def _refuse_untrusted_origin(connection: HTTPConnection) -> None:
    request_origin = _get_request_source_origin(connection)
    if request_origin and request_origin in _get_browser_session_trusted_origins():
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=BROWSER_SESSION_TRUST_ERROR_DETAIL,
    )


def enforce_trusted_browser_origin(request: Request) -> None:
    if request.method.upper() in BROWSER_SESSION_SAFE_METHODS:
        return

    _refuse_untrusted_origin(request)


def enforce_trusted_websocket_origin(websocket: WebSocket) -> None:
    """Refuse a cookie-authenticated WebSocket handshake from another origin.

    The handshake is a GET, so the unsafe-method rule above would let it
    through, but CORS does not cover WebSockets: a page on any site can open
    one, and the browser sends the session cookie with it. Every handshake
    that authenticates with the cookie must therefore come from the trusted
    web origin, which browsers name in the Origin header.
    """
    _refuse_untrusted_origin(websocket)


def _resolve_request_token(
    request: Request,
    token: Optional[str],
) -> tuple[Optional[str], bool]:
    cookie_token = request.cookies.get("access_token")
    actual_token = token or cookie_token
    used_cookie_auth = token is None and cookie_token is not None
    return actual_token, used_cookie_auth


def enforce_password_change_policy(user: User, *, path: str, method: str) -> None:
    if not user.force_password_change:
        return

    if (path, method.upper()) in PASSWORD_CHANGE_EXEMPT_ROUTES:
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Password change required",
    )


# The refusal of a new capture or import from a user who has not accepted the
# legal disclaimer (#1004). The code is the stable part: the web app answers it
# by showing the notice, and an API client can match it. Only routes that
# create a recording from audio refuse; reading, every other feature and a
# capture or import that already exists carry on.
LEGAL_ACCEPTANCE_REQUIRED_CODE = "legal_acceptance_required"
LEGAL_ACCEPTANCE_REQUIRED_MESSAGE = (
    "Accept Nojoin's terms of use in the web app before you start a recording "
    "or import audio."
)


def legal_acceptance_refusal() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": LEGAL_ACCEPTANCE_REQUIRED_CODE,
            "message": LEGAL_ACCEPTANCE_REQUIRED_MESSAGE,
        },
    )


def enforce_legal_acceptance(user: User) -> None:
    """Refuse a new recording from a user who has not accepted the terms.

    Called in the body of each route that creates a recording from audio, not
    as a dependency, so a caller that invokes the route function directly, as
    the MCP tools do with the routes they wrap, cannot skip it.
    """
    if needs_legal_acceptance(
        is_superuser=user.is_superuser, legal_accepted_at=user.legal_accepted_at
    ):
        raise legal_acceptance_refusal()


def _account_predates_token(user: User, payload: dict[str, Any]) -> bool:
    """Whether ``user`` existed when the token was issued.

    No token can belong to an account created after it, so a token never
    reaches an account that took over its id or, for a token from before the
    user id claim, its username. ``iat`` has whole seconds, so the account's
    creation time is compared to the second.
    """
    issued_at = payload.get("iat")
    if not isinstance(issued_at, (int, float)) or isinstance(issued_at, bool):
        return False
    issued = datetime.fromtimestamp(int(issued_at), UTC).replace(tzinfo=None)
    return user.created_at.replace(microsecond=0) <= issued


async def resolve_token_user(
    db: AsyncSession, payload: dict[str, Any]
) -> Optional[User]:
    """The account a verified user token was issued to, or None.

    Tokens name the account by its id (``uid``). A token minted before that
    claim existed (before 4.0.0) names it only by username (``sub``), which
    can pass to another account. Such a token is still honoured until it
    expires, 12 hours at most, so an upgrade signs nobody out, but only for
    an account created before it was issued; the caller also checks its
    ``token_version``. Once no such token can still be unexpired, the username
    branch can go.
    """
    user_id = payload.get(USER_ID_CLAIM)
    if user_id is not None:
        if not isinstance(user_id, int) or isinstance(user_id, bool):
            return None
        query = select(User).where(User.id == user_id)
    else:
        username = payload.get("sub")
        if not isinstance(username, str) or not username:
            return None
        query = select(User).where(User.username == username)

    user = (await db.execute(query)).scalar_one_or_none()
    if user is None or not _account_predates_token(user, payload):
        return None
    return user


async def get_authenticated_token_details(
    db: AsyncSession,
    actual_token: str,
    *,
    allowed_token_types: set[str],
    required_scopes_by_type: Optional[dict[str, set[str]]] = None,
) -> tuple[User, dict[str, Any]]:
    try:
        payload = decode_access_token(actual_token)
        token_type = payload.get("token_type")

        if token_type not in allowed_token_types:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials",
                headers={"WWW-Authenticate": "Bearer"},
            )

        token_scopes = _extract_token_scopes(payload.get("scopes"))
        required_scopes = (required_scopes_by_type or {}).get(token_type, set())
        if required_scopes and not required_scopes.issubset(token_scopes):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Token does not have the required scope",
            )
    except (jwt.PyJWTError, ValidationError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = await resolve_token_user(db, payload)

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        # 401, like any session that has ended: the web app then asks for a
        # sign-in instead of retrying, and nginx's check before an upload
        # (nginx/upload.conf) passes on only a 401 or a 403.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Inactive user",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if token_type in REVOCABLE_TOKEN_TYPES:
        token_version = payload.get("tv")
        if not isinstance(token_version, int) or token_version != user.token_version:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session has been invalidated. Please sign in again.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        jti = payload.get("jti")
        if isinstance(jti, str) and jti:
            revoked = await db.execute(select(RevokedJwt).where(RevokedJwt.jti == jti))
            if revoked.scalar_one_or_none() is not None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token has been revoked",
                    headers={"WWW-Authenticate": "Bearer"},
                )

    return user, payload


async def get_authenticated_user_from_token(
    db: AsyncSession,
    actual_token: str,
    *,
    allowed_token_types: set[str],
    required_scopes_by_type: Optional[dict[str, set[str]]] = None,
) -> User:
    user, _ = await get_authenticated_token_details(
        db,
        actual_token,
        allowed_token_types=allowed_token_types,
        required_scopes_by_type=required_scopes_by_type,
    )
    return user


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: Optional[str] = Depends(reusable_oauth2),
) -> User:
    actual_token, used_cookie_auth = _resolve_request_token(request, token)

    if not actual_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if used_cookie_auth:
        enforce_trusted_browser_origin(request)

    user = await get_authenticated_user_from_token(
        db,
        actual_token,
        allowed_token_types=STANDARD_USER_TOKEN_TYPES,
        required_scopes_by_type=STANDARD_USER_SCOPE_REQUIREMENTS,
    )
    enforce_password_change_policy(user, path=request.url.path, method=request.method)
    return user


async def get_current_session_id(
    request: Request,
    token: Optional[str] = Depends(reusable_oauth2),
) -> Optional[str]:
    """The ``jti`` of the browser session making this request, or ``None``.

    Each sign-in mints one session token with its own ``jti`` and nothing
    refreshes it, so the ``jti`` identifies a single login. This only reads the
    claim: depend on it beside ``get_current_user``, which authenticates the
    same token. Bearer API tokens are not sessions and yield ``None``.
    """
    actual_token, _ = _resolve_request_token(request, token)
    if not actual_token:
        return None
    try:
        payload = decode_access_token(actual_token)
    except jwt.PyJWTError:
        return None
    if payload.get("token_type") != SESSION_TOKEN_TYPE:
        return None
    jti = payload.get("jti")
    return jti if isinstance(jti, str) and jti else None


async def get_current_user_stream(
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: Optional[str] = Depends(reusable_oauth2),
) -> User:
    actual_token, used_cookie_auth = _resolve_request_token(request, token)

    if not actual_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if used_cookie_auth:
        enforce_trusted_browser_origin(request)

    user = await get_authenticated_user_from_token(
        db,
        actual_token,
        allowed_token_types=STANDARD_USER_TOKEN_TYPES,
        required_scopes_by_type=STANDARD_USER_SCOPE_REQUIREMENTS,
    )
    enforce_password_change_policy(user, path=request.url.path, method=request.method)
    return user


async def get_current_recording_client_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: Optional[str] = Depends(reusable_oauth2),
    recording_id: Optional[str] = None,
) -> User:
    user, _ = await get_current_recording_client_details(
        request,
        db,
        token,
        recording_id,
    )
    return user


async def get_current_recording_client_details(
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: Optional[str] = Depends(reusable_oauth2),
    recording_id: Optional[str] = None,
) -> tuple[User, dict[str, Any]]:
    actual_token, used_cookie_auth = _resolve_request_token(request, token)

    if not actual_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if used_cookie_auth:
        enforce_trusted_browser_origin(request)

    required_scopes = (
        RECORDING_CLIENT_OPERATION_SCOPE_REQUIREMENTS
        if recording_id is not None
        else RECORDING_CLIENT_INIT_SCOPE_REQUIREMENTS
    )
    user, payload = await get_authenticated_token_details(
        db,
        actual_token,
        allowed_token_types=RECORDING_CLIENT_TOKEN_TYPES,
        required_scopes_by_type=required_scopes,
    )

    request.state.recording_client_payload = payload
    enforce_password_change_policy(user, path=request.url.path, method=request.method)
    return user, payload


async def get_current_active_superuser(
    current_user: User = Depends(get_current_user),
) -> User:
    if not current_user.is_superuser:
        raise HTTPException(
            status_code=400, detail="The user doesn't have enough privileges"
        )
    return current_user


async def get_current_admin_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """
    Allow access if user is OWNER, ADMIN, or a SUPERUSER.
    """
    allowed_roles = ["owner", "admin"]
    if current_user.role not in allowed_roles and not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Not authorized")
    return current_user


async def get_current_user_ws(
    websocket: WebSocket,
    db: AsyncSession = Depends(get_db),
) -> User:
    """
    Dedicated dependency for WebSocket authentication.
    Bypasses OAuth2PasswordBearer which fails in WS context.
    """
    bearer_token = _get_bearer_token(websocket.headers.get("authorization"))
    actual_token = bearer_token or websocket.cookies.get("access_token")
    if not actual_token:
        # A WebSocket handshake cannot carry the WWW-Authenticate header an
        # HTTPException would normally set, so this raises a plain 401 and
        # leaves FastAPI to close the connection.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated"
        )
    if bearer_token is None:
        enforce_trusted_websocket_origin(websocket)

    user = await get_authenticated_user_from_token(
        db,
        actual_token,
        allowed_token_types=STANDARD_USER_TOKEN_TYPES,
        required_scopes_by_type=STANDARD_USER_SCOPE_REQUIREMENTS,
    )
    if user.force_password_change:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Password change required"
        )
    return user


async def get_current_active_superuser_ws(
    current_user: User = Depends(get_current_user_ws),
) -> User:
    if not current_user.is_superuser:
        raise HTTPException(
            status_code=400, detail="The user doesn't have enough privileges"
        )
    return current_user
