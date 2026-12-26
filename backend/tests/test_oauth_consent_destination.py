"""The consent page's view of where a connector will send the browser.

``GET /api/v1/oauth/authorize/info`` reports the redirect URI's host and
whether it belongs to an app Nojoin can name. The name a client registers
with plays no part: registration is open, so only the redirect host counts.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.deps import get_current_user, get_db
from backend.api.services import oauth_service
from backend.api.services.oauth_service import OAuthError, describe_redirect_uri
from backend.models.invitation import (
    Invitation,  # noqa: F401 - register relationship target
)
from backend.models.user import User
from backend.tests.shared_app import shared_api_app
from backend.tests.sqlite_schemas import SHARING_SCHEMAS
from backend.tests.test_oauth_mcp_connector import (
    CLAUDE_CALLBACK,
    SCHEMA_STATEMENTS,
    make_pkce_pair,
)

OTHER_CALLBACK = "https://connector.example.net/api/mcp/auth_callback"
LOOPBACK_CALLBACK = "http://127.0.0.1:61188/callback/abc123"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def client():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    async with engine.begin() as conn:
        for stmt in [*SCHEMA_STATEMENTS, *SHARING_SCHEMAS]:
            await conn.execute(text(stmt))
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        user = User(username="alice", hashed_password="hashed", role="user")
        session.add(user)
        await session.commit()
        await session.refresh(user)

    app = shared_api_app()

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as async_client:
        yield async_client
    await engine.dispose()


async def register(client: AsyncClient, name: str, redirect_uri: str) -> str:
    response = await client.post(
        "/api/v1/oauth/register",
        json={"client_name": name, "redirect_uris": [redirect_uri]},
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


async def authorize_info(client: AsyncClient, client_id: str, redirect_uri: str):
    _, challenge = make_pkce_pair()
    return await client.get(
        "/api/v1/oauth/authorize/info",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
        },
    )


@pytest.mark.anyio
async def test_a_client_named_claude_elsewhere_is_unverified(client: AsyncClient):
    client_id = await register(client, "Clau\u200bde\u202e", OTHER_CALLBACK)

    response = await authorize_info(client, client_id, OTHER_CALLBACK)

    assert response.status_code == 200, response.text
    body = response.json()
    # Characters that show nothing are not part of the name.
    assert body["client_name"] == "Claude"
    assert body["redirect_host"] == "connector.example.net"
    assert body["redirect_kind"] == "unverified"
    assert body["verified_app"] is None


@pytest.mark.anyio
async def test_claude_ai_redirect_is_verified_whatever_the_name(client: AsyncClient):
    client_id = await register(client, "Some Assistant", CLAUDE_CALLBACK)

    response = await authorize_info(client, client_id, CLAUDE_CALLBACK)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["redirect_host"] == "claude.ai"
    assert body["redirect_kind"] == "verified"
    assert body["verified_app"] == "claude"


@pytest.mark.anyio
async def test_loopback_redirect_is_local_and_unnamed(client: AsyncClient):
    client_id = await register(client, "Claude Code", LOOPBACK_CALLBACK)

    response = await authorize_info(client, client_id, LOOPBACK_CALLBACK)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["redirect_host"] == "127.0.0.1"
    assert body["redirect_kind"] == "local"
    assert body["verified_app"] is None


@pytest.mark.anyio
async def test_registration_still_accepts_an_unclear_host(client: AsyncClient):
    # Registration is unchanged; the refusal comes when someone is asked to
    # consent, at both the info and the decision endpoints.
    unclear = "https://connector.example.net\\@claude.ai/callback"
    client_id = await register(client, "Claude", unclear)
    _, challenge = make_pkce_pair()

    info = await authorize_info(client, client_id, unclear)
    decision = await client.post(
        "/api/v1/oauth/authorize/decision",
        json={
            "approve": True,
            "client_id": client_id,
            "redirect_uri": unclear,
            "code_challenge": challenge,
        },
    )

    for response in (info, decision):
        assert response.status_code == 400, response.text
        assert response.json()["error"] == "invalid_request"


@pytest.mark.parametrize(
    ("uri", "host", "kind", "app"),
    [
        (CLAUDE_CALLBACK, "claude.ai", "verified", "claude"),
        ("https://CLAUDE.AI/api/mcp/auth_callback", "claude.ai", "verified", "claude"),
        (
            "https://claude.ai:443/api/mcp/auth_callback",
            "claude.ai",
            "verified",
            "claude",
        ),
        ("https://claude.ai:8443/cb", "claude.ai", "unverified", None),
        ("http://claude.ai/cb", "claude.ai", "unverified", None),
        (
            "https://claude.ai.example.net/cb",
            "claude.ai.example.net",
            "unverified",
            None,
        ),
        ("https://example.net/claude.ai", "example.net", "unverified", None),
        ("https://www.claude.ai/cb", "www.claude.ai", "unverified", None),
        ("http://localhost:3118/callback", "localhost", "local", None),
        ("http://127.0.0.1:61188/callback/x", "127.0.0.1", "local", None),
        ("http://[::1]:8080/callback", "::1", "local", None),
    ],
)
def test_describe_redirect_uri(uri, host, kind, app):
    destination = describe_redirect_uri(uri)
    assert (destination.host, destination.kind, destination.verified_app) == (
        host,
        kind,
        app,
    )


@pytest.mark.parametrize(
    "uri",
    [
        # Userinfo puts a familiar name before the real host.
        "https://claude.ai@connector.example.net/cb",
        # A browser ends the host at the backslash; urlparse does not.
        "https://connector.example.net\\@claude.ai/cb",
        "https://connector.example.net\\.claude.ai/cb",
        # A non-ASCII lookalike of claude.ai (Cyrillic a).
        "https://clаude.ai/cb",
        "https://claude%2Eai/cb",
        "https://claude.ai/a b",
        "https://claude.ai:99999/cb",
    ],
)
def test_describe_redirect_uri_refuses_an_unclear_host(uri):
    with pytest.raises(OAuthError) as excinfo:
        describe_redirect_uri(uri)
    assert excinfo.value.error == "invalid_request"


def test_verified_hosts_stay_minimal():
    # Each entry puts a product's logo on the consent page, so a new one
    # should be a deliberate change with its source in the comment above it.
    assert oauth_service.VERIFIED_REDIRECT_HOSTS == {"claude.ai": "claude"}
