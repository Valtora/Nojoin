"""Two exchanges of one MCP authorization code racing on PostgreSQL.

A code is single-use. Read without a lock, both exchanges could find it unused
before either marked it used, and each would leave with its own grant. The
exchange therefore reads the code FOR UPDATE: the second waits for the first to
commit, then finds the code used. SQLite has no row locks, so this runs
against a real server.

Skips unless NOJOIN_TEST_POSTGRES_URL names a server. CI sets it for the
backend suite.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import secrets
from base64 import urlsafe_b64encode
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import select

from backend.api.services import oauth_service
from backend.core import security
from backend.core.db import driver_urls
from backend.models.invitation import Invitation
from backend.models.oauth import OAuthAuthorizationCode, OAuthClient, OAuthRefreshToken
from backend.models.user import User
from backend.tests.postgres_setup import fresh_schema
from backend.utils.time import utc_now

SCHEMA = "oauth_code_exchange_lock_test"
CLIENT_ID = "client-under-test"
REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"
# Long enough for a blocked statement to show as blocked, short enough to
# keep the suite quick. A statement that is not blocked returns in a few ms.
BLOCK_PROBE_SECONDS = 0.5


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def isolated_keyring(monkeypatch, tmp_path):
    monkeypatch.delenv("SECRET_KEY", raising=False)

    class _StubPathManager:
        user_data_directory = tmp_path

    monkeypatch.setattr(security, "path_manager", _StubPathManager())
    monkeypatch.setattr(
        oauth_service, "get_trusted_web_origin", lambda: "https://nojoin.example.com"
    )


@pytest.fixture
async def sessions(postgres_test_url: str):
    importlib.import_module("backend.models.registry")
    engine = create_async_engine(
        driver_urls(postgres_test_url)[0],
        connect_args={"server_settings": {"search_path": SCHEMA}},
    )
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: fresh_schema(
                sync,
                SCHEMA,
                tables=[
                    User.__table__,
                    Invitation.__table__,
                    OAuthClient.__table__,
                    OAuthAuthorizationCode.__table__,
                    OAuthRefreshToken.__table__,
                ],
            )
        )
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def _seed(sessions) -> tuple[int, str, str]:
    """Create a user with one unused code; return the user id, code and verifier."""
    code = secrets.token_urlsafe(48)
    verifier = secrets.token_urlsafe(48)
    challenge = (
        urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    async with sessions() as db:
        user = User(username="alice", hashed_password="hashed", role="user")
        db.add(user)
        db.add(
            OAuthClient(
                client_id=CLIENT_ID,
                client_name="Claude",
                redirect_uris=f'["{REDIRECT_URI}"]',
            )
        )
        await db.flush()
        db.add(
            OAuthAuthorizationCode(
                code_hash=hashlib.sha256(code.encode("utf-8")).hexdigest(),
                client_id=CLIENT_ID,
                user_id=user.id,
                redirect_uri=REDIRECT_URI,
                scope="mcp:read mcp:write",
                code_challenge=challenge,
                expires_at=utc_now() + timedelta(seconds=60),
            )
        )
        await db.commit()
        return user.id, code, verifier


async def _exchange(sessions, code: str, verifier: str) -> dict:
    async with sessions() as db:
        return await oauth_service.exchange_authorization_code(
            db,
            code=code,
            client_id=CLIENT_ID,
            redirect_uri=REDIRECT_URI,
            code_verifier=verifier,
        )


@pytest.mark.anyio
async def test_two_exchanges_of_one_code_issue_one_grant(
    sessions, isolated_keyring, monkeypatch
):
    user_id, code, verifier = await _seed(sessions)

    # Hold the first exchange after it has read the code and minted, just
    # before it stores its refresh token and commits.
    reached = asyncio.Event()
    release = asyncio.Event()
    issue = oauth_service._issue_refresh_token
    calls = 0

    async def held_issue(db, grant):
        nonlocal calls
        calls += 1
        if calls == 1:
            reached.set()
            await release.wait()
        return await issue(db, grant)

    monkeypatch.setattr(oauth_service, "_issue_refresh_token", held_issue)
    first = asyncio.ensure_future(_exchange(sessions, code, verifier))
    second = None
    try:
        await asyncio.wait_for(reached.wait(), timeout=5)
        second = asyncio.ensure_future(_exchange(sessions, code, verifier))
        await asyncio.sleep(BLOCK_PROBE_SECONDS)
        second_waited = not second.done()
    finally:
        # Let both transactions end even when an assertion fails, or the held
        # exchange keeps its lock and the schema teardown never runs.
        release.set()
        results = await asyncio.gather(
            first, second or asyncio.sleep(0), return_exceptions=True
        )

    assert second_waited, "the second exchange did not wait for the first"
    issued, refused = results
    assert isinstance(issued, dict) and issued["refresh_token"]
    assert isinstance(refused, oauth_service.OAuthError)
    assert refused.error == "invalid_grant"

    async with sessions() as db:
        grants = (
            await db.execute(
                select(OAuthRefreshToken.grant_id).where(
                    OAuthRefreshToken.user_id == user_id
                )
            )
        ).all()
    assert len(grants) == 1
