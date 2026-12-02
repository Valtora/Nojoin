"""The routes that list and decide calendar sends waiting for approval.

Only the user who was asked sees or decides a request, and only from a
browser session: an API token is refused with 403, and a connector's token is
not accepted by the API at all, so an assistant cannot approve its own send.
Tokens and user rows are real; the fake backend stands in for Proton.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from backend.api.deps import get_db
from backend.api.v1.api import api_router
from backend.core import security
from backend.mcp_server.tools_calendar import AttendeeInput, create_calendar_event
from backend.models.calendar_send_approval import CalendarSendApproval
from backend.models.user import User
from backend.services.calendar_service import event_view as event_view_module
from backend.services.calendar_service.write_backend import (
    register_write_backend,
    unregister_write_backend,
)
from backend.tests.calendar_tool_support import (
    ALICE,
    BOB,
    NOW,
    add_account,
    add_calendar,
    bind_identity,
    sqlite_engine,
)
from backend.tests.sqlite_schemas import (
    CALENDAR_ATTENDEE_INVITES_SCHEMA,
    CALENDAR_SEND_APPROVALS_SCHEMA,
    MCP_WRITE_AUDIT_SCHEMA,
)
from backend.tests.test_mcp_calendar_writes import FakeBackend
from backend.utils.time import utc_now

ORIGIN = "https://nojoin.example.com"
REVOKED_JWTS_SCHEMA = """
CREATE TABLE revoked_jwts (
    jti VARCHAR(64) PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_type VARCHAR(32) NOT NULL,
    expires_at DATETIME NOT NULL,
    revoked_at DATETIME NOT NULL,
    reason VARCHAR(64)
)
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def backend() -> AsyncIterator[FakeBackend]:
    fake = FakeBackend()
    register_write_backend(fake)
    yield fake
    unregister_write_backend("proton")


@pytest.fixture
async def session_maker(monkeypatch, backend) -> AsyncIterator[sessionmaker]:
    import backend.core.db as core_db

    engine = await sqlite_engine(
        (
            CALENDAR_ATTENDEE_INVITES_SCHEMA,
            MCP_WRITE_AUDIT_SCHEMA,
            CALENDAR_SEND_APPROVALS_SCHEMA,
            REVOKED_JWTS_SCHEMA,
        )
    )
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(core_db, "async_session_maker", maker)
    monkeypatch.setattr(event_view_module, "_utc_now", lambda: NOW)
    async with maker() as session:
        add_account(session, connection_id=1, provider="proton")
        await session.flush()
        add_calendar(session, calendar_id=1, connection_id=1, time_zone="UTC")
        await session.commit()
    yield maker
    await engine.dispose()


@pytest.fixture
async def client(monkeypatch, session_maker) -> AsyncIterator[AsyncClient]:
    monkeypatch.setenv("WEB_APP_URL", ORIGIN)

    async def override_get_db():
        async with session_maker() as session:
            yield session

    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as http:
        yield http


USER_IDS = {"alice": ALICE, "bob": BOB}


def _token(username: str, token_type: str, scopes: list[str]) -> str:
    return security.create_access_token(
        username,
        token_type=token_type,
        scopes=scopes,
        token_version=0,
        user_id=USER_IDS[username],
    )


def _browser(client: AsyncClient, username: str) -> dict[str, str]:
    """Sign the client in as a browser does, and the headers its posts send."""
    client.cookies.clear()
    client.cookies.set(
        "access_token",
        _token(username, security.SESSION_TOKEN_TYPE, [security.WEB_SESSION_SCOPE]),
        domain="nojoin.example.com",
        path="/",
    )
    return {"Origin": ORIGIN}


def _bearer(username: str, token_type: str, scopes: list[str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(username, token_type, scopes)}"}


async def _held(session_maker) -> int:
    async with session_maker() as session:
        alice = await session.get(User, ALICE)
    bind_identity(alice)
    held = await create_calendar_event(
        calendar_id=1,
        title="Design review",
        start="2026-12-01T14:00:00Z",
        end="2026-12-01T15:00:00Z",
        attendees=[AttendeeInput(email="bob@example.org", name="Bob Example")],
        notify_attendees=True,
    )
    return held["approval"]["id"]


async def _status(session_maker, approval_id: int) -> str:
    async with session_maker() as session:
        row = await session.get(CalendarSendApproval, approval_id)
    return row.status


@pytest.mark.anyio
async def test_the_list_holds_the_users_own_requests(
    client, session_maker, backend
) -> None:
    approval_id = await _held(session_maker)

    _browser(client, "alice")
    mine = (await client.get("/api/v1/calendar/send-approvals")).json()
    _browser(client, "bob")
    theirs = (await client.get("/api/v1/calendar/send-approvals")).json()

    assert (mine["total"], mine["pending"]) == (1, 1)
    (item,) = mine["items"]
    assert item["id"] == approval_id
    assert item["status"] == "pending_approval"
    assert item["action"] == "create"
    assert item["calendar_name"] == "Personal"
    assert item["recipients"] == [
        {"email": "bob@example.org", "name": "Bob Example", "kind": "invitation"}
    ]
    assert item["event"]["title"] == "Design review"
    assert item["expires_at"].endswith(("Z", "+00:00"))
    assert theirs == {"items": [], "total": 0, "pending": 0, "skip": 0, "limit": 20}


@pytest.mark.anyio
async def test_only_the_users_browser_session_can_approve(
    client, session_maker, backend
) -> None:
    approval_id = await _held(session_maker)
    route = f"/api/v1/calendar/send-approvals/{approval_id}/approve"
    scopes = [security.MCP_READ_SCOPE, security.MCP_WRITE_SCOPE]

    client.cookies.clear()
    api_token = await client.post(
        route,
        headers=_bearer("alice", security.API_TOKEN_TYPE, [security.API_ACCESS_SCOPE]),
    )
    connector = await client.post(
        route, headers=_bearer("alice", security.MCP_TOKEN_TYPE, scopes)
    )
    _browser(client, "alice")
    no_origin = await client.post(route)
    other_user = await client.post(route, headers=_browser(client, "bob"))

    assert api_token.status_code == 403
    assert "web app" in api_token.json()["detail"]
    assert connector.status_code == 401
    assert no_origin.status_code == 403
    assert other_user.status_code == 404
    assert await _status(session_maker, approval_id) == "pending_approval"
    assert backend.calls == []

    approved = await client.post(route, headers=_browser(client, "alice"))
    again = await client.post(route, headers=_browser(client, "alice"))

    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "sent"
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "already_decided"
    assert len(backend.called("create_event")) == 1
    assert backend.called("send_notifications") == [{"kinds": ["invitation"]}]


@pytest.mark.anyio
async def test_declining_and_an_expired_request(client, session_maker, backend) -> None:
    declined_id = await _held(session_maker)
    expired_id = await _held(session_maker)
    async with session_maker() as session:
        row = await session.get(CalendarSendApproval, expired_id)
        row.expires_at = utc_now() - timedelta(seconds=1)
        session.add(row)
        await session.commit()
    client.cookies.clear()
    api_token = await client.post(
        f"/api/v1/calendar/send-approvals/{declined_id}/decline",
        headers=_bearer("alice", security.API_TOKEN_TYPE, [security.API_ACCESS_SCOPE]),
    )
    headers = _browser(client, "alice")
    declined = await client.post(
        f"/api/v1/calendar/send-approvals/{declined_id}/decline", headers=headers
    )
    expired = await client.post(
        f"/api/v1/calendar/send-approvals/{expired_id}/approve", headers=headers
    )
    listed = (await client.get("/api/v1/calendar/send-approvals")).json()

    assert api_token.status_code == 403
    assert declined.status_code == 200
    assert declined.json()["status"] == "declined"
    assert expired.status_code == 409
    assert expired.json()["detail"]["code"] == "expired"
    assert {item["id"]: item["status"] for item in listed["items"]} == {
        declined_id: "declined",
        expired_id: "expired",
    }
    assert listed["pending"] == 0
    assert backend.calls == []
