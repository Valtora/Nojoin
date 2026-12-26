"""Session, API and MCP tokens find their account by its id, not its username.

A username can change, and a deleted account's username can be registered
again, so a token that named its account by username alone could reach
whichever account holds that name later. Tokens carry the account's id
(``uid``) and verification looks the account up by it. A token never reaches
an account created after it was issued, and a rename bumps the account's
``token_version``, which ends its sessions and connected apps.

Tokens minted before the ``uid`` claim existed keep working for their own
account until they expire, so an upgrade signs nobody out.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from http.cookies import SimpleCookie
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlmodel import select
from starlette.requests import Request

from backend.api import deps
from backend.api.services import oauth_service
from backend.api.v1.endpoints import login, users
from backend.core import security
from backend.models.revoked_jwt import RevokedJwt
from backend.models.user import User, UserUpdate
from backend.tests.sqlite_schemas import (
    OAUTH_CLIENTS_SCHEMA,
    OAUTH_REFRESH_TOKENS_SCHEMA,
    USERS_SCHEMA,
)
from backend.utils.time import utc_now

USER_TOKEN_TYPES = {
    security.SESSION_TOKEN_TYPE,
    security.API_TOKEN_TYPE,
    security.MCP_TOKEN_TYPE,
}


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
async def session_maker(isolated_keyring) -> AsyncIterator[sessionmaker]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as connection:
        await connection.execute(text(USERS_SCHEMA))
        await connection.execute(text(OAUTH_CLIENTS_SCHEMA))
        await connection.execute(text(OAUTH_REFRESH_TOKENS_SCHEMA))
        await connection.run_sync(RevokedJwt.__table__.create)
    yield sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def _add_user(
    session_maker: sessionmaker,
    username: str,
    *,
    user_id: int | None = None,
    created_ago: timedelta = timedelta(days=30),
) -> User:
    async with session_maker() as db:
        user = User(
            username=username,
            hashed_password="x",
            created_at=utc_now() - created_ago,
        )
        if user_id is not None:
            user.id = user_id
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return user


def _session_token(user: User, *, issued_ago: timedelta, monkeypatch) -> str:
    """A session token for ``user`` as if minted ``issued_ago`` before now."""
    issued = utc_now() - issued_ago
    with monkeypatch.context() as patch:
        patch.setattr(security, "utc_now", lambda: issued)
        return security.create_access_token(
            user.username,
            token_type=security.SESSION_TOKEN_TYPE,
            scopes=[security.WEB_SESSION_SCOPE],
            token_version=user.token_version,
            user_id=user.id,
        )


def _without_user_id(token: str) -> str:
    """The same token as minted before the uid claim existed."""
    claims = security.decode_access_token(token)
    del claims[security.USER_ID_CLAIM]
    kid, key = security.get_active_signing_key()
    return jwt.encode(claims, key, algorithm=security.ALGORITHM, headers={"kid": kid})


async def _authenticate(session_maker: sessionmaker, token: str) -> User:
    async with session_maker() as db:
        user, _ = await deps.get_authenticated_token_details(
            db, token, allowed_token_types=USER_TOKEN_TYPES
        )
        return user


async def _refused(session_maker: sessionmaker, token: str) -> int:
    with pytest.raises(HTTPException) as refused:
        await _authenticate(session_maker, token)
    return refused.value.status_code


async def _rename_self(session_maker: sessionmaker, user_id: int, username: str):
    async with session_maker() as db:
        user = await db.get(User, user_id)
        await users.update_user_me(
            db=db, user_in=UserUpdate(username=username), current_user=user
        )


async def _delete_user(session_maker: sessionmaker, user_id: int) -> None:
    async with session_maker() as db:
        await db.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
        await db.commit()


async def _set_username(session_maker: sessionmaker, user_id: int, username: str):
    """Change a username in the database alone, leaving token_version as it was."""
    async with session_maker() as db:
        await db.execute(
            text("UPDATE users SET username = :u WHERE id = :id"),
            {"u": username, "id": user_id},
        )
        await db.commit()


def test_every_user_token_needs_the_account_id(isolated_keyring) -> None:
    for token_type in USER_TOKEN_TYPES:
        with pytest.raises(ValueError, match="user_id"):
            security.create_access_token(
                "alice", token_type=token_type, token_version=0
            )


@pytest.mark.anyio
async def test_sign_in_and_connector_tokens_carry_the_account_id(
    session_maker, monkeypatch
) -> None:
    alice = await _add_user(session_maker, "alice", user_id=41)

    response = Response()
    login.issue_browser_session(response, alice)
    cookie = SimpleCookie(response.headers["set-cookie"])
    session = security.decode_access_token(cookie["access_token"].value)

    async def signed_in(db, form_data):
        return alice

    async def no_limit(*args, **kwargs):
        return None

    monkeypatch.setattr(login, "_authenticate_user_credentials", signed_in)
    monkeypatch.setattr(login, "enforce_rate_limit", no_limit)
    issued = await login.login_access_token(
        Request({"type": "http", "headers": []}), None, SimpleNamespace()
    )
    api = security.decode_access_token(issued["access_token"])

    mcp_token, _ = oauth_service._build_access_token(
        alice, client_id="client", scope=security.MCP_READ_SCOPE, grant_id="grant"
    )
    mcp = security.decode_access_token(mcp_token)

    for claims in (session, api, mcp):
        assert claims[security.USER_ID_CLAIM] == 41
        assert claims["sub"] == "alice"


@pytest.mark.anyio
async def test_a_deactivated_accounts_token_is_an_ended_session(
    session_maker, monkeypatch
) -> None:
    alice = await _add_user(session_maker, "alice")
    token = _session_token(
        alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch
    )
    async with session_maker() as db:
        await db.execute(text("UPDATE users SET is_active = false"))
        await db.commit()

    # The web app asks for a sign-in on a 401 alone, and nginx's check before
    # an upload turns any other refusal but a 403 into "try again".
    assert await _refused(session_maker, token) == 401


@pytest.mark.anyio
async def test_a_token_follows_its_account_through_a_username_change(
    session_maker, monkeypatch
) -> None:
    alice = await _add_user(session_maker, "alice")
    token = _session_token(
        alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch
    )

    await _set_username(session_maker, alice.id, "alice-example")

    assert (await _authenticate(session_maker, token)).id == alice.id


@pytest.mark.anyio
async def test_renaming_an_account_ends_its_tokens(session_maker, monkeypatch) -> None:
    alice = await _add_user(session_maker, "alice")
    token = _session_token(
        alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch
    )

    await _rename_self(session_maker, alice.id, "alice-example")

    assert await _refused(session_maker, token) == 401
    async with session_maker() as db:
        assert (await db.get(User, alice.id)).token_version == 1


@pytest.mark.anyio
async def test_an_administrator_renaming_an_account_ends_its_tokens(
    session_maker, monkeypatch
) -> None:
    admin = await _add_user(session_maker, "admin")
    alice = await _add_user(session_maker, "alice")
    token = _session_token(
        alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch
    )

    async with session_maker() as db:
        await users.update_user(
            db=db,
            user_id=alice.id,
            user_in=UserUpdate(username="alice-example"),
            current_user=await db.get(User, admin.id),
        )

    assert await _refused(session_maker, token) == 401


@pytest.mark.anyio
async def test_keeping_the_same_username_keeps_the_tokens(
    session_maker, monkeypatch
) -> None:
    alice = await _add_user(session_maker, "alice")
    token = _session_token(
        alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch
    )

    await _rename_self(session_maker, alice.id, "alice")

    assert (await _authenticate(session_maker, token)).id == alice.id


@pytest.mark.anyio
async def test_a_token_does_not_reach_an_account_that_takes_its_old_username(
    session_maker, monkeypatch
) -> None:
    alice = await _add_user(session_maker, "alice")
    bob = await _add_user(session_maker, "bob")
    token = _session_token(
        alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch
    )

    await _rename_self(session_maker, alice.id, "alice-example")
    await _rename_self(session_maker, bob.id, "alice")

    assert await _refused(session_maker, token) == 401


@pytest.mark.anyio
async def test_a_deleted_accounts_token_does_not_reach_a_new_account_of_that_name(
    session_maker, monkeypatch
) -> None:
    await _add_user(session_maker, "carol", user_id=9)
    alice = await _add_user(session_maker, "alice", user_id=1)
    token = _session_token(
        alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch
    )

    await _delete_user(session_maker, alice.id)
    newcomer = await _add_user(session_maker, "alice", created_ago=timedelta(0))
    assert newcomer.id != alice.id

    assert await _refused(session_maker, token) == 401


@pytest.mark.anyio
async def test_a_token_does_not_reach_an_account_created_after_it(
    session_maker, monkeypatch
) -> None:
    # An id is never reused on PostgreSQL, but a database recreated beside
    # the same signing keyring starts its ids again.
    alice = await _add_user(session_maker, "alice", user_id=1)
    token = _session_token(
        alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch
    )

    await _delete_user(session_maker, alice.id)
    await _add_user(session_maker, "dave", user_id=1, created_ago=timedelta(0))

    assert await _refused(session_maker, token) == 401


@pytest.mark.anyio
async def test_a_token_from_before_the_id_claim_still_works_for_its_account(
    session_maker, monkeypatch
) -> None:
    alice = await _add_user(session_maker, "alice")
    token = _without_user_id(
        _session_token(alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch)
    )

    assert (await _authenticate(session_maker, token)).id == alice.id


@pytest.mark.anyio
async def test_a_token_from_before_the_id_claim_does_not_reach_a_newer_account(
    session_maker, monkeypatch
) -> None:
    alice = await _add_user(session_maker, "alice")
    token = _without_user_id(
        _session_token(alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch)
    )

    await _delete_user(session_maker, alice.id)
    await _add_user(session_maker, "alice", created_ago=timedelta(0))

    assert await _refused(session_maker, token) == 401


@pytest.mark.anyio
async def test_a_token_from_before_the_id_claim_still_checks_token_version(
    session_maker, monkeypatch
) -> None:
    alice = await _add_user(session_maker, "alice")
    token = _without_user_id(
        _session_token(alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch)
    )

    async with session_maker() as db:
        await db.execute(text("UPDATE users SET token_version = 1"))
        await db.commit()

    assert await _refused(session_maker, token) == 401


@pytest.mark.anyio
async def test_sign_out_revokes_the_session_of_a_renamed_account(
    session_maker, monkeypatch
) -> None:
    alice = await _add_user(session_maker, "alice")
    token = _session_token(
        alice, issued_ago=timedelta(hours=1), monkeypatch=monkeypatch
    )
    await _set_username(session_maker, alice.id, "alice-example")

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "headers": [
                (b"cookie", f"access_token={token}".encode()),
                (b"origin", b"https://nojoin.example.com"),
            ],
        }
    )
    monkeypatch.setattr(
        deps, "get_trusted_web_origin", lambda: "https://nojoin.example.com"
    )
    async with session_maker() as db:
        await login.logout_user(request, Response(), db)

    async with session_maker() as db:
        revoked = (await db.execute(select(RevokedJwt))).scalars().all()
    assert [row.user_id for row in revoked] == [alice.id]
    assert await _refused(session_maker, token) == 401
