"""A NUL character in a text parameter is refused before it reaches Postgres (#973).

Postgres text cannot hold a NUL, and a query that binds one fails when it runs,
which answered 500. The recordings list's search, ``q``, and a recording id,
whether the tasks list's ``recording_id`` or a recording's own path, are
refused with the usual 422, and so is MCP's ``list_recordings`` query, whose
direct call skips FastAPI's validation. #973 answered 404 for the ids; the
request guard of #1137 (``test_nul_text_requests.py``) refuses them first, as
it refuses a NUL anywhere else in a request.

Alice (user 1) is signed in. Every name here is made up.
"""

from __future__ import annotations

import importlib
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from sqlmodel import Session

from backend.api.deps import get_current_user, get_db
from backend.api.v1.api import api_router
from backend.core.db import driver_urls
from backend.core.security import MCP_READ_SCOPE
from backend.mcp_server import server as mcp_server
from backend.mcp_server.auth import current_mcp_scopes, current_mcp_user
from backend.models.recording import Recording, RecordingStatus
from backend.models.task import UserTask, UserTaskRecording
from backend.models.user import User, UserRole
from backend.services.recording_access import Access, get_recording_for
from backend.tests.postgres_setup import fresh_schema

pytestmark = pytest.mark.anyio

ALICE = 1
SIGNED_IN = SimpleNamespace(
    id=ALICE, role=UserRole.OWNER, is_superuser=True, is_active=True, settings={}
)


class _UnusedSession:
    """A session no request here may reach: the refusal comes first."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the route ran and used the session ({name})")


def _app(override_get_db: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: SIGNED_IN
    return app


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async def no_session():
        yield _UnusedSession()

    async with AsyncClient(
        transport=ASGITransport(app=_app(no_session)), base_url="http://testserver"
    ) as async_client:
        yield async_client


@pytest.mark.parametrize("url", ["/recordings?q=%00", "/recordings/?q=budget%00"])
async def test_a_search_with_a_nul_is_refused_in_validation(
    client: AsyncClient, url: str
) -> None:
    response = await client.get(f"/api/v1{url}")

    assert response.status_code == 422, response.text
    [error] = response.json()["detail"]
    assert (error["loc"], error["type"], error["msg"]) == (
        ["query", "q"],
        "nul_character",
        "Text must not contain a NUL character",
    )


@pytest.mark.parametrize(
    ("url", "loc"),
    [
        ("/tasks?recording_id=%00", ["query", "recording_id"]),
        ("/tasks/?status=all&recording_id=rec-1%00", ["query", "recording_id"]),
        ("/recordings/rec-1%00", ["path", "recording_id"]),
    ],
)
async def test_a_recording_id_with_a_nul_is_refused_without_a_query(
    client: AsyncClient, url: str, loc: list[str]
) -> None:
    response = await client.get(f"/api/v1{url}")

    assert response.status_code == 422, response.text
    [error] = response.json()["detail"]
    assert (error["loc"], error["type"]) == (loc, "nul_character")


async def test_recording_access_finds_no_recording_with_a_nul_in_its_id() -> None:
    """The 404 #973 gave, without a query, for a caller past both guards."""
    with pytest.raises(HTTPException) as refused:
        await get_recording_for(
            _UnusedSession(),  # type: ignore[arg-type]
            "rec-1\x00",
            SIGNED_IN,  # type: ignore[arg-type]
            Access.VIEW,
        )

    assert (refused.value.status_code, refused.value.detail) == (
        404,
        "Recording not found",
    )


async def test_mcp_list_recordings_refuses_a_nul_in_its_query() -> None:
    """Refused by the SDK's argument validation, before the tool runs."""
    current_mcp_user.set(SimpleNamespace(id=ALICE))
    current_mcp_scopes.set(frozenset({MCP_READ_SCOPE}))

    with pytest.raises(ToolError) as refused:
        await mcp_server.mcp.call_tool("list_recordings", {"query": "budget\x00"})

    assert not isinstance(refused.value, UnexpectedToolError)
    assert "Text must not contain a NUL character" in str(refused.value)


# Against a real server, where the NUL failed: the refusals come before any
# query, and the same requests without it still find what they should.


async def _postgres_engine(url: str) -> AsyncEngine:
    importlib.import_module("backend.models.registry")
    async_url, sync_url = driver_urls(url)
    schema = "nul_text_params_test"
    sync_engine = create_engine(
        sync_url, connect_args={"options": f"-csearch_path={schema},public"}
    )
    with sync_engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    fresh_schema(sync_engine, schema)
    with Session(sync_engine) as session:
        session.add(User(id=ALICE, username="alice", hashed_password="x"))
        session.flush()
        session.add_all(
            [
                Recording(
                    id=1,
                    public_id="rec-1",
                    meeting_uid="meeting-1",
                    name="Quarterly planning",
                    audio_path="/nonexistent/1.webm",
                    status=RecordingStatus.PROCESSED,
                    user_id=ALICE,
                    created_at=datetime(2026, 10, 1, 9, 0),
                ),
                UserTask(id=1, title="Send the notes", user_id=ALICE),
            ]
        )
        session.flush()
        session.add(UserTaskRecording(task_id=1, recording_id=1))
        session.commit()
    sync_engine.dispose()
    return create_async_engine(
        async_url,
        poolclass=NullPool,
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
    )


@pytest.fixture
async def postgres_client(postgres_test_url: str) -> AsyncIterator[AsyncClient]:
    engine = await _postgres_engine(postgres_test_url)
    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def postgres_session():
        async with session_maker() as session:
            yield session

    try:
        async with AsyncClient(
            transport=ASGITransport(app=_app(postgres_session)),
            base_url="http://testserver",
        ) as async_client:
            yield async_client
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("url", "status", "expected"),
    [
        ("/tasks?status=all&recording_id=rec-1", 200, [1]),
        ("/tasks?status=all&recording_id=rec-1%00", 422, None),
        ("/tasks/?recording_id=%00", 422, None),
        ("/recordings?q=Quarterly", 200, ["rec-1"]),
        ("/recordings?q=Quarterly%00", 422, None),
        ("/recordings/?q=%00", 422, None),
        ("/recordings/rec-1%00", 422, None),
    ],
)
async def test_postgres_never_sees_a_nul(
    postgres_client: AsyncClient, url: str, status: int, expected: list[Any] | None
) -> None:
    response = await postgres_client.get(f"/api/v1{url}")

    assert response.status_code == status, response.text
    if expected is not None:
        assert [row["id"] for row in response.json()] == expected
