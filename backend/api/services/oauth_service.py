"""OAuth 2.1 authorization-server logic for the Nojoin MCP connector.

Implements the pieces required for spec-compliant MCP clients (claude.ai
custom connectors, Claude Code) to connect with only the server URL:

- Dynamic Client Registration (RFC 7591) for public clients.
- PKCE-bound (S256) single-use authorization codes.
- Access-token issuance as short-lived ``mcp``-type JWTs on the existing
  signing keyring, so a ``token_version`` bump ends them like sessions.
- Rotating opaque refresh tokens grouped into grants. Reuse of a rotated
  refresh token revokes the whole grant family (RFC 9700 guidance). A
  refresh token carries no ``token_version``, so ``bump_user_token_version``
  revokes the user's grants itself.

Plaintext codes and refresh tokens are never stored; only SHA-256 hashes.
"""

import hashlib
import json
import logging
import re
import secrets
import uuid
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Optional
from urllib.parse import urlparse

from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.core import security
from backend.models.oauth import (
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthRefreshToken,
)
from backend.models.user import User
from backend.utils.config_manager import get_trusted_web_origin
from backend.utils.hidden_chars import without_hidden
from backend.utils.time import utc_now

logger = logging.getLogger(__name__)

AUTHORIZATION_CODE_TTL_SECONDS = 60
REFRESH_TOKEN_TTL_DAYS = 180
MAX_REDIRECT_URIS = 8
SUPPORTED_SCOPES = {security.MCP_READ_SCOPE, security.MCP_WRITE_SCOPE}
# MCP clients (claude.ai, Claude Code) request no scope, so the default is
# what real grants receive: read plus the recoverable write scope, both
# listed on the consent page. Grants issued before a scope existed keep
# their recorded scope until the user reconnects. Unknown scopes are
# rejected outright; a client whose stored grant names one must be
# removed and re-added rather than silently narrowed.
DEFAULT_SCOPE = " ".join(sorted(SUPPORTED_SCOPES))

_LOOPBACK_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}

# The consent page names an app by the host its redirect URI sends the browser
# to, never by the client_name it registered with, since registration is open
# to anyone. Only an HTTPS redirect to one of these hosts gets the product's
# name and logo. claude.ai, Claude Desktop, mobile and Cowork all return to
# https://claude.ai/api/mcp/auth_callback. Claude Code and Codex use loopback
# redirects, which any program on the user's computer can register, so the page
# describes those as an app on this computer and names none. Add a host only
# when the product's own documentation gives it as its redirect.
VERIFIED_REDIRECT_HOSTS: dict[str, str] = {"claude.ai": "claude"}

# A host and optional port in plain ASCII, which a browser and urlparse read
# the same way. Userinfo, a backslash, percent-encoding or a non-ASCII
# lookalike could send the browser to a host other than the one the consent
# page shows, so a redirect URI without this form is refused at /authorize.
_PLAIN_AUTHORITY = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.?"
    r"|\[[0-9a-f:.]+\])(?::[0-9]{1,5})?",
    re.IGNORECASE,
)


class OAuthError(Exception):
    """Protocol-level OAuth error mapped to an RFC 6749 error response."""

    def __init__(self, error: str, description: str, status_code: int = 400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status_code = status_code


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _new_opaque_secret() -> str:
    return secrets.token_urlsafe(48)


def canonical_origin() -> str:
    return get_trusted_web_origin().rstrip("/")


def mcp_resource_url() -> str:
    return f"{canonical_origin()}/mcp"


def build_protected_resource_metadata() -> dict[str, Any]:
    return {
        "resource": mcp_resource_url(),
        "authorization_servers": [canonical_origin()],
        "scopes_supported": sorted(SUPPORTED_SCOPES),
        "bearer_methods_supported": ["header"],
    }


def build_authorization_server_metadata() -> dict[str, Any]:
    origin = canonical_origin()
    return {
        "issuer": origin,
        "authorization_endpoint": f"{origin}/oauth/authorize",
        "token_endpoint": f"{origin}/api/v1/oauth/token",
        "registration_endpoint": f"{origin}/api/v1/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": sorted(SUPPORTED_SCOPES),
    }


def _validate_redirect_uri_shape(uri: str) -> None:
    parsed = urlparse(uri)
    if parsed.scheme == "https" and parsed.hostname:
        return
    # OAuth 2.1 permits plain HTTP only for loopback redirect URIs
    # (native clients binding an ephemeral local port).
    if (
        parsed.scheme == "http"
        and parsed.hostname
        and parsed.hostname.lower() in _LOOPBACK_HOSTNAMES
    ):
        return
    raise OAuthError(
        "invalid_client_metadata",
        f"redirect_uri must be HTTPS or a loopback HTTP URI: {uri}",
    )


def normalise_scope(scope: Optional[str]) -> str:
    if not scope or not scope.strip():
        return DEFAULT_SCOPE
    requested = set(scope.split())
    unsupported = requested - SUPPORTED_SCOPES
    if unsupported:
        raise OAuthError(
            "invalid_scope",
            f"Unsupported scope(s): {' '.join(sorted(unsupported))}",
        )
    return " ".join(sorted(requested))


async def register_client(db: AsyncSession, metadata: dict[str, Any]) -> dict[str, Any]:
    """Dynamic Client Registration (RFC 7591) for public PKCE clients."""
    redirect_uris = metadata.get("redirect_uris")
    if not isinstance(redirect_uris, list) or not redirect_uris:
        raise OAuthError(
            "invalid_client_metadata", "redirect_uris is required and must be a list."
        )
    if len(redirect_uris) > MAX_REDIRECT_URIS:
        raise OAuthError(
            "invalid_client_metadata",
            f"At most {MAX_REDIRECT_URIS} redirect_uris are allowed.",
        )
    normalised_uris: list[str] = []
    for uri in redirect_uris:
        if not isinstance(uri, str) or not uri.strip():
            raise OAuthError(
                "invalid_client_metadata", "redirect_uris entries must be strings."
            )
        cleaned = uri.strip()
        _validate_redirect_uri_shape(cleaned)
        normalised_uris.append(cleaned)

    auth_method = metadata.get("token_endpoint_auth_method", "none")
    if auth_method != "none":
        raise OAuthError(
            "invalid_client_metadata",
            "Only public clients (token_endpoint_auth_method 'none') are supported.",
        )

    grant_types = metadata.get("grant_types") or ["authorization_code"]
    allowed_grants = {"authorization_code", "refresh_token"}
    if not set(grant_types).issubset(allowed_grants):
        raise OAuthError(
            "invalid_client_metadata",
            "Only authorization_code and refresh_token grant types are supported.",
        )

    response_types = metadata.get("response_types") or ["code"]
    if set(response_types) != {"code"}:
        raise OAuthError(
            "invalid_client_metadata", "Only the 'code' response type is supported."
        )

    client_name = metadata.get("client_name")
    if client_name is not None:
        if not isinstance(client_name, str):
            raise OAuthError("invalid_client_metadata", "client_name must be a string.")
        # The user reads it before they allow what the app asks for.
        client_name = without_hidden(client_name).strip()[:256] or None

    client = OAuthClient(
        client_id=uuid.uuid4().hex,
        client_name=client_name,
        redirect_uris=json.dumps(normalised_uris),
        token_endpoint_auth_method="none",
    )
    db.add(client)
    await db.commit()

    logger.info(
        "Registered OAuth client %s (%s) with %d redirect URI(s).",
        client.client_id,
        client_name or "unnamed",
        len(normalised_uris),
    )
    return {
        "client_id": client.client_id,
        "client_name": client_name,
        "redirect_uris": normalised_uris,
        "token_endpoint_auth_method": "none",
        "grant_types": sorted(set(grant_types)),
        "response_types": ["code"],
        "client_id_issued_at": int(client.created_at.timestamp()),
    }


def shown_client_name(client: OAuthClient) -> str:
    """The app's name as the user reads it. Before 4.3.0 it was stored as sent."""
    return without_hidden(client.client_name or "").strip() or "Unnamed client"


async def get_client(db: AsyncSession, client_id: str) -> Optional[OAuthClient]:
    if not client_id:
        return None
    result = await db.execute(
        select(OAuthClient).where(OAuthClient.client_id == client_id)
    )
    return result.scalar_one_or_none()


def client_redirect_uris(client: OAuthClient) -> list[str]:
    try:
        uris = json.loads(client.redirect_uris)
    except (TypeError, json.JSONDecodeError):
        return []
    return [uri for uri in uris if isinstance(uri, str)]


@dataclass(frozen=True)
class AuthorizationRequest:
    """The client-supplied parameters of an /authorize request."""

    client: OAuthClient
    redirect_uri: str
    response_type: str = "code"
    scope: Optional[str] = None
    code_challenge: Optional[str] = None
    code_challenge_method: Optional[str] = None
    resource: Optional[str] = None


RedirectKind = Literal["verified", "local", "unverified"]


@dataclass(frozen=True)
class RedirectDestination:
    """Where Allow and Deny send the browser, as the consent page shows it."""

    host: str
    kind: RedirectKind
    # The product key from VERIFIED_REDIRECT_HOSTS, set only when kind is
    # "verified".
    verified_app: Optional[str] = None


def describe_redirect_uri(uri: str) -> RedirectDestination:
    """Classify a redirect URI's host for the consent page.

    Raises ``OAuthError`` when the host cannot be shown unambiguously.
    """
    unclear = OAuthError(
        "invalid_request",
        "redirect_uri must name its host plainly so the consent page can show it.",
    )
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in uri):
        raise unclear
    try:
        parsed = urlparse(uri)
        port = parsed.port
    except ValueError:
        raise unclear from None
    if not _PLAIN_AUTHORITY.fullmatch(parsed.netloc) or not parsed.hostname:
        raise unclear
    host = parsed.hostname.lower()
    if host in _LOOPBACK_HOSTNAMES:
        return RedirectDestination(host=host, kind="local")
    app = VERIFIED_REDIRECT_HOSTS.get(host)
    if app is not None and parsed.scheme == "https" and port in (None, 443):
        return RedirectDestination(host=host, kind="verified", verified_app=app)
    return RedirectDestination(host=host, kind="unverified")


def validate_authorization_request(request: AuthorizationRequest) -> str:
    """Validate an /authorize request. Returns the normalised scope."""
    if request.redirect_uri not in client_redirect_uris(request.client):
        raise OAuthError(
            "invalid_request", "redirect_uri is not registered for this client."
        )
    describe_redirect_uri(request.redirect_uri)
    if request.response_type != "code":
        raise OAuthError(
            "unsupported_response_type", "Only response_type=code is supported."
        )
    if not request.code_challenge:
        raise OAuthError("invalid_request", "code_challenge is required (PKCE).")
    if (request.code_challenge_method or "S256") != "S256":
        raise OAuthError(
            "invalid_request", "Only the S256 code_challenge_method is supported."
        )
    return normalise_scope(request.scope)


async def create_authorization_code(
    db: AsyncSession,
    *,
    request: AuthorizationRequest,
    user: User,
    scope: str,
) -> str:
    code = _new_opaque_secret()
    record = OAuthAuthorizationCode(
        code_hash=_hash_secret(code),
        client_id=request.client.client_id,
        user_id=user.id,
        redirect_uri=request.redirect_uri,
        scope=scope,
        code_challenge=request.code_challenge,
        code_challenge_method="S256",
        resource=request.resource,
        expires_at=utc_now() + timedelta(seconds=AUTHORIZATION_CODE_TTL_SECONDS),
    )
    db.add(record)
    await db.commit()
    return code


def _verify_pkce(code_challenge: str, code_verifier: str) -> bool:
    if not (43 <= len(code_verifier) <= 128):
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed = urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return secrets.compare_digest(computed, code_challenge)


def _build_access_token(
    user: User, *, client_id: str, scope: str, grant_id: str
) -> tuple[str, int]:
    expires_in = security.MCP_TOKEN_EXPIRE_MINUTES * 60
    token = security.create_access_token(
        user.username,
        token_type=security.MCP_TOKEN_TYPE,
        scopes=scope.split(),
        token_version=user.token_version,
        user_id=user.id,
        extra_claims={
            "client_id": client_id,
            # Custom claim (not "aud": PyJWT rejects tokens carrying "aud"
            # unless every decode call passes an audience option).
            "res": mcp_resource_url(),
            # Lets the MCP endpoint attribute a request to its consent grant
            # so Connected Apps can show when the grant was actually used.
            "grant_id": grant_id,
        },
    )
    return token, expires_in


@dataclass(frozen=True)
class RefreshGrant:
    """Identity of a consent grant, shared by every rotation of its tokens."""

    grant_id: str
    client_id: str
    user_id: int
    scope: str
    resource: Optional[str]


async def _issue_refresh_token(db: AsyncSession, grant: RefreshGrant) -> str:
    refresh_token = _new_opaque_secret()
    db.add(
        OAuthRefreshToken(
            token_hash=_hash_secret(refresh_token),
            grant_id=grant.grant_id,
            client_id=grant.client_id,
            user_id=grant.user_id,
            scope=grant.scope,
            resource=grant.resource,
            expires_at=utc_now() + timedelta(days=REFRESH_TOKEN_TTL_DAYS),
        )
    )
    return refresh_token


async def _load_user(db: AsyncSession, user_id: int, *, lock: bool = False) -> User:
    query = select(User).where(User.id == user_id)
    if lock:
        # FOR SHARE: waits for, and holds off, a token_version bump, which
        # updates this row, while concurrent refreshes still share it.
        query = query.with_for_update(read=True)
    result = await db.execute(query)
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        raise OAuthError("invalid_grant", "The user account is not available.", 400)
    return user


def _grant_id_for_code(code: str) -> str:
    """The id of the one grant a code opens.

    Worked out from the code, so an exchange that repeats the code can name
    the grant the first one opened without the code's row recording it.
    """
    return _hash_secret(f"grant:{code}")[:32]


async def exchange_authorization_code(
    db: AsyncSession,
    *,
    code: str,
    client_id: str,
    redirect_uri: str,
    code_verifier: str,
) -> dict[str, Any]:
    client = await get_client(db, client_id)
    if client is None:
        raise OAuthError("invalid_client", "Unknown client.", 401)

    # Locked until this exchange commits or rolls back, so of two exchanges of
    # one code sent together the second waits, then finds the code used.
    result = await db.execute(
        select(OAuthAuthorizationCode)
        .where(OAuthAuthorizationCode.code_hash == _hash_secret(code))
        .with_for_update()
    )
    record = result.scalar_one_or_none()
    if record is None or record.client_id != client_id:
        raise OAuthError("invalid_grant", "Unknown or expired authorization code.")
    used = record.used_at is not None
    if not used and record.expires_at <= utc_now().replace(tzinfo=None):
        raise OAuthError("invalid_grant", "Authorization code has expired.")
    if record.redirect_uri != redirect_uri:
        raise OAuthError("invalid_grant", "redirect_uri does not match.")
    if not code_verifier or not _verify_pkce(record.code_challenge, code_verifier):
        raise OAuthError("invalid_grant", "PKCE verification failed.")
    grant_id = _grant_id_for_code(code)
    if used:
        # A second request that would have been valid: revoke the grant the
        # first one opened (OAuth 2.1, section 4.1.3). One without the verifier
        # is refused above and leaves the grant alone.
        await revoke_grant(db, grant_id=grant_id)
        logger.warning(
            "Authorization code reuse detected for grant %s (client %s); "
            "grant revoked.",
            grant_id,
            client_id,
        )
        raise OAuthError("invalid_grant", "Authorization code already used.")

    user = await _load_user(db, record.user_id)
    # Mint before spending the code: if signing fails, the client can retry
    # with the same code instead of having it refused as a replay.
    access_token, expires_in = _build_access_token(
        user, client_id=client_id, scope=record.scope, grant_id=grant_id
    )

    record.used_at = utc_now()
    refresh_token = await _issue_refresh_token(
        db,
        RefreshGrant(
            grant_id=grant_id,
            client_id=client_id,
            user_id=user.id,
            scope=record.scope,
            resource=record.resource,
        ),
    )
    client.last_used_at = utc_now()
    await db.commit()

    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": expires_in,
        "refresh_token": refresh_token,
        "scope": record.scope,
    }


async def _grant_has_live_token(db: AsyncSession, grant_id: str) -> bool:
    """Whether a grant still has an unrevoked token.

    A revoked token presented while its grant lives on was rotated and then
    replayed. One presented after the whole grant was revoked, by the user or
    by a token_version bump, is a client that has not caught up yet.
    """
    result = await db.execute(
        select(OAuthRefreshToken.token_hash)
        .where(OAuthRefreshToken.grant_id == grant_id)
        .where(OAuthRefreshToken.revoked_at.is_(None))  # type: ignore[union-attr]
        .limit(1)
    )
    return result.first() is not None


async def refresh_access_token(
    db: AsyncSession,
    *,
    refresh_token: str,
    client_id: str,
) -> dict[str, Any]:
    client = await get_client(db, client_id)
    if client is None:
        raise OAuthError("invalid_client", "Unknown client.", 401)

    result = await db.execute(
        select(OAuthRefreshToken).where(
            OAuthRefreshToken.token_hash == _hash_secret(refresh_token)
        )
    )
    record = result.scalar_one_or_none()
    if record is None or record.client_id != client_id:
        raise OAuthError("invalid_grant", "Unknown refresh token.")

    # Lock the user, then re-read the token under its own lock, in the order
    # bump_user_token_version takes them. A bump that committed while this
    # waited has revoked the token, and one that starts later waits for this
    # rotation and revokes the token it issues.
    user = await _load_user(db, record.user_id, lock=True)
    await db.refresh(record, with_for_update=True)

    now_naive = utc_now().replace(tzinfo=None)
    if record.revoked_at is not None:
        if await _grant_has_live_token(db, record.grant_id):
            # Rotated-token reuse: revoke the entire grant family (RFC 9700).
            await revoke_grant(db, grant_id=record.grant_id)
            logger.warning(
                "Refresh token reuse detected for grant %s (client %s); grant revoked.",
                record.grant_id,
                client_id,
            )
        else:
            logger.info(
                "Refresh refused for revoked grant %s (client %s).",
                record.grant_id,
                client_id,
            )
        raise OAuthError("invalid_grant", "Refresh token has been revoked.")
    if record.expires_at <= now_naive:
        raise OAuthError("invalid_grant", "Refresh token has expired.")

    # Mint before rotating: if signing fails, the presented refresh token
    # stays valid, so a retry is not mistaken for reuse of a rotated token.
    access_token, expires_in = _build_access_token(
        user, client_id=client_id, scope=record.scope, grant_id=record.grant_id
    )

    record.revoked_at = utc_now()
    record.last_used_at = utc_now()
    new_refresh_token = await _issue_refresh_token(
        db,
        RefreshGrant(
            grant_id=record.grant_id,
            client_id=client_id,
            user_id=user.id,
            scope=record.scope,
            resource=record.resource,
        ),
    )
    client.last_used_at = utc_now()
    await db.commit()

    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": expires_in,
        "refresh_token": new_refresh_token,
        "scope": record.scope,
    }


async def revoke_grant(db: AsyncSession, *, grant_id: str) -> None:
    """Revoke every unrevoked token of a grant, which ends its access at once.

    The update waits for a refresh in flight, whose new token that update
    cannot see, so it repeats until the grant has none left.
    """
    while await _grant_has_live_token(db, grant_id):
        await db.execute(
            update(OAuthRefreshToken)
            .where(OAuthRefreshToken.grant_id == grant_id)
            .where(OAuthRefreshToken.revoked_at.is_(None))  # type: ignore[union-attr]
            .values(revoked_at=utc_now())
        )
    await db.commit()


@dataclass(frozen=True)
class LiveGrant:
    """The unrevoked grant an MCP access token was issued under."""

    grant_id: str
    last_used_at: Optional[datetime]


async def find_live_grant(
    db: AsyncSession, *, user_id: int, claims: dict[str, Any]
) -> Optional[LiveGrant]:
    """The grant behind an access token's claims, or None once it is revoked.

    Every connector request asks, so it is one indexed read. A token issued
    before the grant_id claim existed is good while its app holds any grant.
    """
    query = (
        select(OAuthRefreshToken.grant_id, OAuthRefreshToken.last_used_at)
        .where(OAuthRefreshToken.user_id == user_id)
        .where(OAuthRefreshToken.revoked_at.is_(None))  # type: ignore[union-attr]
        .where(OAuthRefreshToken.expires_at > utc_now())
        .limit(1)
    )
    if claims.get("grant_id"):
        query = query.where(OAuthRefreshToken.grant_id == claims["grant_id"])
    else:
        query = query.where(OAuthRefreshToken.client_id == claims.get("client_id", ""))
    row = (await db.execute(query)).first()
    return LiveGrant(row.grant_id, row.last_used_at) if row else None


# One write per grant per interval keeps the usage stamp off the hot path:
# a busy assistant makes many tool calls per minute, and per-request writes
# to the busiest auth table would buy no extra precision the UI can show.
GRANT_LAST_USED_THROTTLE_SECONDS = 60


def _stamp_threshold() -> datetime:
    return utc_now() - timedelta(seconds=GRANT_LAST_USED_THROTTLE_SECONDS)


def usage_stamp_due(grant: LiveGrant) -> bool:
    """Whether the grant's last-used time is old enough to stamp again."""
    return grant.last_used_at is None or grant.last_used_at < _stamp_threshold()


async def touch_grant_last_used(db: AsyncSession, grant_id: str) -> None:
    """Record connector usage on the grant's active refresh-token row.

    Rotation stamps last_used_at only on rows it simultaneously revokes, so
    without this the Connected Apps view can never show a last-used time:
    the value only ever exists on rows its query excludes. Stamping the
    active row on authenticated /mcp requests makes "last used" mean what
    it says — the last actual tool traffic, not the last token rotation.
    """
    await db.execute(
        update(OAuthRefreshToken)
        .where(
            OAuthRefreshToken.grant_id == grant_id,
            OAuthRefreshToken.revoked_at.is_(None),  # type: ignore[union-attr]
            or_(
                OAuthRefreshToken.last_used_at.is_(None),  # type: ignore[union-attr]
                OAuthRefreshToken.last_used_at < _stamp_threshold(),
            ),
        )
        .values(last_used_at=utc_now())
    )
    await db.commit()


async def list_active_grants(db: AsyncSession, *, user_id: int) -> list[dict[str, Any]]:
    """Active consent grants for the user's Connected Apps settings view."""
    now_naive = utc_now().replace(tzinfo=None)
    result = await db.execute(
        select(OAuthRefreshToken, OAuthClient)
        .join(OAuthClient, OAuthClient.client_id == OAuthRefreshToken.client_id)
        .where(OAuthRefreshToken.user_id == user_id)
        .where(OAuthRefreshToken.revoked_at.is_(None))  # type: ignore[union-attr]
        .where(OAuthRefreshToken.expires_at > now_naive)
    )
    grants: dict[str, dict[str, Any]] = {}
    for token, client in result.all():
        entry = grants.setdefault(
            token.grant_id,
            {
                "grant_id": token.grant_id,
                "client_name": shown_client_name(client),
                "scope": token.scope,
                "created_at": token.created_at,
                "last_used_at": token.last_used_at,
            },
        )
        if token.created_at < entry["created_at"]:
            entry["created_at"] = token.created_at
        if token.last_used_at and (
            entry["last_used_at"] is None or token.last_used_at > entry["last_used_at"]
        ):
            entry["last_used_at"] = token.last_used_at
    return sorted(grants.values(), key=lambda g: g["created_at"])


async def revoke_grant_for_user(
    db: AsyncSession, *, grant_id: str, user_id: int
) -> bool:
    result = await db.execute(
        select(OAuthRefreshToken)
        .where(OAuthRefreshToken.grant_id == grant_id)
        .where(OAuthRefreshToken.user_id == user_id)
        .limit(1)
    )
    if result.scalar_one_or_none() is None:
        return False
    await revoke_grant(db, grant_id=grant_id)
    return True
